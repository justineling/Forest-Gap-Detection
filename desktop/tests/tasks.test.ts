/**
 * 任务中心（Home Page）纯函数单元测试（Node 直跑，与 blocks.test.ts 同风格）。
 */
import type { TaskView } from '../src/api/backend'
import {
  basenameOf,
  canBatchDetect,
  filterTasks,
  formatRelativeTime,
  jobDiffersFromName,
  sanitizeTaskJobName,
  summarizeTaskStats,
  taskPhase,
  taskPhaseMeta,
} from '../src/lib/tasks'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

function makeTask(overrides: Partial<TaskView> = {}): TaskView {
  return {
    id: 'wgr17-002',
    name: 'WGR17-002',
    job: 'wgr17-002',
    image: 'D:/data/WGR17-002.tif',
    gaps: null,
    chm: null,
    notes: null,
    status: 'idle',
    last_error: null,
    gap_count: null,
    total_area_sqm: null,
    reviewed_count: 0,
    review_total: 0,
    exported_at: 0,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    image_exists: true,
    gaps_exists: false,
    chm_exists: false,
    has_dsm: false,
    current: false,
    queue_position: null,
    progress_pct: null,
    progress_stage: null,
    detect_params: null,
    roi_geojson: null,
    ...overrides,
  }
}

console.log('\nA. taskPhase（生命周期阶段判定）')
{
  check(taskPhase(makeTask()) === 'idle', '初始态 → idle')
  check(taskPhase(makeTask({ status: 'running', queue_position: 0 })) === 'running', '运行中 → running')
  check(taskPhase(makeTask({ status: 'queued', queue_position: 2 })) === 'queued', '排队中 → queued')
  check(taskPhase(makeTask({ status: 'error' })) === 'error', '失败 → error')
  check(taskPhase(makeTask({ gaps_exists: true, status: 'done' })) === 'ready_review', '有结果未审 → ready_review')
  check(
    taskPhase(makeTask({ gaps_exists: true, reviewed_count: 10, review_total: 100 })) === 'reviewing',
    '部分已审 → reviewing',
  )
  check(
    taskPhase(makeTask({ gaps_exists: true, reviewed_count: 100, review_total: 100 })) === 'reviewed',
    '全部已审 → reviewed',
  )
  check(
    taskPhase(makeTask({ gaps_exists: true, exported_at: 1_700_001_000 })) === 'exported',
    '已导出 → exported',
  )
}

console.log('\nB. canBatchDetect（批量检测准入判定）')
{
  check(canBatchDetect(makeTask()) === true, '影像存在且空闲 → 可勾选')
  check(canBatchDetect(makeTask({ image_exists: false })) === false, '影像缺失 → 不可勾选')
  check(canBatchDetect(makeTask({ status: 'running', queue_position: 0 })) === false, '运行中 → 不可重复勾选')
  check(canBatchDetect(makeTask({ status: 'queued', queue_position: 1 })) === false, '排队中 → 不可重复勾选')
}

console.log('\nC. summarizeTaskStats & filterTasks（汇总与筛选）')
{
  const list = [
    makeTask({ id: 'a', name: 'Block A', status: 'idle' }),
    makeTask({ id: 'b', name: 'Block B', status: 'running', queue_position: 0 }),
    makeTask({ id: 'c', name: 'Block C', gaps_exists: true, status: 'done' }),
    makeTask({ id: 'd', name: 'Block D', gaps_exists: true, exported_at: 12345 }),
  ]
  const s = summarizeTaskStats(list)
  check(s.total === 4 && s.running === 1 && s.readyReview === 1 && s.exported === 1 && s.idle === 1, '统计计数准确')
  check(filterTasks(list, 'review', '').length === 1, '筛选待复核命中 1 项')
  check(filterTasks(list, 'exported', '').length === 1, '筛选已导出命中 1 项')
  check(filterTasks(list, 'all', 'block c').length === 1, '关键词搜索不区分大小写')
}

console.log('\nD. 双语标签与相对时间')
{
  const queued = makeTask({ status: 'queued', queue_position: 3 })
  check(taskPhaseMeta(queued, 'zh').label === '排队 #3', '中文排队位次正确')
  check(taskPhaseMeta(queued, 'en').label === 'Queued #3', '英文排队位次正确')
  check(formatRelativeTime(1000, 1020, 'zh') === '刚刚', '20 秒内 → 刚刚')
  check(formatRelativeTime(1000, 1300, 'en') === '5m ago', '英文相对分钟')
  check(basenameOf('D:\\data\\WGR17-002.tif') === 'WGR17-002.tif', 'Windows 路径取文件名')
}

console.log('\nF. jobDiffersFromName（输出目录与任务名差异标记）')
{
  check(sanitizeTaskJobName('WGR17-002') === 'wgr17-002', '规范化区块名正确')
  check(!jobDiffersFromName({ name: 'WGR17', job: 'wgr17' }), '同名不标黄')
  check(jobDiffersFromName({ name: 'WGR17', job: 'wgr17-2' }), '重名避让加 -2 时标记差异')
  check(!jobDiffersFromName({ name: 'WGR17', job: '' }), '空 job 不误标')
}

if (failures > 0) {
  console.error(`\ntasks.test.ts: ${failures} 项失败`)
  process.exit(1)
}
console.log('\ntasks.test.ts: 全部通过')
