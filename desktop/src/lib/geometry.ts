import type { GapGeometry, MultiPolygonGeometry, PolygonGeometry, Position } from '../types'

/**
 * 极简几何工具（零依赖）。
 *
 * ⚠️ 适用范围说明：这些函数把经纬度按「局部等距近似」换算成米。
 * 本园区外接矩形约 1.55 km × 1.48 km，在该尺度下误差 < 0.1%。
 * **正式版应由 Python 侧在 UTM 49N 投影坐标下计算**（`scripts/grid_prior.py`
 * 已有成熟的 UTM 处理），前端只做即时反馈。
 *
 * ⚠️ 换算系数必须用**大地测量曲率半径**，不能用「1° ≈ 111320 m」这个常数：
 * 在纬度 1.18° 处，子午圈（纬度方向）每度只有 **110,577 m**，
 * 用 111,320 会让面积系统性偏大 **+0.67%**（实测 TS 合计比 Python/UTM 大 0.75%）。
 */
const A_WGS84 = 6378137.0
const E2_WGS84 = 0.00669437999014

export function metersPerDeg(latDeg: number): { x: number; y: number } {
  const phi = (latDeg * Math.PI) / 180
  const sin2 = Math.sin(phi) * Math.sin(phi)
  const denom = 1 - E2_WGS84 * sin2
  // 子午圈曲率半径 M（纬度方向）；卯酉圈曲率半径 N（经度方向）
  const m = (A_WGS84 * (1 - E2_WGS84)) / Math.pow(denom, 1.5)
  const n = A_WGS84 / Math.sqrt(denom)
  const k = Math.PI / 180
  return { y: m * k, x: n * Math.cos(phi) * k }
}

/** 经纬度 → 以 (lon0, lat0) 为原点的局部米制坐标 */
export function toLocalM(p: Position, lon0: number, lat0: number): [number, number] {
  const { x: mx, y: my } = metersPerDeg(lat0)
  return [(p[0] - lon0) * mx, (p[1] - lat0) * my]
}

/** 局部米制坐标 → 经纬度（`toLocalM` 的精确逆变换） */
export function fromLocalM(xy: [number, number], lon0: number, lat0: number): Position {
  const { x: mx, y: my } = metersPerDeg(lat0)
  return [lon0 + xy[0] / mx, lat0 + xy[1] / my]
}

/** 鞋带公式：单个环的面积（m²，绝对值） */
function ringAreaM2(ring: Position[], lon0: number, lat0: number): number {
  let s = 0
  for (let i = 0, n = ring.length; i < n; i++) {
    const [x1, y1] = toLocalM(ring[i], lon0, lat0)
    const [x2, y2] = toLocalM(ring[(i + 1) % n], lon0, lat0)
    s += x1 * y2 - x2 * y1
  }
  return Math.abs(s) / 2
}

/** 取几何体第一个坐标作为局部原点（避免为每个环单独算原点导致面积不可加） */
export function geometryOrigin(geom: GapGeometry): Position {
  const first = geom.type === 'Polygon' ? geom.coordinates[0][0] : geom.coordinates[0][0][0]
  return first
}

/** 多边形面积（m²）：外环减内环 */
export function polygonAreaM2(geom: GapGeometry): number {
  const [lon0, lat0] = geometryOrigin(geom)
  if (geom.type === 'Polygon') {
    const rings = geom.coordinates
    return (
      ringAreaM2(rings[0], lon0, lat0) -
      rings.slice(1).reduce((acc, r) => acc + ringAreaM2(r, lon0, lat0), 0)
    )
  }
  return geom.coordinates.reduce((acc, poly) => {
    const rings = poly
    return (
      acc +
      ringAreaM2(rings[0], lon0, lat0) -
      rings.slice(1).reduce((a, r) => a + ringAreaM2(r, lon0, lat0), 0)
    )
  }, 0)
}

