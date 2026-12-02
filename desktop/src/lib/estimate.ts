import type {
  EstimateResult,
  GapFeature,
  GapClass,
  PlantingGrid,
  PlantingPoint,
} from '../types'
import { CLASS_STYLES } from './classes'
import {
  distToBoundaryM,
  geometryOrigin,
  insidePoint,
  metersPerDeg,
  pointInGeometry,
  polygonAreaM2,
} from './geometry'

/**
 * 可种植数量估算 —— 双口径（对应 PRD 附录 C · R-P1-7）。
 *
 * 口径 A（面积折算）：`floor(area / 66.67)`。150 株/ha → 单株占地 66.67 m²。
 *   极快，用于拖动/勾选时的即时反馈。
 *
 * 口径 B（网格排坑模拟）：以实测种植规格（株距 8.45 m / 行距 7.32 m / 错行 60°）
 *   在多边形内铺虚拟格点，剔除「距边界 < 安全退让」的点后计数。
 *   这是**能直接放样的点位**，也是最终交付口径。
 *
 * ⚠️ 两个口径的差值本身就是质量指标：若某多边形 `by_grid ≪ by_area`，
 * 说明它形状破碎、或退让把面积吃掉了，UI 应标黄提示人工复核。
 *
 * ⚠️ 本文件的实现是**前端原型版**，在局部等距圆柱近似下计算。
 * 正式版应由 Python 侧用 `GridModel` 的 UTM 绝对坐标实现
 * （见 `docs/01-需求与架构/桌面端交互需求与实现映射.md` §2.2）。
 */

/** 默认目标种植密度（株/公顷） */
export const DEFAULT_TARGET_DENSITY = 150
export const MIN_TARGET_DENSITY = 50
export const MAX_TARGET_DENSITY = 300

/** 快捷密度预设（株/公顷） */
export const DENSITY_PRESETS: Array<{ value: number; label: string; hint: string }> = [
  { value: 120, label: '120', hint: '偏稀（单株占地 83.33 m²）' },
  { value: 136, label: '136', hint: '常见油棕设计密度（单株占地 73.53 m²）' },
  { value: 148, label: '148', hint: '标准设计密度（约 8.5×7.95 m 株行距 · 单株占地 67.57 m²）' },
  { value: 150, label: '150', hint: '默认：本项目实测密度取整口径（单株占地 66.67 m²）' },
  { value: 180, label: '180', hint: '偏密（单株占地 55.56 m²）' },
]

/** 最小起种门槛快捷株数预设（1 表示不限/含单株空缺） */
export const MIN_TREES_PRESETS: Array<{ value: number; label: string; hint: string }> = [
  { value: 1, label: '不限(含单株)', hint: '保留所有可补种块，包含单株空缺' },
  { value: 3, label: '≥3 株', hint: '过滤 1~2 株零星小块' },
  { value: 5, label: '≥5 株', hint: '只补成片空地（砍掉大量零星碎块）' },
  { value: 10, label: '≥10 株', hint: '仅保留较大连片空地' },
]

/** 单株净占地（m²）= 10000 / 150（保留旧常量兼容既有调用方） */
export const SINGLE_TREE_AREA_M2 = 66.67

/** 钳制密度至合法范围 [50, 300]，非法值回退 150 */
export function clampDensity(densityPerHa: number): number {
  if (!Number.isFinite(densityPerHa) || densityPerHa <= 0) return DEFAULT_TARGET_DENSITY
  const clamped = Math.max(MIN_TARGET_DENSITY, Math.min(MAX_TARGET_DENSITY, densityPerHa))
  return Math.round(clamped * 10) / 10
}

/** 按目标密度计算单株理论占地面积（m²）：10,000 / density */
export function singleTreeAreaSqm(densityPerHa = DEFAULT_TARGET_DENSITY): number {
  return 10000 / clampDensity(densityPerHa)
}

/**
 * 最小起种株数 → 最小面积门槛（m²）。
 *
 * ⚠️ 关键边界：`minTrees <= 1`（含 0 或不限）返回 `0`，不滤掉单株空缺 `vacant_slot`
 *    （实测单株空缺面积可能在 30~65 m²，略小于理论单株占地 66.67 m²）。
 */
export function minAreaSqmFromTrees(
  minTrees: number,
  densityPerHa = DEFAULT_TARGET_DENSITY,
): number {
  if (!Number.isFinite(minTrees) || minTrees <= 1) return 0
  return Math.round((minTrees / clampDensity(densityPerHa)) * 10000 * 100) / 100
}

/** 最小面积门槛（m²）→ 对应起种株数（四舍五入，至少 1 株） */
export function treesFromMinAreaSqm(
  minAreaSqm: number,
  densityPerHa = DEFAULT_TARGET_DENSITY,
): number {
  if (!Number.isFinite(minAreaSqm) || minAreaSqm <= 0) return 1
  return Math.max(1, Math.round((minAreaSqm / 10000) * clampDensity(densityPerHa)))
}

/** 起种门槛「株 ↔ 面积」换算用哪个密度：检测格网实测 / 用户填的设计密度 */
export type ThresholdBasis = 'grid' | 'design'

/**
 * 检测格网的实测密度（株/ha）。
 *
 * 格网缺失、没有密度、或密度超出 50~300（格网拟合失败的迹象）时返回 `null`，
 * 调用方据此退回设计密度 —— 不拿一个明显不合理的数去换算门槛。
 */
export function gridDensityOf(
  grid: { density_per_ha?: number } | null | undefined,
): number | null {
  const d = grid?.density_per_ha
  if (typeof d !== 'number' || !Number.isFinite(d)) return null
  if (d < MIN_TARGET_DENSITY || d > MAX_TARGET_DENSITY) return null
  return clampDensity(d)
}

