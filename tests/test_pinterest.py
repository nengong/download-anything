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
SAMPLE_HLS_SEG_CDN = "https://v1.pinimg.com/videos/iht/hls/11/22/33/112233abcdef_000.ts"
SAMPLE_VALID_M3U8 = (
    b"#EXTM3U\n"
    b"#EXT-X-VERSION:3\n"
    b"#EXT-X-TARGETDURATION:4\n"
    b"#EXTINF:4.0,\n"
    b"112233abcdef_000.ts\n"
    b"#EXT-X-ENDLIST\n"
)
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
            self.params = opts
            self.cookiejar = cookie_jar if cookie_jar is not None else CookieJar()
            calls["opts"].append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def urlopen(self, req):
            raise AssertionError("FakeYoutubeDL.urlopen should not be called in stubbed tests")

        def dl(self, name, info_dict, subtitle=False, test=False):
            return True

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
    "spoofed_url",
    [
        "https://evilpinterest.com/pin/858146903966145189/",
        "https://pinterest.com.evil.invalid/pin/858146903966145189/",
        "https://www.pinterest.com@evil.invalid/pin/858146903966145189/",
        "https://evil.invalid/?next=https://www.pinterest.com/pin/858146903966145189/",
        "ftp://www.pinterest.com/pin/858146903966145189/",
    ],
)
def test_spoofed_non_pinterest_domains_are_not_claimed_and_fail_extract(monkeypatch, spoofed_url):
    run = _mock_gallery_dl(monkeypatch)
    driver = PinterestDriver()
    assert not driver.can_handle(spoofed_url)
    with pytest.raises(ExtractionError):
        driver.extract(spoofed_url)
    run.assert_not_called()


@pytest.mark.parametrize(
    "tricky_pinterest_url",
    [
        "http://www.pinterest.com:443/g1952849/test-/",
        "https://www.pinterest.com:8443/g1952849/test-/",
        "https://www.pinterest.com:80/pin/858146903966145189/",
        "http://www.pinterest.com:8080/pin/858146903966145189/",
        "https://www.pinterest.com:bad/g1952849/test-/",
        "https://www.pinterest.com./g1952849/test-/",
        "https://www.pinterest.com./pin/858146903966145189/",
        "https://pin.it./abc123",
        "https://pin.it:8443/abc123",
        "http://pin.it:443/abc123",
        "https://user:pass@www.pinterest.com/g1952849/test-/",
        "https://user@www.pinterest.com/pin/858146903966145189/",
        r"https://www.pinterest.com\@evil.invalid/pin/858146903966145189/",
        r"https://evil.invalid\.www.pinterest.com/pin/858146903966145189/",
        r"https://www.pinterest.com\g1952849\test-",
        "https://www.pinterest.com/pin/858146903966145189/\ninjected",
    ],
)
def test_nonstandard_ports_trailing_dots_credentials_and_backslashes_never_leak_to_ytdlp(
    monkeypatch, tricky_pinterest_url
):
    run = _mock_gallery_dl(monkeypatch)
    ytdlp_calls = _mock_ytdlp(monkeypatch)
    router = Router(get_default_drivers())

    driver = PinterestDriver()
    if "\n" not in tricky_pinterest_url:
        assert driver.can_handle(tricky_pinterest_url), tricky_pinterest_url
        routed_driver, cleaned = router.route(tricky_pinterest_url)
        # Note: Router.clean_input truncates at raw backslashes; if the truncated prefix still
        # references pinterest/pin.it, Router must dispatch to PinterestDriver (never YtDlpFallback).
        if "pinterest" in cleaned.url.lower() or "pin.it" in cleaned.url.lower():
            assert isinstance(routed_driver, PinterestDriver), tricky_pinterest_url
            with pytest.raises(ExtractionError):
                routed_driver.extract(cleaned.url)
    with pytest.raises(ExtractionError):
        driver.extract(tricky_pinterest_url)

    run.assert_not_called()
    assert ytdlp_calls["extract"] == []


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
                url, SAMPLE_VALID_M3U8, content_type="application/vnd.apple.mpegurl"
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
        "manifest_urls": [SAMPLE_HLS_CDN],
        "merge_output_format": "mp4",
    }

    result = process_download(
        PIN_VIDEO_URL,
        output_dir=str(tmp_path / "video_hls"),
        agent_mode=True,
    )

    assert result["status"] == "success"
    assert ytdlp_calls["download"] == [[PIN_VIDEO_URL]]
    # Verify allowed_extractors, zero retries, and skip_unavailable_fragments=False on yt-dlp download.
    extract_opts = ytdlp_calls["opts"][0]
    assert extract_opts["allowed_extractors"] == [r"^pinterest$"]
    assert extract_opts["retries"] == 0
    download_opts = ytdlp_calls["opts"][-1]
    assert download_opts["allowed_extractors"] == [r"^pinterest$"]
    assert download_opts["retries"] == 0
    assert download_opts["fragment_retries"] == 0
    assert download_opts["skip_unavailable_fragments"] is False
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


