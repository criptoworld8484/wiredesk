"""XKB keysym to Linux evdev keystroke mapper using libxkbcommon via ctypes."""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("wiredesk.xkb")

# Standard Linux evdev modifier keycodes
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
KEY_LEFTCTRL = 29
KEY_RIGHTCTRL = 97
KEY_LEFTALT = 56
KEY_RIGHTALT = 100
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_CAPSLOCK = 58
KEY_SPACE = 57

# X11 modifier keysyms -> evdev keycodes
MODIFIER_KEYSYMS: dict[int, int] = {
    0xFFE1: KEY_LEFTSHIFT,   # Shift_L
    0xFFE2: KEY_RIGHTSHIFT,  # Shift_R
    0xFFE3: KEY_LEFTCTRL,    # Control_L
    0xFFE4: KEY_RIGHTCTRL,   # Control_R
    0xFFE9: KEY_LEFTALT,     # Alt_L
    0xFFEA: KEY_RIGHTALT,    # Alt_R
    0xFE03: KEY_RIGHTALT,    # ISO_Level3_Shift (AltGr)
    0xFFEB: KEY_LEFTMETA,    # Super_L
    0xFFEC: KEY_RIGHTMETA,   # Super_R
    0xFFE5: KEY_CAPSLOCK,    # Caps_Lock
}

# Layout-independent special keysyms -> evdev keycodes
SPECIAL_KEYSYMS: dict[int, int] = {
    0xFF0D: 28,   # Return
    0xFF8D: 28,   # KP_Enter -> Return
    0xFF08: 14,   # BackSpace
    0xFF09: 15,   # Tab
    0xFF1B: 1,    # Escape
    0xFFFF: 111,  # Delete
    0xFF63: 110,  # Insert
    0xFF50: 102,  # Home
    0xFF57: 107,  # End
    0xFF55: 104,  # Prior (Page_Up)
    0xFF56: 109,  # Next (Page_Down)
    0xFF51: 105,  # Left
    0xFF53: 106,  # Right
    0xFF52: 103,  # Up
    0xFF54: 108,  # Down
    0x0020: KEY_SPACE,  # space
    0xFF61: 99,   # Print
    0xFF13: 119,  # Pause
    # F1..F10
    0xFFBE: 59,
    0xFFBF: 60,
    0xFFC0: 61,
    0xFFC1: 62,
    0xFFC2: 63,
    0xFFC3: 64,
    0xFFC4: 65,
    0xFFC5: 66,
    0xFFC6: 67,
    0xFFC7: 68,
    # F11..F12
    0xFFC8: 87,
    0xFFC9: 88,
}

# Numpad operator keycodes are deprioritized so main-block keys are preferred.
_NUMPAD_OP_KEYCODES = frozenset({55, 74, 78, 96, 98})

# Dead-key keysyms used for composing characters missing direct level mappings.
_DEAD_GRAVE = 0xFE50
_DEAD_ACUTE = 0xFE51
_DEAD_CIRCUMFLEX = 0xFE52
_DEAD_TILDE = 0xFE53
_DEAD_DIAERESIS = 0xFE57

_DEAD_SPACING_MAP: dict[int, int] = {
    0x0060: _DEAD_GRAVE,       # `
    0x00B4: _DEAD_ACUTE,       # ´
    0x005E: _DEAD_CIRCUMFLEX,  # ^
    0x007E: _DEAD_TILDE,       # ~
    0x00A8: _DEAD_DIAERESIS,   # ¨
}

