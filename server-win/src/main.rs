//! WireDesk native Windows remote desktop server CLI and service entry point.
#![cfg_attr(windows, windows_subsystem = "windows")]

mod backend;
mod config;
mod image_util;
mod keysym;
mod protocol;
mod server;
#[cfg(windows)]
mod win;

use std::path::PathBuf;
use std::sync::Arc;

use clap::Parser;
use tokio::sync::watch;
use tracing::{error, info};

use crate::backend::{DesktopBackend, MockBackend};
use crate::config::{load_or_create_config, ServerConfig};
use crate::protocol::{
    clamp_u32, MAX_FPS, MAX_MAX_WIDTH, MAX_QUALITY, MIN_FPS, MIN_MAX_WIDTH, MIN_QUALITY,
};
use crate::server::WireDeskServer;

#[derive(Debug, Parser)]
#[command(
    name = "wiredesk-server",
    version,
    about = "Lightweight native Windows remote desktop server for WireGuard VPN."
)]
struct Cli {
    /// Bind address (default: from config or 0.0.0.0)
    #[arg(long)]
    host: Option<String>,
    /// TCP port (default: from config or 5909)
    #[arg(long)]
    port: Option<u16>,
    /// Target FPS (5..30)
    #[arg(long)]
    fps: Option<u32>,
    /// JPEG quality (20..95)
    #[arg(long)]
    quality: Option<u8>,
    /// Maximum encoded frame width (480..2560)
    #[arg(long)]
    max_width: Option<u32>,
    /// Override auth token for this run (not persisted)
    #[arg(long)]
    token: Option<String>,
    /// Custom configuration directory
    #[arg(long)]
    config_dir: Option<PathBuf>,
    /// Print the saved auth token and exit
    #[arg(long)]
    show_token: bool,
    /// Generate and save a new auth token
    #[arg(long)]
    reset_token: bool,
    /// Run with a Windows Notification Area tray icon (default on Windows when no mode flag is set)
    #[arg(long)]
    tray: bool,
    /// Run in foreground headless CLI mode without a tray icon
    #[arg(long)]
    headless: bool,
    /// Run as the Windows SCM SYSTEM service (internal)
    #[arg(long)]
    service: bool,
    /// Run as the active console session helper spawned by the service (internal)
    #[arg(long)]
    helper: bool,
    /// Install and start the WireDesk Windows service (requires Administrator)
    #[arg(long)]
    install_service: bool,
    /// Stop and uninstall the WireDesk Windows service (requires Administrator)
    #[arg(long)]
    uninstall_service: bool,
    /// Start the installed WireDesk Windows service (requires Administrator)
    #[arg(long)]
    start_service: bool,
    /// Stop the installed WireDesk Windows service (requires Administrator)
    #[arg(long)]
    stop_service: bool,
    /// Show WireDesk connection info in a GUI dialog
    #[arg(long)]
    show_info: bool,
    /// Use synthetic JPEG backend instead of DXGI/GDI capture (testing only)
    #[arg(long)]
    mock: bool,
    /// Enable debug logging
    #[arg(short, long)]
    verbose: bool,
}

fn init_logging(verbose: bool) {
    let filter = if verbose { "debug" } else { "info" };
    let _ = tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new(filter)),
        )
        .try_init();
}

fn apply_overrides(cfg: &mut ServerConfig, cli: &Cli) {
    if let Some(ref host) = cli.host {
        cfg.host = host.clone();
    }
    if let Some(port) = cli.port {
        cfg.port = port;
    }
    if let Some(fps) = cli.fps {
        cfg.fps = clamp_u32(fps as i64, MIN_FPS, MAX_FPS);
    }
    if let Some(q) = cli.quality {
        cfg.quality = clamp_u32(q as i64, MIN_QUALITY as u32, MAX_QUALITY as u32) as u8;
    }
    if let Some(mw) = cli.max_width {
        cfg.max_width = clamp_u32(mw as i64, MIN_MAX_WIDTH, MAX_MAX_WIDTH);
    }
    if let Some(ref token) = cli.token {
        cfg.token = token.clone();
    }
}

fn create_backend(cfg: &ServerConfig, use_mock: bool) -> Result<Arc<dyn DesktopBackend>, String> {
    if use_mock {
        return Ok(Arc::new(MockBackend::new(cfg, 1280, 720)));
    }
    #[cfg(windows)]
    {
        Ok(Arc::new(win::backend::WindowsBackend::new(cfg)))
    }
    #[cfg(not(windows))]
    {
        Err("Native Windows capture backend is only available on Windows; pass --mock to test on Linux.".to_string())
    }
}

