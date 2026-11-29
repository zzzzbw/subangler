// 媒体库新增/编辑共用的表单字段，避免两处逐字重复。
import FolderPicker from './FolderPicker'

export type LibraryFormState = {
  root_path: string
  name: string
  scan_cron: string
  scan_depth: number
  exclude_text: string
}

export function LibraryFormFields({ form, onChange }: {
  form: LibraryFormState
  onChange: (field: keyof LibraryFormState, value: string | number) => void
}) {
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
        <span>扫盘时间（cron）</span>
        <input value={form.scan_cron} onChange={(e) => onChange('scan_cron', e.target.value)}
          placeholder="0 3 * * *" />
      </label>
      <label className="field">
        <span>扫描深度 <em>1 = 仅根目录</em></span>
        <input type="number" min={1} max={20} value={form.scan_depth}
          onChange={(e) => onChange('scan_depth', Number(e.target.value))} />
      </label>
      <label className="field full">
        <span>排除规则 <em>glob 风格，每行一条或逗号分隔，如 *sample*、*/@eaDir/*</em></span>
        <textarea rows={3} value={form.exclude_text}
          onChange={(e) => onChange('exclude_text', e.target.value)}
          placeholder={"*sample*\n*/@eaDir/*\n*.nfo"} />
      </label>
    </>
  )
}
