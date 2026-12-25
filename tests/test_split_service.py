"""End-to-end tests: real ffmpeg, a fake Audiobookshelf server and the proxy app."""

import asyncio
import logging
import os
import time

import pytest

import audiobookshelf.redused_api as abs_api
from audiobookshelf import watch_log
from audiobookshelf.split_cache import Book, SplitCache, TrackedFileResponse
from audiobookshelf.split_config import SplitConfig, feature
from audiobookshelf.split_service import _hide_routine_requests
from tests.helpers import BOOK, INO, probe, requires_ffmpeg, wait_for

pytestmark = requires_ffmpeg


def _list(client, token="good", split=1):
    return client.get(
        "/audiobookshelf/book",
        params={"server": "x", "book_id": BOOK, "split": split, "skip": 0, "limit": 30},
        headers={"Authorization": f"Bearer {token}"},
    )


def _book_dir(tmp_path):
    book = Book(BOOK, {}, abs_api.sanitze_server_name("x"), "good")
    return tmp_path / "cache" / book.folder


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
    book_dir = _book_dir(tmp_path)
    assert wait_for(lambda: len(list(book_dir.rglob("*.m4a"))) == 3)
    assert wait_for(lambda: not list(book_dir.rglob("source*")))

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

        response = TrackedFileResponse(
            path, on_report=lambda *args: reports.append(args)
        )
        await response({"type": "http", "method": "GET", "headers": []}, receive, send)

    asyncio.run(scenario())
    [(sent, complete)] = reports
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


def test_errors_of_audiobookshelf_are_passed_on(make_client, monkeypatch, caplog):
    client, service = make_client()

    async def allowed(*args):
        return True

    monkeypatch.setattr(service, "_can_download", allowed)
    resp = _segment(client, "77_0_12500", token="nodl")
    assert resp.status_code == 403
    assert "403" in resp.json()["detail"] and "Forbidden" in resp.json()["detail"]
    assert wait_for(lambda: 'Failed to prepare "Test Book"' in caplog.text)


def test_wrong_library_path_is_reported_at_startup(make_client, tmp_path, caplog):
    make_client(library_path_map=(("/audiobooks", str(tmp_path / "nope")),))
    assert "(ABS_LIBRARY_PATH_MAP) doesn't exist here" in caplog.text


def test_answers_are_remembered_without_the_token(make_client, fake_abs):
    client, service = make_client()
    before = len(fake_abs["hits"])
    for _ in range(3):
        assert _segment(client, "77_0_12500").status_code == 200
    asked = fake_abs["hits"][before:]
    assert asked.count("/api/me") == 1 and asked.count(f"/api/items/{BOOK}") == 1
    assert len(service._answers) == 2
    assert "good" not in repr(list(service._answers))
    # another token doesn't get the remembered answer
    assert _segment(client, "77_0_12500", token="bad").status_code == 401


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
    book_dir = _book_dir(tmp_path)
    assert _segment(client, "77_0_12500").status_code == 200
    wait_for(lambda: not service.cache._tasks)  # let the background job finish
    assert book_dir.exists()

    time.sleep(1.5)
    client.portal.call(service.cache.purge)
    assert not book_dir.exists()

    downloads = fake_abs["downloads"]
    assert _segment(client, "77_0_12500").status_code == 200
    assert fake_abs["downloads"] == downloads + 1


# *****************************************************************************
# Cache bookkeeping (no network)


def _cache(tmp_path, **ages):
    """A cache with one 1000 byte file per book, last used the given minutes ago."""
    cache = SplitCache(
        SplitConfig(cache_dir=str(tmp_path / "c"), cache_window_min=60, cache_max_gb=1.5e-6)
    )
    for name, minutes in ages.items():
        folder = cache.root / name / "77-1-1"
        folder.mkdir(parents=True)
        (folder / "0_1000.m4a").write_bytes(b"x" * 1000)
        used = time.time() - minutes * 60
        os.utime(cache.root / name, (used, used))
    return cache


def _left(cache):
    return {path.name for path in cache.root.iterdir()}


def test_unused_books_are_removed(tmp_path, caplog):
    caplog.set_level("INFO", logger="audiobookshelf")
    cache = _cache(tmp_path, fresh=1, expired=61)
    cache._names["expired"] = '"Old Book"'
    asyncio.run(cache.purge())
    assert _left(cache) == {"fresh"}
    assert '"Old Book": cut files removed, last used 61 min ago' in caplog.text