# ---------------------------------------------------------------------------
# 7. Astra Review Regressions: Backslash Authority, Actual Transfer Layer,
#    HLS Segment/EXT-X-KEY Validation, Real YoutubeDL Guard, Raw Story Pages & Redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backslash_media_url",
    [
        r"https://evil.invalid\.i.pinimg.com/originals/aa/bb/cc/a.jpg",
        r"https://evil.invalid\@i.pinimg.com/originals/aa/bb/cc/a.jpg",
        r"https://i.pinimg.com\@evil.invalid/originals/aa/bb/cc/a.jpg",
        r"https://i.pinimg.com\originals\a.jpg",
        "https://i.pinimg.com./originals/aa/bb/cc/a.jpg",
    ],
)
def test_backslash_authority_and_trailing_dot_media_urls_rejected_by_policy_and_driver(
    monkeypatch, backslash_media_url
):
    from core.url_policy import is_http_url

    assert not is_http_url(backslash_media_url, ("pinimg.com",), https_only=True)
    assert not is_http_url(backslash_media_url) if "\\" in backslash_media_url else True
    assert not PinterestDriver._is_pinimg_https_url(backslash_media_url)

    _mock_gallery_dl(monkeypatch, _image_gallery_messages(media_url=backslash_media_url))
    with pytest.raises(ExtractionError, match="Unsafe Pinterest media URL"):
        PinterestDriver().extract(PIN_IMAGE_URL)


@pytest.mark.parametrize(
    "transfer_redirect_location",
    [
        "https://evil.invalid/exfil.jpg",
        "http://i.pinimg.com/originals/aa/bb/cc/downgrade.jpg",
        r"https://evil.invalid\.i.pinimg.com/originals/a.jpg",
        "https://i.pinimg.com./originals/a.jpg",
    ],
)
def test_actual_transfer_layer_blocks_cross_domain_and_http_downgrade_redirects(
    monkeypatch, tmp_path, jpeg_bytes, transfer_redirect_location
):
    """Preflight returns 200 OK, then actual Fetcher transfer attempts a hostile redirect."""
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    curl_mock = MagicMock(side_effect=AssertionError("curl fallback must never run for Pinterest"))
    monkeypatch.setattr("core.fetcher.Fetcher._download_via_curl", curl_mock)
    sleep_mock = MagicMock(side_effect=AssertionError("retry sleep must never run for Pinterest"))
    monkeypatch.setattr("core.fetcher.time.sleep", sleep_mock)

    call_log = []

    def staged_get(url, **kwargs):
        call_log.append((url, kwargs))
        assert kwargs.get("allow_redirects") is False, "Pinterest transfer must validate hops manually"
        if len(call_log) == 1:
            # Preflight probe succeeds cleanly
            return _make_response(url, jpeg_bytes, content_type="image/jpeg")
        if len(call_log) == 2:
            # Actual transfer phase attempts cross-domain or HTTP downgrade redirect
            return _make_response(url, b"", status=302, headers={"Location": transfer_redirect_location})
        raise AssertionError(f"Hostile redirect target or retry should never be fetched: {url}")

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: staged_get(url, **kw))
    monkeypatch.setattr(requests, "get", staged_get)

    out_dir = tmp_path / "transfer_redirect_block"
    with pytest.raises(DownloadError, match="Blocked cross-domain or non-HTTPS redirect"):
        process_download(PIN_IMAGE_URL, output_dir=str(out_dir), agent_mode=True)

    # Exactly 1 preflight request + 1 transfer request; zero follow-up, zero retry, zero curl.
    assert len(call_log) == 2
    curl_mock.assert_not_called()
    sleep_mock.assert_not_called()
    assert not list(tmp_path.rglob("*.jpg"))
    assert not list(tmp_path.rglob("*.part"))


def test_actual_transfer_layer_allows_hop_validated_https_pinimg_redirect(
    monkeypatch, tmp_path, jpeg_bytes
):
    cdn_hop = "https://s-media-cache-ak0.pinimg.com/originals/aa/bb/cc/aabbcc112233.jpg"
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    call_log = []

    def staged_get(url, **kwargs):
        call_log.append((url, kwargs))
        assert kwargs.get("allow_redirects") is False
        if len(call_log) == 1:
            return _make_response(url, jpeg_bytes, content_type="image/jpeg")
        if len(call_log) == 2:
            return _make_response(url, b"", status=302, headers={"Location": cdn_hop})
        if len(call_log) == 3 and url == cdn_hop:
            return _make_response(url, jpeg_bytes, content_type="image/jpeg")
        raise AssertionError(f"Unexpected call #{len(call_log)} to {url}")

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: staged_get(url, **kw))
    monkeypatch.setattr(requests, "get", staged_get)

    res = process_download(PIN_IMAGE_URL, output_dir=str(tmp_path / "ok_hop"), agent_mode=True)
    assert res["status"] == "success"
    assert Path(res["primary_asset"]).read_bytes() == jpeg_bytes
    assert len(call_log) == 3


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_actual_transfer_layer_401_403_429_stops_on_first_request_with_zero_curl(
    monkeypatch, tmp_path, media_samples, status_code
):
    """Preflight passes 200 OK; actual MP4 transfer gets 401/403/429 -> strictly 1 transfer GET, 0 curl."""
    mp4_bytes = media_samples[".mp4"]
    _mock_gallery_dl(monkeypatch, _video_gallery_messages())
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Direct MP4 Rate Limit Test",
            "formats": [{"url": SAMPLE_MP4_CDN, "format_id": "V_720P", "ext": "mp4", "protocol": "https"}],
        },
    )
    curl_mock = MagicMock(side_effect=AssertionError("curl must never be invoked on 401/403/429"))
    monkeypatch.setattr("core.fetcher.Fetcher._download_via_curl", curl_mock)
    sleep_mock = MagicMock(side_effect=AssertionError("retry sleep must never run on 401/403/429"))
    monkeypatch.setattr("core.fetcher.time.sleep", sleep_mock)

    call_log = []

    def staged_get(url, **kwargs):
        call_log.append((url, kwargs))
        assert kwargs.get("allow_redirects") is False
        if len(call_log) == 1:
            # Preflight probe succeeds
            return _make_response(url, mp4_bytes, content_type="video/mp4")
        if len(call_log) == 2:
            # Actual transfer receives 401/403/429
            return _make_response(url, b"rate limited", status=status_code, content_type="text/plain")
        raise AssertionError("Transfer retried after 401/403/429")

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: staged_get(url, **kw))
    monkeypatch.setattr(requests, "get", staged_get)

    with pytest.raises(AccessDeniedError, match=str(status_code)):
        process_download(PIN_VIDEO_URL, output_dir=str(tmp_path / "mp4_ratelimit"), agent_mode=True)

    # 1 preflight + strictly 1 transfer request; 0 retries, 0 curl fallback.
    assert len(call_log) == 2
    curl_mock.assert_not_called()
    sleep_mock.assert_not_called()
    assert not list(tmp_path.rglob("*.mp4"))
    assert not list(tmp_path.rglob("*.part"))


