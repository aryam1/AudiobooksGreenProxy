"""The proxy standing in for Audiobookshelf for the unmodified watch app."""

import json

import pytest

import audiobookshelf.passthrough as passthrough
from tests.helpers import BOOK, INO, probe, requires_ffmpeg

pytestmark = requires_ffmpeg

AUTH = {"Authorization": "Bearer good"}


@pytest.fixture
def passthrough_client(make_client, fake_abs, monkeypatch):
    monkeypatch.setattr(passthrough.settings, "enabled", True)
    monkeypatch.setenv("SERVER_ENDPOINT", fake_abs["url"])

    def factory(**overrides):
        overrides.setdefault("always", True)
        return make_client(**overrides)

    return factory


def test_item_lists_chapters_in_abs_shape(passthrough_client):
    client, _ = passthrough_client()
    resp = client.get(f"/api/items/{BOOK}", params={"expanded": 0}, headers=AUTH)
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == BOOK
    assert data["media"]["metadata"] == {
        "title": "Test Book",
        "authors": [{"name": "Test Author"}],
    }
    files = data["media"]["audioFiles"]
    assert [f["ino"] for f in files] == ["77_0_12500", "77_12500_200300", "77_200300_420000"]
    assert [f["metadata"]["filename"] for f in files][1] == "002 Chapter One.m4a"
    # boundaries 0 / 12.5 / 200.3 / 420 rounded cumulatively
    assert [f["duration"] for f in files] == [13, 187, 220]


def test_segment_downloads_on_the_abs_path(passthrough_client, tmp_path):
    client, _ = passthrough_client()
    resp = client.get(f"/api/items/{BOOK}/file/77_12500_200300/download", headers=AUTH)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mp4"
    out = tmp_path / "chapter.m4a"
    out.write_bytes(resp.content)
    assert float(probe(out)["format"]["duration"]) == pytest.approx(187.8, abs=0.1)


def test_segment_download_needs_a_token(passthrough_client):
    client, _ = passthrough_client()
    resp = client.get(f"/api/items/{BOOK}/file/77_0_12500/download")
    assert resp.status_code == 401


def test_without_splitting_real_files_stream_from_abs(passthrough_client, m4b):
    client, _ = passthrough_client(enabled=False)
    files = client.get(f"/api/items/{BOOK}", headers=AUTH).json()["media"]["audioFiles"]
    assert files == [{"ino": INO, "metadata": {"filename": "book.m4b"}, "duration": 420}]

    resp = client.get(f"/api/items/{BOOK}/file/{INO}/download", headers=AUTH)
    assert resp.status_code == 200
    assert resp.content == m4b.read_bytes()
    assert int(resp.headers["content-length"]) == m4b.stat().st_size
    assert resp.headers["content-type"] == "audio/mp4"


def test_whole_files_are_logged_by_name(passthrough_client, caplog):
    caplog.set_level("INFO", logger="audiobookshelf.split_service")
    client, _ = passthrough_client(enabled=False)
    url = f"/api/items/{BOOK}/file/{INO}/download"
    for _ in range(2):
        assert client.get(url, headers=AUTH).status_code == 200
    lines = [r.getMessage() for r in caplog.records if " file " in r.getMessage()]
    assert len(lines) == 2
    assert lines[0].startswith('"Test Book" file 1/1: ') and lines[0].endswith(" MB")
    assert lines[1].endswith(" MB, requested again")

    # errors are left to the access log
    assert client.get(url, headers={"Authorization": "Bearer nodl"}).status_code == 403
    assert len([r for r in caplog.records if " file " in r.getMessage()]) == 2


def test_watch_requests_are_forwarded(passthrough_client, fake_abs):
    client, _ = passthrough_client()

    resp = client.post("/login", json={"username": "user", "password": "pass"})
    assert resp.status_code == 200 and resp.json()["user"]["token"] == "good"
    assert client.post("/login", json={"username": "user", "password": "no"}).status_code == 401

    # compressed answers pass through untouched
    resp = client.get("/api/playlists", headers={**AUTH, "Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.json()["playlists"][0]["id"] == "pl1"

    resp = client.get("/api/playlists/pl1", headers=AUTH)
    assert resp.json()["items"][0]["libraryItem"]["id"] == BOOK

    # the watch requests covers without a token
    resp = client.get(f"/api/items/{BOOK}/cover", params={"width": 100, "format": "jpeg"})
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
    assert fake_abs["cover_query"] == {"width": "100", "format": "jpeg"}

    resp = client.get(f"/api/me/progress/{BOOK}", headers=AUTH)
    assert json.loads(resp.content)["currentTime"] == 100.5
    assert client.get(f"/api/me/progress/{BOOK}").status_code == 401


def test_other_abs_endpoints_are_not_exposed(passthrough_client, fake_abs):
    client, _ = passthrough_client()
    before = len(fake_abs["hits"])
    assert client.get("/api/libraries", headers=AUTH).status_code == 404
    assert client.get(f"/api/items/{BOOK}/play", headers=AUTH).status_code == 404
    assert client.delete(f"/api/items/{BOOK}", headers=AUTH).status_code == 405
    assert fake_abs["hits"][before:] == []


def test_routes_are_absent_when_disabled(make_client, monkeypatch):
    monkeypatch.setattr(passthrough.settings, "enabled", False)
    client, _ = make_client()
    assert client.get("/api/playlists", headers=AUTH).status_code == 404
    assert client.get("/").json() == {"message": "OK"}


def test_refuses_to_start_without_server_endpoint(make_client, monkeypatch):
    monkeypatch.setattr(passthrough.settings, "enabled", True)
    monkeypatch.delenv("SERVER_ENDPOINT", raising=False)
    with pytest.raises(RuntimeError, match="SERVER_ENDPOINT"):
        make_client()
