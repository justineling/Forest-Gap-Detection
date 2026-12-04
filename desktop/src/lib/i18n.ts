import type { GapClass, PriorityGroup } from '../types'
import type { StepKey } from './workflow'

/** 支持的界面语言（中 / 英） */
export type Locale = 'zh' | 'en'

export const LOCALE_KEY = 'fgd.locale'
export const DEFAULT_LOCALE: Locale = 'zh'

/** 从 localStorage 读取用户语言偏好（非法值或 Node 环境回退为 zh） */
export function loadLocale(): Locale {
  if (typeof localStorage === 'undefined') return DEFAULT_LOCALE
  try {
    const saved = localStorage.getItem(LOCALE_KEY)
    if (saved === 'en' || saved === 'zh') return saved
  } catch {
    /* 隐私模式忽略 */
  }
  return DEFAULT_LOCALE
}

/** 持久化用户语言偏好，并同步更新 html lang 属性 */
export function saveLocale(locale: Locale): void {
  if (typeof localStorage !== 'undefined') {
    try {
      localStorage.setItem(LOCALE_KEY, locale)
    } catch {
      /* 隐私模式忽略 */
    }
  }
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.lang = locale === 'en' ? 'en' : 'zh-CN'
  }
}

/** 10 个地物类别的英文显示名（中文直接复用 CLASS_STYLES 保持唯一真值） */
const CLASS_EN: Record<GapClass, string> = {
  vacant_slot: 'Vacant Slot',
  open_patch: 'Open Patch',
  manual_add: 'Manual Add',
  uncertain: 'Uncertain',
  alley_gap: 'Alley Gap',
  manual_exclude: 'Manual Exclude',
  road: 'Road',
  water: 'Water',
  office: 'Office / Camp',
  undeveloped: 'Undeveloped',
}

const CLASS_ZH: Record<GapClass, string> = {
  vacant_slot: '株位空缺',
  open_patch: '连片空地',
  manual_add: '人工新增',
  uncertain: '不确定',
  alley_gap: '林间空隙',
  manual_exclude: '人工排除',
  road: '道路',
  water: '水体',
  office: '办公生活区',
  undeveloped: '非种植区',
}

export function classLabel(cls: GapClass, locale: Locale): string {
  return locale === 'en' ? (CLASS_EN[cls] ?? cls) : (CLASS_ZH[cls] ?? cls)
}

const GROUP_LABEL: Record<Locale, Record<PriorityGroup, string>> = {
  zh: {
    definite_plant: '确定需补种',
    review: '待复核',
    not_needed: '不计入',
    unplantable: '不可种植',
  },
  en: {
    definite_plant: 'Plantable',
    review: 'Needs Review',
    not_needed: 'Excluded',
    unplantable: 'Unplantable',
  },
}

const GROUP_HINT: Record<Locale, Record<PriorityGroup, string>> = {
  zh: {
    definite_plant: '连片空地 + 株位空缺 + 人工新增，直接用于苗木量',
    review: '证据不足，建议人工核实后再决定是否计入',
    not_needed: '正常行间空隙或人工排除，不计入补种',
    unplantable: '道路 / 水体 / 办公区 / 非种植区，已扣除',
  },
  en: {
    definite_plant: 'Open patches + vacant slots + manual additions for planting',
    review: 'Insufficient evidence; review manually before counting',
    not_needed: 'Normal inter-row alleys or manually excluded areas',
    unplantable: 'Roads, water bodies, camps, or undeveloped forest',
  },
}

export function groupLabel(group: PriorityGroup, locale: Locale): string {
  return GROUP_LABEL[locale][group]
}

export function groupHint(group: PriorityGroup, locale: Locale): string {
  return GROUP_HINT[locale][group]
}

const STEP_LABEL: Record<Locale, Record<StepKey, string>> = {
  zh: {
    data: '选择影像',
    range: '确定范围',
    detect: '运行检测',
    review: '复核结果',
    export: '导出交付',
  },
  en: {
    data: 'Select Image',
    range: 'Set Area',
    detect: 'Detect',
    review: 'Review',
    export: 'Export',
  },
}

export function stepLabel(key: StepKey, locale: Locale): string {
  return STEP_LABEL[locale][key]
}

