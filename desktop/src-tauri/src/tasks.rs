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
}

#[derive(Serialize, Deserialize, Default, Clone, Debug)]
pub struct TaskStore {
    #[serde(default = "default_schema")]
    pub schema: u32,
    #[serde(default)]
    pub tasks: Vec<TaskRecord>,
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
    pub current: bool,
    /// 0 = 正在队列中运行；1.. = 排队位次；None = 不在队列中
    pub queue_position: Option<usize>,
    pub progress_pct: Option<f64>,
    pub progress_stage: Option<String>,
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
        });
        save_tasks_to(&p, &st).expect("save");
        let loaded = load_tasks_from(&p);
        assert_eq!(loaded.tasks.len(), 1);
        assert_eq!(loaded.tasks[0].id, "blk-a");
        assert_eq!(loaded.tasks[0].gap_count, Some(120));
        let _ = std::fs::remove_dir_all(&dir);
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
}
