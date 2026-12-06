"""每库扫描配置：深度与排除规则过滤测试。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from subangler.core.subliminal_adapter import (
    collect_video_paths,
    _match_excluded,
    is_same_base_language,
    match_sibling_subtitles,
    walk_once,
)


def _touch(root: Path, rel: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    return p


def _rel_paths(root: Path, paths: list[str]) -> set[str]:
    """统一用正斜杠比较，兼容 Windows。"""
    return {str(Path(p).relative_to(root)).replace("\\", "/") for p in paths}


@pytest.fixture
def media_tree(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    root.mkdir()
    for rel in (
        "root.mkv",
        "Season 1/ep01.mkv",
        "Season 1/ep02.mp4",
        "Season 1/extras/sample.mkv",
        "Season 2/sub/ep03.mkv",
        "@eaDir/thumb.mkv",
        ".hidden/secret.mkv",
        "Season 1/poster.jpg",
        "Season 1/info.nfo",
    ):
        _touch(root, rel)
    return root


def test_depth_limits_recursion(media_tree: Path):
    assert _rel_paths(media_tree, collect_video_paths(media_tree, scan_depth=1)) == {"root.mkv"}
    assert _rel_paths(media_tree, collect_video_paths(media_tree, scan_depth=2)) == {
        "root.mkv", "Season 1/ep01.mkv", "Season 1/ep02.mp4", "@eaDir/thumb.mkv",
    }


def test_exclude_patterns(media_tree: Path):
    paths = collect_video_paths(media_tree, exclude_patterns=["*sample*", "*.nfo"])
    rel = _rel_paths(media_tree, paths)
    assert "Season 1/extras/sample.mkv" not in rel
    assert "Season 1/ep01.mkv" in rel
    assert "root.mkv" in rel


def test_exclude_directory_prunes_subtree(media_tree: Path):
    rel = _rel_paths(media_tree, collect_video_paths(
        media_tree, exclude_patterns=["@eaDir", "Season 2"]
    ))
    assert not any(p.startswith("@eaDir") for p in rel)
    assert not any(p.startswith("Season 2") for p in rel)
    assert "Season 1/ep01.mkv" in rel


def test_hidden_and_sample_always_skipped(media_tree: Path):
    paths = collect_video_paths(media_tree)
    rel = _rel_paths(media_tree, paths)
    assert ".hidden/secret.mkv" not in rel
    assert not any(part.lower() == "sample" for p in rel for part in p.split("/"))
    assert "Season 1/poster.jpg" not in rel
    assert os.path.isabs(paths[0])


def test_match_excluded_glob_on_relpath_and_name():
    assert _match_excluded("Season 1/ep01.mkv", "ep01.mkv", ["*.mkv"])
    assert _match_excluded("Season 1/ep01.mkv", "ep01.mkv", ["Season 1/*"])
    assert _match_excluded("a/b.mkv", "b.mkv", ["a\\b.mkv"])
    assert not _match_excluded("Season 1/ep01.mkv", "ep01.mkv", ["Season 2/*"])


def test_walk_once_returns_videos_files_and_respects_depth(tmp_path: Path):
    root = tmp_path / "lib"
    for rel in ("a.mkv", "a.zh.srt", "a.nfo", "sub/b.mkv", "sub/b.zh-Hans.ass", "sub/c.txt", ".hidden/x.mkv"):
        _touch(root, rel)
    listing = walk_once(root, scan_depth=2)
    assert set(_rel_paths(root, list(listing.videos))) == {"a.mkv", "sub/b.mkv"}
    assert {"a.zh.srt", "a.nfo"} <= listing.files[str(root)]
    sub = root / "sub"
    assert {"b.mkv", "b.zh-Hans.ass", "c.txt"} <= listing.files[str(sub)]
    assert str(root / ".hidden") not in listing.files
    assert set(_rel_paths(root, list(walk_once(root, scan_depth=1).videos))) == {"a.mkv"}


def test_walk_once_separates_dir_errors_and_stat_errors(tmp_path: Path, monkeypatch):
    root = tmp_path / "lib"
    _touch(root, "a.mkv")
    _touch(root, "sub/b.mkv")

    real_scandir = os.scandir

    def broken_scandir(path):
        if str(path) == str(root / "sub"):
            raise OSError("access denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", broken_scandir)
    listing = walk_once(root, scan_depth=3)
    assert str(root / "sub") in listing.errors
    assert str(root / "a.mkv") in listing.videos

    monkeypatch.undo()
    real_stat = os.DirEntry.stat

    def broken_stat(self, *, follow_symlinks=True):
        if self.name == "a.mkv":
            raise OSError("bad file")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os.DirEntry, "stat", broken_stat)
    listing2 = walk_once(root, scan_depth=3)
    assert str(root / "a.mkv") in listing2.stat_errors
    assert listing2.errors == []
    assert str(root / "sub" / "b.mkv") in listing2.videos


def test_is_same_base_language():
    assert is_same_base_language("zh-CN", ["zh"])
    assert is_same_base_language("zho", ["zh"])
    assert is_same_base_language("zh-Hans", ["zh"])
    assert not is_same_base_language("yue", ["zh"])
    assert not is_same_base_language("en", ["zh"])
    assert not is_same_base_language("not-a-lang", ["zh"])


def test_match_sibling_subtitles_sorted_and_stable():
    files = {"a.mkv", "a.zh.srt", "a.zh-Hans.ass", "a.zh-TW.srt", "a.yue.srt",
             "a.en.srt", "ab.zh.srt", "a.srt"}
    expected = [("zh", "a.zh.srt"), ("zh", "a.zh-TW.srt"), ("zh", "a.zh-Hans.ass")]
    assert match_sibling_subtitles("/m/a.mkv", files, ["zh"]) == expected
    assert match_sibling_subtitles("/m/a.mkv", set(reversed(list(files))), ["zh"]) == expected


def test_walk_once_returns_videos_files_and_respects_depth(tmp_path: Path):
    root = tmp_path / "lib"
    for rel in ("a.mkv", "a.zh.srt", "a.nfo", "sub/b.mkv", "sub/b.zh-Hans.ass", "sub/c.txt", ".hidden/x.mkv"):
        _touch(root, rel)
    listing = walk_once(root, scan_depth=2)
    assert set(_rel_paths(root, list(listing.videos))) == {"a.mkv", "sub/b.mkv"}
    assert {"a.zh.srt", "a.nfo"} <= listing.files[str(root)]
    sub = root / "sub"
    assert {"b.mkv", "b.zh-Hans.ass", "c.txt"} <= listing.files[str(sub)]
    assert str(root / ".hidden") not in listing.files
    assert set(_rel_paths(root, list(walk_once(root, scan_depth=1).videos))) == {"a.mkv"}


def test_walk_once_separates_dir_errors_and_stat_errors(tmp_path: Path, monkeypatch):
    root = tmp_path / "lib"
    _touch(root, "a.mkv")
    _touch(root, "sub/b.mkv")

    real_scandir = os.scandir

    def broken_scandir(path):
        if str(path) == str(root / "sub"):
            raise OSError("access denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", broken_scandir)
    listing = walk_once(root, scan_depth=3)
    assert str(root / "sub") in listing.errors
    assert str(root / "a.mkv") in listing.videos

    monkeypatch.undo()
    real_stat = os.DirEntry.stat

    def broken_stat(self, *, follow_symlinks=True):
        if self.name == "a.mkv":
            raise OSError("bad file")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os.DirEntry, "stat", broken_stat)
    listing2 = walk_once(root, scan_depth=3)
    assert str(root / "a.mkv") in listing2.stat_errors
    assert listing2.errors == []
    assert str(root / "sub" / "b.mkv") in listing2.videos


def test_is_same_base_language():
    assert is_same_base_language("zh-CN", ["zh"])
    assert is_same_base_language("zho", ["zh"])
    assert is_same_base_language("zh-Hans", ["zh"])
    assert not is_same_base_language("yue", ["zh"])
    assert not is_same_base_language("en", ["zh"])
    assert not is_same_base_language("not-a-lang", ["zh"])


def test_match_sibling_subtitles_sorted_and_stable():
    files = {"a.mkv", "a.zh.srt", "a.zh-Hans.ass", "a.zh-TW.srt", "a.yue.srt",
             "a.en.srt", "ab.zh.srt", "a.srt"}
    expected = [("zh", "a.zh.srt"), ("zh", "a.zh-TW.srt"), ("zh", "a.zh-Hans.ass")]
    assert match_sibling_subtitles("/m/a.mkv", files, ["zh"]) == expected
    assert match_sibling_subtitles("/m/a.mkv", set(reversed(list(files))), ["zh"]) == expected
