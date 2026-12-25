"""One readable log line for everything the watch does successfully.

These requests are hidden from the access log (see split_service), so without
a line of their own a working sync would look like no sync at all. Failed
requests stay in the access log.

The lines name users, books and positions, so they are only on by default on a
proxy with splitting or passthrough, which is somebody's own.
"""

import asyncio
import json
import logging
import os
import re
import zlib

import audiobookshelf.redused_api as abs_api
from audiobookshelf.split_cache import quoted
from audiobookshelf.split_config import feature

logger = logging.getLogger(__name__)

# The watch asks for progress and covers book by book: one line for all
_GROUP_SEC = 5

enabled = False  # set at startup
_names = {}  # of the books by id
_groups = {}  # text -> (ids of the books, timer)


def start():
    global enabled
    enabled = feature("WATCH_LOG")
    if not os.getenv("WATCH_LOG"):
        enabled = enabled or feature("SPLIT_ENABLED") or feature("ABS_PASSTHROUGH")
    return enabled


def _say(text):
    if enabled:
        logger.info(text)


def _books(count):
    return f"{count} book" + ("" if count == 1 else "s")


def _position(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def remember(book_id, title):
    _names[book_id] = quoted(title)


def _group(text, book_id):
    ids, timer = _groups.pop(text, (set(), None))
    if timer:
        timer.cancel()
    timer = asyncio.get_running_loop().call_later(_GROUP_SEC, _flush, text)
    _groups[text] = (ids | {book_id}, timer)


def _flush(text):
    ids, timer = _groups.pop(text, (None, None))
    if ids:
        timer.cancel()
        _say(f"{text} {_books(len(ids))}")


def flush():
    for text in list(_groups):
        _flush(text)


# *****************************************************************************


def login(user):
    _say(f"Watch logged in as {quoted(user)}")


def playlists(count):
    _say(f"List of playlists sent: {count}")


def playlist(books, name=None):
    """books: as returned by redused_api.get_book_info"""
    for book in books:
        remember(book["id"], book["title"])
    _say(f"Playlist {quoted(name) + ' ' if name else ''}sent: {_books(len(books))}")


def file_list(book_id, title, count):
    remember(book_id, title)
    _say(f"{_names[book_id]} file list sent: {count} file{'' if count == 1 else 's'}")


async def progress_saved(data, fetch_book):
    """data: AudiobookshelfProgress. fetch_book looks up books not seen yet."""
    if not enabled:
        return
    _flush(_CHECKED)
    for item in data.items:
        book_id = item.libraryItemId
        if book_id not in _names:
            try:
                info = abs_api.get_book_info(await fetch_book(data.server, book_id, data.token))
                remember(book_id, info["title"])
            except Exception as e:
                logger.debug(f"Unable to look up the book {book_id}: {e!r}")
        _say(
            f"{_names.get(book_id, f'Book {book_id}')} progress saved: "
            f"{_position(item.currentTime)} ({item.progress:.0%})"
        )


_CHECKED = "Progress checked for"
_COVERS = "Covers sent for"


def passed_through(path, request_body, status, encoding, body):
    """A request that Audiobookshelf answered through the passthrough."""
    if not enabled:
        return
    try:
        if match := re.fullmatch(r"/api/me/progress/([^/]+)", path):
            if status in (200, 404):  # 404: the book hasn't been started yet
                _group(_CHECKED, match[1])
        elif status != 200:
            return
        elif match := re.fullmatch(r"/api/items/([^/]+)/cover", path):
            _group(_COVERS, match[1])
        elif path == "/login":
            login(json.loads(request_body)["username"])
        else:
            if encoding in ("gzip", "deflate"):
                body = zlib.decompress(body, 47)  # either format
            answer = json.loads(body)
            if path == "/api/playlists":
                playlists(len(answer["playlists"]))
            else:
                items = [i["libraryItem"] for i in answer["items"]]
                playlist([abs_api.get_book_info(i) for i in items], answer.get("name"))
    except Exception as e:
        # The watch has its answer, only the details for the log are missing
        _say(f"{path} sent")
        logger.debug(f"Unable to read the answer to {path}: {e!r}")
