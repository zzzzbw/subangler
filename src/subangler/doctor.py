"""doctor 自检：依赖、路径权限、加密密钥、Provider 网络与凭证。

提供 CLI (python -m subangler.doctor) 与 JSON 结果（供 /api/health 使用）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

from .config import get_config_store, normalize_flaresolverr_url, normalize_provider_name

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""
    fix: str = ""


@dataclass
class DoctorReport:
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.status != FAIL for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": {
                OK: sum(c.status == OK for c in self.checks),
                WARN: sum(c.status == WARN for c in self.checks),
                FAIL: sum(c.status == FAIL for c in self.checks),
            },
            "checks": [asdict(c) for c in self.checks],
        }


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return result.returncode, (result.stdout or result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def check_python(report: DoctorReport) -> None:
    version = sys.version_info
    if version >= (3, 12):
        report.checks.append(CheckResult("python", OK, f"{version.major}.{version.minor}.{version.micro}"))
    else:
        report.checks.append(
            CheckResult("python", FAIL, f"{version.major}.{version.minor}", "需要 Python >= 3.12")
        )


def check_binary(report: DoctorReport, name: str, command: str, required: bool) -> None:
    found = shutil.which(command)
    if found:
        _, output = _run([command, "-version"])
        first = output.splitlines()[0][:120] if output else found
        report.checks.append(CheckResult(name, OK, first))
    elif required:
        report.checks.append(CheckResult(name, FAIL, "未找到", f"安装 {command} 并加入 PATH"))
    else:
        report.checks.append(CheckResult(name, WARN, "未找到（可选组件）", f"如需该功能请安装 {command}"))


def check_mediainfo_lib(report: DoctorReport) -> None:
    try:
        from pymediainfo import MediaInfo

        if MediaInfo.can_parse():
            report.checks.append(CheckResult("mediainfo_lib", OK, "pymediainfo 可解析"))
        else:
            report.checks.append(CheckResult("mediainfo_lib", WARN, "库存在但解析能力未验证"))
    except ImportError:
        report.checks.append(CheckResult("mediainfo_lib", FAIL, "pymediainfo 未安装", "pip install pymediainfo"))


def check_secret_key(report: DoctorReport) -> None:
    store = get_config_store()
    if store.secret_path.exists() and store.secret_path.stat().st_size > 0:
        report.checks.append(CheckResult("secret_key", OK, str(store.secret_path)))
    else:
        report.checks.append(CheckResult("secret_key", FAIL, "密钥文件不存在", "启动服务时会自动生成"))


def check_db_writable(report: DoctorReport) -> None:
    store = get_config_store()
    db = store.db_path
    if db.exists() and os.access(db, os.W_OK):
        report.checks.append(CheckResult("database", OK, f"可写: {db}"))
    elif db.parent.exists() and os.access(db.parent, os.W_OK):
        report.checks.append(CheckResult("database", OK, f"目录可写: {db.parent}"))
    else:
        report.checks.append(CheckResult("database", FAIL, f"不可写: {db}", "检查挂载与 PUID/PGID"))


def check_media_paths(report: DoctorReport) -> None:
    """检查媒体库根目录（单一数据源：媒体库页面的 media_library 表）。

    不再读 library.root_paths 配置项——扫描实际用的是媒体库记录，
    自检必须与扫描路径一致，避免两处脱节造成误报。
    """
    store = get_config_store()
    engine = create_engine(f"sqlite:///{store.db_path}", connect_args={"check_same_thread": False, "timeout": 30})
    try:
        with engine.connect() as conn:
            # 表可能尚未创建（首次启动/纯配置库），此时视为无媒体库。
            exists = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_library'")
            ).scalar_one_or_none()
            if not exists:
                report.checks.append(CheckResult("media_paths", WARN, "尚未添加媒体库", "到「媒体库」页面添加目录"))
                return
            rows = conn.execute(text("SELECT root_path FROM media_library WHERE enabled = 1")).scalars().all()
        paths = [str(r) for r in rows if r]
    except Exception as exc:  # noqa: BLE001 - 自检不应因查询异常整体崩溃
        report.checks.append(CheckResult("media_paths", WARN, f"读取媒体库失败: {exc}", "检查数据库文件与权限"))
        return
    finally:
        engine.dispose()
    if not paths:
        report.checks.append(CheckResult("media_paths", WARN, "尚未添加媒体库", "到「媒体库」页面添加目录"))
        return
    problems: list[str] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            problems.append(f"{p} 不存在")
        elif not os.access(p, os.W_OK):
            problems.append(f"{p} 不可写（字幕需回写同目录）")
    if problems:
        report.checks.append(CheckResult("media_paths", FAIL, "; ".join(problems), "检查路径映射与权限"))
    else:
        report.checks.append(CheckResult("media_paths", OK, f"{len(paths)} 个媒体库路径可读写"))


def probe_flaresolverr(url: str | None, timeout: float = 8.0) -> tuple[bool, str]:
    """探测给定 FlareSolverr 地址是否可用，返回 (是否可用, 说明)。不写库、不改配置。

    供设置页「检测」按钮与 doctor 自检共用同一套判定逻辑。
    """
    import httpx

    base = normalize_flaresolverr_url(url)
    if not base:
        return False, "地址为空"
    try:
        resp = httpx.get(f"{base}/", timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return False, f"连接失败: {exc}"
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        body = {}
    msg = str(body.get("msg", "")) if isinstance(body, dict) else ""
    version = str(body.get("version", "")) if isinstance(body, dict) else ""
    if "flaresolverr" in msg.lower() or version:
        return True, f"可用 {base}" + (f" v{version}" if version else "")
    return False, f"响应非 FlareSolverr: {resp.text[:60]}"


def check_flaresolverr(report: DoctorReport, probe: bool = True) -> None:
    """检查 FlareSolverr：探测配置地址上的服务是否可用（替代旧的本机二进制检查）。

    - 未配置：WARN，提示去设置页填写（可选组件，不应判失败）
    - 已配置且 probe：GET 根路径，校验 msg/version，识别到服务即 OK
    - 网络失败/非识别响应：FAIL / WARN，给出可操作修复建议
    """
    store = get_config_store()
    try:
        raw = str(store.get("providers.flaresolverr_url") or "")
    except Exception:  # noqa: BLE001 - 配置异常不应拖垮自检
        raw = ""
    base = normalize_flaresolverr_url(raw)
    if not base:
        report.checks.append(
            CheckResult(
                "flaresolverr",
                WARN,
                "未配置（可选，Zimuku 遇 JS 挑战时才需要）",
                "设置页 → 字幕源 → FlareSolverr 地址",
            )
        )
        return
    if not probe:
        report.checks.append(CheckResult("flaresolverr", OK, f"已配置 {base}（轻量检查跳过探测）"))
        return
    ok, detail = probe_flaresolverr(base)
    if ok:
        report.checks.append(CheckResult("flaresolverr", OK, detail))
    elif detail.startswith("连接失败"):
        report.checks.append(CheckResult("flaresolverr", FAIL, detail, "检查地址/端口/防火墙，或关闭该可选组件"))
    else:
        report.checks.append(CheckResult("flaresolverr", WARN, detail, "确认服务已启动、地址指向 FlareSolverr"))


# 需要凭证的原生源 → 配置 key（仅用于测试时提示，不参与探测本身）
_NATIVE_NEEDS_CRED = {
    "opensubtitlescom": "credentials.opensubtitles_api_key",
    "opensubtitlescomvip": "credentials.opensubtitles_api_key",
}


def probe_provider(name: str, store: Any | None = None, quota: Any | None = None) -> tuple[bool, str]:
    """字幕源「测试」按钮与系统自检共用的探测逻辑。

    - 自建源（ASSRT/SubDL/Zimuku）：走各自的 check_connection()，使用真实接口与凭证协议。
    - 原生源：验证 Subliminal 插件可加载，并提示凭证状态。

    本函数不写配额账本、不触发熔断；自检频繁调用不应污染下载统计。
    """
    from .core.quota import QuotaManager
    from .providers.custom.factory import CUSTOM_PROVIDER_NAMES, build_custom_provider

    store = store or get_config_store()
    key = normalize_provider_name(name)
    if key in CUSTOM_PROVIDER_NAMES:
        quota = quota or QuotaManager(str(store.db_path))
        provider = build_custom_provider(key, store, quota)
        if not provider:
            return False, f"{key} 未配置凭证，请到「字幕源」页面填写后再测试"
        return provider.check_connection()

    from subliminal import ProviderPool as _Pool

    from .core.subliminal_adapter import SUBLIMINAL_PLUGINS, to_plugin_name

    plugin_name = to_plugin_name(key)
    if plugin_name not in SUBLIMINAL_PLUGINS:
        return False, f"{key} 不是可用的 Subliminal 原生插件"
    try:
        pool = _Pool(providers=[plugin_name])
        pool.terminate()
    except Exception as exc:  # noqa: BLE001 - 探测失败要返回说明，不应拖垮自检
        return False, f"原生插件 {plugin_name} 加载失败: {exc}"
    cred = _NATIVE_NEEDS_CRED.get(key)
    note = ""
    if cred:
        try:
            configured = bool(store.get_secret(cred))
        except Exception:  # noqa: BLE001
            configured = False
        note = "（已配置凭证）" if configured else "（未配置凭证，下载时可能受限）"
    return True, f"原生插件 {plugin_name} 加载正常，网络探测由 Subliminal 管理{note}"


def check_providers(report: DoctorReport) -> None:
    """逐个检查启用的字幕源；判定与字幕源页「测试」按钮完全一致。"""
    store = get_config_store()
    enabled = store.get("providers.enabled") or []
    if not enabled:
        report.checks.append(CheckResult("providers", WARN, "尚未启用任何字幕源", "到字幕源页启用"))
        return

    seen: set[str] = set()
    for raw in enabled:
        name = normalize_provider_name(raw)
        if name in seen:
            continue
        seen.add(name)
        ok, message = probe_provider(name, store=store)
        report.checks.append(
            CheckResult(
                f"provider.{name}",
                OK if ok else WARN,
                message,
                "" if ok else "到「字幕源」页面点「测试」查看详细错误",
            )
        )


def run_doctor(probe_providers: bool = True) -> DoctorReport:
    report = DoctorReport()
    check_python(report)
    check_binary(report, "ffmpeg", "ffmpeg", required=True)
    check_binary(report, "ffprobe", "ffprobe", required=True)
    check_mediainfo_lib(report)
    check_secret_key(report)
    check_db_writable(report)
    check_media_paths(report)
    # FlareSolverr 从「本机二进制」改为「配置地址上的服务可用性」；
    # 网络探测跟随 probe_providers 开关，轻量 healthcheck 不做外网请求。
    check_flaresolverr(report, probe=probe_providers)
    if probe_providers:
        check_providers(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="subangler 环境自检")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--skip-providers", action="store_true", help="跳过 Provider 网络探测")
    args = parser.parse_args(argv)

    report = run_doctor(probe_providers=not args.skip_providers)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        icons = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}
        for check in report.checks:
            line = f"{icons[check.status]} {check.name}: {check.detail}"
            if check.fix:
                line += f"  -> {check.fix}"
            print(line)
        print(f"\n结论: {'通过' if report.ok else '存在问题，请处理 FAIL 项'}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
