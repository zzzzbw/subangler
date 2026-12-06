"""编排层测试：语言码转换、评分阈值、跳过已有、熔断、降级。用 mock kernel 避免网络。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from babelfish import Language
from subliminal.subtitle import Subtitle

from subangler.config import normalize_provider_name
from subangler.core.orchestrator import SELF_RATE_LIMITED, DownloadOrchestrator, OrchestratorConfig
from subangler.core.quota import QuotaManager
from subangler.core.subliminal_adapter import to_language


def make_video(path: str, langs: set | None = None):
    video = MagicMock()
    video.name = Path(path).name
    video.__str__ = lambda self: video.name
    setattr(video, "path", path)
    video.subtitle_languages = langs or set()
    return video


def make_sub(lang_code: str = "eng", provider: str = "fake", hearing=None):
    # babelfish: 'eng' 是 alpha3 用 Language('eng')；'en' 是 alpha2 用 fromalpha2
    lang = Language(lang_code) if len(lang_code) == 3 else Language.fromalpha2(lang_code)
    sub = Subtitle(lang, hearing_impaired=hearing)
    sub.provider_name = provider
    return sub


import pytest


@pytest.fixture
def quota(tmp_path):
    return QuotaManager(db_path=str(tmp_path / "q.db"), failure_threshold=3)


def test_providers_for_uses_enabled_and_priority(quota):
    """统一路由：只取 enabled 的源，并按 priority 排序；未登记源追加末尾。"""
    cfg = OrchestratorConfig(
        providers=["opensubtitlescom", "subdl", "assrt"],
        provider_order=["assrt", "opensubtitlescom"],
    )
    orch = DownloadOrchestrator(cfg, MagicMock(), quota)
    assert orch._providers_for() == ["assrt", "opensubtitlescom", "subdl"]


def test_providers_for_ignores_old_language_order(quota):
    """旧 language_order 中的禁用源不会被重新带回（任务 25 场景）。"""
    cfg = OrchestratorConfig(
        providers=["assrt"],
        provider_order=["assrt", "zimuku", "opensubtitles"],
    )
    orch = DownloadOrchestrator(cfg, MagicMock(), quota)
    assert orch._providers_for() == ["assrt"]


def test_install_candidate_records_download_once(quota, tmp_path):
    """人工安装走编排层记账，且每个自建源只记一次 download。"""
    from subangler.core.provider_base import Candidate, DownloadedSubtitle

    class FakeProvider:
        name = "subdl"

        def download(self, candidate):
            return DownloadedSubtitle(content=b"subtitle", ext=".srt")

    video = tmp_path / "show.mkv"
    video.touch()
    orch = DownloadOrchestrator(
        OrchestratorConfig(), MagicMock(), quota,
        custom_providers={"subdl": FakeProvider()},
    )
    spy = MagicMock(wraps=quota.record_usage)
    quota.record_usage = spy

    path = orch.install_candidate(
        str(video), "zh",
        Candidate(provider="subdl", external_id="x", language="zh", release_name="show"),
    )
    assert Path(path).exists()
    assert spy.call_count == 1
    assert spy.call_args[0] == ("subdl", "download")


def test_to_language():
    assert to_language("zh").alpha2 == "zh"
    assert to_language("en").alpha2 == "en"
    assert to_language("zho").alpha3 == "zho"


def test_scan_videos_reports_progress(quota):
    """scan_videos 应对每个视频上报进度（5%→95%），不再全程 0%。"""
    videos = [make_video(f"/media/show{i}.mkv") for i in range(4)]
    kernel = MagicMock()
    kernel.scan_video.side_effect = videos
    kernel.refine.side_effect = lambda v: v
    progress_calls: list[tuple[int, str]] = []
    cfg = OrchestratorConfig()
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                on_progress=lambda pct, step: progress_calls.append((pct, step)))
    result = orch.scan_videos("/media", [f"/media/show{i}.mkv" for i in range(4)])

    assert len(result) == 4
    assert len(progress_calls) == 4
    # 进度单调不减，且不超过 95（入库后由上层置 100）
    pcts = [p for p, _ in progress_calls]
    assert pcts == sorted(pcts)
    assert max(pcts) <= 95
    assert all("解析元数据" in step for _, step in progress_calls)
    assert kernel.refine.call_count == 4


def test_scan_videos_logs_each_file(quota):
    """扫描时每个媒体文件写一条决策日志，供任务详情实时展示。"""
    videos = [make_video(f"/media/show{i}.mkv") for i in range(3)]
    kernel = MagicMock()
    kernel.scan_video.side_effect = videos
    kernel.refine.side_effect = lambda v: v
    records = []
    orch = DownloadOrchestrator(
        OrchestratorConfig(), kernel, quota, on_decision=records.append, job_id=42,
    )

    orch.scan_videos("/media", [f"/media/show{i}.mkv" for i in range(3)])

    scan_files = [r for r in records if r["step"] == "scan_file"]
    assert [r["candidates"]["index"] for r in scan_files] == [1, 2, 3]
    assert scan_files[-1]["candidates"]["path"] == "/media/show2.mkv"
    assert all(r["job_id"] == 42 for r in records)
    assert records[-1]["step"] == "scan"


def test_scan_videos_parse_error_and_empty(quota):
    """scan_video 抛 ValueError 时返回 parse_error 条目；空列表只上报一次 95%。"""
    good = make_video("/media/ok.mkv")
    kernel = MagicMock()
    kernel.scan_video.side_effect = [ValueError("bad name"), good]
    kernel.refine.side_effect = lambda v: v
    orch = DownloadOrchestrator(OrchestratorConfig(), kernel, quota)
    result = orch.scan_videos("/media", ["/media/bad.mkv", "/media/ok.mkv"])
    assert result[0]["path"] == "/media/bad.mkv" and "parse_error" in result[0]
    assert "parse_error" not in result[1]

    progress = []
    kernel2 = MagicMock()
    orch2 = DownloadOrchestrator(OrchestratorConfig(), kernel2, quota,
                                 on_progress=lambda pct, step: progress.append((pct, step)))
    assert orch2.scan_videos("/media", []) == []
    assert progress == [(95, "无需解析")]


def test_skip_existing_language(quota, tmp_path):
    """开关打开 + 上层查到已有外挂字幕 → 跳过，不发起搜索。"""
    video = make_video("/media/show.mkv")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: []}

    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles"], min_score=0, skip_existing=True,
    )
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv", existing_languages={"en"})
    assert results[0].status == "skipped_existing"
    kernel.list_subtitles.assert_not_called()


def test_skip_existing_ignores_embedded_only(quota):
    """内嵌轨不参与判断：即使开关打开，只要没有外挂字幕记录就不跳过。"""
    video = make_video("/media/show.mkv", {"en"})  # Subliminal 扫描带的语言（内嵌/外挂混合）不应作为依据
    sub = make_sub(provider="opensubtitles")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [sub]}
    kernel.score.return_value = 90
    kernel.download.return_value = True
    kernel.save.return_value = [MagicMock(subtitle_path="/media/show.en.srt")]

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60, skip_existing=True)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    # 上层明确传入空集合（数据库无外挂字幕记录），即使 video.subtitle_languages 有值也不跳过
    results = orch.download_video("/media/show.mkv", existing_languages=set())
    assert results[0].status == "downloaded"
    kernel.list_subtitles.assert_called_once()


def test_skip_existing_disabled_still_downloads(quota):
    """关闭 skip_existing 后，即使有外挂字幕也应照常搜索下载（允许覆盖）。"""
    video = make_video("/media/show.mkv")
    sub = make_sub(provider="opensubtitles")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [sub]}
    kernel.score.return_value = 90
    kernel.download.return_value = True
    kernel.save.return_value = [MagicMock(subtitle_path="/media/show.en.srt")]

    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles"], min_score=60, skip_existing=False,
    )
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv", existing_languages={"en"})

    assert results[0].status == "downloaded"
    kernel.list_subtitles.assert_called_once()
    kernel.download.assert_called_once_with(sub)


def test_no_candidate_below_threshold(quota):
    video = make_video("/media/show.mkv")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [make_sub()]}
    kernel.score.return_value = 30

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].status == "below_threshold"
    assert results[0].score == 30
    kernel.download.assert_not_called()


def test_download_and_save(quota):
    video = make_video("/media/show.mkv")
    sub = make_sub(provider="opensubtitles")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [sub]}
    kernel.score.return_value = 90
    kernel.download.return_value = True
    saved = MagicMock()
    saved.subtitle_path = "/media/show.en.srt"
    kernel.save.return_value = [saved]

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].status == "downloaded"
    assert results[0].score == 90
    assert results[0].subtitle_path.endswith(".srt")
    kernel.save.assert_called_once()


def test_native_provider_logs_searched_per_provider(quota):
    """原生源批量搜索后按插件补记 provider_searched，带找到的候选数（含 0 命中源）。"""
    video = make_video("/media/show.mkv")
    sub1 = make_sub(provider="OpenSubtitles")   # 大小写差异应能归并到 opensubtitles
    sub2 = make_sub(provider="opensubtitles")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [sub1, sub2]}
    kernel.score.return_value = 90
    kernel.download.return_value = True
    kernel.save.return_value = [MagicMock(subtitle_path="/media/show.en.srt")]

    logs: list[dict] = []
    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles", "podnapisi"], min_score=60,
    )
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append)
    orch.download_video("/media/show.mkv")

    searched = [r for r in logs if r.get("step") == "provider_searched"]
    by_provider = {r["provider"]: r.get("found") for r in searched}
    assert by_provider == {"opensubtitles": 2, "podnapisi": 0}
    assert all(isinstance(r.get("latency_ms"), int) for r in searched)


def test_best_score_wins(quota):
    video = make_video("/media/show.mkv")
    low = make_sub(provider="low")
    high = make_sub(provider="high")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [low, high]}
    kernel.score.side_effect = lambda s, v: 40 if s is low else 85
    kernel.download.return_value = True
    kernel.save.return_value = [MagicMock(subtitle_path="/media/show.en.srt")]

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].provider == "high"
    assert results[0].score == 85


def _scored_kernel(video, scores: dict, subs: dict):
    """构造按字幕对象打分的 mock kernel。"""
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: list(subs.values())}
    kernel.score.side_effect = lambda s, v: next(
        score for sub, score in scores.items() if sub is s
    )
    kernel.download.return_value = True
    kernel.save.return_value = [MagicMock(subtitle_path="/media/show.en.srt")]
    return kernel


def test_selection_mode_order_picks_first_in_order(quota):
    """排序优先：按 provider_order 顺序选第一个达标候选，即使评分更低。"""
    video = make_video("/media/show.mkv")
    first = make_sub(provider="assrt")
    second = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {first: 70, second: 95}, {"first": first, "second": second})

    logs: list[dict] = []
    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles", "assrt"], min_score=60,
        selection_mode="order", provider_order=["assrt", "opensubtitles"],
    )
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append)
    results = orch.download_video("/media/show.mkv")
    assert results[0].provider == "assrt"
    assert results[0].score == 70
    selection = [r for r in logs if r.get("step") == "selection"]
    assert len(selection) == 1
    assert selection[0]["provider"] == "assrt"
    assert selection[0]["mode"] == "order"


def test_selection_mode_order_skips_below_threshold(quota):
    """排序优先：顺序靠前但低于最低评分的源被跳过，选下一个达标候选。"""
    video = make_video("/media/show.mkv")
    low = make_sub(provider="assrt")
    ok = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {low: 40, ok: 75}, {"low": low, "ok": ok})

    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles", "assrt"], min_score=60,
        selection_mode="order", provider_order=["assrt", "opensubtitles"],
    )
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].provider == "opensubtitles"
    assert results[0].score == 75


def test_selection_mode_score_ignores_order(quota):
    """评分优先：即使排序顺序不同，仍取评分最高的候选。"""
    video = make_video("/media/show.mkv")
    first = make_sub(provider="assrt")
    high = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {first: 70, high: 95}, {"first": first, "high": high})

    logs: list[dict] = []
    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles", "assrt"], min_score=60,
        selection_mode="score", provider_order=["assrt", "opensubtitles"],
    )
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append)
    results = orch.download_video("/media/show.mkv")
    assert results[0].provider == "opensubtitles"
    assert results[0].score == 95
    # 评分优先也落 selection 行，前端据此标记真实采用，不再按最高分猜测。
    selection = [r for r in logs if r.get("step") == "selection"]
    assert len(selection) == 1
    assert selection[0]["provider"] == "opensubtitles"
    assert selection[0]["mode"] == "score"


def test_all_providers_throttled(quota):
    video = make_video("/media/show.mkv")
    quota.record_failure("opensubtitles", "timeout")
    quota.record_failure("opensubtitles", "timeout")
    quota.record_failure("opensubtitles", "timeout")  # 触发熔断

    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].status == "throttled"
    kernel.list_subtitles.assert_not_called()


def test_download_failure_does_not_crash(quota):
    video = make_video("/media/show.mkv")
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    kernel.list_subtitles.return_value = {video: [make_sub()]}
    kernel.score.return_value = 95
    kernel.download.side_effect = RuntimeError("network down")

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].status == "failed"
    assert "network down" in results[0].reason
    assert quota.health("opensubtitles").state == "OK"  # 首次失败未熔断


def test_non_self_limited_provider_rate_limit_enforced(quota):
    """非自带限速的源：编排层按归一化配额真实扣令牌，超额则 throttled。"""
    video = make_video("/media/show.mkv")
    sub = make_sub(provider="OpenSubtitles.com")  # 显示名带大小写与点号
    kernel = _scored_kernel(video, {sub: 90}, {"sub": sub})

    logs: list[dict] = []
    # UI 存的是规范名 opensubtitlescom；显示名 OpenSubtitles.com 应归一化命中。
    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitlescom"], min_score=60,
        rate_limits={"opensubtitlescom": 1},
    )
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append)

    first = orch.download_video("/media/show.mkv")[0]
    assert first.status == "downloaded"  # 第一集拿到令牌
    second = orch.download_video("/media/show.mkv")[0]
    assert second.status == "throttled"  # 第二集令牌耗尽
    assert any(r.get("step") == "rate_limited" for r in logs)


def test_self_limited_provider_skips_download_level_token(quota, tmp_path):
    """真正走编排层：自带请求级限速的 ASSRT 不扣下载级令牌，SubDL 扣一次。

    ASSRT 的请求级限速在其 _request 内执行，编排层不应重复扣减；
    SubDL 无自带限速，下载级令牌桶必须真实生效。
    """
    from subangler.core.provider_base import Candidate, DownloadedSubtitle

    class FakeProvider:
        def __init__(self, name):
            self.name = name
            self.languages = frozenset({"zh"})

        def search(self, video, language):
            return [Candidate(provider=self.name, external_id="x", language=language,
                              release_name="show", score=95)]

        def download(self, candidate):
            return DownloadedSubtitle(content=b"subtitle", ext=".srt")

    path = tmp_path / "show.mkv"
    path.touch()
    video = make_video(str(path))
    assert normalize_provider_name("assrt") in SELF_RATE_LIMITED
    assert normalize_provider_name("ASSRT") in SELF_RATE_LIMITED

    for name, expected_calls in (("assrt", 0), ("subdl", 1)):
        kernel = MagicMock()
        kernel.scan_video.return_value = video
        kernel.refine.return_value = video
        cfg = OrchestratorConfig(
            languages=["zh"], providers=[name], min_score=60, rate_limits={name: 5},
        )
        orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={name: FakeProvider(name)})
        # 滑动窗口下，非自带限速的源在下载级调用 try_acquire；ASSRT 自带请求级限速跳过。
        quota.try_acquire = MagicMock(return_value=(True, 0.0))
        results = orch.download_video(str(path))
        assert results[0].status == "downloaded", results[0].reason
        assert quota.try_acquire.call_count == expected_calls, name


# ---------------- 配额等待与降级链 ----------------

def _custom(name: str, score: int = 90, search_error: Exception | None = None,
            download_error: Exception | None = None):
    """构造最小自建适配器：搜索/下载异常只触发一次，便于模拟恢复。"""
    from subangler.core.provider_base import Candidate, DownloadedSubtitle

    provider = MagicMock()
    provider.name = name
    provider.languages = frozenset({"zh"})
    state = {"search": search_error, "download": download_error}

    def search(video, lang):
        if state["search"] is not None:
            err, state["search"] = state["search"], None
            raise err
        return [Candidate(provider=name, external_id=f"{name}-1", language=lang,
                          release_name="show", score=score)]

    def download(cand):
        if state["download"] is not None:
            err, state["download"] = state["download"], None
            raise err
        return DownloadedSubtitle(content=b"subtitle", ext=".srt")

    provider.search.side_effect = search
    provider.download.side_effect = download
    provider._set_search_error = lambda err: state.__setitem__("search", err)
    return provider


def _custom_kernel(path: str):
    video = make_video(path)
    kernel = MagicMock()
    kernel.scan_video.return_value = video
    kernel.refine.return_value = video
    return kernel


def test_order_mode_skips_waiting_source_then_uses_it_after_recovery(quota, tmp_path):
    """排序优先：首位等待 → 用第二位；恢复后下一部视频用回首位。"""
    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    assrt, subdl = _custom("assrt"), _custom("subdl", score=80)
    logs: list[dict] = []
    cfg = OrchestratorConfig(
        languages=["zh"], providers=["subdl", "assrt"], min_score=60,
        selection_mode="order", provider_order=["assrt", "subdl"],
    )
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"assrt": assrt, "subdl": subdl},
                                on_decision=logs.append)
    quota.enter_wait("assrt", 60)
    first = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert first.status == "downloaded" and first.provider == "subdl"
    assert any(r.get("step") == "provider_waiting" and r.get("provider") == "assrt" for r in logs)
    quota.reset_health("assrt")
    second = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert second.status == "downloaded" and second.provider == "assrt"


def test_score_mode_does_not_search_waiting_source(quota, tmp_path):
    """评分优先：等待中的源不参与搜索，恢复后重新参与评分。"""
    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    assrt, subdl = _custom("assrt", score=95), _custom("subdl", score=70)
    cfg = OrchestratorConfig(
        languages=["zh"], providers=["subdl", "assrt"], min_score=60,
    )
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"assrt": assrt, "subdl": subdl})
    quota.enter_wait("assrt", 60)
    first = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert first.provider == "subdl" and first.score == 70
    quota.reset_health("assrt")
    second = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert second.provider == "assrt" and second.score == 95


def test_custom_quota_fallback_to_next_qualified(quota, tmp_path):
    """自建下载抛配额异常 → 换用下一达标候选，不计熔断失败。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    first = _custom("first", score=90, download_error=QuotaExceeded("quota", retry_after=30, trigger="upstream"))
    second = _custom("second", score=80)
    logs: list[dict] = []
    failure = MagicMock(wraps=quota.record_failure)
    quota.record_failure = failure
    cfg = OrchestratorConfig(languages=["zh"], providers=["first", "second"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"first": first, "second": second},
                                on_decision=logs.append)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "downloaded" and result.provider == "second"
    assert any(r.get("step") == "quota_wait" for r in logs)
    assert any(r.get("step") == "quota_fallback" for r in logs)
    failure.assert_not_called()