/**
 * 起种门槛换算实际用的密度（2026-12-02）。
 *
 * 门槛有两道判据：面积 ≥ N 株对应的面积，**且**按检测格网数出的点 ≥ N。
 * 株数判据一直按检测格网（点要落在真实树行上，只能用实测的株距、方向、相位）；
 * 面积判据以前按设计密度换算 —— 两边口径不一。WGR17：设计 148 → 5 株 = 338 m²，
 * 格网 157.9 → 5 株 = 317 m²，317~338 m² 之间、格网上放得下 5 株的块会先被面积判据挡掉。
 *
 * 规则：`basis = 'grid'`（默认）且格网可用 → 用格网密度；否则用设计密度。
 * 返回的 `basis` 是**实际生效**的依据（选了格网但没格网时会是 `'design'`）。
 */
export function thresholdDensityOf(
  basis: ThresholdBasis,
  grid: { density_per_ha?: number } | null | undefined,
  designDensity: number,
): { density: number; basis: ThresholdBasis; gridDensity: number | null } {
  const gridDensity = gridDensityOf(grid)
  if (basis === 'grid' && gridDensity !== null) {
    return { density: gridDensity, basis: 'grid', gridDensity }
  }
  return { density: clampDensity(designDensity), basis: 'design', gridDensity }
}

/** 全局面积显示单位：公顷 (ha) 或 平方米 (m²) */
export type AreaUnit = 'ha' | 'm2'

export const AREA_UNIT_KEY = 'fgd.areaUnit.v1'

export function loadAreaUnit(): AreaUnit {
  try {
    const raw = typeof localStorage !== 'undefined' ? localStorage.getItem(AREA_UNIT_KEY) : null
    return raw === 'm2' ? 'm2' : 'ha'
  } catch {
    return 'ha'
  }
}

export function saveAreaUnit(unit: AreaUnit): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(AREA_UNIT_KEY, unit)
  } catch {
    /* 忽略无痕模式/配额异常 */
  }
}

/** 平方米 → 公顷 */
export function sqmToHa(areaSqm: number): number {
  if (!Number.isFinite(areaSqm) || areaSqm <= 0) return 0
  return areaSqm / 10000
}

/** 格式化公顷数：小块 (< 0.1 ha) 保留 3 位小数，大面积保留 2 位小数 */
export function formatHa(areaSqm: number): string {
  const ha = sqmToHa(areaSqm)
  if (ha <= 0) return '0.00 ha'
  return ha < 0.1 ? `${ha.toFixed(3)} ha` : `${ha.toFixed(2)} ha`
}

/** 格式化平方米数：四舍五入取整并带千分位 */
export function formatM2(areaSqm: number): string {
  const safe = Number.isFinite(areaSqm) && areaSqm > 0 ? areaSqm : 0
  return `${Math.round(safe).toLocaleString()} m²`
}

/** 按全局单位（ha 或 m²）统一格式化面积 */
export function formatArea(areaSqm: number, unit: AreaUnit = 'ha'): string {
  return unit === 'm2' ? formatM2(areaSqm) : formatHa(areaSqm)
}

/** 同时格式化公顷与平方米，例如 `26.02 ha（260,200 m²）` */
export function formatAreaBoth(areaSqm: number): string {
  const safe = Number.isFinite(areaSqm) && areaSqm > 0 ? areaSqm : 0
  return `${formatHa(safe)}（${Math.round(safe).toLocaleString()} m²）`
}

/** 按全局主单位优先格式化，并在括号内附带另一单位参考 */
export function formatAreaWithAlt(areaSqm: number, unit: AreaUnit = 'ha'): string {
  const safe = Number.isFinite(areaSqm) && areaSqm > 0 ? areaSqm : 0
  return unit === 'm2'
    ? `${formatM2(safe)}（${formatHa(safe)}）`
    : `${formatHa(safe)}（${formatM2(safe)}）`
}

export interface TreeCountFilter {
  minTrees: number
  countsByGapId?: Record<string, number> | null
}

/**
 * 判断一块空地是否因「低于最小起种门槛」被归入零星小块。
 *
 * 规则（U5）：
 * 1. `minPlantAreaSqm <= 0` → 不筛，一律返回 false；
 * 2. 人工手画的新增块（`manual_add` / `source === 'manual'`）默认保留，避免刚画完就消失；
 * 3. 只作用于「确需补种（definite_plant）」与「待复核（review）」两类补种候选；
 *    道路/水体/林间空隙等非补种类别由用户自己的图层开关控制；
 * 4. 在「按株数（≥K 株）」模式下，若面积虽达标但实际排坑点数 < K 株，同样归入低于门槛过滤。
 */
export function isBelowPlantThreshold(
  f: GapFeature,
  minPlantAreaSqm: number,
  treeFilter?: TreeCountFilter | null,
): boolean {
  if (!Number.isFinite(minPlantAreaSqm) || minPlantAreaSqm <= 0) return false
  const cls = f.properties.class
  if (cls === 'manual_add' || f.properties.source === 'manual') return false
  const grp = CLASS_STYLES[cls]?.group
  if (grp !== 'definite_plant' && grp !== 'review') return false
  const area = f.properties.area_sqm ?? 0
  if (area < minPlantAreaSqm) return true
  if (
    treeFilter &&
    treeFilter.minTrees >= 2 &&
    treeFilter.countsByGapId &&
    cls !== 'uncertain' &&
    Object.prototype.hasOwnProperty.call(treeFilter.countsByGapId, f.properties.gap_id)
  ) {
    return (treeFilter.countsByGapId[f.properties.gap_id] ?? 0) < treeFilter.minTrees
  }
  return false
}

