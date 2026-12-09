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
  ExcludeMode,
  GapGeometry,
  PolygonGeometry,
  Zone,
  ZoneAge,
  ZoneExcludeAs,
  ZoneFeatureCollection,
  ZoneKind,
} from '../types'

const ZONE_KINDS: readonly ZoneKind[] = ['exclude', 'age']
export const ZONE_AGE_VALUES: readonly ZoneAge[] = ['mature', 'mid', 'young']
export const ZONE_EXCLUDE_AS_VALUES: readonly ZoneExcludeAs[] = ['road', 'water']
export const EXCLUDE_MODES: readonly ExcludeMode[] = ['undeveloped', 'road', 'water']
const ZONE_ID_PREFIX: Record<ZoneKind, string> = { exclude: 'X', age: 'A' }

/**
 * 排除区三档用途的大白话文案与地图配色（2026-12-09 人工分区第 3 片）。
 *
 * 原则：面向现场用户说人话，点「画排除区」就能直接选普通不种 / 道路 / 水体。
 */
export const EXCLUDE_ZONE_META: Record<
  ExcludeMode,
  {
    label: string
    labelEn: string
    short: string
    shortEn: string
    desc: string
    descEn: string
    color: string
  }
> = {
  undeveloped: {
    label: '不种（排除）',
    labelEn: 'Skip (No Planting)',
    short: '排除区',
    shortEn: 'Exclude',
    desc: '这片地不补种（如林边、陡坡、办公区），算作非种植区',
    descEn: 'Excluded from planting (e.g. forest edge, slope, office)',
    color: '#ff5a5f',
  },
  road: {
    label: '道路',
    labelEn: 'Road',
    short: '道路',
    shortEn: 'Road',
    desc: '标为已知道路，硬切跨过的空地、不排补种点',
    descEn: 'Marked as known road — splits crossing gaps with zero planting points',
    color: '#94a3b8',
  },
  water: {
    label: '水体 / 沟渠',
    labelEn: 'Water / Ditch',
    short: '水体',
    shortEn: 'Water',
    desc: '水塘、水渠或排水沟，标为水体、切开空地、不排补种点',
    descEn: 'Pond, canal, or drain — marked as water with zero planting points',
    color: '#38bdf8',
  },
}

/**
 * 树龄分区的大白话文案与地图配色（2026-12-07 人工分区第 2 片）。
 *
 * 原则：面向现场用户说人话，不出现 CHM / 阈值 / 占领半径 / 严格模式等算法术语。
 */
export const AGE_ZONE_META: Record<
  ZoneAge,
  {
    label: string
    labelEn: string
    short: string
    shortEn: string
    desc: string
    descEn: string
    color: string
  }
> = {
  mature: {
    label: '大树 / 刚清完的空地',
    labelEn: 'Tall Palms / Cleared Land',
    short: '大树/空地',
    shortEn: 'Tall/Cleared',
    desc: '只认高大油棕，地上的矮杂草和草堆都算空地',
    descEn: 'Only tall palms count as trees; low weeds and brush count as open gaps',
    color: '#f59e0b',
  },
  mid: {
    label: '中等树',
    labelEn: 'Medium Palms',
    short: '中等树',
    shortEn: 'Medium',
    desc: '半大油棕，按中等高度来认树',
    descEn: 'Half-grown palms recognized by medium canopy height',
    color: '#8b5cf6',
  },
  young: {
    label: '新种小苗',
    labelEn: 'Young Seedlings',
    short: '小苗区',
    shortEn: 'Young',
    desc: '刚种的小油棕苗，重点保护小苗不被当成空地',
    descEn: 'Newly planted seedlings protected from being marked as empty gaps',
    color: '#22c55e',
  },
}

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
    features: zones.map((z) => {
      const properties: { zone_id: string; kind: ZoneKind; age?: ZoneAge; as?: ZoneExcludeAs } = {
        zone_id: z.id,
        kind: z.kind,
      }
      if (z.kind === 'age' && z.age) properties.age = z.age
      if (z.kind === 'exclude' && z.as && ZONE_EXCLUDE_AS_VALUES.includes(z.as)) {
        properties.as = z.as
      }
      return { type: 'Feature', geometry: z.geometry, properties }
    }),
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
 * 任务文件里的分区 → store。宽容解析：不是 FeatureCollection、不认识的类型、缺少有效树龄、
 * 不是多边形的一律跳过（以后版本写进去的新分区类型，被这一版读到时不能误当成排除区）。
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
    let age: ZoneAge | undefined
    let asKind: ZoneExcludeAs | undefined
    if (kind === 'age') {
      const rawAge = props.age as ZoneAge
      if (!ZONE_AGE_VALUES.includes(rawAge)) continue
      age = rawAge
    } else if (kind === 'exclude') {
      const rawAs = props.as as ZoneExcludeAs
      if (ZONE_EXCLUDE_AS_VALUES.includes(rawAs)) asKind = rawAs
    }
    const id =
      typeof props.zone_id === 'string' && props.zone_id ? props.zone_id : nextZoneId(out, kind)
    out.push({
      id,
      kind,
      ...(age ? { age } : {}),
      ...(asKind ? { as: asKind } : {}),
      geometry,
    })
  }
  return out
}
