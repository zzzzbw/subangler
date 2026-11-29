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


def test_scan_library_reports_progress(quota):
    """scan_library 应对每个视频上报进度（5%→95%），不再全程 0%。"""
    videos = [make_video(f"/media/show{i}.mkv") for i in range(4)]
    kernel = MagicMock()
    kernel.scan.return_value = videos
    kernel.refine.side_effect = lambda v: v
    progress_calls: list[tuple[int, str]] = []
    cfg = OrchestratorConfig()
    orch = DownloadOrchestrator(cfg, kernel, quota,
                                on_progress=lambda pct, step: progress_calls.append((pct, step)))
    result = orch.scan_library("/media")

    assert len(result) == 4
    assert len(progress_calls) == 4
    # 进度单调不减，且不超过 95（入库后由上层置 100）
    pcts = [p for p, _ in progress_calls]
    assert pcts == sorted(pcts)
    assert max(pcts) <= 95
    assert all("解析元数据" in step for _, step in progress_calls)
    assert kernel.refine.call_count == 4


def test_scan_library_logs_each_file(quota):
    """扫描时每个媒体文件写一条决策日志，供任务详情实时展示。"""
    videos = [make_video(f"/media/show{i}.mkv") for i in range(3)]
    kernel = MagicMock()
    kernel.scan.return_value = videos
    kernel.refine.side_effect = lambda v: v
    records = []
    orch = DownloadOrchestrator(
        OrchestratorConfig(), kernel, quota, on_decision=records.append, job_id=42,
    )

    orch.scan_library("/media")

    scan_files = [r for r in records if r["step"] == "scan_file"]
    assert [r["candidates"]["index"] for r in scan_files] == [1, 2, 3]
    assert scan_files[-1]["candidates"]["path"] == "/media/show2.mkv"
    assert all(r["job_id"] == 42 for r in records)
    assert records[-1]["step"] == "scan"


def test_skip_existing_language(quota, tmp_path):
    """开关打开 + 上层查到已有外挂字幕 → 跳过，不发起搜索。"""
    video = make_video("/media/show.mkv")
    kernel = MagicMock()
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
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
    kernel.scan.return_value = [video]
    kernel.refine.return_value = video

    cfg = OrchestratorConfig(languages=["en"], providers=["opensubtitles"], min_score=60)
    orch = DownloadOrchestrator(cfg, kernel, quota)
    results = orch.download_video("/media/show.mkv")
    assert results[0].status == "throttled"
    kernel.list_subtitles.assert_not_called()


def test_download_failure_does_not_crash(quota):
    video = make_video("/media/show.mkv")
    kernel = MagicMock()
    kernel.scan.return_value = [video]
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
        kernel.scan.return_value = [video]
        kernel.refine.return_value = video
        cfg = OrchestratorConfig(
            languages=["zh"], providers=[name], min_score=60, rate_limits={name: 5},
        )
        orch = DownloadOrchestrator(cfg, kernel, quota, custom_providers={name: FakeProvider(name)})
        quota.acquire_token = MagicMock(return_value=True)
        results = orch.download_video(str(path))
        assert results[0].status == "downloaded", results[0].reason
        assert quota.acquire_token.call_count == expected_calls, name
