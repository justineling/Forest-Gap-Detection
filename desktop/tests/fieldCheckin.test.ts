import { matchTaskIdByBlock, parseFieldCheckin } from '../src/lib/fieldCheckin'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

console.log('\nA. 正常解析外业回传包并重算统计')
{
  const raw = JSON.stringify({
    schema: 'fgd_field_checkin_v1',
    block: 'WGR17-002',
    exported_at: '2026-11-28T07:00:00Z',
    worker: '张工',
    summary: { total_points: 5 },
    records: [
      {
        point_id: 'P0001',
        gap_id: 'G001',
        planned_lon: 111.2,
        planned_lat: 1.18,
        status: 'planted',
        worker: '张工',
        note: '树苗已栽稳',
        checked_at: '2026-11-28T06:50:00Z',
        gps_lon: 111.20001,
        gps_lat: 1.18001,
        gps_accuracy_m: 2.1,
        offset_m: 1.5,
        photo: 'data:image/jpeg;base64,/9j/4AAQ',
      },
      {
        point_id: 'P0002',
        gap_id: 'G001',
        planned_lon: 111.201,
        planned_lat: 1.181,
        status: 'planted',
        worker: '李工',
        note: '',
        checked_at: '2026-11-28T06:55:00Z',
        gps_lon: 111.20102,
        gps_lat: 1.18102,
        gps_accuracy_m: 3.0,
        offset_m: 2.5,
        photo: null,
      },
      {
        point_id: 'P0003',
        gap_id: 'G002',
        planned_lon: 111.202,
        planned_lat: 1.182,
        status: 'blocked',
        worker: '张工',
        note: '低洼积水',
        checked_at: '2026-11-28T06:58:00Z',
        gps_lon: null,
        gps_lat: null,
        gps_accuracy_m: null,
        offset_m: null,
        photo: 'http://evil.example/x.jpg', // 非 data:image 必须被过滤
      },
    ],
  })
  const pkg = parseFieldCheckin(raw)
  check(pkg.block === 'WGR17-002', 'block 正确读取')
  check(pkg.summary.total_points === 5, 'total_points = 5')
  check(pkg.summary.planted_count === 2, 'planted_count = 2')
  check(pkg.summary.blocked_count === 1, 'blocked_count = 1')
  check(pkg.summary.pending_count === 2, 'pending_count = 2')
  check(pkg.summary.completion_pct === 40, 'completion_pct = 40%', String(pkg.summary.completion_pct))
  check(pkg.summary.avg_offset_m === 2, 'avg_offset_m = 2.0 m', String(pkg.summary.avg_offset_m))
  check(pkg.summary.photo_count === 1, '仅接受 data:image/ 离线照片，过滤外链 URL')
  check(pkg.summary.workers.length === 2, '汇总去重作业人员列表', pkg.summary.workers.join(','))
}

console.log('\nB. 非法 schema 明确拒绝')
{
  let threw = false
  try {
    parseFieldCheckin(JSON.stringify({ schema: 'other_v0', records: [] }))
  } catch {
    threw = true
  }
  check(threw, '不匹配的 schema 抛错拒绝')
}

console.log('\nC. 按区块名自动匹配任务')
{
  const tasks = [
    { id: 'wgr17-002', job: 'wgr17-002', name: 'WGR17-002（主园东区）' },
    { id: 'wgr17-003', job: 'wgr17-003', name: 'WGR17-003（北坡）' },
  ]
  check(matchTaskIdByBlock(tasks, 'WGR17_002') === 'wgr17-002', '忽略大小写与符号精确匹配')
  check(matchTaskIdByBlock(tasks, 'WGR17-003') === 'wgr17-003', '匹配第二个任务')
  check(matchTaskIdByBlock(tasks, 'NO-SUCH-BLOCK') === null, '不匹配时返回 null')
}

if (failures > 0) {
  console.error(`\n❌ ${failures} 项失败`)
  process.exit(1)
}
console.log('\n✅ fieldCheckin 单元测试全部通过')
