//! Win32 `SendInput()` mouse and keyboard injector with secure desktop switching.

use windows::Win32::UI::Input::KeyboardAndMouse::{
    MapVirtualKeyW, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYBD_EVENT_FLAGS, KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE,
    MAPVK_VK_TO_VSC, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_HWHEEL, MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL,
    MOUSEINPUT, VIRTUAL_KEY,
};

use crate::keysym::{keysym_to_win_action, shortcut_modifier, ShortcutMod, WinKeyAction};
use crate::protocol::MouseButton;
use crate::win::desktop::sync_thread_to_input_desktop;

const WHEEL_DELTA: i32 = 120;

pub struct WinInputInjector {
    rem_x: f32,
    rem_y: f32,
    ctrl_down: bool,
    alt_down: bool,
    win_down: bool,
}

impl WinInputInjector {
    pub fn new() -> Self {
        Self {
            rem_x: 0.0,
            rem_y: 0.0,
            ctrl_down: false,
            alt_down: false,
            win_down: false,
        }
    }

    fn has_shortcut_mod(&self) -> bool {
        self.ctrl_down || self.alt_down || self.win_down
    }

    fn send(&self, inputs: &[INPUT]) {
        if inputs.is_empty() {
            return;
        }
        let _ = sync_thread_to_input_desktop();
        let sent = unsafe { SendInput(inputs, std::mem::size_of::<INPUT>() as i32) };
        if sent == 0 {
            // Retry once after refreshing the desktop attachment (e.g. UAC / Winlogon transition).
            let _ = sync_thread_to_input_desktop();
            unsafe {
                let _ = SendInput(inputs, std::mem::size_of::<INPUT>() as i32);
            }
        }
    }

    pub fn pointer_motion_abs(&mut self, nx: f32, ny: f32) {
        let ax = (nx.clamp(0.0, 1.0) * 65535.0).round() as i32;
        let ay = (ny.clamp(0.0, 1.0) * 65535.0).round() as i32;
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: ax,
                    dy: ay,
                    mouseData: 0,
                    dwFlags: MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        self.send(&[input]);
    }

    pub fn pointer_motion_rel(&mut self, dx: f32, dy: f32) {
        let total_x = dx + self.rem_x;
        let total_y = dy + self.rem_y;
        let step_x = total_x.round() as i32;
        let step_y = total_y.round() as i32;
        self.rem_x = total_x - step_x as f32;
        self.rem_y = total_y - step_y as f32;
        if step_x == 0 && step_y == 0 {
            return;
        }
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: step_x,
                    dy: step_y,
                    mouseData: 0,
                    dwFlags: MOUSEEVENTF_MOVE,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        self.send(&[input]);
    }

    pub fn pointer_button(&mut self, button: MouseButton, pressed: bool) {
        let flag = match (button, pressed) {
            (MouseButton::Left, true) => MOUSEEVENTF_LEFTDOWN,
            (MouseButton::Left, false) => MOUSEEVENTF_LEFTUP,
            (MouseButton::Right, true) => MOUSEEVENTF_RIGHTDOWN,
            (MouseButton::Right, false) => MOUSEEVENTF_RIGHTUP,
            (MouseButton::Middle, true) => MOUSEEVENTF_MIDDLEDOWN,
            (MouseButton::Middle, false) => MOUSEEVENTF_MIDDLEUP,
        };
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: 0,
                    dy: 0,
                    mouseData: 0,
                    dwFlags: flag,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        self.send(&[input]);
    }

    pub fn pointer_scroll(&mut self, dx: i32, dy: i32) {
        let mut inputs = Vec::with_capacity(2);
        if dy != 0 {
            // WireDesk positive dy scrolls down; Windows positive WHEEL_DELTA scrolls up.
            inputs.push(INPUT {
                r#type: INPUT_MOUSE,
                Anonymous: INPUT_0 {
                    mi: MOUSEINPUT {
                        dx: 0,
                        dy: 0,
                        mouseData: (-dy * WHEEL_DELTA) as u32,
                        dwFlags: MOUSEEVENTF_WHEEL,
                        time: 0,
                        dwExtraInfo: 0,
                    },
                },
            });
        }
        if dx != 0 {
            inputs.push(INPUT {
                r#type: INPUT_MOUSE,
                Anonymous: INPUT_0 {
                    mi: MOUSEINPUT {
                        dx: 0,
                        dy: 0,
                        mouseData: (dx * WHEEL_DELTA) as u32,
                        dwFlags: MOUSEEVENTF_HWHEEL,
                        time: 0,
                        dwExtraInfo: 0,
                    },
                },
            });
        }
        self.send(&inputs);
    }

    pub fn keyboard_keysym(&mut self, keysym: u32, pressed: bool) {
        if let Some(m) = shortcut_modifier(keysym) {
            match m {
                ShortcutMod::Ctrl => self.ctrl_down = pressed,
                ShortcutMod::Alt => self.alt_down = pressed,
                ShortcutMod::Win => self.win_down = pressed,
            }
        }

        let Some(action) = keysym_to_win_action(keysym, self.has_shortcut_mod()) else {
            return;
        };

        match action {
            WinKeyAction::VirtualKey { vk, extended } => {
                let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) } as u16;
                let mut flags = KEYBD_EVENT_FLAGS(0);
                if extended {
                    flags |= KEYEVENTF_EXTENDEDKEY;
                }
                if !pressed {
                    flags |= KEYEVENTF_KEYUP;
                }
                let input = INPUT {
                    r#type: INPUT_KEYBOARD,
                    Anonymous: INPUT_0 {
                        ki: KEYBDINPUT {
                            wVk: VIRTUAL_KEY(vk),
                            wScan: scan,
                            dwFlags: flags,
                            time: 0,
                            dwExtraInfo: 0,
                        },
                    },
                };
                self.send(&[input]);
            }
            WinKeyAction::Unicode(ch) => {
                let mut utf16 = [0u16; 2];
                let units = ch.encode_utf16(&mut utf16);
                let mut flags = KEYEVENTF_UNICODE;
                if !pressed {
                    flags |= KEYEVENTF_KEYUP;
                }
                let inputs: Vec<INPUT> = units
                    .iter()
                    .map(|&code_unit| INPUT {
                        r#type: INPUT_KEYBOARD,
                        Anonymous: INPUT_0 {
                            ki: KEYBDINPUT {
                                wVk: VIRTUAL_KEY(0),
                                wScan: code_unit,
                                dwFlags: flags,
                                time: 0,
                                dwExtraInfo: 0,
                            },
                        },
                    })
                    .collect();
                self.send(&inputs);
            }
        }
    }
}
