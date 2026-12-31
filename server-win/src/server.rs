//! Async WebSocket server with token auth, rate limiting, and `frame_ack` flow control.

use std::collections::{HashMap, HashSet, VecDeque};
use std::net::IpAddr;
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use serde_json::json;
use socket2::SockRef;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, watch, Notify};
use tokio_tungstenite::accept_hdr_async_with_config;
use tokio_tungstenite::tungstenite::handshake::server::{ErrorResponse, Request, Response};
use tokio_tungstenite::tungstenite::http::StatusCode;
use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
use tokio_tungstenite::tungstenite::protocol::{CloseFrame, Message, WebSocketConfig};
use tracing::{debug, info, warn};

use crate::backend::{DesktopBackend, FrameCallback};
use crate::config::ServerConfig;
use crate::protocol::{
    char_to_keysym, encode_video_frame, parse_client_message, ClientMessage,
    MAX_INCOMING_MESSAGE_BYTES,
};

pub const AUTH_TIMEOUT: Duration = Duration::from_secs(5);
pub const AUTH_MAX_FAILURES: usize = 5;
pub const AUTH_WINDOW: Duration = Duration::from_secs(60);
pub const CLOSE_AUTH_FAILED: u16 = 4001;
pub const MAX_IN_FLIGHT_FRAMES: usize = 2;
pub const FRAME_ACK_TIMEOUT: Duration = Duration::from_secs(1);
pub const SOCKET_SNDBUF_BYTES: usize = 128 * 1024;

pub type ClientsChangedCallback = Arc<dyn Fn(usize) + Send + Sync>;

fn constant_time_eq(a: &str, b: &str) -> bool {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    let mut diff = ab.len() ^ bb.len();
    for (&x, &y) in ab.iter().zip(bb.iter()) {
        diff |= (x ^ y) as usize;
    }
    diff == 0
}

#[derive(Default)]
struct FrameWindowState {
    pending: Option<(u32, Vec<u8>)>,
    in_flight: VecDeque<u32>,
    last_send_ts: Option<Instant>,
    closed: bool,
}

struct ClientSession {
    window: Mutex<FrameWindowState>,
    wakeup: Notify,
}

impl ClientSession {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            window: Mutex::new(FrameWindowState::default()),
            wakeup: Notify::new(),
        })
    }

    fn offer_frame(&self, seq: u32, payload: Vec<u8>) {
        let mut w = self.window.lock().unwrap();
        if w.closed {
            return;
        }
        w.pending = Some((seq, payload));
        drop(w);
        self.wakeup.notify_one();
    }

    fn ack_frame(&self, seq: u32) {
        let mut w = self.window.lock().unwrap();
        while let Some(&front) = w.in_flight.front() {
            if seq.wrapping_sub(front) < 0x8000_0000 {
                w.in_flight.pop_front();
            } else {
                break;
            }
        }
        drop(w);
        self.wakeup.notify_one();
    }

    fn close(&self) {
        let mut w = self.window.lock().unwrap();
        w.closed = true;
        w.pending = None;
        w.in_flight.clear();
        drop(w);
        self.wakeup.notify_waiters();
    }

    async fn next_frame(&self) -> Option<(u32, Vec<u8>)> {
        loop {
            let (notified, sleep_dur) = {
                let mut w = self.window.lock().unwrap();
                if w.closed {
                    return None;
                }
                if w.pending.is_some() {
                    if w.in_flight.len() < MAX_IN_FLIGHT_FRAMES {
                        let (seq, payload) = w.pending.take().unwrap();
                        // Record seq before sending so an early ack pops it cleanly.
                        w.in_flight.push_back(seq);
                        w.last_send_ts = Some(Instant::now());
                        return Some((seq, payload));
                    }
                    let elapsed = w
                        .last_send_ts
                        .map(|t| t.elapsed())
                        .unwrap_or(FRAME_ACK_TIMEOUT);
                    if elapsed >= FRAME_ACK_TIMEOUT {
                        w.in_flight.clear();
                        let (seq, payload) = w.pending.take().unwrap();
                        w.in_flight.push_back(seq);
                        w.last_send_ts = Some(Instant::now());
                        return Some((seq, payload));
                    }
                    (self.wakeup.notified(), Some(FRAME_ACK_TIMEOUT - elapsed))
                } else {
                    (self.wakeup.notified(), None)
                }
            };

            match sleep_dur {
                Some(timeout) => {
                    let _ = tokio::time::timeout(timeout, notified).await;
                }
                None => {
                    notified.await;
                }
            }
        }
    }
}

