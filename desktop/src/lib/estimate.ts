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

/**
 * 判断一块空地是否因「低于最小起种门槛」被归入零星小块。
 *
 * 规则（U5）：
 * 1. `minPlantAreaSqm <= 0` → 不筛，一律返回 false；
 * 2. 人工手画的新增块（`manual_add` / `source === 'manual'`）默认保留，避免刚画完就消失；
 * 3. 只作用于「确需补种（definite_plant）」与「待复核（review）」两类补种候选；
 *    道路/水体/林间空隙等非补种类别由用户自己的图层开关控制。
 */
export function isBelowPlantThreshold(f: GapFeature, minPlantAreaSqm: number): boolean {
  if (!Number.isFinite(minPlantAreaSqm) || minPlantAreaSqm <= 0) return false
  const cls = f.properties.class
  if (cls === 'manual_add' || f.properties.source === 'manual') return false
  const grp = CLASS_STYLES[cls]?.group
  if (grp !== 'definite_plant' && grp !== 'review') return false
  const area = f.properties.area_sqm ?? 0
  return area < minPlantAreaSqm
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

/** 单个多边形的网格排坑（返回经纬度点位） */
function gridPointsInFeature(
  f: GapFeature, grid: GridSpec, origin: [number, number],
  cellRect?: [number, number, number, number],
): PlantingPoint[] {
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

  // 外接框必须覆盖**每一个**外环：MultiPolygon 只取 rings[0] 的话，
  // 第二块及以后的部分一个格点都取不到（排坑静默少算）。洞在外环之内，不影响外接框。
  const outers =
    f.geometry.type === 'Polygon' ? [f.geometry.coordinates[0]] : f.geometry.coordinates.map((p) => p[0])
  const locals = outers.flat().map(toLocal)
  const xs = locals.map((p) => p[0])
  const ys = locals.map((p) => p[1])
  let bx0 = Math.min(...xs)
  let bx1 = Math.max(...xs)
  let by0 = Math.min(...ys)
  let by1 = Math.max(...ys)
  if (cellRect) {
    // R13：把枚举范围限制到这个 80 m 单元。点包含判断仍用完整多边形
    // （pointInGeometry / distToBoundaryM），所以单元交界不会凭空砍掉一圈点。
    const [rx0, ry0] = toLocal([cellRect[0], cellRect[1]])
    const [rx1, ry1] = toLocal([cellRect[2], cellRect[3]])
    bx0 = Math.max(bx0, Math.min(rx0, rx1))
    bx1 = Math.min(bx1, Math.max(rx0, rx1))
    by0 = Math.max(by0, Math.min(ry0, ry1))
    by1 = Math.min(by1, Math.max(ry0, ry1))
    if (bx1 < bx0 || by1 < by0) return []
  }

  // 局部坐标 → 网格索引范围（对 bbox 四角投影到 u / v 轴上取极值）
  const corners: Array<[number, number]> = [
    [bx0, by0],
    [bx1, by0],
    [bx0, by1],
    [bx1, by1],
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

  // ⚠️ i 的范围必须**逐 j 计算**：格点沿 u 轴的投影是
  //     alongU = i*pitch + j*skew，反解 i = (du - j*skew)/pitch。
  //     `j*skew` 这一项在离原点较远的要素上可达 ±50 个格位；
  //     若用「全局 iMin/iMax」一次算死，远处的要素会一个格点都取不到
  //     —— 实测症状：5,771 m² 的连片空地排坑得 0 株，全园只有 286 株
  //     （面积折算口径是 4,267 株，差异 93%）。
  const iSpan = Math.ceil((uMax - uMin) / pitch) + 4
  const MAX_CANDIDATES = 60_000
  if ((jMax - jMin + 1) * iSpan > MAX_CANDIDATES) {
    return []
  }

  const out: PlantingPoint[] = []
  for (let j = jMin; j <= jMax; j++) {
    const shift = j * skew
    const iLo = Math.floor((uMin - shift) / pitch) - 1
    const iHi = Math.ceil((uMax - shift) / pitch) + 1
    for (let i = iLo; i <= iHi; i++) {
      const alongU = i * pitch + j * skew
      const x = alongU * ux + j * row * vx
      const y = alongU * uy + j * row * vy
      if (x < bx0 - pitch || x > bx1 + pitch || y < by0 - pitch || y > by1 + pitch) continue
      const ll = toLonLat(x, y)
      // R13：枚举范围带了 pitch 余量，最终仍要严格判断点是否落在本单元，
      // 否则单元交界会多收点（与 Python 的 cell_filter 必须逐点一致）。
      if (cellRect && (ll[0] < cellRect[0] || ll[0] > cellRect[2]
                       || ll[1] < cellRect[1] || ll[1] > cellRect[3])) continue
      if (!pointInGeometry(ll, f.geometry)) continue
      const d = distToBoundaryM(ll, f.geometry)
      if (d < clr) continue
      out.push({
        lon: ll[0],
        lat: ll[1],
        gap_id: f.properties.gap_id,
        edge_dist_m: Math.round(d * 100) / 100,
      })
    }
  }
  return out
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
  const dedup = makePointDedup(
    dedupRadius(grid.plant_pitch_m, grid.row_pitch_m,
                grid.skew_m ?? grid.plant_pitch_m / 2),
    origin,
  )
  const per_gap: EstimateResult['per_gap'] = []

  for (const f of target) {
    const area = f.properties.area_sqm ?? polygonAreaM2(f.geometry)
    const cls = f.properties.class
    const isSlot = cls === 'vacant_slot'

    // ⚠️ 按类别分口径（实测驱动的修正）：
    // `vacant_slot`（株位空缺）本身就是**一个种植单元**里少了 1 棵树
    // （实测 253 块 / 16,043 m² ≈ 63 m²/块，接近一个单元 60.37 m²），
    // 它的形状是"树冠大小的洞"，宽约 6~8 m。两个问题：
    //   ① 用 2 m 退让去铺 8.45 m 间距的格点会大量落空（实测 196 个窄块得 0）；
    //   ② 面积口径 floor(63/66.67) = 0，但语义上它就是 **1 株**。
    // 因此株位空缺两个口径都记 1（点位取质心）；连片空地/人工新增走网格排坑。
    // ⚠️ 质心落在面外（U 形 / 环形缺口，实测 24/253 块）时退回面内点 ——
    //    与 Python `planting_points._slot_point` 同一规则，否则地图上的株位点与交付包对不上。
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
        },
      ]
    } else if (cells?.length) {
      // R13：逐单元排坑，每个单元用自己的相位；交界处的重复点交给下面的 R3a 去重
      pts = cells.flatMap((c) => gridPointsInFeature(f, grid, c.origin_lonlat, c.rect_lonlat))
    } else {
      pts = gridPointsInFeature(f, grid, fOrigin)
    }

    // 跨多边形去重（重叠区域不应重复计数）
    let n = 0
    for (const p of pts) {
      if (dedup.tooClose(p)) continue
      dedup.add(p)
      points.push(p)
      n++
    }
    per_gap.push({
      gap_id: f.properties.gap_id,
      class: cls,
      area_sqm: Math.round(area * 10) / 10,
      by_area: byArea,
      by_grid: n,
      divergence_pct: divergencePct(n, byArea),
    })
  }

  const totalArea = per_gap.reduce((a, r) => a + r.area_sqm, 0)
  const byAreaTotal = per_gap.reduce((a, r) => a + r.by_area, 0)
  const byGridTotal = points.length

  return {
    by_area: byAreaTotal,
    by_grid: byGridTotal,
    divergence_pct: divergencePct(byGridTotal, byAreaTotal),
    area_sqm: Math.round(totalArea * 10) / 10,
    per_gap: per_gap.sort((a, b) => b.area_sqm - a.area_sqm),
    points,
    grid,
    origin,
    origin_source: originSource,
  }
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
  const hadInEstimate = prev.per_gap.some((r) => changedIds.has(r.gap_id))
  const toCompute = nextGaps.filter(
    (f) =>
      changedIds.has(f.properties.gap_id) &&
      isPlantable(f.properties.class) &&
      !isBelowPlantThreshold(f, minPlantAreaSqm),
  )
  if (!hadInEstimate && toCompute.length === 0) return prev

  const keptPerGap = prev.per_gap.filter((r) => !changedIds.has(r.gap_id))
  const keptPoints = prev.points.filter((p) => !changedIds.has(p.gap_id))

  let per_gap = keptPerGap
  let points = keptPoints
  if (toCompute.length > 0) {
    const sub = estimate(toCompute, {
      ...opts,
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
    const addedPoints: PlantingPoint[] = []
    const addedCounts = new Map<string, number>()
    for (const p of sub.points) {
      if (dedup.tooClose(p)) continue
      dedup.add(p)
      addedPoints.push(p)
      addedCounts.set(p.gap_id, (addedCounts.get(p.gap_id) ?? 0) + 1)
    }
    const adjustedSub = sub.per_gap.map((r) => {
      const n = addedCounts.get(r.gap_id) ?? 0
      return { ...r, by_grid: n, divergence_pct: divergencePct(n, r.by_area) }
    })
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
  }
}