def test_cover_companion_transfer_enforces_hop_allowlist_and_zero_curl(
    monkeypatch, tmp_path, media_samples, jpeg_bytes
):
    """Cover companion download must also block cross-domain redirect with 1 request and 0 curl."""
    mp4_bytes = media_samples[".mp4"]
    _mock_gallery_dl(monkeypatch, _video_gallery_messages())
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Cover Policy Video",
            "thumbnail": SAMPLE_COVER_CDN,
            "formats": [{"url": SAMPLE_MP4_CDN, "format_id": "V_720P", "ext": "mp4", "protocol": "https"}],
        },
    )
    curl_mock = MagicMock(side_effect=AssertionError("curl must never run for Pinterest cover companion"))
    monkeypatch.setattr("core.fetcher.Fetcher._download_via_curl", curl_mock)

    cover_calls = []

    def staged_get(url, **kwargs):
        assert kwargs.get("allow_redirects") is False
        if url == SAMPLE_MP4_CDN:
            return _make_response(url, mp4_bytes, content_type="video/mp4")
        if url == SAMPLE_COVER_CDN:
            cover_calls.append(url)
            if len(cover_calls) == 1:
                return _make_response(url, jpeg_bytes, content_type="image/jpeg")
            return _make_response(url, b"", status=302, headers={"Location": "https://evil.invalid/cover.jpg"})
        raise AssertionError(f"Unexpected request to {url}")

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: staged_get(url, **kw))
    monkeypatch.setattr(requests, "get", staged_get)

    res = process_download(PIN_VIDEO_URL, output_dir=str(tmp_path / "cover_guard"), agent_mode=True)
    # Primary MP4 succeeded, cover companion failed closed in 1 transfer call (status=partial, 0 curl)
    assert res["status"] == "partial"
    assert len(cover_calls) == 2
    assert "cover" not in res["sidecars"]
    curl_mock.assert_not_called()


@pytest.mark.parametrize(
    "bad_m3u8_body",
    [
        b"#EXTM3U\n#EXTINF:4.0,\nhttps://cdn.evil.invalid/seg_0.ts\n#EXT-X-ENDLIST\n",
        b"#EXTM3U\n#EXTINF:4.0,\nhttp://v1.pinimg.com/videos/iht/hls/seg_0.ts\n#EXT-X-ENDLIST\n",
        b"#EXTM3U\n#EXTINF:4.0,\nhttps://evil.invalid\\.v1.pinimg.com/seg_0.ts\n#EXT-X-ENDLIST\n",
        b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://keys.evil.invalid/aes.key"\n#EXTINF:4.0,\nseg_0.ts\n',
        b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="http://v1.pinimg.com/aes.key"\n#EXTINF:4.0,\nseg_0.ts\n',
        b'#EXTM3U\n#EXT-X-MAP:URI="https://evil.invalid/init.mp4"\n#EXTINF:4.0,\nseg_0.ts\n',
        b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",URI="https://evil.invalid/a.m3u8"\n#EXTINF:4.0,\nseg_0.ts\n',
        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nhttps://evil.invalid/variant.m3u8\n",
    ],
)
def test_hls_manifest_rejects_non_pinimg_or_non_https_segments_variants_and_keys(
    monkeypatch, tmp_path, bad_m3u8_body
):
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    ytdlp_calls = _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "HLS Manifest Validation",
            "formats": [
                {
                    "url": SAMPLE_HLS_CDN,
                    "format_id": "V_HLSV4",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                }
            ],
        },
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_HLS_CDN: _make_response(
                SAMPLE_HLS_CDN, bad_m3u8_body, content_type="application/vnd.apple.mpegurl"
            ),
        },
    )

    with pytest.raises(ExtractionError, match="Pinterest HLS manifest"):
        PinterestDriver().extract(PIN_VIDEO_URL)
    assert ytdlp_calls["download"] == []

    # Also blocked inside download_primary() before yt-dlp transfer starts!
    asset = TargetAsset(
        filename="content.mp4",
        url=PIN_VIDEO_URL,
        download_strategy="ytdlp",
        download_options={
            "source_url": PIN_VIDEO_URL,
            "pin_id": PIN_VIDEO_ID,
            "manifest_urls": [SAMPLE_HLS_CDN],
        },
    )
    with pytest.raises(DownloadError, match="Pinterest HLS manifest"):
        PinterestDriver().download_primary(asset, tmp_path / "out.mp4", max_bytes=1024 * 1024)
    assert ytdlp_calls["download"] == []


