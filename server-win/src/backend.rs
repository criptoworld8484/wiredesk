//! Abstract desktop capture/input backend, coalescing input dispatcher, and MockBackend.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU8, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use crate::config::ServerConfig;
use crate::image_util::{compute_scaled_size, encode_jpeg_rgb};
use crate::protocol::MouseButton;

pub type FrameCallback = Arc<dyn Fn(u16, u16, Vec<u8>) + Send + Sync>;

pub trait DesktopBackend: Send + Sync {
    fn start(&self, on_frame: FrameCallback) -> Result<(u16, u16), String>;
    fn stop(&self);
    fn set_streaming_active(&self, _active: bool) {}
    fn update_settings(&self, fps: Option<u32>, quality: Option<u8>, max_width: Option<u32>);
    fn pointer_motion_abs(&self, nx: f32, ny: f32);
    fn pointer_motion_rel(&self, dx: f32, dy: f32);
    fn pointer_button(&self, button: MouseButton, pressed: bool);
    fn pointer_scroll(&self, dx: i32, dy: i32);
    fn keyboard_keysym(&self, keysym: u32, pressed: bool);
}

#[derive(Debug)]
#[allow(dead_code)]
enum InputItem {
    Rel(f32, f32),
    Abs(f32, f32),
    Button(MouseButton, bool),
    Scroll(i32, i32),
    Key(u32, bool),
    Flush(Arc<(Mutex<bool>, Condvar)>),
}

struct InputQueueState {
    queue: VecDeque<InputItem>,
    stopped: bool,
}

/// Runs input injection off the async runtime thread with motion coalescing.
/// Consecutive relative moves are summed; consecutive absolute moves keep only
/// the latest position. Buttons, scrolls, and keys act as ordering barriers.
pub struct InputCoalescer {
    shared: Arc<(Mutex<InputQueueState>, Condvar)>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

impl InputCoalescer {
    pub fn start<F>(handler: F) -> Self
    where
        F: FnMut(InputEvent) + Send + 'static,
    {
        let shared = Arc::new((
            Mutex::new(InputQueueState {
                queue: VecDeque::new(),
                stopped: false,
            }),
            Condvar::new(),
        ));
        let worker_shared = Arc::clone(&shared);
        let handle = thread::Builder::new()
            .name("wiredesk-input".to_string())
            .spawn(move || {
                let mut handler = handler;
                let (lock, cvar) = &*worker_shared;
                loop {
                    let item = {
                        let mut state = lock.lock().unwrap();
                        while state.queue.is_empty() && !state.stopped {
                            state = cvar.wait(state).unwrap();
                        }
                        if state.stopped {
                            return;
                        }
                        state.queue.pop_front()
                    };
                    let Some(item) = item else { continue };
                    match item {
                        InputItem::Rel(dx, dy) => handler(InputEvent::Rel(dx, dy)),
                        InputItem::Abs(nx, ny) => handler(InputEvent::Abs(nx, ny)),
                        InputItem::Button(b, p) => handler(InputEvent::Button(b, p)),
                        InputItem::Scroll(dx, dy) => handler(InputEvent::Scroll(dx, dy)),
                        InputItem::Key(sym, p) => handler(InputEvent::Key(sym, p)),
                        InputItem::Flush(done) => {
                            let (dlock, dcvar) = &*done;
                            let mut guard = dlock.lock().unwrap();
                            *guard = true;
                            dcvar.notify_all();
                        }
                    }
                }
            })
            .expect("spawn wiredesk-input thread");

        Self {
            shared,
            worker: Mutex::new(Some(handle)),
        }
    }

    pub fn submit_rel(&self, dx: f32, dy: f32) {
        let (lock, cvar) = &*self.shared;
        let mut state = lock.lock().unwrap();
        if state.stopped {
            return;
        }
        if let Some(InputItem::Rel(px, py)) = state.queue.back_mut() {
            *px += dx;
            *py += dy;
        } else {
            state.queue.push_back(InputItem::Rel(dx, dy));
        }
        cvar.notify_one();
    }

    pub fn submit_abs(&self, nx: f32, ny: f32) {
        let (lock, cvar) = &*self.shared;
        let mut state = lock.lock().unwrap();
        if state.stopped {
            return;
        }
        if let Some(InputItem::Abs(px, py)) = state.queue.back_mut() {
            *px = nx;
            *py = ny;
        } else {
            state.queue.push_back(InputItem::Abs(nx, ny));
        }
        cvar.notify_one();
    }

    pub fn submit_button(&self, button: MouseButton, pressed: bool) {
        self.push_barrier(InputItem::Button(button, pressed));
    }

    #[allow(dead_code)]
    pub fn submit_scroll(&self, dx: i32, dy: i32) {
        self.push_barrier(InputItem::Scroll(dx, dy));
    }

    pub fn submit_key(&self, keysym: u32, pressed: bool) {
        self.push_barrier(InputItem::Key(keysym, pressed));
    }

