"""Ядро Pulse: хранение данных в JSON, подстановка переменных, выполнение команд и управление окнами."""

from __future__ import annotations

import concurrent.futures
import ctypes
from ctypes import wintypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any, Callable

import psutil
import requests

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
elif sys.argv[0].lower().endswith(".exe"):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)


DEFAULT_SETTINGS: dict[str, Any] = {
    "theme": "dark",
    "telegram_token": "",
    "telegram_chat_id": "",
    "render_url": "https://pulse-39fg.onrender.com",
    "hwid_check_url": "",
    "server_port": 5000,
}

VAR_PATTERN = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def detect_app_type(path: str, name: str = "") -> str:
    """Автоматически определяет тип приложения по пути или имени: Steam, Roblox или Программа."""
    combined = f"{path} {name}".lower()
    if "steam" in combined:
        return "Steam"
    if "roblox" in combined or "bloxstrap" in combined:
        return "Roblox"
    return "Программа"


def extract_variables(text: str) -> list[str]:
    """Извлекает имена переменных вида {VAR} из строки в порядке появления без дубликатов."""
    if not text:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for match in VAR_PATTERN.finditer(text):
        var_name = match.group(1)
        if var_name not in seen:
            seen.add(var_name)
            result.append(var_name)
    return result


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def format_template(template: str, variables: dict[str, str] | None) -> str:
    """Подставляет значения переменных в шаблон через str.format без падения на отсутствующих ключах."""
    if not template:
        return ""
    mapping = {k: str(v) for k, v in (variables or {}).items()}
    try:
        return template.format_map(_SafeFormatDict(mapping))
    except Exception:
        result = template
        for key, val in mapping.items():
            result = result.replace("{" + key + "}", val)
        return result


