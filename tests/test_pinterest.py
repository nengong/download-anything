"""
Offline Unit & Integration Tests for Pinterest Public Single-Pin Driver
All fixtures are synthetic/sanitized; no live network requests are performed.
"""
from http.cookiejar import Cookie, CookieJar
import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from click.testing import CliRunner
from PIL import Image
import pytest
import requests

from cli import main, process_download
from core.exceptions import AccessDeniedError, DownloadError, ExtractionError
from core.index_db import AssetIndexDB
from core.router import Router
from core.verifier import Verifier
from drivers import get_default_drivers
from drivers.base import TargetAsset
from drivers.social.pinterest import PinterestDriver


PIN_IMAGE_ID = "858146903966145189"
PIN_IMAGE_URL = f"https://www.pinterest.com/pin/{PIN_IMAGE_ID}/"
SAMPLE_IMAGE_CDN = "https://i.pinimg.com/originals/aa/bb/cc/aabbcc112233.jpg"

PIN_VIDEO_ID = "664281013778109217"
PIN_VIDEO_URL = f"https://www.pinterest.com/pin/{PIN_VIDEO_ID}/"
SAMPLE_HLS_CDN = "https://v1.pinimg.com/videos/iht/hls/11/22/33/112233abcdef.m3u8"
SAMPLE_MP4_CDN = "https://v1.pinimg.com/videos/mc/720p/11/22/33/112233abcdef.mp4"
SAMPLE_COVER_CDN = "https://i.pinimg.com/originals/11/22/33/112233cover.jpg"


@pytest.fixture(autouse=True)
def isolate_pinterest_delivery(monkeypatch, tmp_path):
    monkeypatch.setattr(AssetIndexDB, "DB_DIR", tmp_path / "index")
    monkeypatch.setattr(AssetIndexDB, "DB_PATH", tmp_path / "index/index.db")
    for name in ("OBSIDIAN_VAULT_PATH", "DA_VAULT_PATH", "DA_OUTPUT_DIR", "NOTION_API_KEY", "NOTION_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 36), color=(40, 120, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_response(
    url: str,
    payload: bytes = b"",
    *,
    status: int = 200,
    content_type: str = "image/jpeg",
    headers: dict = None,
) -> requests.Response:
    resp = requests.Response()
    resp.url = url
    resp.status_code = status
    resp.encoding = "utf-8"
    resp._content = payload
    resp._content_consumed = True
    resp.headers["Content-Type"] = content_type
    if payload and status == 200:
        resp.headers["Content-Length"] = str(len(payload))
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _image_gallery_messages(pin_id: str = PIN_IMAGE_ID, media_url: str = SAMPLE_IMAGE_CDN, ext: str = "jpg"):
    pin_meta = {
        "id": pin_id,
        "count": 1,
        "title": "Minimalist Poster Study",
        "description": "Sanitized public single-image Pin description.",
        "created_at": "Thu, 01 Jan 2026 00:00:00 +0000",
        "pinner": {"id": "1001", "username": "demo_pinner", "full_name": "Demo Pinner"},
        "repin_count": 42,
        "comment_count": 3,
    }
    item_meta = {
        **pin_meta,
        "num": 1,
        "extension": ext,
        "filename": "aabbcc112233",
    }
    return [[2, pin_meta], [3, media_url, item_meta]]


def _video_gallery_messages(
    pin_id: str = PIN_VIDEO_ID,
    media_url: str = "ytdl:" + SAMPLE_HLS_CDN,
    ext: str = "mp4",
):
    pin_meta = {
        "id": pin_id,
        "count": 1,
        "title": "Origami Folding Tutorial",
        "description": "Sanitized public native-video Pin.",
        "created_at": "Thu, 25 Jun 2020 08:00:00 +0000",
        "native_creator": {"id": "2002", "full_name": "Origami Studio"},
        "videos": {"video_list": {"V_HLSV4": {"url": SAMPLE_HLS_CDN}}},
        "repin_count": 18,
        "comment_count": 2,
    }
    item_meta = {
        **pin_meta,
        "num": 1,
        "extension": ext,
    }
    return [[2, pin_meta], [3, media_url, item_meta]]


_REAL_SUBPROCESS_RUN = subprocess.run


