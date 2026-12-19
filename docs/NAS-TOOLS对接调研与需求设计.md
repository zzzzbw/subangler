# NAS-TOOLS 2.9.1 对接调研与需求设计

> 以 sub-angler 冒充 ChineseSubFinder 服务，接入 NAS-TOOLS 2.9.1 的字幕下载链路。
> 日期：2026-12-17。状态：**需求设计定稿 v0.3（§9 全部决策已确认），未实施**。
> v0.3 变化：用户确认 **D2–D6 全部取 A**——D2 被库规则排除的文件拒绝并记日志；D3 蓝光原盘先拒绝并提示（不做 BDMV 解析）；D4 做 `bridge_request` 表 + 设置页「最近对接请求」（M2）；D5 仅成功入队/重复提交时返回 `job_id`；D6 `job_id = str(Job.id)` 数字。
> v0.2 变化（按用户 2026-12-17 确认）：**只实现 `POST /api/v1/add-job` 一个接口**，不实现 job-status / change-job-status / 播放进度接口；主流程定为「调用后立刻查库 → 库里没有则扫描新增 → 拉取字幕」。

---

## 0. 结论速览

1. **NAS-TOOLS 2.9.1 与 ChineseSubFinder 的唯一集成点是一个 HTTP 接口**：文件整理完成后，`POST {host}/api/v1/add-job`，`Authorization: Bearer {api_key}`，JSON 体只有 5 个字段。NAS-TOOLS **不轮询任务状态、不读回执、不写字幕文件**，拿到 `job_id` 就记一条日志，字幕由被调用的服务自己落盘到视频同目录。
2. 所以 sub-angler 要做的不是「实现 ChineseSubFinder」，而是：**只实现这 1 个接口 + 行为对齐**（200 + JSON + `job_id`、文件不存在时的固定 message、重复提交的 `job is already in queue`）。`job-status`、`change-job-status`、播放进度接口都**不做**（NAS-TOOLS 2.9.1 根本不调用它们）。
3. NAS-TOOLS 传过来的是**整理后的目标媒体文件路径**（硬链接/复制/移动后的路径），经过可选的 `local_path → remote_path` 前缀替换、反斜杠转 `/`。sub-angler 必须把它映射到自己容器里的媒体库路径，并**按最长库根前缀匹配**。
4. **调用后的主流程**：立刻查自己的媒体库有没有这个视频——
   - **库里已有**（同路径行、指纹一致）：跳过扫描，直接进入「拉取字幕」；
   - **库里没有**（或指纹变了）：先做**单文件扫描新增**（只扫这一个文件：解析、入库、同目录外挂字幕对账、状态推导，复用增量扫描同一套规则），再「拉取字幕」。
   不等定时扫描（可能几小时后才跑）。查库 + 扫描新增都放在 `csf_add_job` 任务内，HTTP 请求只负责校验与入队。
5. 迁就上游的两个细节：
   - 上游只认 `HTTP 200 + 非空 body + 有 job_id`；**空 body 会被判成「目录缺失 nfo 元数据」**，非 200 一律记「调用 API 失败」。所以业务错误也要返回 `200 + JSON message`。
   - 上游从发请求到读响应只有 20 秒超时，add-job 必须**立即返回**（只做校验、路径映射、`stat`、入队），解析和下载交给 worker。
6. 建议新增：`/api/v1/add-job` 兼容路由（Bearer Key，独立于现有会话 Cookie 鉴权）、新任务类型 `csf_add_job`（查库 → 缺失则扫描新增 → 拉取字幕）、3 个配置项、设置页一个「外部对接」分组。MVP 不动现有扫描/下载/调度链路。

---

## 1. 背景、目标与范围

### 1.1 背景

- 用户现有部署：NAS-TOOLS 2.9.1 负责资源搜索、下载、整理（硬链接/复制到媒体库），字幕模块配置为「ChineseSubFinder」，文件整理完成后调用它下载中文字幕。
- ChineseSubFinder 上游停更、目录结构约束强（依赖 nfo/刮削与推荐目录结构）。sub-angler 已是可用的中文字幕自动化工具（扫描、多源回退、评分、配额、Web UI）。
- 目标：在 NAS-TOOLS 侧仍是「ChineseSubFinder」选项不动，只把服务器地址和 Api Key 换成 sub-angler，整理完的视频自动交给 sub-angler 下中文字幕。

### 1.2 目标

- **G1**：NAS-TOOLS 2.9.1 的「文件整理 → 通知下载字幕」链路能指向 sub-angler 并成功下到中文字幕（零改造 NAS-TOOLS）。
- **G2**：不要求该视频先被 sub-angler 扫描过；推送到达即可处理。
- **G3**：不破坏 sub-angler 现有任何功能（扫描、自动下载、配额、状态、UI）。

### 1.3 范围

| 在范围内 | 不在范围内 |
|---|---|
| `POST /api/v1/add-job`（**唯一实现的接口**） | `GET /api/v1/job-status`、`POST /api/v1/change-job-status`、`add-video-played-info` / `del-video-played-info`（NAS-TOOLS 2.9.1 不调用） |
| 调用后查库 → 库里没有则单文件扫描新增 → 拉取字幕 | ChineseSubFinder 的 Web UI、定时扫描、Emby/Jellyfin 库刷新 |
| 路径映射、三层去重 | NAS-TOOLS 侧任何代码修改 |
| Bearer Key 鉴权、3 个配置项、设置页「外部对接」分组 | 读取 nfo 元数据、movie/tv 分库（sub-angler 固定单中文，无类型概念） |
| | 多租户 / 多 key / 按来源限速（可后续加） |

---

## 2. 调研 A：NAS-TOOLS 2.9.1 如何调用 ChineseSubFinder

> 依据：GitHub 镜像 `Allenskoo856/nas-tools-2.9.1-1` @ `0989d935` 源码（与 Gitee 上多个 nas-tools 2.9.1 副本一致）。涉及文件只有 3 个：`app/subtitle.py`、`app/filetransfer.py`、`config/config.yaml`（及设置模板 `web/templates/setting/subtitle.html`）。

### 2.1 配置入口

`config/config.yaml`（285–300 行附近）：

```yaml
subtitle:
  # 下载渠道：opensubtitles、chinesesubfinder
  server: opensubtitles
  opensubtitles:
    enable: true
  # 配置ChineseSubFinder的服务器地址和API Key，API Key在ChineseSubFinder->配置中心->实验室->API Key处生成
  chinesesubfinder:
    host:            # IP地址和端口，不带 http 时自动补 http:// 并补尾部 /
    api_key:
    local_path:      # NASTOOL 媒体的映射路径
    remote_path:     # ChineseSubFinder 的媒体目录映射路径
```

Web 设置模板（`web/templates/setting/subtitle.html` 的 `#modal-chinesesubfinder`）字段与提示语：

