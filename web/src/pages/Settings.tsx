import { useCallback, useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import type { BridgeRequestItem, ConfigItem, ConfigAuditItem, HealthReport, ProviderItem } from '../types'
import { Badge, Card, CheckList, Empty, ErrorBox, PageHead, Spinner, parseApiTime, timeAgo, type ToastPush } from '../components/ui'
import { useRevealSecret } from '../hooks/useRevealSecret'

type Group = { key: string; label: string; icon: string; match: (k: string) => boolean }
const GROUPS: Group[] = [
  { key: 'general', label: '通用', icon: '⚙', match: (k) => k.startsWith('general.') },
  { key: 'providers', label: '字幕源', icon: '☷', match: (k) => k.startsWith('providers.') },
  { key: 'credentials', label: '凭证', icon: '🔑', match: (k) => k.startsWith('credentials.') },
  { key: 'output', label: '落盘', icon: '▣', match: (k) => k.startsWith('output.') },
  { key: 'library', label: '媒体库', icon: '▤', match: (k) => k.startsWith('library.') },
  { key: 'security', label: '安全', icon: '🛡', match: (k) => k.startsWith('security.') },
  { key: 'compat', label: '外部对接', icon: '🔌', match: (k) => k.startsWith('compat.') },
]

const RESULT_LABELS: Record<string, string> = {
  queued: '已入队', deduplicated: '重复推送', not_found: '文件不存在',
  not_in_library: '不在媒体库', excluded: '被规则排除', bluray: '蓝光暂不支持',
  bad_request: '请求无效', unauthorized: '鉴权失败', internal_error: '服务错误',
}

export default function Settings({ push }: { push: ToastPush }) {
  const [items, setItems] = useState<ConfigItem[] | null>(null)
  const [version, setVersion] = useState(0)
  const [error, setError] = useState('')
  const [activeGroup, setActiveGroup] = useState('general')
  const [draft, setDraft] = useState<Record<string, unknown>>({})
  const { isRevealed, revealValue, toggleReveal, clearReveal, resetReveal } = useRevealSecret()
  const [saving, setSaving] = useState(false)
  const [audit, setAudit] = useState<ConfigAuditItem[]>([])
  const [health, setHealth] = useState<HealthReport | null>(null)
  const [testState, setTestState] = useState<Record<string, string>>({})
  // 凭证键 -> 可测试 provider 名，唯一来源是后端 /api/providers 的 credential_fields。
  const [credTestMap, setCredTestMap] = useState<Record<string, string>>({})

  const load = useCallback(async () => {
    try {
      const [r, pRes] = await Promise.all([
        api.get<{ version: number; items: ConfigItem[] }>('/api/config'),
        api.get<{ items: ProviderItem[] }>('/api/providers'),
      ])
      setItems(r.items); setVersion(r.version)
      const d: Record<string, unknown> = {}
      r.items.forEach((i) => { d[i.key] = i.value })
      setDraft(d); resetReveal(); setError('')
      // 从字幕源凭证字段构建映射：test_provider 为空表示该凭证不支持单独探测。
      const testMap: Record<string, string> = {}
      for (const p of pRes.items) {
        for (const f of p.credential_fields) {
          if (f.test_provider) testMap[f.key] = f.test_provider
        }
      }
      setCredTestMap(testMap)
    } catch (e) { setError((e as Error).message) }
  }, [])
  useEffect(() => { load() }, [load])

  const loadAux = useCallback(async () => {
    api.get<{ items: ConfigAuditItem[] }>('/api/config/audit?limit=20').then((r) => setAudit(r.items)).catch(() => {})
    api.get<HealthReport>('/api/health/full').then(setHealth).catch(() => {})
  }, [])
  useEffect(() => { loadAux() }, [loadAux])

  const dirty = useMemo(() => {
    if (!items) return false
    return items.some((i) => JSON.stringify(draft[i.key]) !== JSON.stringify(i.value))
  }, [items, draft])

  function setField(key: string, value: unknown) {
    setDraft((d) => ({ ...d, [key]: value }))
    // 用户重新输入后，以草稿为准，不再用按需取回的明文覆盖。
    clearReveal(key)
  }

  async function save() {
    if (!dirty) return
    setSaving(true)
    const changed = items!.filter((i) => JSON.stringify(draft[i.key]) !== JSON.stringify(i.value))
    const values: Record<string, unknown> = {}
    changed.forEach((i) => { values[i.key] = draft[i.key] })
    try {
      await api.patch('/api/config', { values })
      push(`${changed.length} 项配置已保存，即时生效，无需重启`)
      await load(); await loadAux()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setSaving(false) }
  }

  async function testCredential(provider: string, key: string) {
    const draftValue = String(draft[key] || '')
    // 掩码（已保存凭证）传空，让后端用库中凭证探测；明文草稿直接用。
    const value = draftValue.includes('****') ? '' : draftValue
    if (!value && !isRevealed(key)) { push('请先填写凭证', 'error'); return }
    setTestState((s) => ({ ...s, [key]: '测试中…' }))
    try {
      const r = await api.testCredential(provider, value)
      setTestState((s) => ({ ...s, [key]: r.ok ? '✓ 连接成功' : `✗ ${r.detail}` }))
      push(r.ok ? '连接成功' : `连接失败: ${r.detail}`, r.ok ? 'ok' : 'error')
    } catch (e) {
      setTestState((s) => ({ ...s, [key]: `✗ ${(e as Error).message}` }))
    }
  }

  async function testFlare(key: string) {
    const url = String(draft[key] || '')
    setTestState((s) => ({ ...s, [key]: '检测中…' }))
    try {
      const r = await api.post<{ ok: boolean; detail: string }>('/api/config/test-flaresolverr', { url })
      setTestState((s) => ({ ...s, [key]: r.ok ? `✓ ${r.detail}` : `✗ ${r.detail}` }))
      push(r.ok ? `FlareSolverr 可用：${r.detail}` : `FlareSolverr 不可用：${r.detail}`, r.ok ? 'ok' : 'error')
    } catch (e) {
      setTestState((s) => ({ ...s, [key]: `✗ ${(e as Error).message}` }))
    }
  }

  async function exportConfig() {
    try {
      const data = await api.get<Record<string, unknown>>('/api/config/export')
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
      const a = document.createElement('a')
      a.href = URL.createObjectURL(blob)
      a.download = `subangler-config-${new Date().toISOString().slice(0, 10)}.json`
      a.click(); URL.revokeObjectURL(a.href)
      push('配置已导出')
    } catch (e) { push((e as Error).message, 'error') }
  }

  if (items === null) return error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />

  const groupItems = items.filter((i) => GROUPS.find((g) => g.key === activeGroup)?.match(i.key))

  return (
    <div className="page">
      <PageHead title="设置" subtitle={`所有配置均在此维护，敏感项加密存储 · 版本 #${version}`}
        actions={<>
          <button className="btn" onClick={exportConfig}>↓ 导出配置</button>
          <button className="btn btn-primary" onClick={save} disabled={!dirty || saving}>
            {saving ? '保存中…' : dirty ? `● 保存 ${items.filter((i) => JSON.stringify(draft[i.key]) !== JSON.stringify(i.value)).length} 项更改` : '✓ 已保存'}
          </button>
        </>} />

      <div className="settings-layout">
        <nav className="settings-nav">
          {GROUPS.map((g) => {
            const count = items.filter((i) => g.match(i.key)).length
            return count > 0 && (
              <button key={g.key} className={activeGroup === g.key ? 'active' : ''} onClick={() => setActiveGroup(g.key)}>
                <span>{g.icon}</span>{g.label}<span className="nav-count">{count}</span>
              </button>
            )
          })}
        </nav>

        <div className="settings-content">
          <Card title={GROUPS.find((g) => g.key === activeGroup)?.label}
            subtitle="改动点击右上角保存后立即生效">
            {groupItems.length === 0 ? <Empty text="该分组暂无配置项" /> : (
              <div className="config-list">
                {groupItems.map((item) => (
                  <ConfigField key={item.key} item={item} value={draft[item.key]}
                    revealed={isRevealed(item.key)}
                    revealedValue={revealValue(item.key)}
                    onReveal={() => toggleReveal(item.key, String(draft[item.key] ?? ''), (m) => push(m, 'error'))}
                    onChange={(v) => setField(item.key, v)}
                    testProvider={credTestMap[item.key]}
                    testState={testState[item.key]}
                    onTest={() => testCredential(credTestMap[item.key], item.key)}
                    onTestFlare={item.key === 'providers.flaresolverr_url' ? () => testFlare(item.key) : undefined} />
                ))}
              </div>
            )}
          </Card>

          {activeGroup === 'compat' && (
            <CompatGuide draft={draft} setField={setField} push={push} />
          )}

          <Card title="系统自检" subtitle="依赖、权限、网络与凭证连通性">
            {!health ? <Spinner /> : <CheckList checks={health.checks} showFix />}
          </Card>

          <Card title="修改密码">
            <ChangePassword push={push} />
          </Card>

          <Card title="最近配置变更" subtitle="敏感项只记录变更动作，不记录明文">
            {audit.length === 0 ? <Empty text="暂无变更记录" /> : (
              <div className="audit-list">
                {audit.map((a) => (
                  <div key={a.id} className="audit-row">
                    <span className="audit-key" title={a.key}>{configKeyLabel(a.key)}</span>
                    <span className="audit-change" title={JSON.stringify({ 旧: a.old_value, 新: a.new_value })}>
                      {a.summary || (a.new_value === '****'
                        ? <Badge tone="warn">敏感值已更新</Badge>
                        : <>{formatAuditValue(a.old_value)} → {formatAuditValue(a.new_value)}</>)}
                    </span>
                    <span className="audit-op">{a.operator}</span>
                    <span className="audit-time">{new Date(parseApiTime(a.changed_at)).toLocaleString('zh-CN')}</span>
                  </div>
                ))}
              </div>
            )}
          </Card>

          <p className="hint-block">
            说明：字幕源的启停与顺序请到「字幕源」页管理；修改密码请使用上方「修改密码」卡片，
            这些项目不在通用配置中重复展示。
          </p>
        </div>
      </div>
    </div>
  )
}

function CompatGuide({ draft, setField, push }: {
  draft: Record<string, unknown>
  setField: (key: string, value: unknown) => void
  push: ToastPush
}) {
  const enabled = Boolean(draft['compat.csuf_enabled'])
  const keyVal = String(draft['compat.csuf_api_key'] ?? '')
  const hasKey = keyVal.trim().length > 0
  const addr = window.location.origin
  const [requests, setRequests] = useState<BridgeRequestItem[] | null>(null)
  const [reqError, setReqError] = useState('')

  const loadRequests = useCallback(() => {
    api.get<{ items: BridgeRequestItem[] }>('/api/compat/requests?limit=20')
      .then((r) => { setRequests(r.items); setReqError('') })
      .catch((e) => { setReqError(String(e?.message || e)) })
  }, [])
  useEffect(() => {
    loadRequests()
    const timer = window.setInterval(loadRequests, 15000)
    return () => window.clearInterval(timer)
  }, [loadRequests])

  function generateKey() {
    try {
      const bytes = crypto.getRandomValues(new Uint8Array(32))
      const key = btoa(String.fromCharCode(...bytes))
        .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
      setField('compat.csuf_api_key', key)
      push('已生成新的 API Key，点右上角保存后生效')
    } catch {
      push('生成失败，请手动填写 Key', 'error')
    }
  }

  function copyAddress() {
    navigator.clipboard.writeText(addr).then(
      () => push('服务地址已复制'),
      () => push('复制失败，请手动选择复制', 'error'),
    )
  }

  return (
    <Card title="对接说明" subtitle="ChineseSubFinder 兼容接口">
      <div className="compat-guide">
        <div className="row-gap">
          <Badge tone={enabled && hasKey ? 'ok' : 'warn'}>{enabled && hasKey ? '已启用' : '未启用'}</Badge>
          <span className="compat-note">开关与 API Key 均需配置并保存后生效（改动点右上角保存）</span>
        </div>
        <div className="compat-row">
          <span className="compat-label">服务地址</span>
          <input className="compat-addr" readOnly value={addr} aria-label="服务地址" />
          <button className="btn btn-sm" onClick={copyAddress}>复制</button>
        </div>
        <div className="compat-row">
          <span className="compat-label">API Key</span>
          <button className="btn btn-sm" onClick={generateKey}>随机生成 API Key</button>
          <span className="compat-note">保存后重新生成会使旧 Key 立即失效；输入框与「显示/隐藏」见上方配置项</span>
        </div>
        <ol className="compat-steps">
          <li>NAS-TOOLS：设置 → 字幕 → 字幕插件选「ChineseSubFinder」。</li>
          <li>服务器地址填上面的服务地址，Api Key 粘贴上面生成的 Key，保存。</li>
          <li>若 NAS-TOOLS 与 sub-angler 容器内路径一致，「本地路径 / 远程路径」留空即可；不一致时在 NAS-TOOLS 填本地→远程路径，或在下方路径映射里填 <code>{'[{"from":"NAS-TOOLS 看到的路径前缀","to":"sub-angler 看到的路径前缀"}]'}</code>。</li>
          <li>在 NAS-TOOLS 触发一次整理以验证（日志应出现「ChineseSubFinder任务添加成功」）。</li>
        </ol>
        <div className="compat-requests">
          <div className="compat-row">
            <span className="compat-label">最近对接请求</span>
            <button className="btn btn-sm" onClick={loadRequests}>刷新</button>
            {reqError && <span className="compat-note">加载失败：{reqError}</span>}
          </div>
          {!requests ? <Spinner /> : requests.length === 0 ? (
            <Empty text="暂无 NAS-TOOLS 推送记录" />
          ) : (
            <div className="compat-req-list">
              {requests.map((r) => (
                <div className="compat-req" key={r.id}>
                  <div className="compat-req-head">
                    <Badge tone={r.result === 'queued' ? 'ok' : r.result === 'deduplicated' ? 'default' : 'warn'}>
                      {RESULT_LABELS[r.result] ?? r.result}
                    </Badge>
                    <span className="compat-note">{timeAgo(r.created_at)}{r.job_id != null ? ` · 任务 #${r.job_id}` : ''}</span>
                  </div>
                  <div className="compat-req-path" title={r.raw_path}>原始：{r.raw_path || '—'}</div>
                  {r.resolved_path && r.resolved_path !== r.raw_path && (
                    <div className="compat-req-path" title={r.resolved_path}>映射：{r.resolved_path}</div>
                  )}
                  {r.message && r.result !== 'queued' && <div className="compat-note">{r.message}</div>}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </Card>
  )
}

function ConfigField({ item, value, revealed, revealedValue, onReveal, onChange, testProvider, testState, onTest, onTestFlare }: {
  item: ConfigItem; value: unknown; revealed: boolean; revealedValue?: string; onReveal: () => void
  onChange: (v: unknown) => void; testProvider?: string; testState?: string; onTest: () => void
  onTestFlare?: () => void
}) {
  // 输入框始终显示草稿明文（未配置时草稿本身就是掩码 ****）；reveal 只负责把后端明文
  // 注入草稿显示，不能再拿 item.masked 强制回退——否则用户一编辑就触发 clearReveal，
  // hideValue 立刻变回 true，把输入框重置成 ****，导致无法连续输入。
  const shownValue = item.sensitive && revealed ? (revealedValue ?? String(value ?? '')) : String(value ?? '')
  const inputType = item.sensitive && !revealed ? 'password' : 'text'
  let control: React.ReactNode

  if (item.value_type === 'bool') {
    control = (
      <label className="switch">
        <input type="checkbox" checked={Boolean(value)} onChange={(e) => onChange(e.target.checked)} />
        <span className="switch-track" />
      </label>
    )
  } else if (item.value_type === 'int') {
    control = <input className="config-input" type="number" value={Number(value ?? 0)} onChange={(e) => onChange(Number(e.target.value))} />
  } else if (item.key === 'compat.csuf_path_map') {
    control = <PathMapEditor value={value} onChange={onChange} />
  } else if (item.value_type === 'json') {
    control = <JsonConfigField value={value} onChange={onChange} />
  } else if (item.sensitive) {
    control = (
      <div className="row-gap">
        <input className="config-input" type={inputType}
          value={shownValue}
          placeholder={item.masked ? '已配置（留空清除）' : '未设置'}
          onChange={(e) => onChange(e.target.value)} />
        <button className="btn btn-sm btn-ghost" onClick={onReveal}>{revealed ? '隐藏' : '显示'}</button>
        {testProvider && <button className="btn btn-sm" onClick={onTest}>测试连接</button>}
        {testState && <span className={`test-result ${testState.startsWith('✓') ? 'ok' : 'error'}`}>{testState}</span>}
      </div>
    )
  } else if (onTestFlare) {
    // FlareSolverr 地址：检测按钮仅提示可用性，不拦截保存。
    control = (
      <div className="row-gap">
        <input className="config-input" value={String(value ?? '')} onChange={(e) => onChange(e.target.value)} placeholder="http://192.168.2.15:8191" />
        <button className="btn btn-sm" onClick={onTestFlare} disabled={testState === '检测中…'}>检测</button>
        {testState && <span className={`test-result ${testState.startsWith('✓') ? 'ok' : testState === '检测中…' ? '' : 'error'}`}>{testState}</span>}
      </div>
    )
  } else {
    control = <input className="config-input" value={String(value ?? '')} onChange={(e) => onChange(e.target.value)} />
  }

  return (
    <div className="config-field">
      <div className="config-label">
        <span className="config-key">{item.key}</span>
        <span className="config-desc">{item.description}</span>
      </div>
      <div className="config-control">{control}</div>
    </div>
  )
}

// 审计展示：配置 key 翻译成中文名，值做截断，避免整条数组刷屏。
const AUDIT_KEY_LABELS: Record<string, string> = {
  'providers.enabled': '启用的字幕源',
  'providers.priority': '字幕源优先级',
  'providers.rate_limit': '各源配额表',
  'providers.quota_wait_enabled': '配额等待开关',
  'providers.quota_wait_max_seconds': '单次等待上限（秒）',
  'providers.quota_wait_max_retries': '同视频同源等待次数上限',
  // 历史键：已由 _RETIRED_KEYS 清理，仅用于给旧审计记录显示中文名。
  'providers.language_order': '旧版中文字幕源顺序（已废弃）',
  'general.log_level': '日志级别',
  'library.auto_download_after_scan': '扫描后自动下载',
  'security.admin_username': '管理员用户名',
  'security.admin_password': '管理员密码',
  'security.session_hours': '会话时长',
  'compat.csuf_enabled': '兼容接口开关',
  'compat.csuf_api_key': '兼容接口 API Key',
  'compat.csuf_path_map': '兼容接口路径映射',
}

function configKeyLabel(key: string): string {
  return AUDIT_KEY_LABELS[key] || key
}

function formatAuditValue(v: unknown): string {
  if (v === null || v === undefined || v === '') return '空'
  if (Array.isArray(v)) return v.length > 6 ? `[${v.length} 项]` : JSON.stringify(v)
  if (typeof v === 'object') {
    const s = JSON.stringify(v)
    return s.length > 60 ? s.slice(0, 57) + '…' : s
  }
  const s = String(v)
  return s.length > 60 ? s.slice(0, 57) + '…' : s
}

// 路径映射专用编辑器：逐行填「from → to」，避免手改 JSON 出错；保留高级 JSON 视图兜底。
type PathRule = { from: string; to: string }

function toPathRules(value: unknown): PathRule[] {
  if (!Array.isArray(value)) return []
  return value
    .filter((r): r is Record<string, unknown> => !!r && typeof r === 'object')
    .map((r) => ({
      from: typeof r.from === 'string' ? r.from : '',
      to: typeof r.to === 'string' ? r.to : '',
    }))
}

// 路径规范化：反斜杠转正斜杠、折叠多余斜杠，但保留 UNC 开头的 //。
function normPath(raw: string): string {
  const s = raw.replace(/\\/g, '/')
  const unc = s.startsWith('//')
  const folded = s.replace(/\/{2,}/g, '/').trim()
  return unc ? '/' + folded : folded
}

// 与 commit 落库口径一致：只保留两端都填了的行。用于判断外部值是否真变了。
function cleanedRules(rows: PathRule[]): PathRule[] {
  return rows
    .map((r) => ({ from: normPath(r.from), to: normPath(r.to) }))
    .filter((r) => r.from && r.to)
}

function PathMapEditor({ value, onChange }: { value: unknown; onChange: (v: unknown) => void }) {
  const [rows, setRows] = useState<PathRule[]>(() => {
    const rules = toPathRules(value)
    return rules.length ? rules : [{ from: '', to: '' }]
  })
  const [advanced, setAdvanced] = useState(false)

  // 外部值变化（加载配置 / 重置）时同步回行模型。关键：拿当前行的「落库口径」对比，
  // 若一致说明这次外部变化正是自己 commit 触发的，跳过重置，否则用户正在填的行会被抹掉。
  const serialized = useMemo(() => JSON.stringify(toPathRules(value)), [value])
  useEffect(() => {
    if (JSON.stringify(cleanedRules(rows)) === serialized) return
    const rules = toPathRules(value)
    setRows(rules.length ? rules : [{ from: '', to: '' }])
    // rows 故意不入依赖，避免打字时反复重置；变化时读到的 rows 已是最新渲染值。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serialized])

  function commit(next: PathRule[]) {
    // 行模型即时规范化显示（反斜杠→正斜杠、折叠多余斜杠），落库时再过滤空行。
    const normalized = next.map((r) => ({ from: normPath(r.from), to: normPath(r.to) }))
    setRows(normalized)
    onChange(cleanedRules(normalized))
  }

  function setCell(index: number, key: keyof PathRule, text: string) {
    commit(rows.map((r, i) => (i === index ? { ...r, [key]: text } : r)))
  }

  const seen = new Set<string>()
  const duplicateIndexes = new Set<number>()
  rows.forEach((r, i) => {
    const f = normPath(r.from).replace(/\/+$/, '')
    if (!f) return
    if (seen.has(f)) duplicateIndexes.add(i)
    seen.add(f)
  })

  return (
    <div className="pathmap-wrap">
    <div className="pathmap">
      {advanced ? (
        <>
          <JsonConfigField value={value} onChange={onChange} />
          <button className="btn btn-sm pathmap-json-back" onClick={() => setAdvanced(false)}>完成 JSON 编辑，返回表格</button>
        </>
      ) : (
        <>
          <div className="pathmap-head"><span>NAS-TOOLS 看到的路径前缀</span><span>本机路径前缀</span><span /></div>
          <div className="pathmap-rows">
            {rows.map((r, i) => (
              <div className="pathmap-row" key={i}>
                <input className={`config-input ${duplicateIndexes.has(i) ? 'invalid' : ''}`}
                  value={r.from} spellCheck={false} placeholder="如 /media/tv"
                  aria-label={`第 ${i + 1} 条来源前缀`}
                  onChange={(e) => setCell(i, 'from', e.target.value)} />
                <span className="pathmap-arrow">→</span>
                <input className="config-input" value={r.to} spellCheck={false} placeholder="如 Y:/tv"
                  aria-label={`第 ${i + 1} 条本机前缀`}
                  onChange={(e) => setCell(i, 'to', e.target.value)} />
                <button className="btn btn-sm btn-ghost pathmap-del" title="删除这一条"
                  aria-label={`删除第 ${i + 1} 条`}
                  onClick={() => commit(rows.filter((_, j) => j !== i))}>✕</button>
              </div>
            ))}
          </div>
          {duplicateIndexes.size > 0 && <div className="field-error">来源前缀重复，只有最长的一条会生效，请检查标红的输入。</div>}
          <div className="pathmap-actions">
            <button className="btn btn-sm" onClick={() => commit([...rows, { from: '', to: '' }])}>+ 添加一条映射</button>
            <button className="btn btn-sm pathmap-json-btn" onClick={() => setAdvanced(true)} title="切换到 JSON 文本编辑，方便批量粘贴">{'{ }'} 直接编辑 JSON</button>
          </div>
        </>
      )}
    </div>
    </div>
  )
}

// JSON 配置字段：解析失败给出明确提示；对 Windows 路径反斜杠做容错。
function JsonConfigField({ value, onChange }: {
  value: unknown; onChange: (v: unknown) => void
}) {
  const serialized = useMemo(() => JSON.stringify(value ?? [], null, 2), [value])
  const [text, setText] = useState(serialized)
  const [error, setError] = useState('')
  useEffect(() => { setText(serialized); setError('') }, [serialized])

  function commit(raw: string, showError: boolean) {
    setText(raw)
    // 路径类配置常见 ["Y:\tv"] 写法：\t 是合法 tab 转义、\m 非法，直接 parse 会失败。
    // 先把「未成对的单个反斜杠」转义为 \\，再尝试解析（保留已是 \\ 的情况）。
    const candidates = [raw, raw.replace(/\\(?!\\)/g, '\\\\')]
    for (const candidate of candidates) {
      try {
        const parsed = JSON.parse(candidate)
        onChange(parsed)
        setError('')
        if (candidate !== raw) setText(JSON.stringify(parsed, null, 2))
        return
      } catch { /* 尝试下一个候选 */ }
    }
    if (showError) setError(`不是合法 JSON。路径请用正斜杠（如 "Y:/tv"）或双反斜杠（如 "Y:\\\\tv"）。`)
  }

  return (
    <div className="json-field">
      <textarea className={`config-input config-json ${error ? 'invalid' : ''}`}
        value={text} rows={Math.min(8, Math.max(2, text.split('\n').length))}
        spellCheck={false}
        onChange={(e) => commit(e.target.value, false)}
        onBlur={(e) => commit(e.target.value, true)} />
      {error && <div className="field-error">{error}</div>}
    </div>
  )
}

function ChangePassword({ push }: { push: ToastPush }) {
  const [oldPassword, setOld] = useState('')
  const [newPassword, setNew] = useState('')
  const [busy, setBusy] = useState(false)
  async function submit(e: React.FormEvent) {
    e.preventDefault(); setBusy(true)
    try {
      await api.post('/api/auth/change-password', { old_password: oldPassword, new_password: newPassword })
      push('密码已修改'); setOld(''); setNew('')
    } catch (err) { push((err as Error).message, 'error') }
    finally { setBusy(false) }
  }
  return (
    <form onSubmit={submit} className="form-grid compact">
      <label className="field"><span>当前密码</span><input type="password" value={oldPassword} onChange={(e) => setOld(e.target.value)} required /></label>
      <label className="field"><span>新密码（至少 8 位）</span><input type="password" value={newPassword} onChange={(e) => setNew(e.target.value)} minLength={8} required /></label>
      <div className="full"><button className="btn btn-primary" disabled={busy}>{busy ? '修改中…' : '修改密码'}</button></div>
    </form>
  )
}
