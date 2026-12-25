#!/usr/bin/env python3
"""DSH × Antigravity 协作监控台 — 原生无黑框 Windows 桌面客户端（pywebview + EdgeWebView2）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import server  # type: ignore

WINDOW_TITLE = "DSH × Antigravity 协作监控台"
MUTEX_NAME = "Local\\DSH_Antigravity_Collab_Dashboard_SingleInstance"
ICON_PATH = BASE_DIR / "app_icon.ico"
LOG_FILE = Path.home() / ".agy-bridge" / "desktop_app.log"
CACHE_DIR = Path.home() / ".agy-bridge" / "webview-cache"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765

ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010


def log_msg(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().isoformat(timespec="seconds")
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance_mutex() -> tuple[object | None, bool]:
    """返回 (mutex_handle, already_running)。"""
    if sys.platform != "win32":
        return None, False
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    already = kernel32.GetLastError() == ERROR_ALREADY_EXISTS
    return handle, already


def focus_existing_window() -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, WINDOW_TITLE)
    if hwnd:
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)


def get_window_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    return int(ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE) or 0)


def apply_titlebar_dark_mode(is_dark: bool, hwnd: int | None = None) -> None:
    if sys.platform != "win32":
        return
    target = hwnd or get_window_hwnd()
    if not target:
        return
    try:
        value = ctypes.c_int(1 if is_dark else 0)
        dwmapi = ctypes.windll.dwmapi
        res = dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(target),
            wintypes.DWORD(DWMWA_USE_IMMERSIVE_DARK_MODE),
            ctypes.byref(value),
            ctypes.sizeof(value),
        )
        if res != 0:
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(target),
                wintypes.DWORD(DWMWA_USE_IMMERSIVE_DARK_MODE_OLD),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
    except Exception as exc:
        log_msg(f"DwmSetWindowAttribute failed: {exc}")


def apply_window_icon(hwnd: int | None = None) -> None:
    if sys.platform != "win32" or not ICON_PATH.is_file():
        return
    target = hwnd or get_window_hwnd()
    if not target:
        return
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = wintypes.HANDLE
        hicon_big = user32.LoadImageW(
            None, str(ICON_PATH), IMAGE_ICON, 48, 48, LR_LOADFROMFILE
        )
        hicon_small = user32.LoadImageW(
            None, str(ICON_PATH), IMAGE_ICON, 16, 16, LR_LOADFROMFILE
        )
        if hicon_big:
            user32.SendMessageW(target, WM_SETICON, ICON_BIG, hicon_big)
        if hicon_small:
            user32.SendMessageW(target, WM_SETICON, ICON_SMALL, hicon_small)
    except Exception as exc:
        log_msg(f"apply_window_icon failed: {exc}")


def check_existing_server(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=1.2) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return (
                bool(data.get("ok"))
                and data.get("app") == "collab-dashboard"
                and str(data.get("version")) == str(server.APP_VERSION)
            )
    except Exception:
        return False


def ensure_backend() -> tuple[str, object | None]:
    """优先复用同版本已运行服务，否则启动内嵌守护线程服务。"""
    base_url = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
    if check_existing_server(base_url):
        log_msg(f"Reusing existing backend at {base_url}")
        return base_url, None

    httpd, bound_port = server.create_dashboard_server(DEFAULT_HOST, DEFAULT_PORT)
    url = f"http://{DEFAULT_HOST}:{bound_port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard-http")
    thread.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if check_existing_server(url):
            break
        time.sleep(0.08)
    log_msg(f"Started embedded backend at {url} (pid={os.getpid()})")
    return url, httpd


class DesktopBridge:
    """暴露给前端 window.pywebview.api 的原生桌面桥接接口。"""

    def __init__(self, url: str) -> None:
        self._url = url
        self._window = None
        self._normal_size = (1380, 860)

    def bind_window(self, window: object) -> None:
        self._window = window

    def is_desktop(self) -> bool:
        return True

    def set_titlebar_theme(self, is_dark: bool) -> bool:
        apply_titlebar_dark_mode(bool(is_dark))
        return True

    def set_always_on_top(self, enable: bool) -> bool:
        flag = bool(enable)
        try:
            if self._window is not None:
                self._window.on_top = flag
        except Exception:
            pass
        if sys.platform == "win32":
            hwnd = get_window_hwnd()
            if hwnd:
                try:
                    ctypes.windll.user32.SetWindowPos(
                        wintypes.HWND(hwnd),
                        wintypes.HWND(HWND_TOPMOST if flag else HWND_NOTOPMOST),
                        0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                    )
                except Exception as exc:
                    log_msg(f"SetWindowPos failed: {exc}")
        return True

    def set_mini_mode(self, enable: bool) -> bool:
        flag = bool(enable)
        try:
            if self._window is not None:
                if flag:
                    try:
                        w = int(getattr(self._window, "width", 1380) or 1380)
                        h = int(getattr(self._window, "height", 860) or 860)
                        if w >= 850 and h >= 450:
                            self._normal_size = (w, h)
                    except Exception:
                        pass
                    self._window.resize(740, 218)
                else:
                    nw, nh = self._normal_size
                    self._window.resize(nw, nh)
            self.set_always_on_top(flag)
            return True
        except Exception as exc:
            log_msg(f"set_mini_mode failed: {exc}")
            return False

    def open_in_browser(self) -> bool:
        webbrowser.open(self._url)
        return True

    def open_path(self, folder_path: str) -> bool:
        if not folder_path:
            return False
        p = Path(folder_path)
        if not p.exists():
            return False
        try:
            os.startfile(str(p))  # type: ignore[attr-defined]
            return True
        except Exception as exc:
            log_msg(f"open_path failed for {folder_path}: {exc}")
            return False


def fallback_edge_app(url: str) -> bool:
    """若 EdgeWebView2 绑定异常，自动回退为无黑框 Edge --app 独立窗口。"""
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ]
    for exe in candidates:
        if exe.is_file():
            subprocess.Popen(
                [str(exe), f"--app={url}", "--window-size=1380,860"],
                creationflags=0x08000000 if sys.platform == "win32" else 0,
            )
            log_msg(f"Launched fallback app window via {exe}")
            return True
    webbrowser.open(url)
    return False


def main() -> int:
    enable_dpi_awareness()
    mutex, already_running = acquire_single_instance_mutex()
    if already_running:
        focus_existing_window()
        return 0

    httpd = None
    try:
        url, httpd = ensure_backend()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

        import webview  # type: ignore

        bridge = DesktopBridge(url)
        window = webview.create_window(
            title=WINDOW_TITLE,
            url=url,
            js_api=bridge,
            width=1380,
            height=860,
            min_size=(520, 160),
            background_color="#0B1018",
            text_select=True,
        )
        bridge.bind_window(window)

        def on_shown() -> None:
            hwnd = get_window_hwnd()
            apply_titlebar_dark_mode(True, hwnd)
            apply_window_icon(hwnd)

        window.events.shown += on_shown

        webview.start(
            gui="edgechromium",
            icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
            private_mode=False,
            storage_path=str(CACHE_DIR),
        )
        return 0
    except Exception:
        log_msg("pywebview failed:\n" + traceback.format_exc())
        try:
            url = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
            if httpd is not None:
                url = f"http://{DEFAULT_HOST}:{httpd.server_port}"
            launched = fallback_edge_app(url)
            if launched and httpd is not None:
                # 保持内嵌 HTTP 服务运行（回退模式无原生窗口事件）
                time.sleep(86400)
        except Exception:
            log_msg("fallback failed:\n" + traceback.format_exc())
        return 1
    finally:
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        if mutex and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
