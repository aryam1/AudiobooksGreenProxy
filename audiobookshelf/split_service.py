"""Serves large audiobook files to the watch as per-chapter files."""

import asyncio
import functools
import hashlib
import logging
import os
import re
import time

from fastapi import HTTPException

import audiobookshelf.redused_api as abs_api
from audiobookshelf import chapter_split, watch_log
from audiobookshelf.split_cache import Book, SplitCache, TrackedFileResponse, safe_name
from audiobookshelf.split_config import SplitConfig

logger = logging.getLogger(__name__)

# How long a token's access to a book (and its download permission) is trusted
# without asking Audiobookshelf again. Saves ~2 requests per chapter.
_AUTH_TTL_SEC = 300
# The watch app keeps the file list of a book in one storage value of up to
# 32 KB. About this many files should still fit.
_MANY_FILES = 200
_MEDIA_TYPES = {".m4a": "audio/mp4", ".mp3": "audio/mpeg"}


# Routine requests of the watch. When they succeed they get a readable line of
# their own instead (see log_transfer and watch_log).
_ROUTINE_REQUEST = re.compile(
    r"^/audiobookshelf/(split_file|login|playlists?|book|set_progress)(\?|$)"
    r"|^/login$"
    r"|^/api/(playlists|me/progress)(/|\?|$)"
    r"|^/api/items/[^/]+(\?|$|/cover)"
    r"|^/api/items/[^/]+/file/[^/]+/download"
)
_PROGRESS_REQUEST = "/api/me/progress/"


def _hide_routine_requests(record):
    """Filter for the access log: drops successful routine requests."""
    # uvicorn's args: client, method, path, http version, status
    args = record.args
    if not isinstance(args, tuple) or len(args) != 5:
        return True
    path, status = str(args[2]), args[4]
    if status == 404 and path.startswith(_PROGRESS_REQUEST):
        # Audiobookshelf's answer for a book that hasn't been started yet
        return False
    return not (status in (200, 206) and _ROUTINE_REQUEST.match(path))


def quiet_access_log():
    # Call at startup and not at import: uvicorn sets up its loggers in between
    logging.getLogger("uvicorn.access").addFilter(_hide_routine_requests)


def log_transfer(name, entry, again, size, sent, complete):
    # No duration or speed: a reverse proxy or CDN takes the file at once and
    # passes it on at the pace of the watch, which can't be seen from here
    position = f" {entry.number}/{entry.total}" if entry.number else ""
    title = " ".join(entry.title.split())
    text = f"{name} file{position}{f' ({title})' if title else ''}: "
    suffix = ", requested again" if again else ""
    if complete:
        logger.info(f"{text}{size / 1048576:.1f} MB{suffix}")
    else:
        logger.warning(
            f"{text}aborted after {sent / 1048576:.1f} of {size / 1048576:.1f} MB{suffix}"
        )


