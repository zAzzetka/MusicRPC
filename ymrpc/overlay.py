"""Оверлей поверх всех окон — как Shift+Tab в Steam.

Горячая клавиша (по умолчанию Ctrl+Alt+M) показывает полупрозрачное окно поверх любой
программы или игры, прямо в нём:

• панель управления плеером — play/pause, следующий, предыдущий, перемотка ±10 с;
• встроенный браузер (Edge WebView2, если установлен) — Яндекс Музыка, VK, YouTube,
  любой сайт, не сворачивая игру; если WebView2 нет — ссылки открываются в обычном браузере;
• карточка «что сейчас играет» и кнопка со статистикой прослушанного.

Всё управление идёт через ui_queue (команды "player" и "open"), поэтому окну не нужны
прямые связи с рабочим потоком — его можно тестировать без Tk и без Windows.
"""
from __future__ import annotations

import logging
import queue
import sys
import threading
import time

log = logging.getLogger("ymrpc.overlay")

IS_WINDOWS = sys.platform == "win32"

# Горячие клавиши внутри самого окна (работают, только когда оверлей открыт)
LOCAL_KEYS = {
    "<Escape>": "close",
    "<Control-p>": "playpause",
    "<Control-n>": "next",
    "<Control-b>": "previous",   # back
    "<Control-comma>": "seek_back",
    "<Control-period>": "seek_forward",
    "<Control-r>": "reload",
}

SEEK_STEP = 10.0


