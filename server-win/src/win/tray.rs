//! Native Win32 Notification Area tray icon and context menu (`Shell_NotifyIconW`).
//! Embeds the exact Linux WireDesk SVG-rendered PNG icons (with dark/light taskbar
//! variants), handles Explorer restarts (`TaskbarCreated`), theme switches
//! (`WM_SETTINGCHANGE`), and UAC-elevated service start/stop fallback.

use std::os::windows::process::CommandExt;
use std::process::Command;
use std::ptr;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

use tokio::sync::watch;
use tracing::info;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{
    CloseHandle, GlobalFree, HANDLE, HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM,
};
use windows::Win32::System::Console::FreeConsole;
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_DWORD};
use windows::Win32::System::Threading::CreateMutexW;
use windows::Win32::UI::Shell::{
    ShellExecuteW, Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE,
    NIM_MODIFY, NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreateIconFromResourceEx, CreatePopupMenu, CreateWindowExW, DefWindowProcW,
    DestroyIcon, DestroyMenu, DestroyWindow, DispatchMessageW, GetCursorPos, GetMessageW,
    GetSystemMetrics, KillTimer, LoadIconW, MessageBoxW, PostMessageW, PostQuitMessage,
    RegisterClassW, RegisterWindowMessageW, SetForegroundWindow, SetTimer, TrackPopupMenu,
    TranslateMessage, CW_USEDEFAULT, HICON, HMENU, IDI_APPLICATION, LR_DEFAULTCOLOR,
    MB_ICONERROR, MB_ICONINFORMATION, MB_OK, MF_GRAYED, MF_SEPARATOR, MF_STRING, MSG, SM_CXICON,
    SM_CXSMICON, SW_HIDE, TPM_BOTTOMALIGN, TPM_LEFTALIGN, WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP,
    WM_COMMAND, WM_DESTROY, WM_LBUTTONUP, WM_RBUTTONUP, WM_SETTINGCHANGE, WM_TIMER, WNDCLASSW,
};

use crate::config::ServerConfig;
use crate::server::WireDeskServer;
use crate::win::backend::WindowsBackend;
use crate::win::service::{self, ServiceControlError};

const PNG_APP_48: &[u8] = include_bytes!("../../assets/wiredesk-48.png");
const PNG_TRAY_READY_DARK: &[u8] = include_bytes!("../../assets/wiredesk-tray-48.png");
const PNG_TRAY_CONNECTED_DARK: &[u8] = include_bytes!("../../assets/wiredesk-tray-connected-48.png");
const PNG_TRAY_PAUSED_DARK: &[u8] = include_bytes!("../../assets/wiredesk-tray-paused-48.png");
const PNG_TRAY_READY_LIGHT: &[u8] = include_bytes!("../../assets/wiredesk-tray-light-48.png");
const PNG_TRAY_CONNECTED_LIGHT: &[u8] =
    include_bytes!("../../assets/wiredesk-tray-connected-light-48.png");
const PNG_TRAY_PAUSED_LIGHT: &[u8] = include_bytes!("../../assets/wiredesk-tray-paused-light-48.png");

const WM_TRAYICON: u32 = WM_APP + 1;
const WM_TRAY_SYNC: u32 = WM_APP + 2;
const TIMER_SERVICE_POLL: usize = 1;
const CREATE_NO_WINDOW_FLAG: u32 = 0x0800_0000;
const ICON_RES_VER: u32 = 0x0003_0000;

const ID_COPY_TOKEN: usize = 1001;
const ID_SHOW_INFO: usize = 1002;
const ID_TOGGLE_SERVER: usize = 1003;
const ID_QUIT: usize = 1004;

static TASKBAR_CREATED_MSG: AtomicU32 = AtomicU32::new(0);
static TRAY_CTX: Mutex<Option<TrayContext>> = Mutex::new(None);

#[derive(Clone, Copy, PartialEq, Eq)]
enum TrayVisualState {
    Stopped,
    Ready,
    Connected,
}

struct TrayIcons {
    stopped: HICON,
    ready: HICON,
    connected: HICON,
}

