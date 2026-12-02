import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { RESTORE_LABEL, useAppStore } from '../store/useAppStore'
import { CLASS_KEY_ORDER, CLASS_STYLES } from '../lib/classes'
import {
  REVIEW_KIND_LABEL,
  buildReviewPool,
  filterReviewGaps,
  findNextNearestUnreviewed,
  isUnreviewed,
  distanceM,
  reviewCounts,
  type ReviewKind,
} from '../lib/selection'
import { centroid } from '../lib/geometry'
import { formatArea, formatAreaWithAlt, formatHa, formatM2 } from '../lib/estimate'
import { baselineDirOf, getStatus, isTauri, pickFile, readTextFile, saveTextFile } from '../api/backend'
import { basenameOf } from '../lib/tasks'
import type { GapClass } from '../types'
import { useI18n } from '../lib/useI18n'
import { shouldIgnoreHotkey } from '../lib/hotkeys'
import {
  DEFAULT_SEED,
  GT_LABEL_META,
  buildValidationSample,
  canConfirm,
  evaluate,
  nextUnlabeled,
  parseExamSample,
  type GtLabel,
  type GtSample,
} from '../lib/validation'

const KINDS: ReviewKind[] = ['all', 'pending', 'edited', 'manual']
const AREAS_M2 = [
  { v: 0, label: '不限' },
  { v: 100, label: '≥100' },
  { v: 500, label: '≥500' },
  { v: 1000, label: '≥1000' },
]
const AREAS_HA = [
  { v: 0, label: '不限' },
  { v: 100, label: '≥0.01' },
  { v: 500, label: '≥0.05' },
  { v: 1000, label: '≥0.10' },
]
/**
 * 专业模式类别按钮上的短名（全名在悬停提示里）。
 * 右栏窄的时候（约 230 px）3 列按钮每格只有 ~65 px，"办公生活区"这类全名会被截成"办…"，
 * 2 列 / 1 列又会把清单挤出屏幕 —— 所以固定 3×3、用 2~3 字的短名。
 */
const PRO_SHORT_LABEL: Partial<Record<GapClass, string>> = {
  vacant_slot: '株位',
  open_patch: '连片',
  manual_add: '新增',
  uncertain: '不确定',
  alley_gap: '林隙',
  road: '道路',
  water: '水体',
  office: '办公',
  undeveloped: '非种植',
}

/** 一次最多渲染多少行 —— 1,726 行全渲染会让面板滚动明显卡顿 */
const MAX_ROWS = 200

/** 复核清单的两种模式 */
type Mode = 'review' | 'validation'

/**
 * 复核清单。
 *
 * 核心思路是**二八定律**：按面积降序，先清大的。
 * 前 30 个大斑块通常占 80% 的争议面积 —— 从大到小过一遍，比随机点效率高一个量级。
 *
 * 点击任意一行 → 自动打开该类别 → 选中 → 地图飞过去。
 * 「待复核」类默认是隐藏的，所以**必须先 ensureVisible**，否则飞过去也看不见。
 *
 * ## 两种模式
 *
 * | 模式 | 干什么 | 数据 |
 * |---|---|---|
 * | **复核** | 改进这一批结果（删误报、改错判） | 改 `gaps` |
 * | **验证集** | 给 150 块打**地面真值**，用来考核算法 | 只写 `validation.records`，**不动 `gaps`** |
 *
 * 两者必须分开：验证集记的是"真相"，复核改的是"结果"。
 * 如果打标时顺手把 `class` 改了，就变成"用改过的结果考核算法"——自己给自己打分。
 */
interface Props {
  /** 当前视图：清单（改结果）还是验证集（标真值）。由右面板的 tab 决定 */
  mode: Mode
}

