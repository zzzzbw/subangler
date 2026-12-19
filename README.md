# subangler

以 **Subliminal（MIT）为内核**的字幕自动化下载整理工具：Web 管理、定时扫描、多源回退、可解释评分、配额记账、人工挑选、页面化配置。**系统固定为单中文：只处理、下载、展示中文字幕。**

设计原则：**复用内核的 scan / refine / score / save，不用 `download_best_subtitles()`**；配置、鉴权、Provider 适配、候选模型、Worker、决策日志与 Web UI 全部自建。架构、代码地图与各项规范见 **`docs/字幕工具详细设计方案.md`**。

## 功能一览

| 页面 | 能力 |
|---|---|
| **总览** | 视频总数、缺失中文字幕、覆盖率、可用字幕源统计；系统自检；字幕异常剧集快捷入口 |
| **媒体库** | 添加/编辑/删除媒体库；目录路径支持文件夹选择 + 手动编辑；每库独立设置扫盘时间（每天 / 每周 / 每小时 / 每 N 分钟）、扫描深度、排除规则（glob）、启停；支持**增量扫描**（复用已入库元数据、秒级完成）与**全量扫描**（二次确认后重解析全部视频）；扫描后可为缺字幕的新增/变更视频**自动创建下载任务** |
| **剧集** | 分页 + 模糊搜索；状态筛选（缺失字幕/已有字幕/内嵌已有/外挂已有/字幕异常）；中文字幕列区分「外挂/内嵌/缺」 |
| **任务中心** | 任务列表与详情；SSE 实时进度；决策日志按剧集分组展示（解释为什么没下到） |
| **候选挑选** | 分页 + 模糊搜索；按评分排序；安装选中候选；上传本地字幕落盘；忽略候选 |
| **字幕源** | 启停/优先级拖拽/健康熔断/配额；逐源凭证管理（配置、掩码显隐、明文测试）；逐源配额上限（请求/分钟，0 不限速）；连接测试与解除熔断；选片策略 |
| **设置** | 全部配置项页面化；敏感项加密/掩码/显隐；FlareSolverr 探测；配置导出；审计日志；改密；「外部对接」分组配置 NAS-TOOLS 2.9.1（ChineseSubFinder 兼容接口） |

**字幕状态**：`外挂已有`（旁有 .srt/.ass 文件）、`内嵌已有`（MediaInfo 探测到字幕轨）、`字幕异常`（自动下载彻底失败）、`已扫描`（未发现字幕）、`文件失联`（增量扫描时文件未出现，保留记录但拒绝下载）。覆盖判定口径：**外挂中文字幕文件或内嵌中文轨任一命中即视为已有中文字幕**（兼容繁体与粤语）。

**选片与限速**

- 字幕源顺序在字幕源页拖拽设置（存于 `providers.priority`）。
- 选片策略：`评分优先`（默认）取评分最高者；`排序优先`按源顺序取第一个达到最低评分的候选（同源内仍取最高分）。两种模式都必须满足 `providers.min_score`（默认 60），不达标的候选进入人工挑选。
- 配额上限支持「窗口内 N 次」（默认 60 秒窗口，ASSRT 默认 20）与自定义窗口两种写法，`0` 表示不限速；只控制请求频率，与熔断是两套机制：连续失败 3 次 → 冷却 120 分钟。
- **配额等待（仅自建源）**：配额用尽后进入「配额等待」并倒计时，到点自动恢复；超过单次 600 秒或同视频同源 2 次上限则记「配额未处理」，视频仍是缺字幕，可稍后手动重发。原生源不参与等待。

## 字幕源与凭证

| 源 | 语言 | 凭证配置键 | 说明 |
|---|---|---|---|
| ASSRT 伪射手 | 中/英 | `credentials.assrt_token` | 官方 API；按 `filelist` 单文件评分并精确下载对应集 |
| SubDL | 英/中 | `credentials.subdl_api_key` | 官方 API，免费额度 |
| Zimuku | 中 | `credentials.zimuku_cookies`（可选） | HTML 抓取 + 域名外置；可选 FlareSolverr；验证码转人工 |
| OpenSubtitles.com | 多语 | `credentials.opensubtitles_api_key`（+ 用户名/密码） | Subliminal 原生插件 |

原生 Subliminal 插件（addic7ed / gestdown / podnapisi 等）自动发现并列在看板。凭证 Fernet 加密存储，API 只返回掩码。

**NAS-TOOLS 2.9.1 兼容**：设置 → 外部对接 开启开关并生成 API Key 后，NAS-TOOLS 字幕插件选「ChineseSubFinder」并填入服务地址 `http://<NAS-IP>:8765` 与该 Key，整理完成的视频会自动推送给 sub-angler 下载中文字幕（查库 → 缺失则单文件扫描新增 → 拉取字幕，三层去重避免重复消耗配额）。设置页「外部对接」卡片底部显示「最近对接请求」（含被拒原因与映射后路径），便于排查路径配错。设计细节见 `docs/NAS-TOOLS对接调研与需求设计.md`。

## 代码地图