class DataStore:
    """Потокобезопасное JSON-хранилище для приложений, команд, триггеров, вебхуков и настроек."""

    def __init__(self, data_dir: str = DATA_DIR) -> None:
        self.data_dir = data_dir
        self._lock = threading.RLock()
        os.makedirs(self.data_dir, exist_ok=True)

        self.apps_file = os.path.join(self.data_dir, "apps.json")
        self.commands_file = os.path.join(self.data_dir, "commands.json")
        self.triggers_file = os.path.join(self.data_dir, "triggers.json")
        self.webhooks_file = os.path.join(self.data_dir, "webhooks.json")
        self.settings_file = os.path.join(self.data_dir, "settings.json")

        self._ensure_files()

    def _ensure_files(self) -> None:
        defaults: list[tuple[str, Any]] = [
            (self.apps_file, []),
            (self.commands_file, []),
            (self.triggers_file, []),
            (self.webhooks_file, []),
            (self.settings_file, DEFAULT_SETTINGS),
        ]
        for path, default_data in defaults:
            if not os.path.exists(path):
                self._write_json(path, default_data)

    def _read_json(self, path: str, fallback: Any) -> Any:
        with self._lock:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError):
                return fallback

    def _write_json(self, path: str, data: Any) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)

    # --- Приложения ---
    def get_apps(self) -> list[dict[str, Any]]:
        data = self._read_json(self.apps_file, [])
        return data if isinstance(data, list) else []

    def save_apps(self, apps: list[dict[str, Any]]) -> None:
        self._write_json(self.apps_file, apps)

    def get_app_by_name(self, name: str) -> dict[str, Any] | None:
        for app in self.get_apps():
            if app.get("name", "").lower() == name.lower():
                return app
        return None

    # --- Команды и триггеры ---
    def get_commands(self) -> list[dict[str, Any]]:
        data = self._read_json(self.commands_file, [])
        return data if isinstance(data, list) else []

    def save_commands(self, commands: list[dict[str, Any]]) -> None:
        with self._lock:
            self._write_json(self.commands_file, commands)
            self._sync_triggers_from_commands(commands)

    def _sync_triggers_from_commands(self, commands: list[dict[str, Any]]) -> None:
        triggers: list[dict[str, Any]] = []
        for cmd in commands:
            cmd_name = cmd.get("name", "")
            for trig in cmd.get("triggers", []):
                entry = dict(trig)
                entry["command"] = cmd_name
                triggers.append(entry)
        self._write_json(self.triggers_file, triggers)

    def get_triggers(self) -> list[dict[str, Any]]:
        data = self._read_json(self.triggers_file, [])
        return data if isinstance(data, list) else []

    def get_command_by_name(self, name: str) -> dict[str, Any] | None:
        target = name.strip().lower()
        for cmd in self.get_commands():
            if cmd.get("name", "").strip().lower() == target:
                return cmd
        return None

    # --- Вебхуки ---
    def get_webhooks(self) -> list[dict[str, Any]]:
        data = self._read_json(self.webhooks_file, [])
        return data if isinstance(data, list) else []

    def save_webhooks(self, webhooks: list[dict[str, Any]]) -> None:
        self._write_json(self.webhooks_file, webhooks)

    def get_webhook_by_name(self, name: str) -> dict[str, Any] | None:
        target = name.strip().lower()
        for wh in self.get_webhooks():
            if wh.get("name", "").strip().lower() == target:
                return wh
        return None

    def upsert_webhook(self, webhook: dict[str, Any]) -> None:
        with self._lock:
            webhooks = self.get_webhooks()
            name_lower = webhook.get("name", "").strip().lower()
            updated = False
            for i, item in enumerate(webhooks):
                if item.get("name", "").strip().lower() == name_lower:
                    webhooks[i] = webhook
                    updated = True
                    break
            if not updated:
                webhooks.append(webhook)
            self.save_webhooks(webhooks)

    def delete_webhook(self, name: str) -> bool:
        with self._lock:
            webhooks = self.get_webhooks()
            name_lower = name.strip().lower()
            filtered = [w for w in webhooks if w.get("name", "").strip().lower() != name_lower]
            if len(filtered) == len(webhooks):
                return False
            self.save_webhooks(filtered)
            return True

    # --- Настройки ---
    def get_settings(self) -> dict[str, Any]:
        data = self._read_json(self.settings_file, {})
        merged = dict(DEFAULT_SETTINGS)
        if isinstance(data, dict):
            merged.update(data)
        return merged

    def save_settings(self, settings: dict[str, Any]) -> None:
        merged = dict(DEFAULT_SETTINGS)
        merged.update(settings)
        self._write_json(self.settings_file, merged)


def send_telegram_message(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    """Отправляет уведомление в Telegram через Bot API."""
    if not token or not chat_id:
        return False, "Telegram не настроен"
    url = f"https://api.telegram.org/bot{token.strip()}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": str(chat_id).strip(), "text": text},
            timeout=8.0,
        )
        if resp.status_code == 200:
            return True, "Уведомление отправлено в Telegram"
        return False, f"Telegram API вернул код {resp.status_code}"
    except requests.RequestException as exc:
        return False, f"Ошибка отправки в Telegram: {exc}"


def send_render_notification(render_url: str, hwid: str, chat_id: str, text: str) -> tuple[bool, str]:
    """Отправляет уведомление в Telegram через облачный сервер Render (/api/notify)."""
    base = (render_url or "").strip().rstrip("/")
    if not base:
        return False, "URL Render не задан"
    try:
        resp = requests.post(
            f"{base}/api/notify",
            json={"hwid": hwid, "chat_id": str(chat_id or "").strip(), "text": text},
            timeout=10.0,
        )
        if resp.status_code == 200:
            return True, "Уведомление отправлено в Telegram (Render)"
        try:
            err = resp.json().get("error", f"HTTP {resp.status_code}")
        except ValueError:
            err = f"HTTP {resp.status_code}"
        return False, f"Ошибка уведомления Render: {err}"
    except requests.RequestException as exc:
        return False, f"Ошибка связи с Render: {exc}"


