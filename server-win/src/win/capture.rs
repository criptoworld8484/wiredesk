//! Hybrid DXGI Desktop Duplication + GDI BitBlt screen capture for Windows.
//! DXGI gives GPU-accelerated, event-driven capture on the normal desktop.
//! GDI BitBlt serves as automatic fallback on `WinSta0\Winlogon` (Lock Screen / UAC).

use std::ptr;
use std::time::{Duration, Instant};

use tracing::{debug, info};
use windows::core::Interface;
use windows::Win32::Foundation::HWND;
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ, D3D11_SDK_VERSION,
    D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM;
use windows::Win32::Graphics::Dxgi::{
    IDXGIDevice, IDXGIOutput1, IDXGIOutputDuplication, DXGI_ERROR_WAIT_TIMEOUT,
    DXGI_OUTDUPL_FRAME_INFO,
};
use windows::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, ReleaseDC,
    SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT, DIB_RGB_COLORS, HBITMAP, HDC,
    HGDIOBJ, SRCCOPY,
};
use windows::Win32::UI::WindowsAndMessaging::{
    DrawIconEx, GetCursorInfo, GetIconInfo, GetSystemMetrics, CURSORINFO, CURSOR_SHOWING,
    DI_NORMAL, HICON, ICONINFO, SM_CXSCREEN, SM_CYSCREEN,
};

use crate::image_util::{bgra_scale_to_rgb, compute_scaled_size};
use crate::win::desktop::sync_thread_to_input_desktop;

pub enum CaptureStatus {
    Frame {
        dst_w: u16,
        dst_h: u16,
    },
    Timeout,
}

struct ScreenDcGuard(HDC);
impl Drop for ScreenDcGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = ReleaseDC(HWND(ptr::null_mut()), self.0);
            }
        }
    }
}

struct MemDcGuard(HDC);
impl Drop for MemDcGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = DeleteDC(self.0);
            }
        }
    }
}

struct BitmapGuard(HBITMAP);
impl Drop for BitmapGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = DeleteObject(HGDIOBJ(self.0.0));
            }
        }
    }
}

struct DxgiCapturer {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    dupl: IDXGIOutputDuplication,
    staging: Option<ID3D11Texture2D>,
    width: u32,
    height: u32,
}

impl DxgiCapturer {
    fn new() -> Result<Self, String> {
        unsafe {
            let mut device = None;
            let mut context = None;
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
            .map_err(|e| format!("D3D11CreateDevice failed: {e}"))?;

            let device = device.ok_or("D3D11CreateDevice returned null device")?;
            let context = context.ok_or("D3D11CreateDevice returned null context")?;

            let dxgi_device: IDXGIDevice = device
                .cast()
                .map_err(|e| format!("IDXGIDevice cast failed: {e}"))?;
            let adapter = dxgi_device
                .GetAdapter()
                .map_err(|e| format!("GetAdapter failed: {e}"))?;
            let output = adapter
                .EnumOutputs(0)
                .map_err(|e| format!("EnumOutputs(0) failed: {e}"))?;
            let output1: IDXGIOutput1 = output
                .cast()
                .map_err(|e| format!("IDXGIOutput1 cast failed: {e}"))?;
            let dupl = output1
                .DuplicateOutput(&device)
                .map_err(|e| format!("DuplicateOutput failed: {e}"))?;

            let desc = dupl.GetDesc();
            let width = desc.ModeDesc.Width;
            let height = desc.ModeDesc.Height;

            info!("DXGI Desktop Duplication initialized ({width}x{height})");
            Ok(Self {
                device,
                context,
                dupl,
                staging: None,
                width,
                height,
            })
        }
    }

    fn ensure_staging(&mut self, desc: &D3D11_TEXTURE2D_DESC) -> Result<ID3D11Texture2D, String> {
        if let Some(tex) = &self.staging {
            let mut cur = D3D11_TEXTURE2D_DESC::default();
            unsafe { tex.GetDesc(&mut cur) };
            if cur.Width == desc.Width && cur.Height == desc.Height && cur.Format == desc.Format {
                return Ok(tex.clone());
            }
        }

        let staging_desc = D3D11_TEXTURE2D_DESC {
            Width: desc.Width,
            Height: desc.Height,
            MipLevels: 1,
            ArraySize: 1,
            Format: desc.Format,
            SampleDesc: desc.SampleDesc,
            Usage: D3D11_USAGE_STAGING,
            BindFlags: 0,
            CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
            MiscFlags: 0,
        };

        let mut staging = None;
        unsafe {
            self.device
                .CreateTexture2D(&staging_desc, None, Some(&mut staging))
                .map_err(|e| format!("CreateTexture2D staging failed: {e}"))?;
        }
        let tex = staging.ok_or("CreateTexture2D returned null")?;
        self.staging = Some(tex.clone());
        self.width = desc.Width;
        self.height = desc.Height;
        Ok(tex)
    }

