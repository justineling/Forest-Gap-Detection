/**
 * 状态层验证 / 回归测试（Node 直跑，不经浏览器）。
 *
 * 覆盖需求③（按类别过滤）与需求④（增删改 + 人工留痕）——
 * 这两项是纯逻辑，不需要 DOM，因此可以在 Node 里完整验证。
 *
 * 不依赖 output/（用构造的小要素），随时可跑。
 */
import { useAppStore, selectVisibleGaps, recommendWorkers, clampWorkers } from '../src/store/useAppStore'
import { DENSITY_PRESETS } from '../src/lib/estimate'
import { detectParamDrift } from '../src/lib/paramDrift'
import { estimate } from '../src/lib/estimate'
import type { GapClass, GapFeature, PlantingGrid, PolygonGeometry } from '../src/types'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

/** 构造一个边长 ~85 m 的方形（约 7,225 m²），位于马来西亚砂拉越园区范围内 */
function squareAt(lon: number, lat: number, sizeM = 85): PolygonGeometry {
  const mPerDegLat = 110577
  const mPerDegLon = 110577 * Math.cos((lat * Math.PI) / 180)
  const dLat = sizeM / mPerDegLat
  const dLon = sizeM / mPerDegLon
  return {
    type: 'Polygon',
    coordinates: [
      [
        [lon, lat],
        [lon + dLon, lat],
        [lon + dLon, lat + dLat],
        [lon, lat + dLat],
        [lon, lat],
      ],
    ],
  }
}

function feat(id: string, cls: GapClass, lon: number, lat: number): GapFeature {
  const geometry = squareAt(lon, lat)
  return {
    type: 'Feature',
    geometry,
    properties: {
      gap_id: id,
      class: cls,
      class_label: cls,
      area_sqm: 7225,
      centroid_utm: [lon, lat],
    },
  }
}

const S = useAppStore

console.log('\n初始化状态')
S.getState().setGaps([
  feat('A0001', 'open_patch', 111.2000, 1.1800),
  feat('A0002', 'vacant_slot', 111.2020, 1.1810),
  feat('A0003', 'road', 111.2040, 1.1820),
  feat('A0004', 'alley_gap', 111.2060, 1.1830),
])
check(S.getState().gaps.length === 4, '载入 4 个要素', `实际 ${S.getState().gaps.length}`)

// ---------- 需求③ 默认可见性 ----------
console.log('\n③ 按类别过滤（默认只显示"确定需补种"）')
const vis = S.getState().visibleClasses
check(vis.open_patch && vis.vacant_slot, 'open_patch / vacant_slot 默认可见')
check(!vis.road && !vis.alley_gap, 'road / alley_gap 默认隐藏')
const shown = selectVisibleGaps(S.getState())
check(shown.length === 2, '默认可见要素数 = 2', `实际 ${shown.length}`)

S.getState().toggleClass('road')
check(selectVisibleGaps(S.getState()).length === 3, '勾选 road 后可见数 = 3')

// alley_gap 属于 not_needed 组（不是 unplantable），所以要勾它自己的组
S.getState().setGroupVisible('not_needed', true)
check(
  selectVisibleGaps(S.getState()).length === 4,
  '整组勾选"不计入"后可见数 = 4',
  `实际 ${selectVisibleGaps(S.getState()).length}`,
)

// 整组取消：unplantable 组只有 road，取消后应回到 3
S.getState().setGroupVisible('unplantable', false)
check(
  selectVisibleGaps(S.getState()).length === 3,
  '整组取消"不可种植"后可见数 = 3',
  `实际 ${selectVisibleGaps(S.getState()).length}`,
)
check(!S.getState().visibleClasses.road, '取消整组后 road 也被取消')
check(S.getState().visibleClasses.alley_gap, '取消 unplantable 组不影响 not_needed 组')
S.getState().setGroupVisible('unplantable', true)

// ---------- 需求④ 新增 ----------
console.log('\n④ 人工新增')
const newId = S.getState().addGap(squareAt(111.2080, 1.1840, 60))
const added = S.getState().gaps.find((f) => f.properties.gap_id === newId)
check(!!added, '新增成功并返回 id', newId)
check(added?.properties.class === 'manual_add', '新要素类别 = manual_add')
check(added?.properties.source === 'manual', '新要素 source = manual')
check(added?.properties.edited === true, '新要素标记 edited')
check(
  Math.abs((added?.properties.area_sqm ?? 0) - 3600) < 120,
  '新增面积按几何重算（60×60 = 3,600 m²，容差 120）',
  `实际 ${added?.properties.area_sqm} m²`,
)

// 人工新增必须计入"确定需补种"（否则用户画了却不算数）
const estAfterAdd = estimate(S.getState().gaps)
check(
  estAfterAdd.per_gap.some((r) => r.gap_id === newId),
  '新增的多边形参与估算（被识别为可种植）',
)
check(
  estAfterAdd.points.some((p) => p.gap_id === newId),
  '新增的多边形产出了补种点位',
)

// ---------- 需求④ 改判 ----------
console.log('\n④ 改判类别（original_class 必须保留原值）')
S.getState().setGapClass('A0001', 'uncertain')
const changed = S.getState().gaps.find((f) => f.properties.gap_id === 'A0001')
check(changed?.properties.class === 'uncertain', '类别已改为 uncertain')
check(
  changed?.properties.original_class === 'open_patch',
  'original_class 记录的是原值 open_patch（不是被自己覆盖）',
  `实际 ${changed?.properties.original_class}`,
)
check(changed?.properties.edited === true, '标记 edited')

// 二次改判：original_class 应保持最初的值
S.getState().setGapClass('A0001', 'vacant_slot')
const changed2 = S.getState().gaps.find((f) => f.properties.gap_id === 'A0001')
check(
  changed2?.properties.original_class === 'open_patch',
  '二次改判后 original_class 仍是最初的 open_patch',
  `实际 ${changed2?.properties.original_class}`,
)

// ---------- 需求④ 改边界 ----------
console.log('\n④ 修改边界')
const before = S.getState().gaps.find((f) => f.properties.gap_id === 'A0002')!
S.getState().updateGapGeometry('A0002', squareAt(111.2020, 1.1810, 60))
const after = S.getState().gaps.find((f) => f.properties.gap_id === 'A0002')!
check(
  (after.properties.area_sqm ?? 0) < (before.properties.area_sqm ?? 0),
  '改小边界后面积下降',
  `${before.properties.area_sqm} → ${after.properties.area_sqm} m²`,
)
check(after.properties.edited === true, '标记 edited')
check(
  after.properties.original_class === 'vacant_slot',
  'original_class 记录原类别 vacant_slot',
)

// ---------- 需求④ 删除 ----------
console.log('\n④ 删除')
S.getState().select('A0003')
S.getState().deleteGap('A0003')
check(
  !S.getState().gaps.some((f) => f.properties.gap_id === 'A0003'),
  '要素已从列表移除',
)
check(S.getState().selectedId === null, '删除后清空选中')
check(S.getState().manualDeleted === 1, '删除计数 +1', `实际 ${S.getState().manualDeleted}`)