/**
 * 面积加权质心（经纬度）。外环加、洞减。
 *
 * ⚠️ 必须先平移到**局部原点**（第一个顶点）再算叉积（2026-11-03 修）：
 *    直接用经纬度绝对值时，`x1*y2 - x2*y1` 是两个 ≈131（111.2° × 1.18°）的大数相减，
 *    而一块 10 m 的株位空缺二倍面积只有 ~1e-8 度² —— 有效数字被抵消殆尽。
 *    实测（1,726 块真实结果）：旧实现的质心误差 **P50 17 m / 最大 112 m**，
 *    253 块株位空缺里 225 块的"株位点"落在多边形外；平移后与 shapely 逐块一致。
 *
 * ⚠️ 外环 / 洞按**第几个环**定，不按绕向定（同日复审补，与 GEOS Centroid 一致）：
 *    把所有环摊平后直接累加有向面积，只在"外环逆时针、洞顺时针"时才对。
 *    本项目算法产出守这个约定，但别的工具导出的 GeoJSON、手画的多边形不保证 ——
 *    两块绕向相反的 MultiPolygon 会让面积几乎抵消，质心飞到 1e17 m 外。
 */
export function centroid(geom: GapGeometry): Position {
  const polys: Position[][][] = geom.type === 'Polygon' ? [geom.coordinates] : geom.coordinates
  const [ox, oy] = polys[0]?.[0]?.[0] ?? [0, 0]
  let a2 = 0 // 二倍面积（外环为正、洞为负，与绕向无关）
  let sx = 0
  let sy = 0
  for (const rings of polys) {
    rings.forEach((ring, k) => {
      let ra2 = 0
      let rsx = 0
      let rsy = 0
      for (let i = 0, n = ring.length; i < n; i++) {
        const x1 = ring[i][0] - ox
        const y1 = ring[i][1] - oy
        const x2 = ring[(i + 1) % n][0] - ox
        const y2 = ring[(i + 1) % n][1] - oy
        const cross = x1 * y2 - x2 * y1
        ra2 += cross
        rsx += (x1 + x2) * cross
        rsy += (y1 + y2) * cross
      }
      // 把这个环的贡献翻成"外环正、洞负"：sign(ra2) 抵掉绕向，(k === 0 ? 1 : -1) 给出角色
      const w = (k === 0 ? 1 : -1) * Math.sign(ra2)
      a2 += w * ra2
      sx += w * rsx
      sy += w * rsy
    })
  }
  if (Math.abs(a2) < 1e-24) {
    return polys[0]?.[0]?.[0] ?? [0, 0]
  }
  return [ox + sx / (3 * a2), oy + sy / (3 * a2)]
}

/**
 * 保证落在多边形**内部**的一个点（与 shapely `representative_point()` 同一思路）。
 *
 * 做法（GEOS InteriorPointArea）：取外接框中线附近、**不经过任何顶点**的一条水平扫描线，
 * 求它与所有环（含洞）的交点，排序后两两成对就是"在面内"的区间，取最宽区间的中点。
 *
 * 为什么需要：质心对凹形 / 带洞多边形会落在外面 —— 实测 253 块株位空缺里有 24 块
 * （U 形、环形缺口）。Python 侧 `planting_points.py` 早就用 representative_point 兜底，
 * 前端没有，于是地图上的株位点与交付包对不上。
 */