def test_custom_fallback_never_uses_below_threshold(quota, tmp_path):
    """降级只在达标候选里进行；不达标的源不会被拿来兜底。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    first = _custom("first", score=90, download_error=QuotaExceeded("quota", retry_after=30, trigger="upstream"))
    low = _custom("low", score=40)
    cfg = OrchestratorConfig(languages=["zh"], providers=["first", "low"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"first": first, "low": low})
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "quota_pending"
    assert any(c["provider"] == "low" for c in result.candidates)
    low.download.assert_not_called()


def test_native_throttled_does_not_wait(quota, tmp_path):
    """原生源下载前限速被拒：状态保持 OK、无 wait_until、不触发等待。"""
    video = make_video("/media/show.mkv")
    sub = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {sub: 90}, {"sub": sub})
    wait_fn = MagicMock(return_value=True)
    logs: list[dict] = []
    cfg = OrchestratorConfig(
        languages=["en"], providers=["opensubtitles"], min_score=60,
        rate_limits={"opensubtitles": 1},
    )
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append, wait_fn=wait_fn)
    assert orch.download_video("/media/show.mkv")[0].status == "downloaded"
    second = orch.download_video("/media/show.mkv")[0]
    assert second.status == "throttled"
    assert any(r.get("step") == "rate_limited" for r in logs)
    wait_fn.assert_not_called()
    h = quota.health("opensubtitles")
    assert h.state == "OK" and h.wait_until is None


def test_native_download_failure_still_records_failure(quota, tmp_path):
    """原生源真实下载失败仍走原熔断记账，不被配额等待机制改变。"""
    video = make_video("/media/show.mkv")
    sub = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {sub: 90}, {"sub": sub})
    kernel.download.side_effect = RuntimeError("network down")
    failure = MagicMock(wraps=quota.record_failure)
    quota.record_failure = failure
    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, wait_fn=MagicMock(return_value=True))
    result = orch.download_video("/media/show.mkv")[0]
    assert result.status == "failed"
    failure.assert_called_once()


def test_search_stage_quota_waits_then_downloads(quota, tmp_path):
    """搜索阶段被拒且无达标候选 → 等待后重新搜索并下载成功。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl", search_error=QuotaExceeded("quota", retry_after=30, trigger="local"))
    logs: list[dict] = []
    wait_fn = MagicMock(side_effect=lambda soonest: (quota.reset_health("subdl"), True)[1])
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                on_decision=logs.append, wait_fn=wait_fn)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "downloaded"
    wait_fn.assert_called_once()
    assert set(wait_fn.call_args.args[0]) == {"subdl"}
    steps = [r.get("step") for r in logs]
    assert "quota_wait" in steps and "quota_resumed" in steps
    assert quota.health("subdl").fail_count == 0