def launch_target(path_or_url: str) -> tuple[bool, str]:
    """Универсальный запуск файла, программы, URL или команды."""
    target = (path_or_url or "").strip()
    if not target:
        return False, "Пустой путь для запуска"

    lower = target.lower()
    try:
        if lower.startswith(("http://", "https://", "steam://", "roblox://")):
            if lower.startswith(("http://", "https://")):
                webbrowser.open(target)
            else:
                os.startfile(target)  # type: ignore[attr-defined]
            return True, f"Открыт адрес {target}"

        if lower.endswith(".py"):
            cwd = os.path.dirname(os.path.abspath(target)) if os.path.exists(target) else None
            subprocess.Popen([sys.executable, target], cwd=cwd)
            return True, f"Запущен Python-скрипт {os.path.basename(target)}"

        if lower.endswith((".bat", ".cmd")):
            cwd = os.path.dirname(os.path.abspath(target)) if os.path.exists(target) else None
            subprocess.Popen(["cmd", "/c", target], cwd=cwd)
            return True, f"Запущен скрипт {os.path.basename(target)}"

        if lower.endswith(".ps1"):
            cwd = os.path.dirname(os.path.abspath(target)) if os.path.exists(target) else None
            subprocess.Popen(["powershell", "-ExecutionPolicy", "Bypass", "-File", target], cwd=cwd)
            return True, f"Запущен PowerShell-скрипт {os.path.basename(target)}"

        if os.path.exists(target):
            if os.path.isdir(target) or lower.endswith((".lnk", ".url")):
                os.startfile(target)  # type: ignore[attr-defined]
            else:
                cwd = os.path.dirname(os.path.abspath(target))
                subprocess.Popen([target], cwd=cwd)
            return True, f"Запущено {os.path.basename(target)}"

        # Попытка запуска системной команды из PATH
        subprocess.Popen(target, shell=True)
        return True, f"Выполнено {target}"
    except OSError as exc:
        return False, f"Ошибка запуска '{target}': {exc}"


def close_process_by_target(target: str) -> tuple[bool, str]:
    """Завершает процессы, имя или путь которых совпадает с target."""
    needle = (target or "").strip().lower()
    if not needle:
        return False, "Не указан процесс для закрытия"

    needle_base = os.path.basename(needle)
    closed_count = 0
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            name = (proc.info.get("name") or "").lower()
            exe = (proc.info.get("exe") or "").lower()
            if needle in name or needle_base == name or (exe and needle in exe):
                proc.terminate()
                closed_count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if closed_count > 0:
        return True, f"Закрыто процессов ({target}): {closed_count}"
    return False, f"Процесс '{target}' не найден"


