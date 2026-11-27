import { useCallback } from 'react'
import { useAppStore } from '../store/useAppStore'
import { classLabel, groupHint, groupLabel, stepLabel, t, type Locale, type MsgKey } from './i18n'
import type { GapClass, PriorityGroup } from '../types'
import type { StepKey } from './workflow'

/** 便捷双语 Hook：自动订阅 store 中的 locale 偏好 */
export function useI18n() {
  const locale = useAppStore((s) => s.locale)
  const setLocale = useAppStore((s) => s.setLocale)

  const tr = useCallback(
    (key: MsgKey, vars?: Record<string, string | number>) => t(locale, key, vars),
    [locale],
  )
  const clsLabel = useCallback((cls: GapClass) => classLabel(cls, locale), [locale])
  const grpLabel = useCallback((g: PriorityGroup) => groupLabel(g, locale), [locale])
  const grpHint = useCallback((g: PriorityGroup) => groupHint(g, locale), [locale])
  const stpLabel = useCallback((k: StepKey) => stepLabel(k, locale), [locale])

  const toggleLocale = useCallback(() => {
    const next: Locale = locale === 'zh' ? 'en' : 'zh'
    setLocale(next)
  }, [locale, setLocale])

  return { locale, setLocale, toggleLocale, t: tr, clsLabel, grpLabel, grpHint, stpLabel }
}