export interface GridSpec {
  plant_pitch_m: number
  row_pitch_m: number
  azimuth_deg: number
  clearance_m: number
  /**
   * 三角形错行沿行方向的偏移（m）。不传则用 `plant_pitch_m / 2`
   * ——实测 `planting_grid.skew_offset_m = 4.225 = 8.45 / 2`，两者一致。
   */
  skew_m?: number
}

/**
 * 实测默认规格（来自 `output/*.geojson` 的 planting_grid / grid_survey）。
 *
 * ⚠️ `clearance_m = 0.5` 是**业务拍板值**（2026-10-17），不是拍脑袋定的：
 *
 * `open_patch` 多边形的边界是周边存活油棕的**树冠叶尖外缘**（本身距老树干
 * 已有约 4.0~4.2 m），而不是树干中心。所以"从多边形边界退让 R"= 新苗距老树干
 * `4.2 + R` 米。
 *
 * 实测 449 块 open_patch 的等效宽度（2A/P，UTM 49N 精算）：
 *   P10 = 2.93 m · P25 = 3.79 m · **P50 = 4.68 m** · P75 = 5.73 m · P90 = 7.27 m
 * 即**过半连片空地是窄条**（单行缺株带的典型净宽约 5~6 m）。
 *
 * 不同退让下的"理论可排点块数"（宽 - 2R > 1 m）：
 *   0.5 m → 437/449 ｜ 1.0 m → 398 ｜ 1.5 m → 308 ｜ **2.0 m → 189** ｜ 3.0 m → 51
 * 排坑实测：0.5 m → 3,594 株 ｜ 1.0 m → 3,009 ｜ **2.0 m → 2,152**
 *
 * → 用 2.0 m 会把最典型的"单行缺株带"整片判为不可种（实测 123 块排坑为 0），
 *   而 0.5 m 时新苗距老树干实际已有 4.5~8.3 m，符合农学要求。
 */
export const DEFAULT_GRID: GridSpec = {
  plant_pitch_m: 8.45,
  row_pitch_m: 7.32,
  azimuth_deg: 0.67,
  clearance_m: 0.5,
}

/** UI 上提供的退让档位（默认 0.5，其余供用户按地块实际情况调整） */
export const CLEARANCE_PRESETS: Array<{ value: number; label: string; hint: string }> = [
  { value: 0.5, label: '0.5 m', hint: '默认：边界已是树冠外缘，实际距老树干 4.5~8.3 m' },
  { value: 1.0, label: '1.0 m', hint: '更保守：适合边界贴得较紧的地块' },
  { value: 2.0, label: '2.0 m', hint: '很保守：会排除大部分窄条单行缺株带' },
]

/** 参与补种估算的类别（＝ by_priority.definite_plant） */
export const PLANTABLE_CLASSES: GapClass[] = ['open_patch', 'vacant_slot', 'manual_add']

export function isPlantable(cls: GapClass): boolean {
  return CLASS_STYLES[cls]?.group === 'definite_plant'
}

export function estimateByArea(
  areaSqm: number,
  targetDensity = DEFAULT_TARGET_DENSITY,
): number {
  const perTree =
    Math.abs(targetDensity - DEFAULT_TARGET_DENSITY) < 1e-9
      ? SINGLE_TREE_AREA_M2
      : singleTreeAreaSqm(targetDensity)
  return Math.floor(areaSqm / perTree)
}

const OPEN_RADIUS_M = 1.8
const OPEN_DIRS: Array<[number, number]> = Array.from({ length: 12 }, (_, k) => {
  const th = (2 * Math.PI * k) / 12
  return [Math.cos(th), Math.sin(th)]
})
// N2 两档树行策略（与 scripts/planting_points.py 完全对齐）：
// false（默认）= 严格对行（0 m 偏离，仅正格点）；true = 允许脱离树行（启用 ≤2.2 m 弹性吸附）
const SNAP_RADIUS_FLEX = 2.2
const SNAP_OFFSETS_FLEX: Array<[number, number, number]> = (() => {
  const out: Array<[number, number, number]> = []
  for (const r of [0.8, 1.5, 2.2]) {
    for (let k = 0; k < 8; k++) {
      const th = (2 * Math.PI * k) / 8
      out.push([r, r * Math.cos(th), r * Math.sin(th)])
    }
  }
  return out
})()

interface LocalPoly {
  rings: Array<Array<[number, number]>>
  bbox: [number, number, number, number]
  ringBboxes: Array<[number, number, number, number]>
}

function ringBboxOf(ring: Array<[number, number]>): [number, number, number, number] {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity
  for (const [x, y] of ring) {
    if (x < x0) x0 = x
    if (y < y0) y0 = y
    if (x > x1) x1 = x
    if (y > y1) y1 = y
  }
  return [x0, y0, x1, y1]
}

function dist2PointToBbox(x: number, y: number, b: [number, number, number, number]): number {
  const dx = x < b[0] ? b[0] - x : x > b[2] ? x - b[2] : 0
  const dy = y < b[1] ? b[1] - y : y > b[3] ? y - b[3] : 0
  return dx * dx + dy * dy
}

function pointInLocalRing(x: number, y: number, ring: Array<[number, number]>): boolean {
  let inside = false
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i]
    const [xj, yj] = ring[j]
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi + 1e-18) + xi) {
      inside = !inside
    }
  }
  return inside
}

function pointInLocalPolys(x: number, y: number, polys: LocalPoly[]): boolean {
  for (const p of polys) {
    const [x0, y0, x1, y1] = p.bbox
    if (x < x0 || x > x1 || y < y0 || y > y1) continue
    if (!pointInLocalRing(x, y, p.rings[0])) continue
    let inHole = false
    for (let h = 1; h < p.rings.length; h++) {
      const [hx0, hy0, hx1, hy1] = p.ringBboxes[h]
      if (x < hx0 || x > hx1 || y < hy0 || y > hy1) continue
      if (pointInLocalRing(x, y, p.rings[h])) {
        inHole = true
        break
      }
    }
    if (!inHole) return true
  }
  return false
}

