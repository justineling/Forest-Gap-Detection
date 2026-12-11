import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from 'react'
import {
  DEFAULT_DETECT_PARAMS,
  DEFAULT_MIN_AREA_SQM,
  DEFAULT_MIN_GAP_WIDTH_M,
  recommendWorkers,
  useAppStore,
} from '../store/useAppStore'
import { useEscapeClose, useFocusTrap } from '../lib/dialogKeys'
import { useI18n } from '../lib/useI18n'
import {
  CHM_CORE_MAX,
  CHM_CORE_MIN,
  CHM_MIN_VETO,
  CHM_PRESETS,
  CHM_STEP,
  chmError,
  clampChm,
  matchPreset,
  presetByKey,
} from '../lib/chm'
import type { ChmPreset } from '../lib/chm'
import {
  CLEARANCE_PRESETS,
  DENSITY_PRESETS,
  MAX_TARGET_DENSITY,
  MIN_TARGET_DENSITY,
  MIN_TREES_PRESETS,
  formatHa,
  singleTreeAreaSqm,
  sqmToHa,
  thresholdDensityOf,
} from '../lib/estimate'
import type { ThresholdBasis } from '../lib/estimate'
import { detectParamDrift, revertPatch, type DriftKey } from '../lib/paramDrift'
import {
  buildDefaultSettingsDraft,
  cloneSettingsDraft,
  diffSettings,
  getSettingsTabSummary,
  hasResultAffectingChanges,
  rebaseDraftThreshold,
  setDraftMinAreaHa,
  setDraftMinTrees,
  type SettingsDraft,
  type SettingsTab,
} from '../lib/settingsDraft'
import type { DetectParams } from '../types'

export type { SettingsTab } from '../lib/settingsDraft'

const WORKERS = [
  { v: 1, label: '1', hint: '串行，最稳但最慢' },
  { v: 2, label: '2', hint: '低配机器推荐' },
  { v: 4, label: '4', hint: '默认，8 核机器约 2.4×' },
  { v: 6, label: '6', hint: '最快，内存要 8 GB 以上' },
]

const TAB_ORDER: readonly { key: SettingsTab; label: string }[] = [
  { key: 'basic', label: '常规检测' },
  { key: 'rules', label: '补种口径' },
  { key: 'advanced', label: '高级参数' },
]

/** 参数项右侧的 `?` 说明徽章：悬停或键盘聚焦显示精炼说明。 */
function HelpTip({ text, up = false }: { text: string; up?: boolean }) {
  return (
    <span className={up ? 'ds-tip-wrap up' : 'ds-tip-wrap'}>
      <button type="button" className="ds-tip-btn" aria-label={text} title={text}>
        ?
      </button>
      <span className="ds-tip-pop" role="tooltip">
        {text}
      </span>
    </span>
  )
}

/** 「本次结果用的值」标记：有结果时在参数旁对照当前结果实际检测值。 */
function ResultMark({ value, changed }: { value: string; changed: boolean }) {
  return (
    <span
      className={changed ? 'ds-result-mark changed' : 'ds-result-mark'}
      title={
        changed
          ? '草稿值与当前结果不同：重新检测后才按新值'
          : '当前地图上的结果就是按这个值检测的'
      }
    >
      本次结果 {value}
      {changed ? ' · 待重新检测' : ''}
    </span>
  )
}

/**
 * 检测参数与补种口径弹窗（Ark UI × MD3 Secondary Tabs 渐进式披露）：
 *
 * - 固定顶部标题 + 4 格遥测摘要（可点直达对应标签页） + 3 标签栏（常规检测 / 补种口径 / 高级参数）
 * - 唯一内部滚动区 `.ds-body` + 固定底部操作栏（零缝隙贴底）
 * - 所有修改只在组件内 `draft` 暂存，点击底部「确认」才一次性落盘并写一条日志；
 * - 点击「取消」/ ✕ / Esc 时若有未保存改动会弹出放弃确认条，防止误触污染配置。
 */
