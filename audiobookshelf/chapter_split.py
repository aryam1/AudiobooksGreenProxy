"""Builds the list of files a watch sees for a book.

Audio files are replaced by "segments": one entry per chapter, or equal parts
if a large file has no chapters. Segments tile the original file exactly, so absolute positions in the book - and therefore playback
progress stored in Audiobookshelf - are unchanged.

Everything here is pure: input is the Audiobookshelf item JSON, output is a
list of Entry objects. No I/O.
"""

import math
import re
from dataclasses import dataclass

FILE = "file"
SEGMENT = "segment"

# source extension -> (extension of the cut files, codec required for a lossless cut)
_SPLITTABLE = {
    ".m4b": (".m4a", "aac"),
    ".m4a": (".m4a", "aac"),
    ".mp4": (".m4a", "aac"),
    ".mp3": (".mp3", "mp3"),
}

# Chapter starts closer than this to the beginning/end of a file are ignored
_EDGE_SEC = 1.0
_TITLE_LIMIT = 40
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_SEGMENT_ID = re.compile(r"^([A-Za-z0-9-]+)_(\d+)_(\d+)$")


@dataclass
class Entry:
    kind: str
    ino: str
    filename: str
    # position of the entry inside the whole book, seconds
    abs_start: float
    abs_end: float
    # cut boundaries inside the source file, milliseconds (segments only)
    start_ms: int = 0
    end_ms: int = 0
    title: str = ""
    ext: str = ""
    # integer duration reported to the watch (see _assign_durations)
    duration: int = 0
    number: int = 0
    total: int = 0

    @property
    def is_segment(self):
        return self.kind == SEGMENT

    @property
    def id(self):
        if self.is_segment:
            return segment_id(self.ino, self.start_ms, self.end_ms)
        return self.ino


@dataclass
class _Seg:
    start: float
    end: float
    title: str
    # length of the part whose title is kept after merges
    weight: float = -1.0

    def __post_init__(self):
        if self.weight < 0:
            self.weight = self.length

    @property
    def length(self):
        return self.end - self.start

    def merged(self, other):
        title = self.title if self.weight >= other.weight else other.title
        return _Seg(self.start, other.end, title, max(self.weight, other.weight))


@dataclass
class _FilePlan:
    audio_file: dict
    t0: float
    duration: float
    segs: list = None


# *****************************************************************************
def segment_id(ino, start_ms, end_ms):
    # Stateless: the id alone describes the cut, so any proxy instance can
    # regenerate the file even after cache eviction or a chapter edit in ABS.
    return f"{ino}_{start_ms}_{end_ms}"


def parse_segment_id(file_id):
    match = _SEGMENT_ID.match(file_id or "")
    if not match:
        return None
    return match.group(1), int(match.group(2)), int(match.group(3))


def output_ext(audio_file):
    """Extension of the cut files, or None if the file can't be split losslessly."""
    ext = (_metadata(audio_file).get("ext") or "").lower()
    if not ext:
        filename = _metadata(audio_file).get("filename") or ""
        ext = filename[filename.rfind(".") :].lower() if "." in filename else ""
    splittable = _SPLITTABLE.get(ext)
    if splittable is None:
        return None
    out_ext, codec = splittable
    if (audio_file.get("codec") or "").lower() != codec:
        return None
    return out_ext


def audio_file_by_ino(item, ino):
    for audio_file in _media(item).get("audioFiles") or []:
        if isinstance(audio_file, dict) and str(audio_file.get("ino")) == str(ino):
            return audio_file
    return None


def chapter_title_at(item, abs_time):
    title = ""
    for start, chapter_title in _chapters(_media(item).get("chapters")):
        if start <= abs_time + _EDGE_SEC:
            title = chapter_title
    return title


def find_entry(layout, file_id):
    for entry in layout:
        if entry.id == file_id:
            return entry
    return None


def has_segments(layout):
    return any(entry.is_segment for entry in layout)