| 字段 | 标签 | 提示语 | 占位示例 |
|---|---|---|---|
| `host` | 服务器地址 | 配置 IP 地址和端口，如为 https 则需要增加 `https://` 前缀 | `http://127.0.0.1:19035` |
| `api_key` | Api Key | 在 ChineseSubFinder → 配置中心 → 实验室 → API Key 处生成 | — |
| `local_path` | 本地路径 | NASTool 本地媒体库的路径，如为 Docker 安装则为映射路径，如 NASTool 与 ChineseSubFinder 的媒体目录路径一致则不用配置 | — |
| `remote_path` | 远程路径 | ChineseSubFinder 的媒体目录映射路径，会用此路径替换掉本地路径后传递给 ChineseSubFinder 下载字幕，一致则不用配置 | — |

`app/subtitle.py::init_config()` 读取：`host` 无 `http` 前缀则补 `http://`，无尾部 `/` 则补 `/`；`api_key / local_path / remote_path` 原样读取。

### 2.2 触发时机与调用链

```
app/filetransfer.py  （文件转移/整理）
  ├─ 每个识别成功的媒体构造 subtitle_item（约 724 行）
  ├─ 整理循环结束后：
  │    if download_subtitle_items:
  │        start_thread(Subtitle().download_subtitle, (download_subtitle_items,))   （约 787 行）
  └─ Subtitle().download_subtitle(items)                     app/subtitle.py
       ├─ server == "opensubtitles"   → __download_opensubtitles
       └─ server == "chinesesubfinder" → __download_chinesesubfinder   （约 181 行）
```

`subtitle_item` 的构造（filetransfer）：

```python
subtitle_item = {
    "type": media.type,                         # MediaType.MOVIE / TV
    "file": ret_file_path,                      # 整理后的目标文件路径（硬链接/复制/移动后）
    "file_ext": os.path.splitext(file_item)[-1],# 源文件扩展名（含点）
    "name": media.en_name if media.en_name else media.cn_name,
    "title": media.title,
    "year": media.year,
    "season": media.begin_season,
    "episode": media.begin_episode,
    "bluray": True if bluray_disk_dir else False,
    "imdbid": media.imdb_id,
}
```

要点：

- **触发条件是「整理完成」**（一个整理批次结束后一次提交一批），不是下载完成，也不是定时任务。
- 只对识别成功的媒体构造；`imdbid/title/name/year/season/episode` 虽然也传进了 `Subtitle`，但 **ChineseSubFinder 分支完全不使用**。
- 不检查视频是否已有字幕；同一文件每次重新整理都会再次推送。
- 手动「下载字幕」入口（`web/action.py::__download_subtitle`）**硬编码 `server="opensubtitles"`**，不走这里；本项目只涉及自动链路。
- `download_subtitle` 在子线程里跑，调用方不看返回值。

### 2.3 实际发出的 HTTP 请求

`app/subtitle.py::__download_chinesesubfinder` 逐行逻辑：

```python
if not self._host or not self._api_key:
    return False, "未配置ChineseSubFinder"
req_url = "%sapi/v1/add-job" % self._host

for item in items:
    if not item.get("name") or not item.get("file"):
        continue
    if item.get("bluray"):
        file_path = "%s.mp4" % item.get("file")                    # 伪造蓝光 .mp4 路径
    else:
        if os.path.splitext(item.get("file"))[-1] != item.get("file_ext"):
            file_path = "%s%s" % (item.get("file"), item.get("file_ext"))
        else:
            file_path = item.get("file")
    if self._local_path and self._remote_path and file_path.startswith(self._local_path):
        file_path = file_path.replace(self._local_path, self._remote_path).replace('\\', '/')
    if file_path not in notify_items:                              # 同一批内去重（按路径）
        notify_items.append(file_path)
        params = {
            "video_type": 0 if item.get("type") == MediaType.MOVIE else 1,
            "physical_video_file_full_path": file_path,
            "task_priority_level": 3,
            "media_server_inside_video_id": "",
            "is_bluray": item.get("bluray"),
        }
        res = RequestUtils(headers={"Authorization": "Bearer %s" % self._api_key}).post(req_url, json=params)
        ...
```

**请求形状**：

```
POST {host}api/v1/add-job
Authorization: Bearer {api_key}
Content-Type: application/json

{
  "video_type": 0,                                  // 0=电影 1=剧集
  "physical_video_file_full_path": "...",           // 见下方路径规则
  "task_priority_level": 3,
  "media_server_inside_video_id": "",
  "is_bluray": false
}
```

**路径处理规则（按发生顺序）**：

| # | 规则 | 说明 |
|---|---|---|
| 1 | 蓝光时 `file + ".mp4"` | `is_bluray=true` 时路径是一个**不存在的** `.mp4` 伪造路径，`file` 本身是蓝光目录路径 |
| 2 | 扩展名不一致时补 `file_ext` | `splitext(file)[-1] != file_ext` → `file + file_ext`；正常硬链接/移动后两者一致，不触发 |
| 3 | `local_path → remote_path` 替换 | **仅当两者都配置且 `file_path.startswith(local_path)`** 才做；只做一次 `str.replace`（非前缀锚定，见 §8 风险） |
| 4 | 反斜杠转 `/` | **只在规则 3 触发时**才对整体做 `.replace('\\','/')`；未配置映射时 Windows 路径可能以反斜杠发来 → sub-angler 必须无条件规范化 |

**超时**：`app/utils/http_utils.py` 的 `RequestUtils._timeout = 20` 秒。

### 2.4 响应判定与 NAS-TOOLS 侧日志

| 上游返回 | NAS-TOOLS 行为 | 日志 / 结果 |
|---|---|---|
| HTTP 200，body 非空，JSON 含 `job_id` | 成功 | info `【Subtitle】ChineseSubFinder任务添加成功：{job_id}` |
| HTTP 200，body 非空，无 `job_id` | 失败 | warn `【Subtitle】ChineseSubFinder下载字幕出错：{message}` |
| HTTP 200，**body 为空** | 失败（上游对 CSF 的「缺 nfo」经验判断） | error `【Subtitle】{file_path} 目录缺失nfo元数据` |
| 非 200 / 无法连接 | 失败 | error `【Subtitle】调用ChineseSubFinder API失败！` / `【Subtitle】连接ChineseSubFinder出错：{exc}` |
| 未配置 host 或 api_key | 不发请求 | 返回 `(False, "未配置ChineseSubFinder")` |

> `message` 字段内容 NAS-TOOLS 只是原样拼进日志，**不做任何枚举匹配**，所以 sub-angler 可以在 `message` 里写更可读的中文，只需保留两个「协议固定串」：`job is already in queue` 与 `physical video file not found`（见 §5.3）。

### 2.5 上游已知缺陷（不影响我们，但要知道边界）