// ---------- 编辑留痕汇总 ----------
console.log('\n④ 编辑留痕计数（状态栏展示）')
const st = S.getState()
check(st.manualAdded === 1, '新增计数 = 1', `实际 ${st.manualAdded}`)
// 2026-10-18 语义调整：改判类别也算一次编辑（以前只统计改边界，状态栏的 ✎ 会漏数）
// 本段共 2 次改判（uncertain / vacant_slot）+ 1 次改边界
check(st.manualEdited === 3, '编辑计数 = 3（2 次改判 + 1 次改边界）', `实际 ${st.manualEdited}`)
check(st.manualDeleted === 1, '删除计数 = 1', `实际 ${st.manualDeleted}`)
check(S.getState().logs.length > 0, '日志已记录操作', `${S.getState().logs.length} 条`)

// ---------- 估算联动：编辑/复核后自动增量刷新（保持种植点位不消失且数值不陈旧） ----------
console.log('\n⑤ 复核与编辑后估算结果保持并同步更新')
S.getState().runEstimate()
const estBeforeEdit = S.getState().estimateResult
check(!!estBeforeEdit && estBeforeEdit.points.length > 0, 'runEstimate 产出结果与种植点位')

// 1) 简化复核确认原类别（如 A0002 本来就是可种植类别 vacant_slot）：点位与结果应完整保留
S.getState().applySimplifiedReviewAction('A0002', 1)
check(
  S.getState().estimateResult !== null &&
    S.getState().estimateResult!.points.length === estBeforeEdit!.points.length,
  '复核确认原类别后种植点位保留不消失',
)

// 2) 新增可种植要素后自动增量纳入估算（点数同步增加，不清空为 null）
const addedEstId = S.getState().addGap(squareAt(111.2100, 1.1850, 50))
const estAfterAddEst = S.getState().estimateResult
check(
  estAfterAddEst !== null &&
    estAfterAddEst.per_gap.some((r) => r.gap_id === addedEstId) &&
    estAfterAddEst.points.some((p) => p.gap_id === addedEstId),
  '新增要素后估算结果与种植点位同步增量更新',
)

// 3) 改判为不可种植后从估算中剔除且其余块点位保留
S.getState().setGapClass(addedEstId, 'road')
const estAfterReject = S.getState().estimateResult
check(
  estAfterReject !== null &&
    !estAfterReject.per_gap.some((r) => r.gap_id === addedEstId) &&
    estAfterReject.points.length === estBeforeEdit!.points.length,
  '改判不可种后剔除该块点位，其余点位不消失',
)

// 4) 调整退让距离时保留点位开关并按新退让刷新
S.getState().setClearance(1.0)
check(S.getState().estimateResult !== null, '调整退让距离后估算点位按新规则刷新')
S.getState().setClearance(0.5)

// ---------- 重跑合并（序 5）：store 层集成 ----------
console.log('\n⑥ 重跑合并（applyRerun）—— 删除与改判要能被重放')
{
  const S2 = useAppStore
  // 造两个算法要素：A 会被用户删掉，B 会被改判
  const a = feat('A1', 'open_patch', 111.2200, 1.1900)
  const b = feat('B1', 'open_patch', 111.2300, 1.1900)
  S2.getState().setGaps([a, b], null)

  // 用户操作：删 A、把 B 改判成「林间空隙」
  S2.getState().deleteGap('A1')
  S2.getState().setGapClass('B1', 'alley_gap')
  check(S2.getState().deletedFeatures.length === 1, '删除后留下快照（用于重放）', String(S2.getState().deletedFeatures.length))

  // 算法重跑：同一位置出了新 id（A2/B2），形状略变
  const a2 = feat('A2', 'open_patch', 111.22003, 1.19003)
  const b2 = feat('B2', 'open_patch', 111.23003, 1.19003)
  const stats = S2.getState().applyRerun([a2, b2], 'keep_manual')

  check(stats.replayed_deletes === 1, '重放删除 1 次', String(stats.replayed_deletes))
  check(stats.replayed_edits === 1, '重放改判 1 次', String(stats.replayed_edits))
  const ids = S2.getState().gaps.map((f) => f.properties.gap_id)
  check(!ids.includes('A2'), 'A2 被丢弃（用户标为误报的那块没复活）', ids.join(','))
  check(ids.includes('B2'), 'B2 保留')
  const b2feat = S2.getState().gaps.find((f) => f.properties.gap_id === 'B2')
  check(
    b2feat?.properties.class === 'alley_gap',
    'B2 的类别沿用用户改判值（没被算法改回去）',
    String(b2feat?.properties.class),
  )
  check(
    b2feat?.properties.replayed_from === 'B1',
    '留痕 replayed_from 指向旧 id',
    String(b2feat?.properties.replayed_from),
  )
  // 2026-11-03 语义变更：以前是"合并后删除记录清空"—— 那正是同一会话第二次重跑时
  // 误报复活的根源。现在换成新基线里被合并丢掉的那块（A2），下一次重跑还能接着重放。
  check(
    S2.getState().deletedFeatures.map((f) => f.properties.gap_id).join(',') === 'A2',
    '合并后换基线：删除记录换成新基线里被丢掉的块（A2），不再清空',
    S2.getState().deletedFeatures.map((f) => f.properties.gap_id).join(','),
  )

  // 完全覆盖：人工痕迹全丢
  S2.getState().deleteGap('B2')
  const st2 = S2.getState().applyRerun([feat('C1', 'open_patch', 111.2400, 1.1900)], 'overwrite')
  check(st2.replayed_deletes === 0 && st2.replayed_edits === 0, 'overwrite 不重放任何人工操作')
  check(S2.getState().gaps.length === 1, 'overwrite 只留算法结果', String(S2.getState().gaps.length))
}