_DEAD_COMPOSITIONS: dict[int, tuple[int, str]] = {
    # Acute
    ord("á"): (_DEAD_ACUTE, "a"),
    ord("é"): (_DEAD_ACUTE, "e"),
    ord("í"): (_DEAD_ACUTE, "i"),
    ord("ó"): (_DEAD_ACUTE, "o"),
    ord("ú"): (_DEAD_ACUTE, "u"),
    ord("Á"): (_DEAD_ACUTE, "A"),
    ord("É"): (_DEAD_ACUTE, "E"),
    ord("Í"): (_DEAD_ACUTE, "I"),
    ord("Ó"): (_DEAD_ACUTE, "O"),
    ord("Ú"): (_DEAD_ACUTE, "U"),
    # Grave
    ord("à"): (_DEAD_GRAVE, "a"),
    ord("è"): (_DEAD_GRAVE, "e"),
    ord("ì"): (_DEAD_GRAVE, "i"),
    ord("ò"): (_DEAD_GRAVE, "o"),
    ord("ù"): (_DEAD_GRAVE, "u"),
    ord("À"): (_DEAD_GRAVE, "A"),
    ord("È"): (_DEAD_GRAVE, "E"),
    ord("Ì"): (_DEAD_GRAVE, "I"),
    ord("Ò"): (_DEAD_GRAVE, "O"),
    ord("Ù"): (_DEAD_GRAVE, "U"),
    # Circumflex
    ord("â"): (_DEAD_CIRCUMFLEX, "a"),
    ord("ê"): (_DEAD_CIRCUMFLEX, "e"),
    ord("î"): (_DEAD_CIRCUMFLEX, "i"),
    ord("ô"): (_DEAD_CIRCUMFLEX, "o"),
    ord("û"): (_DEAD_CIRCUMFLEX, "u"),
    ord("Â"): (_DEAD_CIRCUMFLEX, "A"),
    ord("Ê"): (_DEAD_CIRCUMFLEX, "E"),
    ord("Î"): (_DEAD_CIRCUMFLEX, "I"),
    ord("Ô"): (_DEAD_CIRCUMFLEX, "O"),
    ord("Û"): (_DEAD_CIRCUMFLEX, "U"),
    # Diaeresis
    ord("ä"): (_DEAD_DIAERESIS, "a"),
    ord("ë"): (_DEAD_DIAERESIS, "e"),
    ord("ï"): (_DEAD_DIAERESIS, "i"),
    ord("ö"): (_DEAD_DIAERESIS, "o"),
    ord("ü"): (_DEAD_DIAERESIS, "u"),
    ord("Ä"): (_DEAD_DIAERESIS, "A"),
    ord("Ë"): (_DEAD_DIAERESIS, "E"),
    ord("Ï"): (_DEAD_DIAERESIS, "I"),
    ord("Ö"): (_DEAD_DIAERESIS, "O"),
    ord("Ü"): (_DEAD_DIAERESIS, "U"),
    # Tilde
    ord("ã"): (_DEAD_TILDE, "a"),
    ord("õ"): (_DEAD_TILDE, "o"),
    ord("ñ"): (_DEAD_TILDE, "n"),
    ord("Ã"): (_DEAD_TILDE, "A"),
    ord("Õ"): (_DEAD_TILDE, "O"),
    ord("Ñ"): (_DEAD_TILDE, "N"),
}

COSMIC_XKB_CONFIG_PATH = Path.home() / ".config" / "cosmic" / "com.system76.CosmicComp" / "v1" / "xkb_config"
DEBIAN_KEYBOARD_PATH = Path("/etc/default/keyboard")


@dataclass(frozen=True)
class XkbConfig:
    layout: str
    variant: str = ""
    model: str = "pc105"
    options: str = ""


@dataclass(frozen=True)
class KeyStroke:
    keycode: int
    modifiers: tuple[int, ...] = ()


class _XkbRuleNames(ctypes.Structure):
    _fields_ = [
        ("rules", ctypes.c_char_p),
        ("model", ctypes.c_char_p),
        ("layout", ctypes.c_char_p),
        ("variant", ctypes.c_char_p),
        ("options", ctypes.c_char_p),
    ]


def _first_csv(value: str) -> str:
    return value.split(",", 1)[0].strip()


