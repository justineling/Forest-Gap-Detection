import { ALL_CLASSES, CLASS_STYLES, GROUP_META, GROUP_ORDER } from './classes'
import { classLabel, groupHint, groupLabel, type Locale } from './i18n'
import type { GapClass } from '../types'

/**
 * 三份帮助内容（左栏 / 右栏 / header）。
 *
 * ## 为什么单独一个文件
 *
 * 帮助文案是**最容易和界面脱节**的东西：改一次类别名、加一个分组，
 * 弹窗里还写着旧词，用户就更困惑了。所以：
 *   · 类别名、分组名一律**从 `classes.ts` 读**（单一事实来源）
 *   · 这里只补充"这个词是什么意思"（界面放不下的解释）
 *
 * ## 写作原则
 *
 * 用现场能懂的话，不用算法术语。比如不写"ExG 阈值"，写"颜色判据"；
 * 不写"连通域"，写"连成一片"。
 */

export interface HelpItem {
  term: string
  desc: string
}

export interface HelpSection {
  h: string
  items: HelpItem[]
}

export interface HelpDoc {
  title: string
  /** 顶部一句话：这个面板是干什么的 */
  intro: string
  sections: HelpSection[]
}

/** 8 类的通俗解释（label 不在这里写，从 CLASS_STYLES 取） */
const CLASS_MEANING: Record<GapClass, string> = {
  vacant_slot:
    '按种植网格推算，这里本该有一棵树、实际没有。多为单株死亡或漏种，面积通常几十平方米。',
  open_patch:
    '连续多株缺失、连成一片的空地。补种时要按网格整片排坑，是苗木量的主要来源。',
  alley_gap:
    '正常行间 / 株间的缝隙，不是缺树。业务上不补种，所以默认不在地图上显示。',
  uncertain:
    '证据不足（被草盖住、影像模糊、或高度数据缺失），算法拿不准。需要人看一眼决定，默认隐藏。',
  road: '硬化路面或土路。不可种植，面积已从需补种口径里扣除。',
  water: '水塘、沟渠。不可种植。含藻类的绿水塘颜色上不像水，靠高度和语义分割识别。',
  office: '房屋、硬化场院、泵房一类。不可种植。',
  undeveloped:
    '未开发的天然林 / 次生林，不属于你的种植区。识别出来是为了**别把它算成可补种**。',
  manual_add: '你自己手工补画的地块。算法没找到，但你知道那里是空地。',
  manual_exclude:
    '人工复核排除的地块（简化模式按 2 或下拉选择）。不计入需补种口径，也不会排坑放样。',
}

// ---------------------------------------------------------------------------
// 左栏：图层与类别
// ---------------------------------------------------------------------------
export const LEFT_HELP: HelpDoc = {
  title: '图层与类别 · 说明',
  intro:
    '这一栏控制"地图上显示什么"。它不改数据，只改显示 —— 勾掉一类只是看不见，不会删除。',
  sections: [
    {
      h: '这一栏怎么用',
      items: [
        {
          term: '勾选框',
          desc:
            '决定该类是否画在地图上。默认只勾「确定需补种」这一组（连片空地 + 株位空缺 + 人工新增）' +
            '—— 一上来就显示 1,700 多块会看不清园区本身。勾分组会连带勾上组内所有类别。',
        },
        {
          term: '右侧的数字',
          desc: '「块数 · 面积」。例如「420 · 128,340 m²」= 这一类有 420 块，合计 12.8 公顷。',
        },
        {
          term: '顶部的「确定需补种」',
          desc:
            '这个分组含三类：连片空地 + 株位空缺 + 人工新增（你自己补画的那些）。' +
            '只有这组能直接拿去算苗木量，其余类别要么不补、要么待定。',
        },
        {
          term: '⚠️ 框选只认勾上的类别',
          desc: '这是防误删护栏：隐藏的道路、水体就算被框住也不会被选中。要批量改它们，先在这一栏勾上。',
        },
      ],
    },
    {
      h: '四个业务分组',
      items: GROUP_ORDER.map((g) => ({
        term: GROUP_META[g].label,
        desc: GROUP_META[g].hint,
      })),
    },
    {
      h: '每个类别是什么意思',
      items: ALL_CLASSES.map((c) => ({
        term: CLASS_STYLES[c].label,
        desc: CLASS_MEANING[c] ?? '',
      })),
    },
    {
      h: '排坑退让距离',
      items: [
        {
          term: '它是什么',
          desc: '补种点位距离空地「边界」要退让多少米。它只影响放样点位（挖坑的位置），不影响地块本身。',
        },
        {
          term: '为什么需要',
          desc:
            '空地边界画的是「树冠外缘」，不是「树干位置」。树冠半径约 4.5~8.3 m，' +
            '如果贴着边界排点，坑会落在已有树冠底下 —— 挖了也长不好。',
        },
        {
          term: '0.5 m（默认）',
          desc: '业务拍板的档位。实测：改成 2 m 会让 123 块窄条单行缺株带完全排不出点。',
        },
        {
          term: '1.0 m / 2.0 m',
          desc: '1.0 m 适合边界贴得比较紧的地块；2.0 m 很保守，株数会明显偏少。',
        },
        {
          term: '对结果的影响',
          desc: '退让越大，能排的点越少，报告里的苗木量跟着变。改这个不需要重跑检测，只重算点位。',
        },
      ],
    },
  ],
}

