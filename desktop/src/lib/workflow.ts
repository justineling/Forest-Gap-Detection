/**
 * 工作流状态机。
 *
 * 为什么要有这个文件（而不是在 Header 里写一堆 if）：
 *
 * 原来顶部工具栏是 **14 个平铺按钮**，用户看不出"我现在该点哪个"。问题的本质
 * 不是按钮太多，而是**没有状态** —— 界面不知道用户走到哪一步，也就无法只
 * 显示当前该做的事。
 *
 * 所以把"五步流程 + 当前该做什么"抽成纯函数：
 *   · 可被 `npm test` 覆盖（按钮顺序错乱是商用软件里最难发现的 bug 之一）
 *   · UI 只负责渲染，不再判断"有没有影像 / 有没有圈选"
 *
 * 五个步骤按业务顺序：
 *   ① 选择影像 → ② 确定范围（可选）→ ③ 运行检测 → ④ 复核结果（可选）→ ⑤ 导出交付
 *
 * ⚠️ ②④ 都标「可选」，但两者的"可选"含义不同，必须分开处理：
 *
 *    · ② 确定范围 —— **参与流程**（`blocks: true`），但**跳过零成本**。
 *      早先它是 `blocks: false`，结果用户选完影像，界面直接跳到第 3 步
 *      「运行检测」，压根看不到"可以先圈范围"这一步 —— 功能在，入口没了。
 *      现在它成为 active 时，卡片主按钮就是「开始检测」（不圈就是跑整幅），
 *      圈范围 / 导入 KML 作为次按钮并列给出。
 *      会不会把人卡死？不会 —— `isStepDone('range')` 把"已经跑过检测 /
 *      磁盘上已有结果"也算完成，跑整幅的人自然就通过了这一步。
 *      而"圈了又想反悔"的人由第 3 步的次按钮「清除圈选，改跑整幅」送回第 2 步
 *      （`clearRoi` → `setRoi(null)`）—— 每一步都必须能回头，见 G 组测试。
 *    · ④ 复核结果 —— **阻塞**（但可一键跳过）。它是最该被引导的一步
 *      （1,726 块里混着误报，不看不该直接交出去）；跳过的方式是点主按钮
 *      「复核完成，去导出」，而不是让界面悄悄越过它。
 *
 * 所以 "optional"（界面上标可选角标）和 "blocks"（是否参与 active 计算）
 * 是两个独立概念 —— 早期版本把它们合成一个字段，导致有结果时第 4 步
 * 永远不亮，用户会以为不需要复核。
 */

export type StepKey = 'data' | 'range' | 'detect' | 'review' | 'export'
export type StepStatus = 'done' | 'active' | 'todo'

export interface WorkflowInput {
  /** 影像服务就绪（正射影像已能出瓦片） */
  hasImage: boolean
  /** 当前有结果要素（可能被用户删光了） */
  hasGaps: boolean
  /**
   * 载入过检测结果。
   *
   * ⚠️ 与 `hasGaps` 的区别是真实的：用户把误报全删光后 `hasGaps` 变 false，
   * 如果拿它判断"第 3 步完成"，流程会**倒退**回"运行检测"——
   * 明明刚跑完还被要求再跑一次，用户会以为数据丢了。
   */
  hasResult: boolean
  /** 已圈选 / 已导入 Target Block 范围 */
  hasRoi: boolean
  /** sidecar 正在跑 */
  detectRunning: boolean
  /** 本次会话跑过至少一次检测（结果可能和磁盘上的相同） */
  detected: boolean
  /** 本次会话有过人工编辑 */
  edited: boolean
  /** 用户点了「复核完成」 */
  reviewed: boolean
  /** 已导出过交付包 */
  exported: boolean
  /**
   * 导出之后又发生了什么（非空 = 磁盘上的交付包已过期），由 `exportStaleReason` 生成。
   *
   * 为什么必须有（2026-11-03）：以前导出一次 `exported` 就永远为 true ——
   * 之后再删 30 块、改退让，卡片照样写「已完成 · 打开输出文件夹」，
   * 用户拿走的是**改动之前**的交付包，界面却说做完了。
   */
  exportStale?: string | null
  /** 结果要素数（写进文案） */
  gapCount: number
}