class SplitService:
    def __init__(self, cfg=None):
        self.cfg = cfg if cfg is not None else SplitConfig.from_env()
        self.cache = SplitCache(self.cfg)
        self._answers = {}
        self._purge_task = None
        # Last file requested of each book, to point out repeated downloads
        self._last_file = {}

    def should_split(self, requested):
        return self.cfg.enabled and (bool(requested) or self.cfg.always)

    # *************************************************************************
    async def start(self):
        if not self.cfg.enabled:
            return
        self._purge_task = asyncio.create_task(self.cache.purge_loop())
        logger.info(
            f"Splitting of large files is enabled. Cache: {self.cfg.cache_dir}, "
            f"kept for {self.cfg.cache_window_min:g} min after the last use"
        )
        for abs_path, path in self.cfg.library_path_map:
            if os.path.isdir(path):
                logger.info(f"Reading {abs_path} directly from {path}")
            else:
                logger.warning(
                    f"{path} (ABS_LIBRARY_PATH_MAP) doesn't exist here, so books are "
                    "downloaded from Audiobookshelf. Check the path and the volume"
                )

    async def stop(self):
        if self._purge_task is not None:
            self._purge_task.cancel()
        await self.cache.stop()

    # *************************************************************************
    async def _ask(self, fetch, *args):
        """Answer of Audiobookshelf, remembered for _AUTH_TTL_SEC."""
        # Hashed, so that tokens aren't kept in memory
        key = hashlib.sha256(repr((fetch.__name__, *args)).encode()).hexdigest()
        now = time.monotonic()
        expires, answer = self._answers.get(key, (0, None))
        if expires < now:
            answer = await fetch(*args)
            self._answers = {k: v for k, v in self._answers.items() if v[0] >= now}
            self._answers[key] = (now + _AUTH_TTL_SEC, answer)
        return answer

    async def _get_book(self, server, book_id, token):
        item = await self._ask(abs_api.fetch_item_json, server, safe_name(book_id), token)
        return Book(book_id, item, abs_api.sanitze_server_name(server), token)

    async def _can_download(self, server, token):
        user = await self._ask(abs_api.fetch_me_json, server, token)
        return bool((user.get("permissions") or {}).get("download"))

    def _layout(self, book):
        return chapter_split.build_layout(book.item, self.cfg, split=self.cfg.enabled)

    # *************************************************************************
    async def get_layout(self, server, book_id, token, prefetch=True):
        """Item and file layout of a book.

        With prefetch, cutting starts right away: the watch fetches covers,
        other books and progress before it asks for the first chapter.
        """
        book = await self._get_book(server, book_id, token)
        layout = self._layout(book)
        if prefetch:
            watch_log.file_list(book_id, book.info["title"], len(layout))
        if prefetch and any(entry.is_segment for entry in layout):
            if len(layout) > _MANY_FILES:
                logger.warning(
                    f"{book.name} has {len(layout)} files. The watch may fail to "
                    "store the list. If it does, set SPLIT_MAX_SEGMENTS"
                )
            try:
                if await self._can_download(server, token):
                    self.cache.prepare(book, layout)
            except HTTPException as e:
                logger.warning(f"Unable to check download permission: {e.detail}")
        return book.item, layout

    async def get_item(self, server, book_id, token):
        return (await self._get_book(server, book_id, token)).item

    async def get_book(self, server, book_id, token, skip=0, limit=0):
        """Same answer as redused_api.get_book, with large files replaced by segments."""
        item, layout = await self.get_layout(server, book_id, token, prefetch=skip == 0)
        files = []
        for entry in layout[skip : skip + limit if limit > 0 else None]:
            file = {"filename": entry.filename, "duration": entry.duration, "id": entry.id}
            if entry.is_segment:
                # Tells the watch to download this file from the proxy instead of ABS
                file["source"] = "proxy"
            files.append(file)
        page = {"total": len(layout), "skip": skip, "limit": limit, "files": files}
        return abs_api.get_book_info(item) | page

    # *************************************************************************
    async def serve_segment(self, server, book_id, file_id, token):
        if not self.cfg.enabled:
            raise HTTPException(status_code=404, detail="Splitting is disabled on this proxy")
        if not chapter_split.is_segment_id(file_id):
            raise HTTPException(status_code=400, detail="Invalid file id")

        # The token must be able to see the book and to download from ABS
        book = await self._get_book(server, book_id, token)
        if not await self._can_download(server, token):
            raise HTTPException(status_code=403, detail="The user is not allowed to download")

        layout = self._layout(book)
        entry = chapter_split.find_entry(layout, file_id)
        entry = entry or chapter_split.entry_from_id(book.item, file_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Segment not found")

        self.cache.prepare(book, layout)
        path = await self.cache.ensure_segment(book, entry)
        report = self._reporter(book_id, file_id, book.name, entry)
        return TrackedFileResponse(
            path,
            media_type=_MEDIA_TYPES[entry.ext],
            filename=entry.filename,
            on_report=functools.partial(report, path.stat().st_size),
        )

    async def whole_file_reporter(self, server, book_id, file_id, token):
        """log_transfer for a file that is passed through uncut."""
        if not watch_log.enabled:
            return None
        name, entry = "Book", None
        try:
            book = await self._get_book(server, book_id, token)
            name, entry = book.name, chapter_split.find_entry(self._layout(book), file_id)
        except Exception as e:
            # It's only for the log, so don't get in the way of the download
            logger.debug(f"Unable to look up the file {file_id}: {e!r}")
        entry = entry or chapter_split.Entry({}, 0, 0, 0, title=f"id {file_id}")
        return self._reporter(book_id, file_id, name, entry)

    def _reporter(self, book_id, file_id, name, entry):
        """log_transfer, waiting for (size, sent, complete)"""
        if not watch_log.enabled:
            return lambda *_: None
        again = self._last_file.get(book_id) == file_id
        self._last_file[book_id] = file_id
        return functools.partial(log_transfer, name, entry, again)


split_service = SplitService()
