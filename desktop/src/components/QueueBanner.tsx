import { cancelQueueTask, type QueueStatus } from '../api/backend'
import { useI18n } from '../lib/useI18n'

interface Props {
  queue: QueueStatus
  /** 当前工作区正在查看的区块名；若后台跑的就是当前块则不重复显示横幅 */
  currentJob: string | null
  onGoHome: () => void
}

/**
 * 工作区顶部的极简后台队列提示条（仅在“后台跑其它任务、前台复核当前任务”时出现）。
 * 高度 28px，不抢占地图空间，随时可点回任务中心看完整队列或一键中止。
 */
export default function QueueBanner({ queue, currentJob, onGoHome }: Props) {
  const { locale } = useI18n()
  const isEn = locale === 'en'

  if (!queue.running && queue.pending.length === 0) return null
  // 如果当前工作区打开的正是正在运行的任务且没有其它排队项，交给底部 DetectBar 展示即可
  if (queue.active && queue.active.job === currentJob && queue.pending.length === 0) {
    return null
  }

  return (
    <div className="bg-queue-bar" role="status" aria-live="polite">
      <span className="dot ok" aria-hidden />
      <span className="bqb-text">
        {queue.active ? (
          <>
            <b>{isEn ? 'Background Queue' : '后台检测中'}</b>：{queue.active.name}{' '}
            <span className="mono accent">{Math.round(queue.active.pct)}%</span>
            {queue.active.stage ? <span className="dim"> · {queue.active.stage}</span> : null}
          </>
        ) : (
          <b>{isEn ? 'Background Queue' : '后台队列'}</b>
        )}
        {queue.pending.length > 0 && (
          <span className="dim">
            {' '}
            · {isEn ? `${queue.pending.length} queued` : `另有 ${queue.pending.length} 个任务排队`}
          </span>
        )}
      </span>
      <div className="bqb-actions">
        <button type="button" className="btn tiny" onClick={onGoHome}>
          {isEn ? 'View Queue' : '查看队列'}
        </button>
        <button
          type="button"
          className="btn tiny"
          onClick={() => void cancelQueueTask(null)}
        >
          {isEn ? 'Stop' : '中止队列'}
        </button>
      </div>
    </div>
  )
}
