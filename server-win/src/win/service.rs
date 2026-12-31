//! Windows SCM Service (`NT AUTHORITY\SYSTEM`) supervising the active console
//! session helper so WireDesk captures and controls Lock Screen (`Winlogon`) and UAC prompts.

use std::ffi::c_void;
use std::path::PathBuf;
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use tracing::{info, warn};
use windows::core::{PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, ERROR_ACCESS_DENIED, ERROR_SERVICE_ALREADY_RUNNING, ERROR_SERVICE_NOT_ACTIVE,
    HANDLE, WAIT_OBJECT_0,
};
use windows::Win32::Security::{
    DuplicateTokenEx, SecurityImpersonation, SetTokenInformation, TokenPrimary, TokenSessionId,
    TOKEN_ADJUST_DEFAULT, TOKEN_ADJUST_SESSIONID, TOKEN_ASSIGN_PRIMARY, TOKEN_DUPLICATE,
    TOKEN_QUERY,
};
use windows::Win32::System::RemoteDesktop::WTSGetActiveConsoleSessionId;
use windows::Win32::System::Services::{
    ChangeServiceConfig2W, ChangeServiceConfigW, CloseServiceHandle, ControlService,
    CreateServiceW, DeleteService, OpenSCManagerW, OpenServiceW, QueryServiceStatusEx,
    RegisterServiceCtrlHandlerExW, SetServiceStatus, StartServiceCtrlDispatcherW, StartServiceW,
    ENUM_SERVICE_TYPE, SC_HANDLE, SC_MANAGER_ALL_ACCESS, SC_STATUS_PROCESS_INFO,
    SERVICE_ALL_ACCESS, SERVICE_AUTO_START, SERVICE_CONFIG_DESCRIPTION,
    SERVICE_CONTROL_INTERROGATE, SERVICE_CONTROL_SHUTDOWN, SERVICE_CONTROL_STOP,
    SERVICE_DESCRIPTIONW, SERVICE_ERROR_NORMAL, SERVICE_NO_CHANGE, SERVICE_QUERY_STATUS,
    SERVICE_RUNNING, SERVICE_START, SERVICE_START_PENDING, SERVICE_STATUS, SERVICE_STATUS_HANDLE,
    SERVICE_STATUS_PROCESS, SERVICE_STOP, SERVICE_STOPPED, SERVICE_STOP_PENDING,
    SERVICE_TABLE_ENTRYW, SERVICE_WIN32_OWN_PROCESS,
};
use windows::Win32::System::Threading::{
    CreateProcessAsUserW, GetCurrentProcess, OpenProcessToken, TerminateProcess,
    WaitForSingleObject, CREATE_NO_WINDOW, PROCESS_INFORMATION, STARTUPINFOW,
};

use crate::config::default_config_dir;

pub const SERVICE_NAME: &str = "WireDesk";
const SERVICE_DISPLAY_NAME: &str = "WireDesk Remote Desktop Service";
const SERVICE_DESCRIPTION: &str =
    "WireDesk Wayland/Windows remote desktop server with Lock Screen and UAC support.";

static STOP_REQUESTED: AtomicBool = AtomicBool::new(false);
static STATUS_HANDLE: Mutex<Option<usize>> = Mutex::new(None);

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

struct HandleGuard(HANDLE);
impl Drop for HandleGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
}

struct ScHandleGuard(SC_HANDLE);
impl Drop for ScHandleGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = CloseServiceHandle(self.0);
            }
        }
    }
}

