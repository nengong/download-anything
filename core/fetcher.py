"""
Resilient Streaming Download Engine with Range Support, Size Guards, and Curl Failover
"""
import subprocess
import time
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Callable, Dict, Tuple
from urllib.parse import urljoin, urlsplit
import requests

from core.exceptions import AccessDeniedError, DownloadError, FileTooLargeError
from core.url_policy import is_http_url, require_http_url

DEFAULT_MAX_BYTES = 500 * 1024 * 1024  # 500 MB
DEFAULT_CHUNK_SIZE = 65536            # 64 KB
DEFAULT_INACTIVITY_TIMEOUT = 30       # seconds

HTTP_TRANSFER_POLICY_KEYS = (
    "allowed_domains",
    "https_only",
    "max_redirects",
    "max_retries",
    "allow_curl_fallback",
    "fail_fast_statuses",
    "reject_html",
)


class _TransferPolicyAbort(DownloadError):
    """Non-retryable transfer policy violation (redirect allowlist, protocol downgrade, etc.)."""


@dataclass
class FetcherOptions:
    max_bytes: int = DEFAULT_MAX_BYTES
    chunk_size: int = DEFAULT_CHUNK_SIZE
    inactivity_timeout: int = DEFAULT_INACTIVITY_TIMEOUT
    max_retries: int = 3
    headers: Optional[Dict[str, str]] = None