- `__download_chinesesubfinder` 里 `success` 变量**从未被赋值 True**（只有 opensubtitles 分支有 `success = True`），所以它恒返回 `(False, ret_msg)`。因为自动链路是线程、不看返回值，无实际影响；只有手动入口看返回值，但手动入口固定 opensubtitles。
- 不调用 `job-status` / `change-job-status` / `add-video-played-info` —— 全仓 grep `chinesesubfinder` 只有 3 个文件，`add-job` 是唯一被调用的 CSF 接口。
- 无重试；跨批次不去重；`notify_items` 只做同批次同路径去重。
- 设置保存时不会校验 host/api_key 连通性（没有「测试连接」）。

### 2.6 兼容性结论

| NAS-TOOLS 2.9.1 对「ChineseSubFinder」的依赖 | 对 sub-angler 的要求 |
|---|---|
| `POST /api/v1/add-job` | 必须实现，路径一字不差 |
| `Authorization: Bearer` | 必须支持（与现有 Cookie 会话并存的第二套鉴权） |
| 200 + 非空 JSON + `job_id` | 成功路径必须这样返回；**不能返回 204/空 body** |
| 业务失败用 200 + `message` | 文件不存在/不在库等业务错误也走 200 JSON |
| 路径是 NAS-TOOLS 口径 | 必须可映射到 sub-angler 容器路径 |
| 20 秒内返回 | 接口只做轻量校验并入队，不做解析/下载 |

---

## 3. 调研 B：ChineseSubFinder API v1（协议参照）

> 依据：ChineseSubFinder 仓库 `docs` 分支 `DesignFile/ApiKey设计/ApiKey设计.md`。前缀 `/api/v1`，鉴权头 `Authorization: Bearer <API KEY>`（Web：配置中心 → 实验室 → API Key 生成）。

| 接口 | 方法 | 入参 | 返回 | NAS-TOOLS 2.9.1 是否调用 |
|---|---|---|---|---|
| `/api/v1/add-job` | POST | `video_type`(0 电影/1 剧集)、`physical_video_file_full_path`、`task_priority_level`(5 普通/3 插队/0 一次性)、`media_server_inside_video_id`、`is_bluray` | `{job_id, message:"ok"}`；重复 `{job_id, message:"job is already in queue"}`；文件不存在 `{message:"physical video file not found"}` | ✅ 唯一调用 |
| `/api/v1/job-status` | GET | `?job_id=` | `{job_id, job_status, message:"ok"}`；`job not found`；`job_id is empty` | ❌ |
| `/api/v1/change-job-status` | POST | `{id, task_priority: high\|middle\|low, job_status: 0\|5}` | `{message:"ok"}` / `{message:"update job status failed"}` | ❌ |
| `/api/v1/add-video-played-info` | POST | `{physical_video_file_full_path, sub_name}` | `{message:"ok"}` / `physical video file not found` / `sub file not found` | ❌ |
| `/api/v1/del-video-played-info` | DELETE | `{physical_video_file_full_path}` | `{message:"ok"}` | ❌ |

`job_status` 枚举：`0 Waiting`、`1 Committed`、`2 Failed`、`3 Done`、`4 Downloading`、`5 Ignore`。

通用错误码：`401` API KEY 不对、`404` 请求内容不存在、`400` 参数验证错误（`{message: ...}`）、`500` 其他异常。

---

## 4. 现状与差距（sub-angler）

| 维度 | sub-angler 现状 | 桥接要求 | 改造点 |
|---|---|---|---|
| API 鉴权 | `main.py::auth_gate` 中间件对**所有 `/api/*`** 校验 `subangler_session` Cookie；各路由另有 `Depends(require_user)` | `/api/v1/*` 要无会话、Bearer 鉴权 | 中间件放行 `/api/v1/` 前缀；新路由自带 Bearer 依赖 |
| 任务类型 | `Job.type` 只有 `scan_library` / `download_batch`；`WorkerRunner._execute` 未知类型 → `FAILED UNKNOWN_JOB_TYPE` | 外部触发的「入库 + 下载」任务 | 新 type `csf_add_job` + runner 一个分支 |
| 入库方式 | 只有整库扫描 `run_scan_library`（`walk_once` 全库遍历） | 查库 + 缺失时单文件扫描新增 | 新增单文件 ingest（先查库，复用解析、指纹、状态推导、R1 对账规则） |
| 路径 | 库根是 sub-angler 容器内路径；扫描产出路径由 `walk_once` 生成 | 收到的是 NAS-TOOLS 容器口径的路径 | 规范化 + 可选前缀映射 + 最长库根匹配 |
| 状态推导 | `_derive_status()`（外挂 > 内嵌 > 缺字幕） | 已有中文字幕时不重复下载 | 复用 |
| 下载执行 | `run_download_batch(ctx, video_ids, languages, job_id, progress)` | 单视频下载 | 直接复用（传 1 个 id） |
| 去重 | 扫描自动下载用 `Job.idempotency_key = scan-auto-download:{job_id}`；下载 API 只拦 `missing` | 跨来源（桥接 / 扫描自动下载）不能重复消耗配额 | 执行前检查活动 `download_batch`；入队前检查活动 `csf_add_job` |
| 配置 | `config.py::DEFAULTS` + `ConfigStore`（secret 加密、掩码、审计） | 开关、Key、路径映射 | 3 个新 key |
| 设置页 | `Settings.tsx` 的 `GROUPS` 按前缀分组 | 需要一个对接分组 | 新增 `compat` 组 + 说明卡片 |
| 视频类型/nfo | 无 movie/tv 字段、不读 nfo | NAS-TOOLS 传 `video_type`、生成 nfo | **不消费**，仅记录 |
| 端口 | 单端口 8765（`SUBANGLER_PORT`） | NAS-TOOLS 填 `http://<ip>:8765` | 无需改 |

---

## 5. 需求设计

### 5.1 目标与非目标

**目标**：见 §1.2。**非目标**：不实现 CSF 的 Web 界面与目录扫描；不解析 nfo/IMDB（sub-angler 用文件名解析，`video_type` 仅记录）；不做多 Key / 按来源限速（P3）。

### 5.2 总体流程