/**
 * 交付包是否过期、为什么（纯函数，可单测）。
 *
 * 判据都是"会改变交付内容"的：数据版本号变了（删 / 改判 / 改边界 / 补画 / 重跑合并），
 * 排坑退让变了（放样点位与株数随之变），目标密度或最小起种门槛变了（U5）。
 * 撤销或改回导出时的值 → 不算过期。
 */
export function exportStaleReason(
  p: {
    exportSnap: {
      rev: number
      clearance: number
      minPlantAreaSqm?: number
      targetDensity?: number
      allowOffRow?: boolean
    } | null
    editRev: number
    clearanceM: number
    minPlantAreaSqm?: number
    targetDensity?: number
    allowOffRow?: boolean
  },
  locale: 'zh' | 'en' = 'zh',
): string | null {
  const snap = p.exportSnap
  if (!snap) return null
  const isEn = locale === 'en'
  const reasons: string[] = []
  if (snap.rev !== p.editRev) {
    reasons.push(
      isEn
        ? 'features were modified (deleted / reclassified / reshaped / added)'
        : '结果又改过（删除 / 改判 / 改边界 / 补画）',
    )
  }
  if (Math.abs(snap.clearance - p.clearanceM) > 1e-9) {
    reasons.push(
      isEn
        ? `edge clearance changed from ${snap.clearance} m to ${p.clearanceM} m`
        : `排坑退让从 ${snap.clearance} m 改成了 ${p.clearanceM} m`,
    )
  }
  if (
    snap.minPlantAreaSqm !== undefined &&
    p.minPlantAreaSqm !== undefined &&
    Math.abs(snap.minPlantAreaSqm - p.minPlantAreaSqm) > 0.05
  ) {
    const oldHa = (snap.minPlantAreaSqm / 10000).toFixed(3)
    const newHa = (p.minPlantAreaSqm / 10000).toFixed(3)
    reasons.push(
      isEn
        ? `min. planting threshold changed from ${oldHa} ha to ${newHa} ha`
        : `最小起种门槛从 ${oldHa} ha 改成了 ${newHa} ha`,
    )
  }
  if (
    snap.targetDensity !== undefined &&
    p.targetDensity !== undefined &&
    Math.abs(snap.targetDensity - p.targetDensity) > 0.05
  ) {
    reasons.push(
      isEn
        ? `target density changed from ${snap.targetDensity} to ${p.targetDensity} trees/ha`
        : `目标密度从 ${snap.targetDensity} 改成了 ${p.targetDensity} 株/ha`,
    )
  }
  if (
    snap.allowOffRow !== undefined &&
    p.allowOffRow !== undefined &&
    snap.allowOffRow !== p.allowOffRow
  ) {
    reasons.push(
      isEn
        ? `row alignment switched to ${p.allowOffRow ? 'allow off-row' : 'strict row-aligned'}`
        : `树行策略改成了${p.allowOffRow ? '允许脱离树行' : '严格对行'}`,
    )
  }
  if (reasons.length === 0) return null
  if (reasons.length === 1 && snap.rev === p.editRev && Math.abs(snap.clearance - p.clearanceM) > 1e-9) {
    return isEn
      ? `${reasons[0]}, which updates stakeout points and tree counts`
      : `${reasons[0]}，放样点位和株数都会变`
  }
  return reasons.join(isEn ? '; and ' : '，且')
}

export interface Step {
  key: StepKey
  /** 1-based，显示成 ①②③ */
  no: number
  label: string
  status: StepStatus
  /** 一句话：这一步在干什么 */
  hint: string
  /** 已完成时的简短摘要，例如「1,726 块」 */
  summary?: string
  /** 可跳过的步骤（不阻塞流程） */
  optional: boolean
}

interface StepSpec {
  key: StepKey
  label: string
  hint: string
  /** 界面标「可选」角标 */
  optional: boolean
  /** 是否参与「当前步骤」计算（false = 永不成为 active） */
  blocks: boolean
}

const SPEC: StepSpec[] = [
  { key: 'data', label: '选择影像', hint: '选一份航拍正射影像（.tif）', optional: false, blocks: true },
  { key: 'range', label: '确定范围', hint: '圈出要检测的区块，或直接跑整幅', optional: true, blocks: true },
  { key: 'detect', label: '运行检测', hint: '自动找出需要补种的空地', optional: false, blocks: true },
  { key: 'review', label: '复核结果', hint: '删掉误报、改错判的类别', optional: true, blocks: true },
  { key: 'export', label: '导出交付', hint: '生成交付包与一页报告', optional: false, blocks: true },
]