def _mock_gallery_dl(monkeypatch, messages=None, *, stdout_bytes=None, stderr_bytes=b"", returncode=0, error=None):
    if stdout_bytes is None:
        stdout_bytes = json.dumps([] if messages is None else messages).encode("utf-8")
    gallery_mock = MagicMock()
    if error is not None:
        gallery_mock.side_effect = error
    else:
        gallery_mock.return_value = subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout_bytes, stderr=stderr_bytes
        )

    def selective_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "gallery_dl" in cmd:
            return gallery_mock(cmd, *args, **kwargs)
        return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", selective_run)
    return gallery_mock


def _mock_http_routes(monkeypatch, route_map):
    """Mock both Session.get (Pinterest probe) and requests.get (Fetcher) offline."""
    calls = []

    def handle_get(url, **kwargs):
        calls.append((url, kwargs))
        handler = route_map.get(url)
        if handler is None:
            raise AssertionError(f"Unexpected HTTP GET to {url}")
        return handler(url, kwargs) if callable(handler) else handler

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: handle_get(url, **kw))
    monkeypatch.setattr(requests, "get", handle_get)
    return calls


def _mock_ytdlp(monkeypatch, info=None, *, error=None, cookie_jar=None, download_bytes=None):
    calls = {"extract": [], "download": [], "opts": []}

    class FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.cookiejar = cookie_jar if cookie_jar is not None else CookieJar()
            calls["opts"].append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            calls["extract"].append((url, download))
            if error is not None:
                raise error
            return info

        def download(self, urls):
            calls["download"].append(list(urls))
            if error is not None:
                raise error
            match_filter = self.opts.get("match_filter")
            if match_filter and isinstance(info, dict):
                match_filter(info)
            out_path = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4"))
            out_path.write_bytes(download_bytes if download_bytes is not None else b"")

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYoutubeDL)
    return calls


# ---------------------------------------------------------------------------
# 1. Domain Policy, Normalization, Spoofed Hosts, Credentials, Ports & Scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_url,expected_canonical,expected_id",
    [
        (
            "https://www.pinterest.com/pin/858146903966145189/",
            "https://www.pinterest.com/pin/858146903966145189/",
            "858146903966145189",
        ),
        (
            "https://pinterest.com/pin/858146903966145189",
            "https://www.pinterest.com/pin/858146903966145189/",
            "858146903966145189",
        ),
        (
            "https://jp.pinterest.com/pin/858146903966145189/?invite_code=deadbeef&utm_source=share#related",
            "https://www.pinterest.com/pin/858146903966145189/",
            "858146903966145189",
        ),
        (
            "https://www.pinterest.co.uk/pin/664281013778109217#related",
            "https://www.pinterest.com/pin/664281013778109217/",
            "664281013778109217",
        ),
        (
            "https://br.pinterest.com:443/pin/664281013778109217/?sfo=1",
            "https://www.pinterest.com/pin/664281013778109217/",
            "664281013778109217",
        ),
    ],
)
def test_canonical_pin_normalization_strips_share_params_and_related(raw_url, expected_canonical, expected_id):
    driver = PinterestDriver()
    assert driver.can_handle(raw_url)
    assert driver._resolve_canonical_pin(raw_url) == (expected_canonical, expected_id)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evilpinterest.com/pin/858146903966145189/",
        "https://pinterest.com.evil.invalid/pin/858146903966145189/",
        "https://www.pinterest.com@evil.invalid/pin/858146903966145189/",
        "https://evil.invalid/?next=https://www.pinterest.com/pin/858146903966145189/",
        "https://user:pass@www.pinterest.com/pin/858146903966145189/",
        "https://user@www.pinterest.com/pin/858146903966145189/",
        "https://www.pinterest.com:8443/pin/858146903966145189/",
        "http://www.pinterest.com:8080/pin/858146903966145189/",
        "https://www.pinterest.com:bad/pin/858146903966145189/",
        "ftp://www.pinterest.com/pin/858146903966145189/",
        "https://www.pinterest.com/pin/858146903966145189/\ninjected",
    ],
)
def test_spoofed_domains_credentials_and_abnormal_ports_are_rejected(monkeypatch, bad_url):
    run = _mock_gallery_dl(monkeypatch)
    driver = PinterestDriver()
    assert not driver.can_handle(bad_url)
    with pytest.raises(ExtractionError):
        driver.extract(bad_url)
    run.assert_not_called()