    fn capture(
        &mut self,
        timeout_ms: u32,
        max_width: u32,
        out_rgb: &mut Vec<u8>,
    ) -> Result<CaptureStatus, String> {
        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut resource = None;

        let hr = unsafe {
            self.dupl
                .AcquireNextFrame(timeout_ms, &mut frame_info, &mut resource)
        };
        if let Err(err) = hr {
            if err.code() == DXGI_ERROR_WAIT_TIMEOUT {
                return Ok(CaptureStatus::Timeout);
            }
            return Err(format!("AcquireNextFrame failed: {err}"));
        }

        struct FrameReleaser(IDXGIOutputDuplication);
        impl Drop for FrameReleaser {
            fn drop(&mut self) {
                unsafe {
                    let _ = self.0.ReleaseFrame();
                }
            }
        }
        let _release = FrameReleaser(self.dupl.clone());

        let res = resource.ok_or("AcquireNextFrame returned null resource")?;
        let tex: ID3D11Texture2D = res
            .cast()
            .map_err(|e| format!("Texture2D cast failed: {e}"))?;

        let mut desc = D3D11_TEXTURE2D_DESC::default();
        unsafe { tex.GetDesc(&mut desc) };
        if desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM {
            return Err(format!("Unsupported DXGI format: {:?}", desc.Format));
        }

        let staging = self.ensure_staging(&desc)?;
        unsafe {
            self.context.CopyResource(&staging, &tex);
        }

        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        unsafe {
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(|e| format!("D3D11 Map failed: {e}"))?;
        }

        let (dst_w, dst_h) = compute_scaled_size(desc.Width, desc.Height, max_width);
        let row_pitch = mapped.RowPitch as usize;
        let total_bytes = row_pitch
            .checked_mul(desc.Height as usize)
            .ok_or_else(|| "DXGI mapped buffer size overflow".to_string())?;
        if mapped.pData.is_null() {
            unsafe {
                self.context.Unmap(&staging, 0);
            }
            return Err("D3D11 Map returned null pointer".to_string());
        }
        let slice =
            unsafe { std::slice::from_raw_parts(mapped.pData as *const u8, total_bytes) };
        let conv_res = bgra_scale_to_rgb(slice, desc.Width, desc.Height, row_pitch, dst_w, dst_h, out_rgb);

        unsafe {
            self.context.Unmap(&staging, 0);
        }
        conv_res?;

        Ok(CaptureStatus::Frame {
            dst_w: dst_w as u16,
            dst_h: dst_h as u16,
        })
    }
}

struct GdiCapturer {
    width: i32,
    height: i32,
    mem_dc: MemDcGuard,
    bitmap: BitmapGuard,
    old_obj: HGDIOBJ,
    bits: *mut u8,
}

unsafe impl Send for GdiCapturer {}

impl GdiCapturer {
    fn new() -> Result<Self, String> {
        let width = unsafe { GetSystemMetrics(SM_CXSCREEN) };
        let height = unsafe { GetSystemMetrics(SM_CYSCREEN) };
        if width <= 0 || height <= 0 {
            return Err(format!("Invalid screen size {width}x{height}"));
        }

        let screen_dc = ScreenDcGuard(unsafe { GetDC(HWND(ptr::null_mut())) });
        if screen_dc.0.is_invalid() {
            return Err("GetDC(NULL) failed".to_string());
        }

        let mem_dc = MemDcGuard(unsafe { CreateCompatibleDC(screen_dc.0) });
        if mem_dc.0.is_invalid() {
            return Err("CreateCompatibleDC failed".to_string());
        }

        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: width,
                biHeight: -height, // top-down DIB
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };

        let mut bits: *mut std::ffi::c_void = ptr::null_mut();
        let bitmap = BitmapGuard(
            unsafe { CreateDIBSection(mem_dc.0, &bmi, DIB_RGB_COLORS, &mut bits, None, 0) }
                .map_err(|e| format!("CreateDIBSection failed: {e}"))?,
        );
        if bits.is_null() {
            return Err("CreateDIBSection returned null pixel buffer".to_string());
        }
        let old_obj = unsafe { SelectObject(mem_dc.0, HGDIOBJ(bitmap.0 .0)) };