/** 某一步是否已完成 */
export function isStepDone(key: StepKey, s: WorkflowInput): boolean {
  switch (key) {
    case 'data':
      return s.hasImage
    case 'range':
      // 圈选过 → 完成；跑整幅（已经检测过 / 磁盘上已有结果）也算完成。
      // 后者是"不卡死"的关键：用户选了「跳过，跑整幅」之后这一步必须自己变绿，
      // 否则他会被永远要求回去圈一个根本不打算圈的范围。
      //
      // ⚠️ `detectRunning` 也算（2026-10-24 用户反馈）：
      //    以前只有"检测跑完"才变完成，于是**检测进行中**的那几分钟里，
      //    步骤条是「02 灰着 + 03 亮着」—— 看起来像流程跳过了第 2 步。
      //    而"点了开始检测"本身就意味着范围已经定了（圈了，或明确选择跑整幅）。
      return s.hasRoi || s.detected || s.hasResult || s.detectRunning
    case 'detect':
      // 磁盘上已有历史结果时也算完成 —— 打开软件就接着上次的活干，
      // 而不是逼用户重新跑 6 分钟。
      return s.detected || s.hasResult
    case 'review':
      // 已导出也视为复核过了：导出是复核之后的事，反过来不可能。
      // 不加这条的话，用户从「更多」菜单直接导出一份，界面还会继续提示
      // "去复核"——流程倒退比不提示更糟。
      return s.reviewed || s.edited || s.exported
    case 'export':
      return s.exported && !s.exportStale
  }
}

/**
 * 算出五个步骤的状态。
 *
 * `active` 的规则：**第一个"参与流程且未完成"的步骤**（`blocks: true`）。
 *
 * ② 确定范围也参与 —— 但它的"完成"条件很宽（圈选 / 已检测 / 已有结果），
 * 所以跑整幅不会卡住；④ 复核参与但可一键跳过 —— 细节见文件头注释。
 */
export function computeSteps(s: WorkflowInput): Step[] {
  const done = (k: StepKey) => isStepDone(k, s)

  let active: StepKey | null = null
  if (s.detectRunning) {
    active = 'detect'
  } else {
    for (const spec of SPEC) {
      if (spec.blocks && !done(spec.key)) {
        active = spec.key
        break
      }
    }
  }

  return SPEC.map((spec, i) => {
    const d = done(spec.key)
    const status: StepStatus = d ? 'done' : spec.key === active ? 'active' : 'todo'
    return {
      key: spec.key,
      no: i + 1,
      label: spec.label,
      status,
      hint: spec.hint,
      optional: spec.optional,
      summary: summaryOf(spec.key, s),
    }
  })
}

function summaryOf(key: StepKey, s: WorkflowInput): string | undefined {
  switch (key) {
    case 'data':
      return s.hasImage ? '已就绪' : undefined
    case 'range':
      if (s.hasRoi) return '已圈选'
      // 没圈选却已经检测过 → 走的是"跑整幅"。给个摘要，否则这一步明明
      // 已经通过（✓），副标题还挂着「可选」，看起来像没走完。
      // `detectRunning` 也算：检测中第 2 步已经是 done（见 isStepDone），
      // 副标题必须跟着变成「未圈选」，否则「已完成 + 可选」自相矛盾。
      return s.detected || s.hasResult || s.detectRunning ? '未圈选' : undefined
    case 'detect':
      if (s.detectRunning) return '运行中'
      // 结果被删光时说"已清空"，而不是留空让人以为没跑过
      if (s.hasResult && s.gapCount === 0) return '已清空'
      return s.hasGaps ? `${s.gapCount.toLocaleString()} 块` : undefined
    case 'review':
      return s.edited ? '已修改' : undefined
    case 'export':
      if (!s.exported) return undefined
      return s.exportStale ? '需重导' : '已导出'
  }
}

/** 「当前该做什么」的形态 */
export type ActionKind =
  | 'openData'
  | 'pickRoi'
  | 'drawRoi'
  /** 画排除区（人工分区第 1 片）：区内的空地改判为非种植区 */
  | 'drawExclude'
  /** 标注树的大小（人工分区第 2 片）：告诉程序这片地是大树/刚清完的空地、中等树还是新种小苗 */
  | 'drawAge'
  /** 导入现场 GPS 小苗 KML/GeoJSON（Slice B3），自动按当前区块范围筛点 */
  | 'pickSeedlings'
  /** 清掉已圈的 Target Block，改回跑整幅（第 3 步的"反悔"入口） */
  | 'clearRoi'
  | 'detect'
  | 'boxSelect'
  | 'goExport'
  | 'export'
  | 'openOutput'

