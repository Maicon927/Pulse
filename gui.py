"""Графический интерфейс Pulse (Tkinter) с поддержкой тем, вкладок и редактора команд."""

from __future__ import annotations

from datetime import datetime
import json
import os
import threading
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Any, Callable

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except ImportError:
    pystray = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    HAS_TRAY = False

import autostart
from core import (
    CommandExecutor,
    DataStore,
    detect_app_type,
    extract_variables,
    launch_target,
)
import hwid as hwid_mod
from monitor import TRIGGER_TREE, TriggerMonitor
from server import PulseServer
from telegram_bot import PulseTelegramBot
from cloud_client import CloudRelayClient
from hotkeys import HotkeyManager

THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#1E1E1E",
        "panel": "#252526",
        "fg": "#D4D4D4",
        "accent": "#4EC9B0",
        "accent_hover": "#62D5BD",
        "accent_fg": "#111111",
        "error": "#F44747",
        "success": "#6A9955",
        "border": "#3C3C3C",
        "input_bg": "#2D2D2D",
        "select_bg": "#264F78",
        "muted": "#8E8E8E",
        "hover": "#323234",
        "row_alt": "#262628",
    },
    "light": {
        "bg": "#FFFFFF",
        "panel": "#F3F3F3",
        "fg": "#1E1E1E",
        "accent": "#007ACC",
        "accent_hover": "#1A8AD4",
        "accent_fg": "#FFFFFF",
        "error": "#D32F2F",
        "success": "#388E3C",
        "border": "#CCCCCC",
        "input_bg": "#FFFFFF",
        "select_bg": "#CCE8FF",
        "muted": "#666666",
        "hover": "#E6E6E6",
        "row_alt": "#F8F8F8",
    },
}

ACTION_TYPE_TO_LABEL = {
    "app": "Приложение из списка",
    "url": "Сайт (URL)",
    "script": "Скрипт",
    "webhook": "Вебхук",
    "delay": "Задержка (сек)",
}
LABEL_TO_ACTION_TYPE = {v: k for k, v in ACTION_TYPE_TO_LABEL.items()}

FONT_UI = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 10, "bold")
FONT_TITLE = ("Segoe UI", 14, "bold")
FONT_MONO = ("Consolas", 9)


def _rounded_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> list[float]:
    """Возвращает координаты вершин скруглённого прямоугольника для Canvas.create_polygon."""
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    return [
        x1 + r, y1,
        x1 + r, y1,
        x2 - r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1 + r,
        x1, y1,
    ]


class RoundedButton(tk.Canvas):
    """Современная скруглённая кнопка на Canvas с hover-эффектом и поддержкой тем."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], Any],
        accent: bool = False,
        radius: int | None = None,
        padx: int = 16,
        pady: int = 7,
        on_panel: bool = False,
    ) -> None:
        self._pulse_rounded_button = True
        self._pulse_accent = accent
        self._pulse_panel = on_panel
        self._text = text
        self._command = command
        self._radius = radius if radius is not None else (9 if accent else 7)
        self._padx = padx
        self._pady = pady
        self._font = tkfont.Font(family="Segoe UI", size=10, weight="bold" if accent else "normal")
        self._theme = THEMES["dark"]
        self._hovered = False
        self._pressed = False

        w, h = self._calc_size()
        super().__init__(
            parent,
            width=w,
            height=h,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def _calc_size(self) -> tuple[int, int]:
        tw = self._font.measure(self._text) if self._text else 24
        th = self._font.metrics("linespace")
        return max(44, tw + self._padx * 2), max(28, th + self._pady * 2)

    def _draw(self) -> None:
        t = self._theme
        outer_bg = t["panel"] if self._pulse_panel else t["bg"]
        super().configure(bg=outer_bg)
        self.delete("all")

        w = max(self.winfo_width(), int(self["width"]))
        h = max(self.winfo_height(), int(self["height"]))

        if self._pulse_accent:
            fill = t["accent_hover"] if self._hovered else t["accent"]
            outline = fill
            fg = t["accent_fg"]
        else:
            fill = t["select_bg"] if self._pressed else (t["hover"] if self._hovered else t["panel"])
            outline = t["accent"] if self._hovered else t["border"]
            fg = t["fg"]

        if self._pressed and self._pulse_accent:
            fill = t["accent"]

        pts = _rounded_rect_points(1, 1, w - 1, h - 1, self._radius)
        self.create_polygon(pts, smooth=True, fill=fill, outline=outline, width=1)
        y_offset = 1 if self._pressed else 0
        self.create_text(w / 2, h / 2 + y_offset, text=self._text, fill=fg, font=self._font)

    def apply_theme(self, theme: dict[str, str]) -> None:
        self._theme = theme
        self._draw()

    def set_text(self, text: str) -> None:
        self._text = text
        w, h = self._calc_size()
        super().configure(width=w, height=h)
        self._draw()

    def configure(self, cnf: Any = None, **kw: Any) -> Any:  # type: ignore[override]
        if "text" in kw:
            self.set_text(str(kw.pop("text")))
        if "command" in kw:
            self._command = kw.pop("command")
        if cnf or kw:
            return super().configure(cnf, **kw)
        return None

    config = configure

    def _on_enter(self, _event: tk.Event) -> None:
        self._hovered = True
        self._draw()

    def _on_leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self._pressed = False
        self._draw()

    def _on_press(self, _event: tk.Event) -> None:
        self._pressed = True
        self._draw()

    def _on_release(self, event: tk.Event) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._draw()
        if was_pressed and 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height():
            if self._command:
                self._command()


class RoundedCard(tk.Canvas):
    """Контейнер со скруглёнными углами и тонкой границей для панелей, таблиц и логов."""

    def __init__(
        self,
        parent: tk.Misc,
        radius: int = 10,
        pad: int = 10,
        fill_key: str = "panel",
        outer_key: str = "bg",
        height: int | None = None,
    ) -> None:
        super().__init__(parent, bd=0, highlightthickness=0, height=height if height is not None else 40)
        self._pulse_rounded_card = True
        self._radius = radius
        self._pad = pad
        self._fill_key = fill_key
        self._outer_key = outer_key
        self._fixed_height = height
        self._theme = THEMES["dark"]
        self._border_override: str | None = None

        self.inner = tk.Frame(self, bd=0, highlightthickness=0)
        self.inner._pulse_panel = fill_key == "panel"  # type: ignore[attr-defined]
        self.inner._pulse_input = fill_key == "input_bg"  # type: ignore[attr-defined]
        self._win_id = self.create_window(pad, pad, window=self.inner, anchor="nw")

        self.bind("<Configure>", self._on_resize)
        self.inner.bind("<Configure>", self._sync_height_from_inner)

    def _sync_height_from_inner(self, _event: tk.Event | None = None) -> None:
        if self._fixed_height is not None:
            return
        req_h = self.inner.winfo_reqheight() + self._pad * 2
        if req_h > 0 and abs(self.winfo_reqheight() - req_h) > 1:
            super().configure(height=req_h)

    def _on_resize(self, event: tk.Event) -> None:
        w = max(2, event.width - self._pad * 2)
        h = max(2, event.height - self._pad * 2)
        self.coords(self._win_id, self._pad, self._pad)
        self.itemconfigure(self._win_id, width=w, height=h)
        self._draw()

    def _draw(self) -> None:
        t = self._theme
        outer_bg = t.get(self._outer_key, t["bg"])
        fill = t.get(self._fill_key, t["panel"])
        outline = self._border_override or t["border"]
        super().configure(bg=outer_bg)
        self.inner.configure(bg=fill)
        self.delete("bg_shape")
        w = max(self.winfo_width(), 4)
        h = max(self.winfo_height(), 4)
        pts = _rounded_rect_points(1, 1, w - 1, h - 1, self._radius)
        shape = self.create_polygon(pts, smooth=True, fill=fill, outline=outline, width=1, tags="bg_shape")
        self.tag_lower(shape)

    def set_border_color(self, color: str | None) -> None:
        self._border_override = color
        self._draw()

    def apply_theme(self, theme: dict[str, str]) -> None:
        self._theme = theme
        self._draw()


def _create_tray_pil_image(accent_color: str = "#4EC9B0", bg_color: str = "#1E1E1E"):
    """Создаёт 64x64 PIL-иконку со скруглённым фоном и линией пульса для системного трея."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([2, 2, 62, 62], radius=14, fill=bg_color, outline="#3C3C3C", width=2)
    points = [
        (8, 32), (18, 32), (24, 18), (30, 48),
        (38, 12), (44, 40), (50, 32), (56, 32),
    ]
    draw.line(points, fill=accent_color, width=5, joint="curve")
    return img


