import { useEffect, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { useI18n } from '../lib/useI18n'

const AUTO_DISMISS_MS = 5000

/**
 * U6：带撤销动作的轻提示条（参考 Material Design 3 Snackbar with Action）。
 *
 * 承接删除、批量删除、批量改判等破坏性但可逆操作：立即执行不弹确认框，
 * 同时提供 5 秒可点击的「撤销」入口（鼠标悬停暂停倒计时）。
 */
export default function ToastBar() {
  const toast = useAppStore((s) => s.toast)
  const dismissToast = useAppStore((s) => s.dismissToast)
  const undo = useAppStore((s) => s.undo)
  const pastLen = useAppStore((s) => s.past.length)
  const { t } = useI18n()
  const [hovered, setHovered] = useState(false)

  useEffect(() => {
    if (!toast || hovered) return
    const timer = window.setTimeout(() => {
      dismissToast()
    }, AUTO_DISMISS_MS)
    return () => window.clearTimeout(timer)
  }, [toast, hovered, dismissToast])

  if (!toast) return null

  return (
    <div
      className="toast-bar"
      role="status"
      aria-live="polite"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <span className="toast-text">{toast.text}</span>
      <div className="toast-actions">
        {toast.canUndo && pastLen > 0 && (
          <button
            type="button"
            className="btn tiny toast-undo"
            onClick={() => {
              undo()
              dismissToast()
            }}
          >
            {t('toast.undo')}
          </button>
        )}
        <button
          type="button"
          className="btn tiny toast-close"
          onClick={dismissToast}
          aria-label="关闭提示"
        >
          ✕
        </button>
      </div>
    </div>
  )
}
