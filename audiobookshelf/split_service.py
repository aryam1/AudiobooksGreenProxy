"""Serves large audiobook files to the watch as per-chapter files."""

import asyncio
import functools
import hashlib
import logging
import re
import time

from fastapi import HTTPException

import audiobookshelf.redused_api as abs_api
from audiobookshelf import chapter_split
from audiobookshelf.split_cache import (
    SplitCache,
    TrackedFileResponse,
    book_title,
    safe_name,
)
from audiobookshelf.split_config import SplitConfig

logger = logging.getLogger(__name__)

# How long a token's access to a book (and its download permission) is trusted
# without asking Audiobookshelf again. Saves ~2 requests per chapter.
_AUTH_TTL_SEC = 300
# The watch app keeps the file list of a book in one storage value of up to
# 32 KB. About this many files should still fit.
_MANY_FILES = 200
_MEDIA_TYPES = {".m4a": "audio/mp4", ".mp3": "audio/mpeg"}


# Routine requests of the watch. Downloads get a readable line of their own
# (see log_transfer), the rest only matter when they fail.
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


def log_transfer(item, entry, size, again, sent, complete, seconds):
    # No duration or speed: a reverse proxy or CDN takes the file at once and
    # passes it on at the pace of the watch, which can't be seen from here
    position = f" {entry.number}/{entry.total}" if entry.number else ""
    title = " ".join(entry.title.split())
    name = f"{book_title(item) or 'Book'} file{position}"
    if title:
        name += f" ({title})"
    suffix = ", requested again" if again else ""
    if complete:
        logger.info(f"{name}: {size / 1048576:.1f} MB{suffix}")
    else:
        logger.warning(
            f"{name}: aborted after {sent / 1048576:.1f} "
            f"of {size / 1048576:.1f} MB{suffix}"
        )


class _TtlCache:
    def __init__(self, ttl):
        self.ttl = ttl
        self._values = {}

    def get(self, key):
        value = self._values.get(key)
        if value is None:
            return None
        expires, data = value
        if expires < time.monotonic():
            del self._values[key]
            return None
        return data

    def set(self, key, data):
        now = time.monotonic()
        if len(self._values) > 1000:
            self._values = {k: v for k, v in self._values.items() if v[0] >= now}
        self._values[key] = (now + self.ttl, data)


