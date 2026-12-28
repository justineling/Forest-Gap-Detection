//! 任务中心（Home Page）持久化注册表与多任务检测队列状态。
//!
//! 职责：
//! - 1 个 Task = 1 张正射影像 + 对应的区块产物（gaps / chm / cache）+ 复核/导出元信息；
//! - 持久化在 `<data_base>/tasks.json`（原子写 .tmp → rename）；
//! - 兼容老用户：自动把磁盘上已有的 `output/*-gaps.geojson` 及当前配置影像收编为任务；
//! - 队列状态只存内存（当前运行 + 待跑 FIFO），运行过程中同步刷新任务状态与进度。

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

fn default_idle() -> String {
    "idle".to_string()
}

pub fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct TaskRecord {
    pub id: String,
    pub name: String,
    pub job: String,
    pub image: String,
    #[serde(default)]
    pub gaps: Option<String>,
    #[serde(default)]
    pub chm: Option<String>,
    #[serde(default)]
    pub notes: Option<String>,
    /// "idle" | "queued" | "running" | "done" | "error" | "canceled"
    #[serde(default = "default_idle")]
    pub status: String,
    #[serde(default)]
    pub last_error: Option<String>,
    #[serde(default)]
    pub gap_count: Option<u64>,
    #[serde(default)]
    pub total_area_sqm: Option<f64>,
    #[serde(default)]
    pub reviewed_count: u64,
    #[serde(default)]
    pub review_total: u64,
    #[serde(default)]
    pub exported_at: u64,
    #[serde(default)]
    pub created_at: u64,
    #[serde(default)]
    pub updated_at: u64,
    /// 该任务独立的检测参数（如 targetDensity / chmCore / chmVeto / chmPreset / workers / useRoi）
    #[serde(default)]
    pub detect_params: Option<serde_json::Value>,
    /// 该任务独立保存的检测范围 ROI（GeoJSON Polygon / MultiPolygon 几何体；画多块时是 MultiPolygon）
    #[serde(default)]
    pub roi_geojson: Option<serde_json::Value>,
    /// 该任务的人工分区（GeoJSON FeatureCollection，每个要素 `properties.kind`）。
    /// 人工分区 MVP 第 1 片只有 `exclude`（排除区）；检测范围不在这里，沿用 `roi_geojson`。
    #[serde(default)]
    pub zones_geojson: Option<serde_json::Value>,
    /// 外业补种回传验收进度（已补种坑位数 / 总坑位数 / 落盘 JSON 路径）
    #[serde(default)]
    pub field_planted_count: u64,
    #[serde(default)]
    pub field_total_count: u64,
    #[serde(default)]
    pub field_checkin_path: Option<String>,
}

#[derive(Serialize, Deserialize, Default, Clone, Debug)]
pub struct TaskStore {
    #[serde(default = "default_schema")]
    pub schema: u32,
    #[serde(default)]
    pub tasks: Vec<TaskRecord>,
    /// 用户主动从任务中心移除过的区块 job（防止 sync_tasks_with_disk 扫盘又自动收编回来）
    #[serde(default)]
    pub dismissed_jobs: Vec<String>,
    /// 用户主动从任务中心移除过的影像路径（防止 settings.json 里的当前影像被自动收编回来）
    #[serde(default)]
    pub dismissed_images: Vec<String>,
}

impl TaskStore {
    /// 判断某区块/影像是否已被用户主动从任务中心移除。
    pub fn is_dismissed(&self, job: &str, image: &str) -> bool {
        let j = job.trim();
        if !j.is_empty() && self.dismissed_jobs.iter().any(|x| x.eq_ignore_ascii_case(j)) {
            return true;
        }
        let img = image.trim();
        if !img.is_empty() && self.dismissed_images.iter().any(|x| same_path_str(x, img)) {
            return true;
        }
        false
    }

