"""Subliminal 版本适配层。

所有对 Subliminal 的调用集中在此文件，隔离上游版本差异（见设计方案第 2 节）。
复用其数据结构与算法（scan_videos / refine / compute_score / save_subtitles），
不使用 download_best_subtitles 的一次性编排，改由 DownloadOrchestrator 自建流程。

当前适配版本：subliminal 2.8.0
"""

from __future__ import annotations

import fnmatch
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from babelfish import Language
from subliminal import ProviderPool, compute_score as subliminal_compute_score
from subliminal import refine, region, save_subtitles as subliminal_save_subtitles
from subliminal.core import list_subtitles as subliminal_list_subtitles
from subliminal.subtitle import EmbeddedSubtitle, Subtitle
from subliminal.video import Video

logger = logging.getLogger(__name__)

# 解析逻辑升级时手工加 1，全库会重新解析一次（增量扫描的指纹第三项）。
REFINE_VERSION = 1

# 系统固定单中文：目标语言 alpha2 及其等价语言码前缀（zh/zho/yue 都视为中文字幕）。
TARGET_LANG = "zh"
TARGET_LANG_PREFIXES = ("zh", "zho", "yue")

# 配置里的语言码是 alpha2（zh/en），babelfish 构造需用 fromalpha2
_ALPHA3 = {"zh": "zho", "en": "eng", "ja": "jpn", "ko": "kor", "fr": "fra", "de": "deu", "es": "spa"}

# 页面/配置使用的友好名 -> Subliminal entry point 插件名（stevedore 按插件名查找，不能乱写）
PROVIDER_NAME_MAP = {
    "opensubtitles_com": "opensubtitlescom",
    "opensubtitlescom": "opensubtitlescom",
    "opensubtitles": "opensubtitles",
    "opensubtitles_vip": "opensubtitlesvip",
    "opensubtitlescom_vip": "opensubtitlescomvip",
    "subdl": "subdl",
    "addic7ed": "addic7ed",
    "podnapisi": "podnapisi",
    "tvsubtitles": "tvsubtitles",
    "subtitulamos": "subtitulamos",
    "subtis": "subtis",
    "bsplayer": "bsplayer",
    "gestdown": "gestdown",
    "napiprojekt": "napiprojekt",
}


# Subliminal 2.8.0 实际注册的原生插件（来自 entry point 内省）
SUBLIMINAL_PLUGINS = {
    "addic7ed", "bsplayer", "gestdown", "napiprojekt", "opensubtitles", "opensubtitlescom",
    "opensubtitlescomvip", "opensubtitlesvip", "podnapisi", "subtis", "subtitulamos", "tvsubtitles",
}


def to_plugin_name(name: str) -> str:
    """把配置里的 Provider 名转成 Subliminal 插件名。中文源（assrt/zimuku）无映射，原样返回由自建 Adapter 处理。"""
    return PROVIDER_NAME_MAP.get(name, name)


def to_language(code: str) -> Language:
    """把配置中的语言码统一转为 babelfish Language。"""
    code = code.strip().lower()
    if code in _ALPHA3:
        return Language.fromalpha2(code) if len(code) == 2 else Language(_ALPHA3[code])
    if len(code) == 2:
        return Language.fromalpha2(code)
    return Language(code)


def configure_cache(cache_path: str | Path | None = None) -> None:
    """配置 dogpile 缓存；search 结果缓存可显著降低配额消耗。"""
    if cache_path is None:
        return
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    region.configure(
        "dogpile.cache.dbm",
        arguments={"filename": str(path)},
        replace_existing_backend=True,
    )
    logger.info("subliminal cache configured: %s", path)