impl TrayIcons {
    fn create(light_taskbar: bool) -> Self {
        let size = unsafe { GetSystemMetrics(SM_CXSMICON) }.max(16);
        let (ready_png, connected_png, stopped_png) = if light_taskbar {
            (
                PNG_TRAY_READY_LIGHT,
                PNG_TRAY_CONNECTED_LIGHT,
                PNG_TRAY_PAUSED_LIGHT,
            )
        } else {
            (
                PNG_TRAY_READY_DARK,
                PNG_TRAY_CONNECTED_DARK,
                PNG_TRAY_PAUSED_DARK,
            )
        };
        Self {
            stopped: load_png_icon(stopped_png, size).unwrap_or_else(load_fallback_icon),
            ready: load_png_icon(ready_png, size).unwrap_or_else(load_fallback_icon),
            connected: load_png_icon(connected_png, size).unwrap_or_else(load_fallback_icon),
        }
    }

    fn get(&self, state: TrayVisualState) -> HICON {
        match state {
            TrayVisualState::Stopped => self.stopped,
            TrayVisualState::Ready => self.ready,
            TrayVisualState::Connected => self.connected,
        }
    }

    fn destroy_handles(handles: [usize; 3]) {
        for raw in handles {
            let icon = HICON(raw as *mut _);
            if !icon.is_invalid() {
                unsafe {
                    let _ = DestroyIcon(icon);
                }
            }
        }
    }
}

struct TrayContext {
    config: ServerConfig,
    use_service: bool,
    running: bool,
    clients: usize,
    light_taskbar: bool,
    shutdown_tx: Option<watch::Sender<bool>>,
    server_thread: Option<thread::JoinHandle<()>>,
    hwnd: usize,
    icon_stopped: usize,
    icon_ready: usize,
    icon_connected: usize,
    last_visual_state: TrayVisualState,
}

impl TrayContext {
    fn visual_state(&self) -> TrayVisualState {
        if !self.running {
            TrayVisualState::Stopped
        } else if self.clients > 0 {
            TrayVisualState::Connected
        } else {
            TrayVisualState::Ready
        }
    }

    fn icon_for(&self, state: TrayVisualState) -> HICON {
        let raw = match state {
            TrayVisualState::Stopped => self.icon_stopped,
            TrayVisualState::Ready => self.icon_ready,
            TrayVisualState::Connected => self.icon_connected,
        };
        HICON(raw as *mut _)
    }

    fn icon_handles(&self) -> [usize; 3] {
        [self.icon_stopped, self.icon_ready, self.icon_connected]
    }

    fn tooltip(&self) -> String {
        if !self.running {
            "WireDesk · Stopped".to_string()
        } else if self.use_service {
            "WireDesk · Service Running".to_string()
        } else if self.clients > 0 {
            let suffix = if self.clients == 1 { "client" } else { "clients" };
            format!("WireDesk · Connected ({} {suffix})", self.clients)
        } else {
            "WireDesk · Running".to_string()
        }
    }
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn load_png_icon(png_bytes: &[u8], size: i32) -> Option<HICON> {
    unsafe {
        CreateIconFromResourceEx(png_bytes, true, ICON_RES_VER, size, size, LR_DEFAULTCOLOR).ok()
    }
}

fn load_fallback_icon() -> HICON {
    unsafe {
        if let Ok(hmod) = GetModuleHandleW(None) {
            let hinst: HINSTANCE = hmod.into();
            if let Ok(icon) = LoadIconW(hinst, PCWSTR(1usize as *const u16)) {
                if !icon.is_invalid() {
                    return icon;
                }
            }
        }
        LoadIconW(None, IDI_APPLICATION).unwrap_or_default()
    }
}

fn load_app_icon() -> HICON {
    let size = unsafe { GetSystemMetrics(SM_CXICON) }.max(32);
    load_png_icon(PNG_APP_48, size).unwrap_or_else(load_fallback_icon)
}

fn is_light_taskbar() -> bool {
    let subkey = to_wide_null(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize");
    let value_name = to_wide_null("SystemUsesLightTheme");
    let mut data: u32 = 0;
    let mut size: u32 = std::mem::size_of::<u32>() as u32;
    let err = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            PCWSTR(subkey.as_ptr()),
            PCWSTR(value_name.as_ptr()),
            RRF_RT_REG_DWORD,
            None,
            Some(&mut data as *mut u32 as *mut _),
            Some(&mut size),
        )
    };
    err.0 == 0 && data == 1
}

