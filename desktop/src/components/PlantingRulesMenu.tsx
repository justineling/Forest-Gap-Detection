import { useEffect, useRef } from 'react'
import { useAppStore } from '../store/useAppStore'
import { useI18n } from '../lib/useI18n'
import { formatArea, sqmToHa, thresholdDensityOf } from '../lib/estimate'

interface Props {
  open: boolean
  onOpenChange: (open: boolean) => void
  onOpenSettings?: () => void
}

/**
 * 顶部工具栏「补种口径」只读摘要卡片（Ark 硬边 + MD3 Tonal 信息层级，2026-12-03 改只读）。
 *
 * 为什么改成只读展示、统一去「检测参数」弹窗修改：
 *   - 顶栏误触无确认入口，用户希望所有影响统计/复核/放样的参数都在参数窗内按「草稿 → 确认」生效；
 *   - 顶栏只负责高频“一眼看清当前执行口径”，并提供一键直达「检测参数…」入口。
 */
export default function PlantingRulesMenu({ open, onOpenChange, onOpenSettings }: Props) {
  const boxRef = useRef<HTMLDivElement>(null)
  const clearanceM = useAppStore((s) => s.clearanceM)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const targetDensity = useAppStore((s) => s.detectParams.targetDensity)
  const allowOffRow = useAppStore((s) => s.detectParams.allowOffRow)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const thresholdBasis = useAppStore((s) => s.thresholdBasis)
  const offRowLocked = useAppStore(
    (s) => s.gaps.length > 0 && typeof s.resultParams?.allowOffRow === 'boolean',
  )
  const areaUnit = useAppStore((s) => s.areaUnit)
  const { locale, t } = useI18n()
  const isEn = locale === 'en'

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

  const thr = thresholdDensityOf(thresholdBasis, plantingGrid, targetDensity)

  const summary =
    minPlantAreaSqm > 0
      ? `${clearanceM.toFixed(1)}m · ≥${minPlantTrees}${t('rp.treesUnit')}`
      : `${clearanceM.toFixed(1)}m · ${t('lp.unlimited')}`

  const thresholdValue =
    minPlantAreaSqm > 0
      ? `≥ ${minPlantTrees} ${t('rp.treesUnit')} (${formatArea(minPlantAreaSqm, areaUnit)})`
      : t('lp.unlimited')

  const thresholdSub =
    minPlantAreaSqm > 0
      ? isEn
        ? `${Number(sqmToHa(minPlantAreaSqm).toFixed(3))} ha · by ${t(thr.basis === 'grid' ? 'tb.rulesBasisGrid' : 'tb.rulesBasisDesign')} (${thr.density}/ha)`
        : `${Math.round(minPlantAreaSqm).toLocaleString()} m² · 按${t(thr.basis === 'grid' ? 'tb.rulesBasisGrid' : 'tb.rulesBasisDesign')} (${thr.density} 株/ha)`
      : isEn
        ? 'Including single-tree vacant slots'
        : '保留所有可补种块（含单株空缺）'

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
        <div className="rules-popover rules-readonly" role="dialog" aria-label={t('tb.rulesDialogTitle')}>
          <div className="rules-head">
            <div>
              <div className="rules-title-row">
                <b>{t('tb.rulesDialogTitle')}</b>
                <span className="rules-ro-pill">{isEn ? 'Read-only' : '只读'}</span>
              </div>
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
            <div className="rules-kv-list">
              <div className="rules-kv-row">
                <div className="rules-kv-head">
                  <span className="rules-kv-k">{t('lp.clearance')}</span>
                  <span className="rules-kv-v mono accent">{clearanceM.toFixed(1)} m</span>
                </div>
                <div className="rules-kv-sub">
                  {isEn ? 'Min distance from canopy edge when placing pits' : '补种点距现有树冠外缘最小安全退让距离'}
                </div>
              </div>

              <div className="rules-kv-row">
                <div className="rules-kv-head">
                  <span className="rules-kv-k">{t('lp.minThreshold')}</span>
                  <span className="rules-kv-v mono accent">{thresholdValue}</span>
                </div>
                <div className="rules-kv-sub">{thresholdSub}</div>
              </div>

              <div className="rules-kv-row">
                <div className="rules-kv-head">
                  <span className="rules-kv-k">{isEn ? 'Row Alignment' : '树行策略'}</span>
                  <span className="rules-kv-v accent">
                    {allowOffRow
                      ? isEn
                        ? 'Off-row ≤2.2m'
                        : '允许离行 ≤2.2m'
                      : isEn
                        ? 'Row-aligned'
                        : '严格对行'}
                    {offRowLocked ? ' 🔒' : ''}
                  </span>
                </div>
                <div className="rules-kv-sub">
                  {offRowLocked
                    ? isEn
                      ? 'Locked to current detection result (change & re-run in Settings)'
                      : '随当前结果锁定，改它须在「检测参数」解锁重跑'
                    : allowOffRow
                      ? isEn
                        ? 'Snaps up to 2.2 m into cavities (source=snap)'
                        : '可离行 ≤2.2m 吸附补点（清单标 source=snap）'
                      : isEn
                        ? 'All pits stay strictly on planting rows (0 m snap)'
                        : '全部落点严格对齐理论种植行（0 m 偏离）'}
                </div>
              </div>

              <div className="rules-kv-row">
                <div className="rules-kv-head">
                  <span className="rules-kv-k">{isEn ? 'Density Basis' : '密度基准'}</span>
                  <span className="rules-kv-v mono">
                    {isEn ? `Target ${targetDensity}` : `目标 ${targetDensity} 株/ha`}
                  </span>
                </div>
                <div className="rules-kv-sub">
                  {thr.gridDensity !== null
                    ? isEn
                      ? `Detected grid ${thr.gridDensity}/ha · 1 tree = ${(10000 / thr.density).toFixed(1)} m²`
                      : `检测格网实测 ${thr.gridDensity} 株/ha · 当前单株 ${(10000 / thr.density).toFixed(2)} m²`
                    : isEn
                      ? `No detected grid yet · 1 tree = ${(10000 / thr.density).toFixed(1)} m²`
                      : `暂无检测格网 · 按目标密度计单株 ${(10000 / thr.density).toFixed(2)} m²`}
                </div>
              </div>
            </div>
          </div>

          <div className="rules-cta-foot">
            <span className="rules-foot-note">
              {isEn
                ? 'Edits require Confirm/Cancel inside Detection Settings to avoid misclicks.'
                : '修改统一在「检测参数」弹窗内草稿确认生效，防止误触。'}
            </span>
            {onOpenSettings && (
              <button
                type="button"
                className="btn primary rules-edit-btn"
                onClick={() => {
                  onOpenChange(false)
                  onOpenSettings()
                }}
              >
                {isEn ? '⚙ Edit in Detection Settings…' : '⚙ 前往检测参数修改…'}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