export function interiorPoint(geom: GapGeometry): Position {
  const polys: Position[][][] = geom.type === 'Polygon' ? [geom.coordinates] : geom.coordinates
  let best: { w: number; pt: Position } | null = null
  for (const rings of polys) {
    const outer = rings[0]
    if (!outer || outer.length < 3) continue
    let y0 = Infinity
    let y1 = -Infinity
    for (const [, y] of outer) {
      if (y < y0) y0 = y
      if (y > y1) y1 = y
    }
    // 扫描线 y：取中线上下最近两个顶点 y 的中值 —— 恰好压在顶点上时交点会重复计数
    const mid = (y0 + y1) / 2
    let below = y0
    let above = y1
    for (const ring of rings) {
      for (const [, y] of ring) {
        if (y <= mid && y > below) below = y
        if (y > mid && y < above) above = y
      }
    }
    const scanY = (below + above) / 2
    const xs: number[] = []
    for (const ring of rings) {
      for (let i = 0, n = ring.length; i < n; i++) {
        const [xa, ya] = ring[i]
        const [xb, yb] = ring[(i + 1) % n]
        if (ya > scanY !== yb > scanY) xs.push(xa + ((scanY - ya) * (xb - xa)) / (yb - ya))
      }
    }
    xs.sort((a, b) => a - b)
    for (let i = 0; i + 1 < xs.length; i += 2) {
      const w = xs[i + 1] - xs[i]
      if (!best || w > best.w) best = { w, pt: [(xs[i] + xs[i + 1]) / 2, scanY] }
    }
  }
  return best ? best.pt : centroid(geom)
}

/** 质心在面内就用质心，否则退回 `interiorPoint` —— 与 Python 侧 `_slot_point` 同一规则 */
export function insidePoint(geom: GapGeometry): Position {
  const c = centroid(geom)
  return pointInGeometry(c, geom) ? c : interiorPoint(geom)
}

/** 射线法：点是否在单个环内 */
function pointInRing(pt: Position, ring: Position[]): boolean {
  let inside = false
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [xi, yi] = ring[i]
    const [xj, yj] = ring[j]
    const intersects = yi > pt[1] !== yj > pt[1] && pt[0] < ((xj - xi) * (pt[1] - yi)) / (yj - yi) + xi
    if (intersects) inside = !inside
  }
  return inside
}

function pointInPolygonRings(pt: Position, rings: Position[][]): boolean {
  if (!pointInRing(pt, rings[0])) return false
  return !rings.slice(1).some((hole) => pointInRing(pt, hole))
}

export function pointInGeometry(pt: Position, geom: GapGeometry): boolean {
  if (geom.type === 'Polygon') return pointInPolygonRings(pt, geom.coordinates)
  return geom.coordinates.some((poly) => pointInPolygonRings(pt, poly))
}

/** 点到线段的距离（局部米制） */
function distPointSegM(
  p: [number, number],
  a: [number, number],
  b: [number, number],
): number {
  const dx = b[0] - a[0]
  const dy = b[1] - a[1]
  const len2 = dx * dx + dy * dy
  if (len2 < 1e-12) return Math.hypot(p[0] - a[0], p[1] - a[1])
  let t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len2
  t = Math.max(0, Math.min(1, t))
  return Math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))
}

/** 点到多边形边界的最短距离（m）—— 用于「安全退让」判定 */
export function distToBoundaryM(pt: Position, geom: GapGeometry): number {
  const rings: Position[][] = geom.type === 'Polygon' ? geom.coordinates : geom.coordinates.flat()
  const [lon0, lat0] = pt
  const p = toLocalM(pt, lon0, lat0)
  let best = Infinity
  for (const ring of rings) {
    for (let i = 0, n = ring.length; i < n; i++) {
      const a = toLocalM(ring[i], lon0, lat0)
      const b = toLocalM(ring[(i + 1) % n], lon0, lat0)
      const d = distPointSegM(p, a, b)
      if (d < best) best = d
    }
  }
  return best
}

export function geomEquals(a: GapGeometry, b: GapGeometry): boolean {
  return JSON.stringify(a) === JSON.stringify(b)
}

// ============================================================================
// 多边形画线切分（平面半边提取，零依赖，支持凹多边形 / 带洞 / 多折线 / MultiPolygon）
// ============================================================================

type Pt2 = [number, number]
interface Seg2 {
  a: Pt2
  b: Pt2
}

const SPLIT_EPS = 1e-4 // 0.1 mm 顶点/贴边吸附容差

function cross2(ax: number, ay: number, bx: number, by: number): number {
  return ax * by - ay * bx
}