/// Detect local IPv4 addresses without flashing a console window.
fn detect_local_ips() -> Vec<String> {
    let output = Command::new("ipconfig")
        .creation_flags(CREATE_NO_WINDOW_FLAG)
        .output();
    let Ok(out) = output else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&out.stdout);
    let mut ips = Vec::new();
    for line in text.lines() {
        // Matches English ("IPv4 Address") and Spanish ("Dirección IPv4") output.
        if !line.contains("IPv4") {
            continue;
        }
        if let Some((_, rhs)) = line.rsplit_once(':') {
            let candidate = rhs.trim();
            if candidate.starts_with("127.") || candidate.starts_with("169.254.") {
                continue;
            }
            if candidate.split('.').count() == 4
                && candidate.split('.').all(|oct| oct.parse::<u8>().is_ok())
            {
                let ip = candidate.to_string();
                if !ips.contains(&ip) {
                    ips.push(ip);
                }
            }
        }
    }
    ips
}

fn copy_to_clipboard(text: &str) {
    let wide = to_wide_null(text);
    let bytes_len = wide.len() * std::mem::size_of::<u16>();
    unsafe {
        if OpenClipboard(HWND(ptr::null_mut())).is_err() {
            return;
        }
        let _ = EmptyClipboard();
        if let Ok(hmem) = GlobalAlloc(GMEM_MOVEABLE, bytes_len) {
            let dst = GlobalLock(hmem) as *mut u16;
            if dst.is_null() {
                let _ = GlobalFree(hmem);
            } else {
                ptr::copy_nonoverlapping(wide.as_ptr(), dst, wide.len());
                let _ = GlobalUnlock(hmem);
                // CF_UNICODETEXT = 13; Windows owns hmem only if SetClipboardData succeeds.
                if SetClipboardData(13, HANDLE(hmem.0)).is_err() {
                    let _ = GlobalFree(hmem);
                }
            }
        }
        let _ = CloseClipboard();
    }
}

fn show_info_dialog(cfg: &ServerConfig, status: &str) {
    let ips = detect_local_ips();
    let ip_block = if ips.is_empty() {
        "  (no active IPv4 interface detected)".to_string()
    } else {
        ips.iter()
            .map(|ip| format!("  ws://{ip}:{}/ws", cfg.port))
            .collect::<Vec<_>>()
            .join("\n")
    };
    let title = to_wide_null("WireDesk Server");
    let body = to_wide_null(&format!(
        "Status: {status}\nPort: {}\nToken: {}\nConfig: {}\n\nEndpoints:\n{ip_block}\n\nConnect from the WireDesk Android app over your WireGuard VPN.",
        cfg.port,
        cfg.token,
        cfg.config_path().display()
    ));
    unsafe {
        let _ = MessageBoxW(
            HWND(ptr::null_mut()),
            PCWSTR(body.as_ptr()),
            PCWSTR(title.as_ptr()),
            MB_OK | MB_ICONINFORMATION,
        );
    }
}

pub fn show_info_standalone(cfg: &ServerConfig) {
    let status = match service::query_service_running() {
        Some(true) => "Service Running",
        Some(false) => "Service Stopped",
        None => "Not Running",
    };
    show_info_dialog(cfg, status);
}

pub fn show_error_dialog(message: &str) {
    let title = to_wide_null("WireDesk Error");
    let body = to_wide_null(message);
    unsafe {
        let _ = MessageBoxW(
            HWND(ptr::null_mut()),
            PCWSTR(body.as_ptr()),
            PCWSTR(title.as_ptr()),
            MB_OK | MB_ICONERROR,
        );
    }
}

fn build_nid(hwnd: HWND, icon: HICON, tip: &str, include_callback: bool) -> NOTIFYICONDATAW {
    let mut flags = NIF_ICON | NIF_TIP;
    if include_callback {
        flags |= NIF_MESSAGE;
    }
    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: flags,
        uCallbackMessage: if include_callback { WM_TRAYICON } else { 0 },
        hIcon: icon,
        ..Default::default()
    };
    let wide = to_wide_null(tip);
    let len = wide.len().min(nid.szTip.len() - 1);
    nid.szTip[..len].copy_from_slice(&wide[..len]);
    nid
}

fn update_tray_visual(hwnd: HWND, icon: HICON, tip: &str) {
    let nid = build_nid(hwnd, icon, tip, false);
    unsafe {
        let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
    }
}

