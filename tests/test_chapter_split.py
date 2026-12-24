import pytest

from audiobookshelf.chapter_split import (
    build_layout,
    entry_from_id,
    find_entry,
    is_segment_id,
)
from audiobookshelf.split_config import SplitConfig

MB = 1024 * 1024
CFG = SplitConfig(enabled=True)


def audio_file(ino, duration, size_mb=10, ext=".m4b", codec="aac", index=None, **extra):
    af = {
        "ino": ino,
        "index": index,
        "duration": duration,
        "codec": codec,
        "metadata": {"filename": f"file{ino}{ext}", "ext": ext, "size": size_mb * MB},
    }
    af.update(extra)
    return af


def item(audio_files, chapters=None):
    return {
        "id": "li_book",
        "media": {
            "metadata": {"title": "Book", "authors": [{"name": "Author"}]},
            "audioFiles": audio_files,
            "chapters": chapters or [],
        },
    }


def chapters(*spec):
    # spec: (start, title) pairs; end values are deliberately sloppy
    return [
        {"id": i, "start": start, "end": start + 1, "title": title}
        for i, (start, title) in enumerate(spec)
    ]


def check_invariants(layout, total_duration):
    # integer durations must track the true absolute timeline within 0.5 s
    running = 0
    for entry in layout:
        running += entry.duration
        assert abs(running - entry.abs_end) <= 0.5
    assert layout[-1].abs_end == pytest.approx(total_duration)
    # entries tile the book with no gaps or overlaps
    for prev, cur in zip(layout, layout[1:]):
        assert cur.abs_start == pytest.approx(prev.abs_end)


def test_single_m4b_split_by_book_chapters():
    book = item(
        [audio_file("11", 3600.4, size_mb=300)],
        chapters((0, "Opening"), (100.7, "Chapter 1"), (1200.2, "Chapter 2"), (2500.9, "Chapter 3")),
    )
    layout = build_layout(book, CFG)

    assert [e.title for e in layout] == ["Opening", "Chapter 1", "Chapter 2", "Chapter 3"]
    assert all(e.is_segment for e in layout)
    assert [e.start_ms for e in layout] == [0, 100700, 1200200, 2500900]
    assert layout[-1].end_ms == 3600400
    assert layout[1].filename == "002 Chapter 1.m4a"
    assert layout[1].id == "11_100700_1200200"
    check_invariants(layout, 3600.4)


def test_small_file_with_chapters_is_split():
    book = item([audio_file("11", 1800, size_mb=40)], chapters((0, "A"), (900, "B")))
    assert [e.title for e in build_layout(book, CFG)] == ["A", "B"]


def test_book_with_one_file_per_chapter_is_left_alone():
    files = [audio_file(str(i), 1500.3, size_mb=20, index=i) for i in range(1, 118)]
    book = item(files, chapters(*((i * 1500.3, f"Chapter {i + 1}") for i in range(117))))
    assert not any(e.is_segment for e in build_layout(book, CFG))


def test_small_file_without_chapters_is_not_split():
    book = item([audio_file("11", 1800, size_mb=40)], chapters((0, "A")))
    layout = build_layout(book, CFG)
    assert len(layout) == 1
    assert not layout[0].is_segment
    assert layout[0].id == "11"
    assert layout[0].filename == "file11.m4b"


def test_long_but_small_file_is_split_by_duration_threshold():
    book = item([audio_file("11", 3 * 3600, size_mb=50)], chapters((0, "A"), (5000, "B")))
    assert len(build_layout(book, CFG)) == 2


def test_split_false_returns_plain_files():
    book = item([audio_file("11", 3600, size_mb=300)], chapters((0, "A"), (1800, "B")))
    layout = build_layout(book, CFG, split=False)
    assert len(layout) == 1 and not layout[0].is_segment


def test_chapterless_file_gets_equal_chunks():
    book = item([audio_file("11", 4 * 3600 + 10, size_mb=500)])
    layout = build_layout(book, CFG)
    assert len(layout) == 20  # 25 MB each
    assert [e.title for e in layout[:2]] == ["Part 1", "Part 2"]
    assert layout[0].filename == "001 Part 1.m4a"
    check_invariants(layout, 4 * 3600 + 10)


def test_chapterless_file_left_whole_when_fallback_disabled():
    cfg = SplitConfig(enabled=True, chunk_mb=0)
    book = item([audio_file("11", 4 * 3600, size_mb=500)])
    layout = build_layout(book, cfg)
    assert len(layout) == 1 and not layout[0].is_segment


def test_chunks_of_large_files_are_20_to_30_mb():
    for size in range(100, 2000, 7):
        layout = build_layout(item([audio_file("1", size * 60, size_mb=size)]), CFG)
        assert 20 <= size / len(layout) <= 30


def test_no_limit_on_the_number_of_chapters():
    starts = [(i * 120.0, f"C{i}") for i in range(250)]
    book = item([audio_file("1", 30000, size_mb=300)], chapters(*starts))
    assert len(build_layout(book, CFG)) == 250


def test_file_level_chapters_used_when_book_chapters_missing():
    af = audio_file(
        "11", 3600, size_mb=300, chapters=[{"start": 0, "title": "X"}, {"start": 2000, "title": "Y"}]
    )
    layout = build_layout(item([af]), CFG)
    assert [e.title for e in layout] == ["X", "Y"]


