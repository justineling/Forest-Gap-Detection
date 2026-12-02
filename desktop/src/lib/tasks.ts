import type { TaskView } from '../api/backend'
import type { Locale } from './i18n'

export type TaskPhase =
  | 'running'
  | 'queued'
  | 'error'
  | 'exported'
  | 'reviewed'
  | 'reviewing'
  | 'ready_review'
  | 'idle'

export interface TaskPhaseMeta {
  phase: TaskPhase
  label: string
  tone: 'signal' | 'warn' | 'error' | 'ok' | 'dim'
}

export function taskPhase(t: TaskView): TaskPhase {
  if (t.status === 'running' || t.queue_position === 0) return 'running'
  if (t.status === 'queued' || (t.queue_position != null && t.queue_position > 0)) return 'queued'
  if (t.status === 'error') return 'error'
  if (t.exported_at > 0) return 'exported'
  if (t.gaps_exists || t.status === 'done') {
    if (t.review_total > 0 && t.reviewed_count >= t.review_total) return 'reviewed'
    if (t.reviewed_count > 0) return 'reviewing'
    return 'ready_review'
  }
  return 'idle'
}

export function taskPhaseMeta(t: TaskView, locale: Locale = 'zh'): TaskPhaseMeta {
  const phase = taskPhase(t)
  const zh: Record<TaskPhase, Omit<TaskPhaseMeta, 'phase'>> = {
    running: { label: '检测中', tone: 'signal' },
    queued: { label: `排队 #${t.queue_position ?? 1}`, tone: 'warn' },
    error: { label: '检测失败', tone: 'error' },
    exported: { label: '已导出', tone: 'ok' },
    reviewed: { label: '已复核', tone: 'ok' },
    reviewing: { label: '复核中', tone: 'signal' },
    ready_review: { label: '待复核', tone: 'warn' },
    idle: { label: '待检测', tone: 'dim' },
  }
  const en: Record<TaskPhase, Omit<TaskPhaseMeta, 'phase'>> = {
    running: { label: 'Detecting', tone: 'signal' },
    queued: { label: `Queued #${t.queue_position ?? 1}`, tone: 'warn' },
    error: { label: 'Failed', tone: 'error' },
    exported: { label: 'Exported', tone: 'ok' },
    reviewed: { label: 'Reviewed', tone: 'ok' },
    reviewing: { label: 'Reviewing', tone: 'signal' },
    ready_review: { label: 'Ready to Review', tone: 'warn' },
    idle: { label: 'Pending Detect', tone: 'dim' },
  }
  const map = locale === 'en' ? en : zh
  return { phase, ...map[phase] }
}

/** 任务是否可被勾选加入批量检测队列 */
export function canBatchDetect(t: TaskView): boolean {
  return t.image_exists && t.status !== 'running' && t.status !== 'queued' && t.queue_position == null
}

export interface TaskStatsSummary {
  total: number
  running: number
  queued: number
  readyReview: number
  exported: number
  idle: number
}

export function summarizeTaskStats(tasks: TaskView[]): TaskStatsSummary {
  const out: TaskStatsSummary = {
    total: tasks.length,
    running: 0,
    queued: 0,
    readyReview: 0,
    exported: 0,
    idle: 0,
  }
  for (const t of tasks) {
    const p = taskPhase(t)
    if (p === 'running') out.running++
    else if (p === 'queued') out.queued++
    else if (p === 'exported') out.exported++
    else if (p === 'ready_review' || p === 'reviewing' || p === 'reviewed') out.readyReview++
    else out.idle++
  }
  return out
}

export type TaskFilterTab = 'all' | 'idle' | 'review' | 'exported'

export function filterTasks(
  tasks: TaskView[],
  tab: TaskFilterTab,
  query: string,
): TaskView[] {
  const q = query.trim().toLowerCase()
  return tasks.filter((t) => {
    const p = taskPhase(t)
    if (tab === 'idle' && p !== 'idle' && p !== 'error' && p !== 'running' && p !== 'queued') {
      return false
    }
    if (tab === 'review' && p !== 'ready_review' && p !== 'reviewing' && p !== 'reviewed') {
      return false
    }
    if (tab === 'exported' && p !== 'exported') {
      return false
    }
    if (q) {
      const hay = `${t.name} ${t.job} ${t.image} ${t.notes ?? ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
}

export function formatRelativeTime(unixSec: number, nowSec = Math.floor(Date.now() / 1000), locale: Locale = 'zh'): string {
  if (!unixSec || unixSec <= 0) return locale === 'en' ? '—' : '—'
  const diff = Math.max(0, nowSec - unixSec)
  if (diff < 60) return locale === 'en' ? 'Just now' : '刚刚'
  if (diff < 3600) {
    const m = Math.floor(diff / 60)
    return locale === 'en' ? `${m}m ago` : `${m} 分钟前`
  }
  if (diff < 86400) {
    const h = Math.floor(diff / 3600)
    return locale === 'en' ? `${h}h ago` : `${h} 小时前`
  }
  const d = Math.floor(diff / 86400)
  if (d < 30) return locale === 'en' ? `${d}d ago` : `${d} 天前`
  const dt = new Date(unixSec * 1000)
  return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`
}

export function basenameOf(path: string): string {
  const clean = path.replace(/[\\/]+$/, '')
  const parts = clean.split(/[\\/]/)
  return parts[parts.length - 1] || path
}

/** 与 Rust `job_layout::sanitize_job` 同规则，把展示名称规范化为预期区块目录名 */
export function sanitizeTaskJobName(raw: string): string {
  const lowered = raw.toLowerCase()
  let out = ''
  let lastDash = false
  for (const ch of lowered) {
    const isOk = /[a-z0-9._-]/.test(ch)
    if (isOk && !(ch === '-' && lastDash)) {
      out += ch
      lastDash = ch === '-'
    } else if (!isOk && !lastDash) {
      out += '-'
      lastDash = true
    }
  }
  const trimmed = out.replace(/^-+|-+$/g, '').slice(0, 40).replace(/-+$/g, '')
  return trimmed || 'block'
}

/** 实际输出目录 `output/<job>` 是否与任务显示名不一致（如避让重名加了 `-2` 后缀） */
export function jobDiffersFromName(t: Pick<TaskView, 'name' | 'job'>): boolean {
  const job = (t.job ?? '').trim().toLowerCase()
  if (!job) return false
  return job !== sanitizeTaskJobName(t.name)
}
