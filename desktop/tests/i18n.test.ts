/**
 * 中英双语（i18n）与用户语言偏好持久化测试。
 */
import { ALL_CLASSES } from '../src/lib/classes'
import { describeExportPlan } from '../src/lib/exportPreview'
import { getHelpDoc } from '../src/lib/helpContent'
import {
  DEFAULT_LOCALE,
  LOCALE_KEY,
  MESSAGES,
  classLabel,
  groupHint,
  groupLabel,
  loadLocale,
  saveLocale,
  stepLabel,
  t,
} from '../src/lib/i18n'
import { exportStaleReason, nextAction, toInput } from '../src/lib/workflow'
import { useAppStore } from '../src/store/useAppStore'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

console.log('\nA. 词典完整性与插值')
{
  const zhKeys = Object.keys(MESSAGES.zh).sort()
  const enKeys = Object.keys(MESSAGES.en).sort()
  check(
    zhKeys.length === enKeys.length && zhKeys.every((k, i) => k === enKeys[i]),
    '★ zh 与 en 词典键 100% 对称（无漏翻键）',
    `${zhKeys.length} keys`,
  )
  check(
    zhKeys.every((k) => MESSAGES.zh[k as keyof typeof MESSAGES.zh].trim().length > 0) &&
      enKeys.every((k) => MESSAGES.en[k as keyof typeof MESSAGES.en].trim().length > 0),
    '所有中英文翻译均非空',
  )
  check(
    t('zh', 'bb.selected', { n: 5 }) === '已选 5 块' &&
      t('en', 'bb.selected', { n: 5 }) === '5 selected',
    '★ 变量插值在中英双语下均准确替换',
    `${t('zh', 'bb.selected', { n: 5 })} / ${t('en', 'bb.selected', { n: 5 })}`,
  )
  check(
    ALL_CLASSES.every((c) => classLabel(c, 'zh').length > 0 && classLabel(c, 'en').length > 0),
    '10 个地物类别均具备完整中英标签',
    `${classLabel('open_patch', 'zh')} / ${classLabel('open_patch', 'en')}`,
  )
  check(
    groupLabel('definite_plant', 'en') === 'Plantable' &&
      groupHint('definite_plant', 'en').length > 0 &&
      stepLabel('export', 'en') === 'Export',
    '分组标签、分组说明与步骤标签支持英文',
  )
}

console.log('\nB. 用户语言偏好持久化（localStorage + store）')
{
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

  check(loadLocale() === DEFAULT_LOCALE, '未设置偏好时默认回到 zh')
  saveLocale('en')
  check(mem.get(LOCALE_KEY) === 'en' && loadLocale() === 'en', '★ saveLocale("en") 写入并可重新读出')

  useAppStore.getState().setLocale('en')
  check(useAppStore.getState().locale === 'en', 'store.setLocale("en") 切换生效')
  useAppStore.getState().setLocale('zh')
  check(
    useAppStore.getState().locale === 'zh' && mem.get(LOCALE_KEY) === 'zh',
    'store.setLocale("zh") 切回中文并同步持久化',
  )

  delete (globalThis as unknown as { localStorage?: unknown }).localStorage
}

console.log('\nC. 帮助正文、工作流引导与导出预览双语支持')
{
  check(
    getHelpDoc('left', 'en').title.includes('Layers') &&
      getHelpDoc('right', 'en').title.includes('Review') &&
      getHelpDoc('header', 'en').title.includes('How to Use'),
    'helpContent 三份帮助文档支持英文',
  )
  const actEn = nextAction(
    toInput({
      backendOnline: true,
      gaps: [{}, {}],
      roi: null,
      detectRunning: false,
      detected: true,
      reviewed: false,
      exported: false,
      manualAdded: 0,
      manualDeleted: 0,
      manualEdited: 0,
    }),
    null,
    'en',
  )
  check(
    actEn.label.includes('Export') && actEn.body.includes('gaps detected'),
    'workflow.nextAction 支持英文引导文案',
  )
  const staleEn = exportStaleReason(
    { exportSnap: { rev: 1, clearance: 0.5 }, editRev: 2, clearanceM: 0.5 },
    'en',
  )
  check(!!staleEn && staleEn.includes('modified'), 'workflow.exportStaleReason 支持英文过期说明')
  const planEn = describeExportPlan({ gapCount: 10, classCount: 4, hasGrid: true }, 'en')
  check(
    planEn.totalFiles === 22 && planEn.groups[0].detail.includes('00-README.md'),
    'exportPreview.describeExportPlan 支持英文文件说明',
  )
}

console.log(`\n${failures === 0 ? '✅ 全部通过' : `❌ ${failures} 项失败`}`)
process.exit(failures === 0 ? 0 : 1)
