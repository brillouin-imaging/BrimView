import asyncio
import os
import socket
import sys
import threading
import time

import panel as pn
import webview

HOST = "127.0.0.1"
STARTUP_TIMEOUT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 0.05


def find_free_port(host: str = HOST) -> int:
    """Find an available TCP port on the loopback interface."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        s.listen(1)
        return s.getsockname()[1]


def resource_path(relative_path: str) -> str:
    """Resolve bundled data paths for both PyInstaller (`sys._MEIPASS`) and source checkouts."""
    base_path = getattr(
        sys,
        "_MEIPASS",
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    return os.path.normpath(os.path.join(base_path, relative_path))


def serve_panel(port: int, host: str = HOST) -> None:
    """Run the local Panel server inside a background daemon thread."""
    asyncio.set_event_loop(asyncio.new_event_loop())
    index_path = resource_path("src/index.py")
    pn.serve(
        index_path,
        port=port,
        address=host,
        websocket_origin=[f"{host}:{port}", f"localhost:{port}"],
        show=False,
        autoreload=False,
    )


def wait_for_server(
    host: str,
    port: int,
    server_thread: threading.Thread | None = None,
    timeout: float = STARTUP_TIMEOUT_SECONDS,
    interval: float = POLL_INTERVAL_SECONDS,
) -> None:
    """Block until the local Panel server accepts TCP connections or fail on timeout/crash."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError as exc:
            if server_thread is not None and not server_thread.is_alive():
                raise RuntimeError(
                    "Panel server thread exited before accepting connections."
                ) from exc
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Panel server at http://{host}:{port}"
                ) from exc
            time.sleep(interval)


def open_webview(
    port: int,
    host: str = HOST,
    server_thread: threading.Thread | None = None,
) -> None:
    """Wait for the Panel server to listen, then open the native pywebview window."""
    wait_for_server(host, port, server_thread=server_thread)
    window = webview.create_window("BrimView", f"http://{host}:{port}")
    icon_path = resource_path("src/BrimView.png")
    webview.start(window.maximize, icon=icon_path if os.path.isfile(icon_path) else None)


def main() -> None:
    port = find_free_port(HOST)
    server_thread = threading.Thread(
        target=serve_panel,
        args=(port, HOST),
        daemon=True,
        name="brimview-panel-server",
    )
    server_thread.start()
    open_webview(port, host=HOST, server_thread=server_thread)


if __name__ == "__main__":
    main()
    sys.exit(0)
