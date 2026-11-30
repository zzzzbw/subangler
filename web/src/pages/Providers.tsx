import { useCallback, useEffect, useState } from 'react'
type RateUnit = 'seconds' | 'minutes' | 'hours' | 'days'
type RateDraft = { count: string; window: string; unit: RateUnit }
import { api } from '../api'
import type { ProviderItem } from '../types'
import { Badge, Card, Dot, Empty, ErrorBox, PageHead, Spinner, langLabel, type ToastPush } from '../components/ui'
import { useRevealSecret } from '../hooks/useRevealSecret'

type CredField = ProviderItem['credential_fields'][number]

// ASSRT 等源的远端配额接口只返回当前剩余值；以远端为准确认展示该数字。
function remoteRemaining(remote: Record<string, unknown> | undefined): number | null {
  const raw = remote?.remaining
  if (raw === null || raw === undefined || raw === '') return null
  const value = Number(raw)
  return Number.isFinite(value) ? value : null
}

export default function Providers({ push }: { push: ToastPush }) {
  const [items, setItems] = useState<ProviderItem[] | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [dragName, setDragName] = useState<string | null>(null)
  const [quotaDetail, setQuotaDetail] = useState<Record<string, { remote: Record<string, unknown> }>>({})
  const [credOpen, setCredOpen] = useState<string | null>(null)
  const [credDraft, setCredDraft] = useState<Record<string, string>>({})
  const { isRevealed, revealValue, toggleReveal, clearReveal, resetReveal } = useRevealSecret()
  const [credSaving, setCredSaving] = useState(false)
  const [credTest, setCredTest] = useState<Record<string, string>>({})
  const [selectionMode, setSelectionMode] = useState('score')
  const [modeBusy, setModeBusy] = useState(false)
  // 每源配额编辑草稿：次数 + 窗口长度 + 单位。count=0 表示不限速。
  const [rateDraft, setRateDraft] = useState<Record<string, RateDraft>>({})
  // 每秒刷新 WAITING 倒计时。
  const [, setTick] = useState(0)
  useEffect(() => {
    const t = setInterval(() => setTick((n) => n + 1), 1000)
    return () => clearInterval(t)
  }, [])
  const [rateBusy, setRateBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const [providerData, configData] = await Promise.all([
        api.get<{ items: ProviderItem[] }>('/api/providers'),
        api.get<{ items: { key: string; value: unknown }[] }>('/api/config'),
      ])
      const data = providerData.items
      setItems(data)
      const mode = configData.items.find((i) => i.key === 'providers.selection_mode')?.value
      setSelectionMode(mode === 'order' ? 'order' : 'score')
      // 配额草稿以服务端值为准；已有未保存编辑时不覆盖。
      setRateDraft((prev) => {
        const next = { ...prev }
        for (const p of data) {
          if (next[p.name] === undefined) next[p.name] = draftFromRateLimit(p.rate_limit)
        }
        return next
      })
      // 凭证输入框以掩码值作为初始草稿；已展开的不覆盖用户输入。
      setCredDraft((prev) => {
        const next = { ...prev }
        for (const p of data) {
          for (const f of p.credential_fields) {
            if (next[f.key] === undefined) next[f.key] = f.masked
          }
        }
        return next
      })
      setError('')
    } catch (e) { setError((e as Error).message) }
  }, [])

  async function changeMode(mode: string) {
    const prev = selectionMode
    setSelectionMode(mode); setModeBusy(true)
    try {
      await api.patch('/api/config', { values: { 'providers.selection_mode': mode } })
      push(mode === 'order' ? '已切换为排序优先' : '已切换为评分优先', 'ok')
    } catch (e) { setSelectionMode(prev); push((e as Error).message, 'error') }
    finally { setModeBusy(false) }
  }
  useEffect(() => { load() }, [load])

  async function toggle(p: ProviderItem) {
    setBusy(p.name)
    try {
      await api.patch(`/api/providers/${encodeURIComponent(p.name)}`, { enabled: !p.enabled })
      push(`${p.display_name} 已${p.enabled ? '禁用' : '启用'}`); load()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setBusy(null) }
  }

  async function test(p: ProviderItem) {
    setBusy(p.name)
    try {
      const r = await api.post<{ ok: boolean; message: string }>(`/api/providers/${encodeURIComponent(p.name)}/test`)
      push(r.ok ? `${p.display_name} 连接成功` : `${p.display_name}: ${r.message}`, r.ok ? 'ok' : 'error')
      load()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setBusy(null) }
  }

  async function resetHealth(p: ProviderItem) {
    const waiting = p.state === 'WAITING'
    try {
      await api.post(`/api/providers/${encodeURIComponent(p.name)}/reset-health`)
      push(waiting ? '已解除等待' : '已解除熔断'); load()
    } catch (e) { push((e as Error).message, 'error') }
  }

  async function saveRateLimit(p: ProviderItem) {
    const draft = rateDraft[p.name] ?? draftFromRateLimit(p.rate_limit)
    const count = Number(draft.count)
    const window = Number(draft.window)
    if (!Number.isInteger(count) || count < 0) { push('次数需为 0 或正整数', 'error'); return }
    if (!Number.isInteger(window) || window < 1) { push('窗口长度需为正整数', 'error'); return }
    const windowSeconds = window * UNIT_SECONDS[draft.unit]
    setRateBusy(p.name)
    try {
      await api.patch(`/api/providers/${encodeURIComponent(p.name)}`,
        { rate_limit: { count, window_seconds: windowSeconds } })
      push(count === 0 ? `${p.display_name} 已设为不限速`
        : `${p.display_name} 配额已设为 ${count} 次 / ${window}${unitLabel(draft.unit)}`, 'ok')
      setRateDraft((prev) => ({ ...prev, [p.name]: draft }))
      load()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setRateBusy(null) }
  }

  async function viewQuota(p: ProviderItem) {
    try {
      type QuotaInfo = { remote: Record<string, unknown> }
      const r = await api.get<QuotaInfo>(`/api/providers/${encodeURIComponent(p.name)}/quota`)
      setQuotaDetail((prev) => ({ ...prev, [p.name]: r }))
    } catch (e) { push((e as Error).message, 'error') }
  }

  function openCredentials(p: ProviderItem) {
    if (credOpen === p.name) { setCredOpen(null); return }
    setCredOpen(p.name)
    setCredTest({})
    // 展开时用最新的掩码重置草稿，丢弃上一次未保存的编辑。
    const draft: Record<string, string> = {}
    for (const f of p.credential_fields) draft[f.key] = f.masked
    setCredDraft((prev) => ({ ...prev, ...draft }))
    resetReveal()
  }

  function setField(key: string, value: string) {
    setCredDraft((prev) => ({ ...prev, [key]: value }))
    // 用户输入新值后，明文字段失效。
    clearReveal(key)
  }

  function fieldValue(f: CredField): string {
    return revealValue(f.key) ?? credDraft[f.key] ?? ''
  }

  async function saveCredentials(p: ProviderItem) {
    const values: Record<string, string> = {}
    for (const f of p.credential_fields) {
      const v = fieldValue(f)
      // 掩码未改动则不写回，避免用掩码覆盖真实凭证。
      if (v !== f.masked && !(f.configured && !v)) values[f.key] = v
    }
    if (Object.keys(values).length === 0) { push('没有需要保存的改动'); return }
    setCredSaving(true)
    try {
      await api.patch('/api/config', { values })
      push(`${p.display_name} 凭证已保存，即时生效`)
      // 清除旧草稿与明文，load() 会用最新掩码重新填充，改动标记随之复位。
      resetReveal()
      setCredDraft((prev) => {
        const next = { ...prev }
        for (const f of p.credential_fields) delete next[f.key]
        return next
      })
      await load()
      setCredOpen(p.name)
    } catch (e) { push((e as Error).message, 'error') }
    finally { setCredSaving(false) }
  }

  async function testCredential(f: CredField) {
    const value = fieldValue(f)
    const typed = credDraft[f.key] ?? f.masked
    // 编辑过（输入新值或点过「显示」）用输入框明文；否则让后端用已保存凭证探测，
    // 避免掩码状态下误判为「未填写」，也避免明文传到前端。
    const edited = typed !== f.masked || isRevealed(f.key)
    if (edited && (!value || value.includes('****'))) { push('请先填写凭证', 'error'); return }
    if (!edited && !f.configured) { push('请先填写凭证', 'error'); return }
    const provider = f.test_provider
    if (!provider) { push('该凭证不支持单独探测，请保存后用「测试」按钮验证', 'error'); return }
    setCredTest((s) => ({ ...s, [f.key]: '测试中…' }))
    try {
      const r = await api.testCredential(provider, edited ? value : '')
      setCredTest((s) => ({ ...s, [f.key]: r.ok ? '✓ 成功' : `✗ ${r.detail}` }))
      push(r.ok ? '连接成功' : `连接失败: ${r.detail}`, r.ok ? 'ok' : 'error')
    } catch (e) {
      setCredTest((s) => ({ ...s, [f.key]: `✗ ${(e as Error).message}` }))
    }
  }

  // 拖拽调整优先级：放到目标位置，后端按 index 重排。
  async function dropOn(target: string) {
    if (!dragName || dragName === target) { setDragName(null); return }
    const ordered = [...(items || [])].sort((a, b) => a.priority - b.priority).map((p) => p.name)
    const from = ordered.indexOf(dragName)
    const to = ordered.indexOf(target)
    if (from < 0 || to < 0) { setDragName(null); return }
    ordered.splice(from, 1)
    ordered.splice(to, 0, dragName)
    setDragName(null)
    try {
      for (let i = 0; i < ordered.length; i++) {
        await api.patch(`/api/providers/${encodeURIComponent(ordered[i])}`, { priority: i })
      }
      push('优先级已更新'); load()
    } catch (e) { push((e as Error).message, 'error') }
  }

  if (items === null) return error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />

  const sorted = [...items].sort((a, b) => a.priority - b.priority)

  return (
    <div className="page">
      <PageHead title="字幕源" subtitle="卡片可拖拽调整优先级 · 凭证、配额上限、启停、连接测试与熔断管理即时生效"
        actions={<>
          <label className="mode-select" title="评分优先：选评分最高的候选；排序优先：按下方顺序选第一个达到最低评分的候选">
            选片策略
            <select className="select" value={selectionMode} onChange={(e) => changeMode(e.target.value)} disabled={modeBusy}>
              <option value="score">评分优先</option>
              <option value="order">排序优先</option>
            </select>
          </label>
          <button className="btn" onClick={load}>刷新</button>
        </>} />

      <Card title="选片策略" subtitle="决定多个字幕源都找到候选时如何挑选，最低评分要求在两种模式下都必须满足">
        <div className="mode-hint">
          <strong>{selectionMode === 'order' ? '排序优先' : '评分优先'}</strong>
          <span>{selectionMode === 'order'
            ? '按下方卡片顺序，选第一个评分达到最低要求的候选；同序内仍取最高分。'
            : '在所有候选中选择评分最高的一个，与字幕源顺序无关。'}</span>
        </div>
      </Card>

      {sorted.length === 0 ? <Card><Empty text="没有字幕源" /></Card> : (
        <div className="provider-list">
          {sorted.map((p, idx) => {
            const q = quotaDetail[p.name]
            const isAbnormal = p.state === 'THROTTLED'
            const isWaiting = p.state === 'WAITING'
            const dotTone = p.enabled ? (isAbnormal ? 'error' : isWaiting ? 'warn' : 'ok') : 'muted'
            const hasCred = p.credential_fields.length > 0
            const rate = rateDraft[p.name] ?? draftFromRateLimit(p.rate_limit)
            const rateChanged = rate.count !== String(p.rate_limit.count) || rate.window !== String(windowInUnit(p.rate_limit.window_seconds, rate.unit)) || rate.unit !== unitFromSeconds(p.rate_limit.window_seconds)
            const draftChanged = p.credential_fields.some((f) => (credDraft[f.key] ?? f.masked) !== f.masked)
            return (
              <div key={p.name} className={`provider-card ${isAbnormal ? 'abnormal' : ''} ${isWaiting ? 'waiting' : ''} ${dragName === p.name ? 'dragging' : ''}`}>
                <div className="provider-card-row" draggable onDragStart={() => setDragName(p.name)} onDragOver={(e) => e.preventDefault()} onDrop={() => dropOn(p.name)}>
                  <div className="provider-grip" title="拖拽调整优先级">⋮⋮</div>
                  <div className="provider-index">{idx + 1}</div>
                  <div className="provider-main">
                    <div className="provider-title">
                      <strong>{p.display_name}</strong>
                      <Badge tone={p.kind === 'custom' ? 'accent' : 'muted'}>{p.kind === 'custom' ? '自建' : '原生'}</Badge>
                      <Dot tone={dotTone} pulse={p.enabled && !isAbnormal && !isWaiting} />
                      <span className="provider-state">{stateLabel(p.state)}</span>
                    </div>
                    <div className="provider-meta">
                      <span>语言: {p.languages.map((l) => langLabel(l, true)).join(' / ')}</span>
                      <span>{p.credential_configured === null ? '无需凭证' : p.credential_configured ? '凭证已配置' : '凭证未配置'}</span>
                      <span className="muted">{p.kind === 'custom' ? '配额用尽会自动等待并恢复' : '仅做下载前节流，不参与配额等待'}</span>
                      {p.fail_count > 0 && <span className="warn-text">失败 {p.fail_count} 次</span>}
                      {p.cooldown_until && <span className="warn-text">冷却至 {formatTime(p.cooldown_until)}</span>}
                      {isWaiting && p.wait_until && <span className="warn-text">约 {countdown(p.wait_until)} 秒后恢复</span>}
                    </div>
                    <div className="provider-rate">
                      <label title="窗口内最多请求次数；降低可减少被站点限流；0 表示不限速">
                        配额
                        <input className="config-input rate-input" type="number" min={0} step={1}
                          value={rate.count}
                          onChange={(e) => setRateDraft((prev) => ({ ...prev, [p.name]: { ...rate, count: e.target.value } }))} />
                        <span className="muted">次 /</span>
                        <input className="config-input rate-input" type="number" min={1} step={1}
                          value={rate.window}
                          onChange={(e) => setRateDraft((prev) => ({ ...prev, [p.name]: { ...rate, window: e.target.value } }))} />
                        <select className="config-input rate-unit"
                          value={rate.unit}
                          onChange={(e) => setRateDraft((prev) => ({ ...prev, [p.name]: { ...rate, unit: e.target.value as RateUnit } }))}>
                          <option value="seconds">秒</option>
                          <option value="minutes">分钟</option>
                          <option value="hours">小时</option>
                          <option value="days">天</option>
                        </select>
                        {p.rate_limit.is_default && <Badge tone="muted">默认</Badge>}
                      </label>
                      {rateChanged && (
                        <button className="btn btn-sm btn-primary" onClick={() => saveRateLimit(p)} disabled={rateBusy === p.name}>
                          {rateBusy === p.name ? '保存中…' : '保存'}
                        </button>
                      )}
                    </div>
                    {q && (() => {
                      const remaining = remoteRemaining(q.remote)
                      if (remaining !== null) return <div className="provider-quota"><span className="score-chip">远端剩余：{remaining}</span></div>
                      if (q.remote && Object.keys(q.remote).length > 0) return <div className="provider-quota"><span className="muted">远端已同步</span></div>
                      return null
                    })()}
                  </div>
                  <div className="provider-actions">
                    <button className={`toggle ${p.enabled ? 'on' : ''}`} onClick={() => toggle(p)} disabled={busy === p.name}
                      title={p.enabled ? '点击禁用' : '点击启用'}><span /></button>
                    {hasCred && <button className={`btn btn-sm ${draftChanged ? 'btn-primary' : ''}`} onClick={() => openCredentials(p)}
                      title="管理该源的凭证">{credOpen === p.name ? '收起凭证' : '凭证'}</button>}
                    <button className="btn btn-sm" onClick={() => test(p)} disabled={busy === p.name}>测试</button>
                    <button className="btn btn-sm btn-ghost" onClick={() => viewQuota(p)}>配额</button>
                    {(isAbnormal || isWaiting) && <button className="btn btn-sm btn-ghost" onClick={() => resetHealth(p)}>
                      {isWaiting ? '解除等待' : '解熔断'}</button>}
                  </div>
                </div>
                {credOpen === p.name && hasCred && (
                  <div className="credential-panel">
                    <div className="credential-hint">凭证加密存储，仅在该源需要时读取；保存后即时生效，无需重启。</div>
                    {p.credential_fields.map((f) => (
                      <div key={f.key} className="credential-field">
                        <label>{f.label}</label>
                        <div className="credential-controls">
                          <input className="config-input" type={isRevealed(f.key) ? 'text' : 'password'}
                            value={fieldValue(f)} placeholder={f.configured ? '已配置（留空清除）' : '未设置'}
                            onChange={(e) => setField(f.key, e.target.value)} />
                          <button className="btn btn-sm btn-ghost"
                            onClick={() => toggleReveal(f.key, credDraft[f.key] ?? f.masked, (m) => push(m, 'error'))}
                            title={isRevealed(f.key) ? '隐藏' : '显示'}>
                            {isRevealed(f.key) ? '隐藏' : '显示'}
                          </button>
                          {f.test_provider && (
                            <button className="btn btn-sm" onClick={() => testCredential(f)}>{credTest[f.key] || '测试'}</button>
                          )}
                        </div>
                      </div>
                    ))}
                    <div className="credential-actions">
                      <button className="btn btn-sm btn-primary" onClick={() => saveCredentials(p)} disabled={credSaving}>
                        {credSaving ? '保存中…' : '保存凭证'}
                      </button>
                      <button className="btn btn-sm btn-ghost" onClick={() => openCredentials(p)}>取消</button>
                    </div>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}

      <p className="hint-block">
        说明：凭证可直接在各源卡片内「凭证」处管理；配额表示「窗口内最多 N 次请求」，降低可减少被站点限流。
        自建源配额用尽会自动等待并恢复，期间改用其他可用源；原生源仅做下载前节流，不参与配额等待。
        ASSRT 默认 20 次/60 秒（官方初始配额），可直接修改；0 表示不限速。
      </p>
    </div>
  )
}

const UNIT_SECONDS: Record<RateUnit, number> = {
  seconds: 1, minutes: 60, hours: 3600, days: 86400,
}
function unitLabel(u: RateUnit): string {
  return { seconds: '秒', minutes: '分钟', hours: '小时', days: '天' }[u]
}
function unitFromSeconds(seconds: number): RateUnit {
  if (seconds >= 86400 && seconds % 86400 === 0) return 'days'
  if (seconds >= 3600 && seconds % 3600 === 0) return 'hours'
  if (seconds >= 60 && seconds % 60 === 0) return 'minutes'
  return 'seconds'
}
function windowInUnit(seconds: number, unit: RateUnit): number {
  return Math.round(seconds / UNIT_SECONDS[unit])
}
function draftFromRateLimit(rl: { count: number; window_seconds: number }): RateDraft {
  const unit = unitFromSeconds(rl.window_seconds || 60)
  return { count: String(rl.count ?? 0), window: String(windowInUnit(rl.window_seconds || 60, unit)), unit }
}
function parseUtc(iso: string): number {
  // 后端的值是 naive UTC。新接口已带 Z；兼容旧接口返回的不带标记的值。
  const marked = /(?:Z|[+-]\d{2}:\d{2})$/.test(iso) ? iso : `${iso}Z`
  return new Date(marked).getTime()
}
function countdown(iso: string): number {
  const remain = Math.ceil((parseUtc(iso) - Date.now()) / 1000)
  return Math.max(0, remain)
}
function stateLabel(s: string): string {
  const map: Record<string, string> = { OK: '健康', THROTTLED: '限流中', WAITING: '配额等待' }
  return map[s] || s
}
function formatTime(iso: string): string {
  try { return new Date(parseUtc(iso)).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }) } catch { return iso }
}
