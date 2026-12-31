"""
Unit Tests for Resilient Streaming Fetcher
"""
import pytest
import requests
from core.fetcher import Fetcher, FetcherOptions
from core.exceptions import DownloadError, FileTooLargeError

def test_fetcher_pre_download_size_guard(tmp_path, monkeypatch):
    fetcher = Fetcher(FetcherOptions(max_bytes=1000))
    dest = tmp_path / "large.bin"

    class FakeResponse:
        status_code = 200
        headers = {"Content-Length": "2000"}
        def raise_for_status(self): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def iter_content(self, chunk_size=65536):
            yield b"x" * 2000

    monkeypatch.setattr("requests.get", lambda *args, **kwargs: FakeResponse())

    with pytest.raises(FileTooLargeError) as exc_info:
        fetcher.download("https://example.com/test", dest)

    assert "exceeds maximum allowed limit" in str(exc_info.value)
    assert not dest.exists()


def test_fetcher_data_uri_size_guard(tmp_path):
    fetcher = Fetcher(FetcherOptions(max_bytes=10))
    dest = tmp_path / "large.txt"
    with pytest.raises(FileTooLargeError, match="exceeds maximum allowed limit"):
        fetcher.download("data:text/plain,12345678901", dest)
    assert not dest.exists()


def test_fetcher_file_uri_size_guard(tmp_path):
    fetcher = Fetcher(FetcherOptions(max_bytes=10))
    source = tmp_path / "source.txt"
    source.write_bytes(b"x" * 11)
    dest = tmp_path / "dest.txt"
    with pytest.raises(FileTooLargeError, match="exceeds maximum allowed limit"):
        fetcher.download(source.as_uri(), dest, local_source=source)
    assert not dest.exists()
    assert source.read_bytes() == b"x" * 11


def _http_resp(url: str, status: int, body: bytes = b"", headers: dict = None) -> requests.Response:
    r = requests.Response()
    r.url = url
    r.status_code = status
    r._content = body
    r._content_consumed = True
    if body and status == 200:
        r.headers["Content-Length"] = str(len(body))
    for k, v in (headers or {}).items():
        r.headers[k] = v
    return r


def test_fetcher_416_invalid_part_resets_range_offset_on_retry(tmp_path, monkeypatch):
    part = tmp_path / "asset.bin.part"
    dest = tmp_path / "asset.bin"
    part.write_bytes(b"bad")  # 3 stale bytes

    seen_ranges = []
    payload = b"0123456789"

    def fake_get(url, **kwargs):
        hdrs = kwargs.get("headers") or {}
        seen_ranges.append(hdrs.get("Range"))
        if len(seen_ranges) == 1:
            return _http_resp(url, 416, headers={"Content-Range": "bytes */10"})
        return _http_resp(url, 200, body=payload)

    monkeypatch.setattr("core.fetcher.requests.get", fake_get)
    monkeypatch.setattr("core.fetcher.time.sleep", lambda *_a: None)

    size = Fetcher(FetcherOptions(max_retries=2)).download("https://example.com/asset.bin", dest)
    assert size == len(payload)
    assert dest.read_bytes() == payload
    assert seen_ranges == ["bytes=3-", None]


def test_fetcher_206_invalid_content_range_resets_offset_on_retry(tmp_path, monkeypatch):
    part = tmp_path / "asset.bin.part"
    dest = tmp_path / "asset.bin"
    part.write_bytes(b"bad")  # 3 stale bytes

    seen_ranges = []
    payload = b"0123456789"

    def fake_get(url, **kwargs):
        hdrs = kwargs.get("headers") or {}
        seen_ranges.append(hdrs.get("Range"))
        if len(seen_ranges) == 1:
            return _http_resp(url, 206, body=b"01234", headers={"Content-Range": "bytes 0-4/10", "Content-Length": "5"})
        return _http_resp(url, 200, body=payload)

    monkeypatch.setattr("core.fetcher.requests.get", fake_get)
    monkeypatch.setattr("core.fetcher.time.sleep", lambda *_a: None)

    size = Fetcher(FetcherOptions(max_retries=2)).download("https://example.com/asset.bin", dest)
    assert size == len(payload)
    assert dest.read_bytes() == payload
    assert seen_ranges == ["bytes=3-", None]


def test_fetcher_http_error_redacts_signed_query_params(tmp_path, monkeypatch):
    secret_sig = "SUPER_SECRET_SIGNATURE_999"
    secret_tok = "HIDDEN_TOKEN_777"
    signed_url = f"https://cdn.example.com/media/clip.mp4?X-Amz-Signature={secret_sig}&token={secret_tok}#frag"

    monkeypatch.setattr(
        "core.fetcher.requests.get",
        lambda u, **kw: _http_resp(u, 404, body=b"not found"),
    )
    monkeypatch.setattr("core.fetcher.time.sleep", lambda *_a: None)

    fetcher = Fetcher(FetcherOptions(max_retries=1))
    with pytest.raises(DownloadError) as exc_info:
        fetcher.download(signed_url, tmp_path / "clip.mp4", allow_curl_fallback=False)

    msg = str(exc_info.value)
    assert "404" in msg
    assert "https://cdn.example.com/media/clip.mp4" in msg
    assert secret_sig not in msg
    assert secret_tok not in msg
    assert "frag" not in msg


def test_fetcher_connection_error_redacts_relative_path_query_params(tmp_path, monkeypatch):
    rel_sig = "REL_PATH_SECRET_SIG_555"
    rel_tok = "REL_PATH_TOKEN_666"
    urllib3_style_err = requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='v1.pinimg.com', port=443): Max retries exceeded with url: "
        f"/videos/mc/720p/clip.mp4?X-Amz-Signature={rel_sig}&token={rel_tok}#secret_frag "
        "(Caused by NewConnectionError(': Failed to establish a new connection'))"
    )

    def raise_conn_err(*_a, **_kw):
        raise urllib3_style_err

    monkeypatch.setattr("core.fetcher.requests.get", raise_conn_err)
    monkeypatch.setattr("core.fetcher.time.sleep", lambda *_a: None)

    fetcher = Fetcher(FetcherOptions(max_retries=1))
    with pytest.raises(DownloadError) as exc_info:
        fetcher.download("https://v1.pinimg.com/videos/mc/720p/clip.mp4", tmp_path / "clip.mp4", allow_curl_fallback=False)

    msg = str(exc_info.value)
    assert "/videos/mc/720p/clip.mp4" in msg
    assert rel_sig not in msg
    assert rel_tok not in msg
    assert "secret_frag" not in msg