struct SharedState {
    config: Mutex<ServerConfig>,
    backend: Arc<dyn DesktopBackend>,
    on_clients_changed: Option<ClientsChangedCallback>,
    clients: Mutex<HashMap<u64, Arc<ClientSession>>>,
    next_client_id: AtomicUsize,
    seq: AtomicU32,
    latest_frame: Mutex<Option<(u32, Vec<u8>)>>,
    screen_size: Mutex<(u16, u16)>,
    auth_failures: Mutex<HashMap<IpAddr, VecDeque<Instant>>>,
}

impl SharedState {
    fn is_rate_limited(&self, ip: IpAddr) -> bool {
        let now = Instant::now();
        let mut map = self.auth_failures.lock().unwrap();
        let bucket = map.entry(ip).or_default();
        while bucket
            .front()
            .is_some_and(|t| now.duration_since(*t) > AUTH_WINDOW)
        {
            bucket.pop_front();
        }
        bucket.len() >= AUTH_MAX_FAILURES
    }

    fn record_auth_failure(&self, ip: IpAddr) {
        let mut map = self.auth_failures.lock().unwrap();
        map.entry(ip).or_default().push_back(Instant::now());
    }

    fn clear_auth_failures(&self, ip: IpAddr) {
        self.auth_failures.lock().unwrap().remove(&ip);
    }

    fn broadcast_frame(&self, width: u16, height: u16, jpeg: Vec<u8>) {
        let seq = self.seq.fetch_add(1, Ordering::Relaxed).wrapping_add(1);
        if width > 0 && height > 0 {
            *self.screen_size.lock().unwrap() = (width, height);
        }
        let payload = encode_video_frame(width, height, seq, &jpeg);
        *self.latest_frame.lock().unwrap() = Some((seq, payload.clone()));

        let clients: Vec<Arc<ClientSession>> = self
            .clients
            .lock()
            .unwrap()
            .values()
            .cloned()
            .collect();
        for client in clients {
            client.offer_frame(seq, payload.clone());
        }
    }

    fn register_client(&self, session: Arc<ClientSession>) -> u64 {
        let id = self.next_client_id.fetch_add(1, Ordering::Relaxed) as u64;
        let (was_empty, count) = {
            let mut map = self.clients.lock().unwrap();
            let was_empty = map.is_empty();
            map.insert(id, Arc::clone(&session));
            (was_empty, map.len())
        };
        if was_empty {
            self.backend.set_streaming_active(true);
        }
        if let Some(cb) = &self.on_clients_changed {
            cb(count);
        }
        if let Some((seq, payload)) = self.latest_frame.lock().unwrap().clone() {
            session.offer_frame(seq, payload);
        }
        id
    }

    fn unregister_client(&self, id: u64) {
        let (now_empty, count) = {
            let mut map = self.clients.lock().unwrap();
            map.remove(&id);
            (map.is_empty(), map.len())
        };
        if now_empty {
            *self.latest_frame.lock().unwrap() = None;
            self.backend.set_streaming_active(false);
        }
        if let Some(cb) = &self.on_clients_changed {
            cb(count);
        }
    }

