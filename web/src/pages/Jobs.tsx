import { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { api } from '../api'
import type { Job, Decision } from '../types'
import { Badge, Card, Empty, ErrorBox, Spinner, PageHead, baseName, humanizeReason, langLabel, stateTone, timeAgo, type ToastPush } from '../components/ui'

const MAX_DECISIONS = 200

export default function Jobs({ push }: { push: ToastPush }) {
  const [params] = useSearchParams()
  const focusJob = Number(params.get('job')) || null
  const [jobs, setJobs] = useState<Job[] | null>(null)
  const [error, setError] = useState('')
  const [activeId, setActiveId] = useState<number | null>(focusJob)
  const [decisions, setDecisions] = useState<Decision[]>([])
  const [minScore, setMinScore] = useState(60)
  // 下载详情按剧集折叠：记录当前展开的剧集（video_path）。切换任务时清空。
  const [expandedEpisodes, setExpandedEpisodes] = useState<Set<string>>(new Set())
  const [live, setLive] = useState<{ state: string; progress: number; error_message: string | null } | null>(null)
  const closeStream = useRef<(() => void) | null>(null)
  // 记录每个任务订阅开始时的状态与是否已提示，避免回看历史终态任务时反复弹提示。
  const initialState = useRef<Map<number, string>>(new Map())
  const notified = useRef<Set<number>>(new Set())

  const load = useCallback(async () => {
    try {
      const r = await api.get<{ items: Job[] }>('/api/jobs?limit=30')
      setJobs(r.items); setError('')
    } catch (e) { setError((e as Error).message) }
  }, [])
  useEffect(() => { load() }, [load])

  useEffect(() => {
    api.get<{ items: Array<{ key: string; value: unknown }> }>('/api/config')
      .then((r) => {
        const raw = r.items.find((i) => i.key === 'providers.min_score')?.value
        if (typeof raw === 'number') setMinScore(raw)
      })
      .catch(() => { /* 配置读取失败时沿用默认阈值 */ })
  }, [])

  const loadDecisions = useCallback(async (id: number) => {
    try {
      const r = await api.get<{ items: Decision[] }>(`/api/jobs/${id}/decisions`)
      setDecisions(r.items.slice(-MAX_DECISIONS))
    } catch { /* 日志加载失败不影响进度展示 */ }
  }, [])

  function selectJob(id: number) {
    setActiveId(id); setDecisions([]); setLive(null); setExpandedEpisodes(new Set())
    if (closeStream.current) closeStream.current()
    // 订阅开始时若任务已是终态，说明是回看历史，不应把它当成"刚完成"来提示。
    if (!initialState.current.has(id)) {
      initialState.current.set(id, jobs?.find((j) => j.id === id)?.state || '')
    }
    loadDecisions(id)
    closeStream.current = api.streamJob(id, (payload, type) => {
      if (type === 'job.decisions' && payload.items) {
        const incoming = payload.items
        setDecisions((prev) => {
          const seen = new Set(prev.map((d) => d.id))
          return [...prev, ...incoming.filter((d) => !seen.has(d.id))].slice(-MAX_DECISIONS)
        })
        return
      }
      setLive((prev) => ({
        state: payload.state ?? prev?.state ?? '',
        progress: payload.progress ?? prev?.progress ?? 0,
        error_message: payload.error_message ?? prev?.error_message ?? null,
      }))
      if (type === 'job.done') {
        load(); loadDecisions(id)
        const started = initialState.current.get(id) || ''
        const wasActive = started === 'PENDING' || started === 'RUNNING'
        // 仅当任务确实从活跃态转为终态、且尚未提示过时弹一次。
        if (wasActive && !notified.current.has(id)) {
          notified.current.add(id)
          push(`任务 #${id} 已结束：${payload.state}`, payload.state === 'FAILED' ? 'error' : 'ok')
        }
      }
    }, () => { /* 流结束 */ })
  }

  useEffect(() => {
    if (focusJob && jobs) selectJob(focusJob)
    return () => { if (closeStream.current) closeStream.current() }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusJob, jobs !== null])

  if (jobs === null) return error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />

  const active = jobs.find((j) => j.id === activeId) || null
  const shownState = live?.state || active?.state
  const shownProgress = live?.progress ?? active?.progress ?? 0
  const scanFiles = decisions.filter((d) => d.step === 'scan_file')
  const downloadResults = decisions.filter((d) => d.step === 'download_result')
  const otherDecisions = decisions.filter((d) => d.step !== 'scan_file' && d.step !== 'download_result')
  // 逐集决策日志（provider_searched/scored/downloaded 等）没有 video_id，
  // 但按处理顺序紧跟在该集的 download_result 之前，因此用 download_result 作为分组边界。
  const EPISODE_STEPS = new Set([
    'provider_searched', 'provider_search_failed', 'scored', 'selection', 'downloaded',
    'download_failed', 'below_threshold', 'provider_throttled', 'skip_existing',
    'quota_wait', 'provider_waiting', 'quota_resumed', 'quota_fallback', 'quota_unprocessed',
    'quota_retry_candidates',
  ])
  const globalLogs = otherDecisions.filter((d) => !EPISODE_STEPS.has(d.step))
  const episodeLogs = otherDecisions.filter((d) => EPISODE_STEPS.has(d.step))
  interface EpisodeGroup {
    videoPath: string
    results: Decision[]
    logs: AnnotatedDecision[]
    logsAssigned: boolean
  }
  const episodeGroups = new Map<string, EpisodeGroup>()
  let pending: Decision[] = []
  // 按 id 合并排序，保证流式追加新日志后分组边界依然正确。
  for (const d of [...downloadResults, ...episodeLogs].sort((a, b) => a.id - b.id)) {
    if (d.step === 'download_result') {
      const meta = downloadMeta(d)
      const key = meta.video_path || d.reason || ''
      if (!episodeGroups.has(key)) episodeGroups.set(key, { videoPath: key, results: [], logs: [], logsAssigned: false })
      const group = episodeGroups.get(key)!
      group.results.push(d)
      // 单中文下一集通常只有一条 download_result，日志归集一次即可。
      if (!group.logsAssigned) {
        group.logs = annotateDecisionRows(pending)
        group.logsAssigned = true
      }
      pending = []
    } else {
      pending.push(d)
    }
  }
  const episodes = [...episodeGroups.values()]
  // 还没遇到 download_result 的尾部日志（任务运行中）留在全局区展示。
  const trailingLogs = annotateDecisionRows(pending)
  const standaloneLogs = [...annotateDecisionRows(globalLogs), ...trailingLogs]
  const lastScanMeta = scanFiles.length ? scanMeta(scanFiles[scanFiles.length - 1]) : {}
  const scanTotal = lastScanMeta.total || decisions.find((d) => d.step === 'scan' && d.reason?.includes('共发现'))?.reason?.match(/\d+/)?.[0] || '?'
  // 兼容早期任务：统计值曾写进 error_message，这里转成友好摘要，不再显示成红色报错。
  const legacyMatch = active?.error_message?.match(/downloaded=(\d+), failed=(\d+)/)
  const legacySummary = legacyMatch ? `下载完成：成功 ${legacyMatch[1]} 个，失败 ${legacyMatch[2]} 个` : ''

  return (
    <div className="page">
      <PageHead title="任务中心" subtitle="实时进度、失败原因与逐步决策日志"
        actions={<button className="btn" onClick={load}>刷新列表</button>} />

      <div className="grid-jobs">
        <Card title="近期任务" subtitle={`${jobs.length} 个`}>
          {jobs.length === 0 ? <Empty text="还没有任务" hint="扫描媒体库或下载字幕后在此显示" /> : (
            <div className="job-list">
              {jobs.map((j) => (
                <button key={j.id} className={`job-item ${activeId === j.id ? 'active' : ''}`} onClick={() => selectJob(j.id)}>
                  <div className="job-item-head">
                    <span className="job-id">#{j.id}</span>
                    <Badge tone={stateTone(j.state)}>{j.state}</Badge>
                  </div>
                  <div className="job-item-meta">{jobTypeLabel(j.type)} · {timeAgo(j.created_at)}</div>
                  <div className="job-progress-track"><div className="job-progress-fill" style={{ width: `${j.progress}%` }} /></div>
                </button>
              ))}
            </div>
          )}
        </Card>

        <Card title={active ? `任务 #${active.id} 详情` : '任务详情'} subtitle={active ? `${active.type} · ${timeAgo(active.created_at)}` : undefined}>
          {!active ? <Empty text="选择一个任务查看详情" /> : (
            <>
              <div className="job-detail-head">
                <Badge tone={stateTone(shownState || '')}>{shownState}</Badge>
                <span className="job-progress-num">{shownProgress}%</span>
              </div>
              <div className="job-progress-track big"><div className="job-progress-fill" style={{ width: `${shownProgress}%` }} /></div>
              {shownState === 'RUNNING' && <p className="live-hint"><span className="dot dot-ok dot-pulse" /> 实时更新中（SSE）</p>}
              {shownState !== 'SUCCESS' && (active.error_message || live?.error_message) && (
                <div className={active.error_code === 'QUOTA_PENDING' ? 'warn-box' : 'error-box'}>
                  <span>{active.error_code === 'QUOTA_PENDING'
                    ? (live?.error_message || active.error_message)
                    : humanizeReason(live?.error_message || active.error_message)}</span>
                </div>
              )}
              <h3 className="subhead">决策日志</h3>
              {decisions.length === 0 && !legacySummary ? <Empty text="暂无决策记录" hint="扫描或下载时这里会实时列出正在处理的媒体文件" /> : (
                <>
                  {legacySummary && downloadResults.length === 0 && (
                    <div className="download-legacy">
                      <span>{legacySummary}</span>
                      <small>该任务创建于逐文件详情记录之前，暂无单个文件明细</small>
                    </div>
                  )}
                  {scanFiles.length > 0 && (
                    <div className="scan-file-block">
                      <p className="scan-file-head">扫描文件 · {scanFiles.length}/{scanTotal}</p>
                      <div className="scan-file-list">
                        {scanFiles.map((d, idx) => {
                          const meta = scanMeta(d)
                          const path = meta.path || d.reason || ''
                          const { name, dir } = splitPath(path)
                          const isCurrent = shownState === 'RUNNING' && idx === scanFiles.length - 1
                          return (
                            <div key={d.id} className={`scan-file-row ${isCurrent ? 'current' : ''}`}>
                              <span className="scan-index">{meta.index ?? idx + 1}/{meta.total ?? scanTotal}</span>
                              <span className="scan-file-name" title={path}>{name || path}</span>
                              <span className="scan-file-dir" title={dir}>{dir || '—'}</span>
                              {isCurrent && <Badge tone="warn">解析中</Badge>}
                            </div>
                          )
                        })}
                      </div>
                    </div>
                  )}
                  {episodes.length > 0 && (
                    <div className="download-result-block">
                      <p className="download-result-head">下载详情 · {episodes.length} 集</p>
                      <div className="episode-list">
                        {episodes.map((group) => {
                          const videoPath = group.videoPath
                          const rows = group.results
                          const { name, dir } = splitPath(videoPath)
                          const okCount = rows.filter((d) => downloadMeta(d).status === 'downloaded').length
                          const expanded = expandedEpisodes.has(videoPath)
                          return (
                            <div key={videoPath} className={`episode-card ${expanded ? 'expanded' : ''}`}>
                              <button
                                type="button"
                                className="episode-head"
                                onClick={() => setExpandedEpisodes((prev) => {
                                  const next = new Set(prev)
                                  if (next.has(videoPath)) next.delete(videoPath)
                                  else next.add(videoPath)
                                  return next
                                })}
                                aria-expanded={expanded}
                                title={videoPath}
                              >
                                <span className="episode-toggle">{expanded ? '▾' : '▸'}</span>
                                <span className="episode-name">{name || '—'}</span>
                                <span className="episode-dir" title={dir}>{dir}</span>
                                <Badge tone={okCount > 0 ? 'ok' : 'warn'}>{okCount}/{rows.length} 成功</Badge>
                              </button>
                              {expanded && (
                                <>
                                  <div className="episode-rows">
                                    {rows.map((d) => {
                                      const meta = downloadMeta(d)
                                      return (
                                        <div key={d.id} className="download-result-row">
                                          <Badge tone="default">{langLabel(meta.language || '')}</Badge>
                                          <Badge tone={downloadTone(meta.status)}>{downloadLabel(meta.status)}</Badge>
                                          {meta.score != null && <Badge tone={meta.score >= minScore ? 'ok' : 'warn'}>{meta.score}分</Badge>}
                                          <span className="download-detail" title={d.reason || meta.detail || ''}>
                                            {meta.provider ? `来源 ${meta.provider}` : ''}
                                            <span className="download-provider">
                                              {(meta.provider ? ' · ' : '') + (meta.detail || d.reason || '')}
                                            </span>
                                          </span>
                                        </div>
                                      )
                                    })}
                                  </div>
                                  {group.logs.length > 0 && (
                                    <div className="episode-decisions">
                                      <p className="episode-decisions-head">处理过程 · {group.logs.length} 条</p>
                                      <DecisionRows rows={group.logs} minScore={minScore} />
                                    </div>
                                  )}
                                </>
                              )}
                            </div>
                          )
                        })}
                      </div>
                    </div>
                  )}
                  {standaloneLogs.length > 0 && (
                    <div className="standalone-decisions">
                      <p className="standalone-decisions-head">其他决策日志</p>
                      <DecisionRows rows={standaloneLogs} minScore={minScore} />
                    </div>
                  )}
                </>
              )}
            </>
          )}
        </Card>
      </div>
    </div>
  )
}

function scanMeta(d: Decision | undefined): { index?: number; total?: number; path?: string } {
  if (!d || !d.candidates || typeof d.candidates !== 'object' || Array.isArray(d.candidates)) return {}
  return d.candidates as { index?: number; total?: number; path?: string }
}

interface DownloadMeta {
  video_path?: string
  language?: string
  status?: string
  provider?: string | null
  score?: number | null
  subtitle_path?: string | null
  detail?: string | null
}

function downloadMeta(d: Decision): DownloadMeta {
  if (!d.candidates || typeof d.candidates !== 'object' || Array.isArray(d.candidates)) return {}
  return d.candidates as DownloadMeta
}

interface ScoreItem { provider: string; score: number; winner: boolean; release?: string; source: string }
interface AnnotatedDecision extends Decision {
  lang?: string
  candidateList: ScoreItem[]
  adoption?: Adoption | null
}

// 归一化源名：selection.provider 与候选 provider 可能大小写/别名不同（opensubtitles_com vs opensubtitlescom）。
function normProvider(name: string): string {
  return name.toLowerCase().replace(/[_-]/g, '')
}

// 真实选片结果：来自后端 selection 行（排序优先/评分优先都会记录）。
interface Adoption { provider: string; score?: number | null; mode?: string }
function findAdoption(rows: Decision[]): Adoption | null {
  const row = [...rows].reverse().find((d) => d.step === 'selection' && d.provider)
  if (!row?.provider) return null
  const mode = (row.candidates as { mode?: string } | null)?.mode
  return { provider: row.provider, score: row.score, mode }
}

// 把 scored 行的候选明细展开：按分数降序；采用标记以真实选片结果为准，
// 没有 selection 行的历史日志才回退到「最高分即采用」。
function expandCandidates(d: Decision, adoption: Adoption | null): ScoreItem[] {
  if (!Array.isArray(d.candidates)) return []
  type Draft = Omit<ScoreItem, 'winner'>
  const items: Draft[] = (d.candidates as Record<string, unknown>[]).map((c) => ({
    provider: String(c.provider || '—'),
    score: Number(c.score) || 0,
    release: c.release_name ? String(c.release_name) : undefined,
    source: String(c.source || ''),
  }))
  // 同一 provider 的多个候选（ASSRT 列出多集）只保留最高分那条，避免刷屏。
  const best = new Map<string, Draft>()
  for (const it of items) {
    const prev = best.get(it.provider)
    if (!prev || it.score > prev.score) best.set(it.provider, it)
  }
  const sorted = [...best.values()].sort((a, b) => b.score - a.score)
  if (adoption) {
    const target = normProvider(adoption.provider)
    // 排序优先可能选中的不是最高分，按真实来源标记；同一源内取最高分那条。
    return sorted.map((it) => ({ ...it, winner: normProvider(it.provider) === target }))
  }
  const top = sorted[0]?.score ?? 0
  return sorted.map((it) => ({ ...it, winner: it.score === top }))
}

// 给决策行补语言与候选明细。系统固定为单中文：新日志 language 列为 zh，
// 历史日志（language 为空）也统一按中文处理，不再做中英交替推断。
function annotateDecisionRows(rows: Decision[]): AnnotatedDecision[] {
  const adoption = findAdoption(rows)
  return rows.map((d) => {
    const candidateList = d.step === 'scored' ? expandCandidates(d, adoption) : []
    let lang: string | undefined = d.language || undefined
    if (!lang && d.step === 'scored' && Array.isArray(d.candidates)) {
      for (const c of d.candidates as Record<string, unknown>[]) {
        if (c.language) { lang = String(c.language); break }
      }
    }
    return { ...d, lang: lang || 'zh', candidateList, adoption }
  })
}

// 决策行的原因文案：有原始 reason 就友好化；没有则按步骤给实际含义，
// 避免显示无意义的「—」。评分行有候选时详情已在下方候选面板，原因留空。
function decisionReason(d: AnnotatedDecision, minScore: number): string {
  // 配额等待相关步骤走专用文案：通用 humanizeReason 会把含「配额」的原文
  // 统一改写成「稍后自动重试」，与「超出上限不续跑」的实际语义不符。
  switch (d.step) {
    case 'quota_wait': {
      const extra = d.candidates as { wait_seconds?: number } | null
      if (!d.provider) return '进入配额等待'
      return extra?.wait_seconds != null
        ? `等待 ${d.provider} 配额恢复，约 ${extra.wait_seconds} 秒（实时倒计时见「字幕源」页）`
        : `等待 ${d.provider} 配额恢复`
    }
    case 'provider_waiting': return d.provider ? `跳过等待中的 ${d.provider}` : '跳过等待中的源'
    case 'quota_resumed': return d.provider ? `${d.provider} 配额恢复，继续处理` : '配额恢复，继续处理'
    case 'quota_fallback': {
      const extra = d.candidates as { from_provider?: string; to_provider?: string } | null
      return extra?.from_provider && extra?.to_provider
        ? `由 ${extra.from_provider} 换用 ${extra.to_provider} 的达标候选`
        : '换用其他源的达标候选'
    }
    case 'quota_unprocessed': {
      const extra = d.candidates as { trigger?: string; wait_seconds?: number } | null
      if (extra?.trigger === 'max_retries') return '同一视频对该源的等待次数已达上限，本轮未处理'
      if (extra?.trigger === 'max_seconds') return `需等待约 ${extra.wait_seconds ?? 0} 秒，超过单次等待上限，本轮未处理`
      return '配额等待超出上限，本轮未处理（可稍后重新下载）'
    }
  }
  if (d.reason) return humanizeReason(d.reason)
  switch (d.step) {
    case 'provider_searched': {
      const found = (d.candidates as { found?: number } | null)?.found
      return typeof found === 'number' ? `找到 ${found} 个候选` : '搜索完成'
    }
    case 'scored': return d.candidateList.length > 0 ? '' : '无候选，未找到匹配字幕'
    case 'selection': {
      const mode = (d.candidates as { mode?: string } | null)?.mode
      const policy = mode === 'order' ? '按字幕源顺序' : mode === 'score' ? '按最高评分' : ''
      return d.provider ? `${policy ? policy + '，' : ''}采用 ${d.provider}${d.score != null ? `（${d.score}分）` : ''}` : ''
    }
    case 'download_failed': return d.reason ? '' : '下载字幕文件失败'
    case 'below_threshold': return `低于阈值 ${minScore}，未采用`
    case 'no_candidate': return '所有字幕源均无候选'
    case 'downloaded': return '已保存字幕文件'
    default: return ''
  }
}

// 决策日志行（含候选评分展开），剧集内与全局区共用同一渲染。
function DecisionRows({ rows, minScore }: { rows: AnnotatedDecision[]; minScore: number }) {
  return (
    <div className="decision-list">
      {rows.map((d) => (
        <div key={d.id}>
          <div className="decision-row">
            <span className={`decision-step step-${d.step}`}>{stepLabel(d.step)}</span>
            {d.lang && <span className="decision-lang">{langLabel(d.lang)}</span>}
            <span className="decision-provider">{d.provider || ''}</span>
            {d.score != null && <Badge tone={d.score >= minScore ? 'ok' : 'warn'}>{d.score}分</Badge>}
            <span className="decision-reason">{decisionReason(d, minScore)}</span>
            {d.latency_ms != null && <span className="decision-latency">{d.latency_ms}ms</span>}
          </div>
          {d.step === 'scored' && d.candidateList.length > 0 && (
            <div className="score-detail">
              <div className="score-detail-head">
                候选评分 · {d.candidateList.length} 个（阈值 {minScore}，按分数排序）
                {d.adoption?.mode === 'order' && <span className="score-adopt-note">· 排序优先：采用首个达标源，非最高分</span>}
              </div>
              <div className="score-detail-list">
                {d.candidateList.map((c, i) => (
                  <div key={i} className={`score-item ${c.winner ? 'winner' : ''}`}>
                    <span className="score-item-provider">{c.provider}</span>
                    <Badge tone={c.score >= minScore ? 'ok' : 'warn'}>{c.score}分</Badge>
                    {c.winner && <span className="score-win-mark">✓ 采用</span>}
                    {c.release && <span className="score-item-release" title={c.release}>{c.release}</span>}
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      ))}
    </div>
  )
}

const JOB_TYPE_LABELS: Record<string, string> = {
  scan_library: '扫描媒体库', download_batch: '批量下载', csf_add_job: 'NAS-TOOLS 推送',
}
function jobTypeLabel(type: string): string {
  return JOB_TYPE_LABELS[type] || type // 未登记类型显示原文，避免误标成扫描
}

function downloadLabel(status?: string): string {
  const map: Record<string, string> = {
    downloaded: '已下载', skipped_existing: '已跳过', no_candidate: '无候选',
    below_threshold: '评分不足', throttled: '限流', quota_pending: '配额未处理', failed: '失败',
  }
  return status ? (map[status] || status) : '未知'
}

function downloadTone(status?: string): string {
  if (status === 'downloaded') return 'ok'
  if (status === 'failed' || status === 'throttled') return 'error'
  if (status === 'below_threshold' || status === 'no_candidate' || status === 'quota_pending') return 'warn'
  return 'muted'
}

// 兼容 Windows 反斜杠与 POSIX 斜杠路径。
function splitPath(path: string): { name: string; dir: string } {
  const i = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'))
  return i >= 0 ? { name: baseName(path), dir: path.slice(0, i) } : { name: baseName(path), dir: '' }
}

function stepLabel(step: string): string {
  const map: Record<string, string> = {
    scan: '扫描完成', scan_file: '扫描文件', scan_summary: '扫描汇总',
    scan_moved: '识别到移动或重命名', scan_subtitle_found: '发现外挂字幕文件',
    scan_subtitle_removed: '字幕文件已移除',
    download_result: '下载详情', download_summary: '下载汇总',
    scored: '评分', selection: '选片',
    downloaded: '已下载', download_failed: '下载失败', below_threshold: '评分不足',
    provider_throttled: '源熔断', skip_existing: '跳过已有',
    provider_skipped: '跳过字幕源', provider_searched: '搜索完成',
    provider_search_failed: '字幕源搜索失败', search_failed: '搜索失败',
    rate_limited: '触发限速', candidate_installed: '人工安装',
    quota_wait: '进入配额等待', provider_waiting: '跳过等待中的源',
    quota_resumed: '配额恢复，继续', quota_fallback: '换用其他源',
    quota_unprocessed: '配额未处理', quota_retry_candidates: '复用候选重试',
    csf_lookup: '查库匹配', bridge_ingest: '单文件扫描新增',
    csf_skip_existing: '已有中文字幕，跳过', csf_skip_queued: '已有下载任务在队，跳过',
  }
  // 后端新增的 step 未在此登记时显示原文，避免空白。
  return map[step] || step
}
