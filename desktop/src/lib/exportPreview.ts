/**
 * 「这次点导出会得到什么」的预览（纯函数，可被 npm test 覆盖）。
 *
 * ## 为什么要单独抽出来
 *
 * 导出对话框以前只在**导出完成之后**才列出文件名。用户在点「开始导出」之前
 * 完全不知道会得到几个文件、放在哪、有没有他要的那份 —— 于是反复点了又点，
 * 每次都要等几十秒（1,762 块要素的 Shapefile 不是瞬间出来的）。
 *
 * ## 数字从哪来（可核对，别凭文档写死）
 *
 * 权威实现在 `scripts/tile_server.py` 的 `export_bundle()`，全部文件采用编号中文名，
 * 打开文件夹最常用文件排在最前面：
 *
 * | # | 文件 | 数量 | 随数据变化 |
 * |---|---|---|---|
 * | 0 | `00-文件用途说明.md` | 1 | 否 |
 * | 1 | `01-补种勘察一页报告.html` | 1 | 否 |
 * | 2 | `02-仅可补种区-*`（ArcGIS 矢量 shp.zip + Esri JSON + RFC 7946 GeoJSON） | 3 | 否 |
 * | 3 | `03-补种放样点-*`（2 GeoJSON + 2 Shapefile + 1 KML + 1 CSV） | 6 或 0 | 取决于有没有种植网格 |
 * | 4 | `04-全部地物-*` 双坐标系 GeoJSON（WGS84 + UTM49N） | 2 | 否 |
 * | 5 | `04-全部地物-*` Shapefile 压缩包（WGS84 + UTM49N） | 2 | 否 |
 * | 6 | `04-全部地物-GoogleEarth.kml` | 1 | 否 |
 * | 7 | `按类别分包/分类-<中文名>-UTM49N-shp.zip` | **每个类别一个** | **是** |
 * | 8 | `04-全部地物汇总表.csv` | 1 | 否 |
 *
 * 第 6 项的数量直接等于"结果里出现过几个类别" —— `export_bundle` 里就是
 * `buckets.setdefault(props["cls"], [])`，而 `props_row()` 把 `cls` 取成
 * `properties["class"]`（1:1，不做归并）。所以前端用
 * `new Set(gaps.map(f => f.properties.class)).size` 算出来的数**就是**文件数，
 * 不是估算。**但它随数据变化，所以界面上要按规则描述、不能写死 1726 / 21 这类数字。**
 *
 * 第 7 项的条件是 `grid.get("plant_pitch_m")` 为真 —— 缺种植网格时
 * `export_bundle` 会跳过整组并往 `notes` 里写一句说明。
 *
 * ## 为什么不报"放样点位数"
 *
 * 点位由 Python 侧 `planting_points.generate_planting_points()` 逐格排坑算出来，
 * 前端没有等价实现（前端只有 `anchor_lon/lat`，缺 `origin_x_m/origin_y_m`，
 * 自己算会整体平移）。**算不准的数字比不写更糟** —— 用户会拿它去报苗木量。
 * 所以这里只描述"会生成"，不给数量。
 */

/** 导出包里的一个分组 = 界面上的一行 */
export interface ExportPlanGroup {
  /** 稳定 key（React 列表用，也方便测试断言） */
  key: string
  /** 这一组是什么（人类可读，禁技术术语） */
  label: string
  /** 这一组会产出几个文件 */
  files: number
  /**
   * 文件数是否**随数据变化**。
   * `true` 时界面必须把"为什么是这个数"一起说出来，否则用户会以为写死了。
   */
  variable: boolean
  /** 一句话补充（文件名 / 条件） */
  detail: string
}

export interface ExportPlanInput {
  /** 当前界面上的结果块数（store 的 `gaps.length`） */
  gapCount: number
  /** 当前结果里出现过的类别数（决定"按类别分包"的文件数） */
  classCount: number
  /** 有没有种植网格（`plantingGrid?.plant_pitch_m` 存在）—— 决定放样点位那 6 个文件 */
  hasGrid: boolean
}

export interface ExportPlan {
  groups: ExportPlanGroup[]
  /** 预计文件总数 */
  totalFiles: number
  /**
   * 会被跳过的分组（目前只有"放样点位"会因为缺种植网格而整组不生成）。
   * 界面据此给一句提醒，而不是让用户导完才发现少了一半。
   */
  skipped: string[]
}

