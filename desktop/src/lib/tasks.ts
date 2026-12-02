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

/** 比较影像路径用：去掉 `\\?\` 长路径前缀、统一成反斜杠、转小写（Windows 路径不区分大小写） */
export function normImagePath(p: string): string {
  return (p ?? '').trim().replace(/^\\\\\?\\/, '').replace(/\//g, '\\').toLowerCase()
}

/** 影像所在文件夹的名字（同名影像放在不同文件夹时，用它区分） */
export function parentDirName(path: string): string {
  const parts = (path ?? '').replace(/^\\\\\?\\/, '').replace(/[\\/]+$/, '').split(/[\\/]/)
  return parts.length >= 2 ? parts[parts.length - 2] : ''
}

export interface ImageSibling {
  id: string
  name: string
  job: string
  image: string
  /** 与本任务是同一个文件（路径相同），而不只是同名 */
  samePath: boolean
  /** 与本任务写同一个输出目录 → 检测结果会互相覆盖 */
  sameDir: boolean
}

/**
 * 同名影像（按文件名比，不分大小写）的其他任务。
 *
 * ⚠️ 只比文件名、不比内容（比内容要读几个 GB）：两次不同航飞恰好同名（如都叫 result.tif）也会被列进来，
 * 所以界面上写"同名影像"而不是"同一影像"（2026-12-02 用户追问后改）。
 *
 * 2026-12-02 用户反馈：多个任务做同一个 tif 时，分不清每个任务的结果在哪个目录（wgr17 / wgr17-2 …）。
 * 目录规则在 Rust `job_id_for_output`：同名不同路径的影像会自动加 `-2` 后缀避让，互不覆盖；
 * 这里只负责把"谁和谁是同一张图、各自写哪个目录、有没有共用目录"算出来给任务卡显示。
 * 返回 Map<任务 id, 其他同名任务>，只收录确实有兄弟任务的。
 */
export function sameImageSiblings(
  tasks: Array<Pick<TaskView, 'id' | 'name' | 'job' | 'image'>>,
): Map<string, ImageSibling[]> {
  const byName = new Map<string, typeof tasks>()
  for (const t of tasks) {
    const key = basenameOf(normImagePath(t.image))
    if (!key) continue
    const arr = byName.get(key) ?? []
    arr.push(t)
    byName.set(key, arr)
  }
  const out = new Map<string, ImageSibling[]>()
  for (const group of byName.values()) {
    if (group.length < 2) continue
    for (const t of group) {
      out.set(
        t.id,
        group
          .filter((o) => o.id !== t.id)
          .map((o) => ({
            id: o.id,
            name: o.name,
            job: o.job,
            image: o.image,
            samePath: normImagePath(o.image) === normImagePath(t.image),
            sameDir: !!o.job && o.job.toLowerCase() === (t.job ?? '').toLowerCase(),
          })),
      )
    }
  }
  return out
}

/** 实际输出目录 `output/<job>` 是否与任务显示名不一致（如避让重名加了 `-2` 后缀） */
export function jobDiffersFromName(t: Pick<TaskView, 'name' | 'job'>): boolean {
  const job = (t.job ?? '').trim().toLowerCase()
  if (!job) return false
  return job !== sanitizeTaskJobName(t.name)
}
