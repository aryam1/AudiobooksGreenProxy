import gzip
import json
import shutil
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.testclient import TestClient

import audiobookshelf.redused_api as abs_api
import audiobookshelf.split_service as split_api
import books_proxy
from audiobookshelf import watch_log
from audiobookshelf.split_config import SplitConfig
from audiobookshelf.split_service import SplitService
from tests.helpers import BOOK, CHAPTERS, DURATION, INO, ffmpeg, free_port


@pytest.fixture(scope="session")
def m4b(tmp_path_factory):
    """A 7 minute AAC book with three chapters and an embedded cover."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is required")
    folder = tmp_path_factory.mktemp("media")
    meta = folder / "meta.txt"
    lines = [";FFMETADATA1", "title=Test Book"]
    bounds = [start for start, _ in CHAPTERS] + [DURATION]
    for (start, title), end in zip(CHAPTERS, bounds[1:]):
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}"]
        lines += [f"END={int(end * 1000)}", f"title={title}"]
    meta.write_text("\n".join(lines) + "\n")
    cover = folder / "cover.jpg"
    ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", str(cover))
    book = folder / "book.m4b"
    ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={DURATION}",
        "-i", str(cover), "-i", str(meta),
        "-map", "0:a", "-map", "1:v", "-map_metadata", "2", "-map_chapters", "2",
        "-c:a", "aac", "-b:a", "48k", "-c:v", "copy",
        "-disposition:v:0", "attached_pic", "-f", "mp4", str(book),
    )
    return book


@pytest.fixture(scope="session")
def fake_abs(m4b):
    """A minimal Audiobookshelf server with the endpoints the watch app uses."""
    state = {"downloads": 0, "hits": []}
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
    playlists = {
        "playlists": [{"id": "pl1", "libraryId": "lib1", "name": "Watch" * 50}]
    }
    users = {"Bearer good": True, "Bearer nodl": False}
    abs_app = FastAPI()

    @abs_app.middleware("http")
    async def record(request, call_next):
        state["hits"].append(request.url.path)
        return await call_next(request)

    def check(authorization):
        if authorization not in users:
            raise HTTPException(status_code=401, detail="Unauthorized")

    @abs_app.post("/login")
    async def login(body: dict):
        if body.get("username") == "user" and body.get("password") == "pass":
            return {"user": {"id": "u", "token": "good", "accessToken": "good"}}
        raise HTTPException(status_code=401, detail="Invalid username or password")

    @abs_app.get("/api/me")
    async def me(authorization: str = Header(None)):
        check(authorization)
        return {"id": "u", "permissions": {"download": users[authorization]}}

    @abs_app.get("/api/playlists")
    async def get_playlists(request: Request, authorization: str = Header(None)):
        check(authorization)
        body = json.dumps(playlists).encode()
        if "gzip" in request.headers.get("accept-encoding", ""):
            return Response(
                gzip.compress(body),
                media_type="application/json",
                headers={"Content-Encoding": "gzip"},
            )
        return Response(body, media_type="application/json")

    @abs_app.get("/api/playlists/{playlist_id}")
    async def get_playlist(playlist_id: str, authorization: str = Header(None)):
        check(authorization)
        return {"id": playlist_id, "items": [{"libraryItem": item}]}

    @abs_app.get("/api/items/{item_id}")
    async def get_item(item_id: str, authorization: str = Header(None)):
        check(authorization)
        if item_id != BOOK:
            raise HTTPException(status_code=404, detail="Not found")
        return item

    @abs_app.get("/api/items/{item_id}/cover")
    async def cover(item_id: str, request: Request):
        state["cover_query"] = dict(request.query_params)
        return Response(b"\xff\xd8fake-jpeg", media_type="image/jpeg")

    @abs_app.get("/api/items/{item_id}/file/{ino}/download")
    async def download(item_id: str, ino: str, authorization: str = Header(None)):
        check(authorization)
        if not users[authorization]:
            raise HTTPException(status_code=403)
        state["downloads"] += 1
        return FileResponse(m4b, media_type="audio/mp4")

    @abs_app.get("/api/me/progress/{item_id}")
    async def progress(item_id: str, authorization: str = Header(None)):
        check(authorization)
        return {"currentTime": 100.5, "lastUpdate": 1700000000000}

    @abs_app.patch("/api/me/progress/batch/update")
    async def save_progress(authorization: str = Header(None)):
        check(authorization)
        return Response("OK")

    @abs_app.get("/api/libraries")
    async def libraries(authorization: str = Header(None)):
        check(authorization)
        return {"libraries": []}

    port = free_port()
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
    """Proxy app talking to the fake ABS, with a fresh split service."""
    monkeypatch.setattr(abs_api, "sanitze_server_name", lambda server: fake_abs["url"])
    clients = []
    watch_log._names.clear()
    monkeypatch.setenv("WATCH_LOG", "true")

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
