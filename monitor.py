"""Модуль фонового мониторинга процессов, окон, сети, устройств и времени."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, time as dt_time
import os
import re
import threading
import time
import webbrowser
from typing import Any, Callable

import psutil

from core import (
    CommandExecutor,
    DataStore,
    close_process_by_target,
    launch_target,
    minimize_window_by_target,
    send_render_notification,
    send_telegram_message,
)
import hwid as hwid_mod
import net

TRIGGER_TREE: dict[str, list[str]] = {
    "При открытии X": [
        "Запустить Y",
        "Открыть URL Y",
        "Закрыть Y",
        "Свернуть Y",
        "Отправить вебхук Y",
    ],
    "При закрытии X": [
        "Запустить Y",
        "Открыть URL Y",
        "Закрыть Y",
        "Свернуть Y",
        "Отправить вебхук Y",
    ],
    "При активном окне X": [
        "Запустить Y",
        "Открыть URL Y",
        "Закрыть Y",
        "Отправить вебхук Y",
    ],
    "При входе в режим Roblox X": [
        "Запустить Y",
        "Открыть URL Y",
        "Закрыть Y",
        "Свернуть Y",
        "Отправить вебхук Y",
    ],
    "По сети": [
        "Если пинг > X → уведомление",
        "Если интернет пропал → запустить Y",
        "Если Wi-Fi X → запустить Y",
        "Если Wi-Fi X → закрыть Y",
        "Если скорость < X → уведомление",
    ],
    "По устройству": [
        "Если подключена флешка → открыть папку",
        "Если заряд < X% → уведомление",
    ],
    "По времени": [
        "Если время в диапазоне → запустить Y",
        "Если время в диапазоне → закрыть Y",
    ],
}


_ROBLOX_PLACE_RE = re.compile(r"(?:placeid|place_id)\s*[=:]\s*(\d+)", re.IGNORECASE)


def _get_latest_roblox_place_id() -> str | None:
    """Читает последний PlaceId из самого свежего лога Roblox (%LOCALAPPDATA%\\Roblox\\logs)."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    if not local_app:
        return None
    logs_dir = os.path.join(local_app, "Roblox", "logs")
    if not os.path.isdir(logs_dir):
        return None
    try:
        candidates = [
            os.path.join(logs_dir, name)
            for name in os.listdir(logs_dir)
            if name.lower().endswith(".log")
        ]
        if not candidates:
            return None
        newest = max(candidates, key=lambda p: os.path.getmtime(p))
        size = os.path.getsize(newest)
        with open(newest, "rb") as f:
            if size > 131072:
                f.seek(-131072, os.SEEK_END)
            tail = f.read().decode("utf-8", errors="ignore")
        matches = _ROBLOX_PLACE_RE.findall(tail)
        return matches[-1] if matches else None
    except OSError:
        return None


def _match_process(needle: str, proc_names: set[str], proc_exes: set[str]) -> bool:
    """Проверяет, есть ли среди запущенных процессов совпадение по имени или пути."""
    target = (needle or "").strip().lower()
    if not target:
        return False
    base = os.path.basename(target)
    if target in proc_names or base in proc_names:
        return True
    for name in proc_names:
        if target in name or base == name:
            return True
    for exe in proc_exes:
        if target in exe:
            return True
    return False


