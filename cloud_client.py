"""Клиент облачного реле (Render): синхронизация команд, опрос очереди и контроль подписки."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

import requests

try:
    import certifi
    _ca_path = certifi.where()
    _SSL_VERIFY: str | bool = _ca_path if os.path.isfile(_ca_path) else True
except Exception:
    _SSL_VERIFY = True

from core import CommandExecutor, DataStore, capture_screenshot_jpeg, get_system_telemetry
import hwid as hwid_mod


class CloudRelayClient:
    """Фоновый клиент для связи десктопного Pulse с 24/7 ботом на Render."""

    def __init__(
        self,
        store: DataStore,
        executor: CommandExecutor,
        log_fn: Callable[[str, str], None] | None = None,
        on_subscription_changed: Callable[[dict[str, Any]], None] | None = None,
        interval: float = 2.5,
    ) -> None:
        self.store = store
        self.executor = executor
        self.log_fn = log_fn
        self.on_subscription_changed = on_subscription_changed
        self.interval = interval
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_synced_hash: str = ""
        self._last_sub_check: float = -60.0
        self._last_telemetry_sent: float = 0.0
        self._last_net_error: str = ""
        self._last_sub_state: tuple[bool, int | None] | None = None
        self.subscription_info: dict[str, Any] | None = None

    def _log(self, msg: str, level: str = "info") -> None:
        if self.log_fn:
            try:
                self.log_fn(msg, level)
            except Exception:
                pass

    def _log_net_error(self, context: str, exc: Exception) -> None:
        err_text = f"{context}: {exc}"
        if err_text != self._last_net_error:
            self._last_net_error = err_text
            self._log(err_text, "error")

    def _get_base_url(self) -> str:
        return str(self.store.get_settings().get("render_url", "")).strip().rstrip("/")

    def _emit_subscription(self, info: dict[str, Any]) -> None:
        self.subscription_info = info
        state = (bool(info.get("active")), info.get("days_left"))
        if state != self._last_sub_state:
            self._last_sub_state = state
            msg = str(info.get("message") or "")
            if msg:
                self._log(msg, "success" if state[0] else "error")
        if self.on_subscription_changed:
            try:
                self.on_subscription_changed(info)
            except Exception as exc:
                self._log(f"Ошибка обновления UI подписки: {exc}", "error")

    def check_subscription(self) -> dict[str, Any] | None:
        """Запрашивает статус подписки по HWID с сервера Render."""
        base_url = self._get_base_url()
        hwid = hwid_mod.get_hwid().strip().lower()
        if not base_url or not hwid:
            self._log(f"Не задан URL или HWID (URL={bool(base_url)}, HWID={bool(hwid)})", "error")
            return None
        try:
            resp = requests.get(
                f"{base_url}/api/subscription",
                params={"hwid": hwid},
                timeout=20.0,
                verify=_SSL_VERIFY,
            )
            if resp.status_code == 200:
                self._last_net_error = ""
                info = resp.json()
                self._emit_subscription(info)
                return info
            self._log(f"Ошибка проверки подписки: HTTP {resp.status_code}", "error")
        except Exception as exc:
            self._log_net_error("Ошибка сети (подписка)", exc)
        return None

    def sync_commands(self, force: bool = False) -> bool:
        base_url = self._get_base_url()
        if not base_url:
            return False

        hwid = hwid_mod.get_hwid().strip().lower()
        if not hwid:
            return False

        commands = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]
        chat_id = str(self.store.get_settings().get("telegram_chat_id", "")).strip()
        sig = f"{base_url}|{chat_id}|{'|'.join(commands)}"
        if not force and sig == self._last_synced_hash:
            return True

        try:
            resp = requests.post(
                f"{base_url}/api/sync_commands",
                json={"hwid": hwid, "chat_id": chat_id, "commands": commands},
                timeout=15.0,
                verify=_SSL_VERIFY,
            )
            if resp.status_code == 200:
                self._last_net_error = ""
                self._last_synced_hash = sig
                data = resp.json()
                if isinstance(data.get("subscription"), dict):
                    self._emit_subscription(data["subscription"])
                return True
            if resp.status_code == 403:
                data = resp.json() if resp.content else {}
                if isinstance(data.get("subscription"), dict):
                    self._emit_subscription(data["subscription"])
            else:
                self._log(f"Ошибка синхронизации команд: HTTP {resp.status_code}", "warning")
        except Exception as exc:
            self._log_net_error("Ошибка сети (синхронизация)", exc)
        return False
    def start(self) -> bool:
        if not self._get_base_url():
            self._log("Не указан URL сервера Render в настройках", "warning")
            return False
        if self._thread and self._thread.is_alive():
            return True

        self._stop_event.clear()
        self._last_sub_check = -60.0
        self._last_telemetry_sent = 0.0
        self._last_net_error = ""
        self._thread = threading.Thread(target=self._loop, name="PulseCloudRelay", daemon=True)
        self._thread.start()
        self._log("Запущен клиент облачного бота (Render)", "info")
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def restart(self) -> None:
        self.stop()
        self._last_synced_hash = ""
        self.start()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                base_url = self._get_base_url()
                hwid = hwid_mod.get_hwid().strip().lower()
                if not base_url or not hwid:
                    self._log(f"Ожидание настроек (URL={bool(base_url)}, HWID={bool(hwid)})", "error")
                    self._stop_event.wait(5.0)
                    continue

                now = time.monotonic()
                if now - self._last_sub_check >= 60.0:
                    self._last_sub_check = now
                    self.check_subscription()

                # Если сервер явно ответил, что подписка не активна — не опрашиваем команды
                if self.subscription_info is not None and not self.subscription_info.get("active", True):
                    self._stop_event.wait(10.0)
                    continue

                if now - self._last_telemetry_sent >= 30.0:
                    self._last_telemetry_sent = now
                    self._send_telemetry(base_url, hwid)

                self.sync_commands(force=False)
                resp = requests.get(
                    f"{base_url}/api/poll",
                    params={"hwid": hwid},
                    timeout=15.0,
                    verify=_SSL_VERIFY,
                )
                if resp.status_code == 200:
                    self._last_net_error = ""
                    data = resp.json()
                    if isinstance(data.get("subscription"), dict):
                        self._emit_subscription(data["subscription"])
                    for task in data.get("tasks", []):
                        self._process_task(base_url, task)
                elif resp.status_code == 403:
                    data = resp.json() if resp.content else {}
                    if isinstance(data.get("subscription"), dict):
                        self._emit_subscription(data["subscription"])
                else:
                    self._log(f"Сервер Render вернул код {resp.status_code} при опросе", "warning")
            except Exception as exc:
                self._log_net_error("Ошибка опроса Render", exc)

            self._stop_event.wait(self.interval)

    def _send_telemetry(self, base_url: str, hwid: str) -> None:
        try:
            payload = get_system_telemetry()
            payload["hwid"] = hwid
            requests.post(
                f"{base_url}/api/telemetry",
                json=payload,
                timeout=6.0,
                verify=_SSL_VERIFY,
            )
        except Exception as exc:
            self._log_net_error("Ошибка отправки телеметрии", exc)

    def _process_task(self, base_url: str, task: dict) -> None:
        cmd_name = str(task.get("command", "")).strip()
        if not cmd_name:
            return
        if cmd_name.lower() == "__sys__:screen":
            self._log("Запрос скриншота из Telegram", "info")
            ok_img, data_or_err = capture_screenshot_jpeg()
            if ok_img and isinstance(data_or_err, (bytes, bytearray)):
                try:
                    tel = get_system_telemetry()
                    parts = ["Скриншот экрана (Pulse)"]
                    if tel.get("cpu") is not None:
                        parts.append(f"CPU: {tel['cpu']:.0f}%")
                    if tel.get("ram_pct") is not None:
                        parts.append(f"RAM: {tel['ram_pct']:.0f}%")
                    caption = " • ".join(parts)
                    resp = requests.post(
                        f"{base_url}/api/photo",
                        data={
                            "hwid": hwid_mod.get_hwid(),
                            "chat_id": str(task.get("chat_id", "")),
                            "caption": caption,
                        },
                        files={"photo": ("screen.jpg", bytes(data_or_err), "image/jpeg")},
                        timeout=20.0,
                        verify=_SSL_VERIFY,
                    )
                    ok = resp.status_code == 200
                    msg = "Скриншот отправлен в Telegram" if ok else f"Ошибка отправки скриншота (HTTP {resp.status_code})"
                    self._log(msg, "success" if ok else "error")
                    if not ok:
                        requests.post(
                            f"{base_url}/api/result",
                            json={"id": task.get("id"), "chat_id": task.get("chat_id", ""), "ok": False, "message": msg},
                            timeout=8.0,
                            verify=_SSL_VERIFY,
                        )
                    else:
                        requests.post(
                            f"{base_url}/api/result",
                            json={"id": task.get("id"), "chat_id": "", "ok": True, "message": ""},
                            timeout=8.0,
                            verify=_SSL_VERIFY,
                        )
                except Exception as exc:
                    self._log(f"Ошибка отправки скриншота: {exc}", "error")
            else:
                err_msg = str(data_or_err)
                self._log(err_msg, "error")
                try:
                    requests.post(
                        f"{base_url}/api/result",
                        json={"id": task.get("id"), "chat_id": task.get("chat_id", ""), "ok": False, "message": err_msg},
                        timeout=8.0,
                        verify=_SSL_VERIFY,
                    )
                except Exception as exc:
                    self._log(f"Ошибка отправки статуса скриншота: {exc}", "error")
            return

        self._log(f"Команда из облачного бота: {cmd_name}", "info")
        ok, message = self.executor.execute_command(cmd_name)
        try:
            requests.post(
                f"{base_url}/api/result",
                json={
                    "id": task.get("id"),
                    "chat_id": task.get("chat_id", ""),
                    "ok": ok,
                    "message": message,
                },
                timeout=8.0,
                verify=_SSL_VERIFY,
            )
        except Exception as exc:
            self._log(f"Ошибка отправки результата команды: {exc}", "error")