// ---------- ⑥b R4：重跑必须刷新算法网格，撤销/重做要同进同退 ----------
console.log('\n⑥b R4 重跑合并（applyRerun + plantingGrid）—— 网格与要素同进同退')
{
  const S4 = useAppStore
  const gridOld: PlantingGrid = {
    plant_pitch_m: 8.45, row_pitch_m: 7.32, skew_offset_m: 4.225,
    row_azimuth_deg: 0.67, azimuth_deg: 0.67,
    origin_x_m: 522700, origin_y_m: 131500,
    anchor_lon: 111.2039, anchor_lat: 1.18999,
  }
  // 新一轮：方位从 0.67° 变成实测 58.98°，原点也变了
  const gridNew: PlantingGrid = {
    ...gridOld, row_azimuth_deg: 58.98, azimuth_deg: 58.98,
    origin_x_m: 522702.3, quality: 0.527,
  }
  S4.getState().setGaps([feat('R4-A', 'open_patch', 111.2200, 1.1900)], gridOld)
  S4.setState({ past: [], future: [] })       // 干净起点，不受前面几节影响
  check(S4.getState().plantingGrid === gridOld, '初始 plantingGrid = 旧网格')

  S4.getState().applyRerun([feat('R4-B', 'open_patch', 111.2200, 1.1900)],
    'keep_manual', gridNew)
  check(S4.getState().plantingGrid === gridNew,
    '★ 重跑后 plantingGrid = 新结果的 planting_grid',
    `方位 ${S4.getState().plantingGrid?.row_azimuth_deg}°`)
  check(S4.getState().gaps[0]?.properties.gap_id === 'R4-B', '要素也换成新结果')

  S4.getState().undo()
  check(S4.getState().plantingGrid === gridOld, '★ 撤销重跑后回到旧网格',
    `方位 ${S4.getState().plantingGrid?.row_azimuth_deg}°`)
  check(S4.getState().gaps[0]?.properties.gap_id === 'R4-A', '撤销后要素回到旧结果')

  S4.getState().redo()
  check(S4.getState().plantingGrid === gridNew, '重做后网格回到新值')
  check(S4.getState().gaps[0]?.properties.gap_id === 'R4-B', '重做后要素回到新结果')

  // 省略第三参数时保持现状（其它调用方不用跟着改）
  S4.getState().applyRerun([feat('R4-C', 'open_patch', 111.2200, 1.1900)], 'keep_manual')
  check(S4.getState().plantingGrid === gridNew, '不传网格时保持现状（兼容其它调用方）')

  // 新结果没有网格：显式 null 必须清掉旧网格，撤销还能还原
  S4.getState().applyRerun([feat('R4-D', 'open_patch', 111.2200, 1.1900)],
    'keep_manual', null)
  check(S4.getState().plantingGrid === null, '显式 null 时清掉旧网格（不拿旧相位套新结果）')
  S4.getState().undo()
  check(S4.getState().plantingGrid === gridNew, '撤销后 null 也回退到上一份网格')
}

// ---------- 检测状态（P0 检测面板） ----------
console.log('\n⑦ 检测进度与参数 —— 进度条的数据源必须可靠')
{
  const S3 = useAppStore
  S3.getState().detectReset()

  // 1) 未开始时不该显示进度条
  check(S3.getState().detect.running === false, '初始未运行')
  check(S3.getState().detect.finished === null, '初始没有结束态')

  // 2) started → running
  S3.getState().detectBegin()
  check(S3.getState().detect.running === true, 'detectBegin 置为运行中')
  check(S3.getState().detect.startedAt !== null, '记录了开始时间')

  // 3) progress 必须逐字段合并（sidecar 的字段名是 snake_case）
  S3.getState().detectProgress({
    stage: 'tile_processing',
    done: 128,
    total: 528,
    ratio: 0.2424,
    elapsed_s: 84.5,
    eta_s: 264,
    gaps_found: 312,
    gap_area_sqm: 88_500,
  })
  const d = S3.getState().detect
  check(d.done === 128 && d.total === 528, '进度数已更新', `${d.done}/${d.total}`)
  check(Math.abs(d.ratio - 0.2424) < 1e-9, 'ratio 已更新')
  check(d.etaS === 264, 'ETA 已更新（用于"预计剩余"）', String(d.etaS))
  check(d.gapsFound === 312, '已发现空地数已更新', String(d.gapsFound))
  check(d.elapsedS === 84.5, 'elapsed_s → elapsedS 映射正确')

  // 4) done=0 是合法值，不能被 `||` 吞掉（踩过这种坑：进度条永远不动）
  S3.getState().detectProgress({ done: 0, total: 528, ratio: 0 })
  check(S3.getState().detect.done === 0, 'done=0 不被当成"没传"', String(S3.getState().detect.done))

  // 5) 部分字段缺失时保留旧值，不能把 total 清成 0
  S3.getState().detectProgress({ done: 300 })
  check(
    S3.getState().detect.total === 528,
    '只传 done 时 total 保持旧值',
    String(S3.getState().detect.total),
  )

  // 5b) 后处理阶段显式传 eta_s: null + message 时必须清空旧 ETA 并展示阶段文案（不卡在「预计剩余 0 秒」）
  S3.getState().detectProgress({
    stage: 'grid_survey',
    done: 0,
    total: 0,
    ratio: 0.56,
    eta_s: null,
    message: '正在拟合种植格网…',
  })
  check(
    S3.getState().detect.etaS === null && S3.getState().detect.message === '正在拟合种植格网…',
    '显式 eta_s=null 清空旧剩余时间并更新阶段文案',
    `etaS=${S3.getState().detect.etaS}, msg=${S3.getState().detect.message}`,
  )

  // 6) 结束
  S3.getState().detectFinish({
    ok: true,
    elapsedS: 350.2,
    gaps: 1443,
    areaSqm: 383_426,
    message: '1,443 块空地',
  })
  const f = S3.getState().detect
  check(f.running === false, '结束后 running=false')
  check(f.finished?.ok === true && f.finished.gaps === 1443, '结束态记录块数', String(f.finished?.gaps))
  check(f.stage === 'done', 'stage 变为 done', f.stage)

  // 7) 失败态
  S3.getState().detectFinish({ ok: false, elapsedS: 0, gaps: 0, areaSqm: 0, message: '[E3001] 没有可处理的瓦片' })
  check(S3.getState().detect.finished?.ok === false, '失败态可记录')
  check(S3.getState().detect.stage === 'failed', 'stage 变为 failed')

  // 8) 关闭 → 完全清空（进度条不占位置）
  S3.getState().detectReset()
  check(S3.getState().detect.finished === null, 'detectReset 清掉结束态')

  // 9) 参数：默认值 + 修改
  const p0 = S3.getState().detectParams
  // 进程数默认值随本机核数变（4 核以下 2 / 5~8 核 4 / 9 核以上 6），
  // 所以断言"等于推荐值"而不是写死 4 —— 写死会在不同机器上假红。
  check(
    p0.workers === recommendWorkers() &&
      p0.targetDensity === 150 &&
      p0.autoBuildDerived === false &&
      p0.allowOffRow === false &&
      p0.forestMode === 'exclude' &&
      p0.treeSafetyRadiusM === 0,
    `默认参数：线程数按本机核数推荐（本机 ${recommendWorkers()}）/ 150 株 / YOLO26 默认剔除野生林与自动安全半径 / 严格对行`,
    JSON.stringify(p0),
  )
  check(
    DENSITY_PRESETS.some((d) => d.value === 148),
    '密度快捷档位包含 148 株/ha',
  )
  S3.getState().setDetectParam({ workers: 6 })
  check(S3.getState().detectParams.workers === 6, '参数可改')
  check(S3.getState().detectParams.targetDensity === 150, '改一个不影响另一个')
  S3.getState().setDetectParam({ workers: 4, targetDensity: 150, useRoi: true })
  const hw = typeof navigator !== 'undefined' && navigator.hardwareConcurrency ? navigator.hardwareConcurrency : 0
  if (hw > 0 && hw < 6) {
    check(
      clampWorkers(6) === recommendWorkers(),
      `跨机持久化越界进程数（6 > ${hw} 核）自动回落推荐值（${recommendWorkers()}）`,
    )
  }
  check(clampWorkers(-1) === recommendWorkers() && clampWorkers(99) === recommendWorkers(), '非法进程数回落推荐值')
}

