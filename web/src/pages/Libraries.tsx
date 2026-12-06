import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api'
import type { Library } from '../types'
import { Badge, Card, Empty, ErrorBox, PageHead, Spinner, type ToastPush } from '../components/ui'
import { LibraryFormFields, parseCronParts, type LibraryFormState } from '../components/LibraryFormFields'

const emptyForm = (): LibraryFormState => ({
  root_path: '', name: '', scan_cron: '0 3 * * *',
  cron_kind: 'daily', cron_hour: 3, cron_minute: 0, cron_interval: 5, cron_weekday: 0,
  scan_depth: 3, exclude_text: '',
})

function parsePatterns(text: string): string[] {
  return text.split(/[\n,]/).map((s) => s.trim()).filter(Boolean)
}

export default function Libraries({ push }: { push: ToastPush }) {
  const [libs, setLibs] = useState<Library[] | null>(null)
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [form, setForm] = useState<LibraryFormState>(emptyForm)
  const [scanning, setScanning] = useState<number | null>(null)
  const [editing, setEditing] = useState<number | null>(null)
  const [editForm, setEditForm] = useState<LibraryFormState>(emptyForm)
  const [saving, setSaving] = useState(false)
  const navigate = useNavigate()

  const load = useCallback(async () => {
    try { setLibs((await api.get<{ items: Library[] }>('/api/libraries')).items); setError('') }
    catch (e) { setError((e as Error).message) }
  }, [])
  useEffect(() => { load() }, [load])

  async function create(e: FormEvent) {
    e.preventDefault()
    try {
      await api.post('/api/libraries', {
        root_path: form.root_path, name: form.name, scan_cron: form.scan_cron,
        scan_depth: form.scan_depth, exclude_patterns: parsePatterns(form.exclude_text),
      })
      push('媒体库已添加'); setShowForm(false); setForm(emptyForm())
      load()
    } catch (err) { push((err as Error).message, 'error') }
  }

  function openEdit(lib: Library) {
    if (editing === lib.id) { setEditing(null); return }
    setEditing(lib.id)
    const cron = parseCronParts(lib.scan_cron)
    setEditForm({
      root_path: lib.root_path, name: lib.name, scan_cron: lib.scan_cron,
      cron_kind: cron.kind, cron_hour: cron.hour, cron_minute: cron.minute,
      cron_interval: cron.interval, cron_weekday: cron.weekday,
      scan_depth: lib.scan_depth, exclude_text: (lib.exclude_patterns || []).join('\n'),
    })
  }

  async function saveEdit(lib: Library) {
    setSaving(true)
    try {
      const r = await api.patch<Library>(`/api/libraries/${lib.id}`, {
        root_path: editForm.root_path, name: editForm.name, scan_cron: editForm.scan_cron,
        scan_depth: editForm.scan_depth, exclude_patterns: parsePatterns(editForm.exclude_text),
      })
      push(`${r.name || '媒体库'} 配置已保存`)
      setEditing(null)
      load()
    } catch (e) { push((e as Error).message, 'error') }
    finally { setSaving(false) }
  }

  async function toggleEnabled(lib: Library) {
    try {
      await api.patch(`/api/libraries/${lib.id}`, { enabled: !lib.enabled })
      push(`${lib.name || '媒体库'} 已${lib.enabled ? '禁用' : '启用'}`); load()
    } catch (e) { push((e as Error).message, 'error') }
  }

  async function scan(id: number, mode: 'incremental' | 'full') {
    setScanning(id)
    const label = mode === 'full' ? '全量' : '增量'
    try {
      const r = await api.post<{
        job_id: number
        deduplicated: boolean
        existing_mode: string
      }>(`/api/libraries/${id}/scan?mode=${mode}`)
      if (r.deduplicated) {
        const existing = r.existing_mode === 'full' ? '全量' : '增量'
        push(`该媒体库已有进行中的${existing}扫描任务 #${r.job_id}，本次${label}扫描未创建`,
          mode === 'full' && r.existing_mode !== 'full' ? 'error' : 'ok')
      } else {
        push(`${label}扫描任务 #${r.job_id} 已创建`)
      }
      load()
      navigate(`/jobs?job=${r.job_id}`)
    } catch (e) { push((e as Error).message, 'error') }
    finally { setScanning(null) }
  }

  function fullScan(id: number) {
    if (!confirm('全量扫描会重新解析该库的全部视频，约 1 秒/部，期间任务队列被占用。'
      + '所有「字幕异常」标记会被清除为「已扫描」，且不会触发自动下载。'
      + '若存储未挂载，本轮会把全部视频标为文件失联。确定继续吗？')) return
    void scan(id, 'full')
  }

  async function remove(id: number) {
    if (!confirm('删除媒体库会同时移除其下所有视频记录（不会删除媒体文件），确定吗？')) return
    try { await api.delete(`/api/libraries/${id}`); push('已删除'); load() }
    catch (e) { push((e as Error).message, 'error') }
  }

  return (
    <div className="page">
      <PageHead title="媒体库" subtitle="管理要扫描的媒体目录；每库独立设置扫盘时间、扫描深度与排除规则"
        actions={<button className="btn btn-primary" onClick={() => setShowForm((v) => !v)}>
          {showForm ? '取消' : '+ 添加媒体库'}
        </button>} />

      {showForm && (
        <Card title="添加媒体库">
          <form onSubmit={create} className="form-grid">
            <LibraryFormFields form={form}
              onChange={(field, value) => setForm((prev) => ({ ...prev, [field]: value }))} />
            <div className="full form-actions">
              <button type="submit" className="btn btn-primary">添加</button>
            </div>
          </form>
        </Card>
      )}

      {!libs ? (error ? <ErrorBox message={error} onRetry={load} /> : <Spinner />) : libs.length === 0 ? (
        <Card><Empty text="还没有媒体库" hint="添加一个目录开始自动下载字幕" /></Card>
      ) : (
        <div className="lib-list">
          {libs.map((lib) => {
            const isEditing = editing === lib.id
            return (
              <Card key={lib.id} title={lib.name || '未命名媒体库'} subtitle={lib.root_path}
                actions={
                  <div className="row-gap">
                    <Badge tone={lib.enabled ? 'ok' : 'muted'}>{lib.enabled ? '已启用' : '已禁用'}</Badge>
                    <button className={`btn btn-sm ${isEditing ? 'btn-primary' : ''}`} onClick={() => openEdit(lib)}>
                      {isEditing ? '收起配置' : '配置'}
                    </button>
                    <button className="btn btn-sm btn-ghost" onClick={() => toggleEnabled(lib)}>
                      {lib.enabled ? '禁用' : '启用'}
                    </button>
                    <button className="btn btn-sm" onClick={() => scan(lib.id, 'incremental')} disabled={scanning === lib.id}>
                      {scanning === lib.id ? '扫描中…' : '⟳ 立即扫描'}
                    </button>
                    <button className="btn btn-sm btn-ghost" onClick={() => fullScan(lib.id)} disabled={scanning === lib.id}>
                      全量扫描
                    </button>
                    <button className="btn btn-sm btn-danger-ghost" onClick={() => remove(lib.id)}>删除</button>
                  </div>
                }>
                <div className="lib-meta">
                  <span><strong>定时：</strong>{lib.scan_cron}</span>
                  <span><strong>深度：</strong>{lib.scan_depth ?? '不限'}</span>
                  <span><strong>排除：</strong>{(lib.exclude_patterns || []).length ? lib.exclude_patterns.join(', ') : '无'}</span>
                  <span><strong>ID：</strong>{lib.id}</span>
                </div>
                {lib.last_scan && lib.last_scan_at && (
                  <div className="lib-meta">
                    <span><strong>上次扫描：</strong>{lib.last_scan.mode === 'full' ? '全量' : '增量'}</span>
                    <span>{new Date(lib.last_scan_at).toLocaleString()}</span>
                    <span>耗时 {lib.last_scan.duration_s}s</span>
                    <span>新增 {lib.last_scan.added}</span>
                    <span>变更 {lib.last_scan.changed}</span>
                    <span>版本重解 {lib.last_scan.reparsed}</span>
                    <span>复用 {lib.last_scan.reused}</span>
                    <span>失败 {lib.last_scan.failed}</span>
                    <span>失联 {lib.last_scan.missing}</span>
                    <span>跳过 {lib.last_scan.skipped_unstable}</span>
                    <span>移动 {lib.last_scan.moved}</span>
                    <span>发现字幕 {lib.last_scan.subtitles_found}</span>
                    <span>移除字幕 {lib.last_scan.subtitles_removed}</span>
                    {lib.last_scan.unreadable_dirs?.length ? (
                      <span className="warn-text" title={lib.last_scan.unreadable_dirs.join('\n')}>
                        {lib.last_scan.unreadable_dirs.length} 个目录读取失败（本轮未标记失联）
                      </span>
                    ) : null}
                  </div>
                )}
                {isEditing && (
                  <div className="lib-edit">
                    <div className="credential-hint">配置仅对当前媒体库生效，保存后下次扫描按新规则执行。</div>
                    <div className="form-grid">
                      <LibraryFormFields form={editForm}
                        onChange={(field, value) => setEditForm((prev) => ({ ...prev, [field]: value }))} />
                    </div>
                    <div className="credential-actions">
                      <button className="btn btn-sm btn-primary" onClick={() => saveEdit(lib)} disabled={saving}>
                        {saving ? '保存中…' : '保存配置'}
                      </button>
                      <button className="btn btn-sm btn-ghost" onClick={() => setEditing(null)}>取消</button>
                    </div>
                  </div>
                )}
              </Card>
            )
          })}
        </div>
      )}

      <p className="hint-block">
        说明：扫盘时间使用 5 段 cron（分 时 日 月 周），如 <code>0 3 * * *</code> 表示每天 03:00。
        扫描深度从媒体库根目录算起，1 表示只扫描根目录。排除规则为 glob 风格，支持 <code>*</code> / <code>?</code>，
        命中相对路径或文件名即跳过；隐藏目录与 sample 目录始终跳过。
      </p>
    </div>
  )
}