const ZH = {
  // TopToolbar
  'tb.peepBase': '看底图',
  'tb.peepBaseTitle': '临时隐藏所有矢量图层，看清底图正射影像（快捷键：按住 H 键，松开恢复）',
  'tb.outlineOnly': '仅描边',
  'tb.outlineOnlyTitle': '仅显示多边形轮廓（空心描边），透出内部正射影像纹理，适合复核幼树/杂草',
  'tb.langTitle': '切换界面语言（中文 / English），偏好自动保存在本机',
  'tb.unitTitle': '切换全局面积单位（ha 公顷 / m² 平方米），左右面板与导出预览同步生效',
  'tb.rulesLabel': '口径',
  'tb.rulesTitle': '查看当前生效的补种口径（排坑退让、起种门槛、树行策略、密度基准）—— 修改请前往「检测参数」确认生效',
  'tb.rulesDialogTitle': '当前补种口径',
  'tb.rulesSub': '影响汇总统计、复核范围、放样点位与导出交付包，不删原始检测图斑',
  'tb.rulesDensityNote': '起种门槛按{basis} {density} 株/ha 换算（单株 {cell} m²）· 在「检测参数」修改',
  'tb.rulesBasisGrid': '检测格网实测',
  'tb.rulesBasisDesign': '目标密度',
  'tb.help': '使用说明',
  'tb.more': '更多操作',

  // MoreMenu
  'mm.groupData': '数据',
  'mm.changeData': '更换影像或结果文件…',
  'mm.changeDataDesc': '换一张航拍图，或指定已有的检测结果',
  'mm.reloadGaps': '重新载入检测结果',
  'mm.reloadGapsDesc': '从磁盘重新读一次（结果文件被外部更新时用）',
  'mm.groupTools': '工具',
  'mm.settings': '检测参数…',
  'mm.settingsDesc': '目标密度、最小起种门槛、林龄档位与高级参数',
  'mm.buildDerived': '生成高度图与林地边界…',
  'mm.buildDerivedDesc': '换园区 / 换航拍批次必做',
  'mm.addGap': '手工补画一块空地',
  'mm.addGapDesc': '算法漏掉的地方，自己画一块',
  'mm.boxSelect': '框选多选',
  'mm.boxSelectDesc': '一次选中一片，批量改类别',
  'mm.estimate': '估算可种植数量',
  'mm.estimateDesc': '按当前多边形算能种多少株',
  'mm.groupHelp': '帮助',
  'mm.openLog': '打开输出目录',
  'mm.openLogDesc': '交付包和排障日志都在这里；出错时把日志内容发给开发者',
  'mm.diagBundle': '一键导出排障诊断包 (.zip)',
  'mm.diagBundleDesc': '自动打包运行环境、配置快照与日志（不含原图），发给技术支持秒级定位问题',
  'mm.shortcuts': '快捷键',

  // LeftPanel
  'lp.title': '图层与类别',
  'lp.emptyTitle': '还没有检测结果',
  'lp.emptyDesc': '跑完检测后，这里显示需补种的块数与面积；下面的勾选决定跑完之后哪些类别显示在地图上。',
  'lp.definite': '确定需补种',
  'lp.area': '面积',
  'lp.blocks': '块',
  'lp.showSmall': '显示小块',
  'lp.hideSmall': '隐藏小块',
  'lp.filteredHint': '已按 ≥ {trees} 株（{ha}）过滤 {count} 块零星小块（{area}）',
  'lp.filteredClickTitle': '点击打开顶栏「补种口径」调整最小起种门槛与排坑退让距离',
  'lp.adjustRules': '调口径',
  'lp.kpiFoot': '左栏勾选仅控制显示与框选，绝不影响导出 · 起种门槛按{basis} {density} 株/ha 换算',
  'lp.clearance': '排坑退让距离',
  'lp.minThreshold': '最小起种门槛',
  'lp.unlimited': '不限',
  'lp.thresholdFoot': '即时生效（0 秒过滤地图 / 复核 / 放样 / 导出），不删底层检测结果。',
  'lp.selectedCount': '已选 {n} 块',
  'lp.clearSel': '取消选中',

  // RightPanel
  'rp.tabReview': '清单',
  'rp.tabValidation': '验证集',
  'rp.tabProps': '属性',
  'rp.unsampled': '未抽样',
  'rp.class': '类别',
  'rp.area': '面积',
  'rp.centroid': '质心',
  'rp.nodeDist': '距最近格点',
  'rp.confidence': '置信度',
  'rp.method': '判据来源',
  'rp.splitPoly': '切分此多边形',
  'rp.deletePoly': '删除此多边形',
  'rp.fullEst': '全园估算',
  'rp.byArea': '面积口径',
  'rp.byGrid': '排坑口径',
  'rp.activeArea': '参与面积',
  'rp.divergence': '差异',
  'rp.treesUnit': '株',

  // ReviewList
  'rv.progress': '复核进度',
  'rv.allDone': '✓ 已全部复核',
  'rv.remain': '待核 {ha}',
  'rv.mode': '模式',
  'rv.modeSimple': '简化',
  'rv.modePro': '专业',
  'rv.btnPlant': '可种',
  'rv.btnPlantSub': '确需补种',
  'rv.btnExclude': '不可种',
  'rv.btnExcludeSub': '人工排除',
  'rv.btnUncertain': '不确定',
  'rv.btnUncertainSub': '存疑待核',
  'rv.order': '排序',
  'rv.orderArea': '按面积',
  'rv.orderNearest': '就近',
  'rv.focus': '聚焦',
  'rv.valProgress': '抽检进度',
  'rv.exportVal': '导出标注结果',
  'rv.resetVal': '重来',
  'rv.reviewedTag': '已确认',
  'rv.editedTag': '已改判',
  'rv.unlabeledTag': '未标',

  // BatchBar & ToastBar
  'bb.selected': '已选 {n} 块',
  'bb.total': '合计 {area}',
  'bb.batchPlant': '批量可种',
  'bb.batchExclude': '批量不可种',
  'bb.batchUncertain': '批量不确定',
  'bb.changeTo': '改为',
  'bb.apply': '应用改判',
  'bb.delete': '删除',
  'bb.clear': '取消选择',
  'toast.undo': '撤销 (Ctrl+Z)',

  // MapCanvas
  'map.peepBanner': '正在透视底图（矢量已隐藏） · 松开 H 或点此恢复',
  'map.ctxPlant': '设为可种',
  'map.ctxExclude': '设为不可种（排除）',
  'map.ctxUncertain': '设为不确定',
  'map.ctxZoom': '缩放到此块',
  'map.ctxSplit': '切分此块',
  'map.ctxDelete': '删除此块',

  // StatusBar
  'sb.offline': '影像未连接 —— 点右上角「⋯ 更多 → 更换影像」',
  'sb.tileFail': '影像读不出来（瓦片失败）—— 点右上角「⋯ 更多 → 更换影像」',
  'sb.loaded': '影像已载入',
  'sb.loading': '影像已连接 · 正在载入',
  'sb.roiYes': '已圈选（{ha}）',
  'sb.roiNo': '未圈选（将处理整幅）',
  'sb.edits': '人工编辑',

  // NextStepCard
  'nc.stepOf': '第 {no} 步 · {label}',
  'nc.optional': '可选',
  'nc.allDone': '全部完成',
  'nc.expand': '展开 ⌃',

  // DetectSettings
  'ds.title': '检测参数',
  'ds.reset': '恢复推荐值',
  'ds.resetDone': '已恢复推荐值',
  'ds.agePreset': '林龄档位',
  'ds.density': '目标密度（1 ha = xx 株）',
  'ds.threshold': '最小起种门槛',
  'ds.advanced': '高级参数（CHM 阈值微调 · 并行进程数）',
  'ds.onlyRoi': '只检测圈选范围',
  'ds.close': '关闭',
  'ds.start': '开始检测',

  // ExportDialog
  'exp.title': '导出交付包',
  'exp.outdir': '输出目录',
  'exp.choose': '选择…',
  'exp.plantable': '可补种',
  'exp.densityClearance': '密度 / 退让',
  'exp.threshold': '起种门槛',
  'exp.scopeAudit': '范围 / 留痕',
  'exp.planTitle': '这次会生成什么',
  'exp.close': '关闭',
  'exp.openFolder': '📂 打开文件夹',
  'exp.start': '开始导出',
  'exp.reexport': '重新导出',
  'exp.busy': '导出中…',

  // WelcomeWizard
  'wiz.title': '开始使用',
  'wiz.subtitle': '油棕园空地智能检测 · 先告诉软件你的数据在哪',
  'wiz.step1': '选择正射影像',
  'wiz.req': '必填',
  'wiz.step2': '选择检测结果',
  'wiz.opt': '可选',
  'wiz.cancel': '取消',
  'wiz.start': '开始使用 →',
  'wiz.starting': '正在启动…',
} as const