// ---------- 撤销 / 重做 + 批量操作（P1） ----------
console.log('\n⑧ 撤销/重做与批量操作 —— 批量必须算一步')
{
  const S = useAppStore
  const f1 = feat('U1', 'open_patch', 111.20, 1.19)
  const f2 = feat('U2', 'open_patch', 111.21, 1.19)
  const f3 = feat('U3', 'open_patch', 111.22, 1.19)
  S.getState().setGaps([f1, f2, f3], null)
  check(S.getState().past.length === 0, '载入新结果清空历史')

  // ---- 单块删除 + 撤销 ----
  S.getState().deleteGap('U1')
  check(S.getState().gaps.length === 2, '删除后剩 2 块')
  check(S.getState().past.length === 1, '压入 1 步历史')
  S.getState().undo()
  check(S.getState().gaps.length === 3, '撤销后恢复 3 块')
  check(
    S.getState().gaps.some((f) => f.properties.gap_id === 'U1'),
    'U1 回来了',
  )
  check(S.getState().future.length === 1, '重做栈有 1 步')
  S.getState().redo()
  check(S.getState().gaps.length === 2, '重做后又是 2 块')

  // ---- ★ 批量删除：一次操作 = 一步撤销 ----
  S.getState().setGaps([f1, f2, f3], null)
  const before = S.getState().past.length
  S.getState().batchDeleteGaps(['U1', 'U2', 'U3'])
  check(S.getState().gaps.length === 0, '批量删完是 0 块')
  check(
    S.getState().past.length === before + 1,
    '批量删 3 块只压 1 步（不是 3 步）',
    `${before} → ${S.getState().past.length}`,
  )
  S.getState().undo()
  check(
    S.getState().gaps.length === 3,
    '★ 按一次 Ctrl+Z 三块全部恢复',
    String(S.getState().gaps.length),
  )

  // ---- 批量改判 ----
  S.getState().setGaps([f1, f2, f3], null)
  const me0 = S.getState().manualEdited
  S.getState().batchSetClass(['U1', 'U2'], 'undeveloped')
  const changed = S.getState().gaps.filter((f) => f.properties.class === 'undeveloped')
  check(changed.length === 2, '两块被改判', String(changed.length))
  check(
    changed.every((f) => f.properties.edited === true && f.properties.original_class === 'open_patch'),
    '改判留痕：edited + original_class',
  )
  check(
    S.getState().manualEdited === me0 + 2,
    '人工改判计数 +2（相对增量，不受前面用例累计影响）',
    `${me0} → ${S.getState().manualEdited}`,
  )
  S.getState().undo()
  const back = S.getState().gaps.filter((f) => f.properties.class === 'open_patch')
  check(back.length === 3, '撤销后全部回到连片空地', String(back.length))

  // ---- 改判成同一类别：不该产生历史 ----
  const pastN = S.getState().past.length
  S.getState().batchSetClass(['U1'], 'open_patch')
  check(S.getState().past.length === pastN, '无实际变化时不压历史')

  // ---- 新操作清空重做栈 ----
  S.getState().setGaps([f1, f2, f3], null)
  S.getState().deleteGap('U1')
  S.getState().undo()
  check(S.getState().future.length === 1, '撤销后有可重做项')
  S.getState().deleteGap('U2')
  check(S.getState().future.length === 0, '新操作清空重做栈（避免时间线分叉）')

  // ---- 历史上限 ----
  S.getState().setGaps([f1, f2, f3], null)
  for (let i = 0; i < 45; i++) {
    S.getState().setGapClass('U1', i % 2 === 0 ? 'alley_gap' : 'open_patch')
  }
  check(S.getState().past.length === 40, '历史栈封顶 40 步', String(S.getState().past.length))

  // ---- 多选 ----
  S.getState().setGaps([f1, f2, f3], null)
  S.getState().select('U1')
  check(S.getState().selectedIds.length === 1 && S.getState().selectedId === 'U1', '单选')
  S.getState().toggleSelect('U2')
  check(S.getState().selectedIds.length === 2, 'Shift 点击加选', S.getState().selectedIds.join(','))
  check(S.getState().selectedId === null, '多选时 selectedId 为 null（属性面板不误显示单块）')
  S.getState().toggleSelect('U1')
  check(S.getState().selectedIds.length === 1, '再点一次减选')
  check(S.getState().selectedId === 'U2', '剩一个时 selectedId 自动回填')
  S.getState().selectMany(['U1', 'U2', 'U3'])
  check(S.getState().selectedIds.length === 3, '框选整体替换选择')
  S.getState().clearSelection()
  check(S.getState().selectedIds.length === 0 && S.getState().selectedId === null, '清空选择')

  // ---- 删除时同步收缩选择集 ----
  S.getState().selectMany(['U1', 'U2'])
  S.getState().deleteGap('U1')
  check(
    S.getState().selectedIds.length === 1 && S.getState().selectedIds[0] === 'U2',
    '删掉的那块从选择集里移除',
    S.getState().selectedIds.join(','),
  )

  // ---- ★ 拖拽顶点：连续几十次 change 只能算一步 ----
  S.getState().setGaps([f1, f2, f3], null)
  const pastDrag = S.getState().past.length
  for (let i = 0; i < 12; i++) {
    S.getState().updateGapGeometry('U1', squareAt(111.2 + i * 0.00001, 1.19, 40))
  }
  check(
    S.getState().past.length === pastDrag + 1,
    '★ 连续 12 次几何更新只压 1 步（拖一次 = 撤销一次）',
    `${pastDrag} → ${S.getState().past.length}`,
  )
  S.getState().undo()
  check(
    S.getState().gaps.find((f) => f.properties.gap_id === 'U1')?.properties.edited !== true,
    '撤销一次即回到拖拽前（而不是回退一小段）',
  )

  // ---- 聚焦（复核清单） ----
  S.getState().focusGap('U3')
  const n1 = S.getState().focus?.nonce ?? 0
  S.getState().focusGap('U3')
  const n2 = S.getState().focus?.nonce ?? 0
  check(n2 > n1, '连续点同一块也会触发飞行（nonce 递增）', `${n1} → ${n2}`)
  check(S.getState().selectedId === 'U3', '聚焦同时选中')

  S.getState().setGaps([], null)
}

