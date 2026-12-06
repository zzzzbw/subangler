import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api'
import type { Video, Library } from '../types'
import { Badge, Card, Empty, ErrorBox, Spinner, Pager, PageHead, baseName, hasLanguage, isAbnormal, langLabel, langMatches, type ToastPush } from '../components/ui'
import { useUrlQuery } from '../hooks/useUrlQuery'

type StatusFilter = 'all' | 'missing_zh' | 'has_subtitle' | 'embedded' | 'external' | 'needs_attention' | 'missing'
const PAGE_SIZES = [20, 50, 100, 200]

export default function Videos({ push }: { push: ToastPush }) {
  const navigate = useNavigate()
  const [videos, setVideos] = useState<Video[] | null>(null)
  const [libs, setLibs] = useState<Library[]>([])
  const [total, setTotal] = useState(0)
  const [pages, setPages] = useState(0)
  const [error, setError] = useState('')
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [downloading, setDownloading] = useState(false)

  const { params, qParam, page, pageSize, searchInput, setSearchInput, updateParam, goPage } =
    useUrlQuery({ pageSizes: PAGE_SIZES, defaultPageSize: 50, totalPages: pages })

  const status = (params.get('status') as StatusFilter) || 'all'
  const libraryId = params.get('library') || ''
  const focusVideo = Number(params.get('video')) || null

  const load = useCallback(async () => {
    try {
      const query = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
      if (libraryId) query.set('library_id', libraryId)
      if (status !== 'all') query.set('status', status)
      if (qParam) query.set('q', qParam)
      const [vRes, lRes] = await Promise.all([
        api.get<{ items: Video[]; total: number; pages: number }>(`/api/videos?${query}`),
        api.get<{ items: Library[] }>('/api/libraries'),
      ])
      setVideos(vRes.items); setTotal(vRes.total); setPages(vRes.pages); setLibs(lRes.items)
      setError('')
    } catch (e) { setError((e as Error).message) }
  }, [libraryId, status, qParam, page, pageSize])
  useEffect(() => { load() }, [load])

  async function batchDownload() {
    if (!selected.size) return
    setDownloading(true)
    try {
      const r = await api.post<{ job_id: number }>('/api/jobs/download', { video_ids: [...selected] })
      push(`下载任务 #${r.job_id} 已创建`)
      setSelected(new Set())
      navigate(`/jobs?job=${r.job_id}`)
    } catch (e) { push((e as Error).message, 'error') }
    finally { setDownloading(false) }
  }

  if (videos === null) return error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />

  const selectableIds = videos.filter((v) => v.status !== 'missing').map((v) => v.id)
  const allPageSelected = selectableIds.length > 0 && selectableIds.every((id) => selected.has(id))
  const focusOnPage = focusVideo != null && selectableIds.includes(focusVideo)

  return (
    <div className="page">
      <PageHead title="剧集" subtitle={`共 ${total} 集，筛选缺口并批量下载`}
        actions={<button className="btn btn-primary" onClick={batchDownload} disabled={!selected.size || downloading}>
          {downloading ? '提交中…' : `↓ 下载选中 (${selected.size})`}
        </button>} />

      <Card>
        <div className="filter-bar">
          <div className="segmented">
            {([['all', '全部'], ['missing_zh', '缺失字幕'], ['has_subtitle', '已有字幕'], ['embedded', '内嵌已有'], ['external', '外挂已有'], ['needs_attention', '字幕异常'], ['missing', '文件失联']] as [StatusFilter, string][]).map(([key, label]) => (
              <button key={key} className={status === key ? 'active' : ''}
                onClick={() => updateParam('status', key === 'all' ? '' : key)}>{label}</button>
            ))}
          </div>
          <select className="select" value={libraryId} onChange={(e) => updateParam('library', e.target.value)}>
            <option value="">所有媒体库</option>
            {libs.map((l) => <option key={l.id} value={l.id}>{l.name || l.root_path}</option>)}
          </select>
          <input className="search-input" type="search" placeholder="搜索剧名或路径…" value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)} />
          <label className="inline-check">
            <input type="checkbox" checked={allPageSelected} onChange={(e) => setSelected((prev) => {
              const next = new Set(prev)
              for (const id of selectableIds) { if (e.target.checked) next.add(id); else next.delete(id) }
              return next
            })} />
            全选本页
          </label>
        </div>

        {error && <ErrorBox message={error} onRetry={load} />}
        {focusVideo != null && !focusOnPage && (
          <div className="field-hint">跳转的剧集不在当前页，可用搜索框定位。</div>
        )}

        {videos.length === 0 ? <Empty text="没有符合条件的剧集" hint="试试调整搜索词或筛选条件，或先在媒体库触发一次扫描" /> : (
          <div className="video-table">
            <div className="video-row video-row-head">
              <span className="col-check" />
              <span className="col-title">剧集</span>
              <span className="col-status">状态</span>
              <span className="col-langs">字幕语言</span>
              <span className="col-actions">操作</span>
            </div>
            {videos.map((v) => (
              <VideoRow key={v.id} video={v} selected={selected.has(v.id)}
                focused={focusVideo === v.id} onToggle={() => toggle(v.id)} push={push} onChanged={load} />
            ))}
          </div>
        )}

        <Pager
          info={`第 ${page} / ${Math.max(pages, 1)} 页 · 共 ${total} 集`}
          page={page} totalPages={pages} pageSize={pageSize} pageSizes={PAGE_SIZES}
          onPageSize={(v) => updateParam('size', v)} goPage={goPage} />
      </Card>
    </div>
  )

  function toggle(id: number) {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id); else next.add(id)
      return next
    })
  }
}