@pytest.mark.parametrize(
    "out_of_scope_url,expected_phrase",
    [
        ("https://www.pinterest.com/g1952849/test-/", "boards"),
        ("https://www.pinterest.ca/mashal0407/cool-diys/", "boards"),
        ("https://www.pinterest.com/g1952849/test-/section-a/", "boards"),
        ("https://www.pinterest.com/g1952849/", "user profiles"),
        ("https://www.pinterest.com/g1952849/pins/", "user profiles"),
        ("https://www.pinterest.com/g1952849/_saved/", "user profiles"),
        ("https://www.pinterest.com/g1952849/_created/", "user profiles"),
        ("https://www.pinterest.com/search/pins/?q=origami", "search"),
        ("https://pin.it/3abcXYZ", "pin.it"),
        ("https://www.pinterest.com/pin/seo-title--2885187256207927/", "numeric single-Pin"),
        ("https://www.pinterest.com/pin/not-digits/", "numeric single-Pin"),
        ("https://www.pinterest.com/pin/858146903966145189/sent/", "numeric single-Pin"),
        ("https://api.pinterest.com/pin/858146903966145189/", "subdomain"),
        ("https://www.pinterest.com/", "home page"),
    ],
)
def test_boards_users_search_and_shortlinks_are_claimed_and_explicitly_rejected(
    monkeypatch, out_of_scope_url, expected_phrase
):
    run = _mock_gallery_dl(monkeypatch)
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    router = Router(get_default_drivers())

    driver, cleaned = router.route(out_of_scope_url)
    assert isinstance(driver, PinterestDriver)

    with pytest.raises(ExtractionError, match=expected_phrase):
        driver.extract(cleaned.url)

    run.assert_not_called()
    assert ytdlp_calls["extract"] == []


# ---------------------------------------------------------------------------
# 2. Single-Image Pin Extraction, Windows GBK Subprocess IO & Full Pipeline
# ---------------------------------------------------------------------------


def test_single_image_pin_subprocess_contract_and_full_delivery(monkeypatch, tmp_path, jpeg_bytes):
    # Include non-UTF-8 GBK warning bytes in stderr to verify Windows GBK safety.
    gbk_notice = "调试提示：编码环境兼容".encode("gbk")
    run = _mock_gallery_dl(monkeypatch, _image_gallery_messages(), stderr_bytes=gbk_notice)
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    dirty_share_url = f"https://jp.pinterest.com/pin/{PIN_IMAGE_ID}/?invite_code=12345&sfo=1#related"
    result = process_download(
        dirty_share_url,
        output_dir=str(tmp_path / "downloads"),
        agent_mode=True,
    )

    assert result["status"] == "success"
    assert result["platform"] == "pinterest"
    primary = Path(result["primary_asset"])
    assert primary.is_file()
    assert primary.suffix == ".jpg"
    assert primary.read_bytes() == jpeg_bytes
    assert result["size_bytes"] == len(jpeg_bytes)
    assert result["verification"]["valid"] is True
    assert result["verification"]["detected_type"] == "image/jpeg"

    # Verify exact gallery-dl subprocess contract (bytes stdout, PYTHONIOENCODING=utf-8, no text=True).
    run.assert_called_once()
    cmd = run.call_args.args[0]
    kwargs = run.call_args.kwargs
    assert cmd == [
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
        PIN_IMAGE_URL,
    ]
    assert kwargs.get("capture_output") is True
    assert "text" not in kwargs or kwargs["text"] is False
    assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"


# ---------------------------------------------------------------------------
# 3. Native Video Pin: Direct MP4, HLS-Only, No ytdl: HTTP, No Cover/Embed
# ---------------------------------------------------------------------------