def _create_pulse_icon(accent_color: str = "#4EC9B0", bg_color: str = "#1E1E1E") -> tk.PhotoImage:
    """Создаёт минималистичную иконку 32x32 с линией пульса."""
    img = tk.PhotoImage(width=32, height=32)
    img.put(bg_color, to=(0, 0, 32, 32))
    # Рамка по краям
    img.put("#3C3C3C", to=(0, 0, 32, 1))
    img.put("#3C3C3C", to=(0, 31, 32, 32))
    img.put("#3C3C3C", to=(0, 0, 1, 32))
    img.put("#3C3C3C", to=(31, 0, 32, 32))

    # Точки ломаной линии пульса
    points = [
        (3, 16), (8, 16), (11, 10), (14, 24),
        (18, 6), (21, 20), (24, 16), (29, 16),
    ]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        steps = max(abs(x2 - x1), abs(y2 - y1), 1)
        for s in range(steps + 1):
            x = round(x1 + (x2 - x1) * s / steps)
            y = round(y1 + (y2 - y1) * s / steps)
            img.put(accent_color, to=(x, y, min(31, x + 2), min(31, y + 2)))
    return img


def _configure_ttk_styles(style: ttk.Style, t: dict[str, str]) -> None:
    """Настраивает ttk.Style под выбранную палитру."""
    style.theme_use("clam")

    style.configure(".", background=t["bg"], foreground=t["fg"], font=FONT_UI, bordercolor=t["border"])
    style.configure("TFrame", background=t["bg"])
    style.configure("Panel.TFrame", background=t["panel"])
    style.configure("TLabel", background=t["bg"], foreground=t["fg"], font=FONT_UI)
    style.configure("Panel.TLabel", background=t["panel"], foreground=t["fg"], font=FONT_UI)
    style.configure("Muted.TLabel", background=t["panel"], foreground=t["muted"], font=("Segoe UI", 9))

    style.configure("TNotebook", background=t["bg"], borderwidth=0, tabmargins=[4, 4, 4, 0])
    style.configure(
        "TNotebook.Tab",
        background=t["panel"],
        foreground=t["muted"],
        padding=[18, 8],
        borderwidth=0,
        font=FONT_BOLD,
        focuscolor=t["bg"],
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", t["bg"]), ("active", t["hover"])],
        foreground=[("selected", t["accent"]), ("active", t["fg"])],
    )

    style.configure(
        "Treeview",
        background=t["input_bg"],
        foreground=t["fg"],
        fieldbackground=t["input_bg"],
        borderwidth=0,
        relief="flat",
        rowheight=32,
        font=FONT_UI,
    )
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.configure(
        "Treeview.Heading",
        background=t["panel"],
        foreground=t["muted"],
        bordercolor=t["border"],
        borderwidth=0,
        padding=[8, 7],
        font=FONT_BOLD,
        relief="flat",
    )
    style.map(
        "Treeview.Heading",
        background=[("active", t["hover"])],
        foreground=[("active", t["fg"])],
    )
    style.map(
        "Treeview",
        background=[("selected", t["select_bg"])],
        foreground=[("selected", t["fg"])],
    )

    style.configure(
        "TCombobox",
        fieldbackground=t["input_bg"],
        background=t["panel"],
        foreground=t["fg"],
        arrowcolor=t["fg"],
        bordercolor=t["border"],
        padding=[6, 4],
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", t["input_bg"])],
        selectbackground=[("readonly", t["select_bg"])],
        selectforeground=[("readonly", t["fg"])],
    )

    style.configure(
        "Vertical.TScrollbar",
        background=t["panel"],
        troughcolor=t["input_bg"],
        bordercolor=t["input_bg"],
        arrowcolor=t["muted"],
        relief="flat",
        width=10,
    )
    style.map(
        "Vertical.TScrollbar",
        background=[("active", t["hover"])],
    )
    style.configure(
        "TRadiobutton",
        background=t["bg"],
        foreground=t["fg"],
        font=FONT_UI,
    )


def _make_button(
    parent: tk.Misc,
    text: str,
    command: Callable[[], Any],
    accent: bool = False,
    on_panel: bool | None = None,
    radius: int | None = None,
    padx: int = 15,
    pady: int = 6,
) -> RoundedButton:
    if on_panel is None:
        on_panel = bool(getattr(parent, "_pulse_panel", False))
    return RoundedButton(
        parent,
        text=text,
        command=command,
        accent=accent,
        radius=radius,
        padx=padx,
        pady=pady,
        on_panel=on_panel,
    )


def _apply_widget_theme_recursive(widget: tk.Misc, t: dict[str, str]) -> None:
    """Рекурсивно применяет цвета темы ко всем стандартным и скруглённым виджетам."""
    if getattr(widget, "_pulse_rounded_button", False):
        widget.apply_theme(t)  # type: ignore[attr-defined]
        return
    if getattr(widget, "_pulse_rounded_card", False):
        widget.apply_theme(t)  # type: ignore[attr-defined]
        for child in widget.inner.winfo_children():  # type: ignore[attr-defined]
            _apply_widget_theme_recursive(child, t)
        return

    cls = widget.winfo_class()
    try:
        if cls in ("Tk", "Toplevel"):
            widget.configure(bg=t["bg"])
        elif cls == "Frame":
            if getattr(widget, "_pulse_input", False):
                widget.configure(bg=t["input_bg"])
            else:
                is_panel = getattr(widget, "_pulse_panel", False)
                widget.configure(bg=t["panel"] if is_panel else t["bg"])
        elif cls == "Label":
            is_panel = getattr(widget, "_pulse_panel", False)
            is_accent = getattr(widget, "_pulse_accent", False)
            is_muted = getattr(widget, "_pulse_muted", False)
            fg = t["accent"] if is_accent else (t["muted"] if is_muted else t["fg"])
            widget.configure(bg=t["panel"] if is_panel else t["bg"], fg=fg)
        elif cls == "Button":
            is_accent = getattr(widget, "_pulse_accent", False)
            bg = t["accent"] if is_accent else t["panel"]
            fg = t["accent_fg"] if is_accent else t["fg"]
            widget.configure(
                bg=bg,
                fg=fg,
                activebackground=t["select_bg"],
                activeforeground=t["fg"],
                highlightbackground=t["border"],
            )
        elif cls == "Entry":
            widget.configure(
                bg=t["input_bg"],
                fg=t["fg"],
                insertbackground=t["fg"],
                highlightbackground=t["border"],
                highlightcolor=t["accent"],
                highlightthickness=1,
                relief="flat",
                readonlybackground=t["panel"],
            )
        elif cls == "Text":
            widget.configure(
                bg=t["input_bg"],
                fg=t["fg"],
                insertbackground=t["fg"],
                selectbackground=t["select_bg"],
                highlightbackground=t["input_bg"],
                highlightthickness=0,
                relief="flat",
                bd=0,
                padx=8,
                pady=6,
            )
        elif cls == "Canvas":
            is_panel = getattr(widget, "_pulse_panel", False)
            widget.configure(bg=t["panel"] if is_panel else t["bg"], highlightthickness=0)
    except tk.TclError:
        pass

    for child in widget.winfo_children():
        _apply_widget_theme_recursive(child, t)


def _trigger_hints(subitem: str, category: str = "") -> tuple[str, str]:
    """Возвращает понятные подписи для полей X и Y в зависимости от выбранного триггера."""
    if "Roblox" in category:
        return "PlaceId режима Roblox X (например 2753915549):", "Цель Y (скрипт, путь, URL или вебхук):"
    if "пинг" in subitem:
        return "Порог пинга X (мс), например 120:", "Доп. заметка Y (необязательно):"
    if "скорость" in subitem:
        return "Порог скорости X (Мбит/с), например 10:", "Доп. заметка Y (необязательно):"
    if "интернет пропал" in subitem:
        return "Условие X (оставьте пустым):", "Что запустить Y (путь/команда):"
    if "Wi-Fi" in subitem:
        return "Имя сети Wi-Fi (SSID) X:", "Программа/процесс Y:"
    if "флешка" in subitem:
        return "Фильтр буквы диска X (необязательно):", "Действие Y (папка откроется сама):"
    if "заряд" in subitem:
        return "Порог заряда X (%), например 20:", "Доп. заметка Y (необязательно):"
    if "времени" in subitem or "время" in subitem:
        return "Диапазон времени X (ЧЧ:ММ-ЧЧ:ММ):", "Программа/процесс Y:"
    return "Цель X (имя процесса/окна, например notepad.exe):", "Цель Y (путь, URL, процесс или вебхук):"