def test_size_limit_removes_the_oldest_but_nothing_in_use(tmp_path, caplog):
    caplog.set_level("INFO", logger="audiobookshelf")
    cache = _cache(tmp_path, a=20, b=40)  # the limit is about 1600 bytes
    asyncio.run(cache.purge())
    assert _left(cache) == {"a"}
    assert "Book b: cut files removed, size limit reached" in caplog.text
    cache = _cache(tmp_path / "2", a=2, b=5)
    asyncio.run(cache.purge())
    assert _left(cache) == {"a", "b"}


def test_books_being_cut_are_not_removed(tmp_path):
    async def scenario():
        cache = _cache(tmp_path, slow=500)
        path = cache.root / "slow" / "77-1-1" / "source"
        async with cache._locks[path]:
            await cache.purge()
            assert _left(cache) == {"slow"}
        await cache.purge()
        assert _left(cache) == set()

    asyncio.run(scenario())


def test_equal_ids_on_different_servers_are_kept_apart():
    books = [Book("b", {}, url, "t") for url in ("https://a", "https://b")]
    assert books[0].folder != books[1].folder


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
        assert cache._library_file(audio_file) is None
    assert caplog.text.count("not found, downloading instead") == 1

    library.mkdir()
    (library / "book.m4b").write_bytes(b"x")
    assert cache._library_file(audio_file) == (library / "book.m4b").resolve()


def test_settings_from_the_environment(monkeypatch, caplog):
    monkeypatch.setattr("shutil.which", lambda name: name)
    for name, value in {
        "SPLIT_ENABLED": "true",
        "ABS_PASSTHROUGH": "1",
        "SPLIT_CHUNK_MB": "12.5",
        "SPLIT_MAX_SEGMENTS": "90",
        "SPLIT_MIN_FILE_MB": "lots",
        "SPLIT_CACHE_DIR": "/cache",
        "ABS_LIBRARY_PATH_MAP": "/audiobooks:/abs-library/; /podcasts:/p",
        "SERVER_ENDPOINT": "http://abs",
    }.items():
        monkeypatch.setenv(name, value)
    assert SplitConfig.from_env() == SplitConfig(
        enabled=True, always=True, chunk_mb=12.5, max_segments=90, cache_dir="/cache",
        library_path_map=(("/audiobooks", "/abs-library"), ("/podcasts", "/p")),
    )  # fmt: skip
    assert "SPLIT_MIN_FILE_MB" in caplog.text

    monkeypatch.setenv("SPLIT_ALWAYS", "false")
    assert not SplitConfig.from_env().always
    # without a fixed server, callers could claim that any file is theirs
    monkeypatch.delenv("SERVER_ENDPOINT")
    assert SplitConfig.from_env().library_path_map == ()


@pytest.mark.parametrize(
    "env, splitting, passthrough, log",
    [
        ({}, False, False, False),
        ({"PERSONAL_HOST": "true"}, True, True, True),
        ({"PERSONAL_HOST": "true", "ABS_PASSTHROUGH": "false"}, True, False, True),
        ({"PERSONAL_HOST": "true", "SPLIT_ENABLED": "false"}, False, True, True),
        ({"PERSONAL_HOST": "true", "WATCH_LOG": "false"}, True, True, False),
        ({"PERSONAL_HOST": "", "WATCH_LOG": ""}, False, False, False),
        # setups from before PERSONAL_HOST
        ({"SPLIT_ENABLED": "true", "ABS_PASSTHROUGH": "true"}, True, True, True),
        ({"SPLIT_ENABLED": "true"}, True, False, True),
        ({"WATCH_LOG": "true"}, False, False, True),
    ],
)
def test_personal_host_turns_everything_on(monkeypatch, env, splitting, passthrough, log):
    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr(watch_log, "enabled", False)
    for name in ("PERSONAL_HOST", "SPLIT_ENABLED", "SPLIT_ALWAYS", "ABS_PASSTHROUGH", "WATCH_LOG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    cfg = SplitConfig.from_env()
    assert (cfg.enabled, cfg.always) == (splitting, passthrough)
    assert feature("ABS_PASSTHROUGH") is passthrough
    assert watch_log.start() is log


@pytest.mark.parametrize("log", [True, False])
def test_requests_are_either_in_the_watch_log_or_the_access_log(
    make_client, monkeypatch, caplog, log
):
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "filters", [])
    monkeypatch.setenv("WATCH_LOG", str(log))
    caplog.set_level("INFO", logger="audiobookshelf")
    client, _ = make_client()
    assert _list(client).status_code == 200
    assert _segment(client, "77_0_12500").status_code == 200
    assert bool(access.filters) is log
    assert ("file list sent" in caplog.text) is log
    assert (" file 1/3 " in caplog.text) is log
