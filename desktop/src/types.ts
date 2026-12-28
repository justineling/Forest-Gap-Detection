import type { ChmPreset } from './lib/chm'

/**
 * 领域类型定义。
 *
 * 与 Python 侧输出（`output/wgr17-final-gaps.geojson`）以及
 * `docs/01-需求与架构/推理服务契约.md` 的 schema 保持一致。
 */

/** 算法输出的 8 个类别 + 1 个人工新增类别（v0.4 新增，见 PRD 附录 C · R-P1-8） */
export type GapClass =
  | 'vacant_slot' // 株位空缺
  | 'alley_gap' // 林间空隙（正常行间缝隙，无需补种）
  | 'open_patch' // 连片空地
  | 'uncertain' // 不确定（需人工核实）
  | 'road' // 道路
  | 'water' // 水体
  | 'office' // 办公生活区
  | 'undeveloped' // 非种植区（未开发林）
  | 'manual_add' // 人工新增
  | 'manual_exclude' // 人工排除（U4 新增：简化模式设为不可种）

/** 三档业务口径（`summary.by_priority`） */
export type PriorityGroup = 'definite_plant' | 'review' | 'not_needed' | 'unplantable'

export interface GapProps {
  gap_id: string
  class: GapClass
  class_label?: string
  class_confidence?: number
  class_method?: string
  class_reason?: string
  area_sqm: number
  centroid_utm?: [number, number]
  /** R12：仅「用全局原点分类」的空地是绝对整数格号；局部相位（local / cells）为 null */
  grid_cell?: [number, number] | null
  node_distance_m?: number | null
  coverage_ratio?: number
  elongation?: number
  /** U4：简化模式或复核标记已复核（独立于 edited，避免影响放样优先级） */
  reviewed?: boolean
  slot_score?: number | null
  patch_score?: number | null
  /** 人工编辑留痕 */
  edited?: boolean
  edited_by?: string
  original_class?: GapClass
  source?: 'algo' | 'manual'
  /**
   * 重跑后重放改判时写入：这条要素的人工类别是从哪个旧 gap_id 重放过来的。
   * 用于事后核对"这次重放是不是猜错了"（见 `lib/mergeEdits.ts`）。
   */
  replayed_from?: string
  /**
   * 这块空地自己的格网相位（2026-11-04，Python finalize 按周围树冠顶点定的）。
   * 园区分块种植、各块起点相位不同，全局只用一个原点会与真实树位完全对不上；
   * 有它时前端排坑 / 株位点用它，与 Python 放样点逐株一致。
   */
  lattice_phase?: 'local' | 'global' | 'cells'
  lattice_origin_lonlat?: [number, number]
  lattice_coherence?: number
  lattice_support?: number
  /**
   * R13：单圆求相位失败的大空地，按世界坐标 80 m 单元分别定相位。
   * 每个单元一个原点；`rect_lonlat` 是该单元四角投影回经纬度后的外接矩形，
   * 前端（没有 UTM 变换）据此判断放样点属于哪个单元。
   */
  lattice_cells?: LatticeCell[]
  /** Phase 3（Layer 2 点锚定裁剪）产出的实排点数与追溯字段 */
  gap_point_count?: number
  point_anchored?: boolean
  orig_area_sqm?: number
  orig_gap_id?: string
}

/** R13 分单元相位的单元记录（与 Python `_lattice_cells_for_gap` 对应） */
export interface LatticeCell {
  cell: [number, number]
  origin_utm: [number, number]
  origin_lonlat: [number, number]
  rect_lonlat: [number, number, number, number]
  coherence: number
  support: number
  source: 'own' | 'nearest'
}

/** 最小 GeoJSON 类型（不引 @types/geojson，避免多余依赖） */
export type Position = [number, number]
export interface PolygonGeometry {
  type: 'Polygon'
  coordinates: Position[][]
}
export interface MultiPolygonGeometry {
  type: 'MultiPolygon'
  coordinates: Position[][][]
}
export type GapGeometry = PolygonGeometry | MultiPolygonGeometry

/**
 * 人工分区（ADR 0001 / 人工分区圈选 MVP，2026-12-05）。
 *
 * 检测范围不在这里 —— 它沿用 `roi`（Polygon，画多块时是 MultiPolygon），整条 ROI 链路
 * （任务保存、useRoi 开关、瓦片跳过、指纹）都现成。这里只放"范围内的先验"：
 * - 第 1 片 `exclude`（排除区：红框内空地改判为非种植区）；
 * - 第 2 片 `age`（树龄分区：框内按用户标注的大树/空地、中等树或新种小苗来认树，覆盖自动判断）；
 * - 第 3 片 `exclude` + `as: 'road' | 'water'`（已知道路 / 已知水体：最高优先级写入并切开空地）。
 */