/** 归一化一个计数：非数字 / 负数 / NaN 一律当 0 */
function count(v: number): number {
  const n = Math.trunc(Number(v))
  return Number.isFinite(n) && n > 0 ? n : 0
}

/**
 * 算出"这次导出会得到什么"。
 *
 * 规则（顺序即界面上的显示顺序，与文件夹 `00-` ~ `04-` 编号一致）：
 * 0. 文件用途说明 —— 固定 1 个（`00-文件用途说明.md`）
 * 1. 一页汇总报告 —— 固定 1 个（`01-补种勘察一页报告.html`）
 * 2. 仅可补种区（不含道路/不可种植）—— 固定 3 个（UTM49N Shapefile + ArcMap/Pro 通用 Esri JSON + WGS84 GeoJSON）
 * 3. 补种放样点位 —— 有种植网格时 6 个，否则 0 个并记进 `skipped`
 * 4. 全部地物双坐标系 GeoJSON —— 固定 2 个（WGS84 + UTM49N）
 * 5. 全部地物 Shapefile 压缩包 —— 固定 2 个（同上两套坐标）
 * 6. 全部地物 KML —— 固定 1 个
 * 7. 按类别分包 —— 每个类别 1 个（**随数据变化**）
 * 8. 全部地物汇总表 —— 固定 1 个（`04-全部地物汇总表.csv`）
 *
 * ⚠️ 这些数字全部来自 `scripts/tile_server.py::export_bundle()` 的实际产出，
 *    改那边的产出清单时**必须同步改这里**（否则预览会骗人）。
 */