    fn handle_message(&self, session: &ClientSession, msg: ClientMessage) -> Option<String> {
        match msg {
            ClientMessage::FrameAck { seq } => {
                session.ack_frame(seq);
                None
            }
            ClientMessage::MouseMoveAbs { x, y } => {
                self.backend.pointer_motion_abs(x, y);
                None
            }
            ClientMessage::MouseMoveRel { dx, dy } => {
                self.backend.pointer_motion_rel(dx, dy);
                None
            }
            ClientMessage::MouseButton { button, down } => {
                self.backend.pointer_button(button, down);
                None
            }
            ClientMessage::MouseScroll { dx, dy } => {
                self.backend.pointer_scroll(dx, dy);
                None
            }
            ClientMessage::Key { keysym, down } => {
                self.backend.keyboard_keysym(keysym, down);
                None
            }
            ClientMessage::Text { text } => {
                for ch in text.chars() {
                    if let Some(sym) = char_to_keysym(ch) {
                        self.backend.keyboard_keysym(sym, true);
                        self.backend.keyboard_keysym(sym, false);
                    }
                }
                None
            }
            ClientMessage::Settings {
                fps,
                quality,
                max_width,
            } => {
                {
                    let mut cfg = self.config.lock().unwrap();
                    if let Some(v) = fps {
                        cfg.fps = v;
                    }
                    if let Some(v) = quality {
                        cfg.quality = v;
                    }
                    if let Some(v) = max_width {
                        cfg.max_width = v;
                    }
                }
                self.backend.update_settings(fps, quality, max_width);
                None
            }
            ClientMessage::Ping { ts } => Some(json!({ "type": "pong", "ts": ts }).to_string()),
            ClientMessage::Auth { .. } => None,
        }
    }
}

pub struct WireDeskServer {
    state: Arc<SharedState>,
    listener: TcpListener,
    bound_port: u16,
}

impl WireDeskServer {
    pub async fn bind(
        config: ServerConfig,
        backend: Arc<dyn DesktopBackend>,
        on_clients_changed: Option<ClientsChangedCallback>,
    ) -> Result<Self, String> {
        let addr = format!("{}:{}", config.host, config.port);
        let listener = TcpListener::bind(&addr)
            .await
            .map_err(|e| format!("Failed to bind {addr}: {e}"))?;
        let bound_port = listener.local_addr().map_err(|e| e.to_string())?.port();

        let state = Arc::new(SharedState {
            config: Mutex::new(config),
            backend,
            on_clients_changed,
            clients: Mutex::new(HashMap::new()),
            next_client_id: AtomicUsize::new(1),
            seq: AtomicU32::new(0),
            latest_frame: Mutex::new(None),
            screen_size: Mutex::new((0, 0)),
            auth_failures: Mutex::new(HashMap::new()),
        });

        let cb_state = Arc::clone(&state);
        let on_frame: FrameCallback = Arc::new(move |w, h, jpeg| {
            cb_state.broadcast_frame(w, h, jpeg);
        });
        let (w, h) = state.backend.start(on_frame)?;
        if w > 0 && h > 0 {
            *state.screen_size.lock().unwrap() = (w, h);
        }

        info!(
            "WireDesk listening on ws://{}:{}/ws",
            state.config.lock().unwrap().host,
            bound_port
        );
        Ok(Self {
            state,
            listener,
            bound_port,
        })
    }

    pub fn bound_port(&self) -> u16 {
        self.bound_port
    }

    pub fn stop_backend(&self) {
        self.state.backend.stop();
        let clients: Vec<Arc<ClientSession>> = self
            .state
            .clients
            .lock()
            .unwrap()
            .values()
            .cloned()
            .collect();
        for c in clients {
            c.close();
        }
        self.state.clients.lock().unwrap().clear();
    }

    pub async fn run(self, mut shutdown: watch::Receiver<bool>) {
        loop {
            tokio::select! {
                changed = shutdown.changed() => {
                    if changed.is_err() || *shutdown.borrow() {
                        break;
                    }
                }
                accept_res = self.listener.accept() => {
                    match accept_res {
                        Ok((stream, peer)) => {
                            configure_socket(&stream);
                            let state = Arc::clone(&self.state);
                            let rx = shutdown.clone();
                            tokio::spawn(async move {
                                handle_connection(state, stream, peer.ip(), rx).await;
                            });
                        }
                        Err(err) => {
                            warn!("TCP accept error: {err}");
                        }
                    }
                }
            }
        }
        self.stop_backend();
    }
}