function VideoRow({ video, selected, focused, onToggle, push, onChanged }: {
  video: Video; selected: boolean; focused: boolean
  onToggle: () => void; push: ToastPush; onChanged: () => void
}) {
  const [busy, setBusy] = useState(false)
  // 系统固定为单中文：语言维度不再泛化，直接按中文渲染与判断。
  const langs = ['zh']
  useEffect(() => {
    if (focused) document.getElementById(`video-${video.id}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [focused, video.id])

  async function downloadOne() {
    setBusy(true)
    try {
      const r = await api.post<{ job_id: number }>('/api/jobs/download', { video_ids: [video.id] })
      push(`下载任务 #${r.job_id} 已创建`)
      onChanged()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setBusy(false) }
  }

  // 下载按钮口径与首页统计一致：外挂文件或内嵌轨任一命中即视为已有该语言。
  const missingLangs = langs.filter((l) => !hasLanguage(video, l))
  // 内嵌轨（MediaInfo 探测）与外挂字幕文件是两回事：外挂优先展示，内嵌单独标注。
  const embeddedLangs = (video.embedded_langs || '').split(',').map((s) => s.trim()).filter(Boolean)
  const hasEmbedded = (l: string) => embeddedLangs.some((e) => langMatches(e, l))
  const statusTone = video.status === 'missing' ? 'muted'
    : video.status === 'has_subtitle' ? 'ok'
      : video.status === 'embedded_subtitle' ? 'ok'
        : isAbnormal(video) ? 'error'
          : lacksSubtitle(video) ? 'warn' : 'muted'

  return (
    <div id={`video-${video.id}`} className={`video-row ${focused ? 'focused' : ''}`}>
      <span className="col-check"><input type="checkbox" checked={selected} onChange={onToggle} disabled={video.status === 'missing'} /></span>
      <span className="col-title">
        <span className="video-title-main">{video.title || baseName(video.path)} {video.episode ? `· E${video.episode}` : ''}</span>
        <span className="video-path">{baseName(video.path)}</span>
      </span>
      <span className="col-status"><Badge tone={statusTone}>{statusLabel(video.status)}</Badge></span>
      <span className="col-langs">
        {langs.map((l) => {
          const sub = video.subtitles.find((s) => langMatches(s.language, l))
          if (sub) return <Badge key={l} tone={sub.is_manual ? 'accent' : 'ok'}
            title={sub.is_manual ? '人工安装的外挂字幕文件' : '自动下载的外挂字幕文件'}>
            {langLabel(l)}·外挂{sub.is_manual ? '·人工' : ''}
          </Badge>
          if (hasEmbedded(l)) return <Badge key={l} tone="muted" title="视频内嵌字幕轨，非外挂字幕文件">{langLabel(l)}·内嵌</Badge>
          return <Badge key={l} tone="empty">{langLabel(l)}·缺</Badge>
        })}
      </span>
      <span className="col-actions">
        {video.status !== 'missing' && (missingLangs.length > 0 || lacksSubtitle(video)) && (
          <button className="btn btn-sm" onClick={downloadOne} disabled={busy}>{busy ? '…' : '↓ 下载'}</button>
        )}
      </span>
    </div>
  )
}

// 历史库残留的 pending 只用于展示兜底；missing 是文件失联，不是缺字幕。
function lacksSubtitle(v: Video): boolean {
  return v.status === 'pending'
}
function statusLabel(s: string): string {
  const map: Record<string, string> = {
    has_subtitle: '外挂已有', embedded_subtitle: '内嵌已有',
    needs_attention: '字幕异常', scanned: '已扫描', missing: '文件失联',
  }
  // 兜底：旧数据的历史状态值直接显示原文，避免空白。
  return map[s] || s
}