```
NAS-TOOLS 整理完成（app/filetransfer.py）
  │  POST /api/v1/add-job  (Bearer)
  ▼
FastAPI 路由 csf_compat.py（会话中间件放行 /api/v1/）
  ├─ 开关未开 / key 未配 / key 不匹配 ─────────→ 401 {"message":"unauthorized"}
  ├─ 参数校验失败 ────────────────────────────→ 400 {"message": "..."}
  ├─ 路径规范化 + path_map + 蓝光解析
  ├─ 文件不存在 ──────────────────────────────→ 200 {"message":"physical video file not found", "detail": "..."}
  ├─ 不在任何媒体库根下 / 被排除规则排除 ──────→ 200 {"message":"path is not under any media library" | "...excluded...", "detail": "..."}
  ├─ 同路径已有 PENDING/RUNNING 的 csf_add_job → 200 {"job_id": 已有id, "message":"job is already in queue"}
  └─ 新建 Job(type=csf_add_job) ───────────────→ 200 {"job_id": "<id>", "message":"ok"}

Worker（单线程，FIFO）  run_csf_add_job
  ├─ ① 查库：按「library_id + 规范化路径」查 video 表（step csf_lookup）
  │    ├─ 命中且指纹一致 → 复用，不解析
  │    └─ 未命中 / 指纹变化 / 行状态 missing → ② 扫描新增（step bridge_ingest）：
  │         只扫这一个文件（解析、写 Video 与指纹、R1 同目录外挂字幕对账、状态推导）
  ├─ video.status 已是有字幕 → SUCCESS，step csf_skip_existing
  ├─ 已有 PENDING/RUNNING download_batch 含此 video_id → SUCCESS，step csf_skip_queued
  └─ ③ 拉取字幕：run_download_batch([video_id], ["zh"], job_id=job_id) → 状态由它写
```

### 5.3 接口契约

#### 5.3.1 `POST /api/v1/add-job`（P0，必需）

请求体（字段名与 CSF 完全一致；多余字段忽略；类型宽松以兼容上游）：

| 字段 | 类型 | 上游实际值 | sub-angler 处理 |
|---|---|---|---|
| `video_type` | int | `0` 或 `1` | 仅入 payload，不参与逻辑；缺省按 `0` |
| `physical_video_file_full_path` | str | 整理后的目标路径（可能已被 `local_path→remote_path` 替换） | 必填；空/缺失 → 400 |
| `task_priority_level` | int | 固定 `3` | 仅入 payload（worker 单线程不插队，见 §7 风险） |
| `media_server_inside_video_id` | str | 固定 `""` | 忽略（不刷新 Emby） |
| `is_bluray` | bool \| null | `true/false`/可能 `null` | 仅用于 `.mp4` 伪路径解析（见 §5.4） |

响应（`Content-Type: application/json`，**永远有 body**）：

| HTTP | 条件 | body |
|---|---|---|
| 200 | 入队成功 | `{"job_id": "<内部 Job.id 字符串>", "message": "ok"}` |
| 200 | 同路径已有活动 `csf_add_job` | `{"job_id": "<已有 id>", "message": "job is already in queue"}` |
| 200 | 文件不存在（含未映射到本地） | `{"message": "physical video file not found", "detail": "<映射后路径>"}` |
| 200 | 文件存在但不在任何媒体库根下 | `{"message": "path is not under any media library", "detail": "<路径>"}` |
| 200 | 命中媒体库但被该库 `exclude_patterns` / `scan_depth` 排除 | `{"message": "path is excluded by library rules", "detail": "<库名>"}` |
| 400 | `physical_video_file_full_path` 为空/缺失 | `{"message": "physical_video_file_full_path is empty"}` |
| 401 | 开关未启用、未配置 key、或 `Authorization` 缺失/不匹配 | `{"message": "unauthorized"}` |
| 500 | 未预期异常 | `{"message": "<异常摘要>"}` |

约定：

- `job_id` 直接取内部 `Job.id` 的字符串形式（NAS-TOOLS 只当日志标识、不解析格式；不提供查询接口）。
- 两个 CSF 协议串保持英文原样：`job is already in queue`、`physical video file not found`；其余 message 用中文/英文可读文案，能帮用户在 NAS-TOOLS 日志里看懂原因。
- NAS-TOOLS 只在 `job_id` 存在时记成功日志；失败时把 `message` 拼在 `ChineseSubFinder下载字幕出错：` 后面。
- **不要返回 200 空 body**（会被判成「目录缺失 nfo 元数据」）。

示例：

```bash
curl -X POST http://192.168.1.10:8765/api/v1/add-job \
  -H "Authorization: Bearer <compat.csuf_api_key>" \
  -H "Content-Type: application/json" \
  -d '{"video_type":1,"physical_video_file_full_path":"/media/tvshows/某剧/Season 1/某剧 S01E01.mkv","task_priority_level":3,"media_server_inside_video_id":"","is_bluray":false}'
# → {"job_id":"37","message":"ok"}
```

#### 5.3.2 不实现的接口（全部 404）

本设计**只实现 `add-job` 一个接口**。以下 CSF 协议接口都不建路由，访问即 404：

| 接口 | 说明 |
|---|---|
| `GET /api/v1/job-status` | NAS-TOOLS 2.9.1 不调用；失败原因在 sub-angler 任务中心 / 请求日志里查 |
| `POST /api/v1/change-job-status` | 同上 |
| `POST /api/v1/add-video-played-info` / `del-video-played-info` | 同上 |

若未来有其他客户端调用，404 已足够表达「不支持」。

### 5.4 路径解析与映射规则

按顺序执行（**入队时做一遍用于存在性与归属判断；落进 payload 的是规范化后的本机路径，worker 直接使用**）：

1. `raw = physical_video_file_full_path.strip()`；空 → 400。
2. 分隔符统一：`\` → `/`（上游未配映射时可能带反斜杠）。
3. `path_map` 前缀替换：配置为 `[{"from": "...", "to": "..."}]`，按顺序取**最长**的 `from`，且必须落在路径边界（`from` 后是 `/` 或结尾，避免 `/media/tv` 误命中 `/media/tvshows`）；只替换一次。
4. `os.path.normpath` 折叠 `//`、`..`；**不 `realpath`/不解析符号链接**（硬链接/软链接目录保持 NAS-TOOLS 看到的别名，库根比较用同一种规范化）。
5. 蓝光：`is_bluray=true` 且路径以 `.mp4` 结尾、且该文件不存在、而 `path[:-4]` 是目录 → 识别为蓝光目录。**MVP：返回 200 `{"message": "bluray directory is not supported yet", "detail": ...}`**（见 §9 D3）；M3 再支持「取 `BDMV/STREAM` 下最大视频」。
6. 存在性：`os.path.isfile(local_path)`；不成立 → 200 `physical video file not found`。
7. 媒体库归属：每个库的 `root_path` 同样规范化后做前缀匹配（边界 `/`），多个命中取**最长根**；库匹配后再按该库规则检查：路径落在 `exclude_patterns` 或超出 `scan_depth` → 200 `path is excluded by library rules`（不入库、不改库统计，避免绕过库规则）。
8. 小写/大小写：Linux 容器路径区分大小写，不做 `normcase` 模糊匹配；Windows 开发环境用 `os.path.normcase` 比较库根即可（与现有扫描一致即可）。

补充：