def test_native_video_pin_prefers_direct_pinimg_mp4_and_verifies(monkeypatch, tmp_path, media_samples, jpeg_bytes):
    mp4_bytes = media_samples[".mp4"]
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    ytdlp_calls = _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Origami Video Pin",
            "description": "Step-by-step paper folding.",
            "uploader": "Origami Studio",
            "uploader_id": "2002",
            "duration": 0.3,
            "thumbnail": SAMPLE_COVER_CDN,
            "formats": [
                {
                    "url": SAMPLE_HLS_CDN,
                    "format_id": "V_HLSV4-720",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "vcodec": "avc1",
                    "acodec": "none",
                    "height": 1920,
                },
                {
                    "url": SAMPLE_MP4_CDN,
                    "format_id": "V_720P",
                    "ext": "mp4",
                    "protocol": "https",
                    "width": 1080,
                    "height": 1920,
                },
            ],
        },
    )
    http_calls = _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_MP4_CDN: lambda url, kw: _make_response(url, mp4_bytes, content_type="video/mp4"),
            SAMPLE_COVER_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    result = process_download(
        f"https://co.pinterest.com/pin/{PIN_VIDEO_ID}/?utm_medium=copy_link#related",
        output_dir=str(tmp_path / "video_mp4"),
        agent_mode=True,
    )

    assert result["status"] == "success"
    assert result["platform"] == "pinterest"
    assert ytdlp_calls["extract"] == [(PIN_VIDEO_URL, False)]
    assert ytdlp_calls["download"] == []  # Direct MP4 uses Fetcher, not yt-dlp download.
    assert all(not u.startswith("ytdl:") for u, _ in http_calls)

    primary = Path(result["primary_asset"])
    assert primary.is_file()
    assert primary.read_bytes() == mp4_bytes
    assert result["verification"]["valid"] is True
    assert result["verification"]["detected_type"] == "video/mp4"
    assert result["verification"]["details"]["level"] == "media-structure"
    assert Path(result["sidecars"]["cover"]).read_bytes() == jpeg_bytes


def test_native_video_pin_hls_only_uses_dedicated_ytdlp_download(monkeypatch, tmp_path, media_samples):
    mp4_bytes = media_samples[".mp4"]
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    ytdlp_calls = _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "HLS Native Video",
            "duration": 0.3,
            "formats": [
                {
                    "url": SAMPLE_HLS_CDN,
                    "format_id": "V_HLSV4",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "height": 1280,
                }
            ],
        },
        download_bytes=mp4_bytes,
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_HLS_CDN: lambda url, kw: _make_response(
                url, b"#EXTM3U\n", content_type="application/vnd.apple.mpegurl"
            ),
        },
    )

    driver = PinterestDriver()
    package = driver.extract(PIN_VIDEO_URL)
    assert package.primary_asset.download_strategy == "ytdlp"
    assert package.primary_asset.url == PIN_VIDEO_URL
    assert not package.primary_asset.url.startswith("ytdl:")
    assert package.primary_asset.download_options == {
        "source_url": PIN_VIDEO_URL,
        "pin_id": PIN_VIDEO_ID,
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
    }

    result = process_download(
        PIN_VIDEO_URL,
        output_dir=str(tmp_path / "video_hls"),
        agent_mode=True,
    )

    assert result["status"] == "success"
    assert ytdlp_calls["download"] == [[PIN_VIDEO_URL]]
    # Verify zero retries are configured on yt-dlp native download as well.
    download_opts = ytdlp_calls["opts"][-1]
    assert download_opts["retries"] == 0
    assert download_opts["fragment_retries"] == 0
    assert Verifier.verify(Path(result["primary_asset"])).valid