fn re_add_tray_icon() {
    let update = {
        let guard = TRAY_CTX.lock().unwrap();
        guard.as_ref().map(|c| {
            let st = c.visual_state();
            (HWND(c.hwnd as *mut _), c.icon_for(st), c.tooltip())
        })
    };
    if let Some((hwnd, icon, tip)) = update {
        let nid = build_nid(hwnd, icon, &tip, true);
        unsafe {
            let _ = Shell_NotifyIconW(NIM_ADD, &nid);
        }
    }
}

fn sync_tray_from_state() {
    let update = {
        let guard = TRAY_CTX.lock().unwrap();
        guard.as_ref().map(|c| {
            let st = c.visual_state();
            (HWND(c.hwnd as *mut _), c.icon_for(st), c.tooltip())
        })
    };
    if let Some((hwnd, icon, tip)) = update {
        update_tray_visual(hwnd, icon, &tip);
    }
}

fn reload_icons_if_theme_changed() {
    let new_light = is_light_taskbar();
    let needs_reload = TRAY_CTX
        .lock()
        .unwrap()
        .as_ref()
        .map(|c| c.light_taskbar != new_light)
        .unwrap_or(false);
    if !needs_reload {
        return;
    }

    let new_icons = TrayIcons::create(new_light);
    let swap = {
        let mut guard = TRAY_CTX.lock().unwrap();
        guard.as_mut().map(|c| {
            let old = c.icon_handles();
            c.light_taskbar = new_light;
            c.icon_stopped = new_icons.stopped.0 as usize;
            c.icon_ready = new_icons.ready.0 as usize;
            c.icon_connected = new_icons.connected.0 as usize;
            let st = c.visual_state();
            (old, HWND(c.hwnd as *mut _), c.icon_for(st), c.tooltip())
        })
    };
    if let Some((old, hwnd, icon, tip)) = swap {
        // Update Shell_NotifyIconW BEFORE destroying the previous HICONs.
        update_tray_visual(hwnd, icon, &tip);
        TrayIcons::destroy_handles(old);
    } else {
        TrayIcons::destroy_handles([
            new_icons.stopped.0 as usize,
            new_icons.ready.0 as usize,
            new_icons.connected.0 as usize,
        ]);
    }
}

fn elevate_service_control(hwnd: HWND, start: bool) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| format!("current_exe failed: {e}"))?;
    let exe_w = to_wide_null(&exe.to_string_lossy());
    let verb_w = to_wide_null("runas");
    let params = if start {
        "--start-service"
    } else {
        "--stop-service"
    };
    let params_w = to_wide_null(params);
    let res = unsafe {
        ShellExecuteW(
            hwnd,
            PCWSTR(verb_w.as_ptr()),
            PCWSTR(exe_w.as_ptr()),
            PCWSTR(params_w.as_ptr()),
            PCWSTR::null(),
            SW_HIDE,
        )
    };
    let code = res.0 as isize;
    if code <= 32 {
        Err(format!("UAC elevation failed or was cancelled (code {code})"))
    } else {
        Ok(())
    }
}

fn start_embedded_server(ctx: &mut TrayContext) {
    if ctx.running {
        return;
    }
    let cfg = ctx.config.clone();
    let (tx, rx) = watch::channel(false);
    ctx.shutdown_tx = Some(tx);
    ctx.running = true;
    ctx.last_visual_state = ctx.visual_state();

    let handle = thread::Builder::new()
        .name("wiredesk-tray-srv".to_string())
        .spawn(move || {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(async move {
                let backend = Arc::new(WindowsBackend::new(&cfg));
                let cb = Arc::new(|count: usize| {
                    let hwnd = {
                        let mut guard = TRAY_CTX.lock().unwrap();
                        guard.as_mut().map(|c| {
                            c.clients = count;
                            c.last_visual_state = c.visual_state();
                            HWND(c.hwnd as *mut _)
                        })
                    };
                    if let Some(hwnd) = hwnd {
                        // Marshal Shell_NotifyIconW onto the GUI thread to avoid racing DestroyIcon.
                        unsafe {
                            let _ = PostMessageW(hwnd, WM_TRAY_SYNC, WPARAM(0), LPARAM(0));
                        }
                    }
                });
                if let Ok(server) = WireDeskServer::bind(cfg, backend, Some(cb)).await {
                    server.run(rx).await;
                }
            });
            let hwnd = {
                let mut guard = TRAY_CTX.lock().unwrap();
                guard.as_mut().map(|c| {
                    c.running = false;
                    c.clients = 0;
                    c.last_visual_state = TrayVisualState::Stopped;
                    HWND(c.hwnd as *mut _)
                })
            };
            if let Some(hwnd) = hwnd {
                unsafe {
                    let _ = PostMessageW(hwnd, WM_TRAY_SYNC, WPARAM(0), LPARAM(0));
                }
            }
        })
        .ok();
    ctx.server_thread = handle;
}