// ---------- 撤销 / 重做的名字 + 导出过期判定（2026-11-03）----------
console.log('\n撤销 / 重做标签 · 导出版本号')
{
  const S2 = useAppStore
  S2.getState().setGaps([feat('R1', 'open_patch', 111.2, 1.18), feat('R2', 'uncertain', 111.201, 1.18)], null)
  S2.getState().deleteGap('R1')
  S2.getState().undo()
  check(S2.getState().future[0]?.label === '删除 R1', '★ 撤销后重做栈顶 = 被撤的那一步（不再是「当前状态」）', S2.getState().future[0]?.label)
  S2.getState().redo()
  const logs = S2.getState().logs
  check(logs[logs.length - 1].endsWith('↷ 重做：删除 R1'), '★ 重做日志写出做的是什么', logs[logs.length - 1])
  check(S2.getState().past[S2.getState().past.length - 1]?.label === '删除 R1', '重做后再撤销，名字仍是「删除 R1」')

  // 版本号：导出 → 改 → 过期；撤销回去 → 不过期；撤销后改别的 → 必须过期（号不能撞回去）
  S2.getState().setGaps([feat('V1', 'open_patch', 111.2, 1.18), feat('V2', 'uncertain', 111.201, 1.18)], null)
  check(S2.getState().editRev === 0 && S2.getState().exportSnap === null, '换基线：版本号归零、导出记录清空')
  S2.getState().markExported({ rev: S2.getState().editRev, clearance: S2.getState().clearanceM })
  check(S2.getState().workflow.exported, 'markExported 置 workflow.exported')
  const rev0 = S2.getState().exportSnap!.rev
  S2.getState().setGapClass('V2', 'open_patch')
  const revA = S2.getState().editRev
  check(revA !== rev0, '★ 改判后版本号变了（→ 交付包过期）', `${rev0} → ${revA}`)
  S2.getState().undo()
  check(S2.getState().editRev === rev0, '★ 撤销回导出时的数据 → 版本号也回去（不误报过期）', `${S2.getState().editRev}`)
  S2.getState().deleteGap('V1')
  check(S2.getState().editRev !== rev0 && S2.getState().editRev !== revA, '★ 撤销后改别的：拿全新的号，不会撞回导出时的号')
  S2.getState().setGaps([], null)
}

// ---------- U4 简化复核动作与撤销测试（11.4 验收标准）----------
console.log('\nU4 简化复核 · 自动跳转与撤销恢复')
{
  const S = useAppStore
  const g1 = feat('GAP1', 'open_patch', 111.200, 1.180)
  const g2 = feat('GAP2', 'uncertain', 111.201, 1.180)
  S.getState().setGaps([g1, g2], null)

  // 1. 选中 GAP1，执行动作 2（不可种）
  S.getState().select('GAP1')
  check(S.getState().selectedId === 'GAP1', '当前选中 GAP1')

  S.getState().applySimplifiedReviewAction('GAP1', 2)
  const afterAction = S.getState().gaps.find((f) => f.properties.gap_id === 'GAP1')
  check(afterAction?.properties.class === 'manual_exclude', '★ GAP1 改判为 manual_exclude')
  check(afterAction?.properties.reviewed === true, '★ GAP1 标记 reviewed: true')
  check(afterAction?.properties.edited === true, '★ GAP1 标记 edited: true')

  // 模拟自动跳转选中 GAP2
  S.getState().select('GAP2')
  S.getState().focusGap('GAP2')
  check(S.getState().selectedId === 'GAP2', '模拟自动跳转后选中 GAP2')

  // 2. 执行 undo()
  S.getState().undo()

  // 11.4 验收：Ctrl+Z 后类别、reviewed、选中三者都回到判定前
  const afterUndo = S.getState().gaps.find((f) => f.properties.gap_id === 'GAP1')
  check(afterUndo?.properties.class === 'open_patch', '★ 撤销后 GAP1 类别回到 open_patch')
  check(afterUndo?.properties.reviewed !== true, '★ 撤销后 GAP1 reviewed 回到未复核')
  check(afterUndo?.properties.edited !== true, '★ 撤销后 GAP1 edited 回到未修改')
  check(S.getState().selectedId === 'GAP1', '★ 撤销后选中回到 GAP1')
  check(S.getState().focus?.id === 'GAP1', '★ 撤销后地图 focus 回到 GAP1')

  // 3. 测试规则 1：已有类别在组内，只记 reviewed，不记 edited
  S.getState().select('GAP1')
  S.getState().applySimplifiedReviewAction('GAP1', 1)
  const afterRule1 = S.getState().gaps.find((f) => f.properties.gap_id === 'GAP1')
  check(afterRule1?.properties.class === 'open_patch', '规则 1：类别保持 open_patch')
  check(afterRule1?.properties.reviewed === true, '规则 1：reviewed 为 true')
  check(afterRule1?.properties.edited !== true, '规则 1：edited 保持 false')

  S.getState().setGaps([], null)
}

// ---------- U5 最小起种门槛与密度联动测试 ----------
console.log('\nU5 最小起种门槛 · 株数/公顷联动与可见性过滤')
{
  const S = useAppStore
  S.getState().resetDetectParams()
  check(S.getState().minPlantTrees === 1 && S.getState().minPlantAreaSqm === 0, '默认不限（1 株 / 0 m²）')

  S.getState().setMinPlantTrees(5)
  check(
    S.getState().minPlantTrees === 5 && Math.abs(S.getState().minPlantAreaSqm - 333.33) < 0.05,
    '★ 设 ≥5 株 @ 150 株/ha → 门槛面积 333.33 m²',
    `${S.getState().minPlantTrees} 株 / ${S.getState().minPlantAreaSqm} m²`,
  )

  // 改密度为 100 株/ha → 株数锚定模式下自动重算面积为 500 m²
  S.getState().setDetectParam({ targetDensity: 100 })
  check(
    S.getState().detectParams.targetDensity === 100 && Math.abs(S.getState().minPlantAreaSqm - 500) < 0.05,
    '★ 改密度 150→100 株/ha 联动门槛面积 333.33→500 m²',
    `${S.getState().minPlantAreaSqm} m²`,
  )

  // 按公顷反设 0.03 ha → 面积 300 m²，按 100 株/ha 反算 3 株
  S.getState().setMinPlantAreaHa(0.03)
  check(
    Math.abs(S.getState().minPlantAreaSqm - 300) < 0.05 && S.getState().minPlantTrees === 3,
    '★ 按公顷设 0.03 ha @ 100 株/ha → 300 m² / 3 株',
    `${S.getState().minPlantTrees} 株 / ${S.getState().minPlantAreaSqm} m²`,
  )

  // 可见要素过滤：小块被过滤、大块保留、manual_add 豁免
  const fBig = { ...feat('B1', 'open_patch', 111.2, 1.18), properties: { ...feat('B1', 'open_patch', 111.2, 1.18).properties, area_sqm: 600 } }
  const fSmall = { ...feat('S1', 'vacant_slot', 111.21, 1.18), properties: { ...feat('S1', 'vacant_slot', 111.21, 1.18).properties, area_sqm: 50 } }
  const fManual = { ...feat('M1', 'manual_add', 111.22, 1.18), properties: { ...feat('M1', 'manual_add', 111.22, 1.18).properties, area_sqm: 50, source: 'manual' as const } }
  S.getState().setGaps([fBig, fSmall, fManual], null)
  const visHidden = selectVisibleGaps({
    gaps: S.getState().gaps,
    visibleClasses: S.getState().visibleClasses,
    minPlantAreaSqm: 300,
    showBelowThreshold: false,
  }).map((f) => f.properties.gap_id)
  check(
    visHidden.includes('B1') && !visHidden.includes('S1') && visHidden.includes('M1'),
    '★ 地图可见过滤：隐藏 <300 m² 零星块，保留大块与人工新增',
    visHidden.join(','),
  )

  const visShown = selectVisibleGaps({
    gaps: S.getState().gaps,
    visibleClasses: S.getState().visibleClasses,
    minPlantAreaSqm: 300,
    showBelowThreshold: true,
  }).map((f) => f.properties.gap_id)
  check(visShown.includes('S1'), '打开「显示小块」后可见 S1', visShown.join(','))

  // trees 模式下，面积 >= 300 m² 但实际放样 < 5 株的非人工块也按起种门槛隐藏
  const fBigLowPts = {
    ...feat('B2', 'open_patch', 111.23, 1.18),
    properties: { ...feat('B2', 'open_patch', 111.23, 1.18).properties, area_sqm: 500 },
  }
  const visTreeFiltered = selectVisibleGaps({
    gaps: [fBig, fBigLowPts, fManual],
    visibleClasses: S.getState().visibleClasses,
    minPlantAreaSqm: 300,
    minPlantTrees: 5,
    thresholdMode: 'trees',
    plantTreeCounts: { B1: 8, B2: 2, M1: 1 },
    showBelowThreshold: false,
  }).map((f) => f.properties.gap_id)
  check(
    visTreeFiltered.includes('B1') && !visTreeFiltered.includes('B2') && visTreeFiltered.includes('M1'),
    '★ trees 模式隐藏面积达标但实际放样 <5 株的 B2，保留 B1 与 M1',
    visTreeFiltered.join(','),
  )

  // 恢复默认，避免污染后续状态
  S.getState().resetDetectParams()
  S.getState().setGaps([], null)
}

