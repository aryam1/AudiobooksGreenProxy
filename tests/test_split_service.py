"""End-to-end tests: real ffmpeg, a fake Audiobookshelf server and the proxy app."""

import asyncio
import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

import audiobookshelf.redused_api as abs_api
import audiobookshelf.split_service as split_api
import books_proxy
from audiobookshelf.split_cache import SplitCache
from audiobookshelf.split_config import SplitConfig
from audiobookshelf.split_service import SplitService

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg is required",
)

BOOK = "li_test"
INO = "77"
CHAPTERS = [(0, "Opening Credits"), (12.5, "Chapter One"), (200.3, "Chapter Two")]
DURATION = 420.0


# *****************************************************************************
# Fixtures


@pytest.fixture(scope="session")
def m4b(tmp_path_factory):
    folder = tmp_path_factory.mktemp("media")
    meta = folder / "meta.txt"
    lines = [";FFMETADATA1", "title=Test Book"]
    bounds = [start for start, _ in CHAPTERS] + [DURATION]
    for (start, title), end in zip(CHAPTERS, bounds[1:]):
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}"]
        lines += [f"END={int(end * 1000)}", f"title={title}"]
    meta.write_text("\n".join(lines) + "\n")
    cover = folder / "cover.jpg"
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", str(cover))
    book = folder / "book.m4b"
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={DURATION}",
        "-i", str(cover), "-i", str(meta),
        "-map", "0:a", "-map", "1:v", "-map_metadata", "2", "-map_chapters", "2",
        "-c:a", "aac", "-b:a", "48k", "-c:v", "copy",
        "-disposition:v:0", "attached_pic", "-f", "mp4", str(book),
    )
    return book


