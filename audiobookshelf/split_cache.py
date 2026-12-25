"""Cuts segments out of audio files and keeps them on disk for a while.

    {cache_dir}/{book}/{ino}-{size}-{mtimeMs}/{startMs}_{endMs}.m4a
    {cache_dir}/{book}/{ino}-{size}-{mtimeMs}/source     (only while cutting)

The modification time of a book's folder is the last time the book was used.
"""

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from fastapi import HTTPException
from fastapi.responses import FileResponse

import audiobookshelf.redused_api as abs_api
from audiobookshelf.chapter_split import file_metadata

logger = logging.getLogger(__name__)

# Free space needed before fetching a source: the source itself plus its segments
_DISK_HEADROOM = 2.2
# The size limit never removes a book that was used this recently
_IN_USE_SEC = 600


def safe_name(value):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", str(value)):
        raise HTTPException(status_code=400, detail="Invalid identifier")
    return str(value)


def quoted(title):
    """For the log."""
    return '"' + " ".join(title.split()) + '"'


@dataclass(frozen=True)
class Book:
    """A book and what it takes to download its files from Audiobookshelf."""

    id: str
    item: dict
    server_url: str
    token: str

    @property
    def folder(self):
        # Ids are only unique per server
        server = hashlib.sha256(self.server_url.encode()).hexdigest()[:8]
        return f"{safe_name(self.id)}-{server}"

    @property
    def info(self):
        return abs_api.get_book_info(self.item)

    @property
    def name(self):
        return quoted(self.info["title"])