fn configure_socket(stream: &TcpStream) {
    let _ = stream.set_nodelay(true);
    let sock = SockRef::from(stream);
    let _ = sock.set_send_buffer_size(SOCKET_SNDBUF_BYTES);
}

async fn handle_connection(
    state: Arc<SharedState>,
    stream: TcpStream,
    peer_ip: IpAddr,
    mut shutdown: watch::Receiver<bool>,
) {
    let allowed: HashSet<&'static str> = ["/", "/ws"].into_iter().collect();
    let ws_cfg = WebSocketConfig::default()
        .max_message_size(Some(MAX_INCOMING_MESSAGE_BYTES))
        .max_frame_size(Some(MAX_INCOMING_MESSAGE_BYTES));

    let ws_stream = match accept_hdr_async_with_config(
        stream,
        move |req: &Request, response: Response| -> Result<Response, ErrorResponse> {
            let path = req.uri().path();
            if !allowed.contains(path) {
                let mut err = ErrorResponse::new(Some("WebSocket endpoint is /ws\n".to_string()));
                *err.status_mut() = StatusCode::NOT_FOUND;
                return Err(err);
            }
            Ok(response)
        },
        Some(ws_cfg),
    )
    .await
    {
        Ok(ws) => ws,
        Err(err) => {
            debug!("WebSocket handshake failed from {peer_ip}: {err}");
            return;
        }
    };

    let (mut sink, mut source) = ws_stream.split();

    // 1. Auth handshake
    if state.is_rate_limited(peer_ip) {
        warn!("Rate-limited auth attempt from {peer_ip}");
        let _ = sink
            .send(Message::Text(
                json!({ "type": "auth_error", "reason": "too many failed attempts" })
                    .to_string()
                    .into(),
            ))
            .await;
        let _ = sink
            .send(Message::Close(Some(CloseFrame {
                code: CloseCode::Library(CLOSE_AUTH_FAILED),
                reason: "rate limited".into(),
            })))
            .await;
        return;
    }

    let first_msg = tokio::time::timeout(AUTH_TIMEOUT, source.next()).await;
    let auth_text = match first_msg {
        Ok(Some(Ok(Message::Text(text)))) => text,
        Ok(_) => {
            send_auth_error(&mut sink, "expected auth message").await;
            return;
        }
        Err(_) => {
            send_auth_error(&mut sink, "auth timeout").await;
            return;
        }
    };

    let parsed = match parse_client_message(&auth_text) {
        Ok(m) => m,
        Err(e) => {
            send_auth_error(&mut sink, &e.0).await;
            return;
        }
    };

    let token = match parsed {
        ClientMessage::Auth { token } => token,
        _ => {
            send_auth_error(&mut sink, "auth required first").await;
            return;
        }
    };

    let (expected_token, fps, quality, max_width) = {
        let cfg = state.config.lock().unwrap();
        (cfg.token.clone(), cfg.fps, cfg.quality, cfg.max_width)
    };
    if !constant_time_eq(&token, &expected_token) {
        state.record_auth_failure(peer_ip);
        warn!("Rejected invalid token from {peer_ip}");
        send_auth_error(&mut sink, "invalid token").await;
        return;
    }
    state.clear_auth_failures(peer_ip);

    let (width, height) = *state.screen_size.lock().unwrap();
    let auth_ok = json!({
        "type": "auth_ok",
        "width": width,
        "height": height,
        "fps": fps,
        "quality": quality,
        "max_width": max_width,
    })
    .to_string();
    if sink.send(Message::Text(auth_ok.into())).await.is_err() {
        return;
    }

    // 2. Register session & spawn writer task (video frames + pong responses)
    let session = ClientSession::new();
    let client_id = state.register_client(Arc::clone(&session));
    let active_count = state.clients.lock().unwrap().len();
    info!("Client authenticated from {peer_ip} (active={active_count})");

    let (text_tx, mut text_rx) = mpsc::channel::<String>(32);
    let writer_session = Arc::clone(&session);
    let writer_task = tokio::spawn(async move {
        loop {
            tokio::select! {
                Some(txt) = text_rx.recv() => {
                    if sink.send(Message::Text(txt.into())).await.is_err() {
                        break;
                    }
                }
                frame_opt = writer_session.next_frame() => {
                    match frame_opt {
                        Some((_seq, payload)) => {
                            if sink.send(Message::Binary(payload.into())).await.is_err() {
                                break;
                            }
                        }
                        None => break,
                    }
                }
            }
        }
        let _ = sink.close().await;
    });

    // 3. Receive loop
    loop {
        tokio::select! {
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    break;
                }
            }
            next = source.next() => {
                match next {
                    Some(Ok(Message::Text(text))) => {
                        match parse_client_message(&text) {
                            Ok(msg) => {
                                if let Some(reply) = state.handle_message(&session, msg) {
                                    let _ = text_tx.try_send(reply);
                                }
                            }
                            Err(err) => {
                                debug!("Ignoring invalid message from {peer_ip}: {err}");
                            }
                        }
                    }
                    Some(Ok(Message::Close(_))) | None => break,
                    Some(Err(err)) => {
                        debug!("WebSocket read error from {peer_ip}: {err}");
                        break;
                    }
                    _ => {}
                }
            }
        }
    }

    session.close();
    writer_task.abort();
    state.unregister_client(client_id);
    let active_count = state.clients.lock().unwrap().len();
    info!("Client disconnected from {peer_ip} (active={active_count})");
}

