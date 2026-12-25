import logging
import os
import shutil
from dataclasses import dataclass, fields, replace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SplitConfig:
    """Settings, read from the environment variables in _VARIABLES."""

    # Master switch. Off by default so public proxies never do the heavy
    # lifting unless their operator opts in.
    enabled: bool = False
    # Split even when the client did not ask for it (split=1)
    always: bool = False
    # A file with chapters is always split. One without is split if it reaches
    # EITHER threshold
    min_file_mb: float = 100
    min_duration_min: float = 90
    # Chapters shorter than this are merged into a neighbour
    min_segment_sec: float = 60
    # If > 0, chapters longer than this are subdivided
    max_segment_min: float = 0
    # Files without chapters are cut into parts of about this size (0 = don't split)
    chunk_mb: float = 25
    # Upper bound of entries per book (0 = none)
    max_segments: int = 0
    cache_dir: str = "./data/split_cache"
    # Cut files are removed when a book hasn't been used for this long
    cache_window_min: float = 60
    cache_max_gb: float = 20
    ffmpeg_concurrency: int = 2
    ffmpeg_path: str = "ffmpeg"
    # ((path in Audiobookshelf, path here), ...)
    library_path_map: tuple = ()

    @classmethod
    def from_env(cls):
        values = {f.name: _read(_VARIABLES[f.name], f.type, f.default) for f in fields(cls)}
        values["enabled"] = feature("SPLIT_ENABLED")
        if not os.getenv("SPLIT_ALWAYS"):
            # The store app never sends split=1, so the passthrough implies it
            values["always"] = feature("ABS_PASSTHROUGH")
        if values["library_path_map"] and not os.getenv("SERVER_ENDPOINT"):
            # Anyone could name a server of their own that "contains" our files
            logger.error("ABS_LIBRARY_PATH_MAP is ignored: it requires SERVER_ENDPOINT")
            values["library_path_map"] = ()
        return cls(**values).check_ffmpeg()

    def check_ffmpeg(self):
        if self.enabled and shutil.which(self.ffmpeg_path) is None:
            logger.error(
                f"Splitting is turned on but ffmpeg ({self.ffmpeg_path}) was not found. "
                "Splitting of large files is disabled."
            )
            return replace(self, enabled=False)
        return self


_VARIABLES = {f.name: f"SPLIT_{f.name.upper()}" for f in fields(SplitConfig)}
_VARIABLES.update(ffmpeg_path="FFMPEG_PATH", library_path_map="ABS_LIBRARY_PATH_MAP")


def feature(name):
    """Is it turned on, by its own variable or else by PERSONAL_HOST?"""
    return _read(name, bool, _read("PERSONAL_HOST", bool, False))


def _read(name, kind, default):
    value = os.getenv(name, "").strip()
    if not value:
        return default
    if kind is bool:
        return value.lower() in ("true", "1", "yes")
    if kind is tuple:
        # "/audiobooks:/abs-library;/podcasts:/abs-podcasts"
        pairs = [pair.split(":", 1) for pair in value.split(";") if ":" in pair]
        pairs = [(a.strip().rstrip("/"), b.strip().rstrip("/")) for a, b in pairs]
        return tuple((a, b) for a, b in pairs if a and b)
    try:
        return int(float(value)) if kind is int else kind(value)
    except ValueError:
        logger.warning(f"{name}={value!r} is not a number, using {default}")
        return default