function signedAreaM2(pts: Pt2[]): number {
  let s = 0
  for (let i = 0, n = pts.length; i < n; i++) {
    const [x1, y1] = pts[i]
    const [x2, y2] = pts[(i + 1) % n]
    s += x1 * y2 - x2 * y1
  }
  return s / 2
}

function cleanOpenRingM(ring: Position[], lon0: number, lat0: number): Pt2[] {
  const out: Pt2[] = []
  for (const p of ring) {
    const xy = toLocalM(p, lon0, lat0)
    if (out.length > 0) {
      const prev = out[out.length - 1]
      if (Math.hypot(xy[0] - prev[0], xy[1] - prev[1]) < 1e-5) continue
    }
    out.push(xy)
  }
  while (
    out.length > 1 &&
    Math.hypot(out[0][0] - out[out.length - 1][0], out[0][1] - out[out.length - 1][1]) < 1e-5
  ) {
    out.pop()
  }
  return out
}

function segBBoxOverlap(s1: Seg2, s2: Seg2, pad: number): boolean {
  return (
    Math.max(s1.a[0], s1.b[0]) + pad >= Math.min(s2.a[0], s2.b[0]) &&
    Math.max(s2.a[0], s2.b[0]) + pad >= Math.min(s1.a[0], s1.b[0]) &&
    Math.max(s1.a[1], s1.b[1]) + pad >= Math.min(s2.a[1], s2.b[1]) &&
    Math.max(s2.a[1], s2.b[1]) + pad >= Math.min(s1.a[1], s1.b[1])
  )
}

function projectTOnSeg(p: Pt2, a: Pt2, b: Pt2): { t: number; dist: number } {
  const dx = b[0] - a[0]
  const dy = b[1] - a[1]
  const len2 = dx * dx + dy * dy
  if (len2 < 1e-12) return { t: 0, dist: Math.hypot(p[0] - a[0], p[1] - a[1]) }
  const t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len2
  if (t < -1e-5 || t > 1 + 1e-5) return { t, dist: Infinity }
  const tc = Math.max(0, Math.min(1, t))
  const dist = Math.hypot(p[0] - (a[0] + tc * dx), p[1] - (a[1] + tc * dy))
  return { t: tc, dist }
}

function segsIntersect(s1: Seg2, s2: Seg2): boolean {
  if (!segBBoxOverlap(s1, s2, SPLIT_EPS)) return false
  const rx = s1.b[0] - s1.a[0]
  const ry = s1.b[1] - s1.a[1]
  const sx = s2.b[0] - s2.a[0]
  const sy = s2.b[1] - s2.a[1]
  const d = cross2(rx, ry, sx, sy)
  if (Math.abs(d) > 1e-10) {
    const qpx = s2.a[0] - s1.a[0]
    const qpy = s2.a[1] - s1.a[1]
    const t = cross2(qpx, qpy, sx, sy) / d
    const u = cross2(qpx, qpy, rx, ry) / d
    return t >= -1e-5 && t <= 1 + 1e-5 && u >= -1e-5 && u <= 1 + 1e-5
  }
  return (
    projectTOnSeg(s2.a, s1.a, s1.b).dist <= SPLIT_EPS ||
    projectTOnSeg(s2.b, s1.a, s1.b).dist <= SPLIT_EPS ||
    projectTOnSeg(s1.a, s2.a, s2.b).dist <= SPLIT_EPS ||
    projectTOnSeg(s1.b, s2.a, s2.b).dist <= SPLIT_EPS
  )
}

function ringToSegs(pts: Pt2[]): Seg2[] {
  const segs: Seg2[] = []
  for (let i = 0, n = pts.length; i < n; i++) {
    const a = pts[i]
    const b = pts[(i + 1) % n]
    if (Math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-5) segs.push({ a, b })
  }
  return segs
}

function closeRingLL(pts: Pt2[], lon0: number, lat0: number, ccw: boolean): Position[] {
  const area = signedAreaM2(pts)
  const ordered = (ccw && area < 0) || (!ccw && area > 0) ? [...pts].reverse() : pts
  const ll = ordered.map((p) => fromLocalM(p, lon0, lat0))
  if (ll.length > 0) ll.push(ll[0])
  return ll
}

