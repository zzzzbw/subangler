# 变更记录

本文件按 `docs/修复任务书-2026-11-29.md` 的任务编号记录本轮巡检修复。
任务分组：P0 安全与冒烟（T01–T03）、P1 配置与硬编码（T04–T09）、P1 缺陷修复（T10–T15）、
P2 去重与清理（T16–T23）、P3 文档同步。

## Unreleased（NAS-TOOLS 对接）

- 新增 NAS-TOOLS 2.9.1（ChineseSubFinder 兼容接口）对接：`POST /api/v1/add-job`（Bearer Key，独立于会话 Cookie；业务失败也返回 200 + JSON message），路径规范化 + `path_map` 最长前缀映射 + 最长库根匹配 + 库规则排除判定；新任务类型 `csf_add_job`（查库 → 缺失则单文件扫描新增 `ingest_single_video` → 已有中文字幕/已有下载任务则跳过 → 复用同一 job_id 下载）；三层去重避免重复消耗配额；设置页「外部对接」分组 + 对接说明卡片 + 3 个 `compat.*` 配置项；任务中心新增类型与 step 文案。M1 范围：其余 CSF 接口 404/405、蓝光原盘直接拒绝、被拒请求只写应用日志（`bridge_request` 表/最近对接请求/按 IP 限速/任务优先级属 M2/M3 不做）。测试 339 → 366。
- **M2 可观测性**：新增 `bridge_request` 表，记录**所有** add-job 请求（含被拒的）——时间、原始/映射后路径、结果、message、关联任务；仅保留最近 200 条。设置页「外部对接」新增「最近对接请求」列表（最近 20 条，15 秒自动刷新 + 手动刷新，中文结果标签），后端 `GET /api/compat/requests`（会话 Cookie 鉴权，区别于 Bearer 的 add-job）。修复路径分隔符导致的重复入库（桥接路径入库前统一 `os.path.normpath`）。测试 366 → 375。

## Unreleased（配额等待重试）

- 自建源（ASSRT / SubDL / Zimuku）配额用尽不再等价熔断：本地滑动窗口判定或上游限流信号（`QuotaExceeded`）让源进入 `WAITING`，写 `provider_health.wait_until`，到点自动恢复；配额事件不计失败数，熔断仅处理真实故障。原生源行为不变。
- 等待超限返回 `quota_pending`（视频状态不变、不标异常、不自动续跑），任务 `PARTIAL` + `error_code=QUOTA_PENDING`；两次上限为单次 600 秒、同视频同源 2 次。等待期间在达标候选内降级到其他可用源。
- 新增配置键：`providers.quota_wait_enabled`（true）、`providers.quota_wait_max_seconds`（600）、`providers.quota_wait_max_retries`（2）。`providers.rate_limit` 兼容旧的整数写法，新增 `{count, window_seconds}` 对象写法（`0` 仍为不限速）。
- 新增字幕源状态 `WAITING`、5 种决策日志步骤与任务页/详情页/总览页的中文展示；人工安装遇到等待中的源返回 409；「解除熔断」按钮同时解除配额等待。
- 测试由 177 增至 226 个；Q12 同时修正布尔值 `rate_limit` 被 Pydantic 转成整数绕过校验的问题。
- **Q14 复核修复**：`GET /api/providers` 的 `wait_until` / `cooldown_until` 输出带 `Z` 的 UTC 标记；字幕源页兼容解析旧格式，倒计时不再多算本地时区偏移（实测 UTC+8 从约 28860 秒恢复为 55–60 秒）。
- **Q15 复核修复**：SubDL `x-ratelimit-reset` 同时支持纯秒数与 Unix 时间戳；上游给出超过 7 天的等待值时忽略并按窗口翻倍，避免源被锁死。
- **Q16 复核修复**：`providers.rate_limit` 在 `ConfigStore.set` 入口统一校验（含设置页通用 JSON 写入），非法值抛 `ConfigError` / 返回 400，不再让下载与看板接口 500。
- **Q17 语义确认**：`providers.quota_wait_enabled` 关闭后直接记限流（`throttled`），源不进入 `WAITING`、不写 `quota_wait` 日志；开关关闭前已进入等待的源仍等至到点自动恢复。
- **Q18–Q19 复核修复**：决策日志落库保留等待秒数、触发方与换源链路，任务页显示「等待 X 配额恢复，约 N 秒」等详情；`quota_fallback` 仅在上一候选进入过下载时写入；审计面板补齐 4 个配额配置标签。测试增至 239 个。
- **配额等待恢复修复（任务 #33 排查）**：等待恢复后改为复用本轮已搜索到的达标候选直接重试下载（`quota_retry_candidates`），不再重新 scan/refine/搜索——原实现每轮重试都重发 ASSRT 搜索请求，重新吃满刚释放的滑动窗口，形成「搜索成功→下载限流→重新搜索→又限流」恶性循环，导致 `max_retries=2` 迅速耗尽、第 3/5/7 集记 `quota_pending`。无候选可复用时（如搜索阶段即被限流）仍回退重新搜索。测试增至 241 个。
- **真实故障状态归类修复（任务 #38 排查）**：自建源（ASSRT / SubDL / Zimuku）下载或搜索阶段抛真实故障（HTTP 502、网络错误等 `ProviderError`，以及非配额普通异常）时，逐集状态从误标的 `throttled` / `no_candidate` 改为 `failed`；原始错误文字仍保留在决策日志的 `download_failed` / `provider_search_failed` 行。真正的限流/熔断（`QuotaExceeded`、`WAITING`、熔断冷却）仍显示 `throttled`，评分不足仍显示 `below_threshold`。测试增至 248 个。
- **任务失败口径修复（任务 #39 排查）**：任务汇总的 `failed` 计数现在包含 `no_candidate` 与 `below_threshold`。此前整批 0 成功但全部无候选时 `failed=0`、`quota_pending=0`，任务被误判为 `SUCCESS`；现在按 `FAILED`（有成功则 `PARTIAL`）处理，摘要显示真实失败数。视频状态回写与 `quota_pending` 不计失败语义不变。测试增至 250 个。
- **任务详情展开变形修复**：展开多个剧集后，`episode-list` 的 flex 子卡片默认被压缩，导致展开内容重叠、折叠项被压成细条；改为 `flex: 0 0 auto` 并给标题/路径加 `min-width:0` 省略号，列表改为正常滚动，卡片保持自然高度。