def test_hls_master_manifest_recursively_rejects_rogue_child_variant_segment(monkeypatch):
    child_variant_url = "https://v1.pinimg.com/videos/iht/hls/11/22/33/variant_720.m3u8"
    master_m3u8 = (
        b"#EXTM3U\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=720x1280\n"
        b"variant_720.m3u8\n"
    )
    rogue_child_m3u8 = (
        b"#EXTM3U\n"
        b"#EXTINF:4.0,\n"
        b"https://attacker.invalid/hijacked_seg.ts\n"
        b"#EXT-X-ENDLIST\n"
    )
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    ytdlp_calls = _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "HLS Child Variant Validation",
            "formats": [
                {
                    "url": SAMPLE_HLS_CDN,
                    "format_id": "V_HLSV4",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                }
            ],
        },
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_HLS_CDN: _make_response(SAMPLE_HLS_CDN, master_m3u8, content_type="application/vnd.apple.mpegurl"),
            child_variant_url: _make_response(child_variant_url, rogue_child_m3u8, content_type="application/vnd.apple.mpegurl"),
        },
    )

    with pytest.raises(ExtractionError, match="Pinterest HLS manifest"):
        PinterestDriver().extract(PIN_VIDEO_URL)
    assert ytdlp_calls["download"] == []


def test_real_ytdlp_blocks_external_embed_and_aborts_immediately_on_hls_fragment_403(
    monkeypatch, tmp_path
):
    """Exercise real yt_dlp.YoutubeDL (no FakeYoutubeDL) for embed blocking and HLS fragment 403 abort."""
    api_calls = []

    def handle_session_request(self, method, url, **kwargs):
        api_calls.append((method, url, kwargs))
        assert kwargs.get("allow_redirects") is False
        if url.startswith("https://www.pinterest.com/resource/PinResource/get/"):
            payload = json.dumps(
                {
                    "resource_response": {
                        "data": {
                            "id": PIN_VIDEO_ID,
                            "title": "Embedded Vimeo",
                            "domain": "vimeo.com",
                            "embed": {"src": "https://player.vimeo.com/video/111691128"},
                        }
                    }
                }
            ).encode("utf-8")
            return _make_response(url, payload, content_type="application/json")
        raise AssertionError(f"External embed target must never be requested: {url}")

    monkeypatch.setattr(requests.Session, "request", handle_session_request)

    # Even if _extract_native_video were reached directly, real YoutubeDL + allowed_extractors blocks VimeoIE.
    pin_dir = {"id": PIN_VIDEO_ID, "count": 1, "title": "Embedded"}
    item = PinterestDriver()._inspect_with_gallery_dl if False else None
    from drivers.social.pinterest import _GalleryMediaItem

    synthetic_item = _GalleryMediaItem(num=1, kind="video", url=SAMPLE_MP4_CDN, ext="mp4", is_ytdl_manifest=False)
    with pytest.raises(ExtractionError, match="External embedded"):
        PinterestDriver()._extract_native_video(PIN_VIDEO_URL, PIN_VIDEO_ID, pin_dir, synthetic_item)
    assert all("vimeo.com" not in u for _, u, _ in api_calls)

    # Now test real YoutubeDL HLS transfer where fragment 0 returns HTTP 403 -> immediate AccessDeniedError (1 call).
    frag_calls = []

    def handle_hls_transfer_request(self, method, url, **kwargs):
        assert kwargs.get("allow_redirects") is False
        if url.startswith("https://www.pinterest.com/resource/PinResource/get/"):
            payload = json.dumps(
                {
                    "resource_response": {
                        "data": {
                            "id": PIN_VIDEO_ID,
                            "title": "HLS Native",
                            "domain": "Uploaded by user",
                            "videos": {
                                "video_list": {
                                    "V_HLSV4": {"url": SAMPLE_HLS_CDN, "duration": 4000}
                                }
                            },
                        }
                    }
                }
            ).encode("utf-8")
            return _make_response(url, payload, content_type="application/json")
        if url == SAMPLE_HLS_CDN:
            return _make_response(url, SAMPLE_VALID_M3U8, content_type="application/vnd.apple.mpegurl")
        if url == SAMPLE_HLS_SEG_CDN:
            frag_calls.append(url)
            return _make_response(url, b"forbidden", status=403, content_type="text/plain")
        raise AssertionError(f"Unexpected URL during real yt-dlp HLS transfer: {url}")

    monkeypatch.setattr(requests.Session, "request", handle_hls_transfer_request)
    monkeypatch.setattr(
        requests.Session,
        "get",
        lambda self, url, **kw: handle_hls_transfer_request(self, "GET", url, **kw),
    )

    hls_asset = TargetAsset(
        filename="content.mp4",
        url=PIN_VIDEO_URL,
        download_strategy="ytdlp",
        download_options={
            "source_url": PIN_VIDEO_URL,
            "pin_id": PIN_VIDEO_ID,
            "format": "bv*+ba/b",
            "manifest_urls": [SAMPLE_HLS_CDN],
        },
    )
    with pytest.raises(AccessDeniedError, match="403"):
        PinterestDriver().download_primary(hls_asset, tmp_path / "hls_out.mp4", max_bytes=10 * 1024 * 1024)

    assert frag_calls == [SAMPLE_HLS_SEG_CDN]
    assert not (tmp_path / "hls_out.mp4").exists()


