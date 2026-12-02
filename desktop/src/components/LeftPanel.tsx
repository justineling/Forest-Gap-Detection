import { useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import HelpDialog from './HelpDialog'
import { getHelpDoc } from '../lib/helpContent'
import { ALL_CLASSES, CLASS_KEY_ORDER, CLASS_STYLES, GROUP_ORDER } from '../lib/classes'
import { useI18n } from '../lib/useI18n'
import {
  formatArea,
  formatHa,
  formatM2,
  isBelowPlantThreshold,
  thresholdDensityOf,
} from '../lib/estimate'
import type { GapClass, PriorityGroup } from '../types'

interface Props {
  /** 折叠成 28px 竖轨（窄窗自动折叠 / 用户手点） */
  collapsed?: boolean
  onToggle?: () => void
  /** 点击门槛提示条或口径链接时，打开顶栏「补种口径」全局弹层 */
  onOpenRules?: () => void
}

export default function LeftPanel({ collapsed = false, onToggle, onOpenRules }: Props) {
  const [help, setHelp] = useState(false)
  const gaps = useAppStore((s) => s.gaps)
  const visibleClasses = useAppStore((s) => s.visibleClasses)
  const toggleClass = useAppStore((s) => s.toggleClass)
  const setGroupVisible = useAppStore((s) => s.setGroupVisible)
  const select = useAppStore((s) => s.select)
  const selectedIds = useAppStore((s) => s.selectedIds)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const thresholdMode = useAppStore((s) => s.thresholdMode)
  const plantTreeCounts = useAppStore((s) => s.plantTreeCounts)
  const showBelowThreshold = useAppStore((s) => s.showBelowThreshold)
  const setShowBelowThreshold = useAppStore((s) => s.setShowBelowThreshold)
  const targetDensity = useAppStore((s) => s.detectParams.targetDensity)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const thresholdBasis = useAppStore((s) => s.thresholdBasis)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const { locale, t, clsLabel, grpLabel, grpHint } = useI18n()

  const stats = new Map<GapClass, { n: number; area: number }>()
  for (const c of ALL_CLASSES) stats.set(c, { n: 0, area: 0 })
  let belowCount = 0
  let belowArea = 0
  let activeDefiniteN = 0
  let activeDefiniteArea = 0
  const treeFilter =
    thresholdMode === 'trees' && minPlantTrees >= 2
      ? { minTrees: minPlantTrees, countsByGapId: plantTreeCounts }
      : null
  for (const f of gaps) {
    const cls = f.properties.class
    const s = stats.get(cls)
    if (!s) continue
    const area = f.properties.area_sqm ?? 0
    s.n += 1
    s.area += area
    const below = isBelowPlantThreshold(f, minPlantAreaSqm, treeFilter)
    if (below) {
      belowCount += 1
      belowArea += area
    } else if (CLASS_STYLES[cls]?.group === 'definite_plant') {
      activeDefiniteN += 1
      activeDefiniteArea += area
    }
  }

  const byGroup = (g: PriorityGroup) =>
    ALL_CLASSES.filter((c) => CLASS_STYLES[c].group === g).reduce(
      (acc, c) => {
        const s = stats.get(c)!
        return { n: acc.n + s.n, area: acc.area + s.area }
      },
      { n: 0, area: 0 },
    )

  const definite = { n: activeDefiniteN, area: activeDefiniteArea }
  /**
   * 还没有结果（检测前 / 刚换影像）。
   *
   * 此时 288px 的主位原来在报「0 块 / 0 m²」，外加 4 个分组各写一遍「0 块 · 0 m²」——
   * 而这一刻用户唯一要做的是点命令条的「开始检测」。零读数不是决策数据，
   * 是"决策区被占满"。所以：读数块换成一句说明，分组计数与面积全部收起，
   * **复选框保留**（跑之前就要设可见性）。
   */
  const empty = gaps.length === 0

  /**
   * 折叠态：**面板不消失，收成 28px 竖轨**。
   *
   * 为什么必须留轨而不是 `display:none`：≤1180px 时它会自动折叠，没有可见入口
   * 用户会以为"图例功能没了"。竖轨宽度与命令条折叠态一致（28px），
   * 属于同一套"收起"语法 —— 界面上只有一种"被收起来"的样子。
   *
   * 中文竖排用 `writing-mode: vertical-rl` 是正常排版（不是旋转的拉丁文字），
   * 但**计数**与展开按钮仍保持水平可读，避免"读一个数字要歪头"。
   */
  if (collapsed) {
    return (
      <aside className="panel left rail">
        <button
          type="button"
          className="pr-toggle"
          onClick={onToggle}
          title="展开「图层与类别」"
          aria-label="展开图层面板"
          aria-expanded={false}
        >
          »
        </button>
        <span className="pr-label">图层与类别</span>
        {/* 空态不显示 0 —— 与 `.ph-n` 同一个判据。
            （漏过一处：面板头加了 `!empty`，竖轨这里忘了，于是窄窗空态下
              28px 的轨里挂着一个青色 0，正是这轮要删的那个 0。） */}
        {!empty && <span className="pr-n mono">{definite.n}</span>}
      </aside>
    )
  }

  return (
    <aside className="panel left">
      <div className="panel-head">
        <span className="ph-idx">01</span>
        <h3 className="ph-title">{t('lp.title')}</h3>
        {/* 空态不显示 0：与下面收起的计数同一个判据，避免"标题旁边一个孤零零的 0" */}
        {!empty && <span className="ph-n mono">{gaps.length}</span>}
        <button
          type="button"
          className="ph-help"
          onClick={() => setHelp(true)}
          title="这一栏是干什么的？每个类别是什么意思？"
          aria-label="图层与类别说明"
        >
          ?
        </button>
        <button
          type="button"
          className="ph-collapse"
          onClick={onToggle}
          title="收起面板（把宽度让给地图）"
          aria-label="收起图层面板"
          aria-expanded
        >
          «
        </button>
      </div>

      {/* 读数块：一条青色顶线 + 21px 压缩体大数字 + 11px 微标签。
          不做卡片、不做四边框 —— 它和下面 4 个分组是同一张读数表的不同行。 */}
      {empty ? (
        <div className="kpi-empty">
          <b>{t('lp.emptyTitle')}</b>
          <span>{t('lp.emptyDesc')}</span>
        </div>
      ) : (
      <div className="card kpi-card">
        <div className="kpi-row">
          <span>{t('lp.definite')}</span>
          <b>
            {definite.n} <i>{t('lp.blocks')}</i>
          </b>
        </div>
        <div className="kpi-row">
          <span>{t('lp.area')}</span>
          <b title={areaUnit === 'ha' ? formatM2(definite.area) : formatHa(definite.area)}>
            {formatArea(definite.area, areaUnit)}{' '}
            <i>（{areaUnit === 'ha' ? formatM2(definite.area) : formatHa(definite.area)}）</i>
          </b>
        </div>
        {minPlantAreaSqm > 0 && belowCount > 0 && (
          <div className="kpi-threshold-note">
            <button
              type="button"
              className="kpi-threshold-trigger"
              onClick={() => onOpenRules?.()}
              title={t('lp.filteredClickTitle')}
            >
              {t('lp.filteredHint', {
                trees: minPlantTrees,
                ha: formatArea(minPlantAreaSqm, areaUnit),
                count: belowCount,
                area: formatArea(belowArea, areaUnit),
              })}
            </button>
            <button
              type="button"
              className="btn tiny"
              onClick={() => setShowBelowThreshold(!showBelowThreshold)}
            >
              {showBelowThreshold ? t('lp.hideSmall') : t('lp.showSmall')}
            </button>
          </div>
        )}
        <div className="kpi-hint kpi-hint-row">
          {/* 写「门槛按什么密度换算」而不是目标密度：有格网时门槛按格网实测密度算（2026-12-03） */}
          <span>
            {(() => {
              const thr = thresholdDensityOf(thresholdBasis, plantingGrid, targetDensity)
              return t('lp.kpiFoot', {
                basis: t(thr.basis === 'grid' ? 'tb.rulesBasisGrid' : 'tb.rulesBasisDesign'),
                density: thr.density,
              })
            })()}
          </span>
          {onOpenRules && (
            <button
              type="button"
              className="kpi-rules-link"
              onClick={onOpenRules}
              title={t('lp.filteredClickTitle')}
            >
              {t('lp.adjustRules')} ↗
            </button>
          )}
        </div>
      </div>
      )}

      <div className="groups">
        {GROUP_ORDER.map((g, gi) => {
          const classes = ALL_CLASSES.filter((c) => CLASS_STYLES[c].group === g)
          if (classes.length === 0) return null
          const sum = byGroup(g)
          const allOn = classes.every((c) => visibleClasses[c])
          const isKpiGroup = g === 'definite_plant'
          return (
            <section key={g} className="group">
              {/* 分组头用"通栏填充"做容器语法，类别行用"3px 竖条"做类别语法 ——
                  两套不重叠的视觉语法，用户不用读标签就知道哪个能勾。 */}
              <div className="group-head">
                <label className="chk">
                  <input
                    type="checkbox"
                    checked={allOn}
                    onChange={(e) => setGroupVisible(g, e.target.checked)}
                  />
                  <span className="gh-idx">{String.fromCharCode(65 + gi)}</span>
                  <b>{grpLabel(g)}</b>
                </label>
                {!isKpiGroup && !empty && (
                  <span className="gh-sum mono">
                    {sum.n} <i>{t('lp.blocks')}</i> · {formatArea(sum.area, areaUnit)}
                  </span>
                )}
              </div>
              {!isKpiGroup && <div className="group-hint">{grpHint(g)}</div>}
              <ul className="cls-list">
                {classes.map((c) => {
                  const s = stats.get(c)!
                  const on = visibleClasses[c]
                  return (
                    <li key={c}>
                      {/* 类别色只以**行左沿 3px 竖条**出现。
                          原来是「复选框 + 独立 8×8 色块」两个同形方块挨着，
                          12px 字号下会被读成两个勾选框（用户实测反馈）。 */}
                      <span
                        className="cls-bar"
                        style={{ background: CLASS_STYLES[c].color }}
                        aria-hidden
                      />
                      <label className="chk">
                        <input
                          type="checkbox"
                          checked={on}
                          onChange={() => toggleClass(c)}
                          aria-label={CLASS_STYLES[c].label}
                        />
                        {/* 键盘序号：专业模式按 1–9 改判，但用户没法从界面上知道"3 是谁"。
                            序号取自 CLASS_KEY_ORDER（与 ReviewList 的键盘流同一份顺序），
                            所以屏幕上第几个就是按几 —— 不用记。manual_exclude 不占数字键，不显示。 */}
                        {CLASS_KEY_ORDER.indexOf(c) >= 0 && (
                          <span className="cls-k" aria-hidden>
                            {CLASS_KEY_ORDER.indexOf(c) + 1}
                          </span>
                        )}
                        <span className="cls-label">{clsLabel(c)}</span>
                      </label>
                      {/* 检测前不显示一串 0：那一列全是 0 的时候，它在视觉上就是噪声 */}
                      {!empty && (
                        <span className="cls-n mono">
                          {s.n}
                          {s.area > 0 && (
                            <>
                              {' '}
                              · {formatArea(s.area, areaUnit)}
                            </>
                          )}
                        </span>
                      )}
                    </li>
                  )
                })}
              </ul>
            </section>
          )
        })}
      </div>

      {selectedIds.length > 0 && (
        <div className="panel-foot lp-foot-sel">
          <span className="dim mono">{t('lp.selectedCount', { n: selectedIds.length })}</span>
          <button className="btn tiny" onClick={() => select(null)}>
            {t('lp.clearSel')}
          </button>
        </div>
      )}

      {help && <HelpDialog doc={getHelpDoc('left', locale)} onClose={() => setHelp(false)} />}
    </aside>
  )
}