// ---------- U6 空心描边模式与带撤销 Snackbar 状态测试 ----------
console.log('\nU6 空心描边模式与带撤销 Snackbar')
{
  const S = useAppStore
  check(S.getState().outlineOnly === false, 'outlineOnly 默认关闭')
  S.getState().toggleOutlineOnly()
  check(S.getState().outlineOnly === true, 'toggleOutlineOnly 切换为开启')
  S.getState().setOutlineOnly(false)
  check(S.getState().outlineOnly === false, 'setOutlineOnly(false) 恢复关闭')

  const g1 = feat('T1', 'open_patch', 111.2, 1.18)
  const g2 = feat('T2', 'open_patch', 111.21, 1.18)
  S.getState().setGaps([g1, g2], null)

  S.getState().deleteGap('T1')
  check(
    !!S.getState().toast && S.getState().toast?.canUndo === true && S.getState().toast!.text.includes('T1'),
    '★ 删除单块触发带撤销的 Snackbar toast',
    S.getState().toast?.text,
  )

  S.getState().undo()
  check(S.getState().toast === null && S.getState().gaps.length === 2, '★ 撤销后 toast 清空且要素恢复')

  S.getState().batchDeleteGaps(['T1', 'T2'])
  check(
    !!S.getState().toast && S.getState().toast?.canUndo === true && S.getState().toast!.text.includes('2 块'),
    '★ 批量删除触发带撤销的 Snackbar toast',
    S.getState().toast?.text,
  )
  S.getState().dismissToast()
  check(S.getState().toast === null, 'dismissToast 可手动关闭')
  S.getState().setGaps([], null)
}

// ---------- 验证集模式地图豁免 ----------
console.log('\n验证集模式地图可见性豁免')
{
  const S = useAppStore
  const smallOpen: GapFeature = {
    type: 'Feature',
    geometry: squareAt(111.2, 1.18, 8),
    properties: {
      gap_id: 'SMALL_1',
      class: 'open_patch',
      class_label: '连片空地',
      area_sqm: 64,
      centroid_utm: [111.2, 1.18],
    },
  }
  const hiddenRoad = feat('ROAD_1', 'road', 111.204, 1.182)
  S.getState().setGaps([smallOpen, hiddenRoad], null)
  S.getState().setGroupVisible('unplantable', false)
  S.getState().setMinPlantTrees(5)

  const normalVis = selectVisibleGaps(S.getState())
  check(normalVis.length === 0, '常规模式下低于门槛且未勾选的要素均被隐藏', `实际 ${normalVis.length}`)

  const valVis = selectVisibleGaps({ ...S.getState(), validationMode: true })
  check(valVis.length === 2, '验证集模式下豁免门槛与左栏类别过滤，全部可见', `实际 ${valVis.length}`)

  S.getState().setMinPlantTrees(1)
  S.getState().setGaps([], null)
}

console.log('\n专业模式：按与当前类别相同的数字 = 复核确认（2026-12-02 用户反馈 1.1）')
{
  const a = feat('PRO_A', 'open_patch', 111.2, 1.18)
  const b = feat('PRO_B', 'alley_gap', 111.21, 1.18)
  S.getState().setGaps([a, b], null)
  const reviewedOf = (id: string) => S.getState().gaps.find((f) => f.properties.gap_id === id)?.properties
  S.getState().confirmGapClass('PRO_A')
  check(reviewedOf('PRO_A')?.reviewed === true && reviewedOf('PRO_A')?.class === 'open_patch' && !reviewedOf('PRO_A')?.edited,
    '★ 同类别确认：记 reviewed，类别不变、不算改判')
  const pastLen = S.getState().past.length
  S.getState().confirmGapClass('PRO_A')
  check(S.getState().past.length === pastLen, '已复核过的再确认不重复进撤销栈')
  S.getState().undo()
  check(!reviewedOf('PRO_A')?.reviewed, '确认可以撤销（按错了能撤回）')
  S.getState().setGapClass('PRO_B', 'vacant_slot')
  check(reviewedOf('PRO_B')?.reviewed === true && reviewedOf('PRO_B')?.edited === true, '不同类别仍按改判处理（edited + reviewed）')
  S.getState().setGaps([], null)
}

