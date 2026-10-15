import logging
import os
import shutil
from dataclasses import dataclass, replace

logger = logging.getLogger(__name__)


def _env_bool(name, default):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ["true", "1", "yes"]


def _env_float(name, default):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        logger.warning(f"{name}={value!r} is not a number, using {default}")
        return default


def _parse_path_map(value):
    # "/audiobooks:/abs-library;/podcasts:/abs-podcasts" -> ((abs_prefix, local_prefix), ...)
    result = []
    for pair in (value or "").split(";"):
        if ":" not in pair:
            continue
        abs_prefix, local_prefix = pair.split(":", 1)
        abs_prefix = abs_prefix.strip().rstrip("/")
        local_prefix = local_prefix.strip().rstrip("/")
        if abs_prefix and local_prefix:
            result.append((abs_prefix, local_prefix))
    return tuple(result)


@dataclass(frozen=True)
class SplitConfig:
    # Master switch. Off by default so public proxies never do the heavy
    # lifting unless their operator opts in.
    enabled: bool = False
    # Split even when the client did not ask for it (split=1)
    always: bool = False
    # A file is split if it reaches EITHER threshold
    min_file_mb: float = 100
    min_duration_min: float = 90
    # Chapters shorter than this are merged into a neighbour
    min_segment_sec: float = 60
    # If > 0, chapters longer than this are subdivided
    max_segment_min: float = 0
    # Files without chapters are cut into parts of this length (0 = don't split)
    fallback_segment_min: float = 30
    # Upper bound of entries per book (the watch stores the whole list in one 32 KB value)
    max_segments: int = 80
    cache_dir: str = "./data/split_cache"
    # A book's cache is removed this long after the sync that touched it started
    cache_window_min: float = 60
    cache_max_gb: float = 20
    ffmpeg_concurrency: int = 2
    ffmpeg_path: str = "ffmpeg"
    library_path_map: tuple = ()

    @classmethod
    def from_env(cls):
        cfg = cls(
            enabled=_env_bool("SPLIT_ENABLED", cls.enabled),
            # The store app never sends split=1, so the passthrough implies it
            always=_env_bool("SPLIT_ALWAYS", _env_bool("ABS_PASSTHROUGH", cls.always)),
            min_file_mb=_env_float("SPLIT_MIN_FILE_MB", cls.min_file_mb),
            min_duration_min=_env_float(
                "SPLIT_MIN_DURATION_MIN", cls.min_duration_min
            ),
            min_segment_sec=_env_float("SPLIT_MIN_SEGMENT_SEC", cls.min_segment_sec),
            max_segment_min=_env_float("SPLIT_MAX_SEGMENT_MIN", cls.max_segment_min),
            fallback_segment_min=_env_float(
                "SPLIT_FALLBACK_SEGMENT_MIN", cls.fallback_segment_min
            ),
            max_segments=int(_env_float("SPLIT_MAX_SEGMENTS", cls.max_segments)),
            cache_dir=os.getenv("SPLIT_CACHE_DIR") or cls.cache_dir,
            cache_window_min=_env_float(
                "SPLIT_CACHE_WINDOW_MIN", cls.cache_window_min
            ),
            cache_max_gb=_env_float("SPLIT_CACHE_MAX_GB", cls.cache_max_gb),
            ffmpeg_concurrency=max(
                1, int(_env_float("SPLIT_FFMPEG_CONCURRENCY", cls.ffmpeg_concurrency))
            ),
            ffmpeg_path=os.getenv("FFMPEG_PATH") or cls.ffmpeg_path,
            library_path_map=_parse_path_map(os.getenv("ABS_LIBRARY_PATH_MAP")),
        )
        return cfg.check_ffmpeg()

    def check_ffmpeg(self):
        if self.enabled and shutil.which(self.ffmpeg_path) is None:
            logger.error(
                f"SPLIT_ENABLED is set but ffmpeg ({self.ffmpeg_path}) was not found. "
                "Splitting of large files is disabled."
            )
            return replace(self, enabled=False)
        return self
