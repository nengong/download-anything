"""
Pinterest Public Single-Pin Image and Native Video Extractor Driver
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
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
    search pages, and pin.it short links) are explicitly claimed and rejected
    with clear scope guidance so they never fall through to YtDlpFallbackDriver.
    """

    name = "pinterest"
    category = "social"

    MAX_GALLERY_STDOUT_BYTES = 2 * 1024 * 1024
    GALLERY_TIMEOUT_SECONDS = 45
    MAX_REDIRECT_HOPS = 5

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

    IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
    VIDEO_EXTENSIONS = {"mp4", "m3u8", "mov", "m4v", "webm"}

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

    def can_handle(self, url: str) -> bool:
        clean = (url or "").strip()
        return is_http_url(clean, self.PINTEREST_DOMAINS + self.SHORTLINK_DOMAINS)

    @classmethod
    def _is_pinimg_https_url(cls, url: Any) -> bool:
        if not is_http_url(url, cls.PINIMG_DOMAINS, https_only=True):
            return False
        parsed = urlsplit(url)
        return not parsed.fragment

    @classmethod
    def _require_pinimg_url(cls, url: Any) -> str:
        if not cls._is_pinimg_https_url(url):
            raise ExtractionError("Unsafe Pinterest media URL: must use HTTPS on a valid pinimg.com host.")
        return url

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
        clean = (url or "").strip()
        if not is_http_url(clean, self.PINTEREST_DOMAINS + self.SHORTLINK_DOMAINS):
            raise ExtractionError(
                "Invalid or disallowed Pinterest URL: spoofed domains, embedded credentials, "
                "and non-standard ports are rejected."
            )

        parsed = urlsplit(clean)
        host = (parsed.hostname or "").lower()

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
                    f"Unsupported Pinterest subdomain '{host}'; provide a canonical public "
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

    def _probe_pinimg_media(self, media_url: str, *, expect_kind: str) -> Tuple[str, Optional[int]]:
        """Validate pinimg.com HTTPS media URL, redirects, HTTP status, and non-HTML response."""
        current_url = self._require_pinimg_url(media_url)
        session = requests.Session()
        session.cookies.clear()
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept-Encoding": "identity",
        }
        try:
            for hop in range(self.MAX_REDIRECT_HOPS + 1):
                try:
                    resp = session.get(
                        current_url,
                        headers=headers,
                        stream=True,
                        allow_redirects=False,
                        timeout=(10, 15),
                    )
                except requests.RequestException:
                    raise ExtractionError(
                        "Failed to verify Pinterest media stream; no retry was attempted."
                    ) from None

                try:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = (resp.headers.get("Location") or "").strip()
                        if not location:
                            raise ExtractionError("Pinterest media redirect is missing Location header.")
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
                        raise AccessDeniedError(
                            f"Pinterest media access denied or rate-limited (HTTP {status}); no retry was attempted."
                        )
                    if status >= 400:
                        raise ExtractionError(
                            f"Pinterest media request failed with HTTP {status}; no retry was attempted."
                        )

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
                            status == 200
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

        raise ExtractionError("Pinterest media exceeded maximum allowed redirect hops.")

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
    def _validate_pin_record(cls, data: Dict[str, Any], pin_id: str) -> None:
        raw_id = data.get("id")
        if not ((isinstance(raw_id, str) or type(raw_id) is int) and str(raw_id) == pin_id):
            raise ExtractionError("Pinterest Pin ID mismatch in gallery-dl metadata.")

        embed = data.get("embed")
        if isinstance(embed, dict) and embed.get("src"):
            if not cls._is_pinimg_https_url(embed["src"]):
                raise ExtractionError(
                    "External embedded media Pins are not supported; only native Pinterest "
                    "images and videos are supported."
                )

        if data.get("is_video") is True and not data.get("videos") and not cls._has_story_video(data):
            raise ExtractionError(
                "Pin is marked as video without native Pinterest video streams; "
                "refusing to treat cover image as video."
            )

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
        )
        return AssetPackage(
            platform="pinterest",
            title=metadata["title"],
            original_url=canonical_url,
            assets=[primary],
            metadata=metadata,
        )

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

    def _extract_native_video(
        self,
        canonical_url: str,
        pin_id: str,
        pin_dir: Dict[str, Any],
        **kwargs,
    ) -> AssetPackage:
        try:
            import yt_dlp
        except ImportError:
            raise ExtractionError("yt-dlp is required for native Pinterest video extraction.") from None

        audio_only = bool(kwargs.get("audio_only", False))
        max_bytes = kwargs.get("max_bytes") or self.MAX_ASSET_BYTES
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
            "noplaylist": True,
            "socket_timeout": 15,
            "retries": 0,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(canonical_url, download=False)
        except Exception as exc:
            err_msg = str(exc)
            if self._is_access_or_challenge_error(err_msg) or self._looks_like_html(err_msg):
                raise AccessDeniedError(
                    "Pinterest video access denied, login required, challenge, or rate limit encountered; "
                    "no retry was attempted."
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
            )
        else:
            # HLS-only or split audio/video streams: probe manifest on pinimg.com first,
            # then let download_primary re-resolve on canonical_url via yt-dlp.
            first_manifest_url = valid_formats[0]["url"]
            self._probe_pinimg_media(first_manifest_url, expect_kind="hls")
            ext = self._native_audio_ext(filtered_info) if audio_only else "mp4"
            selector = "ba/b" if audio_only else "bv*+ba/b"
            options: Dict[str, Any] = {
                "source_url": canonical_url,
                "pin_id": pin_id,
                "format": selector,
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
            return self._extract_native_video(canonical_url, pin_id, pin_dir, **kwargs)
        raise ExtractionError(f"Unsupported Pinterest media kind: {item.kind}")

    def download_primary(
        self,
        asset: TargetAsset,
        dest_path: Path,
        max_bytes: int,
        progress_callback=None,
    ) -> Tuple[int, Path]:
        """Download native HLS/split-track Pinterest video with strict Pin & pinimg validation."""
        import yt_dlp

        options = asset.download_options or {}
        source_url = options.get("source_url") or asset.url
        canonical_url, pin_id = self._resolve_canonical_pin(source_url)
        expected_pin_id = str(options.get("pin_id") or pin_id)
        if expected_pin_id != pin_id:
            raise DownloadError("Pinterest Pin ID mismatch in download options.")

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
            return None

        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "playlist_items": "1",
            "match_filter": enforce_pinterest_boundaries,
            "overwrites": True,
            "socket_timeout": 15,
            "retries": 0,
            "fragment_retries": 0,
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
        except (FileTooLargeError, DownloadError, AccessDeniedError):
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