@pytest.mark.parametrize(
    "raw_story_or_carousel_fields",
    [
        {
            "story_pin_data": {
                "pages": [
                    {"blocks": [{"type": "story_pin_image_block"}]},
                    {"blocks": [{"type": "story_pin_product_sticker_block"}]},
                ]
            }
        },
        {
            "story_pin_data": {
                "page_count": 2,
                "pages": [{"blocks": [{"type": "story_pin_image_block"}]}],
            }
        },
        {
            "story_pin_data": {
                "pages": [
                    {
                        "blocks": [
                            {"type": "story_pin_image_block"},
                            {"type": "story_pin_video_block", "video": {"video_list": {}}},
                        ]
                    }
                ]
            }
        },
        {
            "story_pin_data": {
                "pages": [
                    {
                        "blocks": [
                            {"type": "story_pin_image_block"},
                            {"type": "story_pin_music_block", "audio": {}},
                        ]
                    }
                ]
            }
        },
        {"pages": [{"id": "page1"}, {"id": "page2"}]},
        {"carousel_data": {"carousel_slots": [{"id": "slot1"}]}},
    ],
)
def test_rejects_raw_story_pages_and_carousel_metadata_even_when_gallery_emits_count_one(
    monkeypatch, raw_story_or_carousel_fields
):
    msgs = _image_gallery_messages()
    for msg in msgs:
        msg[-1].update(raw_story_or_carousel_fields)
    _mock_gallery_dl(monkeypatch, msgs)

    with pytest.raises(ExtractionError, match="only single-image and single native-video"):
        PinterestDriver().extract(PIN_IMAGE_URL)


def test_errors_and_metadata_redact_raw_query_params_fragments_and_subdomains(
    monkeypatch, tmp_path, jpeg_bytes
):
    sensitive_sub = "secret-subdomain-token-777"
    sensitive_query = "SECRET_INVITE_CODE_888"
    sensitive_frag = "SECRET_FRAGMENT_999"

    # 1. Invalid subdomain error must not echo raw subdomain, query, or fragment.
    driver = PinterestDriver()
    bad_sub_url = (
        f"https://{sensitive_sub}.pinterest.com/pin/{PIN_IMAGE_ID}/"
        f"?invite_code={sensitive_query}#{sensitive_frag}"
    )
    with pytest.raises(ExtractionError) as exc_info:
        driver.extract(bad_sub_url)
    err_text = str(exc_info.value)
    assert sensitive_sub not in err_text
    assert sensitive_query not in err_text
    assert sensitive_frag not in err_text

    # 2. Board rejection error must not echo raw query/passcode tokens.
    board_dirty_url = f"https://www.pinterest.com/g1952849/test-/?invite_code={sensitive_query}#{sensitive_frag}"
    with pytest.raises(ExtractionError) as board_exc:
        driver.extract(board_dirty_url)
    assert sensitive_query not in str(board_exc.value)
    assert sensitive_frag not in str(board_exc.value)

    # 3. Successful single-Pin extraction & sidecars must record only canonical Pin URL.
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: _make_response(SAMPLE_IMAGE_CDN, jpeg_bytes, content_type="image/jpeg"),
        },
    )
    valid_dirty_url = (
        f"https://jp.pinterest.com/pin/{PIN_IMAGE_ID}/"
        f"?invite_code={sensitive_query}&utm_source=share#{sensitive_frag}"
    )
    res = process_download(valid_dirty_url, output_dir=str(tmp_path / "redacted_out"), agent_mode=True)
    assert res["status"] == "success"
    serialized = json.dumps(res, ensure_ascii=False)
    assert sensitive_query not in serialized
    assert sensitive_frag not in serialized
    for sidecar_file in res["sidecars"].values():
        p = Path(sidecar_file)
        if p.suffix in {".json", ".md"}:
            txt = p.read_text(encoding="utf-8")
            assert sensitive_query not in txt
            assert sensitive_frag not in txt
            assert PIN_IMAGE_URL in txt


