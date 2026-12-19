"""Глобальные горячие клавиши Windows (WinAPI RegisterHotKey без сторонних библиотек)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Callable

from core import DataStore

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_SPECIAL_KEYS: dict[str, int] = {
    "space": 0x20,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pgup": 0x21,
    "pageup": 0x21,
    "pgdn": 0x22,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
}
for _i in range(1, 13):
    _SPECIAL_KEYS[f"f{_i}"] = 0x6F + _i


def parse_hotkey(hotkey_str: str) -> tuple[int, int] | None:
    """Преобразует строку вида 'ctrl+alt+1' в (modifiers, vk_code)."""
    raw = (hotkey_str or "").strip().lower()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return None

    mods = MOD_NOREPEAT
    key_token = ""
    for p in parts:
        if p in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif p == "alt":
            mods |= MOD_ALT
        elif p == "shift":
            mods |= MOD_SHIFT
        elif p in ("win", "super", "meta"):
            mods |= MOD_WIN
        else:
            key_token = p

    if not key_token:
        return None

    if key_token in _SPECIAL_KEYS:
        vk = _SPECIAL_KEYS[key_token]
    elif len(key_token) == 1 and key_token.isalnum():
        vk = ord(key_token.upper())
    else:
        return None

    return mods, vk


class HotkeyManager:
    """Фоновый менеджер глобальных горячих клавиш для команд Pulse."""

    def __init__(
        self,
        store: DataStore,
        on_trigger: Callable[[str], None],
        log_fn: Callable[[str, str], None] | None = None,
    ) -> None:
        self.store = store
        self.on_trigger = on_trigger
        self.log_fn = log_fn
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self.paused = False

    def _log(self, msg: str, level: str = "info") -> None:
        if self.log_fn:
            try:
                self.log_fn(msg, level)
            except Exception:
                pass

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="PulseHotkeys", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            tid = self._thread_id
            thread = self._thread
        if tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread and thread.is_alive():
            thread.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._thread_id = None

    def reload(self) -> None:
        self.stop()
        self.start()

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        with self._lock:
            self._thread_id = kernel32.GetCurrentThreadId()

        id_to_cmd: dict[int, str] = {}
        commands = self.store.get_commands()
        hotkey_id = 1
        for cmd in commands:
            hk = str(cmd.get("hotkey", "")).strip()
            name = str(cmd.get("name", "")).strip()
            if not hk or not name:
                continue
            parsed = parse_hotkey(hk)
            if not parsed:
                self._log(f"Некорректная горячая клавиша '{hk}' для \"{name}\"", "error")
                continue
            mods, vk = parsed
            if user32.RegisterHotKey(None, hotkey_id, mods, vk):
                id_to_cmd[hotkey_id] = name
                hotkey_id += 1
            else:
                self._log(f"Клавиша '{hk}' уже занята (команда \"{name}\")", "error")

        if id_to_cmd:
            self._log(f"Зарегистрировано горячих клавиш: {len(id_to_cmd)}", "info")

        msg = wintypes.MSG()
        try:
            while not self._stop_event.is_set():
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                if msg.message == WM_HOTKEY and not self.paused:
                    cmd_name = id_to_cmd.get(int(msg.wParam))
                    if cmd_name:
                        self._log(f"Горячая клавиша → \"{cmd_name}\"", "info")
                        threading.Thread(target=self.on_trigger, args=(cmd_name,), daemon=True).start()
        finally:
            for hk_id in list(id_to_cmd.keys()):
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