export type ZoneKind = 'exclude' | 'age'
export type ZoneAge = 'young' | 'mid' | 'mature'
/** 排除区可选的已知地物类型（写入 GeoJSON `properties.as`；普通不种不写该字段保持旧格式兼容） */
export type ZoneExcludeAs = 'road' | 'water'
/** 前端 UI 用的排除区三选一模式（undeveloped = 普通排除区） */
export type ExcludeMode = 'undeveloped' | ZoneExcludeAs
export interface Zone {
  /** 任务内唯一，`X1`、`X2`…（排除区/道路/水体）或 `A1`、`A2`…（树龄分区），删掉中间的不复用编号 */
  id: string
  kind: ZoneKind
  /** 仅 `kind === 'age'` 时使用：用户标注的这片地里的树大小 */
  age?: ZoneAge
  /** 仅 `kind === 'exclude'` 时可选：已知道路 / 已知水体；省略 = 普通排除区（非种植区） */
  as?: ZoneExcludeAs
  geometry: PolygonGeometry
}
/** 分区在任务文件 / 检测参数里的形态（sidecar 的 `--zones` 读的就是它） */
export interface ZoneFeatureCollection {
  type: 'FeatureCollection'
  features: {
    type: 'Feature'
    geometry: PolygonGeometry
    properties: { zone_id: string; kind: ZoneKind; age?: ZoneAge; as?: ZoneExcludeAs }
  }[]
}

export interface GapFeature {
  type: 'Feature'
  id?: string | number
  geometry: GapGeometry
  properties: GapProps
}

export interface GapCollection {
  type: 'FeatureCollection'
  features: GapFeature[]
  /** 算法侧的种植网格模型（`/gaps` 会补上 WGS84 锚点，见 TileServer.gaps_json） */
  planting_grid?: PlantingGrid
  /**
   * 后端"读不到结果文件"的说明（`/gaps` 返回空集合时才会带）。
   *
   * ⚠️ 这个字段以前被 `normalizeCollection` 丢掉了，于是"文件没找到"和
   * "检测结果确实是 0 块"在界面上长得一模一样 —— 用户只看到"没有空地"。
   * 必须透传到 UI，让它能说清"是没找到文件"还是"真的没有空地"。
   */
  error?: string
  /**
   * 「这份结果是按旧输入算的」—— 后端比对结果里的 `inputs_snapshot` 与磁盘现状得出。
   *
   * 典型场景：换园区 → 生成高度图（40 秒）→ **忘了重跑检测** → 直接导出。
   * 这时株数和报告都自洽，界面上看不出任何异常，只有到现场才发现坑挖错地方。
   */
  stale_warnings?: string[]
  /**
   * 这份结果**实际**用的检测参数（结果文件顶层 `params` 里与界面一一对应的几项）。
   * 界面参数改了但没重跑时，拿它对比提示「结果还是旧参数算的」（见 `lib/paramDrift.ts`）。
   */
  result_params?: import('./lib/paramDrift').ResultParams
}

/**
 * 种植网格模型 —— 权威定义在 Python 侧（`planting_grid.py` 的 `GridModel`），
 * 前端只读不改。字段与 `output/*.geojson` 的 `planting_grid` 一一对应。
 *
 * ⚠️ `origin_x_m / origin_y_m` 是 **UTM 49N 绝对坐标**下的数学锚点（可能离园区
 * 几百公里），前端**不要**直接拿它当局部原点。要用 `/gaps` 端点补算的
 * `anchor_lon / anchor_lat`（结果范围中心最近的那个格点的经纬度）。
 */