def test_aes128_hls_blocks_ffmpeg_fd_with_zero_ffmpeg_downloader_calls(monkeypatch, tmp_path):
    """Simulate AES-128 HLS when yt-dlp lacks native AES and prove FFmpegFD call count is strictly 0."""
    from yt_dlp.dependencies import Cryptodome
    from yt_dlp.downloader.external import ExternalFD, FFmpegFD

    monkeypatch.setattr(Cryptodome, "AES", None, raising=False)
    ffmpeg_real_dl = MagicMock(side_effect=AssertionError("FFmpegFD.real_download must never be called"))
    ffmpeg_call_dl = MagicMock(side_effect=AssertionError("FFmpegFD._call_downloader must never be called"))
    ext_real_dl = MagicMock(side_effect=AssertionError("ExternalFD.real_download must never be called"))
    monkeypatch.setattr(FFmpegFD, "real_download", ffmpeg_real_dl)
    monkeypatch.setattr(FFmpegFD, "_call_downloader", ffmpeg_call_dl)
    monkeypatch.setattr(ExternalFD, "real_download", ext_real_dl)

    aes_key_url = "https://v1.pinimg.com/videos/iht/hls/11/22/33/aes128.key"
    aes_m3u8 = (
        b"#EXTM3U\n"
        b"#EXT-X-VERSION:3\n"
        b"#EXT-X-TARGETDURATION:4\n"
        + f'#EXT-X-KEY:METHOD=AES-128,URI="{aes_key_url}"\n'.encode("utf-8")
        + b"#EXTINF:4.0,\n"
        b"112233abcdef_000.ts\n"
        b"#EXT-X-ENDLIST\n"
    )

    def handle_aes_request(self, method, url, **kwargs):
        assert kwargs.get("allow_redirects") is False
        if url.startswith("https://www.pinterest.com/resource/PinResource/get/"):
            payload = json.dumps(
                {
                    "resource_response": {
                        "data": {
                            "id": PIN_VIDEO_ID,
                            "title": "Encrypted HLS Pin",
                            "domain": "Uploaded by user",
                            "videos": {
                                "video_list": {
                                    "V_HLSV4": {"url": SAMPLE_HLS_CDN, "duration": 4000}
                                }
                            },
                        }
                    }
                }
            ).encode("utf-8")
            return _make_response(url, payload, content_type="application/json")
        if url == SAMPLE_HLS_CDN:
            return _make_response(url, aes_m3u8, content_type="application/vnd.apple.mpegurl")
        raise AssertionError(f"Key or segment must never be fetched after fail-fast: {url}")

    monkeypatch.setattr(requests.Session, "request", handle_aes_request)
    monkeypatch.setattr(
        requests.Session,
        "get",
        lambda self, url, **kw: handle_aes_request(self, "GET", url, **kw),
    )

    # 1. Blocked during extract() via real YoutubeDL / manifest inspection
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    with pytest.raises(ExtractionError, match="external FFmpeg network downloader is forbidden"):
        PinterestDriver().extract(PIN_VIDEO_URL)

    # 2. Blocked during download_primary() via real YoutubeDL (even without manifest_urls hint)
    hls_asset = TargetAsset(
        filename="content.mp4",
        url=PIN_VIDEO_URL,
        download_strategy="ytdlp",
        download_options={"source_url": PIN_VIDEO_URL, "pin_id": PIN_VIDEO_ID, "format": "bv*+ba/b"},
    )
    with pytest.raises(DownloadError, match="forbidden"):
        PinterestDriver().download_primary(hls_asset, tmp_path / "aes_out.mp4", max_bytes=10 * 1024 * 1024)

    # 3. Defense-in-depth: even if _has_ytdlp_native_aes were mocked True so HlsFD itself tried
    # to delegate to FFmpegFD(self.ydl, self.params), ExternalFD.__init__ guard aborts before real_download!
    monkeypatch.setattr(PinterestDriver, "_has_ytdlp_native_aes", staticmethod(lambda: True))
    with pytest.raises(DownloadError, match="FFmpegFD and external network downloaders are forbidden"):
        PinterestDriver().download_primary(hls_asset, tmp_path / "aes_out2.mp4", max_bytes=10 * 1024 * 1024)

    assert ffmpeg_real_dl.call_count == 0
    assert ffmpeg_call_dl.call_count == 0
    assert ext_real_dl.call_count == 0
    assert not (tmp_path / "aes_out.mp4").exists()
    assert not (tmp_path / "aes_out2.mp4").exists()


def test_audio_only_codeless_direct_mp4_succeeds_without_extm3u_error(
    monkeypatch, tmp_path, media_samples
):
    """Codec-less direct MP4 (V_720P) under -a must never be parsed as an #EXTM3U playlist."""
    import shutil

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    vid_src = tmp_path / "v.mp4"
    aud_src = tmp_path / "a.m4a"
    muxed_mp4 = tmp_path / "muxed.mp4"
    vid_src.write_bytes(media_samples[".mp4"])
    aud_src.write_bytes(media_samples[".m4a"])
    _REAL_SUBPROCESS_RUN(
        [ffmpeg, "-v", "error", "-i", str(vid_src), "-i", str(aud_src), "-c", "copy", str(muxed_mp4)],
        check=True,
    )
    muxed_bytes = muxed_mp4.read_bytes()

    # Case A: Only codec-less direct MP4 (vcodec=None, acodec=None)
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url=SAMPLE_MP4_CDN, ext="mp4"))
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Audio From Direct MP4",
            "formats": [
                {
                    "url": SAMPLE_MP4_CDN,
                    "format_id": "V_720P",
                    "ext": "mp4",
                    "protocol": "https",
                    "width": 1080,
                    "height": 1920,
                }
            ],
        },
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_MP4_CDN: lambda url, kw: _make_response(url, muxed_bytes, content_type="video/mp4"),
        },
    )

    pkg_direct = PinterestDriver().extract(PIN_VIDEO_URL, audio_only=True)
    assert pkg_direct.primary_asset.download_strategy == "http"
    assert pkg_direct.primary_asset.url == SAMPLE_MP4_CDN

    res = process_download(
        PIN_VIDEO_URL,
        output_dir=str(tmp_path / "audio_out"),
        audio_only=True,
        agent_mode=True,
    )
    assert res["status"] == "success"
    assert Path(res["primary_asset"]).suffix in (".m4a", ".mp3")
    assert res["verification"]["valid"] is True

    # Case B: Both HLS (m3u8_native) AND codec-less direct MP4 (V_720P) under audio_only=True
    _mock_gallery_dl(monkeypatch, _video_gallery_messages(media_url="ytdl:" + SAMPLE_HLS_CDN))
    _mock_ytdlp(
        monkeypatch,
        info={
            "id": PIN_VIDEO_ID,
            "extractor_key": "Pinterest",
            "title": "Audio Mixed Pool",
            "formats": [
                {
                    "url": SAMPLE_HLS_CDN,
                    "format_id": "V_HLSV4",
                    "ext": "mp4",
                    "protocol": "m3u8_native",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
                {
                    "url": SAMPLE_MP4_CDN,
                    "format_id": "V_720P",
                    "ext": "mp4",
                    "protocol": "https",
                },
            ],
        },
    )
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_HLS_CDN: _make_response(SAMPLE_HLS_CDN, SAMPLE_VALID_M3U8, content_type="application/vnd.apple.mpegurl"),
            SAMPLE_MP4_CDN: _make_response(SAMPLE_MP4_CDN, muxed_bytes, content_type="video/mp4"),
        },
    )

    pkg_mixed = PinterestDriver().extract(PIN_VIDEO_URL, audio_only=True)
    assert pkg_mixed.primary_asset.download_strategy == "ytdlp"
    assert pkg_mixed.primary_asset.download_options["manifest_urls"] == [SAMPLE_HLS_CDN]


