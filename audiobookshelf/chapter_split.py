"""Builds the list of files a watch sees for a book.

Audio files are replaced by "segments": one entry per chapter, or equal parts
if a large file has no chapters. Segments tile the original file exactly,
so absolute positions in the book - and therefore playback progress stored in
Audiobookshelf - are unchanged.

Everything here is pure: input is the Audiobookshelf item JSON, output is a
list of Entry objects. No I/O.
"""

import math
import re
from dataclasses import dataclass, replace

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
_SEGMENT_ID = re.compile(r"([A-Za-z0-9-]+)_(\d+)_(\d+)")


@dataclass
class Entry:
    """A file on the watch: a whole source file or a segment cut out of one."""

    audio_file: dict
    # position of the source file inside the book, seconds
    offset: float
    # position of the entry inside the source file, seconds
    start: float
    end: float
    title: str = ""
    # length of the chapter that gave the title, if chapters were merged
    title_length: float = 0
    # extension of the cut file, empty for whole files
    ext: str = ""
    filename: str = ""
    # whole seconds, as reported to the watch
    duration: int = 0
    number: int = 0
    total: int = 0

    @property
    def is_segment(self):
        return bool(self.ext)

    @property
    def ino(self):
        return str(self.audio_file.get("ino"))

    @property
    def length(self):
        return self.end - self.start

    @property
    def abs_start(self):
        return self.offset + self.start

    @property
    def abs_end(self):
        return self.offset + self.end

    @property
    def start_ms(self):
        return _round(self.start * 1000)

    @property
    def end_ms(self):
        return _round(self.end * 1000)

    @property
    def id(self):
        # The id alone describes the cut, so any proxy instance can regenerate
        # the file even after cache eviction or a chapter edit in ABS.
        return f"{self.ino}_{self.start_ms}_{self.end_ms}" if self.is_segment else self.ino


# *****************************************************************************
def build_layout(item, cfg, split=True):
    """The entries (whole files and segments) of a book in playback order."""
    chapters = _chapters(_media(item).get("chapters"))
    entries = []
    for audio_file, offset, duration in _timeline(item):
        entries += _split_file(audio_file, offset, duration, chapters, cfg if split else None)
    _limit_entries(entries, cfg.max_segments)

    for number, entry in enumerate(entries, start=1):
        entry.number, entry.total = number, len(entries)
        # The watch sums up whole seconds to convert between "file + offset" and
        # the position in the book. Rounding the boundaries instead of the
        # durations keeps the error below half a second anywhere in the book.
        entry.duration = _round(entry.abs_end) - _round(entry.abs_start)
        if entry.is_segment:
            entry.title = entry.title or f"Part {number}"
            entry.filename = _segment_filename(f"{number:03d} ", entry)
        else:
            entry.filename = file_metadata(entry.audio_file).get("filename") or ""
    return entries


def find_entry(layout, file_id):
    return next((entry for entry in layout if entry.id == file_id), None)


def is_segment_id(file_id):
    # Real Audiobookshelf inos never look like this
    return _SEGMENT_ID.fullmatch(file_id) is not None


def entry_from_id(item, file_id):
    """Entry for a segment id that isn't in the current layout, or None.

    Happens when the chapters or the settings were changed after the watch
    received its file list.
    """
    ino, start_ms, end_ms = _SEGMENT_ID.fullmatch(file_id).groups()
    start, end = int(start_ms) / 1000, int(end_ms) / 1000
    for audio_file, offset, duration in _timeline(item):
        ext = _output_ext(audio_file)
        if str(audio_file.get("ino")) == ino and ext and start < end <= duration + 1:
            titles = [
                title
                for time, title in _chapters(_media(item).get("chapters"))
                if time <= offset + start + _EDGE_SEC
            ]
            title = (titles or [""])[-1] or "Part"
            entry = Entry(audio_file, offset, start, end, title, ext=ext)
            entry.filename = _segment_filename("", entry)
            return entry
    return None


def file_metadata(audio_file):
    metadata = audio_file.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


# *****************************************************************************
def _split_file(audio_file, offset, duration, book_chapters, cfg):
    whole = Entry(audio_file, offset, 0.0, duration)
    ext = _output_ext(audio_file)
    if cfg is None or not ext or duration <= 0:
        return [whole]
    for chapters in (
        [(start - offset, title) for start, title in book_chapters],
        _chapters(audio_file.get("chapters")),
        _chunks(audio_file, duration, cfg),
    ):
        segments = _segments(replace(whole, ext=ext), chapters)
        _merge_short(segments, cfg.min_segment_sec)
        if len(segments) > 1:
            return _subdivide_long(segments, cfg.max_segment_min * 60)
    return [whole]


