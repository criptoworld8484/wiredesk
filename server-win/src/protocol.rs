//! WireDesk v1 wire protocol encoding, decoding, and strict input validation.
//! Matches `docs/protocol.md` and `server/wiredesk_server/protocol.py` exactly.

use serde_json::Value;
use std::fmt;

pub const FRAME_MAGIC_JPEG: u8 = 0x01;
pub const FRAME_HEADER_SIZE: usize = 9;
pub const MAX_INCOMING_MESSAGE_BYTES: usize = 64 * 1024;

pub const MIN_FPS: u32 = 5;
pub const MAX_FPS: u32 = 30;
pub const MIN_QUALITY: u8 = 20;
pub const MAX_QUALITY: u8 = 95;
pub const MIN_MAX_WIDTH: u32 = 480;
pub const MAX_MAX_WIDTH: u32 = 2560;
pub const MAX_TEXT_LENGTH: usize = 512;
pub const MAX_REL_DELTA: f32 = 2000.0;
pub const MAX_SCROLL_STEP: i32 = 50;

pub const XK_BACKSPACE: u32 = 0xFF08;
pub const XK_TAB: u32 = 0xFF09;
pub const XK_RETURN: u32 = 0xFF0D;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProtocolError(pub String);

impl fmt::Display for ProtocolError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ProtocolError {}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[repr(u32)]
pub enum MouseButton {
    Left = 272,
    Right = 273,
    Middle = 274,
}

#[derive(Debug, Clone, PartialEq)]
pub enum ClientMessage {
    Auth { token: String },
    MouseMoveAbs { x: f32, y: f32 },
    MouseMoveRel { dx: f32, dy: f32 },
    MouseButton { button: MouseButton, down: bool },
    MouseScroll { dx: i32, dy: i32 },
    Key { keysym: u32, down: bool },
    Text { text: String },
    Settings {
        fps: Option<u32>,
        quality: Option<u8>,
        max_width: Option<u32>,
    },
    Ping { ts: i64 },
    FrameAck { seq: u32 },
}

pub fn clamp_u32(val: i64, low: u32, high: u32) -> u32 {
    val.clamp(low as i64, high as i64) as u32
}

pub fn clamp_i32(val: i64, low: i32, high: i32) -> i32 {
    val.clamp(low as i64, high as i64) as i32
}

pub fn encode_video_frame(width: u16, height: u16, seq: u32, jpeg_bytes: &[u8]) -> Vec<u8> {
    let mut buf = Vec::with_capacity(FRAME_HEADER_SIZE + jpeg_bytes.len());
    buf.push(FRAME_MAGIC_JPEG);
    buf.extend_from_slice(&width.to_be_bytes());
    buf.extend_from_slice(&height.to_be_bytes());
    buf.extend_from_slice(&seq.to_be_bytes());
    buf.extend_from_slice(jpeg_bytes);
    buf
}

#[allow(dead_code)]
pub fn decode_video_frame(payload: &[u8]) -> Result<(u16, u16, u32, &[u8]), ProtocolError> {
    if payload.len() < FRAME_HEADER_SIZE {
        return Err(ProtocolError(format!(
            "Frame too short: {} bytes (expected >= {})",
            payload.len(),
            FRAME_HEADER_SIZE
        )));
    }
    if payload[0] != FRAME_MAGIC_JPEG {
        return Err(ProtocolError(format!(
            "Unknown frame magic: 0x{:02x}",
            payload[0]
        )));
    }
    let width = u16::from_be_bytes([payload[1], payload[2]]);
    let height = u16::from_be_bytes([payload[3], payload[4]]);
    let seq = u32::from_be_bytes([payload[5], payload[6], payload[7], payload[8]]);
    Ok((width, height, seq, &payload[FRAME_HEADER_SIZE..]))
}

pub fn char_to_keysym(ch: char) -> Option<u32> {
    match ch {
        '\n' | '\r' => Some(XK_RETURN),
        '\t' => Some(XK_TAB),
        '\x08' => Some(XK_BACKSPACE),
        c => {
            let cp = c as u32;
            if (0x20..=0x7E).contains(&cp) || (0xA0..=0xFF).contains(&cp) {
                Some(cp)
            } else if cp >= 0x0100 {
                Some(0x0100_0000 | cp)
            } else {
                None
            }
        }
    }
}

