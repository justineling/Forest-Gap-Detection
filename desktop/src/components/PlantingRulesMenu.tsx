import { useEffect, useRef } from 'react'
import { useAppStore } from '../store/useAppStore'
import { useI18n } from '../lib/useI18n'
import {
  CLEARANCE_PRESETS,
  MIN_TREES_PRESETS,
  formatArea,
  sqmToHa,
  thresholdDensityOf,
} from '../lib/estimate'

interface Props {
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * 顶部工具栏「补种口径」全局弹出面板（排坑退让距离 + 最小起种门槛）。
 *
 * 为什么放在顶部工具栏，而不是左侧「图层与类别」或右侧「复核清单」：
 *   - 左侧职责是「100% 纯视野与汇总看板」（A/B/C/D 勾选绝不影响导出交付包）
 *   - 右侧职责是「100% 逐块复核与属性编辑」（改哪块就影响哪块）
 *   - 顶部工具栏承载「全局流程与全局规则」：退让距离与起种门槛虽然不删除底层检测多边形，
 *     但会直接影响全园统计、复核池、排坑放样点位与最终导出交付包，因此放在顶栏
 *     紧挨 `ha / m²` 全局单位切换，三区心智边界清晰、零歧义。
 */
export default function PlantingRulesMenu({ open, onOpenChange }: Props) {
  const boxRef = useRef<HTMLDivElement>(null)
  const clearanceM = useAppStore((s) => s.clearanceM)
  const setClearance = useAppStore((s) => s.setClearance)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const setMinPlantTrees = useAppStore((s) => s.setMinPlantTrees)
  const setMinPlantAreaHa = useAppStore((s) => s.setMinPlantAreaHa)
  const targetDensity = useAppStore((s) => s.detectParams.targetDensity)
  const allowOffRow = useAppStore((s) => s.detectParams.allowOffRow)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const thresholdBasis = useAppStore((s) => s.thresholdBasis)
  // 放样策略也是检测参数（检测时决定零点连片降为林间空隙）：任务有结果时按结果锁定，
  // 在这里改会让放样点和检测分类对不上（2026-12-03 用户决定）。要改去「检测参数」重新检测。
  const offRowLocked = useAppStore(
    (s) => s.gaps.length > 0 && typeof s.resultParams?.allowOffRow === 'boolean',
  )
  const setDetectParam = useAppStore((s) => s.setDetectParam)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const { locale, t } = useI18n()

  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) onOpenChange(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onOpenChange(false)
      }
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [open, onOpenChange])

  // 起种门槛「株 ↔ 面积」实际换算依据：有检测格网默认按格网，否则按目标密度
  const thr = thresholdDensityOf(thresholdBasis, plantingGrid, targetDensity)

  const summary =
    minPlantAreaSqm > 0
      ? `${clearanceM.toFixed(1)}m · ≥${minPlantTrees}${t('rp.treesUnit')}`
      : `${clearanceM.toFixed(1)}m · ${t('lp.unlimited')}`

  return (
    <div className="rules-wrap" ref={boxRef}>
      <button
        type="button"
        className={open ? 'btn tiny tb-rules-btn active' : 'btn tiny tb-rules-btn'}
        onClick={() => onOpenChange(!open)}
        title={t('tb.rulesTitle')}
        aria-haspopup="dialog"
        aria-expanded={open}
      >
        <span>{t('tb.rulesLabel')}</span>
        <span className="mono tb-rules-val">{summary}</span>
        <span className="tb-rules-caret" aria-hidden>
          {open ? '▴' : '▾'}
        </span>
      </button>

      {open && (
        <div className="rules-popover" role="dialog" aria-label={t('tb.rulesDialogTitle')}>
          <div className="rules-head">
            <div>
              <b>{t('tb.rulesDialogTitle')}</b>
              <div className="rules-sub">{t('tb.rulesSub')}</div>
            </div>
            <button
              type="button"
              className="btn tiny"
              onClick={() => onOpenChange(false)}
              aria-label={t('ds.close')}
            >
              ✕
            </button>
          </div>

          <div className="rules-body">
            <div className="est-params-head">
              <b>{t('lp.clearance')}</b>
              <span className="mono accent">{clearanceM.toFixed(1)} m</span>
            </div>
            <div className="seg">
              {CLEARANCE_PRESETS.map((p) => (
                <button
                  key={p.value}
                  type="button"
                  className={clearanceM === p.value ? 'seg-btn active' : 'seg-btn'}
                  onClick={() => setClearance(p.value)}
                  title={p.hint}
                >
                  {p.label}
                </button>
              ))}
            </div>
            <div className="kpi-hint">{CLEARANCE_PRESETS.find((p) => p.value === clearanceM)?.hint}</div>

            <div className="est-params-head" style={{ marginTop: 12 }}>
              <b>{t('lp.minThreshold')}</b>
              <span className="mono accent">
                {minPlantAreaSqm > 0
                  ? `≥${minPlantTrees} (${formatArea(minPlantAreaSqm, areaUnit)})`
                  : t('lp.unlimited')}
              </span>
            </div>
            <div className="seg">
              {MIN_TREES_PRESETS.map((p) => {
                const active =
                  p.value === 1
                    ? minPlantAreaSqm <= 0
                    : minPlantAreaSqm > 0 && minPlantTrees === p.value
                return (
                  <button
                    key={p.value}
                    type="button"
                    className={active ? 'seg-btn active' : 'seg-btn'}
                    onClick={() => setMinPlantTrees(p.value)}
                    title={p.hint}
                  >
                    {p.value === 1 ? t('lp.unlimited') : `≥${p.value}`}
                  </button>
                )
              })}
            </div>
            <div className="lp-threshold-inputs">
              <label className="ds-num-box" title={locale === 'en' ? 'Min trees (0/1 = no limit)' : '按最小株数即时调整（0/1=不限）'}>
                <input
                  type="number"
                  min={0}
                  max={500}
                  step={1}
                  value={minPlantTrees}
                  onChange={(e) => {
                    const v = Number(e.target.value)
                    if (Number.isFinite(v) && v >= 0) setMinPlantTrees(v)
                  }}
                  aria-label="全局最小起种株数"
                />
                <span className="ds-unit">{t('rp.treesUnit')}</span>
              </label>
              <span className="ds-link-arrow" aria-hidden>
                ↔
              </span>
              {areaUnit === 'ha' ? (
                <label className="ds-num-box" title={locale === 'en' ? 'Min area in hectares' : '按最小公顷即时调整'}>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    step={0.01}
                    value={minPlantAreaSqm > 0 ? Number(sqmToHa(minPlantAreaSqm).toFixed(3)) : 0}
                    onChange={(e) => {
                      const v = Number(e.target.value)
                      if (Number.isFinite(v) && v >= 0) setMinPlantAreaHa(v)
                    }}
                    aria-label="全局最小起种面积（公顷）"
                  />
                  <span className="ds-unit">ha</span>
                </label>
              ) : (
                <label className="ds-num-box" title={locale === 'en' ? 'Min area in square meters' : '按最小平方米即时调整'}>
                  <input
                    type="number"
                    min={0}
                    max={1000000}
                    step={50}
                    value={minPlantAreaSqm > 0 ? Math.round(minPlantAreaSqm) : 0}
                    onChange={(e) => {
                      const v = Number(e.target.value)
                      if (Number.isFinite(v) && v >= 0) setMinPlantAreaHa(v / 10000)
                    }}
                    aria-label="全局最小起种面积（平方米）"
                  />
                  <span className="ds-unit">m²</span>
                </label>
              )}
            </div>
            <div className="kpi-hint">{t('lp.thresholdFoot')}</div>

            <div className="est-params-head" style={{ marginTop: 12 }}>
              <b>{locale === 'en' ? 'Row Alignment' : '树行策略（2 选 1）'}</b>
              <span className="mono accent">
                {allowOffRow
                  ? locale === 'en'
                    ? 'Off-row ≤2.2 m'
                    : '允许离行 ≤2.2m'
                  : locale === 'en'
                    ? 'Row-aligned'
                    : '严格对行'}
              </span>
            </div>
            <div className="seg">
              <button
                type="button"
                className={!allowOffRow ? 'seg-btn active' : 'seg-btn'}
                disabled={offRowLocked}
                onClick={() => setDetectParam({ allowOffRow: false })}
                title="严格对行：仅按理论种植格点落位（0 m 偏离，推荐）"
              >
                {locale === 'en' ? 'Row-aligned' : '严格对行(推荐)'}
              </button>
              <button
                type="button"
                className={allowOffRow ? 'seg-btn active' : 'seg-btn'}
                disabled={offRowLocked}
                onClick={() => setDetectParam({ allowOffRow: true })}
                title="允许脱离树行：吸附最远 2.2 m 找空档，增多但偏离树行"
              >
                {locale === 'en' ? 'Off-row ≤2.2m' : '允许离行 ≤2.2m'}
              </button>
            </div>
            <div className="kpi-hint">
              {allowOffRow
                ? locale === 'en'
                  ? 'Snaps up to 2.2 m into cavities (tagged source=snap).'
                  : '最远可挪 2.2 m 找空档，CSV/报告单独标出 source=snap。'
                : locale === 'en'
                  ? 'Keeps points strictly on planting rows (0 m snap).'
                  : '严格对齐原有种植行（不做离行吸附），保住行距与采购口径。'}
            </div>
            {offRowLocked && (
              <div className="rules-lock-note">
                {locale === 'en'
                  ? '🔒 Locked to the current result (it also decides which patches were demoted at detection). Change it in More → Detection Settings and re-run.'
                  : '🔒 已按当前结果锁定：放样策略也决定检测时哪些连片空地降为林间空隙，改它要在「⋯ 更多 → 检测参数」里重新检测。'}
              </div>
            )}
          </div>

          <div className="rules-foot">
            <span>
              {t('tb.rulesDensityNote', {
                basis: t(thr.basis === 'grid' ? 'tb.rulesBasisGrid' : 'tb.rulesBasisDesign'),
                density: thr.density,
                cell: (10000 / thr.density).toFixed(2),
              })}
            </span>
          </div>
        </div>
      )}
    </div>
  )
}