class AppDialog(tk.Toplevel):
    """Диалог добавления приложения с автоопределением типа."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: dict[str, str],
        initial_path: str = "",
        on_save: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Добавить приложение")
        self.resizable(True, False)
        self.minsize(420, 210)
        self.transient(parent)
        self.grab_set()
        self.on_save = on_save

        base_name = os.path.splitext(os.path.basename(initial_path))[0] if initial_path else ""
        detected = detect_app_type(initial_path, base_name)

        self.var_name = tk.StringVar(value=base_name)
        self.var_path = tk.StringVar(value=initial_path)
        self.var_type = tk.StringVar(value=detected)

        frame = tk.Frame(self, padx=16, pady=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        tk.Label(frame, text="Название:").grid(row=0, column=0, sticky="w", pady=4)
        tk.Entry(frame, textvariable=self.var_name).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="Путь к .exe:").grid(row=1, column=0, sticky="w", pady=4)
        tk.Entry(frame, textvariable=self.var_path).grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 6))
        _make_button(frame, "Обзор", self._browse).grid(row=1, column=2, pady=4)

        tk.Label(frame, text="Тип:").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(
            frame,
            textvariable=self.var_type,
            values=["Steam", "Roblox", "Программа"],
            state="readonly",
        ).grid(row=2, column=1, columnspan=2, sticky="ew", pady=4, padx=(8, 0))

        btns = tk.Frame(frame)
        btns.grid(row=3, column=0, columnspan=3, sticky="e", pady=(14, 0))
        _make_button(btns, "Отмена", self.destroy).pack(side="right", padx=(8, 0))
        _make_button(btns, "Сохранить", self._save, accent=True).pack(side="right")

        _apply_widget_theme_recursive(self, theme)

    def _browse(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="Выбор приложения",
            filetypes=[("Исполняемые файлы", "*.exe;*.lnk;*.url"), ("Все файлы", "*.*")],
        )
        if path:
            self.var_path.set(path)
            if not self.var_name.get().strip():
                self.var_name.set(os.path.splitext(os.path.basename(path))[0])
            self.var_type.set(detect_app_type(path, self.var_name.get()))

    def _save(self) -> None:
        name = self.var_name.get().strip()
        path = self.var_path.get().strip()
        if not name or not path:
            messagebox.showwarning("Pulse", "Укажите название и путь к приложению.", parent=self)
            return
        if self.on_save:
            self.on_save({"name": name, "path": path, "app_type": self.var_type.get()})
        self.destroy()


class WebhookDialog(tk.Toplevel):
    """Диалог создания/редактирования вебхука."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: dict[str, str],
        commands: list[str],
        on_save: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Новый вебхук")
        self.minsize(460, 340)
        self.transient(parent)
        self.grab_set()
        self.on_save = on_save

        self.var_name = tk.StringVar()
        self.var_url = tk.StringVar()
        self.var_method = tk.StringVar(value="POST")
        self.var_command = tk.StringVar()

        frame = tk.Frame(self, padx=16, pady=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        tk.Label(frame, text="Название:").grid(row=0, column=0, sticky="w", pady=4)
        tk.Entry(frame, textvariable=self.var_name).grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="URL:").grid(row=1, column=0, sticky="w", pady=4)
        tk.Entry(frame, textvariable=self.var_url).grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="Метод:").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(
            frame,
            textvariable=self.var_method,
            values=["POST", "GET", "PUT", "PATCH"],
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="Заголовки (JSON):").grid(row=3, column=0, sticky="nw", pady=4)
        self.txt_headers = tk.Text(frame, height=3, font=FONT_MONO)
        self.txt_headers.insert("1.0", '{"Content-Type": "application/json"}')
        self.txt_headers.grid(row=3, column=1, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="Шаблон тела:").grid(row=4, column=0, sticky="nw", pady=4)
        self.txt_body = tk.Text(frame, height=3, font=FONT_MONO)
        self.txt_body.insert("1.0", '{"event": "pulse"}')
        self.txt_body.grid(row=4, column=1, sticky="ew", pady=4, padx=(8, 0))

        tk.Label(frame, text="Команда (входящий):").grid(row=5, column=0, sticky="w", pady=4)
        ttk.Combobox(frame, textvariable=self.var_command, values=[""] + commands).grid(
            row=5, column=1, sticky="ew", pady=4, padx=(8, 0)
        )

        btns = tk.Frame(frame)
        btns.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        _make_button(btns, "Отмена", self.destroy).pack(side="right", padx=(8, 0))
        _make_button(btns, "Сохранить", self._save, accent=True).pack(side="right")

        _apply_widget_theme_recursive(self, theme)

    def _save(self) -> None:
        name = self.var_name.get().strip()
        if not name:
            messagebox.showwarning("Pulse", "Укажите название вебхука.", parent=self)
            return
        headers_raw = self.txt_headers.get("1.0", "end").strip()
        try:
            headers = json.loads(headers_raw) if headers_raw else {}
        except json.JSONDecodeError:
            messagebox.showerror("Pulse", "Некорректный JSON в заголовках.", parent=self)
            return

        data = {
            "name": name,
            "url": self.var_url.get().strip(),
            "method": self.var_method.get(),
            "headers": headers,
            "body_template": self.txt_body.get("1.0", "end").strip(),
            "command": self.var_command.get().strip(),
        }
        if self.on_save:
            self.on_save(data)
        self.destroy()


