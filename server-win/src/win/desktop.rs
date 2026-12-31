//! Secure desktop switching helper (`OpenInputDesktop` -> `SetThreadDesktop`).
//! Allows a SYSTEM helper inside the active console session to capture and inject
//! input on both the user `Default` desktop and the secure `Winlogon` / UAC desktop.

use std::ffi::c_void;
use std::ptr;

use windows::Win32::Foundation::HANDLE;
use windows::Win32::System::StationsAndDesktops::{
    CloseDesktop, GetThreadDesktop, GetUserObjectInformationW, OpenInputDesktop, SetThreadDesktop,
    DESKTOP_ACCESS_FLAGS, DESKTOP_CONTROL_FLAGS, DESKTOP_CREATEMENU, DESKTOP_CREATEWINDOW,
    DESKTOP_HOOKCONTROL, DESKTOP_READOBJECTS, DESKTOP_SWITCHDESKTOP, DESKTOP_WRITEOBJECTS, HDESK,
    UOI_NAME,
};
use windows::Win32::System::Threading::GetCurrentThreadId;

// Typed Win32 desktop access rights needed for capture, SendInput, and Winlogon/UAC switching.
const DESKTOP_DESIRED_ACCESS: u32 = DESKTOP_READOBJECTS.0
    | DESKTOP_CREATEWINDOW.0
    | DESKTOP_CREATEMENU.0
    | DESKTOP_HOOKCONTROL.0
    | DESKTOP_WRITEOBJECTS.0
    | DESKTOP_SWITCHDESKTOP.0;

fn desktop_name(hdesk: HDESK) -> Option<String> {
    let mut buf = [0u16; 128];
    let mut needed: u32 = 0;
    let ok = unsafe {
        GetUserObjectInformationW(
            HANDLE(hdesk.0),
            UOI_NAME,
            Some(buf.as_mut_ptr() as *mut c_void),
            (buf.len() * std::mem::size_of::<u16>()) as u32,
            Some(&mut needed),
        )
    };
    if ok.is_err() {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    Some(String::from_utf16_lossy(&buf[..end]))
}

/// Switches the calling thread onto the currently active input desktop if it differs.
/// Returns `(switched, is_secure_desktop)`.
pub fn sync_thread_to_input_desktop() -> (bool, bool) {
    let input_desk = match unsafe {
        OpenInputDesktop(
            DESKTOP_CONTROL_FLAGS(0),
            false,
            DESKTOP_ACCESS_FLAGS(DESKTOP_DESIRED_ACCESS),
        )
    } {
        Ok(h) if !h.0.is_null() && h.0 != ptr::null_mut() => h,
        _ => return (false, false),
    };

    let target_name = desktop_name(input_desk);
    let is_secure = target_name
        .as_deref()
        .map(|n| n.eq_ignore_ascii_case("Winlogon"))
        .unwrap_or(false);

    let current_desk = unsafe { GetThreadDesktop(GetCurrentThreadId()) }.ok();
    let current_name = current_desk.and_then(desktop_name);

    if target_name.is_some() && target_name == current_name {
        unsafe {
            let _ = CloseDesktop(input_desk);
        }
        return (false, is_secure);
    }

    let switched = unsafe { SetThreadDesktop(input_desk) }.is_ok();
    unsafe {
        let _ = CloseDesktop(input_desk);
    }
    (switched, is_secure)
}