    /// 记录用户主动移除的区块/影像，避免后续扫盘时静默复活。
    pub fn dismiss(&mut self, job: &str, image: &str) {
        let j = job.trim();
        if !j.is_empty() && !self.dismissed_jobs.iter().any(|x| x.eq_ignore_ascii_case(j)) {
            self.dismissed_jobs.push(j.to_string());
        }
        let img = image.trim();
        if !img.is_empty() && !self.dismissed_images.iter().any(|x| same_path_str(x, img)) {
            self.dismissed_images.push(img.to_string());
        }
    }

    /// 用户显式重新导入/新建任务时清除对应的移除记录。
    pub fn undismiss(&mut self, job: &str, image: &str) {
        let j = job.trim();
        if !j.is_empty() {
            self.dismissed_jobs.retain(|x| !x.eq_ignore_ascii_case(j));
        }
        let img = image.trim();
        if !img.is_empty() {
            self.dismissed_images.retain(|x| !same_path_str(x, img));
        }
    }
}

fn default_schema() -> u32 {
    1
}

/// 返回给前端的任务视图（含实时磁盘状态与队列进度）。
#[derive(Serialize, Clone, Debug)]
pub struct TaskView {
    pub id: String,
    pub name: String,
    pub job: String,
    pub image: String,
    pub gaps: Option<String>,
    pub chm: Option<String>,
    pub notes: Option<String>,
    pub status: String,
    pub last_error: Option<String>,
    pub gap_count: Option<u64>,
    pub total_area_sqm: Option<f64>,
    pub reviewed_count: u64,
    pub review_total: u64,
    pub exported_at: u64,
    pub created_at: u64,
    pub updated_at: u64,
    pub image_exists: bool,
    pub gaps_exists: bool,
    pub chm_exists: bool,
    /// 影像同目录/数据根是否存在伴随 dsm.tif（缺 CHM 时队列可自动前置生成）
    pub has_dsm: bool,
    pub current: bool,
    /// 0 = 正在队列中运行；1.. = 排队位次；None = 不在队列中
    pub queue_position: Option<usize>,
    pub progress_pct: Option<f64>,
    pub progress_stage: Option<String>,
    pub detect_params: Option<serde_json::Value>,
    pub roi_geojson: Option<serde_json::Value>,
    pub zones_geojson: Option<serde_json::Value>,
    pub field_planted_count: u64,
    pub field_total_count: u64,
    pub field_checkin_path: Option<String>,
}

#[derive(Clone, Debug)]
pub struct QueuedJob {
    pub task_id: String,
    pub job: String,
    pub task_name: String,
    pub params: serde_json::Value,
}

#[derive(Default)]
pub struct QueueState {
    pub active: Option<QueuedJob>,
    pub pending: VecDeque<QueuedJob>,
    pub active_pct: f64,
    pub active_stage: String,
    pub canceling_id: Option<String>,
    pub total_batch: usize,
    pub completed_batch: usize,
}

#[derive(Serialize, Clone, Debug)]
pub struct QueueItemStatus {
    pub task_id: String,
    pub job: String,
    pub name: String,
    pub state: String, // "running" | "queued"
    pub pct: f64,
    pub stage: String,
}

#[derive(Serialize, Clone, Debug)]
pub struct QueueStatus {
    pub running: bool,
    pub active: Option<QueueItemStatus>,
    pub pending: Vec<QueueItemStatus>,
    pub total_batch: usize,
    pub completed_batch: usize,
}

impl QueueState {
    pub fn snapshot(&self) -> QueueStatus {
        let active = self.active.as_ref().map(|a| QueueItemStatus {
            task_id: a.task_id.clone(),
            job: a.job.clone(),
            name: a.task_name.clone(),
            state: "running".to_string(),
            pct: self.active_pct,
            stage: self.active_stage.clone(),
        });
        let pending = self
            .pending
            .iter()
            .map(|p| QueueItemStatus {
                task_id: p.task_id.clone(),
                job: p.job.clone(),
                name: p.task_name.clone(),
                state: "queued".to_string(),
                pct: 0.0,
                stage: "排队等待".to_string(),
            })
            .collect();
        QueueStatus {
            running: self.active.is_some(),
            active,
            pending,
            total_batch: self.total_batch,
            completed_batch: self.completed_batch,
        }
    }

