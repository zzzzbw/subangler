// 通用 UI 小组件：徽标、状态点、卡片、加载/空态、Toast。
import { useEffect, useState, type ReactNode } from 'react'
import type { HealthCheck, Video } from '../types'

export function Badge({ children, tone = 'default', title }: { children: ReactNode; tone?: string; title?: string }) {
  return <span className={`badge badge-${tone}`} title={title}>{children}</span>
}

export function Dot({ tone = 'ok', pulse = false }: { tone?: string; pulse?: boolean }) {
  return <span className={`dot dot-${tone} ${pulse ? 'dot-pulse' : ''}`} />
}

export function Card({ title, subtitle, actions, children }: {
  title?: ReactNode; subtitle?: ReactNode; actions?: ReactNode; children: ReactNode
}) {
  return (
    <section className="card">
      {(title || actions) && (
        <header className="card-head">
          <div>
            {title && <h2 className="card-title">{title}</h2>}
            {subtitle && <p className="card-subtitle">{subtitle}</p>}
          </div>
          {actions && <div className="card-actions">{actions}</div>}
        </header>
      )}
      <div className="card-body">{children}</div>
    </section>
  )
}

export function Spinner() {
  return <div className="center-state"><span className="spinner" /><span>加载中…</span></div>
}

export function Empty({ text = '暂无数据', hint }: { text?: string; hint?: string }) {
  return (
    <div className="center-state empty-state">
      <span className="empty-icon">◌</span>
      <span>{text}</span>
      {hint && <small>{hint}</small>}
    </div>
  )
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="error-box">
      <span>{message}</span>
      {onRetry && <button className="btn btn-sm" onClick={onRetry}>重试</button>}
    </div>
  )
}

export interface ToastMsg { id: number; text: string; tone: 'ok' | 'error' }

/** 页面统一使用的 Toast 推送函数类型（避免每个页面各声明一遍）。 */
export type ToastPush = ReturnType<typeof useToasts>['push']

export function useToasts() {
  const [toasts, setToasts] = useState<ToastMsg[]>([])
  const push = (text: string, tone: 'ok' | 'error' = 'ok') => {
    const id = Date.now() + Math.random()
    setToasts((prev) => [...prev, { id, text, tone }])
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 3500)
  }
  return { toasts, push }
}

export function ToastStack({ toasts }: { toasts: ToastMsg[] }) {
  return (
    <div className="toast-stack">
      {toasts.map((t) => (
        <div key={t.id} className={`toast toast-${t.tone}`}>
          <span className="toast-icon">{t.tone === 'ok' ? '✓' : '!'}</span>
          {t.text}
        </div>
      ))}
    </div>
  )
}

// 把后端错误文案转成易读提示（设计文档要求“失败原因是人话”）。
export function humanizeReason(reason: string | null | undefined): string {
  if (!reason) return '—'
  const r = String(reason)
  if (/quota|限额|配额|limit/i.test(r)) return '配额已用尽或达到限速，稍后自动重试'
  if (/captcha|验证码/i.test(r)) return '站点需要验证码，请在浏览器中手动处理'
  if (/below_threshold|评分|threshold/i.test(r)) return r.includes('<') ? `候选评分不达标（${r}），疑似版本或语言不符` : '候选评分低于阈值，未自动采用'
  if (/throttl|熔断|cooldown/i.test(r)) return '字幕源暂时不可用（已熔断冷却），已切换其他源'
  if (/no_candidate|无候选/i.test(r)) return '所有字幕源均没有找到匹配候选'
  if (/embedded|内嵌/i.test(r)) return '视频已有内嵌字幕，已按设置跳过'
  if (/skip|已有|has_subtitle/i.test(r)) return '已存在字幕，按设置跳过'
  return r
}

/** 语言代码是否匹配：支持 zh 兼容 zho/yue，与后端 missing_zh 筛选口径一致。 */
export function langMatches(code: string, lang: string): boolean {
  if (code === lang || code.startsWith(lang)) return true
  if (lang === 'zh' && (code === 'zho' || code === 'yue' || code.startsWith('zho') || code.startsWith('yue'))) return true
  return false
}

/** 字幕异常：自动下载彻底失败的剧集（needs_attention）。历史 failed 值由 isMissing 兜底。 */
export function isAbnormal(video: Video): boolean {
  return video.status === 'needs_attention'
}

/** 视频是否拥有某语言字幕：外挂字幕文件 或 内嵌字幕轨任一命中即算有。 */
export function hasLanguage(video: Video, lang: string): boolean {
  if (video.subtitles.some((s) => langMatches(s.language, lang))) return true
  const embedded = (video.embedded_langs || '').split(',').map((s) => s.trim()).filter(Boolean)
  return embedded.some((e) => langMatches(e, lang))
}