export function describeExportPlan(
  input: ExportPlanInput,
  locale: 'zh' | 'en' = 'zh',
): ExportPlan {
  const gapCount = count(input.gapCount)
  const classCount = count(input.classCount)
  const hasGrid = !!input.hasGrid
  const isEn = locale === 'en'

  const groups: ExportPlanGroup[] = isEn
    ? [
        {
          key: 'readme',
          label: 'Bundle Guide (Read First)',
          files: 1,
          variable: false,
          detail: '00-README.md: explains each file and ArcGIS Pro / ArcMap 10.x import steps',
        },
        {
          key: 'report',
          label: 'One-Page Survey Report',
          files: 1,
          variable: false,
          detail: '01-Planting-Gap-Report.html: open in browser and Ctrl+P to print A4 PDF',
        },
        {
          key: 'planting-area',
          label: 'Planting Area Only (Excludes Roads / Unplantable)',
          files: 3,
          variable: false,
          detail: '02-Planting-Area-Only-*: ArcGIS Shapefile zip + Esri JSON + RFC 7946 WGS84 GeoJSON',
        },
        {
          key: 'points',
          label: 'Planting Stakeout Points & Field Nav',
          files: hasGrid ? 7 : 0,
          variable: false,
          detail: hasGrid
            ? '03-*: Offline Mobile GPS Field Nav HTML + GPS CSV + KML + ArcGIS Shapefiles & GeoJSON'
            : 'Skipped because no planting grid is present in this result',
        },
        {
          key: 'geojson',
          label: 'All Features GeoJSON (WGS84 + UTM)',
          files: 2,
          variable: false,
          detail: '04-All-Features-*: full archive including roads, water, and unplantable areas',
        },
        {
          key: 'shapefile',
          label: 'All Features Shapefile Zips',
          files: 2,
          variable: false,
          detail: '04-All-Features-*: drag-and-drop into ArcGIS (WGS84 & UTM)',
        },
        {
          key: 'kml',
          label: 'All Features KML',
          files: 1,
          variable: false,
          detail: '04-All-Features-GoogleEarth.kml: grouped by class folder for Google Earth',
        },
        {
          key: 'by-class',
          label: 'Per-Class Shapefiles',
          files: classCount,
          variable: true,
          detail:
            classCount > 0
              ? `One ArcGIS Shapefile zip per class (${classCount} classes in current result)`
              : 'No classes in current result; skipped',
        },
        {
          key: 'csv',
          label: 'All Features Summary CSV',
          files: 1,
          variable: false,
          detail: '04-All-Features-Summary.csv: one row per polygon (ID, class, area, lon/lat, audit)',
        },
      ]
    : [
        {
          key: 'readme',
          label: '文件用途说明（先看这个）',
          files: 1,
          variable: false,
          detail: '00-文件用途说明.md：写清每个文件给谁用、ArcGIS Pro / ArcMap 10.x 怎么导入',
        },
        {
          key: 'report',
          label: '一页汇总报告',
          files: 1,
          variable: false,
          detail: '01-补种勘察一页报告.html：双击用浏览器打开，可直接打印给主管',
        },
        {
          key: 'planting-area',
          label: '仅可补种区（不含道路/不可种植）',
          files: 3,
          variable: false,
          detail: '02-仅可补种区-*：ArcGIS 矢量 shp.zip + ArcMap/Pro 通用 Esri JSON + 标准 WGS84 GeoJSON',
        },
        {
          key: 'points',
          label: '补种放样点位与手机外业导航',
          files: hasGrid ? 7 : 0,
          variable: false,
          detail: hasGrid
            ? '03-*：手机离线 GPS 导航打卡 HTML + GPS 坐标表 + 导航 KML + ArcGIS 矢量与 GeoJSON'
            : '结果里没有种植规格，这一组会跳过',
        },
        {
          key: 'geojson',
          label: '全部地物地图文件（GeoJSON）',
          files: 2,
          variable: false,
          detail: '04-全部地物-*：含道路/水体/不可种植等完整存档（WGS84 与 UTM 各一份）',
        },
        {
          key: 'shapefile',
          label: '全部地物 Shapefile 压缩包',
          files: 2,
          variable: false,
          detail: '04-全部地物-*：ArcGIS 拖进去就能开（内含纯英文 .shp 防乱码），两套坐标各一个',
        },
        {
          key: 'kml',
          label: '全部地物 KML',
          files: 1,
          variable: false,
          detail: '04-全部地物-GoogleEarth.kml：Google Earth / 奥维地图按类别分文件夹查看',
        },
        {
          key: 'by-class',
          label: '按类别分包',
          files: classCount,
          // ★ 这一组随数据变化 —— 界面必须说明"为什么是这么多"
          variable: true,
          detail:
            classCount > 0
              ? `每个类别单独一个中文命名的 ArcGIS 压缩包（当前结果里有 ${classCount} 个类别）`
              : '当前结果里没有类别，这一组不会生成',
        },
        {
          key: 'csv',
          label: '全部地物汇总表',
          files: 1,
          variable: false,
          detail: '04-全部地物汇总表.csv：每块一行（编号 / 类别 / 面积 / 经纬度 / 人工修改），Excel 可开',
        },
      ]

  const skipped: string[] = []
  if (!hasGrid) {
    skipped.push(isEn ? 'Planting points (no planting grid)' : '补种放样点位（结果里没有种植规格）')
  }
  if (gapCount === 0) {
    skipped.push(isEn ? 'All (no features to export)' : '全部（当前没有结果可导出）')
  }

  const totalFiles = groups.reduce((sum, g) => sum + g.files, 0)
  return { groups, totalFiles, skipped }
}

/**
 * 从要素列表里数出"出现过几个类别"。
 *
 * 为什么要单独一个函数而不是在组件里 `new Set(...)`：
 * ① 组件里 `gaps` 可能是脏数据（`properties` 缺失 / `class` 是空串），
 *    直接在渲染里做 `.map(f => f.properties.class)` 会抛错并整块白屏；
 * ② 这个数字直接决定导出文件数，值得有自己的断言。
 *
 * 规则：只数**非空字符串**类别；缺 `properties` / 缺 `class` 的要素不计入
 * （后端 `props_row()` 会把它们兜成 `uncertain`，但那种数据本身已经不对了，
 * 这里宁可按"没这个类别"处理，也不凭空多报一个文件）。
 */
export function countClasses(
  features: ReadonlyArray<{ properties?: { class?: unknown } }> | null | undefined,
): number {
  if (!features || features.length === 0) return 0
  const seen = new Set<string>()
  for (const f of features) {
    const cls = f?.properties?.class
    if (typeof cls === 'string' && cls.trim().length > 0) seen.add(cls)
  }
  return seen.size
}
