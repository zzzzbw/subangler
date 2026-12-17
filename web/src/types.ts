// 与后端 API 对齐的类型定义。

export interface UserInfo {
  id: number
  username: string
}

export interface ConfigItem {
  key: string
  value: unknown
  value_type: 'str' | 'int' | 'bool' | 'json'
  sensitive: boolean
  description: string
  masked: boolean
}

export interface ConfigAuditItem {
  id: number
  key: string
  old_value: unknown
  new_value: unknown
  summary?: string
  operator: string
  changed_at: string
}

export interface BridgeRequestItem {
  id: number
  created_at: string | null
  raw_path: string
  resolved_path: string
  video_type: number | null
  is_bluray: boolean
  result: string
  message: string | null
  job_id: number | null
}

export interface ScanSummary {
  mode: string
  duration_s: number
  added: number
  changed: number
  reparsed: number
  reused: number
  failed: number
  skipped_unstable: number
  missing: number
  moved: number
  subtitles_found: number
  subtitles_removed: number
  unreadable_dirs: string[]
  auto_download_job_id: number | null
}

export interface Library {
  id: number
  root_path: string
  name: string
  scan_cron: string
  scan_depth: number
  exclude_patterns: string[]
  enabled: boolean
  last_scan_at?: string | null
  last_scan?: ScanSummary | null
}

export interface SubtitleInfo {
  language: string
  provider: string
  score: number
  path: string
  is_manual: boolean
}

export interface Video {
  id: number
  library_id: number
  path: string
  title: string | null
  year: number | null
  season: number | null
  episode: number | null
  status: string
  fps: number | null
  embedded_langs: string | null
  subtitles: SubtitleInfo[]
}

export interface Job {
  id: number
  type: string
  state: 'PENDING' | 'RUNNING' | 'SUCCESS' | 'PARTIAL' | 'FAILED'
  progress: number
  error_code: string | null
  error_message: string | null
  created_at: string | null
  finished_at: string | null
}

export interface Decision {
  id: number
  step: string
  provider: string | null
  language: string | null
  score: number | null
  reason: string | null
  candidates: unknown
  latency_ms: number | null
  created_at: string | null
}

export interface Candidate {
  id: number
  video_id: number
  language: string
  provider: string
  external_id: string
  release_name: string
  fps: number | null
  hearing_impaired: boolean | null
  score: number
  score_breakdown: Record<string, number>
  extra: Record<string, unknown>
  subtype: string | null
  lang_desc: string | null
  status: string
  created_at: string | null
}

export interface ProviderItem {
  name: string
  display_name: string
  kind: 'custom' | 'native'
  languages: string[]
  enabled: boolean
  priority: number
  state: string
  fail_count: number
  cooldown_until: string | null
  wait_until: string | null
  rate_limit: { count: number; window_seconds: number; is_default: boolean }
  credential_configured: boolean | null
  credential_fields: {
    key: string
    label: string
    test_provider: string | null
    masked: string
    configured: boolean
  }[]
}

export interface HealthCheck {
  name: string
  status: 'ok' | 'warn' | 'fail'
  detail: string
  fix: string
}

export interface HealthReport {
  ok: boolean
  summary: { ok: number; warn: number; fail: number }
  checks: HealthCheck[]
}
