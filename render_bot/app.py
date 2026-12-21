"""24/7 сервер-реле и Telegram-бот для хостинга на Render.

Переменные окружения (Render Environment):
- TELEGRAM_TOKEN: токен Telegram-бота (обязательно)
- ALLOWED_HWIDS: HWID с бессрочным доступом через запятую (опционально)
- SUBSCRIPTION_PRICE_STARS: цена подписки в звёздах Telegram (по умолчанию 100)
- SUBSCRIPTION_DAYS: длительность подписки в днях (по умолчанию 30)
- ADMIN_CHAT_ID: ID администратора (опционально, для команды /grant)
- DATABASE_URL: строка подключения PostgreSQL (Neon / Supabase) для постоянного хранения
- PORT: порт веб-сервера (Render задаёт автоматически)
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import re
import sqlite3
import threading
import time
from typing import Any

from flask import Flask, jsonify, request
import requests

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay_state.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
if USE_POSTGRES:
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
    import psycopg2  # type: ignore
    from psycopg2.extras import RealDictCursor  # type: ignore

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
ALLOWED_HWIDS_RAW = os.environ.get("ALLOWED_HWIDS", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
SUBSCRIPTION_PRICE_STARS = int(os.environ.get("SUBSCRIPTION_PRICE_STARS", "100") or "100")
SUBSCRIPTION_DAYS = int(os.environ.get("SUBSCRIPTION_DAYS", "30") or "30")

_db_lock = threading.RLock()


class _PgConnWrapper:
    """Лёгкая обёртка над psycopg2 с интерфейсом, совместимым с sqlite3.Connection."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        pg_sql = sql.replace("?", "%s")
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(pg_sql, params)
        return cur

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


from contextlib import nullcontext


def _db_ctx() -> Any:
    """Блокировка нужна только для SQLite; PostgreSQL сам потокобезопасен на отдельных соединениях."""
    return nullcontext() if USE_POSTGRES else _db_lock


