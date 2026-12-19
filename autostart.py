"""Управление автозагрузкой Pulse через реестр Windows (HKCU\\...\\Run)."""

import os
import sys
import winreg

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "Pulse"


def _build_launch_command(main_script_path: str | None = None) -> str:
    """Формирует команду запуска для реестра."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'

    script = main_script_path or os.path.abspath(
        os.path.join(os.path.dirname(__file__), "main.py")
    )
    exe_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(exe_dir, "pythonw.exe")
    interpreter = pythonw if os.path.exists(pythonw) else sys.executable
    return f'"{interpreter}" "{script}"'


def is_autostart_enabled() -> bool:
    """Проверяет, добавлен ли Pulse в автозагрузку текущего пользователя."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_VALUE_NAME)
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def enable_autostart(main_script_path: str | None = None) -> tuple[bool, str]:
    """Добавляет Pulse в автозагрузку HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run."""
    cmd = _build_launch_command(main_script_path)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, APP_VALUE_NAME, 0, winreg.REG_SZ, cmd)
        return True, "Pulse добавлен в автозагрузку"
    except OSError as exc:
        return False, f"Ошибка записи в реестр автозагрузки: {exc}"


def disable_autostart() -> tuple[bool, str]:
    """Удаляет Pulse из автозагрузки."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_VALUE_NAME)
        return True, "Pulse удалён из автозагрузки"
    except FileNotFoundError:
        return True, "Pulse уже отсутствует в автозагрузке"
    except OSError as exc:
        return False, f"Ошибка удаления из автозагрузки: {exc}"


def toggle_autostart(main_script_path: str | None = None) -> tuple[bool, bool, str]:
    """Переключает состояние автозагрузки. Возвращает (успех, новое_состояние, сообщение)."""
    if is_autostart_enabled():
        ok, msg = disable_autostart()
        return ok, False if ok else True, msg
    ok, msg = enable_autostart(main_script_path)
    return ok, True if ok else False, msg