@pytest.mark.parametrize(
    "gallery_mutation,ytdlp_info,expected_match",
    [
        (
            {"embed": {"src": "https://player.vimeo.com/video/111691128", "type": "video"}},
            None,
            "External embedded",
        ),
        (
            {"is_video": True, "videos": None},
            None,
            "without native Pinterest video",
        ),
        (
            None,
            {"id": "111691128", "extractor_key": "Vimeo", "_type": "url_transparent", "url": "https://vimeo.com/111691128"},
            "External embedded",
        ),
        (
            None,
            {"id": PIN_VIDEO_ID, "extractor_key": "Youtube", "formats": [{"url": SAMPLE_MP4_CDN, "ext": "mp4"}]},
            "External embedded",
        ),
        (
            None,
            {"id": PIN_VIDEO_ID, "extractor_key": "Pinterest", "formats": [{"url": "https://cdn.vimeo.com/v.mp4", "ext": "mp4"}]},
            "pinimg.com",
        ),
        (
            None,
            {"id": PIN_VIDEO_ID, "extractor_key": "Pinterest", "formats": [], "thumbnail": SAMPLE_COVER_CDN},
            "cover image",
        ),
        (
            None,
            {"id": PIN_VIDEO_ID, "extractor_key": "Pinterest", "formats": [{"url": SAMPLE_COVER_CDN, "ext": "jpg"}]},
            "thumbnail/image",
        ),
    ],
)
def test_rejects_external_embeds_and_cover_as_video(monkeypatch, gallery_mutation, ytdlp_info, expected_match):
    if gallery_mutation is not None:
        msgs = _image_gallery_messages()
        for msg in msgs:
            msg[-1].update(gallery_mutation)
        _mock_gallery_dl(monkeypatch, msgs)
    else:
        _mock_gallery_dl(monkeypatch, _video_gallery_messages())
        _mock_ytdlp(monkeypatch, info=ytdlp_info)

    with pytest.raises(ExtractionError, match=expected_match):
        PinterestDriver().extract(PIN_IMAGE_URL if gallery_mutation else PIN_VIDEO_URL)


def test_download_primary_blocks_embed_or_non_pinimg_at_transfer_time(monkeypatch, tmp_path):
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "url": "https://evil.invalid/hijack.mp4",
        },
    )
    asset = TargetAsset(
        filename="content.mp4",
        url=PIN_VIDEO_URL,
        download_strategy="ytdlp",
        download_options={"source_url": PIN_VIDEO_URL, "pin_id": PIN_VIDEO_ID},
    )
    with pytest.raises(DownloadError, match="pinimg.com"):
        PinterestDriver().download_primary(asset, tmp_path / "out.mp4", max_bytes=1024 * 1024)
    assert not (tmp_path / "out.mp4").exists()


# ---------------------------------------------------------------------------
# 4. Wrong ID, Unsafe Media Hosts, and Redirect Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["999999999999999999", "e1_opaque_board_item", True, None])
def test_rejects_wrong_pin_id_in_gallery_or_ytdlp(monkeypatch, bad_id):
    msgs = _image_gallery_messages()
    msgs[1][2]["id"] = bad_id
    _mock_gallery_dl(monkeypatch, msgs)
    with pytest.raises(ExtractionError, match="ID mismatch"):
        PinterestDriver().extract(PIN_IMAGE_URL)

    _mock_gallery_dl(monkeypatch, _video_gallery_messages())
    _mock_ytdlp(
        monkeypatch,
        info={"id": "111111111111", "extractor_key": "Pinterest", "formats": [{"url": SAMPLE_MP4_CDN, "ext": "mp4"}]},
    )
    with pytest.raises(ExtractionError, match="ID mismatch"):
        PinterestDriver().extract(PIN_VIDEO_URL)


@pytest.mark.parametrize(
    "unsafe_media_url",
    [
        "http://i.pinimg.com/originals/aa/bb/cc/a.jpg",
        "https://evilpinimg.com/originals/aa/bb/cc/a.jpg",
        "https://pinimg.com.evil.invalid/originals/aa/bb/cc/a.jpg",
        "https://user:pass@i.pinimg.com/originals/aa/bb/cc/a.jpg",
        "https://i.pinimg.com:8443/originals/aa/bb/cc/a.jpg",
        "https://i.pinimg.com/originals/aa/bb/cc/a.jpg#fragment",
        "ytdl:http://v1.pinimg.com/videos/iht/hls/a.m3u8",
        "ytdl:https://evil.invalid/videos/a.m3u8",
    ],
)
def test_rejects_unsafe_pinimg_media_urls(monkeypatch, unsafe_media_url):
    ext = "mp4" if unsafe_media_url.startswith("ytdl:") else "jpg"
    _mock_gallery_dl(monkeypatch, _image_gallery_messages(media_url=unsafe_media_url, ext=ext))
    with pytest.raises(ExtractionError, match="Unsafe Pinterest media URL"):
        PinterestDriver().extract(PIN_IMAGE_URL)


