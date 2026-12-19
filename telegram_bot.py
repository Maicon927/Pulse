"""Telegram-бот для управления Pulse: кнопки (Reply + Inline) и отправка команд на локальный сервер."""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import requests

from core import DataStore, capture_screenshot_jpeg, get_system_telemetry
import hwid as hwid_mod
import net


class PulseTelegramBot:
    """Long-polling Telegram-бот, отправляющий запросы к локальному Flask API Pulse."""

    def __init__(
        self,
        store: DataStore,
        log_fn: Callable[[str, str], None] | None = None,
    ) -> None:
        self.store = store
        self.log_fn = log_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset = 0

    def _log(self, message: str, level: str = "info") -> None:
        if self.log_fn:
            try:
                self.log_fn(message, level)
            except Exception:
                pass

    def _api_base(self, token: str) -> str:
        return f"https://api.telegram.org/bot{token.strip()}"

    def _local_api_url(self) -> str:
        port = int(self.store.get_settings().get("server_port", 5000))
        return f"http://127.0.0.1:{port}"

    def _build_reply_keyboard(self) -> dict[str, Any]:
        """Нижняя клавиатура с командами и сервисными кнопками."""
        commands = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]
        keyboard: list[list[dict[str, str]]] = []

        row: list[dict[str, str]] = []
        for name in commands:
            row.append({"text": name})
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

        keyboard.append([
            {"text": "Список команд"},
            {"text": "Управление ПК"},
        ])
        keyboard.append([
            {"text": "Статус ПК"},
        ])
        return {
            "keyboard": keyboard,
            "resize_keyboard": True,
            "one_time_keyboard": False,
        }

    def _build_pc_control_keyboard(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Громкость −", "callback_data": "sys:vol_down"},
                    {"text": "Без звука", "callback_data": "sys:vol_mute"},
                    {"text": "Громкость +", "callback_data": "sys:vol_up"},
                ],
                [
                    {"text": "Скриншот", "callback_data": "sys:screen"},
                    {"text": "Спящий режим", "callback_data": "sys:pc_sleep"},
                ],
                [
                    {"text": "Перезагрузка", "callback_data": "sys:pc_reboot"},
                    {"text": "Выключение", "callback_data": "sys:pc_shutdown"},
                ],
                [
                    {"text": "Отмена выключения", "callback_data": "sys:pc_cancel_shutdown"},
                ],
            ]
        }

    def _build_inline_commands_keyboard(self) -> dict[str, Any]:
        """Инлайн-кнопки под сообщением для быстрого запуска команд."""
        commands = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]
        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for idx, name in enumerate(commands):
            row.append({"text": name, "callback_data": f"run:{idx}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([{"text": "Обновить список", "callback_data": "refresh"}])
        return {"inline_keyboard": rows}

    def _send_message(
        self,
        token: str,
        chat_id: str | int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            requests.post(
                f"{self._api_base(token)}/sendMessage",
                json=payload,
                timeout=10.0,
            )
        except requests.RequestException as exc:
            self._log(f"Telegram sendMessage ошибка: {exc}", "error")

    def _answer_callback(self, token: str, callback_id: str, text: str = "") -> None:
        try:
            requests.post(
                f"{self._api_base(token)}/answerCallbackQuery",
                json={"callback_query_id": callback_id, "text": text},
                timeout=5.0,
            )
        except requests.RequestException:
            pass

    def _execute_via_app_api(self, command_name: str) -> str:
        """Отправляет POST /command локальному приложению Pulse."""
        url = f"{self._local_api_url()}/command"
        payload = {
            "command": command_name,
            "hwid": hwid_mod.get_hwid(),
        }
        try:
            resp = requests.post(url, json=payload, timeout=15.0)
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("ok"):
                return f"Выполнено: {data.get('message', command_name)}"
            err = data.get("error") or data.get("message") or f"HTTP {resp.status_code}"
            return f"Ошибка: {err}"
        except requests.RequestException as exc:
            return f"Нет связи с приложением Pulse ({url}): {exc}"

    def _status_text(self) -> str:
        internet = "да" if net.check_internet() else "нет"
        ping_ms = net.check_ping()
        ping_str = f"{ping_ms:.0f} мс" if ping_ms is not None else "недоступен"
        ssid = net.get_wifi_ssid() or "не подключён"
        pct, plugged = net.get_battery_status()
        if pct is None:
            bat_str = "нет батареи"
        else:
            bat_str = f"{pct}% ({'от сети' if plugged else 'от батареи'})"
        cmds_count = len(self.store.get_commands())
        tel = get_system_telemetry()
        extra_lines: list[str] = []
        if tel.get("cpu") is not None:
            extra_lines.append(f"• CPU: {tel['cpu']:.0f}%")
        if tel.get("ram_pct") is not None:
            used = tel.get("ram_used_gb")
            total = tel.get("ram_total_gb")
            if used is not None and total is not None:
                extra_lines.append(f"• RAM: {tel['ram_pct']:.0f}% ({used:.1f} / {total:.1f} ГБ)")
            else:
                extra_lines.append(f"• RAM: {tel['ram_pct']:.0f}%")
        extra_block = ("\n" + "\n".join(extra_lines)) if extra_lines else ""
        return (
            f"Статус ПК (Pulse):{extra_block}\n"
            f"• Интернет: {internet} (пинг: {ping_str})\n"
            f"• Wi-Fi: {ssid}\n"
            f"• Питание: {bat_str}\n"
            f"• Команд в базе: {cmds_count}"
        )

    def _send_screenshot(self, token: str, chat_id: str | int) -> None:
        ok_img, data_or_err = capture_screenshot_jpeg()
        if not ok_img or not isinstance(data_or_err, (bytes, bytearray)):
            self._send_message(token, chat_id, str(data_or_err))
            return
        try:
            requests.post(
                f"{self._api_base(token)}/sendPhoto",
                data={"chat_id": chat_id, "caption": "Скриншот экрана (Pulse)"},
                files={"photo": ("screen.jpg", bytes(data_or_err), "image/jpeg")},
                timeout=20.0,
            )
        except requests.RequestException as exc:
            self._send_message(token, chat_id, f"Ошибка отправки скриншота: {exc}")

    def _is_allowed_chat(self, chat_id: str | int) -> bool:
        allowed_id = str(self.store.get_settings().get("telegram_chat_id", "")).strip()
        if not allowed_id:
            return True
        return str(chat_id).strip() == allowed_id

    def _handle_update(self, token: str, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            cb = update["callback_query"]
            cb_id = cb.get("id", "")
            msg = cb.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            if chat_id is None or not self._is_allowed_chat(chat_id):
                self._answer_callback(token, cb_id, "Нет доступа")
                return

            data = str(cb.get("data", ""))
            if data.startswith("sys:"):
                sys_key = data.split(":", 1)[1].strip()
                if sys_key == "screen":
                    self._answer_callback(token, cb_id, "Делаю скриншот...")
                    self._send_screenshot(token, chat_id)
                    return
                self._answer_callback(token, cb_id, "Выполняю...")
                result = self._execute_via_app_api(f"__sys__:{sys_key}")
                self._send_message(token, chat_id, result, reply_markup=self._build_pc_control_keyboard())
                return

            if data == "refresh":
                self._answer_callback(token, cb_id, "Список обновлён")
                self._send_message(
                    token,
                    chat_id,
                    "Доступные команды Pulse:",
                    reply_markup=self._build_inline_commands_keyboard(),
                )
                return

            if data.startswith("run:"):
                try:
                    idx = int(data.split(":", 1)[1])
                    commands = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]
                    if 0 <= idx < len(commands):
                        cmd_name = commands[idx]
                        self._answer_callback(token, cb_id, f"Запуск {cmd_name}...")
                        result = self._execute_via_app_api(cmd_name)
                        self._send_message(token, chat_id, result, reply_markup=self._build_reply_keyboard())
                    else:
                        self._answer_callback(token, cb_id, "Команда устарела, обновите список")
                except ValueError:
                    self._answer_callback(token, cb_id, "Некорректная команда")
                return

        message = update.get("message")
        if not message:
            return

        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None or not self._is_allowed_chat(chat_id):
            if chat_id is not None:
                self._send_message(token, chat_id, "Доступ запрещён. Укажите ваш Chat ID в настройках Pulse.")
            return

        text = str(message.get("text", "")).strip()
        if not text:
            return

        lower = text.lower()
        if lower in ("/start", "/help", "/list", "список команд"):
            cmds = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]
            header = "Команды Pulse (нажмите кнопку или введите название):" if cmds else "Список команд пуст. Добавьте команду в приложении Pulse."
            self._send_message(token, chat_id, header, reply_markup=self._build_reply_keyboard())
            if cmds:
                self._send_message(
                    token,
                    chat_id,
                    "Быстрый запуск:",
                    reply_markup=self._build_inline_commands_keyboard(),
                )
            return

        if lower in ("/screen", "/screenshot", "скриншот", "скрин"):
            self._send_screenshot(token, chat_id)
            return

        if lower in ("/pc", "/control", "управление пк"):
            self._send_message(token, chat_id, "Управление ПК:", reply_markup=self._build_pc_control_keyboard())
            return

        if lower in ("/status", "статус пк"):
            self._send_message(token, chat_id, self._status_text(), reply_markup=self._build_reply_keyboard())
            return

        cmd_name = text[4:].strip() if lower.startswith("/run ") else text
        if cmd_name.startswith("/"):
            cmd_name = cmd_name[1:].strip()

        result = self._execute_via_app_api(cmd_name)
        self._send_message(token, chat_id, result, reply_markup=self._build_reply_keyboard())

    def start(self) -> bool:
        token = str(self.store.get_settings().get("telegram_token", "")).strip()
        if not token:
            return False
        if self._thread and self._thread.is_alive():
            return True

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="PulseTelegramBot", daemon=True)
        self._thread.start()
        self._log("Telegram-бот запущен", "success")
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            token = str(self.store.get_settings().get("telegram_token", "")).strip()
            if not token:
                break
            try:
                resp = requests.get(
                    f"{self._api_base(token)}/getUpdates",
                    params={"offset": self._offset, "timeout": 20},
                    timeout=25.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    for upd in data.get("result", []):
                        self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
                        self._handle_update(token, upd)
                elif resp.status_code in (401, 404):
                    self._log("Неверный Telegram Bot Token, бот остановлен", "error")
                    break
                else:
                    time.sleep(3.0)
            except requests.RequestException:
                if not self._stop_event.is_set():
                    time.sleep(3.0)
            except Exception as exc:
                self._log(f"Ошибка Telegram-бота: {exc}", "error")
                time.sleep(3.0)


if __name__ == "__main__":
    store = DataStore()
    bot = PulseTelegramBot(store, log_fn=lambda msg, lvl: print(f"[{lvl}] {msg}"))
    if not bot.start():
        print("Укажите telegram_token в data/settings.json")
    else:
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            bot.stop()
