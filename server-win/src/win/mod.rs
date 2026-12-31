//! Native Windows capture, input injection, SYSTEM service, and tray modules.

pub mod backend;
pub mod capture;
pub mod desktop;
pub mod input;
pub mod service;
pub mod tray;

use windows::Win32::UI::HiDpi::{
    SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};

/// Enable per-monitor DPI awareness so DXGI/GDI capture and cursor coordinates match 1:1.
pub fn init_dpi_awareness() {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}