// ---------------------------------------------------------------------------
// 右栏：复核 + 属性
// ---------------------------------------------------------------------------
export const RIGHT_HELP: HelpDoc = {
  title: '复核与属性 · 说明',
  intro:
    '左边「复核」是按面积从大到小过一遍所有地块；右边「属性」是选中某一块后看它的细节、改它的类别。',
  sections: [
    {
      h: '复核清单怎么用',
      items: [
        {
          term: '为什么按面积降序',
          desc:
            '二八定律：前 30 个大斑块通常占了 80% 的争议面积。从大到小过一遍，' +
            '比随机点效率高一个量级。',
        },
        {
          term: '排序（按面积 / 就近）',
          desc:
            '「按面积」按大斑块降序优先处理主要面积；「就近」减少地图来回飞，' +
            '在就近模式下按 N 键可直接跳到离当前最近的未复核地块。',
        },
        {
          term: '筛选（全部 / 待复核 / 已改过 / 人工新增）',
          desc:
            '「待复核」是证据不足的那些，最该先看。「已改过」是你动过手的地块，' +
            '交付前复查一遍防止改错。',
        },
        {
          term: '最小面积',
          desc: '只看大于某个面积的地块。除了 100 / 500 / 1000 三档，右边还能填任意值（输入即生效）。',
        },
        {
          term: '点一行会怎样',
          desc:
            '地图自动飞过去并高亮。如果该类别当前是隐藏的，会**先帮你打开**再飞 —— ' +
            '否则飞过去是一片空白。',
        },
        {
          term: '为什么只显示 200 行',
          desc: '1,700 多行全渲染会让面板滚动卡顿。用筛选缩小范围，比硬滚到底快。',
        },
      ],
    },
    {
      h: '复核模式（简化 / 专业）',
      items: [
        {
          term: '简化模式（默认）',
          desc:
            '只有 3 个键：1 可种（确需补种）/ 2 不可种（人工排除）/ 3 不确定（存疑）。' +
            '按下后自动跳到下一块未复核地块，无需手动滚列表。',
        },
        {
          term: '专业模式',
          desc:
            '保留数字键 1–9 细分改判，对应左面板渲染顺序的 9 个类别。' +
            '适合需要精细归类（如区分道路与水体、株位空缺与连片空地）的场景。',
        },
      ],
    },
    {
      h: '三种改法',
      items: [
        {
          term: '改类别（这块其实是道路）',
          desc: '选中后，在「属性」里改类别下拉框。改完会留痕，报告里能看到原判是什么。',
        },
        {
          term: '删除（这块是误报）',
          desc: '选中后按 Delete，或点属性面板的「删除此多边形」。也可以框选一片批量删。',
        },
        {
          term: '补画（算法漏了）',
          desc: '「⋯ 更多 → 手工补画一块空地」，在地图上点几个顶点、双击闭合。画错了右键取消。',
        },
        {
          term: '拖拽顶点改边界',
          desc: '选中一块后，直接拖它的顶点。一次拖动只算一步撤销（不会把额度用光）。',
        },
      ],
    },
    {
      h: '框选与批量',
      items: [
        {
          term: '框选多选',
          desc:
            '在地图上拖一个矩形，框住的块全部选中。**只命中当前勾选可见的类别** —— ' +
            '隐藏的道路水体不会被误选。',
        },
        {
          term: '加选 / 减选',
          desc: '按住 Shift 或 Ctrl 点某一块，可以加进选中或从选中里去掉。',
        },
        {
          term: '批量操作算一步',
          desc: '框选 40 块一次删除，按一次 Ctrl+Z 就全部回来，不用按 40 次。',
        },
      ],
    },
    {
      h: '撤销与重做',
      items: [
        {
          term: 'Ctrl+Z / Ctrl+Y',
          desc: '撤销 / 重做。最多 40 步，右上角的 ↶ ↷ 后面显示还能撤/重做几步。',
        },
        {
          term: '什么算一步',
          desc:
            '单块删除、单块改判、画一个多边形、一次批量操作，各算一步。' +
            '拖拽顶点时整次拖动算一步。',
        },
        {
          term: '换数据会清空历史',
          desc: '撤销到"上一批数据"没有意义，所以重新载入结果后撤销栈会清空。',
        },
      ],
    },
  ],
}