export type MsgKey = keyof typeof ZH

const EN: Record<MsgKey, string> = {
  // TopToolbar
  'tb.peepBase': 'Base Map',
  'tb.peepBaseTitle': 'Temporarily hide all vector layers to inspect orthomosaic (Hold H key)',
  'tb.outlineOnly': 'Outline',
  'tb.outlineOnlyTitle': 'Show polygon outlines only to inspect underlying canopy & weeds',
  'tb.langTitle': 'Switch UI language (中文 / English); preference is saved locally',
  'tb.unitTitle': 'Toggle global area unit (ha / m²) across all panels',
  'tb.rulesLabel': 'Rules',
  'tb.rulesTitle': 'View active planting rules (edge clearance, min threshold, row alignment & density basis) — edit in Detection Settings',
  'tb.rulesDialogTitle': 'Active Planting Rules',
  'tb.rulesSub': 'Affects stats, review pool, stakeout points & export deliverables (non-destructive)',
  'tb.rulesDensityNote': 'Threshold converted by {basis} {density} trees/ha ({cell} m²/tree) · edit in Detection Settings',
  'tb.rulesBasisGrid': 'detected grid',
  'tb.rulesBasisDesign': 'target density',
  'tb.help': 'Help',
  'tb.more': 'More actions',

  // MoreMenu
  'mm.groupData': 'Data',
  'mm.changeData': 'Change Image or Results…',
  'mm.changeDataDesc': 'Select another orthomosaic or existing detection GeoJSON',
  'mm.reloadGaps': 'Reload Detection Results',
  'mm.reloadGapsDesc': 'Reload results from disk if updated externally',
  'mm.groupTools': 'Tools',
  'mm.settings': 'Detection Settings…',
  'mm.settingsDesc': 'Target density, min planting threshold, age preset & advanced options',
  'mm.buildDerived': 'Build CHM & Forest Mask…',
  'mm.buildDerivedDesc': 'Required when switching plantation block or flight batch',
  'mm.addGap': 'Draw Gap Manually',
  'mm.addGapDesc': 'Trace a missed planting gap on the map',
  'mm.boxSelect': 'Box Select',
  'mm.boxSelectDesc': 'Select multiple polygons at once for batch edit',
  'mm.estimate': 'Estimate Planting Count',
  'mm.estimateDesc': 'Simulate grid planting points for current gaps',
  'mm.groupHelp': 'Help',
  'mm.openLog': 'Open Output Folder',
  'mm.openLogDesc': 'Deliverables and diagnostic logs are stored here',
  'mm.diagBundle': 'Export Diagnostic Bundle (.zip)',
  'mm.diagBundleDesc': 'Packages environment info, config snapshots, and logs (no imagery) for fast support',
  'mm.shortcuts': 'Shortcuts',

  // LeftPanel
  'lp.title': 'Layers & Classes',
  'lp.emptyTitle': 'No detection results yet',
  'lp.emptyDesc': 'Run detection to view plantable counts & area; toggles below control layer visibility.',
  'lp.definite': 'Plantable Gaps',
  'lp.area': 'Area',
  'lp.blocks': 'gaps',
  'lp.showSmall': 'Show small',
  'lp.hideSmall': 'Hide small',
  'lp.filteredHint': 'Filtered {count} small gaps ({area}) below ≥ {trees} trees ({ha})',
  'lp.filteredClickTitle': 'Click to open global Planting Rules in the top toolbar',
  'lp.adjustRules': 'Rules',
  'lp.kpiFoot': 'Left checkboxes only control display & box-select (never alters export) · threshold per {basis} {density} trees/ha',
  'lp.clearance': 'Edge Clearance',
  'lp.minThreshold': 'Min Planting Threshold',
  'lp.unlimited': 'All',
  'lp.thresholdFoot': 'Applies instantly (map / review / points / export) without deleting raw detections.',
  'lp.selectedCount': '{n} selected',
  'lp.clearSel': 'Clear Selection',

  // RightPanel
  'rp.tabReview': 'Review',
  'rp.tabValidation': 'Validation',
  'rp.tabProps': 'Props',
  'rp.unsampled': 'Unsampled',
  'rp.class': 'Class',
  'rp.area': 'Area',
  'rp.centroid': 'Centroid',
  'rp.nodeDist': 'Grid Dist',
  'rp.confidence': 'Confidence',
  'rp.method': 'Method',
  'rp.splitPoly': 'Split Polygon',
  'rp.deletePoly': 'Delete Polygon',
  'rp.fullEst': 'Plantation Estimate',
  'rp.byArea': 'By Area',
  'rp.byGrid': 'By Grid',
  'rp.activeArea': 'Active Area',
  'rp.divergence': 'Divergence',
  'rp.treesUnit': 'trees',

  // ReviewList
  'rv.progress': 'Progress',
  'rv.allDone': '✓ All reviewed',
  'rv.remain': 'Left {ha}',
  'rv.mode': 'Mode',
  'rv.modeSimple': 'Simple',
  'rv.modePro': 'Pro',
  'rv.btnPlant': 'Plantable',
  'rv.btnPlantSub': 'Needs planting',
  'rv.btnExclude': 'Exclude',
  'rv.btnExcludeSub': 'Manual exclude',
  'rv.btnUncertain': 'Uncertain',
  'rv.btnUncertainSub': 'Flag for check',
  'rv.order': 'Sort',
  'rv.orderArea': 'By Area',
  'rv.orderNearest': 'Nearest',
  'rv.focus': 'Focus',
  'rv.valProgress': 'Sample Progress',
  'rv.exportVal': 'Export Labels',
  'rv.resetVal': 'Reset',
  'rv.reviewedTag': 'Confirmed',
  'rv.editedTag': 'Changed',
  'rv.unlabeledTag': 'Todo',

  // BatchBar & ToastBar
  'bb.selected': '{n} selected',
  'bb.total': 'Total {area}',
  'bb.batchPlant': 'Batch Plantable',
  'bb.batchExclude': 'Batch Exclude',
  'bb.batchUncertain': 'Batch Uncertain',
  'bb.changeTo': 'Set to',
  'bb.apply': 'Apply',
  'bb.delete': 'Delete',
  'bb.clear': 'Clear',
  'toast.undo': 'Undo (Ctrl+Z)',

  // MapCanvas
  'map.peepBanner': 'Peeking Base Map (Vectors Hidden) · Release H or click to restore',
  'map.ctxPlant': 'Mark Plantable',
  'map.ctxExclude': 'Mark Excluded',
  'map.ctxUncertain': 'Mark Uncertain',
  'map.ctxZoom': 'Zoom to Gap',
  'map.ctxSplit': 'Split Gap',
  'map.ctxDelete': 'Delete Gap',

  // StatusBar
  'sb.offline': 'Image offline — Open More → Change Image',
  'sb.tileFail': 'Image tile read failed — Re-select image in More menu',
  'sb.loaded': 'Image Ready',
  'sb.loading': 'Connected · Loading tiles',
  'sb.roiYes': 'Selected ({ha})',
  'sb.roiNo': 'Full Image',
  'sb.edits': 'Edits',

  // NextStepCard
  'nc.stepOf': 'Step {no} · {label}',
  'nc.optional': 'Optional',
  'nc.allDone': 'Completed',
  'nc.expand': 'Expand ⌃',

  // DetectSettings
  'ds.title': 'Detection Settings',
  'ds.reset': 'Reset Defaults',
  'ds.resetDone': 'Defaults restored',
  'ds.agePreset': 'Palm Age Preset',
  'ds.density': 'Target Density (trees / ha)',
  'ds.threshold': 'Min Planting Threshold',
  'ds.advanced': 'Advanced (CHM Thresholds · Workers)',
  'ds.onlyRoi': 'Detect within selected ROI only',
  'ds.close': 'Close',
  'ds.start': 'Start Detection',

  // ExportDialog
  'exp.title': 'Export Deliverable Bundle',
  'exp.outdir': 'Output Folder',
  'exp.choose': 'Browse…',
  'exp.plantable': 'Plantable',
  'exp.densityClearance': 'Density / Clearance',
  'exp.threshold': 'Min Threshold',
  'exp.scopeAudit': 'Scope / Edits',
  'exp.planTitle': 'Files to be generated',
  'exp.close': 'Close',
  'exp.openFolder': '📂 Open Folder',
  'exp.start': 'Export Now',
  'exp.reexport': 'Re-export',
  'exp.busy': 'Exporting…',

  // WelcomeWizard
  'wiz.title': 'Get Started',
  'wiz.subtitle': 'Oil Palm Gap Detection · Select your orthomosaic to begin',
  'wiz.step1': 'Select Orthomosaic',
  'wiz.req': 'Required',
  'wiz.step2': 'Select Existing Results',
  'wiz.opt': 'Optional',
  'wiz.cancel': 'Cancel',
  'wiz.start': 'Start →',
  'wiz.starting': 'Starting…',
}

export const MESSAGES: Record<Locale, Record<MsgKey, string>> = { zh: ZH, en: EN }

/** 翻译并做轻量 `{var}` 插值 */
export function t(
  locale: Locale,
  key: MsgKey,
  vars?: Record<string, string | number>,
): string {
  let str = MESSAGES[locale]?.[key] ?? MESSAGES.zh[key] ?? key
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      str = str.split(`{${k}}`).join(String(v))
    }
  }
  return str
}
