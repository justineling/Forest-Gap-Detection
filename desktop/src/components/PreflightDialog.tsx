import { useEscapeClose } from '../lib/dialogKeys'
import { useI18n } from '../lib/useI18n'
import type { PreflightResult } from '../types'

interface Props {
  result: PreflightResult
  busy: boolean
  onCancel: () => void
  onProceed: () => void
  onOpenData: () => void
  /**
   * 缺 CHM / 掩膜时引导去「生成」。
   *
   * 为什么要有这个按钮：以前缺 CHM 只能提示"结果会退化"，
   * 用户没有下一步动作 —— 知道会算偏，却不知道怎么办。
   * 这两个文件界面现在能生成了，所以这里应该直接给出口。
   */
  onBuildDerived?: () => void
}

const ICON: Record<string, string> = { ok: '✓', warn: '!', error: '✕', info: 'i' }

/**
 * 检测前预检结果。
 *
 * 设计取向：**不用术语**。每一项说清"是什么 / 在哪 / 有什么后果"，
 * 并且把"能不能开始"直接写进标题 —— 用户不需要判断 severity。
 *
 * error  → 阻塞，只能去改数据
 * warn   → 不阻塞，但必须让用户确认（这些项会让结果"看起来正常但算错"）
 */
export default function PreflightDialog({
  result,
  busy,
  onCancel,
  onProceed,
  onOpenData,
  onBuildDerived,
}: Props) {
  const { locale } = useI18n()
  const isEn = locale === 'en'
  // Esc = 取消（不开始检测）。检查中（busy）不响应，避免在启动瞬间关窗留下半启动状态。
  useEscapeClose(onCancel, !busy)

  const errors = result.items.filter((i) => i.status === 'error')
  const warns = result.items.filter((i) => i.status === 'warn')
  const blocked = errors.length > 0
  /** 缺的是"可以生成"的那两类文件（而不是影像本身） */
  const canDerive =
    !!onBuildDerived &&
    result.items.some(
      (i) =>
        (i.key === 'chm_path' || i.key === 'forest_mask') && i.status !== 'ok',
    )

  return (
    <div className="wizard-mask">
      <div className="wizard preflight" role="dialog" aria-modal="true">
        <div className="wizard-head">
          <h1>
            {blocked
              ? isEn
                ? 'Cannot start detection yet'
                : '还差一点，检测没法开始'
              : isEn
                ? 'Review these items before starting'
                : '这几项会让结果不准，确认一下'}
          </h1>
          <p className="dim">
            {blocked
              ? isEn
                ? 'Resolve the red items below first. Other items are auxiliary inputs.'
                : '下面标红的必须先解决。其余项目是检测要用的辅助文件。'
              : isEn
                ? 'Detection can still run, but accuracy may degrade — review before continuing.'
                : '不解决也能跑，但结果会偏 —— 建议先看一眼。'}
          </p>
        </div>

        <ul className="pf-list">
          {result.items.map((it) => (
            <li key={it.key} className={`pf-item ${it.status}`}>
              <span className="pf-icon">{ICON[it.status] ?? '·'}</span>
              <div className="pf-body">
                <div className="pf-line">
                  <b>{it.label}</b>
                  <span className="pf-detail">{it.detail}</span>
                </div>
                {it.path && <div className="pf-path mono">{it.path}</div>}
              </div>
            </li>
          ))}
        </ul>

        <div className="wizard-foot">
          <div className="wizard-hint dim">
            {blocked
              ? isEn
                ? `${errors.length} blocking issue(s)`
                : `${errors.length} 项必须解决`
              : warns.length > 0
                ? isEn
                  ? `${warns.length} warning(s) may affect accuracy`
                  : `${warns.length} 项会影响结果（不会报错，只会算偏）`
                : isEn
                  ? 'All ready'
                  : '全部就绪'}
          </div>
          <div className="wizard-actions">
            <button className="btn" onClick={onCancel} disabled={busy}>
              {isEn ? 'Cancel' : '取消'}
            </button>
            {canDerive && (
              <button
                className={blocked ? 'btn cta-highlight' : 'btn primary cta-highlight'}
                onClick={onBuildDerived}
                disabled={busy}
              >
                {isEn ? 'Build CHM / Forest Mask' : '去生成高度图 / 林地边界'}
              </button>
            )}
            {blocked ? (
              <button className="btn primary big" onClick={onOpenData} disabled={busy}>
                {isEn ? 'Select Data' : '去选择数据'}
              </button>
            ) : (
              <button className="btn primary big" onClick={onProceed} disabled={busy}>
                {busy ? (isEn ? 'Starting…' : '启动中…') : isEn ? 'Start Anyway' : '仍然开始'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
