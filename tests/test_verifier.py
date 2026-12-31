"""
Unit Tests for Content Integrity Verifier
"""
import io
import json
import locale
import shutil
import subprocess
from unittest.mock import patch
import zipfile
from pathlib import Path
from PIL import Image
import pytest
from core.verifier import Verifier, detect_ebook_format

def test_verify_html_trap_detection(tmp_path):
    fake_file = tmp_path / "book.pdf"
    fake_file.write_bytes(b"<!DOCTYPE html><html><body>403 Forbidden Captcha</body></html>")
    res = Verifier.verify(fake_file, expected_ext="pdf")
    assert not res.valid
    assert res.detected_type == "html_trap"

def test_verify_pdf_valid(tmp_path):
    pdf_file = tmp_path / "valid.pdf"
    # Basic minimal valid PDF
    pdf_content = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n190\n%%EOF"
    )
    pdf_file.write_bytes(pdf_content)
    res = Verifier.verify(pdf_file, expected_ext="pdf")
    assert res.valid
    assert res.detected_type == "pdf"

def test_verify_pdf_truncated(tmp_path):
    truncated = tmp_path / "truncated.pdf"
    truncated.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\nsome incomplete stream data without eof")
    res = Verifier.verify(truncated, expected_ext="pdf")
    assert not res.valid
    assert res.detected_type == "truncated_pdf"

def test_verify_zip_and_epub(tmp_path, ebook_payload):
    epub_file = tmp_path / "sample.epub"
    epub_file.write_bytes(ebook_payload("epub"))
    res = Verifier.verify(epub_file, expected_ext="epub")
    assert res.valid
    assert res.detected_type == "epub"
    assert res.details == {"file_count": 4, "title": "Minimal Book",
                           "author": "Test Author", "spine_count": 1}


@pytest.mark.parametrize("actual,declared", [("epub", "pdf"), ("pdf", "epub"), ("pdf", "pdf")])
def test_detect_ebook_format_ignores_suffix(tmp_path, ebook_payload, actual, declared):
    path = tmp_path / f"book.{declared}"
    payload = ebook_payload(actual)
    path.write_bytes(payload)
    assert detect_ebook_format(path) == actual
    assert path.read_bytes() == payload
    assert Verifier.verify(path, expected_ext=actual).valid


@pytest.mark.parametrize("marker", [None, b"application/zip", b"application/epub+zip\n"])
def test_detect_ebook_format_rejects_ordinary_zip(tmp_path, marker):
    path = tmp_path / "ordinary.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("hello.txt", "Not an ebook")
        if marker is not None:
            archive.writestr("mimetype", marker)
    assert detect_ebook_format(path) is None
    assert not Verifier.verify(path).valid
    assert Verifier.verify(path, expected_ext="zip").valid


@pytest.mark.parametrize("missing", ["mimetype", "META-INF/container.xml", "OEBPS/book.opf",
                                    "OEBPS/text/chapter.xhtml"])
def test_epub_rejects_missing_required_members(tmp_path, epub_members, missing):
    del epub_members[missing]
    path = tmp_path / "missing.epub"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in epub_members.items():
            archive.writestr(name, content)
    assert not Verifier.verify(path).valid


