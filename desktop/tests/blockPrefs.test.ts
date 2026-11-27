/**
 * 按区块（job）隔离业务参数的单元测试（密度、最小起种门槛、排坑退让）。
 */
import {
  BLOCK_PREFS_KEY,
  clearBlockPrefs,
  loadBlockPrefs,
  saveBlockPrefs,
} from '../src/lib/blockPrefs'
import { useAppStore } from '../src/store/useAppStore'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

const mem = new Map<string, string>()
const fakeStorage = {
  getItem: (k: string) => mem.get(k) ?? null,
  setItem: (k: string, v: string) => {
    mem.set(k, v)
  },
  removeItem: (k: string) => {
    mem.delete(k)
  },
}
;(globalThis as unknown as { localStorage?: typeof fakeStorage }).localStorage = fakeStorage

try {
  console.log('\nA. blockPrefs 存取与隔离')
  clearBlockPrefs()
  check(loadBlockPrefs('block-a') === null, '未保存过的区块返回 null')

  saveBlockPrefs('block-a', {
    clearanceM: 1.0,
    minPlantTrees: 5,
    minPlantAreaSqm: 367.65,
    thresholdMode: 'trees',
    targetDensity: 136,
  })
  saveBlockPrefs('block-b', {
    clearanceM: 0.5,
    minPlantTrees: 1,
    minPlantAreaSqm: 0,
    thresholdMode: 'trees',
    targetDensity: 160,
  })

  const a = loadBlockPrefs('block-a')
  const b = loadBlockPrefs('block-b')
  check(
    a?.targetDensity === 136 && a?.clearanceM === 1.0 && a?.minPlantTrees === 5,
    '★ block-a 独立读取自身参数',
  )
  check(
    b?.targetDensity === 160 && b?.clearanceM === 0.5 && b?.minPlantTrees === 1,
    '★ block-b 独立读取自身参数，互不覆盖',
  )
  check(mem.has(BLOCK_PREFS_KEY), '已写入独立 localStorage 键')

  console.log('\nB. store.syncBlockPrefs 切换区块自动恢复独立参数')
  const st = useAppStore.getState()
  st.syncBlockPrefs('block-a')
  check(
    useAppStore.getState().detectParams.targetDensity === 136 &&
      useAppStore.getState().clearanceM === 1.0 &&
      useAppStore.getState().minPlantTrees === 5,
    '★ 切到 block-a 自动恢复密度 136 / 退让 1.0 / 门槛 5 株',
  )

  // 在 block-a 修改退让，切到 block-b，再切回 block-a
  useAppStore.getState().setClearance(2.0)
  useAppStore.getState().syncBlockPrefs('block-b')
  check(
    useAppStore.getState().detectParams.targetDensity === 160 &&
      useAppStore.getState().clearanceM === 0.5,
    '★ 切到 block-b 自动切回 160 株/ha 与 0.5 m 退让',
  )

  useAppStore.getState().syncBlockPrefs('block-a')
  check(
    useAppStore.getState().clearanceM === 2.0 &&
      useAppStore.getState().detectParams.targetDensity === 136,
    '★ 切回 block-a 保留刚才改过的 2.0 m 退让与 136 密度',
  )

  // 坏 JSON 容错
  mem.set(BLOCK_PREFS_KEY, '{bad-json')
  check(loadBlockPrefs('block-a') === null, '损坏 JSON 静默降级为 null 不抛错')
} finally {
  delete (globalThis as unknown as { localStorage?: unknown }).localStorage
}

console.log(`\n${failures === 0 ? '✅ 全部通过' : `❌ ${failures} 项失败`}`)
process.exit(failures === 0 ? 0 : 1)