def test_wait_fn_false_returns_quota_pending(quota, tmp_path):
    """wait_fn 判定不再等待（False）→ quota_pending，候选保留。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl", score=90, download_error=QuotaExceeded("quota", retry_after=30, trigger="local"))
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=MagicMock(return_value=False))
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "quota_pending"
    assert any(c["provider"] == "subdl" for c in result.candidates)


def test_max_wait_seconds_returns_quota_pending(quota, tmp_path):
    """单次恢复时间超过上限 → 不调用 wait_fn，quota_pending 且保留候选。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl", score=90,
                     download_error=QuotaExceeded("quota", retry_after=3600, trigger="upstream"))
    wait_fn = MagicMock(return_value=True)
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60,
                             quota_wait_max_seconds=600)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=wait_fn)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "quota_pending"
    assert any(c["provider"] == "subdl" for c in result.candidates)
    wait_fn.assert_not_called()


def test_max_retries_third_wait_returns_quota_pending(quota, tmp_path):
    """同视频同源等待 2 次上限：第 3 次不再调用 wait_fn，直接 quota_pending。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl")
    source.search.side_effect = lambda v, lang: (_ for _ in ()).throw(
        QuotaExceeded("quota", retry_after=30, trigger="local"))
    wait_fn = MagicMock(return_value=True)  # 不真正恢复，触发递归上的次数上限
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60,
                             quota_wait_max_retries=2)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=wait_fn)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "quota_pending"
    assert wait_fn.call_count == 2


def test_wait_count_is_isolated_per_video(quota, tmp_path):
    """等待计数按视频隔离：上一部视频等过一次不影响下一部。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl", search_error=QuotaExceeded("quota", retry_after=30, trigger="local"))
    wait_fn = MagicMock(side_effect=lambda soonest: (quota.reset_health("subdl"), True)[1])
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=wait_fn)
    assert orch.download_video(str(tmp_path / "sh.mkv"))[0].status == "downloaded"
    source._set_search_error(QuotaExceeded("quota", retry_after=30, trigger="local"))
    assert orch.download_video(str(tmp_path / "sh.mkv"))[0].status == "downloaded"
    assert wait_fn.call_count == 2