fn as_finite_f64(value: Option<&Value>, name: &str) -> Result<f64, ProtocolError> {
    let v = value.ok_or_else(|| ProtocolError(format!("Missing field '{name}'")))?;
    let num = v
        .as_f64()
        .ok_or_else(|| ProtocolError(format!("Field '{name}' must be a number")))?;
    if !num.is_finite() {
        return Err(ProtocolError(format!("Field '{name}' must be finite")));
    }
    Ok(num)
}

fn as_i64(value: Option<&Value>, name: &str) -> Result<i64, ProtocolError> {
    let num = as_finite_f64(value, name)?;
    if num < i64::MIN as f64 || num > i64::MAX as f64 {
        return Err(ProtocolError(format!("Field '{name}' out of integer range")));
    }
    Ok(num.round() as i64)
}

fn as_bool(value: Option<&Value>, name: &str) -> Result<bool, ProtocolError> {
    value
        .and_then(Value::as_bool)
        .ok_or_else(|| ProtocolError(format!("Field '{name}' must be a boolean")))
}

pub fn parse_client_message(raw: &str) -> Result<ClientMessage, ProtocolError> {
    let val: Value =
        serde_json::from_str(raw).map_err(|e| ProtocolError(format!("Invalid JSON: {e}")))?;
    let obj = val
        .as_object()
        .ok_or_else(|| ProtocolError("Client message must be a JSON object".to_string()))?;
    let msg_type = obj
        .get("type")
        .and_then(Value::as_str)
        .ok_or_else(|| ProtocolError("Missing or invalid 'type' field".to_string()))?;

    match msg_type {
        "auth" => {
            let token = obj
                .get("token")
                .and_then(Value::as_str)
                .ok_or_else(|| ProtocolError("Field 'token' must be a string".to_string()))?;
            Ok(ClientMessage::Auth {
                token: token.to_string(),
            })
        }
        "mouse_move_abs" => {
            let x = (as_finite_f64(obj.get("x"), "x")? as f32).clamp(0.0, 1.0);
            let y = (as_finite_f64(obj.get("y"), "y")? as f32).clamp(0.0, 1.0);
            Ok(ClientMessage::MouseMoveAbs { x, y })
        }
        "mouse_move_rel" => {
            let dx = (as_finite_f64(obj.get("dx"), "dx")? as f32)
                .clamp(-MAX_REL_DELTA, MAX_REL_DELTA);
            let dy = (as_finite_f64(obj.get("dy"), "dy")? as f32)
                .clamp(-MAX_REL_DELTA, MAX_REL_DELTA);
            Ok(ClientMessage::MouseMoveRel { dx, dy })
        }
        "mouse_button" => {
            let btn_name = obj
                .get("button")
                .and_then(Value::as_str)
                .ok_or_else(|| ProtocolError("Invalid button".to_string()))?;
            let button = match btn_name {
                "left" => MouseButton::Left,
                "right" => MouseButton::Right,
                "middle" => MouseButton::Middle,
                other => return Err(ProtocolError(format!("Invalid button: {other:?}"))),
            };
            let down = as_bool(obj.get("down"), "down")?;
            Ok(ClientMessage::MouseButton { button, down })
        }
        "mouse_scroll" => {
            let dx = match obj.get("dx") {
                Some(v) => clamp_i32(as_i64(Some(v), "dx")?, -MAX_SCROLL_STEP, MAX_SCROLL_STEP),
                None => 0,
            };
            let dy = match obj.get("dy") {
                Some(v) => clamp_i32(as_i64(Some(v), "dy")?, -MAX_SCROLL_STEP, MAX_SCROLL_STEP),
                None => 0,
            };
            Ok(ClientMessage::MouseScroll { dx, dy })
        }
        "key" => {
            let keysym = as_i64(obj.get("keysym"), "keysym")?;
            if !(0..=0x1FFF_FFFF).contains(&keysym) {
                return Err(ProtocolError(format!("keysym out of range: {keysym}")));
            }
            let down = as_bool(obj.get("down"), "down")?;
            Ok(ClientMessage::Key {
                keysym: keysym as u32,
                down,
            })
        }
        "text" => {
            let text = obj
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| ProtocolError("Field 'text' must be a string".to_string()))?;
            if text.chars().count() > MAX_TEXT_LENGTH {
                return Err(ProtocolError(format!(
                    "Text exceeds maximum length of {MAX_TEXT_LENGTH}"
                )));
            }
            Ok(ClientMessage::Text {
                text: text.to_string(),
            })
        }
        "settings" => {
            let fps = match obj.get("fps") {
                Some(v) if !v.is_null() => Some(clamp_u32(as_i64(Some(v), "fps")?, MIN_FPS, MAX_FPS)),
                _ => None,
            };
            let quality = match obj.get("quality") {
                Some(v) if !v.is_null() => {
                    Some(clamp_u32(as_i64(Some(v), "quality")?, MIN_QUALITY as u32, MAX_QUALITY as u32) as u8)
                }
                _ => None,
            };
            let max_width = match obj.get("max_width") {
                Some(v) if !v.is_null() => Some(clamp_u32(
                    as_i64(Some(v), "max_width")?,
                    MIN_MAX_WIDTH,
                    MAX_MAX_WIDTH,
                )),
                _ => None,
            };
            Ok(ClientMessage::Settings {
                fps,
                quality,
                max_width,
            })
        }
        "ping" => {
            let ts = match obj.get("ts") {
                Some(v) => as_i64(Some(v), "ts")?,
                None => 0,
            };
            Ok(ClientMessage::Ping { ts })
        }
        "frame_ack" => {
            let seq = as_i64(obj.get("seq"), "seq")?;
            if !(0..=0xFFFF_FFFF).contains(&seq) {
                return Err(ProtocolError(format!("seq out of range: {seq}")));
            }
            Ok(ClientMessage::FrameAck { seq: seq as u32 })
        }
        other => Err(ProtocolError(format!("Unknown message type: {other:?}"))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn video_frame_roundtrip() {
        let jpeg = b"\xff\xd8\xff\xe0dummy\xff\xd9";
        let enc = encode_video_frame(1920, 1080, 42, jpeg);
        assert_eq!(enc.len(), FRAME_HEADER_SIZE + jpeg.len());
        let (w, h, seq, body) = decode_video_frame(&enc).unwrap();
        assert_eq!((w, h, seq, body), (1920, 1080, 42, jpeg.as_slice()));
    }

    #[test]
    fn rejects_bad_frame_header() {
        assert!(decode_video_frame(&[0x01, 0x00, 0x01]).is_err());
        assert!(decode_video_frame(&[0x99; 16]).is_err());
    }

    #[test]
    fn char_to_keysym_spanish_and_unicode() {
        assert_eq!(char_to_keysym('\n'), Some(XK_RETURN));
        assert_eq!(char_to_keysym('\t'), Some(XK_TAB));
        assert_eq!(char_to_keysym('\x08'), Some(XK_BACKSPACE));
        for ch in "áéíóúÁÉÍÓÚñÑ¡¿".chars() {
            assert_eq!(char_to_keysym(ch), Some(ch as u32));
        }
        assert_eq!(char_to_keysym('€'), Some(0x0100_0000 | ('€' as u32)));
    }

    #[test]
    fn parses_all_client_messages_and_clamps() {
        assert_eq!(
            parse_client_message(r#"{"type":"mouse_move_abs","x":-0.5,"y":1.8}"#).unwrap(),
            ClientMessage::MouseMoveAbs { x: 0.0, y: 1.0 }
        );
        assert_eq!(
            parse_client_message(r#"{"type":"mouse_button","button":"right","down":true}"#).unwrap(),
            ClientMessage::MouseButton {
                button: MouseButton::Right,
                down: true
            }
        );
        assert_eq!(
            parse_client_message(r#"{"type":"settings","fps":100,"quality":1,"max_width":9999}"#)
                .unwrap(),
            ClientMessage::Settings {
                fps: Some(MAX_FPS),
                quality: Some(MIN_QUALITY),
                max_width: Some(MAX_MAX_WIDTH),
            }
        );
        assert_eq!(
            parse_client_message(r#"{"type":"frame_ack","seq":77}"#).unwrap(),
            ClientMessage::FrameAck { seq: 77 }
        );
        assert!(parse_client_message(r#"{"type":"frame_ack","seq":-1}"#).is_err());
        assert!(parse_client_message(r#"{"type":"frame_ack","seq":4294967296}"#).is_err());
        assert!(parse_client_message(r#"{"type":"mouse_button","button":"side","down":true}"#).is_err());
        assert!(parse_client_message(r#"{"type":"unknown"}"#).is_err());
        assert!(parse_client_message("not json").is_err());
    }
}
