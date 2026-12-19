# 文档索引与代码定位速查

> 项目文档入口。活跃文档在 `docs/` 根目录，历史文档（已完成的任务书、已实现的旧方案、历史报告、调研）只读存档在 `docs/archive/`。
> 修改代码前先看「改 X 去哪」；改完记得同步对应文档（见文末维护约定）。

## 1. 活跃文档

| 文档 | 用途 |
| --- | --- |
| `README.md` | 项目总览、功能一览、代码地图、本地开发与测试命令 |
| `docs/字幕工具详细设计方案.md` | **核心规范**：协作规则、架构、代码地图、Provider/配置/决策日志/状态词表、REST API、部署 |
| `docs/NAS-TOOLS对接调研与需求设计.md` | ChineseSubFinder 兼容接口契约：路径归一化/映射、入队与三层去重、配置项、可观测性 |
| `docs/快速启动与验证清单.md` | 本地/Docker 启动 + 当前功能手工验证 + 常见问题 + 对接联调 |
| `docs/NAS部署指南.md` | Docker Hub 推送、Actions 触发、NAS 部署、日常维护、发版检查清单、常见问题 |
| `docs/CHANGELOG.md` | 按版本记录的变更（当前 0.2.0） |
| `docs/自定义字幕源优化记录.md` | 按字幕源记录的优化历史与维护约定（含未修的评分器缺陷） |
| `docs/TODO.md` | 维护者私人待办（不随代码同步） |

## 2. 改 X 去哪（代码定位速查）

| 要改的东西 | 代码位置 | 规范/文档 |
| --- | --- | --- |
| 新增/修改配置项 | `src/subangler/config.py:DEFAULTS`（默认值/类型/敏感/说明）→ `api/routes/config.py`（列表/隐藏/校验）→ `web/src/pages/Settings.tsx`（特判控件、`AUDIT_KEY_LABELS` 中文标签） | 设计方案 §6.3 |
| 新增自建字幕源 | `providers/custom/<name>.py` → `factory.py`（`CUSTOM_PROVIDER_NAMES`/`build_custom_provider`/`provider_descriptors`）→ `config.DEFAULTS` 凭证键 → `api/routes/providers.py:_CREDENTIAL_FIELDS` → 可选 `DEFAULT_RATE_LIMITS`/`SELF_RATE_LIMITED`/`_NATIVE_NEEDS_CRED`/`Settings.AUDIT_KEY_LABELS` | 设计方案 §5.4；`tests/test_provider_registry_consistency.py` 守护 |
| 新增决策日志 step | 后端发射处（`orchestrator.py` / `worker/tasks.py`）→ `web/src/pages/Jobs.tsx:stepLabel` | 设计方案 §7.3（词表） |
| 修改视频状态/口径 | `worker/tasks.py:_derive_status` + `api/routes/videos.py:_STATUS_GROUPS/_status_condition` + `web/src/pages/Videos.tsx`（筛选/徽标） | 设计方案 §7.2 |
| 解析版本升级（重解析全库） | `core/subliminal_adapter.py:REFINE_VERSION` | 设计方案 §7.4 |
| 下载编排（选片/阈值/配额等待/降级） | `core/orchestrator.py`（`OrchestratorConfig` 默认值取 `config.DEFAULTS`） | 设计方案 §5.3；`archive/design/配额等待重试方案.md` |
| 限速/配额/熔断 | `core/quota.py` + `config.py:normalize_rate_limit_value/_parse_rate_limit/rate_limit_for` | 设计方案 §5.3 |
| 扫描/入库/自动下载 | `worker/tasks.py`（`run_scan_library`/`ingest_single_video`/`run_download_batch`；对账 `_reconcile_subtitles`，元数据 `_video_fields`） | 设计方案 §7；`archive/design/增量扫描方案.md` |
| 定时扫描 cron 规则 | 后端 `worker/scheduler.py:parse_scan_cron` ↔ 前端 `components/LibraryFormFields.tsx:parseCronParts/buildCron`（两边需同步） | 设计方案 §3 |
| 任务类型/执行器 | `worker/runner.py`（`_execute` 分支）+ `core/models.py:Job` | 设计方案 §7.1 |
| Provider 接口/评分/错误类 | `core/provider_base.py`（`ProviderAdapter`/`UnifiedScorer`/`SUBTITLE_EXTENSIONS`） | 设计方案 §5.1–5.2 |
| Subliminal 调用与原生插件映射 | `core/subliminal_adapter.py`（唯一适配点；`PROVIDER_NAME_MAP`/`SUBLIMINAL_PLUGINS`/`TARGET_LANG`） | 设计方案 §4 |
| NAS-TOOLS 兼容接口 | `api/routes/csf_compat.py`（`/api/v1/add-job`、`/api/compat/requests`、`bridge_request` 表）+ `main.py` 中间件放行清单 | NAS-TOOLS 对接设计 §5 |
| 鉴权/会话/密码 | `auth.py` + `main.py:AUTH 中间件/公开路径` | 设计方案 §2 |
| 系统自检 | `doctor.py`（`run_doctor`/`probe_provider`） | README 测试与验证 |
| API 路由注册 | `main.py`（逐个 `include_router`） | 设计方案 §8 |
| 数据库表/列迁移 | `core/models.py`（模型 + `ensure_schema()` 幂等 ALTER） | 设计方案 §7.4 |
| 前端通用组件/工具 | `web/src/components/ui.tsx`（Badge/Dot/Toast/Pager/`baseName`/`splitPath`/`timeAgo`/`parseApiTime`/`usePolling` 等） | — |
| 前端状态/语言文案 | 各页 `statusLabel`/`stepLabel` 等（见设计方案 §7.2/§7.3 词表） | 设计方案 §7 |
| 前端版本号 | `web/package.json` → `web/vite.config.ts` 注入 `__APP_VERSION__` → `web/src/App.tsx` | `NAS部署指南.md` 发版检查清单 |
| 样式 | `web/src/styles.css`（类名模板拼接：`badge-${tone}`/`dot-${tone}`/`stat-${tone}`/`step-${step}`/`toast-${tone}`） | — |

