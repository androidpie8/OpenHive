"""Single-instance coordination for OpenHive.

Prevents a boot-time background instance and a later double-click on the Desktop shortcut
from starting two competing swarms. Instead, the second launch sends SHOW to the running
instance over localhost and exits immediately.
"""

from __future__ import annotations

import ctypes
import socket
import threading
import time

MUTEX_NAME = "Local\\OpenHiveDesktopAppSingleton"
IPC_PORTS = range(18765, 18775)
MAGIC_PREFIX = b"HIVEMIND_IPC_V1 "


def _create_mutex():
    """Create (or open) the process-lifetime named mutex. Returns (handle, already_existed)."""
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.SetLastError(0)
        handle = k32.CreateMutexW(None, False, MUTEX_NAME)
        last_err = k32.GetLastError()
        return handle, (last_err == 183)  # ERROR_ALREADY_EXISTS
    except Exception:
        return None, False


def send_to_running_instance(command: str = "SHOW", timeout: float = 0.35) -> bool:
    """Try to deliver a command (SHOW, HIDE, TOGGLE, QUIT) to an already-running instance."""
    for port in IPC_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
                s.settimeout(timeout)
                s.sendall(MAGIC_PREFIX + command.upper().encode("ascii") + b"\n")
                resp = s.recv(64)
                if resp.startswith(b"HIVEMIND_OK"):
                    return True
        except Exception:
            continue
    return False


def ensure_single_instance_or_notify() -> bool:
    """Call on process start. Returns True if this process should start the GUI, False if another is running."""
    _handle, already = _create_mutex()
    # Keep mutex handle alive for process lifetime via module global
    global _MUTEX_HANDLE
    _MUTEX_HANDLE = _handle

    if not already:
        return True

    # Another instance holds the mutex — give it a moment to open its IPC socket if still booting.
    deadline = time.time() + 8.0
    while True:
        if send_to_running_instance("SHOW"):
            return False
        if time.time() >= deadline:
            # Holder seems to be a zombie mutex without IPC; allow a fresh start.
            return True
        time.sleep(0.4)


_MUTEX_HANDLE = None


class SingleInstanceServer:
    """Listens on localhost for SHOW/TOGGLE/HIDE/QUIT commands and queues them onto _ui_queue."""

    def __init__(self, ui_queue, on_quit_requested=None) -> None:
        self._ui_queue = ui_queue
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self.port: int | None = None

    def start(self) -> bool:
        for port in IPC_PORTS:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except Exception:
                    pass
                s.bind(("127.0.0.1", port))
                s.listen(8)
                s.settimeout(1.0)
                self._sock = s
                self.port = port
                self._thread = threading.Thread(target=self._accept_loop, name="OpenHiveIPC", daemon=True)
                self._thread.start()
                return True
            except OSError:
                try:
                    s.close()
                except Exception:
                    pass
                continue
        return False

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                data = conn.recv(256)
                if data.startswith(MAGIC_PREFIX):
                    cmd = data[len(MAGIC_PREFIX):].strip().decode("ascii", errors="ignore").upper()
                    mapping = {
                        "SHOW": "show_window",
                        "HIDE": "hide_window",
                        "TOGGLE": "toggle_window",
                        "QUIT": "quit_app",
                    }
                    kind = mapping.get(cmd)
                    if kind:
                        self._ui_queue.put((kind, None))
                        conn.sendall(b"HIVEMIND_OK\n")
                    else:
                        conn.sendall(b"HIVEMIND_ERR_UNKNOWN\n")
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:
            pass