def _parse_cosmic_xkb_config(text: str) -> XkbConfig | None:
    def _extract_string(field: str) -> str | None:
        m = re.search(rf'\b{field}\s*:\s*"([^"]*)"', text)
        return m.group(1) if m else None

    layout = _extract_string("layout")
    if not layout:
        return None
    layout = _first_csv(layout)
    if not layout:
        return None
    variant = _first_csv(_extract_string("variant") or "")
    model = (_extract_string("model") or "pc105").strip() or "pc105"
    options_match = re.search(r'\boptions\s*:\s*Some\(\s*"([^"]*)"\s*\)', text)
    options = options_match.group(1).strip() if options_match else (_extract_string("options") or "").strip()
    return XkbConfig(layout=layout, variant=variant, model=model, options=options)


def _parse_debian_keyboard(text: str) -> XkbConfig | None:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key.strip()] = val

    layout = _first_csv(values.get("XKBLAYOUT", ""))
    if not layout:
        return None
    variant = _first_csv(values.get("XKBVARIANT", ""))
    model = values.get("XKBMODEL", "").strip() or "pc105"
    options = values.get("XKBOPTIONS", "").strip()
    return XkbConfig(layout=layout, variant=variant, model=model, options=options)


def detect_xkb_config(
    override_layout: str = "",
    *,
    cosmic_path: Path | None = None,
    keyboard_path: Path | None = None,
) -> XkbConfig:
    """Detect the active XKB keyboard layout for keycode translation."""
    override = override_layout.strip()
    if override:
        if ":" in override:
            layout, variant = override.split(":", 1)
            return XkbConfig(layout=_first_csv(layout) or "us", variant=_first_csv(variant))
        return XkbConfig(layout=_first_csv(override) or "us")

    c_path = cosmic_path if cosmic_path is not None else COSMIC_XKB_CONFIG_PATH
    try:
        if c_path.is_file():
            cfg = _parse_cosmic_xkb_config(c_path.read_text(encoding="utf-8"))
            if cfg is not None:
                return cfg
    except OSError as exc:
        LOG.debug("Could not read COSMIC xkb_config %s: %s", c_path, exc)

    k_path = keyboard_path if keyboard_path is not None else DEBIAN_KEYBOARD_PATH
    try:
        if k_path.is_file():
            cfg = _parse_debian_keyboard(k_path.read_text(encoding="utf-8"))
            if cfg is not None:
                return cfg
    except OSError as exc:
        LOG.debug("Could not read keyboard config %s: %s", k_path, exc)

    env_layout = _first_csv(os.environ.get("XKB_DEFAULT_LAYOUT", ""))
    if env_layout:
        env_variant = _first_csv(os.environ.get("XKB_DEFAULT_VARIANT", ""))
        return XkbConfig(layout=env_layout, variant=env_variant)

    return XkbConfig(layout="us")


def _build_us_fallback_table() -> dict[int, KeyStroke]:
    """Static US-QWERTY keysym -> KeyStroke fallback when libxkbcommon is unavailable."""
    table: dict[int, KeyStroke] = {}

    row_nums = [
        ("1", "!", 2), ("2", "@", 3), ("3", "#", 4), ("4", "$", 5), ("5", "%", 6),
        ("6", "^", 7), ("7", "&", 8), ("8", "*", 9), ("9", "(", 10), ("0", ")", 11),
        ("-", "_", 12), ("=", "+", 13),
    ]
    row_top = [
        ("q", "Q", 16), ("w", "W", 17), ("e", "E", 18), ("r", "R", 19), ("t", "T", 20),
        ("y", "Y", 21), ("u", "U", 22), ("i", "I", 23), ("o", "O", 24), ("p", "P", 25),
        ("[", "{", 26), ("]", "}", 27),
    ]
    row_mid = [
        ("a", "A", 30), ("s", "S", 31), ("d", "D", 32), ("f", "F", 33), ("g", "G", 34),
        ("h", "H", 35), ("j", "J", 36), ("k", "K", 37), ("l", "L", 38),
        (";", ":", 39), ("'", '"', 40), ("`", "~", 41), ("\\", "|", 43),
    ]
    row_bot = [
        ("z", "Z", 44), ("x", "X", 45), ("c", "C", 46), ("v", "V", 47), ("b", "B", 48),
        ("n", "N", 49), ("m", "M", 50), (",", "<", 51), (".", ">", 52), ("/", "?", 53),
    ]

    for row in (row_nums, row_top, row_mid, row_bot):
        for normal, shifted, code in row:
            table[ord(normal)] = KeyStroke(code, ())
            table[ord(shifted)] = KeyStroke(code, (KEY_LEFTSHIFT,))
    return table