class SettingsDialog(tk.Toplevel):
    """Окно настроек Telegram и HWID."""

    def __init__(
        self,
        parent: tk.Misc,
        store: DataStore,
        theme: dict[str, str],
        log_fn: Callable[[str, str], None],
        on_saved: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.log_fn = log_fn
        self.on_saved = on_saved
        self.title("Настройки Pulse")
        self.minsize(460, 270)
        self.transient(parent)
        self.grab_set()

        settings = store.get_settings()
        self.var_tg_chat = tk.StringVar(value=settings.get("telegram_chat_id", ""))
        self.local_hwid = hwid_mod.get_hwid() or "не определён"
        self.title("Настройки Pulse")
        self.minsize(460, 190)

        frame = tk.Frame(self, padx=16, pady=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        tk.Label(frame, text="Telegram Chat ID:").grid(row=0, column=0, sticky="w", pady=6)
        tk.Entry(frame, textvariable=self.var_tg_chat).grid(row=0, column=1, sticky="ew", pady=6, padx=(8, 0))

        tk.Label(frame, text="Локальный HWID:").grid(row=1, column=0, sticky="w", pady=6)
        hwid_box = tk.Frame(frame)
        hwid_box.grid(row=1, column=1, sticky="ew", pady=6, padx=(8, 0))
        hwid_entry = tk.Entry(hwid_box)
        hwid_entry.insert(0, self.local_hwid)
        hwid_entry.configure(state="readonly")
        hwid_entry.pack(side="left", fill="x", expand=True)
        _make_button(hwid_box, "Копировать", self._copy_hwid, radius=6, padx=12, pady=4).pack(side="left", padx=(6, 0))

        btns = tk.Frame(frame)
        btns.grid(row=2, column=0, columnspan=2, sticky="e", pady=(16, 0))
        _make_button(btns, "Отмена", self.destroy, radius=7).pack(side="right", padx=(8, 0))
        _make_button(btns, "Сохранить", self._save, accent=True, radius=9).pack(side="right")

        _apply_widget_theme_recursive(self, theme)

    def _copy_hwid(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.local_hwid)
        self.log_fn("HWID скопирован в буфер обмена", "info")

    def _save(self) -> None:
        settings = self.store.get_settings()
        settings["telegram_chat_id"] = self.var_tg_chat.get().strip()
        self.store.save_settings(settings)
        self.log_fn("Настройки сохранены", "info")
        if self.on_saved:
            self.on_saved()
        self.destroy()


class ActionCard(tk.Frame):
    """Карточка одного действия внутри редактора команды с динамическими полями переменных."""

    def __init__(
        self,
        parent: tk.Misc,
        index: int,
        app_names: list[str],
        webhook_names: list[str],
        initial_data: dict[str, Any] | None,
        on_select: Callable[["ActionCard"], None],
        theme: dict[str, str],
    ) -> None:
        super().__init__(parent, bd=1, relief="solid", padx=10, pady=8)
        self._pulse_panel = True
        self.app_names = app_names
        self.webhook_names = webhook_names
        self.on_select = on_select
        self.theme = theme

        data = initial_data or {}
        action_type = data.get("type", "app")
        self.var_type = tk.StringVar(value=ACTION_TYPE_TO_LABEL.get(action_type, "Приложение из списка"))
        self.var_target = tk.StringVar(value=data.get("target", ""))
        self.var_template = tk.StringVar(value=data.get("template", ""))
        self.var_values: dict[str, tk.StringVar] = {
            k: tk.StringVar(value=str(v)) for k, v in (data.get("variables") or {}).items()
        }

        self.columnconfigure(1, weight=1)

        # Заголовок карточки
        self.lbl_title = tk.Label(self, text=f"Действие #{index + 1}", font=FONT_BOLD)
        self.lbl_title._pulse_panel = True  # type: ignore[attr-defined]
        self.lbl_title.grid(row=0, column=0, sticky="w", pady=(0, 4))

        self.cmb_type = ttk.Combobox(
            self,
            textvariable=self.var_type,
            values=list(ACTION_TYPE_TO_LABEL.values()),
            state="readonly",
        )
        self.cmb_type.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(0, 4))
        self.cmb_type.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_target_widget())

        # Строка цели
        self.lbl_target = tk.Label(self, text="Цель:")
        self.lbl_target._pulse_panel = True  # type: ignore[attr-defined]
        self.lbl_target.grid(row=1, column=0, sticky="w", pady=3)

        self.target_holder = tk.Frame(self)
        self.target_holder._pulse_panel = True  # type: ignore[attr-defined]
        self.target_holder.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=3)
        self.target_holder.columnconfigure(0, weight=1)

        # Строка шаблона
        lbl_tpl = tk.Label(self, text="Шаблон:")
        lbl_tpl._pulse_panel = True  # type: ignore[attr-defined]
        lbl_tpl.grid(row=2, column=0, sticky="w", pady=3)

        self.ent_template = tk.Entry(self, textvariable=self.var_template)
        self.ent_template.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=3)

        # Контейнер переменных (ТОЛЬКО для этого действия)
        self.vars_frame = tk.Frame(self)
        self.vars_frame._pulse_panel = True  # type: ignore[attr-defined]
        self.vars_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.vars_frame.columnconfigure(1, weight=1)

        self.var_template.trace_add("write", lambda *_: self._refresh_variables())
        self.var_target.trace_add("write", lambda *_: self._refresh_variables())

        self.bind("<Button-1>", lambda _e: self.on_select(self))
        self.lbl_title.bind("<Button-1>", lambda _e: self.on_select(self))

        self._rebuild_target_widget()
        self._refresh_variables()

    def set_index(self, index: int) -> None:
        self.lbl_title.configure(text=f"Действие #{index + 1}")

    def set_selected(self, selected: bool) -> None:
        color = self.theme["accent"] if selected else self.theme["border"]
        self.configure(highlightbackground=color, highlightcolor=color, highlightthickness=2 if selected else 1)

    def _rebuild_target_widget(self) -> None:
        for child in self.target_holder.winfo_children():
            child.destroy()

        atype = LABEL_TO_ACTION_TYPE.get(self.var_type.get(), "app")
        if atype == "app":
            self.lbl_target.configure(text="Приложение:")
            cmb = ttk.Combobox(self.target_holder, textvariable=self.var_target, values=self.app_names)
            cmb.grid(row=0, column=0, sticky="ew")
        elif atype == "url":
            self.lbl_target.configure(text="URL:")
            ent = tk.Entry(self.target_holder, textvariable=self.var_target)
            ent.grid(row=0, column=0, sticky="ew")
        elif atype == "script":
            self.lbl_target.configure(text="Файл скрипта:")
            ent = tk.Entry(self.target_holder, textvariable=self.var_target)
            ent.grid(row=0, column=0, sticky="ew", padx=(0, 6))
            _make_button(self.target_holder, "Обзор", self._browse_script).grid(row=0, column=1)
        elif atype == "webhook":
            self.lbl_target.configure(text="Вебхук:")
            cmb = ttk.Combobox(self.target_holder, textvariable=self.var_target, values=self.webhook_names)
            cmb.grid(row=0, column=0, sticky="ew")
        elif atype == "delay":
            self.lbl_target.configure(text="Секунды:")
            ent = tk.Entry(self.target_holder, textvariable=self.var_target)
            ent.grid(row=0, column=0, sticky="ew")

        _apply_widget_theme_recursive(self.target_holder, self.theme)

    def _browse_script(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.winfo_toplevel(),
            title="Выбор скрипта",
            filetypes=[("Скрипты", "*.py;*.bat;*.cmd;*.ps1"), ("Все файлы", "*.*")],
        )
        if path:
            self.var_target.set(path)

    def _refresh_variables(self) -> None:
        source_text = self.var_template.get().strip() or self.var_target.get().strip()
        var_names = extract_variables(source_text)

        for child in self.vars_frame.winfo_children():
            child.destroy()

        if not var_names:
            return

        for row_idx, name in enumerate(var_names):
            if name not in self.var_values:
                self.var_values[name] = tk.StringVar()
            lbl = tk.Label(self.vars_frame, text=f"{name}:")
            lbl._pulse_panel = True  # type: ignore[attr-defined]
            lbl._pulse_muted = True  # type: ignore[attr-defined]
            lbl.grid(row=row_idx, column=0, sticky="w", pady=2, padx=(12, 6))
            ent = tk.Entry(self.vars_frame, textvariable=self.var_values[name])
            ent.grid(row=row_idx, column=1, sticky="ew", pady=2)

        _apply_widget_theme_recursive(self.vars_frame, self.theme)

    def to_dict(self) -> dict[str, Any]:
        atype = LABEL_TO_ACTION_TYPE.get(self.var_type.get(), "app")
        template = self.var_template.get().strip()
        target = self.var_target.get().strip()
        source_text = template or target
        used_vars = extract_variables(source_text)
        variables = {name: self.var_values[name].get() for name in used_vars if name in self.var_values}
        return {
            "type": atype,
            "target": target,
            "template": template,
            "variables": variables,
        }