pub fn install_service() -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| format!("current_exe failed: {e}"))?;
    let cfg_dir = default_config_dir(true);
    let bin_path = format!(
        "\"{}\" --service --config-dir \"{}\"",
        exe.display(),
        cfg_dir.display()
    );

    let scm = ScHandleGuard(
        unsafe { OpenSCManagerW(PCWSTR::null(), PCWSTR::null(), SC_MANAGER_ALL_ACCESS) }
            .map_err(|e| format!("OpenSCManagerW failed (run as Administrator): {e}"))?,
    );

    let name_w = to_wide_null(SERVICE_NAME);
    let display_w = to_wide_null(SERVICE_DISPLAY_NAME);
    let bin_w = to_wide_null(&bin_path);

    let service = match unsafe {
        CreateServiceW(
            scm.0,
            PCWSTR(name_w.as_ptr()),
            PCWSTR(display_w.as_ptr()),
            SERVICE_ALL_ACCESS,
            SERVICE_WIN32_OWN_PROCESS,
            SERVICE_AUTO_START,
            SERVICE_ERROR_NORMAL,
            PCWSTR(bin_w.as_ptr()),
            PCWSTR::null(),
            None,
            PCWSTR::null(),
            PCWSTR::null(),
            PCWSTR::null(),
        )
    } {
        Ok(h) => ScHandleGuard(h),
        Err(_) => {
            let existing = ScHandleGuard(
                unsafe { OpenServiceW(scm.0, PCWSTR(name_w.as_ptr()), SERVICE_ALL_ACCESS) }
                    .map_err(|e| format!("CreateServiceW/OpenServiceW failed: {e}"))?,
            );
            // Refresh binary path and startup settings on upgrade/reinstall.
            unsafe {
                ChangeServiceConfigW(
                    existing.0,
                    ENUM_SERVICE_TYPE(SERVICE_NO_CHANGE),
                    SERVICE_AUTO_START,
                    SERVICE_ERROR_NORMAL,
                    PCWSTR(bin_w.as_ptr()),
                    PCWSTR::null(),
                    None,
                    PCWSTR::null(),
                    PCWSTR::null(),
                    PCWSTR::null(),
                    PCWSTR(display_w.as_ptr()),
                )
                .map_err(|e| format!("ChangeServiceConfigW failed: {e}"))?;
            }
            existing
        }
    };

    let mut desc_w = to_wide_null(SERVICE_DESCRIPTION);
    let desc = SERVICE_DESCRIPTIONW {
        lpDescription: PWSTR(desc_w.as_mut_ptr()),
    };
    unsafe {
        let _ = ChangeServiceConfig2W(
            service.0,
            SERVICE_CONFIG_DESCRIPTION,
            Some(&desc as *const _ as *const c_void),
        );
    }

    // Pre-create shared config elevated so non-elevated tray startup can read it immediately.
    crate::config::load_or_create_config(Some(cfg_dir.clone()), false, true)
        .map_err(|e| format!("Failed to initialize config in {}: {e}", cfg_dir.display()))?;

    match unsafe { StartServiceW(service.0, None) } {
        Ok(()) => {}
        Err(err) if err.code() == ERROR_SERVICE_ALREADY_RUNNING.to_hresult() => {}
        Err(err) => warn!("StartServiceW returned error: {err}"),
    }
    if !wait_for_service_state(true, 5000) {
        warn!("Windows service '{SERVICE_NAME}' did not report SERVICE_RUNNING within 5s");
    }
    info!("Installed and started Windows service '{SERVICE_NAME}'");
    Ok(())
}

pub fn wait_for_service_state(want_running: bool, timeout_ms: u64) -> bool {
    let attempts = (timeout_ms / 200).max(1);
    for _ in 0..attempts {
        match query_service_running() {
            Some(running) if running == want_running => return true,
            None => return false,
            Some(_) => std::thread::sleep(Duration::from_millis(200)),
        }
    }
    query_service_running() == Some(want_running)
}

pub fn uninstall_service() -> Result<(), String> {
    let scm = ScHandleGuard(
        unsafe { OpenSCManagerW(PCWSTR::null(), PCWSTR::null(), SC_MANAGER_ALL_ACCESS) }
            .map_err(|e| format!("OpenSCManagerW failed (run as Administrator): {e}"))?,
    );
    let name_w = to_wide_null(SERVICE_NAME);
    let service = ScHandleGuard(
        unsafe { OpenServiceW(scm.0, PCWSTR(name_w.as_ptr()), SERVICE_ALL_ACCESS) }
            .map_err(|e| format!("OpenServiceW failed: {e}"))?,
    );

    let mut status = SERVICE_STATUS::default();
    unsafe {
        let _ = ControlService(service.0, SERVICE_CONTROL_STOP, &mut status);
    }
    // Wait up to 5 seconds for the service to reach SERVICE_STOPPED before DeleteService.
    for _ in 0..25 {
        let mut ssp = SERVICE_STATUS_PROCESS::default();
        let mut needed = 0u32;
        let buf = unsafe {
            std::slice::from_raw_parts_mut(
                &mut ssp as *mut _ as *mut u8,
                std::mem::size_of::<SERVICE_STATUS_PROCESS>(),
            )
        };
        if unsafe { QueryServiceStatusEx(service.0, SC_STATUS_PROCESS_INFO, Some(buf), &mut needed) }
            .is_ok()
            && ssp.dwCurrentState == SERVICE_STOPPED
        {
            break;
        }
        std::thread::sleep(Duration::from_millis(200));
    }

    unsafe { DeleteService(service.0) }.map_err(|e| format!("DeleteService failed: {e}"))?;
    info!("Uninstalled Windows service '{SERVICE_NAME}'");
    Ok(())
}

