/**
 * 人工分区（MVP 第 1~2 片）：多块检测范围 + 排除区 + 树龄分区的纯函数与 store 行为。
 *
 * 要守住的性质：
 * - 一块检测范围仍存成 Polygon（旧任务 / KML 导入 / Rust 预检都按 Polygon 写过）；
 * - 删到 0 块 = 没圈（null），不是一个空 MultiPolygon；
 * - 分区编号不复用（删掉 X2 再画是 X4；树龄分区按 A1, A2… 递增）；
 * - 树龄分区保存与读回保持 age 字段，不认识的类型或非法 age 会跳过；
 * - 在地图上多画 / 删一块不改 roiRev（不把视野拉走），整体换掉才改。
 */
import type { PolygonGeometry, Zone } from '../src/types'
import {
  appendRoiPart,
  nextZoneId,
  removeRoiPart,
  roiFromParts,
  roiParts,
  zonesFromFeatureCollection,
  zonesToFeatureCollection,
} from '../src/lib/zones'
import { useAppStore } from '../src/store/useAppStore'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

const sq = (x0: number, y0: number, d = 0.001): PolygonGeometry => ({
  type: 'Polygon',
  coordinates: [
    [
      [x0, y0],
      [x0, y0 + d],
      [x0 + d, y0 + d],
      [x0 + d, y0],
      [x0, y0],
    ],
  ],
})
const A = sq(111.2, 1.18)
const B = sq(111.21, 1.18)
const C = sq(111.22, 1.18)

console.log('zones.ts 单元测试\n')

console.log('[1] 检测范围：多块的拼与拆')
const one = appendRoiPart(null, A)
check(one.type === 'Polygon' && one === A, '第一块仍是 Polygon（旧数据形态不变）', one.type)
const two = appendRoiPart(one, B)
check(two.type === 'MultiPolygon' && roiParts(two).length === 2, '第二块变成 MultiPolygon', two.type)
const three = appendRoiPart(two, C)
check(roiParts(three).length === 3, '再画一块是 3 块')
const backToTwo = removeRoiPart(three, 1)
check(
  JSON.stringify(roiParts(backToTwo)) === JSON.stringify([A, C]),
  '删中间一块，剩下的顺序不变',
)
const backToOne = removeRoiPart(backToTwo, 0)
check(backToOne?.type === 'Polygon', '删到只剩一块时退回 Polygon', backToOne?.type)
check(removeRoiPart(backToOne, 0) === null, '删到 0 块 = null（没圈），不是空 MultiPolygon')
check(removeRoiPart(two, 5) === two, '下标越界原样返回')
check(roiFromParts([]) === null && roiParts(null).length === 0, '空的来回转换')

console.log('\n[2] 分区编号与序列化')
const zs: Zone[] = [
  { id: 'X1', kind: 'exclude', geometry: A },
  { id: 'X3', kind: 'exclude', as: 'water', geometry: B },
  { id: 'A2', kind: 'age', age: 'mature', geometry: C },
]
check(nextZoneId(zs, 'exclude') === 'X4', '排除区编号取最大 + 1（不复用删掉的 X2）', nextZoneId(zs, 'exclude'))
check(nextZoneId(zs, 'age') === 'A3', '树龄分区编号按 A 前缀独立递增', nextZoneId(zs, 'age'))
check(nextZoneId([], 'exclude') === 'X1' && nextZoneId([], 'age') === 'A1', '第一个分别是 X1 / A1')
check(zonesToFeatureCollection([]) === null, '没有分区 → null（表示没画）')
const fc = zonesToFeatureCollection(zs)
check(
  fc?.features.length === 3 &&
    fc.features[0].properties.kind === 'exclude' &&
    fc.features[0].properties.as === undefined &&
    fc.features[1].properties.zone_id === 'X3' &&
    fc.features[1].properties.as === 'water' &&
    fc.features[2].properties.kind === 'age' &&
    fc.features[2].properties.age === 'mature',
  '转成 FeatureCollection，kind / as / age 与编号都在（普通排除区不写 as）',
)
const round = zonesFromFeatureCollection(JSON.parse(JSON.stringify(fc)))
check(JSON.stringify(round) === JSON.stringify(zs), '存进任务再读回来逐字一致')

