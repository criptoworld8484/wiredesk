//! Native Win32 Notification Area tray icon and context menu (`Shell_NotifyIconW`).
//! Mirrors the Linux StatusNotifierItem UX: custom minimalist state icons
//! (ready = sky blue, connected = emerald, stopped = muted slashed),
//! left- or right-click menu, detected IPv4 addresses, Copy Auth Token,
//! Show Connection Info, Start/Stop Server, and live service state sync.

use std::os::windows::process::CommandExt;
use std::process::Command;
use std::ptr;
use std::sync::{Arc, Mutex};
use std::thread;

use tokio::sync::watch;
use tracing::info;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{
    CloseHandle, GlobalFree, HANDLE, HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM,
};
use windows::Win32::Graphics::Gdi::{
    CreateBitmap, CreateDIBSection, DeleteObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB,
    DIB_RGB_COLORS, HBITMAP, HGDIOBJ,
};
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::System::Threading::CreateMutexW;
use windows::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NIM_MODIFY,
    NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreateIconIndirect, CreatePopupMenu, CreateWindowExW, DefWindowProcW,
    DestroyIcon, DestroyMenu, DestroyWindow, DispatchMessageW, GetCursorPos, GetMessageW,
    KillTimer, LoadIconW, MessageBoxW, PostQuitMessage, RegisterClassW, SetForegroundWindow,
    SetTimer, TrackPopupMenu, TranslateMessage, CW_USEDEFAULT, HICON, HMENU, ICONINFO,
    IDI_APPLICATION, MB_ICONINFORMATION, MB_OK, MF_GRAYED, MF_SEPARATOR, MF_STRING, MSG,
    TPM_BOTTOMALIGN, TPM_LEFTALIGN, WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP, WM_COMMAND,
    WM_DESTROY, WM_LBUTTONUP, WM_RBUTTONUP, WM_TIMER, WNDCLASSW,
};

use crate::config::ServerConfig;
use crate::server::WireDeskServer;
use crate::win::backend::WindowsBackend;
use crate::win::service;

const WM_TRAYICON: u32 = WM_APP + 1;
const TIMER_SERVICE_POLL: usize = 1;
const CREATE_NO_WINDOW_FLAG: u32 = 0x0800_0000;