def test_quota_wait_disabled_keeps_legacy_throttled(quota, tmp_path):
    """关闭配额等待 → 等待中的源仍按旧行为直接 throttled，不调 wait_fn。"""
    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl")
    wait_fn = MagicMock(return_value=True)
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60,
                             quota_wait_enabled=False)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=wait_fn)
    quota.enter_wait("subdl", 60)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "throttled"
    wait_fn.assert_not_called()
    assert quota.health("subdl").fail_count == 0


def test_absurd_upstream_wait_is_ignored(quota, tmp_path):
    """上游给出超过 7 天的等待值 → 忽略，按窗口翻倍，避免锁死数十年。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    logs: list[dict] = []
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, on_decision=logs.append)
    seconds = orch._enter_wait("subdl", QuotaExceeded(
        "x", retry_after=10 ** 9, trigger="upstream"))
    assert seconds <= 600
    assert quota.wait_remaining("subdl") <= 600
    assert any("站点返回的等待时长异常，已忽略" in (r.get("reason") or "") for r in logs)


def test_disabled_wait_search_quota_only_throttles(quota, tmp_path):
    """关闭开关 + 自建搜索配额异常 → throttled，源保持 OK、无 quota_wait 日志。"""
    from subangler.core.provider_base import QuotaExceeded

    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl", search_error=QuotaExceeded("q", retry_after=30, trigger="local"))
    logs: list[dict] = []
    wait_fn = MagicMock(return_value=True)
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60,
                             quota_wait_enabled=False)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                on_decision=logs.append, wait_fn=wait_fn)
    result = orch.download_video(str(tmp_path / "sh.mkv"))[0]
    assert result.status == "throttled"
    assert quota.health("subdl").state == "OK"
    assert quota.health("subdl").wait_until is None
    assert quota.wait_remaining("subdl") == 0
    assert quota.health("subdl").fail_count == 0
    assert all(r.get("step") != "quota_wait" for r in logs)
    wait_fn.assert_not_called()


def test_disabled_wait_local_rate_limit_only_throttles(quota, tmp_path):
    """关闭开关 + 非自带请求级限速的自建源下载前限速被拒 → 不进入 WAITING。"""
    kernel = _custom_kernel(str(tmp_path / "sh.mkv"))
    source = _custom("subdl")
    logs: list[dict] = []
    wait_fn = MagicMock(return_value=True)
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60,
                             rate_limits={"subdl": 1}, quota_wait_enabled=False)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                on_decision=logs.append, wait_fn=wait_fn)
    assert orch.download_video(str(tmp_path / "sh.mkv"))[0].status == "downloaded"
    assert orch.download_video(str(tmp_path / "sh.mkv"))[0].status == "throttled"
    assert quota.health("subdl").state == "OK"
    assert quota.health("subdl").wait_until is None
    assert quota.wait_remaining("subdl") == 0
    assert quota.health("subdl").fail_count == 0
    assert all(r.get("step") != "quota_wait" for r in logs)
    wait_fn.assert_not_called()


def test_fallback_logged_when_native_throttled_before_download(quota, tmp_path):
    """原生候选下载前限速被拒 → 换自建达标候选，写换源日志。"""
    path = str(tmp_path / "show.mkv")
    video = make_video(path)
    native = make_sub(provider="opensubtitles")
    kernel = _scored_kernel(video, {native: 95}, {"native": native})
    custom = _custom("subdl", score=80)
    custom.languages = frozenset({"en"})
    logs: list[dict] = []
    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles", "subdl"], min_score=60,
                             rate_limits={"opensubtitles": 1})
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": custom},
                                on_decision=logs.append)
    first = orch.download_video(path)[0]
    assert first.status == "downloaded" and first.provider == "opensubtitles"
    second = orch.download_video(path)[0]
    assert second.status == "downloaded" and second.provider == "subdl"
    assert any(r.get("step") == "quota_fallback"
               and r.get("from_provider") == "opensubtitles"
               and r.get("to_provider") == "subdl" for r in logs)


def test_download_quota_wait_reuses_candidates_without_research(quota, tmp_path):
    """下载阶段限流→等待恢复后复用已搜索候选重试，不再重新搜索（避免二次吃满配额）。"""
    from subangler.core.provider_base import QuotaExceeded

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    # 下载第一次抛配额异常，之后成功；搜索始终成功。
    source = _custom("subdl", download_error=QuotaExceeded("quota", retry_after=30, trigger="local"))
    logs: list[dict] = []
    wait_fn = MagicMock(side_effect=lambda soonest: (quota.reset_health("subdl"), True)[1])
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                on_decision=logs.append, wait_fn=wait_fn)
    result = orch.download_video(path)[0]
    assert result.status == "downloaded"
    # 核心断言：搜索只发生一次，下载两次（首次限流 + 恢复后复用候选重试）。
    assert source.search.call_count == 1
    assert source.download.call_count == 2
    steps = [r.get("step") for r in logs]
    assert "quota_wait" in steps and "quota_resumed" in steps
    assert "quota_retry_candidates" in steps
    # 候选来自首次搜索，未重新评分/重选。
    assert steps.count("scored") == 1
    assert steps.count("selection") == 1


def test_search_quota_wait_no_candidates_falls_back_to_research(quota, tmp_path):
    """搜索阶段限流且无候选可复用时，仍回退到重新扫描+搜索（不会误用空候选）。"""
    from subangler.core.provider_base import QuotaExceeded

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    source = _custom("subdl", search_error=QuotaExceeded("quota", retry_after=30, trigger="local"))
    wait_fn = MagicMock(side_effect=lambda soonest: (quota.reset_health("subdl"), True)[1])
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source},
                                wait_fn=wait_fn)
    result = orch.download_video(path)[0]
    assert result.status == "downloaded"
    # 无候选可复用 → 回退重新搜索：search 两次。
    assert source.search.call_count == 2
    assert source.download.call_count == 1


# ---------------- 真实故障状态归类（非配额事件不显示限流） ----------------

def test_custom_download_server_error_marks_failed_not_throttled(quota, tmp_path):
    """自建源下载抛 502（ProviderError）：逐集状态 failed，原始错误只在决策日志。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    source = _custom("assrt", download_error=ProviderError("ASSRT 服务端错误 502"))
    logs: list[dict] = []
    cfg = OrchestratorConfig(languages=["zh"], providers=["assrt"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"assrt": source},
                                on_decision=logs.append)
    result = orch.download_video(path)[0]
    assert result.status == "failed"
    assert result.reason == "没有可用源的达标候选"  # 逐集文案保持原样
    # 原始错误只在决策日志（绿框）里，逐集文案不重复
    assert any(r.get("step") == "download_failed" and "502" in str(r.get("error", "")) for r in logs)
    assert not any("502" in str(r.get("reason", "")) for r in logs if r.get("step") == "download_result")