export default function ReviewList({ mode }: Props) {
  const gaps = useAppStore((s) => s.gaps)
  const meta = useAppStore((s) => s.meta)
  const visibleClasses = useAppStore((s) => s.visibleClasses)
  const focusGap = useAppStore((s) => s.focusGap)
  const ensureVisible = useAppStore((s) => s.ensureVisible)
  const selectedIds = useAppStore((s) => s.selectedIds)
  const selectedId = useAppStore((s) => s.selectedId)
  /** 当前选中的那一块（专业模式类别选择器高亮它的类别） */
  const selectedFeat = useMemo(
    () => (selectedId ? gaps.find((f) => f.properties.gap_id === selectedId) ?? null : null),
    [gaps, selectedId],
  )
  // 筛选条件放 store：切到「属性」标签时本组件会被卸载，组件内 state 会丢
  const { kind, minArea, customArea, order } = useAppStore((s) => s.reviewFilter)
  const setReviewFilter = useAppStore((s) => s.setReviewFilter)
  const validation = useAppStore((s) => s.validation)
  const initValidation = useAppStore((s) => s.initValidation)
  const initExamValidation = useAppStore((s) => s.initExamValidation)
  const restoreExamValidation = useAppStore((s) => s.restoreExamValidation)
  const resetValidation = useAppStore((s) => s.resetValidation)
  /** 考试集样本文件的隐藏选择框（WebView2 与浏览器都支持，不需要新增 Rust 命令） */
  const examFileRef = useRef<HTMLInputElement | null>(null)
  const pushLog = useAppStore((s) => s.pushLog)
  const draftRestored = useAppStore((s) => s.draftRestored)
  const dismissDraftNotice = useAppStore((s) => s.dismissDraftNotice)
  const undo = useAppStore((s) => s.undo)
  const reviewStyle = useAppStore((s) => s.reviewStyle)
  const setReviewStyle = useAppStore((s) => s.setReviewStyle)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const thresholdMode = useAppStore((s) => s.thresholdMode)
  const plantTreeCounts = useAppStore((s) => s.plantTreeCounts)
  const showBelowThreshold = useAppStore((s) => s.showBelowThreshold)
  const setShowBelowThreshold = useAppStore((s) => s.setShowBelowThreshold)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const reviewFollowLayers = useAppStore((s) => s.reviewFollowLayers)
  const setReviewFollowLayers = useAppStore((s) => s.setReviewFollowLayers)
  const { t, clsLabel } = useI18n()
  const canUndoRestore = useAppStore(
    (s) => s.past.length > 0 && s.past[s.past.length - 1].label === RESTORE_LABEL,
  )

  /** 自定义框有内容时，预设档位不高亮（否则会同时亮两个，用户不知道哪个生效） */
  const usingCustom = customArea.trim() !== ''
  /** 键盘操作的提示条（标完一块闪一下） */
  const [flash, setFlash] = useState<string>('')
  /** 验证集里对着「待复核(uncertain)」按 Space 时弹出的醒目提示弹窗 */
  const [uncertainAlert, setUncertainAlert] = useState<{ gapId: string; areaSqm: number } | null>(null)
  /** 排序 / 面积聚焦 / 专业模式折叠态：默认收起，把右栏主要高度还给空地清单 */
  const [controlsOpen, setControlsOpen] = useState<boolean>(false)
  const flashTimer = useRef<number | null>(null)
  const hasHiddenClasses = useMemo(
    () => Object.values(visibleClasses).some((v) => !v),
    [visibleClasses],
  )

  /**
   * 自定义最小面积。
   *
   * 防呆策略：**非法输入只留在框里，不改生效值**。
   * 如果非法就重置成 0，用户输 "5" 想输 "500" 时中间那一瞬间会把列表刷成全量，
   * 视觉上像"筛选失效了"。保留旧值让他继续输完更自然。
   */
  const onCustomArea = (raw: string) => {
    const t = raw.trim()
    if (t === '') {
      setReviewFilter({ customArea: '', minArea: 0 })
      return
    }
    const n = Number(t)
    if (!Number.isFinite(n) || n < 0) {
      setReviewFilter({ customArea: raw })
      return
    }
    // 跟随全局面积单位：ha 模式下用户输入的是公顷，内部统一换算成 m² 存储
    const sqm = areaUnit === 'ha' ? Math.round(n * 10000) : n
    setReviewFilter({ customArea: raw, minArea: sqm })
  }

  /** 验证集的隔离键：影像文件名。换园区 = 另一套题 */
  const scope = useMemo(() => {
    const src = meta?.source ?? ''
    return src.split(/[\\/]/).pop() || 'default'
  }, [meta?.source])

  // 进入验证集模式时才抽样 —— 不进入就不占内存、也不改 localStorage
  //
  // ⚠️ 依赖里必须含 `validation.scope` 与 `samples.length`：
  //    React 18 StrictMode 会把 effect 跑两次，而第一次的 `set` 要等到下一帧才反映到
  //    闭包里的 `validation`。少了这两个依赖，第二次运行时读到的还是旧值，
  //    于是重复抽样并覆盖进度（把刚标的记录清掉）。
  useEffect(() => {
    if (mode !== 'validation' || gaps.length === 0) return
    if (validation.scope === scope && validation.samples.length > 0) return
    const samples = buildValidationSample(gaps, DEFAULT_SEED)
    if (samples.length === 0) return
    initValidation(scope, samples, DEFAULT_SEED)
    pushLog(
      `已生成抽检验证集：${samples.length} 块（seed ${DEFAULT_SEED}），` +
        `用于评估全园准确率`,
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, scope, gaps.length, validation.scope, validation.samples.length])

  // 复核候选池：同步左栏最小起种门槛（过滤所有低于门槛的非人工小块）+ 可选跟随左栏图层勾选
  const {
    pool: reviewPool,
    belowCount: belowThresholdCount,
    hiddenByLayerCount,
  } = useMemo(
    () =>
      buildReviewPool(gaps, {
        minPlantAreaSqm,
        minPlantTrees,
        thresholdMode,
        plantTreeCounts,
        showBelowThreshold,
        visibleClasses,
        followVisibleLayers: reviewFollowLayers,
      }),
    [gaps, minPlantAreaSqm, minPlantTrees, thresholdMode, plantTreeCounts, showBelowThreshold, visibleClasses, reviewFollowLayers],
  )

  const counts = reviewCounts(reviewPool)
  const list = filterReviewGaps(reviewPool, { kind, minArea, order }, selectedId)

  // U6：正式复核进度统计（已审块数 / 总块数 / 剩余待核公顷数）
  const reviewProgress = useMemo(() => {
    const total = reviewPool.length
    let done = 0
    let remainArea = 0
    for (const f of reviewPool) {
      if (!isUnreviewed(f)) done++
      else remainArea += f.properties.area_sqm ?? 0
    }
    const pct = total > 0 ? Math.round((done / total) * 100) : 0
    return { total, done, pct, remainArea }
  }, [reviewPool])

  /** 抽检已标注总数（U3） */
  const valLabeledCount = useMemo(() => {
    return Object.values(validation.records).filter((r) => r.gt != null || r.confirmed).length
  }, [validation.records])

  /** 标满 30 块之后才计算初步估计准确率（U3） */
  const valEval = useMemo(() => {
    if (valLabeledCount < 30) return null
    return evaluate(validation.samples, validation.records)
  }, [valLabeledCount, validation.samples, validation.records])

  const valAccPercent = valEval ? Math.round(valEval.weightedAcc * 100) : 0
  const valRemaining = Math.max(0, validation.samples.length - valLabeledCount)

  /**
   * 验证集模式下的可见列表。
   *
   * 只显示被抽中的 150 块，且**按样本顺序**（面积降序）——
   * 用户标的时候是按"从大到小"的节奏走的，列表顺序必须和 `nextUnlabeled` 一致。
   */
  const sampleById = useMemo(() => {
    const m = new Map<string, GtSample>()
    for (const s of validation.samples) m.set(s.gap_id, s)
    return m
  }, [validation.samples])

  const valList = useMemo(() => {
    if (mode !== 'validation') return []
    const byId = new Map(gaps.map((f) => [f.properties.gap_id, f]))
    return validation.samples
      .map((s) => byId.get(s.gap_id))
      .filter((f): f is NonNullable<typeof f> => !!f)
  }, [mode, validation.samples, gaps])

  /**
   * 「已处理」的行下沉到底部（2026-10-25）。
   *
   * 复核是**单向推进**的活：上面永远是还没动过的，下面是自己改过的。
   * 这样一来"我复核到哪儿了"不需要额外状态 —— 列表本身就是进度条。
   *
   * 判据用现成的 `edited` / `source === 'manual'`（改过类别或边界、人工补画），
   * 不引入"看过但没改"的新状态：那需要一份持久化的 reviewed 集合，
   * 而"看过没改"和"没看过"在数据上无法区分，硬做只会得到一个不可信的进度。
   *
   * ⚠️ 只在「全部」筛选下重排：选了「待复核 / 已改过 / 人工新增」时，
   *    用户要的就是那个子集的面积降序，再按处理状态打乱会破坏预期。
   */
  const reviewList = useMemo(() => {
    if (kind !== 'all') return list
    const done = (f: (typeof list)[number]): number =>
      f.properties.edited || f.properties.reviewed || f.properties.source === 'manual' ? 1 : 0
    // sort 是稳定排序：同一组内仍保持 filterReviewGaps 的面积降序
    return [...list].sort((a, b) => done(a) - done(b))
  }, [list, kind])

  const shown = (mode === 'validation' ? valList : reviewList).slice(0, MAX_ROWS)
  const picked = new Set(selectedIds)

  /**
   * 当前可见行的镜像。
   *
   * 键盘处理函数必须读到**最新的**可见列表，但又不能把 `shown`（每次渲染都是新数组）
   * 放进 effect 依赖 —— 那会让监听器每帧重挂。用 ref 同步一次即可。
   */
  const shownRef = useRef<typeof shown>([])
  useEffect(() => {
    shownRef.current = shown
  })

  const showFlash = useCallback((text: string) => {
    setFlash(text)
    if (flashTimer.current) window.clearTimeout(flashTimer.current)
    flashTimer.current = window.setTimeout(() => setFlash(''), 1600)
  }, [])

  /**
   * 选中并飞过去。
   *
   * 抽成函数是因为键盘 `↑`/`↓` 与点击都要用：
   * · `ensureVisible` —— 待复核类默认隐藏，不先打开飞过去就是一片空白
   * · `focusGap` —— MapCanvas 的 fitBounds
   */
  const goTo = useCallback(
    (gapId: string) => {
      const f = gaps.find((x) => x.properties.gap_id === gapId)
      if (!f) return
      ensureVisible(f.properties.class)
      focusGap(gapId)
      // 焦点跟着选中走（2026-12-02 用户反馈）：鼠标点过的那一行会一直保留浏览器焦点，
      // 一按键盘就显示焦点框（button:focus-visible），而选中样式已经到了下一行 —— 出现两处高亮。
      // 只在焦点本来就在另一行清单上时才挪，不抢地图 / 输入框的焦点。
      // ⚠️ 先**立即**挪（目标行通常已在 DOM 里）：放进 requestAnimationFrame 的话，窗口在后台 / 被遮挡时
      //    动画帧会暂停，焦点就留在旧行上（实测踩到）。重排后才出现的行由下面的 rAF 再补一次。
      const moveFocus = () => {
        const el = document.querySelector<HTMLElement>(`.rv-item[data-gap="${gapId}"]`)
        const active = document.activeElement as HTMLElement | null
        if (el && active && active !== el && active.classList.contains('rv-item')) {
          el.focus({ preventScroll: true })
        }
        return el
      }
      moveFocus()
      // 键盘连按时列表必须跟着走，否则光标在屏幕外，用户不知道自己在第几行。
      // `block:'nearest'` 是关键：已在视野内就不动，避免每次按键整列跳动。
      requestAnimationFrame(() => {
        moveFocus()?.scrollIntoView({ block: 'nearest' })
      })
    },
    [gaps, ensureVisible, focusGap],
  )

  /**
   * 简化模式动作（U4）：1 可种 / 2 不可种 / 3 不确定。
   * 操作后自动跳到下一块未复核的，顺序跟随当前排序（按面积 / 就近，U2）。
   */
  const handleSimpleAction = useCallback(
    (action: 1 | 2 | 3) => {
      const st = useAppStore.getState()
      const cur = st.selectedId
      if (!cur) {
        showFlash('先按 ↑ / ↓ 选一块，再按 1 / 2 / 3 复核')
        return
      }
      st.applySimplifiedReviewAction(cur, action)
      const actionName = action === 1 ? '可种' : action === 2 ? '不可种' : '不确定'
      showFlash(`✓ 判定为「${actionName}」`)

      // 改完自动走下一块未复核的，顺序跟随当前排序（按面积 / 就近，U2）
      window.setTimeout(() => {
        const freshSt = useAppStore.getState()
        const { pool: freshPool } = buildReviewPool(freshSt.gaps, {
          minPlantAreaSqm: freshSt.minPlantAreaSqm,
          minPlantTrees: freshSt.minPlantTrees,
          thresholdMode: freshSt.thresholdMode,
          plantTreeCounts: freshSt.plantTreeCounts,
          showBelowThreshold: freshSt.showBelowThreshold,
          visibleClasses: freshSt.visibleClasses,
          followVisibleLayers: freshSt.reviewFollowLayers,
        })
        const freshList = filterReviewGaps(freshPool, { kind, minArea, order }, cur)
        if (order === 'nearest') {
          const next = findNextNearestUnreviewed(freshList, cur)
          if (next) {
            goTo(next.properties.gap_id)
          } else {
            showFlash('✓ 没有未复核的地块了')
          }
        } else {
          const curIdx = freshList.findIndex((f) => f.properties.gap_id === cur)
          const rest = curIdx >= 0 ? freshList.slice(curIdx + 1) : freshList
          const next = rest.find(isUnreviewed) || freshList.find(isUnreviewed)
          if (next && next.properties.gap_id !== cur) {
            goTo(next.properties.gap_id)
          } else {
            showFlash('✓ 没有未复核的地块了')
          }
        }
      }, 0)
    },
    [goTo, showFlash, kind, minArea, order],
  )

  /**
   * 前进到下一个未标项。
   *
   * ⚠️ 必须读 `getState()` 而不是闭包里的 `validation` ——
   * 它被 `setTimeout(…, 0)` 调用，那一刻 store 已经更新过，
   * 而闭包里的还是上一帧的 records（会用旧数据算出"这块还没标"并原地打转）。
   */
  /**
   * 专业模式动作：第 n 个类别（CLASS_KEY_ORDER，1 = 株位空缺 …）。键盘 1–9 与下方类别按钮共用。
   *
   * - 与当前类别不同 → 改判（edited + reviewed）；
   * - 与当前类别相同 → **复核确认**（只记 reviewed）。2026-12-02 以前这种情况什么都不做，
   *   用户确认了算法判定，「已复核」却不加 1。
   * 之后自动走下一块**未复核**的：复核的节奏是"看一块、定一块、走下一块"。
   */
  const handleProAction = useCallback(
    (n: number) => {
      const st = useAppStore.getState()
      const cur = st.selectedId
      if (!cur) {
        showFlash('先按 ↑ / ↓ 或点一块，再按数字 / 点类别')
        return
      }
      const cls = CLASS_KEY_ORDER[n - 1]
      if (!cls) return
      const before = st.gaps.find((f) => f.properties.gap_id === cur)
      if (before?.properties.class === cls) {
        st.confirmGapClass(cur)
        showFlash(`✓ 确认「${CLASS_STYLES[cls].label}」`)
      } else {
        st.setGapClass(cur, cls)
        showFlash(`改判为「${CLASS_STYLES[cls].label}」`)
      }
      // 用 setTimeout 0 让这次 store 更新先落地，再取下一行。
      // ⚠️ 「全部」与「待复核」下都要**跳过已处理的行**（2026-10-25 审核发现）：改判后当前行会沉到列表底部，
      //    `rows[idx+1]` 可能已是"已处理"的行 —— 光标跳进已处理区，而上面那批还没做完。
      const rows = shownRef.current
      const idx = rows.findIndex((r) => r.properties.gap_id === cur)
      window.setTimeout(() => {
        const rest = rows.slice(idx + 1)
        const nx = kind === 'all' || kind === 'pending' ? rest.find((f) => isUnreviewed(f)) : rest[0]
        if (nx && nx.properties.gap_id !== cur) goTo(nx.properties.gap_id)
      }, 0)
    },
    [goTo, kind, showFlash],
  )

  const advance = useCallback(
    (fromId: string | null) => {
      const st = useAppStore.getState()
      const nx = nextUnlabeled(st.validation.samples, st.validation.records, fromId)
      if (nx) goTo(nx.gap_id)
      else showFlash(`✓ 全部标完（${st.validation.samples.length} 块）`)
    },
    [goTo, showFlash],
  )

  /**
   * 清单模式的键盘流（2026-10-25 补）。
   *
   * ## 为什么必须补
   *
   * 复核 1,726 块是这个软件 60% 的人力，而清单模式原来只能用鼠标：
   * 滚列表 → 点一行 → 地图飞过去 → 判断 → 下拉改类别 → 滚回去找下一行。
   * 现在"看一块 → 定类别 → 下一块"是三次击键。
   *
   * | 键 | 动作 |
   * |---|---|
   * | `↑` `↓` | 上/下一块，自动飞到地图（`ensureVisible` + `focusGap`） |
   * | `1`–`9` | 改判为第 N 个类别（顺序 = 左面板从上到下，见 CLASS_KEY_ORDER），改完自动跳下一块 |
   * | `Del` | 删除（由 App 的全局快捷键处理，这里不重复实现） |
   *
   * ## 为什么与验证集模式互斥
   *
   * 两边都用数字键，但语义完全相反：那边标的是**真相**（写 `validation.records`），
   * 这边改的是**结果**（写 `gaps`）。同时生效 = 打标时顺手改了结果，
   * 等于"用改过的结果考核算法"（自己给自己打分）。所以 `mode === 'review'` 才挂。
   *
   * 四道护栏复用 `shouldIgnoreHotkey`（输入控件 / 弹窗 / 修饰键 / 长按重复），
   * 与验证集模式同一套判据 —— 少一条就会在别人打字时改掉他的数据。
   */
  useEffect(() => {
    if (mode !== 'review') return

    const onKey = (e: KeyboardEvent) => {
      if (
        shouldIgnoreHotkey({
          target: e.target as HTMLElement | null,
          hasDialog: !!document.querySelector('[role="dialog"]'),
          hasModifier: e.ctrlKey || e.metaKey || e.altKey,
          repeat: e.repeat,
        })
      ) {
        return
      }

      const rows = shownRef.current
      if (rows.length === 0) return
      const st = useAppStore.getState()
      const cur = st.selectedId
      const idx = cur ? rows.findIndex((r) => r.properties.gap_id === cur) : -1

      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault()
        const n = rows.length
        const next =
          e.key === 'ArrowDown'
            ? idx < 0
              ? 0
              : Math.min(idx + 1, n - 1)
            : idx < 0
              ? n - 1
              : Math.max(idx - 1, 0)
        goTo(rows[next].properties.gap_id)
        return
      }

      // 就近下一块（U2）：按 N 跳到离当前块最近的未复核块
      if (e.key === 'n' || e.key === 'N') {
        e.preventDefault()
        const target = findNextNearestUnreviewed(list, cur)
        if (target) {
          goTo(target.properties.gap_id)
          const curFeat = cur ? gaps.find((x) => x.properties.gap_id === cur) : null
          if (curFeat) {
            const dist = Math.round(
              distanceM(centroid(curFeat.geometry), centroid(target.geometry)),
            )
            showFlash(`就近跳转至下一块（距上一块 ${dist} m）`)
          } else {
            showFlash(`从最大未复核块开始（${formatArea(target.properties.area_sqm ?? 0, useAppStore.getState().areaUnit)}）`)
          }
        } else {
          showFlash('✓ 没有未复核的地块了')
        }
        return
      }

      // U4 简化模式：1=可种，2=不可种，3=不确定
      if (reviewStyle === 'simple') {
        if (e.key === '1' || e.key === '2' || e.key === '3') {
          e.preventDefault()
          handleSimpleAction(Number(e.key) as 1 | 2 | 3)
          return
        }
      } else {
        // 专业模式：数字键改判，顺序取自 CLASS_KEY_ORDER（1 = 株位空缺 …）。
        // ⚠️ 不要用 ALL_CLASSES：那是声明顺序，3 和 5 会指错类别（见 classes.ts 的注释）。
        const n = Number(e.key)
        if (!Number.isInteger(n) || n < 1 || n > CLASS_KEY_ORDER.length) return
        e.preventDefault()
        handleProAction(n)
      }
    }

    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [mode, goTo, showFlash, list, gaps, kind, reviewStyle, handleSimpleAction, handleProAction])

  /**
   * 键盘流。
   *
   * ## 四道防误触护栏（缺一条就会出事）
   *
   * 1. **焦点在输入控件里 → 全部让位**。用户在搜索框/面积框里按 `1` 是想输数字，
   *    不是标"真需补种"。
   * 2. **有弹窗打开 → 全部让位**。导出/预检/帮助弹窗里按 `1`/`Space` 会误标。
   *    判据是 DOM 里存在 `role="dialog"`（三个弹窗组件都带这个属性）。
   * 3. **只在验证集模式且右栏可见时才响应 `1/2/3/4/Space`**。
   *    复核模式下按 `1` 没有语义，响应它只会让用户困惑。
   * 4. **`↑`/`↓` 也要求窗口聚焦在本面板** —— 否则用户在左栏操作时按方向键
   *    会莫名其妙地跳块。
   *
   * 另外 `Space` 必须 `preventDefault()`：否则会滚动页面。
   */
  // 退出验证集或切走选中块时关闭「待复核禁止 Space」提示弹窗
  useEffect(() => {
    if (mode !== 'validation') setUncertainAlert(null)
  }, [mode])
  useEffect(() => {
    if (uncertainAlert && selectedId !== uncertainAlert.gapId) setUncertainAlert(null)
  }, [selectedId, uncertainAlert])

  useEffect(() => {
    if (mode !== 'validation') return

    const onKey = (e: KeyboardEvent) => {
      // 四道护栏统一由 `lib/hotkeys.ts` 判断（纯函数，可单测）；
      //   输入控件 / 其他业务弹窗 / 修饰键 / 长按重复。
      // 但本组件自带的「待复核禁止 Space」确认弹窗（data-val-uncertain-alert）允许直接按 1/2/3/4 完成标定。
      const hasOtherDialog = Array.from(document.querySelectorAll('[role="dialog"]')).some(
        (el) => !el.hasAttribute('data-val-uncertain-alert'),
      )
      if (
        shouldIgnoreHotkey({
          target: e.target as HTMLElement | null,
          hasDialog: hasOtherDialog,
          hasModifier: e.ctrlKey || e.metaKey || e.altKey,
          repeat: e.repeat,
        })
      ) {
        return
      }

      if (e.key === 'Escape' && uncertainAlert) {
        e.preventDefault()
        setUncertainAlert(null)
        return
      }

      const st = useAppStore.getState()
      if (st.validation.samples.length === 0) return

      const cur = st.selectedId
      const order = st.validation.samples.map((s) => s.gap_id)

      switch (e.key) {
        case 'ArrowDown':
        case 'ArrowUp': {
          e.preventDefault()
          if (uncertainAlert) setUncertainAlert(null)
          if (order.length === 0) return
          const i = cur ? order.indexOf(cur) : -1
          const n = order.length
          const nextIdx =
            e.key === 'ArrowDown'
              ? i < 0
                ? 0
                : (i + 1) % n
              : i < 0
                ? n - 1
                : (i - 1 + n) % n
          goTo(order[nextIdx])
          return
        }

        case ' ':
        case 'Enter': {
          if (!cur) return
          e.preventDefault()
          const sample = st.validation.samples.find((s) => s.gap_id === cur)
          if (!sample) return
          // 「待复核」的块不能"认同算法" —— 算法自己都没定论，
          // 认同它等于标了个存疑，那块就白标了（评估时会被剔除），弹窗提醒直接按 1/2/3/4
          if (!canConfirm(sample.algo_class)) {
            setUncertainAlert({ gapId: cur, areaSqm: sample.area_sqm })
            return
          }
          if (uncertainAlert) setUncertainAlert(null)
          st.confirmGt(cur)
          showFlash(`✓ 认同算法（${CLASS_STYLES[sample.algo_class].label}）`)
          window.setTimeout(() => advance(cur), 0)
          return
        }

        case '1':
        case '2':
        case '3':
        case '4': {
          const targetId = uncertainAlert?.gapId ?? cur
          if (!targetId) return
          e.preventDefault()
          if (uncertainAlert) setUncertainAlert(null)
          const gt = Number(e.key) as GtLabel
          st.setGt(targetId, gt)
          // 与算法判定一致时 store 会记成"认同"，提示也说认同，和列表显示对得上
          const agreed = useAppStore.getState().validation.records[targetId]?.confirmed
          showFlash(agreed ? `✓ 认同算法（${GT_LABEL_META[gt].short}）` : `已标：${GT_LABEL_META[gt].short}`)
          window.setTimeout(() => advance(targetId), 0)
          return
        }

        default:
          return
      }
    }

    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [mode, goTo, showFlash, advance, uncertainAlert])

  /** 导出验证集为可保存的 JSON（Tauri 走原生保存框，浏览器回退下载） */
  const exportValidation = useCallback(async () => {
    const isExam = validation.set === 'exam'
    const blob = {
      version: 1,
      scope,
      seed: validation.seed,
      generated_at: new Date().toISOString(),
      // 哪一套题：练习集与考试集的真值要分开存、分开报告（eval_validation.py --combine）
      set: validation.set,
      ...(isExam ? { exam_name: validation.examName } : {}),
      // 样本里带权重与分层，评估脚本据此算无偏准确率
      samples: validation.samples,
      records: validation.records,
    }
    const text = JSON.stringify(blob, null, 2)
    try {
      // 默认存到数据根的 output/_baseline/（验证集样本与真值约定放这里），
      // 而不是系统记住的"上次目录"——那通常是影像所在的 drone data/（2026-12-02 实际发生过）
      const saved = await saveTextFile(
        isExam
          ? `validation-gt-exam-${validation.samples.length}.json`
          : `validation-gt-${validation.samples.length}.json`,
        text,
        'JSON',
        'json',
        baselineDirOf((await getStatus()).data_root),
      )
      if (!saved) return
      pushLog(
        `已导出${isExam ? '考试集' : '验证集'}标注（${Object.keys(validation.records).length} 条记录）→ ${saved}`,
      )
    } catch (e) {
      pushLog(`导出验证集失败：${e instanceof Error ? e.message : String(e)}`)
    }
  }, [scope, validation, pushLog])

  /** 切回练习集：按同一种子重抽 150 块（确定性，与原来那套完全相同），本地进度自动接上 */
  const switchToPractice = useCallback(() => {
    if (validation.set === 'practice') return
    const samples = buildValidationSample(gaps, DEFAULT_SEED)
    if (samples.length === 0) return
    initValidation(scope, samples, DEFAULT_SEED)
    showFlash('已切回练习集')
  }, [validation.set, gaps, scope, initValidation, showFlash])

  /** 解析并载入考试集样本文本（文件来自原生打开框或浏览器的文件选择框，两条路共用） */
  const applyExamText = useCallback(
    (text: string, fileName: string) => {
      const r = parseExamSample(text, gaps)
      if (!r.ok) {
        pushLog(`载入考试集失败：${r.error}`)
        showFlash('载入失败，详见日志')
        return
      }
      initExamValidation(scope, r.file.samples, r.file.seed, r.file.name)
      pushLog(`已载入考试集 ${r.file.name}：${r.file.samples.length} 块（${fileName}）`)
      for (const w of r.warnings) pushLog(`考试集提示：${w}`)
      showFlash(`已载入考试集 ${r.file.samples.length} 块`)
    },
    [gaps, scope, initExamValidation, pushLog, showFlash],
  )

  /**
   * 选考试集样本文件。
   * 桌面端走原生打开框，起始目录 = output/_baseline/（样本就放在那里）；
   * 浏览器开发模式没有原生对话框，退回隐藏的 <input type="file">。
   */
  const openExamPicker = useCallback(async () => {
    if (!isTauri()) {
      examFileRef.current?.click()
      return
    }
    try {
      const path = await pickFile('validation', { defaultPath: baselineDirOf((await getStatus()).data_root) })
      if (!path) return
      applyExamText(await readTextFile(path), basenameOf(path))
    } catch (e) {
      pushLog(`载入考试集失败：${e instanceof Error ? e.message : String(e)}`)
      showFlash('载入失败，详见日志')
    }
  }, [applyExamText, pushLog, showFlash])

  /** 切到考试集：本地有上次载入的就直接恢复，没有就让用户选样本文件 */
  const switchToExam = useCallback(() => {
    if (validation.set === 'exam') return
    if (restoreExamValidation(scope)) {
      showFlash('已切到考试集')
      return
    }
    void openExamPicker()
  }, [validation.set, scope, restoreExamValidation, showFlash, openExamPicker])

  const onExamFile = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0]
      e.target.value = '' // 同一个文件再选一次也要触发
      if (!file) return
      applyExamText(await file.text(), file.name)
    },
    [applyExamText],
  )

  if (gaps.length === 0) {
    return (
      <div className="empty">
        <p>还没有检测结果。</p>
        <p className="dim">
          点地图下方命令条的「开始检测」跑一遍，或「⋯ 更多 → 重新载入检测结果」读已有文件。
        </p>
      </div>
    )
  }

  return (
    <div className="review">
      {/* 视图切换已上移到右面板的 tab 条（清单 / 验证集 / 属性）。
          这里不再放第二组「复核 | 验证集」—— 同一个词在同一列里出现两次，
          用户无法判断它们是同一层级还是父子关系。 */}

      {mode === 'validation' ? (
        <>
          {/* 练习集（150 块，调过阈值）/ 考试集（没标过的块，只评估不调参）—— 2026-12-02 C1 */}
          <div className="rv-set" role="group" aria-label="题目集">
            <div className="seg rv-set-seg">
              <button
                type="button"
                className={validation.set === 'practice' ? 'seg-btn active' : 'seg-btn'}
                onClick={switchToPractice}
                title="旧 150 块（已用来调过阈值）"
              >
                练习集
              </button>
              <button
                type="button"
                className={validation.set === 'exam' ? 'seg-btn active' : 'seg-btn'}
                onClick={switchToExam}
                title="没标过的块，只评估不调参；第一次会让你选样本文件"
              >
                考试集
              </button>
            </div>
            <button
              type="button"
              className="btn tiny"
              onClick={() => void openExamPicker()}
              title="选 build_exam_sample.py 生成的 validation-sample-exam-*.json（默认打开 output\_baseline\）"
            >
              载入考试集样本…
            </button>
            <input
              ref={examFileRef}
              type="file"
              accept=".json,application/json"
              style={{ display: 'none' }}
              onChange={onExamFile}
              data-testid="exam-file"
            />
          </div>

          {/* 抽检进度与当前估计准确率（U3） */}
          <div className="rv-val-header">
            <div className="rv-val-progress">
              <span className="rv-val-title">
                {validation.set === 'exam'
                  ? `考试集进度${validation.examName ? ' · ' + validation.examName : ''}`
                  : t('rv.valProgress')}
              </span>
              <b className="rv-val-ratio">
                {valLabeledCount} / {validation.samples.length}
              </b>
            </div>
            <div className="rv-val-acc">
              {valLabeledCount >= 30 && valEval ? (
                <span className="rv-val-acc-text">
                  当前估计准确率 <b>{valAccPercent}%</b>
                  {valRemaining > 0 && <span className="dim">（还差 {valRemaining} 块才稳定）</span>}
                </span>
              ) : (
                <span className="dim rv-val-hint">标满 30 块后显示初步估计准确率</span>
              )}
            </div>
          </div>

          <div className="rv-kbd">
            <div className="rv-kbd-row">
              <kbd>↑</kbd>
              <kbd>↓</kbd>
              <span className="dim">切换并定位</span>
              <kbd>Space</kbd>
              <span className="dim">认同算法判定</span>
            </div>
            <div className="rv-kbd-row">
              <span className="rv-kbd-pair">
                <kbd>1</kbd>
                <span className="dim">确需补种的空地</span>
              </span>
              <span className="rv-kbd-pair">
                <kbd>2</kbd>
                <span className="dim">无需补种（林隙/幼树）</span>
              </span>
              <span className="rv-kbd-pair">
                <kbd>3</kbd>
                <span className="dim">不可种植（路/水/建筑）</span>
              </span>
              <span className="rv-kbd-pair">
                <kbd>4</kbd>
                <span className="dim">存疑</span>
              </span>
            </div>
          </div>

          <div className="rv-actions">
            <button className="btn tiny" onClick={exportValidation}>
              {t('rv.exportVal')}
            </button>
            <button
              className="btn tiny"
              onClick={() => {
                const which = validation.set === 'exam' ? '考试集' : '练习集'
                if (window.confirm(`清空本园区${which}的标注进度？这一步不可撤销（另一套题不受影响）。`)) {
                  resetValidation()
                  pushLog(`已清空${which}标注进度`)
                }
              }}
            >
              {t('rv.resetVal')}
            </button>
            {flash && <span className="rv-flash">{flash}</span>}
          </div>

          {(minPlantAreaSqm > 0 || hasHiddenClasses) && (
            <div className="rv-val-override-note" role="status">
              验证集模式已自动豁免左侧类别隐藏与最小起种门槛，地图保持 {validation.samples.length} 块样本全量可见。
            </div>
          )}
        </>
      ) : (
        <>
          {/* 草稿恢复说明（2026-11-03）：启动时把上次没导出的修改自动贴回来了，
              必须**当面说清楚**贴了什么 —— 否则用户看到"已处理"区里多出一批块，
              会以为是算法结果变了。只有恢复仍在撤销栈顶时才给「撤销恢复」，
              之后再撤就会连带撤掉用户新做的修改，按钮不能撒这个谎。 */}
          {draftRestored && (
            <div className="rv-restored" role="status">
              <span className="rv-restored-text">
                已恢复上次的复核修改：删 {draftRestored.deleted} · 改 {draftRestored.edited} · 补画{' '}
                {draftRestored.manual}
              </span>
              {canUndoRestore && (
                <button className="btn tiny" onClick={undo} title="回到纯算法结果（自动保存的草稿随之作废）">
                  撤销恢复
                </button>
              )}
              <button className="btn tiny" onClick={dismissDraftNotice}>
                知道了
              </button>
            </div>
          )}
          {/* U6：正式复核线性进度条与剩余待核公顷数 */}
          {reviewProgress.total > 0 && (
            <div className="rv-progress" aria-label="复核进度">
              <div className="rv-progress-head">
                <span>
                  {t('rv.progress')}{' '}
                  <b className="mono">
                    {reviewProgress.done} / {reviewProgress.total}
                  </b>{' '}
                  <span className="dim">({reviewProgress.pct}%)</span>
                </span>
                <span className="dim mono">
                  {reviewProgress.done >= reviewProgress.total
                    ? t('rv.allDone')
                    : t('rv.remain', { ha: formatArea(reviewProgress.remainArea, areaUnit) })}
                </span>
              </div>
              <div className="rv-progress-track" role="progressbar" aria-valuenow={reviewProgress.pct} aria-valuemin={0} aria-valuemax={100}>
                <div className="rv-progress-fill" style={{ width: `${reviewProgress.pct}%` }} />
              </div>
            </div>
          )}

          {minPlantAreaSqm > 0 && belowThresholdCount > 0 && (
            <div className="rv-threshold-bar" role="status">
              <span>
                已按 ≥ {minPlantTrees} 株（{formatArea(minPlantAreaSqm, areaUnit)}）
                {showBelowThreshold ? '标出' : '过滤'} {belowThresholdCount} 块零星小块
              </span>
              <button
                type="button"
                className="btn tiny"
                onClick={() => setShowBelowThreshold(!showBelowThreshold)}
              >
                {showBelowThreshold ? '重新隐藏' : '临时查看'}
              </button>
            </div>
          )}

          {/* 四片「仪表片」而不是胶囊：计数是这批筛选片唯一的决策数据
              （40 块待复核 → 今天做不做得完），双行排布让 4 个数字落在同一条基线上，
              可以直接比大小；胶囊横排会把它读成 4 个按钮。 */}
          <div className="rv-filter">
            {KINDS.map((k) => (
              <button
                key={k}
                className={kind === k ? 'chip active' : 'chip'}
                onClick={() => setReviewFilter({ kind: k })}
                title={
                  k === 'pending'
                    ? '还没复核过的块 —— 每确认或改判一块，这里减 1、「已复核」加 1'
                    : k === 'edited'
                      ? '你已确认（类别不变）或改判过的块：简化模式按 1/2/3，专业模式按 1–9 或点下方类别'
                      : k === 'manual'
                        ? '你手工补画的块'
                        : '当前筛选范围内的全部多边形'
                }
              >
                <span className="chip-label">{REVIEW_KIND_LABEL[k]}</span>
                <span className="chip-n">{counts[k]}</span>
              </button>
            ))}
          </div>

          {/* 简化模式紧凑单行动作条（U4）：去掉两行副标题冗余，把高度还给列表 */}
          {reviewStyle === 'simple' && (
            <div className="rv-simple-actions compact" role="group" aria-label="简化复核快捷操作">
              <button
                type="button"
                className="btn-simple btn-simple-plant"
                onClick={() => handleSimpleAction(1)}
                title="1: 可种（确需补种：连片空地 / 株位空缺）"
              >
                <kbd>1</kbd>
                <b>{t('rv.btnPlant')}</b>
              </button>
              <button
                type="button"
                className="btn-simple btn-simple-exclude"
                onClick={() => handleSimpleAction(2)}
                title="2: 不可种（人工排除 / 林间空隙 / 道路水体等）"
              >
                <kbd>2</kbd>
                <b>{t('rv.btnExclude')}</b>
              </button>
              <button
                type="button"
                className="btn-simple btn-simple-uncertain"
                onClick={() => handleSimpleAction(3)}
                title="3: 不确定（存疑待复核）"
              >
                <kbd>3</kbd>
                <b>{t('rv.btnUncertain')}</b>
              </button>
            </div>
          )}

          {/* 专业模式类别选择器（2026-12-02 用户反馈补回）：1–9 各代表哪一类要一眼看得到，
              当前选中块的类别高亮；点按钮与按数字键完全等价（同类别 = 确认，不同 = 改判）。 */}
          {reviewStyle === 'pro' && (
            <div className="rv-pro-actions" role="group" aria-label="专业模式：按类别复核">
              {CLASS_KEY_ORDER.map((cls, i) => {
                const isCur = selectedFeat?.properties.class === cls
                return (
                  <button
                    key={cls}
                    type="button"
                    className={`btn-pro${isCur ? ' is-current' : ''}`}
                    // 类别色画在左边框上：比单独的色点省宽度，窄面板里类别名不会被截断
                    style={{ borderLeftColor: CLASS_STYLES[cls].color }}
                    onClick={() => handleProAction(i + 1)}
                    title={
                      isCur
                        ? `${i + 1}：确认「${CLASS_STYLES[cls].label}」（类别不变，记为已复核）`
                        : `${i + 1}：改判为「${CLASS_STYLES[cls].label}」`
                    }
                  >
                    <kbd>{i + 1}</kbd>
                    <span className="btn-pro-label">{PRO_SHORT_LABEL[cls] ?? CLASS_STYLES[cls].label}</span>
                  </button>
                )
              })}
            </div>
          )}

          {/* 键盘槽位（常驻 20px）：按钮上已有 1/2/3，这里只留导航与删除快捷键，减少重复文字 */}
          <div className={flash ? 'rv-flash-bar is-on' : 'rv-flash-bar'} aria-live="polite">
            {flash ||
              (reviewStyle === 'simple'
                ? order === 'nearest'
                  ? 'N 跳最近未核 · ↑↓ 切换 · Del 删除'
                  : '↑↓ 切换 · Del 删除选中'
                : order === 'nearest'
                  ? '↑↓ 切换 · N 就近 · 1–9 确认/改判 · Del 删'
                  : '↑↓ 切换 · 1–9 确认/改判 · Del 删')}
          </div>

          {/* 排序 / 聚焦 / 模式 收纳为 1 行可展开条，避免 6 层控制条把清单挤到角落 */}
          <div className={`rv-controls-drawer${controlsOpen ? ' is-open' : ''}`}>
            <button
              type="button"
              className="rv-controls-toggle"
              onClick={() => setControlsOpen((v) => !v)}
              aria-expanded={controlsOpen}
              title="展开或收起排序、面积筛选与复核模式"
            >
              <span className="rv-ctrl-sum">
                {order === 'nearest' ? '就近' : '面积序'} ·{' '}
                {minArea > 0 ? `≥${formatArea(minArea, areaUnit)}` : '全尺寸'} ·{' '}
                {reviewFollowLayers
                  ? hiddenByLayerCount > 0
                    ? `随图层(藏${hiddenByLayerCount})`
                    : '随图层'
                  : '全图层'}{' '}
                · {reviewStyle === 'simple' ? '简化' : '专业'}
              </span>
              <span className="rv-ctrl-btn">
                {controlsOpen ? '收起 ▴' : '筛选 ▾'}
              </span>
            </button>

            {controlsOpen && (
              <div className="rv-controls-body">
                <div className="rv-row-filter">
                  <span className="fld-label">范围</span>
                  <div className="seg" role="group" aria-label="清单图层范围">
                    <button
                      type="button"
                      className={reviewFollowLayers ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewFollowLayers(true)}
                      title="只审核左侧已勾选显示的类别（取消勾选道路/林隙后这里也会立刻隐藏）"
                    >
                      随左侧勾选
                    </button>
                    <button
                      type="button"
                      className={!reviewFollowLayers ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewFollowLayers(false)}
                      title="忽略左侧勾选状态，显示全部类别"
                    >
                      全部类别
                    </button>
                  </div>
                </div>

                <div className="rv-row-filter">
                  <span className="fld-label">{t('rv.mode')}</span>
                  <div className="seg" role="group" aria-label="复核模式切换">
                    <button
                      type="button"
                      className={reviewStyle === 'simple' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewStyle('simple')}
                      title="简化模式：3键快速复核（1可种 / 2不可种 / 3不确定），按完自动跳下一块"
                    >
                      {t('rv.modeSimple')}
                    </button>
                    <button
                      type="button"
                      className={reviewStyle === 'pro' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewStyle('pro')}
                      title="专业模式：数字键 1–9 细分改判，保留全部具体类别"
                    >
                      {t('rv.modePro')}
                    </button>
                  </div>
                </div>

                <div className="rv-row-filter">
                  <span className="fld-label">{t('rv.order')}</span>
                  <div className="seg" role="group" aria-label="复核清单排序方式">
                    <button
                      type="button"
                      className={order !== 'nearest' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewFilter({ order: 'area' })}
                      title="按面积降序：优先清查大斑块（二八定律）"
                    >
                      {t('rv.orderArea')}
                    </button>
                    <button
                      type="button"
                      className={order === 'nearest' ? 'seg-btn active' : 'seg-btn'}
                      onClick={() => setReviewFilter({ order: 'nearest' })}
                      title="就近排序：减少地图来回飞，按 N 键直接跳至离当前最近的未复核地块"
                    >
                      {t('rv.orderNearest')}
                    </button>
                  </div>
                </div>

                <div className="rv-row-filter">
                  <span className="fld-label" title="仅控制当前清单的浏览范围，不影响地图、放样点与导出">
                    {t('rv.focus')}({areaUnit === 'ha' ? 'ha' : 'm²'})
                  </span>
                  <div className="seg" role="group" aria-label={`列表最小面积聚焦（${areaUnit === 'ha' ? 'ha' : 'm²'}）`}>
              {(areaUnit === 'ha' ? AREAS_HA : AREAS_M2).map((a) => {
                const shadowed =
                  a.v > 0 && minPlantAreaSqm > 0 && !showBelowThreshold && a.v < minPlantAreaSqm
                return (
                  <button
                    key={a.v}
                    type="button"
                    disabled={shadowed}
                    className={!usingCustom && minArea === a.v ? 'seg-btn active' : 'seg-btn'}
                    onClick={() => setReviewFilter({ minArea: a.v, customArea: '' })}
                    title={
                      shadowed
                        ? `已被左栏起种门槛（≥${formatArea(minPlantAreaSqm, areaUnit)}）覆盖`
                        : a.v === 0
                          ? '不按列表面积额外过滤'
                          : `仅在列表中聚焦 ≥ ${formatArea(a.v, areaUnit)}（${areaUnit === 'ha' ? formatM2(a.v) : formatHa(a.v)}）的块`
                    }
                  >
                    {a.label}
                  </button>
                )
              })}
            </div>
            {/* 自定义面积：跟随全局单位（ha 或 m²） */}
            <input
              type="number"
              min={0}
              step={areaUnit === 'ha' ? 0.01 : 50}
              inputMode="decimal"
              className={usingCustom ? 'rv-area-input active' : 'rv-area-input'}
              placeholder={areaUnit === 'ha' ? '自定义ha' : '自定义m²'}
              value={customArea}
              onChange={(e) => onCustomArea(e.target.value)}
              title={`输入任意最小面积（${areaUnit === 'ha' ? 'ha' : 'm²'}），输入即生效`}
              aria-label={`自定义最小面积（${areaUnit === 'ha' ? 'ha' : 'm²'}）`}
            />
                </div>
              </div>
            )}
          </div>
        </>
      )}

      {shown.length === 0 ? (
        <div className="empty">
          <p>这个条件下没有块。</p>
          <p className="dim">换个筛选条件，或把最小面积调小。</p>
        </div>
      ) : (
        <>
          <ul className="rv-list">
            {shown.map((f) => {
              const p = f.properties
              const st = CLASS_STYLES[p.class]
              const hidden = !visibleClasses[p.class]
              const sample = mode === 'validation' ? sampleById.get(p.gap_id) : undefined
              const rec = mode === 'validation' ? validation.records[p.gap_id] : undefined
              // 已标的显示真值（不是算法类别）—— 用户要看的是"我标成了什么"
              const gtText = rec?.confirmed
                ? '✓ 认同'
                : rec?.gt != null
                  ? GT_LABEL_META[rec.gt].short
                  : ''
              return (
                <li key={p.gap_id}>
                  <button
                    className={
                      (picked.has(p.gap_id) ? 'rv-item active' : 'rv-item') +
                      (mode === 'validation'
                        ? (rec ? ' done' : '')
                        : (!isUnreviewed(f) ? ' done' : ''))
                    }
                    onClick={() => {
                      ensureVisible(p.class)
                      focusGap(p.gap_id)
                    }}
                    title={hidden ? '该类别当前隐藏，点击会自动打开' : '点击定位到这块'}
                    data-gap={p.gap_id}
                  >
                    {/* 类别色只以**行左沿 3px 竖条**出现，不再放 8×8 方块：
                        方块和复选框是两个同形符号，12px 字号下会被读成"两个勾选框"。
                        竖条的长宽比天然不像控件，且沿整行高度标注类别 ——
                        扫视时眼睛沿左沿就能分块。 */}
                    <span className="rv-bar" style={{ background: st.color }} aria-hidden />
                    <span className="rv-area" title={formatAreaWithAlt(p.area_sqm ?? 0, areaUnit)}>
                      {formatArea(p.area_sqm ?? 0, areaUnit)}
                    </span>
                    <span className="rv-cls">
                      <span className="rv-cls-name">{clsLabel(p.class)}</span>
                      {hidden && <span className="rv-hidden">隐藏</span>}
                    </span>
                    {/* 空态也渲染：grid 的列数必须恒定，否则最后两列的宽度会在
                        切换视图时跳动（用户看到的是"点一下面积数字就移位了"）。 */}
                    <span
                      className={
                        mode === 'validation'
                          ? (gtText ? 'rv-gt set' : 'rv-gt')
                          : (p.edited || p.reviewed ? 'rv-gt set' : 'rv-gt')
                      }
                      title={
                        mode === 'validation'
                          ? (gtText
                              ? `已标：${gtText}`
                              : sample
                                ? '尚未标注，按 1 / 2 / 3 或 Space 打标'
                                : undefined)
                          : (p.edited
                              ? '已人工改判类别或边界'
                              : p.reviewed
                                ? '已复核确认（原类别无误）'
                                : undefined)
                      }
                    >
                      {mode === 'validation'
                        ? (gtText || t('rv.unlabeledTag'))
                        : (p.edited ? t('rv.editedTag') : p.reviewed ? t('rv.reviewedTag') : '')}
                    </span>
                    {/* 算法 id 形如 r038912_c020480-G0001，全显示会把类别名挤没。
                        只留尾段，完整 id 放进 title */}
                    <span className="rv-id mono" title={p.gap_id}>
                      {p.gap_id.split('-').pop()}
                    </span>
                  </button>
                </li>
              )
            })}
          </ul>
          {mode === 'review' && (
            <div className="rv-more dim">
              {reviewList.length > MAX_ROWS && (
                <>
                  还有 {(reviewList.length - MAX_ROWS).toLocaleString()} 块未显示 —— 用「最小面积」
                  缩小范围，或按类别筛选。
                </>
              )}
            </div>
          )}
        </>
      )}

      {uncertainAlert && (
        <div
          className="val-alert-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setUncertainAlert(null)
          }}
        >
          <div
            className="val-alert-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="val-uncertain-title"
            data-val-uncertain-alert="true"
          >
            <div className="val-alert-accent" aria-hidden />
            <div className="val-alert-head">
              <div>
                <span className="val-alert-eyebrow">VALIDATION · L2 待复核样本</span>
                <h3 id="val-uncertain-title">这块地算法没有定论，不能按 Space 认同</h3>
              </div>
              <button
                type="button"
                className="btn tiny"
                onClick={() => setUncertainAlert(null)}
                aria-label="关闭提示"
              >
                ✕
              </button>
            </div>
            <p className="val-alert-body">
              地块 <span className="mono">{uncertainAlert.gapId.split('-').pop()}</span>（
              <span className="mono">{formatArea(uncertainAlert.areaSqm, areaUnit)}</span>）由算法标为「待复核」。
              请直接按下键盘数字键或点击下方真值完成标注（标完自动关窗并跳到下一块）：
            </p>
            <div className="val-alert-choices">
              {([1, 2, 3, 4] as GtLabel[]).map((gt) => (
                <button
                  key={gt}
                  type="button"
                  className={`val-alert-choice choice-${gt}`}
                  onClick={() => {
                    const targetId = uncertainAlert.gapId
                    setUncertainAlert(null)
                    useAppStore.getState().setGt(targetId, gt)
                    showFlash(`已标：${GT_LABEL_META[gt].short}`)
                    window.setTimeout(() => advance(targetId), 0)
                  }}
                >
                  <kbd>{gt}</kbd>
                  <span className="val-choice-text">
                    <b>{GT_LABEL_META[gt].label}</b>
                    <span>{GT_LABEL_META[gt].hint}</span>
                  </span>
                </button>
              ))}
            </div>
            <div className="val-alert-foot">
              <span className="dim">可直接按 1 / 2 / 3 / 4，或按 Esc 关闭</span>
              <button type="button" className="btn tiny" onClick={() => setUncertainAlert(null)}>
                知道了（Esc）
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