def _load_xkbcommon() -> ctypes.CDLL | None:
    lib_name = ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0"
    try:
        lib = ctypes.CDLL(lib_name)
    except OSError as exc:
        LOG.warning("libxkbcommon unavailable (%s); using US-QWERTY fallback map", exc)
        return None

    lib.xkb_context_new.argtypes = [ctypes.c_int]
    lib.xkb_context_new.restype = ctypes.c_void_p
    lib.xkb_context_unref.argtypes = [ctypes.c_void_p]
    lib.xkb_context_unref.restype = None

    lib.xkb_keymap_new_from_names.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_XkbRuleNames),
        ctypes.c_int,
    ]
    lib.xkb_keymap_new_from_names.restype = ctypes.c_void_p
    lib.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
    lib.xkb_keymap_unref.restype = None

    lib.xkb_keymap_min_keycode.argtypes = [ctypes.c_void_p]
    lib.xkb_keymap_min_keycode.restype = ctypes.c_uint32
    lib.xkb_keymap_max_keycode.argtypes = [ctypes.c_void_p]
    lib.xkb_keymap_max_keycode.restype = ctypes.c_uint32

    lib.xkb_keymap_num_levels_for_key.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.xkb_keymap_num_levels_for_key.restype = ctypes.c_uint32

    lib.xkb_keymap_key_get_syms_by_level.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32)),
    ]
    lib.xkb_keymap_key_get_syms_by_level.restype = ctypes.c_int

    lib.xkb_keymap_key_get_mods_for_level.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_size_t,
    ]
    lib.xkb_keymap_key_get_mods_for_level.restype = ctypes.c_size_t

    lib.xkb_keymap_mod_get_index.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.xkb_keymap_mod_get_index.restype = ctypes.c_uint32
    return lib