pub fn query_service_running() -> Option<bool> {
    let scm = ScHandleGuard(
        unsafe { OpenSCManagerW(PCWSTR::null(), PCWSTR::null(), 0x0001) }.ok()?, // SC_MANAGER_CONNECT
    );
    let name_w = to_wide_null(SERVICE_NAME);
    let service = ScHandleGuard(
        unsafe { OpenServiceW(scm.0, PCWSTR(name_w.as_ptr()), SERVICE_QUERY_STATUS) }.ok()?,
    );
    let mut ssp = SERVICE_STATUS_PROCESS::default();
    let mut needed = 0u32;
    let buf = unsafe {
        std::slice::from_raw_parts_mut(
            &mut ssp as *mut _ as *mut u8,
            std::mem::size_of::<SERVICE_STATUS_PROCESS>(),
        )
    };
    unsafe {
        QueryServiceStatusEx(service.0, SC_STATUS_PROCESS_INFO, Some(buf), &mut needed).ok()?;
    }
    Some(ssp.dwCurrentState == SERVICE_RUNNING)
}

#[derive(Debug)]
pub enum ServiceControlError {
    AccessDenied(String),
    Other(String),
}

impl std::fmt::Display for ServiceControlError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ServiceControlError::AccessDenied(msg) | ServiceControlError::Other(msg) => {
                write!(f, "{msg}")
            }
        }
    }
}

fn map_control_err(op: &str, err: windows::core::Error) -> ServiceControlError {
    let msg = format!("{op} failed: {err}");
    if err.code() == ERROR_ACCESS_DENIED.to_hresult() {
        ServiceControlError::AccessDenied(msg)
    } else {
        ServiceControlError::Other(msg)
    }
}

pub fn control_service(start: bool) -> Result<(), ServiceControlError> {
    let scm = ScHandleGuard(
        unsafe { OpenSCManagerW(PCWSTR::null(), PCWSTR::null(), 0x0001) }
            .map_err(|e| map_control_err("OpenSCManagerW", e))?,
    );
    let name_w = to_wide_null(SERVICE_NAME);
    let access = if start { SERVICE_START } else { SERVICE_STOP };
    let service = ScHandleGuard(
        unsafe { OpenServiceW(scm.0, PCWSTR(name_w.as_ptr()), access) }
            .map_err(|e| map_control_err("OpenServiceW", e))?,
    );
    if start {
        match unsafe { StartServiceW(service.0, None) } {
            Ok(()) => Ok(()),
            Err(e) if e.code() == ERROR_SERVICE_ALREADY_RUNNING.to_hresult() => Ok(()),
            Err(e) => Err(map_control_err("StartServiceW", e)),
        }
    } else {
        let mut status = SERVICE_STATUS::default();
        match unsafe { ControlService(service.0, SERVICE_CONTROL_STOP, &mut status) } {
            Ok(()) => Ok(()),
            Err(e) if e.code() == ERROR_SERVICE_NOT_ACTIVE.to_hresult() => Ok(()),
            Err(e) => Err(map_control_err("ControlService(STOP)", e)),
        }
    }
}

pub fn run_service() -> Result<(), String> {
    let mut name_w = to_wide_null(SERVICE_NAME);
    let table = [
        SERVICE_TABLE_ENTRYW {
            lpServiceName: PWSTR(name_w.as_mut_ptr()),
            lpServiceProc: Some(service_main),
        },
        SERVICE_TABLE_ENTRYW {
            lpServiceName: PWSTR::null(),
            lpServiceProc: None,
        },
    ];
    unsafe { StartServiceCtrlDispatcherW(table.as_ptr()) }
        .map_err(|e| format!("StartServiceCtrlDispatcherW failed: {e}"))
}

fn report_status(state: u32, exit_code: u32, wait_hint_ms: u32) {
    let Some(raw) = *STATUS_HANDLE.lock().unwrap() else {
        return;
    };
    let handle = SERVICE_STATUS_HANDLE(raw as *mut c_void);
    let accepted = if state == SERVICE_START_PENDING.0 {
        0
    } else {
        0x0001 | 0x0004 // SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN
    };
    let status = SERVICE_STATUS {
        dwServiceType: SERVICE_WIN32_OWN_PROCESS,
        dwCurrentState: windows::Win32::System::Services::SERVICE_STATUS_CURRENT_STATE(state),
        dwControlsAccepted: accepted,
        dwWin32ExitCode: exit_code,
        dwServiceSpecificExitCode: 0,
        dwCheckPoint: 0,
        dwWaitHint: wait_hint_ms,
    };
    unsafe {
        let _ = SetServiceStatus(handle, &status);
    }
}

unsafe extern "system" fn service_ctrl_handler(
    control: u32,
    _event_type: u32,
    _event_data: *mut c_void,
    _context: *mut c_void,
) -> u32 {
    match control {
        SERVICE_CONTROL_STOP | SERVICE_CONTROL_SHUTDOWN => {
            STOP_REQUESTED.store(true, Ordering::SeqCst);
            report_status(SERVICE_STOP_PENDING.0, 0, 5000);
            0
        }
        SERVICE_CONTROL_INTERROGATE => 0,
        _ => 120, // ERROR_CALL_NOT_IMPLEMENTED
    }
}