| 目录 | 内容 |
|---|---|
| `src/subangler/main.py` | FastAPI 装配、鉴权中间件、SPA 托管、`lifespan` 拉起 Worker 与 Scheduler 线程 |
| `src/subangler/config.py` | 配置中心 `ConfigStore`：`DEFAULTS` 注册表、加密、掩码、审计、限速默认表 |
| `src/subangler/auth.py` / `doctor.py` / `cli.py` | 鉴权；自检与 Provider 探测；`serve` / `doctor` 命令 |
| `src/subangler/core/` | `models.py` 表结构；`orchestrator.py` 下载编排；`provider_base.py` Provider 抽象与评分器；`quota.py` 记账/滑动窗口限速/配额等待/熔断；`subliminal_adapter.py` **唯一** Subliminal 调用点 |
| `src/subangler/providers/custom/` | `factory.py` + `assrt.py` / `subdl.py` / `zimuku.py` |
| `src/subangler/api/routes/` | `auth` `config` `libraries` `videos` `jobs` `candidates` `providers` `health` `csf_compat`（NAS-TOOLS 兼容接口 `POST /api/v1/add-job` 与设置页 `GET /api/compat/requests`） |
| `src/subangler/worker/` | `tasks.py` 扫描/下载任务实现；`runner.py` 消费任务；`scheduler.py` 定时扫描 |
| `web/src/` | `api.ts` 请求与 SSE；`components/ui.tsx` 通用组件与工具；`components/FolderPicker.tsx` / `LibraryFormFields.tsx`；`hooks/`；`pages/*.tsx` 七页 + 登录；`styles.css`；版本号由 `vite.config.ts` 注入 |
| `tests/` | pytest（离线）；`fixtures/` 各站响应快照 |
| `scripts/archive/` | 历史里程碑验收脚本 `verify_m0.sh` / `verify_m1.py` / `verify_m2.py` / `verify_m3.py`（现行回归用 pytest） |

关键约定：新增字幕源需登记的位置、配置项是否真正生效、决策日志 step 词表、视频状态词表，均在 `docs/字幕工具详细设计方案.md`；文档导航与「改 X 去哪」见 `docs/INDEX.md`。

## 本地开发

环境：Python ≥ 3.12、ffmpeg / ffprobe、libmediainfo；Node.js ≥ 20（仅构建前端时需要）。

```bash
python -m venv .venv && source .venv/Scripts/activate
pip install -e ".[dev]"                       # 国内可加清华源
cd web && npm install && npm run build && cd ..   # 构建前端到 src/subangler/static/（产物不进 git）
python -m subangler.doctor                   # 自检
python -m subangler.main                      # 启动，打开 http://127.0.0.1:8765；/docs 看 API
```

首次启动自动创建管理员，凭证来自环境变量 `ADMIN_USERNAME` / `ADMIN_PASSWORD`（之后请到设置页改密码）。完整环境变量清单见设计方案 §6.2。

前端开发：`cd web && npm run dev`（`/api` 代理到 `127.0.0.1:8765`）；`npm run build` 做类型检查并输出到 `../src/subangler/static`。lockfile 已锁定 registry.npmmirror.com。

## Docker 部署（NAS）

```bash
# NAS：复制 docker-compose.nas.yml，同目录创建 .env（ADMIN_PASSWORD / MEDIA_ROOT）
docker compose -f docker-compose.nas.yml up -d
```

访问 `http://<nas-ip>:8765`，在媒体库页添加目录（容器内 `/media/tvshows`），在字幕源页填写凭证。镜像由 GitHub Actions 构建 amd64 + arm64 并推送 Docker Hub `zzzzbw/subangler`。构建、发版与常见问题见 **`docs/NAS部署指南.md`**。

注意：**镜像以固定 UID/GID 1000 运行**；`config` 目录与媒体目录需对 UID 1000 可写。本地源码构建用根目录 `docker-compose.yml`（`build: .`）。公网暴露务必配反代 + HTTPS。

## 测试与验证

```bash
python -m pytest -q                 # 全部离线（含版本号/字幕源登记一致性守护）
cd web && npx tsc --noEmit && npm run build
```

- Provider 测试全部使用 `httpx.MockTransport` + `tests/fixtures/` 快照，无需真实网络或凭证。
- `web/ui_verify.mjs` 为 playwright-core 驱动的本机界面验证脚本（非 CI 一部分）；密码从 `UI_VERIFY_PASSWORD` 环境变量读取，不写入脚本。
- `scripts/archive/verify_m*.{sh,py}` 为历史里程碑验收脚本（M0–M3 时期），仅作存档，不再作为门禁。

## 文档

入口：**`docs/INDEX.md`**（活跃文档导航 + 「改 X 去哪」速查 + 归档分类）。

- `docs/字幕工具详细设计方案.md`：架构与代码地图、协作规则、Provider/配置/决策日志规范、配置项参考、API 清单
- `docs/NAS-TOOLS对接调研与需求设计.md`：NAS-TOOLS 2.9.1 对接设计（ChineseSubFinder 兼容接口、路径映射、查库与单文件入库、三层去重）
- `docs/NAS部署指南.md`：Docker Hub 凭证、Actions 构建触发、NAS 拉取部署、发版步骤与常见问题
- `docs/快速启动与验证清单.md`：启动步骤与当前功能验证清单
- `docs/自定义字幕源优化记录.md`：按源记录的优化变更日志与维护约定
- `docs/CHANGELOG.md`：按版本记录的变更
- `docs/archive/`：历史任务书、已实现方案与历史巡检/调研记录（只读存档）

## 许可与合规

项目代码 MIT。Subliminal MIT；unrar 独立许可；AGPL 项目仅借鉴设计不复制代码。字幕内容版权由用户自行负责，请遵守各字幕站服务条款。
