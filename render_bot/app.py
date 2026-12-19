"""24/7 сервер-реле и Telegram-бот для хостинга на Render.

Переменные окружения (Render Environment):
- TELEGRAM_TOKEN: токен Telegram-бота (обязательно)
- ALLOWED_HWIDS: список разрешённых HWID через запятую (опционально; если пусто — пускает всех)
- ADMIN_CHAT_ID: ID администратора (опционально)
- PORT: порт веб-сервера (Render задаёт автоматически)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any

from flask import Flask, jsonify, request
import requests

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay_state.db")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
ALLOWED_HWIDS_RAW = os.environ.get("ALLOWED_HWIDS", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()

_db_lock = threading.RLock()


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bindings (
                    hwid TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    commands_json TEXT NOT NULL DEFAULT '[]',
                    last_seen REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS command_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hwid TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


_init_db()


def _is_hwid_allowed(hwid: str) -> bool:
    if not ALLOWED_HWIDS_RAW:
        return True
    allowed = {item.strip().lower() for item in ALLOWED_HWIDS_RAW.split(",") if item.strip()}
    return hwid.strip().lower() in allowed


def _upsert_binding(hwid: str, chat_id: str | None = None, commands: list[str] | None = None) -> None:
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute("SELECT chat_id, commands_json FROM bindings WHERE hwid = ?", (hwid,)).fetchone()
            now = time.time()
            if row:
                new_chat = chat_id if chat_id is not None else row["chat_id"]
                new_cmds = json.dumps(commands, ensure_ascii=False) if commands is not None else row["commands_json"]
                conn.execute(
                    "UPDATE bindings SET chat_id = ?, commands_json = ?, last_seen = ? WHERE hwid = ?",
                    (new_chat, new_cmds, now, hwid),
                )
            else:
                conn.execute(
                    "INSERT INTO bindings (hwid, chat_id, commands_json, last_seen) VALUES (?, ?, ?, ?)",
                    (hwid, chat_id or "", json.dumps(commands or [], ensure_ascii=False), now),
                )
            conn.commit()
        finally:
            conn.close()


def _get_hwid_by_chat(chat_id: str) -> sqlite3.Row | None:
    with _db_lock:
        conn = _get_conn()
        try:
            return conn.execute(
                "SELECT * FROM bindings WHERE chat_id = ? ORDER BY last_seen DESC LIMIT 1",
                (str(chat_id),),
            ).fetchone()
        finally:
            conn.close()


def _enqueue_command(hwid: str, chat_id: str, command: str) -> int:
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO command_queue (hwid, chat_id, command, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                (hwid, str(chat_id), command, time.time()),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


# --- Flask API ---
app = Flask("PulseRenderRelay")


@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "Pulse Render Relay"}), 200


@app.route("/api/hwid/check", methods=["POST"])
def check_hwid():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"allowed": False, "message": "HWID не передан"}), 400
    allowed = _is_hwid_allowed(hwid)
    return jsonify({
        "allowed": allowed,
        "message": "Лицензия активна" if allowed else "HWID не найден в списке лицензий",
    }), (200 if allowed else 403)


@app.route("/api/sync_commands", methods=["POST"])
def sync_commands():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "error": "HWID обязателен"}), 400
    if not _is_hwid_allowed(hwid):
        return jsonify({"ok": False, "error": "HWID не авторизован"}), 403

    chat_id = data.get("chat_id")
    commands = data.get("commands")
    if not isinstance(commands, list):
        commands = []
    commands = [str(c) for c in commands if str(c).strip()]

    _upsert_binding(
        hwid,
        chat_id=str(chat_id).strip() if chat_id else None,
        commands=commands,
    )
    return jsonify({"ok": True, "count": len(commands)}), 200


@app.route("/api/poll", methods=["GET"])
def poll_commands():
    hwid = str(request.args.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "error": "HWID обязателен"}), 400
    if not _is_hwid_allowed(hwid):
        return jsonify({"ok": False, "error": "HWID не авторизован"}), 403

    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute("UPDATE bindings SET last_seen = ? WHERE hwid = ?", (time.time(), hwid))
            rows = conn.execute(
                "SELECT id, chat_id, command FROM command_queue WHERE hwid = ? AND status = 'pending' ORDER BY id ASC LIMIT 10",
                (hwid,),
            ).fetchall()
            tasks = [{"id": r["id"], "chat_id": r["chat_id"], "command": r["command"]} for r in rows]
            if tasks:
                ids = ",".join(str(t["id"]) for t in tasks)
                conn.execute(f"UPDATE command_queue SET status = 'dispatched' WHERE id IN ({ids})")
            conn.commit()
            return jsonify({"ok": True, "tasks": tasks}), 200
        finally:
            conn.close()


@app.route("/api/result", methods=["POST"])
def report_result():
    data = request.get_json(silent=True) or {}
    task_id = data.get("id")
    chat_id = str(data.get("chat_id", "")).strip()
    message = str(data.get("message", "")).strip()
    ok = bool(data.get("ok", True))

    if task_id is not None:
        with _db_lock:
            conn = _get_conn()
            try:
                conn.execute(
                    "UPDATE command_queue SET status = ? WHERE id = ?",
                    ("done" if ok else "error", int(task_id)),
                )
                conn.commit()
            finally:
                conn.close()

    if chat_id and TELEGRAM_TOKEN and message:
        prefix = "Выполнено" if ok else "Ошибка"
        _tg_send(chat_id, f"{prefix}: {message}")

    return jsonify({"ok": True}), 200


@app.route("/api/notify", methods=["POST"])
def notify():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    chat_id = str(data.get("chat_id", "")).strip()
    text = str(data.get("text", "")).strip()

    if not text:
        return jsonify({"ok": False, "error": "Поле 'text' обязательно"}), 400
    if hwid and not _is_hwid_allowed(hwid):
        return jsonify({"ok": False, "error": "HWID не авторизован"}), 403

    if not chat_id and hwid:
        with _db_lock:
            conn = _get_conn()
            try:
                row = conn.execute("SELECT chat_id FROM bindings WHERE hwid = ?", (hwid,)).fetchone()
                if row and row["chat_id"]:
                    chat_id = str(row["chat_id"]).strip()
            finally:
                conn.close()

    if not chat_id:
        return jsonify({"ok": False, "error": "Chat ID не найден. Выполните /bind <HWID> в боте."}), 404

    if TELEGRAM_TOKEN:
        _tg_send(chat_id, text)
    return jsonify({"ok": True}), 200


# --- Telegram Bot (24/7 на Render) ---
def _tg_api(method: str) -> str:
    return f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"


def _tg_send(chat_id: str | int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    if not TELEGRAM_TOKEN:
        return
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    try:
        requests.post(_tg_api("sendMessage"), json=payload, timeout=10.0)
    except requests.RequestException:
        pass


def _tg_answer_cb(cb_id: str, text: str = "") -> None:
    if not TELEGRAM_TOKEN:
        return
    try:
        requests.post(_tg_api("answerCallbackQuery"), json={"callback_query_id": cb_id, "text": text}, timeout=5.0)
    except requests.RequestException:
        pass


def _build_reply_kb(commands: list[str]) -> dict[str, Any]:
    kb: list[list[dict[str, str]]] = []
    row: list[dict[str, str]] = []
    for name in commands:
        row.append({"text": name})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([{"text": "Список команд"}, {"text": "Статус ПК"}])
    return {"keyboard": kb, "resize_keyboard": True, "one_time_keyboard": False}


def _build_inline_kb(commands: list[str]) -> dict[str, Any]:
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


def _handle_tg_update(update: dict[str, Any]) -> None:
    if "callback_query" in update:
        cb = update["callback_query"]
        cb_id = cb.get("id", "")
        chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
        binding = _get_hwid_by_chat(chat_id)
        if not binding:
            _tg_answer_cb(cb_id, "ПК не привязан. Отправьте /bind <HWID>")
            return

        commands = json.loads(binding["commands_json"] or "[]")
        data = str(cb.get("data", ""))
        if data == "refresh":
            _tg_answer_cb(cb_id, "Список обновлён")
            _tg_send(chat_id, "Команды Pulse:", _build_inline_kb(commands))
            return

        if data.startswith("run:"):
            try:
                idx = int(data.split(":", 1)[1])
                if 0 <= idx < len(commands):
                    cmd_name = commands[idx]
                    _enqueue_command(binding["hwid"], chat_id, cmd_name)
                    _tg_answer_cb(cb_id, f"Отправлено: {cmd_name}")
                    _tg_send(chat_id, f"Команда «{cmd_name}» отправлена на ПК...", _build_reply_kb(commands))
                else:
                    _tg_answer_cb(cb_id, "Команда устарела, обновите список")
            except ValueError:
                _tg_answer_cb(cb_id, "Ошибка команды")
        return

    msg = update.get("message")
    if not msg:
        return
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    text = str(msg.get("text", "")).strip()
    if not chat_id or not text:
        return

    lower = text.lower()
    if lower.startswith("/bind "):
        target_hwid = text.split(" ", 1)[1].strip()
        if not target_hwid:
            _tg_send(chat_id, "Укажите HWID: /bind ВАШ_HWID")
            return
        if not _is_hwid_allowed(target_hwid):
            _tg_send(chat_id, "Этот HWID не активирован.")
            return
        _upsert_binding(target_hwid, chat_id=chat_id)
        _tg_send(
            chat_id,
            f"ПК ({target_hwid}) привязан. Запустите Pulse на ПК для синхронизации кнопок.\nВаш Chat ID: {chat_id}",
        )
        return

    binding = _get_hwid_by_chat(chat_id)
    if not binding:
        _tg_send(
            chat_id,
            f"Ваш ПК ещё не привязан.\n"
            f"Укажите Chat ID `{chat_id}` в настройках Pulse на ПК\n"
            f"или отправьте: /bind ВАШ_HWID",
        )
        return

    commands = json.loads(binding["commands_json"] or "[]")

    if lower in ("/start", "/help", "/list", "список команд"):
        if not commands:
            _tg_send(chat_id, "Команды пока не синхронизированы. Запустите Pulse на ПК.", _build_reply_kb([]))
        else:
            _tg_send(chat_id, "Меню Pulse обновлено:", _build_reply_kb(commands))
            _tg_send(chat_id, "Быстрый запуск:", _build_inline_kb(commands))
        return

    if lower in ("/status", "статус пк"):
        age = time.time() - float(binding["last_seen"] or 0)
        online = "онлайн" if age < 15 else f"не в сети ({int(age)} с назад)"
        _tg_send(
            chat_id,
            f"ПК: {online}\nHWID: {binding['hwid']}\nКоманд: {len(commands)}",
            _build_reply_kb(commands),
        )
        return

    cmd_name = text[4:].strip() if lower.startswith("/run ") else text
    if cmd_name.startswith("/"):
        cmd_name = cmd_name[1:].strip()

    _enqueue_command(binding["hwid"], chat_id, cmd_name)
    _tg_send(chat_id, f"Команда «{cmd_name}» поставлена в очередь для ПК...", _build_reply_kb(commands))


def _bot_poll_loop() -> None:
    offset = 0
    while True:
        if not TELEGRAM_TOKEN:
            time.sleep(10.0)
            continue
        try:
            resp = requests.get(
                _tg_api("getUpdates"),
                params={"offset": offset, "timeout": 20},
                timeout=25.0,
            )
            if resp.status_code == 200:
                for upd in resp.json().get("result", []):
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    _handle_tg_update(upd)
            else:
                time.sleep(3.0)
        except requests.RequestException:
            time.sleep(3.0)
        except Exception:
            time.sleep(3.0)


def start_bot_thread() -> None:
    if TELEGRAM_TOKEN:
        t = threading.Thread(target=_bot_poll_loop, name="RenderTelegramBot", daemon=True)
        t.start()


start_bot_thread()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
