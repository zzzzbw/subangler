"""M2 自建 Provider 测试：全部用 httpx MockTransport + fixtures 快照，无网络依赖。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from subangler.core.provider_base import Candidate, CaptchaError, QuotaExceeded
from subangler.providers.custom.assrt import AssrtProvider
from subangler.providers.custom.subdl import SubdlProvider
from subangler.providers.custom.zimuku import ZimukuProvider, parse_detail_html, parse_search_html

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


SAMPLE_VIDEO = {
    "name": "Furious.S01E01.1080p.WEB-DL.x264.mkv",
    "title": "Furious",
    "year": 2026,
    "season": 1,
    "episode": 1,
    "frame_rate": 23.976,
}


def srt_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Furious.S01E01.zh.srt", "1\n00:00:01,000 --> 00:00:03,000\n测试字幕\n")
    return buf.getvalue()


# ---------------- ASSRT ----------------

def test_assrt_factory_rate_limit_semantics(tmp_path):
    """字幕源配额上限：未配置默认 20，显式 0 不限速，正值按设置生效。"""
    from subangler.config import ConfigStore
    from subangler.core.quota import QuotaManager
    from subangler.providers.custom.factory import build_custom_provider

    store = ConfigStore(db_path=tmp_path / "app.db", secret_path=tmp_path / "secret.key")
    store.set("credentials.assrt_token", "token-12345")
    quota = QuotaManager(str(tmp_path / "app.db"))

    from subangler.config import RateLimit

    # 未配置 → 默认 20 次/60 秒
    assert build_custom_provider("assrt", store, quota).rate_limit == RateLimit(20, 60)

    # 显式 0 → 不限速（不能被 `or 20` 覆盖）
    store.set("providers.rate_limit", {"assrt": 0})
    assert build_custom_provider("assrt", store, quota).rate_limit == RateLimit(0, 60)

    # 正值整数 → 60 秒窗口
    store.set("providers.rate_limit", {"assrt": 8})
    assert build_custom_provider("assrt", store, quota).rate_limit == RateLimit(8, 60)

    # 对象写法 → 自定义窗口
    store.set("providers.rate_limit", {"assrt": {"count": 3, "window_seconds": 3600}})
    assert build_custom_provider("assrt", store, quota).rate_limit == RateLimit(3, 3600)


def test_factory_uses_configured_timeout(tmp_path):
    """providers.timeout_seconds 由工厂统一下发到各个自建源。"""
    from subangler.config import ConfigStore
    from subangler.core.quota import QuotaManager
    from subangler.providers.custom.factory import build_custom_provider

    store = ConfigStore(db_path=tmp_path / "app.db", secret_path=tmp_path / "secret.key")
    store.set("credentials.assrt_token", "token-12345")
    store.set("credentials.subdl_api_key", "key-12345")
    store.set("providers.timeout_seconds", 5)
    quota = QuotaManager(str(tmp_path / "app.db"))

    for name in ("assrt", "subdl", "zimuku"):
        provider = build_custom_provider(name, store, quota)
        assert provider is not None
        assert provider._client.timeout.connect == 5.0


def test_assrt_search_and_language_filter():
    data = json.loads(fixture("assrt_search.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert "token=test-token" in str(request.url)
        assert "is_file=1" in str(request.url)
        return httpx.Response(200, json=data)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AssrtProvider("test-token", client=client)
    zh = provider.search(SAMPLE_VIDEO, "zh")
    assert len(zh) == 1
    assert zh[0].external_id == "684213"
    assert zh[0].score > 0
    assert "season" in zh[0].score_breakdown
    client.close()


def test_assrt_detail_download_prefers_direct_file():
    detail = json.loads(fixture("assrt_detail.json"))
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/v1/sub/detail" in str(request.url):
            return httpx.Response(200, json=detail)
        return httpx.Response(200, content="1\n00:00:01,000 --> 00:00:02,000\n你好\n".encode("utf-8"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AssrtProvider("test-token", client=client)
    cand = Candidate(provider="assrt", external_id="684213", language="zh", release_name="Furious.S01E01")
    result = provider.download(cand)
    assert b"\xe4\xbd\xa0\xe5\xa5\xbd" in result.content
    assert result.ext == ".srt"
    assert any("onthefly" in c for c in calls)
    client.close()


def test_assrt_quota_exceeded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": 30900})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AssrtProvider("test-token", client=client)
    with pytest.raises(QuotaExceeded):
        provider.search(SAMPLE_VIDEO, "zh")
    client.close()


def test_assrt_invalid_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": 20001})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AssrtProvider("bad", client=client)
    with pytest.raises(Exception, match="token 无效"):
        provider.search(SAMPLE_VIDEO, "zh")
    client.close()


def _assrt_season_pack() -> dict:
    """模拟 ASSRT 的「全季合集」响应：一个 sub 内含多集字幕文件。"""
    names = [
        "Fallout (2024) - S01E01 - The End.chs.srt",
        "Fallout (2024) - S01E02 - The Target.chs.srt",
        "Fallout (2024) - S01E03 - The Head.chs.srt",
    ]
    return {
        "status": 0,
        "sub": {"subs": [{
            "id": 718018,
            "native_name": "辐射 第一季 Fallout (2024)",
            "videoname": "辐射第一季全8集 Fallout (2024) S1 中文字幕",
            "subtype": "Subrip(srt)", "revision": 0, "vote_score": 0, "size": 100000,
            "lang": {"desc": "简", "langlist": {"langchs": True}},
            "filelist": [
                {"f": n, "s": "30KB", "url": f"https://file0.assrt.net/onthefly/718018/-/{i}/{i}.srt?api=1"}
                for i, n in enumerate(names)
            ],
        }]},
    }


def test_assrt_search_scores_each_file_in_season_pack():
    data = _assrt_season_pack()
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    provider = AssrtProvider("test-token", client=client)
    video = {"name": "Fallout - S01E02.mkv", "title": "Fallout", "year": 2024,
             "season": 1, "episode": 2, "frame_rate": 24.0}
    cands = provider.search(video, "zh")
    client.close()

    assert len(cands) == 3  # 每个单文件一个候选
    best = max(cands, key=lambda c: c.score)
    assert "S01E02" in best.release_name
    assert best.external_id == "718018|1"
    assert best.extra["file_index"] == 1
    assert best.extra["file_name"].endswith("S01E02 - The Target.chs.srt")
    assert best.score_breakdown["episode"] == 30
    assert best.score >= 60  # 现在能过阈值


def test_assrt_search_keeps_best_language_variant_per_episode():
    data = _assrt_season_pack()
    # 同一集追加 cht / 双语变体，应只保留得分最高的一条
    fl = data["sub"]["subs"][0]["filelist"]
    fl.append({"f": "Fallout (2024) - S01E02 - The Target.cht.srt", "s": "30KB", "url": "https://x/cht.srt"})
    fl.append({"f": "Fallout (2024) - S01E02 - The Target.chs&eng.ass", "s": "30KB", "url": "https://x/bi.ass"})
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    provider = AssrtProvider("test-token", client=client)
    video = {"name": "Fallout - S01E02.mkv", "title": "Fallout", "year": 2024,
             "season": 1, "episode": 2}
    cands = provider.search(video, "zh")
    client.close()
    ep2 = [c for c in cands if "S01E02" in c.release_name]
    assert len(ep2) == 1  # 同集多语言变体归并


def test_assrt_search_excludes_other_languages_in_multilang_pack():
    data = _assrt_season_pack()
    fl = data["sub"]["subs"][0]["filelist"]
    fl.append({"f": "Fallout (2024) - S01E02 - The Target.spa.srt", "s": "30KB", "url": "https://x/spa.srt"})
    fl.append({"f": "Fallout (2024) - S01E02 - The Target.fre.srt", "s": "30KB", "url": "https://x/fre.srt"})
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=data)))
    provider = AssrtProvider("test-token", client=client)
    video = {"name": "Fallout - S01E02.mkv", "title": "Fallout", "year": 2024,
             "season": 1, "episode": 2}
    cands = provider.search(video, "zh")
    client.close()
    assert all("spa" not in c.release_name and "fre" not in c.release_name for c in cands)


def test_assrt_download_uses_file_index():
    detail = json.loads(fixture("assrt_detail.json"))
    # 造两个文件，验证按 index=1 精确取第二个
    fl = detail["sub"]["subs"][0]["filelist"]
    fl.append({"f": "Furious.S01E02.zh.srt", "url": "https://file0.assrt.net/onthefly/684213/-/2/second.srt?api=1"})
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/v1/sub/detail" in str(request.url):
            return httpx.Response(200, json=detail)
        fetched.append(str(request.url))
        return httpx.Response(200, content="1\n00:00:01,000 --> 00:00:02,000\n你好\n".encode("utf-8"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = AssrtProvider("test-token", client=client)
    cand = Candidate(provider="assrt", external_id="684213|1", language="zh",
                     release_name="Furious.S01E02.zh.srt",
                     extra={"sub_id": "684213", "file_index": 1,
                            "file_name": "Furious.S01E02.zh.srt"})
    result = provider.download(cand)
    client.close()
    assert len(fetched) == 1
    assert "/-/2/second.srt" in fetched[0]  # 命中第二个文件，不是第一个
    assert b"\xe4\xbd\xa0\xe5\xa5\xbd" in result.content
    assert result.ext == ".srt"


def test_assrt_download_falls_back_for_legacy_candidate():
    detail = json.loads(fixture("assrt_detail.json"))
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=detail) if "/detail" in str(r.url)
        else httpx.Response(200, content=b"legacy-content")
    ))
    provider = AssrtProvider("test-token", client=client)
    cand = Candidate(provider="assrt", external_id="684213", language="zh",
                     release_name="Furious.S01E01")  # 旧候选：无 extra
    result = provider.download(cand)
    client.close()
    assert result.content == b"legacy-content"


# ---------------- SubDL ----------------

def test_subdl_search_bearer_auth():
    data = json.loads(fixture("subdl_search.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer test-key"
        if "/api/v2/subtitles/search" in str(request.url):
            assert "languages=en" in str(request.url)
            return httpx.Response(200, json=data, headers={"X-RateLimit-Remaining": "1999"})
        # /api/v2/me 配额查询
        return httpx.Response(200, json={"usage": {"downloads": {"remaining": 47}}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = SubdlProvider("test-key", client=client)
    results = provider.search(SAMPLE_VIDEO, "en")
    assert len(results) == 2
    assert results[0].external_id == "abc123"
    assert results[0].extra["url"] == "https://dl.subdl.com/subtitle/1234-abc123.srt"
    assert provider.quota_status().get("headers", {}).get("remaining") == "1999"
    client.close()


def test_subdl_download_zip_extract():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=srt_zip())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = SubdlProvider("test-key", client=client)
    cand = Candidate(provider="subdl", external_id="abc123", language="en", release_name="Furious.S01E01")
    result = provider.download(cand)
    assert b"\xe6\xb5\x8b\xe8\xaf\x95\xe5\xad\x97\xe5\xb9\x95" in result.content
    assert result.ext == ".srt"
    client.close()


def test_subdl_download_does_not_record_usage():
    """下载记账由编排层统一处理，Provider 内部不再重复记账。"""
    from unittest.mock import MagicMock

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=srt_zip())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    quota = MagicMock()
    provider = SubdlProvider("test-key", quota=quota, client=client)
    cand = Candidate(
        provider="subdl", external_id="abc123", language="zh", release_name="Furious.S01E01",
        extra={"url": "https://dl.subdl.com/subtitle/1234.srt"},
    )
    result = provider.download(cand)
    assert result.content
    quota.record_usage.assert_not_called()
    client.close()


def test_subdl_quota_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"code": "quota_exceeded", "message": "daily limit"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = SubdlProvider("test-key", client=client)
    with pytest.raises(QuotaExceeded):
        provider.search(SAMPLE_VIDEO, "en")
    client.close()


# ---------------- Zimuku ----------------

def test_zimuku_parse_search_snapshot():
    rows = parse_search_html(fixture("zimuku_search.html"), "https://zimuku.org")
    assert len(rows) == 2
    assert rows[0]["external_id"] == "12345"
    assert rows[0]["detail_url"] == "https://zimuku.org/detail/12345.html"
    assert rows[1]["external_id"] == "12346"


def test_zimuku_parse_detail_snapshot():
    links = parse_detail_html(fixture("zimuku_detail.html"), "https://zimuku.org")
    assert len(links) == 2
    assert links[0]["url"] == "https://zimuku.org/download/12345/1.html"


def test_zimuku_captcha_goes_manual():
    with pytest.raises(CaptchaError):
        parse_search_html("<html>请输入验证码才能继续访问</html>", "https://zimuku.org")


def test_zimuku_search_with_mock_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "q=" in str(request.url)
        return httpx.Response(200, text=fixture("zimuku_search.html"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZimukuProvider("https://zimuku.org", client=client)
    results = provider.search(SAMPLE_VIDEO, "zh")
    assert len(results) == 2
    assert results[0].provider == "zimuku"
    assert results[0].external_id == "12345"
    client.close()


def test_zimuku_domain_external():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text=fixture("zimuku_search.html"))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZimukuProvider("https://zimuku.example.com", client=client)
    provider.search(SAMPLE_VIDEO, "zh")
    assert calls and calls[0].startswith("https://zimuku.example.com/search")
    client.close()


# ---------------- 配额等待：上游信号与本地判定 ----------------

def test_assrt_local_rate_limit_trigger(tmp_path):
    """ASSRT 请求级滑动窗口用尽 → QuotaExceeded(trigger='local') 并带等待秒数。"""
    from subangler.config import RateLimit
    from subangler.core.quota import QuotaManager

    data = json.loads(fixture("assrt_search.json"))
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)))
    quota = QuotaManager(str(tmp_path / "q.db"))
    provider = AssrtProvider("test-token", client=client, quota=quota, rate_limit=RateLimit(1, 60))
    assert len(provider.search(SAMPLE_VIDEO, "zh")) > 0
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "local"
    assert exc.value.retry_after is not None and 50 <= exc.value.retry_after <= 60
    client.close()


def test_assrt_429_upstream_retry_after():
    """ASSRT HTTP 429 的 Retry-After 原样带出，trigger=upstream。"""
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"Retry-After": "42"})))
    provider = AssrtProvider("test-token", client=client)
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "upstream"
    assert exc.value.retry_after == 42
    client.close()


def test_assrt_30900_upstream_without_retry_after():
    """ASSRT status=30900 是上游配额码，无 Retry-After，由编排层按窗口决定等待。"""
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"status": 30900})))
    provider = AssrtProvider("test-token", client=client)
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "upstream"
    assert exc.value.retry_after is None
    client.close()


def test_subdl_429_uses_x_ratelimit_reset():
    """SubDL 429 优先读 x-ratelimit-reset（秒数），trigger=upstream。"""
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"x-ratelimit-reset": "30"})))
    provider = SubdlProvider("key-123", client=client)
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "upstream"
    assert exc.value.retry_after == 30
    client.close()


def test_subdl_payload_quota_code():
    """SubDL body 的 error.code 含 quota → QuotaExceeded，非普通 ProviderError。"""
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"error": {"code": "quota_exceeded"}})))
    provider = SubdlProvider("key-123", client=client)
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "upstream"
    assert exc.value.retry_after is None
    client.close()


def test_parse_retry_after_http_date():
    """Retry-After 支持 HTTP-date 与纯秒数；非法值返回 None。"""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    from subangler.core.provider_base import parse_retry_after

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
    assert 80 <= (parse_retry_after(future) or 0) <= 90
    assert parse_retry_after("15") == 15
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after(None) is None


def test_parse_reset_hint_unix_timestamp():
    """x-ratelimit-reset 的 Unix 时间戳写法按「距现在多少秒」解析。"""
    import time

    from subangler.core.provider_base import parse_reset_hint

    now = time.time()
    got = parse_reset_hint(str(int(now) + 30), now=now)
    assert 29 < got <= 31


def test_parse_reset_hint_seconds_and_http_date():
    """秒数原样解析；HTTP-date 走 parse_retry_after 分支。"""
    import time
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    from subangler.core.provider_base import parse_reset_hint

    now = time.time()
    assert parse_reset_hint("30", now=now) == 30
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
    assert 80 <= (parse_reset_hint(future, now=now) or 0) <= 90
    assert parse_reset_hint(None) is None


def test_subdl_429_reset_timestamp():
    """SubDL 429 的 x-ratelimit-reset 是时间戳时，不产生数十亿秒的等待。"""
    import time

    value = str(int(time.time()) + 30)
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"x-ratelimit-reset": value})))
    provider = SubdlProvider("key-123", client=client)
    with pytest.raises(QuotaExceeded) as exc:
        provider.search(SAMPLE_VIDEO, "zh")
    assert exc.value.trigger == "upstream"
    assert 29 < (exc.value.retry_after or 0) <= 31
    client.close()