export interface PlantingGrid {
  plant_pitch_m: number
  row_pitch_m: number
  skew_offset_m?: number
  /** 行方位角（Python 侧字段名） */
  row_azimuth_deg: number
  /** 同上，前端友好的别名（`/gaps` 会补） */
  azimuth_deg?: number
  origin_x_m: number
  origin_y_m: number
  quality?: number
  method?: string
  density_per_ha?: number
  /** —— 以下由 `/gaps` 端点动态补算（磁盘文件里没有）—— */
  anchor_lon?: number
  anchor_lat?: number
  anchor_ix?: number
  anchor_iy?: number
  crs?: string
  /**
   * 执行单 14.6：同一格网换到前端"局部等距"坐标系后的等效参数（`/gaps` 补算）。
   * UTM 有比例因子与子午线收敛角，直接用 UTM 的株距 / 方位角铺点，偏差随离原点
   * 距离线性增长（本园约 0.4 m/km）。有它时前端预览一律用它，与交付 CSV 逐点一致。
   */
  preview_frame?: {
    azimuth_deg: number
    plant_pitch_m: number
    row_pitch_m: number
    skew_offset_m: number
  }
  /** N2 放样树行策略：false=严格对行(≤1.0 m)，true=允许脱离树行(≤2.2 m) */
  allow_off_row?: boolean
}

/** `/meta` 返回的影像元数据 */
export interface RasterMeta {
  /**
   * 服务身份标记（`fgd-tile-server`）。
   *
   * 为什么需要：端口是**动态**的（8765 被占时外壳会往后挪），但同一端口上
   * 仍然可能是别的程序在应答。只判 `ok === true` 会把别人的 JSON 当成
   * "我们的影像服务就绪"。老版本后端没有这个字段（undefined），按兼容处理。
   */
  app?: string
  ok: boolean
  source: string
  width: number
  height: number
  crs: string
  res_m: number
  /** 影像覆盖面积（公顷，ha），由后端 /meta 计算；老后端缺失时前端可按宽高×分辨率兜底 */
  area_ha?: number
  bounds_wgs84: [number, number, number, number] // west, south, east, north
  center: [number, number]
  zoom: number
  valid_ratio?: number
  /**
   * 影像是否带金字塔（加速结构）。
   *
   * 为什么前端要这个字段：没有金字塔时 z=13 的一张瓦片要 **104 秒**（有则 0.7 秒），
   * 新用户会以为软件卡死。界面据此弹提示并给一键修复。
   * 老版本后端没有这个字段（undefined）—— 此时不提示，绝不能当成"没有"。
   */
  has_overviews?: boolean
  tile_url: string
  /** 当前服务会话与影像指纹（boot_tag-sGen-mtime-size），用于安全开启瓦片浏览器缓存 */
  tile_v?: string
}

/** 补种点位 */
export interface PlantingPoint {
  lon: number
  lat: number
  gap_id: string
  /** 该点距所属多边形边界的距离（m），用于复核 */
  edge_dist_m: number
  /** 点位来源：grid=正格点 / snap=边缘弹性吸附 / slot=单株空缺 */
  source?: 'grid' | 'snap' | 'slot'
}

/** 估算结果（双口径） */
export interface EstimateResult {
  /** 面积折算口径：floor(area / 66.67) */
  by_area: number
  /** 网格排坑口径：按株距/行距/错行铺格点后计数 */
  by_grid: number
  /** 两者差值占比 —— 差值大说明形状破碎或退让吃掉大量面积，UI 应标黄 */
  divergence_pct: number
  area_sqm: number
  per_gap: Array<{
    gap_id: string
    class: GapClass
    area_sqm: number
    by_area: number
    by_grid: number
    divergence_pct: number
  }>
  points: PlantingPoint[]
  /** 按来源统计的点位构成 */
  by_source?: { grid: number; snap: number; slot: number }
  /** 本次估算用的种植规格（来自 planting_grid） */
  grid: {
    plant_pitch_m: number
    row_pitch_m: number
    azimuth_deg: number
    clearance_m: number
    skew_m?: number
    allow_off_row?: boolean
  }
  /** 本次实际使用的网格原点（经纬度） */
  origin?: [number, number]
  /**
   * 原点来源：
   * - `planting_grid`：算法锚点 —— 与 Python 侧逐格一致，**唯一可对外报数的口径**
   * - `explicit`：调用方显式指定
   * - `geometry`：几何原点（任意相位，与 Python 差 +8.8%，仅作离线降级）
   */
  origin_source?: 'planting_grid' | 'explicit' | 'geometry'
  /** 排坑模拟产出的每块实际可放样株数（含不足 min_plant_trees 被剔除前的计数） */
  raw_tree_counts?: Record<string, number>
  /** 因实际可种株数 < min_plant_trees 而被门槛过滤掉的 gap_id 列表 */
  below_tree_ids?: string[]
}