class SubliminalKernel:
    """封装 Subliminal 的原子能力，供编排层调用。"""

    def __init__(self, provider_names: list[str] | None = None, provider_configs: dict[str, Any] | None = None):
        self.provider_names = provider_names
        self.provider_configs = provider_configs or {}
        self._pool: ProviderPool | None = None

    @property
    def pool(self) -> ProviderPool:
        if self._pool is None:
            self._pool = ProviderPool(
                providers=self.provider_names,
                provider_configs=self.provider_configs,
            )
        return self._pool

    def reset_pool(self) -> None:
        """配置变更后重建 Provider 实例（凭证/站点 URL 生效）。"""
        if self._pool is not None:
            try:
                self._pool.terminate()
            except Exception:  # noqa: BLE001
                pass
        self._pool = None

    # ---- 扫描 ----
    def scan_video(self, path: str | Path) -> Video:
        """解析单个视频文件（增量扫描/下载复用时用，不扫描目录）。"""
        return subliminal_scan_video(str(path))

    # ---- 元数据补全 ----
    def refine(self, video: Video, refiners: list[str] | None = None) -> Video:
        try:
            return refine(video, refiners=refiners)
        except Exception as exc:  # noqa: BLE001 - 单个 refiner 失败不应中断
            logger.warning("refine failed for %s: %s", video.name, exc)
            return video

    # ---- 搜索（可插桩配额/熔断）----
    def list_subtitles(self, videos: set[Video], languages: set[Language]) -> dict[Video, list[Subtitle]]:
        return subliminal_list_subtitles(videos, languages, pool_class=ProviderPool, providers=self.provider_names,
                                         provider_configs=self.provider_configs)

    # ---- 评分 ----
    def score(self, subtitle: Subtitle, video: Video) -> int:
        return int(subliminal_compute_score(subtitle, video))

    # ---- 下载 ----
    def download(self, subtitle: Subtitle) -> bool:
        return bool(self.pool.download_subtitle(subtitle))

    # ---- 落盘 ----
    def save(self, video: Video, subtitles: list[Subtitle], *, single: bool = False) -> list[Subtitle]:
        return subliminal_save_subtitles(video, subtitles, single=single)

    def terminate(self) -> None:
        if self._pool is not None:
            self._pool.terminate()
            self._pool = None


def subliminal_scan_video(path: str) -> Video:
    from subliminal import scan_video

    return scan_video(path)


def is_same_base_language(code: str, languages: Iterable[str]) -> bool:
    """按基础语言（alpha3）判断 code 是否属于 languages 之一。

    目标语言为 zh 时 zh/zho/zh-CN/zh-TW/zh-Hans/zh-Hant 命中，yue/en 不命中。
    """
    try:
        target = Language.fromietf(str(code).strip().replace("_", "-"))
    except (ValueError, TypeError):
        return False
    for candidate in languages:
        try:
            other = Language.fromietf(str(candidate).strip().replace("_", "-"))
        except (ValueError, TypeError):
            continue
        if other.alpha3 == target.alpha3:
            return True
    return False


def match_sibling_subtitles(
    video_path: str,
    dir_files: Iterable[str],
    languages: Iterable[str],
) -> list[tuple[str, str]]:
    """找同目录的外挂字幕文件，返回 [(命中的目标语言码, 文件名)]。

    规则对齐 Subliminal 的 search_external_subtitles，但不做 listdir：
    文件名以「视频主文件名.」开头、扩展名在 SUBTITLE_EXTENSIONS 中、
    中间第一段为语言码且基础语言命中。结果按 .srt 优先、扩展名顺序、
    文件名升序排列（dir_files 通常是 set，必须排序保证稳定）。
    """
    from subliminal.subtitle import SUBTITLE_EXTENSIONS

    base = os.path.splitext(os.path.basename(str(video_path)))[0]
    prefix = (base + ".").lower()
    ext_order = {".srt": 0, ".ass": 1, ".ssa": 2, ".vtt": 3, ".sub": 4, ".txt": 5, ".mpl": 6, ".smi": 7}
    found: list[tuple[str, str, str]] = []  # (目标语言, 文件名, 语言段)
    for filename in dir_files:
        lower = filename.lower()
        if not lower.startswith(prefix):
            continue
        ext = os.path.splitext(lower)[1]
        if ext not in SUBTITLE_EXTENSIONS:
            continue
        # 语言段 = 主文件名后到下一个 "." 为止；下划线按连字符处理
        rest = filename[len(prefix):]
        lang_part = rest.split(".", 1)[0].replace("_", "-")
        if not lang_part:
            continue
        for lang in languages:
            if is_same_base_language(lang_part, [lang]):
                found.append((lang, filename, lang_part))
                break
    # .srt 优先；同扩展名语言段更精确（更短，如 zh 优于 zh-TW）优先；再按文件名。
    found.sort(key=lambda item: (
        ext_order.get(os.path.splitext(item[1].lower())[1], 99), len(item[2]), item[2], item[1]
    ))
    return [(lang, filename) for lang, filename, _ in found]


