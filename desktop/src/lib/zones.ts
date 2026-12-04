/**
 * 人工分区的纯函数（人工分区圈选 MVP 第 1 片，2026-12-05）。
 *
 * 两件事：
 * 1. **检测范围可以画多块**：`roi` 从单个 Polygon 扩成 Polygon / MultiPolygon。
 *    只有一块时仍存成 Polygon —— 旧任务、KML 导入、预检、Rust 端都按 Polygon 写过断言，
 *    一块就保持原样，旧数据不用迁移。
 * 2. **排除区**：store 里是 `Zone[]`，存任务 / 传给检测时转成 GeoJSON FeatureCollection。
 *
 * 放在 lib 里、不碰 store，是为了 `npm test` 能直接测。
 */
import type {
  GapGeometry,
  PolygonGeometry,
  Zone,
  ZoneFeatureCollection,
  ZoneKind,
} from '../types'

const ZONE_KINDS: readonly ZoneKind[] = ['exclude']
const ZONE_ID_PREFIX: Record<ZoneKind, string> = { exclude: 'X' }

/** 检测范围拆成一块块多边形（界面列表、删除按序号都用它） */
export function roiParts(roi: GapGeometry | null): PolygonGeometry[] {
  if (!roi) return []
  if (roi.type === 'Polygon') return [roi]
  return roi.coordinates.map((coordinates) => ({ type: 'Polygon', coordinates }))
}

/** 一块块多边形 → 检测范围（0 块 = null，1 块 = Polygon，多块 = MultiPolygon） */
export function roiFromParts(parts: PolygonGeometry[]): GapGeometry | null {
  if (parts.length === 0) return null
  if (parts.length === 1) return parts[0]
  return { type: 'MultiPolygon', coordinates: parts.map((p) => p.coordinates) }
}

/** 再加一块检测范围 */
export function appendRoiPart(roi: GapGeometry | null, part: PolygonGeometry): GapGeometry {
  return roiFromParts([...roiParts(roi), part]) as GapGeometry
}

/** 删掉第 index 块检测范围（越界时原样返回） */
export function removeRoiPart(roi: GapGeometry | null, index: number): GapGeometry | null {
  const parts = roiParts(roi)
  if (index < 0 || index >= parts.length) return roi
  return roiFromParts(parts.filter((_, i) => i !== index))
}

/** 下一个分区编号：同类里最大编号 + 1（删掉 X2 后再画是 X4，不会和日志里的旧 X2 混淆） */
export function nextZoneId(zones: Zone[], kind: ZoneKind): string {
  const prefix = ZONE_ID_PREFIX[kind]
  let max = 0
  for (const z of zones) {
    if (z.kind !== kind || !z.id.startsWith(prefix)) continue
    const n = Number(z.id.slice(prefix.length))
    if (Number.isInteger(n) && n > max) max = n
  }
  return `${prefix}${max + 1}`
}

/** store 里的分区 → 存任务 / 传检测用的 FeatureCollection（没有分区时返回 null，表示"没画"） */
export function zonesToFeatureCollection(zones: Zone[]): ZoneFeatureCollection | null {
  if (zones.length === 0) return null
  return {
    type: 'FeatureCollection',
    features: zones.map((z) => ({
      type: 'Feature',
      geometry: z.geometry,
      properties: { zone_id: z.id, kind: z.kind },
    })),
  }
}

function isPolygon(g: unknown): g is PolygonGeometry {
  const x = g as { type?: unknown; coordinates?: unknown }
  return (
    !!x &&
    x.type === 'Polygon' &&
    Array.isArray(x.coordinates) &&
    Array.isArray(x.coordinates[0]) &&
    (x.coordinates[0] as unknown[]).length >= 4
  )
}

/**
 * 任务文件里的分区 → store。宽容解析：不是 FeatureCollection、不认识的类型、不是多边形的
 * 一律跳过（以后版本写进去的林龄分区，被这一版读到时不能当成排除区误用）。
 */
export function zonesFromFeatureCollection(fc: unknown): Zone[] {
  const feats = (fc as { features?: unknown })?.features
  if (!Array.isArray(feats)) return []
  const out: Zone[] = []
  for (const f of feats) {
    const props = (f as { properties?: Record<string, unknown> })?.properties ?? {}
    const kind = props.kind as ZoneKind
    const geometry = (f as { geometry?: unknown })?.geometry
    if (!ZONE_KINDS.includes(kind) || !isPolygon(geometry)) continue
    const id =
      typeof props.zone_id === 'string' && props.zone_id ? props.zone_id : nextZoneId(out, kind)
    out.push({ id, kind, geometry })
  }
  return out
}
