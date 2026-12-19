"""Локальный HTTP-сервер Flask (порт 5000) для команд и вебхуков."""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from core import CommandExecutor, DataStore, send_render_notification, send_telegram_message
import hwid as hwid_mod


class PulseServer:
    """Обёртка над Flask для фонового запуска и корректной остановки."""

    def __init__(
        self,
        store: DataStore,
        executor: CommandExecutor,
        port: int = 5000,
        on_webhooks_changed: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.executor = executor
        self.port = port
        self.on_webhooks_changed = on_webhooks_changed

        self._app = Flask("PulseServer")
        self._server = None
        self._thread: threading.Thread | None = None
        self._register_routes()

    def _check_hwid(self, payload: dict[str, Any]) -> tuple[bool, str]:
        settings = self.store.get_settings()
        check_url = (settings.get("hwid_check_url") or "").strip()
        if not check_url:
            return True, ""
        client_hwid = payload.get("hwid") or hwid_mod.get_hwid()
        return hwid_mod.verify_hwid_on_server(check_url, client_hwid)

    def _register_routes(self) -> None:
        app = self._app

        @app.route("/command", methods=["POST"])
        def run_command():
            data = request.get_json(silent=True) or {}
            allowed, hwid_msg = self._check_hwid(data)
            if not allowed:
                return jsonify({"ok": False, "error": hwid_msg}), 403

            cmd_name = str(data.get("command", "")).strip()
            if not cmd_name:
                return jsonify({"ok": False, "error": "Поле 'command' обязательно"}), 400

            cmd = self.store.get_command_by_name(cmd_name)
            if not cmd:
                return jsonify({"ok": False, "error": f"Команда '{cmd_name}' не найдена"}), 404

            ok, msg = self.executor.execute_command(cmd)
            return jsonify({"ok": ok, "message": msg}), (200 if ok else 500)

        @app.route("/webhook/create", methods=["POST"])
        def create_webhook():
            data = request.get_json(silent=True) or {}
            name = str(data.get("name", "")).strip()
            url = str(data.get("url", "")).strip()
            if not name:
                return jsonify({"ok": False, "error": "Поле 'name' обязательно"}), 400

            webhook = {
                "name": name,
                "url": url,
                "method": str(data.get("method", "POST")).upper(),
                "headers": data.get("headers") or {},
                "body_template": str(data.get("body_template", "")),
                "command": str(data.get("command", "")).strip(),
            }
            self.store.upsert_webhook(webhook)
            self.executor.log(f"Создан/обновлён вебхук '{name}' через API", "info")
            if self.on_webhooks_changed:
                self.on_webhooks_changed()
            return jsonify({"ok": True, "webhook": webhook}), 201

        @app.route("/webhooks", methods=["GET"])
        def list_webhooks():
            return jsonify({"ok": True, "webhooks": self.store.get_webhooks()}), 200

        @app.route("/webhook/<name>", methods=["DELETE"])
        def remove_webhook(name: str):
            deleted = self.store.delete_webhook(name)
            if not deleted:
                return jsonify({"ok": False, "error": f"Вебхук '{name}' не найден"}), 404
            self.executor.log(f"Удалён вебхук '{name}' через API", "info")
            if self.on_webhooks_changed:
                self.on_webhooks_changed()
            return jsonify({"ok": True, "deleted": name}), 200

        @app.route("/webhook/<name>", methods=["POST"])
        def receive_webhook(name: str):
            payload = request.get_json(silent=True)
            if payload is None:
                payload = {"raw": request.get_data(as_text=True)}

            self.executor.log(f"Входящий вебхук '{name}': {payload}", "info")

            wh = self.store.get_webhook_by_name(name)
            cmd_to_run = ""
            if isinstance(payload, dict) and payload.get("command"):
                cmd_to_run = str(payload["command"]).strip()
            elif wh and wh.get("command"):
                cmd_to_run = str(wh["command"]).strip()

            settings = self.store.get_settings()
            token = settings.get("telegram_token", "")
            chat_id = settings.get("telegram_chat_id", "")
            render_url = settings.get("render_url", "")
            if isinstance(payload, dict) and payload.get("message"):
                tg_text = f"[{name}] {payload['message']}"
            else:
                tg_text = f"[Pulse Webhook: {name}]\n{payload}"

            if token and chat_id:
                threading.Thread(
                    target=send_telegram_message,
                    args=(token, chat_id, tg_text),
                    daemon=True,
                ).start()
            elif render_url:
                local_hwid = hwid_mod.get_hwid()

                def _notify_via_render() -> None:
                    ok_n, msg_n = send_render_notification(render_url, local_hwid, chat_id, tg_text)
                    self.executor.log(msg_n, "success" if ok_n else "error")

                threading.Thread(target=_notify_via_render, daemon=True).start()

            cmd_result = None
            if cmd_to_run:
                ok, msg = self.executor.execute_command(cmd_to_run)
                cmd_result = {"ok": ok, "message": msg}

            return jsonify({"ok": True, "webhook": name, "command_result": cmd_result}), 200

    def start(self) -> tuple[bool, str]:
        if self._thread and self._thread.is_alive():
            return True, f"Сервер уже запущен на порту {self.port}"
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        try:
            self._server = make_server("0.0.0.0", self.port, self._app, threaded=True)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="PulseFlaskServer",
                daemon=True,
            )
            self._thread.start()
            return True, f"API-сервер запущен на порту {self.port}"
        except OSError as exc:
            return False, f"Не удалось запустить сервер на порту {self.port}: {exc}"

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
            self._server = None