def test_custom_download_generic_error_marks_failed(quota, tmp_path):
    """自建源下载抛非 ProviderError 的普通异常也归 failed。"""
    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    source = _custom("subdl")
    source.download.side_effect = lambda c: (_ for _ in ()).throw(RuntimeError("connection reset"))
    cfg = OrchestratorConfig(languages=["zh"], providers=["subdl"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"subdl": source})
    assert orch.download_video(path)[0].status == "failed"


def test_custom_download_error_with_fallback_success_stays_downloaded(quota, tmp_path):
    """真实故障后换源成功：结果仍是 downloaded，不受归类改动影响。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    first = _custom("first", score=90, download_error=ProviderError("HTTP 502"))
    second = _custom("second", score=80)
    cfg = OrchestratorConfig(languages=["zh"], providers=["first", "second"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"first": first, "second": second})
    result = orch.download_video(path)[0]
    assert result.status == "downloaded" and result.provider == "second"


def test_custom_search_server_error_marks_failed_not_no_candidate(quota, tmp_path):
    """所有源搜索均 502：逐集状态 failed，不再只说'无候选'。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    source = _custom("assrt", search_error=ProviderError("ASSRT 服务端错误 502"))
    logs: list[dict] = []
    cfg = OrchestratorConfig(languages=["zh"], providers=["assrt"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"assrt": source},
                                on_decision=logs.append)
    result = orch.download_video(path)[0]
    assert result.status == "failed"
    assert any(r.get("step") == "provider_search_failed" and "502" in str(r.get("reason", "")) for r in logs)