console.log('\n起种门槛换算依据：默认按检测格网实测密度（2026-12-02）')
{
  S.getState().resetDetectParams()
  S.getState().setThresholdBasis('grid')
  S.getState().setGaps([], null)
  S.getState().setMinPlantTrees(5)
  const st = () => S.getState()
  check(
    Math.abs(st().minPlantAreaSqm - 333.33) < 0.05 && st().thresholdDensity === 150,
    '还没格网：按目标密度 150 换算，5 株 = 333.33 m²',
    `${st().minPlantAreaSqm} m² @ ${st().thresholdDensity}`,
  )
  const grid: PlantingGrid = {
    plant_pitch_m: 8.552,
    row_pitch_m: 7.406,
    row_azimuth_deg: 58.975,
    origin_x_m: 0,
    origin_y_m: 0,
    density_per_ha: 157.87865785,
  }
  S.getState().setGaps([feat('TB1', 'open_patch', 111.2, 1.18)], grid)
  check(
    st().thresholdDensity === 157.9 && st().minPlantTrees === 5 && Math.abs(st().minPlantAreaSqm - 316.66) < 0.05,
    '★ 载入带格网的结果 → 自动改按格网 157.9 换算：株数不动，5 株 = 316.66 m²',
    `${st().minPlantTrees} 株 / ${st().minPlantAreaSqm} m² @ ${st().thresholdDensity}`,
  )
  S.getState().setDetectParam({ targetDensity: 148 })
  check(
    Math.abs(st().minPlantAreaSqm - 316.66) < 0.05,
    '★ 按格网换算时改目标密度不动门槛（目标密度只管检测先验）',
    `${st().minPlantAreaSqm} m²`,
  )
  S.getState().setThresholdBasis('design')
  check(
    st().thresholdDensity === 148 && Math.abs(st().minPlantAreaSqm - 337.84) < 0.05,
    '★ 切回按目标密度 148：5 株 = 337.84 m²',
    `${st().minPlantAreaSqm} m² @ ${st().thresholdDensity}`,
  )
  S.getState().setThresholdBasis('grid')
  S.getState().setMinPlantAreaHa(0.03)
  check(st().minPlantTrees === 5 && st().minPlantAreaSqm === 300, '按公顷输入 0.03 ha @ 格网 157.9 → 300 m² ≈ 5 株')
  S.getState().setThresholdBasis('design')
  check(
    st().minPlantTrees === 4 && st().minPlantAreaSqm === 300,
    '★ 按公顷输入时切依据：面积不动，株数按 148 重算为 4',
    `${st().minPlantTrees} 株 / ${st().minPlantAreaSqm} m²`,
  )
  S.getState().setThresholdBasis('grid')
  S.getState().setGaps([feat('TB2', 'open_patch', 111.2, 1.18)], { ...grid, density_per_ha: 20 })
  check(st().thresholdDensity === 148, '格网密度不合理（20 株/ha）→ 退回目标密度换算', `${st().thresholdDensity}`)

  // 「撤回改动」：把检测参数改回结果文件里实际用的值
  S.getState().setResultParams({
    chmCore: 5.2,
    chmVeto: 1.2,
    minGapWidthM: 1.6,
    minAreaSqm: 30,
    targetDensity: 148,
    allowOffRow: false,
  })
  S.getState().setDetectParam({ chmCore: 4.0, chmVeto: 1.0, chmPreset: 'custom', minAreaSqm: 50 })
  const d1 = detectParamDrift(st().resultParams, st().detectParams)
  check(
    d1.length === 2 && d1[0].key === 'chm' && d1[1].key === 'minAreaSqm',
    '改 CHM 与最小面积 → 漂移 2 项',
    d1.map((d) => d.key).join(','),
  )
  S.getState().revertDetectParamsToResult()
  const d2 = detectParamDrift(st().resultParams, st().detectParams)
  check(
    d2.length === 0 && st().detectParams.chmPreset === 'mature',
    '★ 撤回改动后与结果一致，林龄档位重新匹配为「成熟林」',
    `${d2.length} / ${st().detectParams.chmPreset}`,
  )

  // 任务内锁定（2026-12-03）：载入结果时界面检测参数自动同步为结果用的值
  S.getState().setResultParams(null)
  S.getState().setDetectParam({ targetDensity: 150, allowOffRow: true, chmCore: 3.5, chmVeto: 0.8, chmPreset: 'mid' })
  S.getState().setResultParams({
    chmCore: 5.2,
    chmVeto: 1.2,
    minGapWidthM: 1.6,
    minAreaSqm: 30,
    targetDensity: 148,
    allowOffRow: false,
  })
  const dp = st().detectParams
  check(
    dp.targetDensity === 148 && dp.allowOffRow === false && dp.chmCore === 5.2 && dp.chmPreset === 'mature' &&
      detectParamDrift(st().resultParams, dp).length === 0,
    '★ 载入结果 → 检测参数锁定为结果用的值（150→148、离行→对行、中龄→成熟）',
    `${dp.targetDensity} / ${dp.allowOffRow} / ${dp.chmCore} / ${dp.chmPreset}`,
  )
  check(
    st().logs.some((l) => l.includes('检测参数已按当前结果锁定') && l.includes('目标密度 150 株/ha → 148 株/ha')),
    '锁定写日志，列出改回了哪几项',
  )
  // 旧结果没记 params → 不锁、不动界面参数
  S.getState().setResultParams(null)
  S.getState().setDetectParam({ targetDensity: 136 })
  S.getState().setResultParams(null)
  check(st().detectParams.targetDensity === 136, '没有结果参数时不改界面参数')

  console.log('\n参数弹窗草稿一次性原子提交（applySettingsDraft，2026-12-03 P1）')
  S.getState().setResultParams(null)
  S.getState().resetDetectParams()
  S.getState().setThresholdBasis('grid')
  S.getState().setClearance(0.5)
  S.getState().setGaps([feat('DRAFT_1', 'open_patch', 111.2, 1.18)], grid)
  const beforeNoopLogs = st().logs.length
  const noopChanges = S.getState().applySettingsDraft({
    detectParams: { ...st().detectParams },
    clearanceM: st().clearanceM,
    minPlantTrees: st().minPlantTrees,
    minPlantAreaSqm: st().minPlantAreaSqm,
    thresholdMode: st().thresholdMode,
    thresholdBasis: st().thresholdBasis,
  })
  check(
    noopChanges.length === 0 && st().logs.length === beforeNoopLogs,
    '★ 无改动时 applySettingsDraft 返回空数组且不写日志',
  )

  const beforeApplyLogs = st().logs.length
  const applied = S.getState().applySettingsDraft({
    detectParams: {
      ...st().detectParams,
      chmAuto: false,
      chmCore: 3.5,
      chmVeto: 0.8,
      chmPreset: 'mid',
      targetDensity: 148,
      allowOffRow: true,
    },
    clearanceM: 1.0,
    minPlantTrees: 5,
    minPlantAreaSqm: 316.66,
    thresholdMode: 'trees',
    thresholdBasis: 'design',
  })
  check(
    applied.length === 6 &&
      st().logs.length === beforeApplyLogs + 1 &&
      st().logs[st().logs.length - 1].includes('已确认参数修改（6 项）'),
    '★ 一次提交多项修改只写 1 条汇总日志且不触发二次订阅日志',
    `diff=${applied.length}, +logs=${st().logs.length - beforeApplyLogs}`,
  )
  check(
    st().detectParams.chmPreset === 'mid' &&
      st().detectParams.targetDensity === 148 &&
      st().detectParams.allowOffRow === true &&
      st().clearanceM === 1.0 &&
      st().thresholdBasis === 'design' &&
      st().thresholdDensity === 148 &&
      st().minPlantTrees === 5 &&
      Math.abs(st().minPlantAreaSqm - 337.84) < 0.05,
    '★ 原子提交同步重算 thresholdDensity=148 与 5 株=337.84 m²',
    `${st().minPlantAreaSqm} m² @ ${st().thresholdDensity}`,
  )

  S.getState().setResultParams(null)
  S.getState().resetDetectParams()
  S.getState().setThresholdBasis('grid')
  S.getState().setClearance(0.5)
  S.getState().setGaps([], null)

  console.log('\n跨重跑撤销 / 重做恢复 resultParams 与参数锁定（2026-12-03 P4 b）')
  {
    const rpA = {
      chmCore: 5.2,
      chmVeto: 1.2,
      minGapWidthM: 1.6,
      minAreaSqm: 30,
      targetDensity: 150,
      allowOffRow: false,
    }
    const rpB = {
      chmCore: 3.5,
      chmVeto: 0.8,
      minGapWidthM: 1.2,
      minAreaSqm: 20,
      targetDensity: 148,
      allowOffRow: true,
    }
    S.getState().setGaps([feat('RR_1', 'open_patch', 111.2, 1.18)], grid)
    S.getState().setResultParams(rpA)
    check(
      st().resultParams?.chmCore === 5.2 &&
        st().detectParams.chmPreset === 'mature' &&
        st().detectParams.minGapWidthM === 1.6,
      '重跑前 resultParams=A 且检测参数锁定为成熟林 / 1.6m / 30m²',
    )

    S.getState().applyRerun([feat('RR_2', 'open_patch', 111.2, 1.18)], 'keep_manual', grid, rpB)
    check(
      st().resultParams?.chmCore === 3.5 &&
        st().detectParams.chmPreset === 'mid' &&
        st().detectParams.minGapWidthM === 1.2 &&
        st().detectParams.minAreaSqm === 20 &&
        st().detectParams.targetDensity === 148 &&
        st().detectParams.allowOffRow === true &&
        detectParamDrift(st().resultParams, st().detectParams).length === 0,
      '★ applyRerun(..., rpB) 原子切换 resultParams=B 并重新锁定 detectParams',
      `${st().resultParams?.chmCore} / ${st().detectParams.chmPreset} / ${st().detectParams.minGapWidthM}`,
    )

    S.getState().undo()
    check(
      st().resultParams?.chmCore === 5.2 &&
        st().detectParams.chmPreset === 'mature' &&
        st().detectParams.minGapWidthM === 1.6 &&
        st().detectParams.minAreaSqm === 30 &&
        st().detectParams.targetDensity === 150 &&
        st().detectParams.allowOffRow === false &&
        detectParamDrift(st().resultParams, st().detectParams).length === 0,
      '★ undo() 跨过重跑边界 → resultParams 还原为 A 且无虚假漂移',
      `${st().resultParams?.chmCore} / ${st().detectParams.chmPreset} / drift=${detectParamDrift(st().resultParams, st().detectParams).length}`,
    )

    S.getState().redo()
    check(
      st().resultParams?.chmCore === 3.5 &&
        st().detectParams.chmPreset === 'mid' &&
        st().detectParams.minGapWidthM === 1.2 &&
        st().detectParams.minAreaSqm === 20 &&
        st().detectParams.targetDensity === 148 &&
        st().detectParams.allowOffRow === true &&
        detectParamDrift(st().resultParams, st().detectParams).length === 0,
      '★ redo() 回到新一轮重跑 → resultParams 还原为 B 且重新锁定无漂移',
      `${st().resultParams?.chmCore} / ${st().detectParams.chmPreset} / drift=${detectParamDrift(st().resultParams, st().detectParams).length}`,
    )

    S.getState().setResultParams(null)
    S.getState().resetDetectParams()
    S.getState().setGaps([], null)
  }
}