    pub fn position_of(&self, task_id: &str) -> Option<usize> {
        if let Some(a) = &self.active {
            if a.task_id == task_id {
                return Some(0);
            }
        }
        self.pending
            .iter()
            .position(|p| p.task_id == task_id)
            .map(|i| i + 1)
    }

    pub fn contains(&self, task_id: &str) -> bool {
        self.position_of(task_id).is_some()
    }
}

pub fn tasks_file(data_base: &Path) -> PathBuf {
    data_base.join("tasks.json")
}

pub fn load_tasks_from(path: &Path) -> TaskStore {
    let Ok(text) = std::fs::read_to_string(path) else {
        return TaskStore::default();
    };
    serde_json::from_str::<TaskStore>(&text).unwrap_or_default()
}

pub fn save_tasks_to(path: &Path, store: &TaskStore) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建任务目录失败：{e}"))?;
    }
    let tmp = path.with_extension("json.tmp");
    let text =
        serde_json::to_string_pretty(store).map_err(|e| format!("序列化任务列表失败：{e}"))?;
    std::fs::write(&tmp, text).map_err(|e| format!("写入任务临时文件失败：{e}"))?;
    std::fs::rename(&tmp, path).map_err(|e| format!("保存任务文件失败：{e}"))?;
    Ok(())
}

/// 生成唯一任务 ID（优先用 job，冲突时追加 -2, -3...）
pub fn alloc_task_id(existing: &[TaskRecord], base_job: &str) -> String {
    let base = if base_job.trim().is_empty() {
        "task"
    } else {
        base_job.trim()
    };
    if !existing.iter().any(|t| t.id == base) {
        return base.to_string();
    }
    for i in 2..=999 {
        let cand = format!("{base}-{i}");
        if !existing.iter().any(|t| t.id == cand) {
            return cand;
        }
    }
    format!("{base}-{}", now_unix())
}

/// 辅助：检查两个路径字符串是否指向同一文件（规范化优先，失败退化为忽略大小写字符串比较）
pub fn same_path_str(a: &str, b: &str) -> bool {
    let pa = Path::new(a);
    let pb = Path::new(b);
    match (std::fs::canonicalize(pa), std::fs::canonicalize(pb)) {
        (Ok(ca), Ok(cb)) => ca == cb,
        _ => a.trim().eq_ignore_ascii_case(b.trim()),
    }
}