def test_search_error_but_other_source_empty_keeps_no_candidate(quota, tmp_path):
    """一个源 502、另一个源正常返回 0 候选 → 无真实搜索故障可归因？仍标 failed（有故障记录）。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    broken = _custom("broken", search_error=ProviderError("HTTP 502"))
    empty = _custom("empty")
    empty.search.side_effect = lambda v, lang: []
    cfg = OrchestratorConfig(languages=["zh"], providers=["broken", "empty"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"broken": broken, "empty": empty})
    result = orch.download_video(path)[0]
    assert result.status == "failed"


def test_search_error_with_low_score_candidate_stays_below_threshold(quota, tmp_path):
    """一源故障但另一源有低分候选 → below_threshold，不因故障误标 failed。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    broken = _custom("broken", search_error=ProviderError("HTTP 502"))
    low = _custom("low", score=40)
    cfg = OrchestratorConfig(languages=["zh"], providers=["broken", "low"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                custom_providers={"broken": broken, "low": low})
    result = orch.download_video(path)[0]
    assert result.status == "below_threshold"


def test_disabled_wait_with_real_error_marks_failed(quota, tmp_path):
    """关闭配额等待开关 + 真实故障 → 仍标 failed（不是 throttled）。"""
    from subangler.core.provider_base import ProviderError

    path = str(tmp_path / "sh.mkv")
    kernel = _custom_kernel(path)
    source = _custom("assrt", download_error=ProviderError("HTTP 502"))
    cfg = OrchestratorConfig(languages=["zh"], providers=["assrt"], min_score=60,
                             quota_wait_enabled=False)
    orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={"assrt": source})
    assert orch.download_video(path)[0].status == "failed"


