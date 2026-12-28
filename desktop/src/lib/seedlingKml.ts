/**
 * 现场 GPS 小苗点位（KML / GeoJSON）解析与按当前区块自动裁切（ADR 0002 · Slice B3）。
 *
 * 设计意图：
 * 现场 Garmin 手持 GPS 导出的 `.kml`（例如 `20261124_WGR_Tree.kml`）常把整座种植园多个 Block
 * 的点位混在同一个 `<Folder><name>Waypoints</name>` 里且不含区块标签。用户在桌面端直接导入整园 KML，
 * 本模块按当前影像地理包围盒（外扩 ~13 m 容错边缘树）自动过滤出属于本区块的小苗点并合并 1.5 m 内
 * 原地双击重复点，无需人工在 Google Earth / ArcGIS 里拆分文件。
 */

export interface SeedlingPointFeature {
  type: 'Feature'
  geometry: {
    type: 'Point'
    coordinates: [number, number]
  }
  properties: {
    name: string
    description?: string
  }
}

export interface SeedlingLayer {
  filename: string
  totalInFile: number
  inBlockCount: number
  outsideBlockCount: number
  dedupedCount: number
  features: SeedlingPointFeature[]
}

export interface SeedlingFeatureCollection {
  type: 'FeatureCollection'
  features: SeedlingPointFeature[]
}

interface RawPoint {
  lon: number
  lat: number
  name: string
  description?: string
}

const VALID_COORD = (lon: number, lat: number): boolean =>
  Number.isFinite(lon) &&
  Number.isFinite(lat) &&
  lon >= -180 &&
  lon <= 180 &&
  lat >= -90 &&
  lat <= 90 &&
  !(lon === 0 && lat === 0)

function parseCoordString(raw: string): Array<[number, number]> {
  const out: Array<[number, number]> = []
  for (const tok of raw.trim().split(/\s+/)) {
    if (!tok) continue
    const parts = tok.split(',')
    if (parts.length < 2) continue
    const lon = Number(parts[0])
    const lat = Number(parts[1])
    if (VALID_COORD(lon, lat)) out.push([lon, lat])
  }
  return out
}

function decodeXmlEntities(s: string): string {
  return s
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&amp;/g, '&')
}

function extractTagText(xml: string, tag: string): string {
  const m = new RegExp(`<(?:[\\w-]+:)?${tag}\\b[^>]*>([\\s\\S]*?)<\\/(?:[\\w-]+:)?${tag}>`, 'i').exec(xml)
  if (!m) return ''
  const inner = m[1].replace(/^<!\[CDATA\[([\s\S]*?)\]\]>$/, '$1')
  return decodeXmlEntities(inner).trim()
}

/** 纯正则解析 KML `<Placemark>` 内的 `<Point><coordinates>`，兼容 Node 单测与浏览器环境。 */
function parseKmlPoints(text: string): RawPoint[] {
  const out: RawPoint[] = []
  const pmRe = /<(?:[\w-]+:)?Placemark\b[^>]*>([\s\S]*?)<\/(?:[\w-]+:)?Placemark>/gi
  let pmMatch: RegExpExecArray | null
  let foundPlacemark = false
  while ((pmMatch = pmRe.exec(text)) !== null) {
    foundPlacemark = true
    const block = pmMatch[1]
    const name = extractTagText(block, 'name')
    const desc = extractTagText(block, 'description')
    const ptRe = /<(?:[\w-]+:)?Point\b[^>]*>([\s\S]*?)<\/(?:[\w-]+:)?Point>/gi
    let ptMatch: RegExpExecArray | null
    while ((ptMatch = ptRe.exec(block)) !== null) {
      const coordRaw = extractTagText(ptMatch[1], 'coordinates')
      for (const [lon, lat] of parseCoordString(coordRaw)) {
        out.push({ lon, lat, name, ...(desc ? { description: desc } : {}) })
      }
    }
  }
  if (!foundPlacemark) {
    const ptRe = /<(?:[\w-]+:)?Point\b[^>]*>([\s\S]*?)<\/(?:[\w-]+:)?Point>/gi
    let ptMatch: RegExpExecArray | null
    while ((ptMatch = ptRe.exec(text)) !== null) {
      const coordRaw = extractTagText(ptMatch[1], 'coordinates')
      for (const [lon, lat] of parseCoordString(coordRaw)) {
        out.push({ lon, lat, name: '' })
      }
    }
  }
  return out
}

function parseGeoJsonPoints(text: string): RawPoint[] {
  const obj = JSON.parse(text) as Record<string, unknown>
  const out: RawPoint[] = []

  const visit = (geom: unknown, name: string, desc: string): void => {
    if (!geom || typeof geom !== 'object') return
    const g = geom as Record<string, unknown>
    if (g.type === 'Point' && Array.isArray(g.coordinates) && g.coordinates.length >= 2) {
      const lon = Number(g.coordinates[0])
      const lat = Number(g.coordinates[1])
      if (VALID_COORD(lon, lat)) out.push({ lon, lat, name, ...(desc ? { description: desc } : {}) })
    } else if (g.type === 'MultiPoint' && Array.isArray(g.coordinates)) {
      for (const c of g.coordinates) {
        if (Array.isArray(c) && c.length >= 2) {
          const lon = Number(c[0])
          const lat = Number(c[1])
          if (VALID_COORD(lon, lat)) out.push({ lon, lat, name, ...(desc ? { description: desc } : {}) })
        }
      }
    } else if (g.type === 'GeometryCollection' && Array.isArray(g.geometries)) {
      for (const sub of g.geometries) visit(sub, name, desc)
    }
  }

  if (obj.type === 'FeatureCollection' && Array.isArray(obj.features)) {
    for (const f of obj.features) {
      if (!f || typeof f !== 'object') continue
      const feat = f as Record<string, unknown>
      const pr = (feat.properties && typeof feat.properties === 'object'
        ? (feat.properties as Record<string, unknown>)
        : {})
      visit(feat.geometry, String(pr.name ?? ''), String(pr.description ?? ''))
    }
  } else if (obj.type === 'Feature') {
    const pr = (obj.properties && typeof obj.properties === 'object'
      ? (obj.properties as Record<string, unknown>)
      : {})
    visit(obj.geometry, String(pr.name ?? ''), String(pr.description ?? ''))
  } else {
    visit(obj, '', '')
  }
  return out
}

