import { useEffect, useRef, useState } from 'react'
import {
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
  CHM_DEFAULT,
  CHM_MIN_VETO,
  CHM_PRESETS,
  CHM_STEP,
  chmError,
  clampChm,
  isDefaultChm,
  matchPreset,
  presetByKey,
} from '../lib/chm'
import type { ChmPreset } from '../lib/chm'
import {
  DENSITY_PRESETS,
  MAX_TARGET_DENSITY,
  MIN_TARGET_DENSITY,
  MIN_TREES_PRESETS,
  formatHa,
  singleTreeAreaSqm,
  sqmToHa,
  thresholdDensityOf,
} from '../lib/estimate'
import { detectParamDrift, driftSignature, type DriftKey } from '../lib/paramDrift'

const WORKERS = [
  { v: 1, label: '1', hint: '串行，最稳但最慢' },
  { v: 2, label: '2', hint: '低配机器推荐' },
  { v: 4, label: '4', hint: '默认，8 核机器约 2.4×' },
  { v: 6, label: '6', hint: '最快，内存要 8 GB 以上' },
]

/**
 * 参数项右侧的 `?` 说明徽章：悬停或键盘聚焦显示精炼说明，避免表单被多行说明文字撑成文档。
 */
function HelpTip({ text }: { text: string }) {
  return (
    <span className="ds-tip-wrap">
      <button
        type="button"
        className="ds-tip-btn"
        aria-label={text}
        title={text}
      >
        ?
      </button>
      <span className="ds-tip-pop" role="tooltip">
        {text}
      </span>
    </span>
  )
}

/**
 * 每项参数「改了什么时候生效」的小标签（2026-12-02 用户建议）。
 *
 * 用户最常混的是：哪些改了要重新检测、哪些立刻生效。分组标题说了一次还不够 ——
 * 滚到窗口中间时分组标题已经看不见了，所以每一项自己再带一个。
 */
const EFFECT_TAG = {
  rerun: { text: '需重跑', title: '只影响检测：改了要重新检测才生效，当前结果不变' },
  instant: { text: '即时', title: '改了立刻生效（地图、复核、放样、导出），结果文件不动' },
  both: { text: '两边都用', title: '口径部分立刻生效；检测部分要重新检测才生效' },
  none: { text: '不影响结果', title: '只影响检测速度，不影响检测结果' },
} as const

function EffectTag({ kind }: { kind: keyof typeof EFFECT_TAG }) {
  const t = EFFECT_TAG[kind]
  return (
    <span className={`ds-effect ds-effect-${kind}`} title={t.title}>
      {t.text}
    </span>
  )
}

/**
 * 「本次结果用的值」标记：有结果时，检测参数旁边写着当前结果实际是按什么检测的；
 * 改过之后变成橙色「待重新检测」—— 不锁输入框（参数窗也是给下一个任务备参数的入口），
 * 但让人一眼看出地图上的结果和这里的数字对不上。
 */
function ResultMark({ value, changed }: { value: string; changed: boolean }) {
  return (
    <span
      className={changed ? 'ds-result-mark changed' : 'ds-result-mark'}
      title={
        changed
          ? '这项改过了：地图上的结果仍是按「本次结果」的值检测的，重新检测后才按新值'
          : '当前地图上的结果就是按这个值检测的'
      }
    >
      本次结果 {value}
      {changed ? ' · 待重新检测' : ''}
    </span>
  )
}

/**
 * 检测参数（齿轮按钮弹出）。
 *
 * 只暴露**会改变结果或耗时**的开关，其余 40 多个算法参数一律不给 ——
 * 用户调不动的旋钮不如不给。
 *
 * 林龄档位对应缺陷台账 P1-3：CHM 阈值原本硬编码 5.2 / 1.2，只在单一成熟园区
 * 用 5 个真值点标定过。换到幼龄林会大面积误判，而自动标定需要标注验证集
 * （当前 0 个）—— 所以先给现场一个可调的旋钮。
 */