export interface NextAction {
  /** 主按钮文案 */
  label: string
  kind: ActionKind
  /** 卡片标题下的一句话：为什么要点这个 */
  body: string
  /**
   * 次按钮（0~3 个）。
   *
   * 为什么允许两个而不是一个：「确定范围」有两条路 —— 手绘、导入 KML/GeoJSON。
   * 只留一个的话，另一条路的入口就得藏进菜单（换园区时最常用的恰恰是导入 KML）。
   *
   * 为什么「确定范围」那一步给到 3 个：第三条是「跳过，跑整幅」，它和主按钮
   * 做的是同一件事（不圈范围直接检测），但必须**显式写出来** —— 用户看到
   * 主按钮「开始检测」时并不知道自己正在跳过第 2 步，会以为界面漏了东西。
   * 其余步骤仍卡在 2 个以内：主按钮 + 2 个次按钮已经是"一眼看得完"的极限。
   *
   * 第 3 步（已圈选、还没跑）也给 1 个次按钮「清除圈选，改跑整幅」——
   * 那是"圈错了想反悔"的唯一入口，见 nextAction 里 detect 分支的注释。
   */
  secondaries?: { label: string; kind: ActionKind }[]
  /** 主按钮是否禁用（例如检测中） */
  disabled?: boolean
  /** 当前处在哪一步（给卡片配色 / 标题用） */
  step: StepKey
  /** 是否已经全部走完 */
  finished: boolean
  /** 折叠成胶囊时显示的短文案 */
  pill: string
}

/**
 * 根据状态给出「下一步」。
 *
 * 文案原则：**说人话，不说术语**。
 * 「CHM 缺失」是给技术看的；用户需要知道的是"少了这个文件，水塘会被当成空地"。
 */