def webview_status() -> bool:
    """Есть ли в системе WebView2 Runtime (тогда страница откроется прямо в оверлее)."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg

        paths = (
            r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
            r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
        )
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for path in paths:
                try:
                    with winreg.OpenKey(root, path) as key:
                        version = winreg.QueryValueEx(key, "pv")[0]
                        if version and version != "0.0.0.0":
                            return True
                except OSError:
                    pass
    except Exception:
        pass
    return False


class Hotkey:
    """Глобальная горячая клавиша через библиотеку keyboard (нужна для вызова из игры).

    keyboard требует прав администратора на некоторых системах; если не удалось — тихо
    возвращаем False, оверлей всё равно открывается из трея.
    """

    def __init__(self, combo: tuple, callback):
        self.combo = combo
        self.callback = callback
        self._handle = None

    def start(self) -> bool:
        if not IS_WINDOWS or not self.combo:
            return False
        try:
            import keyboard

            self._handle = keyboard.add_hotkey(self.combo, self._fire)
            return True
        except Exception as e:
            log.warning("Не удалось повесить горячую клавишу %s: %s", "+".join(self.combo), e)
            return False

    def stop(self) -> None:
        if self._handle is None:
            return
        try:
            import keyboard

            keyboard.remove_hotkey(self._handle)
        except Exception:
            pass
        self._handle = None

    def _fire(self) -> None:
        try:
            self.callback()
        except Exception:
            log.exception("Ошибка обработчика горячей клавиши")


class OverlayLogic:
    """Чистая логика оверлея: что и куда отправить. Не зависит от Tk — легко тестировать."""

    def __init__(self, ui_queue: queue.Queue, get_config, get_now_playing, get_report):
        self.ui_queue = ui_queue
        self.get_config = get_config
        self.get_now_playing = get_now_playing   # -> Track | None
        self.get_report = get_report             # -> str

    def command(self, action: str, value: float | None = None) -> None:
        self.ui_queue.put(("player", (action, value)))

    def playpause(self) -> None:
        track = self.get_now_playing()
        self.command("pause" if (track is not None and track.playing) else "play")

    def next_track(self) -> None:
        self.command("next")

    def previous(self) -> None:
        track = self.get_now_playing()
        pos = getattr(track, "position", 0.0) or 0.0
        # как в обычных плеерах: меньше 3 секунд играем — предыдущий трек, иначе в начало
        self.command("seek", 0.0) if pos > 3.0 else self.command("previous")

    def seek(self, delta: float) -> None:
        """Перемотка на ±delta секунд от текущего положения (значение — абсолютная позиция)."""
        track = self.get_now_playing()
        if track is None:
            return
        target = max((track.position or 0.0) + delta, 0.0)
        if track.duration:
            target = min(target, track.duration)
        self.command("seek", target)

    def open_site(self, url: str) -> None:
        url = (url or "").strip()
        if not url:
            return
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.ui_queue.put(("open", url))

    def report_text(self) -> str:
        try:
            return self.get_report() or ""
        except Exception as e:
            log.debug("Статистика недоступна: %s", e)
            return "Статистика недоступна."


class OverlayWindow:
    """Tk-окно оверлея. Создаётся один раз, показывается/прячется по клавише."""

    BG = "#14161d"
    FG = "#e8eaf0"
    MUTED = "#8b90a0"
    ACCENT = "#4c8dff"

    def __init__(self, root, store, logic: OverlayLogic):
        self.root = root
        self.store = store
        self.logic = logic
        self.win = None
        self.visible = False
        self._browser = None          # окно pywebview, если оно живёт отдельно
        self._local_hotkeys_ok = False

    # -- показ / скрытие ------------------------------------------------------
    def toggle(self) -> None:
        self.hide() if self.visible else self.show()

    def show(self) -> None:
        cfg = self.store.get()
        if self.win is not None and self.win.winfo_exists():
            self._place(cfg)
            self.win.deiconify()
            self.win.attributes("-topmost", True)
            self.visible = True
            self._refresh()
            return
        self._build(cfg)
        self.visible = True

    def hide(self) -> None:
        self.visible = False
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def _build(self, cfg) -> None:
        import tkinter as tk
        from tkinter import ttk

        win = self.win = tk.Toplevel(self.root)
        win.title("Оверлей")
        win.configure(bg=self.BG)
        win.overrideredirect(True)          # без рамки — как игровой оверлей
        win.attributes("-topmost", True)
        try:
            win.attributes("-alpha", max(min(cfg.overlay_opacity, 1.0), 0.5))
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.hide)
        win.bind("<Escape>", lambda e: self.hide())
        self._bind_local_keys(win)

        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Ov.TButton", background="#232735", foreground=self.FG,
                        bordercolor="#2c3145", focusthickness=0, padding=6)
        style.map("Ov.TButton", background=[("active", "#31507f")])
        style.configure("Ov.TLabel", background=self.BG, foreground=self.FG)
        style.configure("Ov.TFrame", background=self.BG)

        outer = ttk.Frame(win, style="Ov.TFrame", padding=10)
        outer.pack(fill="both", expand=True)

        # --- верхняя панель: название + перетаскивание + закрытие ---
        top = ttk.Frame(outer, style="Ov.TFrame")
        top.pack(fill="x")
        title = ttk.Label(top, text="♪ Оверлей Music RPC", style="Ov.TLabel",
                          font=("Segoe UI", 11, "bold"))
        title.pack(side="left")
        close = ttk.Button(top, text="✕", width=3, style="Ov.TButton", command=self.hide)
        close.pack(side="right")
        drag = ttk.Label(top, text="⠿", style="Ov.TLabel", cursor="fleur")
        drag.pack(side="right", padx=6)
        drag.bind("<ButtonPress-1>", self._drag_start)
        drag.bind("<B1-Motion>", self._drag_move)
        title.bind("<ButtonPress-1>", self._drag_start)
        title.bind("<B1-Motion>", self._drag_move)

        # --- панель плеера ---
        row = ttk.Frame(outer, style="Ov.TFrame")
        row.pack(fill="x", pady=(8, 2))
        buttons = (("⏮", "previous"), ("⏯", "playpause"), ("⏭", "next"),
                   ("«10", "seek_back"), ("10»", "seek_forward"))
        for text, action in buttons:
            cmd = {"playpause": self.logic.playpause,
                   "previous": self.logic.previous,
                   "next": self.logic.next_track,
                   "seek_back": lambda: self.logic.seek(-SEEK_STEP),
                   "seek_forward": lambda: self.logic.seek(SEEK_STEP)}[action]
            ttk.Button(row, text=text, width=6, style="Ov.TButton", command=cmd).pack(side="left", padx=3)
        ttk.Button(row, text="📊 Статистика", style="Ov.TButton",
                   command=self._show_report).pack(side="left", padx=3)

        self.lbl_now = ttk.Label(outer, text="", style="Ov.TLabel", foreground=self.MUTED)
        self.lbl_now.pack(anchor="w", pady=(4, 6))

        # --- браузер ---
        box = ttk.LabelFrame(outer, text="Браузер", padding=6)
        box.pack(fill="both", expand=True)
        nav = ttk.Frame(box, style="Ov.TFrame")
        nav.pack(fill="x")
        self.v_url = tk.StringVar(value=cfg.overlay_browser_home)
        entry = ttk.Entry(nav, textvariable=self.v_url, background="#232735",
                          foreground=self.FG, insertbackground=self.FG)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        entry.bind("<Return>", lambda e: self._navigate())
        ttk.Button(nav, text="Открыть ▸", style="Ov.TButton", command=self._navigate).pack(side="left")
        quick = ttk.Frame(box, style="Ov.TFrame")
        quick.pack(fill="x", pady=(4, 0))
        for name, url in (("Яндекс Музыка", "https://music.yandex.ru/my"),
                          ("VK Музыка", "https://vk.com/music"),
                          ("YouTube", "https://music.youtube.com"),
                          ("Закрепить окно", ""),
                          ("↻ Обновить", "__reload__")):
            if url == "":
                ttk.Button(quick, text=name, style="Ov.TButton",
                           command=self._toggle_embedded).pack(side="left", padx=2)
            elif url == "__reload__":
                ttk.Button(quick, text=name, style="Ov.TButton",
                           command=self._reload_browser).pack(side="left", padx=2)
            else:
                ttk.Button(quick, text=name, style="Ov.TButton",
                           command=lambda u=url: self._navigate(u)).pack(side="left", padx=2)
        self.lbl_hint = ttk.Label(box, text="", style="Ov.TLabel", foreground=self.MUTED, wraplength=560,
                                  justify="left")
        self.lbl_hint.pack(anchor="w", pady=(4, 0))

        self._place(cfg)
        self._update_hint()
        win.focus_force()

    def _bind_local_keys(self, win) -> None:
        """Media-клавиши и быстрые кнопки, пока оверлей открыт."""
        try:
            win.bind("<XF86AudioPlay>", lambda e: self.logic.playpause())
            win.bind("<XF86AudioNext>", lambda e: self.logic.next_track())
            win.bind("<XF86AudioPrev>", lambda e: self.logic.previous())
            self._local_hotkeys_ok = True
        except Exception:
            pass

    # -- размеры ---------------------------------------------------------------
    def _place(self, cfg) -> None:
        try:
            sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        except Exception:
            return
        w = int(sw * max(min(cfg.overlay_width_pct, 95), 30) / 100)
        h = int(sh * max(min(cfg.overlay_height_pct, 95), 30) / 100)
        x, y = (sw - w) // 2, (sh - h) // 2
        if getattr(self, "_user_pos", None):
            x, y = self._user_pos
        self.win.geometry(f"{w}x{h}+{x}+{y}")

    def _drag_start(self, event) -> None:
        self._drag_off = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _drag_move(self, event) -> None:
        off = getattr(self, "_drag_off", None)
        if not off:
            return
        x, y = event.x_root - off[0], event.y_root - off[1]
        self._user_pos = (x, y)
        self.win.geometry(f"+{x}+{y}")

    # -- содержимое --------------------------------------------------------------
    def _refresh(self) -> None:
        if self.win is None or not self.win.winfo_exists():
            return
        track = None
        try:
            track = self.logic.get_now_playing()
        except Exception:
            pass
        if track is not None:
            state = "▶" if track.playing else "⏸"
            pos = f"{int(track.position)}с/{int(track.duration) or '?'}с"
            self.lbl_now.config(text=f"Сейчас: {state} {track.artist} — {track.title}   ({pos})")
        else:
            self.lbl_now.config(text="Сейчас ничего не играет")
        self.win.after(1000, self._refresh)

    def _show_report(self) -> None:
        from tkinter import messagebox

        messagebox.showinfo("Статистика", self.logic.report_text(), parent=self.win)

    def _update_hint(self) -> None:
        if webview_status():
            self.lbl_hint.config(text="Страница откроется прямо в этом окне (WebView2). Esc — закрыть оверлей.")
        else:
            self.lbl_hint.config(
                text="Для встраивания страниц установите Microsoft Edge WebView2 и пакет pywebview — "
                     "а пока ссылки открываются в вашем обычном браузере.\n"
                     "Быстрые клавиши: Ctrl+P пауза, Ctrl+N дальше, Ctrl+B назад, Ctrl+, / Ctrl+. перемотка ±10 c.")

    # -- браузер -------------------------------------------------------------------
    def _navigate(self, url: str | None = None) -> None:
        self.logic.open_site(url or self.v_url.get())
        if not self._embedded_open:
            self._try_embedded(url or self.v_url.get())

    def _reload_browser(self) -> None:
        browser = self._browser
        if browser is not None:
            try:
                browser.load_url(self.v_url.get())
                return
            except Exception:
                pass
        self._navigate()

    @property
    def _embedded_open(self) -> bool:
        b = self._browser
        if b is None:
            return False
        try:
            return bool(getattr(b, "opened", True))
        except Exception:
            return False

    def _toggle_embedded(self) -> None:
        """Прижать отдельное окно браузера к оверлею (или отпустить)."""
        b = self._browser
        if b is None or not IS_WINDOWS:
            return
        try:
            import ctypes

            hwnd = int(b.native_handle)
            user32 = ctypes.windll.user32
            GWL_STYLE = -16
            WS_CAPTION = 0x00C00000 | 0x00040000 | 0x00020000  # заголовок + границы
            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            pinned = getattr(self, "_pinned", False)
            user32.SetWindowLongW(hwnd, GWL_STYLE, style & ~WS_CAPTION if not pinned else style | WS_CAPTION)
            self._pinned = not pinned
            self._snap_browser()
        except Exception as e:
            log.debug("Не удалось прикрепить браузер: %s", e)

    def _snap_browser(self) -> None:
        b = self._browser
        if b is None or not IS_WINDOWS or not self.visible:
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = int(b.native_handle)
            wx, wy = self.win.winfo_rootx(), self.win.winfo_rooty()
            ww, wh = self.win.winfo_width(), self.win.winfo_height()
            # нижняя половина оверлея под панелью навигации
            user32.SetWindowPos(hwnd, 0, wx + 12, wy + 170, max(ww - 24, 200), max(wh - 240, 200), 0x0040)
        except Exception:
            pass

    def _try_embedded(self, url: str) -> None:
        """Пытаемся открыть страницу во встроенном WebView2 (pywebview)."""
        if self._browser is not None:
            try:
                self._browser.load_url(url)
                self._snap_browser()
                return
            except Exception:
                pass
        try:
            import webview
        except ImportError:
            return  # pywebview не установлен — команда "open" уже открыла обычный браузер
        try:
            self._browser = webview.create_window("Браузер", url, frameless=False, on_top=True,
                                                  width=900, height=600)
            webview.start()  # блокирует до закрытия окна браузера; ok — оно отдельное
        except Exception as e:
            log.debug("WebView2 недоступен: %s", e)
            self._browser = None

    # -- жизненный цикл ------------------------------------------------------------
    def destroy(self) -> None:
        self.visible = False
        try:
            if self.win is not None and self.win.winfo_exists():
                self.win.destroy()
        except Exception:
            pass
        self.win = None


# ---------------------------------------------------------------------------
# Обёртка над Tk-главным циклом: создаётся лениво, команды шлются через pump в app.py
# ---------------------------------------------------------------------------
class Overlay:
    """Управляет показом оверлея из любого потока (горячая клавиша, трей)."""

    def __init__(self, store, worker, ui_queue: queue.Queue, status=None):
        self.store = store
        self.worker = worker
        self.ui_queue = ui_queue
        self.status = status
        self.hotkey = None
        self.window = None      # заполняется в главном потоке (app.py)
        self._last_hotkey = None

    def apply_settings(self) -> None:
        """Перенавесить горячую клавишу после изменения настроек."""
        cfg = self.store.get()
        combo = None
        if cfg.overlay_enabled:
            from .config import parse_hotkey

            combo = parse_hotkey(cfg.overlay_hotkey)
        if combo == self._last_hotkey and self.hotkey is not None:
            return
        self._last_hotkey = combo
        if self.hotkey is not None:
            self.hotkey.stop()
            self.hotkey = None
        if combo is None:
            return
        self.hotkey = Hotkey(combo, self.toggle)
        if not self.hotkey.start():
            self.hotkey = None

    def toggle(self) -> None:
        """Можно звать из потока keyboard / трея: сам показ произойдёт в главном цикле Tk."""
        self.ui_queue.put(("overlay_toggle", None))

    def make_logic(self) -> OverlayLogic:
        return OverlayLogic(
            self.ui_queue,
            get_config=self.store.get,
            get_now_playing=lambda: self.worker.current()[0],
            get_report=lambda: self.worker.report(period_days=30, top=5),
        )

    def ensure_window(self, root) -> OverlayWindow:
        if self.window is None:
            self.window = OverlayWindow(root, self.store, self.make_logic())
        return self.window

    def shutdown(self) -> None:
        if self.hotkey is not None:
            self.hotkey.stop()
            self.hotkey = None