# ---------- S14：下载复用库内元数据 ----------

def _cached_meta(path, st, **overrides):
    from subangler.core.subliminal_adapter import REFINE_VERSION
    meta = {
        "mtime_ns": st.st_mtime_ns, "file_size": st.st_size, "refine_ver": REFINE_VERSION,
        "title": "CachedTitle", "year": 2020, "season": 1, "episode": 2,
        "video_hash": "aabbccdd", "embedded_langs": "zh,en",
    }
    meta.update(overrides)
    return meta


def test_cached_metadata_skips_refine_and_no_directory_scan(quota, tmp_path):
    import os
    from subliminal.video import Video

    path = tmp_path / "cached.mkv"
    path.write_bytes(b"content")
    st = os.stat(path)
    real = Video(str(path))
    kernel = MagicMock()
    kernel.scan_video.return_value = real
    kernel.refine.return_value = real
    kernel.list_subtitles.return_value = {real: []}
    cfg = OrchestratorConfig(languages=["zh"], providers=[])
    orch = DownloadOrchestrator(cfg, kernel, quota)

    orch.download_video(str(path), cached=_cached_meta(str(path), st))

    kernel.scan.assert_not_called()
    kernel.scan_video.assert_called_once_with(str(path))
    kernel.refine.assert_not_called()
    assert real.title == "CachedTitle"
    assert real.hashes == {"opensubtitles": "aabbccdd"}
    assert {str(lang) for lang in real.subtitle_languages} == {"zh", "en"}