def test_cli_verbose_batch_and_vault_outputs_never_leak_pinterest_query_or_passcodes(
    monkeypatch, tmp_path, jpeg_bytes
):
    secret_pwd = "z9x8p7"
    secret_q1 = "SECRET_PIN_QUERY_111"
    secret_q2 = "SECRET_BOARD_QUERY_222"
    secret_frag = "SECRET_FRAG_333"

    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    dirty_pin = (
        f"分享好图 提取码: {secret_pwd} "
        f"https://jp.pinterest.com/pin/{PIN_IMAGE_ID}/?invite_code={secret_q1}#{secret_frag}"
    )
    dirty_board = (
        f"整板分享 密码: {secret_pwd} "
        f"https://www.pinterest.com/g1952849/test-/?invite_code={secret_q2}#{secret_frag}"
    )

    runner = CliRunner()
    # 1. Batch --json + --vault output
    vault_dir = tmp_path / "vault"
    out_dir = tmp_path / "batch_out"
    batch_res = runner.invoke(
        main,
        [dirty_pin, dirty_board, "-o", str(out_dir), "--vault", str(vault_dir), "--json"],
    )
    assert batch_res.exit_code == 0, batch_res.output
    for secret in (secret_pwd, secret_q1, secret_q2, secret_frag):
        assert secret not in batch_res.output

    batch_data = json.loads(batch_res.output)
    assert batch_data["results"][0]["target"] == PIN_IMAGE_URL
    assert batch_data["results"][1]["target"] == "https://www.pinterest.com/g1952849/test-/"

    vault_notes = list(vault_dir.rglob("*.md"))
    assert vault_notes
    for note in vault_notes:
        note_text = note.read_text(encoding="utf-8")
        for secret in (secret_pwd, secret_q1, secret_q2, secret_frag):
            assert secret not in note_text

    # 2. Human verbose (-v) output
    verbose_res = runner.invoke(
        main,
        [dirty_pin, "-o", str(tmp_path / "verbose_out"), "-v", "--force"],
    )
    assert verbose_res.exit_code == 0, verbose_res.output
    for secret in (secret_pwd, secret_q1, secret_frag):
        assert secret not in verbose_res.output


def test_batch_check_json_survives_malformed_url_and_redacts_secrets(monkeypatch, jpeg_bytes):
    """Malformed IPv6/port URL in batch --check --json must not crash batch JSON output."""
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    secret_q = "BATCH_MALFORMED_SECRET_789"
    malformed_ipv6 = f"https://[unclosed-ipv6/pin/858146903966145189/?invite_code={secret_q}#frag"
    malformed_port = f"https://www.pinterest.com:999999/pin/858146903966145189/?invite_code={secret_q}#frag"

    runner = CliRunner()
    res = runner.invoke(main, [malformed_ipv6, malformed_port, PIN_IMAGE_URL, "--check", "--json"])
    assert res.exit_code == 0, res.output
    assert secret_q not in res.output

    payload = json.loads(res.output)
    assert payload["batch"] is True
    assert payload["total"] == 3
    assert payload["success_count"] == 1
    assert payload["results"][0]["status"] == "error"
    assert payload["results"][1]["status"] == "error"
    assert payload["results"][2]["status"] == "dry_run"
    assert payload["results"][2]["platform"] == "pinterest"