function distToLocalPolys(x: number, y: number, polys: LocalPoly[]): number {
  let minD2 = Infinity
  for (const p of polys) {
    if (dist2PointToBbox(x, y, p.bbox) >= minD2) continue
    for (let rIdx = 0; rIdx < p.rings.length; rIdx++) {
      if (dist2PointToBbox(x, y, p.ringBboxes[rIdx]) >= minD2) continue
      const ring = p.rings[rIdx]
      for (let i = 0, n = ring.length; i < n; i++) {
        const [ax, ay] = ring[i]
        const [bx, by] = ring[(i + 1) % n]
        const dx = bx - ax
        const dy = by - ay
        const l2 = dx * dx + dy * dy
        const t = l2 > 0 ? Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / l2)) : 0
        const px = ax + t * dx
        const py = ay + t * dy
        const d2 = (x - px) ** 2 + (y - py) ** 2
        if (d2 < minD2) minD2 = d2
      }
    }
  }
  return Math.sqrt(minD2)
}

function opennessLocal(x: number, y: number, polys: LocalPoly[]): number {
  let hits = 0
  for (const [dx, dy] of OPEN_DIRS) {
    if (pointInLocalPolys(x + OPEN_RADIUS_M * dx, y + OPEN_RADIUS_M * dy, polys)) hits++
  }
  return hits / 12
}

/** 单个多边形的网格排坑（局部开阔度过滤 + 两档弹性吸附，与 Python `planting_points` 逐点对齐） */
function gridPointsInFeature(
  f: GapFeature, grid: GridSpec, origin: [number, number],
  cellRect?: [number, number, number, number],
  allowOffRow = false,
): PlantingPoint[] {
  const snapRadius = allowOffRow ? SNAP_RADIUS_FLEX : 0
  const snapOffsets = allowOffRow ? SNAP_OFFSETS_FLEX : []
  const { plant_pitch_m: pitch, row_pitch_m: row, clearance_m: clr } = grid
  // 三角形错行：偶数行偏移半个株距（实测 planting_grid.skew_offset_m = pitch/2）
  const skew = grid.skew_m ?? pitch / 2
  const th = (grid.azimuth_deg * Math.PI) / 180
  const ux = Math.cos(th)
  const uy = Math.sin(th)
  const vx = -Math.sin(th)
  const vy = Math.cos(th)

  const [lon0, lat0] = origin
  const { x: mx, y: my } = metersPerDeg(lat0)
  const toLocal = (p: [number, number]): [number, number] => [(p[0] - lon0) * mx, (p[1] - lat0) * my]
  const toLonLat = (x: number, y: number): [number, number] => [lon0 + x / mx, lat0 + y / my]

  const rawPolys = f.geometry.type === 'Polygon' ? [f.geometry.coordinates] : f.geometry.coordinates
  const localPolys: LocalPoly[] = rawPolys.map((rings) => {
    const lRings = rings.map((r) => r.map((pt) => toLocal([pt[0], pt[1]])))
    const rBoxes = lRings.map(ringBboxOf)
    return { rings: lRings, bbox: rBoxes[0] ?? [Infinity, Infinity, -Infinity, -Infinity], ringBboxes: rBoxes }
  })

  let bx0 = Infinity, by0 = Infinity, bx1 = -Infinity, by1 = -Infinity
  for (const p of localPolys) {
    if (p.bbox[0] < bx0) bx0 = p.bbox[0]
    if (p.bbox[1] < by0) by0 = p.bbox[1]
    if (p.bbox[2] > bx1) bx1 = p.bbox[2]
    if (p.bbox[3] > by1) by1 = p.bbox[3]
  }
  if (!Number.isFinite(bx0)) return []

  if (cellRect) {
    // R13：把枚举范围限制到这个 80 m 单元。点包含判断仍用完整多边形
    const [rx0, ry0] = toLocal([cellRect[0], cellRect[1]])
    const [rx1, ry1] = toLocal([cellRect[2], cellRect[3]])
    bx0 = Math.max(bx0, Math.min(rx0, rx1))
    bx1 = Math.min(bx1, Math.max(rx0, rx1))
    by0 = Math.max(by0, Math.min(ry0, ry1))
    by1 = Math.min(by1, Math.max(ry0, ry1))
    if (bx1 < bx0 || by1 < by0) return []
  }

  const ex0 = bx0 - snapRadius
  const ex1 = bx1 + snapRadius
  const ey0 = by0 - snapRadius
  const ey1 = by1 + snapRadius

  const corners: Array<[number, number]> = [
    [ex0, ey0],
    [ex1, ey0],
    [ex0, ey1],
    [ex1, ey1],
  ]
  let jMin = Infinity
  let jMax = -Infinity
  let uMin = Infinity
  let uMax = -Infinity
  for (const [x, y] of corners) {
    const dj = (x * vx + y * vy) / row
    const du = x * ux + y * uy
    jMin = Math.min(jMin, dj)
    jMax = Math.max(jMax, dj)
    uMin = Math.min(uMin, du)
    uMax = Math.max(uMax, du)
  }
  jMin = Math.floor(jMin) - 1
  jMax = Math.ceil(jMax) + 1

  const iSpan = Math.ceil((uMax - uMin) / pitch) + 4
  const MAX_CANDIDATES = 60_000
  if ((jMax - jMin + 1) * iSpan > MAX_CANDIDATES) {
    return []
  }

  const inCell = (cx: number, cy: number): boolean => {
    if (!cellRect) return true
    const ll = toLonLat(cx, cy)
    return ll[0] >= cellRect[0] && ll[0] <= cellRect[2] && ll[1] >= cellRect[1] && ll[1] <= cellRect[3]
  }

  const snapMax2 = snapRadius * snapRadius
  const exactPts: Array<[number, number, number, 'grid' | 'snap']> = []
  const snapCands: Array<[number, number, number, 'grid' | 'snap']> = []
  for (let j = jMin; j <= jMax; j++) {
    const shift = j * skew
    const iLo = Math.floor((uMin - shift) / pitch) - 1
    const iHi = Math.ceil((uMax - shift) / pitch) + 1
    for (let i = iLo; i <= iHi; i++) {
      const alongU = i * pitch + shift
      const x = alongU * ux + j * row * vx
      const y = alongU * uy + j * row * vy
      if (x < ex0 || x > ex1 || y < ey0 || y > ey1) continue

      let nearAnyBbox = false
      for (const p of localPolys) {
        if (dist2PointToBbox(x, y, p.bbox) <= snapMax2) {
          nearAnyBbox = true
          break
        }
      }
      if (!nearAnyBbox) continue

      const inCenter = pointInLocalPolys(x, y, localPolys)
      const dCenter = distToLocalPolys(x, y, localPolys)
      if (inCenter && dCenter >= clr && inCell(x, y)) {
        // 等价捷径：点在面内且距边界严格超过 OPEN_RADIUS_M 时，12 条射线端点全在面内
        const op = dCenter > OPEN_RADIUS_M + 1e-6 ? 1 : opennessLocal(x, y, localPolys)
        if (op >= 0.5) {
          exactPts.push([x, y, dCenter, 'grid'])
          continue
        }
      }

      if (snapOffsets.length === 0) continue
      // 快速拒止：若圆心离多边形边界在外部且距离 > snapRadius，24 向吸附必落空
      if (!inCenter && dCenter > snapRadius) continue

      let best: [number, number, number, 'grid' | 'snap'] | null = null
      let bestScore = -Infinity
      for (const [sh, dx, dy] of snapOffsets) {
        const cx = x + dx
        const cy = y + dy
        if (!inCell(cx, cy)) continue
        if (!pointInLocalPolys(cx, cy, localPolys)) continue
        const ed = distToLocalPolys(cx, cy, localPolys)
        if (ed < clr) continue
        const op = ed > OPEN_RADIUS_M + 1e-6 ? 1 : opennessLocal(cx, cy, localPolys)
        if (op < 7 / 12 - 1e-9) continue
        const sc = Math.min(ed, 2.5) + op * 2.0 - 0.35 * sh
        if (sc > bestScore) {
          bestScore = sc
          best = [cx, cy, ed, 'snap']
        }
      }
      if (best) snapCands.push(best)
    }
  }

  const triEdge = Math.min(pitch, Math.hypot(skew, row), Math.hypot(pitch - skew, row))
  const minSnapDist2 = (0.88 * triEdge) ** 2
  const accepted: Array<[number, number, number, 'grid' | 'snap']> = [...exactPts]
  for (const cand of snapCands) {
    let ok = true
    for (const prev of accepted) {
      if ((cand[0] - prev[0]) ** 2 + (cand[1] - prev[1]) ** 2 < minSnapDist2) {
        ok = false
        break
      }
    }
    if (ok) accepted.push(cand)
  }

  return accepted.map(([x, y, ed, src]) => {
    const ll = toLonLat(x, y)
    return {
      lon: ll[0],
      lat: ll[1],
      gap_id: f.properties.gap_id,
      edge_dist_m: Math.round(ed * 100) / 100,
      source: src,
    }
  })
}

