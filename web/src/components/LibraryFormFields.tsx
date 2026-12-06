// 媒体库新增/编辑共用的表单字段，避免两处逐字重复。
import FolderPicker from './FolderPicker'

export type CronKind = 'daily' | 'weekly' | 'hourly' | 'every_n_minutes' | 'custom'

export type LibraryFormState = {
  root_path: string
  name: string
  scan_cron: string
  cron_kind: CronKind
  cron_hour: number
  cron_minute: number
  cron_interval: number
  cron_weekday: number
  scan_depth: number
  exclude_text: string
}

export type CronParts = {
  kind: CronKind
  hour: number
  minute: number
  interval: number
  weekday: number
}

const WEEKDAY_CODES = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN']
const WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

/** 与后端 parse_scan_cron 同规则；解析不了归为 custom。 */
export function parseCronParts(cron: string): CronParts {
  const fallback: CronParts = { kind: 'custom', hour: 3, minute: 0, interval: 5, weekday: 0 }
  const parts = (cron || '').trim().split(/\s+/)
  if (parts.length !== 5) return fallback
  const [minS, hourS, dom, mon, dow] = parts
  if (dom !== '*' || mon !== '*') return fallback

  if (minS.startsWith('*/')) {
    if (hourS !== '*') return fallback
    const n = Number(minS.slice(2))
    if (!/^\d+$/.test(minS.slice(2)) || n < 5) return fallback
    return { kind: 'every_n_minutes', hour: 0, minute: 0, interval: n, weekday: 0 }
  }
  if (hourS === '*') {
    if (!/^\d+$/.test(minS)) return fallback
    const m = Number(minS)
    if (m > 59) return fallback
    return { kind: 'hourly', hour: 0, minute: m, interval: 5, weekday: 0 }
  }
  if (!/^\d+$/.test(minS) || !/^\d+$/.test(hourS)) return fallback
  const m = Number(minS), h = Number(hourS)
  if (h > 23 || m > 59) return fallback
  if (dow === '*') return { kind: 'daily', hour: h, minute: m, interval: 5, weekday: 0 }
  const upper = dow.toUpperCase()
  const wd = WEEKDAY_CODES.indexOf(upper)
  if (wd >= 0) return { kind: 'weekly', hour: h, minute: m, interval: 5, weekday: wd }
  if (/^[0-6]$/.test(dow)) return { kind: 'weekly', hour: h, minute: m, interval: 5, weekday: Number(dow) }
  return fallback
}

/** 受控字段 → cron 字符串；custom 保留原表达式。 */
export function buildCron(parts: CronParts, customCron: string): string {
  switch (parts.kind) {
    case 'daily': return `${parts.minute} ${parts.hour} * * *`
    case 'weekly': return `${parts.minute} ${parts.hour} * * ${WEEKDAY_CODES[parts.weekday]}`
    case 'hourly': return `${parts.minute} * * * *`
    case 'every_n_minutes': return `*/${parts.interval} * * * *`
    case 'custom': return customCron
  }
}

export function LibraryFormFields({ form, onChange }: {
  form: LibraryFormState
  onChange: (field: keyof LibraryFormState, value: string | number) => void
}) {
  const parts: CronParts = {
    kind: form.cron_kind, hour: form.cron_hour, minute: form.cron_minute,
    interval: form.cron_interval, weekday: form.cron_weekday,
  }

  function updateCron(next: Partial<CronParts>) {
    const merged = { ...parts, ...next }
    onChange('cron_kind', merged.kind)
    onChange('cron_hour', merged.hour)
    onChange('cron_minute', merged.minute)
    onChange('cron_interval', merged.interval)
    onChange('cron_weekday', merged.weekday)
    onChange('scan_cron', buildCron(merged, form.scan_cron))
  }

  return (
    <>
      <label className="field full">
        <span>根目录路径 <em>可手动输入，也可点「浏览」选择服务端目录</em></span>
        <FolderPicker value={form.root_path} onChange={(v) => onChange('root_path', v)}
          placeholder="/media/tvshows 或 Y:/tv/欧美剧" />
      </label>
      <label className="field">
        <span>名称</span>
        <input value={form.name} onChange={(e) => onChange('name', e.target.value)} placeholder="选填，如 欧美剧" />
      </label>
      <label className="field">
        <span>扫描深度 <em>1 = 仅根目录</em></span>
        <input type="number" min={1} max={20} value={form.scan_depth}
          onChange={(e) => onChange('scan_depth', Number(e.target.value))} />
      </label>
      <div className="field full cron-group">
        <div className="cron-head">
          <span>扫盘周期</span>
          <select className="select" value={form.cron_kind} onChange={(e) => updateCron({ kind: e.target.value as CronKind })}>
            <option value="daily">每天</option>
            <option value="weekly">每周</option>
            <option value="hourly">每小时</option>
            <option value="every_n_minutes">每 N 分钟</option>
            <option value="custom">自定义 cron</option>
          </select>
          {(form.cron_kind === 'daily' || form.cron_kind === 'weekly') && (
            <span className="cron-inline">
              {form.cron_kind === 'weekly' && (
                <select className="select cron-weekday" value={form.cron_weekday}
                  onChange={(e) => updateCron({ weekday: Number(e.target.value) })} aria-label="星期">
                  {WEEKDAY_LABELS.map((label, i) => <option key={label} value={i}>{label}</option>)}
                </select>
              )}
              <input className="cron-time" type="number" min={0} max={23} value={form.cron_hour}
                onChange={(e) => updateCron({ hour: Number(e.target.value) })} aria-label="时" />
              <span>时</span>
              <input className="cron-time" type="number" min={0} max={59} value={form.cron_minute}
                onChange={(e) => updateCron({ minute: Number(e.target.value) })} aria-label="分" />
              <span>分</span>
            </span>
          )}
          {form.cron_kind === 'hourly' && (
            <span className="cron-inline">
              <span>第</span>
              <input className="cron-time" type="number" min={0} max={59} value={form.cron_minute}
                onChange={(e) => updateCron({ minute: Number(e.target.value) })} aria-label="分" />
              <span>分</span>
            </span>
          )}
          {form.cron_kind === 'every_n_minutes' && (
            <span className="cron-inline">
              <span>间隔</span>
              <input className="cron-time" type="number" min={5} value={form.cron_interval}
                onChange={(e) => updateCron({ interval: Number(e.target.value) })} aria-label="间隔（分钟）" />
              <span>分钟</span>
            </span>
          )}
          {form.cron_kind === 'custom' && (
            <span className="cron-inline">
              <input className="cron-cron" value={form.scan_cron}
                onChange={(e) => onChange('scan_cron', e.target.value)}
                placeholder="0 3 * * *" aria-label="cron 表达式" />
              <em>（分 时 日 月 周）</em>
            </span>
          )}
        </div>
        <div className="field-hint">
          {form.cron_kind === 'every_n_minutes'
            ? '调度每分钟检查一次；间隔小于 5 分钟没有意义。'
            : form.cron_kind === 'custom'
              ? '标准 5 段 cron（分 时 日 月 周），调度每分钟检查一次。'
              : '到点后调度器每分钟检查一次，实际触发最多延迟 1 分钟。'}
        </div>
      </div>
      <label className="field full">
        <span>排除规则 <em>glob 风格，每行一条或逗号分隔，如 *sample*、*/@eaDir/*</em></span>
        <textarea rows={3} value={form.exclude_text}
          onChange={(e) => onChange('exclude_text', e.target.value)}
          placeholder={"*sample*\n*/@eaDir/*\n*.nfo"} />
      </label>
    </>
  )
}