def _segments(whole, chapters):
    """Tile the file using chapter STARTS only.

    Chapter ends are ignored: they are often missing, overlapping or past the
    end of the file, while consecutive starts always tile without gaps.
    """
    cuts = [(0.0, "")]
    for start, title in chapters:
        if start - cuts[-1][0] < 0.001 or start <= _EDGE_SEC:
            # chapter that is already running when the file begins, or a duplicate
            cuts[-1] = (cuts[-1][0], title)
        elif start < whole.end - _EDGE_SEC:
            cuts.append((start, title))
    ends = [start for start, _ in cuts[1:]] + [whole.end]
    return [
        replace(whole, start=start, end=end, title=title)
        for (start, title), end in zip(cuts, ends)
    ]


def _chunks(audio_file, duration, cfg):
    """Starts of equal parts, if the file is large."""
    size_mb = _number(file_metadata(audio_file).get("size")) / 1024 / 1024
    if size_mb < cfg.min_file_mb and duration < cfg.min_duration_min * 60:
        return []
    count = round(size_mb / cfg.chunk_mb) if cfg.chunk_mb > 0 else 0
    return [(i * (duration / count), f"Part {i + 1}") for i in range(count)]


def _join(entries, i):
    """Merge an entry with the next one. The longest chapter gives the title."""
    first, second = entries[i], entries[i + 1]
    length, title = max(
        ((e.title_length or e.length, e.title) for e in (first, second)), key=lambda x: x[0]
    )
    entries[i : i + 2] = [replace(first, end=second.end, title=title, title_length=length)]


def _merge_short(segments, min_length):
    # A short chapter (credits, a "Part One" title card) joins the chapter that
    # follows it; only the last one joins its predecessor.
    while len(segments) > 1:
        i = min(range(len(segments)), key=lambda k: segments[k].length)
        if segments[i].length >= min_length:
            break
        _join(segments, min(i, len(segments) - 2))


def _subdivide_long(segments, max_length):
    result = []
    for segment in segments:
        if max_length <= 0 or segment.length <= max_length:
            result.append(segment)
            continue
        count = math.ceil(segment.length / max_length)
        step = segment.length / count
        cuts = [segment.start + i * step for i in range(count)] + [segment.end]
        for i, (start, end) in enumerate(zip(cuts, cuts[1:]), start=1):
            title = f"{segment.title} ({i}/{count})" if segment.title else ""
            result.append(replace(segment, start=start, end=end, title=title, title_length=0))
    return result


def _limit_entries(entries, limit):
    while 0 < limit < len(entries):
        pairs = [
            i
            for i, (a, b) in enumerate(zip(entries, entries[1:]))
            if a.is_segment and a.audio_file is b.audio_file
        ]
        if not pairs:
            break
        i = min(pairs, key=lambda k: entries[k + 1].end - entries[k].start)
        _join(entries, i)
        if entries[i].start == 0 and entries[i].end == entries[i].audio_file["duration"]:
            entries[i].ext = ""  # back in one piece


def _segment_filename(prefix, entry):
    # The watch picks the decoder from the last 3 characters of the filename
    clean = " ".join(_BAD_FILENAME_CHARS.sub(" ", entry.title).split())
    clean = clean[:_TITLE_LIMIT].rstrip(" .")
    return ((prefix + clean).strip() or "Part") + entry.ext


# *****************************************************************************
# Reading the item JSON


def _media(item):
    media = item.get("media") if isinstance(item, dict) else None
    return media if isinstance(media, dict) else {}


def _timeline(item):
    """(audio file, its position in the book, its duration) in playback order."""
    # Excluded files are not part of the book's timeline in ABS either.
    # Python's sort is stable, so books without indexes keep the server order.
    audio_files = [
        af
        for af in _media(item).get("audioFiles") or []
        if isinstance(af, dict) and not af.get("exclude")
    ]
    offset = 0.0
    for audio_file in sorted(audio_files, key=lambda af: af.get("index") or 0):
        duration = _number(audio_file.get("duration"))
        yield audio_file, offset, duration
        offset += duration


def _output_ext(audio_file):
    """Extension of the cut files, or "" if the file can't be split losslessly."""
    metadata = file_metadata(audio_file)
    ext = metadata.get("ext") or "." + (metadata.get("filename") or "").rpartition(".")[2]
    out_ext, codec = _SPLITTABLE.get(ext.lower(), ("", None))
    return out_ext if (audio_file.get("codec") or "").lower() == codec else ""


def _chapters(raw):
    """Sorted (start, title) pairs."""
    chapters = [
        (float(chapter["start"]), str(chapter.get("title") or ""))
        for chapter in raw or []
        if isinstance(chapter, dict) and isinstance(chapter.get("start"), (int, float))
    ]
    return sorted(chapters, key=lambda chapter: chapter[0])


def _number(value):
    return float(value) if isinstance(value, (int, float)) else 0.0


def _round(value):
    return math.floor(value + 0.5)