// ---------- 地图点选信号 selectionNonce 与画线切分 splitGap ----------
console.log('\n⑯ 地图点选信号 selectionNonce（#1）与多边形切分 splitGap（#3）')
{
  const S = useAppStore
  const g1 = feat('SP_1', 'open_patch', 111.20, 1.19) // ~85m × 85m: [111.20..111.20077, 1.19..1.19077]
  const g2 = feat('SP_2', 'open_patch', 111.21, 1.19)
  S.getState().setGaps([g1, g2], null)

  // #1：select / toggleSelect / selectMany 递增 selectionNonce；focusGap 不递增
  const n0 = S.getState().selectionNonce
  S.getState().select('SP_1')
  check(S.getState().selectionNonce === n0 + 1, 'select(id) 递增 selectionNonce')
  S.getState().select('SP_1')
  check(S.getState().selectionNonce === n0 + 2, '再次点选同一块仍递增 selectionNonce（支持切回属性页）')
  S.getState().focusGap('SP_2')
  check(
    S.getState().selectionNonce === n0 + 2 && S.getState().selectedId === 'SP_2',
    '★ focusGap（清单/键盘复核）不递增 selectionNonce',
  )
  S.getState().selectMany(['SP_1', 'SP_2'])
  check(S.getState().selectionNonce === n0 + 3, 'selectMany 框选递增 selectionNonce')

  // #3：splitGap 一分为二 + 实时同步估算 + undo() 完整恢复
  S.getState().runEstimate()
  const ptsBefore = S.getState().estimateResult?.by_grid ?? 0
  // 未穿透的短线 → 返回 null 且不改 gaps 与历史栈
  const pastBefore = S.getState().past.length
  const bad = S.getState().splitGap('SP_1', [
    [111.1995, 1.19038],
    [111.2003, 1.19038],
  ])
  check(
    bad === null && S.getState().gaps.length === 2 && S.getState().past.length === pastBefore,
    '未穿透边界的切线返回 null 且不污染历史栈',
  )

  // 水平横穿 SP_1（[111.20..111.20077, 1.19..1.19077]）
  const created = S.getState().splitGap('SP_1', [
    [111.199, 1.19038],
    [111.202, 1.19038],
  ])
  check(
    created !== null && created.length === 2 && S.getState().gaps.length === 3,
    '★ splitGap 成功将 SP_1 切为 2 块（总块数 2 → 3）',
    created?.join(', ') ?? 'null',
  )
  check(
    S.getState().gaps.filter((f) => created?.includes(f.properties.gap_id)).every((f) => f.properties.edited === true),
    '切分后的子块均标 edited=true 并保留原类别',
  )
  check(S.getState().past.length === pastBefore + 1, '切分只压入 1 步撤销历史')

  S.getState().undo()
  check(
    S.getState().gaps.length === 2 &&
      S.getState().gaps.some((f) => f.properties.gap_id === 'SP_1') &&
      (S.getState().estimateResult?.by_grid ?? 0) === ptsBefore,
    '★ Ctrl+Z 撤销后精确还原原始 SP_1 与放样点数',
    `pts=${S.getState().estimateResult?.by_grid} vs ${ptsBefore}`,
  )
  S.getState().setGaps([], null)
}

// ---------- 汇总 ----------
console.log(`\n${failures === 0 ? '✅ 全部通过' : `❌ ${failures} 项失败`}`)
process.exit(failures === 0 ? 0 : 1)