def test_allows_same_domain_pinimg_https_redirect_and_blocks_cross_domain_redirect(monkeypatch, jpeg_bytes):
    cdn_hop = "https://s-media-cache-ak0.pinimg.com/originals/aa/bb/cc/aabbcc112233.jpg"
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(
                SAMPLE_IMAGE_CDN, status=302, headers={"Location": cdn_hop}
            ),
            cdn_hop: _make_response(cdn_hop, jpeg_bytes, content_type="image/jpeg"),
        },
    )
    pkg = PinterestDriver().extract(PIN_IMAGE_URL)
    assert pkg.primary_asset.url == cdn_hop
    assert pkg.primary_asset.expected_size == len(jpeg_bytes)

    # Cross-domain redirect must fail closed without contacting the external target.
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    calls = _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(
                SAMPLE_IMAGE_CDN, status=302, headers={"Location": "https://evil.invalid/trap.jpg"}
            ),
        },
    )
    with pytest.raises(ExtractionError, match="Cross-domain or non-HTTPS redirect"):
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert len(calls) == 1

    # HTTP downgrade redirect on pinimg.com must also fail closed.
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(
                SAMPLE_IMAGE_CDN, status=302, headers={"Location": "http://i.pinimg.com/originals/a.jpg"}
            ),
        },
    )
    with pytest.raises(ExtractionError, match="Cross-domain or non-HTTPS redirect"):
        PinterestDriver().extract(PIN_IMAGE_URL)


# ---------------------------------------------------------------------------
# 5. Empty Array, Error Messages, Non-JSON, Timeout, 403/429, Login HTML, Mixed Pin
# ---------------------------------------------------------------------------


def test_rejects_empty_array_from_gallery_dl(monkeypatch):
    run = _mock_gallery_dl(monkeypatch, messages=[])
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    with pytest.raises(ExtractionError, match="empty media list"):
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert run.call_count == 1
    assert ytdlp_calls["extract"] == []


@pytest.mark.parametrize(
    "messages",
    [
        [[-1, {"error": "NotFoundError", "message": "pin"}]],
        [[-1, "AbortExtraction", "API request failed"]],
        _image_gallery_messages() + [[-1, {"error": "AbortExtraction", "message": "partial failure"}]],
    ],
)
def test_rejects_gallery_dl_error_messages_including_partial_output(monkeypatch, messages):
    run = _mock_gallery_dl(monkeypatch, messages=messages)
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    with pytest.raises(ExtractionError, match="extraction error"):
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert run.call_count == 1
    assert ytdlp_calls["extract"] == []


@pytest.mark.parametrize(
    "stdout_bytes",
    [
        b"not valid json secret_token_123",
        b"\xff\xfe\xfd",
        b'{"unexpected": "object"}',
    ],
)
def test_rejects_non_json_or_malformed_gallery_output_without_leaking_secrets(monkeypatch, stdout_bytes):
    run = _mock_gallery_dl(monkeypatch, stdout_bytes=stdout_bytes)
    with pytest.raises(ExtractionError) as exc_info:
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert "secret_token_123" not in str(exc_info.value)
    assert run.call_count == 1


def test_gallery_dl_timeout_stops_immediately_without_retry_or_fallback(monkeypatch):
    run = _mock_gallery_dl(
        monkeypatch,
        error=subprocess.TimeoutExpired(cmd="gallery_dl", timeout=45),
    )
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    with pytest.raises(ExtractionError, match="timed out"):
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert run.call_count == 1
    assert ytdlp_calls["extract"] == []


@pytest.mark.parametrize(
    "stderr_bytes,messages,returncode",
    [
        (b"[pinterest][error] HttpError: '403 Forbidden' cookie=SECRET_VAL", [[-1, {"error": "AbortExtraction", "message": "API request failed"}]], 0),
        (b"[pinterest][warning] 429 Too Many Requests token=SECRET_VAL", [[-1, {"error": "AbortExtraction", "message": "API request failed"}]], 0),
        (b"HTTP Error 403: Forbidden SECRET_VAL", [], 1),
        (b"HTTP Error 429: Too Many Requests SECRET_VAL", [], 1),
        (b"captcha challenge required SECRET_VAL", [], 1),
    ],
)
def test_gallery_403_429_and_challenge_fail_immediately_without_retry(
    monkeypatch, stderr_bytes, messages, returncode
):
    run = _mock_gallery_dl(monkeypatch, messages=messages, stderr_bytes=stderr_bytes, returncode=returncode)
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    with pytest.raises(AccessDeniedError) as exc_info:
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert "SECRET_VAL" not in str(exc_info.value)
    assert run.call_count == 1
    assert ytdlp_calls["extract"] == []


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_media_probe_401_403_429_stops_immediately_without_retry(monkeypatch, status_code):
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    calls = _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(SAMPLE_IMAGE_CDN, b"denied", status=status_code, content_type="text/plain"),
        },
    )
    with pytest.raises(AccessDeniedError, match=str(status_code)):
        PinterestDriver().extract(PIN_IMAGE_URL)
    assert len(calls) == 1