def make_segment_entry(item, ino, start_ms, end_ms):
    """Entry for a segment id that isn't in the current layout.

    Happens when the chapters were edited in ABS after the watch received its
    file list. The id alone describes the cut, so it can still be served.
    Returns None if the id doesn't describe a valid cut of this book.
    """
    audio_file = audio_file_by_ino(item, ino)
    if audio_file is None or audio_file.get("exclude"):
        return None
    ext = output_ext(audio_file)
    duration_ms = _number(audio_file.get("duration")) * 1000
    if ext is None or not (0 <= start_ms < end_ms <= duration_ms + 1000):
        return None

    t0 = 0.0
    for af in _included_audio_files(item):
        if af is audio_file:
            break
        t0 += _number(af.get("duration"))

    title = chapter_title_at(item, t0 + start_ms / 1000) or "Part"
    return Entry(
        kind=SEGMENT,
        ino=str(ino),
        filename=_segment_filename(None, title, ext),
        abs_start=t0 + start_ms / 1000,
        abs_end=t0 + end_ms / 1000,
        start_ms=start_ms,
        end_ms=end_ms,
        title=title,
        ext=ext,
    )


# *****************************************************************************
def build_layout(item, cfg, split=True):
    """Return the entries (whole files and segments) of a book in playback order."""
    book_chapters = _chapters(_media(item).get("chapters"))

    plans = []
    t0 = 0.0
    for audio_file in _included_audio_files(item):
        duration = _number(audio_file.get("duration"))
        plan = _FilePlan(audio_file, t0, duration)
        if split:
            plan.segs = _plan_segments(plan, book_chapters, cfg)
        plans.append(plan)
        t0 += duration

    _enforce_max_entries(plans, cfg.max_segments)

    entries = []
    for plan in plans:
        ino = str(plan.audio_file.get("ino"))
        if plan.segs and len(plan.segs) >= 2:
            ext = output_ext(plan.audio_file)
            for seg in plan.segs:
                entries.append(
                    Entry(
                        kind=SEGMENT,
                        ino=ino,
                        filename="",
                        abs_start=plan.t0 + seg.start,
                        abs_end=plan.t0 + seg.end,
                        start_ms=_round_half_up(seg.start * 1000),
                        end_ms=_round_half_up(seg.end * 1000),
                        title=seg.title,
                        ext=ext,
                    )
                )
        else:
            entries.append(
                Entry(
                    kind=FILE,
                    ino=ino,
                    filename=_metadata(plan.audio_file).get("filename") or "",
                    abs_start=plan.t0,
                    abs_end=plan.t0 + plan.duration,
                )
            )

    _assign_durations(entries)
    for number, entry in enumerate(entries, start=1):
        entry.number = number
        entry.total = len(entries)
        if entry.is_segment:
            if not entry.title:
                entry.title = f"Part {number}"
            entry.filename = _segment_filename(number, entry.title, entry.ext)
    return entries


# *****************************************************************************
def _plan_segments(plan, book_chapters, cfg):
    audio_file = plan.audio_file
    if plan.duration <= 0 or output_ext(audio_file) is None:
        return None

    candidates = [
        lambda: _segments_from_chapters(book_chapters, plan.t0, plan.duration),
        lambda: _segments_from_chapters(
            _chapters(audio_file.get("chapters")), 0.0, plan.duration
        ),
    ]
    if _is_large(audio_file, plan.duration, cfg):
        candidates.append(lambda: _chunks(audio_file, plan.duration, cfg.chunk_mb))
    for candidate in candidates:
        segs = _merge_short(candidate(), cfg.min_segment_sec)
        if len(segs) >= 2:
            break
    else:
        return None

    if cfg.max_segment_min > 0:
        segs = _subdivide_long(segs, cfg.max_segment_min * 60)
    return segs


def _is_large(audio_file, duration, cfg):
    size = _number(_metadata(audio_file).get("size"))
    return size >= cfg.min_file_mb * 1024 * 1024 or duration >= cfg.min_duration_min * 60


def _segments_from_chapters(chapters, t0, duration):
    """Tile [0, duration] using chapter STARTS only.

    Chapter ends are ignored: they are often missing, overlapping or past the
    end of the file, while consecutive starts always tile without gaps.
    """
    first_title = ""
    starts = []
    for start, title in chapters:
        rel = start - t0
        if rel <= _EDGE_SEC:
            # chapter that is already running when this file begins
            first_title = title
        elif rel < duration - _EDGE_SEC:
            starts.append((rel, title))

    segs = []
    prev_start, prev_title = 0.0, first_title
    for rel, title in starts:
        if rel - prev_start < 0.001:
            prev_title = title
            continue
        segs.append(_Seg(prev_start, rel, prev_title))
        prev_start, prev_title = rel, title
    segs.append(_Seg(prev_start, duration, prev_title))
    return segs


