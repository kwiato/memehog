from memehog.core.downloader import classify_url
from memehog.search.fts import build_match_query


def test_classify_instagram():
    assert classify_url("https://www.instagram.com/reel/xyz/") == "instagram"
    assert classify_url("https://instagram.com/p/abc/") == "instagram"


def test_classify_tiktok():
    assert classify_url("https://www.tiktok.com/@user/video/123") == "tiktok"
    assert classify_url("https://vm.tiktok.com/ZM123/") == "tiktok"


def test_classify_direct():
    assert classify_url("https://example.com/funny.jpg") == "direct"
    assert classify_url("https://cdn.example.com/a/b/meme.mp4?sig=1") == "direct"


def test_classify_generic():
    assert classify_url("https://example.com/some-page") == "generic"


def test_build_match_query_quotes_tokens():
    assert build_match_query("kot w kapeluszu") == '"kot"* "w"* "kapeluszu"*'


def test_build_match_query_strips_fts_operators():
    # Quotes/parens/operators from user input must not break FTS5 syntax
    assert build_match_query('a "b OR c) NOT') == '"a"* "b"* "OR"* "c"* "NOT"*'


def test_build_match_query_empty():
    assert build_match_query("  !!!  ") == ""


# --- yt-dlp runs out of process ----------------------------------------------------

import asyncio  # noqa: E402
import http.server  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from memehog.core import downloader  # noqa: E402
from memehog.core.downloader import DownloadError, download_url  # noqa: E402


@pytest.fixture
def media_server(tmp_path):
    """Plain HTTP server on localhost serving tmp_path/www."""
    root = tmp_path / "www"
    root.mkdir()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(root), **kw)

        def log_message(self, *_):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


async def test_real_ytdlp_downloads_via_subprocess(media_server, tmp_path):
    root, base = media_server
    payload = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048
    (root / "funny-clip.mp4").write_bytes(payload)
    dest = tmp_path / "out"
    dest.mkdir()

    # A page URL (not *.mp4) classifies as "generic" → yt-dlp goes first.
    files = await downloader._download_ytdlp(f"{base}/funny-clip.mp4", dest, None)

    assert len(files) == 1
    assert files[0].path.read_bytes() == payload
    assert files[0].path.parent == dest
    assert files[0].caption == "funny-clip"
    assert files[0].source_url == f"{base}/funny-clip.mp4"
    # The whole point: the extractor zoo never lands in this process.
    assert "yt_dlp" not in sys.modules


async def test_real_ytdlp_error_becomes_download_error(media_server, tmp_path):
    _, base = media_server
    with pytest.raises(DownloadError, match="yt-dlp exited with"):
        await downloader._download_ytdlp(f"{base}/missing.mp4", tmp_path, None)


def test_ytdlp_args_match_the_old_embedded_options(tmp_path):
    args = downloader._ytdlp_args("https://x.test/v", tmp_path, Path("/c.txt"))
    assert args[:3] == [sys.executable, "-m", "yt_dlp"]
    joined = " ".join(args)
    assert f"--output {tmp_path / '%(id)s.%(ext)s'}" in joined
    assert "--playlist-items 1-20" in joined
    for flag in ("--quiet", "--no-warnings", "--no-progress", "--restrict-filenames",
                 "--ignore-config", "--dump-single-json", "--no-simulate"):
        assert flag in args
    assert args[args.index("--cookies") + 1] == "/c.txt"
    assert args[-2:] == ["--", "https://x.test/v"]  # URL can't be read as a flag
    assert "--cookies" not in downloader._ytdlp_args("https://x.test/v", tmp_path, None)


def _fake_ytdlp(tmp_path: Path, body: str) -> list[str]:
    """A stand-in yt-dlp: a python script that gets the same argv."""
    script = tmp_path / "fake_ytdlp.py"
    script.write_text(
        "import json, sys, pathlib, time\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('--output') + 1]\n"
        "url = args[-1]\n" + body
    )
    return [sys.executable, str(script)]


