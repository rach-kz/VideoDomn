from __future__ import annotations

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import threading
import subprocess
import os
import re
import json
import queue
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp


class Cancelled(Exception):
    """Исключение для прерывания загрузки по кнопке «Отмена»."""
    pass


def _config_dir() -> Path:
    """Кроссплатформенная директория для настроек."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    p = Path(base) / "yt_dlp_gui"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _default_download_dir() -> str:
    """Кроссплатформенная папка загрузок (создаётся при необходимости)."""
    home = Path(os.path.expanduser("~"))
    if os.name == "nt":
        p = home / "Downloads"
    else:
        p = home / "Downloads"
        for name in ("Downloads", "Загрузки"):
            cand = home / name
            if cand.exists():
                p = cand
                break
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return str(p)


class YtDlpGUI:
    MAX_LOG_LINES = 2000
    LOG_TRIM_BATCH = 500
    SETTINGS_FILE = _config_dir() / "settings.json"

    CHROMIUM_BROWSERS = {
        "chrome": "chrome",
        "edge": "msedge",
        "brave": "brave",
        "opera": "opera",
        "vivaldi": "vivaldi",
        "chromium": "chromium",
    }

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("yt-dlp GUI")
        self.root.geometry("680x700")
        self.root.minsize(560, 540)

        self.is_downloading = False
        self._cancel_requested = False
        self._worker: threading.Thread | None = None
        self._log_lines = 0
        self._closing = False

        # Монотонность прогресса в рамках одного файла (только в hook-потоке)
        self._current_file: str | None = None
        self._max_progress = 0.0
        self._progress_lock = threading.Lock()

        # Флаг готовности ffmpeg (проверяется асинхронно)
        self._ffmpeg_ok = False
        self._ffmpeg_recheck_in_progress = False
        self._ffmpeg_lock = threading.Lock()

        self._ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self._poll_queue()

        self.progress_re = re.compile(r"(\d+(?:\.\d+)?)%")

        self._build_ui()
        self._load_settings()

        self._check_ytdlp()
        self._check_ffmpeg_async()
        self._try_paste_from_clipboard()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        # --- URL ---
        frame_url = ttk.LabelFrame(self.root, text="Ссылка на видео", padding=8)
        frame_url.pack(fill="x", padx=10, pady=(10, 5))

        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(frame_url, textvariable=self.url_var)
        self.url_entry.pack(side="left", fill="x", expand=True)
        self.url_entry.bind("<Return>", lambda e: self._start_download())

        ttk.Button(frame_url, text="Вставить", command=self._paste_url).pack(side="left", padx=(5, 0))
        ttk.Button(frame_url, text="Очистить", command=self._clear_url).pack(side="left", padx=(5, 0))

        # --- Папка сохранения ---
        frame_dir = ttk.LabelFrame(self.root, text="Папка сохранения", padding=8)
        frame_dir.pack(fill="x", padx=10, pady=5)

        self.dir_var = tk.StringVar(value=_default_download_dir())
        ttk.Entry(frame_dir, textvariable=self.dir_var).pack(side="left", fill="x", expand=True)
        ttk.Button(frame_dir, text="Обзор...", command=self._choose_dir).pack(side="left", padx=(5, 0))

        # --- Формат ---
        frame_fmt = ttk.LabelFrame(self.root, text="Формат", padding=8)
        frame_fmt.pack(fill="x", padx=10, pady=5)

        self.fmt_var = tk.StringVar(value="b")
        formats = [
            "b",
            "bestvideo+bestaudio/best",
            "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
            "bestvideo[height<=720]+bestaudio/best[height<=720]",
            "bestvideo[height<=480]+bestaudio/best[height<=480]",
            "bestaudio/best",
            "worst",
        ]
        ttk.Combobox(frame_fmt, textvariable=self.fmt_var, values=formats).pack(fill="x")

        # --- Дополнительные опции ---
        frame_opt = ttk.LabelFrame(self.root, text="Дополнительные опции", padding=8)
        frame_opt.pack(fill="x", padx=10, pady=5)

        self.subs_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame_opt, text="Скачивать субтитры (ru/en)",
                        variable=self.subs_var).pack(side="left", padx=(0, 15))

        self.nocert_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame_opt, text="Не проверять SSL-сертификат",
                        variable=self.nocert_var).pack(side="left", padx=(0, 15))

        self.mp3_var = tk.BooleanVar(value=False)
        self.mp3_check = ttk.Checkbutton(
            frame_opt, text="Конвертировать в MP3 (нужен ffmpeg)",
            variable=self.mp3_var,
        )
        self.mp3_check.pack(side="left", padx=(0, 15))

        # --- Cookies ---
        frame_cookies = ttk.LabelFrame(self.root, text="Cookies (для входа на сайт)", padding=8)
        frame_cookies.pack(fill="x", padx=10, pady=5)

        self.cookies_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame_cookies, text="Использовать cookies из браузера",
                        variable=self.cookies_var).pack(side="left", padx=(0, 10))

        self.browser_var = tk.StringVar(value="edge")
        browsers = ["edge", "chrome", "firefox", "opera", "brave", "vivaldi", "chromium", "safari"]
        ttk.Label(frame_cookies, text="Браузер:").pack(side="left", padx=(0, 5))
        ttk.Combobox(frame_cookies, textvariable=self.browser_var, values=browsers,
                     width=12, state="readonly").pack(side="left")

        # --- Кнопки ---
        frame_btn = ttk.Frame(self.root)
        frame_btn.pack(fill="x", padx=10, pady=5)

        self.download_btn = ttk.Button(frame_btn, text="Скачать", command=self._start_download)
        self.download_btn.pack(side="left", padx=(0, 5))

        self.cancel_btn = ttk.Button(frame_btn, text="Отмена", command=self._cancel_download,
                                     state="disabled")
        self.cancel_btn.pack(side="left")

        # --- Прогресс ---
        frame_progress = ttk.LabelFrame(self.root, text="Прогресс", padding=8)
        frame_progress.pack(fill="x", padx=10, pady=5)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_bar = ttk.Progressbar(
            frame_progress, orient="horizontal", mode="determinate",
            maximum=100, variable=self.progress_var,
        )
        self.progress_bar.pack(fill="x")

        row = ttk.Frame(frame_progress)
        row.pack(fill="x", pady=(4, 0))

        self.progress_label = ttk.Label(row, text="0%", width=8, anchor="w")
        self.progress_label.pack(side="left")

        self.status_label = ttk.Label(row, text="", anchor="w")
        self.status_label.pack(side="left", padx=(8, 0), fill="x", expand=True)

        # --- Лог ---
        frame_log = ttk.LabelFrame(self.root, text="Вывод", padding=8)
        frame_log.pack(fill="both", expand=True, padx=10, pady=(5, 10))

        self.log_area = scrolledtext.ScrolledText(frame_log, height=15, state="disabled", wrap="word")
        self.log_area.pack(fill="both", expand=True)
        self.log_area.bind("<Control-c>", self._copy_log)
        self.log_area.bind("<Control-C>", self._copy_log)

    # ---------------- Очередь UI ----------------
    def _poll_queue(self):
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "progress":
                    self._set_progress(payload)
                elif kind == "status":
                    self.status_label.configure(text=payload)
                elif kind == "done":
                    self._download_finished()
                elif kind == "ffmpeg_ok":
                    self._handle_ffmpeg_result(bool(payload))
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.root.after(50, self._poll_queue)
        except tk.TclError:
            pass

    def _post(self, kind: str, payload=None):
        self._ui_queue.put((kind, payload))

    def _handle_ffmpeg_result(self, ok: bool):
        was_ok = self._ffmpeg_ok
        self._ffmpeg_ok = ok
        try:
            current = str(self.mp3_check["state"])
        except Exception:
            current = "normal"
        if ok:
            if current != "normal":
                try:
                    self.mp3_check.configure(state="normal")
                except Exception:
                    pass
            if not was_ok:
                self._log("ℹ FFmpeg найден — MP3-конвертация доступна.")
        else:
            self.mp3_var.set(False)
            if current != "disabled":
                try:
                    self.mp3_check.configure(state="disabled")
                except Exception:
                    pass

    # ---------------- Настройки ----------------
    def _load_settings(self):
        try:
            data = json.loads(self.SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return

        for key, var in (
            ("dir", self.dir_var),
            ("fmt", self.fmt_var),
            ("browser", self.browser_var),
        ):
            v = data.get(key)
            if isinstance(v, str) and v:
                var.set(v)

        for key, var in (
            ("subs", self.subs_var),
            ("nocert", self.nocert_var),
            ("cookies", self.cookies_var),
            ("mp3", self.mp3_var),
        ):
            if key in data:
                var.set(bool(data[key]))

    def _save_settings(self):
        data = {
            "dir": self.dir_var.get(),
            "fmt": self.fmt_var.get(),
            "browser": self.browser_var.get(),
            "subs": self.subs_var.get(),
            "nocert": self.nocert_var.get(),
            "cookies": self.cookies_var.get(),
            "mp3": self.mp3_var.get(),
        }
        try:
            self.SETTINGS_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    # ---------------- Закрытие окна ----------------
    def _on_close(self):
        if self._closing:
            return
        if self.is_downloading:
            if not messagebox.askyesno("Выход", "Идёт загрузка. Прервать и выйти?"):
                return
            self._cancel_requested = True
            self._closing = True
            self._wait_worker_and_close(0)
            return
        self._closing = True
        self._save_settings()
        self.root.destroy()

    def _wait_worker_and_close(self, attempts: int):
        if self._worker and self._worker.is_alive():
            if attempts >= 50:
                if not messagebox.askyesno(
                    "Выход",
                    "Загрузка не завершилась за 5 с.\n"
                    "Текущий файл может быть повреждён.\n\n"
                    "Всё равно выйти?"
                ):
                    self._closing = False
                    return
                self._save_settings()
                self.root.destroy()
                return
            self.root.after(100, lambda: self._wait_worker_and_close(attempts + 1))
            return
        self._save_settings()
        self.root.destroy()

    # ---------------- Проверка yt-dlp / FFmpeg ----------------
    def _check_ytdlp(self):
        try:
            version = getattr(yt_dlp.version, "__version__", "unknown")
            self.root.title(f"yt-dlp GUI — v{version}")
        except Exception:
            self._log("⚠ yt-dlp не найден. Установите: pip install yt-dlp")

    def _check_ffmpeg(self) -> bool:
        """Проверка наличия FFmpeg. Безопасна для вызова из любого потока
        (не трогает Tk-виджеты)."""
        try:
            r = subprocess.run(
                ["ffmpeg", "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass
        return False

    def _check_ffmpeg_async(self):
        def worker():
            ok = self._check_ffmpeg()
            if not ok:
                self._post("log", "⚠ FFmpeg не найден — MP3-конвертация и склейка потоков не будут работать.")
            self._post("ffmpeg_ok", ok)
        threading.Thread(target=worker, daemon=True).start()

    def _recheck_ffmpeg_async(self):
        """Фоновая перепроверка FFmpeg (например, если пользователь установил его без перезапуска GUI)."""
        with self._ffmpeg_lock:
            if self._ffmpeg_recheck_in_progress:
                return
            self._ffmpeg_recheck_in_progress = True

        def worker():
            try:
                ok = self._check_ffmpeg()
                if ok:
                    self._post("ffmpeg_ok", True)
            finally:
                with self._ffmpeg_lock:
                    self._ffmpeg_recheck_in_progress = False

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- URL ----------------
    @staticmethod
    def _is_valid_url(url: str) -> bool:
        try:
            p = urlparse(url)
            if p.scheme not in ("http", "https"):
                return False
            if not p.netloc:
                return False
            return ("." in p.netloc) or (p.netloc.lower().startswith("localhost"))
        except Exception:
            return False

    def _paste_url(self):
        try:
            data = self.root.clipboard_get()
        except tk.TclError:
            data = ""
        if not data:
            messagebox.showinfo("Буфер обмена", "Буфер обмена пуст.")
            return

        first = next((line.strip() for line in data.splitlines() if line.strip()), "")
        if first:
            self.url_var.set(first)
            self.url_entry.icursor("end")

    def _clear_url(self):
        self.url_var.set("")

    def _try_paste_from_clipboard(self):
        if self.url_var.get().strip():
            return
        try:
            data = self.root.clipboard_get()
        except tk.TclError:
            return
        first = next((line.strip() for line in data.splitlines() if line.strip()), "")
        if self._is_valid_url(first):
            self.url_var.set(first)

    # ---------------- Прочее ----------------
    def _choose_dir(self):
        initial = self.dir_var.get()
        if not os.path.isdir(initial):
            initial = os.path.expanduser("~")
        d = filedialog.askdirectory(initialdir=initial)
        if d:
            self.dir_var.set(d)

    def _log(self, text: str):
        if not text:
            return
        if text.endswith("\n"):
            text = text[:-1]
        if not text:
            return
        self.log_area.configure(state="normal")
        self.log_area.insert("end", text + "\n")

        self._log_lines += text.count("\n") + 1

        if self._log_lines > self.MAX_LOG_LINES + self.LOG_TRIM_BATCH:
            to_delete = self._log_lines - self.MAX_LOG_LINES
            if to_delete > 0:
                self.log_area.delete("1.0", f"{to_delete + 1}.0")
                self._log_lines = self.MAX_LOG_LINES

        self.log_area.see("end")
        self.log_area.configure(state="disabled")

    def _copy_log(self, event=None):
        try:
            selected = self.log_area.get("sel.first", "sel.last")
        except tk.TclError:
            selected = self.log_area.get("1.0", "end-1c")
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
            self.root.update_idletasks()
        return "break"

    def _set_progress(self, value: float):
        value = max(0.0, min(100.0, value))
        self.progress_var.set(value)
        self.progress_label.configure(text=f"{value:.1f}%")

    def _reset_progress(self):
        with self._progress_lock:
            self._current_file = None
            self._max_progress = 0.0
        self.progress_var.set(0.0)
        self.progress_label.configure(text="0%")
        self.status_label.configure(text="")

    def _parse_progress(self, text: str):
        m = self.progress_re.search(text)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                return None
        return None

    # ---------------- Предупреждение о браузере ----------------
    def _warn_if_browser_open_async(self):
        if os.name != "nt":
            return

        def worker():
            browser = self.browser_var.get().strip().lower()
            exe = self.CHROMIUM_BROWSERS.get(browser)
            if not exe:
                return
            try:
                r = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe}.exe"],
                    capture_output=True, text=True, timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if f"{exe}.exe".lower() in r.stdout.lower():
                    self._post("log", f"⚠ {browser} запущен — cookies могут не прочитаться. Закройте браузер.")
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- Опции yt_dlp ----------------
    def _build_ydl_opts(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Внимание", "Введите ссылку на видео.")
            return None, None
        if not self._is_valid_url(url):
            messagebox.showwarning("Внимание", "Введите корректную ссылку (http:// или https://).")
            return None, None

        opts = {
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": self._make_logger(),
            "progress_hooks": [self._progress_hook],
            "postprocessor_hooks": [self._postprocessor_hook],
        }
        if os.name == "nt":
            opts["windowsfilenames"] = True

        out_dir = self.dir_var.get().strip()
        if out_dir:
            try:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            opts["outtmpl"] = os.path.join(out_dir, "%(title).100B [%(id)s].%(ext)s")

        fmt = self.fmt_var.get().strip()
        if self.mp3_var.get():
            opts["format"] = "bestaudio/best"
        elif fmt:
            opts["format"] = fmt

        if self.subs_var.get():
            opts["writesubtitles"] = True
            opts["subtitleslangs"] = ["ru", "en"]
            opts["writeautomaticsub"] = False

        if self.nocert_var.get():
            opts["nocheckcertificate"] = True

        if self.cookies_var.get():
            browser = self.browser_var.get().strip()
            opts["cookiesfrombrowser"] = (browser, None, None, None)

        if self.mp3_var.get():
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        return opts, url

    def _make_logger(self):
        gui = self

        class _Logger:
            def debug(self, msg):
                if msg.startswith("[debug]"):
                    return
                gui._post("log", msg)

            def info(self, msg):
                gui._post("log", msg)

            def warning(self, msg):
                gui._post("log", "WARNING: " + msg)

            def error(self, msg):
                gui._post("log", "ERROR: " + msg)

        return _Logger()

    def _progress_hook(self, d):
        if self._cancel_requested:
            raise Cancelled("Cancelled by user")

        status = d.get("status")
        if status == "downloading":
            fn = d.get("filename")
            with self._progress_lock:
                if fn and fn != self._current_file:
                    self._current_file = fn
                    self._max_progress = 0.0

            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0

            pct = None
            if total:
                pct = downloaded * 100.0 / total
            else:
                fi = d.get("fragment_index")
                fc = d.get("fragment_count")
                if fi is not None and fc:
                    pct = fi * 100.0 / fc
                else:
                    pct = self._parse_progress(d.get("_percent_str", ""))

            if pct is not None:
                with self._progress_lock:
                    if pct >= self._max_progress:
                        self._max_progress = pct
                        should_post = True
                    else:
                        should_post = False
                if should_post:
                    self._post("progress", pct)

            speed = d.get("speed")
            eta = d.get("eta")
            parts = []
            if speed:
                parts.append(f"{speed/1024/1024:.2f} МБ/с")
            if eta:
                mm, ss = divmod(int(eta), 60)
                parts.append(f"ETA {mm:02d}:{ss:02d}")
            if total:
                parts.append(f"{downloaded/1024/1024:.1f}/{total/1024/1024:.1f} МБ")
            if parts:
                self._post("status", " · ".join(parts))
        elif status == "finished":
            self._post("progress", 100.0)
            self._post("status", "Обработка...")
            with self._progress_lock:
                self._current_file = None
                self._max_progress = 0.0

    def _postprocessor_hook(self, d):
        if self._cancel_requested:
            raise Cancelled("Cancelled by user")
        pp = d.get("postprocessor", "")
        if not pp:
            return
        st = d.get("status")
        if st == "started":
            self._post("status", f"Постобработка: {pp}...")
        elif st == "finished":
            self._post("status", f"Готово: {pp}")

    # ---------------- Запуск ----------------
    def _start_download(self):
        if self.is_downloading:
            return

        # Если ffmpeg ещё не подтверждён — запускаем фоновую перепроверку,
        # но НЕ блокируем UI. Результат придёт через очередь.
        if not self._ffmpeg_ok:
            self._recheck_ffmpeg_async()

        if self.mp3_var.get() and not self._ffmpeg_ok:
            if not messagebox.askyesno(
                "MP3",
                "FFmpeg не найден. Конвертация в MP3 не сработает.\n"
                "Всё равно продолжить?"
            ):
                return

        opts, url = self._build_ydl_opts()
        if not opts:
            return

        self.is_downloading = True
        self._cancel_requested = False
        self.download_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self._reset_progress()

        self._log(f"> yt-dlp {url}")
        self._log("-" * 60)

        if self.cookies_var.get():
            self._warn_if_browser_open_async()

        self._worker = threading.Thread(
            target=self._run_download, args=(opts, url), daemon=True
        )
        self._worker.start()

    def _run_download(self, opts, url):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            if not self._cancel_requested:
                self._post("progress", 100.0)
                self._post("log", "\n✅ Загрузка завершена.")
        except Cancelled:
            self._post("log", "\n⏹ Загрузка отменена пользователем.")
        except yt_dlp.utils.DownloadError as e:
            self._post("log", f"\n❌ Ошибка загрузки: {e}")
        except Exception as e:
            self._post("log", f"\n❌ Ошибка: {type(e).__name__}: {e}")
        finally:
            self._post("done")

    def _download_finished(self):
        self.is_downloading = False
        self._cancel_requested = False
        self._worker = None
        with self._progress_lock:
            self._current_file = None
            self._max_progress = 0.0
        try:
            self.download_btn.configure(state="normal")
            self.cancel_btn.configure(state="disabled")
            self.status_label.configure(text="")
        except tk.TclError:
            return
        self._save_settings()

    def _cancel_download(self):
        if self.is_downloading:
            self._cancel_requested = True
            self._log("\n⏹ Отмена запрошена...")


if __name__ == "__main__":
    root = tk.Tk()
    app = YtDlpGUI(root)
    root.mainloop()