const ID_COPY_TOKEN: usize = 1001;
const ID_SHOW_INFO: usize = 1002;
const ID_TOGGLE_SERVER: usize = 1003;
const ID_QUIT: usize = 1004;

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
    fn create() -> Self {
        Self {
            stopped: create_tray_icon(TrayVisualState::Stopped)
                .unwrap_or_else(|| unsafe { LoadIconW(None, IDI_APPLICATION) }.unwrap_or_default()),
            ready: create_tray_icon(TrayVisualState::Ready)
                .unwrap_or_else(|| unsafe { LoadIconW(None, IDI_APPLICATION) }.unwrap_or_default()),
            connected: create_tray_icon(TrayVisualState::Connected)
                .unwrap_or_else(|| unsafe { LoadIconW(None, IDI_APPLICATION) }.unwrap_or_default()),
        }
    }

    fn get(&self, state: TrayVisualState) -> HICON {
        match state {
            TrayVisualState::Stopped => self.stopped,
            TrayVisualState::Ready => self.ready,
            TrayVisualState::Connected => self.connected,
        }
    }

    fn destroy(self) {
        for icon in [self.stopped, self.ready, self.connected] {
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

/// Build a crisp 32x32 minimalist monitor-frame WireDesk tray icon in BGRA memory
/// matching the Linux StatusNotifierItem icons (sky blue / emerald / muted slash).
fn create_tray_icon(state: TrayVisualState) -> Option<HICON> {
    const SIZE: i32 = 32;
    let mut pixels = vec![0u32; (SIZE * SIZE) as usize]; // 0xAARRGGBB

    let frame_color: u32 = match state {
        TrayVisualState::Stopped => 0xFF94A3B8, // muted slate
        _ => 0xFFF1F5F9,                        // crisp off-white
    };
    let dot_color: u32 = match state {
        TrayVisualState::Ready => 0xFF38BDF8,     // sky blue
        TrayVisualState::Connected => 0xFF22C55E, // emerald green
        TrayVisualState::Stopped => 0xFF94A3B8,   // muted slate
    };

    let set_px = |buf: &mut [u32], x: i32, y: i32, color: u32| {
        if (0..SIZE).contains(&x) && (0..SIZE).contains(&y) {
            buf[(y * SIZE + x) as usize] = color;
        }
    };

    // Rounded monitor bezel: x in [3..28], y in [5..22], 2px stroke
    for y in 5..=22 {
        for x in 3..=28 {
            let corner = (x <= 4 && y <= 6)
                || (x >= 27 && y <= 6)
                || (x <= 4 && y >= 21)
                || (x >= 27 && y >= 21);
            if corner {
                continue;
            }
            let border = x <= 4 || x >= 27 || y <= 6 || y >= 21;
            if border {
                set_px(&mut pixels, x, y, frame_color);
            }
        }
    }
    // Stand neck and base
    for y in 23..=25 {
        for x in 14..=17 {
            set_px(&mut pixels, x, y, frame_color);
        }
    }
    for y in 26..=27 {
        for x in 10..=21 {
            set_px(&mut pixels, x, y, frame_color);
        }
    }

    // Status indicator: diagonal slash when stopped, glowing dot when running/connected
    if state == TrayVisualState::Stopped {
        for i in 0..20 {
            let sx = 6 + i;
            let sy = 23 - i;
            set_px(&mut pixels, sx, sy, 0xFFEF4444);
            set_px(&mut pixels, sx + 1, sy, 0xFFEF4444);
        }
    } else {
        let cx = 15.5f32;
        let cy = 13.5f32;
        for y in 9..=18 {
            for x in 11..=20 {
                let dx = x as f32 - cx;
                let dy = y as f32 - cy;
                if dx * dx + dy * dy <= 16.0 {
                    set_px(&mut pixels, x, y, dot_color);
                }
            }
        }
    }

    let bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: SIZE,
            biHeight: -SIZE, // top-down DIB
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };

    unsafe {
        let mut bits: *mut std::ffi::c_void = ptr::null_mut();
        let color_bmp: HBITMAP =
            CreateDIBSection(None, &bmi, DIB_RGB_COLORS, &mut bits, None, 0).ok()?;
        if bits.is_null() {
            let _ = DeleteObject(HGDIOBJ(color_bmp.0));
            return None;
        }
        ptr::copy_nonoverlapping(pixels.as_ptr(), bits as *mut u32, pixels.len());

        // All-zero monochrome AND mask so alpha channel from the 32-bit DIB controls transparency.
        let mask_bytes = vec![0u8; ((SIZE / 8) * SIZE) as usize];
        let mask_bmp: HBITMAP = CreateBitmap(SIZE, SIZE, 1, 1, Some(mask_bytes.as_ptr() as *const _));

        let info = ICONINFO {
            fIcon: true.into(),
            xHotspot: 0,
            yHotspot: 0,
            hbmMask: mask_bmp,
            hbmColor: color_bmp,
        };
        let icon = CreateIconIndirect(&info).ok();

        // Windows duplicates bitmaps into the HICON; release temporary GDI bitmaps immediately.
        let _ = DeleteObject(HGDIOBJ(color_bmp.0));
        if !mask_bmp.is_invalid() {
            let _ = DeleteObject(HGDIOBJ(mask_bmp.0));
        }
        icon
    }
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

fn update_tray_visual(hwnd: HWND, icon: HICON, tip: &str) {
    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: NIF_ICON | NIF_TIP,
        hIcon: icon,
        ..Default::default()
    };
    let wide = to_wide_null(tip);
    let len = wide.len().min(nid.szTip.len() - 1);
    nid.szTip[..len].copy_from_slice(&wide[..len]);
    unsafe {
        let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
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
                    let update = {
                        let mut guard = TRAY_CTX.lock().unwrap();
                        guard.as_mut().map(|c| {
                            c.clients = count;
                            let st = c.visual_state();
                            c.last_visual_state = st;
                            (HWND(c.hwnd as *mut _), c.icon_for(st), c.tooltip())
                        })
                    };
                    if let Some((hwnd, icon, tip)) = update {
                        update_tray_visual(hwnd, icon, &tip);
                    }
                });
                if let Ok(server) = WireDeskServer::bind(cfg, backend, Some(cb)).await {
                    server.run(rx).await;
                }
            });
            let update = {
                let mut guard = TRAY_CTX.lock().unwrap();
                guard.as_mut().map(|c| {
                    c.running = false;
                    c.clients = 0;
                    c.last_visual_state = TrayVisualState::Stopped;
                    (
                        HWND(c.hwnd as *mut _),
                        c.icon_for(TrayVisualState::Stopped),
                        c.tooltip(),
                    )
                })
            };
            if let Some((hwnd, icon, tip)) = update {
                update_tray_visual(hwnd, icon, &tip);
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
    match msg {
        WM_TRAYICON => {
            let ev = lparam.0 as u32;
            if ev == WM_RBUTTONUP || ev == WM_LBUTTONUP {
                show_context_menu(hwnd);
            }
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
                    if let Some(ctx) = TRAY_CTX.lock().unwrap().as_ref() {
                        copy_to_clipboard(&ctx.config.token);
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
                    // Run blocking service calls and thread joins strictly OUTSIDE TRAY_CTX lock.
                    match action {
                        ToggleAction::ControlService(target_start) => {
                            match service::control_service(target_start) {
                                Ok(()) => {
                                    if let Some(ctx) = TRAY_CTX.lock().unwrap().as_mut() {
                                        ctx.running = target_start;
                                        ctx.last_visual_state = ctx.visual_state();
                                    }
                                    sync_tray_from_state();
                                }
                                Err(err) => {
                                    let title = to_wide_null("WireDesk Service");
                                    let body = to_wide_null(&format!(
                                        "Could not change service state (Administrator privileges may be required):\n{err}"
                                    ));
                                    let _ = MessageBoxW(
                                        hwnd,
                                        PCWSTR(body.as_ptr()),
                                        PCWSTR(title.as_ptr()),
                                        MB_OK | MB_ICONINFORMATION,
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

    let use_service = service::query_service_running().is_some();
    let initial_running = if use_service {
        service::query_service_running().unwrap_or(false)
    } else {
        false
    };

    let hinst: HINSTANCE = unsafe { GetModuleHandleW(None) }
        .map_err(|e| format!("GetModuleHandleW failed: {e}"))?
        .into();
    let class_name = to_wide_null("WireDeskTrayWindow");
    let wc = WNDCLASSW {
        lpfnWndProc: Some(wnd_proc),
        hInstance: hinst,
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

    let icons = TrayIcons::create();
    let mut ctx = TrayContext {
        config,
        use_service,
        running: initial_running,
        clients: 0,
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

    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
        uCallbackMessage: WM_TRAYICON,
        hIcon: icons.get(init_state),
        ..Default::default()
    };
    let tip = to_wide_null(&init_tip);
    let len = tip.len().min(nid.szTip.len() - 1);
    nid.szTip[..len].copy_from_slice(&tip[..len]);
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

    let handles = TRAY_CTX
        .lock()
        .unwrap()
        .take()
        .map(|mut ctx| take_embedded_server_handles(&mut ctx));
    if let Some((tx, th)) = handles {
        join_embedded_server(tx, th);
    }
    icons.destroy();
    Ok(())
}