// ============================================================================
//  检测（P0 检测面板）
//  ---------------------------------------------------------------------------
//  字段名严格对齐 `scripts/sidecar.py` 的 emit()：
//    progress → stage / done / total / ratio / elapsed_s / eta_s /
//               tiles_new / tiles_cached / tiles_failed / gaps_found / gap_area_sqm
//  ⚠️ 改后端 emit 字段时必须同步这里，否则进度条会永远停在 0%
//     （`ev.done` 取不到就是 undefined，UI 静默不更新）。
// ============================================================================

/** 野生森林处理模式：exclude（默认）= 森林不计入种植范围；include = 将森林也计入种植范围（无视 forest-mask） */
export type ForestMode = 'exclude' | 'include'

/** 用户可以调的三个检测参数（持久化到 localStorage） */
export interface DetectParams {
  /** 并行进程数：1=串行，0=自动 min(6, cpu//2) */
  workers: number
  /** 目标种植密度（株/ha），影响株位空缺的判定 */
  targetDensity: number
  /** 只检测圈选范围（没圈选时忽略） */
  useRoi: boolean
  /** Layer 0：自动识别幼/混龄/成熟林 CHM 阈值（默认 true；关闭才使用下方固定 core/veto） */
  chmAuto: boolean
  /**
   * CHM 救援线（m）：冠层高度 ≥ 它 → 一定判为树（从"空地"里救回来）。
   * 仅在关闭 `chmAuto` 手动覆写时直接作为全局固定值；三档预设与互锁约束见 `lib/chm.ts`。
   */
  chmCore: number
  /** CHM 否决线（m）：冠层高度 < 它 → 一定判为非树 */
  chmVeto: number
  /** 当前林龄档位；手动微调后变 'custom' */
  chmPreset: ChmPreset
  /** 底层细缝断颈宽度（m）：窄于此宽度的树冠叶缝会被 separate_gap_units 剪断（默认 1.6 m） */
  minGapWidthM: number
  /** 底层最小空地面积（m²）：检测期去噪下限，小于此面积的像素碎斑不生成多边形（默认 30 m²） */
  minAreaSqm: number
  /** 缺少 CHM / 林地边界且旁有 dsm.tif 时自动前置生成（默认 true；仅用户显式关闭才跳过） */
  autoBuildDerived: boolean
  /** N2 放样树行策略 2 选 1：false（默认）=严格对行(≤1.0 m)；true=允许脱离树行(≤2.2 m) */
  allowOffRow: boolean
  /** 野生森林处理 2 选 1：exclude（默认）= 森林不计入种植范围；include = 将森林也计入种植范围（无视 forest-mask） */
  forestMode: ForestMode
  /** YOLO26 树位 / 小苗安全半径（m）：0（默认）= 自动 0.52×实测株距（约 4.4~4.8 m）；2.0~8.0 = 手动固定 */
  treeSafetyRadiusM: number
}

/** sidecar 的 progress 事件（原样收下，缺失字段一律当 undefined） */
export interface DetectProgress {
  stage?: string
  done?: number
  total?: number
  ratio?: number
  elapsed_s?: number
  eta_s?: number | null
  tiles_new?: number
  tiles_cached?: number
  tiles_failed?: number
  gaps_found?: number
  gap_area_sqm?: number
  message?: string
}

/** 一次检测结束时的结果 */
export interface DetectFinished {
  ok: boolean
  elapsedS: number
  gaps: number
  areaSqm: number
  message: string
}

/** 检测运行态（驱动进度条） */
export interface DetectRun {
  running: boolean
  stage: string
  done: number
  total: number
  ratio: number
  elapsedS: number
  etaS: number | null
  gapsFound: number
  gapAreaSqm: number
  /** 当前阶段可读说明（如「正在拟合种植格网…」），用于避免后台后处理阶段进度条看似卡死 */
  message: string | null
  startedAt: number | null
  /** 最近一次结束；null = 本次会话还没跑过 */
  finished: DetectFinished | null
}

export type PreflightStatus = 'ok' | 'warn' | 'error' | 'info'

/** 预检的单项结果 */
export interface PreflightItem {
  key: string
  label: string
  /** 解析后的绝对路径（info 类可能为空） */
  path: string
  status: PreflightStatus
  detail: string
}

/** 预检汇总。`resolved` 是补全后的参数，原样交给 run_detect */
export interface PreflightResult {
  ok: boolean
  items: PreflightItem[]
  resolved: Record<string, unknown>
}