/** 离 p 最近的格点（经纬度）。格网：株距 / 行距 / 错行 / 方位来自 grid，原点 origin。 */
function nearestNode(p: [number, number], grid: GridSpec, origin: [number, number]): [number, number] {
  const pitch = grid.plant_pitch_m
  const row = grid.row_pitch_m
  const skew = grid.skew_m ?? pitch / 2
  const th = (grid.azimuth_deg * Math.PI) / 180
  const [lon0, lat0] = origin
  const { x: mx, y: my } = metersPerDeg(lat0)
  const x = (p[0] - lon0) * mx
  const y = (p[1] - lat0) * my
  const dv = -x * Math.sin(th) + y * Math.cos(th)
  let best: [number, number] = p
  let bestD = Infinity
  for (const j of [Math.floor(dv / row), Math.ceil(dv / row)]) {
    const du = x * Math.cos(th) + y * Math.sin(th) - j * skew
    const i = Math.round(du / pitch)
    const along = i * pitch + j * skew
    const nx = along * Math.cos(th) - j * row * Math.sin(th)
    const ny = along * Math.sin(th) + j * row * Math.cos(th)
    const d = Math.hypot(nx - x, ny - y)
    if (d < bestD) {
      bestD = d
      best = [lon0 + nx / mx, lat0 + ny / my]
    }
  }
  return best
}

/**
 * R3：重叠空地的放样点保留给谁（数字小者优先）。
 *
 * 第四轮之前全园一个原点，重叠处格点坐标完全相同，`toFixed(7)` 就能去重；
 * 改成每块空地各用各的局部相位后，检测空地与手画空地会留下两套相距 2~4 m
 * 的点（实测 34 → 50 点），交付的放样点里出现不可能的株位。
 * 与 Python `planting_points.feature_priority` 必须逐条对应。
 */
function featurePriority(f: GapFeature): number {
  const p = f.properties
  if (p.lattice_origin_lonlat || p.lattice_cells?.length) return 0  // 局部 / 分单元相位
  if (p.source === 'manual' || p.class === 'manual_add' || p.edited === true) return 2
  return 1                                             // 全局相位的检测空地
}