        debug!("GDI BitBlt capturer initialized ({width}x{height})");
        Ok(Self {
            width,
            height,
            mem_dc,
            bitmap,
            old_obj,
            bits: bits as *mut u8,
        })
    }

    fn capture(&mut self, max_width: u32, out_rgb: &mut Vec<u8>) -> Result<CaptureStatus, String> {
        let cur_w = unsafe { GetSystemMetrics(SM_CXSCREEN) };
        let cur_h = unsafe { GetSystemMetrics(SM_CYSCREEN) };
        if cur_w != self.width || cur_h != self.height {
            return Err("Screen resolution changed".to_string());
        }

        let screen_dc = ScreenDcGuard(unsafe { GetDC(HWND(ptr::null_mut())) });
        if screen_dc.0.is_invalid() {
            return Err("GetDC(NULL) failed".to_string());
        }

        unsafe {
            BitBlt(
                self.mem_dc.0,
                0,
                0,
                self.width,
                self.height,
                screen_dc.0,
                0,
                0,
                SRCCOPY | CAPTUREBLT,
            )
            .map_err(|e| format!("BitBlt failed: {e}"))?;
        }

        // Draw active hardware cursor so remote user sees the cursor on Winlogon/GDI too.
        self.draw_cursor();

        let src_w = self.width as u32;
        let src_h = self.height as u32;
        let stride = src_w as usize * 4;
        let (dst_w, dst_h) = compute_scaled_size(src_w, src_h, max_width);
        let slice = unsafe { std::slice::from_raw_parts(self.bits, stride * src_h as usize) };
        bgra_scale_to_rgb(slice, src_w, src_h, stride, dst_w, dst_h, out_rgb)?;

        Ok(CaptureStatus::Frame {
            dst_w: dst_w as u16,
            dst_h: dst_h as u16,
        })
    }

    fn draw_cursor(&self) {
        let mut info = CURSORINFO {
            cbSize: std::mem::size_of::<CURSORINFO>() as u32,
            ..Default::default()
        };
        if unsafe { GetCursorInfo(&mut info) }.is_err() || info.flags != CURSOR_SHOWING {
            return;
        }
        let mut icon_info = ICONINFO::default();
        if unsafe { GetIconInfo(HICON(info.hCursor.0), &mut icon_info) }.is_err() {
            return;
        }
        let x = info.ptScreenPos.x - icon_info.xHotspot as i32;
        let y = info.ptScreenPos.y - icon_info.yHotspot as i32;
        unsafe {
            let _ = DrawIconEx(
                self.mem_dc.0,
                x,
                y,
                HICON(info.hCursor.0),
                0,
                0,
                0,
                None,
                DI_NORMAL,
            );
            if !icon_info.hbmMask.is_invalid() {
                let _ = DeleteObject(HGDIOBJ(icon_info.hbmMask.0));
            }
            if !icon_info.hbmColor.is_invalid() {
                let _ = DeleteObject(HGDIOBJ(icon_info.hbmColor.0));
            }
        }
    }
}

impl Drop for GdiCapturer {
    fn drop(&mut self) {
        if !self.mem_dc.0.is_invalid() && !self.old_obj.is_invalid() {
            unsafe {
                let _ = SelectObject(self.mem_dc.0, self.old_obj);
            }
        }
        let _ = &self.bitmap;
    }
}

pub struct HybridCapturer {
    dxgi: Option<DxgiCapturer>,
    gdi: Option<GdiCapturer>,
    last_dxgi_retry: Instant,
}

impl HybridCapturer {
    pub fn new() -> Self {
        Self {
            dxgi: None,
            gdi: None,
            last_dxgi_retry: Instant::now() - Duration::from_secs(10),
        }
    }

    pub fn initial_size(&self) -> (u16, u16) {
        let w = unsafe { GetSystemMetrics(SM_CXSCREEN) }.max(0) as u16;
        let h = unsafe { GetSystemMetrics(SM_CYSCREEN) }.max(0) as u16;
        (w, h)
    }

    pub fn capture_frame(
        &mut self,
        timeout_ms: u32,
        max_width: u32,
        out_rgb: &mut Vec<u8>,
    ) -> Result<CaptureStatus, String> {
        let (switched, is_secure) = sync_thread_to_input_desktop();
        if switched || is_secure {
            // Reinitialize capture handles when moving between Default and Winlogon desktops.
            if is_secure {
                self.dxgi = None;
            }
            if switched {
                self.dxgi = None;
                self.gdi = None;
            }
        }

        if !is_secure {
            if self.dxgi.is_none() && self.last_dxgi_retry.elapsed() >= Duration::from_secs(2) {
                self.last_dxgi_retry = Instant::now();
                match DxgiCapturer::new() {
                    Ok(d) => {
                        self.dxgi = Some(d);
                        self.gdi = None;
                    }
                    Err(err) => {
                        debug!("DXGI unavailable, using GDI fallback: {err}");
                    }
                }
            }

            if let Some(dxgi) = &mut self.dxgi {
                match dxgi.capture(timeout_ms, max_width, out_rgb) {
                    Ok(status) => return Ok(status),
                    Err(err) => {
                        debug!("DXGI capture lost ({err}), falling back to GDI");
                        self.dxgi = None;
                    }
                }
            }
        }

        if self.gdi.is_none() {
            self.gdi = Some(GdiCapturer::new()?);
        }
        match self.gdi.as_mut().unwrap().capture(max_width, out_rgb) {
            Ok(status) => Ok(status),
            Err(err) => {
                self.gdi = None;
                Err(err)
            }
        }
    }
}