    #[cfg(test)]
    pub fn flush(&self, timeout: Duration) -> bool {
        let done = Arc::new((Mutex::new(false), Condvar::new()));
        self.push_barrier(InputItem::Flush(Arc::clone(&done)));
        let (dlock, dcvar) = &*done;
        let guard = dlock.lock().unwrap();
        let (guard, _) = dcvar
            .wait_timeout_while(guard, timeout, |finished| !*finished)
            .unwrap();
        *guard
    }

    pub fn stop(&self) {
        {
            let (lock, cvar) = &*self.shared;
            let mut state = lock.lock().unwrap();
            state.stopped = true;
            state.queue.clear();
            cvar.notify_all();
        }
        if let Some(handle) = self.worker.lock().unwrap().take() {
            let _ = handle.join();
        }
    }

    fn push_barrier(&self, item: InputItem) {
        let (lock, cvar) = &*self.shared;
        let mut state = lock.lock().unwrap();
        if state.stopped {
            return;
        }
        state.queue.push_back(item);
        cvar.notify_one();
    }
}

impl Drop for InputCoalescer {
    fn drop(&mut self) {
        self.stop();
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum InputEvent {
    Rel(f32, f32),
    Abs(f32, f32),
    Button(MouseButton, bool),
    Scroll(i32, i32),
    Key(u32, bool),
}

#[derive(Debug, Clone, PartialEq)]
pub enum RecordedEvent {
    MoveAbs(f32, f32),
    MoveRel(f32, f32),
    Button(MouseButton, bool),
    Scroll(i32, i32),
    Key(u32, bool),
    Settings(Option<u32>, Option<u8>, Option<u32>),
    StreamingActive(bool),
}

/// Synthetic JPEG backend for cross-platform E2E testing and `--mock` dry runs.
pub struct MockBackend {
    base_width: u32,
    base_height: u32,
    fps: Arc<AtomicU32>,
    quality: Arc<AtomicU8>,
    max_width: Arc<AtomicU32>,
    stop_flag: Arc<AtomicBool>,
    cursor: Arc<Mutex<(f32, f32)>>,
    pub events: Arc<Mutex<Vec<RecordedEvent>>>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

impl MockBackend {
    pub fn new(config: &ServerConfig, base_width: u32, base_height: u32) -> Self {
        Self {
            base_width,
            base_height,
            fps: Arc::new(AtomicU32::new(config.fps.max(1))),
            quality: Arc::new(AtomicU8::new(config.quality)),
            max_width: Arc::new(AtomicU32::new(config.max_width)),
            stop_flag: Arc::new(AtomicBool::new(false)),
            cursor: Arc::new(Mutex::new((base_width as f32 / 2.0, base_height as f32 / 2.0))),
            events: Arc::new(Mutex::new(Vec::new())),
            worker: Mutex::new(None),
        }
    }

    fn emit_frame(
        on_frame: &FrameCallback,
        base_w: u32,
        base_h: u32,
        max_w: u32,
        quality: u8,
        cx: f32,
        cy: f32,
        frame_num: u64,
    ) {
        let (out_w, out_h) = compute_scaled_size(base_w, base_h, max_w);
        if out_w == 0 || out_h == 0 {
            return;
        }
        let mut rgb = vec![24u8; out_w as usize * out_h as usize * 3];
        // Simple slate background + moving amber cursor square + blue border
        let sx = ((cx / base_w as f32) * out_w as f32) as i32;
        let sy = ((cy / base_h as f32) * out_h as f32) as i32;
        let shift = (frame_num % 40) as i32;
        for y in 0..out_h as usize {
            for x in 0..out_w as usize {
                let idx = (y * out_w as usize + x) * 3;
                let border = x < 4 || y < 4 || x + 4 >= out_w as usize || y + 4 >= out_h as usize;
                if (x as i32 - sx).abs() <= 6 && (y as i32 - sy).abs() <= 6 {
                    rgb[idx] = 255;
                    rgb[idx + 1] = 196;
                    rgb[idx + 2] = 61;
                } else if border {
                    rgb[idx] = 72;
                    rgb[idx + 1] = 148;
                    rgb[idx + 2] = 255;
                } else if (x as i32 - 40 - shift).abs() <= 16 && (20..52).contains(&y) {
                    rgb[idx] = 56;
                    rgb[idx + 1] = 189;
                    rgb[idx + 2] = 248;
                } else {
                    rgb[idx] = 20;
                    rgb[idx + 1] = 26;
                    rgb[idx + 2] = 36;
                }
            }
        }

        let mut jpeg = Vec::new();
        if encode_jpeg_rgb(&rgb, out_w as u16, out_h as u16, quality, &mut jpeg).is_ok() {
            on_frame(out_w as u16, out_h as u16, jpeg);
        }
    }
}

impl DesktopBackend for MockBackend {
    fn start(&self, on_frame: FrameCallback) -> Result<(u16, u16), String> {
        self.stop_flag.store(false, Ordering::SeqCst);
        let (cx, cy) = *self.cursor.lock().unwrap();
        Self::emit_frame(
            &on_frame,
            self.base_width,
            self.base_height,
            self.max_width.load(Ordering::Relaxed),
            self.quality.load(Ordering::Relaxed),
            cx,
            cy,
            0,
        );

        let base_w = self.base_width;
        let base_h = self.base_height;
        let fps = Arc::clone(&self.fps);
        let quality = Arc::clone(&self.quality);
        let max_width = Arc::clone(&self.max_width);
        let stop_flag = Arc::clone(&self.stop_flag);
        let cursor = Arc::clone(&self.cursor);

        let handle = thread::Builder::new()
            .name("wiredesk-mock".to_string())
            .spawn(move || {
                let mut count = 1u64;
                while !stop_flag.load(Ordering::Relaxed) {
                    let interval_ms = (1000 / fps.load(Ordering::Relaxed).max(1)) as u64;
                    thread::sleep(Duration::from_millis(interval_ms));
                    if stop_flag.load(Ordering::Relaxed) {
                        break;
                    }
                    let (cx, cy) = *cursor.lock().unwrap();
                    Self::emit_frame(
                        &on_frame,
                        base_w,
                        base_h,
                        max_width.load(Ordering::Relaxed),
                        quality.load(Ordering::Relaxed),
                        cx,
                        cy,
                        count,
                    );
                    count = count.wrapping_add(1);
                }
            })
            .map_err(|e| e.to_string())?;

        *self.worker.lock().unwrap() = Some(handle);
        Ok((self.base_width as u16, self.base_height as u16))
    }

    fn stop(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        if let Some(handle) = self.worker.lock().unwrap().take() {
            let _ = handle.join();
        }
    }

    fn set_streaming_active(&self, active: bool) {
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::StreamingActive(active));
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
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::Settings(fps, quality, max_width));
    }

    fn pointer_motion_abs(&self, nx: f32, ny: f32) {
        let mut c = self.cursor.lock().unwrap();
        c.0 = nx * self.base_width as f32;
        c.1 = ny * self.base_height as f32;
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::MoveAbs(nx, ny));
    }