- 没有配置 `path_map` 且路径不在任何库根下时，`detail` 里给出原始路径与提示：检查 NAS-TOOLS 的「本地路径/远程路径」或 sub-angler 的映射配置。这是最常见的配置错误，必须一眼能定位（配合 §5.11 的请求日志）。
- 推荐部署方式：**NAS-TOOLS 与 sub-angler 挂载同一套媒体路径**（两者都看到 `/media/...`），两边都不用配映射；若路径不同，**优先在 NAS-TOOLS 侧配「本地路径 → 远程路径」**（上游文档的原设计），sub-angler 的 `path_map` 作为兜底/二次校正。

### 5.5 查库与单文件扫描新增（ingest）

目的：NAS-TOOLS 推送到达后**立刻确认自己的媒体库里有没有这个视频**；没有（或已变化）就只扫这一个文件把它新增进库，然后才拉字幕——不等定时扫描，也不触发整库扫描。复用扫描的同一套规则（见 `docs/archive/design/增量扫描方案.md` §4/§5/§6）：

第一步（`csf_lookup`）：按 `library_id + 规范化路径` 查 `video` 表。

| 库内现状 | 行为 |
|---|---|
| 没有该 `path` 的行 | **扫描新增**：解析（`orchestrator.scan_videos(root, [path])` + refine）→ 写 `Video`（标题/年份/季集/哈希/内嵌语言/fps/指纹 `mtime_ns, file_size, REFINE_VERSION`）→ R1 同目录外挂字幕对账 → `_derive_status` 推导状态；决策日志 step `bridge_ingest` |
| 有行且指纹三项一致（`mtime_ns,file_size,refine_ver`） | 不解析，复用；直接进入「拉字幕」判断（外挂字幕对账仍按当前目录补做，防止推送前刚放进外挂字幕） |
| 有行且指纹变化 | 重新解析、更新、重置状态（等同扫描的 `changed`） |
| 有行且 `status == "missing"` | 文件回来了：按上面两种情况之一处理后按推导恢复状态（不得停留在 `missing`） |
| 解析失败（`parse_error` 或 `duration` 为空） | 不写指纹（下轮可重试）；任务 `FAILED`，`error_code="PARSE_FAILED"`，`error_message` 带原因 |
| 解析期间文件又被改写（re-stat 指纹与遍历时不一致） | 重试一次；仍不一致 → `FAILED`，`error_code="FILE_UNSTABLE"` |

约束：

- 复用 `run_scan_library` 的短事务读 → 无会话解析 → 单写事务写；**不写 `last_scan_at / last_scan_json`**（库卡片摘要只反映真正的库扫描）。
- 与调度扫描、手动扫描共用同一个 worker 队列（单线程）→ 天然串行，不会并发写同一行。
- 实现上建议在 `tasks.py` 抽 `ingest_single_video(ctx, library, path, job_id) -> Video`（内部先查库，再按需扫描新增），复用 `_derive_status`、`match_sibling_subtitles`、`walk_once` 的排除/深度判断；不要复制一份新的解析逻辑。
- ingest 是幂等的：同一文件第二次推送（NAS-TOOLS 重新整理）`csf_lookup` 命中且指纹一致，直接复用。

### 5.6 下载执行与去重

- 查库与扫描新增完成后，`video.status == "scanned"`（缺中文字幕）才拉字幕：调用现成的 `run_download_batch(ctx, [video.id], ["zh"], job_id=job_id, progress=progress)`，**同一个 job id** 完成下载并写终态与决策日志；不另建 `download_batch` 任务。
- 字幕落盘沿用 Subliminal `save_subtitles` 规则：实测命名为 `<视频主文件名>.zh.srt`（如 `某剧 S01E01.zh.srt`），落在视频同目录，Emby/Jellyfin 作为外挂中文字幕自动识别（与 sub-angler 现有的手动/自动下载完全一致）。
- **三层去重**（防止重复消耗字幕源配额）：

| 层 | 时机 | 规则 | 结果 |
|---|---|---|---|
| ① 入队 | add-job 请求 | 同规范化路径存在 `PENDING/RUNNING` 的 `csf_add_job` | 返回已有 `job_id` + `job is already in queue` |
| ② 执行 | ingest 之后 | `video.status` 为 `has_subtitle` 或 `embedded_subtitle`（已有外挂/内嵌中文） | 不下载，`SUCCESS`，step `csf_skip_existing` |
| ③ 执行 | 下载之前 | 存在 `PENDING/RUNNING` 的 `download_batch`，其 `video_ids` 含该 `video.id`（扫描后自动下载或手动批量） | 不下载，`SUCCESS`，step `csf_skip_queued` |

- ② 的判定以 ingest 推导后的状态为准（`skip_existing` 开关语义与扫描一致：内嵌中文在 `output.skip_existing=false` 时仍会触发下载）。
- 桥接任务本身**不再**创建「扫描后自动下载」任务（避免自己触发自己）。

### 5.7 任务模型与状态

- 新任务类型：`Job.type = "csf_add_job"`。
- `payload_json`：

```json
{
  "path": "/media/tvshows/某剧/Season 1/某剧 S01E01.mkv",
  "raw_path": "/mnt/disk4/Medias/tv/某剧/Season 1/某剧 S01E01.mkv",
  "video_type": 1,
  "is_bluray": false,
  "priority": 3,
  "source": "nastools"
}
```

- `WorkerRunner._execute` 新增分支：

```python
elif job_type == "csf_add_job":
    run_csf_add_job(self.ctx, payload, job_id, progress)
```

- 任务终态沿用 `SUCCESS / PARTIAL / FAILED`；护栏/业务失败用 `error_code` 区分（`PATH_NOT_IN_LIBRARY`、`PARSE_FAILED`、`FILE_UNSTABLE` 等），runner 现有的 `error_code=getattr(exc,"error_code",None) or "EXCEPTION"` 已能把自定义异常码落库。
- 任务中心（`web/src/pages/Jobs.tsx:159`）的 `type` 文案增加：`csf_add_job` → 「NAS-TOOLS 推送」。
- 决策日志 step 词表新增（按项目约定：前后端与 `docs/字幕工具详细设计方案.md` §7.3 同步）：

| step | 含义 |
|---|---|
| `csf_lookup` | 查库：命中复用 / 未命中转扫描新增 |
| `bridge_ingest` | 单文件扫描新增（解析/入库/状态推导） |
| `csf_skip_existing` | 已有中文字幕，跳过下载 |
| `csf_skip_queued` | 已有下载任务在队，跳过 |
| `csf_not_found` / `csf_not_in_library` / `csf_excluded` | 请求被拒（无 job 时写 `bridge_request` 表，见 §5.11） |

### 5.8 鉴权与安全