def _token_key(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _entry_json(entry):
    result = {"filename": entry.filename, "duration": entry.duration, "id": entry.id}
    if entry.is_segment:
        # Tells the watch to download this file from the proxy instead of ABS
        result["source"] = "proxy"
    return result


class SplitService:
    def __init__(self, cfg=None):
        self.cfg = cfg if cfg is not None else SplitConfig.from_env()
        self.cache = SplitCache(self.cfg)
        self._items = _TtlCache(_AUTH_TTL_SEC)
        self._users = _TtlCache(_AUTH_TTL_SEC)
        self._purge_task = None
        # Last file requested of each book, to point out repeated downloads
        self._last_file = {}

    def should_split(self, requested):
        return self.cfg.enabled and (bool(requested) or self.cfg.always)

    # *************************************************************************
    async def start(self):
        if not self.cfg.enabled:
            return
        quiet_access_log()
        await asyncio.to_thread(self.cache.cleanup_partial_files)
        self._purge_task = asyncio.create_task(self.cache.purge_loop())
        logger.info(
            f"Splitting of large files is enabled. Cache: {self.cfg.cache_dir}, "
            f"kept for {self.cfg.cache_window_min:g} min after a sync starts"
        )

    async def stop(self):
        if self._purge_task is not None:
            self._purge_task.cancel()
            await asyncio.gather(self._purge_task, return_exceptions=True)
            self._purge_task = None
        await self.cache.stop()

    # *************************************************************************
    async def get_item(self, server, book_id, token):
        key = (_token_key(token), book_id)
        item = self._items.get(key)
        if item is None:
            item = await abs_api.fetch_item_json(server, book_id, token)
            self._items.set(key, item)
        return item

    async def can_download(self, server, token):
        key = _token_key(token)
        user = self._users.get(key)
        if user is None:
            user = await abs_api.fetch_me_json(server, token)
            self._users.set(key, user)
        permissions = user.get("permissions") if isinstance(user, dict) else None
        return isinstance(permissions, dict) and bool(permissions.get("download"))

    # *************************************************************************
    async def get_layout(self, server, book_id, token, prefetch=True):
        """Item and file layout of a book.

        If the book has segments, this opens the sync window and (with
        prefetch) starts cutting right away: the watch fetches covers, other
        books and progress before it asks for the first chapter.
        """
        item = await self.get_item(server, book_id, token)
        layout = chapter_split.build_layout(item, self.cfg, split=self.cfg.enabled)
        if chapter_split.has_segments(layout):
            if prefetch and len(layout) > _MANY_FILES:
                logger.warning(
                    f"{book_title(item) or 'The book'} has {len(layout)} files. The watch "
                    "may fail to store the list. If it does, set SPLIT_MAX_SEGMENTS"
                )
            safe_name(book_id)
            self.cache.open_window(book_id)
            if prefetch and await self._can_download_quietly(server, token):
                self.cache.schedule_prepare(
                    abs_api.sanitze_server_name(server), book_id, item, layout, token
                )
        return item, layout

    async def get_book(self, server, book_id, token, skip=0, limit=0):
        """Same answer as redused_api.get_book, with large files replaced by segments."""
        item, layout = await self.get_layout(
            server, book_id, token, prefetch=skip == 0
        )
        page = layout[skip:] if limit <= 0 else layout[skip : skip + limit]
        result = abs_api.get_book_info(item)
        result["total"] = len(layout)
        result["skip"] = skip
        result["limit"] = limit
        result["files"] = [_entry_json(entry) for entry in page]
        return result

    async def _can_download_quietly(self, server, token):
        try:
            return await self.can_download(server, token)
        except HTTPException as e:
            logger.warning(f"Unable to check download permission: {e.detail}")
            return False

    def _requested_again(self, book_id, file_id):
        again = self._last_file.get(book_id) == file_id
        self._last_file[book_id] = file_id
        return again

    async def whole_file_reporter(self, server, book_id, file_id, token):
        """log_transfer for a file that is passed through uncut.

        Only for the log, so a failed lookup never gets in the way of the download.
        """
        again = self._requested_again(book_id, file_id)
        item, entry = {}, None
        try:
            item = await self.get_item(server, book_id, token)
            layout = chapter_split.build_layout(item, self.cfg, split=self.cfg.enabled)
            entry = chapter_split.find_entry(layout, file_id)
        except Exception as e:
            logger.debug(f"Unable to look up the file {file_id}: {e!r}")
        if entry is None:
            entry = chapter_split.Entry(
                chapter_split.FILE, file_id, "", 0, 0, title=f"id {file_id}"
            )
        return functools.partial(self._report_whole_file, item, entry, again)

    @staticmethod
    def _report_whole_file(item, entry, again, size, sent, complete):
        log_transfer(item, entry, size, again, sent, complete, 0)

    # *************************************************************************
    async def serve_segment(self, server, book_id, file_id, token):
        if not self.cfg.enabled:
            raise HTTPException(
                status_code=404, detail="Splitting is disabled on this proxy"
            )
        safe_name(book_id)
        parsed = chapter_split.parse_segment_id(file_id)
        if parsed is None:
            raise HTTPException(status_code=400, detail="Invalid file id")

        # The token must be able to see the book and to download from ABS
        item = await self.get_item(server, book_id, token)
        if not await self.can_download(server, token):
            raise HTTPException(
                status_code=403, detail="The user is not allowed to download"
            )

        layout = chapter_split.build_layout(item, self.cfg)
        entry = chapter_split.find_entry(layout, file_id)
        if entry is None:
            entry = chapter_split.make_segment_entry(item, *parsed)
            if entry is None:
                raise HTTPException(status_code=404, detail="Segment not found")

        server_url = abs_api.sanitze_server_name(server)
        self.cache.open_window(book_id)
        if chapter_split.has_segments(layout):
            self.cache.schedule_prepare(server_url, book_id, item, layout, token)

        self.cache.enter(book_id)
        try:
            path = await self.cache.ensure_segment(
                server_url, book_id, item, entry, token
            )
        except BaseException:
            await self.cache.leave(book_id)
            raise
        again = self._requested_again(book_id, file_id)
        return TrackedFileResponse(
            path,
            media_type=_MEDIA_TYPES[entry.ext],
            filename=entry.filename,
            on_finish=functools.partial(self.cache.leave, book_id),
            on_report=functools.partial(
                log_transfer, item, entry, path.stat().st_size, again
            ),
        )


split_service = SplitService()