class CommandDialog(tk.Toplevel):
    """Окно создания и редактирования команды (действия + дерево триггеров)."""

    def __init__(
        self,
        parent: tk.Misc,
        store: DataStore,
        theme: dict[str, str],
        command_data: dict[str, Any] | None = None,
        on_save: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.theme = theme
        self.on_save = on_save
        self.title("Редактировать команду" if command_data else "Новая команда")
        self.geometry("860x680")
        self.minsize(560, 480)
        self.transient(parent)
        self.grab_set()

        data = command_data or {}
        self.var_name = tk.StringVar(value=data.get("name", ""))
        self.var_mode = tk.StringVar(value=data.get("execution_mode", "sequential"))
        self.var_hotkey = tk.StringVar(value=data.get("hotkey", ""))

        self.action_cards: list[ActionCard] = []
        self.selected_card: ActionCard | None = None
        self.triggers: list[dict[str, str]] = [dict(t) for t in data.get("triggers", [])]

        self._build_ui(data)
        _apply_widget_theme_recursive(self, self.theme)
        for card in self.action_cards:
            card.set_selected(card is self.selected_card)

    def _build_ui(self, data: dict[str, Any]) -> None:
        # Общий прокручиваемый контейнер для адаптивности под узкие/низкие экраны
        outer = tk.Frame(self)
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        self.scroll_body = tk.Frame(canvas, padx=14, pady=12)

        self.scroll_body.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas_window = canvas.create_window((0, 0), window=self.scroll_body, anchor="nw")
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(canvas_window, width=e.width),
        )
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        body = self.scroll_body
        body.columnconfigure(1, weight=1)

        # Название и режим
        tk.Label(body, text="Название:", font=FONT_BOLD).grid(row=0, column=0, sticky="w", pady=4)
        tk.Entry(body, textvariable=self.var_name).grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

        mode_row = tk.Frame(body)
        mode_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 10))
        tk.Label(mode_row, text="Выполнение:").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(mode_row, text="Последовательно", value="sequential", variable=self.var_mode).pack(side="left", padx=(0, 10))
        ttk.Radiobutton(mode_row, text="Параллельно", value="parallel", variable=self.var_mode).pack(side="left")

        tk.Label(mode_row, text="Горячая клавиша:").pack(side="left", padx=(24, 6))
        tk.Entry(mode_row, textvariable=self.var_hotkey, width=16).pack(side="left")
        lbl_hk_hint = tk.Label(mode_row, text="напр. ctrl+alt+1", font=("Segoe UI", 9))
        lbl_hk_hint._pulse_muted = True  # type: ignore[attr-defined]
        lbl_hk_hint.pack(side="left", padx=(6, 0))

        # Блок Действия
        act_header = tk.Frame(body)
        act_header.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 4))
        tk.Label(act_header, text="Действия", font=FONT_BOLD).pack(side="left")
        _make_button(act_header, "Удалить действие", self._remove_selected_action).pack(side="right", padx=(6, 0))
        _make_button(act_header, "Добавить действие", self._add_action, accent=True).pack(side="right")

        self.actions_container = tk.Frame(body)
        self.actions_container.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        self.actions_container.columnconfigure(0, weight=1)

        for act in data.get("actions", []):
            self._add_action(act)
        if not self.action_cards:
            self._add_action()

        # Блок Условия (триггеры)
        trig_header = tk.Frame(body)
        trig_header.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 4))
        tk.Label(trig_header, text="Условия (триггеры)", font=FONT_BOLD).pack(side="left")

        trig_grid = tk.Frame(body)
        trig_grid.grid(row=5, column=0, columnspan=2, sticky="ew")
        trig_grid.columnconfigure(0, weight=1)
        trig_grid.columnconfigure(1, weight=1)

        # Дерево категорий и подпунктов
        tree_frame = tk.Frame(trig_grid)
        tree_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.trig_tree = ttk.Treeview(tree_frame, show="tree", height=10)
        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.trig_tree.yview)
        self.trig_tree.configure(yscrollcommand=tree_scroll.set)
        self.trig_tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")

        for category, subitems in TRIGGER_TREE.items():
            cat_id = self.trig_tree.insert("", "end", text=category, open=True)
            for sub in subitems:
                self.trig_tree.insert(cat_id, "end", text=sub, values=(category, sub))

        self.trig_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_tree_select())

        # Правая панель: X и Y + кнопки
        xy_frame = tk.Frame(trig_grid, padx=10, pady=8)
        xy_frame._pulse_panel = True  # type: ignore[attr-defined]
        xy_frame.grid(row=0, column=1, sticky="nsew")
        xy_frame.columnconfigure(0, weight=1)

        self.lbl_x = tk.Label(xy_frame, text="Цель X:")
        self.lbl_x._pulse_panel = True  # type: ignore[attr-defined]
        self.lbl_x.grid(row=0, column=0, sticky="w", pady=(0, 2))
        self.var_x = tk.StringVar()
        tk.Entry(xy_frame, textvariable=self.var_x).grid(row=1, column=0, sticky="ew", pady=(0, 8))

        self.lbl_y = tk.Label(xy_frame, text="Цель Y:")
        self.lbl_y._pulse_panel = True  # type: ignore[attr-defined]
        self.lbl_y.grid(row=2, column=0, sticky="w", pady=(0, 2))
        self.var_y = tk.StringVar()
        y_row = tk.Frame(xy_frame)
        y_row._pulse_panel = True  # type: ignore[attr-defined]
        y_row.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        y_row.columnconfigure(0, weight=1)
        tk.Entry(y_row, textvariable=self.var_y).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        _make_button(y_row, "Файл", self._browse_y).grid(row=0, column=1)

        trig_btns = tk.Frame(xy_frame)
        trig_btns._pulse_panel = True  # type: ignore[attr-defined]
        trig_btns.grid(row=4, column=0, sticky="ew")
        _make_button(trig_btns, "Добавить условие", self._add_trigger, accent=True).pack(side="left")
        _make_button(trig_btns, "Удалить условие", self._remove_trigger).pack(side="left", padx=(8, 0))

        # Таблица добавленных условий
        added_frame = tk.Frame(body)
        added_frame.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 10))
        self.added_tree = ttk.Treeview(
            added_frame,
            columns=("category", "subitem", "x", "y"),
            show="headings",
            height=4,
        )
        self.added_tree.heading("category", text="Категория")
        self.added_tree.heading("subitem", text="Условие")
        self.added_tree.heading("x", text="X")
        self.added_tree.heading("y", text="Y")
        self.added_tree.column("category", width=150)
        self.added_tree.column("subitem", width=220)
        self.added_tree.column("x", width=140)
        self.added_tree.column("y", width=160)
        self.added_tree.pack(fill="x", expand=True)
        self._refresh_added_triggers()

        # Нижние кнопки сохранения
        footer = tk.Frame(body)
        footer.grid(row=7, column=0, columnspan=2, sticky="e", pady=(6, 4))
        _make_button(footer, "Отмена", self.destroy).pack(side="right", padx=(8, 0))
        _make_button(footer, "Сохранить", self._save, accent=True).pack(side="right")

    def _add_action(self, initial_data: dict[str, Any] | None = None) -> None:
        app_names = [a.get("name", "") for a in self.store.get_apps() if a.get("name")]
        wh_names = [w.get("name", "") for w in self.store.get_webhooks() if w.get("name")]
        card = ActionCard(
            self.actions_container,
            index=len(self.action_cards),
            app_names=app_names,
            webhook_names=wh_names,
            initial_data=initial_data,
            on_select=self._select_card,
            theme=self.theme,
        )
        card.grid(row=len(self.action_cards), column=0, sticky="ew", pady=4)
        self.action_cards.append(card)
        self._select_card(card)
        _apply_widget_theme_recursive(card, self.theme)
        card.set_selected(True)

    def _select_card(self, card: ActionCard) -> None:
        self.selected_card = card
        for c in self.action_cards:
            c.set_selected(c is card)

    def _remove_selected_action(self) -> None:
        if not self.action_cards:
            return
        target = self.selected_card or self.action_cards[-1]
        idx = self.action_cards.index(target)
        target.destroy()
        self.action_cards.pop(idx)
        for i, c in enumerate(self.action_cards):
            c.set_index(i)
            c.grid_configure(row=i)
        self.selected_card = self.action_cards[min(idx, len(self.action_cards) - 1)] if self.action_cards else None
        if self.selected_card:
            self.selected_card.set_selected(True)

    def _on_tree_select(self) -> None:
        sel = self.trig_tree.selection()
        if not sel:
            return
        parent = self.trig_tree.parent(sel[0])
        if not parent:
            return
        subitem = self.trig_tree.item(sel[0], "text")
        category = self.trig_tree.item(parent, "text")
        hx, hy = _trigger_hints(subitem, category)
        self.lbl_x.configure(text=hx)
        self.lbl_y.configure(text=hy)

    def _browse_y(self) -> None:
        path = filedialog.askopenfilename(parent=self, title="Выбор файла для Y")
        if path:
            self.var_y.set(path)

    def _add_trigger(self) -> None:
        sel = self.trig_tree.selection()
        if not sel or not self.trig_tree.parent(sel[0]):
            messagebox.showwarning("Pulse", "Выберите подпункт условия в дереве.", parent=self)
            return
        parent_id = self.trig_tree.parent(sel[0])
        category = self.trig_tree.item(parent_id, "text")
        subitem = self.trig_tree.item(sel[0], "text")
        x_val = self.var_x.get().strip()
        y_val = self.var_y.get().strip()

        self.triggers.append({"category": category, "subitem": subitem, "x": x_val, "y": y_val})
        self._refresh_added_triggers()
        self.var_x.set("")
        self.var_y.set("")

    def _remove_trigger(self) -> None:
        sel = self.added_tree.selection()
        if not sel:
            return
        idx = self.added_tree.index(sel[0])
        if 0 <= idx < len(self.triggers):
            self.triggers.pop(idx)
            self._refresh_added_triggers()

    def _refresh_added_triggers(self) -> None:
        for item in self.added_tree.get_children():
            self.added_tree.delete(item)
        for trig in self.triggers:
            self.added_tree.insert(
                "",
                "end",
                values=(trig.get("category", ""), trig.get("subitem", ""), trig.get("x", ""), trig.get("y", "")),
            )

    def _save(self) -> None:
        name = self.var_name.get().strip()
        if not name:
            messagebox.showwarning("Pulse", "Укажите название команды.", parent=self)
            return
        actions = [c.to_dict() for c in self.action_cards]
        cmd = {
            "name": name,
            "execution_mode": self.var_mode.get(),
            "hotkey": self.var_hotkey.get().strip(),
            "actions": actions,
            "triggers": self.triggers,
        }
        if self.on_save:
            self.on_save(cmd)
        self.destroy()