@pytest.mark.parametrize("err_text", ["HTTP Error 403: Forbidden", "HTTP Error 429: Too Many Requests", "Sign in required"])
def test_ytdlp_403_429_or_login_error_stops_immediately(monkeypatch, err_text):
    _mock_gallery_dl(monkeypatch, _video_gallery_messages())
    ytdlp_calls = _mock_ytdlp(monkeypatch, error=RuntimeError(f"{err_text} cookie=TOP_SECRET"))
    with pytest.raises(AccessDeniedError) as exc_info:
        PinterestDriver().extract(PIN_VIDEO_URL)
    assert "TOP_SECRET" not in str(exc_info.value)
    assert len(ytdlp_calls["extract"]) == 1


def test_rejects_login_html_in_gallery_stdout_and_media_probe(monkeypatch):
    login_html = b"<!DOCTYPE html><html><head><title>Pinterest</title></head><body>Log in to see more</body></html>"

    # Case 1: gallery-dl stdout received an HTML login wall instead of JSON.
    _mock_gallery_dl(monkeypatch, stdout_bytes=login_html)
    with pytest.raises(AccessDeniedError, match="HTML login wall"):
        PinterestDriver().extract(PIN_IMAGE_URL)

    # Case 2: pinimg.com endpoint returned 200 OK with text/html login page.
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(SAMPLE_IMAGE_CDN, login_html, status=200, content_type="text/html; charset=utf-8"),
        },
    )
    with pytest.raises(AccessDeniedError, match="HTML login wall"):
        PinterestDriver().extract(PIN_IMAGE_URL)

    # Case 3: pinimg.com endpoint returned 200 OK with application/octet-stream wrapping HTML login wall.
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(SAMPLE_IMAGE_CDN, login_html, status=200, content_type="application/octet-stream"),
        },
    )
    with pytest.raises(AccessDeniedError, match="HTML login wall"):
        PinterestDriver().extract(PIN_IMAGE_URL)


@pytest.mark.parametrize(
    "second_url,second_ext",
    [
        ("ytdl:" + SAMPLE_HLS_CDN, "mp4"),  # Mixed image + HLS video
        (SAMPLE_MP4_CDN, "mp4"),            # Mixed image + MP4 video
        ("text:Story paragraph block", "txt"),  # Story Pin with text block
        ("https://i.pinimg.com/originals/aa/bb/cc/second.jpg", "jpg"),  # Multi-image carousel / multi-page story
    ],
)
def test_rejects_mixed_media_and_multi_item_story_or_carousel_pins(monkeypatch, second_url, second_ext):
    pin_meta = {
        "id": PIN_IMAGE_ID,
        "count": 2,
        "title": "Composite Pin",
    }
    messages = [
        [2, pin_meta],
        [3, SAMPLE_IMAGE_CDN, {**pin_meta, "num": 1, "extension": "jpg"}],
        [3, second_url, {**pin_meta, "num": 2, "extension": second_ext}],
    ]
    _mock_gallery_dl(monkeypatch, messages)
    with pytest.raises(ExtractionError, match="only single-image and single native-video"):
        PinterestDriver().extract(PIN_IMAGE_URL)


# ---------------------------------------------------------------------------
# 6. --check Zero Disk Write, --json Output Purity & Sidecar Zero-Cookie Audit
# ---------------------------------------------------------------------------