/// 合并单任务独立参数 + 批量全局参数 + 默认值，产出可直接喂给 sidecar 的 payload。
///
/// 优先级（高 → 低）：
///   1. 单任务自己保存的 `detect_params` / `roi_geojson` / `zones_geojson`（不同区块可混用幼龄林/成熟林及各自 ROI、分区）
///   2. 批量运行传入的 `overrides`（全局兜底）
///   3. 引擎安全默认值（workers=4, target_density_per_ha=150）
pub fn merge_task_detect_params(
    image: &str,
    task_params: Option<&serde_json::Value>,
    task_roi: Option<&serde_json::Value>,
    task_zones: Option<&serde_json::Value>,
    overrides: Option<&serde_json::Value>,
) -> serde_json::Value {
    let mut out = serde_json::Map::new();
    out.insert("workers".into(), serde_json::Value::Number(4.into()));
    out.insert(
        "target_density_per_ha".into(),
        serde_json::Value::Number(150.into()),
    );

    // 1) 应用批量全局覆盖
    if let Some(ov) = overrides.and_then(|v| v.as_object()) {
        for (k, v) in ov {
            if k != "input" && k != "job" {
                out.insert(k.clone(), v.clone());
            }
        }
    }

    // 2) 应用单任务专属配置（支持前端 camelCase 与 sidecar snake_case 两种键名）
    // ⚠️ workers 属于本机硬件并发设置：当批量/全局 overrides 显式指定时以其为准，
    //    避免跨机或历史任务缓存的 workers（如 6）悄悄覆盖 4 核电脑当前的 2 进程设置。
    let override_workers = overrides
        .and_then(|v| v.as_object())
        .and_then(|ov| ov.get("workers"))
        .is_some();
    let mut use_roi = true;
    if let Some(tp) = task_params.and_then(|v| v.as_object()) {
        if !override_workers {
            if let Some(v) = tp.get("workers") {
                out.insert("workers".into(), v.clone());
            }
        }
        if let Some(v) = tp
            .get("target_density_per_ha")
            .or_else(|| tp.get("targetDensity"))
        {
            out.insert("target_density_per_ha".into(), v.clone());
        }
        if let Some(v) = tp
            .get("elevation_auto_chm")
            .or_else(|| tp.get("chmAuto"))
            .and_then(|v| v.as_bool())
        {
            out.insert("elevation_auto_chm".into(), serde_json::Value::Bool(v));
        }
        if let Some(v) = tp
            .get("elevation_core_chm")
            .or_else(|| tp.get("chmCore"))
        {
            out.insert("elevation_core_chm".into(), v.clone());
        }
        if let Some(v) = tp
            .get("elevation_veto_chm")
            .or_else(|| tp.get("chmVeto"))
        {
            out.insert("elevation_veto_chm".into(), v.clone());
        }
        if let Some(v) = tp
            .get("min_gap_width_m")
            .or_else(|| tp.get("minGapWidthM"))
        {
            out.insert("min_gap_width_m".into(), v.clone());
        }
        if let Some(v) = tp
            .get("min_area")
            .or_else(|| tp.get("minAreaSqm"))
        {
            out.insert("min_area".into(), v.clone());
        }
        if let Some(b) = tp
            .get("allow_off_row")
            .or_else(|| tp.get("allowOffRow"))
            .and_then(|v| v.as_bool())
        {
            out.insert("allow_off_row".into(), serde_json::Value::Bool(b));
        }
        if let Some(s) = tp
            .get("forest_mode")
            .or_else(|| tp.get("forestMode"))
            .and_then(|v| v.as_str())
        {
            out.insert("forest_mode".into(), serde_json::Value::String(s.to_string()));
        }
        if let Some(v) = tp
            .get("tree_safety_radius_m")
            .or_else(|| tp.get("treeSafetyRadiusM"))
        {
            out.insert("tree_safety_radius_m".into(), v.clone());
        }
        if let Some(b) = tp.get("useRoi").and_then(|v| v.as_bool()) {
            use_roi = b;
        }
    }

    // 3) 若任务存有 ROI 且未关闭 useRoi，则带上 roi_geojson
    if use_roi {
        if let Some(roi) = task_roi {
            if !roi.is_null() {
                out.insert("roi_geojson".into(), roi.clone());
            }
        }
    }

    // 4) 人工分区（排除区等）：与 useRoi 无关 —— "这里不种"不随"只跑圈内"开关变化。
    //    批量队列也要带上，否则同一任务单跑和批跑的结果会不一样。空集合等于没画。
    if let Some(z) = task_zones {
        if zones_non_empty(z) {
            out.insert("zones_geojson".into(), z.clone());
        }
    }

    // 5) input 永远以任务自身影像为准，不可被覆盖
    out.insert("input".into(), serde_json::Value::String(image.to_string()));
    serde_json::Value::Object(out)
}