/**
 * R3a：去重阈值 = 1.05 × 格网覆盖半径（与 Python `dedup_radius` 逐行对应）。
 *
 * 格点三角形三边 a=pitch、b=|(skew,row)|、c=|(pitch−skew,row)|，
 * 面积 K=pitch·row/2，外接圆半径 R=abc/(4K)=abc/(2·pitch·row)。
 * 等边三角 0.577×株距、正方形 0.707×株距。R3 的 0.5×株距 小于覆盖半径，
 * 另一套相位落在三角形中心的点会全部漏网（探针 56 → 112 点）。
 * 上限 0.95×min(a,b,c) 防止同一套格网的相邻格点互相吃掉。
 */
export function dedupRadius(pitch: number, row: number, skew: number): number {
  const a = Math.max(pitch, 1e-6)
  const rr = Math.max(row, 1e-6)
  const b = Math.hypot(skew, rr)
  const c = Math.hypot(a - skew, rr)
  const den = 2 * a * rr
  const cover = den > 1e-9 ? (a * b * c) / den : a / 2
  return Math.min(1.05 * cover, 0.95 * Math.min(a, b, c))
}

/** R3a：同一优先级内株位空缺优先（株位点 = 原来那棵树的位置）。 */
function featureSortKey(f: GapFeature): [number, number] {
  return [featurePriority(f), f.properties.class === 'vacant_slot' ? 0 : 1]
}

/** R3/R3a：按空间邻近去重，阈值由 `dedupRadius` 按格网算出。 */
function makePointDedup(minDist: number, origin: [number, number]) {
  const { x: mx, y: my } = metersPerDeg(origin[1])
  const d2 = minDist * minDist
  const buckets = new Map<string, Array<[number, number]>>()
  const cellOf = (p: PlantingPoint): [number, number, number, number] => {
    const x = (p.lon - origin[0]) * mx
    const y = (p.lat - origin[1]) * my
    return [Math.floor(x / minDist), Math.floor(y / minDist), x, y]
  }
  return {
    tooClose(p: PlantingPoint): boolean {
      const [cx, cy, x, y] = cellOf(p)
      for (let dx = -1; dx <= 1; dx++) {
        for (let dy = -1; dy <= 1; dy++) {
          const b = buckets.get(`${cx + dx},${cy + dy}`)
          if (!b) continue
          for (const [px, py] of b) {
            if ((x - px) ** 2 + (y - py) ** 2 < d2) return true
          }
        }
      }
      return false
    },
    add(p: PlantingPoint): void {
      const [cx, cy, x, y] = cellOf(p)
      const k = `${cx},${cy}`
      const b = buckets.get(k)
      if (b) b.push([x, y])
      else buckets.set(k, [[x, y]])
    },
  }
}

export interface EstimateOptions extends GridSpec {
  /** 只估算这些 gap_id；不传则用全部可种植要素 */
  onlyIds?: Set<string>
  /**
   * 算法侧的种植网格模型（来自 `/gaps` 响应的 `planting_grid`）。
   *
   * ⚠️ **传它才能与 Python 侧逐株对账**。不传时前端会退回"所有要素第一个顶点
   * 的均值"当原点 —— 那是一个**任意相位**，实测与 Python 差 +8.8%
   * （3,594 vs 3,912 株）。差异 100% 来自原点相位，不是退让算法
   * （两种退让写法在同一原点下 464 块逐块一致）。
   */
  planting_grid?: PlantingGrid
  /** 显式指定原点（经纬度）；优先级最高 */
  origin?: [number, number]
  /** 目标种植密度（株/公顷，默认 150），影响面积折算口径 */
  target_density?: number
  /** 最小起种门槛面积（m²，默认 0 不筛小块） */
  min_plant_area_sqm?: number
  /** 按株数起种门槛（≥2 时剔除实排株数不足该阈值的非人工地块） */
  min_plant_trees?: number
  /** N2 放样树行策略：false（默认）=严格对行(≤1.0 m)；true=允许脱离树行(≤2.2 m) */
  allow_off_row?: boolean
}

