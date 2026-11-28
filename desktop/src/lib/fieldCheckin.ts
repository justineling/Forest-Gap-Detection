/**
 * 外业手机端回传的补种打卡验收包（`fgd_field_checkin_v1`）解析与统计纯函数。
 * 可独立在 Node 单测运行，供 FieldCheckinDialog 与任务中心复用。
 */

export type FieldCheckinStatus = 'planted' | 'blocked' | 'skipped'

export interface FieldCheckinRecord {
  point_id: string
  gap_id: string
  planned_lon: number
  planned_lat: number
  status: FieldCheckinStatus
  worker: string
  note: string
  checked_at: string
  gps_lon: number | null
  gps_lat: number | null
  gps_accuracy_m: number | null
  offset_m: number | null
  photo: string | null
}

export interface FieldCheckinSummary {
  total_points: number
  checked_count: number
  planted_count: number
  blocked_count: number
  skipped_count: number
  pending_count: number
  photo_count: number
  completion_pct: number
  avg_offset_m: number | null
  workers: string[]
}

export interface FieldCheckinPackage {
  schema: string
  block: string
  exported_at: string
  worker: string
  summary: FieldCheckinSummary
  records: FieldCheckinRecord[]
}

function toNumOrNull(v: unknown): number | null {
  if (typeof v === 'number' && Number.isFinite(v)) return v
  return null
}

function normalizeStatus(raw: unknown): FieldCheckinStatus {
  const s = String(raw ?? '').toLowerCase()
  if (s === 'blocked') return 'blocked'
  if (s === 'skipped') return 'skipped'
  return 'planted'
}

/**
 * 解析并校验外业回传 JSON 字符串，重新汇总权威统计指标（不盲信文件内 summary 字段）。
 */
export function parseFieldCheckin(text: string): FieldCheckinPackage {
  let obj: Record<string, unknown>
  try {
    obj = JSON.parse(text) as Record<string, unknown>
  } catch (e) {
    throw new Error(`无法解析外业回传 JSON：${e instanceof Error ? e.message : String(e)}`)
  }
  if (!obj || typeof obj !== 'object') {
    throw new Error('外业回传文件格式错误：根对象无效')
  }
  const schema = String(obj.schema ?? '')
  if (schema !== 'fgd_field_checkin_v1') {
    throw new Error(`不支持的外业回传版本（期望 fgd_field_checkin_v1，实际：${schema || '空'}）`)
  }
  const rawRecords = Array.isArray(obj.records) ? obj.records : []
  const records: FieldCheckinRecord[] = []
  for (const item of rawRecords) {
    if (!item || typeof item !== 'object') continue
    const r = item as Record<string, unknown>
    const pid = String(r.point_id ?? '').trim()
    if (!pid) continue
    records.push({
      point_id: pid,
      gap_id: String(r.gap_id ?? ''),
      planned_lon: Number(r.planned_lon ?? 0),
      planned_lat: Number(r.planned_lat ?? 0),
      status: normalizeStatus(r.status),
      worker: String(r.worker ?? '').trim() || '外业人员',
      note: String(r.note ?? '').trim(),
      checked_at: String(r.checked_at ?? ''),
      gps_lon: toNumOrNull(r.gps_lon),
      gps_lat: toNumOrNull(r.gps_lat),
      gps_accuracy_m: toNumOrNull(r.gps_accuracy_m),
      offset_m: toNumOrNull(r.offset_m),
      photo: typeof r.photo === 'string' && r.photo.startsWith('data:image/') ? r.photo : null,
    })
  }

  const rawSummary = (obj.summary && typeof obj.summary === 'object'
    ? (obj.summary as Record<string, unknown>)
    : {}) as Record<string, unknown>
  const declaredTotal = Number(rawSummary.total_points ?? 0)
  const totalPoints = Math.max(records.length, Number.isFinite(declaredTotal) ? Math.trunc(declaredTotal) : 0)

  let planted = 0
  let blocked = 0
  let skipped = 0
  let photos = 0
  const offsets: number[] = []
  const workerSet = new Set<string>()
  for (const rec of records) {
    if (rec.status === 'planted') planted++
    else if (rec.status === 'blocked') blocked++
    else if (rec.status === 'skipped') skipped++
    if (rec.photo) photos++
    if (rec.offset_m != null) offsets.push(rec.offset_m)
    if (rec.worker) workerSet.add(rec.worker)
  }

  const avgOffset =
    offsets.length > 0
      ? Math.round((offsets.reduce((a, b) => a + b, 0) / offsets.length) * 100) / 100
      : null
  const pending = Math.max(0, totalPoints - planted - blocked - skipped)
  const completionPct = totalPoints > 0 ? Math.round((planted / totalPoints) * 1000) / 10 : 0

  return {
    schema,
    block: String(obj.block ?? '').trim() || 'unknown',
    exported_at: String(obj.exported_at ?? ''),
    worker: String(obj.worker ?? '').trim(),
    summary: {
      total_points: totalPoints,
      checked_count: records.length,
      planted_count: planted,
      blocked_count: blocked,
      skipped_count: skipped,
      pending_count: pending,
      photo_count: photos,
      completion_pct: completionPct,
      avg_offset_m: avgOffset,
      workers: [...workerSet],
    },
    records,
  }
}

/** 按回传包里的 block 名称自动匹配任务列表中最相符的任务 ID。 */
export function matchTaskIdByBlock(
  tasks: Array<{ id: string; job: string; name: string }>,
  block: string,
): string | null {
  const norm = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, '')
  const target = norm(block)
  if (!target) return null
  for (const t of tasks) {
    if (norm(t.job) === target || norm(t.id) === target || norm(t.name) === target) {
      return t.id
    }
  }
  for (const t of tasks) {
    if (norm(t.name).includes(target) || target.includes(norm(t.job))) {
      return t.id
    }
  }
  return null
}