class Fetcher:
    """Robust streaming download engine preventing premature cutoffs and memory bloat."""

    def __init__(self, options: Optional[FetcherOptions] = None):
        self.options = options or FetcherOptions()

    def _validate_size(self, path: Path, expected_size: Optional[int] = None) -> int:
        size = path.stat().st_size
        if size > self.options.max_bytes:
            path.unlink(missing_ok=True)
            raise FileTooLargeError("Download exceeded maximum size threshold")
        if size == 0 or (expected_size is not None and size != expected_size):
            raise DownloadError(f"Incomplete download: expected {expected_size} bytes, got {size}")
        return size

    @staticmethod
    def _matches_transfer_url_policy(
        candidate_url: str,
        allowed_domains: Optional[Tuple[str, ...]],
        https_only: bool,
    ) -> bool:
        domains = tuple(allowed_domains or ())
        if not is_http_url(candidate_url, domains, https_only=https_only):
            return False
        parsed = urlsplit(candidate_url)
        if parsed.fragment or (parsed.hostname or "").endswith("."):
            return False
        return True

    _URL_IN_TEXT_REGEX = re.compile(r"https?://[^\s\"'<>]+")
    _REL_PATH_QUERY_REGEX = re.compile(r"(^|[\s\"'(:])(/[A-Za-z0-9._~/%+-]*)\?[^\s\"'<>)]+")

    @classmethod
    def _redact_url_in_text(cls, text: str) -> str:
        """Strip userinfo, query parameters, and fragments from full and relative URLs in errors."""
        def _clean_match(match: re.Match) -> str:
            raw = match.group(0)
            trailing = ""
            while raw and raw[-1] in ".,;:)]}":
                trailing = raw[-1] + trailing
                raw = raw[:-1]
            try:
                parsed = urlsplit(raw)
                host = parsed.hostname or ""
                if not host:
                    return "[redacted-url]" + trailing
                try:
                    port = f":{parsed.port}" if parsed.port else ""
                except ValueError:
                    port = ""
                return f"{parsed.scheme}://{host}{port}{parsed.path}" + trailing
            except ValueError:
                return "[redacted-url]" + trailing

        redacted = cls._URL_IN_TEXT_REGEX.sub(_clean_match, text or "")
        return cls._REL_PATH_QUERY_REGEX.sub(r"\1\2", redacted)

    @staticmethod
    def _looks_like_html_bytes(chunk: bytes) -> bool:
        sample = (chunk or b"").lstrip()[:512].lower()
        return sample.startswith((b"<!doctype html", b"<html")) or b"<html" in sample

    def _open_hop_validated_response(
        self,
        initial_url: str,
        origin_url: str,
        attempt_headers: Dict[str, str],
        cookie_jar,
        *,
        allowed_domains: Optional[Tuple[str, ...]],
        https_only: bool,
        max_redirects: int,
        fail_fast_statuses: Tuple[int, ...],
    ) -> requests.Response:
        hop_url = initial_url
        for hop in range(max_redirects + 1):
            hop_headers = dict(attempt_headers)
            if hop > 0 or hop_url != origin_url:
                for key in list(hop_headers):
                    if key.lower() in {"cookie", "authorization", "proxy-authorization"}:
                        del hop_headers[key]

            resp = requests.get(
                hop_url,
                headers=hop_headers,
                stream=True,
                timeout=(15, self.options.inactivity_timeout),
                allow_redirects=False,
                **({"cookies": cookie_jar} if cookie_jar is not None and hop == 0 and hop_url == origin_url else {}),
            )

            status = resp.status_code
            if status in fail_fast_statuses:
                resp.close()
                raise AccessDeniedError(
                    f"Media transfer denied or rate-limited (HTTP {status}); aborted immediately without retry."
                )

            if status in (301, 302, 303, 307, 308):
                location = (resp.headers.get("Location") or "").strip()
                resp.close()
                if not location:
                    raise _TransferPolicyAbort("Media transfer redirect is missing Location header.")
                next_url = urljoin(hop_url, location)
                lower_next = next_url.lower()
                if any(tok in lower_next for tok in ("/login", "login?", "/auth", "challenge", "captcha")):
                    raise AccessDeniedError(
                        "Media transfer redirected to login wall or challenge; aborted immediately."
                    )
                if not self._matches_transfer_url_policy(next_url, allowed_domains, https_only):
                    raise _TransferPolicyAbort(
                        "Blocked cross-domain or non-HTTPS redirect during media transfer."
                    )
                if hop >= max_redirects:
                    raise _TransferPolicyAbort(
                        "Exceeded maximum allowed redirect hops during media transfer."
                    )
                hop_url = next_url
                continue

            return resp

        raise _TransferPolicyAbort("Exceeded maximum allowed redirect hops during media transfer.")

    def _consume_response_stream(
        self,
        resp: requests.Response,
        part_path: Path,
        dest_path: Path,
        existing_bytes: int,
        expected_size: Optional[int],
        progress_callback: Optional[Callable[[int, Optional[int]], None]],
        *,
        fail_fast_statuses: Tuple[int, ...] = (),
        reject_html: bool = False,
    ) -> Optional[int]:
        if resp.status_code in fail_fast_statuses:
            part_path.unlink(missing_ok=True)
            raise AccessDeniedError(
                f"Media transfer denied or rate-limited (HTTP {resp.status_code}); aborted immediately without retry."
            )

        if resp.status_code == 416:
            match = re.fullmatch(r"bytes \*/(\d+)", resp.headers.get("Content-Range", ""))
            if match and part_path.exists() and part_path.stat().st_size == int(match[1]):
                size = self._validate_size(part_path, expected_size or int(match[1]))
                part_path.replace(dest_path)
                return size
            part_path.unlink(missing_ok=True)
            raise DownloadError("Range response does not prove the partial file is complete")

        try:
            resp.raise_for_status()
        except requests.HTTPError as http_err:
            raise DownloadError(self._redact_url_in_text(str(http_err))) from None

        base_ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if reject_html and base_ct in ("text/html", "application/xhtml+xml"):
            part_path.unlink(missing_ok=True)
            raise AccessDeniedError(
                "Media transfer returned an HTML login/challenge page instead of binary media."
            )

        # Determine remote total size
        remote_len = None
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.isdigit():
            cl = int(content_length)
            if resp.status_code == 206:  # Partial Content
                remote_len = existing_bytes + cl
            else:
                remote_len = cl
                existing_bytes = 0

        if resp.status_code == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("Content-Range", ""))
            if not match or int(match[1]) != existing_bytes:
                part_path.unlink(missing_ok=True)
                raise DownloadError("Invalid Content-Range for resumed download")
            start, end, remote_len = map(int, match.groups())
            if end < start or end >= remote_len or (content_length and int(content_length) != end - start + 1):
                raise DownloadError("Inconsistent Content-Range length")

        total_expected = remote_len or expected_size

        # Enforce pre-download size guard
        if total_expected and total_expected > self.options.max_bytes:
            if part_path.exists():
                part_path.unlink(missing_ok=True)
            raise FileTooLargeError(
                f"Asset size ({total_expected / (1024*1024):.1f}MB) exceeds "
                f"maximum allowed limit ({self.options.max_bytes / (1024*1024):.1f}MB)"
            )

        # Stream write to part file
        mode = "ab" if existing_bytes > 0 and resp.status_code == 206 else "wb"
        current_bytes = existing_bytes if mode == "ab" else 0
        checked_first_chunk = not reject_html or base_ct.startswith(("image/", "video/", "audio/"))

        with open(part_path, mode) as f:
            for chunk in resp.iter_content(chunk_size=self.options.chunk_size):
                if not chunk:
                    continue
                if not checked_first_chunk:
                    checked_first_chunk = True
                    if current_bytes == 0 and self._looks_like_html_bytes(chunk):
                        f.close()
                        part_path.unlink(missing_ok=True)
                        raise AccessDeniedError(
                            "Media transfer returned an HTML login/challenge payload instead of binary media."
                        )
                f.write(chunk)
                current_bytes += len(chunk)

                # Enforce live download size guard
                if current_bytes > self.options.max_bytes:
                    f.flush()
                    part_path.unlink(missing_ok=True)
                    raise FileTooLargeError(
                        f"Download exceeded maximum size threshold "
                        f"({self.options.max_bytes / (1024*1024):.1f}MB)"
                    )

                if progress_callback:
                    progress_callback(current_bytes, total_expected)

        # Completed stream successfully
        if part_path.exists() and part_path.stat().st_size > 0:
            size = self._validate_size(part_path, total_expected)
            if expected_size is not None:
                self._validate_size(part_path, expected_size)
            part_path.replace(dest_path)
            return size
        return None

    def download(
        self,
        url: str,
        dest_path: Path,
        headers: Optional[Dict[str, str]] = None,
        expected_size: Optional[int] = None,
        progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
        cookie_jar=None,
        local_source: Optional[Path] = None,
        *,
        allowed_domains: Optional[Tuple[str, ...]] = None,
        https_only: bool = False,
        max_redirects: Optional[int] = None,
        max_retries: Optional[int] = None,
        allow_curl_fallback: bool = True,
        fail_fast_statuses: Tuple[int, ...] = (),
        reject_html: bool = False,
    ) -> int:
        """
        Download remote stream to dest_path with resume support, size guard,
        and automatic curl failover for tough CDN endpoints.
        Supports data: and file: URIs seamlessly.
        Returns total bytes downloaded.
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if expected_size is not None and expected_size <= 0:
            expected_size = None

        # Handle data: URI directly
        if url.startswith("data:"):
            import base64
            import urllib.parse
            header, encoded = url.split(",", 1) if "," in url else ("", "")
            if ";base64" in header:
                content = base64.b64decode(encoded)
            else:
                content = urllib.parse.unquote_to_bytes(encoded)
            if len(content) > self.options.max_bytes:
                raise FileTooLargeError(
                    f"Asset size ({len(content) / (1024*1024):.1f}MB) exceeds "
                    f"maximum allowed limit ({self.options.max_bytes / (1024*1024):.1f}MB)"
                )
            dest_path.write_bytes(content)
            self._validate_size(dest_path, expected_size)
            if progress_callback:
                progress_callback(len(content), len(content))
            return len(content)

        # Handle file: URI directly
        if url.startswith("file://"):
            import shutil
            import urllib.request
            # urlparse / url2pathname handles file:///path
            parsed_path = urllib.request.url2pathname(url[7:])
            local_src = Path(parsed_path)
            if local_source is None or local_src.resolve() != Path(local_source).resolve():
                raise DownloadError("Local file access requires an explicit local source")
            if not local_src.is_file():
                raise DownloadError("Local source file is missing or is not a regular file")
            if local_src.exists() and local_src.stat().st_size > self.options.max_bytes:
                raise FileTooLargeError(
                    f"Asset size ({local_src.stat().st_size / (1024*1024):.1f}MB) exceeds "
                    f"maximum allowed limit ({self.options.max_bytes / (1024*1024):.1f}MB)"
                )
            if local_src != dest_path and local_src.exists():
                shutil.copy2(local_src, dest_path)
            content_len = dest_path.stat().st_size if dest_path.exists() else 0
            self._validate_size(dest_path, expected_size)
            if content_len > self.options.max_bytes:
                raise FileTooLargeError(
                    f"Asset size ({content_len / (1024*1024):.1f}MB) exceeds "
                    f"maximum allowed limit ({self.options.max_bytes / (1024*1024):.1f}MB)"
                )
            if progress_callback:
                progress_callback(content_len, content_len)
            return content_len

        require_http_url(url)
        strict_hops = bool(allowed_domains or https_only or max_redirects is not None)
        if (allowed_domains or https_only) and not self._matches_transfer_url_policy(
            url, allowed_domains, https_only
        ):
            raise DownloadError("Remote asset URL violates HTTPS or domain allowlist policy.")

        part_path = dest_path.with_suffix(dest_path.suffix + ".part")

        req_headers = {
            "Accept-Encoding": "identity",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
        }
        if self.options.headers:
            req_headers.update(self.options.headers)
        if headers:
            req_headers.update(headers)

        attempt_count = self.options.max_retries if max_retries is None else max(0, int(max_retries))
        hop_limit = 5 if max_redirects is None else max(0, int(max_redirects))

        # Attempt download with requests first
        active_url = url
        last_error = None
        for attempt in range(1, attempt_count + 1):
            try:
                if part_path.exists():
                    existing_bytes = part_path.stat().st_size
                    if existing_bytes > self.options.max_bytes:
                        part_path.unlink(missing_ok=True)
                        existing_bytes = 0
                else:
                    existing_bytes = 0

                attempt_headers = dict(req_headers)
                if active_url != url:
                    for key in list(attempt_headers):
                        if key.lower() in {"cookie", "authorization", "proxy-authorization"}:
                            del attempt_headers[key]
                if existing_bytes > 0:
                    attempt_headers["Range"] = f"bytes={existing_bytes}-"

                if strict_hops:
                    resp = self._open_hop_validated_response(
                        active_url,
                        url,
                        attempt_headers,
                        cookie_jar,
                        allowed_domains=allowed_domains,
                        https_only=https_only,
                        max_redirects=hop_limit,
                        fail_fast_statuses=tuple(fail_fast_statuses),
                    )
                    try:
                        saved = self._consume_response_stream(
                            resp,
                            part_path,
                            dest_path,
                            existing_bytes,
                            expected_size,
                            progress_callback,
                            fail_fast_statuses=tuple(fail_fast_statuses),
                            reject_html=reject_html,
                        )
                        if saved is not None:
                            return saved
                    finally:
                        resp.close()
                else:
                    with requests.get(
                        active_url,
                        headers=attempt_headers,
                        stream=True,
                        timeout=(15, self.options.inactivity_timeout),
                        allow_redirects=True,
                        **({"cookies": cookie_jar} if cookie_jar is not None and active_url == url else {}),
                    ) as resp:
                        saved = self._consume_response_stream(
                            resp,
                            part_path,
                            dest_path,
                            existing_bytes,
                            expected_size,
                            progress_callback,
                            fail_fast_statuses=tuple(fail_fast_statuses),
                            reject_html=reject_html,
                        )
                        if saved is not None:
                            return saved

            except (FileTooLargeError, AccessDeniedError, _TransferPolicyAbort):
                part_path.unlink(missing_ok=True)
                raise
            except Exception as e:
                last_error = e
                if not strict_hops:
                    # Check for domestic mirror failover when foreign link times out
                    try:
                        from core.mirror_router import MirrorRouter
                        candidate_mirrors = MirrorRouter.get_mirrors(url)
                        if candidate_mirrors and attempt <= len(candidate_mirrors):
                            active_url = candidate_mirrors[attempt - 1]
                            if part_path.exists():
                                part_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                if attempt < attempt_count or allow_curl_fallback:
                    time.sleep(1.0 * attempt)

        # 2. Seamless failover to native curl if requests struggled (when permitted by policy)
        if allow_curl_fallback:
            curl_success = self._download_via_curl(
                url, part_path, dest_path, req_headers, progress_callback, expected_size,
                cookie_jar=cookie_jar,
            )
            if curl_success:
                return dest_path.stat().st_size

        # Retries exhausted
        if part_path.exists() and part_path.stat().st_size == 0:
            part_path.unlink(missing_ok=True)
        redacted_err = self._redact_url_in_text(str(last_error)) if last_error is not None else "None"
        raise DownloadError(f"Download failed after {attempt_count} attempts: {redacted_err}")

    def _download_via_curl(
        self,
        url: str,
        part_path: Path,
        dest_path: Path,
        headers: Dict[str, str],
        progress_callback: Optional[Callable[[int, Optional[int]], None]] = None,
        expected_size: Optional[int] = None,
        cookie_jar=None,
    ) -> bool:
        """Secondary transfer engine using curl with auto-resume and HTTP/1.1+HTTP/2."""
        cookie_file = None
        try:
            cmd = ["curl", "-C", "-", "-fsSL", "--connect-timeout", "15",
                   "--proto", "=http,https", "--proto-redir", "=http,https",
                   "--speed-time", str(self.options.inactivity_timeout), "--speed-limit", "1",
                   "--max-filesize", str(self.options.max_bytes)]
            for k, v in headers.items():
                if k.lower() == "referer":
                    cmd.extend(["-e", v])
                elif k.lower() == "user-agent":
                    cmd.extend(["-A", v])
                else:
                    cmd.extend(["-H", f"{k}: {v}"])
            if cookie_jar is not None:
                import tempfile
                from http.cookiejar import MozillaCookieJar
                with tempfile.NamedTemporaryFile(prefix="da-cookies-", delete=False) as tmp:
                    cookie_file = Path(tmp.name)
                scoped = MozillaCookieJar(str(cookie_file))
                from core.url_policy import copy_cookies
                copy_cookies(cookie_jar, scoped)
                scoped.save(ignore_discard=True, ignore_expires=False)
                cmd.extend(["--cookie", str(cookie_file)])
            cmd.extend([url, "-o", str(part_path)])

            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while proc.poll() is None:
                if part_path.exists():
                    cur_size = part_path.stat().st_size
                    if cur_size > self.options.max_bytes:
                        proc.kill()
                        proc.wait()
                        part_path.unlink(missing_ok=True)
                        raise FileTooLargeError(f"Download exceeded {self.options.max_bytes / (1024*1024):.1f}MB")
                    if progress_callback:
                        progress_callback(cur_size, None)
                time.sleep(0.5)

            if proc.returncode == 63:
                part_path.unlink(missing_ok=True)
                raise FileTooLargeError("curl rejected a download exceeding the size limit")
            if proc.returncode == 0 and part_path.exists():
                self._validate_size(part_path, expected_size)
                part_path.replace(dest_path)
                return True
        except FileTooLargeError:
            raise
        except Exception:
            pass
        finally:
            if cookie_file is not None:
                cookie_file.unlink(missing_ok=True)
        return False
