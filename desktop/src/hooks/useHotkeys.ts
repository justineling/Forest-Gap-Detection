import { useEffect } from 'react'
import { isPeepKey, shouldIgnorePeepHotkey } from '../lib/hotkeys'
import { useAppStore } from '../store/useAppStore'

/**
 * 全局快捷键：Ctrl+Z 撤销 / Ctrl+Y(Ctrl+Shift+Z) 重做 / Delete 删除选中 / Esc 退出 / 按住 H 看底图。
 *
 * 焦点在输入控件内时自动让位给输入框，避免误删地块。
 */
export function useHotkeys(onEscapeDraw: () => void): void {
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isPeepKey(e.key)) {
        if (
          shouldIgnorePeepHotkey({
            target: e.target as HTMLElement | null,
            hasDialog: !!document.querySelector('[role="dialog"]'),
            hasModifier: e.ctrlKey || e.metaKey || e.altKey,
          })
        ) {
          return
        }
        e.preventDefault()
        useAppStore.getState().setPeepBase(true)
        return
      }

      const el = e.target as HTMLElement | null
      const typing =
        !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable)
      const mod = e.ctrlKey || e.metaKey
      const k = e.key.toLowerCase()
      const st = useAppStore.getState()

      if (mod && k === 'z' && !e.shiftKey) {
        if (typing) return
        e.preventDefault()
        st.undo()
        return
      }
      if (mod && (k === 'y' || (k === 'z' && e.shiftKey))) {
        if (typing) return
        e.preventDefault()
        st.redo()
        return
      }
      if (e.key === 'Delete' || e.key === 'Backspace') {
        if (typing) return
        if (st.selectedIds.length === 0) return
        e.preventDefault()
        st.batchDeleteGaps(st.selectedIds)
        return
      }
      if (e.key === 'Escape') {
        onEscapeDraw()
        st.clearSelection()
      }
    }

    const onKeyUp = (e: KeyboardEvent) => {
      if (isPeepKey(e.key)) {
        useAppStore.getState().setPeepBase(false)
      }
    }

    const onBlur = () => {
      useAppStore.getState().setPeepBase(false)
    }

    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keyup', onKeyUp)
    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('keyup', onKeyUp)
      window.removeEventListener('blur', onBlur)
    }
  }, [onEscapeDraw])
}
