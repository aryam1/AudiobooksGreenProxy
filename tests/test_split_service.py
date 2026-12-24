"""End-to-end tests: real ffmpeg, a fake Audiobookshelf server and the proxy app."""

import asyncio
import logging
import time

import pytest

from audiobookshelf.split_cache import SplitCache, TrackedFileResponse
from audiobookshelf.split_config import SplitConfig
from audiobookshelf.split_service import _hide_routine_requests
from tests.helpers import BOOK, INO, probe, requires_ffmpeg, wait_for

pytestmark = requires_ffmpeg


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
    assert wait_for(lambda: len(list(book_dir.rglob("*.m4a"))) == 3)
    assert wait_for(lambda: not list(book_dir.rglob("source*")))
    assert (book_dir / ".sync_started").exists()

    resp = _segment(client, files[2]["id"])
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mp4"
    assert int(resp.headers["content-length"]) == len(resp.content)
    out = tmp_path / "out.m4a"
    out.write_bytes(resp.content)
    info = probe(out)
    assert [s["codec_type"] for s in info["streams"]] == ["audio"]  # cover dropped
    assert float(info["format"]["duration"]) == pytest.approx(219.7, abs=0.1)
    tags = info["format"]["tags"]
    assert tags["title"] == "Chapter Two" and tags["album"] == "Test Book"
    assert tags["artist"] == "Test Author" and tags["track"] == "3/3"


def test_ready_is_logged_only_when_something_was_cut(make_client, caplog):
    caplog.set_level("INFO", logger="audiobookshelf.split_cache")
    client, service = make_client()
    files = _list(client).json()["files"]
    assert wait_for(lambda: "is ready: 3 segments" in caplog.text)
    for file in files:
        assert _segment(client, file["id"]).status_code == 200
        assert wait_for(lambda: not service.cache._tasks)
    assert caplog.text.count("is ready") == 1


def test_transfers_are_logged_by_name(make_client, caplog):
    caplog.set_level("INFO", logger="audiobookshelf")
    client, _ = make_client()
    for _ in range(2):
        assert _segment(client, "77_12500_200300").status_code == 200
    lines = [r.getMessage() for r in caplog.records if " file 2/3 " in r.getMessage()]
    assert len(lines) == 2
    assert lines[0].startswith('"Test Book" file 2/3 (Chapter One): ')
    assert lines[0].endswith(" MB") and lines[1].endswith(" MB, requested again")


@pytest.mark.parametrize(
    "path, status, shown",
    [
        ("/api/items/b/file/77_0_12500/download", 200, False),
        ("/audiobookshelf/split_file?book_id=b", 200, False),
        ("/api/items/b/file/77_0_12500/download", 403, True),
        ("/api/items/b/file/77/download", 200, False),
        ("/api/items/b/file/77/download", 502, True),
        ("/api/me/progress/b", 404, False),
        ("/api/me/progress/b", 401, True),
        ("/api/items/b/play", 404, True),
        ("/audiobookshelf/playlist?server=x&playlist_id=p", 200, False),
        ("/audiobookshelf/playlist?server=x&playlist_id=p", 401, True),
        ("/audiobookshelf/login", 200, False),
        ("/api/me/progress/b", 200, False),
        ("/api/items/b/cover?width=133", 200, False),
        ("/", 200, True),
    ],
)
def test_access_log_hides_only_successful_routine_requests(path, status, shown):
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "", ("ip", "GET", path, "1.1", status), None
    )
    assert _hide_routine_requests(record) is shown


@pytest.mark.parametrize("disconnect", [False, True])
def test_lost_connection_is_reported(tmp_path, disconnect):
    path = tmp_path / "chapter.m4a"
    path.write_bytes(b"x" * 1_000_000)
    reports = []

    async def scenario():
        gone = asyncio.Event()

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if disconnect and message["type"] == "http.response.body":
                gone.set()
            await asyncio.sleep(0.01)

        async def finish():
            reports.append("finished")

        response = TrackedFileResponse(
            path, on_finish=finish, on_report=lambda *args: reports.append(args)
        )
        await response({"type": "http", "method": "GET", "headers": []}, receive, send)

    asyncio.run(scenario())
    (sent, complete, _), last = reports
    assert last == "finished"
    assert complete is not disconnect
    assert sent < 1_000_000 if disconnect else sent == 1_000_000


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
    info = probe(out)
    assert float(info["format"]["duration"]) == pytest.approx(50, abs=0.1)
    assert info["format"]["tags"]["title"] == "Chapter One"


def test_window_purge_then_regenerate(make_client, tmp_path, fake_abs):
    client, service = make_client(cache_window_min=0.02)  # 1.2 s
    book_dir = tmp_path / "cache" / BOOK
    assert _segment(client, "77_0_12500").status_code == 200
    wait_for(lambda: not service.cache._tasks)  # let the background job finish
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


def test_missing_mapped_source_is_reported_once(tmp_path, caplog):
    library = tmp_path / "library"
    cache = SplitCache(
        SplitConfig(
            cache_dir=str(tmp_path / "c"),
            library_path_map=(("/audiobooks", str(library)),),
        )
    )
    audio_file = {"metadata": {"path": "/audiobooks/book.m4b"}}
    for _ in range(3):
        assert cache._mapped_path(audio_file) is None
    assert caplog.text.count("not found, downloading instead") == 1

    library.mkdir()
    (library / "book.m4b").write_bytes(b"x")
    assert cache._mapped_path(audio_file) == (library / "book.m4b").resolve()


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