async fn run_headless(cfg: ServerConfig, use_mock: bool) -> Result<(), String> {
    let backend = create_backend(&cfg, use_mock)?;
    let server = WireDeskServer::bind(cfg.clone(), backend, None).await?;
    println!("WireDesk server v{} is running.", env!("CARGO_PKG_VERSION"));
    println!("  Bind:   ws://{}:{}/ws", cfg.host, server.bound_port());
    println!("  Token:  {}", cfg.token);
    println!("  Config: {}", cfg.config_path().display());
    println!(
        "  Stream: {} fps, quality {}, max_width {}",
        cfg.fps, cfg.quality, cfg.max_width
    );
    println!("Press Ctrl+C to stop.");

    let (tx, rx) = watch::channel(false);
    let task = tokio::spawn(server.run(rx));

    let _ = tokio::signal::ctrl_c().await;
    info!("Shutdown signal received");
    let _ = tx.send(true);
    let _ = task.await;
    Ok(())
}

#[cfg(windows)]
fn attach_parent_console_if_cli() {
    const CLI_FLAGS: &[&str] = &[
        "--help",
        "-h",
        "--version",
        "-V",
        "--show-token",
        "--reset-token",
        "--headless",
        "--install-service",
        "--uninstall-service",
        "--mock",
    ];
    let wants_console = std::env::args()
        .skip(1)
        .any(|arg| CLI_FLAGS.iter().any(|flag| arg == *flag));
    if wants_console {
        unsafe {
            let _ = windows::Win32::System::Console::AttachConsole(
                windows::Win32::System::Console::ATTACH_PARENT_PROCESS,
            );
        }
    }
}

fn should_prefer_program_data(cli: &Cli) -> bool {
    if cli.helper || cli.service {
        return true;
    }
    #[cfg(windows)]
    {
        if crate::config::default_config_dir(true)
            .join("config.json")
            .exists()
            || win::service::query_service_running().is_some()
        {
            return true;
        }
        return false;
    }
    #[cfg(not(windows))]
    {
        cli.tray
    }
}

fn main() {
    #[cfg(windows)]
    attach_parent_console_if_cli();

    let cli = Cli::parse();
    init_logging(cli.verbose);

    #[cfg(windows)]
    win::init_dpi_awareness();

    #[cfg(windows)]
    {
        if cli.install_service {
            if let Err(err) = win::service::install_service() {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
        if cli.uninstall_service {
            if let Err(err) = win::service::uninstall_service() {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
        if cli.start_service {
            if let Err(err) = win::service::control_service(true) {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
        if cli.stop_service {
            if let Err(err) = win::service::control_service(false) {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
        if cli.service {
            if let Err(err) = win::service::run_service() {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
    }

    let prefer_program_data = should_prefer_program_data(&cli);
    let mut cfg = match load_or_create_config(cli.config_dir.clone(), cli.reset_token, prefer_program_data) {
        Ok(c) => c,
        Err(err) => {
            let msg = format!("Failed to load config: {err}");
            error!("{msg}");
            #[cfg(windows)]
            {
                let gui_mode = cli.tray
                    || cli.show_info
                    || (!cli.headless && !cli.helper && !cli.mock && !cli.show_token);
                if gui_mode {
                    win::tray::show_error_dialog(&msg);
                }
            }
            std::process::exit(1);
        }
    };

    if cli.show_token {
        println!("{}", cfg.token);
        return;
    }

    #[cfg(windows)]
    if cli.show_info {
        win::tray::show_info_standalone(&cfg);
        return;
    }

    apply_overrides(&mut cfg, &cli);

    #[cfg(windows)]
    {
        let default_to_tray = !cli.headless && !cli.helper && !cli.mock;
        if cli.tray || default_to_tray {
            if let Err(err) = win::tray::run_tray(cfg) {
                error!("{err}");
                std::process::exit(1);
            }
            return;
        }
    }

    let rt = match tokio::runtime::Runtime::new() {
        Ok(r) => r,
        Err(err) => {
            error!("Failed to initialize Tokio runtime: {err}");
            std::process::exit(1);
        }
    };
    if let Err(err) = rt.block_on(run_headless(cfg, cli.mock)) {
        error!("Server exited with error: {err}");
        std::process::exit(1);
    }
}
