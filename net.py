"""Модуль сетевой диагностики и проверки устройств (Windows)."""

import re
import socket
import subprocess
import time
import psutil

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def check_ping(host: str = "8.8.8.8", timeout_ms: int = 1500) -> float | None:
    """Измеряет ping до указанного хоста в миллисекундах. Возвращает None при недоступности."""
    try:
        proc = subprocess.run(
            ["ping", "-n", "1", "-w", str(timeout_ms), host],
            capture_output=True,
            text=True,
            encoding="cp866",
            errors="ignore",
            timeout=max(2.0, timeout_ms / 1000.0 + 1.0),
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            return None

        output = proc.stdout
        # Поддержка русской ("время=12мс", "время<1мс") и английской ("time=12ms", "time<1ms") локалей
        match = re.search(r"(?:time|время)\s*[=<]\s*(\d+(?:[.,]\d+)?)\s*(?:ms|мс)", output, re.IGNORECASE)
        if match:
            return float(match.group(1).replace(",", "."))
        return 1.0
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def check_internet(host: str = "8.8.8.8", port: int = 53, timeout: float = 2.0) -> bool:
    """Проверяет наличие интернет-соединения через TCP-подключение (socket)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_wifi_ssid() -> str | None:
    """Возвращает SSID текущей Wi-Fi сети через netsh wlan show interfaces, либо None."""
    try:
        proc = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            text=True,
            encoding="cp866",
            errors="ignore",
            timeout=3.0,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            return None

        for line in proc.stdout.splitlines():
            # Пропускаем BSSID, ищем именно SSID
            stripped = line.strip()
            if re.match(r"^SSID\s*:", stripped, re.IGNORECASE):
                _, value = stripped.split(":", 1)
                ssid = value.strip()
                if ssid:
                    return ssid
        return None
    except (subprocess.SubprocessError, OSError):
        return None


def measure_speed_mbps(timeout: float = 8.0) -> float | None:
    """Измеряет скорость скачивания в Мбит/с.

    Сначала пытается использовать speedtest-cli (если установлен),
    иначе выполняет лёгкий HTTP-замер через requests.
    """
    try:
        import speedtest  # type: ignore

        st = speedtest.Speedtest(secure=True)
        st.get_best_server()
        bps = st.download()
        return round(bps / 1_000_000, 2)
    except Exception:
        pass

    try:
        import requests

        test_url = "https://speed.cloudflare.com/__down?bytes=500000"
        start = time.perf_counter()
        resp = requests.get(test_url, timeout=timeout, stream=True)
        resp.raise_for_status()
        total_bytes = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total_bytes += len(chunk)
        elapsed = time.perf_counter() - start
        if elapsed <= 0 or total_bytes == 0:
            return None
        mbps = (total_bytes * 8) / (elapsed * 1_000_000)
        return round(mbps, 2)
    except Exception:
        return None


def get_removable_drives() -> list[str]:
    """Возвращает список точек монтирования подключённых съёмных накопителей (флешек)."""
    drives: list[str] = []
    try:
        for part in psutil.disk_partitions(all=False):
            opts = (part.opts or "").lower()
            if "removable" in opts:
                drives.append(part.mountpoint)
    except OSError:
        pass
    return drives


def get_battery_status() -> tuple[int | None, bool | None]:
    """Возвращает (процент_заряда, подключено_ли_питание). При отсутствии батареи — (None, None)."""
    try:
        battery = psutil.sensors_battery()
        if battery is None:
            return None, None
        return int(battery.percent), bool(battery.power_plugged)
    except Exception:
        return None, None
