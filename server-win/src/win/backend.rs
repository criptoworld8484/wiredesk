//! `DesktopBackend` implementation combining `HybridCapturer` and `WinInputInjector`.

use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU8, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use tracing::{debug, info};

use crate::backend::{DesktopBackend, FrameCallback, InputCoalescer, InputEvent};
use crate::config::ServerConfig;
use crate::image_util::encode_jpeg_rgb;
use crate::protocol::MouseButton;
use crate::win::capture::{CaptureStatus, HybridCapturer};
use crate::win::input::WinInputInjector;

pub struct WindowsBackend {
    fps: Arc<AtomicU32>,
    quality: Arc<AtomicU8>,
    max_width: Arc<AtomicU32>,
    stop_flag: Arc<AtomicBool>,
    streaming: Arc<(Mutex<bool>, Condvar)>,
    input: Mutex<Option<InputCoalescer>>,
    capture_thread: Mutex<Option<JoinHandle<()>>>,
}

impl WindowsBackend {
    pub fn new(config: &ServerConfig) -> Self {
        Self {
            fps: Arc::new(AtomicU32::new(config.fps.max(1))),
            quality: Arc::new(AtomicU8::new(config.quality)),
            max_width: Arc::new(AtomicU32::new(config.max_width)),
            stop_flag: Arc::new(AtomicBool::new(false)),
            streaming: Arc::new((Mutex::new(false), Condvar::new())),
            input: Mutex::new(None),
            capture_thread: Mutex::new(None),
        }
    }
}

impl DesktopBackend for WindowsBackend {
    fn start(&self, on_frame: FrameCallback) -> Result<(u16, u16), String> {
        self.stop_flag.store(false, Ordering::SeqCst);

        let coalescer = InputCoalescer::start(|event| {
            // Injector lives exclusively on the dedicated wiredesk-input thread.
            thread_local! {
                static INJECTOR: std::cell::RefCell<WinInputInjector> =
                    std::cell::RefCell::new(WinInputInjector::new());
            }
            INJECTOR.with(|cell| {
                let mut inj = cell.borrow_mut();
                match event {
                    InputEvent::Rel(dx, dy) => inj.pointer_motion_rel(dx, dy),
                    InputEvent::Abs(nx, ny) => inj.pointer_motion_abs(nx, ny),
                    InputEvent::Button(btn, down) => inj.pointer_button(btn, down),
                    InputEvent::Scroll(dx, dy) => inj.pointer_scroll(dx, dy),
                    InputEvent::Key(sym, down) => inj.keyboard_keysym(sym, down),
                }
            });
        });
        *self.input.lock().unwrap() = Some(coalescer);

        let capturer = HybridCapturer::new();
        let init_size = capturer.initial_size();

        let fps = Arc::clone(&self.fps);
        let quality = Arc::clone(&self.quality);
        let max_width = Arc::clone(&self.max_width);
        let stop_flag = Arc::clone(&self.stop_flag);
        let streaming = Arc::clone(&self.streaming);

        let handle = thread::Builder::new()
            .name("wiredesk-capture".to_string())
            .spawn(move || {
                let mut capturer = capturer;
                let mut rgb_buf = Vec::new();
                let mut jpeg_buf = Vec::new();
                let mut last_emit = Instant::now() - Duration::from_secs(1);

                info!("Windows capture loop started");
                while !stop_flag.load(Ordering::Relaxed) {
                    // Sleep idle with 0% CPU while no client is connected.
                    {
                        let (lock, cvar) = &*streaming;
                        let mut active = lock.lock().unwrap();
                        while !*active && !stop_flag.load(Ordering::Relaxed) {
                            active = cvar.wait(active).unwrap();
                        }
                        if stop_flag.load(Ordering::Relaxed) {
                            break;
                        }
                    }

                    let target_fps = fps.load(Ordering::Relaxed).max(1);
                    let interval = Duration::from_micros(1_000_000 / target_fps as u64);
                    let elapsed = last_emit.elapsed();
                    if elapsed < interval {
                        thread::sleep(interval - elapsed);
                        continue;
                    }

                    let max_w = max_width.load(Ordering::Relaxed);
                    let q = quality.load(Ordering::Relaxed);
                    let timeout_ms = (interval.as_millis() as u32).clamp(16, 100);

                    match capturer.capture_frame(timeout_ms, max_w, &mut rgb_buf) {
                        Ok(CaptureStatus::Frame { dst_w, dst_h, .. }) => {
                            if let Err(err) =
                                encode_jpeg_rgb(&rgb_buf, dst_w, dst_h, q, &mut jpeg_buf)
                            {
                                debug!("JPEG encode error: {err}");
                                continue;
                            }
                            last_emit = Instant::now();
                            on_frame(dst_w, dst_h, jpeg_buf.clone());
                        }
                        Ok(CaptureStatus::Timeout) => {}
                        Err(err) => {
                            debug!("Capture step failed: {err}");
                            thread::sleep(Duration::from_millis(120));
                        }
                    }
                }
                info!("Windows capture loop stopped");
            })
            .map_err(|e| format!("Failed to spawn capture thread: {e}"))?;

        *self.capture_thread.lock().unwrap() = Some(handle);
        Ok(init_size)
    }

    fn stop(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        {
            let (lock, cvar) = &*self.streaming;
            *lock.lock().unwrap() = false;
            cvar.notify_all();
        }
        if let Some(handle) = self.capture_thread.lock().unwrap().take() {
            let _ = handle.join();
        }
        let coalescer = self.input.lock().unwrap().take();
        if let Some(c) = coalescer {
            c.stop();
        }
    }

    fn set_streaming_active(&self, active: bool) {
        let (lock, cvar) = &*self.streaming;
        *lock.lock().unwrap() = active;
        cvar.notify_all();
    }

    fn update_settings(&self, fps: Option<u32>, quality: Option<u8>, max_width: Option<u32>) {
        if let Some(v) = fps {
            self.fps.store(v.max(1), Ordering::Relaxed);
        }
        if let Some(v) = quality {
            self.quality.store(v, Ordering::Relaxed);
        }
        if let Some(v) = max_width {
            self.max_width.store(v, Ordering::Relaxed);
        }
    }

    fn pointer_motion_abs(&self, nx: f32, ny: f32) {
        if let Some(c) = self.input.lock().unwrap().as_ref() {
            c.submit_abs(nx, ny);
        }
    }

    fn pointer_motion_rel(&self, dx: f32, dy: f32) {
        if let Some(c) = self.input.lock().unwrap().as_ref() {
            c.submit_rel(dx, dy);
        }
    }

    fn pointer_button(&self, button: MouseButton, pressed: bool) {
        if let Some(c) = self.input.lock().unwrap().as_ref() {
            c.submit_button(button, pressed);
        }
    }

    fn pointer_scroll(&self, dx: i32, dy: i32) {
        if let Some(c) = self.input.lock().unwrap().as_ref() {
            c.submit_scroll(dx, dy);
        }
    }

    fn keyboard_keysym(&self, keysym: u32, pressed: bool) {
        if let Some(c) = self.input.lock().unwrap().as_ref() {
            c.submit_key(keysym, pressed);
        }
    }
}
