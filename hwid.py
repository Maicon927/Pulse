"""Модуль работы с HWID (MachineGuid из реестра Windows)."""

import winreg
import requests

CRYPTOGRAPHY_KEY = r"SOFTWARE\Microsoft\Cryptography"


def get_hwid() -> str:
    """Возвращает MachineGuid текущей системы Windows или пустую строку при ошибке."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            CRYPTOGRAPHY_KEY,
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
            return str(value).strip()
    except OSError:
        return ""


def verify_hwid_on_server(server_url: str, hwid: str | None = None, timeout: float = 5.0) -> tuple[bool, str]:
    """Проверяет HWID на удалённом сервере.

    Возвращает (успех, сообщение). Если server_url пустой, проверка считается отключённой.
    """
    url = (server_url or "").strip()
    if not url:
        return True, "Проверка HWID отключена"

    current_hwid = hwid or get_hwid()
    if not current_hwid:
        return False, "Не удалось получить MachineGuid из реестра"

    try:
        resp = requests.post(url, json={"hwid": current_hwid}, timeout=timeout)
        if resp.status_code == 200:
            try:
                data = resp.json()
                allowed = bool(data.get("allowed", data.get("ok", True)))
                msg = str(data.get("message", "HWID подтверждён" if allowed else "HWID отклонён"))
                return allowed, msg
            except ValueError:
                return True, "HWID подтверждён"
        return False, f"Сервер HWID вернул код {resp.status_code}"
    except requests.RequestException as exc:
        return False, f"Ошибка связи с сервером HWID: {exc}"
