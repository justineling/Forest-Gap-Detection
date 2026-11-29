//! Windows 命名互斥体单实例保护。

// ============================================================================
//  单实例保护
//  ---------------------------------------------------------------------------
//  为什么必须做（2026-10-24 审计 B 条）：
//  8765 被占时我们会自动往后找端口起服务 —— 于是用户双击两次图标就得到
//  **两个进程**，各自拉起一个瓦片服务，并且**同时写同一份 settings.json**。
//  后写的赢：前一个界面上显示的影像/结果，与磁盘上的配置已经不一致了，
//  而它自己完全不知道。这类"两个自己打架"的故障最难查。
// ============================================================================

/// 同一个登录会话里是否已经有一个 FGD 在跑。
///
/// 实现用 Windows **命名互斥体**（`CreateMutexW`）：进程退出时内核自动释放，
/// 不像 PID 锁文件那样会留下"上次没清干净"的僵尸锁（那会让用户再也打不开）。
///
/// 拿不到句柄（极端环境 / 权限异常）→ **返回 false 放行**：
/// 宁可多开一个窗口，也不能因为一个保护机制把软件锁死。
pub(crate) fn already_running() -> bool {
    mutex_already_exists(PRODUCT_MUTEX)
}

/// 产品用的互斥体名。`Local\` = 当前登录会话：同一台机器上两个 Windows 用户互不影响。
///
/// ⚠️ 改这个名字等于让新旧两个版本可以同时开 —— 测试里有一条断言钉住它。
pub(crate) const PRODUCT_MUTEX: &str = "Local\\fgd-desktop-single-instance";

/// 按名字判断互斥体是否已被本会话里的某个进程持有（执行单 13.3 · P0-3）。
///
/// 为什么把名字做成参数：单测原来直接调 `already_running()`，用的是产品的名字。
/// 用户开着 fgd-desktop.exe 时，测试里的"第一次"就被拦住，`cargo test` 变红 ——
/// 测试结果取决于本机开没开软件。现在产品传固定名，测试传带进程号 + 随机后缀的名。
#[cfg(windows)]
pub(crate) fn mutex_already_exists(name: &str) -> bool {
    use windows_sys::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
    use windows_sys::Win32::System::Threading::CreateMutexW;

    let name: Vec<u16> = name.encode_utf16().chain(std::iter::once(0)).collect();
    // SAFETY: 空安全属性 + 有效 UTF-16 名字，都是 CreateMutexW 允许的输入。
    let handle = unsafe { CreateMutexW(std::ptr::null(), 0, name.as_ptr()) };
    if handle.is_null() {
        return false;
    }
    // 句柄**故意不关**：它要活到进程结束，这本身就是锁。
    // 重复创建同名互斥体时，第二个进程拿到的是同一个内核对象，
    // `GetLastError` 报 ERROR_ALREADY_EXISTS —— 这就是"已经有一个在跑"。
    unsafe { GetLastError() == ERROR_ALREADY_EXISTS }
}

#[cfg(not(windows))]
pub(crate) fn mutex_already_exists(_name: &str) -> bool {
    // 非 Windows 平台本项目不发布；返回 false 保持"能启动"的行为。
    false
}

/// 告诉用户"已经开着了"（原生对话框，不依赖前端 —— 那时前端还没起来）。
#[cfg(windows)]
pub(crate) fn show_already_running() {
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONINFORMATION, MB_OK};
    let text: Vec<u16> = "Forest Gap Detection 已经在运行了。\n\n\
        请切换到已经打开的窗口（任务栏里那个）。\n\n\
        同时开两个会各自拉起一个影像服务，并互相覆盖数据目录里的配置与结果。\0"
        .encode_utf16()
        .collect();
    let title: Vec<u16> = "已在运行\0".encode_utf16().collect();
    // SAFETY: 两个字符串都以 NUL 结尾且在本函数内保持存活。
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            text.as_ptr(),
            title.as_ptr(),
            MB_OK | MB_ICONINFORMATION,
        );
    }
}

#[cfg(not(windows))]
pub(crate) fn show_already_running() {}

