import { useEffect } from 'react'
import { baselineSwitchAction, persistDraft, removeDraft } from '../lib/reviewDraft'
import { useAppStore } from '../store/useAppStore'

/**
 * 复核草稿自动保存（800 ms 防抖 + pagehide/beforeunload 立刻落盘）。
 */
export function useDraftAutosave(): void {
  useEffect(() => {
    let timer: number | null = null
    let warned = false
    const flush = (src = useAppStore.getState()): void => {
      timer = null
      if (persistDraft(src) === 'failed' && !warned) {
        warned = true
        useAppStore
          .getState()
          .pushLog('⚠️ 复核修改没能自动保存（本地存储已满或不可用）—— 关掉软件前请先导出一次')
      }
    }
    const unsub = useAppStore.subscribe((s, prev) => {
      if (s.gaps === prev.gaps && s.baseSig === prev.baseSig) return
      if (timer !== null) window.clearTimeout(timer)
      timer = null
      const act = baselineSwitchAction(s, prev)
      if (act === 'remove-prev') removeDraft(prev.baseSig)
      else if (act === 'flush-prev') flush(prev)
      timer = window.setTimeout(() => flush(), 800)
    })
    const onHide = (): void => {
      if (timer === null) return
      window.clearTimeout(timer)
      flush()
    }
    window.addEventListener('pagehide', onHide)
    window.addEventListener('beforeunload', onHide)
    return () => {
      unsub()
      onHide()
      window.removeEventListener('pagehide', onHide)
      window.removeEventListener('beforeunload', onHide)
    }
  }, [])
}