// ---------------------------------------------------------------------------
// header：整体导航
// ---------------------------------------------------------------------------
export const HEADER_HELP: HelpDoc = {
  title: '这个软件怎么用 · 说明',
  intro:
    '整个软件是五步流程。你不需要记住按钮在哪 —— 地图下方那条命令条永远只告诉你"下一步做什么"。',
  sections: [
    {
      h: '五步流程',
      items: [
        {
          term: '① 选择影像',
          desc: '选无人机拍的正射图（.tif）。只需要选一次，以后打开自动记住。',
        },
        {
          term: '② 确定范围（可选）',
          desc:
            '圈出这次要检测的区块，或导入 KML / GeoJSON。不圈也能跑，就是慢一倍：' +
            '整幅约 6 分钟，圈定约 3 分钟。',
        },
        {
          term: '③ 运行检测',
          desc:
            '点之前会先做一次"体检"（一秒）：缺关键文件会提示，不会让你白等 6 分钟。' +
            '跑的时候顶部有进度条，可以继续看图、翻图层。',
        },
        {
          term: '④ 复核结果',
          desc: '看一遍算法找出来的空地，删掉误报、改错判的类别。不改也能直接导出。',
        },
        {
          term: '⑤ 导出交付',
          // ⚠️ 不要写死文件数：`ExportDialog` 的注释明确"不写死 21 个文件这类数字"，
          //    而这里曾经写死 21、实际导出 15（缺 CHM 时会跳过放样点位）——
          //    用户按 21 核对交付包，少 6 个就来追问。数字交给导出窗逐项列出。
          desc: '生成 10~20 个文件（按当前数据定）：Shapefile、KML、放样点位、一页报告。导出前会在窗里逐项列出。',
        },
      ],
    },
    {
      h: '右上角的图标',
      items: [
        {
          term: '状态灯（绿 / 红）',
          desc: '影像服务是否就绪。红的点一下会重新探测；仍未连上就换影像。',
        },
        {
          term: '↶ 3 / ↷ 1',
          desc: '撤销 / 重做。数字是可撤 / 可重做的步数，点一下执行。',
        },
        {
          term: '? ',
          desc: '就是当前这个说明。',
        },
        {
          term: '⋯ 更多',
          desc:
            '换影像或结果文件、重新载入结果、检测参数（进程数 / 目标密度 / 树龄档位）、' +
            '手工补画、框选多选、估算可种植数量、打开输出目录。',
        },
      ],
    },
    {
      h: '鼠标与键盘',
      items: [
        {
          term: '右键',
          desc: '画范围 / 补画空地时，右键取消当前正在画的图形（不用去按 Esc）。',
        },
        {
          term: 'Esc',
          desc: '退出当前工具、取消选择、关闭弹窗。',
        },
        {
          term: '双击',
          desc: '画多边形时双击闭合。',
        },
        {
          term: 'Ctrl+Z / Ctrl+Y',
          desc: '撤销 / 重做。光标在输入框里时让位给输入框，不会误删地块。',
        },
        {
          term: 'Delete',
          desc: '删除选中的地块（可多选）。',
        },
        {
          term: '1 / 2 / 3（复核简化模式）',
          desc: '1 可种（确需补种）/ 2 不可种（人工排除）/ 3 不确定，按下自动跳下一块。',
        },
        {
          term: '1–9（复核专业模式）',
          desc: '按左栏顺序直接改判为具体的 9 个类别，改完自动跳下一块。',
        },
        {
          term: '按住 H',
          desc: '临时隐藏所有矢量图层看清底图正射影像，松开立即恢复；工具栏也有「看底图」按钮。',
        },
        {
          term: 'N',
          desc: '复核「就近」模式下，按 N 跳到离当前选中地块最近的未复核地块。',
        },
        {
          term: 'Shift / Ctrl + 点击',
          desc: '加选 / 减选。',
        },
      ],
    },
  ],
}