def _get_active_window_info() -> tuple[str, str]:
    """Возвращает (имя_процесса, заголовок_окна) для текущего активного окна Windows."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", ""

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        proc_name = ""
        if pid.value:
            try:
                proc_name = psutil.Process(pid.value).name().lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()

        return proc_name, title
    except Exception:
        return "", ""


def _parse_time_range(range_str: str) -> tuple[dt_time, dt_time] | None:
    """Парсит диапазон вида '09:00-18:00'."""
    try:
        parts = range_str.strip().split("-")
        if len(parts) != 2:
            return None
        t1 = datetime.strptime(parts[0].strip(), "%H:%M").time()
        t2 = datetime.strptime(parts[1].strip(), "%H:%M").time()
        return t1, t2
    except ValueError:
        return None


def _is_time_in_range(now_t: dt_time, start_t: dt_time, end_t: dt_time) -> bool:
    if start_t <= end_t:
        return start_t <= now_t <= end_t
    return now_t >= start_t or now_t <= end_t


class TriggerMonitor:
    """Фоновый наблюдатель триггеров с интервалом опроса ~2.5 секунды."""

    def __init__(
        self,
        store: DataStore,
        executor: CommandExecutor,
        notify_fn: Callable[[str, str], None] | None = None,
        interval: float = 2.5,
    ) -> None:
        self.store = store
        self.executor = executor
        self.notify_fn = notify_fn
        self.interval = interval

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._prev_proc_names: set[str] = set()
        self._prev_proc_exes: set[str] = set()
        self._prev_drives: set[str] = set()
        self._prev_active_window: tuple[str, str] = ("", "")
        self._prev_internet: bool = True
        self._prev_ssid: str | None = None
        self._prev_roblox_place_id: str | None = None

        # Состояние срабатывания триггеров с порогом/временем, чтобы не спамить каждый тик
        self._fired_states: dict[str, bool] = {}
        self._tick_count = 0
        self._last_speed_check = 0.0
        self.paused = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._prev_proc_names, self._prev_proc_exes = self._snapshot_processes()
        self._prev_drives = set(net.get_removable_drives())
        self._prev_internet = net.check_internet()
        self._prev_ssid = net.get_wifi_ssid()
        self._prev_roblox_place_id = _get_latest_roblox_place_id()

        self._thread = threading.Thread(target=self._loop, name="PulseMonitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _snapshot_processes(self) -> tuple[set[str], set[str]]:
        names: set[str] = set()
        exes: set[str] = set()
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = (proc.info.get("name") or "").lower()
                exe = (proc.info.get("exe") or "").lower()
                if name:
                    names.add(name)
                if exe:
                    exes.add(exe)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return names, exes

    def _notify(self, title: str, message: str) -> None:
        self.executor.log(f"{title}: {message}", "info")
        if self.notify_fn:
            try:
                self.notify_fn(title, message)
            except Exception:
                pass
        settings = self.store.get_settings()
        token = settings.get("telegram_token", "")
        chat_id = settings.get("telegram_chat_id", "")
        render_url = settings.get("render_url", "")
        tg_text = f"[Pulse] {title}: {message}"
        if token and chat_id:
            threading.Thread(
                target=send_telegram_message,
                args=(token, chat_id, tg_text),
                daemon=True,
            ).start()
        elif render_url:
            threading.Thread(
                target=send_render_notification,
                args=(render_url, hwid_mod.get_hwid(), chat_id, tg_text),
                daemon=True,
            ).start()

    def _resolve_target(self, target: str) -> str:
        """Если target совпадает с именем приложения в apps.json — возвращает его путь."""
        app = self.store.get_app_by_name(target)
        if app:
            return app.get("path", target)
        return target

    def _execute_subitem_action(self, subitem: str, y_val: str) -> None:
        y = (y_val or "").strip()
        if not y:
            return

        if subitem == "Запустить Y" or "запустить Y" in subitem:
            ok, msg = launch_target(self._resolve_target(y))
            self.executor.log(msg, "success" if ok else "error")
        elif subitem == "Открыть URL Y":
            url = y if y.lower().startswith(("http://", "https://")) else f"https://{y}"
            try:
                webbrowser.open(url)
                self.executor.log(f"Триггер открыл URL {url}", "success")
            except Exception as exc:
                self.executor.log(f"Ошибка открытия URL '{url}': {exc}", "error")
        elif subitem == "Закрыть Y" or "закрыть Y" in subitem:
            ok, msg = close_process_by_target(self._resolve_target(y))
            self.executor.log(msg, "success" if ok else "error")
        elif subitem == "Свернуть Y":
            ok, msg = minimize_window_by_target(self._resolve_target(y))
            self.executor.log(msg, "success" if ok else "error")
        elif subitem == "Отправить вебхук Y":
            ok, msg = self.executor.execute_webhook(y)
            self.executor.log(msg, "success" if ok else "error")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                self.executor.log(f"Ошибка цикла мониторинга: {exc}", "error")
            self._stop_event.wait(self.interval)

    def _tick(self) -> None:
        if self.paused:
            return
        self._tick_count += 1
        triggers = self.store.get_triggers()
        if not triggers:
            return

        cur_names, cur_exes = self._snapshot_processes()
        active_proc, active_title = _get_active_window_info()
        cur_drives = set(net.get_removable_drives())

        # Сетевые проверки выполняем раз в ~12.5 секунд (каждые 5 тиков)
        check_network_now = self._tick_count % 5 == 0
        cur_internet = self._prev_internet
        cur_ssid = self._prev_ssid
        cur_ping: float | None = None

        has_net_triggers = any(t.get("category") == "По сети" for t in triggers)
        if check_network_now and has_net_triggers:
            cur_internet = net.check_internet()
            cur_ssid = net.get_wifi_ssid()
            if any("пинг" in (t.get("subitem") or "").lower() for t in triggers):
                cur_ping = net.check_ping()

        battery_pct, battery_plugged = (None, None)
        if any(t.get("category") == "По устройству" for t in triggers):
            battery_pct, battery_plugged = net.get_battery_status()

        cur_place_id: str | None = self._prev_roblox_place_id
        has_roblox_place_triggers = any(t.get("category") == "При входе в режим Roblox X" for t in triggers)
        if has_roblox_place_triggers:
            cur_place_id = _get_latest_roblox_place_id() if _match_process("roblox", cur_names, cur_exes) else None

        now_t = datetime.now().time()

        for idx, trig in enumerate(triggers):
            cat = trig.get("category", "")
            sub = trig.get("subitem", "")
            x_val = (trig.get("x") or "").strip()
            y_val = (trig.get("y") or "").strip()
            state_key = f"{idx}:{cat}:{sub}:{x_val}:{y_val}"

            if cat == "При открытии X" and x_val:
                was_running = _match_process(x_val, self._prev_proc_names, self._prev_proc_exes)
                is_running = _match_process(x_val, cur_names, cur_exes)
                if not was_running and is_running:
                    self.executor.log(f"Триггер: открыт процесс '{x_val}'", "info")
                    self._execute_subitem_action(sub, y_val)

            elif cat == "При закрытии X" and x_val:
                was_running = _match_process(x_val, self._prev_proc_names, self._prev_proc_exes)
                is_running = _match_process(x_val, cur_names, cur_exes)
                if was_running and not is_running:
                    self.executor.log(f"Триггер: закрыт процесс '{x_val}'", "info")
                    self._execute_subitem_action(sub, y_val)

            elif cat == "При активном окне X" and x_val:
                needle = x_val.lower()
                was_active = needle in self._prev_active_window[0] or needle in self._prev_active_window[1]
                is_active = needle in active_proc or needle in active_title
                if not was_active and is_active:
                    self.executor.log(f"Триггер: активно окно '{x_val}'", "info")
                    self._execute_subitem_action(sub, y_val)

            elif cat == "При входе в режим Roblox X" and x_val:
                target_place = x_val.strip()
                if cur_place_id == target_place and self._prev_roblox_place_id != target_place:
                    self.executor.log(f"Триггер: вход в режим Roblox PlaceId {target_place}", "info")
                    self._execute_subitem_action(sub, y_val)

            elif cat == "По сети" and check_network_now:
                if sub == "Если пинг > X → уведомление" and cur_ping is not None:
                    try:
                        limit = float(x_val)
                        exceeded = cur_ping > limit
                        if exceeded and not self._fired_states.get(state_key):
                            self._notify("Высокий пинг", f"Текущий пинг {cur_ping:.0f} мс > {limit:.0f} мс")
                        self._fired_states[state_key] = exceeded
                    except ValueError:
                        pass

                elif sub == "Если интернет пропал → запустить Y":
                    if self._prev_internet and not cur_internet:
                        self.executor.log("Триггер: потеряно интернет-соединение", "error")
                        self._execute_subitem_action("Запустить Y", y_val)

                elif sub == "Если Wi-Fi X → запустить Y" and x_val:
                    matched = cur_ssid is not None and cur_ssid.lower() == x_val.lower()
                    was_matched = self._prev_ssid is not None and self._prev_ssid.lower() == x_val.lower()
                    if matched and not was_matched:
                        self.executor.log(f"Триггер: подключён Wi-Fi '{cur_ssid}'", "info")
                        self._execute_subitem_action("Запустить Y", y_val)

                elif sub == "Если Wi-Fi X → закрыть Y" and x_val:
                    matched = cur_ssid is not None and cur_ssid.lower() == x_val.lower()
                    was_matched = self._prev_ssid is not None and self._prev_ssid.lower() == x_val.lower()
                    if matched and not was_matched:
                        self.executor.log(f"Триггер: подключён Wi-Fi '{cur_ssid}'", "info")
                        self._execute_subitem_action("Закрыть Y", y_val)

                elif sub == "Если скорость < X → уведомление" and x_val:
                    now_ts = time.monotonic()
                    if now_ts - self._last_speed_check >= 60.0:
                        self._last_speed_check = now_ts
                        speed = net.measure_speed_mbps()
                        if speed is not None:
                            try:
                                limit = float(x_val)
                                low = speed < limit
                                if low and not self._fired_states.get(state_key):
                                    self._notify("Низкая скорость", f"Скорость {speed:.2f} Мбит/с < {limit:.2f} Мбит/с")
                                self._fired_states[state_key] = low
                            except ValueError:
                                pass

            elif cat == "По устройству":
                if sub == "Если подключена флешка → открыть папку":
                    new_drives = cur_drives - self._prev_drives
                    for drv in sorted(new_drives):
                        if not x_val or x_val.lower() in drv.lower():
                            self.executor.log(f"Подключена флешка {drv}, открываю папку", "info")
                            launch_target(drv)

                elif sub == "Если заряд < X% → уведомление" and battery_pct is not None:
                    try:
                        threshold = int(float(x_val.replace("%", "")))
                        is_low = battery_pct < threshold and not battery_plugged
                        if is_low and not self._fired_states.get(state_key):
                            self._notify("Низкий заряд", f"Заряд батареи {battery_pct}% (< {threshold}%)")
                        self._fired_states[state_key] = is_low
                    except ValueError:
                        pass

            elif cat == "По времени" and x_val:
                parsed = _parse_time_range(x_val)
                if parsed:
                    in_range = _is_time_in_range(now_t, parsed[0], parsed[1])
                    was_in_range = self._fired_states.get(state_key, False)
                    if in_range and not was_in_range:
                        self.executor.log(f"Триггер по времени ({x_val})", "info")
                        if "запустить Y" in sub:
                            self._execute_subitem_action("Запустить Y", y_val)
                        elif "закрыть Y" in sub:
                            self._execute_subitem_action("Закрыть Y", y_val)
                    self._fired_states[state_key] = in_range

        self._prev_proc_names = cur_names
        self._prev_proc_exes = cur_exes
        self._prev_active_window = (active_proc, active_title)
        self._prev_drives = cur_drives
        if has_roblox_place_triggers:
            self._prev_roblox_place_id = cur_place_id
        if check_network_now and has_net_triggers:
            self._prev_internet = cur_internet
            self._prev_ssid = cur_ssid