def _match_excluded(rel_path: str, name: str, patterns: Iterable[str]) -> bool:
    """排除规则：glob 风格，命中相对路径或文件名任一即跳过。

    同时用正斜杠与反斜杠两种形式比较，兼容 Windows / NAS 路径填写习惯。
    """
    for raw in patterns:
        pattern = str(raw).strip()
        if not pattern:
            continue
        candidates = (rel_path, rel_path.replace("\\", "/"), name)
        if any(fnmatch.fnmatch(c, pattern) for c in candidates):
            return True
    return False


@dataclass
class DirListing:
    """一次遍历的结果：视频文件指纹、每目录文件名、读错目录、stat 失败文件。"""

    videos: dict[str, tuple[int, int]] = field(default_factory=dict)
    files: dict[str, set[str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    stat_errors: list[str] = field(default_factory=list)


def walk_once(
    root: str | Path,
    *,
    scan_depth: int | None = None,
    exclude_patterns: list[str] | None = None,
) -> DirListing:
    """一次 os.scandir 递归，返回视频指纹 + 每目录文件名清单。

    遍历规则与 collect_video_paths 完全一致（深度、隐藏/sample 目录、排除规则、
    正反斜杠）。区别在于：单文件 stat 失败记 stat_errors 且不进 videos；
    目录 scandir 失败记 errors，都只记录不中断遍历。
    """
    from subliminal.video import VIDEO_EXTENSIONS

    root_path = Path(root)
    if not root_path.exists():
        raise ValueError("路径不存在")
    if not root_path.is_dir():
        raise ValueError("路径不是目录")

    patterns = [p for p in (exclude_patterns or []) if str(p).strip()]
    max_depth = scan_depth if (scan_depth is not None and scan_depth >= 1) else None
    listing = DirListing()

    def visit(current: Path, rel: Path) -> None:
        rel_str = "." if str(rel) == "." else str(rel)
        level = 1 if rel_str == "." else len(rel.parts) + 1
        # 深度到限时本目录不再深入子目录，但仍处理本目录的文件。
        can_descend = max_depth is None or level < max_depth

        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            logger.warning("扫描目录失败 %s: %s", current, exc)
            listing.errors.append(str(current))
            return

        kept_names: set[str] = set()
        subdirs: list[tuple[Path, Path]] = []
        for entry in entries:
            name = entry.name
            kept_names.add(name)
            if entry.is_dir(follow_symlinks=False):
                if name.startswith(".") or name.lower() == "sample":
                    continue
                dir_rel = Path(name) if rel_str == "." else rel / name
                if _match_excluded(str(dir_rel), name, patterns):
                    continue
                if can_descend:
                    subdirs.append((Path(entry.path), dir_rel))
                continue
            if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            file_rel = name if rel_str == "." else str(rel / name)
            if _match_excluded(file_rel, name, patterns):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                logger.warning("读取文件属性失败 %s: %s", entry.path, exc)
                listing.stat_errors.append(str(entry.path))
                continue
            listing.videos[str(entry.path)] = (st.st_mtime_ns, st.st_size)

        listing.files[str(current)] = kept_names
        for subdir_path, subdir_rel in subdirs:
            visit(subdir_path, subdir_rel)

    visit(root_path, Path("."))
    return listing


def collect_video_paths(
    root: str | Path,
    *,
    scan_depth: int | None = None,
    exclude_patterns: list[str] | None = None,
) -> list[str]:
    """按每库配置遍历目录，返回视频文件路径（签名与行为保持不变）。"""
    return sorted(walk_once(root, scan_depth=scan_depth, exclude_patterns=exclude_patterns).videos)


def is_path_included(
    root: str | Path,
    path: str | Path,
    *,
    scan_depth: int | None = None,
    exclude_patterns: list[str] | None = None,
) -> bool:
    """单个文件是否在媒体库纳入范围内（与 walk_once 规则一致）。

    - 深度：文件相对库根的层数（库根下直接的文件为 1）> scan_depth 即排除；
    - 目录：任一父级目录名以 "." 开头、或小写等于 "sample" → 排除；
    - 排除规则：父目录或文件名命中 exclude_patterns（_match_excluded，
      正/反斜杠两种形式都匹配）→ 排除。
    """
    root_norm = os.path.normpath(str(root))
    path_norm = os.path.normpath(str(path))
    try:
        rel = os.path.relpath(path_norm, root_norm).replace("\\", "/")
    except ValueError:
        # Windows 不同盘符无法计算相对路径 → 视为不在库根下
        return False
    if not rel or rel == "." or rel.startswith(".."):
        return False
    parts = [p for p in rel.split("/") if p and p != "."]
    if not parts:
        return False
    max_depth = scan_depth if (scan_depth is not None and scan_depth >= 1) else None
    if max_depth is not None and len(parts) > max_depth:
        return False

    patterns = [p for p in (exclude_patterns or []) if str(p).strip()]
    for i in range(len(parts) - 1):
        name = parts[i]
        rel_dir = "/".join(parts[: i + 1])
        if name.startswith(".") or name.lower() == "sample":
            return False
        if _match_excluded(rel_dir, name, patterns):
            return False
    if _match_excluded("/".join(parts), parts[-1], patterns):
        return False
    return True


def apply_cached_metadata(video: Video, cached: dict[str, Any]) -> Video:
    """把库内已解析的元数据写进 subliminal Video，避免下载时再 refine。

    Video.subtitle_languages 是只读 property，只能通过 subtitles（list）追加
    EmbeddedSubtitle 来影响；video.update() 对该属性静默无效。
    """
    for key in ("title", "year", "season"):
        if cached.get(key) is not None and hasattr(video, key):
            setattr(video, key, cached[key])
    if cached.get("episode") is not None and hasattr(video, "episodes"):
        video.episodes = [cached["episode"]]  # Episode.episode 是只读 property
    if cached.get("video_hash"):
        video.hashes = {"opensubtitles": cached["video_hash"]}
    langs = [x.strip() for x in (cached.get("embedded_langs") or "").split(",") if x.strip()]
    if langs:
        video.subtitles.extend(  # Video.subtitles 是 list，不是 set
            EmbeddedSubtitle(Language.fromietf(x), f"embedded:{video.name}:{x}") for x in langs
        )
    return video


def video_path(video: Video) -> str:
    """Subliminal 2.8 的 Video 没有 path 属性，name 即完整路径。"""
    return str(getattr(video, "path", None) or video.name)


def _first_episode(video: Video) -> int | None:
    """取首集号；对 MagicMock/异常字段健壮返回 None。"""
    try:
        episodes = getattr(video, "episodes", None)
        if not episodes:
            return None
        first = next(iter(episodes), None)
        return int(first) if first is not None else None
    except (TypeError, ValueError, StopIteration):
        return None


def video_to_dict(video: Video) -> dict[str, Any]:
    """把 Video 对象转成可入库的字典。"""
    try:
        hashes = dict(getattr(video, "hashes", {}) or {})
    except (TypeError, ValueError):
        hashes = {}
    return {
        "path": video_path(video),
        "name": video.name,
        "title": getattr(video, "title", None),
        "year": getattr(video, "year", None),
        "season": getattr(video, "season", None),
        "episode": _first_episode(video),
        "hashes": hashes,
        "frame_rate": getattr(video, "frame_rate", None),
        "size": getattr(video, "size", None),
        "subtitle_languages": [str(lang) for lang in (getattr(video, "subtitle_languages", set()) or set())],
    }