def _chunks(audio_file, duration, chunk_mb):
    size = _number(_metadata(audio_file).get("size"))
    if size <= 0:
        return []
    return _fixed_segments(duration, chunk_mb * 1024 * 1024 * duration / size)


def _fixed_segments(duration, part_length):
    if part_length <= 0:
        return []
    count = max(1, round(duration / part_length))
    step = duration / count
    return [
        _Seg(i * step, duration if i == count - 1 else (i + 1) * step, f"Part {i + 1}")
        for i in range(count)
    ]


def _merge_short(segs, min_length):
    # A short chapter (credits, a "Part One" title card) joins the chapter that
    # follows it; only the last one joins its predecessor.
    segs = list(segs)
    while len(segs) > 1:
        short = [i for i, seg in enumerate(segs) if seg.length < min_length]
        if not short:
            break
        i = min(short, key=lambda k: segs[k].length)
        a = i if i < len(segs) - 1 else i - 1
        segs[a : a + 2] = [segs[a].merged(segs[a + 1])]
    return segs


def _subdivide_long(segs, max_length):
    result = []
    for seg in segs:
        if seg.length <= max_length:
            result.append(seg)
            continue
        count = math.ceil(seg.length / max_length)
        step = seg.length / count
        for k in range(count):
            end = seg.end if k == count - 1 else seg.start + (k + 1) * step
            title = f"{seg.title} ({k + 1}/{count})" if seg.title else ""
            result.append(_Seg(seg.start + k * step, end, title))
    return result


def _enforce_max_entries(plans, max_entries):
    if max_entries <= 0:
        return
    total = sum(len(plan.segs) if plan.segs else 1 for plan in plans)
    while total > max_entries:
        best = None
        for plan in plans:
            if not plan.segs or len(plan.segs) < 2:
                continue
            for k in range(len(plan.segs) - 1):
                combined = plan.segs[k + 1].end - plan.segs[k].start
                if best is None or combined < best[0]:
                    best = (combined, plan, k)
        if best is None:
            return
        _, plan, k = best
        plan.segs[k : k + 2] = [plan.segs[k].merged(plan.segs[k + 1])]
        total -= 1


def _assign_durations(entries):
    # The watch keeps durations as whole seconds and sums them to convert
    # between "file + offset" and the absolute book position. Rounding the
    # cumulative boundaries (instead of each duration) makes the sums
    # telescope, so the error never exceeds half a second anywhere in the book.
    for entry in entries:
        entry.duration = _round_half_up(entry.abs_end) - _round_half_up(entry.abs_start)


def _segment_filename(number, title, ext):
    # The watch picks the decoder from the last 3 characters of the filename
    clean = " ".join(_BAD_FILENAME_CHARS.sub(" ", title).split())
    clean = clean[:_TITLE_LIMIT].rstrip(" .")
    prefix = f"{number:03d} " if number else ""
    return ((prefix + clean).strip() or "Part") + ext


# *****************************************************************************
def _media(item):
    media = item.get("media") if isinstance(item, dict) else None
    return media if isinstance(media, dict) else {}


def _included_audio_files(item):
    # Excluded files are not part of the book's timeline in ABS either.
    # Python's sort is stable, so books without indexes keep the server order.
    audio_files = [
        af
        for af in _media(item).get("audioFiles") or []
        if isinstance(af, dict) and not af.get("exclude")
    ]
    audio_files.sort(key=lambda af: af.get("index") or 0)
    return audio_files


def _metadata(audio_file):
    metadata = audio_file.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _chapters(raw):
    result = []
    for chapter in raw or []:
        if not isinstance(chapter, dict):
            continue
        start = chapter.get("start")
        if isinstance(start, (int, float)) and not isinstance(start, bool):
            result.append((float(start), str(chapter.get("title") or "")))
    result.sort(key=lambda chapter: chapter[0])
    return result


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _round_half_up(value):
    return int(math.floor(value + 0.5))
