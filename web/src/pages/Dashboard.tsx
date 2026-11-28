import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import type { Video, ProviderItem, HealthReport } from '../types'
import { Badge, Card, Dot, Empty, ErrorBox, Spinner, hasLanguage, humanizeReason, usePolling, useToasts } from '../components/ui'

type ToastPush = ReturnType<typeof useToasts>['push']

export default function Dashboard({ push }: { push: ToastPush }) {
  const [videos, setVideos] = useState<Video[] | null>(null)
  const [providers, setProviders] = useState<ProviderItem[]>([])
  const [health, setHealth] = useState<HealthReport | null>(null)
  const [error, setError] = useState('')
  const [triggerBusy, setTriggerBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const [vRes, pRes, hRes] = await Promise.all([
        api.get<{ items: Video[] }>('/api/videos?limit=1000'),
        api.get<{ items: ProviderItem[] }>('/api/providers'),
        api.get<HealthReport>('/api/health'),
      ])
      setVideos(vRes.items)
      setProviders(pRes.items)
      setHealth(hRes)
      setError('')
    } catch (e) { setError((e as Error).message) }
  }, [])

  useEffect(() => { load() }, [load])
  usePolling(load, 15000)

  if (videos === null) return error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />

  // 系统固定为单中文：外挂字幕文件或内嵌字幕轨任一命中即视为已有中文字幕。
  const missingZh = videos.filter((v) => !hasLanguage(v, 'zh'))
  // 字幕异常 = 自动下载彻底失败的剧集（needs_attention / failed），由下载任务回写状态。
  const abnormal = videos.filter((v) => v.status === 'needs_attention' || v.status === 'failed')
  const hasSub = videos.filter((v) => hasLanguage(v, 'zh'))
  const coverage = videos.length ? Math.round((hasSub.length / videos.length) * 100) : 0
  const enabledProviders = providers.filter((p) => p.enabled)
  const brokenProviders = providers.filter((p) => p.state === 'BROKEN' || p.state === 'THROTTLED')

  async function quickScanAll() {
    setTriggerBusy(true)
    try {
      const libs = await api.get<{ items: { id: number }[] }>('/api/libraries')
      if (!libs.items.length) { push('请先在「媒体库」添加目录', 'error'); return }
      const results = await Promise.all(libs.items.map((l) => api.post<{ job_id: number }>(`/api/libraries/${l.id}/scan`)))
      push(`已触发 ${results.length} 个扫描任务`)
    } catch (e) { push((e as Error).message, 'error') }
    finally { setTriggerBusy(false) }
  }

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>总览</h1>
          <p className="page-sub">一屏掌握字幕覆盖、字幕源健康与系统状态</p>
        </div>
        <div className="head-actions">
          <button className="btn" onClick={load}>刷新</button>
          <button className="btn btn-primary" onClick={quickScanAll} disabled={triggerBusy}>
            {triggerBusy ? '触发中…' : '⟳ 扫描全部媒体库'}
          </button>
        </div>
      </div>

      <div className="stat-grid">
        <StatCard label="视频总数" value={videos.length} tone="accent" sub={`${hasSub.length} 集已有中文字幕`} />
        <StatCard label="缺失中文字幕" value={missingZh.length} tone={missingZh.length ? 'warn' : 'ok'} sub="无中文外挂或内嵌字幕" to="/videos?status=missing_zh" />
        <StatCard label="覆盖率" value={`${coverage}%`} tone={coverage >= 80 ? 'ok' : 'warn'} sub="有中文字幕的剧集占比" />
        <StatCard label="可用字幕源" value={`${enabledProviders.length}/${providers.length}`} tone={enabledProviders.length ? 'ok' : 'error'} sub={`${brokenProviders.length} 个异常`} to="/providers" />
      </div>

      <div className="grid-1">
        <Card title="系统自检" subtitle="依赖、权限与网络连通性" actions={<Link className="link" to="/settings">查看配置 →</Link>}>
          {!health ? <Spinner /> : (
            <>
              <div className="health-summary">
                <span><Dot tone="ok" /> {health.summary.ok} 正常</span>
                <span><Dot tone="warn" /> {health.summary.warn} 警告</span>
                <span><Dot tone="error" /> {health.summary.fail} 失败</span>
              </div>
              <div className="check-list">
                {health.checks.filter((c) => c.status !== 'ok').slice(0, 5).map((c) => (
                  <div key={c.name} className="check-row">
                    <Dot tone={c.status} />
                    <span className="check-name">{c.name}</span>
                    <span className="check-detail">{humanizeReason(c.detail)}</span>
                  </div>
                ))}
                {health.checks.every((c) => c.status === 'ok') && <Empty text="全部检查通过" />}
              </div>
            </>
          )}
        </Card>
      </div>

      <Card title="字幕异常的剧集" subtitle="自动下载失败的剧集，点击前往处理"
        actions={<Link className="link" to="/videos?status=needs_attention">全部异常 →</Link>}>
        {abnormal.length === 0 ? <Empty text="没有字幕异常的剧集" hint="下载失败后会自动出现在这里" /> : (
          <div className="video-mini-list">
            {abnormal.slice(0, 6).map((v) => (
              <Link key={v.id} to={`/videos?video=${v.id}`} className="video-mini">
                <div className="video-mini-title">{v.title || shortName(v.path)} {v.season && <Badge tone="muted">S{v.season}{v.episode ? `E${v.episode}` : ''}</Badge>}</div>
                <div className="video-mini-sub">{shortName(v.path)}</div>
              </Link>
            ))}
          </div>
        )}
      </Card>
    </div>
  )
}

function StatCard({ label, value, sub, tone, to }: {
  label: string; value: string | number; sub?: string; tone?: string; to?: string
}) {
  const inner = (
    <>
      <div className="stat-label">{label}</div>
      <div className={`stat-value stat-${tone || 'default'}`}>{value}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </>
  )
  return to ? <Link className="stat-card link-card" to={to}>{inner}</Link> : <div className="stat-card">{inner}</div>
}

function shortName(path: string): string {
  const parts = path.replace(/\\/g, '/').split('/')
  return parts[parts.length - 1] || path
}