fn take_embedded_server_handles(
    ctx: &mut TrayContext,
) -> (Option<watch::Sender<bool>>, Option<thread::JoinHandle<()>>) {
    ctx.running = false;
    ctx.clients = 0;
    ctx.last_visual_state = TrayVisualState::Stopped;
    (ctx.shutdown_tx.take(), ctx.server_thread.take())
}

fn join_embedded_server(
    shutdown_tx: Option<watch::Sender<bool>>,
    server_thread: Option<thread::JoinHandle<()>>,
) {
    if let Some(tx) = shutdown_tx {
        let _ = tx.send(true);
    }
    if let Some(handle) = server_thread {
        let _ = handle.join();
    }
}

fn poll_service_state() {
    let is_service_mode = TRAY_CTX
        .lock()
        .unwrap()
        .as_ref()
        .map(|c| c.use_service)
        .unwrap_or(false);
    if !is_service_mode {
        return;
    }
    let running = service::query_service_running().unwrap_or(false);
    let update = {
        let mut guard = TRAY_CTX.lock().unwrap();
        guard.as_mut().and_then(|c| {
            c.running = running;
            let next = c.visual_state();
            if next != c.last_visual_state {
                c.last_visual_state = next;
                Some((HWND(c.hwnd as *mut _), c.icon_for(next), c.tooltip()))
            } else {
                None
            }
        })
    };
    if let Some((hwnd, icon, tip)) = update {
        update_tray_visual(hwnd, icon, &tip);
    }
}

fn show_context_menu(hwnd: HWND) {
    let (status_text, port, running) = {
        let mut guard = TRAY_CTX.lock().unwrap();
        let Some(ctx) = guard.as_mut() else {
            return;
        };
        if ctx.use_service {
            ctx.running = service::query_service_running().unwrap_or(false);
            ctx.last_visual_state = ctx.visual_state();
        }
        (ctx.tooltip(), ctx.config.port, ctx.running)
    };

    let ips = detect_local_ips();
    let port_text = if let Some(first_ip) = ips.first() {
        format!("Port {port} · {first_ip}")
    } else {
        format!("Port {port}")
    };
    let toggle_text = if running { "Stop Server" } else { "Start Server" };

    let hmenu: HMENU = match unsafe { CreatePopupMenu() } {
        Ok(m) => m,
        Err(_) => return,
    };

    unsafe {
        let _ = AppendMenuW(
            hmenu,
            MF_STRING | MF_GRAYED,
            0,
            PCWSTR(to_wide_null(&status_text).as_ptr()),
        );
        let _ = AppendMenuW(
            hmenu,
            MF_STRING | MF_GRAYED,
            0,
            PCWSTR(to_wide_null(&port_text).as_ptr()),
        );
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(
            hmenu,
            MF_STRING,
            ID_COPY_TOKEN,
            PCWSTR(to_wide_null("Copy Auth Token").as_ptr()),
        );
        let _ = AppendMenuW(
            hmenu,
            MF_STRING,
            ID_SHOW_INFO,
            PCWSTR(to_wide_null("Show Connection Info").as_ptr()),
        );
        let _ = AppendMenuW(
            hmenu,
            MF_STRING,
            ID_TOGGLE_SERVER,
            PCWSTR(to_wide_null(toggle_text).as_ptr()),
        );
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(
            hmenu,
            MF_STRING,
            ID_QUIT,
            PCWSTR(to_wide_null("Quit").as_ptr()),
        );

        let mut pt = POINT::default();
        let _ = GetCursorPos(&mut pt);
        let _ = SetForegroundWindow(hwnd);
        let _ = TrackPopupMenu(hmenu, TPM_BOTTOMALIGN | TPM_LEFTALIGN, pt.x, pt.y, 0, hwnd, None);
        let _ = DestroyMenu(hmenu);
    }
}

