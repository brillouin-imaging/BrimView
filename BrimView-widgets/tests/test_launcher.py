import asyncio
import importlib.util
import io
import sys
import threading
import warnings
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_PATH = REPO_ROOT / "src" / "launcher.py"


def _load_launcher(monkeypatch):
    fake_webview = ModuleType("webview")
    fake_webview.create_window = lambda *args, **kwargs: SimpleNamespace(maximize=lambda: None)
    fake_webview.start = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    spec = importlib.util.spec_from_file_location("brimview_launcher_under_test", LAUNCHER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launcher_avoids_multiprocessing_and_import_time_extension(monkeypatch):
    source = LAUNCHER_PATH.read_text(encoding="utf-8")
    assert "multiprocessing" not in source
    assert "pn.extension(" not in source

    ext_calls = []
    import panel as pn

    monkeypatch.setattr(pn, "extension", lambda *a, **kw: ext_calls.append((a, kw)))
    _load_launcher(monkeypatch)
    assert ext_calls == []


def test_resource_path_resolves_repo_and_pyinstaller_meipass(monkeypatch, tmp_path):
    launcher = _load_launcher(monkeypatch)

    # Even when cwd is outside the repository, source assets resolve relative to REPO_ROOT.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert Path(launcher.resource_path("src/index.py")) == REPO_ROOT / "src" / "index.py"
    assert Path(launcher.resource_path("./src/BrimView.png")) == REPO_ROOT / "src" / "BrimView.png"

    # Under PyInstaller, bundled assets resolve inside sys._MEIPASS.
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert Path(launcher.resource_path("src/BrimView.png")) == tmp_path / "src" / "BrimView.png"


def test_wait_for_server_retries_then_succeeds(monkeypatch):
    launcher = _load_launcher(monkeypatch)
    attempts = {"count": 0}

    def fake_create_connection(addr, timeout=None):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ConnectionRefusedError("not listening yet")
        return io.BytesIO()

    monkeypatch.setattr(launcher.socket, "create_connection", fake_create_connection)
    launcher.wait_for_server("127.0.0.1", 51234, timeout=1.0, interval=0.001)
    assert attempts["count"] == 3


def test_wait_for_server_fails_fast_when_server_thread_exits(monkeypatch):
    launcher = _load_launcher(monkeypatch)

    def always_refused(addr, timeout=None):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(launcher.socket, "create_connection", always_refused)
    dead_thread = SimpleNamespace(is_alive=lambda: False)

    with pytest.raises(RuntimeError, match="exited before accepting connections"):
        launcher.wait_for_server("127.0.0.1", 51234, server_thread=dead_thread, timeout=5.0, interval=0.01)


def test_wait_for_server_raises_timeout_when_server_never_binds(monkeypatch):
    launcher = _load_launcher(monkeypatch)

    def always_refused(addr, timeout=None):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(launcher.socket, "create_connection", always_refused)
    alive_thread = SimpleNamespace(is_alive=lambda: True)

    with pytest.raises(TimeoutError, match="Timed out waiting for Panel server"):
        launcher.wait_for_server("127.0.0.1", 51234, server_thread=alive_thread, timeout=0.02, interval=0.005)


def test_main_serves_panel_in_daemon_thread_and_opens_webview(monkeypatch):
    launcher = _load_launcher(monkeypatch)

    serve_started = threading.Event()
    release_serve = threading.Event()
    recorded = {}

    def fake_pn_serve(panel_path, **kwargs):
        cur_thread = threading.current_thread()
        recorded["serve_path"] = panel_path
        recorded["serve_kwargs"] = kwargs
        recorded["thread_daemon"] = cur_thread.daemon
        recorded["is_main_thread"] = cur_thread is threading.main_thread()
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            recorded["has_running_or_set_loop"] = asyncio.get_event_loop() is not None
        serve_started.set()
        release_serve.wait(timeout=2.0)

    def fake_create_connection(addr, timeout=None):
        if not serve_started.is_set():
            raise ConnectionRefusedError("server thread has not reached pn.serve yet")
        recorded["polled_addr"] = addr
        return io.BytesIO()

    dummy_window = SimpleNamespace(maximize=lambda: None)

    def fake_create_window(title, url):
        recorded["window_title"] = title
        recorded["window_url"] = url
        return dummy_window

    def fake_webview_start(func=None, icon=None):
        recorded["start_func"] = func
        recorded["icon"] = icon
        release_serve.set()

    monkeypatch.setattr(launcher, "find_free_port", lambda host="127.0.0.1": 54321)
    monkeypatch.setattr(launcher.pn, "serve", fake_pn_serve)
    monkeypatch.setattr(launcher.socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(launcher.webview, "create_window", fake_create_window)
    monkeypatch.setattr(launcher.webview, "start", fake_webview_start)

    launcher.main()

    assert Path(recorded["serve_path"]) == REPO_ROOT / "src" / "index.py"
    assert recorded["serve_kwargs"] == {
        "port": 54321,
        "address": "127.0.0.1",
        "websocket_origin": ["127.0.0.1:54321", "localhost:54321"],
        "show": False,
        "autoreload": False,
    }
    assert recorded["thread_daemon"] is True
    assert recorded["is_main_thread"] is False
    assert recorded["has_running_or_set_loop"] is True
    assert recorded["polled_addr"] == ("127.0.0.1", 54321)
    assert recorded["window_title"] == "BrimView"
    assert recorded["window_url"] == "http://127.0.0.1:54321"
    assert recorded["start_func"] == dummy_window.maximize
    assert Path(recorded["icon"]) == REPO_ROOT / "src" / "BrimView.png"