- 配置 `compat.csuf_api_key`（`secret=True`，`ConfigStore` 加密存储、列表掩码、`/api/config/reveal` 显示明文）。
- 校验：请求头 `Authorization: Bearer <key>`；用 `secrets.compare_digest` 比较；开关 `compat.csuf_enabled` 为假或 key 为空 → 一律 401（`{"message": "unauthorized"}`）。
- 中间件：`main.py::auth_gate` 对 `path.startswith("/api/v1/")` **跳过会话 Cookie 校验**，由新路由的依赖 `require_bridge_key` 做 Bearer 校验；其余 `/api/*` 不变。注意 `/api/v1/` 与 sub-angler 现有 `/api/...` 无重叠。
- 日志不回显 `Authorization`；请求日志只记路径与结果。
- Key 生成：设置页「随机生成」用浏览器 `crypto.getRandomValues(32)` → base64url（≥40 字符）；也允许粘贴已有 key（便于从别的工具迁移）。轮换 = 重新生成并保存，旧 key 立即失效。
- 默认关闭：不开启开关时 `/api/v1/*` 返回 401，不暴露任何能力。
- （可选，M2）按来源 IP 限速：同 IP 每分钟 60 次，超出 429（CSF 无此码，NAS-TOOLS 记失败日志）。

### 5.9 配置项（`src/subangler/config.py` 的 `DEFAULTS`）

| key | 类型 | secret | 默认 | 说明 |
|---|---|---|---|---|
| `compat.csuf_enabled` | bool | 否 | `False` | 启用 ChineseSubFinder 兼容接口（供 NAS-TOOLS 2.9.1 调用） |
| `compat.csuf_api_key` | str | **是** | `""` | 兼容接口的 Bearer API Key（在设置页生成） |
| `compat.csuf_path_map` | json | 否 | `[]` | 路径前缀映射 `[{"from": "NAS-TOOLS 传入前缀", "to": "本机前缀"}]`，按最长前缀匹配 |

> 命名沿用现有 `<分组>.<键>` 风格；`compat.` 是新的前缀分组。`AUDIT_KEY_LABELS`（`Settings.tsx`）补这三项的中文名。

### 5.10 设置页 UI

- `web/src/pages/Settings.tsx` 的 `GROUPS` 增加：`{ key: 'compat', label: '外部对接', icon: '🔌', match: (k) => k.startsWith('compat.') }`。
- 该分组在通用配置项（开关、API Key、路径映射 JSON）之上，加一张**对接说明卡片**：
  - 状态行：已启用 / 未启用；服务地址 `http://<当前访问地址>:8765`（按 `window.location.origin` 拼接，复制按钮）。
  - 「随机生成 API Key」按钮：填入输入框，保存后生效；已配置时显示掩码 + 现成的「显示/隐藏」。
  - NAS-TOOLS 侧配置步骤（编号列表）：设置 → 字幕 → 选 ChineseSubFinder → 服务器地址填上面地址、Api Key 粘贴生成的 key → 保存；容器路径一致时「本地路径/远程路径」留空；不一致时填 NAS-TOOLS 与 sub-angler 的路径前缀。
  - 路径映射说明 + 示例：`[{"from":"/mnt/disk4/Medias/tv","to":"/media/tvshows"}]`。
- 「最近对接请求」列表（可选，M2，见 §5.11）：时间、结果、原始路径、对应任务 id。
- 审计标签：`compat.csuf_enabled` → 「兼容接口开关」、`compat.csuf_api_key` → 「兼容接口 API Key」、`compat.csuf_path_map` → 「兼容接口路径映射」。

### 5.11 可观测性

- 任务中心：`csf_add_job` 任务可见（类型「NAS-TOOLS 推送」），决策日志 `csf_lookup / bridge_ingest / csf_skip_existing / csf_skip_queued` 搭配现有下载步骤可解释「查库命中没有、有没有扫描新增、下没下到、为什么」。
- 「最近对接请求」（可选，M2）：新增表，记录**所有** add-job 请求（含被拒的），设置页展示最近 20 条：

```python
class BridgeRequest(Base):
    __tablename__ = "bridge_request"
    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    raw_path = Column(String(1024), nullable=False, default="")
    resolved_path = Column(String(1024), nullable=False, default="")
    video_type = Column(Integer, nullable=True)
    is_bluray = Column(Boolean, nullable=False, default=False)
    result = Column(String(32), nullable=False)     # queued | deduplicated | not_found | not_in_library | excluded | bad_request | unauthorized
    message = Column(Text, nullable=True)
    job_id = Column(Integer, ForeignKey("job.id"), nullable=True)
```

  插入后保留最近 200 条（`DELETE WHERE id NOT IN (SELECT id ORDER BY id DESC LIMIT 200)`）。新表由 `Base.metadata.create_all` 自动创建，不需要 `ensure_schema` 加列。

### 5.12 边界与失败处理

| 场景 | 期望行为 |
|---|---|
| `compat.csuf_enabled` 关闭 | 401，不建任务，不写业务日志（可写一条 unauthorized 请求日志） |
| Key 错误/缺失 | 401；请求日志 result=unauthorized |
| `physical_video_file_full_path` 为空 | 400，`physical_video_file_full_path is empty` |
| 上游把 `is_bluray` 传成 `null` | 视为 false，不报 422（路由用宽松的 `bool | None = False`） |
| 路径带反斜杠 / 重复斜杠 / `..` | 规范化后处理 |
| 路径指向符号链接/硬链接 | 按原路径入库（不 resolve），文案与库统计用同一路径字符串 |
| 路径就是库根本身或目录 | 不是文件 → `physical video file not found` |
| 路径不在任何库根下 | 200 `path is not under any media library`，`detail` 给映射后路径 |
| 路径被库 `exclude_patterns` 排除 / 超过 `scan_depth` | 200 `path is excluded by library rules`，不入库 |
| 蓝光伪 `.mp4` 路径 | MVP：200 `bluray directory is not supported yet`；M3：解析 BDMV 目录取主视频 |
| 同一文件短时间重复推送，前一个还在排队/执行 | 返回同一 `job_id` + `job is already in queue` |
| 同一文件再次推送，前一个已完成 | 新建 job；ingest 复用指纹；若已有中文则 `csf_skip_existing` 直接 SUCCESS |
| 视频已被扫描入库且有中文字幕 | 不下载，SUCCESS |
| 视频已被扫描入库、`status=missing`、文件实际已恢复 | ingest 恢复状态并继续下载 |
| 视频内嵌中文轨且 `output.skip_existing=true` | 不下载，SUCCESS（`embedded_subtitle`） |
| 扫描自动下载任务与桥接任务同时排队 | 后执行者命中 `csf_skip_queued` 或 ②，不重复消耗配额 |
| 文件刚写完正在变（mtime/size 在动） | 复查不一致 → 重试一次；仍不稳 → `FAILED FILE_UNSTABLE` |
| 解析失败（损坏/不支持格式） | `FAILED PARSE_FAILED`，不写指纹，原因入 `error_message` |
| 下载源全部失败 / 无候选 | 沿用 `run_download_batch`：`FAILED`（或 `PARTIAL/QUOTA_PENDING`），决策日志可解释 |
| worker 正在跑长任务（如全量扫描十几分钟） | 桥接任务排队等待；NAS-TOOLS 已拿到 `job_id`，不感知延迟。M3 再考虑优先级 |
| NAS-TOOLS 未配 host 映射且容器路径不同（配错） | 请求落 `bridge_request` 表，result=not_found，`detail` 给实际收到的路径；设置页可见 |
| 直接访问 `/api/v1/add-job` 用浏览器 GET | 405（FastAPI 自动），不影响 |