def test_cached_metadata_stale_size_falls_back_to_refine(quota, tmp_path):
    import os
    from subliminal.video import Video

    path = tmp_path / "stale.mkv"
    path.write_bytes(b"content")
    st = os.stat(path)
    real = Video(str(path))
    kernel = MagicMock()
    kernel.scan_video.return_value = real
    kernel.refine.return_value = real
    kernel.list_subtitles.return_value = {real: []}
    orch = DownloadOrchestrator(OrchestratorConfig(languages=["zh"], providers=[]), kernel, quota)

    orch.download_video(str(path), cached=_cached_meta(str(path), st, file_size=st.st_size + 1))

    kernel.refine.assert_called_once_with(real)


def test_cached_none_scans_video_and_refines(quota, tmp_path):
    from subliminal.video import Video

    path = str(tmp_path / "nocache.mkv")
    real = Video(path)
    kernel = MagicMock()
    kernel.scan_video.return_value = real
    kernel.refine.return_value = real
    kernel.list_subtitles.return_value = {real: []}
    orch = DownloadOrchestrator(OrchestratorConfig(languages=["zh"], providers=[]), kernel, quota)

    orch.download_video(path)

    kernel.scan.assert_not_called()
    kernel.scan_video.assert_called_once_with(path)
    kernel.refine.assert_called_once()


def test_missing_file_falls_back_without_exception(quota, tmp_path):
    """扫描后文件被移走：os.stat 失败必须回退到 scan_video + refine，不抛。"""
    from subliminal.video import Video

    path = str(tmp_path / "gone.mkv")  # 不存在
    real = Video(path)
    kernel = MagicMock()
    kernel.scan_video.return_value = real
    kernel.refine.return_value = real
    kernel.list_subtitles.return_value = {real: []}
    orch = DownloadOrchestrator(OrchestratorConfig(languages=["zh"], providers=[]), kernel, quota)

    results = orch.download_video(path, cached=_cached_meta(path, type("S", (), {
        "st_mtime_ns": 1, "st_size": 2})()))

    assert results == [] or results[0].status != "failed"
    kernel.scan_video.assert_called_once_with(path)
    kernel.refine.assert_called_once()