    fn pointer_motion_rel(&self, dx: f32, dy: f32) {
        let mut c = self.cursor.lock().unwrap();
        c.0 = (c.0 + dx).clamp(0.0, self.base_width as f32);
        c.1 = (c.1 + dy).clamp(0.0, self.base_height as f32);
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::MoveRel(dx, dy));
    }

    fn pointer_button(&self, button: MouseButton, pressed: bool) {
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::Button(button, pressed));
    }

    fn pointer_scroll(&self, dx: i32, dy: i32) {
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::Scroll(dx, dy));
    }

    fn keyboard_keysym(&self, keysym: u32, pressed: bool) {
        self.events
            .lock()
            .unwrap()
            .push(RecordedEvent::Key(keysym, pressed));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn coalesces_rel_and_abs_with_barriers() {
        let events = Arc::new(Mutex::new(Vec::new()));
        let gate = Arc::new((Mutex::new(false), Condvar::new()));
        let started = Arc::new((Mutex::new(false), Condvar::new()));

        let ev_cb = Arc::clone(&events);
        let gate_cb = Arc::clone(&gate);
        let started_cb = Arc::clone(&started);
        let coalescer = InputCoalescer::start(move |ev| {
            let (sl, sc) = &*started_cb;
            let mut s = sl.lock().unwrap();
            if !*s {
                *s = true;
                sc.notify_all();
                drop(s);
                let (gl, gc) = &*gate_cb;
                let g = gl.lock().unwrap();
                drop(gc.wait_while(g, |open| !*open).unwrap());
            }
            ev_cb.lock().unwrap().push(ev);
        });

        coalescer.submit_rel(1.0, 2.0);
        {
            let (sl, sc) = &*started;
            let s = sl.lock().unwrap();
            drop(sc.wait_while(s, |ok| !*ok).unwrap());
        }
        coalescer.submit_rel(3.0, 4.0);
        coalescer.submit_rel(5.0, -1.0);
        coalescer.submit_button(MouseButton::Left, true);
        coalescer.submit_abs(0.1, 0.2);
        coalescer.submit_abs(0.8, 0.9);
        coalescer.submit_key(0xFF0D, true);

        {
            let (gl, gc) = &*gate;
            *gl.lock().unwrap() = true;
            gc.notify_all();
        }
        assert!(coalescer.flush(Duration::from_secs(2)));
        coalescer.stop();

        assert_eq!(
            *events.lock().unwrap(),
            vec![
                InputEvent::Rel(1.0, 2.0),
                InputEvent::Rel(8.0, 3.0),
                InputEvent::Button(MouseButton::Left, true),
                InputEvent::Abs(0.8, 0.9),
                InputEvent::Key(0xFF0D, true),
            ]
        );
    }
}