async fn send_auth_error<S>(sink: &mut S, reason: &str)
where
    S: SinkExt<Message> + Unpin,
{
    let _ = sink
        .send(Message::Text(
            json!({ "type": "auth_error", "reason": reason })
                .to_string()
                .into(),
        ))
        .await;
    let _ = sink
        .send(Message::Close(Some(CloseFrame {
            code: CloseCode::Library(CLOSE_AUTH_FAILED),
            reason: reason.to_string().into(),
        })))
        .await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::{MockBackend, RecordedEvent};
    use crate::protocol::{decode_video_frame, MouseButton};
    use tokio_tungstenite::connect_async;

    fn test_config() -> ServerConfig {
        ServerConfig {
            host: "127.0.0.1".to_string(),
            port: 0,
            token: "secret-win-token".to_string(),
            fps: 15,
            quality: 60,
            max_width: 640,
            config_dir: std::env::temp_dir().join("wiredesk_srv_test"),
        }
    }

    #[tokio::test]
    async fn invalid_ws_path_returns_404() {
        let cfg = test_config();
        let backend = Arc::new(MockBackend::new(&cfg, 640, 360));
        let server = WireDeskServer::bind(cfg, backend, None).await.unwrap();
        let port = server.bound_port();
        let (tx, rx) = watch::channel(false);
        let task = tokio::spawn(server.run(rx));

        let err = connect_async(format!("ws://127.0.0.1:{port}/badpath"))
            .await
            .unwrap_err();
        assert!(format!("{err}").contains("404"));

        let _ = tx.send(true);
        let _ = task.await;
    }

    #[tokio::test]
    async fn auth_video_input_and_frame_ack_flow_control() {
        let cfg = test_config();
        let backend = Arc::new(MockBackend::new(&cfg, 1280, 720));
        let events = Arc::clone(&backend.events);
        let server = WireDeskServer::bind(cfg.clone(), backend, None)
            .await
            .unwrap();
        let port = server.bound_port();
        let (tx, rx) = watch::channel(false);
        let task = tokio::spawn(server.run(rx));

        let (mut ws, _) = connect_async(format!("ws://127.0.0.1:{port}/ws"))
            .await
            .unwrap();
        ws.send(Message::Text(
            json!({ "type": "auth", "token": cfg.token })
                .to_string()
                .into(),
        ))
        .await
        .unwrap();

        let auth_ok = match ws.next().await.unwrap().unwrap() {
            Message::Text(t) => serde_json::from_str::<serde_json::Value>(&t).unwrap(),
            other => panic!("expected auth_ok text, got {other:?}"),
        };
        assert_eq!(auth_ok["type"], "auth_ok");

        // Receive 2 frames (MAX_IN_FLIGHT_FRAMES = 2)
        let mut seqs = Vec::new();
        for _ in 0..2 {
            let msg = tokio::time::timeout(Duration::from_secs(1), ws.next())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            let Message::Binary(bin) = msg else {
                panic!("expected binary frame");
            };
            let (w, h, seq, jpeg) = decode_video_frame(&bin).unwrap();
            assert_eq!((w, h), (640, 360));
            assert!(jpeg.starts_with(&[0xFF, 0xD8]));
            assert!(jpeg.ends_with(&[0xFF, 0xD9]));
            seqs.push(seq);
        }

        // Without frame_ack, 3rd frame MUST wait
        assert!(
            tokio::time::timeout(Duration::from_millis(250), ws.next())
                .await
                .is_err()
        );

        // Sending frame_ack immediately unlocks next frame
        ws.send(Message::Text(
            json!({ "type": "frame_ack", "seq": seqs[1] })
                .to_string()
                .into(),
        ))
        .await
        .unwrap();
        let frame3 = tokio::time::timeout(Duration::from_millis(500), ws.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let Message::Binary(bin3) = frame3 else {
            panic!("expected 3rd binary frame");
        };
        let (_, _, seq3, _) = decode_video_frame(&bin3).unwrap();
        assert!(seq3 > seqs[1]);

        // Send input events + ping
        for payload in [
            json!({ "type": "mouse_move_abs", "x": 0.25, "y": 0.75 }),
            json!({ "type": "mouse_button", "button": "left", "down": true }),
            json!({ "type": "text", "text": "ñ" }),
            json!({ "type": "ping", "ts": 999 }),
        ] {
            ws.send(Message::Text(payload.to_string().into()))
                .await
                .unwrap();
        }

        let mut got_pong = false;
        for _ in 0..10 {
            if let Ok(Some(Ok(Message::Text(t)))) =
                tokio::time::timeout(Duration::from_secs(1), ws.next()).await
            {
                let v: serde_json::Value = serde_json::from_str(&t).unwrap();
                if v["type"] == "pong" && v["ts"] == 999 {
                    got_pong = true;
                    break;
                }
            }
        }
        assert!(got_pong);

        let recorded = events.lock().unwrap().clone();
        assert!(recorded.contains(&RecordedEvent::StreamingActive(true)));
        assert!(recorded.contains(&RecordedEvent::MoveAbs(0.25, 0.75)));
        assert!(recorded.contains(&RecordedEvent::Button(MouseButton::Left, true)));
        assert!(recorded.contains(&RecordedEvent::Key('ñ' as u32, true)));

        let _ = ws.close(None).await;
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(events
            .lock()
            .unwrap()
            .contains(&RecordedEvent::StreamingActive(false)));

        let _ = tx.send(true);
        let _ = task.await;
    }

    #[tokio::test]
    async fn client_session_handles_gaps_and_stale_acks() {
        let session = ClientSession::new();
        session.offer_frame(10, vec![1]);
        assert_eq!(session.next_frame().await.unwrap().0, 10);
        // Simulate early ack
        session.ack_frame(10);
        session.offer_frame(14, vec![2]);
        assert_eq!(session.next_frame().await.unwrap().0, 14);
        session.offer_frame(18, vec![3]);
        assert_eq!(session.next_frame().await.unwrap().0, 18);

        // Stale ack for 10 must not shrink window
        session.ack_frame(10);
        assert_eq!(session.window.lock().unwrap().in_flight.len(), 2);

        // Ack 14 frees one slot
        session.ack_frame(14);
        assert_eq!(session.window.lock().unwrap().in_flight.len(), 1);
        session.close();
        assert!(session.next_frame().await.is_none());
    }
}