function splitSinglePolygon(
  ringsLL: Position[][],
  cutPtsM: Pt2[],
  lon0: number,
  lat0: number,
  minPieceAreaSqm: number,
): { pieces: PolygonGeometry[]; didSplit: boolean } {
  const origPoly: PolygonGeometry = { type: 'Polygon', coordinates: ringsLL }
  const outerM = cleanOpenRingM(ringsLL[0] ?? [], lon0, lat0)
  if (outerM.length < 3) return { pieces: [origPoly], didSplit: false }

  const cutSegs: Seg2[] = []
  for (let i = 0; i + 1 < cutPtsM.length; i++) {
    const a = cutPtsM[i]
    const b = cutPtsM[i + 1]
    if (Math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-5) cutSegs.push({ a, b })
  }
  if (cutSegs.length === 0) return { pieces: [origPoly], didSplit: false }

  // 1) 快速包围盒排除
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const [x, y] of outerM) {
    if (x < minX) minX = x
    if (y < minY) minY = y
    if (x > maxX) maxX = x
    if (y > maxY) maxY = y
  }
  let cMinX = Infinity
  let cMinY = Infinity
  let cMaxX = -Infinity
  let cMaxY = -Infinity
  for (const [x, y] of cutPtsM) {
    if (x < cMinX) cMinX = x
    if (y < cMinY) cMinY = y
    if (x > cMaxX) cMaxX = x
    if (y > cMaxY) cMaxY = y
  }
  if (cMaxX + SPLIT_EPS < minX || maxX + SPLIT_EPS < cMinX || cMaxY + SPLIT_EPS < minY || maxY + SPLIT_EPS < cMinY) {
    return { pieces: [origPoly], didSplit: false }
  }

  // 2) 区分被切线碰到的内洞（进平面图参与剖分）与未碰到的内洞（切完按包含关系挂回）
  const segs: Seg2[] = ringToSegs(outerM)
  const untouchedHoles: { ringLL: Position[]; pt: Position }[] = []
  for (let h = 1; h < ringsLL.length; h++) {
    const hM = cleanOpenRingM(ringsLL[h], lon0, lat0)
    if (hM.length < 3) continue
    const hSegs = ringToSegs(hM)
    const touched = hSegs.some((hs) => cutSegs.some((cs) => segsIntersect(hs, cs)))
    if (touched) {
      segs.push(...hSegs)
    } else {
      const hRingLL = closeRingLL(hM, lon0, lat0, false)
      const pt = interiorPoint({ type: 'Polygon', coordinates: [closeRingLL(hM, lon0, lat0, true)] })
      untouchedHoles.push({ ringLL: hRingLL, pt })
    }
  }
  const polySegCount = segs.length
  segs.push(...cutSegs)

  // 3) 计算所有交点并按参数 t 切分为互不交叉的基础边
  const splits: number[][] = segs.map(() => [0, 1])
  for (let i = 0; i < segs.length; i++) {
    const s1 = segs[i]
    const rx = s1.b[0] - s1.a[0]
    const ry = s1.b[1] - s1.a[1]
    // 只有涉及切割线（至少一条 >= polySegCount）才可能产生新交点，同时顺手处理切割线自交
    const jStart = i < polySegCount ? polySegCount : i + 1
    for (let j = jStart; j < segs.length; j++) {
      const s2 = segs[j]
      if (!segBBoxOverlap(s1, s2, SPLIT_EPS)) continue
      const sx = s2.b[0] - s2.a[0]
      const sy = s2.b[1] - s2.a[1]
      const d = cross2(rx, ry, sx, sy)
      if (Math.abs(d) > 1e-10) {
        const qpx = s2.a[0] - s1.a[0]
        const qpy = s2.a[1] - s1.a[1]
        const t = cross2(qpx, qpy, sx, sy) / d
        const u = cross2(qpx, qpy, rx, ry) / d
        if (t >= -1e-5 && t <= 1 + 1e-5 && u >= -1e-5 && u <= 1 + 1e-5) {
          splits[i].push(Math.max(0, Math.min(1, t)))
          splits[j].push(Math.max(0, Math.min(1, u)))
        }
      } else {
        const p1 = projectTOnSeg(s2.a, s1.a, s1.b)
        if (p1.dist <= SPLIT_EPS) splits[i].push(p1.t)
        const p2 = projectTOnSeg(s2.b, s1.a, s1.b)
        if (p2.dist <= SPLIT_EPS) splits[i].push(p2.t)
        const q1 = projectTOnSeg(s1.a, s2.a, s2.b)
        if (q1.dist <= SPLIT_EPS) splits[j].push(q1.t)
        const q2 = projectTOnSeg(s1.b, s2.a, s2.b)
        if (q2.dist <= SPLIT_EPS) splits[j].push(q2.t)
      }
    }
  }

  // 4) 空间哈希节点合并（O(N) 吸附 0.1 mm 内重合节点）与无向边去重
  const cellSize = 0.002 // 2 mm 桶
  const grid = new Map<string, number[]>()
  const nodes: Pt2[] = []
  const getNode = (p: Pt2): number => {
    const cx = Math.floor(p[0] / cellSize)
    const cy = Math.floor(p[1] / cellSize)
    for (let dx = -1; dx <= 1; dx++) {
      for (let dy = -1; dy <= 1; dy++) {
        const bucket = grid.get(`${cx + dx},${cy + dy}`)
        if (!bucket) continue
        for (const id of bucket) {
          if (Math.hypot(nodes[id][0] - p[0], nodes[id][1] - p[1]) <= SPLIT_EPS) return id
        }
      }
    }
    const id = nodes.length
    nodes.push(p)
    const key = `${cx},${cy}`
    const bucket = grid.get(key)
    if (bucket) bucket.push(id)
    else grid.set(key, [id])
    return id
  }

  const adjSets: Array<Set<number>> = []
  const ensureAdj = (id: number) => {
    while (adjSets.length <= id) adjSets.push(new Set<number>())
  }

  for (let i = 0; i < segs.length; i++) {
    const ts = splits[i].sort((a, b) => a - b)
    const uniq: number[] = [ts[0]]
    for (let k = 1; k < ts.length; k++) {
      if (ts[k] - uniq[uniq.length - 1] > 1e-6) uniq.push(ts[k])
    }
    const { a, b } = segs[i]
    for (let k = 0; k + 1 < uniq.length; k++) {
      const t0 = uniq[k]
      const t1 = uniq[k + 1]
      const p0: Pt2 = [a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0]
      const p1: Pt2 = [a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1]
      const u = getNode(p0)
      const v = getNode(p1)
      if (u === v) continue
      ensureAdj(Math.max(u, v))
      adjSets[u].add(v)
      adjSets[v].add(u)
    }
  }

  // 5) 迭代剪除度为 1 的悬挂毛刺（切割线伸出多边形外的两头、未穿通的断头）
  const queue: number[] = []
  for (let i = 0; i < adjSets.length; i++) {
    if (adjSets[i].size === 1) queue.push(i)
  }
  while (queue.length > 0) {
    const u = queue.pop()!
    if (adjSets[u].size !== 1) continue
    const [v] = adjSets[u]
    adjSets[u].delete(v)
    adjSets[v].delete(u)
    if (adjSets[v].size === 1) queue.push(v)
  }

  // 6) 按出边方位角升序排序，沿最小左转半边提取所有封闭面
  const adjSorted: number[][] = adjSets.map((set, u) => {
    const [ux, uy] = nodes[u]
    return [...set].sort(
      (a, b) =>
        Math.atan2(nodes[a][1] - uy, nodes[a][0] - ux) -
        Math.atan2(nodes[b][1] - uy, nodes[b][0] - ux),
    )
  })
  const adjIndex: Array<Map<number, number>> = adjSorted.map((list) => {
    const m = new Map<number, number>()
    list.forEach((v, idx) => m.set(v, idx))
    return m
  })

  const visited = new Set<string>()
  const faceRingsM: Pt2[][] = []
  const maxSteps = Math.max(32, nodes.length * 4)

  for (let u0 = 0; u0 < adjSorted.length; u0++) {
    for (const v0 of adjSorted[u0]) {
      const startKey = `${u0},${v0}`
      if (visited.has(startKey)) continue
      const cycle: Pt2[] = []
      let prev = u0
      let curr = v0
      let closed = false
      for (let step = 0; step < maxSteps; step++) {
        const key = `${prev},${curr}`
        if (visited.has(key)) break
        visited.add(key)
        cycle.push(nodes[prev])
        const neighbors = adjSorted[curr]
        const idx = adjIndex[curr].get(prev)
        if (idx === undefined || neighbors.length === 0) break
        const next = neighbors[(idx - 1 + neighbors.length) % neighbors.length]
        prev = curr
        curr = next
        if (prev === u0 && curr === v0) {
          closed = true
          break
        }
      }
      if (closed && cycle.length >= 3 && signedAreaM2(cycle) >= minPieceAreaSqm) {
        faceRingsM.push(cycle)
      }
    }
  }

  // 7) 挂回未相交的原始内洞，并用精确面内点过滤掉外部凹湾与被切穿的洞内空腔
  const kept: PolygonGeometry[] = []
  for (const ringM of faceRingsM) {
    const outerLL = closeRingLL(ringM, lon0, lat0, true)
    const holes: Position[][] = []
    for (const h of untouchedHoles) {
      if (pointInRing(h.pt, outerLL)) holes.push(h.ringLL)
    }
    const poly: PolygonGeometry = { type: 'Polygon', coordinates: [outerLL, ...holes] }
    const pt = interiorPoint(poly)
    if (pointInGeometry(pt, origPoly) && polygonAreaM2(poly) >= minPieceAreaSqm) {
      kept.push(poly)
    }
  }

  if (kept.length >= 2) {
    return { pieces: kept, didSplit: true }
  }
  return { pieces: [origPoly], didSplit: false }
}

