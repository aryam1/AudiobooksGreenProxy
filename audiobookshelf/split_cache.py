"""Disk cache of cut segments.

Layout on disk:
    {cache_dir}/{book_id}/.sync_started                   sync window start (unix time)
    {cache_dir}/{book_id}/{ino}-{size}-{mtimeMs}/source.m4b  transient copy of the source
    {cache_dir}/{book_id}/{ino}-{size}-{mtimeMs}/{startMs}_{endMs}.m4a

A book's directory is removed SPLIT_CACHE_WINDOW_MIN after the first request
of a sync, but never while a request or a background job is using it.
"""

import asyncio
import contextlib
import logging
import os
import re
import shutil
import time
from pathlib import Path

import aiohttp
from fastapi import HTTPException
from fastapi.responses import FileResponse

from audiobookshelf.chapter_split import audio_file_by_ino

logger = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,5}$")
_WINDOW_FILE = ".sync_started"
_PARTIAL_SUFFIXES = (".part", ".tmp")
# Free space needed before fetching a source: the source itself plus its segments
_DISK_HEADROOM = 2.2
_CHUNK = 1024 * 1024


def safe_name(value):
    value = str(value)
    if not _SAFE_NAME.match(value) or value in [".", ".."]:
        raise HTTPException(status_code=400, detail="Invalid identifier")
    return value