class PulseApp:
    """Главное окно приложения Pulse — PC Command Center."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Pulse — PC Command Center")
        self.root.geometry("940x620")
        self.root.minsize(560, 440)

        self.store = DataStore()
        self.settings = self.store.get_settings()
        self.current_theme_name = self.settings.get("theme", "dark")
        if self.current_theme_name not in THEMES:
            self.current_theme_name = "dark"

        self.style = ttk.Style(self.root)
        self.executor = CommandExecutor(self.store, log_fn=self.log)
        self.monitor = TriggerMonitor(self.store, self.executor, notify_fn=self._on_monitor_notify)
        self.hotkeys = HotkeyManager(
            self.store,
            on_trigger=self.executor.execute_command,
            log_fn=self.log,
        )
        self.server = PulseServer(
            self.store,
            self.executor,
            port=int(self.settings.get("server_port", 5000)),
            on_webhooks_changed=lambda: self.root.after(0, self.refresh_webhooks),
        )
        self.tg_bot = PulseTelegramBot(self.store, log_fn=self.log)
        self.cloud_client = CloudRelayClient(
            self.store,
            self.executor,
            log_fn=self.log,
            on_subscription_changed=lambda info: self.root.after(0, lambda i=info: self._on_subscription_update(i)),
        )
        self._subscription_info: dict[str, Any] | None = None
        self._lock_overlay: tk.Frame | None = None

        self._build_ui()
        self.apply_theme(self.current_theme_name, save=False)

        self.refresh_apps()
        self.refresh_commands()
        self.refresh_webhooks()

        ok_srv, msg_srv = self.server.start()
        self.log(msg_srv, "success" if ok_srv else "error")
        self.monitor.start()
        self.log("Мониторинг триггеров запущен", "info")
        self.hotkeys.start()
        self.tg_bot.start()
        self.cloud_client.start()

        self._tray_icon: Any = None
        self._tray_hint_shown = False
        self._start_tray()

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_request)

    def _build_ui(self) -> None:
        # Верхняя скруглённая панель-шапка
        header_wrap = tk.Frame(self.root, padx=14, pady=10)
        header_wrap.pack(fill="x")
        self.header_card = RoundedCard(header_wrap, radius=12, pad=12, fill_key="panel", outer_key="bg", height=58)
        self.header_card.pack(fill="x")
        self.header = self.header_card.inner

        # Минималистичная точка пульса
        self.pulse_dot = tk.Canvas(self.header, width=12, height=12, bd=0, highlightthickness=0)
        self.pulse_dot._pulse_panel = True  # type: ignore[attr-defined]
        self.pulse_dot.pack(side="left", padx=(4, 8))

        title_lbl = tk.Label(self.header, text="Pulse", font=FONT_TITLE)
        title_lbl._pulse_panel = True  # type: ignore[attr-defined]
        title_lbl._pulse_accent = True  # type: ignore[attr-defined]
        title_lbl.pack(side="left")

        sub_lbl = tk.Label(self.header, text="PC Command Center", font=FONT_UI)
        sub_lbl._pulse_panel = True  # type: ignore[attr-defined]
        sub_lbl._pulse_muted = True  # type: ignore[attr-defined]
        sub_lbl.pack(side="left", padx=(8, 0))

        self.lbl_sub_status = tk.Label(self.header, text="Подписка: проверка…", font=("Segoe UI", 9, "bold"))
        self.lbl_sub_status._pulse_panel = True  # type: ignore[attr-defined]
        self.lbl_sub_status._pulse_muted = True  # type: ignore[attr-defined]
        self.lbl_sub_status.pack(side="left", padx=(14, 0))

        self.btn_theme = _make_button(self.header, "Тема", self.toggle_theme, on_panel=True, radius=8, padx=13, pady=5)
        self.btn_theme.pack(side="right")

        _make_button(self.header, "Настройки", self._open_settings, on_panel=True, radius=8, padx=13, pady=5).pack(side="right", padx=(0, 8))

        self.btn_autostart = _make_button(self.header, "", self._toggle_autostart, on_panel=True, radius=8, padx=13, pady=5)
        self.btn_autostart.pack(side="right", padx=(0, 8))
        self._update_autostart_button()

        # Вкладки
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(2, 8))

        self.tab_commands = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))
        self.tab_apps = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))
        self.tab_webhooks = ttk.Frame(self.notebook, padding=(4, 10, 4, 4))

        self.notebook.add(self.tab_commands, text="Команды")
        self.notebook.add(self.tab_apps, text="Приложения")
        self.notebook.add(self.tab_webhooks, text="Вебхуки")

        self._build_commands_tab()
        self._build_apps_tab()
        self._build_webhooks_tab()

        # Нижняя панель лога в скруглённой карточке
        log_frame = tk.Frame(self.root, padx=14)
        log_frame.pack(fill="x", pady=(0, 12))

        log_top = tk.Frame(log_frame)
        log_top.pack(fill="x", pady=(0, 6))
        lbl_log = tk.Label(log_top, text="Журнал событий", font=FONT_BOLD)
        lbl_log._pulse_muted = True  # type: ignore[attr-defined]
        lbl_log.pack(side="left", padx=(2, 0))
        _make_button(log_top, "Очистить", self._clear_log, radius=6, padx=11, pady=3).pack(side="right")

        self.log_card = RoundedCard(log_frame, radius=9, pad=6, fill_key="input_bg", outer_key="bg", height=128)
        self.log_card.pack(fill="x")
        log_box = self.log_card.inner
        self.txt_log = tk.Text(log_box, height=5, font=FONT_MONO, state="disabled", wrap="word")
        log_scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    def _build_commands_tab(self) -> None:
        bar = tk.Frame(self.tab_commands)
        bar.pack(fill="x", pady=(0, 8))
        _make_button(bar, "Добавить команду", self._add_command, accent=True, radius=9).pack(side="left")
        _make_button(bar, "Редактировать", self._edit_command, radius=7).pack(side="left", padx=(8, 0))
        _make_button(bar, "Удалить", self._delete_command, radius=7).pack(side="left", padx=(8, 0))
        _make_button(bar, "Тест", self._test_command, radius=7, padx=18).pack(side="right")
        _make_button(bar, "Экспорт", self._export_commands, radius=7, padx=12).pack(side="right", padx=(0, 6))
        _make_button(bar, "Импорт", self._import_commands, radius=7, padx=12).pack(side="right", padx=(0, 6))

        search_row = tk.Frame(self.tab_commands)
        search_row.pack(fill="x", pady=(0, 8))
        lbl_s = tk.Label(search_row, text="Поиск:")
        lbl_s._pulse_muted = True  # type: ignore[attr-defined]
        lbl_s.pack(side="left", padx=(2, 8))
        self.var_cmd_search = tk.StringVar()
        self.var_cmd_search.trace_add("write", lambda *_: self._render_commands_table())
        tk.Entry(search_row, textvariable=self.var_cmd_search).pack(side="left", fill="x", expand=True)

        tbl_card = RoundedCard(self.tab_commands, radius=10, pad=6, fill_key="input_bg", outer_key="bg", height=220)
        tbl_card.pack(fill="both", expand=True)
        tbl_frame = tbl_card.inner
        self.cmd_tree = ttk.Treeview(
            tbl_frame,
            columns=("name", "hotkey", "summary"),
            show="headings",
        )
        self.cmd_tree.heading("name", text="Название", anchor="w")
        self.cmd_tree.heading("hotkey", text="Хоткей", anchor="w")
        self.cmd_tree.heading("summary", text="Действия и условия", anchor="w")
        self.cmd_tree.column("name", width=180)
        self.cmd_tree.column("hotkey", width=110)
        self.cmd_tree.column("summary", width=490)
        scroll = ttk.Scrollbar(tbl_frame, orient="vertical", command=self.cmd_tree.yview)
        self.cmd_tree.configure(yscrollcommand=scroll.set)
        self.cmd_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.cmd_tree.bind("<Double-1>", lambda _e: self._edit_command())

    def _build_apps_tab(self) -> None:
        bar = tk.Frame(self.tab_apps)
        bar.pack(fill="x", pady=(0, 8))
        _make_button(bar, "Добавить приложение", self._add_app, accent=True, radius=9).pack(side="left")
        _make_button(bar, "Удалить", self._delete_app, radius=7).pack(side="left", padx=(8, 0))
        _make_button(bar, "Тест", self._test_app, radius=7, padx=18).pack(side="right")

        search_row = tk.Frame(self.tab_apps)
        search_row.pack(fill="x", pady=(0, 8))
        lbl_s = tk.Label(search_row, text="Поиск:")
        lbl_s._pulse_muted = True  # type: ignore[attr-defined]
        lbl_s.pack(side="left", padx=(2, 8))
        self.var_app_search = tk.StringVar()
        self.var_app_search.trace_add("write", lambda *_: self.refresh_apps())
        tk.Entry(search_row, textvariable=self.var_app_search).pack(side="left", fill="x", expand=True)

        tbl_card = RoundedCard(self.tab_apps, radius=10, pad=6, fill_key="input_bg", outer_key="bg", height=220)
        tbl_card.pack(fill="both", expand=True)
        tbl_frame = tbl_card.inner
        self.app_tree = ttk.Treeview(
            tbl_frame,
            columns=("name", "path", "type"),
            show="headings",
        )
        self.app_tree.heading("name", text="Название", anchor="w")
        self.app_tree.heading("path", text="Путь к .exe", anchor="w")
        self.app_tree.heading("type", text="Тип", anchor="w")
        self.app_tree.column("name", width=180)
        self.app_tree.column("path", width=470)
        self.app_tree.column("type", width=120)
        scroll = ttk.Scrollbar(tbl_frame, orient="vertical", command=self.app_tree.yview)
        self.app_tree.configure(yscrollcommand=scroll.set)
        self.app_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_webhooks_tab(self) -> None:
        bar = tk.Frame(self.tab_webhooks)
        bar.pack(fill="x", pady=(0, 10))
        _make_button(bar, "Добавить", self._add_webhook, accent=True, radius=9).pack(side="left")
        _make_button(bar, "Удалить", self._delete_webhook, radius=7).pack(side="left", padx=(8, 0))
        _make_button(bar, "Тест", self._test_webhook, radius=7, padx=18).pack(side="right")

        tbl_card = RoundedCard(self.tab_webhooks, radius=10, pad=6, fill_key="input_bg", outer_key="bg", height=220)
        tbl_card.pack(fill="both", expand=True)
        tbl_frame = tbl_card.inner
        self.wh_tree = ttk.Treeview(
            tbl_frame,
            columns=("name", "url", "method", "command"),
            show="headings",
        )
        self.wh_tree.heading("name", text="Название", anchor="w")
        self.wh_tree.heading("url", text="URL", anchor="w")
        self.wh_tree.heading("method", text="Метод", anchor="w")
        self.wh_tree.heading("command", text="Команда", anchor="w")
        self.wh_tree.column("name", width=160)
        self.wh_tree.column("url", width=360)
        self.wh_tree.column("method", width=80)
        self.wh_tree.column("command", width=160)
        scroll = ttk.Scrollbar(tbl_frame, orient="vertical", command=self.wh_tree.yview)
        self.wh_tree.configure(yscrollcommand=scroll.set)
        self.wh_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    # --- Темы ---
    def apply_theme(self, theme_name: str, save: bool = True) -> None:
        if theme_name not in THEMES:
            theme_name = "dark"
        self.current_theme_name = theme_name
        t = THEMES[theme_name]

        _configure_ttk_styles(self.style, t)
        _apply_widget_theme_recursive(self.root, t)

        # Обновляем минималистичную точку пульса в шапке
        self.pulse_dot.configure(bg=t["panel"])
        self.pulse_dot.delete("all")
        self.pulse_dot.create_oval(1, 1, 11, 11, fill=t["accent"], outline="")

        # Чередование строк в таблицах
        for tree in (self.cmd_tree, self.app_tree, self.wh_tree):
            tree.tag_configure("even", background=t["input_bg"])
            tree.tag_configure("odd", background=t["row_alt"])

        self.txt_log.tag_configure("info", foreground=t["fg"])
        self.txt_log.tag_configure("success", foreground=t["success"])
        self.txt_log.tag_configure("error", foreground=t["error"])

        label = "Тема: Тёмная" if theme_name == "dark" else "Тема: Светлая"
        self.btn_theme.configure(text=label)

        self._icon = _create_pulse_icon(t["accent"], t["bg"])
        self.root.iconphoto(True, self._icon)

        if self._subscription_info is not None:
            self._update_subscription_label(self._subscription_info)
        if self._lock_overlay is not None:
            _apply_widget_theme_recursive(self._lock_overlay, t)

        if getattr(self, "_tray_icon", None) is not None and HAS_TRAY:
            try:
                self._tray_icon.icon = _create_tray_pil_image(t["accent"], t["bg"])
            except Exception:
                pass

        if save:
            settings = self.store.get_settings()
            settings["theme"] = theme_name
            self.store.save_settings(settings)

    def toggle_theme(self) -> None:
        next_theme = "light" if self.current_theme_name == "dark" else "dark"
        self.apply_theme(next_theme, save=True)

    # --- Логирование ---
    def log(self, message: str, level: str = "info") -> None:
        def _append() -> None:
            ts = datetime.now().strftime("%H:%M:%S")
            tag = level if level in ("info", "success", "error") else "info"
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", f"[{ts}] {message}\n", tag)
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")

        if self.root:
            try:
                self.root.after(0, _append)
            except tk.TclError:
                pass

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _on_monitor_notify(self, title: str, message: str) -> None:
        self.root.after(0, lambda: messagebox.showinfo(f"Pulse — {title}", message, parent=self.root))

    # --- Автозагрузка и настройки ---
    def _update_autostart_button(self) -> None:
        enabled = autostart.is_autostart_enabled()
        self.btn_autostart.configure(
            text="Убрать из автозагрузки" if enabled else "Добавить в автозагрузку"
        )

    def _toggle_autostart(self) -> None:
        ok, _state, msg = autostart.toggle_autostart()
        self.log(msg, "success" if ok else "error")
        self._update_autostart_button()

    def _on_settings_saved(self) -> None:
        self.tg_bot.restart()
        self.cloud_client.restart()

    def _open_settings(self) -> None:
        SettingsDialog(
            self.root,
            self.store,
            THEMES[self.current_theme_name],
            self.log,
            on_saved=self._on_settings_saved,
        )

    # --- Приложения ---
    def refresh_apps(self) -> None:
        query = self.var_app_search.get().strip().lower() if hasattr(self, "var_app_search") else ""
        for item in self.app_tree.get_children():
            self.app_tree.delete(item)
        row_idx = 0
        for app in self.store.get_apps():
            name = str(app.get("name", ""))
            path = str(app.get("path", ""))
            app_type = str(app.get("app_type", "Программа"))
            if query and query not in f"{name} {path} {app_type}".lower():
                continue
            self.app_tree.insert(
                "",
                "end",
                values=(name, path, app_type),
                tags=("odd" if row_idx % 2 else "even",),
            )
            row_idx += 1

    def _add_app(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Выбор приложения",
            filetypes=[("Исполняемые файлы", "*.exe;*.lnk;*.url"), ("Все файлы", "*.*")],
        )
        if not path:
            return

        def on_save(app_data: dict[str, str]) -> None:
            apps = self.store.get_apps()
            apps = [a for a in apps if a.get("name", "").lower() != app_data["name"].lower()]
            apps.append(app_data)
            self.store.save_apps(apps)
            self.refresh_apps()
            self.log(f"Добавлено приложение \"{app_data['name']}\" ({app_data['app_type']})", "success")

        AppDialog(self.root, THEMES[self.current_theme_name], initial_path=path, on_save=on_save)

    def _delete_app(self) -> None:
        sel = self.app_tree.selection()
        if not sel:
            return
        name = self.app_tree.item(sel[0], "values")[0]
        apps = [a for a in self.store.get_apps() if a.get("name") != name]
        self.store.save_apps(apps)
        self.refresh_apps()
        self.log(f"Удалено приложение \"{name}\"", "info")

    def _test_app(self) -> None:
        sel = self.app_tree.selection()
        if not sel:
            self.log("Выберите приложение для теста", "error")
            return
        name, path, _ = self.app_tree.item(sel[0], "values")
        ok, msg = launch_target(path)
        self.log(f"Тест \"{name}\": {msg}", "success" if ok else "error")

    # --- Команды ---
    def _render_commands_table(self) -> None:
        query = self.var_cmd_search.get().strip().lower() if hasattr(self, "var_cmd_search") else ""
        for item in self.cmd_tree.get_children():
            self.cmd_tree.delete(item)
        row_idx = 0
        for cmd in self.store.get_commands():
            name = str(cmd.get("name", ""))
            hotkey = str(cmd.get("hotkey", ""))
            acts = cmd.get("actions", [])
            trigs = cmd.get("triggers", [])
            mode_lbl = "паралл." if cmd.get("execution_mode") == "parallel" else "посл."
            act_preview = ", ".join(
                a.get("target") or a.get("template") or a.get("type", "") for a in acts[:3]
            )
            if len(acts) > 3:
                act_preview += "…"
            summary = f"{len(acts)} действ. ({mode_lbl}), {len(trigs)} усл."
            if act_preview:
                summary += f" — {act_preview}"
            if query and query not in f"{name} {hotkey} {summary}".lower():
                continue
            self.cmd_tree.insert(
                "",
                "end",
                values=(name, hotkey or "—", summary),
                tags=("odd" if row_idx % 2 else "even",),
            )
            row_idx += 1

    def refresh_commands(self) -> None:
        self._render_commands_table()
        threading.Thread(target=self.hotkeys.reload, daemon=True).start()
        threading.Thread(target=self.cloud_client.sync_commands, kwargs={"force": True}, daemon=True).start()

    def _export_commands(self) -> None:
        cmds = self.store.get_commands()
        if not cmds:
            self.log("Нет команд для экспорта", "info")
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Экспорт команд Pulse",
            defaultextension=".json",
            filetypes=[("JSON файлы", "*.json")],
            initialfile="pulse_commands.json",
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cmds, f, ensure_ascii=False, indent=2)
            self.log(f"Экспортировано команд: {len(cmds)} → {os.path.basename(path)}", "success")
        except OSError as exc:
            self.log(f"Ошибка экспорта команд: {exc}", "error")

    def _import_commands(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Импорт команд Pulse",
            filetypes=[("JSON файлы", "*.json"), ("Все файлы", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("commands"), list):
                incoming = data["commands"]
            elif isinstance(data, list):
                incoming = data
            else:
                self.log("Неверный формат файла импорта команд", "error")
                return

            cmds = self.store.get_commands()
            existing = {str(c.get("name", "")).lower(): i for i, c in enumerate(cmds)}
            added = 0
            for item in incoming:
                if not isinstance(item, dict) or not str(item.get("name", "")).strip():
                    continue
                key = str(item["name"]).strip().lower()
                if key in existing:
                    cmds[existing[key]] = item
                else:
                    existing[key] = len(cmds)
                    cmds.append(item)
                added += 1
            self.store.save_commands(cmds)
            self.refresh_commands()
            self.log(f"Импортировано команд: {added}", "success")
        except (OSError, json.JSONDecodeError) as exc:
            self.log(f"Ошибка импорта команд: {exc}", "error")

    def _add_command(self) -> None:
        def on_save(cmd_data: dict[str, Any]) -> None:
            cmds = self.store.get_commands()
            cmds = [c for c in cmds if c.get("name", "").lower() != cmd_data["name"].lower()]
            cmds.append(cmd_data)
            self.store.save_commands(cmds)
            self.refresh_commands()
            self.log(f"Сохранена команда \"{cmd_data['name']}\"", "success")

        CommandDialog(self.root, self.store, THEMES[self.current_theme_name], on_save=on_save)

    def _edit_command(self) -> None:
        sel = self.cmd_tree.selection()
        if not sel:
            return
        old_name = self.cmd_tree.item(sel[0], "values")[0]
        cmd = self.store.get_command_by_name(old_name)
        if not cmd:
            return

        def on_save(cmd_data: dict[str, Any]) -> None:
            cmds = self.store.get_commands()
            new_cmds = []
            replaced = False
            for c in cmds:
                if c.get("name", "").lower() == old_name.lower():
                    new_cmds.append(cmd_data)
                    replaced = True
                elif c.get("name", "").lower() != cmd_data["name"].lower():
                    new_cmds.append(c)
            if not replaced:
                new_cmds.append(cmd_data)
            self.store.save_commands(new_cmds)
            self.refresh_commands()
            self.log(f"Обновлена команда \"{cmd_data['name']}\"", "success")

        CommandDialog(self.root, self.store, THEMES[self.current_theme_name], command_data=cmd, on_save=on_save)

    def _delete_command(self) -> None:
        sel = self.cmd_tree.selection()
        if not sel:
            return
        name = self.cmd_tree.item(sel[0], "values")[0]
        cmds = [c for c in self.store.get_commands() if c.get("name") != name]
        self.store.save_commands(cmds)
        self.refresh_commands()
        self.log(f"Удалена команда \"{name}\"", "info")

    def _test_command(self) -> None:
        sel = self.cmd_tree.selection()
        if not sel:
            self.log("Выберите команду для теста", "error")
            return
        name = self.cmd_tree.item(sel[0], "values")[0]
        import threading

        threading.Thread(target=self.executor.execute_command, args=(name,), daemon=True).start()

    # --- Вебхуки ---
    def refresh_webhooks(self) -> None:
        for item in self.wh_tree.get_children():
            self.wh_tree.delete(item)
        for idx, wh in enumerate(self.store.get_webhooks()):
            self.wh_tree.insert(
                "",
                "end",
                values=(
                    wh.get("name", ""),
                    wh.get("url", ""),
                    wh.get("method", "POST"),
                    wh.get("command", ""),
                ),
                tags=("odd" if idx % 2 else "even",),
            )

    def _add_webhook(self) -> None:
        cmd_names = [c.get("name", "") for c in self.store.get_commands() if c.get("name")]

        def on_save(wh_data: dict[str, Any]) -> None:
            self.store.upsert_webhook(wh_data)
            self.refresh_webhooks()
            self.log(f"Добавлен вебхук \"{wh_data['name']}\"", "success")

        WebhookDialog(self.root, THEMES[self.current_theme_name], commands=cmd_names, on_save=on_save)

    def _delete_webhook(self) -> None:
        sel = self.wh_tree.selection()
        if not sel:
            return
        name = self.wh_tree.item(sel[0], "values")[0]
        self.store.delete_webhook(name)
        self.refresh_webhooks()
        self.log(f"Удалён вебхук \"{name}\"", "info")

    def _test_webhook(self) -> None:
        sel = self.wh_tree.selection()
        if not sel:
            self.log("Выберите вебхук для теста", "error")
            return
        name = self.wh_tree.item(sel[0], "values")[0]
        import threading

        def _run() -> None:
            ok, msg = self.executor.execute_webhook(name)
            self.log(msg, "success" if ok else "error")

        threading.Thread(target=_run, daemon=True).start()

    # --- Подписка ---
    def _update_subscription_label(self, info: dict[str, Any]) -> None:
        t = THEMES[self.current_theme_name]
        if info.get("lifetime"):
            text = "Лицензия: бессрочно"
            color = t["accent"]
        elif info.get("active"):
            days = info.get("days_left")
            if days is not None:
                text = f"Подписка: {days} дн."
                color = t["error"] if days <= 3 else t["success"]
            else:
                text = "Подписка активна"
                color = t["success"]
        else:
            text = "Подписка истекла" if info.get("expired") else "Нет подписки"
            color = t["error"]
        self.lbl_sub_status.configure(text=text, fg=color, bg=t["panel"])

    def _on_subscription_update(self, info: dict[str, Any]) -> None:
        self._subscription_info = info
        self._update_subscription_label(info)
        active = bool(info.get("active", True))
        self.monitor.paused = not active
        self.hotkeys.paused = not active
        if active:
            self._hide_lock_overlay()
        else:
            self._show_lock_overlay(info)

    def _show_lock_overlay(self, info: dict[str, Any]) -> None:
        if self._lock_overlay is not None:
            return
        t = THEMES[self.current_theme_name]
        overlay = tk.Frame(self.root)
        overlay.place(relx=0, rely=0, relwidth=1, relheight=1)

        card = RoundedCard(overlay, radius=12, pad=20, fill_key="panel", outer_key="bg", height=250)
        card.place(relx=0.5, rely=0.5, anchor="center", width=500)
        inner = card.inner
        inner.columnconfigure(0, weight=1)

        title = tk.Label(inner, text="Доступ приостановлен", font=FONT_TITLE)
        title._pulse_panel = True  # type: ignore[attr-defined]
        title.grid(row=0, column=0, pady=(4, 6))

        msg_text = info.get("message") or "Подписка истекла. Продлите доступ в Telegram-боте (100 звёзд / 30 дней)."
        msg_lbl = tk.Label(inner, text=msg_text, font=FONT_UI, wraplength=430, justify="center")
        msg_lbl._pulse_panel = True  # type: ignore[attr-defined]
        msg_lbl._pulse_muted = True  # type: ignore[attr-defined]
        msg_lbl.grid(row=1, column=0, pady=(0, 14))

        local_hwid = hwid_mod.get_hwid() or "не определён"
        hwid_row = tk.Frame(inner)
        hwid_row._pulse_panel = True  # type: ignore[attr-defined]
        hwid_row.grid(row=2, column=0, sticky="ew", pady=(0, 14))
        hwid_row.columnconfigure(0, weight=1)
        ent = tk.Entry(hwid_row)
        ent.insert(0, local_hwid)
        ent.configure(state="readonly")
        ent.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        def _copy() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(local_hwid)
            self.log("HWID скопирован в буфер обмена", "info")

        _make_button(hwid_row, "Копировать HWID", _copy, on_panel=True, radius=7, padx=12, pady=4).grid(row=0, column=1)

        btn_row = tk.Frame(inner)
        btn_row._pulse_panel = True  # type: ignore[attr-defined]
        btn_row.grid(row=3, column=0)

        def _recheck() -> None:
            threading.Thread(target=self.cloud_client.check_subscription, daemon=True).start()

        _make_button(btn_row, "Проверить оплату", _recheck, accent=True, on_panel=True, radius=9).pack(side="left", padx=(0, 8))
        _make_button(btn_row, "Выход", self._on_close, on_panel=True, radius=7).pack(side="left")

        self._lock_overlay = overlay
        _apply_widget_theme_recursive(overlay, t)
        title.configure(fg=t["error"])

    def _hide_lock_overlay(self) -> None:
        if self._lock_overlay is not None:
            self._lock_overlay.destroy()
            self._lock_overlay = None

    def _start_tray(self) -> None:
        if not HAS_TRAY:
            return
        t = THEMES[self.current_theme_name]
        icon_img = _create_tray_pil_image(t["accent"], t["bg"])
        menu = pystray.Menu(
            pystray.MenuItem("Открыть Pulse", self._show_from_tray, default=True),
            pystray.MenuItem("Выход", self._quit_from_tray),
        )
        self._tray_icon = pystray.Icon("Pulse", icon_img, "Pulse — PC Command Center", menu)
        threading.Thread(target=self._tray_icon.run, name="PulseTray", daemon=True).start()

    def _on_window_close_request(self) -> None:
        if HAS_TRAY and self._tray_icon is not None:
            self.root.withdraw()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                try:
                    self._tray_icon.notify("Pulse продолжает работать в фоне.", "Pulse")
                except Exception:
                    pass
            self.log("Окно скрыто в трей", "info")
        else:
            self._on_close()

    def _show_from_tray(self, _icon: Any = None, _item: Any = None) -> None:
        def _restore() -> None:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()

        try:
            self.root.after(0, _restore)
        except tk.TclError:
            pass

    def _quit_from_tray(self, _icon: Any = None, _item: Any = None) -> None:
        try:
            self.root.after(0, self._on_close)
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self.cloud_client.stop()
        self.hotkeys.stop()
        self.tg_bot.stop()
        self.monitor.stop()
        self.server.stop()
        self.root.destroy()
