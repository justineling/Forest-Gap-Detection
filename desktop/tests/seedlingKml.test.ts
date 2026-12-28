import { parseSeedlingKmlOrGeoJson, seedlingsToFeatureCollection } from '../src/lib/seedlingKml'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? ` · ${detail}` : ''}`)
  if (!ok) failures += 1
}

console.log('=== seedlingKml.test.ts ===')

const SAMPLE_KML = `<?xml version="1.0" encoding="utf-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document><Folder><name>Waypoints</name>
    <Placemark><name>00152</name><description>2026-11-10</description>
      <Point><coordinates>111.195000,1.180000,10.7</coordinates></Point></Placemark>
    <Placemark><name>00152_dup</name><description>2026-11-10</description>
      <Point><coordinates>111.195004,1.180002,10.7</coordinates></Point></Placemark>
    <Placemark><name>00153</name>
      <Point><coordinates>111.195090,1.180000,10.1</coordinates></Point></Placemark>
    <Placemark><name>OtherBlock</name>
      <Point><coordinates>111.206000,1.196500,5.2</coordinates></Point></Placemark>
  </Folder></Document>
</kml>`

const blkBounds: [number, number, number, number] = [111.1877, 1.1745, 111.2023, 1.1881]

const r1 = parseSeedlingKmlOrGeoJson(SAMPLE_KML, 'D:\\GPS\\20261124_WGR_Tree.kml', blkBounds)
check(
  r1.filename === '20261124_WGR_Tree.kml' &&
    r1.totalInFile === 4 &&
    r1.outsideBlockCount === 1 &&
    r1.dedupedCount === 1 &&
    r1.inBlockCount === 2,
  'Garmin 多区块 KML 自动裁切本区块并合并 1.5m 双击重复点',
  JSON.stringify({
    total: r1.totalInFile,
    in: r1.inBlockCount,
    out: r1.outsideBlockCount,
    dedup: r1.dedupedCount,
  }),
)

const fc1 = seedlingsToFeatureCollection(r1)
check(
  fc1 !== null && fc1.features.length === 2 && fc1.features[0].properties.name === '00152',
  'FeatureCollection 转换保留点位名与经纬度',
)

// 全在区块外时返回 inBlockCount = 0（不抛异常，方便 UI 明确提示）
const otherBounds: [number, number, number, number] = [111.3, 1.3, 111.4, 1.4]
const rOut = parseSeedlingKmlOrGeoJson(SAMPLE_KML, '20261124_WGR_Tree.kml', otherBounds)
check(
  rOut.totalInFile === 4 && rOut.inBlockCount === 0 && rOut.outsideBlockCount === 4,
  '全部点落在其他区块时返回 inBlockCount=0 且计数准确',
)
check(seedlingsToFeatureCollection(rOut) === null, '0 点时 FeatureCollection 返回 null')

// GeoJSON MultiPoint 兼容
const gj = JSON.stringify({
  type: 'FeatureCollection',
  features: [
    { type: 'Feature', properties: { name: 'M1' }, geometry: { type: 'MultiPoint', coordinates: [[111.195, 1.18], [111.196, 1.181]] } },
  ],
})
const rGj = parseSeedlingKmlOrGeoJson(gj, 'seedlings.geojson', blkBounds)
check(rGj.inBlockCount === 2, '支持 GeoJSON MultiPoint 解析', `got=${rGj.inBlockCount}`)

if (failures > 0) process.exit(1)
console.log('ALL PASSED')