def _get_conn() -> Any:
    if USE_POSTGRES:
        return _PgConnWrapper(
            psycopg2.connect(DATABASE_URL, connect_timeout=10, options="-c statement_timeout=10000")
        )
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    id_col = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_type = "DOUBLE PRECISION" if USE_POSTGRES else "REAL"
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS bindings (
                    hwid TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    commands_json TEXT NOT NULL DEFAULT '[]',
                    last_seen {real_type} NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS command_queue (
                    id {id_col},
                    hwid TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at {real_type} NOT NULL
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    hwid TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL DEFAULT '',
                    expires_at {real_type} NOT NULL,
                    updated_at {real_type} NOT NULL
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS telemetry (
                    hwid TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL DEFAULT '{{}}',
                    updated_at {real_type} NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS sub_reminders (
                    hwid TEXT PRIMARY KEY,
                    expires_at {real_type} NOT NULL DEFAULT 0,
                    reminded_3d INTEGER NOT NULL DEFAULT 0,
                    reminded_0d INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


_init_db()


def _is_whitelisted_hwid(hwid: str) -> bool:
    if not ALLOWED_HWIDS_RAW:
        return False
    allowed = {item.strip().lower() for item in ALLOWED_HWIDS_RAW.split(",") if item.strip()}
    return hwid.strip().lower() in allowed


def _format_expiry_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")


def _get_subscription_info(hwid: str) -> dict[str, Any]:
    clean = (hwid or "").strip()
    if not clean:
        return {
            "active": False,
            "lifetime": False,
            "expired": False,
            "expires_at": None,
            "days_left": 0,
            "seconds_left": 0,
            "price_stars": SUBSCRIPTION_PRICE_STARS,
            "message": "HWID не указан",
        }

    if _is_whitelisted_hwid(clean):
        return {
            "active": True,
            "lifetime": True,
            "expired": False,
            "expires_at": None,
            "days_left": None,
            "seconds_left": None,
            "price_stars": SUBSCRIPTION_PRICE_STARS,
            "message": "Бессрочная лицензия",
        }

    with _db_ctx():
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT expires_at FROM subscriptions WHERE LOWER(hwid) = LOWER(?)",
                (clean,),
            ).fetchone()
        finally:
            conn.close()

    now = time.time()
    if not row:
        return {
            "active": False,
            "lifetime": False,
            "expired": False,
            "expires_at": None,
            "days_left": 0,
            "seconds_left": 0,
            "price_stars": SUBSCRIPTION_PRICE_STARS,
            "message": f"Нет активной подписки. Оформите доступ в Telegram-боте ({SUBSCRIPTION_PRICE_STARS} ⭐ / {SUBSCRIPTION_DAYS} дн.).",
        }

    expires_at = float(row["expires_at"])
    seconds_left = int(expires_at - now)
    if seconds_left <= 0:
        return {
            "active": False,
            "lifetime": False,
            "expired": True,
            "expires_at": expires_at,
            "days_left": 0,
            "seconds_left": 0,
            "price_stars": SUBSCRIPTION_PRICE_STARS,
            "message": f"Подписка истекла ({_format_expiry_date(expires_at)}). Продлите доступ в боте ({SUBSCRIPTION_PRICE_STARS} ⭐ / {SUBSCRIPTION_DAYS} дн.).",
        }

    days_left = max(1, math.ceil(seconds_left / 86400))
    return {
        "active": True,
        "lifetime": False,
        "expired": False,
        "expires_at": expires_at,
        "days_left": days_left,
        "seconds_left": seconds_left,
        "price_stars": SUBSCRIPTION_PRICE_STARS,
        "message": f"Подписка активна до {_format_expiry_date(expires_at)} (осталось {days_left} дн.)",
    }


def _extend_subscription(hwid: str, chat_id: str, days: int = SUBSCRIPTION_DAYS) -> dict[str, Any]:
    now = time.time()
    clean = hwid.strip().lower()
    with _db_ctx():
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT hwid, expires_at FROM subscriptions WHERE LOWER(hwid) = LOWER(?)",
                (clean,),
            ).fetchone()
            base_ts = now
            target_hwid = clean
            if row:
                target_hwid = row["hwid"]
                base_ts = max(now, float(row["expires_at"]))
            new_expires = base_ts + max(1, days) * 86400
            conn.execute(
                """
                INSERT INTO subscriptions (hwid, chat_id, expires_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(hwid) DO UPDATE SET
                    chat_id = CASE WHEN excluded.chat_id != '' THEN excluded.chat_id ELSE subscriptions.chat_id END,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (target_hwid, str(chat_id or ""), new_expires, now),
            )
            conn.commit()
            print(f"[SUB] Extended {target_hwid} by {days}d (storage={'postgres' if USE_POSTGRES else 'sqlite'})", flush=True)
        finally:
            conn.close()
    return _get_subscription_info(clean)


def _is_hwid_allowed(hwid: str) -> bool:
    return bool(_get_subscription_info(hwid)["active"])


def _upsert_binding(hwid: str, chat_id: str | None = None, commands: list[str] | None = None) -> None:
    clean = (hwid or "").strip().lower()
    if not clean:
        return
    with _db_ctx():
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT hwid, chat_id, commands_json FROM bindings WHERE LOWER(hwid) = LOWER(?)",
                (clean,),
            ).fetchone()
            now = time.time()
            if row:
                new_chat = chat_id if chat_id is not None else row["chat_id"]
                new_cmds = json.dumps(commands, ensure_ascii=False) if commands is not None else row["commands_json"]
                conn.execute(
                    "UPDATE bindings SET chat_id = ?, commands_json = ?, last_seen = ? WHERE hwid = ?",
                    (new_chat, new_cmds, now, row["hwid"]),
                )
            else:
                conn.execute(
                    "INSERT INTO bindings (hwid, chat_id, commands_json, last_seen) VALUES (?, ?, ?, ?)",
                    (clean, chat_id or "", json.dumps(commands or [], ensure_ascii=False), now),
                )
            conn.commit()
        finally:
            conn.close()


def _get_hwid_by_chat(chat_id: str) -> sqlite3.Row | None:
    with _db_ctx():
        conn = _get_conn()
        try:
            return conn.execute(
                "SELECT * FROM bindings WHERE chat_id = ? ORDER BY last_seen DESC LIMIT 1",
                (str(chat_id),),
            ).fetchone()
        finally:
            conn.close()


def _enqueue_command(hwid: str, chat_id: str, command: str) -> int:
    with _db_ctx():
        conn = _get_conn()
        try:
            if USE_POSTGRES:
                row = conn.execute(
                    "INSERT INTO command_queue (hwid, chat_id, command, status, created_at) VALUES (?, ?, ?, 'pending', ?) RETURNING id",
                    (hwid, str(chat_id), command, time.time()),
                ).fetchone()
                conn.commit()
                return int(row["id"])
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
    return jsonify({
        "ok": True,
        "service": "Pulse Render Relay",
        "storage": "postgres" if USE_POSTGRES else "sqlite",
    }), 200


@app.route("/api/hwid/check", methods=["POST"])
def check_hwid():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"allowed": False, "active": False, "message": "HWID не передан"}), 400
    info = _get_subscription_info(hwid)
    info["allowed"] = info["active"]
    return jsonify(info), (200 if info["active"] else 403)


@app.route("/api/subscription", methods=["GET"])
def get_subscription():
    hwid = str(request.args.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "active": False, "message": "HWID обязателен"}), 400
    info = _get_subscription_info(hwid)
    info["ok"] = True
    return jsonify(info), 200


@app.route("/api/sync_commands", methods=["POST"])
def sync_commands():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "error": "HWID обязателен"}), 400
    info = _get_subscription_info(hwid)
    if not info["active"]:
        return jsonify({"ok": False, "error": info["message"], "subscription": info}), 403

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
    return jsonify({"ok": True, "count": len(commands), "subscription": info}), 200


@app.route("/api/poll", methods=["GET"])
def poll_commands():
    hwid = str(request.args.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "error": "HWID обязателен"}), 400
    info = _get_subscription_info(hwid)
    if not info["active"]:
        return jsonify({"ok": False, "error": info["message"], "subscription": info}), 403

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
            return jsonify({"ok": True, "tasks": tasks, "subscription": info}), 200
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


@app.route("/api/telemetry", methods=["POST"])
def update_telemetry():
    data = request.get_json(silent=True) or {}
    hwid = str(data.get("hwid", "")).strip()
    if not hwid:
        return jsonify({"ok": False, "error": "HWID обязателен"}), 400
    if not _is_hwid_allowed(hwid):
        return jsonify({"ok": False, "error": "HWID не авторизован"}), 403
    payload = {
        "cpu": data.get("cpu"),
        "ram_pct": data.get("ram_pct"),
        "ram_used_gb": data.get("ram_used_gb"),
        "ram_total_gb": data.get("ram_total_gb"),
        "battery_pct": data.get("battery_pct"),
        "battery_plugged": data.get("battery_plugged"),
    }
    now = time.time()
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                """
                INSERT INTO telemetry (hwid, data_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(hwid) DO UPDATE SET
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (hwid, json.dumps(payload, ensure_ascii=False), now),
            )
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True}), 200


@app.route("/api/photo", methods=["POST"])
def upload_photo():
    hwid = str(request.form.get("hwid", "")).strip()
    chat_id = str(request.form.get("chat_id", "")).strip()
    caption = str(request.form.get("caption", "")).strip()
    photo = request.files.get("photo")

    if not photo:
        return jsonify({"ok": False, "error": "Файл 'photo' обязателен"}), 400
    if hwid and not _is_hwid_allowed(hwid):
        return jsonify({"ok": False, "error": "HWID не авторизован"}), 403

    if not chat_id and hwid:
        with _db_lock:
            conn = _get_conn()
            try:
                row = conn.execute("SELECT chat_id FROM bindings WHERE LOWER(hwid) = LOWER(?)", (hwid,)).fetchone()
                if row and row["chat_id"]:
                    chat_id = str(row["chat_id"]).strip()
            finally:
                conn.close()

    if not chat_id:
        return jsonify({"ok": False, "error": "Chat ID не найден"}), 404

    if TELEGRAM_TOKEN:
        try:
            requests.post(
                _tg_api("sendPhoto"),
                data={"chat_id": chat_id, "caption": caption},
                files={"photo": (photo.filename or "screen.jpg", photo.read(), photo.mimetype or "image/jpeg")},
                timeout=20.0,
            )
        except requests.RequestException as exc:
            return jsonify({"ok": False, "error": f"Ошибка отправки фото в Telegram: {exc}"}), 502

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


def _tg_send_invoice(chat_id: str | int, hwid: str) -> None:
    if not TELEGRAM_TOKEN:
        return
    payload = {
        "chat_id": chat_id,
        "title": f"Подписка Pulse ({SUBSCRIPTION_DAYS} дн.)",
        "description": f"Доступ к приложению Pulse и Telegram-боту для ПК (HWID: {hwid}) на {SUBSCRIPTION_DAYS} дней.",
        "payload": f"sub:{hwid}:{SUBSCRIPTION_DAYS}",
        "provider_token": "",
        "currency": "XTR",
        "prices": [
            {"label": f"Pulse — {SUBSCRIPTION_DAYS} дней", "amount": SUBSCRIPTION_PRICE_STARS},
        ],
    }
    try:
        requests.post(_tg_api("sendInvoice"), json=payload, timeout=10.0)
    except requests.RequestException:
        pass


def _tg_answer_pre_checkout(query_id: str, ok: bool = True, error_message: str = "") -> None:
    if not TELEGRAM_TOKEN:
        return
    payload: dict[str, Any] = {"pre_checkout_query_id": query_id, "ok": ok}
    if not ok and error_message:
        payload["error_message"] = error_message
    try:
        requests.post(_tg_api("answerPreCheckoutQuery"), json=payload, timeout=5.0)
    except requests.RequestException:
        pass


def _build_buy_kb() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": f"Оплатить / продлить ({SUBSCRIPTION_PRICE_STARS} ⭐)", "callback_data": "buy_sub"}]
        ]
    }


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
    kb.append([{"text": "Список команд"}, {"text": "Управление ПК"}])
    kb.append([{"text": "Статус ПК"}, {"text": "Подписка"}])
    return {"keyboard": kb, "resize_keyboard": True, "one_time_keyboard": False}