class TrackedFileResponse(FileResponse):
    """FileResponse that reports when sending has finished, failed or was aborted.

    on_report(sent_bytes, complete, seconds) is called before on_finish.
    """

    def __init__(self, *args, on_finish, on_report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_finish = on_finish
        self._on_report = on_report

    async def __call__(self, scope, receive, send):
        started = time.monotonic()
        sent = 0
        complete = False
        lost_at = None

        async def counting_send(message):
            nonlocal sent, complete
            if message["type"] == "http.response.body":
                if not message.get("more_body"):
                    complete = True
                await send(message)
                sent += len(message.get("body", b""))
            else:
                await send(message)

        async def watch_disconnect():
            # The server silently ignores writes to a closed connection, so
            # this is the only way to notice that the client has gone
            nonlocal lost_at
            while (await receive())["type"] != "http.disconnect":
                pass
            if not complete:
                lost_at = sent

        watcher = asyncio.create_task(watch_disconnect())
        try:
            await super().__call__(scope, receive, counting_send)
        finally:
            watcher.cancel()
            try:
                if self._on_report is not None:
                    self._on_report(
                        sent if lost_at is None else lost_at,
                        complete and lost_at is None,
                        time.monotonic() - started,
                    )
            finally:
                await self._on_finish()


class SplitCache:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg.cache_dir)
        self.window_sec = cfg.cache_window_min * 60
        self._semaphore = asyncio.Semaphore(cfg.ffmpeg_concurrency)
        self._locks = {}
        self._active = {}
        self._tasks = {}
        # Mapped sources already reported as missing
        self._missing = set()
        # Book titles for the log
        self._titles = {}

    # *************************************************************************
    # Sync window and activity tracking

    def open_window(self, book_id):
        """Start the sync window of a book unless one is already running.

        Requests inside a window don't extend it. A request after the window
        has expired starts a new one (that is a new sync).
        """
        started = self.window_started(book_id)
        now = time.time()
        if started is not None and now - started < self.window_sec:
            return
        book_dir = self._book_dir(book_id)
        book_dir.mkdir(parents=True, exist_ok=True)
        (book_dir / _WINDOW_FILE).write_text(str(now))
        logger.debug(f"Sync window opened for the book {book_id}")

    def window_started(self, book_id):
        try:
            return float((self._book_dir(book_id) / _WINDOW_FILE).read_text())
        except (OSError, ValueError):
            return None

    def window_expired(self, book_id):
        started = self.window_started(book_id)
        return started is None or time.time() - started >= self.window_sec

    def enter(self, book_id):
        self._active[book_id] = self._active.get(book_id, 0) + 1

    async def leave(self, book_id):
        count = self._active.get(book_id, 1) - 1
        if count > 0:
            self._active[book_id] = count
            return
        self._active.pop(book_id, None)
        # The window ran out while the book was in use: purge right away
        if self._book_dir(book_id).exists() and self.window_expired(book_id):
            await self._purge_book(book_id, "sync window expired")

    @contextlib.asynccontextmanager
    async def activity(self, book_id):
        self.enter(book_id)
        try:
            yield
        finally:
            await self.leave(book_id)

    # *************************************************************************
    # Purging

    async def purge_loop(self):
        interval = max(10.0, min(300.0, self.window_sec / 4))
        while True:
            try:
                await self.purge_expired()
            except Exception:
                logger.exception("Failed to purge the split cache")
            await asyncio.sleep(interval)

    async def purge_expired(self):
        for book_id in self._cached_books():
            if not self._active.get(book_id) and self.window_expired(book_id):
                await self._purge_book(book_id, "sync window expired")
        await self._enforce_size_cap()

    async def _enforce_size_cap(self):
        max_bytes = self.cfg.cache_max_gb * 1024**3
        if max_bytes <= 0:
            return
        sizes = {
            book_id: await asyncio.to_thread(_dir_size, self.root / book_id)
            for book_id in self._cached_books()
        }
        total = sum(sizes.values())
        # Oldest sync first
        candidates = sorted(
            (b for b in sizes if not self._active.get(b)),
            key=lambda b: self.window_started(b) or 0,
        )
        for book_id in candidates:
            if total <= max_bytes:
                break
            await self._purge_book(book_id, "cache size limit reached")
            total -= sizes[book_id]

    async def _purge_book(self, book_id, reason):
        await asyncio.to_thread(shutil.rmtree, self.root / book_id, True)
        for key in [key for key in self._locks if key[0] == book_id]:
            del self._locks[key]
        logger.info(f"Split cache of {self._name(book_id)} removed: {reason}")

    def cleanup_partial_files(self):
        if not self.root.exists():
            return
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix in _PARTIAL_SUFFIXES:
                path.unlink(missing_ok=True)
                logger.info(f"Removed an unfinished file: {path}")

    def _cached_books(self):
        if not self.root.exists():
            return []
        return [
            path.name
            for path in self.root.iterdir()
            if path.is_dir() and _SAFE_NAME.match(path.name)
        ]

    # *************************************************************************
    # Background preparation

    def schedule_prepare(self, server_url, book_id, item, layout, token):
        """Fetch the source and cut every segment of the book in the background.

        Runs once per book at a time and is detached from the request that
        started it, so a watch giving up on a slow response doesn't lose work.
        """
        self._titles[book_id] = book_title(item)
        running = self._tasks.get(book_id)
        if running is not None and not running.done():
            return
        task = asyncio.create_task(
            self._prepare(server_url, book_id, item, layout, token)
        )
        self._tasks[book_id] = task
        task.add_done_callback(lambda t: self._forget_task(book_id, t))

    def _forget_task(self, book_id, task):
        if self._tasks.get(book_id) is task:
            del self._tasks[book_id]

    async def _prepare(self, server_url, book_id, item, layout, token):
        segments = [entry for entry in layout if entry.is_segment]
        async with self.activity(book_id):
            try:
                started = time.monotonic()
                missing = [
                    entry
                    for entry in segments
                    if not self._segment_path(
                        book_id, audio_file_by_ino(item, entry.ino), entry
                    ).exists()
                ]
                for entry in segments:
                    await self.ensure_segment(server_url, book_id, item, entry, token)
                await self._drop_sources(book_id, item, segments)
                # Runs again for every chapter the watch downloads: stay quiet
                # when everything was already cut
                if missing:
                    logger.info(
                        f"{self._name(book_id)} is ready: {len(segments)} segments "
                        f"in {time.monotonic() - started:.1f} s"
                    )
            except HTTPException as e:
                logger.error(f"Failed to prepare {self._name(book_id)}: {e.detail}")
            except Exception:
                logger.exception(f"Failed to prepare {self._name(book_id)}")

    async def _drop_sources(self, book_id, item, segments):
        # Once every segment exists the source copy is dead weight
        for ino in {entry.ino for entry in segments}:
            audio_file = audio_file_by_ino(item, ino)
            if audio_file is None or self._mapped_path(audio_file) is not None:
                continue
            source = self._source_path(book_id, audio_file)
            async with self._lock((book_id, "source", str(source))):
                source.unlink(missing_ok=True)

    async def stop(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # *************************************************************************
    # Segments and sources

    async def ensure_segment(self, server_url, book_id, item, entry, token):
        audio_file = audio_file_by_ino(item, entry.ino)
        if audio_file is None:
            raise HTTPException(status_code=404, detail="File not found in the book")
        if entry.ext not in [".m4a", ".mp3"]:
            raise HTTPException(status_code=400, detail="Unsupported segment format")
        target = self._segment_path(book_id, audio_file, entry)
        async with self._lock((book_id, "segment", str(target))):
            if target.exists():
                return target
            source = await self.ensure_source(server_url, book_id, audio_file, token)
            partial = target.with_name(target.name + ".tmp")
            async with self._semaphore:
                await self._cut(source, partial, entry, item)
            os.replace(partial, target)
        return target

    async def ensure_source(self, server_url, book_id, audio_file, token):
        mapped = self._mapped_path(audio_file)
        if mapped is not None:
            return mapped
        source = self._source_path(book_id, audio_file)
        async with self._lock((book_id, "source", str(source))):
            if source.exists():
                return source
            source.parent.mkdir(parents=True, exist_ok=True)
            size = _int(_metadata(audio_file).get("size"))
            free = shutil.disk_usage(source.parent).free
            if size and free < size * _DISK_HEADROOM:
                raise HTTPException(
                    status_code=507, detail="Not enough disk space on the proxy"
                )
            url = f"{server_url}/api/items/{book_id}/file/{audio_file.get('ino')}/download"
            partial = source.with_name(source.name + ".part")
            try:
                await self._download(url, token, partial, size)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
            os.replace(partial, source)
        return source

    async def _download(self, url, token, target, expected_size):
        started = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
        headers = {"Authorization": f"Bearer {token}"}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        body = (await resp.content.read(2000)).decode("utf-8", "replace")
                        if resp.status == 204:
                            body = "Audiobookshelf answered 204 (X-Accel-Redirect?). Use ABS_LIBRARY_PATH_MAP"
                        raise HTTPException(
                            status_code=resp.status if resp.status >= 400 else 502,
                            detail=f"Failed to fetch the source file: {body}",
                        )
                    with open(target, "wb") as file:
                        async for chunk in resp.content.iter_chunked(_CHUNK):
                            await asyncio.to_thread(file.write, chunk)
            except aiohttp.ClientError as e:
                raise HTTPException(
                    status_code=502,
                    detail=f"Network error while fetching the source file: {e}",
                )
        written = target.stat().st_size
        if expected_size and written != expected_size:
            raise HTTPException(
                status_code=502,
                detail=f"Source file is incomplete: {written} of {expected_size} bytes",
            )
        logger.info(
            f"Source fetched: {written / 1048576:.1f} MB in {time.monotonic() - started:.1f} s"
        )

    async def _cut(self, source, target, entry, item):
        metadata = (item.get("media") or {}).get("metadata") or {}
        authors = metadata.get("authors") or []
        artist = authors[0].get("name", "") if authors and isinstance(authors[0], dict) else ""
        args = [
            self.cfg.ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{entry.start_ms / 1000:.3f}",
            "-i",
            str(source),
            "-t",
            f"{(entry.end_ms - entry.start_ms) / 1000:.3f}",
            # audio only: drops the cover (the watch sets album art itself)
            # and the chapter text track
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-metadata",
            f"title={entry.title}",
            "-metadata",
            f"album={metadata.get('title') or ''}",
            "-metadata",
            f"artist={artist}",
        ]
        if entry.total:
            args += ["-metadata", f"track={entry.number}/{entry.total}"]
        if entry.ext == ".m4a":
            args += ["-movflags", "+faststart", "-f", "mp4"]
        else:
            args += ["-f", "mp3"]
        args.append(str(target))

        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, stderr = await process.communicate()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            target.unlink(missing_ok=True)
            raise
        if process.returncode != 0:
            target.unlink(missing_ok=True)
            message = stderr.decode("utf-8", "replace").strip()[-500:]
            raise HTTPException(status_code=500, detail=f"ffmpeg failed: {message}")

    def _name(self, book_id):
        return self._titles.get(book_id) or f"The book {book_id}"

    # *************************************************************************
    # Paths

    def _book_dir(self, book_id):
        return self.root / safe_name(book_id)

    def _source_dir(self, book_id, audio_file):
        metadata = _metadata(audio_file)
        key = "-".join(
            [
                safe_name(audio_file.get("ino")),
                str(_int(metadata.get("size"))),
                str(_int(metadata.get("mtimeMs"))),
            ]
        )
        return self._book_dir(book_id) / key

    def _segment_path(self, book_id, audio_file, entry):
        name = f"{entry.start_ms}_{entry.end_ms}{entry.ext}"
        return self._source_dir(book_id, audio_file) / name

    def _source_path(self, book_id, audio_file):
        ext = (_metadata(audio_file).get("ext") or "").lower()
        if not _SAFE_EXT.match(ext):
            ext = ".bin"
        return self._source_dir(book_id, audio_file) / f"source{ext}"

    def _mapped_path(self, audio_file):
        path = _metadata(audio_file).get("path") or ""
        for abs_prefix, local_prefix in self.cfg.library_path_map:
            if path != abs_prefix and not path.startswith(abs_prefix + "/"):
                continue
            local = Path(local_prefix + path[len(abs_prefix) :]).resolve()
            if not local.is_relative_to(Path(local_prefix).resolve()):
                continue
            if local.is_file():
                self._missing.discard(local)
                return local
            # Checked for every segment, so report each file only once
            if local not in self._missing:
                self._missing.add(local)
                logger.warning(
                    f"Mapped source {local} not found, downloading instead. "
                    "Check ABS_LIBRARY_PATH_MAP and the library volume"
                )
        return None

    def _lock(self, key):
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock


def book_title(item):
    metadata = (item.get("media") or {}).get("metadata") or {}
    title = " ".join(str(metadata.get("title") or "").split())
    return f'"{title}"' if title else ""


def _metadata(audio_file):
    metadata = audio_file.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _int(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return 0


def _dir_size(path):
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for name in filenames:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(dirpath, name))
    return total
