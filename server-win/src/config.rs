//! Configuration persistence and auth token generation for WireDesk server.

use rand::RngCore;
use serde::{Deserialize, Serialize};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const DEFAULT_HOST: &str = "0.0.0.0";
pub const DEFAULT_PORT: u16 = 5909;
pub const DEFAULT_FPS: u32 = 20;
pub const DEFAULT_QUALITY: u8 = 70;
pub const DEFAULT_MAX_WIDTH: u32 = 1280;

const URLSAFE_ALPHABET: &[u8; 64] =
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerConfig {
    #[serde(default = "default_host")]
    pub host: String,
    #[serde(default = "default_port")]
    pub port: u16,
    #[serde(default)]
    pub token: String,
    #[serde(default = "default_fps")]
    pub fps: u32,
    #[serde(default = "default_quality")]
    pub quality: u8,
    #[serde(default = "default_max_width")]
    pub max_width: u32,
    #[serde(skip)]
    pub config_dir: PathBuf,
}

fn default_host() -> String {
    DEFAULT_HOST.to_string()
}
fn default_port() -> u16 {
    DEFAULT_PORT
}
fn default_fps() -> u32 {
    DEFAULT_FPS
}
fn default_quality() -> u8 {
    DEFAULT_QUALITY
}
fn default_max_width() -> u32 {
    DEFAULT_MAX_WIDTH
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            host: DEFAULT_HOST.to_string(),
            port: DEFAULT_PORT,
            token: String::new(),
            fps: DEFAULT_FPS,
            quality: DEFAULT_QUALITY,
            max_width: DEFAULT_MAX_WIDTH,
            config_dir: default_config_dir(false),
        }
    }
}

impl ServerConfig {
    pub fn config_path(&self) -> PathBuf {
        self.config_dir.join("config.json")
    }

    pub fn save(&self) -> io::Result<()> {
        fs::create_dir_all(&self.config_dir)?;
        let json = serde_json::to_string_pretty(self)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        let path = self.config_path();
        write_secret_file(&path, format!("{json}\n").as_bytes())
    }
}

fn write_secret_file(path: &Path, content: &[u8]) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(path)?;
        file.write_all(content)?;
        Ok(())
    }
    #[cfg(not(unix))]
    {
        fs::write(path, content)
    }
}

/// Generate a 16-character URL-safe base64 token (12 random bytes, no padding),
/// matching Python `secrets.token_urlsafe(12)`.
pub fn generate_token() -> String {
    let mut bytes = [0u8; 12];
    rand::rngs::OsRng.fill_bytes(&mut bytes);
    let mut out = String::with_capacity(16);
    for chunk in bytes.chunks_exact(3) {
        let n = ((chunk[0] as u32) << 16) | ((chunk[1] as u32) << 8) | (chunk[2] as u32);
        out.push(URLSAFE_ALPHABET[((n >> 18) & 0x3F) as usize] as char);
        out.push(URLSAFE_ALPHABET[((n >> 12) & 0x3F) as usize] as char);
        out.push(URLSAFE_ALPHABET[((n >> 6) & 0x3F) as usize] as char);
        out.push(URLSAFE_ALPHABET[(n & 0x3F) as usize] as char);
    }
    out
}

/// Returns the default configuration directory.
/// On Windows, `prefer_program_data = true` selects `%ProgramData%\WireDesk`
/// so the SYSTEM service/helper and the user-mode tray share the same config and token.
pub fn default_config_dir(prefer_program_data: bool) -> PathBuf {
    #[cfg(windows)]
    {
        if prefer_program_data {
            if let Some(base) = std::env::var_os("ProgramData") {
                return PathBuf::from(base).join("WireDesk");
            }
            return PathBuf::from(r"C:\ProgramData\WireDesk");
        }
        if let Some(base) = std::env::var_os("APPDATA") {
            return PathBuf::from(base).join("WireDesk");
        }
        PathBuf::from(r"C:\ProgramData\WireDesk")
    }
    #[cfg(not(windows))]
    {
        let _ = prefer_program_data;
        if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME") {
            if !xdg.is_empty() {
                return PathBuf::from(xdg).join("wiredesk");
            }
        }
        if let Some(home) = std::env::var_os("HOME") {
            return PathBuf::from(home).join(".config").join("wiredesk");
        }
        PathBuf::from(".config").join("wiredesk")
    }
}

pub fn load_or_create_config(
    config_dir: Option<PathBuf>,
    reset_token: bool,
    prefer_program_data: bool,
) -> io::Result<ServerConfig> {
    let dir = config_dir.unwrap_or_else(|| default_config_dir(prefer_program_data));
    let path = dir.join("config.json");
    let existed = path.exists();

    let mut cfg = if existed {
        match fs::read_to_string(&path) {
            Ok(raw) => serde_json::from_str::<ServerConfig>(&raw).unwrap_or_default(),
            Err(_) => ServerConfig::default(),
        }
    } else {
        ServerConfig::default()
    };

    cfg.config_dir = dir;
    if cfg.host.trim().is_empty() {
        cfg.host = DEFAULT_HOST.to_string();
    }
    if cfg.port == 0 {
        cfg.port = DEFAULT_PORT;
    }
    if cfg.fps == 0 {
        cfg.fps = DEFAULT_FPS;
    }
    if cfg.quality == 0 {
        cfg.quality = DEFAULT_QUALITY;
    }
    if cfg.max_width == 0 {
        cfg.max_width = DEFAULT_MAX_WIDTH;
    }

    let mut dirty = !existed;
    if reset_token || cfg.token.trim().is_empty() {
        cfg.token = generate_token();
        dirty = true;
    } else {
        cfg.token = cfg.token.trim().to_string();
    }

    if dirty {
        cfg.save()?;
    }
    Ok(cfg)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_dir(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("wiredesk_cfg_{tag}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn generates_urlsafe_16_char_token() {
        let t1 = generate_token();
        let t2 = generate_token();
        assert_eq!(t1.len(), 16);
        assert_eq!(t2.len(), 16);
        assert_ne!(t1, t2);
        assert!(t1
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_'));
    }

    #[test]
    fn create_reload_and_reset_config() {
        let dir = temp_dir("persist");
        let cfg = load_or_create_config(Some(dir.clone()), false, false).unwrap();
        assert_eq!(cfg.port, DEFAULT_PORT);
        assert_eq!(cfg.token.len(), 16);
        assert!(cfg.config_path().exists());

        let reloaded = load_or_create_config(Some(dir.clone()), false, false).unwrap();
        assert_eq!(reloaded.token, cfg.token);

        let reset = load_or_create_config(Some(dir.clone()), true, false).unwrap();
        assert_ne!(reset.token, cfg.token);

        let _ = fs::remove_dir_all(&dir);
    }
}