async def test_ytdlp_info_gives_caption_and_uploader(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "YTDLP_CMD", _fake_ytdlp(tmp_path, (
        "d = pathlib.Path(out).parent\n"
        "(d / 'a1.mp4').write_bytes(b'1')\n"
        "(d / 'a2.jpg').write_bytes(b'2')\n"
        "(d / 'a2.info.json').write_text('{}')\n"   # not media → ignored
        "print('[debug] noise')\n"
        "print(json.dumps({'title': '  Kot  ', 'description': 'x',"
        " 'uploader_id': 'kotek', 'id': 'a1'}))\n"
    )))
    dest = tmp_path / "dl"
    dest.mkdir()
    (dest / "old.mp4").write_bytes(b"0")  # existing files are not "new"
    files = await downloader._download_ytdlp("https://t.test/v", dest, None)
    assert [f.path.name for f in files] == ["a1.mp4", "a2.jpg"]
    assert {(f.caption, f.uploader) for f in files} == {("Kot", "kotek")}


async def test_ytdlp_falls_back_to_description(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "YTDLP_CMD", _fake_ytdlp(tmp_path, (
        "(pathlib.Path(out).parent / 'v.mp4').write_bytes(b'1')\n"
        "print(json.dumps({'title': '', 'description': 'opis', 'uploader': 'U'}))\n"
    )))
    (f,) = await downloader._download_ytdlp("https://t.test/v", tmp_path, None)
    assert (f.caption, f.uploader) == ("opis", "U")


async def test_ytdlp_without_json_still_returns_files(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "YTDLP_CMD", _fake_ytdlp(tmp_path, (
        "(pathlib.Path(out).parent / 'v.mp4').write_bytes(b'1')\n"
    )))
    (f,) = await downloader._download_ytdlp("https://t.test/v", tmp_path, None)
    assert f.caption is None and f.uploader is None


async def test_ytdlp_timeout_kills_process(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "YTDLP_CMD", _fake_ytdlp(tmp_path, "time.sleep(30)\n"))
    monkeypatch.setattr(downloader, "SUBPROCESS_TIMEOUT", 0.5)
    with pytest.raises(DownloadError, match="timed out"):
        await downloader._download_ytdlp("https://t.test/v", tmp_path, None)


async def test_generic_url_falls_back_to_gallery_dl(tmp_path, monkeypatch):
    calls = []

    async def fake_ytdlp(url, dest, cookies):
        calls.append("ytdlp")
        raise DownloadError("yt-dlp exited with 1: Unsupported URL")

    async def fake_gdl(url, dest, cookies):
        calls.append("gallery_dl")
        p = dest / "x.jpg"
        p.write_bytes(b"1")
        return [downloader.DownloadedFile(path=p, source_url=url)]

    monkeypatch.setattr(downloader, "_download_ytdlp", fake_ytdlp)
    monkeypatch.setattr(downloader, "_download_gallery_dl", fake_gdl)
    files = await download_url("https://example.com/page", tmp_path / "d")
    assert calls == ["ytdlp", "gallery_dl"] and len(files) == 1

    calls.clear()
    files = await download_url("https://www.instagram.com/p/x/", tmp_path / "d2")
    assert calls == ["gallery_dl"]


async def test_all_strategies_failing_reports_each(tmp_path, monkeypatch):
    async def boom(url, dest, cookies):
        raise DownloadError("nope")

    async def empty(url, dest, cookies):
        return []

    monkeypatch.setattr(downloader, "_download_ytdlp", boom)
    monkeypatch.setattr(downloader, "_download_gallery_dl", empty)
    with pytest.raises(DownloadError) as exc:
        await download_url("https://vm.tiktok.com/x/", tmp_path / "d")
    assert "nope" in str(exc.value) and "no media files produced" in str(exc.value)