@pytest.mark.parametrize("member,old,new", [
    ("mimetype", b"application/epub+zip", b"application/zip"),
    ("META-INF/container.xml", b"application/oebps-package+xml", b"text/plain"),
    ("META-INF/container.xml", b"OEBPS/book.opf", b"../book.opf"),
    ("META-INF/container.xml", b"</container>", b""),
    ("OEBPS/book.opf", b'idref="chapter"', b'idref="missing"'),
    ("OEBPS/book.opf", b'<itemref idref="chapter"/>', b""),
    ("OEBPS/book.opf", b'<item id="chapter" href="text/chapter.xhtml" media-type="application/xhtml+xml"/>', b""),
    ("OEBPS/book.opf", b"text/chapter.xhtml", b"../../chapter.xhtml"),
    ("OEBPS/book.opf", b"text/chapter.xhtml", b"%2e%2e/%2e%2e/chapter.xhtml"),
    ("OEBPS/book.opf", b"text/chapter.xhtml", b"/chapter.xhtml"),
    ("OEBPS/book.opf", b"</package>", b""),
    ("OEBPS/text/chapter.xhtml", b"Readable chapter text.", b""),
    ("OEBPS/text/chapter.xhtml", b"</html>", b""),
])
def test_epub_rejects_invalid_structure(tmp_path, epub_members, member, old, new):
    epub_members[member] = epub_members[member].replace(old, new)
    path = tmp_path / "invalid.epub"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in epub_members.items():
            archive.writestr(name, content)
    result = Verifier.verify(path)
    assert not result.valid
    assert result.detected_type == "invalid_epub"


def test_epub_normalizes_relative_member_paths(tmp_path, epub_members):
    epub_members["OEBPS/book.opf"] = epub_members["OEBPS/book.opf"].replace(
        b"text/chapter.xhtml", b"text/../text/chapter.xhtml")
    path = tmp_path / "normalized.epub"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in epub_members.items():
            archive.writestr(name, content)
    assert Verifier.verify(path).valid

def test_verify_image(tmp_path):
    img_file = tmp_path / "cover.png"
    img = Image.new("RGB", (100, 100), color="blue")
    img.save(img_file, format="PNG")

    res = Verifier.verify(img_file, expected_ext="png")
    assert res.valid
    assert "png" in res.detected_type

def test_verify_size_mismatch(tmp_path):
    file_path = tmp_path / "data.bin"
    file_path.write_bytes(b"12345")
    res = Verifier.verify(file_path, expected_size=100)
    assert not res.valid
    assert res.detected_type == "size_mismatch"


def test_verify_font_magic_bytes_and_jsdelivr_limit_trap(tmp_path):
    ttf_file = tmp_path / "LXGWWenKai-Regular.ttf"
    ttf_file.write_bytes(b"\x00\x01\x00\x00\x00\x10\x01\x00\x00\x04\x00\x00GPOS")
    res_ttf = Verifier.verify(ttf_file)
    assert res_ttf.valid
    assert res_ttf.detected_type == "font/ttf"

    otf_file = tmp_path / "NotoSansCJKsc-Regular.otf"
    otf_file.write_bytes(b"OTTO\x00\x12\x01\x00\x00\x04\x00\x20CFF ")
    res_otf = Verifier.verify(otf_file)
    assert res_otf.valid
    assert res_otf.detected_type == "font/otf"

    woff2_file = tmp_path / "Inter.woff2"
    woff2_file.write_bytes(b"wOF2\x00\x01\x00\x00\x00\x00\x12\x34")
    res_woff2 = Verifier.verify(woff2_file)
    assert res_woff2.valid
    assert res_woff2.detected_type == "font/woff2"

    trap_file = tmp_path / "TooLarge.ttf"
    trap_file.write_bytes(b"File size exceeded the configured limit of 20 MB.")
    res_trap = Verifier.verify(trap_file)
    assert not res_trap.valid
    assert "corrupted_font" in res_trap.detected_type


def _patch_cp936_text_encoding(monkeypatch) -> None:
    """Simulate Windows Simplified Chinese (GBK/cp936) default subprocess text decoding."""
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp936", raising=False)
    monkeypatch.setattr(locale, "getencoding", lambda: "cp936", raising=False)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "cp936")