/**
 * 用一条用户手绘折线（经纬度点列）切分 GeoJSON `Polygon` / `MultiPolygon`。
 *
 * - 支持任意凹多边形、带树冠内洞的多边形、多折点曲线与 MultiPolygon；
 * - 至少产生 2 个面积 ≥ `minPieceAreaSqm` 的有效子块才返回（按面积降序）；
 * - 切线未完全穿透多边形边界时返回 `null`（不修改原几何）。
 */
export function splitGeometryByLine(
  geom: GapGeometry,
  cutLine: Position[],
  minPieceAreaSqm = 1.0,
): PolygonGeometry[] | null {
  if (cutLine.length < 2) return null
  const [lon0, lat0] = geometryOrigin(geom)
  const cutPtsM: Pt2[] = []
  for (const p of cutLine) {
    const xy = toLocalM(p, lon0, lat0)
    if (cutPtsM.length > 0) {
      const prev = cutPtsM[cutPtsM.length - 1]
      if (Math.hypot(xy[0] - prev[0], xy[1] - prev[1]) < 1e-4) continue
    }
    cutPtsM.push(xy)
  }
  if (cutPtsM.length < 2) return null

  const polys: Position[][][] = geom.type === 'Polygon' ? [geom.coordinates] : geom.coordinates
  const out: PolygonGeometry[] = []
  let anySplit = false
  for (const rings of polys) {
    const res = splitSinglePolygon(rings, cutPtsM, lon0, lat0, minPieceAreaSqm)
    if (res.didSplit) anySplit = true
    out.push(...res.pieces)
  }
  if (!anySplit || out.length < 2) return null
  out.sort((a, b) => polygonAreaM2(b) - polygonAreaM2(a))
  return out
}

export type { GapGeometry, MultiPolygonGeometry, PolygonGeometry, Position }