def _build_pc_control_kb() -> dict[str, Any]:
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


SYS_ACTION_LABELS = {
    "vol_up": "Громкость +10%",
    "vol_down": "Громкость −10%",
    "vol_mute": "Без звука (Mute)",
    "screen": "Скриншот экрана",
    "pc_sleep": "Спящий режим",
    "pc_reboot": "Перезагрузка ПК",
    "pc_shutdown": "Выключение ПК",
    "pc_cancel_shutdown": "Отмена выключения",
}

SYS_TEXT_ALIASES = {
    "/volup": "vol_up",
    "/voldown": "vol_down",
    "/mute": "vol_mute",
    "/screen": "screen",
    "/screenshot": "screen",
    "/sleep": "pc_sleep",
    "/reboot": "pc_reboot",
    "/shutdown": "pc_shutdown",
    "/cancel": "pc_cancel_shutdown",
    "громкость +": "vol_up",
    "громкость -": "vol_down",
    "без звука": "vol_mute",
    "скриншот": "screen",
    "скрин": "screen",
    "спящий режим": "pc_sleep",
    "перезагрузка": "pc_reboot",
    "выключение": "pc_shutdown",
    "отмена выключения": "pc_cancel_shutdown",
}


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
    # Подтверждение оплаты Telegram Stars
    if "pre_checkout_query" in update:
        pcq = update["pre_checkout_query"]
        _tg_answer_pre_checkout(str(pcq.get("id", "")), ok=True)
        return

    if "callback_query" in update:
        cb = update["callback_query"]
        cb_id = cb.get("id", "")
        chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
        binding = _get_hwid_by_chat(chat_id)
        if not binding:
            _tg_answer_cb(cb_id, "ПК не привязан. Отправьте /bind <HWID>")
            return

        data = str(cb.get("data", ""))
        if data == "buy_sub":
            _tg_answer_cb(cb_id, "Выставляю счёт...")
            _tg_send_invoice(chat_id, binding["hwid"])
            return

        sub_info = _get_subscription_info(binding["hwid"])
        if not sub_info["active"]:
            _tg_answer_cb(cb_id, "Подписка не активна")
            _tg_send(chat_id, sub_info["message"], _build_buy_kb())
            return

        commands = json.loads(binding["commands_json"] or "[]")
        if data.startswith("sys:"):
            sys_key = data.split(":", 1)[1].strip()
            if sys_key in SYS_ACTION_LABELS:
                _enqueue_command(binding["hwid"], chat_id, f"__sys__:{sys_key}")
                label = SYS_ACTION_LABELS[sys_key]
                _tg_answer_cb(cb_id, f"Отправлено: {label}")
                _tg_send(chat_id, f"Команда «{label}» отправлена на ПК...", _build_pc_control_kb())
            else:
                _tg_answer_cb(cb_id, "Неизвестная команда")
            return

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
    if not chat_id:
        return

    # Успешная оплата Telegram Stars
    if msg.get("successful_payment"):
        sp = msg["successful_payment"]
        payload = str(sp.get("invoice_payload", ""))
        parts = payload.split(":")
        if len(parts) >= 3 and parts[0] == "sub":
            target_hwid = parts[1]
            try:
                days = int(parts[2])
            except ValueError:
                days = SUBSCRIPTION_DAYS
            info = _extend_subscription(target_hwid, chat_id, days=days)
            _tg_send(
                chat_id,
                f"Оплата получена. {info['message']}.\nТеперь Pulse на вашем ПК активен.",
                _build_reply_kb(json.loads((_get_hwid_by_chat(chat_id) or {"commands_json": "[]"})["commands_json"] or "[]")),
            )
        return

    text = str(msg.get("text", "")).strip()
    if not text:
        return

    lower = text.lower()

    # Админ-команда ручной выдачи: /grant <HWID> <days>
    if lower.startswith("/grant"):
        if not ADMIN_CHAT_ID or chat_id != ADMIN_CHAT_ID:
            _tg_send(chat_id, f"Команда /grant доступна только администратору (ваш Chat ID: {chat_id}).")
            return
        cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text).replace("\u00a0", " ")
        # Убираем /grant или /grant@BotName
        body = re.sub(r"^/grant(?:@\w+)?\s*", "", cleaned, flags=re.IGNORECASE).strip()
        # Ищем полный UUID даже если после дефиса случайно попал пробел или перенос строки
        uuid_match = re.search(
            r"([0-9a-fA-F]{8})\s*-\s*([0-9a-fA-F]{4})\s*-\s*([0-9a-fA-F]{4})\s*-\s*([0-9a-fA-F]{4})\s*-\s*([0-9a-fA-F]{12})",
            body,
        )
        target_hwid = ""
        days: int | None = None
        if uuid_match:
            target_hwid = "-".join(uuid_match.groups()).lower()
            rest = (body[:uuid_match.start()] + " " + body[uuid_match.end():]).strip()
            m_days = re.search(r"\b(\d+)\s*(?:[dд]|дн|дней|день|дня)?\b", rest, re.IGNORECASE)
            if m_days:
                days = int(m_days.group(1))
        else:
            tokens = body.split()
            for tok in tokens:
                if days is None and re.fullmatch(r"\d+(?:[dд]|дн|дней|день|дня)?", tok, re.IGNORECASE):
                    m_num = re.match(r"(\d+)", tok)
                    if m_num:
                        days = int(m_num.group(1))
                        continue
                if not target_hwid:
                    target_hwid = tok.strip("<>\"'`,;")

        if not target_hwid or days is None or days <= 0:
            _tg_send(
                chat_id,
                f"Формат: /grant <HWID> <дней>\n"
                f"Пример: /grant c755eb14-5fc7-4522-8011-b3044de90e2b 30\n"
                f"Получено: {cleaned!r}",
            )
            return
        if target_hwid.endswith("-") or (len(target_hwid) < 36 and re.fullmatch(r"[0-9a-fA-F-]+", target_hwid)):
            _tg_send(
                chat_id,
                f"Похоже, HWID обрезан: {target_hwid!r}\n"
                f"Получено: {cleaned!r}",
            )
            return
        info = _extend_subscription(target_hwid, "", days=days)
        if not info.get("active"):
            _tg_send(chat_id, f"Ошибка сохранения подписки для {target_hwid}: {info['message']}")
        else:
            _tg_send(chat_id, f"Выдано для {target_hwid}: {info['message']}")
        return

    if lower.startswith("/bind "):
        target_hwid = text.split(" ", 1)[1].strip()
        if not target_hwid:
            _tg_send(chat_id, "Укажите HWID: /bind ВАШ_HWID")
            return
        _upsert_binding(target_hwid, chat_id=chat_id)
        sub_info = _get_subscription_info(target_hwid)
        if sub_info["active"]:
            _tg_send(
                chat_id,
                f"ПК ({target_hwid}) привязан.\n{sub_info['message']}\nВаш Chat ID: {chat_id}",
            )
        else:
            _tg_send(
                chat_id,
                f"ПК ({target_hwid}) привязан.\n{sub_info['message']}\nВаш Chat ID: {chat_id}",
                _build_buy_kb(),
            )
        return

    binding = _get_hwid_by_chat(chat_id)
    if not binding:
        _tg_send(
            chat_id,
            f"Ваш ПК ещё не привязан.\n"
            f"Отправьте: /bind ВАШ_HWID (скопируйте его в Pulse → Настройки).\n"
            f"Ваш Chat ID: {chat_id}",
        )
        return

    sub_info = _get_subscription_info(binding["hwid"])
    commands = json.loads(binding["commands_json"] or "[]")

    if lower in ("/buy", "/pay", "/sub", "подписка"):
        _tg_send(chat_id, sub_info["message"], _build_buy_kb())
        if not sub_info["lifetime"]:
            _tg_send_invoice(chat_id, binding["hwid"])
        return

    if not sub_info["active"]:
        _tg_send(chat_id, sub_info["message"], _build_buy_kb())
        return

    if lower in ("/start", "/help", "/list", "список команд"):
        if not commands:
            _tg_send(chat_id, f"{sub_info['message']}\nКоманды пока не синхронизированы. Запустите Pulse на ПК.", _build_reply_kb([]))
        else:
            _tg_send(chat_id, f"Меню Pulse ({sub_info['message']}):", _build_reply_kb(commands))
            _tg_send(chat_id, "Быстрый запуск:", _build_inline_kb(commands))
        return

    if lower in ("/pc", "/control", "управление пк"):
        _tg_send(chat_id, "Управление ПК:", _build_pc_control_kb())
        return

    if lower in SYS_TEXT_ALIASES:
        sys_key = SYS_TEXT_ALIASES[lower]
        _enqueue_command(binding["hwid"], chat_id, f"__sys__:{sys_key}")
        _tg_send(chat_id, f"Команда «{SYS_ACTION_LABELS[sys_key]}» отправлена на ПК...", _build_pc_control_kb())
        return

    if lower in ("/status", "статус пк"):
        age = time.time() - float(binding["last_seen"] or 0)
        online = "онлайн" if age < 20 else f"не в сети ({int(age)} с назад)"
        tel_lines: list[str] = []
        with _db_lock:
            conn = _get_conn()
            try:
                t_row = conn.execute(
                    "SELECT data_json, updated_at FROM telemetry WHERE LOWER(hwid) = LOWER(?)",
                    (binding["hwid"],),
                ).fetchone()
            finally:
                conn.close()
        if t_row:
            try:
                td = json.loads(t_row["data_json"] or "{}")
                if td.get("cpu") is not None:
                    tel_lines.append(f"CPU: {td['cpu']:.0f}%")
                if td.get("ram_pct") is not None:
                    used = td.get("ram_used_gb")
                    total = td.get("ram_total_gb")
                    if used is not None and total is not None:
                        tel_lines.append(f"RAM: {td['ram_pct']:.0f}% ({used:.1f} / {total:.1f} ГБ)")
                    else:
                        tel_lines.append(f"RAM: {td['ram_pct']:.0f}%")
                if td.get("battery_pct") is not None:
                    plug = "от сети" if td.get("battery_plugged") else "от батареи"
                    tel_lines.append(f"Батарея: {td['battery_pct']}% ({plug})")
            except (ValueError, TypeError):
                pass
        extra = ("\n" + "\n".join(tel_lines)) if tel_lines else ""
        _tg_send(
            chat_id,
            f"ПК: {online}{extra}\nHWID: {binding['hwid']}\n{sub_info['message']}\nКоманд: {len(commands)}",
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
        except Exception as exc:
            print(f"[BOT ERROR] {exc}", flush=True)
            time.sleep(3.0)


def _check_subscription_reminders() -> None:
    """Отправляет уведомление в Telegram за 3 дня до окончания и при истечении подписки."""
    if not TELEGRAM_TOKEN:
        return
    now = time.time()
    with _db_lock:
        conn = _get_conn()
        try:
            subs = conn.execute(
                """
                SELECT s.hwid, s.expires_at, COALESCE(NULLIF(s.chat_id, ''), b.chat_id) AS target_chat
                FROM subscriptions s
                LEFT JOIN bindings b ON LOWER(b.hwid) = LOWER(s.hwid)
                """
            ).fetchall()
            for row in subs:
                hwid = row["hwid"]
                expires_at = float(row["expires_at"])
                target_chat = str(row["target_chat"] or "").strip()
                if not target_chat or _is_whitelisted_hwid(hwid):
                    continue

                rem = conn.execute(
                    "SELECT expires_at, reminded_3d, reminded_0d FROM sub_reminders WHERE LOWER(hwid) = LOWER(?)",
                    (hwid,),
                ).fetchone()
                if rem and abs(float(rem["expires_at"]) - expires_at) < 60:
                    r3, r0 = int(rem["reminded_3d"]), int(rem["reminded_0d"])
                else:
                    r3, r0 = 0, 0

                left = expires_at - now
                changed = False
                if left <= 0 and not r0:
                    _tg_send(
                        target_chat,
                        f"Подписка Pulse истекла ({_format_expiry_date(expires_at)}).\n"
                        f"Продлите доступ, чтобы снова управлять ПК ({SUBSCRIPTION_PRICE_STARS} ⭐ / {SUBSCRIPTION_DAYS} дн.).",
                        _build_buy_kb(),
                    )
                    r0 = 1
                    r3 = 1
                    changed = True
                elif 0 < left <= 3 * 86400 and not r3:
                    days_left = max(1, math.ceil(left / 86400))
                    _tg_send(
                        target_chat,
                        f"Подписка Pulse заканчивается через {days_left} дн. ({_format_expiry_date(expires_at)}).\n"
                        f"Вы можете продлить её заранее — дни сложатся.",
                        _build_buy_kb(),
                    )
                    r3 = 1
                    changed = True

                if changed:
                    conn.execute(
                        """
                        INSERT INTO sub_reminders (hwid, expires_at, reminded_3d, reminded_0d)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(hwid) DO UPDATE SET
                            expires_at = excluded.expires_at,
                            reminded_3d = excluded.reminded_3d,
                            reminded_0d = excluded.reminded_0d
                        """,
                        (hwid, expires_at, r3, r0),
                    )
            conn.commit()
        finally:
            conn.close()


def _reminder_loop() -> None:
    while True:
        try:
            _check_subscription_reminders()
        except Exception:
            pass
        time.sleep(1800.0)


def start_bot_thread() -> None:
    if TELEGRAM_TOKEN:
        t = threading.Thread(target=_bot_poll_loop, name="RenderTelegramBot", daemon=True)
        t.start()
        r = threading.Thread(target=_reminder_loop, name="RenderSubReminders", daemon=True)
        r.start()


start_bot_thread()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