export function estimate(
  features: GapFeature[],
  opts: Partial<EstimateOptions> = {},
): EstimateResult {
  const pg = opts.planting_grid
  // 执行单 14.6：有 preview_frame 时用它（已含 UTM 比例因子与收敛角），否则退回 UTM 原值
  const pf = pg?.preview_frame
  const targetDensity = clampDensity(opts.target_density ?? DEFAULT_TARGET_DENSITY)
  const minPlantAreaSqm = Math.max(0, Number(opts.min_plant_area_sqm ?? 0) || 0)
  const minPlantTrees = Math.max(0, Math.round(opts.min_plant_trees ?? 0))
  const allowOffRow = Boolean(opts.allow_off_row ?? pg?.allow_off_row ?? false)
  const grid: GridSpec = {
    plant_pitch_m:
      opts.plant_pitch_m ?? pf?.plant_pitch_m ?? pg?.plant_pitch_m ?? DEFAULT_GRID.plant_pitch_m,
    row_pitch_m: opts.row_pitch_m ?? pf?.row_pitch_m ?? pg?.row_pitch_m ?? DEFAULT_GRID.row_pitch_m,
    azimuth_deg:
      opts.azimuth_deg ?? pf?.azimuth_deg ?? pg?.azimuth_deg ?? pg?.row_azimuth_deg ??
      DEFAULT_GRID.azimuth_deg,
    clearance_m: opts.clearance_m ?? DEFAULT_GRID.clearance_m,
    skew_m: opts.skew_m ?? pf?.skew_offset_m ?? pg?.skew_offset_m,
  }

  const target = features
    .filter(
      (f) =>
        isPlantable(f.properties.class) &&
        !isBelowPlantThreshold(f, minPlantAreaSqm) &&
        (!opts.onlyIds || opts.onlyIds.has(f.properties.gap_id)),
    )
    // R3a：排序键 = (相位可信度, 株位优先)；Array.sort 稳定，同级保持输入顺序
    .sort((a, b) => {
      const ka = featureSortKey(a), kb = featureSortKey(b)
      return ka[0] - kb[0] || ka[1] - kb[1]
    })

  // 网格原点：优先用算法锚点，其次显式指定，最后退回几何原点（相位任意）
  let origin: [number, number]
  let originSource: EstimateResult['origin_source']
  if (opts.origin) {
    origin = opts.origin
    originSource = 'explicit'
  } else if (pg && typeof pg.anchor_lon === 'number' && typeof pg.anchor_lat === 'number') {
    origin = [pg.anchor_lon, pg.anchor_lat]
    originSource = 'planting_grid'
  } else {
    let lon0 = 0
    let lat0 = 0
    for (const f of target) {
      const o = geometryOrigin(f.geometry)
      lon0 += o[0]
      lat0 += o[1]
    }
    origin = target.length ? [lon0 / target.length, lat0 / target.length] : [0, 0]
    originSource = 'geometry'
  }

  // 网格相位：以原点为基准对齐到最近的格点（避免原点偏移半个格子）
  const points: PlantingPoint[] = []
  // R3a：阈值按格网覆盖半径算（1.05 × R，上限 0.95 × 最短边），
  // 不再写死 0.5 × 株距 —— 后者挡不住落在三角形中心的另一套相位点。
  const dedupMinDist = dedupRadius(
    grid.plant_pitch_m,
    grid.row_pitch_m,
    grid.skew_m ?? grid.plant_pitch_m / 2,
  )
  const dedup = makePointDedup(dedupMinDist, origin)
  const per_gap: EstimateResult['per_gap'] = []
  const rawCounts: Record<string, number> = {}
  const belowTreeIds: string[] = []

  for (const f of target) {
    const area = f.properties.area_sqm ?? polygonAreaM2(f.geometry)
    const cls = f.properties.class
    const isSlot = cls === 'vacant_slot'
    const isManual = cls === 'manual_add' || f.properties.source === 'manual'

    const byArea = isSlot ? 1 : estimateByArea(area, targetDensity)

    let pts: PlantingPoint[]
    // 这块空地自己的格网相位（有就用，否则用全局原点）—— 与 Python planting_points 同一规则
    const lo = f.properties.lattice_origin_lonlat
    const cells = f.properties.lattice_cells
    const fOrigin: [number, number] = lo ? [lo[0], lo[1]] : origin
    if (isSlot) {
      // 有局部格网时，株位点取"离面内点最近、且落在空地里的格点"：那正是缺的那棵树原来的位置
      const c0 = insidePoint(f.geometry)
      // R13：分单元相位的空地，按面内点落在哪个单元就用那个单元的原点吸附
      let snapOrigin = fOrigin
      if (cells?.length) {
        const hit = cells.find((c) => c.rect_lonlat
          && c0[0] >= c.rect_lonlat[0] && c0[0] <= c.rect_lonlat[2]
          && c0[1] >= c.rect_lonlat[1] && c0[1] <= c.rect_lonlat[3])
        if (hit) snapOrigin = hit.origin_lonlat
      }
      const node = (lo || cells?.length) ? nearestNode(c0, grid, snapOrigin) : null
      const c = node && pointInGeometry(node, f.geometry) ? node : c0
      pts = [
        {
          lon: c[0],
          lat: c[1],
          gap_id: f.properties.gap_id,
          edge_dist_m: Math.round(distToBoundaryM(c, f.geometry) * 100) / 100,
          source: 'slot',
        },
      ]
    } else if (cells?.length) {
      // R13：逐单元排坑，每个单元用自己的相位；交界处的重复点交给下面的 R3a 去重
      pts = cells.flatMap((c) => gridPointsInFeature(f, grid, c.origin_lonlat, c.rect_lonlat, allowOffRow))
    } else {
      pts = gridPointsInFeature(f, grid, fOrigin, undefined, allowOffRow)
    }

    // 跨多边形与块内双重去重：
    // 先暂存到 keptHere 再决定是否提交全局 dedup，避免不足 minPlantTrees 的块误占邻块名额；
    // 同理在 R13 多单元交界及相邻吸附候选间做块内去重（与 Python `planting_points.py:659-666` 对齐）。
    const localDedup = makePointDedup(dedupMinDist, origin)
    const keptHere: PlantingPoint[] = []
    for (const p of pts) {
      if (dedup.tooClose(p) || localDedup.tooClose(p)) continue
      localDedup.add(p)
      keptHere.push(p)
    }
    rawCounts[f.properties.gap_id] = keptHere.length
    if (minPlantTrees >= 2 && !isManual && keptHere.length < minPlantTrees) {
      belowTreeIds.push(f.properties.gap_id)
      continue
    }

    for (const p of keptHere) {
      dedup.add(p)
      points.push(p)
    }
    const n = keptHere.length
    // 排坑为 0 株的连片空地不再按面积折算虚高株数（株位空缺固定 1 株）
    const effectiveByArea = isSlot ? byArea : n === 0 ? 0 : byArea
    per_gap.push({
      gap_id: f.properties.gap_id,
      class: cls,
      area_sqm: Math.round(area * 10) / 10,
      by_area: effectiveByArea,
      by_grid: n,
      divergence_pct: divergencePct(n, effectiveByArea),
    })
  }

  const totalArea = per_gap.reduce((a, r) => a + r.area_sqm, 0)
  const byAreaTotal = per_gap.reduce((a, r) => a + r.by_area, 0)
  const byGridTotal = points.length
  const bySource = { grid: 0, snap: 0, slot: 0 }
  for (const p of points) {
    const s = p.source ?? 'grid'
    bySource[s] = (bySource[s] ?? 0) + 1
  }

  return {
    by_area: byAreaTotal,
    by_grid: byGridTotal,
    divergence_pct: divergencePct(byGridTotal, byAreaTotal),
    area_sqm: Math.round(totalArea * 10) / 10,
    per_gap: per_gap.sort((a, b) => b.area_sqm - a.area_sqm),
    points,
    by_source: bySource,
    grid: { ...grid, allow_off_row: allowOffRow },
    origin,
    origin_source: originSource,
    raw_tree_counts: rawCounts,
    below_tree_ids: belowTreeIds,
  }
}

