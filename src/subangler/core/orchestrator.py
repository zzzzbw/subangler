"""DownloadOrchestrator：自建下载编排流程。

不调用 subliminal.download_best_subtitles，而是把流程拆成可插桩的步骤：
  scan -> refine -> list(每源配额/熔断检查) -> score -> 阈值判定 -> download -> save
每一步写 decision_log，失败可解释、可降级。

能力说明：
 - 统一候选结构 Candidate，原生 Subliminal Provider 与自建 Provider（ASSRT/SubDL/Zimuku）
   走同一套评分/阈值/下载分派。
 - 统一按 enabled + priority 路由 Provider；系统固定为单中文，仅处理中文字幕轮次。
 - 阈值不达标的候选带出到 candidate_records，供上层入库做人工挑选。
 - 构造签名保持向后兼容：custom_providers 默认空。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from babelfish import Language
from subliminal.subtitle import Subtitle
from subliminal.video import Video

from ..config import DEFAULTS, RateLimit, normalize_provider_name, rate_limit_for
from .provider_base import Candidate, DownloadedSubtitle, ProviderAdapter, ProviderError, QuotaExceeded
from .quota import QuotaManager
from .subliminal_adapter import (
    SUBLIMINAL_PLUGINS,
    SubliminalKernel,
    apply_cached_metadata,
    to_language,
    to_plugin_name,
    video_path,
    video_to_dict,
)

logger = logging.getLogger(__name__)

# 自带请求级限速的源：其内部已按每次 HTTP 请求扣滑动窗口（配额语义更精确），
# 编排层对这类源跳过下载级扣减，避免对同一 key 双重扣减。
# 新增自带请求级限速的源时，在这里登记归一化后的源名即可。
SELF_RATE_LIMITED = frozenset({"assrt"})


@dataclass
class DownloadOutcome:
    video_path: str
    language: str
    status: str  # downloaded | skipped_existing | no_candidate | below_threshold | throttled | failed | quota_pending
    provider: str | None = None
    score: int | None = None
    subtitle_path: str | None = None
    reason: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    # 所有候选对象（含 external_id），供入库人工挑选
    candidate_records: list[Candidate] = field(default_factory=list)


@dataclass
class OrchestratorConfig:
    # 默认值与配置中心 DEFAULTS 单源对齐，避免两边漂移。
    # 系统固定为单中文；测试可直接构造其他语言做算法验证，但生产路径始终为 ["zh"]。
    languages: list[str] = field(default_factory=lambda: ["zh"])
    min_score: int = DEFAULTS["providers.min_score"].default
    providers: list[str] = field(default_factory=list)
    # 选片策略：score=评分优先（取最高分）；order=排序优先（按 provider_order 顺序取首个达标候选）
    selection_mode: str = DEFAULTS["providers.selection_mode"].default
    provider_order: list[str] = field(default_factory=list)  # 字幕源页面拖拽顺序（providers.priority）
    skip_existing: bool = DEFAULTS["output.skip_existing"].default
    single_file: bool = False
    rate_limits: dict[str, Any] = field(default_factory=dict)
    quota_wait_enabled: bool = DEFAULTS["providers.quota_wait_enabled"].default
    quota_wait_max_seconds: int = DEFAULTS["providers.quota_wait_max_seconds"].default
    quota_wait_max_retries: int = DEFAULTS["providers.quota_wait_max_retries"].default


@dataclass
class _ScoredCandidate:
    """统一候选：原生 Subtitle 或自建 Candidate。"""

    provider: str
    score: int
    source: str  # native | custom
    subtitle: Subtitle | None = None
    candidate: Candidate | None = None
    view: dict[str, Any] = field(default_factory=dict)


class DownloadOrchestrator:
    def __init__(
        self,
        config: OrchestratorConfig,
        kernel: SubliminalKernel,
        quota: QuotaManager,
        cache_path: str | None = None,
        on_decision: Callable[[dict[str, Any]], None] | None = None,
        custom_providers: dict[str, ProviderAdapter] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        job_id: int | None = None,
        wait_fn: Callable[[dict[str, float]], bool] | None = None,
    ):
        self.config = config
        self.kernel = kernel
        self.quota = quota
        self.on_decision = on_decision
        self.on_progress = on_progress
        self.job_id = job_id
        self.wait_fn = wait_fn
        # 每视频对每源等待次数（不落库），键 (video_path, provider小写)；download_video 开头清空。
        self._waited: dict[tuple[str, str], int] = {}
        self.custom_providers: dict[str, ProviderAdapter] = custom_providers or {}
        if cache_path:
            from .subliminal_adapter import configure_cache

            configure_cache(cache_path)

    def _log(self, step: str, **kwargs: Any) -> None:
        record: dict[str, Any] = {"step": step, **kwargs}
        if self.job_id is not None:
            record.setdefault("job_id", self.job_id)
        logger.debug("decision: %s", record)
        if self.on_decision:
            self.on_decision(record)

    def scan_videos(self, root: str, paths: list[str]) -> list[dict[str, Any]]:
        """只解析给定路径（增量扫描由任务层挑出需要解析的视频）。

        返回字典列表；解析失败的条目带 "parse_error"，其余字段同 video_to_dict。
        "解析完整"的判定（duration 非空）在任务层完成，这里只负责把 duration 带回来。
        refine 阶段（MediaInfo 解析 + 哈希）较耗时，按视频粒度上报进度 5%→95%。
        """
        total = len(paths)
        if total == 0 and self.on_progress:
            self.on_progress(95, "无需解析")
        result: list[dict[str, Any]] = []
        for index, path in enumerate(paths, start=1):
            # 在 refine 之前落日志，任务详情能实时看到当前解析的文件。
            self._log("scan_file", video=path, reason=path,
                      candidates={"path": path, "index": index, "total": total})
            try:
                video = self.kernel.scan_video(path)
                self.kernel.refine(video)
                info = video_to_dict(video)
                # 忽略 und（undefined）轨：不代表"已有中文字幕"
                langs = [str(l) for l in (video.subtitle_languages or set()) if str(l) != "und"]
                info["subtitle_languages"] = langs
                info["duration"] = getattr(video, "duration", None)
                result.append(info)
            except ValueError as exc:
                logger.warning("解析视频失败 %s: %s", path, exc)
                result.append({"path": path, "parse_error": str(exc)})
            if self.on_progress:
                self.on_progress(min(5 + int(index * 90 / total), 95), f"解析元数据 {index}/{total}")
        self._log("scan", root=str(root), found=len(result),
                  reason=f"扫描完成，共解析 {len(result)} 个视频")
        return result

    def download_video(self, path: str, existing_languages: set[str] | None = None,
                       cached: dict[str, Any] | None = None) -> list[DownloadOutcome]:
        """对单个视频下载配置语言；系统固定为单中文时只有中文轮次。

        existing_languages：上层（Worker）从数据库 Subtitle 表查出的该视频已有外挂字幕语言。
        下载阶段 Subliminal 单视频扫描不会关联外挂字幕文件，video.subtitle_languages 通常为空，
        因此"已有外挂字幕"必须由此参数显式传入，skip_existing 判断才可靠。

        cached：上层传入的库内元数据（含指纹）。指纹与文件一致时跳过 refine，
        仅构造 Video 并回填元数据；文件已变或读不到属性时回退到 scan_video + refine。
        """
        # 等待计数按视频隔离：每部视频重新计数。
        self._waited = {}
        self._active_cached = cached
        try:
            try:
                st = os.stat(path)
            except OSError:
                st = None  # 扫描后被移走/网络盘抖动：回退到完整解析
            if (cached and st is not None
                    and st.st_mtime_ns == cached.get("mtime_ns")
                    and st.st_size == cached.get("file_size")):
                try:
                    target = self.kernel.scan_video(path)
                except ValueError:
                    target = Video(path)
                target = apply_cached_metadata(target, cached)
            else:
                try:
                    target = self.kernel.scan_video(path)
                except ValueError:
                    target = Video(path)
                self.kernel.refine(target)

            # 上层传入的已有外挂字幕语言优先；未传时回退到 Subliminal 扫描结果（兼容直接调用）。
            existing = set(existing_languages) if existing_languages is not None else {
                str(l) for l in (target.subtitle_languages or set()) if str(l) != "und"
            }

            outcomes: list[DownloadOutcome] = []
            for lang_code in self.config.languages:
                outcomes.append(self._download_one_language(target, lang_code, existing))
            return outcomes
        finally:
            self._active_cached = None

    # ---------- Provider 路由 ----------
    def _provider_rank(self) -> dict[str, int]:
        """字幕源页面拖拽顺序（providers.priority）的归一化排名。"""
        return {to_plugin_name(name).lower(): i for i, name in enumerate(self.config.provider_order)}

    def _providers_for(self) -> list[str]:
        """统一用 enabled + priority：只取启用的源，并按页面拖拽顺序排列。

        旧版 providers.language_order 已废弃，不再参与路由，避免禁用源被旧顺序重新带回。
        未在 priority 中登记的启用源追加到末尾，保持 enabled 原有相对顺序。
        """
        rank = self._provider_rank()
        enabled = list(dict.fromkeys(self.config.providers))
        return sorted(enabled, key=lambda name: rank.get(to_plugin_name(name).lower(), len(rank)))

    def _native_available(self, configured: list[str]) -> list[str]:
        available: list[str] = []
        for configured_name in configured:
            plugin = to_plugin_name(configured_name)
            if plugin not in SUBLIMINAL_PLUGINS:
                continue
            ok, reason = self.quota.is_available(plugin)
            if ok:
                available.append(plugin)
            else:
                self._log("provider_throttled", provider=plugin, reason=reason)
        return available

    def _custom_available(self, configured: list[str], lang_code: str) -> list[ProviderAdapter]:
        adapters: list[ProviderAdapter] = []
        for name in configured:
            provider = self.custom_providers.get(name.lower())
            if not provider:
                continue
            if provider.languages and lang_code not in provider.languages:
                self._log("provider_skipped", provider=name, reason=f"不支持语言 {lang_code}")
                continue
            ok, reason = self.quota.is_available(name)
            if not ok:
                # 自建源因配额进入 WAITING 与熔断 THROTTLED 分开记账。
                if self.quota.health(name).state == "WAITING":
                    self._log("provider_waiting", provider=name,
                              wait_seconds=int(self.quota.wait_remaining(name)))
                else:
                    self._log("provider_throttled", provider=name, reason=reason)
                continue
            adapters.append(provider)
        return adapters

    # ---------- 配额等待 ----------
    def _rate_limit(self, provider_name: str) -> RateLimit:
        return rate_limit_for(self.config.rate_limits, provider_name)

    def _enter_wait(self, provider_name: str, exc: QuotaExceeded) -> float:
        """把自建源置为等待，写决策日志，返回建议等待秒数。不调用 record_failure。"""
        # 关闭配额等待时直接记限流：不改状态、不写日志、不记上游命中。
        if not self.config.quota_wait_enabled:
            return 0.0
        name = provider_name.lower()
        limit = self._rate_limit(provider_name)
        trigger = exc.trigger
        anomalous_hint = False
        if trigger == "local":
            seconds = exc.retry_after if exc.retry_after is not None else float(limit.window_seconds)
        else:
            # upstream：有 retry_after 用它；否则按窗口 * 2^(连续命中-1)，上限 600。
            hits = self.quota.note_upstream_hit(name)
            hint = exc.retry_after
            if hint is not None and float(hint) > 7 * 86400:
                # 站点给的等待值异常（例如把毫秒当秒），忽略，避免把源锁死数周。
                anomalous_hint = True
                hint = None
            if hint is not None:
                seconds = float(hint)
            else:
                seconds = float(min(limit.window_seconds * (2 ** (hits - 1)), 600))
        self.quota.enter_wait(name, seconds)
        if trigger == "upstream":
            # 上游报限流以站点为准，清空本地窗口。
            self.quota.clear_window(name)
        reason = str(exc)
        if trigger == "upstream":
            reason += "；本地限速高于站点实际配额，建议调低"
            if anomalous_hint:
                reason += "；站点返回的等待时长异常，已忽略"
        self._log("quota_wait", provider=name, trigger=trigger,
                  wait_seconds=int(round(seconds)), reason=reason)
        return seconds

    def _finish_without_download(
        self, video: Video, path: str, lang_code: str, waiting_custom: list[str],
        *, candidates: list[dict[str, Any]], candidate_records: list[Candidate],
        score: int, reason: str, status: str,
        qualified: list[_ScoredCandidate] | None = None,
        real_error: str | None = None,
    ) -> DownloadOutcome:
        """遍历候选仍无结果时，按方案 §5 顺序判定：等待 / quota_pending / 保持现状。

        qualified 为本轮已搜索到的达标候选：等待恢复后直接复用它们重试下载，
        避免重新搜索再次消耗配额（自建源的请求级限速按每次 HTTP 请求计数）。
        real_error 为本轮捕获的真实故障文本（非配额事件）：无等待源时据此归类为 failed，
        原始错误仍保留在 download_failed / provider_search_failed 决策日志中。
        """
        def pending(trigger: str, wait_seconds: float) -> DownloadOutcome:
            self._log("quota_unprocessed", provider="", trigger=trigger,
                      wait_seconds=int(round(wait_seconds)), reason=reason)
            return DownloadOutcome(path, lang_code, "quota_pending", score=score,
                                   reason=reason, candidates=candidates,
                                   candidate_records=candidate_records)

        def no_wait_result(fallback: str) -> DownloadOutcome:
            # 真实故障优先于调用方 status：服务端 502/网络错等不能显示成限流或无候选。
            final_status = "failed" if real_error else fallback
            return DownloadOutcome(path, lang_code, final_status, score=score,
                                   reason=reason, candidates=candidates,
                                   candidate_records=candidate_records)

        if not self.config.quota_wait_enabled:
            # 关闭开关：无真实故障时仍按 Q17 语义记限流。
            return no_wait_result("throttled")

        # 只收集「本应参与本次搜索、且处于等待」的自建源。
        soonest = self.quota.waiting([n.lower() for n in waiting_custom])
        if not soonest:
            # 没有可等的源 → 有真实故障记 failed，否则按现状返回。
            return no_wait_result(status)

        provider = min(soonest, key=lambda n: soonest[n])
        remain = soonest[provider]
        key = (path, provider)
        if self._waited.get(key, 0) >= self.config.quota_wait_max_retries:
            return pending("max_retries", remain)
        if remain > self.config.quota_wait_max_seconds:
            return pending("max_seconds", remain)

        self._waited[key] = self._waited.get(key, 0) + 1
        if self.wait_fn is None or not self.wait_fn(dict(soonest)):
            return pending("max_seconds", remain)

        # 等到恢复：优先复用本轮已搜索到的达标候选，直接重试下载。
        # 重新搜索会再发一次 ASSRT 请求，重新吃满刚释放的滑动窗口，形成
        # 「搜索成功→下载限流→重新搜索→又限流」循环并快速耗尽 max_retries。
        self._log("quota_resumed", provider=provider, waited_seconds=int(round(remain)))
        if qualified:
            self._log("quota_retry_candidates", provider=provider, count=len(qualified))
            return self._download_from_candidates(
                video, lang_code, qualified,
                candidate_views=candidates, candidate_records=candidate_records,
                waiting_custom=waiting_custom,
            )
        # 没有可复用候选（如 "全部源不可用" 入口）：回退到重新扫描+搜索。
        return self._download_one_language_from_path(path, lang_code)

    def _download_one_language_from_path(self, path: str, lang_code: str) -> DownloadOutcome:
        """等待恢复后按路径重建 Video 并重新走完整下载流程（不扫描同目录）。"""
        cached = getattr(self, "_active_cached", None)
        try:
            st = os.stat(path)
        except OSError:
            st = None
        if cached and st is not None and st.st_mtime_ns == cached.get("mtime_ns") \
                and st.st_size == cached.get("file_size"):
            try:
                target = self.kernel.scan_video(path)
            except ValueError:
                target = Video(path)
            target = apply_cached_metadata(target, cached)
        else:
            try:
                target = self.kernel.scan_video(path)
            except ValueError:
                target = Video(path)
            self.kernel.refine(target)
        return self._download_one_language(target, lang_code)

    # ---------- 主流程 ----------
    def _download_one_language(self, video: Video, lang_code: str,
                               existing_languages: set[str] | None = None) -> DownloadOutcome:
        language = to_language(lang_code)
        path = video_path(video)

        # 1) 已有外挂字幕检测（受 output.skip_existing 控制）
        # 已有外挂字幕由上层从数据库 Subtitle 表查出并传入（下载阶段 Subliminal 扫描不带外挂文件）。
        # 内嵌轨不参与此判断：它在视频文件内部、无法被覆盖，不属于"外挂字幕"。
        # 开关关闭时照常搜索下载，保存环节会直接覆盖同名文件。
        existing = set(existing_languages or ())
        already_has = language.alpha2 in existing or str(language) in existing
        if self.config.skip_existing and already_has:
            self._log("skip_existing", video=video.name, lang=lang_code, existing=sorted(existing))
            return DownloadOutcome(path, lang_code, "skipped_existing", reason="已有外挂字幕，按设置跳过")

        configured = self._providers_for()
        # 本轮「本应参与搜索」的自建源名（含因等待被跳过的），供各等待判定点使用。
        waiting_custom = [
            n for n in configured
            if n.lower() in self.custom_providers
            and (not self.custom_providers[n.lower()].languages or lang_code in self.custom_providers[n.lower()].languages)
        ]
        native_available = self._native_available(configured)
        custom_available = self._custom_available(configured, lang_code)
        if not native_available and not custom_available:
            # 全部源不可用：若只是自建源在等待，仍走等待判定；否则按现状 throttled。
            return self._finish_without_download(
                video, path, lang_code, waiting_custom,
                candidates=[], candidate_records=[], score=0,
                reason="没有可用 Provider（或均熔断/未配置凭证）", status="throttled",
            )

        started = time.monotonic()
        searched: list[_ScoredCandidate] = []
        search_error: str | None = None  # 搜索阶段的真实故障（非配额事件），用于最终状态归类

        # 2) 原生 Provider 搜索
        if native_available:
            self.kernel.provider_names = native_available
            self.kernel.reset_pool()
            native_started = time.monotonic()
            try:
                found = self.kernel.list_subtitles({video}, {language})
                # 原生源由 Subliminal 批量搜索，按字幕实例归属到具体插件，
                # 补记逐源 provider_searched（与自建源日志口径一致，便于排查"哪个源搜到了"）。
                found_by_provider: dict[str, int] = {}
                for sub in found.get(video, []):
                    score = int(self.kernel.score(sub, video))
                    provider = getattr(sub, "provider_name", None) or type(sub).__module__.split(".")[-1]
                    # 用小写归一化 key 累加，确保 "OpenSubtitles"/"opensubtitles" 计为同一源。
                    pkey = provider.lower()
                    found_by_provider[pkey] = found_by_provider.get(pkey, 0) + 1
                    view = {
                        "provider": provider, "score": score, "language": str(sub.language),
                        "hearing_impaired": getattr(sub, "hearing_impaired", None), "source": "native",
                    }
                    searched.append(_ScoredCandidate(provider, score, "native", sub, None, view))
                native_latency = int((time.monotonic() - native_started) * 1000)
                for plugin in native_available:
                    count = found_by_provider.get(plugin.lower(), 0)
                    self._log("provider_searched", provider=plugin, lang=lang_code,
                              found=count, latency_ms=native_latency)
            except Exception as exc:  # noqa: BLE001
                for provider in native_available:
                    self.quota.record_failure(provider, str(exc))
                search_error = str(exc)
                self._log("search_failed", source="native", video=video.name, lang=lang_code, error=str(exc))

        # 3) 自建 Provider 搜索（每种语言独立，单个源失败不影响其他源）
        video_info = video_to_dict(video)
        for provider in custom_available:
            p_started = time.monotonic()
            try:
                found = provider.search(video_info, lang_code)
                for cand in found[:30]:
                    view = {
                        "provider": provider.name, "score": cand.score, "language": cand.language,
                        "release_name": cand.release_name, "subtype": cand.subtype,
                        "hearing_impaired": cand.hearing_impaired,
                        "score_breakdown": cand.score_breakdown, "source": "custom",
                    }
                    searched.append(_ScoredCandidate(provider.name, cand.score, "custom", None, cand, view))
                self.quota.record_success(provider.name)
                if found:
                    self.quota.record_usage(provider.name, "search")
                self._log("provider_searched", provider=provider.name, lang=lang_code,
                          found=len(found), latency_ms=int((time.monotonic() - p_started) * 1000))
            except QuotaExceeded as exc:
                # 配额事件只进入等待，不计熔断失败数，也不写 provider_search_failed。
                self._enter_wait(provider.name, exc)
            except ProviderError as exc:
                tripped = self.quota.record_failure(provider.name, str(exc))
                search_error = str(exc)  # 原始错误已写日志，这里只用于最终状态归类
                self._log("provider_search_failed", provider=provider.name, lang=lang_code,
                          reason=str(exc), tripped=tripped)
            except Exception as exc:  # noqa: BLE001
                self.quota.record_failure(provider.name, str(exc))
                search_error = str(exc)
                self._log("provider_search_failed", provider=provider.name, lang=lang_code, reason=str(exc))

        candidate_views = [item.view for item in searched]
        candidate_records = [item.candidate for item in searched if item.candidate is not None]
        searched.sort(key=lambda x: x.score, reverse=True)
        self._log("scored", video=video.name, lang=lang_code, candidates=candidate_views,
                  latency_ms=int((time.monotonic() - started) * 1000))

        # 4) 阈值判定 —— 不达标带出候选供人工挑选
        if not searched or searched[0].score < self.config.min_score:
            best = searched[0].score if searched else 0
            status = "below_threshold" if searched else "no_candidate"
            reason = f"最高分 {best} < 阈值 {self.config.min_score}"
            self._log("below_threshold", video=video.name, lang=lang_code, best=best,
                      threshold=self.config.min_score)
            # 搜索阶段因等待被跳过 / 搜索中被拒 → 无达标候选时同样进入等待判定。
            # 无任何候选且有真实搜索故障时，最终标 failed（原始错误保留在决策日志）。
            return self._finish_without_download(
                video, path, lang_code, waiting_custom,
                candidates=candidate_views, candidate_records=candidate_records,
                score=best, reason=reason, status=status,
                real_error=search_error if not searched else None,
            )

        # 选片顺序：只含达标候选（宁缺毋滥），顺序只决定尝试次序。
        # - score：按分数降序（searched 已按分数降序）。
        # - order：按字幕源页面顺序 (rank, -score) 升序。
        qualified = [x for x in searched if x.score >= self.config.min_score]
        if self.config.selection_mode == "order":
            rank = self._provider_rank()
            qualified.sort(key=lambda x: (rank.get(to_plugin_name(x.provider).lower(), len(rank)), -x.score))
        else:
            qualified.sort(key=lambda x: -x.score)

        # 记录真实采用的候选（第一个尝试的达标候选），前端据此显示来源。
        if qualified:
            first = qualified[0]
            self._log("selection", mode=self.config.selection_mode, provider=first.provider, score=first.score)

        return self._download_from_candidates(
            video, lang_code, qualified,
            candidate_views=candidate_views, candidate_records=candidate_records,
            waiting_custom=waiting_custom,
        )

    def _download_from_candidates(
        self, video: Video, lang_code: str, qualified: list[_ScoredCandidate], *,
        candidate_views: list[dict[str, Any]], candidate_records: list[Candidate],
        waiting_custom: list[str],
    ) -> DownloadOutcome:
        """按偏好顺序遍历达标候选并下载；等待恢复后复用本方法，不再重新搜索。

        qualified 已排序且全部达标（宁缺毋滥），复用路径不会再写 selection 日志。
        """
        path = video_path(video)
        # 5) + 6) 按偏好顺序遍历达标候选，逐个做可用性/限速判定并下载。
        # 任一候选失败或源进入等待，降级到下一个可用源的达标候选。
        prev_provider: str | None = None  # 上一个进入过下载的源，用于写 quota_fallback
        last_error: str | None = None  # 最后一个真实故障（非配额事件），用于最终状态归类
        for item in qualified:
            name = item.provider
            norm = normalize_provider_name(name)
            is_custom = item.source == "custom"

            # 换源日志：上一候选已进入下载，现在改用另一个源的达标候选。
            if prev_provider is not None and prev_provider != name:
                self._log("quota_fallback", from_provider=prev_provider, to_provider=name, score=item.score)

            # 下载前可用性判定。
            ok, reason = self.quota.is_available(name)
            if not ok:
                if is_custom and self.quota.health(name).state == "WAITING":
                    self._log("provider_waiting", provider=name,
                              wait_seconds=int(self.quota.wait_remaining(name)))
                else:
                    self._log("provider_throttled", provider=name, reason=reason)
                prev_provider = name
                continue

            # 下载前限速：原生源与未自带请求级限速的自建源走下载级滑动窗口扣减。
            limit = self._rate_limit(name)
            if limit.count > 0 and norm not in SELF_RATE_LIMITED:
                allowed, wait = self.quota.try_acquire(name, limit)
                if not allowed:
                    if is_custom:
                        self._log("rate_limited", provider=name, video=video.name)
                        self._enter_wait(name, QuotaExceeded(
                            f"{name} 触发限速", retry_after=wait, trigger="local"))
                    else:
                        self._log("rate_limited", provider=name, video=video.name)
                    prev_provider = name
                    continue

            # 进入下载即标记，保证下载抛异常降级时下一个候选能写换源日志。
            prev_provider = name
            try:
                if item.source == "native":
                    saved_path = self._download_native(video, item)
                else:
                    saved_path = self._download_custom(video, item, lang_code)
            except QuotaExceeded as exc:
                if is_custom:
                    # 自建下载配额超限：进入等待后降级到下一个候选；原生分支不动。
                    self._enter_wait(name, exc)
                    continue
                tripped = self.quota.record_failure(name, str(exc))
                self._log("download_failed", provider=name, video=video.name,
                          error=str(exc), tripped=tripped)
                return DownloadOutcome(path, lang_code, "failed", provider=name, score=item.score,
                                       reason=f"下载失败: {exc}", candidates=candidate_views,
                                       candidate_records=candidate_records)
            except ProviderError as exc:
                tripped = self.quota.record_failure(name, str(exc))
                self._log("download_failed", provider=name, video=video.name, error=str(exc), tripped=tripped)
                if is_custom:
                    last_error = str(exc)  # 原始错误已写日志，这里只用于最终状态归类
                    continue  # 自建真实故障换下一个达标候选
                return DownloadOutcome(path, lang_code, "failed", provider=name, score=item.score,
                                       reason=f"下载失败: {exc}", candidates=candidate_views,
                                       candidate_records=candidate_records)
            except Exception as exc:  # noqa: BLE001
                self.quota.record_failure(name, str(exc))
                self._log("download_failed", provider=name, video=video.name, error=str(exc))
                if is_custom:
                    last_error = str(exc)
                    continue
                return DownloadOutcome(path, lang_code, "failed", provider=name, score=item.score,
                                       reason=f"下载失败: {exc}", candidates=candidate_views,
                                       candidate_records=candidate_records)

            self.quota.record_success(name)
            self.quota.record_usage(name, "download")
            best_score = item.score
            self._log("downloaded", video=video.name, lang=lang_code, provider=name,
                      score=best_score, path=saved_path)
            return DownloadOutcome(path, lang_code, "downloaded", provider=name, score=best_score,
                                   subtitle_path=saved_path, candidates=candidate_views,
                                   candidate_records=candidate_records)

        # 遍历结束仍无成功：进入等待判定（含下载阶段刚进入等待的源）。
        return self._finish_without_download(
            video, path, lang_code, waiting_custom,
            candidates=candidate_views, candidate_records=candidate_records,
            score=qualified[0].score if qualified else 0,
            reason="没有可用源的达标候选", status="throttled",
            qualified=qualified, real_error=last_error,
        )

    def _download_native(self, video: Video, item: _ScoredCandidate) -> str:
        sub = item.subtitle
        assert sub is not None
        ok = self.kernel.download(sub)
        if not ok:
            raise ProviderError("原生 Provider 下载返回 False")
        # save_subtitles 不回写 subtitle_path，用 get_path 自行推算
        try:
            self.kernel.save(video, [sub], single=self.config.single_file)
            return str(sub.get_path(video, single=self.config.single_file))
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"落盘失败: {exc}") from exc

    def _download_custom(self, video: Video, item: _ScoredCandidate, lang_code: str) -> str:
        cand = item.candidate
        assert cand is not None
        provider = self.custom_providers.get(item.provider)
        if not provider:
            raise ProviderError(f"自建 Provider 未注册: {item.provider}")
        downloaded: DownloadedSubtitle = provider.download(cand)
        if not downloaded.content:
            raise ProviderError("下载内容为空")
        # 复用与 Subliminal 一致的命名规则：<video stem>.<lang>.<ext>
        stem = Path(video_path(video)).stem
        target = Path(video_path(video)).parent / f"{stem}.{lang_code}{downloaded.ext}"
        target.write_bytes(downloaded.content)
        return str(target)

    # ---------- 人工挑选：安装指定候选 ----------
    def install_candidate(self, video_path: str, language: str, candidate: Candidate) -> str:
        """人工挑选后安装候选；跳过评分逻辑，直接下载。等待中的源不等待，直接冲突。"""
        provider = self.custom_providers.get(candidate.provider)
        if provider:
            ok, reason = self.quota.is_available(provider.name)
            if not ok and self.quota.health(provider.name).state == "WAITING":
                raise QuotaExceeded(
                    f"{provider.name} 配额等待中",
                    retry_after=self.quota.wait_remaining(provider.name), trigger="local",
                )
            try:
                downloaded = provider.download(candidate)
            except QuotaExceeded as exc:
                self._enter_wait(provider.name, exc)
                raise
            target = Path(video_path).parent / f"{Path(video_path).stem}.{language}{downloaded.ext}"
            target.write_bytes(downloaded.content)
            self.quota.record_success(provider.name)
            self.quota.record_usage(provider.name, "download")
            self._log("candidate_installed", video=video_path, lang=language,
                      provider=candidate.provider, path=str(target))
            return str(target)
        # 原生候选：按 external_id 无法重建 Subtitle，提示走原生下载
        raise ProviderError(f"候选来源 {candidate.provider} 不支持手动安装，请使用自动下载")