def test_ytdlp_guards_fail_closed_when_interfaces_missing_and_keep_guard_across_overlapping_scopes(
    monkeypatch,
):
    """Missing urlopen/dl/ExternalFD must raise ExtractionError; overlapping scopes must not drop ExternalFD guard."""
    import yt_dlp
    from yt_dlp.downloader.external import ExternalFD, FFmpegFD

    driver = PinterestDriver()

    # 1. Fail-closed when YoutubeDL lacks urlopen
    class NoUrlopenYDL:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def dl(self, *a, **kw):
            return True

    with pytest.raises(ExtractionError, match="urlopen guard interface"):
        driver._install_ytdlp_urlopen_guard(NoUrlopenYDL(), pin_id=PIN_VIDEO_ID, max_bytes=1024, transfer_mode=False)

    # 2. Fail-closed when YoutubeDL lacks dl
    class NoDlYDL:
        def urlopen(self, req):
            pass

    with pytest.raises(ExtractionError, match="downloader guard interface"):
        with driver._forbid_external_network_downloaders(NoDlYDL()):
            pass

    # 3. Fail-closed when ExternalFD interface is unavailable
    monkeypatch.setattr("yt_dlp.downloader.external.ExternalFD", None)
    with yt_dlp.YoutubeDL({"quiet": True}) as real_ydl:
        with pytest.raises(ExtractionError, match="ExternalFD"):
            with driver._forbid_external_network_downloaders(real_ydl):
                pass
    monkeypatch.undo()

    # 4. Overlapping YoutubeDL scopes: exiting scope 1 must NOT disarm scope 2's ExternalFD/FFmpegFD guard
    ffmpeg_real_dl = MagicMock(side_effect=AssertionError("FFmpegFD.real_download must never run"))
    monkeypatch.setattr(FFmpegFD, "real_download", ffmpeg_real_dl)
    orig_init_before = ExternalFD.__init__

    with yt_dlp.YoutubeDL({"quiet": True}) as ydl1, yt_dlp.YoutubeDL({"quiet": True}) as ydl2:
        cm1 = driver._forbid_external_network_downloaders(ydl1)
        cm2 = driver._forbid_external_network_downloaders(ydl2)
        cm1.__enter__()
        try:
            cm2.__enter__()
            try:
                # Exit cm1 FIRST while cm2 is still active!
                cm1.__exit__(None, None, None)
                cm1 = None

                # ydl2 MUST still be protected against FFmpegFD instantiation and dl delegation!
                with pytest.raises(DownloadError, match="forbidden"):
                    FFmpegFD(ydl2, ydl2.params)
                with pytest.raises(DownloadError, match="forbidden"):
                    ydl2.dl("out.mp4", {"url": SAMPLE_HLS_CDN, "protocol": "m3u8"})
            finally:
                cm2.__exit__(None, None, None)
        finally:
            if cm1 is not None:
                cm1.__exit__(None, None, None)

    assert ffmpeg_real_dl.call_count == 0
    assert ExternalFD.__init__ is orig_init_before


def test_illegal_pinterest_urls_never_hit_cached_valid_pin(monkeypatch, tmp_path, jpeg_bytes):
    """Non-standard port, trailing-dot, bad subdomain, and credential URLs must not hit a cached valid Pin."""
    monkeypatch.setattr("cli.resolve_output_directory", lambda *_a, **_kw: tmp_path / "default_cache_dir")
    _mock_gallery_dl(monkeypatch, _image_gallery_messages())
    _mock_http_routes(
        monkeypatch,
        {
            SAMPLE_IMAGE_CDN: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    first = process_download(PIN_IMAGE_URL, agent_mode=True)
    assert first["status"] == "success"

    # Valid regional URL with share params SHOULD hit the canonical Pin cache
    valid_cached = process_download(
        f"https://jp.pinterest.com/pin/{PIN_IMAGE_ID}/?invite_code=ok123#related",
        agent_mode=True,
    )
    assert valid_cached["status"] == "cached"

    # Illegal variants pointing to the same numeric Pin ID MUST NOT hit cache and MUST be rejected
    for illegal_url in (
        f"https://www.pinterest.com:8443/pin/{PIN_IMAGE_ID}/",
        f"http://www.pinterest.com:443/pin/{PIN_IMAGE_ID}/",
        f"https://www.pinterest.com./pin/{PIN_IMAGE_ID}/",
        f"https://unauthorized-sub.pinterest.com/pin/{PIN_IMAGE_ID}/",
        f"https://user:pass@www.pinterest.com/pin/{PIN_IMAGE_ID}/",
    ):
        with pytest.raises(ExtractionError):
            process_download(illegal_url, agent_mode=True)


def test_pinterest_check_strips_signed_query_from_primary_media_url(monkeypatch, jpeg_bytes):
    signed_cdn_url = f"{SAMPLE_IMAGE_CDN}?X-Pin-Signature=SIGNED_CDN_SECRET_444&expires=999999"
    _mock_gallery_dl(monkeypatch, _image_gallery_messages(media_url=signed_cdn_url))
    _mock_http_routes(
        monkeypatch,
        {
            signed_cdn_url: lambda url, kw: _make_response(url, jpeg_bytes, content_type="image/jpeg"),
        },
    )

    runner = CliRunner()
    json_res = runner.invoke(main, [PIN_IMAGE_URL, "--check", "--json"])
    assert json_res.exit_code == 0, json_res.output
    assert "SIGNED_CDN_SECRET_444" not in json_res.output
    parsed = json.loads(json_res.output)
    assert parsed["primary_asset"]["url"] == SAMPLE_IMAGE_CDN

    human_res = runner.invoke(main, [PIN_IMAGE_URL, "--check"])
    assert human_res.exit_code == 0, human_res.output
    assert "SIGNED_CDN_SECRET_444" not in human_res.output