def test_short_chapters_are_merged():
    book = item(
        [audio_file("11", 3600, size_mb=300)],
        chapters(
            (0, "Opening Credits"),  # 12 s -> joins Chapter 1
            (12, "Chapter 1"),
            (1800, "Part Two"),  # 5 s title card -> joins Chapter 2
            (1805, "Chapter 2"),
            (3570, "End Credits"),  # 30 s, last -> joins Chapter 2
        ),
    )
    layout = build_layout(book, CFG)
    assert [(e.title, e.start_ms, e.end_ms) for e in layout] == [
        ("Chapter 1", 0, 1800000),
        ("Chapter 2", 1800000, 3600000),
    ]


def test_multi_file_book_with_one_large_file():
    files = [
        audio_file("1", 600.6, size_mb=20, index=1),
        audio_file("2", 7200.3, size_mb=400, index=2),
        audio_file("3", 300.2, size_mb=10, index=3),
    ]
    # book chapters are absolute; the big file starts at 600.6
    book = item(
        files,
        chapters((0, "Intro"), (600.6, "Chapter 1"), (3000.6, "Chapter 2"), (7800.9, "Outro")),
    )
    layout = build_layout(book, CFG)

    assert [("segment" if e.is_segment else "file", e.ino) for e in layout] == [
        ("file", "1"),
        ("segment", "2"),
        ("segment", "2"),
        ("file", "3"),
    ]
    assert layout[1].start_ms == 0 and layout[1].end_ms == 2400000
    assert layout[2].start_ms == 2400000 and layout[2].end_ms == 7200300
    assert [e.title for e in layout[1:3]] == ["Chapter 1", "Chapter 2"]
    check_invariants(layout, 600.6 + 7200.3 + 300.2)


def test_chapter_spanning_into_file_names_first_segment():
    files = [audio_file("1", 1000, size_mb=20, index=1), audio_file("2", 7200, size_mb=400, index=2)]
    book = item(files, chapters((0, "Chapter 1"), (4000, "Chapter 2")))
    layout = build_layout(book, CFG)
    assert [e.title for e in layout[1:]] == ["Chapter 1", "Chapter 2"]


def test_excluded_files_are_dropped_and_order_follows_index():
    files = [
        audio_file("3", 100, index=3),
        audio_file("1", 100, index=1),
        audio_file("2", 100, index=2, exclude=True),
    ]
    layout = build_layout(item(files), CFG)
    assert [e.ino for e in layout] == ["1", "3"]
    assert layout[1].abs_start == 100


def test_unsupported_formats_are_never_split():
    flac = audio_file("1", 4 * 3600, size_mb=900, ext=".flac", codec="flac")
    alac = audio_file("2", 4 * 3600, size_mb=900, ext=".m4b", codec="alac", index=2)
    layout = build_layout(item([flac, alac]), CFG)
    assert [e.is_segment for e in layout] == [False, False]


def test_mp3_is_split_to_mp3():
    book = item([audio_file("1", 3600, size_mb=200, ext=".mp3", codec="mp3")], chapters((0, "A"), (1800, "B")))
    layout = build_layout(book, CFG)
    assert [e.filename for e in layout] == ["001 A.mp3", "002 B.mp3"]


def test_max_segments_cap_merges_shortest_neighbours():
    starts = [(i * 120.0, f"C{i}") for i in range(100)]  # 100 two-minute chapters
    book = item([audio_file("1", 12000, size_mb=300)], chapters(*starts))
    layout = build_layout(book, SplitConfig(enabled=True, max_segments=30))
    assert len(layout) == 30
    check_invariants(layout, 12000)


def test_max_segment_length_subdivides():
    book = item([audio_file("1", 3 * 3600, size_mb=300)], chapters((0, "Long"), (10000, "Short")))
    layout = build_layout(book, SplitConfig(enabled=True, max_segment_min=60))
    assert [e.title for e in layout] == ["Long (1/3)", "Long (2/3)", "Long (3/3)", "Short"]
    check_invariants(layout, 3 * 3600)


def test_filenames_are_sanitised_and_truncated():
    title = 'Chapter 1: "The / Beginning" ' + "x" * 60
    book = item([audio_file("1", 3600, size_mb=300)], chapters((0, title), (1800, "B")))
    name = build_layout(book, CFG)[0].filename
    assert name.endswith(".m4a")
    assert not any(c in name for c in '\\/:*?"<>|')
    assert len(name) <= 4 + 40 + 4


def test_rounding_drift_bounded_over_many_files():
    files = [audio_file(str(i), 61.49, index=i) for i in range(1, 201)]
    layout = build_layout(item(files), CFG)
    check_invariants(layout, 61.49 * 200)
    # plain truncation (what the watch did before) would be ~98 s behind
    assert sum(e.duration for e in layout) == round(61.49 * 200)


def test_segment_ids():
    assert is_segment_id("9_0_4500")
    assert not is_segment_id("123") and not is_segment_id("../x_1_2")
    book = item([audio_file("9", 3600, size_mb=300)], chapters((0, "A"), (1800, "B")))
    layout = build_layout(book, CFG)
    assert find_entry(layout, "9_1800000_3600000").title == "B"
    assert find_entry(layout, "9_1_2") is None
    # not in the layout, but still a valid cut
    entry = entry_from_id(book, "9_1900000_2000000")
    assert (entry.id, entry.title, entry.filename) == ("9_1900000_2000000", "B", "B.m4a")
    for bad in ("8_0_1000", "9_5_5", "9_0_9999999"):
        assert entry_from_id(book, bad) is None


def test_garbage_input_does_not_crash():
    assert build_layout({}, CFG) == []
    assert build_layout({"media": {"audioFiles": [None, "x"], "chapters": [None]}}, CFG) == []
