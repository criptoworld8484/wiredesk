"""Configuration and secret token persistence for WireDesk server."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 5909
DEFAULT_FPS = 20
DEFAULT_QUALITY = 70
DEFAULT_MAX_WIDTH = 1280
DEFAULT_INPUT_BACKEND = "auto"
VALID_INPUT_BACKENDS = ("auto", "uinput", "portal")


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "wiredesk"


def generate_token() -> str:
    """Return a URL-safe, human-copyable authentication token (16 chars)."""
    return secrets.token_urlsafe(12)


def _write_secret_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        raise


@dataclass
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str = ""
    fps: int = DEFAULT_FPS
    quality: int = DEFAULT_QUALITY
    max_width: int = DEFAULT_MAX_WIDTH
    input_backend: str = DEFAULT_INPUT_BACKEND
    xkb_layout: str = ""
    config_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.config_dir is None:
            self.config_dir = default_config_dir()

    @property
    def config_path(self) -> Path:
        assert self.config_dir is not None
        return self.config_dir / "config.json"

    @property
    def restore_token_path(self) -> Path:
        assert self.config_dir is not None
        return self.config_dir / "restore_token"

    def save(self) -> None:
        payload = {
            "host": self.host,
            "port": self.port,
            "token": self.token,
            "fps": self.fps,
            "quality": self.quality,
            "max_width": self.max_width,
            "input_backend": self.input_backend,
            "xkb_layout": self.xkb_layout,
        }
        _write_secret_file(self.config_path, json.dumps(payload, indent=2) + "\n")

    def load_restore_token(self) -> str | None:
        try:
            value = self.restore_token_path.read_text(encoding="utf-8").strip()
            return value or None
        except FileNotFoundError:
            return None

    def save_restore_token(self, token: str) -> None:
        _write_secret_file(self.restore_token_path, token.strip() + "\n")

    def clear_restore_token(self) -> None:
        try:
            self.restore_token_path.unlink()
        except FileNotFoundError:
            pass


def load_or_create_config(
    config_dir: Path | None = None,
    *,
    reset_token: bool = False,
) -> ServerConfig:
    """Load config.json from disk, creating it with a fresh token if missing."""
    cfg_dir = config_dir if config_dir is not None else default_config_dir()
    cfg_path = cfg_dir / "config.json"

    data: dict = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}

    token = str(data.get("token") or "").strip()
    dirty = not cfg_path.exists()
    if reset_token or not token:
        token = generate_token()
        dirty = True

    raw_input_backend = str(data.get("input_backend") or DEFAULT_INPUT_BACKEND).strip().lower()
    input_backend = raw_input_backend if raw_input_backend in VALID_INPUT_BACKENDS else DEFAULT_INPUT_BACKEND
    xkb_layout = str(data.get("xkb_layout") or "").strip()

    cfg = ServerConfig(
        host=str(data.get("host") or DEFAULT_HOST),
        port=int(data.get("port") or DEFAULT_PORT),
        token=token,
        fps=int(data.get("fps") or DEFAULT_FPS),
        quality=int(data.get("quality") or DEFAULT_QUALITY),
        max_width=int(data.get("max_width") or DEFAULT_MAX_WIDTH),
        input_backend=input_backend,
        xkb_layout=xkb_layout,
        config_dir=cfg_dir,
    )
    if dirty:
        cfg.save()
    return cfg