def _compile_xkb_table(config: XkbConfig) -> dict[int, KeyStroke] | None:
    lib = _load_xkbcommon()
    if lib is None:
        return None

    ctx = lib.xkb_context_new(0)
    if not ctx:
        LOG.warning("xkb_context_new returned NULL; using US-QWERTY fallback map")
        return None

    try:
        names = _XkbRuleNames(
            None,
            config.model.encode("utf-8") if config.model else None,
            config.layout.encode("utf-8") if config.layout else None,
            config.variant.encode("utf-8") if config.variant else None,
            config.options.encode("utf-8") if config.options else None,
        )
        km = lib.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
        if not km:
            LOG.warning(
                "xkb_keymap_new_from_names failed for layout=%s variant=%s; using US-QWERTY fallback",
                config.layout,
                config.variant,
            )
            return None

        try:
            shift_idx = int(lib.xkb_keymap_mod_get_index(km, b"Shift"))
            mod5_idx = int(lib.xkb_keymap_mod_get_index(km, b"Mod5"))
            shift_bit = (1 << shift_idx) if shift_idx < 32 else 0
            altgr_bit = (1 << mod5_idx) if mod5_idx < 32 else 0
            allowed_mask = shift_bit | altgr_bit

            best: dict[int, tuple[tuple[int, int, int], KeyStroke]] = {}
            min_kc = int(lib.xkb_keymap_min_keycode(km))
            max_kc = int(lib.xkb_keymap_max_keycode(km))
            masks_buf = (ctypes.c_uint32 * 16)()

            for xkc in range(min_kc, max_kc + 1):
                evdev = xkc - 8
                if evdev < 1 or evdev > 248:
                    continue
                # Skip numpad digit/dot block so NumLock state never corrupts characters.
                if 71 <= evdev <= 83:
                    continue
                is_numpad_op = 1 if evdev in _NUMPAD_OP_KEYCODES else 0
                nlevels = int(lib.xkb_keymap_num_levels_for_key(km, xkc, 0))
                for lvl in range(nlevels):
                    syms_ptr = ctypes.POINTER(ctypes.c_uint32)()
                    nsyms = int(lib.xkb_keymap_key_get_syms_by_level(km, xkc, 0, lvl, ctypes.byref(syms_ptr)))
                    if nsyms != 1:
                        continue
                    sym = int(syms_ptr[0])
                    if sym == 0:
                        continue

                    nmasks = int(lib.xkb_keymap_key_get_mods_for_level(km, xkc, 0, lvl, masks_buf, 16))
                    best_mask: int | None = None
                    best_mod_count = 99
                    for i in range(nmasks):
                        mask = int(masks_buf[i])
                        if mask & ~allowed_mask:
                            continue
                        count = mask.bit_count()
                        if count < best_mod_count:
                            best_mod_count = count
                            best_mask = mask
                    if best_mask is None:
                        continue

                    mods: list[int] = []
                    if best_mask & shift_bit:
                        mods.append(KEY_LEFTSHIFT)
                    if best_mask & altgr_bit:
                        mods.append(KEY_RIGHTALT)

                    rank = (is_numpad_op, best_mod_count, evdev)
                    prev = best.get(sym)
                    if prev is None or rank < prev[0]:
                        best[sym] = (rank, KeyStroke(evdev, tuple(mods)))

            return {sym: stroke for sym, (_rank, stroke) in best.items()}
        finally:
            lib.xkb_keymap_unref(km)
    finally:
        lib.xkb_context_unref(ctx)


class XkbKeymap:
    """Translates X11 keysyms into sequences of evdev KeyStrokes for the active layout."""

    def __init__(self, config: XkbConfig | None = None, *, use_libxkbcommon: bool = True) -> None:
        self.config = config if config is not None else detect_xkb_config()
        direct: dict[int, KeyStroke] | None = None
        if use_libxkbcommon:
            direct = _compile_xkb_table(self.config)
        if direct is None:
            direct = _build_us_fallback_table()

        self._table: dict[int, tuple[KeyStroke, ...]] = {
            sym: (stroke,) for sym, stroke in direct.items()
        }
        self._add_dead_key_compositions(direct)

    def _add_dead_key_compositions(self, direct: dict[int, KeyStroke]) -> None:
        space_stroke = KeyStroke(KEY_SPACE, ())

        # Literal spacing characters produced by dead key + space (e.g. ^, `, ´, ¨, ~)
        for literal_sym, dead_sym in _DEAD_SPACING_MAP.items():
            if literal_sym not in self._table and dead_sym in direct:
                self._table[literal_sym] = (direct[dead_sym], space_stroke)

        # Accented Latin-1 characters produced by dead key + base letter (e.g. á, é, Ü)
        for char_sym, (dead_sym, base_ch) in _DEAD_COMPOSITIONS.items():
            if char_sym in self._table:
                continue
            dead_stroke = direct.get(dead_sym)
            base_stroke = direct.get(ord(base_ch))
            if dead_stroke is not None and base_stroke is not None:
                self._table[char_sym] = (dead_stroke, base_stroke)

    def is_modifier_keysym(self, keysym: int) -> bool:
        return keysym in MODIFIER_KEYSYMS

    def lookup(self, keysym: int) -> tuple[KeyStroke, ...] | None:
        mod_code = MODIFIER_KEYSYMS.get(keysym)
        if mod_code is not None:
            return (KeyStroke(mod_code, ()),)
        special_code = SPECIAL_KEYSYMS.get(keysym)
        if special_code is not None:
            return (KeyStroke(special_code, ()),)
        return self._table.get(keysym)