---

## 6. 验收与测试矩阵

接口与单元测试（新增 `tests/test_csf_compat.py`；沿用项目的 `tmp_path` 真实目录 + mock `orchestrator` 风格）：

| # | 用例 | 期望 |
|---|---|---|
| T1 | 开关关闭 / 缺 key / 错 key / 无 Authorization 头 | 401，无 Job 行 |
| T2 | 正确 key + 文件存在且在库根内 | 200 `{job_id, "ok"}`；Job 行 `type="csf_add_job"`、PENDING、payload 含规范化路径与 source |
| T3 | `physical_video_file_full_path` 缺失或空串 | 400 |
| T4 | 文件不存在 | 200 `physical video file not found`，无 Job，应用日志有记录（M2 起落 `bridge_request` result=not_found） |
| T5 | 文件存在但不在任何库根下 | 200 `path is not under any media library`，无 Job（M2 起落 `bridge_request` result=not_in_library） |
| T6 | 路径带反斜杠 + 重复斜杠 | 规范化后命中库与文件 |
| T7 | `path_map` 最长前缀替换（含 `/media/tv` 不应命中 `/media/tvshows`） | 映射正确 |
| T8 | 路径被 `exclude_patterns` 排除 / 超出 `scan_depth` | 200 `path is excluded by library rules`，无 Job、不建 Video |
| T9 | 同路径已有 PENDING 的 `csf_add_job` | 返回同一 job_id + `job is already in queue`，不新建 |
| T10 | `is_bluray=true` 且伪 `.mp4` 不存在、`path[:-4]` 是目录 | 200 `bluray directory is not supported yet`（MVP）；M3 解析成主视频 |
| T11 | 执行 `run_csf_add_job`：库内无此视频 | 查库未命中 → 单文件扫描新增建 Video 行（指纹完整、状态 `scanned`）→ 下载被调用一次，Job SUCCESS；有 `csf_lookup`、`bridge_ingest` 日志 |
| T12 | 执行：库内已有该行且指纹一致 | 查库命中，不解析（`scan_videos` 入参为空），跳过扫描新增直接进入下载判定 |
| T13 | 执行：已有外挂 `zh` 字幕记录 | 不调用下载，SUCCESS，决策日志有 `csf_skip_existing` |
| T14 | 执行：内嵌中文 + `skip_existing=true` | 不下载，SUCCESS，`csf_skip_existing` |
| T15 | 执行：库内 `status=missing`、文件存在 | 恢复为推导状态并下载 |
| T16 | 执行：已有 PENDING `download_batch` 含该视频 | 不下载，SUCCESS，`csf_skip_queued` |
| T17 | 执行：解析失败 | FAILED `PARSE_FAILED`，不写指纹（`mtime_ns` 仍空），可再次推送重试 |
| T18 | 执行：解析期间文件 mtime 变化（不稳定） | 重试一次；仍不稳 → FAILED `FILE_UNSTABLE` |
| T19 | 未实现的 CSF 接口（`GET /api/v1/job-status`、`POST /api/v1/change-job-status`、`POST /api/v1/add-video-played-info`、`del-video-played-info`） | 404/405，不写任何数据 |
| T20 | 库内无行、但同目录已有 `zh` 外挂字幕 | 扫描新增时 R1 登记字幕、状态为非缺字幕 → 不下载，SUCCESS `csf_skip_existing`（验证「新增后先对账再决定是否拉取」） |
| T21 | 已存在的桥接任务不会因 `scan_library` 或 `download_batch` 改变行为 | 当时基线 338 个测试全绿、无回归（现以 `pytest` 全量结果为准） |
| T22 | 设置页分组与审计标签 | `/api/config` 返回 3 个新键；`compat.` 归入「外部对接」；`csf_add_job` 类型文案与 step 文案出现在任务页 |

真实联调（NAS-TOOLS 2.9.1，由用户执行；写入验收清单）：

1. sub-angler 设置页开启开关、生成 key；NAS-TOOLS 设置 → 字幕 → ChineseSubFinder：服务器地址 `http://<NAS-IP>:8765`，Api Key 粘贴。
2. NAS-TOOLS 触发一次整理（或订阅下载一部带字幕需求的剧集）→ NAS-TOOLS 日志出现 `【Subtitle】ChineseSubFinder任务添加成功：<id>`。
3. sub-angler 任务中心出现「NAS-TOOLS 推送」任务并成功；视频同目录出现 `*.zh.srt`；Emby/Jellyfin 可选中文字幕。
4. 同一文件重新整理再触发：不重复下字幕（已有字幕跳过），NAS-TOOLS 日志仍为成功。
5. 故意配错路径前缀：NAS-TOOLS 日志出现 `ChineseSubFinder下载字幕出错：physical video file not found`，sub-angler 设置页「最近对接请求」看到实际收到的路径与映射结果。

---

## 7. 分期建议

| 阶段 | 内容 | 涉及文件（预估） |
|---|---|---|
| **M1（MVP，必须）** | 3 个配置项；`/api/v1/add-job` + Bearer 鉴权 + 中间件放行；路径解析与库匹配；查库 + 缺失时单文件扫描新增；`csf_add_job` 任务与下载复用；三层去重；设置页 `compat` 分组 + 说明卡片；任务类型/step 文案；测试 T1–T22 | `config.py`、`api/routes/csf_compat.py`(新)、`main.py`、`worker/tasks.py`（查库 + 单文件扫描新增 + `run_csf_add_job`）、`worker/runner.py`、`web/src/pages/Settings.tsx`、`web/src/pages/Jobs.tsx`、`tests/test_csf_compat.py`(新)、`docs/字幕工具详细设计方案.md` / `README.md` / `docs/CHANGELOG.md` |
| **M2（可选增强）** | `bridge_request` 表 + 设置页「最近对接请求」；按 IP 限速 | `csf_compat.py`、`core/models.py`、`Settings.tsx` |
| **M3（可选）** | 蓝光 BDMV 主视频解析；桥接任务优先级（`Job` 加 `priority` 列 + worker 排序） | `tasks.py`、`runner.py`、`core/models.py` |

---

## 8. 风险与未决

