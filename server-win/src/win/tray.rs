//! Native Win32 Notification Area tray icon and context menu (`Shell_NotifyIconW`).

use std::ptr;
use std::sync::{Arc, Mutex};
use std::thread;

use tokio::sync::watch;
use tracing::info;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{CloseHandle, GlobalFree, HANDLE, HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM};
use windows::Win32::System::DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::System::Threading::CreateMutexW;
use windows::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NIM_MODIFY,
    NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu, DestroyWindow,
    DispatchMessageW, GetCursorPos, LoadIconW, MessageBoxW, PostQuitMessage, RegisterClassW,
    SetForegroundWindow, TrackPopupMenu, TranslateMessage, CW_USEDEFAULT, HMENU, IDI_APPLICATION,
    MB_ICONINFORMATION, MB_OK, MF_GRAYED, MF_SEPARATOR, MF_STRING, MSG, TPM_BOTTOMALIGN,
    TPM_LEFTALIGN, WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP, WM_COMMAND, WM_DESTROY, WM_RBUTTONUP,
    WNDCLASSW,
};

use crate::config::ServerConfig;
use crate::server::WireDeskServer;
use crate::win::backend::WindowsBackend;
use crate::win::service;

const WM_TRAYICON: u32 = WM_APP + 1;
const ID_COPY_TOKEN: usize = 1001;
const ID_SHOW_INFO: usize = 1002;
const ID_TOGGLE_SERVER: usize = 1003;
const ID_QUIT: usize = 1004;

static TRAY_CTX: Mutex<Option<TrayContext>> = Mutex::new(None);

struct TrayContext {
    config: ServerConfig,
    use_service: bool,
    running: bool,
    clients: usize,
    shutdown_tx: Option<watch::Sender<bool>>,
    server_thread: Option<thread::JoinHandle<()>>,
    hwnd: usize,
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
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
    let title = to_wide_null("WireDesk Server");
    let body = to_wide_null(&format!(
        "Status: {status}\nPort: {}\nToken: {}\nConfig: {}\n\nConnect from the WireDesk Android app over your WireGuard VPN.",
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

fn update_tray_tip(hwnd: HWND, tip: &str) {
    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: NIF_TIP,
        ..Default::default()
    };
    let wide = to_wide_null(tip);
    let len = wide.len().min(nid.szTip.len() - 1);
    nid.szTip[..len].copy_from_slice(&wide[..len]);
    unsafe {
        let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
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

    let handle = thread::Builder::new()
        .name("wiredesk-tray-srv".to_string())
        .spawn(move || {
            let rt = tokio::runtime::Runtime::new().expect("tokio runtime");
            rt.block_on(async move {
                let backend = Arc::new(WindowsBackend::new(&cfg));
                let cb = Arc::new(|count: usize| {
                    if let Some(guard) = TRAY_CTX.lock().ok().as_mut() {
                        if let Some(c) = guard.as_mut() {
                            c.clients = count;
                            let tip = if count > 0 {
                                format!("WireDesk · Connected ({count})")
                            } else {
                                "WireDesk · Running".to_string()
                            };
                            update_tray_tip(HWND(c.hwnd as *mut _), &tip);
                        }
                    }
                });
                if let Ok(server) = WireDeskServer::bind(cfg, backend, Some(cb)).await {
                    server.run(rx).await;
                }
            });
            if let Some(mut guard) = TRAY_CTX.lock().ok() {
                if let Some(c) = guard.as_mut() {
                    c.running = false;
                    c.clients = 0;
                    update_tray_tip(HWND(c.hwnd as *mut _), "WireDesk · Stopped");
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

fn show_context_menu(hwnd: HWND) {
    let (running, clients, port, use_service) = {
        let mut guard = TRAY_CTX.lock().unwrap();
        let Some(ctx) = guard.as_mut() else {
            return;
        };
        if ctx.use_service {
            ctx.running = service::query_service_running().unwrap_or(false);
        }
        (ctx.running, ctx.clients, ctx.config.port, ctx.use_service)
    };

    let hmenu: HMENU = match unsafe { CreatePopupMenu() } {
        Ok(m) => m,
        Err(_) => return,
    };

    let status_text = if !running {
        "WireDesk · Stopped".to_string()
    } else if use_service {
        "WireDesk · Service Running".to_string()
    } else if clients > 0 {
        format!("WireDesk · Connected ({clients})")
    } else {
        "WireDesk · Running".to_string()
    };

    let port_text = format!("Port {port}");
    let toggle_text = if running { "Stop Server" } else { "Start Server" };

    unsafe {
        let _ = AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, PCWSTR(to_wide_null(&status_text).as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, PCWSTR(to_wide_null(&port_text).as_ptr()));
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(hmenu, MF_STRING, ID_COPY_TOKEN, PCWSTR(to_wide_null("Copy Auth Token").as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_SHOW_INFO, PCWSTR(to_wide_null("Show Connection Info").as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TOGGLE_SERVER, PCWSTR(to_wide_null(toggle_text).as_ptr()));
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(hmenu, MF_STRING, ID_QUIT, PCWSTR(to_wide_null("Quit").as_ptr()));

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
            if (lparam.0 as u32) == WM_RBUTTONUP {
                show_context_menu(hwnd);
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
                    let info = TRAY_CTX.lock().unwrap().as_ref().map(|c| {
                        let st = if c.running { "Running" } else { "Stopped" };
                        (c.config.clone(), st)
                    });
                    if let Some((cfg, st)) = info {
                        show_info_dialog(&cfg, st);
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
                                    }
                                }
                                Err(err) => {
                                    let title = to_wide_null("WireDesk Service");
                                    let body = to_wide_null(&format!(
                                        "Could not change service state (Administrator privileges may be required):\n{err}"
                                    ));
                                    unsafe {
                                        let _ = MessageBoxW(
                                            hwnd,
                                            PCWSTR(body.as_ptr()),
                                            PCWSTR(title.as_ptr()),
                                            MB_OK | MB_ICONINFORMATION,
                                        );
                                    }
                                }
                            }
                        }
                        ToggleAction::StopEmbedded(tx, th) => join_embedded_server(tx, th),
                        ToggleAction::None => {}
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
        // ERROR_ALREADY_EXISTS
        unsafe { let _ = CloseHandle(mutex); }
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

    let mut ctx = TrayContext {
        config,
        use_service,
        running: initial_running,
        clients: 0,
        shutdown_tx: None,
        server_thread: None,
        hwnd: hwnd.0 as usize,
    };
    if !use_service {
        start_embedded_server(&mut ctx);
    }
    *TRAY_CTX.lock().unwrap() = Some(ctx);

    let icon = unsafe { LoadIconW(None, IDI_APPLICATION) }.unwrap_or_default();
    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
        uCallbackMessage: WM_TRAYICON,
        hIcon: icon,
        ..Default::default()
    };
    let tip = to_wide_null(if use_service {
        "WireDesk · Service"
    } else {
        "WireDesk · Running"
    });
    let len = tip.len().min(nid.szTip.len() - 1);
    nid.szTip[..len].copy_from_slice(&tip[..len]);
    unsafe {
        let _ = Shell_NotifyIconW(NIM_ADD, &nid);
    }

    info!("WireDesk tray icon active");
    let mut msg = MSG::default();
    unsafe {
        while windows::Win32::UI::WindowsAndMessaging::GetMessageW(&mut msg, None, 0, 0).0 > 0 {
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
    Ok(())
}