def test_verify_mp4_chinese_and_emoji_title_under_cp936(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and ffprobe are required for real-media integration tests")

    mp4_file = tmp_path / "中文视频_🎬.mp4"
    subprocess.run(
        [
            ffmpeg, "-v", "error", "-f", "lavfi", "-i",
            "color=black:size=32x32:duration=0.3", "-c:v", "mpeg4",
            "-metadata", "title=中文标题🎬🎧测试",
            str(mp4_file),
        ],
        check=True,
    )
    probe_cmd = [
        ffprobe, "-v", "error", "-count_packets", "-show_streams", "-show_format",
        "-of", "json", str(mp4_file),
    ]
    raw_stdout = subprocess.run(probe_cmd, capture_output=True, check=True).stdout
    with pytest.raises(UnicodeDecodeError):
        raw_stdout.decode("cp936")

    _patch_cp936_text_encoding(monkeypatch)

    res = Verifier.verify(mp4_file)
    assert res.valid, res.error_message
    assert res.detected_type == "video/mp4"
    assert res.size_bytes == mp4_file.stat().st_size
    assert res.details["level"] == "media-structure"
    assert res.details["duration_seconds"] > 0
    assert res.details["stream_count"] == 1
    assert res.details["has_audio"] is False


def test_verify_mp3_audio_valid(tmp_path, media_samples, monkeypatch):
    _patch_cp936_text_encoding(monkeypatch)
    mp3_file = tmp_path / "sample.mp3"
    mp3_file.write_bytes(media_samples[".mp3"])

    res = Verifier.verify(mp3_file)
    assert res.valid, res.error_message
    assert res.detected_type == "audio/mp3"
    assert res.size_bytes == len(media_samples[".mp3"])
    assert res.details["level"] == "media-structure"
    assert res.details["duration_seconds"] > 0
    assert res.details["stream_count"] == 1
    assert res.details["has_audio"] is True


def test_verify_webm_audio_only_promoted_to_audio(tmp_path, media_samples, monkeypatch):
    _patch_cp936_text_encoding(monkeypatch)
    webm_file = tmp_path / "audio_only.webm"
    webm_file.write_bytes(media_samples[".webm"])

    res = Verifier.verify(webm_file)
    assert res.valid, res.error_message
    assert res.detected_type == "audio/webm"
    assert res.size_bytes == len(media_samples[".webm"])
    assert res.details["level"] == "media-structure"
    assert res.details["duration_seconds"] > 0
    assert res.details["stream_count"] == 1
    assert res.details["has_audio"] is True


def test_verify_webm_corrupted_opus_packet_rejected(tmp_path, media_samples):
    data = bytearray(media_samples[".webm"])
    # Corrupt the 2nd Matroska SimpleBlock (0xA3) Opus TOC byte to code=3 with frame_count=0
    blocks_seen = 0
    mutated = False
    idx = data.find(b"\xa3")
    while idx != -1 and not mutated:
        for off in range(idx + 6, min(idx + 10, len(data) - 2)):
            if data[off - 4] == 0x81 and data[off - 1] == 0x80:
                blocks_seen += 1
                if blocks_seen == 2:
                    data[off] = (data[off] & 0xFC) | 0x03
                    data[off + 1] = 0x00
                    mutated = True
                    break
        idx = data.find(b"\xa3", idx + 1)
    assert mutated, "Expected to locate 2nd Opus SimpleBlock in sample.webm"

    bad_webm = tmp_path / "corrupt_packet.webm"
    bad_webm.write_bytes(bytes(data))
    res = Verifier.verify(bad_webm)
    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message == "ffprobe reported invalid or truncated media"


def test_verify_media_corrupted_stream_rejected(tmp_path, media_samples):
    corrupted_mp4 = tmp_path / "corrupted.mp4"
    corrupted_mp4.write_bytes(media_samples[".mp4"][:48] + b"\xff\x00\xfe\x01" * 16)

    res = Verifier.verify(corrupted_mp4)
    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message == "ffprobe reported invalid or truncated media"


@pytest.mark.parametrize("ext,codec_type,expected_detected,expected_msg", [
    ("mp4", "video", "corrupted_video", "No readable video packets"),
    ("mp3", "audio", "corrupted_audio", "No readable audio packets"),
])
def test_verify_media_zero_packets_rejected(tmp_path, ext, codec_type, expected_detected, expected_msg):
    media_file = tmp_path / f"empty_packets.{ext}"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    payload = json.dumps({
        "streams": [{"codec_type": codec_type, "nb_read_packets": "0", "duration": "1.0"}],
        "format": {"format_name": "mov,mp4" if ext == "mp4" else "mp3", "duration": "1.0"},
    }).encode("utf-8")
    completed = subprocess.CompletedProcess(args=["ffprobe"], returncode=0, stdout=payload, stderr=b"")

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed) as run_mock:
        res = Verifier.verify(media_file)

    assert "text" not in run_mock.call_args.kwargs
    assert "encoding" not in run_mock.call_args.kwargs
    assert run_mock.call_args.kwargs.get("capture_output") is True
    assert not res.valid
    assert res.detected_type == expected_detected
    assert res.error_message == expected_msg