export function nextAction(
  s: WorkflowInput,
  exportedDir?: string | null,
  locale: 'zh' | 'en' = 'zh',
): NextAction {
  const isEn = locale === 'en'
  if (!s.hasImage) {
    return {
      step: 'data',
      finished: false,
      label: isEn ? 'Select Imagery' : '选择正射影像',
      kind: 'openData',
      pill: isEn ? 'Select Imagery' : '先选影像',
      body: isEn
        ? 'No imagery loaded yet. Choose an orthomosaic (.tif) to get started.'
        : '还没有载入影像。选一份航拍正射影像（.tif）就能开始。',
    }
  }

  if (s.detectRunning) {
    return {
      step: 'detect',
      finished: false,
      label: isEn ? 'Detecting…' : '检测中…',
      kind: 'detect',
      disabled: true,
      pill: isEn ? 'Detecting' : '检测中',
      body: isEn
        ? 'Analyzing imagery. Track live progress in the bar above (~6 min for full block).'
        : '正在分析影像。上面有进度条 —— 全量约 6 分钟，可以先干别的。',
    }
  }

  if (!s.hasRoi && !s.hasResult && !s.detected) {
    return {
      step: 'range',
      finished: false,
      label: isEn ? 'Start Detection' : '开始检测',
      kind: 'detect',
      pill: isEn ? 'Set Range' : '确定范围',
      body: isEn
        ? 'Run on the full image (~6 min), or draw/import a target block first to run twice as fast.'
        : '直接跑整幅（约 6 分钟）。想快一倍就先圈出这次要检测的区块 —— 只会分析圈内，圈完再点开始检测。',
      // 第三个次按钮「画排除区」（2026-12-05，人工分区第 1 片）：不圈范围、只扣掉几块
      // （水塘、不打算种的地）也是常见用法，入口不能藏到画完检测范围之后。
      secondaries: [
        { label: isEn ? 'Draw Range' : '圈定范围', kind: 'drawRoi' },
        { label: isEn ? 'Draw Exclusion' : '画排除区', kind: 'drawExclude' },
        { label: isEn ? 'Mark Tree Size' : '标树大小', kind: 'drawAge' },
        { label: isEn ? 'Import KML' : '导入 KML', kind: 'pickRoi' },
        { label: isEn ? 'Import Seedlings' : '导入小苗 GPS', kind: 'pickSeedlings' },
      ],
    }
  }

  if (!s.hasResult && !s.detected) {
    return {
      step: 'detect',
      finished: false,
      label: isEn ? 'Start Detection' : '开始检测',
      kind: 'detect',
      pill: isEn ? 'Start Detection' : '开始检测',
      body: isEn
        ? 'Only the selected ROI will be analyzed (much faster). Inputs are preflight-checked automatically.'
        : '只分析圈定的范围，会快很多。开始前会自动检查数据是否齐全。',
      secondaries: [{ label: isEn ? 'Clear ROI & Run Full' : '清除圈选，改跑整幅', kind: 'clearRoi' }],
    }
  }

  if (!s.reviewed && !s.edited && !s.exported) {
    if (s.gapCount === 0) {
      return {
        step: 'review',
        finished: false,
        label: isEn ? 'Run Again' : '重新检测',
        kind: 'detect',
        pill: isEn ? 'No Gaps' : '结果为空',
        body: isEn
          ? 'No gap polygons remain. Press Ctrl+Z to undo deletions, or run detection again.'
          : '当前结果里已经没有空地块了。如果是误删，按 Ctrl+Z 可以撤回；也可以重新检测一次。',
      }
    }
    return {
      step: 'review',
      finished: false,
      label: isEn ? 'Done Reviewing · Export' : '复核完成，去导出',
      kind: 'goExport',
      pill: isEn ? 'Review' : '复核结果',
      body: isEn
        ? `${s.gapCount.toLocaleString()} gaps detected. Quickly remove obvious false positives (Box Select edits groups at once), or export directly.`
        : `共 ${s.gapCount.toLocaleString()} 块空地。快速扫一遍删掉明显误报 —— 「框选多选」一次能处理一片。不改也可以直接导出。`,
      secondaries: [{ label: isEn ? 'Box Select' : '框选多选', kind: 'boxSelect' }],
    }
  }

  if (!s.exported) {
    return {
      step: 'export',
      finished: false,
      label: isEn ? 'Export Bundle' : '导出交付包',
      kind: 'export',
      pill: isEn ? 'Export' : '导出交付',
      body: isEn
        ? 'Generates Shapefiles, Esri JSON, GeoJSON, KML, GPS planting points, and a one-page report — exact files listed before export.'
        : '生成 Shapefile / KML / 放样点位 / 一页报告 —— 件数按当前数据定，导出前会在窗里逐项列出。',
    }
  }

  if (s.exportStale) {
    return {
      step: 'export',
      finished: false,
      label: isEn ? 'Re-export' : '重新导出',
      kind: 'export',
      pill: isEn ? 'Re-export' : '需重导',
      body: isEn
        ? `Since last export, ${s.exportStale} — the files on disk are outdated. Re-export before delivery.`
        : `导出之后${s.exportStale} —— 磁盘上那份交付包还是旧的，重新导出一次再拿去用。`,
    }
  }

  return {
    step: 'export',
    finished: true,
    label: isEn ? 'Open Output Folder' : '打开输出文件夹',
    kind: 'openOutput',
    pill: isEn ? 'Done' : '已完成',
    body: isEn
      ? exportedDir
        ? `Exported to ${exportedDir}. Ready for delivery or click to open folder.`
        : 'Exported and ready for delivery.'
      : exportedDir
        ? `已导出到 ${exportedDir}。可直接拷走，或点按钮打开文件夹。`
        : '已导出。可以直接拷走交付包。',
  }
}

/** 从 store 状态里取 WorkflowInput 的便捷包装（UI 层用，避免各处重复拼） */
export function toInput(p: {
  backendOnline: boolean
  gaps: unknown[]
  hasResult?: boolean
  roi: unknown | null
  detectRunning: boolean
  detected: boolean
  reviewed: boolean
  exported: boolean
  exportStale?: string | null
  manualAdded: number
  manualDeleted: number
  manualEdited: number
}): WorkflowInput {
  return {
    hasImage: p.backendOnline,
    hasGaps: p.gaps.length > 0,
    // 没显式给就用"当前有要素"兜底（旧调用方 / 测试不必改）
    hasResult: p.hasResult ?? p.gaps.length > 0,
    hasRoi: !!p.roi,
    detectRunning: p.detectRunning,
    detected: p.detected,
    edited: p.manualAdded + p.manualDeleted + p.manualEdited > 0,
    reviewed: p.reviewed,
    exported: p.exported,
    exportStale: p.exportStale ?? null,
    gapCount: p.gaps.length,
  }
}