### 增量扫描（S01–S17）

- **指纹与增量**：`video` 加 `mtime_ns / file_size / refine_ver`，`media_library` 加 `last_scan_at / last_scan_json`；一次遍历 + 文件级指纹比对，未变更视频直接复用元数据，跳过 refine。874 部视频的全量重扫从约 15 分钟降到秒级（实测 refine 约 0.5–1.1 秒/部）。`REFINE_VERSION` 升级只重解析、不触发自动下载。
- **两种手动入口**：媒体库卡片「立即扫描」（增量）与「全量扫描」（二次确认：说明会清空「字幕异常」、存储未挂载会全库失联、不触发自动下载）；扫描入队去重（同库 PENDING/RUNNING 复用），全量被去重时提示已有任务的模式。卡片显示上次扫描摘要。
- **调度周期**：从仅每天扩展到每天 / 每周（标准 cron `MON`=周一）/ 每小时 / 每 N 分钟；表单改为下拉 + 星期选择，后端创建/更新媒体库时校验 cron。
- **自动下载开关**：`library.auto_download_after_scan`（默认 true）；增量扫描中为「新增/变更且最终 `scanned`」的视频自动建下载任务，payload 带 `source_job_id`，`idempotency_key` 防重。全量模式不建任务。
- **失联状态与护栏**：新增 `missing` 状态；空库 / 骤降（`max(5, 30% × 非失联行数)`）护栏防止存储未挂载时误标全库失联；单文件 stat 失败与目录读错分别处理；失联视频在列表筛选中排除、显示灰色徽标、禁用复选框与下载按钮，API 与任务层双重拒绝下载。
- **外挂字幕对账**：R1 扫描同目录 `.zh.srt` 登记为 manual 记录（按基础语言前缀防重复、稳定排序取 `.srt`）；R2 移除失效字幕记录；字幕记录变化触发状态修正但不进自动下载。
- **下载复用**：指纹与文件一致时把库内标题/年份/季集/哈希/内嵌轨回填到 Video，不再 refine、不再扫描同目录；`os.stat` 失败或文件已变回退到完整解析；下载任务跳过 `missing` 视频。
- **状态规则**：文件被重新解析才重置；文件未变仅「脱离失联」「字幕记录变化」两种例外改状态，其余保留 `needs_attention`。全量扫描会清空所有「字幕异常」。
- 测试从 250 增至 338 个（方案 §11 测试矩阵逐行覆盖，含验收复核后补的两个用例）。S17 真实库验证已在 2026-12-06 由用户确认通过。

## P0 · 安全与冒烟