def test_verify_media_nonzero_returncode_rejected(tmp_path):
    media_file = tmp_path / "broken_exit.mp4"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    valid_looking_stdout = json.dumps({
        "streams": [{"codec_type": "video", "nb_read_packets": "10", "duration": "1.0"}],
        "format": {"format_name": "mov,mp4", "duration": "1.0"},
    }).encode("utf-8")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=1, stdout=valid_looking_stdout, stderr=b""
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed):
        res = Verifier.verify(media_file)

    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message == "ffprobe reported invalid or truncated media"


@pytest.mark.parametrize("whitespace_stderr", [b"", b"   \r\n\t  "])
def test_verify_media_whitespace_stderr_allows_valid_json_bytes(tmp_path, whitespace_stderr):
    media_file = tmp_path / "clean.mp4"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    payload = json.dumps(
        {
            "streams": [{"codec_type": "video", "nb_read_packets": "9", "duration": "0.30"}],
            "format": {
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                "duration": "0.30",
                "tags": {"title": "中文标题🎬"},
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=0, stdout=payload, stderr=whitespace_stderr
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed):
        res = Verifier.verify(media_file)

    assert res.valid, res.error_message
    assert res.detected_type == "video/mp4"
    assert res.details["duration_seconds"] == pytest.approx(0.30)


@pytest.mark.parametrize("nonempty_stderr", [
    b"[mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] moov atom not found\n",
    b" \xcf\xb5\xcd\xb3\xb4\xed\xce\xf3\xff\xfe\r\n ",
])
def test_verify_media_nonempty_stderr_rejected_without_decode_error(tmp_path, nonempty_stderr):
    media_file = tmp_path / "stderr_error.mp4"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    payload = json.dumps({
        "streams": [{"codec_type": "video", "nb_read_packets": "5", "duration": "1.0"}],
        "format": {"format_name": "mov,mp4", "duration": "1.0"},
    }).encode("utf-8")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=0, stdout=payload, stderr=nonempty_stderr
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed):
        res = Verifier.verify(media_file)

    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message == "ffprobe reported invalid or truncated media"


@pytest.mark.parametrize("bad_stdout", [
    b"{truncated json",
    b'{"streams": [], "title": "\xff\xfe"}',
])
def test_verify_media_invalid_json_or_bad_utf8_rejected(tmp_path, bad_stdout):
    media_file = tmp_path / "bad_json.mp4"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=0, stdout=bad_stdout, stderr=b""
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed):
        res = Verifier.verify(media_file)

    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message


@pytest.mark.parametrize("filename", ["video.mp4", "audio.mp3"])
def test_verify_media_missing_ffprobe_returns_unverified(tmp_path, filename):
    media_file = tmp_path / filename
    media_file.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00")

    with patch("core.verifier.shutil.which", return_value=None), \
         patch("core.verifier.subprocess.run") as run_mock:
        res = Verifier.verify(media_file)

    run_mock.assert_not_called()
    assert not res.valid
    assert res.detected_type == "unverified_media"
    assert "ffprobe is required" in (res.error_message or "")