export default function DetectSettings({
  onClose,
  onStart,
  startLabel,
  contextNote,
  resultAware = false,
  onRerun,
  initialTab = 'basic',
}: {
  onClose: () => void
  onStart?: () => void
  startLabel?: string
  contextNote?: string
  resultAware?: boolean
  onRerun?: () => void
  initialTab?: SettingsTab
}) {
  const storeDetectParams = useAppStore((s) => s.detectParams)
  const storeClearanceM = useAppStore((s) => s.clearanceM)
  const storeMinPlantTrees = useAppStore((s) => s.minPlantTrees)
  const storeMinPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const storeThresholdMode = useAppStore((s) => s.thresholdMode)
  const storeThresholdBasis = useAppStore((s) => s.thresholdBasis)
  const applySettingsDraft = useAppStore((s) => s.applySettingsDraft)
  const roi = useAppStore((s) => s.roi)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const resultParams = useAppStore((s) => s.resultParams)
  const gapCount = useAppStore((s) => s.gaps.length)
  const { t } = useI18n()

  // 打开瞬间抓取基线快照，所有编辑只动组件内 draft
  const initialSnap = useRef<SettingsDraft>({
    detectParams: { ...storeDetectParams },
    clearanceM: storeClearanceM,
    minPlantTrees: storeMinPlantTrees,
    minPlantAreaSqm: storeMinPlantAreaSqm,
    thresholdMode: storeThresholdMode,
    thresholdBasis: storeThresholdBasis,
  })
  const [draft, setDraft] = useState<SettingsDraft>(() => cloneSettingsDraft(initialSnap.current))
  const [tab, setTab] = useState<SettingsTab>(initialTab)
  const bodyRef = useRef<HTMLDivElement>(null)
  const tabBtnRefs = useRef<Record<SettingsTab, HTMLButtonElement | null>>({
    basic: null,
    rules: null,
    advanced: null,
  })

  useEffect(() => {
    setTab(initialTab)
  }, [initialTab])

  const selectTab = useCallback((next: SettingsTab) => {
    setTab(next)
    bodyRef.current?.scrollTo({ top: 0 })
  }, [])

  const onTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number): void => {
    let nextIdx: number | null = null
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % TAB_ORDER.length
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + TAB_ORDER.length) % TAB_ORDER.length
    else if (e.key === 'Home') nextIdx = 0
    else if (e.key === 'End') nextIdx = TAB_ORDER.length - 1
    if (nextIdx === null) return
    e.preventDefault()
    const nextTab = TAB_ORDER[nextIdx].key
    selectTab(nextTab)
    tabBtnRefs.current[nextTab]?.focus()
  }

  const p = draft.detectParams
  const draftClearance = draft.clearanceM
  const draftTrees = draft.minPlantTrees
  const draftAreaSqm = draft.minPlantAreaSqm
  const draftBasis = draft.thresholdBasis

  const changes = diffSettings(initialSnap.current, draft, plantingGrid)
  const dirty = changes.length > 0
  const needsRerun = hasResultAffectingChanges(changes)
  const recommendedWorkers = recommendWorkers()
  const tabSummary = getSettingsTabSummary(changes, p, {
    recommendedWorkers,
    defaultMinGapWidthM: DEFAULT_MIN_GAP_WIDTH_M,
    defaultMinAreaSqm: DEFAULT_MIN_AREA_SQM,
  })
  const hasChange = (k: (typeof changes)[number]['key']): boolean =>
    changes.some((c) => c.key === k)

  // —— 与当前结果的参数对照（只在工作区、且确有结果时）——
  const rp = resultAware && gapCount > 0 ? resultParams : null
  const draftDrift = detectParamDrift(rp, p)
  const changedVsResult = (k: DriftKey): boolean => draftDrift.some((d) => d.key === k)
  const locked = rp !== null
  const [unlocked, setUnlocked] = useState(!!onStart)
  const editable = !locked || unlocked
  const rerunNow = onStart ?? onRerun

  const [ask, setAsk] = useState(false)
  const requestClose = (): void => {
    if (dirty) {
      setAsk(true)
      return
    }
    onClose()
  }

  /** 把草稿内检测参数恢复为当前结果文件里的值 */
  const fillDraftFromResult = (): void => {
    if (!rp) return
    const patch = revertPatch(rp)
    setDraft((prev) => {
      const nextDetect: DetectParams = {
        ...prev.detectParams,
        ...patch,
        ...(patch.chmCore !== undefined && patch.chmVeto !== undefined
          ? { chmPreset: matchPreset(patch.chmCore, patch.chmVeto) }
          : {}),
      }
      return rebaseDraftThreshold({ ...prev, detectParams: nextDetect }, plantingGrid)
    })
  }

  // —— 草稿局部更新器（全部纯函数，不写 store / localStorage）——
  const patchDraftDetect = (patch: Partial<DetectParams>): void => {
    setDraft((prev) => {
      const next: SettingsDraft = {
        ...prev,
        detectParams: { ...prev.detectParams, ...patch },
      }
      return patch.targetDensity !== undefined ? rebaseDraftThreshold(next, plantingGrid) : next
    })
  }

  const setDraftChmPreset = (preset: ChmPreset): void => {
    const spec = CHM_PRESETS.find((x) => x.key === preset)
    if (!spec) return
    patchDraftDetect({ chmCore: spec.core, chmVeto: spec.veto, chmPreset: preset })
  }

  const setDraftBasis = (basis: ThresholdBasis): void => {
    setDraft((prev) => rebaseDraftThreshold({ ...prev, thresholdBasis: basis }, plantingGrid))
  }

  // —— 起种门槛换算依据（按草稿当前值实时推导）——
  const thr = thresholdDensityOf(draftBasis, plantingGrid, p.targetDensity)
  const gridDensity = thr.gridDensity
  const gridGapPct =
    gridDensity !== null ? (Math.abs(gridDensity - p.targetDensity) / p.targetDensity) * 100 : 0

  const [densityText, setDensityText] = useState(() => String(p.targetDensity))
  const [treesText, setTreesText] = useState(() => String(draftTrees))
  const [haText, setHaText] = useState(() =>
    draftAreaSqm > 0 ? sqmToHa(draftAreaSqm).toFixed(3) : '0',
  )

  useEffect(() => {
    setDensityText(String(p.targetDensity))
  }, [p.targetDensity])

  useEffect(() => {
    setTreesText(String(draftTrees))
  }, [draftTrees])

  useEffect(() => {
    setHaText(draftAreaSqm > 0 ? sqmToHa(draftAreaSqm).toFixed(3) : '0')
  }, [draftAreaSqm])

  const [flash, setFlash] = useState(false)
  const flashTimer = useRef<number | null>(null)
  const dialogRef = useRef<HTMLDivElement>(null)
  useEscapeClose(ask ? () => setAsk(false) : requestClose, true)
  useFocusTrap(dialogRef, true)

  const clearFlashTimer = (): void => {
    if (flashTimer.current !== null) {
      window.clearTimeout(flashTimer.current)
      flashTimer.current = null
    }
  }

  useEffect(() => clearFlashTimer, [])

  const onReset = (): void => {
    setDraft(buildDefaultSettingsDraft(DEFAULT_DETECT_PARAMS, recommendedWorkers))
    setFlash(true)
    clearFlashTimer()
    flashTimer.current = window.setTimeout(() => {
      setFlash(false)
      flashTimer.current = null
    }, 2200)
  }

  const confirmEdit = (): void => {
    applySettingsDraft(draft)
    onClose()
  }

  const confirmAndRun = (): void => {
    applySettingsDraft(draft)
    if (rerunNow) rerunNow()
    else onClose()
  }

  const curWorkers = WORKERS.find((w) => w.v === p.workers) ?? WORKERS[2]
  const perTreeSqm = singleTreeAreaSqm(p.targetDensity)
  const perTreeHa = perTreeSqm / 10000
  const workersRecommended = p.workers === recommendedWorkers

  const onDensityInput = (raw: string) => {
    setDensityText(raw)
    const v = Number(raw.trim())
    if (Number.isFinite(v) && v >= MIN_TARGET_DENSITY && v <= MAX_TARGET_DENSITY) {
      patchDraftDetect({ targetDensity: v })
    }
  }

  const onTreesInput = (raw: string) => {
    setTreesText(raw)
    const tr = raw.trim()
    if (tr === '') return
    const v = Number(tr)
    if (Number.isFinite(v) && v >= 0) {
      setDraft((prev) => setDraftMinTrees(prev, v, plantingGrid))
    }
  }

  const onHaInput = (raw: string) => {
    setHaText(raw)
    const tr = raw.trim()
    if (tr === '') return
    const v = Number(tr)
    if (Number.isFinite(v) && v >= 0) {
      setDraft((prev) => setDraftMinAreaHa(prev, v, plantingGrid))
    }
  }

  const activePreset = matchPreset(p.chmCore, p.chmVeto)
  const activeSpec = presetByKey(activePreset)
  const err = !p.chmAuto ? chmError(p.chmCore, p.chmVeto) : null
  const nonDefaultGeom =
    Math.abs(p.minGapWidthM - DEFAULT_MIN_GAP_WIDTH_M) > 1e-6 ||
    Math.abs(p.minAreaSqm - DEFAULT_MIN_AREA_SQM) > 1e-6
  const cpuCores =
    typeof navigator !== 'undefined' && navigator.hardwareConcurrency
      ? navigator.hardwareConcurrency
      : 0

  const onCore = (v: number) => {
    const r = clampChm(v, p.chmVeto, 'core')
    patchDraftDetect({ chmCore: r.core, chmVeto: r.veto, chmPreset: matchPreset(r.core, r.veto) })
  }
  const onVeto = (v: number) => {
    const r = clampChm(p.chmCore, v, 'veto')
    patchDraftDetect({ chmCore: r.core, chmVeto: r.veto, chmPreset: matchPreset(r.core, r.veto) })
  }

  const ruleDirty = tabSummary.rulesDirty
  const showRerunCta = !onStart && locked && unlocked && needsRerun

  const lockBanner =
    locked && !unlocked ? (
      <div className="ds-lock-bar" role="note">
        <span>🔒 已按当前结果锁定，改检测参数须重新检测</span>
        <button
          type="button"
          className="btn tiny"
          onClick={() => setUnlocked(true)}
          title="解锁检测参数；修改只在草稿中预览，需点「确认并重新检测」才会应用并重跑"
        >
          解锁并重跑…
        </button>
      </div>
    ) : locked && unlocked && !onStart ? (
      <div className="ds-lock-bar unlocked" role="note">
        <span>🔓 草稿已解锁：确认后将按新参数重新检测</span>
      </div>
    ) : null

  return (
    <div
      className="ds-mask"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) {
          if (ask) setAsk(false)
          else requestClose()
        }
      }}
    >
      <div
        ref={dialogRef}
        className="detect-settings"
        role="dialog"
        aria-modal="true"
        aria-label="检测参数"
      >
        {/* ==================== 固定顶栏 ==================== */}
        <div className="ds-head">
          <div className="ds-head-title">
            <b>{t('ds.title')}</b>
            {contextNote && (
              <span className="ds-head-sub mono" title={`${p.workers} 进程 · ${contextNote}`}>
                {p.workers} 进程 · {contextNote}
              </span>
            )}
          </div>
          <button
            type="button"
            className="btn tiny"
            onClick={requestClose}
            title={dirty ? '取消并检查未保存改动' : t('ds.close')}
            aria-label={t('ds.close')}
          >
            ✕
          </button>
        </div>

        {/* ==================== 固定 4 格遥测摘要（可点跳页）==================== */}
        <div className="ds-overview">
          <div className="ds-summary-chips" title="实时预览当前草稿，点击卡片跳转到对应设置页">
            <button
              type="button"
              className={`ds-chip${hasChange('targetDensity') ? ' is-dirty' : ''}${tab === 'basic' ? ' is-current' : ''}`}
              onClick={() => selectTab('basic')}
            >
              <span className="ds-chip-k">目标密度</span>
              <b className="mono">
                {p.targetDensity} 株/ha
                {gridDensity !== null && <span className="ds-chip-sub"> · 格网 {gridDensity}</span>}
              </b>
            </button>
            <button
              type="button"
              className={`ds-chip${hasChange('allowOffRow') ? ' is-dirty' : ''}${tab === 'basic' ? ' is-current' : ''}`}
              onClick={() => selectTab('basic')}
            >
              <span className="ds-chip-k">排坑模式</span>
              <b>{p.allowOffRow ? '允许离行(≤2.2m)' : '严格对行'}</b>
            </button>
            <button
              type="button"
              className={`ds-chip${hasChange('chm') ? ' is-dirty' : !p.chmAuto ? ' is-warn' : ''}${tab === (p.chmAuto ? 'basic' : 'advanced') ? ' is-current' : ''}`}
              onClick={() => selectTab(p.chmAuto ? 'basic' : 'advanced')}
            >
              <span className="ds-chip-k">林龄 CHM</span>
              <b className="mono">
                {p.chmAuto
                  ? '自动混龄适配'
                  : `手动 ${p.chmCore.toFixed(1)}/${p.chmVeto.toFixed(1)} m`}
              </b>
            </button>
            <button
              type="button"
              className={`ds-chip${ruleDirty ? ' is-dirty' : ''}${tab === 'rules' ? ' is-current' : ''}`}
              onClick={() => selectTab('rules')}
            >
              <span className="ds-chip-k">退让与门槛</span>
              <b className="mono">
                {draftClearance.toFixed(1)}m ·{' '}
                {draftAreaSqm > 0
                  ? `≥${draftTrees}株 (${Math.round(draftAreaSqm)}m²)`
                  : '不限'}
              </b>
            </button>
          </div>

          {flash && (
            <div className="ds-flash" role="status" aria-live="polite">
              已在草稿中恢复推荐值，点击底部「确认」后生效
            </div>
          )}

          {rp && draftDrift.length > 0 && (
            <div className="ds-drift-bar" role="status">
              <span>
                与当前结果不同（{draftDrift.length} 项）：
                {draftDrift.map((d) => `${d.label} ${d.result} → ${d.current}`).join('；')}
              </span>
              <button
                type="button"
                className="btn tiny ghost"
                onClick={fillDraftFromResult}
                title="将草稿中的检测参数填回当前结果实际用的值（确认后保存）"
              >
                填入结果值
              </button>
            </div>
          )}
        </div>

        {/* ==================== MD3 Secondary Tabs ==================== */}
        <div className="ds-tabs" role="tablist" aria-label="检测参数分类">
          {TAB_ORDER.map((item, idx) => {
            const active = tab === item.key
            const isDirty =
              item.key === 'basic'
                ? tabSummary.basicDirty
                : item.key === 'rules'
                  ? tabSummary.rulesDirty
                  : tabSummary.advancedDirty
            const count = item.key === 'advanced' ? tabSummary.advancedNonDefaultCount : 0
            return (
              <button
                key={item.key}
                ref={(el) => {
                  tabBtnRefs.current[item.key] = el
                }}
                id={`ds-tab-${item.key}`}
                type="button"
                role="tab"
                aria-selected={active}
                aria-controls={`ds-panel-${item.key}`}
                tabIndex={active ? 0 : -1}
                className={active ? 'ds-tab active' : 'ds-tab'}
                onClick={() => selectTab(item.key)}
                onKeyDown={(e) => onTabKeyDown(e, idx)}
              >
                <span>{item.label}</span>
                {count > 0 && (
                  <span
                    className={!p.chmAuto ? 'ds-tab-count is-warn mono' : 'ds-tab-count mono'}
                    title={`${count} 项高级参数偏离默认`}
                  >
                    {count}
                  </span>
                )}
                {isDirty && <span className="ds-tab-dot" aria-label="有未保存改动" />}
              </button>
            )
          })}
        </div>

        {/* ==================== 唯一内部滚动内容区 ==================== */}
        <div
          ref={bodyRef}
          className="ds-body"
          role="tabpanel"
          id={`ds-panel-${tab}`}
          aria-labelledby={`ds-tab-${tab}`}
        >
          {tab === 'basic' && (
            <>
              {lockBanner ?? (
                <div className="ds-scope-strip">
                  检测前核对 · 密度与策略同步影响口径，其余变更须重新检测生效
                  {rp &&
                    (draftDrift.some((d) => d.effect === 'rerun')
                      ? ' · 与当前结果不同'
                      : ' · 与当前结果一致')}
                </div>
              )}

              {/* 行 1：目标密度 */}
              <div className="ds-row ds-row-first">
                <div className="ds-label-row">
                  <span className="ds-label">
                    目标密度
                    <span className="ds-sub">设计株数 50~300 株/ha</span>
                  </span>
                  <HelpTip text="每公顷设计种植株数（默认 150）。检测时决定格网株距的搜索范围（约 ±15%）并做密度核对；无检测格网或选「按目标密度换算」时也用于起种面积换算。" />
                </div>
                <div className="ds-inline-group">
                  <div className="seg">
                    {DENSITY_PRESETS.map((d) => (
                      <button
                        key={d.value}
                        type="button"
                        className={
                          Math.abs(p.targetDensity - d.value) < 0.05 ? 'seg-btn active' : 'seg-btn'
                        }
                        disabled={!editable}
                        onClick={() => patchDraftDetect({ targetDensity: d.value })}
                        title={d.hint}
                      >
                        {d.label}
                      </button>
                    ))}
                  </div>
                  <label className="ds-num-box" title="自由输入 1 公顷种植株数（50 ~ 300）">
                    <input
                      type="number"
                      min={MIN_TARGET_DENSITY}
                      max={MAX_TARGET_DENSITY}
                      step={1}
                      value={densityText}
                      onChange={(e) => onDensityInput(e.target.value)}
                      onBlur={() => setDensityText(String(p.targetDensity))}
                      aria-label="自定义目标密度（株/公顷）"
                      disabled={!editable}
                    />
                    <span className="ds-unit">株/ha</span>
                  </label>
                </div>
                <div className="ds-hint mono">
                  单株占地 = {perTreeSqm.toFixed(2)} m²（{perTreeHa.toFixed(4)} ha）
                  {gridDensity !== null && (
                    <span className={gridGapPct > 5 ? 'ds-inline-warn' : ''}>
                      {' · '}检测格网实测 {gridDensity} 株/ha
                      {plantingGrid?.plant_pitch_m
                        ? `（株距 ${plantingGrid.plant_pitch_m.toFixed(2)} m · 行距 ${plantingGrid.row_pitch_m.toFixed(2)} m）`
                        : ''}
                    </span>
                  )}
                </div>
                {rp?.targetDensity !== undefined && (unlocked || changedVsResult('targetDensity')) && (
                  <ResultMark
                    value={`${rp.targetDensity} 株/ha`}
                    changed={changedVsResult('targetDensity')}
                  />
                )}
              </div>

              {/* 行 2：放样树行策略 */}
              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    放样树行策略
                    <span className="ds-sub">决定能否偏离种植行找空档</span>
                  </span>
                  <HelpTip text="油棕按种植行机械管护。选「严格对行」仅按原始种植格点排坑（0 m 偏离树行，推荐）；选「允许脱离树行」则在 2.2 m 内向空腔弹性吸附补点，增加株数但会偏离种植行。" />
                </div>
                <div className="seg">
                  <button
                    type="button"
                    className={!p.allowOffRow ? 'seg-btn active' : 'seg-btn'}
                    disabled={!editable}
                    onClick={() => patchDraftDetect({ allowOffRow: false })}
                    title="严格对齐原始种植格网，不做偏离树行的弹性吸附（推荐）"
                  >
                    严格对行（推荐 · 不离行）
                  </button>
                  <button
                    type="button"
                    className={p.allowOffRow ? 'seg-btn active' : 'seg-btn'}
                    disabled={!editable}
                    onClick={() => patchDraftDetect({ allowOffRow: true })}
                    title="允许在 2.2 m 内往空腔挪位补种，提高总数但会偏离原有种植行"
                  >
                    允许脱离树行（≤2.2 m）
                  </button>
                </div>
                <div className="ds-hint">
                  {p.allowOffRow
                    ? '允许脱离树行（≤2.2 m）：边缘空腔也能补点；交付清单会标 source=snap 供人工区分。'
                    : '严格对行（0 m 偏离）：全部落点在理论种植行上，方便拉线机械管护与采购。'}
                </div>
                {rp?.allowOffRow !== undefined && (unlocked || changedVsResult('allowOffRow')) && (
                  <ResultMark
                    value={rp.allowOffRow ? '允许离行' : '严格对行'}
                    changed={changedVsResult('allowOffRow')}
                  />
                )}
              </div>

              {/* 行 2b：野生森林处理（2 选 1：排除野生林 / 将森林也计入种植范围） */}
              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    野生森林处理
                    <span className="ds-sub">决定未开发天然林是否算进可补种范围</span>
                  </span>
                  <HelpTip text="默认「不计入种植范围」会自动剔除未开发野生杂树林（不再算作可补种空地）；若计划把林地一并清芭开发种植，可切换「计入种植范围（无视 forest-mask）」。" />
                </div>
                <div className="seg">
                  <button
                    type="button"
                    className={(p.forestMode ?? 'exclude') === 'exclude' ? 'seg-btn active' : 'seg-btn'}
                    disabled={!editable}
                    onClick={() => patchDraftDetect({ forestMode: 'exclude' })}
                    title="未开发野生林不计入种植范围，自动剔除（默认推荐）"
                  >
                    不计入种植范围（默认 · 剔除森林）
                  </button>
                  <button
                    type="button"
                    className={p.forestMode === 'include' ? 'seg-btn active' : 'seg-btn'}
                    disabled={!editable}
                    onClick={() => patchDraftDetect({ forestMode: 'include' })}
                    title="无视自动野生林掩膜与 forest-mask，将森林区域一并计入种植范围"
                  >
                    计入种植范围（无视 forest-mask）
                  </button>
                </div>
                <div className="ds-hint">
                  {p.forestMode === 'include'
                    ? '已将野生森林计入种植范围：本次检测会忽略所有 forest-mask 与自动野生林掩膜，适合整片林地清芭开发规划。'
                    : '默认排除未开发野生杂树林：不把它算成缺株空地，也不在野生林里排补种点。'}
                </div>
                {rp?.forestMode !== undefined && (unlocked || changedVsResult('forestMode')) && (
                  <ResultMark
                    value={rp.forestMode === 'include' ? '森林计入种植' : '剔除野生森林'}
                    changed={changedVsResult('forestMode')}
                  />
                )}
              </div>

              {/* 行 3：检测范围 */}
              <div className="ds-row">
                <div className="ds-label-row" style={{ marginBottom: 0 }}>
                  <label className="chk" style={{ marginBottom: 0 }}>
                    <input
                      type="checkbox"
                      checked={p.useRoi}
                      disabled={!roi}
                      onChange={(e) => patchDraftDetect({ useRoi: e.target.checked })}
                    />
                    <span>只检测圈选范围（ROI）</span>
                  </label>
                  <div className="ds-row-right">
                    <span className={roi && p.useRoi ? 'ds-roi-badge is-active' : 'ds-roi-badge'}>
                      {roi ? (p.useRoi ? '已圈选 · 仅圈内' : '已圈选 · 整幅检测') : '未圈选 · 整幅影像'}
                    </span>
                    <HelpTip text="开启后仅分析第二步圈选多边形内的瓦片，大幅缩短耗时。未圈选时先在地图「② 圈选范围」。" />
                  </div>
                </div>
              </div>

              {/* 行 4：CHM 树高判定（单行状态，不原地展开滑条） */}
              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    CHM 树高判定
                    <span className="ds-sub">{p.chmAuto ? 'Layer 0 混龄自动适配' : '已启用手动覆写'}</span>
                  </span>
                  <HelpTip
                    up
                    text="默认自动混龄适配：按局部 62 m 冠层高度平滑调节树/非树门槛（幼林 2.0/0.45 m ↔ 成熟 5.2/1.2 m），无需手选。仅在排障或复核旧基线时才切到「高级参数」手动覆写。"
                  />
                </div>
                <div className={p.chmAuto ? 'ds-chm-row' : 'ds-chm-row is-manual'}>
                  <span className="ds-chm-text">
                    {p.chmAuto
                      ? '✨ 自动混龄适配已开启（幼林 2.0/0.45 m ↔ 成熟 5.2/1.2 m）'
                      : `⚙ 手动覆写：${activeSpec ? activeSpec.label : '自定义'} · ${p.chmCore.toFixed(1)} / ${p.chmVeto.toFixed(1)} m`}
                  </span>
                  <div className="ds-chm-actions">
                    {!p.chmAuto && (
                      <button
                        type="button"
                        className="btn tiny"
                        disabled={!editable}
                        onClick={() => patchDraftDetect({ chmAuto: true })}
                      >
                        切回自动
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn tiny ghost"
                      onClick={() => selectTab('advanced')}
                    >
                      {p.chmAuto ? '手动覆写 →' : '调整 →'}
                    </button>
                  </div>
                </div>
                {rp && (unlocked || changedVsResult('chm')) && (
                  <ResultMark
                    value={
                      rp.chmAuto
                        ? '自动混龄适配'
                        : rp.chmCore !== undefined && rp.chmVeto !== undefined
                          ? `手动 ${rp.chmCore.toFixed(1)} / ${rp.chmVeto.toFixed(1)} m`
                          : '手动阈值'
                    }
                    changed={changedVsResult('chm')}
                  />
                )}
              </div>
            </>
          )}

          {tab === 'rules' && (
            <>
              <div className="ds-scope-strip is-instant">
                即时生效 · 确认后立刻更新地图、复核与放样，不重跑检测、不改结果文件
              </div>

              <div className="ds-row ds-row-first">
                <div className="ds-label-row">
                  <span className="ds-label">
                    排坑退让距离
                    <span className="ds-sub">补种点距现有树冠外缘最小距离</span>
                  </span>
                  <HelpTip text="排坑点位距离多边形边界（现有油棕树冠外缘）的最小安全距离。默认 0.5 m 最贴近实际补种，设为 1.0 m / 2.0 m 更保守。" />
                </div>
                <div className="seg">
                  {CLEARANCE_PRESETS.map((cp) => (
                    <button
                      key={cp.value}
                      type="button"
                      className={
                        Math.abs(draftClearance - cp.value) < 0.01 ? 'seg-btn active' : 'seg-btn'
                      }
                      onClick={() => setDraft((prev) => ({ ...prev, clearanceM: cp.value }))}
                      title={cp.hint}
                    >
                      {cp.label}
                    </button>
                  ))}
                </div>
                <div className="ds-hint">
                  {CLEARANCE_PRESETS.find((cp) => Math.abs(cp.value - draftClearance) < 0.01)?.hint}
                </div>
              </div>

              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    最小起种门槛
                    <span className="ds-sub">过滤零星小块</span>
                  </span>
                  <HelpTip text="两道判据都满足才算达标：面积 ≥ N 株对应面积，且按检测格网实排 ≥ N 株（「不确定」类只看面积）。只隐藏不删除，可随时调回「不限」。" />
                </div>
                <div className="seg">
                  {MIN_TREES_PRESETS.map((tr) => {
                    const active =
                      tr.value === 1
                        ? draftAreaSqm <= 0
                        : draftAreaSqm > 0 && draftTrees === tr.value
                    return (
                      <button
                        key={tr.value}
                        type="button"
                        className={active ? 'seg-btn active' : 'seg-btn'}
                        onClick={() =>
                          setDraft((prev) => setDraftMinTrees(prev, tr.value, plantingGrid))
                        }
                        title={tr.hint}
                      >
                        {tr.value === 1 ? '不限' : tr.label}
                      </button>
                    )
                  })}
                </div>
                <div className="ds-threshold-pair">
                  <label className="ds-num-box" title="按最小补种株数设置（设 0 或 1 表示不限）">
                    <span className="ds-prefix">≥</span>
                    <input
                      type="number"
                      min={0}
                      max={500}
                      step={1}
                      value={treesText}
                      onChange={(e) => onTreesInput(e.target.value)}
                      onBlur={() => setTreesText(String(draftTrees))}
                      aria-label="最小起种株数"
                    />
                    <span className="ds-unit">株</span>
                  </label>
                  <span className="ds-link-arrow" aria-hidden>
                    ↔
                  </span>
                  <label className="ds-num-box" title="按最小面积公顷（ha）设置，与株数双向联动">
                    <span className="ds-prefix">≥</span>
                    <input
                      type="number"
                      min={0}
                      max={100}
                      step={0.01}
                      value={haText}
                      onChange={(e) => onHaInput(e.target.value)}
                      onBlur={() =>
                        setHaText(draftAreaSqm > 0 ? sqmToHa(draftAreaSqm).toFixed(3) : '0')
                      }
                      aria-label="最小起种面积（公顷）"
                    />
                    <span className="ds-unit">ha</span>
                  </label>
                </div>
                <div className="ds-basis-row">
                  <span className="ds-basis-k">株 ↔ 面积换算按</span>
                  <div className="seg">
                    <button
                      type="button"
                      className={draftBasis === 'grid' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setDraftBasis('grid')}
                      title="按检测格网实测密度换算（推荐）：与「格网上实排 ≥ N 株」同一口径"
                    >
                      检测格网{gridDensity !== null ? ` ${gridDensity}` : '（暂无）'}
                    </button>
                    <button
                      type="button"
                      className={draftBasis === 'design' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setDraftBasis('design')}
                      title="按你填的目标密度换算（旧口径）"
                    >
                      目标密度 {p.targetDensity}
                    </button>
                  </div>
                </div>
                <div className="ds-hint">
                  {draftAreaSqm > 0
                    ? `当前过滤阈值：≥ ${draftTrees} 株（${formatHa(draftAreaSqm)} / ${Math.round(draftAreaSqm).toLocaleString()} m²，按${thr.basis === 'grid' ? '检测格网' : '目标密度'} ${thr.density} 株/ha 换算）`
                    : '当前不限（含单株空缺）：全部可补种空地均参与复核与放样'}
                  {draftBasis === 'grid' && gridDensity === null && draftAreaSqm > 0
                    ? '；还没有检测格网，暂按目标密度换算'
                    : ''}
                </div>
              </div>
            </>
          )}

          {tab === 'advanced' && (
            <>
              {lockBanner ?? (
                <div className="ds-scope-strip">
                  排障与性能调优 · 日常作业保持默认即可（改进程数仅影响速度）
                </div>
              )}

              {/* 1. 手动覆写 CHM */}
              <div className="ds-row ds-row-first">
                <div className="ds-label-row" style={{ marginBottom: !p.chmAuto ? 10 : 0 }}>
                  <label className="chk" style={{ marginBottom: 0 }}>
                    <input
                      type="checkbox"
                      checked={!p.chmAuto}
                      disabled={!editable}
                      onChange={(e) => patchDraftDetect({ chmAuto: !e.target.checked })}
                    />
                    <span>手动覆写 CHM 高度阈值（排障 / 复核旧基线用）</span>
                  </label>
                  <HelpTip text="正常作业保持不勾选即可。只有在对比老版本固定阈值（如成熟林 5.2 / 1.2 m）或局部 DSM 严重畸变时，才启用固定手动覆写。" />
                </div>

                {!p.chmAuto && (
                  <div className="ds-adv-subpanel">
                    <div className="seg" style={{ marginBottom: 10 }}>
                      {CHM_PRESETS.map((spec) => (
                        <button
                          key={spec.key}
                          type="button"
                          className={activePreset === spec.key ? 'seg-btn active' : 'seg-btn'}
                          disabled={!editable}
                          onClick={() => setDraftChmPreset(spec.key as ChmPreset)}
                          title={`${spec.realHeight}｜救援 ${spec.core} m / 否决 ${spec.veto} m`}
                        >
                          {spec.label}
                        </button>
                      ))}
                    </div>
                    <div className="ds-slider-head">
                      <span className="ds-slider-label">救援线（≥ 判为树）</span>
                      <span className="ds-slider-val mono">{p.chmCore.toFixed(1)} m</span>
                    </div>
                    <input
                      type="range"
                      className="ds-range"
                      min={CHM_CORE_MIN}
                      max={CHM_CORE_MAX}
                      step={CHM_STEP}
                      value={p.chmCore}
                      onChange={(e) => onCore(Number(e.target.value))}
                      aria-label="CHM 救援线（米）"
                      disabled={!editable}
                    />

                    <div className="ds-slider-head" style={{ marginTop: 10 }}>
                      <span className="ds-slider-label">否决线（&lt; 判为非树）</span>
                      <span className="ds-slider-val mono">{p.chmVeto.toFixed(1)} m</span>
                    </div>
                    <input
                      type="range"
                      className="ds-range"
                      min={CHM_MIN_VETO}
                      max={Math.max(CHM_MIN_VETO, p.chmCore - 0.5)}
                      step={CHM_STEP}
                      value={p.chmVeto}
                      onChange={(e) => onVeto(Number(e.target.value))}
                      aria-label="CHM 否决线（米）"
                      disabled={!editable}
                    />

                    {err ? (
                      <div className="ds-err">{err}</div>
                    ) : (
                      <div className="ds-hint">
                        固定阈值：{p.chmCore.toFixed(1)} / {p.chmVeto.toFixed(1)} m，确认并重跑后生效。
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* 2. 空地形状与底层去噪 */}
              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    空地形状与底层去噪
                    <span className="ds-sub">
                      默认 {DEFAULT_MIN_GAP_WIDTH_M.toFixed(1)} m / {DEFAULT_MIN_AREA_SQM} m²
                    </span>
                  </span>
                  <HelpTip text="断颈宽度剪断相邻树冠间窄于该值的叶尖细缝；底层去噪下限滤除极小像素碎斑（区别于「补种口径」中的实时起种门槛）。" />
                </div>
                <div className="ds-slider-head">
                  <span className="ds-slider-label">细缝断颈宽度</span>
                  <span className="ds-slider-val mono">{p.minGapWidthM.toFixed(1)} m</span>
                </div>
                <input
                  type="range"
                  className="ds-range"
                  min={0.4}
                  max={4.0}
                  step={0.1}
                  value={p.minGapWidthM}
                  onChange={(e) => patchDraftDetect({ minGapWidthM: Number(e.target.value) })}
                  aria-label="树冠细缝断颈宽度（米）"
                  disabled={!editable}
                />
                {rp?.minGapWidthM !== undefined && (unlocked || changedVsResult('minGapWidthM')) && (
                  <ResultMark
                    value={`${rp.minGapWidthM.toFixed(1)} m`}
                    changed={changedVsResult('minGapWidthM')}
                  />
                )}

                <div className="ds-slider-head" style={{ marginTop: 10 }}>
                  <span className="ds-slider-label">底层去噪最小面积</span>
                  <span className="ds-slider-val mono">{p.minAreaSqm} m²</span>
                </div>
                <input
                  type="range"
                  className="ds-range"
                  min={5}
                  max={200}
                  step={5}
                  value={p.minAreaSqm}
                  onChange={(e) => patchDraftDetect({ minAreaSqm: Number(e.target.value) })}
                  aria-label="底层最小空地面积（平方米）"
                  disabled={!editable}
                />
                {rp?.minAreaSqm !== undefined && (unlocked || changedVsResult('minAreaSqm')) && (
                  <ResultMark
                    value={`${Math.round(rp.minAreaSqm)} m²`}
                    changed={changedVsResult('minAreaSqm')}
                  />
                )}

                {nonDefaultGeom && (
                  <div className="ds-hint ds-inline-warn">已调整底层形状参数，重新检测后生效。</div>
                )}
              </div>

              {/* 3. 并行进程数 */}
              <div className="ds-row">
                <div className="ds-label-row">
                  <span className="ds-label">
                    并行进程数
                    <span className="ds-inline-muted">仅影响速度</span>
                  </span>
                  <HelpTip
                    up
                    text="控制并行分析瓦片的 Python 进程数。软件默认按本机 CPU 核数推荐；改此项不会让已完成分块失效。"
                  />
                </div>
                <div className="seg">
                  {WORKERS.map((w) => {
                    const overCpu = cpuCores > 0 && w.v > cpuCores
                    return (
                      <button
                        key={w.v}
                        type="button"
                        className={p.workers === w.v ? 'seg-btn active' : 'seg-btn'}
                        disabled={overCpu}
                        onClick={() => patchDraftDetect({ workers: w.v })}
                        title={
                          overCpu
                            ? `本机逻辑核心数为 ${cpuCores}，超过核数只会争抢 CPU 与内存`
                            : w.hint
                        }
                      >
                        {w.label}
                      </button>
                    )
                  })}
                </div>
                <div className="ds-hint">
                  {curWorkers.hint}
                  {workersRecommended ? '（已按本机推荐）' : ''}
                </div>
              </div>

              {/* 4. 自动前置生成 */}
              <div className="ds-row">
                <div className="ds-label-row" style={{ marginBottom: 0 }}>
                  <label className="chk" style={{ marginBottom: 0 }}>
                    <input
                      type="checkbox"
                      checked={p.autoBuildDerived}
                      onChange={(e) => patchDraftDetect({ autoBuildDerived: e.target.checked })}
                    />
                    <span>缺 CHM / 林地边界时自动前置生成（推荐）</span>
                  </label>
                  <HelpTip
                    up
                    text="检测到影像旁存在 dsm.tif 时自动补齐高度图与掩膜后再检测，避免水体/灌木误判；仅明确取消勾选才跳过。"
                  />
                </div>
              </div>
            </>
          )}
        </div>

        {/* ==================== 固定底部操作条 / 放弃确认条 ==================== */}
        {ask ? (
          <div className="ds-ask" role="alertdialog" aria-label="放弃未保存改动确认">
            <b>放弃这 {changes.length} 项未保存的草稿改动？</b>
            <div className="ds-ask-note">点击「放弃并关闭」将还原打开弹窗前的配置，不做任何持久化。</div>
            <ul>
              {changes.map((c) => (
                <li key={c.key}>
                  {c.label}：<span className="mono">{c.from}</span> →{' '}
                  <span className="mono">{c.to}</span>
                  {c.affectsResult ? '（需重新检测生效）' : ''}
                </li>
              ))}
            </ul>
            <div className="ds-actions ds-ask-actions">
              <button
                type="button"
                className="btn ghost"
                onClick={() => {
                  setAsk(false)
                  onClose()
                }}
              >
                放弃并关闭
              </button>
              <div className="ds-actions-right">
                <button type="button" className="btn" onClick={() => setAsk(false)}>
                  返回修改
                </button>
                {onStart || showRerunCta ? (
                  rerunNow && (
                    <button type="button" className="btn primary" onClick={confirmAndRun}>
                      {onStart ? (startLabel ?? '确认并开始检测') : '确认并重新检测'}
                    </button>
                  )
                ) : (
                  <button type="button" className="btn primary" onClick={confirmEdit}>
                    保存并关闭
                  </button>
                )}
              </div>
            </div>
          </div>
        ) : (
          <div className="ds-actions">
            <div className="ds-actions-left">
              <button
                type="button"
                className="btn ghost ds-reset-btn"
                onClick={onReset}
                disabled={!editable}
                title={
                  editable
                    ? '仅在草稿中恢复推荐值，确认前可随时取消'
                    : '检测参数已按当前结果锁定；先点「解锁并重跑…」'
                }
              >
                {t('ds.reset')}
              </button>
              {dirty && (
                <span
                  className="ds-dirty-pill"
                  title={changes.map((c) => `${c.label}: ${c.from} → ${c.to}`).join('\n')}
                >
                  未保存 {changes.length} 项
                </span>
              )}
            </div>
            <div className="ds-actions-right">
              <button type="button" className="btn" onClick={requestClose}>
                取消
              </button>
              {onStart ? (
                <button
                  type="button"
                  className="btn primary cta-highlight"
                  onClick={confirmAndRun}
                >
                  {startLabel ?? '确认并开始检测'}
                </button>
              ) : showRerunCta ? (
                rerunNow && (
                  <button
                    type="button"
                    className="btn primary cta-highlight"
                    onClick={confirmAndRun}
                  >
                    确认并重新检测
                  </button>
                )
              ) : (
                <button
                  type="button"
                  className="btn primary"
                  disabled={!dirty}
                  onClick={confirmEdit}
                  title={dirty ? '应用全部草稿修改并关闭' : '当前无未保存修改'}
                >
                  确认
                </button>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