/// 分区集合里有没有要素（`None`、非 FeatureCollection、空 `features` 都算没画）。
pub fn zones_non_empty(v: &serde_json::Value) -> bool {
    v.get("features")
        .and_then(|f| f.as_array())
        .map(|a| !a.is_empty())
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn alloc_task_id_handles_collisions() {
        let mut list = vec![];
        let id1 = alloc_task_id(&list, "wgr17-002");
        assert_eq!(id1, "wgr17-002");
        list.push(TaskRecord {
            id: id1,
            name: "WGR17-002".into(),
            job: "wgr17-002".into(),
            image: "a.tif".into(),
            gaps: None,
            chm: None,
            notes: None,
            status: "idle".into(),
            last_error: None,
            gap_count: None,
            total_area_sqm: None,
            reviewed_count: 0,
            review_total: 0,
            exported_at: 0,
            created_at: 1,
            updated_at: 1,
            detect_params: None,
            roi_geojson: None,
            zones_geojson: None,
            field_planted_count: 0,
            field_total_count: 0,
            field_checkin_path: None,
        });
        let id2 = alloc_task_id(&list, "wgr17-002");
        assert_eq!(id2, "wgr17-002-2");
    }

    #[test]
    fn task_store_roundtrip_atomic_save() {
        let dir = std::env::temp_dir().join(format!("fgd-tasks-test-{}", now_unix()));
        let _ = std::fs::create_dir_all(&dir);
        let p = tasks_file(&dir);
        let mut st = TaskStore::default();
        st.tasks.push(TaskRecord {
            id: "blk-a".into(),
            name: "Block A".into(),
            job: "blk-a".into(),
            image: "D:/data/blk-a.tif".into(),
            gaps: Some("D:/data/output/blk-a-gaps.geojson".into()),
            chm: None,
            notes: Some("test".into()),
            status: "done".into(),
            last_error: None,
            gap_count: Some(120),
            total_area_sqm: Some(15000.5),
            reviewed_count: 10,
            review_total: 120,
            exported_at: 0,
            created_at: 100,
            updated_at: 200,
            detect_params: Some(serde_json::json!({
                "targetDensity": 136,
                "chmCore": 3.0,
                "chmVeto": 0.8,
                "chmPreset": "young",
                "workers": 4
            })),
            roi_geojson: Some(serde_json::json!({
                "type": "Polygon",
                "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 0.0]]]
            })),
            zones_geojson: Some(serde_json::json!({
                "type": "FeatureCollection",
                "features": [{ "type": "Feature", "properties": { "zone_id": "Z1", "kind": "exclude" },
                               "geometry": { "type": "Polygon", "coordinates": [] } }]
            })),
            field_planted_count: 0,
            field_total_count: 0,
            field_checkin_path: None,
        });
        save_tasks_to(&p, &st).expect("save");
        let loaded = load_tasks_from(&p);
        assert_eq!(loaded.tasks.len(), 1);
        assert_eq!(loaded.tasks[0].id, "blk-a");
        assert_eq!(loaded.tasks[0].gap_count, Some(120));
        assert_eq!(
            loaded.tasks[0].detect_params.as_ref().unwrap()["chmPreset"],
            "young"
        );
        assert!(loaded.tasks[0].roi_geojson.is_some());
        assert!(zones_non_empty(loaded.tasks[0].zones_geojson.as_ref().unwrap()));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn merge_task_params_prefers_per_task_over_batch_overrides() {
        let overrides = serde_json::json!({
            "input": "evil.tif",
            "workers": 2,
            "target_density_per_ha": 150,
            "elevation_core_chm": 5.2,
            "elevation_veto_chm": 1.2
        });
        let task_params = serde_json::json!({
            "chmAuto": false,
            "targetDensity": 136,
            "chmCore": 3.0,
            "chmVeto": 0.8,
            "minGapWidthM": 2.0,
            "minAreaSqm": 45,
            "useRoi": true
        });
        let roi = serde_json::json!({ "type": "Polygon", "coordinates": [] });

        let merged = merge_task_detect_params(
            "D:/young.tif",
            Some(&task_params),
            Some(&roi),
            None,
            Some(&overrides),
        );
        assert_eq!(merged["input"], "D:/young.tif");
        assert_eq!(merged["workers"], 2);
        assert_eq!(merged["target_density_per_ha"], 136);
        assert_eq!(merged["elevation_auto_chm"], false);
        assert_eq!(merged["elevation_core_chm"], 3.0);
        assert_eq!(merged["elevation_veto_chm"], 0.8);
        assert_eq!(merged["min_gap_width_m"], 2.0);
        assert_eq!(merged["min_area"], 45);
        assert!(merged.get("roi_geojson").is_some());

        // useRoi=false 时即使存了 roi 也不带上
        let no_roi_params = serde_json::json!({ "useRoi": false });
        let merged_no_roi = merge_task_detect_params(
            "D:/young.tif",
            Some(&no_roi_params),
            Some(&roi),
            None,
            Some(&overrides),
        );
        assert!(merged_no_roi.get("roi_geojson").is_none());
    }

    #[test]
    fn merge_task_params_carries_zones_regardless_of_use_roi() {
        let zones = serde_json::json!({
            "type": "FeatureCollection",
            "features": [{ "type": "Feature", "properties": { "kind": "exclude" },
                           "geometry": { "type": "Polygon", "coordinates": [] } }]
        });
        // useRoi=false 只关检测范围，排除区照样带上
        let p = serde_json::json!({ "useRoi": false });
        let merged = merge_task_detect_params("D:/a.tif", Some(&p), None, Some(&zones), None);
        assert_eq!(merged["zones_geojson"], zones);
        // 空集合 = 没画，不带
        let empty = serde_json::json!({ "type": "FeatureCollection", "features": [] });
        let merged_empty = merge_task_detect_params("D:/a.tif", None, None, Some(&empty), None);
        assert!(merged_empty.get("zones_geojson").is_none());
        let merged_none = merge_task_detect_params("D:/a.tif", None, None, None, None);
        assert!(merged_none.get("zones_geojson").is_none());
    }

    #[test]
    fn queue_state_position_and_snapshot() {
        let mut q = QueueState::default();
        q.active = Some(QueuedJob {
            task_id: "t1".into(),
            job: "j1".into(),
            task_name: "T1".into(),
            params: serde_json::json!({}),
        });
        q.active_pct = 42.5;
        q.active_stage = "处理瓦片 10/24".into();
        q.pending.push_back(QueuedJob {
            task_id: "t2".into(),
            job: "j2".into(),
            task_name: "T2".into(),
            params: serde_json::json!({}),
        });
        q.total_batch = 2;
        assert_eq!(q.position_of("t1"), Some(0));
        assert_eq!(q.position_of("t2"), Some(1));
        assert_eq!(q.position_of("t3"), None);
        let snap = q.snapshot();
        assert!(snap.running);
        assert_eq!(snap.pending.len(), 1);
        assert_eq!(snap.active.unwrap().pct, 42.5);
    }

    #[test]
    fn dismiss_and_undismiss_prevent_resurrection() {
        let mut st = TaskStore::default();
        assert!(!st.is_dismissed("wgr17", "D:/WGR/WGR17.tif"));

        st.dismiss("wgr17", "D:/WGR/WGR17.tif");
        st.dismiss("WGR17", "d:/wgr/wgr17.tif"); // 大小写不同不重复写入
        assert_eq!(st.dismissed_jobs.len(), 1);
        assert_eq!(st.dismissed_images.len(), 1);

        // 即使盘上只有结果文件（image 为空）或只有影像路径，也能拦住自动收编
        assert!(st.is_dismissed("wgr17", ""));
        assert!(st.is_dismissed("", "d:/wgr/wgr17.tif"));
        assert!(!st.is_dismissed("wgr17-002", "D:/WGR/WGR17-002.tif"));

        // 持久化到磁盘后重读，确保重启软件也不会复活
        let dir = std::env::temp_dir().join(format!("fgd-dismiss-test-{}", now_unix()));
        let _ = std::fs::create_dir_all(&dir);
        let p = tasks_file(&dir);
        save_tasks_to(&p, &st).expect("save dismissed");
        let reloaded = load_tasks_from(&p);
        assert!(reloaded.is_dismissed("wgr17", ""));
        assert!(reloaded.is_dismissed("", "D:/WGR/WGR17.tif"));
        let _ = std::fs::remove_dir_all(&dir);

        // 持久化与旧版 schema 反序列化兼容
        let raw_legacy = r#"{"schema":1,"tasks":[]}"#;
        let legacy: TaskStore = serde_json::from_str(raw_legacy).unwrap();
        assert!(legacy.dismissed_jobs.is_empty());
        assert!(legacy.dismissed_images.is_empty());

        // 用户显式重新导入时清除移除标记
        st.undismiss("wgr17", "D:/WGR/WGR17.tif");
        assert!(!st.is_dismissed("wgr17", "D:/WGR/WGR17.tif"));
    }
}