def test_check_dry_run_writes_zero_files_and_json_output_is_pure(monkeypatch, tmp_path, jpeg_bytes):
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(SAMPLE_IMAGE_CDN, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    out_dir = tmp_path / "should_not_exist"
    runner = CliRunner()
    res = runner.invoke(main, [PIN_IMAGE_URL, "-o", str(out_dir), "--check", "--json"])

    assert res.exit_code == 0, res.output
    parsed = json.loads(res.output)
    assert parsed["status"] == "dry_run"
    assert parsed["platform"] == "pinterest"
    assert parsed["primary_asset"]["url"] == SAMPLE_IMAGE_CDN
    assert parsed["primary_asset"]["download_strategy"] == "http"
    assert parsed["primary_asset"]["expected_size"] == len(jpeg_bytes)
    assert not out_dir.exists()

    # Board rejection in --check --json must also produce pure JSON and zero files.
    board_res = runner.invoke(main, ["https://www.pinterest.com/g1952849/test-/", "-o", str(out_dir), "--check", "--json"])
    assert board_res.exit_code == 1
    board_json = json.loads(board_res.output)
    assert board_json["status"] == "error"
    assert board_json["error_type"] == "ExtractionError"
    assert "boards" in board_json["message"].lower()
    assert not out_dir.exists()


def test_sidecars_and_json_output_never_contain_cookies_or_auth_secrets(
    monkeypatch, tmp_path, media_samples, jpeg_bytes
):
    mp4_bytes = media_samples[".mp4"]
    secret_cookie_val = "PINTEREST_SESS_SUPER_SECRET_98765"
    secret_csrf_val = "CSRF_TOKEN_DO_NOT_LEAK_12345"
    secret_bearer_val = "BEARER_DO_NOT_LEAK_54321"

    msgs = _video_gallery_messages()
    msgs[0][1]["cookies"] = {"_pinterest_sess": secret_cookie_val, "csrftoken": secret_csrf_val}
    msgs[1][2]["cookies"] = {"_pinterest_sess": secret_cookie_val, "csrftoken": secret_csrf_val}
    _mock_gallery_dl(monkeypatch, msgs)

    jar = CookieJar()
    jar.set_cookie(
        Cookie(
            0, "_pinterest_sess", secret_cookie_val, None, False,
            ".pinterest.com", True, True, "/", True, True, None, True, None, None, {}, False
        )
    )
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Clean Sidecar Video",
            "thumbnail": SAMPLE_COVER_CDN,
            "http_headers": {
                "User-Agent": "Mozilla/5.0",
                "Cookie": f"_pinterest_sess={secret_cookie_val}; csrftoken={secret_csrf_val}",
                "Authorization": f"Bearer {secret_bearer_val}",
            },
            "formats": [
                {
                    "url": SAMPLE_MP4_CDN,
                    "format_id": "V_720P",
                    "ext": "mp4",
                    "protocol": "https",
                    "http_headers": {
                        "Cookie": f"_pinterest_sess={secret_cookie_val}",
                        "Proxy-Authorization": secret_bearer_val,
                    },
                }
            ],
        },
        cookie_jar=jar,
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_MP4_CDN: lambda url, kw: _make_response(url, mp4_bytes, content_type="video/mp4"),
            SAMPLE_COVER_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    # Verify extracted assets never carry cookies or auth headers.
    pkg = PinterestDriver().extract(PIN_VIDEO_URL)
    for asset in pkg.assets:
        assert asset.cookie_jar is None
        assert asset.cookies is None
        assert not any(k.lower() in {"cookie", "authorization", "proxy-authorization"} for k in (asset.headers or {}))

    # Run full CLI --json pipeline and inspect stdout + every written sidecar file.
    out_root = tmp_path / "clean_delivery"
    runner = CliRunner()
    cli_res = runner.invoke(main, [PIN_VIDEO_URL, "-o", str(out_root), "--json"])
    assert cli_res.exit_code == 0, cli_res.output

    payload = json.loads(cli_res.output)
    assert payload["status"] == "success"
    assert payload["platform"] == "pinterest"

    inspected_texts = [cli_res.output]
    for key, path_str in payload["sidecars"].items():
        path = Path(path_str)
        if path.suffix in {".json", ".md"}:
            inspected_texts.append(path.read_text(encoding="utf-8"))

    assert len(inspected_texts) >= 3
    for text in inspected_texts:
        assert secret_cookie_val not in text
        assert secret_csrf_val not in text
        assert secret_bearer_val not in text