export default function DetectSettings({
  onClose,
  onStart,
  startLabel,
  contextNote,
  resultAware = false,
  onRerun,
}: {
  onClose: () => void
  /**
   * 从「开始检测」/ 步进器第 ③ 步 / 任务中心入队进入时传入：底部出现「开始检测」按钮。
   * 不传就是纯编辑模式（从「⋯ 更多 → 检测参数」进来），点 ✕ / 「关闭」即可关掉。
   *
   * 由谁决定传不传：App 的 `settingsIntent`（见 `openSettings` / `closeSettings`）。
   * 关窗时 App 会把它复位成 `'edit'`，所以"这次带不带主按钮"不会漏到下一次。
   */
  onStart?: () => void
  /** 主确认按钮文案（例如任务中心的「按此参数加入队列」） */
  startLabel?: string
  /** 顶部运行上下文说明条（例如「本次将跑整幅影像」或「即将加入队列：3 个任务」） */
  contextNote?: string
  /**
   * 工作区里打开（有当前结果）时传 true：检测参数旁标「本次结果用的值」，
   * 关窗时若这次改了检测参数、与结果不一致，就问一次要不要重新检测。
   * 任务中心里打开（给队列备参数）不传 —— 那里没有「当前结果」可比。
   */
  resultAware?: boolean
  /** 关窗提示里的「现在重新检测」 */
  onRerun?: () => void
}) {
  const p = useAppStore((s) => s.detectParams)
  const setParam = useAppStore((s) => s.setDetectParam)
  const setChmPreset = useAppStore((s) => s.setChmPreset)
  const resetDetectParams = useAppStore((s) => s.resetDetectParams)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const setMinPlantTrees = useAppStore((s) => s.setMinPlantTrees)
  const setMinPlantAreaHa = useAppStore((s) => s.setMinPlantAreaHa)
  const pushLog = useAppStore((s) => s.pushLog)
  const roi = useAppStore((s) => s.roi)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const thresholdBasis = useAppStore((s) => s.thresholdBasis)
  const setThresholdBasis = useAppStore((s) => s.setThresholdBasis)
  const resultParams = useAppStore((s) => s.resultParams)
  const gapCount = useAppStore((s) => s.gaps.length)
  const revertToResult = useAppStore((s) => s.revertDetectParamsToResult)
  const { t } = useI18n()

  // —— 与当前结果的参数对照（只在工作区、且确有结果时）——
  const rp = resultAware && gapCount > 0 ? resultParams : null
  const drift = detectParamDrift(rp, p)
  const changed = (k: DriftKey): boolean => drift.some((d) => d.key === k)
  // 任务内锁定（2026-12-03 用户决定）：有结果时「检测参数 = 这份结果用的参数」，01 / 02 组控件置灰。
  // 目标密度、放样策略也锁：它们改了以后口径那一半立刻生效、检测那一半还是旧的，交付会对不上。
  // 要换只能点「改参数并重新检测」，改完必须重跑或撤回。从「开始检测」进来本来就要跑，直接可改。
  // 任务中心里给队列备参数的窗口不传 resultAware，不锁（每个任务可以有自己的参数）。
  const locked = rp !== null
  const [unlocked, setUnlocked] = useState(!!onStart)
  const editable = !locked || unlocked
  // 打开窗口那一刻的漂移签名：关窗时只有「这次又改了」才问，旧漂移不反复打扰
  const openSig = useRef(driftSignature(drift))
  const [ask, setAsk] = useState(false)
  const requestClose = (): void => {
    if (locked && drift.length > 0 && driftSignature(drift) !== openSig.current) {
      setAsk(true)
      return
    }
    onClose()
  }
  /** 撤回改动并重新上锁（从「开始检测」进来的窗口保持可改） */
  const revertAndLock = (): void => {
    revertToResult('user')
    openSig.current = ''
    if (!onStart) setUnlocked(false)
  }
  /** 确认条 / 底栏上的「重新检测」：从「开始检测」进来用 onStart，从「更多」进来用 onRerun */
  const rerunNow = onStart ?? onRerun

  // —— 起种门槛换算依据（检测格网 / 目标密度）——
  const thr = thresholdDensityOf(thresholdBasis, plantingGrid, p.targetDensity)
  const gridDensity = thr.gridDensity
  const gridGapPct =
    gridDensity !== null ? (Math.abs(gridDensity - p.targetDensity) / p.targetDensity) * 100 : 0

  const [densityText, setDensityText] = useState(() => String(p.targetDensity))
  const [treesText, setTreesText] = useState(() => String(minPlantTrees))
  const [haText, setHaText] = useState(() =>
    minPlantAreaSqm > 0 ? sqmToHa(minPlantAreaSqm).toFixed(3) : '0',
  )

  useEffect(() => {
    setDensityText(String(p.targetDensity))
  }, [p.targetDensity])

  useEffect(() => {
    setTreesText(String(minPlantTrees))
  }, [minPlantTrees])

  useEffect(() => {
    setHaText(minPlantAreaSqm > 0 ? sqmToHa(minPlantAreaSqm).toFixed(3) : '0')
  }, [minPlantAreaSqm])

  /**
   * 「已恢复推荐值」的轻量反馈。
   *
   * 刻意**不弹确认框**：参数随时能再改回去，多一次确认只是烦。
   * 也刻意**不新造 toast 组件**：这里只需要一句 2 秒后自己消失的小字，
   * 顺便往状态栏日志里记一条（那条日志是持久的，事后能查）。
   */
  const [flash, setFlash] = useState(false)
  const flashTimer = useRef<number | null>(null)
  const dialogRef = useRef<HTMLDivElement>(null)
  // Esc：确认条打开时先收起确认条（回到编辑），否则走带检查的关窗
  useEscapeClose(ask ? () => setAsk(false) : requestClose, true)
  useFocusTrap(dialogRef, true)

  /** 清掉待触发的定时器（重复点击 / 卸载时必须清，否则会对已卸载组件 setState） */
  const clearFlashTimer = (): void => {
    if (flashTimer.current !== null) {
      window.clearTimeout(flashTimer.current)
      flashTimer.current = null
    }
  }

  useEffect(() => clearFlashTimer, [])

  const onReset = (): void => {
    resetDetectParams()
    // 日志里留一条：参数直接改变判定结果，事后要能查"什么时候恢复过"
    pushLog('检测参数已恢复推荐值')
    setFlash(true)
    clearFlashTimer()
    flashTimer.current = window.setTimeout(() => {
      setFlash(false)
      flashTimer.current = null
    }, 2000)
  }

  const curWorkers = WORKERS.find((w) => w.v === p.workers) ?? WORKERS[2]
  const perTreeSqm = singleTreeAreaSqm(p.targetDensity)
  const perTreeHa = perTreeSqm / 10000
  /** 当前档位就是这台电脑的推荐档 → hint 里点明"已经帮你选好了" */
  const workersRecommended = p.workers === recommendWorkers()

  const onDensityInput = (raw: string) => {
    setDensityText(raw)
    const v = Number(raw.trim())
    if (Number.isFinite(v) && v >= MIN_TARGET_DENSITY && v <= MAX_TARGET_DENSITY) {
      setParam({ targetDensity: v })
    }
  }

  const onTreesInput = (raw: string) => {
    setTreesText(raw)
    const t = raw.trim()
    if (t === '') return
    const v = Number(t)
    if (Number.isFinite(v) && v >= 0) setMinPlantTrees(v)
  }

  const onHaInput = (raw: string) => {
    setHaText(raw)
    const t = raw.trim()
    if (t === '') return
    const v = Number(t)
    if (Number.isFinite(v) && v >= 0) setMinPlantAreaHa(v)
  }

  const activePreset = matchPreset(p.chmCore, p.chmVeto)
  const activeSpec = presetByKey(activePreset)
  const err = chmError(p.chmCore, p.chmVeto)
  const nonDefault = !isDefaultChm(p.chmCore, p.chmVeto)
  const nonDefaultGeom =
    Math.abs(p.minGapWidthM - DEFAULT_MIN_GAP_WIDTH_M) > 1e-6 ||
    Math.abs(p.minAreaSqm - DEFAULT_MIN_AREA_SQM) > 1e-6
  const nonDefaultWorkers = p.workers !== recommendWorkers()
  const cpuCores =
    typeof navigator !== 'undefined' && navigator.hardwareConcurrency
      ? navigator.hardwareConcurrency
      : 0

  /** 拖救援线：以它为准，否决线让步（否则滑块会被"粘住"，手感很差） */
  const onCore = (v: number) => {
    const r = clampChm(v, p.chmVeto, 'core')
    setParam({ chmCore: r.core, chmVeto: r.veto, chmPreset: matchPreset(r.core, r.veto) })
  }
  /** 拖否决线：以它为准，救援线让步 */
  const onVeto = (v: number) => {
    const r = clampChm(p.chmCore, v, 'veto')
    setParam({ chmCore: r.core, chmVeto: r.veto, chmPreset: matchPreset(r.core, r.veto) })
  }

  return (
    /* 遮罩：参数窗是**模态**，不是挂在工具栏下沿的弹出层。
       以前它 position:absolute + 无高度上限，内容一长就把整页撑出滚动条 ——
       于是滚轮滚的是整个界面，而不是窗内（2026-10-24 用户反馈）。
       改成 fixed 遮罩 + 居中 + 窗内自滚（见 ark.css 的 .ds-mask / .detect-settings）。 */
    <div
      className="ds-mask"
      onMouseDown={(e) => {
        // 点遮罩 = 关闭（与其它弹窗一致；窗内点击不会冒泡到这里）
        if (e.target === e.currentTarget) requestClose()
      }}
    >
      <div
        ref={dialogRef}
        className="detect-settings"
        role="dialog"
        aria-modal="true"
        aria-label="检测参数"
      >
      <div className="ds-head">
        <b>{t('ds.title')}</b>
        <button
          type="button"
          className="btn tiny"
          onClick={requestClose}
          title={t('ds.close')}
          aria-label={t('ds.close')}
        >
          ✕
        </button>
      </div>

      {/* 恢复后的轻量反馈：2 秒后自己消失，不打断操作 */}
      {flash && (
        <div className="ds-flash" role="status" aria-live="polite">
          {t('ds.resetDone')}
        </div>
      )}

      {/* 顶部 MD3 Tonal 摘要卡片：一眼确认 4 项核心生效参数（密度 / 排坑模式 / CHM / 起种门槛） */}
      <div className="ds-summary-chips" title="参数即时持久化；此栏展示当前生效的配置">
        <div className="ds-chip">
          <span className="ds-chip-k">目标密度</span>
          <b className="mono">
            {p.targetDensity} 株/ha
            {gridDensity !== null && <span className="ds-chip-sub"> · 格网 {gridDensity}</span>}
          </b>
        </div>
        <div className="ds-chip">
          <span className="ds-chip-k">排坑模式</span>
          <b>{p.allowOffRow ? '允许离行(≤2.2m)' : '严格对行'}</b>
        </div>
        <div className="ds-chip">
          <span className="ds-chip-k">林龄 CHM</span>
          <b className="mono">{p.chmCore.toFixed(1)}/{p.chmVeto.toFixed(1)} m</b>
        </div>
        <div className="ds-chip">
          <span className="ds-chip-k">起种门槛</span>
          <b className="mono">
            {minPlantAreaSqm > 0
              ? `≥${minPlantTrees} 株 (${Math.round(minPlantAreaSqm)} m²)`
              : '不限'}
          </b>
        </div>
      </div>
      {contextNote && (
        <div className="ds-context-note" role="status">
          <span className="mono">{p.workers} 进程</span> · {contextNote}
        </div>
      )}
      {/* 任务内锁定提示：说清楚为什么灰、怎么改 */}
      {locked && !unlocked && (
        <div className="ds-lock-bar" role="note">
          <span>
            🔒 检测参数已按当前结果锁定：下面 01、02 组的值就是这份结果检测时用的。
            目标密度、放样策略也一起锁——改了它们，口径会立刻变、检测结果却还是旧的，交付会对不上。
            要换参数，只能重新检测。
          </span>
          <button
            type="button"
            className="btn tiny"
            onClick={() => setUnlocked(true)}
            title="解锁 01、02 组；改完必须重新检测，或撤回"
          >
            改参数并重新检测…
          </button>
        </div>
      )}
      {locked && unlocked && !onStart && (
        <div className="ds-lock-bar unlocked" role="note">
          <span>
            🔓 正在修改检测参数：改完点下方「按新参数重新检测」；不想改了点「撤回改动」。
            改动不会留到重新检测之外。
          </span>
        </div>
      )}
      {/* 漂移提示放在分组之上：目标密度 / 放样策略在 02 组，CHM 等在 01 组，一条总览两组 */}
      {rp && drift.length > 0 && (
        <div className="ds-drift-bar" role="status">
          <span>
            已改 {drift.length} 项，地图上的结果仍按旧值：
            {drift.map((d) => `${d.label} ${d.result} → ${d.current}`).join('；')}
          </span>
          <button
            type="button"
            className="btn tiny ghost"
            onClick={revertAndLock}
            title="把检测参数改回当前结果实际用的值"
          >
            撤回改动
          </button>
        </div>
      )}

      {/* ==================== 分组 01：检测判定参数 ==================== */}
      <div className="ds-section-head">
        <span className="ds-section-tag">01 · 检测判定参数</span>
        <span className="ds-section-sub">
          只影响检测，改了要重新检测才生效
          {rp &&
            (drift.some((d) => d.effect === 'rerun')
              ? ' · 有改动未生效'
              : ' · 与当前结果一致')}
        </span>
      </div>

      {/* ---------- 林龄档位 ---------- */}
      <div className="ds-row ds-row-first">
        <div className="ds-label-row">
          <span className="ds-label">
            林龄档位 <EffectTag kind="rerun" />
            <span className="ds-sub">决定多高才算树</span>
          </span>
          <HelpTip text="决定冠层高度模型（CHM）判定树与非树的高度阈值。不确定就保持「成熟林」；换到中龄或幼龄园区时切换。" />
        </div>
        <div className="seg">
          {CHM_PRESETS.map((spec) => (
            <button
              key={spec.key}
              type="button"
              className={activePreset === spec.key ? 'seg-btn active' : 'seg-btn'}
              disabled={!editable}
              onClick={() => setChmPreset(spec.key as ChmPreset)}
              title={`${spec.realHeight}｜救援 ${spec.core} m / 否决 ${spec.veto} m`}
            >
              {spec.label}
            </button>
          ))}
        </div>
        <div className="ds-hint">
          {activeSpec
            ? `${activeSpec.realHeight} · ${activeSpec.hint}`
            : `自定义：救援 ${p.chmCore.toFixed(1)} m / 否决 ${p.chmVeto.toFixed(1)} m`}
        </div>
        {rp?.chmCore !== undefined && rp.chmVeto !== undefined && (unlocked || changed('chm')) && (
          <ResultMark
            value={`${rp.chmCore.toFixed(1)} / ${rp.chmVeto.toFixed(1)} m`}
            changed={changed('chm')}
          />
        )}
      </div>

      <div className="ds-row">
        <div className="ds-label-row">
          <label className="chk" style={{ marginBottom: 0 }}>
            <input
              type="checkbox"
              checked={p.useRoi}
              disabled={!roi}
              onChange={(e) => setParam({ useRoi: e.target.checked })}
            />
            <span>只检测圈选范围</span>
          </label>
          <EffectTag kind="rerun" />
          <HelpTip text="开启后仅分析第二步圈选多边形内的瓦片，大幅缩短耗时（约 350 秒 → 195 秒）。未圈选时先点「② 圈选范围」。" />
        </div>
        <div className="ds-hint">
          {roi ? '已划定圈选范围：开启后只处理圈内区域' : '尚未圈选，当前将分析整幅影像'}
        </div>
      </div>

      {/* ---------- 高级参数：CHM 双滑块微调 + 底层细缝断颈/去噪下限 + 并行进程数（非默认时自动展开） ---------- */}
      {/* ---------- 高级参数手风琴：带旋转箭头 + 单行紧凑摘要 ---------- */}
      <details className="ds-advanced" open={nonDefault || nonDefaultGeom || nonDefaultWorkers || !!err}>
        <summary className="ds-adv-summary">
          <span className="ds-adv-title">
            <span className="ds-adv-chevron" aria-hidden>▸</span>
            <span>高级参数（CHM · 形状 · 进程 · 自动前处理）</span>
          </span>
          <span className="ds-adv-meta mono">
            {p.chmCore.toFixed(1)}/{p.chmVeto.toFixed(1)}m · {p.minGapWidthM.toFixed(1)}m/{p.minAreaSqm}m² · {p.workers}进程
          </span>
        </summary>

        <div className="ds-row">
          <div className="ds-label-row">
            <span className="ds-slider-label">
              CHM 阈值微调 <EffectTag kind="rerun" />
              <span className="ds-sub">默认 {CHM_DEFAULT.core.toFixed(1)} / {CHM_DEFAULT.veto.toFixed(1)} m</span>
            </span>
            <HelpTip text="救援线（≥此高度判为树）与否决线（<此高度判为非树）。不确定就保持 5.2 / 1.2 m；改动会让旧分块缓存失效需重跑。" />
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

          {err && <div className="ds-err">{err}</div>}
          {nonDefault && !err && (
            <div className="ds-note">
              已自定义 CHM 阈值，重新检测后生效（旧分块缓存不复用）。
            </div>
          )}
        </div>

        <div className="ds-row">
          <div className="ds-label-row">
            <span className="ds-slider-label">
              空地形状与底层去噪 <EffectTag kind="rerun" />
              <span className="ds-sub">默认 {DEFAULT_MIN_GAP_WIDTH_M.toFixed(1)} m / {DEFAULT_MIN_AREA_SQM} m²</span>
            </span>
            <HelpTip text="断颈宽度剪断相邻树冠间窄于该值的叶尖细缝；底层去噪下限滤除极小像素碎斑（区别于下方实时起种门槛）。" />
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
            onChange={(e) => setParam({ minGapWidthM: Number(e.target.value) })}
            aria-label="树冠细缝断颈宽度（米）"
            disabled={!editable}
          />
          {rp?.minGapWidthM !== undefined && (unlocked || changed('minGapWidthM')) && (
            <ResultMark value={`${rp.minGapWidthM.toFixed(1)} m`} changed={changed('minGapWidthM')} />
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
            onChange={(e) => setParam({ minAreaSqm: Number(e.target.value) })}
            aria-label="底层最小空地面积（平方米）"
            disabled={!editable}
          />
          {rp?.minAreaSqm !== undefined && (unlocked || changed('minAreaSqm')) && (
            <ResultMark value={`${Math.round(rp.minAreaSqm)} m²`} changed={changed('minAreaSqm')} />
          )}

          {nonDefaultGeom && (
            <div className="ds-note">
              已调整底层形状参数，重新检测后生效。
            </div>
          )}
        </div>

        <div className="ds-row">
          <div className="ds-label-row">
            <span className="ds-label" style={{ marginBottom: 0 }}>
              并行进程数 <EffectTag kind="none" />
            </span>
            <HelpTip text="控制并行分析瓦片的 Python 进程数。软件默认按本机 CPU 核数推荐；改此项不会让已完成分块失效。" />
          </div>
          <div className="seg" style={{ marginTop: 8 }}>
            {WORKERS.map((w) => {
              const overCpu = cpuCores > 0 && w.v > cpuCores
              return (
                <button
                  key={w.v}
                  type="button"
                  className={p.workers === w.v ? 'seg-btn active' : 'seg-btn'}
                  disabled={overCpu}
                  onClick={() => setParam({ workers: w.v })}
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

        <div className="ds-row">
          <div className="ds-label-row">
            <label className="chk" style={{ marginBottom: 0 }}>
              <input
                type="checkbox"
                checked={p.autoBuildDerived}
                onChange={(e) => setParam({ autoBuildDerived: e.target.checked })}
              />
              <span>缺 CHM / 林地边界时自动前置生成（推荐）</span>
            </label>
            <EffectTag kind="rerun" />
            <HelpTip text="检测到影像旁存在 dsm.tif 时自动补齐高度图与掩膜后再检测，避免水体/灌木误判；仅明确取消勾选才跳过。" />
          </div>
        </div>
      </details>

      {/* ==================== 分组 02：园区设定（两边都用）====================
          2026-12-02 用户建议：目标密度、放样策略既影响检测又影响口径，
          原来放在「口径 · 即时生效」组里，让人以为改了不用重跑。单列一组，标清两边各管什么。 */}
      <div className="ds-section-head">
        <span className="ds-section-tag">02 · 园区设定</span>
        <span className="ds-section-sub">两边都用：口径部分即时，检测部分下次检测生效</span>
      </div>

      <div className="ds-row ds-row-first">
        <div className="ds-label-row">
          <span className="ds-label">
            目标密度 <EffectTag kind="both" />
            <span className="ds-sub">设计株数 50~300 株/ha</span>
          </span>
          <HelpTip text="每公顷设计种植株数（默认 150）。检测时：决定格网株距的搜索范围（约 ±15%）并做密度核对 —— 重新检测才生效。口径里：没有检测格网、或你在下方选了「按目标密度换算」时，用它把起种株数换算成面积；有格网时起种门槛默认按格网实测密度换算。与实测差得不多时不必重跑。" />
        </div>
        <div className="ds-inline-group">
          <div className="seg">
            {DENSITY_PRESETS.map((d) => (
              <button
                key={d.value}
                type="button"
                className={Math.abs(p.targetDensity - d.value) < 0.05 ? 'seg-btn active' : 'seg-btn'}
                disabled={!editable}
                onClick={() => setParam({ targetDensity: d.value })}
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
        </div>
        {gridDensity !== null ? (
          <div className={gridGapPct > 5 ? 'ds-grid-density warn' : 'ds-grid-density'}>
            检测格网实测 <b className="mono">{gridDensity} 株/ha</b>
            {plantingGrid?.plant_pitch_m ? (
              <span className="mono">
                （株距 {plantingGrid.plant_pitch_m.toFixed(2)} m · 行距 {plantingGrid.row_pitch_m.toFixed(2)} m）
              </span>
            ) : null}
            {gridGapPct > 5
              ? ` · 与目标密度差 ${gridGapPct.toFixed(1)}%：放样与起种株数按实测格网走，目标密度只作检测时的搜索先验`
              : ' · 与目标密度基本一致'}
          </div>
        ) : (
          <div className="ds-hint">还没有检测格网（载入检测结果后显示实测密度）</div>
        )}
        {rp?.targetDensity !== undefined && (unlocked || changed('targetDensity')) && (
          <ResultMark value={`${rp.targetDensity} 株/ha`} changed={changed('targetDensity')} />
        )}
      </div>

      {/* ---------- 放样树行策略（N2：2 选 1）---------- */}
      <div className="ds-row">
        <div className="ds-label-row">
          <span className="ds-label">
            放样树行策略（2 选 1） <EffectTag kind="both" />
            <span className="ds-sub">决定能否偏离种植行找空档</span>
          </span>
          <HelpTip text="油棕按种植行机械管护。选「严格对行」仅按原始种植格点排坑（0 m 偏离树行，推荐）；选「允许脱离树行」则在 2.2 m 内向空腔弹性吸附补点，增加株数但会偏离种植行。导出时正格点与吸附点分开标注。放样点即刻按新策略重算；检测时它还决定「连片空地一个点都放不下就降为林间空隙」，这部分要重新检测才生效。" />
        </div>
        <div className="seg">
          <button
            type="button"
            className={!p.allowOffRow ? 'seg-btn active' : 'seg-btn'}
            disabled={!editable}
            onClick={() => setParam({ allowOffRow: false })}
            title="严格对齐原始种植格网，不做偏离树行的弹性吸附（推荐）"
          >
            严格对行（推荐 · 不离行）
          </button>
          <button
            type="button"
            className={p.allowOffRow ? 'seg-btn active' : 'seg-btn'}
            disabled={!editable}
            onClick={() => setParam({ allowOffRow: true })}
            title="允许在 2.2 m 内往空腔挪位补种，提高总数但会偏离原有种植行"
          >
            允许脱离树行（≤2.2 m）
          </button>
        </div>
        <div className="ds-hint">
          {p.allowOffRow
            ? '允许脱离树行（≤2.2 m）：边缘空腔也能补点，总数更多；交付清单会标 source=snap 供人工区分。'
            : '严格对行（0 m 偏离）：全部落点都在理论种植行上，方便拉线机械管护与精确采购。'}
        </div>
        {rp?.allowOffRow !== undefined && (unlocked || changed('allowOffRow')) && (
          <ResultMark value={rp.allowOffRow ? '允许离行' : '严格对行'} changed={changed('allowOffRow')} />
        )}
      </div>

      {/* ==================== 分组 03：复核与放样口径（即时）==================== */}
      <div className="ds-section-head">
        <span className="ds-section-tag">03 · 复核与放样口径</span>
        <span className="ds-section-sub">即时生效，结果文件不动</span>
      </div>

      <div className="ds-row ds-row-first">
        <div className="ds-label-row">
          <span className="ds-label">
            最小起种门槛 <EffectTag kind="instant" />
            <span className="ds-sub">过滤零星小块</span>
          </span>
          <HelpTip text="两道判据都满足才算达标：面积 ≥ N 株对应的面积，且按检测格网实排 ≥ N 株（「不确定」类只看面积）。面积换算默认按检测格网实测密度，与实排同一口径；可在下方切回按目标密度。只隐藏不删除，可随时调回「不限」。" />
        </div>
        <div className="seg">
          {MIN_TREES_PRESETS.map((tr) => {
            const active =
              tr.value === 1
                ? minPlantAreaSqm <= 0
                : minPlantAreaSqm > 0 && minPlantTrees === tr.value
            return (
              <button
                key={tr.value}
                type="button"
                className={active ? 'seg-btn active' : 'seg-btn'}
                onClick={() => setMinPlantTrees(tr.value)}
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
              onBlur={() => setTreesText(String(minPlantTrees))}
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
                setHaText(minPlantAreaSqm > 0 ? sqmToHa(minPlantAreaSqm).toFixed(3) : '0')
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
              className={thresholdBasis === 'grid' ? 'seg-btn active' : 'seg-btn'}
              onClick={() => setThresholdBasis('grid')}
              title="按检测格网实测密度换算（推荐）：与「格网上实排 ≥ N 株」同一口径"
            >
              检测格网{gridDensity !== null ? ` ${gridDensity}` : '（暂无）'}
            </button>
            <button
              type="button"
              className={thresholdBasis === 'design' ? 'seg-btn active' : 'seg-btn'}
              onClick={() => setThresholdBasis('design')}
              title="按你填的目标密度换算（旧口径）"
            >
              目标密度 {p.targetDensity}
            </button>
          </div>
        </div>
        <div className="ds-hint">
          {minPlantAreaSqm > 0
            ? `当前过滤阈值：≥ ${minPlantTrees} 株（${formatHa(minPlantAreaSqm)} / ${Math.round(minPlantAreaSqm).toLocaleString()} m²，按${thr.basis === 'grid' ? '检测格网' : '目标密度'} ${thr.density} 株/ha 换算）`
            : '当前不限（含单株空缺）：全部可补种空地均参与复核与放样'}
          {thresholdBasis === 'grid' && gridDensity === null && minPlantAreaSqm > 0
            ? '；还没有检测格网，暂按目标密度换算'
            : ''}
        </div>
      </div>

      <div className="ds-foot">
        {locked
          ? '01、02 组随当前结果锁定，改了必须重新检测；03 组改了立刻生效，结果文件不动。'
          : '改动会记住：01 组在下次检测生效，02 组的口径部分与 03 组立刻生效。'}
        {onStart ? '点下方按钮按当前参数开始检测。' : ''}
      </div>

      {ask ? (
        <div className="ds-ask" role="alertdialog" aria-label="检测参数已改">
          <b>这些检测参数改了，但地图上的结果还是按旧值检测的</b>
          <div className="ds-ask-note">本任务的检测参数要和结果保持一致：重新检测，或撤回改动。</div>
          <ul>
            {drift.map((d) => (
              <li key={d.key}>
                {d.label}：本次结果 <span className="mono">{d.result}</span> → 现在{' '}
                <span className="mono">{d.current}</span>
                {d.effect === 'partial' ? '（口径和检测两边都用）' : ''}
              </li>
            ))}
          </ul>
          <div className="ds-ask-note">
            冻结基线 / 验证集所在的结果不要重跑（会让样本编号失效），这种情况请撤回。
          </div>
          <div className="ds-actions ds-ask-actions">
            <button
              type="button"
              className="btn ghost"
              onClick={() => {
                revertToResult('user')
                onClose()
              }}
              title="把检测参数改回当前结果实际用的值，然后关窗"
            >
              撤回改动并关闭
            </button>
            <div className="ds-actions-right">
              <button type="button" className="btn" onClick={() => setAsk(false)}>
                返回修改
              </button>
              {rerunNow && (
                <button type="button" className="btn primary" onClick={rerunNow}>
                  {onStart ? (startLabel ?? t('ds.start')) : '按新参数重新检测'}
                </button>
              )}
            </div>
          </div>
        </div>
      ) : (
      <div className="ds-actions">
        <button
          type="button"
          className="btn ghost ds-reset-btn"
          onClick={onReset}
          disabled={!editable}
          title={
            editable
              ? '把全部参数恢复成软件为当前电脑推荐的值'
              : '检测参数已按当前结果锁定；先点「改参数并重新检测…」'
          }
        >
          {t('ds.reset')}
        </button>
        <div className="ds-actions-right">
          {onStart ? (
            <>
              <button type="button" className="btn" onClick={requestClose}>
                {t('ds.close')}
              </button>
              <button type="button" className="btn primary cta-highlight" onClick={onStart}>
                {startLabel ?? t('ds.start')}
              </button>
            </>
          ) : locked && unlocked && drift.length > 0 ? (
            <>
              <button type="button" className="btn" onClick={revertAndLock}>
                撤回改动
              </button>
              {onRerun && (
                <button type="button" className="btn primary cta-highlight" onClick={onRerun}>
                  按新参数重新检测
                </button>
              )}
            </>
          ) : (
            <button type="button" className="btn primary" onClick={requestClose}>
              完成
            </button>
          )}
        </div>
      </div>
      )}
      </div>
    </div>
  )
}