def minimize_window_by_target(target: str) -> tuple[bool, str]:
    """Сворачивает окна процессов или окон с заголовком, содержащим target."""
    needle = (target or "").strip().lower()
    if not needle:
        return False, "Не указано окно для сворачивания"

    needle_base = os.path.basename(needle)
    user32 = ctypes.windll.user32
    SW_MINIMIZE = 6

    matching_pids: set[int] = set()
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            name = (proc.info.get("name") or "").lower()
            exe = (proc.info.get("exe") or "").lower()
            if needle in name or needle_base == name or (exe and needle in exe):
                matching_pids.add(proc.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    minimized = 0
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal minimized
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()

        if pid.value in matching_pids or (title and needle in title):
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            minimized += 1
        return True

    user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    if minimized > 0:
        return True, f"Свёрнуто окон ({target}): {minimized}"
    return False, f"Окно '{target}' не найдено"


def capture_screenshot_jpeg(quality: int = 75) -> tuple[bool, bytes | str]:
    """Делает скриншот экрана и возвращает (True, jpeg_bytes) или (False, текст_ошибки)."""
    try:
        import io
        from PIL import ImageGrab

        img = ImageGrab.grab(all_screens=False)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
        return True, buf.getvalue()
    except Exception as exc:
        return False, f"Не удалось сделать скриншот: {exc}"


def get_system_telemetry() -> dict[str, Any]:
    """Собирает загрузку CPU, RAM и заряд батареи."""
    info: dict[str, Any] = {}
    try:
        info["cpu"] = round(float(psutil.cpu_percent(interval=0.2)), 1)
    except Exception:
        pass
    try:
        vm = psutil.virtual_memory()
        info["ram_pct"] = round(float(vm.percent), 1)
        info["ram_used_gb"] = round(vm.used / (1024 ** 3), 1)
        info["ram_total_gb"] = round(vm.total / (1024 ** 3), 1)
    except Exception:
        pass
    try:
        bat = psutil.sensors_battery()
        if bat is not None:
            info["battery_pct"] = int(bat.percent)
            info["battery_plugged"] = bool(bat.power_plugged)
    except Exception:
        pass
    return info


def _tap_virtual_key(vk_code: int, times: int = 1) -> None:
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for _ in range(max(1, times)):
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


def execute_system_action(action_key: str) -> tuple[bool, str]:
    """Выполняет системную команду ПК (громкость и питание Windows)."""
    key = (action_key or "").strip().lower()
    VK_VOLUME_MUTE = 0xAD
    VK_VOLUME_DOWN = 0xAE
    VK_VOLUME_UP = 0xAF
    try:
        if key == "vol_up":
            _tap_virtual_key(VK_VOLUME_UP, times=5)
            return True, "Громкость увеличена (+10%)"
        if key == "vol_down":
            _tap_virtual_key(VK_VOLUME_DOWN, times=5)
            return True, "Громкость уменьшена (-10%)"
        if key == "vol_mute":
            _tap_virtual_key(VK_VOLUME_MUTE, times=1)
            return True, "Звук переключён (Mute)"
        if key == "pc_shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "10"])
            return True, "Выключение ПК через 10 сек (отмена: /cancel)"
        if key == "pc_reboot":
            subprocess.Popen(["shutdown", "/r", "/t", "10"])
            return True, "Перезагрузка ПК через 10 сек (отмена: /cancel)"
        if key == "pc_cancel_shutdown":
            subprocess.Popen(["shutdown", "/a"])
            return True, "Выключение / перезагрузка отменены"
        if key == "pc_sleep":
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
            return True, "ПК переводится в спящий режим"
        return False, f"Неизвестная системная команда: {action_key}"
    except Exception as exc:
        return False, f"Ошибка системной команды '{action_key}': {exc}"


class CommandExecutor:
    """Исполнитель команд, действий и вебхуков с логированием."""

    def __init__(self, store: DataStore, log_fn: Callable[[str, str], None] | None = None) -> None:
        self.store = store
        self._log_fn = log_fn

    def set_logger(self, log_fn: Callable[[str, str], None]) -> None:
        self._log_fn = log_fn

    def log(self, message: str, level: str = "info") -> None:
        if self._log_fn:
            try:
                self._log_fn(message, level)
            except Exception:
                pass

    def execute_webhook(
        self,
        webhook_or_name: dict[str, Any] | str,
        variables: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Отправляет HTTP-запрос по описанию вебхука."""
        if isinstance(webhook_or_name, str):
            wh = self.store.get_webhook_by_name(webhook_or_name)
            if wh is None:
                if webhook_or_name.startswith(("http://", "https://")):
                    wh = {"name": webhook_or_name, "url": webhook_or_name, "method": "POST"}
                else:
                    return False, f"Вебхук '{webhook_or_name}' не найден"
        else:
            wh = webhook_or_name

        url = format_template(wh.get("url", ""), variables).strip()
        if not url:
            return False, f"У вебхука '{wh.get('name', '')}' не указан URL"

        method = (wh.get("method") or "POST").upper()
        headers = wh.get("headers") or {}
        if isinstance(headers, str):
            try:
                headers = json.loads(headers) if headers.strip() else {}
            except json.JSONDecodeError:
                headers = {}

        body_raw = format_template(wh.get("body_template", ""), variables)
        kwargs: dict[str, Any] = {"headers": headers, "timeout": 10.0}
        if method in {"POST", "PUT", "PATCH"} and body_raw.strip():
            try:
                kwargs["json"] = json.loads(body_raw)
            except json.JSONDecodeError:
                kwargs["data"] = body_raw.encode("utf-8")

        try:
            resp = requests.request(method, url, **kwargs)
            ok = 200 <= resp.status_code < 400
            msg = f"Вебхук '{wh.get('name', url)}' → HTTP {resp.status_code}"
            return ok, msg
        except requests.RequestException as exc:
            return False, f"Ошибка вебхука '{wh.get('name', url)}': {exc}"

    def execute_action(self, action: dict[str, Any]) -> tuple[bool, str]:
        """Выполняет одно действие из команды с подстановкой переменных."""
        action_type = action.get("type", "app")
        target = action.get("target", "")
        template = action.get("template", "")
        variables = action.get("variables") or {}

        raw_value = template.strip() if template and template.strip() else target.strip()
        resolved = format_template(raw_value, variables)

        if action_type == "app":
            app = self.store.get_app_by_name(resolved) or self.store.get_app_by_name(target)
            path_to_run = app["path"] if app else resolved
            if template and template.strip():
                path_to_run = format_template(template.strip(), variables)
            return launch_target(path_to_run)

        if action_type == "url":
            if not resolved:
                return False, "Не указан URL"
            if not resolved.lower().startswith(("http://", "https://")):
                resolved = "https://" + resolved
            try:
                webbrowser.open(resolved)
                return True, f"Открыт URL {resolved}"
            except Exception as exc:
                return False, f"Ошибка открытия URL '{resolved}': {exc}"

        if action_type == "script":
            return launch_target(resolved)

        if action_type == "webhook":
            return self.execute_webhook(resolved or target, variables)

        if action_type == "delay":
            raw_sec = (resolved or target or "0").replace(",", ".").strip()
            try:
                seconds = max(0.0, float(raw_sec))
            except ValueError:
                return False, f"Некорректная задержка: '{raw_sec}'"
            time.sleep(seconds)
            return True, f"Пауза {seconds:g} сек."

        return False, f"Неизвестный тип действия: {action_type}"

    def execute_command(self, command_or_name: dict[str, Any] | str) -> tuple[bool, str]:
        """Выполняет все действия команды (последовательно или параллельно)."""
        if isinstance(command_or_name, str):
            raw_name = command_or_name.strip()
            if raw_name.lower().startswith("__sys__:"):
                sys_key = raw_name.split(":", 1)[1].strip()
                ok, msg = execute_system_action(sys_key)
                self.log(msg, "success" if ok else "error")
                return ok, msg
            cmd = self.store.get_command_by_name(raw_name)
            if not cmd:
                msg = f"Команда '{command_or_name}' не найдена"
                self.log(msg, "error")
                return False, msg
        else:
            cmd = command_or_name

        cmd_name = cmd.get("name", "Без названия")
        actions: list[dict[str, Any]] = cmd.get("actions", [])
        if not actions:
            msg = f"Команда \"{cmd_name}\" не содержит действий"
            self.log(msg, "info")
            return True, msg

        mode = cmd.get("execution_mode", "sequential")
        results: list[tuple[bool, str]] = []

        if mode == "parallel" and len(actions) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(actions))) as pool:
                futures = [pool.submit(self._safe_run_action, act) for act in actions]
                for fut in concurrent.futures.as_completed(futures):
                    results.append(fut.result())
        else:
            for act in actions:
                results.append(self._safe_run_action(act))

        errors = [msg for ok, msg in results if not ok]
        for ok, msg in results:
            self.log(msg, "success" if ok else "error")

        if errors:
            summary = f"Команда \"{cmd_name}\" выполнена с ошибками: {len(errors)} из {len(actions)}"
            self.log(summary, "error")
            return False, summary

        summary = f"Команда \"{cmd_name}\" выполнена, {len(actions)} действ."
        self.log(summary, "success")
        return True, summary

    def _safe_run_action(self, action: dict[str, Any]) -> tuple[bool, str]:
        try:
            return self.execute_action(action)
        except Exception as exc:
            return False, f"Сбой выполнения действия: {exc}"