@pytest.fixture(scope="session")
def fake_abs(m4b):
    state = {"downloads": 0}
    item = {
        "id": BOOK,
        "media": {
            "metadata": {"title": "Test Book", "authors": [{"name": "Test Author"}]},
            "chapters": [
                {"id": i, "start": start, "end": start + 1, "title": title}
                for i, (start, title) in enumerate(CHAPTERS)
            ],
            "audioFiles": [
                {
                    "ino": INO,
                    "index": 1,
                    "duration": DURATION,
                    "codec": "aac",
                    "metadata": {
                        "filename": "book.m4b",
                        "ext": ".m4b",
                        "size": m4b.stat().st_size,
                        "mtimeMs": 1000,
                        "path": "/audiobooks/Test/book.m4b",
                    },
                }
            ],
        },
    }
    users = {"Bearer good": True, "Bearer nodl": False}
    abs_app = FastAPI()

    def check(authorization):
        if authorization not in users:
            raise HTTPException(status_code=401, detail="Unauthorized")

    @abs_app.get("/api/me")
    async def me(authorization: str = Header(None)):
        check(authorization)
        return {"id": "u", "permissions": {"download": users[authorization]}}

    @abs_app.get("/api/items/{item_id}")
    async def get_item(item_id: str, authorization: str = Header(None)):
        check(authorization)
        if item_id != BOOK:
            raise HTTPException(status_code=404, detail="Not found")
        return item

    @abs_app.get("/api/items/{item_id}/file/{ino}/download")
    async def download(item_id: str, ino: str, authorization: str = Header(None)):
        check(authorization)
        if not users[authorization]:
            raise HTTPException(status_code=403)
        state["downloads"] += 1
        return FileResponse(m4b, media_type="audio/mp4")

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(abs_app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    state["url"] = f"http://127.0.0.1:{port}"
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def make_client(fake_abs, tmp_path, monkeypatch):
    monkeypatch.setattr(abs_api, "sanitze_server_name", lambda server: fake_abs["url"])
    clients = []

    def factory(**overrides):
        options = dict(
            enabled=True,
            min_file_mb=0,
            min_duration_min=0,
            min_segment_sec=10,
            cache_dir=str(tmp_path / "cache"),
        )
        options.update(overrides)
        service = SplitService(SplitConfig(**options).check_ffmpeg())
        monkeypatch.setattr(split_api, "split_service", service)
        client = TestClient(books_proxy.app)
        client.__enter__()
        clients.append(client)
        return client, service

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


# *****************************************************************************
# Helpers


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:format_tags=title,album,artist,track:stream=codec_type,codec_name",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _list(client, token="good", split=1):
    return client.get(
        "/audiobookshelf/book",
        params={"server": "x", "book_id": BOOK, "split": split, "skip": 0, "limit": 30},
        headers={"Authorization": f"Bearer {token}"},
    )


def _segment(client, file_id, token="good"):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.get(
        "/audiobookshelf/split_file",
        params={"server": "x", "book_id": BOOK, "file_id": file_id},
        headers=headers,
    )


def _wait_for(condition, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


# *****************************************************************************
# Tests


def test_split_list_prefetch_and_download(make_client, tmp_path, fake_abs):
    client, service = make_client()
    resp = _list(client)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3 and data["title"] == "Test Book"
    files = data["files"]
    assert [f["filename"] for f in files] == [
        "001 Opening Credits.m4a",
        "002 Chapter One.m4a",
        "003 Chapter Two.m4a",
    ]
    assert [f["id"] for f in files] == ["77_0_12500", "77_12500_200300", "77_200300_420000"]
    assert all(f["source"] == "proxy" for f in files)
    assert sum(f["duration"] for f in files) == 420

    # the list request alone prepares the whole book and drops the source copy
    book_dir = tmp_path / "cache" / BOOK
    assert _wait_for(lambda: len(list(book_dir.rglob("*.m4a"))) == 3)
    assert _wait_for(lambda: not list(book_dir.rglob("source*")))
    assert (book_dir / ".sync_started").exists()

    resp = _segment(client, files[2]["id"])
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mp4"
    assert int(resp.headers["content-length"]) == len(resp.content)
    out = tmp_path / "out.m4a"
    out.write_bytes(resp.content)
    probe = _probe(out)
    assert [s["codec_type"] for s in probe["streams"]] == ["audio"]  # cover dropped
    assert float(probe["format"]["duration"]) == pytest.approx(219.7, abs=0.1)
    tags = probe["format"]["tags"]
    assert tags["title"] == "Chapter Two" and tags["album"] == "Test Book"
    assert tags["artist"] == "Test Author" and tags["track"] == "3/3"


def test_plain_list_when_split_not_requested(make_client):
    client, _ = make_client()
    files = _list(client, split=0).json()["files"]
    assert files == [{"filename": "book.m4b", "duration": 420.0, "id": INO}]


def test_disabled_proxy_ignores_split_and_refuses_segments(make_client):
    client, _ = make_client(enabled=False)
    assert _list(client).json()["files"][0]["id"] == INO
    assert _segment(client, "77_0_12500").status_code == 404


def test_split_always_without_parameter(make_client):
    client, _ = make_client(always=True)
    assert len(_list(client, split=0).json()["files"]) == 3


def test_segment_auth_and_validation(make_client):
    client, _ = make_client()
    assert _segment(client, "77_0_12500", token=None).status_code == 401
    assert _segment(client, "77_0_12500", token="bad").status_code == 401
    assert _segment(client, "77_0_12500", token="nodl").status_code == 403
    assert _segment(client, "not-a-segment").status_code == 400
    assert _segment(client, "99_0_12500").status_code == 404  # other file
    assert _segment(client, "77_0_999999").status_code == 404  # past the end
    resp = client.get(
        "/audiobookshelf/split_file",
        params={"server": "x", "book_id": "../etc", "file_id": "77_0_12500"},
        headers={"Authorization": "Bearer good"},
    )
    assert resp.status_code == 400


def test_stale_segment_id_is_still_served(make_client, tmp_path):
    # e.g. chapters edited in ABS after the watch stored its file list
    client, _ = make_client()
    resp = _segment(client, "77_100000_150000")
    assert resp.status_code == 200
    out = tmp_path / "stale.m4a"
    out.write_bytes(resp.content)
    probe = _probe(out)
    assert float(probe["format"]["duration"]) == pytest.approx(50, abs=0.1)
    assert probe["format"]["tags"]["title"] == "Chapter One"


def test_window_purge_then_regenerate(make_client, tmp_path, fake_abs):
    client, service = make_client(cache_window_min=0.02)  # 1.2 s
    book_dir = tmp_path / "cache" / BOOK
    assert _segment(client, "77_0_12500").status_code == 200
    _wait_for(lambda: not service.cache._tasks)  # let the background job finish
    assert book_dir.exists()

    time.sleep(1.5)
    client.portal.call(service.cache.purge_expired)
    assert not book_dir.exists()

    downloads = fake_abs["downloads"]
    assert _segment(client, "77_0_12500").status_code == 200
    assert fake_abs["downloads"] == downloads + 1


# *****************************************************************************
# Cache bookkeeping (no network)


def _cache(tmp_path, window_min=0.01):
    return SplitCache(SplitConfig(cache_dir=str(tmp_path / "c"), cache_window_min=window_min))


def test_purge_waits_for_active_requests(tmp_path):
    async def scenario():
        cache = _cache(tmp_path)
        cache.open_window("b1")
        cache.enter("b1")
        await asyncio.sleep(0.7)
        await cache.purge_expired()
        assert (tmp_path / "c" / "b1").exists()  # still in use
        await cache.leave("b1")
        assert not (tmp_path / "c" / "b1").exists()  # purged once released

    asyncio.run(scenario())


def test_window_is_not_extended_and_survives_restart(tmp_path):
    cache = _cache(tmp_path, window_min=60)
    cache.open_window("b1")
    started = cache.window_started("b1")
    time.sleep(0.01)
    cache.open_window("b1")
    assert cache.window_started("b1") == started
    assert _cache(tmp_path, window_min=60).window_started("b1") == started


def test_expired_window_reopens_for_a_new_sync(tmp_path):
    cache = _cache(tmp_path)
    cache.open_window("b1")
    started = cache.window_started("b1")
    time.sleep(0.7)
    cache.open_window("b1")
    assert cache.window_started("b1") > started


def test_cleanup_partial_files(tmp_path):
    cache = _cache(tmp_path)
    folder = tmp_path / "c" / "b1" / "77-1-1"
    folder.mkdir(parents=True)
    (folder / "source.m4b.part").write_bytes(b"x")
    (folder / "0_1000.m4a.tmp").write_bytes(b"x")
    (folder / "0_1000.m4a").write_bytes(b"x")
    cache.cleanup_partial_files()
    assert [p.name for p in folder.iterdir()] == ["0_1000.m4a"]


def test_size_cap_purges_oldest_first(tmp_path):
    async def scenario():
        cache = SplitCache(
            SplitConfig(cache_dir=str(tmp_path / "c"), cache_window_min=60, cache_max_gb=1.5e-6)
        )
        for name in ["old", "new"]:
            cache.open_window(name)
            (tmp_path / "c" / name / "data").write_bytes(b"x" * 1000)
            await asyncio.sleep(0.01)
        await cache.purge_expired()
        assert not (tmp_path / "c" / "old").exists()
        assert (tmp_path / "c" / "new").exists()

    asyncio.run(scenario())