class TrackedFileResponse(FileResponse):
    """FileResponse that calls on_report(sent_bytes, complete) at the end."""

    def __init__(self, *args, on_report, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_report = on_report

    async def __call__(self, scope, receive, send):
        sent, complete, lost = 0, False, False

        async def counting_send(message):
            nonlocal sent, complete
            if message["type"] == "http.response.body" and not lost:
                complete = not message.get("more_body")
                sent += len(message.get("body", b""))
            await send(message)

        async def watch_disconnect():
            # The server silently ignores writes to a closed connection, so
            # this is the only way to notice that the client has gone
            nonlocal lost
            while (await receive())["type"] != "http.disconnect":
                pass
            lost = True

        watcher = asyncio.create_task(watch_disconnect())
        try:
            await super().__call__(scope, receive, counting_send)
        finally:
            watcher.cancel()
            self._on_report(sent, complete)


class SplitCache:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg.cache_dir)
        self._semaphore = asyncio.Semaphore(max(1, cfg.ffmpeg_concurrency))
        self._locks = defaultdict(asyncio.Lock)  # by path of the file being made
        self._tasks = {}
        self._missing = set()  # mapped sources already reported as missing
        self._names = {}  # of the books by folder, for the log

    # *************************************************************************
    # Segments

    def prepare(self, book, layout):
        """Cut every segment of the book in the background.

        Detached from the request that started it, so a watch giving up on a
        slow response doesn't lose work.
        """
        segments = [entry for entry in layout if entry.is_segment]
        if book.folder in self._tasks or all(self._path(book, s).exists() for s in segments):
            return
        task = asyncio.create_task(self._prepare(book, segments))
        self._tasks[book.folder] = task
        task.add_done_callback(lambda _: self._tasks.pop(book.folder, None))

    async def _prepare(self, book, segments):
        started = time.monotonic()
        try:
            for segment in segments:
                await self.ensure_segment(book, segment)
            for source in (self.root / book.folder).glob("*/source"):
                source.unlink(missing_ok=True)
        except HTTPException as e:
            logger.error(f"Failed to prepare {book.name}: {e.detail}")
        except Exception:
            logger.exception(f"Failed to prepare {book.name}")
        else:
            seconds = time.monotonic() - started
            logger.info(f"{book.name} is ready: {len(segments)} segments in {seconds:.1f} s")

    async def ensure_segment(self, book, segment):
        """Path of the cut file, which is made if necessary."""
        target = self._path(book, segment)
        self._names[book.folder] = book.name
        async with self._locks[target]:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.utime(self.root / book.folder)
            if not target.exists():
                source = self._library_file(segment.audio_file)
                if source is None:
                    source = await self._fetch(book, segment.audio_file, target.parent / "source")
                partial = target.with_suffix(".part")
                async with self._semaphore:
                    await self._cut(source, partial, segment, book.info)
                os.replace(partial, target)
        return target

    def _path(self, book, segment):
        # The folder changes whenever the source file does
        metadata = file_metadata(segment.audio_file)
        key = f"{segment.ino}-{metadata.get('size')}-{metadata.get('mtimeMs')}"
        name = f"{segment.start_ms}_{segment.end_ms}{segment.ext}"
        return self.root / book.folder / safe_name(key) / name

    async def _cut(self, source, target, segment, info):
        tags = {"title": segment.title, "album": info["title"], "artist": info["author"]}
        if segment.total:
            tags["track"] = f"{segment.number}/{segment.total}"
        process = await asyncio.create_subprocess_exec(
            self.cfg.ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{segment.start_ms / 1000:.3f}",
            "-i", str(source),
            "-t", f"{(segment.end_ms - segment.start_ms) / 1000:.3f}",
            # audio only: drops the cover (the watch sets album art itself)
            # and the chapter text track
            "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1",
            *(arg for tag, value in tags.items() for arg in ("-metadata", f"{tag}={value}")),
            *(["-movflags", "+faststart", "-f", "mp4"] if segment.ext == ".m4a" else ["-f", "mp3"]),
            str(target),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            _, stderr = await process.communicate()
        finally:
            if process.returncode is None:  # cancelled
                process.kill()
        if process.returncode != 0:
            message = stderr.decode("utf-8", "replace").strip()[-500:]
            raise HTTPException(status_code=500, detail=f"ffmpeg failed: {message}")

    # *************************************************************************
    # Source files

    def _library_file(self, audio_file):
        """The source file in the mounted library (ABS_LIBRARY_PATH_MAP), if any."""
        path = file_metadata(audio_file).get("path") or ""
        for abs_prefix, local_prefix in self.cfg.library_path_map:
            if not path.startswith(abs_prefix + "/"):
                continue
            local = Path(local_prefix + path[len(abs_prefix) :]).resolve()
            if not local.is_relative_to(Path(local_prefix).resolve()):
                continue
            if local.is_file():
                return local
            # Checked for every segment, so report each file only once
            if local not in self._missing:
                self._missing.add(local)
                logger.warning(
                    f"Mapped source {local} not found, downloading instead. "
                    "Check ABS_LIBRARY_PATH_MAP and the library volume"
                )
        return None

    async def _fetch(self, book, audio_file, target):
        """Download the source file from Audiobookshelf."""
        async with self._locks[target]:
            if target.exists():
                return target
            size = file_metadata(audio_file).get("size") or 0
            if shutil.disk_usage(target.parent).free < size * _DISK_HEADROOM:
                raise HTTPException(status_code=507, detail="Not enough disk space on the proxy")
            started = time.monotonic()
            partial = target.with_suffix(".part")
            url = f"{book.server_url}/api/items/{book.id}/file/{audio_file['ino']}/download"
            try:
                async with aiohttp.request(
                    "GET",
                    url,
                    headers={"Authorization": f"Bearer {book.token}"},
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300),
                ) as resp:
                    if resp.status != 200:
                        reason = (await resp.content.read(500)).decode("utf-8", "replace")
                        if resp.status == 204:
                            reason = "left to nginx (X-Accel-Redirect)? Use ABS_LIBRARY_PATH_MAP"
                        raise HTTPException(
                            status_code=resp.status if resp.status >= 400 else 502,
                            detail="Audiobookshelf didn't send the source file: "
                            f"{resp.status} {' '.join(reason.split())}",
                        )
                    with open(partial, "wb") as file:
                        async for chunk in resp.content.iter_chunked(1024 * 1024):
                            await asyncio.to_thread(file.write, chunk)
            except aiohttp.ClientError as e:
                raise HTTPException(status_code=502, detail=f"Fetching the source file failed: {e}")
            written = partial.stat().st_size
            if size and written != size:
                raise HTTPException(
                    status_code=502, detail=f"Source file is incomplete: {written} of {size} bytes"
                )
            os.replace(partial, target)
            seconds = time.monotonic() - started
            logger.info(
                f"{book.name}: source fetched from Audiobookshelf, "
                f"{written / 1048576:.1f} MB in {seconds:.1f} s"
            )
            return target

    # *************************************************************************
    # Cleaning up

    async def purge_loop(self):
        while True:
            try:
                await self.purge()
            except Exception:
                logger.exception("Failed to purge the split cache")
            await asyncio.sleep(max(10, min(300, self.cfg.cache_window_min * 60 / 4)))

    async def purge(self):
        self._locks = defaultdict(
            asyncio.Lock, {path: lock for path, lock in self._locks.items() if lock.locked()}
        )
        busy = {path.relative_to(self.root).parts[0] for path in self._locks}
        await asyncio.to_thread(self._purge, busy)

    def _purge(self, busy):
        """Remove books that weren't used lately, and the oldest above the size limit."""
        if not self.root.exists():
            return
        folders = [(f.stat().st_mtime, f) for f in self.root.iterdir() if f.is_dir()]
        total = 0
        for used, folder in sorted(folders, reverse=True):
            total += sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
            age = time.time() - used
            expired = age > self.cfg.cache_window_min * 60
            too_much = 0 < self.cfg.cache_max_gb * 1024**3 < total and age > _IN_USE_SEC
            if folder.name not in busy and (expired or too_much):
                shutil.rmtree(folder, ignore_errors=True)
                name = self._names.pop(folder.name, f"Book {folder.name}")
                reason = "" if expired else "size limit reached, "
                logger.info(f"{name}: cut files removed, {reason}last used {age / 60:.0f} min ago")

    async def stop(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