unsafe extern "system" fn service_main(_argc: u32, _argv: *mut PWSTR) {
    STOP_REQUESTED.store(false, Ordering::SeqCst);
    let name_w = to_wide_null(SERVICE_NAME);
    let handle = match RegisterServiceCtrlHandlerExW(
        PCWSTR(name_w.as_ptr()),
        Some(service_ctrl_handler),
        None,
    ) {
        Ok(h) => h,
        Err(_) => return,
    };
    *STATUS_HANDLE.lock().unwrap() = Some(handle.0 as usize);
    report_status(SERVICE_START_PENDING.0, 0, 3000);

    let cfg_dir = default_config_dir(true);
    report_status(SERVICE_RUNNING.0, 0, 0);
    supervise_console_helper(cfg_dir);
    report_status(SERVICE_STOPPED.0, 0, 0);
}

fn spawn_helper_in_session(session_id: u32, cfg_dir: &PathBuf) -> Result<HANDLE, String> {
    let exe = std::env::current_exe().map_err(|e| format!("current_exe failed: {e}"))?;
    let mut cmd_w = to_wide_null(&format!(
        "\"{}\" --helper --config-dir \"{}\"",
        exe.display(),
        cfg_dir.display()
    ));
    let mut desktop_w = to_wide_null("winsta0\\default");

    unsafe {
        let mut raw_token = HANDLE::default();
        OpenProcessToken(
            GetCurrentProcess(),
            TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID,
            &mut raw_token,
        )
        .map_err(|e| format!("OpenProcessToken failed: {e}"))?;
        let proc_token = HandleGuard(raw_token);

        let mut dup_raw = HANDLE::default();
        DuplicateTokenEx(
            proc_token.0,
            TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT | TOKEN_ADJUST_SESSIONID,
            None,
            SecurityImpersonation,
            TokenPrimary,
            &mut dup_raw,
        )
        .map_err(|e| format!("DuplicateTokenEx failed: {e}"))?;
        let dup_token = HandleGuard(dup_raw);

        SetTokenInformation(
            dup_token.0,
            TokenSessionId,
            &session_id as *const u32 as *const c_void,
            std::mem::size_of::<u32>() as u32,
        )
        .map_err(|e| format!("SetTokenInformation(TokenSessionId) failed: {e}"))?;

        let si = STARTUPINFOW {
            cb: std::mem::size_of::<STARTUPINFOW>() as u32,
            lpDesktop: PWSTR(desktop_w.as_mut_ptr()),
            ..Default::default()
        };
        let mut pi = PROCESS_INFORMATION::default();

        CreateProcessAsUserW(
            dup_token.0,
            PCWSTR::null(),
            PWSTR(cmd_w.as_mut_ptr()),
            None,
            None,
            false,
            CREATE_NO_WINDOW,
            None,
            PCWSTR::null(),
            &si,
            &mut pi,
        )
        .map_err(|e| format!("CreateProcessAsUserW failed for session {session_id}: {e}"))?;

        if !pi.hThread.is_invalid() {
            let _ = CloseHandle(pi.hThread);
        }
        Ok(pi.hProcess)
    }
}

fn supervise_console_helper(cfg_dir: PathBuf) {
    let mut child: Option<(u32, HANDLE)> = None;

    while !STOP_REQUESTED.load(Ordering::SeqCst) {
        let active_session = unsafe { WTSGetActiveConsoleSessionId() };

        // Check if existing helper exited
        if let Some((sess, hproc)) = child {
            let wait = unsafe { WaitForSingleObject(hproc, 0) };
            if wait == WAIT_OBJECT_0 || sess != active_session {
                unsafe {
                    if wait != WAIT_OBJECT_0 {
                        let _ = TerminateProcess(hproc, 0);
                    }
                    let _ = CloseHandle(hproc);
                }
                child = None;
            }
        }

        if child.is_none() && active_session != u32::MAX {
            match spawn_helper_in_session(active_session, &cfg_dir) {
                Ok(hproc) => {
                    info!("Spawned WireDesk helper in console session {active_session}");
                    child = Some((active_session, hproc));
                }
                Err(err) => {
                    warn!("Failed to spawn helper in session {active_session}: {err}");
                }
            }
        }

        for _ in 0..7 {
            if STOP_REQUESTED.load(Ordering::SeqCst) {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    if let Some((_sess, hproc)) = child {
        unsafe {
            let _ = TerminateProcess(hproc, 0);
            let _ = WaitForSingleObject(hproc, 2000);
            let _ = CloseHandle(hproc);
        }
    }
    let _ = ptr::null::<u8>();
    info!("WireDesk service supervisor exited cleanly");
}