@pytest.mark.parametrize("filename,expected_detected", [
    ("slow.mp4", "corrupted_video"),
    ("slow.mp3", "corrupted_audio"),
])
def test_verify_media_timeout_returns_corrupted(tmp_path, filename, expected_detected):
    media_file = tmp_path / filename
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    timeout_exc = subprocess.TimeoutExpired(
        cmd=["ffprobe", str(media_file)],
        timeout=60,
        output=b"\xff\xfe",
        stderr=b"\x80\x81",
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", side_effect=timeout_exc):
        res = Verifier.verify(media_file)

    assert not res.valid
    assert res.detected_type == expected_detected
    assert "timed out" in (res.error_message or "")


def test_verify_media_ffmpeg8_opus_eof_flush_stderr_accepted(tmp_path):
    webm_file = tmp_path / "audio_only.webm"
    webm_file.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
    payload = json.dumps({
        "library_versions": [{"name": "libavcodec", "major": 62, "minor": 11, "micro": 100}],
        "streams": [{"codec_type": "audio", "codec_name": "opus", "nb_read_packets": "16"}],
        "format": {"format_name": "matroska,webm", "duration": "0.308000"},
    }).encode("utf-8")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"],
        returncode=0,
        stdout=payload,
        stderr=b"[opus @ 0x7f1234567890] Error parsing Opus packet header.\n",
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed) as run_mock:
        res = Verifier.verify(webm_file)

    cmd_args = run_mock.call_args.args[0]
    assert "repeat+error" in cmd_args
    assert "-show_versions" in cmd_args
    assert res.valid, res.error_message
    assert res.detected_type == "audio/webm"
    assert res.details["duration_seconds"] == pytest.approx(0.308)


@pytest.mark.parametrize("lavc_major,nb_packets,stderr_bytes", [
    # Non-FFmpeg-8 (FFmpeg 7 libavcodec 61 / FFmpeg 9 libavcodec 63) must reject Opus header errors
    (61, "16", b"[opus @ 0x7f1] Error parsing Opus packet header.\n"),
    (63, "16", b"[opus @ 0x7f1] Error parsing Opus packet header.\n"),
    # Real packet corruption + EOF flush (>1 error for 1 Opus stream, or repeated message) must be rejected
    (62, "15", b"[opus @ 0x7f1] Error parsing Opus packet header.\n[opus @ 0x7f1] Error parsing Opus packet header.\n"),
    (62, "15", b"[opus @ 0x7f1] Error parsing Opus packet header.\n    Last message repeated 1 times\n"),
    # Real container truncation alongside Opus stream on FFmpeg 8 must be rejected
    (62, "8", b"[matroska,webm @ 0x7f1] File ended prematurely\n[opus @ 0x7f1] Error parsing Opus packet header.\n"),
    (62, "8", b"Truncating packet of size 17 to 12\n"),
    # Zero readable packets on FFmpeg 8 must be rejected
    (62, "0", b"[opus @ 0x7f1] Error parsing Opus packet header.\n"),
])
def test_verify_media_ffmpeg8_opus_still_rejects_real_corruption(tmp_path, lavc_major, nb_packets, stderr_bytes):
    webm_file = tmp_path / "broken.webm"
    webm_file.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
    payload = json.dumps({
        "library_versions": [{"name": "libavcodec", "major": lavc_major, "minor": 0, "micro": 100}],
        "streams": [{"codec_type": "audio", "codec_name": "opus", "nb_read_packets": nb_packets}],
        "format": {"format_name": "matroska,webm", "duration": "0.308000"},
    }).encode("utf-8")
    completed = subprocess.CompletedProcess(
        args=["ffprobe"], returncode=0, stdout=payload, stderr=stderr_bytes
    )

    with patch("core.verifier.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("core.verifier.subprocess.run", return_value=completed):
        res = Verifier.verify(webm_file)

    assert not res.valid
    assert res.detected_type == "corrupted_video"
    assert res.error_message == "ffprobe reported invalid or truncated media"