## 3. 归档文档（`docs/archive/`）

| 分类 | 文件 |
| --- | --- |
| `task-books/` 已完成任务书 | `修复任务书-2026-11-29.md`、`配额等待重试任务书-2026-11-30.md`、`增量扫描任务书-2026-12-06.md`、`NAS-TOOLS对接任务书-2026-12-17.md` |
| `design/` 已实现方案与调研 | `配额等待重试方案.md`、`增量扫描方案.md`、`字幕工具调研报告.md` |
| `reports/` 巡检与验收记录 | `项目巡检报告-2026-11-29.md`、`整改交付说明-2026-11-29.md`、`项目巡检报告-2026-12-19.md`、`验收历史记录-2026-11-29.md`、`巡检截图-2026-11-29/` |

历史里程碑验收脚本存于 `scripts/archive/`（`verify_m0.sh`/`verify_m1.py`/`verify_m2.py`/`verify_m3.py`），现行回归统一用 `pytest`。

## 4. 文档维护约定

1. 改代码时同步对应活跃文档；表结构/配置/接口/step/状态/新增源六类变更必须更新 `字幕工具详细设计方案.md`（或对应设计文档）。
2. 新功能定稿后，任务书/中间方案移入 `docs/archive/` 并加归档横幅（新条目写入 `docs/archive/` 时保留文件名中的日期）。
3. 活跃文档控制在 `docs/` 根目录，新增前先看是否已有归属；`docs/TODO.md` 为维护者私有，不随代码整理。
4. 发版时按 `docs/NAS部署指南.md` 的发版检查清单同步版本号与 `CHANGELOG.md`。
