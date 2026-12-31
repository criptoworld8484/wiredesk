//! Cross-platform X11 keysym to Windows virtual-key / Unicode action mapping.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShortcutMod {
    Ctrl,
    Alt,
    Win,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WinKeyAction {
    VirtualKey { vk: u16, extended: bool },
    Unicode(char),
}

pub fn shortcut_modifier(keysym: u32) -> Option<ShortcutMod> {
    match keysym {
        0xFFE3 | 0xFFE4 => Some(ShortcutMod::Ctrl),
        0xFFE9 | 0xFFEA => Some(ShortcutMod::Alt),
        0xFFEB | 0xFFEC => Some(ShortcutMod::Win),
        _ => None,
    }
}

/// Maps ASCII letters and digits to Windows Virtual Key codes for Ctrl/Alt/Win combos.
pub fn ascii_to_vk(ch: char) -> Option<u16> {
    if ch.is_ascii_alphabetic() {
        Some(ch.to_ascii_uppercase() as u16)
    } else if ch.is_ascii_digit() {
        Some(ch as u16)
    } else {
        match ch {
            ' ' => Some(0x20),
            _ => None,
        }
    }
}

/// Translate an X11 keysym into a Windows key action.
/// When `has_shortcut_mod` is true (Ctrl, Alt, or Win held), ASCII alphanumerics
/// resolve to `VirtualKey` so Windows processes shortcuts like Ctrl+C / Ctrl+V / Win+D.
pub fn keysym_to_win_action(keysym: u32, has_shortcut_mod: bool) -> Option<WinKeyAction> {
    use WinKeyAction::VirtualKey;

    let vk = match keysym {
        // Control & editing keys
        0xFF08 => Some((0x08, false)), // BackSpace -> VK_BACK
        0xFF09 => Some((0x09, false)), // Tab -> VK_TAB
        0xFF0D => Some((0x0D, false)), // Return -> VK_RETURN
        0xFF8D => Some((0x0D, true)),  // KP_Enter -> VK_RETURN (extended)
        0xFF1B => Some((0x1B, false)), // Escape -> VK_ESCAPE
        0x0020 => Some((0x20, false)), // space -> VK_SPACE
        0xFFFF => Some((0x2E, true)),  // Delete -> VK_DELETE
        0xFF63 => Some((0x2D, true)),  // Insert -> VK_INSERT
        0xFF50 => Some((0x24, true)),  // Home -> VK_HOME
        0xFF57 => Some((0x23, true)),  // End -> VK_END
        0xFF55 => Some((0x21, true)),  // Prior -> VK_PRIOR
        0xFF56 => Some((0x22, true)),  // Next -> VK_NEXT
        0xFF51 => Some((0x25, true)),  // Left -> VK_LEFT
        0xFF52 => Some((0x26, true)),  // Up -> VK_UP
        0xFF53 => Some((0x27, true)),  // Right -> VK_RIGHT
        0xFF54 => Some((0x28, true)),  // Down -> VK_DOWN
        0xFF61 => Some((0x2C, true)),  // Print -> VK_SNAPSHOT
        0xFF13 => Some((0x13, false)), // Pause -> VK_PAUSE

        // Modifiers
        0xFFE1 => Some((0xA0, false)), // Shift_L -> VK_LSHIFT
        0xFFE2 => Some((0xA1, true)),  // Shift_R -> VK_RSHIFT
        0xFFE3 => Some((0xA2, false)), // Control_L -> VK_LCONTROL
        0xFFE4 => Some((0xA3, true)),  // Control_R -> VK_RCONTROL
        0xFFE9 => Some((0xA4, false)), // Alt_L -> VK_LMENU
        0xFFEA => Some((0xA5, true)),  // Alt_R -> VK_RMENU
        0xFE03 => Some((0xA5, true)),  // ISO_Level3_Shift -> VK_RMENU
        0xFFEB => Some((0x5B, true)),  // Super_L -> VK_LWIN
        0xFFEC => Some((0x5C, true)),  // Super_R -> VK_RWIN
        0xFFE5 => Some((0x14, false)), // Caps_Lock -> VK_CAPITAL

        // Function keys F1..F12
        0xFFBE..=0xFFC9 => Some(((0x70 + (keysym - 0xFFBE)) as u16, false)),
        _ => None,
    };

    if let Some((vk, extended)) = vk {
        return Some(VirtualKey { vk, extended });
    }

    let ch = if (0x0021..=0x007E).contains(&keysym) || (0x00A0..=0x00FF).contains(&keysym) {
        char::from_u32(keysym)
    } else if (keysym & 0xFF00_0000) == 0x0100_0000 {
        char::from_u32(keysym & 0x00FF_FFFF)
    } else {
        None
    }?;

    if has_shortcut_mod {
        if let Some(vk) = ascii_to_vk(ch) {
            return Some(VirtualKey {
                vk,
                extended: false,
            });
        }
    }

    Some(WinKeyAction::Unicode(ch))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_special_and_modifier_keysyms() {
        assert_eq!(
            keysym_to_win_action(0xFF0D, false),
            Some(WinKeyAction::VirtualKey {
                vk: 0x0D,
                extended: false
            })
        );
        assert_eq!(
            keysym_to_win_action(0xFFFF, false),
            Some(WinKeyAction::VirtualKey {
                vk: 0x2E,
                extended: true
            })
        );
        assert_eq!(
            keysym_to_win_action(0xFFE3, false),
            Some(WinKeyAction::VirtualKey {
                vk: 0xA2,
                extended: false
            })
        );
        assert_eq!(
            keysym_to_win_action(0xFFC9, false),
            Some(WinKeyAction::VirtualKey {
                vk: 0x7B,
                extended: false
            })
        );
        assert_eq!(shortcut_modifier(0xFFE3), Some(ShortcutMod::Ctrl));
        assert_eq!(shortcut_modifier(0xFFE9), Some(ShortcutMod::Alt));
        assert_eq!(shortcut_modifier(0xFFEB), Some(ShortcutMod::Win));
    }

    #[test]
    fn uses_unicode_for_text_and_vk_for_shortcuts() {
        assert_eq!(
            keysym_to_win_action('c' as u32, false),
            Some(WinKeyAction::Unicode('c'))
        );
        assert_eq!(
            keysym_to_win_action('c' as u32, true),
            Some(WinKeyAction::VirtualKey {
                vk: 0x43,
                extended: false
            })
        );
        assert_eq!(
            keysym_to_win_action('ñ' as u32, false),
            Some(WinKeyAction::Unicode('ñ'))
        );
        assert_eq!(
            keysym_to_win_action(0x0100_0000 | ('€' as u32), false),
            Some(WinKeyAction::Unicode('€'))
        );
        assert_eq!(keysym_to_win_action(0xFF00, false), None);
    }
}