/** 计算达标面积候选块各自的实排株数（用于 ≥K 株门槛校验） */
export function computePlantTreeCounts(
  features: GapFeature[],
  opts: Partial<EstimateOptions> = {},
): Record<string, number> {
  const res = estimate(features, { ...opts, min_plant_trees: 0 })
  return res.raw_tree_counts ?? {}
}

function divergencePct(byGrid: number, byArea: number): number {
  if (byArea <= 0) return 0
  return Math.round((Math.abs(byGrid - byArea) / byArea) * 1000) / 10
}

/**
 * 在已有估算结果上做增量同步（复核/改判/新增/删除/改边界时保持点位不消失、数值不陈旧）。
 * 若改动既不在原可种植集合内，改动后也不属于可种植集合，则原样返回以节省算力。
 */
export function patchEstimateForChanges(
  prev: EstimateResult,
  nextGaps: GapFeature[],
  changedIds: Set<string>,
  opts: Partial<EstimateOptions> = {},
): EstimateResult {
  if (changedIds.size === 0) return prev
  const minPlantAreaSqm = Math.max(0, Number(opts.min_plant_area_sqm ?? 0) || 0)
  const minPlantTrees = Math.max(0, Math.round(opts.min_plant_trees ?? 0))
  const hadInEstimate = prev.per_gap.some((r) => changedIds.has(r.gap_id))
  const hadInRaw = Boolean(prev.raw_tree_counts && [...changedIds].some((id) => id in prev.raw_tree_counts!))
  const toCompute = nextGaps.filter(
    (f) =>
      changedIds.has(f.properties.gap_id) &&
      isPlantable(f.properties.class) &&
      !isBelowPlantThreshold(f, minPlantAreaSqm),
  )
  if (!hadInEstimate && !hadInRaw && toCompute.length === 0) return prev

  const keptPerGap = prev.per_gap.filter((r) => !changedIds.has(r.gap_id))
  const keptPoints = prev.points.filter((p) => !changedIds.has(p.gap_id))
  const nextRawCounts: Record<string, number> = { ...(prev.raw_tree_counts ?? {}) }
  for (const id of changedIds) delete nextRawCounts[id]

  let per_gap = keptPerGap
  let points = keptPoints
  const belowTreeIds = new Set((prev.below_tree_ids ?? []).filter((id) => !changedIds.has(id)))
  if (toCompute.length > 0) {
    const sub = estimate(toCompute, {
      ...opts,
      min_plant_trees: 0,
      clearance_m: opts.clearance_m ?? prev.grid.clearance_m,
      origin: prev.origin,
      min_plant_area_sqm: minPlantAreaSqm,
    })
    const dedupOrigin: [number, number] =
      prev.origin ??
      sub.origin ??
      (keptPoints[0] ? [keptPoints[0].lon, keptPoints[0].lat] : [0, 0])
    const dedup = makePointDedup(
      dedupRadius(
        prev.grid.plant_pitch_m,
        prev.grid.row_pitch_m,
        prev.grid.skew_m ?? prev.grid.plant_pitch_m / 2,
      ),
      dedupOrigin,
    )
    for (const p of keptPoints) dedup.add(p)
    const featById = new Map(toCompute.map((f) => [f.properties.gap_id, f]))
    const ptsByGap = new Map<string, PlantingPoint[]>()
    for (const p of sub.points) {
      if (dedup.tooClose(p)) continue
      const arr = ptsByGap.get(p.gap_id) ?? []
      arr.push(p)
      ptsByGap.set(p.gap_id, arr)
    }
    const addedPoints: PlantingPoint[] = []
    const adjustedSub: EstimateResult['per_gap'] = []
    for (const r of sub.per_gap) {
      const f = featById.get(r.gap_id)
      const isManual = f ? (f.properties.class === 'manual_add' || f.properties.source === 'manual') : false
      const gPts = ptsByGap.get(r.gap_id) ?? []
      nextRawCounts[r.gap_id] = gPts.length
      if (minPlantTrees >= 2 && !isManual && gPts.length < minPlantTrees) {
        belowTreeIds.add(r.gap_id)
        continue
      }
      for (const p of gPts) {
        dedup.add(p)
        addedPoints.push(p)
      }
      const n = gPts.length
      const effByArea = r.class === 'vacant_slot' ? 1 : n === 0 ? 0 : r.by_area
      adjustedSub.push({ ...r, by_grid: n, by_area: effByArea, divergence_pct: divergencePct(n, effByArea) })
    }
    per_gap = [...keptPerGap, ...adjustedSub].sort((a, b) => b.area_sqm - a.area_sqm)
    points = [...keptPoints, ...addedPoints]
  }

  const totalArea = per_gap.reduce((a, r) => a + r.area_sqm, 0)
  const byAreaTotal = per_gap.reduce((a, r) => a + r.by_area, 0)
  const byGridTotal = points.length
  return {
    ...prev,
    by_area: byAreaTotal,
    by_grid: byGridTotal,
    divergence_pct: divergencePct(byGridTotal, byAreaTotal),
    area_sqm: Math.round(totalArea * 10) / 10,
    per_gap,
    points,
    raw_tree_counts: nextRawCounts,
    below_tree_ids: [...belowTreeIds],
  }
}
