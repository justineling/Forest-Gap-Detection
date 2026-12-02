//! 系统托盘：点窗口的 × 只是收进托盘，真正退出走托盘菜单「退出」（2026-12-02 用户要求）。
//!
//! 为什么这么做：检测一跑 3~6 分钟，用户常常顺手点 × 想"先放一边"，以前这会直接退出（或弹框拦一下）。
//! 现在 × = 隐藏到托盘，后台检测照常跑；左键点托盘图标或再次双击桌面图标，窗口就回来。
//!
//! 退出时：有检测 / 批量队列 / 生成高度图 / 建金字塔在跑，先弹框二次确认；空闲时直接退出，不打扰。

use std::sync::atomic::{AtomicBool, Ordering};

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::Manager;
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

use crate::{log_line, Services};

/// 托盘图标是否建好了。建失败时 × 退回"直接关闭（忙时确认）"，否则窗口一藏就找不回来了。
pub(crate) static TRAY_OK: AtomicBool = AtomicBool::new(false);

/// 把主窗口叫出来（托盘左键、托盘菜单「显示主窗口」、再次启动时都走这里）。
pub(crate) fn show_main_window(app: &tauri::AppHandle) {
    let win = app
        .get_webview_window("main")
        .or_else(|| app.webview_windows().into_values().next());
    if let Some(w) = win {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

/// 现在退出会打断什么（标题、说明）；空闲返回 None。纯读状态，便于理解与复用。
fn busy_reason(app: &tauri::AppHandle) -> Option<(&'static str, &'static str)> {
    let s = app.try_state::<Services>()?;
    let detecting = s.detect.lock().map(|g| g.is_some()).unwrap_or(false);
    let queued = s
        .queue
        .lock()
        .map(|q| q.active.is_some() || !q.pending.is_empty())
        .unwrap_or(false);
    let deriving = s.derive.lock().map(|g| g.is_some()).unwrap_or(false);
    let overviews = s.overviews.lock().map(|g| g.is_some()).unwrap_or(false);
    if detecting || queued {
        Some((
            "检测正在运行",
            "检测通常需要 3~6 分钟（批量队列更久）。\n\n\
             现在退出会中断检测：已完成的部分不会损坏（结果是原子写入的），\
             但要重新跑一遍才能拿到完整结果；排队中的任务也会取消。\n\n\
             只是想把窗口收起来的话，点窗口的 × 就行，检测会在后台继续。",
        ))
    } else if deriving {
        Some((
            "正在生成高度图与林地边界",
            "退出后它会在后台继续跑完（只是看不到进度），完成后产物可直接使用。\n\n\
             确定要退出吗？",
        ))
    } else if overviews {
        Some((
            "正在建影像金字塔",
            "现在退出会中断建金字塔，下次打开要从头再建（半成品会自动清掉，不会损坏影像）。\n\n\
             确定要退出吗？",
        ))
    } else {
        None
    }
}

/// 托盘「退出」：忙时二次确认，空闲直接退出。子进程的清理统一在 `RunEvent::Exit` 里做。
pub(crate) fn request_quit(app: &tauri::AppHandle) {
    let Some((title, body)) = busy_reason(app) else {
        app.exit(0);
        return;
    };
    // 先把窗口叫出来：用户在托盘点退出时窗口是隐藏的，弹框没有上下文
    show_main_window(app);
    let app2 = app.clone();
    app.dialog()
        .message(body)
        .title(title)
        .kind(MessageDialogKind::Warning)
        .buttons(MessageDialogButtons::OkCancelCustom(
            "继续运行（不退出）".to_string(),
            "中断并退出".to_string(),
        ))
        .show(move |keep_running| {
            if keep_running {
                return;
            }
            // 执意退出：清空队列、杀掉检测进程。
            // `derive` 刻意不杀 —— 它正在写的是一份有用的产物，让它跑完比留半个 CHM 更好
            //（与 RunEvent::Exit 的取舍一致）。
            if let Some(state) = app2.try_state::<Services>() {
                if let Ok(mut q) = state.queue.lock() {
                    q.pending.clear();
                    q.active = None;
                }
                if let Ok(mut g) = state.detect.lock() {
                    if let Some(mut c) = g.take() {
                        let _ = c.kill();
                        let _ = c.wait();
                    }
                }
            }
            app2.exit(0);
        });
}

/// 建托盘图标：左键 = 显示主窗口；右键菜单 = 显示主窗口 / 退出。
pub(crate) fn build_tray(app: &tauri::App) -> tauri::Result<()> {
    let show_i = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit_i = MenuItem::with_id(app, "quit", "退出 Forest Gap Detection", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show_i, &sep, &quit_i])?;

    let mut builder = TrayIconBuilder::with_id("fgd-tray")
        .tooltip("Forest Gap Detection（左键打开，右键退出）")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main_window(app),
            "quit" => request_quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    TRAY_OK.store(true, Ordering::SeqCst);
    log_line("托盘图标已就绪：关闭窗口将收进托盘，退出请用托盘菜单");
    Ok(())
}