| # | 风险/问题 | 影响 | 应对 |
|---|---|---|---|
| R1 | 路径命名空间配错（最常见） | NAS-TOOLS 日志只有一句「文件不存在」，难定位 | `detail` 回传映射后路径 + `bridge_request` 日志 + 设置页最近请求；说明卡片给示例 |
| R2 | 上游 `local_path → remote_path` 用 `str.replace` 且 `startswith` 非边界判断（`/media/tv` 会命中 `/media/tvshows`） | 上游把路径改坏 | 上游只做一次替换；sub-angler `path_map` 用边界匹配，不做同样错误；文档提示路径前缀不要写成另一库名的前缀 |
| R3 | NAS-TOOLS 2.9.1 的 `success` 恒 False、无重试、无 job-state 轮询 | 我们返回什么都不会被重试 | 无解也不需解：返回 `job_id` 就会记成功；失败原因在 sub-angler 侧查 |
| R4 | 占用 `/api/v1/*` 路径前缀 | 未来 sub-angler 自建 API 升级版本前缀会冲突 | 桥接路由固定挂 `/api/v1`，自有 API 保持 `/api/*`；在方案里注明该前缀已被外部协议占用 |
| R5 | worker 单线程 FIFO：全量扫描（875 部约 15 分钟）会推迟桥接任务 | 字幕晚到；NAS-TOOLS 不感知 | 可接受；M3 优先级列/多 worker |
| R6 | 与「扫描后自动下载」并存时重复下载 | 配额浪费 | 三层去重（§5.6）；T16 覆盖 |
| R7 | NAS-TOOLS 后续版本（或 MoviePilot 等分支）改动调用方式 | 兼容失效 | 本设计只承诺 2.9.1；接口按 CSF 协议文档做，向后兼容可能性高 |
| R8 | sub-angler 不读 nfo/IMDB，依赖文件名解析 | 命名极不规范的资源识别率可能低于 CSF | 与现有扫描一致，非新引入；可在后续接 nfo 解析（不在本期） |
| R9 | 字幕文件名 `*.zh.srt` 与 Emby 识别 | 个别媒体服务器对 `.zh` 后缀的支持差异 | 实测 Subliminal 命名 `<主文件名>.zh.srt`；真实联调步骤 3 验证 |

---

## 9. 决策记录（已全部确认）

> 用户 2026-12-17 已确认：**D1–D6 全部取 A**。主流程 = 「调用后立刻查库 → 库里没有则扫描新增 → 拉取字幕」。（下表「白话」列保留备查。）

| # | 问题 | 选项 | 白话 | 结论 |
|---|---|---|---|---|
| D1 | 接口范围 | A. 只做 `add-job`；B. `add-job` + `job-status`；C. 再加 `change-job-status` | NAS-TOOLS 实际只会来敲一扇门（「帮我给这个视频下字幕」），其它门它从来不走 | **定 A**：只做 `add-job`；其余接口 404 |
| D2 | 文件在库根内但被 `exclude_patterns` / `scan_depth` 排除 | A. 拒绝并入日志；B. 无视库规则强制入库 | 你在 sub-angler 里明确设置过「这个文件夹/这种文件不管」，NAS-TOOLS 推来了一个刚好落在这范围的视频。A：按你的规则办，回一句「该文件被媒体库规则排除」不下载；B：破例一次，偷偷收进库并下字幕，之后你在媒体库里却看不到它 | **定 A**：拒绝并记日志，规则只认一处 |
| D3 | 蓝光（`is_bluray=true`，伪 `.mp4`） | A. 先拒绝并提示；B. 直接做 BDMV 解析（取 `BDMV/STREAM` 最大文件） | 蓝光原盘是**一整个文件夹**才算一部片，NAS-TOOLS 递过来的却是一个其实不存在的 `.mp4` 名字。A：碰到就直接回「暂不支持蓝光原盘」，日志可见；B：写代码进文件夹里挑最大的视频文件当正片 | **定 A**：拒绝并提示；**不做 BDMV 解析**（用户明确：蓝光不考虑） |
| D4 | 是否落 `bridge_request` 表 + 设置页「最近对接请求」 | A. 做（一张表 + 设置页列表，排第二批）；B. 不做，只写服务器日志文件 | 设置页多一张小表格：「最近 NAS-TOOLS 推了哪些请求：几点、原始路径、换成本地路径后长什么样、结果是成功 / 为什么被拒 / 给了哪个任务号」。不做的话出问题只能去服务器翻日志文件 | **定 A**：做（M2） |
| D5 | 被拒绝/跳过的请求是否也带 `job_id` 返回 | A. 只有真的入队（或重复提交）才给 `job_id`，拒绝时只回原因；B. 给一个占位的假 `job_id` | 请求被拒时回复里带不带「任务号」。A：没建任务就不给号，只写失败原因，跟原版 ChineseSubFinder 一样；B：顺手编一个假号 | **定 A** |
| D6 | `job_id` 直接用内部自增 id 还是 UUID | A. `str(Job.id)`（如 `"128"`）；B. UUID + 映射表 | 任务号长什么样。A：就用任务中心里能直接看到的那串数字（#128），NAS-TOOLS 日志里写 `128`，你一眼能在任务页找到；B：一串随机长码，得靠额外对照表 | **定 A** |

---

## 10. 参考资料

- NAS-TOOLS 2.9.1 源码镜像：`https://github.com/Allenskoo856/nas-tools-2.9.1-1` @ `0989d9353c7723d5be882855f5ae1b9942beb50b`
  - `app/subtitle.py`：`init_config()`（读 `subtitle.chinesesubfinder.*`）、`download_subtitle()`（分发）、`__download_chinesesubfinder()`（181 行起）
  - `app/filetransfer.py`：`subtitle_item` 构造（约 724 行）、`start_thread(Subtitle().download_subtitle, ...)`（约 787 行）
  - `config/config.yaml`：`subtitle:` 段（约 285–300 行）
  - `web/templates/setting/subtitle.html`：`#modal-chinesesubfinder`（字段与提示语）
  - `app/utils/http_utils.py`：`RequestUtils._timeout = 20`
- ChineseSubFinder API 设计文档：`https://github.com/allanpk716/ChineseSubFinder/blob/docs/DesignFile/ApiKey设计/ApiKey设计.md`（`/api/v1/*` 五个接口、鉴权、状态枚举、错误码）
- sub-angler 侧参考：`docs/archive/design/增量扫描方案.md`（指纹、状态规则、R1/R2 外挂字幕对账、护栏）、`docs/字幕工具详细设计方案.md` §7（任务与数据模型）、§8（REST API）、`src/subangler/main.py`（鉴权中间件）、`src/subangler/api/routes/jobs.py`（下载任务创建）、`src/subangler/worker/tasks.py`（`run_scan_library` / `run_download_batch`）
- 实测：Subliminal `save_subtitles(video, [zho], single=False)` 在当前依赖版本下落盘为 `<视频主文件名>.zh.srt`（剧集与电影均同）
