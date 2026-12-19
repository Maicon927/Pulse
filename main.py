"""Точка входа приложения Pulse — PC Command Center."""

from __future__ import annotations

import ctypes
import tkinter as tk
from tkinter import messagebox

from core import DataStore
from gui import PulseApp
import hwid as hwid_mod


def _enable_high_dpi() -> None:
    """Включает чёткое масштабирование интерфейса на High-DPI экранах Windows."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main() -> None:
    _enable_high_dpi()

    store = DataStore()
    settings = store.get_settings()
    hwid_url = (settings.get("hwid_check_url") or "").strip()

    root = tk.Tk()
    if hwid_url:
        ok, msg = hwid_mod.verify_hwid_on_server(hwid_url)
        if not ok:
            root.withdraw()
            messagebox.showerror("Pulse — Проверка HWID", msg)
            root.destroy()
            return

    PulseApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