- **T01** 界面验证脚本 `web/ui_verify.mjs` 改为从 `UI_VERIFY_PASSWORD` / `UI_VERIFY_USERNAME` 读取凭证，不再硬编码密码；`web/package.json` 声明 `playwright-core` 依赖。
- **T02** 健康检查鉴权改为精确放行 `/api/health`，带 `?probe_providers=` 探测参数时强制鉴权，修复前缀放行漏洞。
- **T03** `.env.example` 与 `scripts/verify_m0.sh` 的管理员用户名变量名修正为 `ADMIN_USERNAME`（与 T05 同一提交）。

## P1 · 配置与硬编码

- **T04** 清理无效配置键（`general.download_concurrency`、`general.search_mode`、`security.allow_registration`、`notify.webhook_url`、`output.naming`）并加入 `_RETIRED_KEYS` 自动清理；`general.log_level` 与 `providers.timeout_seconds` 真正被消费。
- **T05** 移除未生效的 `PUID` / `PGID` 配置，镜像固定 UID/GID 1000；同步修正 doctor 数据库不可写时的提示文案。
- **T06** 评分阈值统一从 `providers.min_score` 读取，显式设置的 `0` 不再被当成未设置；任务中心 5 处硬编码 `60` 改为从配置读取。
- **T07** 端口与版本号改为配置驱动，HEALTHCHECK 读取 `SUBANGLER_PORT`，清理过期注释。
- **T08** 删除任务列表加载失败时回退请求 `/api/jobs/1..120` 的死分支。
- **T09** 新增 `GET /api/videos/stats`（全库统计）与 `GET /api/videos/options`（剧集下拉），前端不再拉全量视频；移除旧 `limit` 参数。

## P1 · 缺陷修复

- **T10** 上传与安装字幕保留真实扩展名（`.srt/.ass/.ssa/.vtt/.sub/.smi`），统一 `SUBTITLE_EXTENSIONS` 白名单。
- **T11** 下载记账统一由编排层在落盘成功后处理，自建源不再内部重复记账。
- **T12** API 请求复用进程级单例 `TaskContext`（`app.state.ctx`），避免每请求新建 SQLite 引擎。
- **T13** 任务终态写入 `finished_at`。
- **T14** 统一"测试字幕源"入口到 `doctor.probe_provider()`，手动测试不再累计熔断计数；删除重复的健康端点 `/api/jobs/providers/health`。
- **T15** 修正登录返回真实用户 ID、启动时清理过期会话、`zimuku` 异常分支、依赖声明（`beautifulsoup4`，移除未用的 `alembic` / `pydantic-settings`）。

## P2 · 去重与清理

- **T16** 新增 `core/db.py` 统一 SQLite 引擎与 PRAGMA、统一 UTC 时间函数；Provider 客户端样板提成 `ScoredClientMixin`，合并视频查询/多集取首集工具。
- **T17** 前端去重 10 项（各单独提交）：`baseName`、`ToastPush`、合并 `langLabel`、`useUrlQuery`、`Pager`、`PageHead`、`useRevealSecret` + `api.testCredential`、删除前端 `credentialTestMap`、`CheckList` + `LibraryFormFields`、导出 `isAbnormal`。
- **T18** 通用设置页隐藏 `providers.enabled`、`providers.priority`、`security.admin_password` 三个双入口键（后端列表过滤），导入/导出仍完整。
- **T19** 清理死代码与幻影状态：删除无引用函数/字段/分支；视频状态收敛为真实四状态；前端词表、CSS 死类、SKIPPED/BROKEN 幻影分支清理。
- **T19a** 后端确认无引用死代码删除（`native_plugins`、`get_current_user_optional`、`Candidate.from_row`、`async_*`、无消费字段、`provider_endpoints`）。
- **T20** 删除与合并无效测试：删除重复定义测试块与 3 个重复用例；令牌测试重写为真正走编排层；掩码/默认配额断言改进。
- **T21** 测试辅助代码去重：新增 `tests/conftest.py` 复用 `client`/`isolated_env`；`_make_one_video` 参数化上移；`test_m2_integration.py` 重命名为 `test_integration.py`。
- **T22** 补 `scheduler.py` 测试（cron 解析 + 到点触发，注入时钟）；`scan_library` payload 拼接统一为 `json.dumps`。
- **T23** 修复验收脚本：`verify_m1.py` 媒体目录改读 `VERIFY_MEDIA_DIR`（未设置跳过）、删除废弃键与过时参数；`verify_m3.py` 删除无效环境变量。

## P3 · 文档同步

- 设计方案：配置表按实际消费更新、`/api/videos/stats` 与 `/options` 入表、删除无效端点与幻影状态描述、step 词表对齐。
- README：更新测试数、`verify_m1.py` 用法、界面验证脚本说明。
- NAS 部署指南 / 快速启动清单：设置页分组数（无通知分组）、双入口键说明与本机验证脚本说明对齐。
- 本文件新增。