/** 网格哈希合并原地重复打点（< dedupM 米），O(N) 且零第三方依赖。 */
function dedupClosePoints(pts: RawPoint[], dedupM = 1.5): { kept: RawPoint[]; deduped: number } {
  if (pts.length <= 1 || dedupM <= 0) return { kept: pts, deduped: 0 }
  const degLat = dedupM / 111_000
  const latRef = pts[0].lat
  const cosLat = Math.max(0.1, Math.cos((latRef * Math.PI) / 180))
  const degLon = dedupM / (111_000 * cosLat)
  const r2 = dedupM * dedupM

  const buckets = new Map<string, RawPoint[]>()
  const kept: RawPoint[] = []
  let deduped = 0

  for (const p of pts) {
    const gx = Math.floor(p.lon / degLon)
    const gy = Math.floor(p.lat / degLat)
    let hit = false
    for (let dx = -1; dx <= 1 && !hit; dx++) {
      for (let dy = -1; dy <= 1 && !hit; dy++) {
        const list = buckets.get(`${gx + dx},${gy + dy}`)
        if (!list) continue
        for (const q of list) {
          const mx = (p.lon - q.lon) * 111_000 * cosLat
          const my = (p.lat - q.lat) * 111_000
          if (mx * mx + my * my <= r2) {
            hit = true
            break
          }
        }
      }
    }
    if (hit) {
      deduped += 1
      continue
    }
    kept.push(p)
    const key = `${gx},${gy}`
    const arr = buckets.get(key)
    if (arr) arr.push(p)
    else buckets.set(key, [p])
  }
  return { kept, deduped }
}

/**
 * 解析小苗 GPS 文件（`.kml` / `.geojson`），并按当前影像地理范围自动裁切出本区块点位。
 *
 * @param boundsLonLat 当前影像 `[minLon, minLat, maxLon, maxLat]`（外扩 ~13 m 保留边缘株）
 */
export function parseSeedlingKmlOrGeoJson(
  rawText: string,
  filePathOrName: string,
  boundsLonLat?: [number, number, number, number] | null,
): SeedlingLayer {
  const trimmed = rawText.replace(/^\uFEFF/, '').trim()
  const filename = filePathOrName.split(/[\\/]/).pop() || filePathOrName
  const ext = filename.toLowerCase().split('.').pop() || ''

  if (!trimmed) {
    throw new Error('文件内容为空，未找到任何 GPS 点位')
  }
  if (ext === 'kmz') {
    throw new Error('暂不支持在浏览器端直接解压 KMZ，请先解压出其中的 .kml 文件再导入（命令行脚本支持直接读 KMZ）')
  }

  const looksJson = trimmed.startsWith('{') || ext === 'geojson' || ext === 'json'
  const allPts = looksJson ? parseGeoJsonPoints(trimmed) : parseKmlPoints(trimmed)
  if (allPts.length === 0) {
    throw new Error('文件里没有找到点状 GPS 坐标（<Point><coordinates> 或 GeoJSON Point）—— 若这是多边形边界请用「导入 KML」')
  }

  // 1. 按当前区块包围盒（外扩 0.00012° ≈ 13 m）自动过滤，剔除其他区块点位
  let inPts: RawPoint[]
  if (boundsLonLat && boundsLonLat.length === 4) {
    const pad = 0.00012
    const [minLon, minLat, maxLon, maxLat] = boundsLonLat
    inPts = allPts.filter(
      (p) =>
        p.lon >= minLon - pad &&
        p.lon <= maxLon + pad &&
        p.lat >= minLat - pad &&
        p.lat <= maxLat + pad,
    )
  } else {
    inPts = allPts
  }

  const outsideBlockCount = allPts.length - inPts.length
  // 2. 合并 1.5 m 内原地重复点击
  const { kept, deduped } = dedupClosePoints(inPts, 1.5)

  const features: SeedlingPointFeature[] = kept.map((p, idx) => ({
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [p.lon, p.lat] },
    properties: {
      name: p.name || `S${String(idx + 1).padStart(4, '0')}`,
      ...(p.description ? { description: p.description } : {}),
    },
  }))

  return {
    filename,
    totalInFile: allPts.length,
    inBlockCount: kept.length,
    outsideBlockCount,
    dedupedCount: deduped,
    features,
  }
}

export function seedlingsToFeatureCollection(layer: SeedlingLayer | null): SeedlingFeatureCollection | null {
  if (!layer || layer.features.length === 0) return null
  return {
    type: 'FeatureCollection',
    features: layer.features,
  }
}
