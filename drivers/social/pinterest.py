"""
Pinterest Public Single-Pin Image and Native Video Extractor Driver
"""
from contextlib import contextmanager
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlsplit
import uuid

import requests

from core.exceptions import AccessDeniedError, DownloadError, ExtractionError, FileTooLargeError
from core.url_policy import is_http_url, public_headers
from drivers.base import AssetPackage, TargetAsset
from drivers.social.ytdlp_fallback import YtDlpFallbackDriver


@dataclass(frozen=True)
class _GalleryMediaItem:
    num: int
    kind: str  # "image" or "video"
    url: str
    ext: str
    is_ytdl_manifest: bool = False


class PinterestDriver(YtDlpFallbackDriver):
    """Driver for public single-Pin Pinterest images and native videos.

    Out-of-scope Pinterest URLs (boards, board sections, user profiles/feeds,
    search pages, pin.it short links, trailing-dot domains, credentials, and
    non-standard ports) are explicitly claimed and rejected with redacted scope
    guidance so they never fall through to YtDlpFallbackDriver.
    """

    name = "pinterest"
    category = "social"

    MAX_GALLERY_STDOUT_BYTES = 2 * 1024 * 1024
    MAX_HLS_MANIFEST_BYTES = 512 * 1024
    MAX_HLS_PLAYLIST_COUNT = 16
    MAX_HLS_NESTING_DEPTH = 2
    GALLERY_TIMEOUT_SECONDS = 45
    MAX_REDIRECT_HOPS = 5

    _EXTERNAL_FD_GUARD_LOCK = threading.Lock()
    _EXTERNAL_FD_GUARD_REFCOUNT = 0
    _ORIG_EXTERNAL_FD_INIT: Any = None

    PINIMG_DOMAINS = ("pinimg.com",)
    SHORTLINK_DOMAINS = ("pin.it",)
    PINTEREST_DOMAINS = (
        "pinterest.com",
        "pinterest.ca",
        "pinterest.co.uk",
        "pinterest.uk",
        "pinterest.de",
        "pinterest.fr",
        "pinterest.jp",
        "pinterest.es",
        "pinterest.it",
        "pinterest.pt",
        "pinterest.nl",
        "pinterest.ch",
        "pinterest.at",
        "pinterest.co.at",
        "pinterest.be",
        "pinterest.dk",
        "pinterest.se",
        "pinterest.pl",
        "pinterest.ie",
        "pinterest.ru",
        "pinterest.hu",
        "pinterest.cl",
        "pinterest.co",
        "pinterest.com.au",
        "pinterest.com.mx",
        "pinterest.mx",
        "pinterest.com.uy",
        "pinterest.com.bo",
        "pinterest.com.pe",
        "pinterest.pe",
        "pinterest.com.ec",
        "pinterest.ec",
        "pinterest.com.py",
        "pinterest.com.vn",
        "pinterest.vn",
        "pinterest.co.kr",
        "pinterest.kr",
        "pinterest.co.in",
        "pinterest.in",
        "pinterest.co.nz",
        "pinterest.nz",
        "pinterest.ph",
        "pinterest.th",
        "pinterest.id",
        "pinterest.tw",
        "pinterest.info",
    )

    ALLOWED_WEB_SUBDOMAINS = {"www", "m", "mobile"}
    LOCALE_SUBDOMAIN_REGEX = re.compile(r"^[a-z]{2}$")
    PIN_PATH_REGEX = re.compile(r"^/pin/([0-9]+)/?$")
    PINTEREST_GENERIC_HOST_REGEX = re.compile(
        r"^(?:[a-z0-9-]+\.)*pinterest\.[a-z]{2,6}(?:\.[a-z]{2,3})?$"
    )
    HLS_URI_ATTR_REGEX = re.compile(
        r"""\bURI=(?:"([^"]*)"|'([^']*)'|([^,\s]+))""",
        re.IGNORECASE,
    )
    HLS_KEY_METHOD_REGEX = re.compile(
        r"""\bMETHOD=(?:"([^"]*)"|'([^']*)'|([^,\s]+))""",
        re.IGNORECASE,
    )

    IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
    VIDEO_EXTENSIONS = {"mp4", "m3u8", "mov", "m4v", "webm"}
    STORY_STICKER_BLOCKS = {
        "story_pin_product_sticker_block",
        "story_pin_static_sticker_block",
    }

    STRICT_PINIMG_HTTP_OPTIONS: Dict[str, Any] = {
        "allowed_domains": PINIMG_DOMAINS,
        "https_only": True,
        "max_redirects": MAX_REDIRECT_HOPS,
        "max_retries": 1,
        "allow_curl_fallback": False,
        "fail_fast_statuses": (401, 403, 429),
        "reject_html": True,
    }

    _ACCESS_MARKERS = (
        "401",
        "403",
        "429",
        "forbidden",
        "unauthorized",
        "too many requests",
        "rate limit",
        "rate-limit",
        "login",
        "log in",
        "sign in",
        "signin",
        "authentication",
        "auth required",
        "cookie",
        "captcha",
        "challenge",
        "verify you are human",
        "anti-bot",
        "access denied",
    )

    @classmethod
    def _matches_claimed_domain(cls, raw_host: Optional[str]) -> bool:
        if not raw_host:
            return False
        normalized = raw_host.strip().lower().rstrip(".")
        if not normalized:
            return False
        all_domains = cls.PINTEREST_DOMAINS + cls.SHORTLINK_DOMAINS
        if any(normalized == d or normalized.endswith("." + d) for d in all_domains):
            return True
        return bool(cls.PINTEREST_GENERIC_HOST_REGEX.fullmatch(normalized))

    def can_handle(self, url: str) -> bool:
        """Claim all Pinterest and pin.it HTTP(S) URLs regardless of port, trailing dot, or userinfo."""
        clean = (url or "").strip()
        if not clean:
            return False
        candidates = [clean]
        if "\\" in clean:
            candidates.append(clean.replace("\\", "/"))
        for candidate in candidates:
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            if parsed.scheme.lower() not in ("http", "https"):
                continue
            if self._matches_claimed_domain(parsed.hostname):
                return True
        return False

    def canonical_cache_url(self, raw_url: str) -> Optional[str]:
        """Return canonical Pin URL only when raw_url passes full strict validation; else None."""
        try:
            canonical_url, _ = self._resolve_canonical_pin(raw_url)
            return canonical_url
        except Exception:
            return None

    def redact_url(self, raw_url: str) -> str:
        """Return canonical single-Pin URL or query/credential/subdomain-stripped Pinterest URL."""
        try:
            canonical_url, _ = self._resolve_canonical_pin(raw_url)
            return canonical_url
        except Exception:
            pass
        clean = (raw_url or "").strip().replace("\\", "/")
        try:
            parsed = urlsplit(clean)
            scheme = parsed.scheme.lower() if parsed.scheme.lower() in ("http", "https") else "https"
            host = (parsed.hostname or "").lower().rstrip(".")
            if host == "pin.it" or host.endswith(".pin.it"):
                return f"{scheme}://pin.it{parsed.path or '/'}"
            base = self._match_pinterest_base_domain(host) or "pinterest.com"
            safe_host = host if host == base else f"www.{base}"
            if host != base:
                sub = host[: -(len(base) + 1)]
                if "." not in sub and (
                    sub in self.ALLOWED_WEB_SUBDOMAINS or self.LOCALE_SUBDOMAIN_REGEX.fullmatch(sub)
                ):
                    safe_host = host
            return f"{scheme}://{safe_host}{parsed.path or '/'}"
        except ValueError:
            return "https://www.pinterest.com/"

    @staticmethod
    def _has_ytdlp_native_aes() -> bool:
        try:
            from yt_dlp.dependencies import Cryptodome
            return bool(getattr(Cryptodome, "AES", None))
        except Exception:
            return False

    @classmethod
    def _is_hls_format(cls, fmt: Dict[str, Any]) -> bool:
        protocol = str(fmt.get("protocol") or "").lower()
        ext = str(fmt.get("ext") or "").lower().lstrip(".")
        url_path = urlsplit(str(fmt.get("url") or "")).path.lower()
        return (
            protocol in ("m3u8", "m3u8_native", "m3u8_frag_urls")
            or "m3u8" in protocol
            or ext == "m3u8"
            or url_path.endswith(".m3u8")
        )

    @classmethod
    def _is_pinimg_https_url(cls, url: Any) -> bool:
        if not isinstance(url, str) or "\\" in url:
            return False
        if not is_http_url(url, cls.PINIMG_DOMAINS, https_only=True):
            return False
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if parsed.fragment or host.endswith(".") or "@" in (parsed.netloc or ""):
            return False
        return True

    @classmethod
    def _require_pinimg_url(cls, url: Any) -> str:
        if not cls._is_pinimg_https_url(url):
            raise ExtractionError("Unsafe Pinterest media URL: must use HTTPS on a valid pinimg.com host.")
        return url

    @classmethod
    def _is_pinterest_api_https_url(cls, url: Any, pin_id: str) -> bool:
        if not isinstance(url, str) or "\\" in url:
            return False
        if not is_http_url(url, ("www.pinterest.com",), https_only=True):
            return False
        parsed = urlsplit(url)
        if parsed.fragment or (parsed.hostname or "") != "www.pinterest.com":
            return False
        path = parsed.path or ""
        return path == "/resource/PinResource/get/" or path in (f"/pin/{pin_id}/", f"/pin/{pin_id}")

    @classmethod
    def _is_access_or_challenge_error(cls, text: str) -> bool:
        lower = (text or "").lower()
        return any(marker in lower for marker in cls._ACCESS_MARKERS)

    @classmethod
    def _looks_like_html(cls, text: str) -> bool:
        sample = (text or "").lstrip()[:512].lower()
        return sample.startswith(("<!doctype html", "<html")) or "<html" in sample

    def _match_pinterest_base_domain(self, host: str) -> Optional[str]:
        matches = [
            domain for domain in self.PINTEREST_DOMAINS
            if host == domain or host.endswith("." + domain)
        ]
        if not matches:
            return None
        return max(matches, key=len)

    def _resolve_canonical_pin(self, url: str) -> Tuple[str, str]:
        clean = (url or "").strip() if isinstance(url, str) else ""
        if not clean or "\\" in clean or any(c.isspace() or ord(c) < 32 for c in clean):
            raise ExtractionError(
                "Invalid Pinterest URL: backslashes, whitespace, and control characters are rejected."
            )

        try:
            parsed = urlsplit(clean)
        except ValueError:
            raise ExtractionError("Malformed Pinterest URL.") from None

        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            raise ExtractionError("Invalid Pinterest URL: must use HTTP or HTTPS with a valid host.")

        raw_host = parsed.hostname
        if raw_host.endswith("."):
            raise ExtractionError(
                "Invalid Pinterest URL: trailing-dot domains are rejected."
            )

        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise ExtractionError(
                "Invalid Pinterest URL: embedded credentials are rejected."
            )

        try:
            port = parsed.port
        except ValueError:
            raise ExtractionError("Invalid Pinterest URL: malformed port is rejected.") from None

        default_port = 443 if parsed.scheme == "https" else 80
        if port not in (None, default_port):
            raise ExtractionError(
                "Invalid Pinterest URL: non-standard ports are rejected."
            )

        if not is_http_url(clean, self.PINTEREST_DOMAINS + self.SHORTLINK_DOMAINS):
            raise ExtractionError(
                "Invalid or disallowed Pinterest URL: spoofed domains, credentials, "
                "and non-standard ports are rejected."
            )

        host = raw_host.lower()
        if is_http_url(clean, self.SHORTLINK_DOMAINS):
            raise ExtractionError(
                "Pinterest short links (pin.it) are not supported; provide a canonical public "
                "single-Pin URL (https://www.pinterest.com/pin/<id>/)."
            )

        base_domain = self._match_pinterest_base_domain(host)
        if not base_domain:
            raise ExtractionError("Invalid Pinterest domain.")

        if host != base_domain:
            sub = host[: -(len(base_domain) + 1)]
            if "." in sub or (
                sub not in self.ALLOWED_WEB_SUBDOMAINS
                and not self.LOCALE_SUBDOMAIN_REGEX.fullmatch(sub)
            ):
                raise ExtractionError(
                    "Unsupported Pinterest subdomain; provide a canonical public "
                    "single-Pin URL (https://www.pinterest.com/pin/<id>/)."
                )

        raw_path = parsed.path or "/"
        pin_match = self.PIN_PATH_REGEX.fullmatch(raw_path)
        if pin_match:
            pin_id = pin_match.group(1)
            return f"https://www.pinterest.com/pin/{pin_id}/", pin_id

        segments = [seg for seg in raw_path.split("/") if seg]
        if not segments:
            raise ExtractionError(
                "Pinterest home page is not supported; only public single-Pin URLs "
                "(https://www.pinterest.com/pin/<id>/) are supported."
            )

        first = segments[0].lower()
        if first in {"login", "auth", "password"}:
            raise AccessDeniedError(
                "Pinterest login or authentication URLs are not supported; no login bypass is attempted."
            )
        if first == "search":
            raise ExtractionError(
                "Pinterest search pages are not supported; provide a public single-Pin URL "
                "(https://www.pinterest.com/pin/<id>/)."
            )
        if first == "pin":
            raise ExtractionError(
                "Unsupported Pinterest Pin path; provide a canonical numeric single-Pin URL "
                "(https://www.pinterest.com/pin/<digits>/)."
            )
        if first in {"ideas", "today", "explore", "categories", "topics", "business", "settings"}:
            raise ExtractionError(
                "Unsupported Pinterest discovery page; only public single-Pin URLs "
                "(https://www.pinterest.com/pin/<id>/) are supported."
            )
        if len(segments) == 1 or (
            len(segments) == 2
            and segments[1].lower() in {"pins", "_saved", "_created", "boards", "followers", "following"}
        ):
            raise ExtractionError(
                "Pinterest user profiles and feeds are not supported; only public single-Pin URLs "
                "(https://www.pinterest.com/pin/<id>/) are supported."
            )
        raise ExtractionError(
            "Pinterest boards and board sections are not supported; only public single-Pin "
            "image and native-video URLs (https://www.pinterest.com/pin/<id>/) are supported."
        )

    def _open_pinimg_hop_response(
        self,
        session: requests.Session,
        media_url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, requests.Response]:
        """Follow up to MAX_REDIRECT_HOPS manually, requiring HTTPS pinimg.com on every hop."""
        current_url = self._require_pinimg_url(media_url)
        req_headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept-Encoding": "identity",
        }
        if headers:
            req_headers.update(public_headers(headers))

        for hop in range(self.MAX_REDIRECT_HOPS + 1):
            try:
                resp = session.get(
                    current_url,
                    headers=req_headers,
                    stream=True,
                    allow_redirects=False,
                    timeout=(10, 15),
                )
            except requests.RequestException:
                raise ExtractionError(
                    "Failed to verify Pinterest media stream; no retry was attempted."
                ) from None

            status = resp.status_code
            if status in (301, 302, 303, 307, 308):
                location = (resp.headers.get("Location") or "").strip()
                resp.close()
                if not location or "\\" in location:
                    raise ExtractionError("Pinterest media redirect has missing or unsafe Location header.")
                next_url = urljoin(current_url, location)
                lower_next = next_url.lower()
                if any(token in lower_next for token in ("/login", "login?", "/auth", "challenge", "captcha")):
                    raise AccessDeniedError(
                        "Pinterest media redirected to a login wall or challenge; no retry was attempted."
                    )
                if not self._is_pinimg_https_url(next_url):
                    raise ExtractionError(
                        "Cross-domain or non-HTTPS redirect from Pinterest media host is not allowed."
                    )
                if hop >= self.MAX_REDIRECT_HOPS:
                    raise ExtractionError("Pinterest media exceeded maximum allowed redirect hops.")
                current_url = next_url
                continue

            if status in (401, 403, 429):
                resp.close()
                raise AccessDeniedError(
                    f"Pinterest media access denied or rate-limited (HTTP {status}); no retry was attempted."
                )
            if status >= 400:
                resp.close()
                raise ExtractionError(
                    f"Pinterest media request failed with HTTP {status}; no retry was attempted."
                )

            return current_url, resp

        raise ExtractionError("Pinterest media exceeded maximum allowed redirect hops.")

    def _probe_pinimg_media(self, media_url: str, *, expect_kind: str) -> Tuple[str, Optional[int]]:
        """Validate pinimg.com HTTPS media URL, redirects, HTTP status, and non-HTML response."""
        session = requests.Session()
        session.cookies.clear()
        try:
            current_url, resp = self._open_pinimg_hop_response(session, media_url)
            try:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                base_ct = content_type.split(";", 1)[0].strip()
                if base_ct in ("text/html", "application/xhtml+xml"):
                    snippet = self._peek_text(resp, 2048)
                    if self._is_access_or_challenge_error(snippet) or "pinterest" in snippet.lower():
                        raise AccessDeniedError(
                            "Pinterest returned an HTML login wall or challenge instead of media; "
                            "no retry was attempted."
                        )
                    raise ExtractionError("Pinterest media URL returned HTML instead of binary media.")

                if expect_kind == "video" and base_ct.startswith("image/"):
                    raise ExtractionError(
                        "Pinterest video URL returned an image Content-Type; refusing to treat cover as video."
                    )
                if expect_kind == "image" and base_ct.startswith("video/"):
                    raise ExtractionError("Pinterest image URL returned a video Content-Type.")

                known_media_ct = (
                    base_ct.startswith(("image/", "video/", "audio/"))
                    or base_ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl")
                )
                if not known_media_ct:
                    snippet = self._peek_text(resp, 512)
                    if self._looks_like_html(snippet):
                        if self._is_access_or_challenge_error(snippet) or "pinterest" in snippet.lower():
                            raise AccessDeniedError(
                                "Pinterest returned an HTML login wall or challenge instead of media; "
                                "no retry was attempted."
                            )
                        raise ExtractionError("Pinterest media URL returned HTML instead of media.")

                cl = resp.headers.get("Content-Length")
                ce = (resp.headers.get("Content-Encoding") or "").strip().lower()
                expected_size = (
                    int(cl)
                    if (
                        resp.status_code == 200
                        and expect_kind != "hls"
                        and cl
                        and cl.isdigit()
                        and int(cl) > 0
                        and ce in ("", "identity")
                    )
                    else None
                )
                return current_url, expected_size
            finally:
                resp.close()
        finally:
            session.close()

    def _fetch_pinimg_manifest_text(self, manifest_url: str) -> Tuple[str, str]:
        """Fetch an HLS .m3u8 manifest hop-by-hop on HTTPS pinimg.com with zero retries."""
        session = requests.Session()
        session.cookies.clear()
        try:
            final_url, resp = self._open_pinimg_hop_response(session, manifest_url)
            try:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                base_ct = content_type.split(";", 1)[0].strip()
                if base_ct in ("text/html", "application/xhtml+xml"):
                    raise AccessDeniedError(
                        "Pinterest HLS manifest returned an HTML login wall or challenge; no retry was attempted."
                    )

                chunks: List[bytes] = []
                total = 0
                try:
                    for chunk in resp.iter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        total += len(chunk)
                        if total > self.MAX_HLS_MANIFEST_BYTES:
                            raise ExtractionError("Pinterest HLS manifest exceeded safety size limit.")
                        chunks.append(bytes(chunk))
                except ExtractionError:
                    raise
                except Exception:
                    raw = getattr(resp, "content", b"") or b""
                    if len(raw) > self.MAX_HLS_MANIFEST_BYTES:
                        raise ExtractionError("Pinterest HLS manifest exceeded safety size limit.") from None
                    chunks = [bytes(raw)]

                body = b"".join(chunks).decode("utf-8", errors="replace")
                if self._looks_like_html(body):
                    if self._is_access_or_challenge_error(body) or "pinterest" in body.lower():
                        raise AccessDeniedError(
                            "Pinterest HLS manifest returned an HTML login wall or challenge; no retry was attempted."
                        )
                    raise ExtractionError("Pinterest HLS manifest returned HTML instead of m3u8 content.")
                return final_url, body
            finally:
                resp.close()
        finally:
            session.close()

    @classmethod
    def _validate_m3u8_text(cls, base_url: str, manifest_text: str) -> List[str]:
        """Validate every variant, segment, EXT-X-KEY, EXT-X-MAP, and EXT-X-MEDIA URI in an m3u8."""
        lines = [line.strip() for line in (manifest_text or "").splitlines() if line.strip()]
        if not lines or not lines[0].startswith("#EXTM3U"):
            raise ExtractionError("Invalid Pinterest HLS playlist: missing #EXTM3U header.")

        child_playlists: List[str] = []
        uri_entry_count = 0
        expecting_stream_variant = False

        for line in lines:
            if line.startswith("#"):
                upper_line = line.upper()
                if upper_line.startswith("#EXT-X-STREAM-INF"):
                    expecting_stream_variant = True

                for match in cls.HLS_URI_ATTR_REGEX.finditer(line):
                    raw_attr_uri = (
                        match.group(1)
                        if match.group(1) is not None
                        else (match.group(2) if match.group(2) is not None else match.group(3))
                    )
                    if not raw_attr_uri or "\\" in raw_attr_uri:
                        raise ExtractionError("Unsafe or empty URI attribute in Pinterest HLS manifest.")
                    resolved_attr = urljoin(base_url, raw_attr_uri)
                    if not cls._is_pinimg_https_url(resolved_attr):
                        raise ExtractionError(
                            "Unsafe non-pinimg.com or non-HTTPS URI attribute (e.g. EXT-X-KEY/MEDIA/MAP) "
                            "in Pinterest HLS manifest."
                        )
                    uri_entry_count += 1
                    is_playlist_attr = (
                        upper_line.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF"))
                        or urlsplit(resolved_attr).path.lower().endswith(".m3u8")
                    )
                    if is_playlist_attr and resolved_attr not in child_playlists:
                        child_playlists.append(resolved_attr)

                if upper_line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
                    m_method = cls.HLS_KEY_METHOD_REGEX.search(line)
                    raw_method = (
                        (m_method.group(1) if m_method.group(1) is not None
                         else (m_method.group(2) if m_method.group(2) is not None else m_method.group(3)))
                        if m_method
                        else ""
                    ).strip().upper()
                    if not raw_method:
                        raise ExtractionError(
                            "Invalid EXT-X-KEY tag without METHOD in Pinterest HLS manifest."
                        )
                    if raw_method != "NONE":
                        if raw_method != "AES-128" or not cls._has_ytdlp_native_aes():
                            raise ExtractionError(
                                "Encrypted Pinterest HLS stream (EXT-X-KEY) requires native yt-dlp AES "
                                "decryption; external FFmpeg network downloader is forbidden."
                            )
                continue

            if "\\" in line:
                raise ExtractionError("Unsafe backslash URI in Pinterest HLS manifest.")
            resolved_uri = urljoin(base_url, line)
            if not cls._is_pinimg_https_url(resolved_uri):
                raise ExtractionError(
                    "Unsafe non-pinimg.com or non-HTTPS segment/variant URI in Pinterest HLS manifest."
                )
            uri_entry_count += 1
            is_child_m3u8 = expecting_stream_variant or urlsplit(resolved_uri).path.lower().endswith(".m3u8")
            expecting_stream_variant = False
            if is_child_m3u8 and resolved_uri not in child_playlists:
                child_playlists.append(resolved_uri)

        if uri_entry_count < 1:
            raise ExtractionError("Pinterest HLS manifest contains no playable segments or variants.")

        return child_playlists

    def _validate_pinimg_hls_manifest(
        self,
        manifest_url: str,
        *,
        _depth: int = 0,
        _visited: Optional[Set[str]] = None,
    ) -> str:
        """Fetch and recursively validate an HLS master/media playlist tree on HTTPS pinimg.com."""
        visited = _visited if _visited is not None else set()
        self._require_pinimg_url(manifest_url)
        if manifest_url in visited:
            return manifest_url
        if _depth > self.MAX_HLS_NESTING_DEPTH or len(visited) >= self.MAX_HLS_PLAYLIST_COUNT:
            raise ExtractionError("Pinterest HLS manifest nesting or variant count exceeded safety limit.")

        visited.add(manifest_url)
        final_url, body = self._fetch_pinimg_manifest_text(manifest_url)
        visited.add(final_url)
        children = self._validate_m3u8_text(final_url, body)
        for child_url in children:
            if child_url not in visited:
                self._validate_pinimg_hls_manifest(
                    child_url,
                    _depth=_depth + 1,
                    _visited=visited,
                )
        return final_url

    @staticmethod
    def _peek_text(resp: requests.Response, limit: int) -> str:
        try:
            chunk = next(resp.iter_content(chunk_size=limit), b"")
        except Exception:
            chunk = getattr(resp, "content", b"")[:limit] if hasattr(resp, "content") else b""
        if isinstance(chunk, str):
            return chunk[:limit]
        if isinstance(chunk, (bytes, bytearray)):
            return bytes(chunk[:limit]).decode("utf-8", errors="replace")
        return ""

    @classmethod
    def _iter_pin_video_lists(cls, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        video_lists: List[Dict[str, Any]] = []
        videos = data.get("videos")
        if isinstance(videos, dict) and isinstance(videos.get("video_list"), dict):
            video_lists.append(videos["video_list"])
        story = data.get("story_pin_data")
        if isinstance(story, dict):
            for page in story.get("pages") or []:
                if not isinstance(page, dict):
                    continue
                for block in page.get("blocks") or []:
                    if not isinstance(block, dict):
                        continue
                    video = block.get("video")
                    if isinstance(video, dict) and isinstance(video.get("video_list"), dict):
                        video_lists.append(video["video_list"])
        return video_lists

    @classmethod
    def _pin_has_direct_mp4_in_metadata(cls, data: Dict[str, Any]) -> bool:
        for vlist in cls._iter_pin_video_lists(data):
            for fmt_key, fmt_val in vlist.items():
                if not isinstance(fmt_val, dict):
                    continue
                fmt_url = fmt_val.get("url")
                if not isinstance(fmt_url, str) or not cls._is_pinimg_https_url(fmt_url):
                    continue
                path_lower = urlsplit(fmt_url).path.lower()
                if "hls" not in str(fmt_key).lower() and not path_lower.endswith(".m3u8") and path_lower.endswith(".mp4"):
                    return True
        return False

    @classmethod
    def _has_story_video(cls, data: Dict[str, Any]) -> bool:
        story = data.get("story_pin_data")
        if not isinstance(story, dict):
            return False
        for page in story.get("pages") or []:
            if not isinstance(page, dict):
                continue
            for block in page.get("blocks") or []:
                if isinstance(block, dict) and (
                    block.get("type") == "story_pin_video_block" or bool(block.get("video"))
                ):
                    return True
        return False

    @classmethod
    def _validate_raw_story_and_carousel_fields(cls, data: Dict[str, Any]) -> None:
        if data.get("carousel_data"):
            raise ExtractionError(
                "Multi-item Carousel Pinterest Pins are not supported; "
                "only single-image and single native-video Pins are supported."
            )

        top_pages = data.get("pages")
        if top_pages is not None:
            if not isinstance(top_pages, list) or len(top_pages) != 1:
                raise ExtractionError(
                    "Multi-page Story Pinterest Pins are not supported; "
                    "only single-image and single native-video Pins are supported."
                )

        story = data.get("story_pin_data")
        if story is not None and story != {}:
            if not isinstance(story, dict):
                raise ExtractionError(
                    "Unsupported Story Pin metadata; only single-image and single native-video Pins are supported."
                )
            for count_key in ("page_count", "total_pages"):
                raw_page_count = story.get(count_key)
                if type(raw_page_count) is int and raw_page_count > 1:
                    raise ExtractionError(
                        "Multi-page Story Pinterest Pins are not supported; "
                        "only single-image and single native-video Pins are supported."
                    )
            pages = story.get("pages")
            if pages is not None:
                if not isinstance(pages, list) or len(pages) != 1 or not isinstance(pages[0], dict):
                    raise ExtractionError(
                        "Multi-page Story Pinterest Pins are not supported; "
                        "only single-image and single native-video Pins are supported."
                    )
                blocks = pages[0].get("blocks")
                if blocks is not None:
                    if not isinstance(blocks, list):
                        raise ExtractionError("Invalid Story Pin block metadata.")
                    content_blocks = []
                    for block in blocks:
                        if not isinstance(block, dict):
                            raise ExtractionError("Invalid Story Pin block entry.")
                        btype = str(block.get("type") or "")
                        if btype in cls.STORY_STICKER_BLOCKS:
                            continue
                        if (
                            btype in ("story_pin_music_block", "story_pin_paragraph_block")
                            or "audio" in block
                            or "text" in block
                        ):
                            raise ExtractionError(
                                "Mixed-media or rich Story blocks in Pinterest Pins are not supported; "
                                "only single-image and single native-video Pins are supported."
                            )
                        content_blocks.append(block)
                    if len(content_blocks) != 1:
                        raise ExtractionError(
                            "Multi-block Story Pinterest Pins are not supported; "
                            "only single-image and single native-video Pins are supported."
                        )

    @classmethod
    def _validate_pin_record(cls, data: Dict[str, Any], pin_id: str) -> None:
        raw_id = data.get("id")
        if not ((isinstance(raw_id, str) or type(raw_id) is int) and str(raw_id) == pin_id):
            raise ExtractionError("Pinterest Pin ID mismatch in gallery-dl metadata.")

        embed = data.get("embed")
        if embed is not None and embed != {}:
            if not isinstance(embed, dict):
                raise ExtractionError(
                    "External embedded media Pins are not supported; only native Pinterest "
                    "images and videos are supported."
                )
            src = embed.get("src") or embed.get("url")
            if src and not cls._is_pinimg_https_url(src):
                raise ExtractionError(
                    "External embedded media Pins are not supported; only native Pinterest "
                    "images and videos are supported."
                )
            embed_type = str(embed.get("type") or "").strip().lower()
            if embed_type and embed_type not in ("gif", "image") and not (src and cls._is_pinimg_https_url(src)):
                raise ExtractionError(
                    "External embedded media Pins are not supported; only native Pinterest "
                    "images and videos are supported."
                )

        cls._validate_raw_story_and_carousel_fields(data)

        if data.get("is_video") is True and not data.get("videos") and not cls._has_story_video(data):
            raise ExtractionError(
                "Pin is marked as video without native Pinterest video streams; "
                "refusing to treat cover image as video."
            )

        for vlist in cls._iter_pin_video_lists(data):
            for fmt_val in vlist.values():
                if isinstance(fmt_val, dict) and fmt_val.get("url") is not None:
                    cls._require_pinimg_url(fmt_val.get("url"))

    def _inspect_with_gallery_dl(self, canonical_url: str, pin_id: str) -> Tuple[Dict[str, Any], _GalleryMediaItem]:
        command = [
            sys.executable,
            "-m",
            "gallery_dl",
            "--config-ignore",
            "--no-input",
            "--range",
            "1-10",
            "-R",
            "0",
            "--http-timeout",
            "15",
            "-j",
            canonical_url,
        ]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=self.GALLERY_TIMEOUT_SECONDS,
                env=env,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            raise ExtractionError(
                "Pinterest gallery-dl inspection timed out; no retry was attempted."
            ) from None
        except OSError:
            raise ExtractionError(
                "Could not start gallery-dl; install gallery-dl>=1.32.19."
            ) from None

        raw_stdout = result.stdout if result.stdout is not None else b""
        raw_stderr = result.stderr if result.stderr is not None else b""
        if isinstance(raw_stderr, str):
            stderr_text = raw_stderr
        else:
            stderr_text = bytes(raw_stderr).decode("utf-8", errors="replace")

        if "No module named gallery_dl" in stderr_text:
            raise ExtractionError("Pinterest extraction requires gallery-dl; install gallery-dl>=1.32.19.")

        if self._is_access_or_challenge_error(stderr_text) or self._looks_like_html(stderr_text):
            raise AccessDeniedError(
                "Pinterest access denied, login wall, challenge, or rate limit encountered; "
                "no retry was attempted."
            )

        stdout_bytes = raw_stdout.encode("utf-8") if isinstance(raw_stdout, str) else bytes(raw_stdout)
        if len(stdout_bytes) > self.MAX_GALLERY_STDOUT_BYTES:
            raise ExtractionError("Pinterest gallery-dl metadata output exceeded safety limit.")

        if result.returncode != 0:
            raise ExtractionError("Pinterest gallery-dl extraction failed; no retry was attempted.")

        try:
            messages = json.loads(stdout_bytes)
        except (ValueError, TypeError):
            preview = stdout_bytes[:2048].decode("utf-8", errors="replace")
            if self._looks_like_html(preview) and (
                self._is_access_or_challenge_error(preview) or "pinterest" in preview.lower()
            ):
                raise AccessDeniedError(
                    "Pinterest returned an HTML login wall or challenge; no retry was attempted."
                ) from None
            raise ExtractionError("Invalid JSON response from Pinterest gallery-dl.") from None

        if not isinstance(messages, list):
            raise ExtractionError("Invalid message array from Pinterest gallery-dl.")
        if not messages:
            raise ExtractionError("Pinterest gallery-dl returned an empty media list for this Pin.")

        directories: List[Dict[str, Any]] = []
        counts: List[int] = []
        items_by_num: Dict[int, _GalleryMediaItem] = {}
        seen_urls: Dict[str, int] = {}
        saw_other_kind = False

        for message in messages:
            if not isinstance(message, list) or not message or type(message[0]) is not int:
                raise ExtractionError("Invalid message structure from Pinterest gallery-dl.")
            msg_type = message[0]

            if msg_type == -1:
                err_parts = [json.dumps(part, ensure_ascii=False) if isinstance(part, dict) else str(part)
                             for part in message[1:]]
                combined_err = " ".join(err_parts) + " " + stderr_text
                if self._is_access_or_challenge_error(combined_err) or self._looks_like_html(combined_err):
                    raise AccessDeniedError(
                        "Pinterest access denied, login wall, challenge, or rate limit reported; "
                        "no retry was attempted."
                    )
                raise ExtractionError(
                    "Pinterest gallery-dl reported an extraction error; no retry was attempted."
                )

            if msg_type == 1:
                continue

            if msg_type == 6:
                raise ExtractionError(
                    "Pinterest queued collection/redirect entries are not allowed for single-Pin extraction."
                )

            if msg_type not in (2, 3):
                raise ExtractionError("Unsupported message type from Pinterest gallery-dl.")

            expected_len = 2 if msg_type == 2 else 3
            if len(message) != expected_len or not isinstance(message[-1], dict):
                raise ExtractionError("Invalid media metadata from Pinterest gallery-dl.")

            data = message[-1]
            self._validate_pin_record(data, pin_id)

            count = data.get("count")
            if type(count) is not int or count < 1:
                raise ExtractionError("Missing or invalid media count in Pinterest Pin metadata.")
            counts.append(count)

            if msg_type == 2:
                directories.append(data)
                continue

            raw_media_url = message[1]
            if not isinstance(raw_media_url, str) or not raw_media_url:
                raise ExtractionError("Missing media URL in Pinterest gallery-dl output.")

            num = data.get("num")
            if type(num) is not int or num < 1:
                raise ExtractionError("Missing or invalid media sequence number in Pinterest Pin.")

            ext = data.get("extension")
            ext_norm = ext.lower().lstrip(".") if isinstance(ext, str) else ""

            if raw_media_url.startswith("ytdl:"):
                inner_url = raw_media_url[5:]
                self._require_pinimg_url(inner_url)
                if ext_norm not in self.VIDEO_EXTENSIONS:
                    raise ExtractionError("Unsupported extension for Pinterest HLS video manifest.")
                item = _GalleryMediaItem(
                    num=num,
                    kind="video",
                    url=inner_url,
                    ext="mp4",
                    is_ytdl_manifest=True,
                )
            elif raw_media_url.startswith(("text:", "data:", "file:")):
                saw_other_kind = True
                continue
            else:
                self._require_pinimg_url(raw_media_url)
                path_ext = urlsplit(raw_media_url).path.rsplit(".", 1)[-1].lower() if "." in urlsplit(raw_media_url).path else ""
                if ext_norm in self.IMAGE_EXTENSIONS:
                    if data.get("videos") or data.get("is_video") is True or path_ext in {"mp4", "m3u8"}:
                        raise ExtractionError(
                            "Refusing to treat Pinterest video Pin cover or mismatched file as an image Pin."
                        )
                    item = _GalleryMediaItem(
                        num=num,
                        kind="image",
                        url=raw_media_url,
                        ext=ext_norm,
                        is_ytdl_manifest=False,
                    )
                elif ext_norm in self.VIDEO_EXTENSIONS:
                    if path_ext in self.IMAGE_EXTENSIONS:
                        raise ExtractionError("Refusing to treat Pinterest image file as a video stream.")
                    item = _GalleryMediaItem(
                        num=num,
                        kind="video",
                        url=raw_media_url,
                        ext="mp4" if ext_norm == "m3u8" else ext_norm,
                        is_ytdl_manifest=(ext_norm == "m3u8" or path_ext == "m3u8"),
                    )
                else:
                    saw_other_kind = True
                    continue

            if num in items_by_num and items_by_num[num] != item:
                raise ExtractionError("Conflicting media records for the same Pinterest Pin sequence number.")
            if item.url in seen_urls and seen_urls[item.url] != num:
                raise ExtractionError("Duplicate media URL across distinct items in Pinterest Pin.")
            items_by_num[num] = item
            seen_urls[item.url] = num

        if not directories or (not items_by_num and not saw_other_kind):
            raise ExtractionError("No valid media items found in Pinterest gallery-dl output.")

        if len(set(counts)) != 1:
            raise ExtractionError("Inconsistent media counts in Pinterest gallery-dl metadata.")

        kinds = {item.kind for item in items_by_num.values()}
        if saw_other_kind or len(kinds) > 1:
            raise ExtractionError(
                "Mixed-media or rich Story blocks in Pinterest Pins are not supported; "
                "only single-image and single native-video Pins are supported."
            )

        declared_count = counts[0]
        if declared_count != 1 or len(items_by_num) != 1 or 1 not in items_by_num:
            raise ExtractionError(
                "Multi-item Carousel or multi-page Story Pinterest Pins are not supported; "
                "only single-image and single native-video Pins are supported."
            )

        return directories[0], items_by_num[1]

    @staticmethod
    def _clean_pin_metadata(pin_dir: Dict[str, Any], canonical_url: str, pin_id: str) -> Dict[str, Any]:
        raw_title = ""
        for key in ("title", "grid_title", "closeup_unified_description", "closeup_description", "description"):
            val = pin_dir.get(key)
            if isinstance(val, str) and val.strip():
                raw_title = val.strip()
                break
        title = raw_title[:80].strip() if raw_title else f"pinterest_{pin_id}"

        description = ""
        for key in ("closeup_unified_description", "closeup_description", "description"):
            val = pin_dir.get(key)
            if isinstance(val, str) and val.strip():
                description = val.strip()
                break

        author_name = ""
        author_id = ""
        for key in ("native_creator", "closeup_attribution", "pinner"):
            actor = pin_dir.get(key)
            if isinstance(actor, dict):
                if not author_name:
                    candidate_name = actor.get("full_name") or actor.get("username")
                    if isinstance(candidate_name, str) and candidate_name.strip():
                        author_name = candidate_name.strip()
                if not author_id:
                    candidate_id = actor.get("id")
                    if isinstance(candidate_id, str) or type(candidate_id) is int:
                        author_id = str(candidate_id)
        if not author_name:
            author_name = "Pinterest User"

        created_raw = pin_dir.get("created_at") or pin_dir.get("date") or ""
        created_at = str(created_raw) if isinstance(created_raw, (str, int)) and not isinstance(created_raw, bool) else ""

        saves = 0
        agg = pin_dir.get("aggregated_pin_data")
        if isinstance(agg, dict) and isinstance(agg.get("aggregated_stats"), dict):
            raw_saves = agg["aggregated_stats"].get("saves")
            if type(raw_saves) is int and raw_saves >= 0:
                saves = raw_saves
        if not saves and type(pin_dir.get("repin_count")) is int and pin_dir["repin_count"] >= 0:
            saves = pin_dir["repin_count"]
        comments = pin_dir["comment_count"] if type(pin_dir.get("comment_count")) is int and pin_dir["comment_count"] >= 0 else 0

        return {
            "title": title,
            "original_url": canonical_url,
            "pin_id": pin_id,
            "author": {
                "id": author_id,
                "name": author_name,
            },
            "created_at": created_at,
            "metrics": {
                "saves": saves,
                "comments": comments,
            },
            "sidecar_text": description,
        }

    def _build_image_package(
        self,
        canonical_url: str,
        pin_id: str,
        pin_dir: Dict[str, Any],
        item: _GalleryMediaItem,
    ) -> AssetPackage:
        if item.is_ytdl_manifest or item.url.startswith("ytdl:"):
            raise ExtractionError("Pinterest HLS manifest cannot be downloaded as an image asset.")
        final_url, expected_size = self._probe_pinimg_media(item.url, expect_kind="image")
        metadata = self._clean_pin_metadata(pin_dir, canonical_url, pin_id)
        metadata["media_type"] = "image"
        metadata["download_strategy"] = "http"

        primary = TargetAsset(
            filename=f"content.{item.ext}",
            url=final_url,
            file_type="primary",
            expected_size=expected_size,
            headers={"User-Agent": "Mozilla/5.0"},
            download_strategy="http",
            download_options=dict(self.STRICT_PINIMG_HTTP_OPTIONS),
        )
        return AssetPackage(
            platform="pinterest",
            title=metadata["title"],
            original_url=canonical_url,
            assets=[primary],
            metadata=metadata,
        )

    @contextmanager
    def _forbid_external_network_downloaders(self, ydl: Any):
        """Ensure controlled YoutubeDL never delegates network I/O to FFmpegFD or any ExternalFD."""
        orig_ydl_dl = getattr(ydl, "dl", None)
        if not callable(orig_ydl_dl):
            raise ExtractionError(
                "Incompatible yt-dlp YoutubeDL instance: missing required downloader guard interface."
            )
        try:
            from yt_dlp.downloader import get_suitable_downloader
            from yt_dlp.downloader.external import ExternalFD
        except Exception:
            raise ExtractionError(
                "Incompatible yt-dlp installation: missing ExternalFD downloader guard interface."
            ) from None

        if not (isinstance(ExternalFD, type) and callable(getattr(ExternalFD, "__init__", None))):
            raise ExtractionError(
                "Incompatible yt-dlp ExternalFD class: missing required __init__ guard interface."
            )

        cls = type(self)
        setattr(ydl, "_pinterest_forbid_external_fd", True)

        def guarded_dl(name, info, subtitle=False, test=False):
            fd_cls = get_suitable_downloader(info, getattr(ydl, "params", {}) or {}, to_stdout=(name == "-"))
            if isinstance(fd_cls, type) and issubclass(fd_cls, ExternalFD):
                raise DownloadError(
                    "External network downloader (FFmpegFD/ExternalFD) is forbidden for Pinterest media."
                )
            return orig_ydl_dl(name, info, subtitle=subtitle, test=test)

        ydl.dl = guarded_dl

        with cls._EXTERNAL_FD_GUARD_LOCK:
            if cls._EXTERNAL_FD_GUARD_REFCOUNT == 0:
                orig_ext_init = ExternalFD.__init__
                cls._ORIG_EXTERNAL_FD_INIT = orig_ext_init

                def guarded_ext_init(fd_self, fd_ydl, params):
                    if getattr(fd_ydl, "_pinterest_forbid_external_fd", False):
                        raise DownloadError(
                            "FFmpegFD and external network downloaders are forbidden for Pinterest media."
                        )
                    return orig_ext_init(fd_self, fd_ydl, params)

                ExternalFD.__init__ = guarded_ext_init
            cls._EXTERNAL_FD_GUARD_REFCOUNT += 1

        try:
            yield
        finally:
            try:
                ydl.dl = orig_ydl_dl
                setattr(ydl, "_pinterest_forbid_external_fd", False)
            except Exception:
                pass
            with cls._EXTERNAL_FD_GUARD_LOCK:
                cls._EXTERNAL_FD_GUARD_REFCOUNT = max(0, cls._EXTERNAL_FD_GUARD_REFCOUNT - 1)
                if cls._EXTERNAL_FD_GUARD_REFCOUNT == 0 and cls._ORIG_EXTERNAL_FD_INIT is not None:
                    ExternalFD.__init__ = cls._ORIG_EXTERNAL_FD_INIT
                    cls._ORIG_EXTERNAL_FD_INIT = None

    def _install_ytdlp_urlopen_guard(
        self,
        ydl: Any,
        *,
        pin_id: str,
        max_bytes: int,
        transfer_mode: bool,
    ) -> None:
        """Install hop-by-hop HTTPS allowlist, zero-retry 401/403/429 abort, and m3u8 checks on YoutubeDL."""
        if not callable(getattr(ydl, "urlopen", None)):
            raise ExtractionError(
                "Incompatible yt-dlp YoutubeDL instance: missing required urlopen guard interface."
            )

        from yt_dlp.networking.common import Request as YtdlpRequest, Response as YtdlpResponse

        error_cls = DownloadError if transfer_mode else ExtractionError
        cumulative_media_bytes = 0

        def guarded_urlopen(req: Any) -> Any:
            nonlocal cumulative_media_bytes
            if isinstance(req, str):
                target_url = req
                method = "GET"
                raw_headers = {}
                body_data = None
            elif isinstance(req, YtdlpRequest):
                target_url = req.url
                method = (req.method or ("POST" if req.data is not None else "GET")).upper()
                raw_headers = dict(req.headers or {})
                body_data = req.data
            else:
                target_url = getattr(req, "full_url", None) or getattr(req, "url", "")
                method = (getattr(req, "get_method", lambda: "GET")() or "GET").upper()
                raw_headers = dict(getattr(req, "headers", {}) or {})
                body_data = getattr(req, "data", None)

            if method not in ("GET", "HEAD"):
                raise error_cls("Disallowed HTTP method in Pinterest yt-dlp request.")

            is_api = self._is_pinterest_api_https_url(target_url, pin_id)
            if not is_api and not self._is_pinimg_https_url(target_url):
                raise error_cls(
                    "Blocked yt-dlp request outside allowed HTTPS Pinterest API and pinimg.com hosts."
                )

            req_headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
            req_headers.update(public_headers(raw_headers))
            # Never strip Accept-Encoding=identity so returned fp matches stripped headers.
            req_headers["Accept-Encoding"] = "identity"

            session = requests.Session()
            session.cookies.clear()
            current_url = target_url
            try:
                for hop in range(self.MAX_REDIRECT_HOPS + 1):
                    try:
                        resp = session.request(
                            method,
                            current_url,
                            headers=req_headers,
                            data=body_data if hop == 0 else None,
                            stream=True,
                            allow_redirects=False,
                            timeout=(10, 15),
                        )
                    except requests.RequestException:
                        raise error_cls("Pinterest yt-dlp network request failed; no retry was attempted.") from None

                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = (resp.headers.get("Location") or "").strip()
                        resp.close()
                        if not location or "\\" in location:
                            raise error_cls("Unsafe or missing redirect Location in Pinterest yt-dlp request.")
                        next_url = urljoin(current_url, location)
                        lower_next = next_url.lower()
                        if any(tok in lower_next for tok in ("/login", "login?", "/auth", "challenge", "captcha")):
                            raise AccessDeniedError(
                                "Pinterest video request redirected to login wall or challenge; aborted immediately."
                            )
                        allowed_next = (
                            self._is_pinterest_api_https_url(next_url, pin_id)
                            if is_api
                            else self._is_pinimg_https_url(next_url)
                        )
                        if not allowed_next:
                            raise error_cls(
                                "Blocked cross-domain or non-HTTPS redirect in Pinterest yt-dlp request."
                            )
                        if hop >= self.MAX_REDIRECT_HOPS:
                            raise error_cls("Exceeded maximum redirect hops in Pinterest yt-dlp request.")
                        current_url = next_url
                        method = "GET"
                        continue

                    if status in (401, 403, 429):
                        resp.close()
                        raise AccessDeniedError(
                            f"Pinterest video request denied or rate-limited (HTTP {status}); aborted immediately."
                        )

                    if status >= 400:
                        reason = resp.reason
                        resp.close()
                        if transfer_mode or is_api:
                            raise error_cls(
                                f"Pinterest video/fragment request failed with HTTP {status}; aborted immediately."
                            )
                        from yt_dlp.networking.exceptions import HTTPError as YtdlpHTTPError
                        raise YtdlpHTTPError(
                            YtdlpResponse(io.BytesIO(b""), current_url, {}, status=status, reason=reason),
                            redirect_loop=False,
                        )

                    try:
                        base_ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                        if not is_api and base_ct in ("text/html", "application/xhtml+xml"):
                            raise AccessDeniedError(
                                "Pinterest media endpoint returned HTML instead of video/HLS content."
                            )

                        is_m3u8 = (
                            urlsplit(current_url).path.lower().endswith(".m3u8")
                            or base_ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl")
                        )
                        per_request_cap = (
                            self.MAX_HLS_MANIFEST_BYTES
                            if is_m3u8
                            else (2 * 1024 * 1024 if is_api else max_bytes)
                        )

                        buf = bytearray()
                        for chunk in resp.iter_content(chunk_size=65536):
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) > per_request_cap:
                                if not is_api and not is_m3u8:
                                    raise FileTooLargeError(
                                        f"Download exceeded maximum size threshold ({max_bytes / (1024 * 1024):.1f}MB)"
                                    )
                                raise error_cls("Pinterest metadata/HLS manifest exceeded safety size limit.")
                            if not is_api and not is_m3u8:
                                cumulative_media_bytes += len(chunk)
                                if cumulative_media_bytes > max_bytes:
                                    raise FileTooLargeError(
                                        f"Download exceeded maximum size threshold ({max_bytes / (1024 * 1024):.1f}MB)"
                                    )

                        payload = bytes(buf)
                        if is_m3u8:
                            text_body = payload.decode("utf-8", errors="replace")
                            try:
                                self._validate_m3u8_text(current_url, text_body)
                            except ExtractionError as exc:
                                if transfer_mode:
                                    raise DownloadError(str(exc)) from None
                                raise

                        clean_resp_headers = {
                            k: v
                            for k, v in resp.headers.items()
                            if k.lower() not in {"content-encoding", "transfer-encoding", "content-length"}
                        }
                        clean_resp_headers["Content-Length"] = str(len(payload))
                        return YtdlpResponse(
                            io.BytesIO(payload),
                            current_url,
                            clean_resp_headers,
                            status=status,
                            reason=resp.reason,
                        )
                    finally:
                        resp.close()
            finally:
                session.close()

            raise error_cls("Exceeded maximum redirect hops in Pinterest yt-dlp request.")

        ydl.urlopen = guarded_urlopen

    def _validate_ytdlp_video_info(self, info: Any, pin_id: str) -> List[Dict[str, Any]]:
        if not info or not isinstance(info, dict):
            raise ExtractionError("Empty video metadata response from Pinterest.")

        if info.get("_type") in ("playlist", "multi_video") or "entries" in info:
            raise ExtractionError("Pinterest returned multiple entries; only single native-video Pins are supported.")

        if info.get("_type") in ("url", "url_transparent"):
            raise ExtractionError(
                "External embedded video Pins are not supported; only native Pinterest videos are supported."
            )

        extractor_key = str(info.get("extractor_key") or info.get("extractor") or "").strip().lower()
        if extractor_key and extractor_key != "pinterest":
            raise ExtractionError(
                "External embedded video Pins are not supported; resolved extractor is not Pinterest."
            )

        raw_id = info.get("id")
        if not ((isinstance(raw_id, str) or type(raw_id) is int) and str(raw_id) == pin_id):
            raise ExtractionError("Pinterest video Pin ID mismatch in yt-dlp metadata.")

        if info.get("is_live"):
            raise ExtractionError("Live streams are not supported for Pinterest Pins.")

        raw_formats = [f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")]
        if not raw_formats and info.get("url"):
            raw_formats = [
                {
                    "url": info["url"],
                    "ext": info.get("ext") or self._guess_ext(str(info["url"])) or "mp4",
                    "protocol": info.get("protocol") or "https",
                    "vcodec": info.get("vcodec"),
                    "acodec": info.get("acodec"),
                    "filesize": info.get("filesize"),
                    "http_headers": info.get("http_headers"),
                }
            ]

        if not raw_formats:
            raise ExtractionError(
                "No native Pinterest video streams found (refusing to fall back to cover image)."
            )

        validated: List[Dict[str, Any]] = []
        for fmt in raw_formats:
            fmt_url = fmt.get("url")
            if not isinstance(fmt_url, str) or fmt_url.startswith("ytdl:"):
                raise ExtractionError("Unsafe ytdl: or non-HTTP stream URL in Pinterest video formats.")
            self._require_pinimg_url(fmt_url)
            ext = (fmt.get("ext") or self._guess_ext(fmt_url) or "").lower().lstrip(".")
            path_ext = urlsplit(fmt_url).path.rsplit(".", 1)[-1].lower() if "." in urlsplit(fmt_url).path else ""
            if ext in self.IMAGE_EXTENSIONS or path_ext in self.IMAGE_EXTENSIONS:
                raise ExtractionError(
                    "Refusing to treat a Pinterest thumbnail/image format as a video stream."
                )
            validated.append(fmt)

        return validated

    def _choose_direct_format(
        self,
        info: Dict[str, Any],
        audio_only: bool,
        max_bytes: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        chosen = super()._choose_direct_format(info, audio_only=audio_only, max_bytes=max_bytes)
        if chosen is not None:
            return chosen
        if audio_only:
            formats = [f for f in (info.get("formats") or []) if isinstance(f, dict) and f.get("url")]
            has_adaptive = any(
                self._is_hls_format(f)
                or "dash" in str(f.get("protocol") or "").lower()
                or str(f.get("ext") or "").lower() == "mpd"
                for f in formats
            )
            if not has_adaptive:
                # Codec-less direct progressive MP4 (e.g. Pinterest V_720P): download hop-by-hop via
                # Fetcher and let cli.py extract the local audio track via FFmpeg without network I/O.
                direct_unknown = [
                    f for f in formats
                    if self._is_direct(f) and f.get("vcodec") is None and f.get("acodec") is None
                ]
                if direct_unknown:
                    direct_unknown.sort(
                        key=lambda f: (f.get("height") or 0, f.get("tbr") or 0, self._size(f)),
                        reverse=True,
                    )
                    return self._prefer_under_limit(direct_unknown, max_bytes)
        return None

    def _extract_native_video(
        self,
        canonical_url: str,
        pin_id: str,
        pin_dir: Dict[str, Any],
        item: _GalleryMediaItem,
        **kwargs,
    ) -> AssetPackage:
        try:
            import yt_dlp
        except ImportError:
            raise ExtractionError("yt-dlp is required for native Pinterest video extraction.") from None

        audio_only = bool(kwargs.get("audio_only", False))
        max_bytes = kwargs.get("max_bytes") or self.MAX_ASSET_BYTES
        validated_hls_urls: Set[str] = set()

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
            "noplaylist": True,
            "allowed_extractors": [r"^pinterest$"],
            "socket_timeout": 15,
            "retries": 0,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                self._install_ytdlp_urlopen_guard(
                    ydl, pin_id=pin_id, max_bytes=max_bytes, transfer_mode=False
                )
                with self._forbid_external_network_downloaders(ydl):
                    info = ydl.extract_info(canonical_url, download=False)
        except (AccessDeniedError, ExtractionError, FileTooLargeError):
            raise
        except Exception as exc:
            err_msg = str(exc)
            if self._is_access_or_challenge_error(err_msg) or self._looks_like_html(err_msg):
                raise AccessDeniedError(
                    "Pinterest video access denied, login required, challenge, or rate limit encountered; "
                    "no retry was attempted."
                ) from None
            if any(
                marker in err_msg.lower()
                for marker in ("not allowed", "unsupported url", "no suitable extractor")
            ):
                raise ExtractionError(
                    "External embedded media Pins are not supported; only native Pinterest videos are supported."
                ) from None
            raise ExtractionError("Failed to extract native Pinterest video metadata.") from None

        valid_formats = self._validate_ytdlp_video_info(info, pin_id)
        filtered_info = dict(info, formats=valid_formats)
        filtered_info.pop("url", None)

        chosen = self._choose_direct_format(filtered_info, audio_only=audio_only, max_bytes=max_bytes)
        if chosen is not None:
            stream_url = chosen["url"]
            if stream_url.startswith("ytdl:"):
                raise ExtractionError("Pinterest ytdl: manifest URL must not be downloaded over raw HTTP.")
            final_stream_url, probed_size = self._probe_pinimg_media(stream_url, expect_kind="video")
            raw_ext = chosen.get("ext")
            if raw_ext in (None, "", "unknown_video", "bin", "m3u8", "mpd"):
                raw_ext = None
            ext = (raw_ext or self._guess_ext(final_stream_url) or ("m4a" if audio_only else "mp4")).lower().lstrip(".")
            if ext in self.IMAGE_EXTENSIONS or ext in ("m3u8", "mpd"):
                raise ExtractionError("Invalid direct container extension for Pinterest native video.")
            asset_headers = self._asset_headers(filtered_info, chosen)
            expected_size = chosen.get("filesize") if type(chosen.get("filesize")) is int else probed_size
            primary_asset = TargetAsset(
                filename=f"content.{ext}",
                url=final_stream_url,
                file_type="primary",
                expected_size=expected_size,
                headers=asset_headers,
                download_strategy="http",
                download_options=dict(self.STRICT_PINIMG_HTTP_OPTIONS),
            )
        else:
            # HLS-only or split audio/video streams: fetch and line-validate only actual HLS
            # manifests (variants, segments, EXT-X-KEY/MAP/MEDIA) on HTTPS pinimg.com first;
            # non-HLS direct formats in the candidate pool are probed as binary video streams.
            manifest_urls: List[str] = []
            for fmt in valid_formats:
                fmt_url = fmt["url"]
                if self._is_hls_format(fmt):
                    if fmt_url not in manifest_urls:
                        manifest_urls.append(fmt_url)
                    if fmt_url not in validated_hls_urls:
                        self._validate_pinimg_hls_manifest(fmt_url, _visited=validated_hls_urls)
                else:
                    self._probe_pinimg_media(fmt_url, expect_kind="video")

            ext = self._native_audio_ext(filtered_info) if audio_only else "mp4"
            selector = "ba/b" if audio_only else "bv*+ba/b"
            options: Dict[str, Any] = {
                "source_url": canonical_url,
                "pin_id": pin_id,
                "format": selector,
                "manifest_urls": manifest_urls,
            }
            if not audio_only:
                options["merge_output_format"] = "mp4"
            asset_headers = self._asset_headers(filtered_info, {})
            for fmt in valid_formats:
                asset_headers = self._asset_headers({"http_headers": asset_headers}, fmt)
            primary_asset = TargetAsset(
                filename=f"content.{ext}",
                url=canonical_url,
                file_type="primary",
                expected_size=None,
                headers=asset_headers,
                download_strategy="ytdlp",
                download_options=options,
            )

        assets: List[TargetAsset] = [primary_asset]

        cover_candidates: List[str] = []
        if isinstance(info.get("thumbnail"), str) and info["thumbnail"]:
            cover_candidates.append(info["thumbnail"])
        for thumb in reversed(info.get("thumbnails") or []):
            if isinstance(thumb, dict) and isinstance(thumb.get("url"), str) and thumb["url"]:
                cover_candidates.append(thumb["url"])
        cover_url = next((u for u in cover_candidates if self._is_pinimg_https_url(u)), None)
        if cover_url:
            try:
                final_cover_url, _ = self._probe_pinimg_media(cover_url, expect_kind="image")
            except AccessDeniedError:
                raise
            except ExtractionError as exc:
                lower_exc = str(exc).lower()
                if any(marker in lower_exc for marker in ("redirect", "html", "unsafe")):
                    raise
                final_cover_url = None
            if final_cover_url:
                assets.append(
                    TargetAsset(
                        filename="cover.jpg",
                        url=final_cover_url,
                        file_type="cover",
                        headers={"User-Agent": "Mozilla/5.0"},
                        download_strategy="http",
                        download_options=dict(self.STRICT_PINIMG_HTTP_OPTIONS),
                    )
                )

        base_meta = self._clean_pin_metadata(pin_dir, canonical_url, pin_id)
        ytdlp_title = (info.get("title") or "").strip() if isinstance(info.get("title"), str) else ""
        title = (ytdlp_title[:80].strip() if ytdlp_title else "") or base_meta["title"]
        ytdlp_desc = info.get("description").strip() if isinstance(info.get("description"), str) else ""
        sidecar_text = base_meta["sidecar_text"] or ytdlp_desc

        author_name = base_meta["author"]["name"]
        if author_name == "Pinterest User" and isinstance(info.get("uploader"), str) and info["uploader"].strip():
            author_name = info["uploader"].strip()
        author_id = base_meta["author"]["id"]
        if not author_id and (isinstance(info.get("uploader_id"), str) or type(info.get("uploader_id")) is int):
            author_id = str(info["uploader_id"])

        duration = info.get("duration") if isinstance(info.get("duration"), (int, float)) and not isinstance(info.get("duration"), bool) else 0
        metrics = dict(base_meta["metrics"])
        metrics["duration_seconds"] = duration

        metadata: Dict[str, Any] = {
            "title": title,
            "original_url": canonical_url,
            "pin_id": pin_id,
            "media_type": "video",
            "author": {
                "id": author_id,
                "name": author_name,
            },
            "created_at": base_meta["created_at"] or (str(info.get("upload_date")) if info.get("upload_date") else ""),
            "metrics": metrics,
            "sidecar_text": sidecar_text,
            "extractor": "Pinterest",
            "download_strategy": primary_asset.download_strategy,
        }
        tags = [t for t in (info.get("tags") or []) if isinstance(t, str) and t.strip()]
        if tags:
            metadata["tags"] = tags

        # Public single-Pin extraction never stores or emits cookies.
        for asset in assets:
            asset.headers = public_headers(asset.headers)
            asset.cookie_jar = None
            asset.cookies = None

        return AssetPackage(
            platform="pinterest",
            title=title,
            original_url=canonical_url,
            assets=assets,
            metadata=metadata,
        )

    def extract(self, url: str, password: Optional[str] = None, **kwargs) -> AssetPackage:
        canonical_url, pin_id = self._resolve_canonical_pin(url)
        pin_dir, item = self._inspect_with_gallery_dl(canonical_url, pin_id)
        if item.kind == "image":
            return self._build_image_package(canonical_url, pin_id, pin_dir, item)
        if item.kind == "video":
            return self._extract_native_video(canonical_url, pin_id, pin_dir, item, **kwargs)
        raise ExtractionError("Unsupported Pinterest media kind.")

    def download_primary(
        self,
        asset: TargetAsset,
        dest_path: Path,
        max_bytes: int,
        progress_callback=None,
    ) -> Tuple[int, Path]:
        """Download native HLS/split-track Pinterest video with strict Pin, m3u8, and pinimg validation."""
        import yt_dlp

        options = asset.download_options or {}
        source_url = options.get("source_url") or asset.url
        try:
            canonical_url, pin_id = self._resolve_canonical_pin(source_url)
        except AccessDeniedError:
            raise
        except ExtractionError as exc:
            raise DownloadError(str(exc)) from None

        expected_pin_id = str(options.get("pin_id") or pin_id)
        if expected_pin_id != pin_id:
            raise DownloadError("Pinterest Pin ID mismatch in download options.")

        # Validate every declared HLS manifest line-by-line before launching yt-dlp transfer.
        visited_manifests: Set[str] = set()
        for m_url in options.get("manifest_urls") or []:
            try:
                self._validate_pinimg_hls_manifest(m_url, _visited=visited_manifests)
            except AccessDeniedError:
                raise
            except ExtractionError as exc:
                raise DownloadError(str(exc)) from None

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = dest_path.parent / f".da-ytdlp-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        def on_progress(status):
            if status.get("status") != "downloading":
                return
            downloaded = status.get("downloaded_bytes") or 0
            if downloaded > max_bytes:
                raise FileTooLargeError(
                    f"Download exceeded maximum size threshold ({max_bytes / (1024 * 1024):.1f}MB)"
                )
            if progress_callback:
                total = status.get("total_bytes") or status.get("total_bytes_estimate")
                progress_callback(downloaded, total)

        def enforce_pinterest_boundaries(info, *, incomplete=False):
            if (
                info.get("_type") in ("playlist", "multi_video", "url", "url_transparent")
                or "entries" in info
                or info.get("playlist_id") is not None
                or info.get("playlist") is not None
            ):
                raise DownloadError("Playlist or external embed download is not allowed for Pinterest Pins.")
            extractor_key = str(info.get("extractor_key") or info.get("extractor") or "").strip().lower()
            if extractor_key and extractor_key != "pinterest":
                raise DownloadError("External embedded video extractor is not allowed for Pinterest Pins.")
            raw_id = info.get("id")
            if raw_id is not None and str(raw_id) != pin_id:
                raise DownloadError("Pinterest Pin ID changed during video download.")
            selected = list(info.get("requested_formats") or [])
            if not selected and info.get("url"):
                selected = [info]
            for fmt in selected:
                fmt_url = fmt.get("url")
                if not self._is_pinimg_https_url(fmt_url):
                    raise DownloadError("Pinterest video download resolved outside allowed HTTPS pinimg.com hosts.")
                if self._is_hls_format(fmt) and fmt_url not in visited_manifests:
                    try:
                        self._validate_pinimg_hls_manifest(fmt_url, _visited=visited_manifests)
                    except AccessDeniedError:
                        raise
                    except ExtractionError as exc:
                        raise DownloadError(str(exc)) from None
            return None

        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "playlist_items": "1",
            "allowed_extractors": [r"^pinterest$"],
            "match_filter": enforce_pinterest_boundaries,
            "overwrites": True,
            "socket_timeout": 15,
            "retries": 0,
            "fragment_retries": 0,
            "skip_unavailable_fragments": False,
            "hls_prefer_native": True,
            "outtmpl": str(temp_dir / "media.%(ext)s"),
            "format": options.get("format") or "bv*+ba/b",
            "progress_hooks": [on_progress],
        }
        if options.get("merge_output_format"):
            ydl_opts["merge_output_format"] = options["merge_output_format"]
        headers = public_headers(asset.headers)
        if headers:
            ydl_opts["http_headers"] = headers

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                self._install_ytdlp_urlopen_guard(
                    ydl, pin_id=pin_id, max_bytes=max_bytes, transfer_mode=True
                )
                with self._forbid_external_network_downloaders(ydl):
                    ydl.download([canonical_url])

            produced = [
                path for path in temp_dir.iterdir()
                if path.is_file() and not path.name.endswith((".part", ".ytdl", ".temp"))
            ]
            if not produced:
                raise DownloadError("yt-dlp finished without producing a Pinterest video file.")
            media = max(produced, key=lambda path: path.stat().st_size)
            size = media.stat().st_size
            if size <= 0:
                raise DownloadError("yt-dlp produced an empty Pinterest video file.")
            if size > max_bytes:
                raise FileTooLargeError(
                    f"Download exceeded maximum size threshold ({max_bytes / (1024 * 1024):.1f}MB)"
                )
            final_path = dest_path
            if media.suffix and media.suffix.lower() != dest_path.suffix.lower():
                final_path = dest_path.with_suffix(media.suffix.lower())
                if final_path.exists():
                    final_path = dest_path.with_name(
                        f"{dest_path.stem}-{uuid.uuid4().hex[:8]}{media.suffix.lower()}"
                    )
            os.link(media, final_path)
            media.unlink()
            return final_path.stat().st_size, final_path
        except (FileTooLargeError, DownloadError, AccessDeniedError, ExtractionError):
            raise
        except Exception as exc:
            err_msg = str(exc)
            if self._is_access_or_challenge_error(err_msg) or self._looks_like_html(err_msg):
                raise AccessDeniedError(
                    "Pinterest video download blocked by authentication, challenge, or rate limit; "
                    "no retry was attempted."
                ) from None
            raise DownloadError("Pinterest native video download failed.") from None
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