unsafe extern "system" fn wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    let taskbar_created = TASKBAR_CREATED_MSG.load(Ordering::Relaxed);
    if taskbar_created != 0 && msg == taskbar_created {
        re_add_tray_icon();
        return LRESULT(0);
    }

    match msg {
        WM_TRAYICON => {
            let ev = lparam.0 as u32;
            if ev == WM_RBUTTONUP || ev == WM_LBUTTONUP {
                show_context_menu(hwnd);
            }
            LRESULT(0)
        }
        WM_TRAY_SYNC => {
            sync_tray_from_state();
            LRESULT(0)
        }
        WM_SETTINGCHANGE => {
            reload_icons_if_theme_changed();
            LRESULT(0)
        }
        WM_TIMER => {
            if wparam.0 == TIMER_SERVICE_POLL {
                poll_service_state();
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            let id = wparam.0 & 0xFFFF;
            match id {
                ID_COPY_TOKEN => {
                    let token = TRAY_CTX
                        .lock()
                        .unwrap()
                        .as_ref()
                        .map(|c| c.config.token.clone());
                    if let Some(token) = token {
                        copy_to_clipboard(&token);
                    }
                }
                ID_SHOW_INFO => {
                    let info = TRAY_CTX
                        .lock()
                        .unwrap()
                        .as_ref()
                        .map(|c| (c.config.clone(), c.tooltip()));
                    if let Some((cfg, st)) = info {
                        show_info_dialog(&cfg, &st);
                    }
                }
                ID_TOGGLE_SERVER => {
                    enum ToggleAction {
                        None,
                        ControlService(bool),
                        StopEmbedded(Option<watch::Sender<bool>>, Option<thread::JoinHandle<()>>),
                    }
                    let action = {
                        let mut guard = TRAY_CTX.lock().unwrap();
                        match guard.as_mut() {
                            Some(ctx) if ctx.use_service => {
                                let target_start = !service::query_service_running().unwrap_or(false);
                                ToggleAction::ControlService(target_start)
                            }
                            Some(ctx) if ctx.running => {
                                let (tx, th) = take_embedded_server_handles(ctx);
                                ToggleAction::StopEmbedded(tx, th)
                            }
                            Some(ctx) => {
                                start_embedded_server(ctx);
                                ToggleAction::None
                            }
                            None => ToggleAction::None,
                        }
                    };
                    // Run blocking service calls, UAC prompts, and joins strictly OUTSIDE TRAY_CTX lock.
                    match action {
                        ToggleAction::ControlService(target_start) => {
                            let result = match service::control_service(target_start) {
                                Ok(()) => Ok(()),
                                Err(ServiceControlError::AccessDenied(_)) => {
                                    elevate_service_control(hwnd, target_start)
                                }
                                Err(ServiceControlError::Other(msg)) => Err(msg),
                            };
                            match result {
                                Ok(()) => {
                                    let reached =
                                        service::wait_for_service_state(target_start, 5000);
                                    let actual = service::query_service_running().unwrap_or(false);
                                    if let Some(ctx) = TRAY_CTX.lock().unwrap().as_mut() {
                                        ctx.running = actual;
                                        ctx.last_visual_state = ctx.visual_state();
                                    }
                                    sync_tray_from_state();
                                    if !reached && actual != target_start {
                                        let verb = if target_start { "start" } else { "stop" };
                                        let title = to_wide_null("WireDesk Service");
                                        let body = to_wide_null(&format!(
                                            "The WireDesk service did not {verb} within 5 seconds."
                                        ));
                                        let _ = MessageBoxW(
                                            hwnd,
                                            PCWSTR(body.as_ptr()),
                                            PCWSTR(title.as_ptr()),
                                            MB_OK | MB_ICONERROR,
                                        );
                                    }
                                }
                                Err(err) => {
                                    let title = to_wide_null("WireDesk Service");
                                    let body = to_wide_null(&format!(
                                        "Could not change service state:\n{err}"
                                    ));
                                    let _ = MessageBoxW(
                                        hwnd,
                                        PCWSTR(body.as_ptr()),
                                        PCWSTR(title.as_ptr()),
                                        MB_OK | MB_ICONERROR,
                                    );
                                }
                            }
                        }
                        ToggleAction::StopEmbedded(tx, th) => {
                            join_embedded_server(tx, th);
                            sync_tray_from_state();
                        }
                        ToggleAction::None => sync_tray_from_state(),
                    }
                }
                ID_QUIT => {
                    let _ = DestroyWindow(hwnd);
                }
                _ => {}
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            let _ = KillTimer(hwnd, TIMER_SERVICE_POLL);
            PostQuitMessage(0);
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

pub fn run_tray(config: ServerConfig) -> Result<(), String> {
    // Ensure the tray process can never remain bound to a parent console window.
    unsafe {
        let _ = FreeConsole();
    }

    let mutex_name = to_wide_null("Local\\WireDeskTrayMutex");
    let mutex = unsafe { CreateMutexW(None, true, PCWSTR(mutex_name.as_ptr())) }
        .map_err(|e| format!("CreateMutexW failed: {e}"))?;
    if unsafe { windows::Win32::Foundation::GetLastError() }.0 == 183 {
        // ERROR_ALREADY_EXISTS — tray instance already running
        unsafe {
            let _ = CloseHandle(mutex);
        }
        return Ok(());
    }

    let taskbar_msg = unsafe { RegisterWindowMessageW(PCWSTR(to_wide_null("TaskbarCreated").as_ptr())) };
    TASKBAR_CREATED_MSG.store(taskbar_msg, Ordering::Relaxed);

    let service_state = service::query_service_running();
    let use_service = service_state.is_some();
    let initial_running = service_state.unwrap_or(false);

    let hinst: HINSTANCE = unsafe { GetModuleHandleW(None) }
        .map_err(|e| format!("GetModuleHandleW failed: {e}"))?
        .into();
    let app_icon = load_app_icon();
    let class_name = to_wide_null("WireDeskTrayWindow");
    let wc = WNDCLASSW {
        lpfnWndProc: Some(wnd_proc),
        hInstance: hinst,
        hIcon: app_icon,
        lpszClassName: PCWSTR(class_name.as_ptr()),
        ..Default::default()
    };
    unsafe { RegisterClassW(&wc) };

    let hwnd = unsafe {
        CreateWindowExW(
            WINDOW_EX_STYLE(0),
            PCWSTR(class_name.as_ptr()),
            PCWSTR(to_wide_null("WireDesk").as_ptr()),
            WINDOW_STYLE(0),
            CW_USEDEFAULT,
            CW_USEDEFAULT,
            0,
            0,
            None,
            None,
            hinst,
            None,
        )
    }
    .map_err(|e| format!("CreateWindowExW failed: {e}"))?;

    let light_taskbar = is_light_taskbar();
    let icons = TrayIcons::create(light_taskbar);
    let mut ctx = TrayContext {
        config,
        use_service,
        running: initial_running,
        clients: 0,
        light_taskbar,
        shutdown_tx: None,
        server_thread: None,
        hwnd: hwnd.0 as usize,
        icon_stopped: icons.stopped.0 as usize,
        icon_ready: icons.ready.0 as usize,
        icon_connected: icons.connected.0 as usize,
        last_visual_state: TrayVisualState::Stopped,
    };
    if !use_service {
        start_embedded_server(&mut ctx);
    }
    let init_state = ctx.visual_state();
    ctx.last_visual_state = init_state;
    let init_tip = ctx.tooltip();
    *TRAY_CTX.lock().unwrap() = Some(ctx);

    let nid = build_nid(hwnd, icons.get(init_state), &init_tip, true);
    unsafe {
        let _ = Shell_NotifyIconW(NIM_ADD, &nid);
        if use_service {
            let _ = SetTimer(hwnd, TIMER_SERVICE_POLL, 3000, None);
        }
    }

    info!("WireDesk tray icon active");
    let mut msg = MSG::default();
    unsafe {
        while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
        let _ = CloseHandle(mutex);
    }

    let cleanup = TRAY_CTX.lock().unwrap().take().map(|mut ctx| {
        let handles = take_embedded_server_handles(&mut ctx);
        (handles, ctx.icon_handles())
    });
    if let Some(((tx, th), icon_handles)) = cleanup {
        join_embedded_server(tx, th);
        TrayIcons::destroy_handles(icon_handles);
    }
    if !app_icon.is_invalid() {
        unsafe {
            let _ = DestroyIcon(app_icon);
        }
    }
    Ok(())
}