const LANG_LONG: Record<string, string> = {
  zh: '简体中文', zho: '简体中文', 'zh-CN': '简体中文',
  en: '英文', eng: '英文',
  yue: '粤语', zh_Hant: '繁体中文', jpn: '日语', kor: '韩语',
}
const LANG_SHORT: Record<string, string> = {
  zh: '中', zho: '中', 'zh-CN': '中',
  en: '英', eng: '英',
  yue: '粤', zh_Hant: '繁', jpn: '日', ja: '日', kor: '韩', ko: '韩',
}

/** 语言代码转中文名；short=true 返回单字简称（字幕源卡片用）。 */
export function langLabel(code: string, short = false): string {
  const map = short ? LANG_SHORT : LANG_LONG
  return map[code] || code
}

/** 系统自检列表：状态点 + 检查名 + 详情 + 可选建议。 */
export function CheckList({ checks, showFix = false, humanizeDetail = false }: {
  checks: HealthCheck[]
  showFix?: boolean
  /** Dashboard 首屏对详情做人话化处理；设置页展示原文。 */
  humanizeDetail?: boolean
}) {
  if (checks.length === 0) return <Empty text="全部检查通过" />
  return (
    <div className="check-list">
      {checks.map((c) => (
        <div key={c.name} className="check-row">
          <Dot tone={c.status} />
          <span className="check-name">{c.name}</span>
          <span className="check-detail">{humanizeDetail ? humanizeReason(c.detail) : (c.detail || '—')}</span>
          {showFix && c.fix && <span className="check-fix">建议: {c.fix}</span>}
        </div>
      ))}
    </div>
  )
}

/** 页面页头：标题 + 副标题 + 右侧操作区。 */
export function PageHead({ title, subtitle, actions }: {
  title: string; subtitle: ReactNode; actions?: ReactNode
}) {
  return (
    <div className="page-head">
      <div>
        <h1>{title}</h1>
        <p className="page-sub">{subtitle}</p>
      </div>
      {actions && <div className="head-actions">{actions}</div>}
    </div>
  )
}

/** 列表分页器：页码信息 + 上一页/下一页 + 每页条数。 */
export function Pager({ info, page, totalPages, pageSize, pageSizes, sizeUnit = '条', onPageSize, goPage }: {
  info: ReactNode
  page: number
  totalPages: number
  pageSize: number
  pageSizes: number[]
  /** 每页单位文字，默认「条」，候选页传「组」。 */
  sizeUnit?: string
  onPageSize: (value: string) => void
  goPage: (next: number) => void
}) {
  const maxPage = Math.max(totalPages, 1)
  return (
    <div className="pager">
      <span className="pager-info">{info}</span>
      <div className="pager-controls">
        <button className="btn btn-sm" disabled={page <= 1} onClick={() => goPage(page - 1)}>上一页</button>
        <button className="btn btn-sm" disabled={page >= maxPage} onClick={() => goPage(page + 1)}>下一页</button>
        <select className="select" value={pageSize} onChange={(e) => onPageSize(e.target.value)}>
          {pageSizes.map((n) => <option key={n} value={n}>{n} {sizeUnit}/页</option>)}
        </select>
      </div>
    </div>
  )
}

/** 取路径中的文件名，兼容 Windows 反斜杠与 POSIX 斜杠。 */
export function baseName(path: string): string {
  if (!path) return ''
  const parts = path.replace(/\\/g, '/').split('/')
  return parts[parts.length - 1] || path
}

/** 拆路径为文件名与所在目录，兼容两种分隔符。 */
export function splitPath(path: string): { name: string; dir: string } {
  const i = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'))
  return i >= 0 ? { name: baseName(path), dir: path.slice(0, i) } : { name: baseName(path), dir: '' }
}

export function stateTone(state: string): string {
  if (state === 'SUCCESS' || state === 'ok') return 'ok'
  if (state === 'PARTIAL' || state === 'warn' || state === 'RUNNING') return 'warn'
  if (state === 'FAILED' || state === 'fail') return 'error'
  if (state === 'PENDING' || state === 'THROTTLED') return 'muted'
  return 'default'
}

/** API 时间为 UTC：新接口带 Z；旧接口无标记时补 Z，避免浏览器按本地时间解析导致差 8 小时。 */
export function parseApiTime(iso: string): number {
  const marked = /(?:Z|[+-]\d{2}:\d{2})$/.test(iso) ? iso : `${iso}Z`
  return new Date(marked).getTime()
}

export function timeAgo(iso: string | null): string {
  if (!iso) return '—'
  const ms = parseApiTime(iso)
  const diff = Date.now() - ms
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
  return new Date(ms).toLocaleDateString('zh-CN')
}

export function usePolling(fn: () => void, ms: number, enabled = true) {
  useEffect(() => {
    if (!enabled) return
    const id = setInterval(fn, ms)
    return () => clearInterval(id)
  }, [fn, ms, enabled])
}