console.log('\n[3] 读任务文件要宽容')
const mixed = {
  type: 'FeatureCollection',
  features: [
    { type: 'Feature', geometry: A, properties: { zone_id: 'X1', kind: 'exclude' } },
    { type: 'Feature', geometry: A, properties: { zone_id: 'X9', kind: 'exclude', as: 'road' } },
    { type: 'Feature', geometry: A, properties: { zone_id: 'X10', kind: 'exclude', as: 'alien' } },
    { type: 'Feature', geometry: B, properties: { zone_id: 'A1', kind: 'age', age: 'mature' } },
    { type: 'Feature', geometry: B, properties: { zone_id: 'A9', kind: 'age', age: 'bad_age' } },
    { type: 'Feature', geometry: B, properties: { zone_id: 'F1', kind: 'future_kind' } },
    { type: 'Feature', geometry: { type: 'Point', coordinates: [111.2, 1.18] }, properties: { kind: 'exclude' } },
    { type: 'Feature', geometry: C, properties: { kind: 'exclude' } },
  ],
}
const got = zonesFromFeatureCollection(mixed)
check(
  got.length === 5 &&
    got[1]?.id === 'X9' &&
    got[1]?.as === 'road' &&
    got[2]?.id === 'X10' &&
    got[2]?.as === undefined &&
    got[3]?.id === 'A1' &&
    got[3]?.age === 'mature',
  '收合法 exclude（含 road/water，非法 as 回退普通排除区）与 age，跳过非法 age、未知类型与点要素',
  JSON.stringify(got.map((z) => `${z.id}:${z.kind}${z.as ? ':' + z.as : ''}${z.age ? ':' + z.age : ''}`)),
)
check(got[4]?.id === 'X11', '没带编号的补一个不撞车的编号', got[4]?.id ?? '')
check(
  zonesFromFeatureCollection(null).length === 0 &&
    zonesFromFeatureCollection({ type: 'Polygon' }).length === 0,
  'null / 不是 FeatureCollection → 空',
)

console.log('\n[4] store：画 / 删 与视野跳转')
const st = useAppStore.getState()
st.setRoi(null)
st.setZones([])
const rev0 = useAppStore.getState().roiRev
st.addRoiPart(A)
st.addRoiPart(B)
check(roiParts(useAppStore.getState().roi).length === 2, 'addRoiPart 两次 → 两块')
check(useAppStore.getState().roiRev === rev0, '在地图上多画不改 roiRev（视野不被拉走）')
st.removeRoiPart(0)
check(
  JSON.stringify(useAppStore.getState().roi) === JSON.stringify(B),
  'removeRoiPart 删第一块，剩 B',
)
check(useAppStore.getState().roiRev === rev0, '删一块也不改 roiRev')
st.setRoi(A)
check(useAppStore.getState().roiRev === rev0 + 1, '整体换掉（导入 / 打开任务）才改 roiRev')
st.addZone('exclude', A)
st.addZone('exclude', B, { as: 'water' })
st.removeZone('X1')
st.addZone('exclude', C)
st.updateZoneExcludeAs('X2', 'road')
st.updateZoneExcludeAs('X3', 'undeveloped')
st.addZone('age', A, 'mature')
st.updateZoneAge('A1', 'young')
const ids = useAppStore.getState().zones.map((z) => z.id).join(',')
check(ids === 'X2,X3,A1', '删掉 X1 后再画是 X3，树龄分区独立编 A1', ids)
const x2 = useAppStore.getState().zones.find((z) => z.id === 'X2')
const x3 = useAppStore.getState().zones.find((z) => z.id === 'X3')
check(x2?.as === 'road' && x3?.as === undefined, 'updateZoneExcludeAs 可以在不种 / 道路 / 水体间切换', `${x2?.as}/${x3?.as}`)
const a1 = useAppStore.getState().zones.find((z) => z.id === 'A1')
check(a1?.kind === 'age' && a1.age === 'young', 'updateZoneAge 可以随时切换大树/中等/小苗', String(a1?.age))
st.setZones([])
st.setRoi(null)

if (failures > 0) {
  console.error(`\n❌ zones.test.ts: ${failures} 项失败`)
  process.exit(1)
}
console.log('\n✅ zones.test.ts: 全部通过')