// ---------------------------------------------------------------------------
// English Help Content
// ---------------------------------------------------------------------------
const CLASS_MEANING_EN: Record<GapClass, string> = {
  vacant_slot:
    'A single missing palm spot predicted by the planting lattice, typically a few dozen square meters.',
  open_patch:
    'Contiguous multi-palm bare area. Requires grid-based planting point layout and drives seedling demand.',
  alley_gap:
    'Normal inter-row / inter-palm spacing rather than a missing tree. Hidden by default.',
  uncertain:
    'Insufficient visual or height evidence (grass cover, blur, or missing CHM). Review manually before counting.',
  road: 'Paved or dirt road. Unplantable and excluded from planting area totals.',
  water: 'Ponds, ditches, and waterways. Unplantable; algae-covered water is filtered via CHM and segmentation.',
  office: 'Buildings, yards, pump houses, and infrastructure. Unplantable.',
  undeveloped: 'Natural or secondary forest outside the plantation block. Excluded from planting counts.',
  manual_add: 'Manually drawn gap polygon added during visual review.',
  manual_exclude: 'Manually excluded polygon (shortcut 2 in Quick mode). Omitted from planting area and stakeout points.',
}

const LEFT_HELP_EN: HelpDoc = {
  title: 'Layers & Classes · Guide',
  intro:
    'Controls what is visible on the map without modifying data. Unchecking a class only hides it.',
  sections: [
    {
      h: 'How to Use This Panel',
      items: [
        {
          term: 'Checkboxes',
          desc: 'Toggle visibility per group or class. Only "Definite Replant" is checked by default to keep the map readable.',
        },
        {
          term: 'Counts & Area',
          desc: 'Shown as "count · area" (e.g. 420 · 12.8 ha).',
        },
        {
          term: 'Box Select Guard',
          desc: 'Box selection only hits currently visible classes so hidden roads or water are never accidentally edited.',
        },
      ],
    },
    {
      h: 'Four Business Tiers',
      items: GROUP_ORDER.map((g) => ({
        term: groupLabel(g, 'en'),
        desc: groupHint(g, 'en'),
      })),
    },
    {
      h: 'Feature Classes',
      items: ALL_CLASSES.map((c) => ({
        term: classLabel(c, 'en'),
        desc: CLASS_MEANING_EN[c] ?? '',
      })),
    },
    {
      h: 'Edge Clearance',
      items: [
        {
          term: 'What it is',
          desc: 'Minimum distance (meters) from the gap boundary when placing planting points. Only affects stakeout points, not gap polygons.',
        },
        {
          term: '0.5 m (Default)',
          desc: 'Recommended production setting. Gap polygons trace canopy edges rather than trunks, so 0.5 m preserves narrow single-row gaps.',
        },
        {
          term: '1.0 m / 2.0 m',
          desc: 'More conservative buffers that reduce total planting points; recalculates immediately without re-running detection.',
        },
      ],
    },
  ],
}

const RIGHT_HELP_EN: HelpDoc = {
  title: 'Review & Inspector · Guide',
  intro:
    'Use "Review" to walk through gaps by area or proximity; use "Inspector" to view details and edit the selected polygon.',
  sections: [
    {
      h: 'Review List',
      items: [
        {
          term: 'Sort by Area / Nearest',
          desc: 'Area-descending tackles the largest 20% of patches first; Nearest mode lets you press N to jump to the closest unreviewed gap.',
        },
        {
          term: 'Filters',
          desc: 'Filter by All, Needs Review, Edited, or Manual Added, plus a minimum area threshold.',
        },
        {
          term: 'Click to Fly',
          desc: 'Clicking a row flies the map to the polygon and automatically unhides its class if hidden.',
        },
      ],
    },
    {
      h: 'Review Modes (Quick / Pro)',
      items: [
        {
          term: 'Quick Mode (Default)',
          desc: 'Three keys: 1 Plantable / 2 Exclude / 3 Uncertain. Automatically advances to the next unreviewed gap.',
        },
        {
          term: 'Pro Mode',
          desc: 'Keys 1–9 assign specific classes directly in left-panel order.',
        },
      ],
    },
    {
      h: 'Editing & Undo',
      items: [
        {
          term: 'Edit / Delete / Draw',
          desc: 'Change class in Inspector, press Delete to remove false positives, drag vertices to refine boundaries, or draw missing gaps via "More → Draw Gap".',
        },
        {
          term: 'Box Select & Batch',
          desc: 'Drag a box on the map to select multiple visible polygons; Shift/Ctrl+click toggles items. Batch edits undo in a single Ctrl+Z.',
        },
        {
          term: 'Undo / Redo (40 steps)',
          desc: 'Ctrl+Z / Ctrl+Y steps backward or forward up to 40 actions.',
        },
      ],
    },
  ],
}

const HEADER_HELP_EN: HelpDoc = {
  title: 'How to Use · Quick Guide',
  intro:
    'Follow the 5-step workflow. The bottom command bar always highlights the next recommended action.',
  sections: [
    {
      h: '5-Step Workflow',
      items: [
        { term: '1. Select Imagery', desc: 'Pick a drone orthomosaic (.tif). Saved automatically for future sessions.' },
        { term: '2. Set Range (Optional)', desc: 'Draw a target block or import KML/GeoJSON to halve runtime, or run the full image.' },
        { term: '3. Run Detection', desc: 'Runs a quick preflight check, then detects gaps with a live progress bar.' },
        { term: '4. Review Results', desc: 'Verify large or uncertain gaps, exclude false positives, or draw missed areas.' },
        { term: '5. Export Bundle', desc: 'Generates ArcGIS Shapefiles, Esri JSON, GeoJSON, KML, GPS planting points, and a printable one-page report.' },
      ],
    },
    {
      h: 'Mouse & Keyboard Shortcuts',
      items: [
        { term: 'Right-click', desc: 'Cancels active drawing, or opens quick actions on a polygon.' },
        { term: 'Esc', desc: 'Exits the current tool, clears selection, or closes dialogs.' },
        { term: 'Ctrl+Z / Ctrl+Y', desc: 'Undo / Redo.' },
        { term: 'Delete', desc: 'Deletes selected polygon(s).' },
        { term: '1 / 2 / 3 (Quick) or 1–9 (Pro)', desc: 'Reclassify the selected polygon and advance.' },
        { term: 'Hold H', desc: 'Temporarily hides all vector overlays to inspect the raw orthomosaic.' },
        { term: 'N', desc: 'Jumps to the nearest unreviewed gap in Nearest sort mode.' },
      ],
    },
  ],
}

export function getHelpDoc(kind: 'left' | 'right' | 'header', locale: Locale = 'zh'): HelpDoc {
  if (locale === 'en') {
    if (kind === 'left') return LEFT_HELP_EN
    if (kind === 'right') return RIGHT_HELP_EN
    return HEADER_HELP_EN
  }
  if (kind === 'left') return LEFT_HELP
  if (kind === 'right') return RIGHT_HELP
  return HEADER_HELP
}
