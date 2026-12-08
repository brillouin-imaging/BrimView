"""Python-side tests for the browser file loader (no browser, no Pyodide needed)."""
import gc
import types

import panel as pn
import pytest

from brimview_widgets import browser_file_selectors as bfs
from brimview_widgets import environment


@pytest.fixture
def notifications(monkeypatch):
    """Capture the toasts that `catch_and_notify` would show."""
    class Spy:
        errors: list[str] = []

        def error(self, msg, duration=None):
            self.errors.append(msg)

    spy = Spy()
    spy.errors = []
    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: spy))
    return spy


@pytest.fixture
def fake_zarr(monkeypatch):
    opened = []
    monkeypatch.setattr(bfs, "open_browser_zarr", lambda files: opened.append(files) or f"bls_file({files})")
    return opened


def test_picked_files_reach_the_update_function(fake_zarr):
    received = []
    loader = bfs.CustomJSFileInput()
    loader.set_update_function(received.append)

    loader._on_files_picked(["a.zip"])

    assert fake_zarr == [["a.zip"]]
    assert received == ["bls_file(['a.zip'])"]


def test_each_loader_gets_its_own_channel_uid_and_files(fake_zarr):
    first, second = bfs.CustomJSFileInput(), bfs.CustomJSFileInput()
    assert first._uid != second._uid
    assert first._picker.uid == first._uid
    assert second._picker.uid == second._uid

    got = {"first": [], "second": []}
    first.set_update_function(got["first"].append)
    second.set_update_function(got["second"].append)

    second._on_files_picked(["b.zip"])

    assert got == {"first": [], "second": ["bls_file(['b.zip'])"]}


def test_error_in_update_function_is_notified(fake_zarr, notifications):
    loader = bfs.CustomJSFileInput()
    loader.set_update_function(lambda f: 1 / 0)
    loader._on_files_picked(["a.zip"])
    assert "ZeroDivisionError" in notifications.errors[0]


def test_js_reported_error_becomes_a_notification(notifications):
    picker = bfs.CustomJSFileInput()._picker
    picker._handle_msg({"error": "worker exploded"})
    assert "worker exploded" in notifications.errors[0]


def test_worker_channel_is_attached_and_cleaned_up_on_gc(monkeypatch):
    events = []

    class FakeChannel:
        def close(self):
            events.append("channel.close")

    class FakeProxy:
        def destroy(self):
            events.append("proxy.destroy")

    def fake_attach(uid, loader_ref):
        events.append(("attach", uid, loader_ref() is not None))
        return FakeChannel(), FakeProxy()

    monkeypatch.setattr(bfs, "running_from_pyodide", True)
    monkeypatch.setattr(bfs, "_attach_worker_channel", fake_attach)

    loader = bfs.CustomJSFileInput()
    uid = loader._uid
    assert loader._picker.is_pyodide is True
    assert events == [("attach", uid, True)]

    del loader
    gc.collect()
    assert events == [("attach", uid, True), "channel.close", "proxy.destroy"]


def test_open_browser_zarr_builds_a_brimfile_from_the_js_object(monkeypatch):
    calls = {}
    fake_init = lambda sources: types.SimpleNamespace(zarr_file_js="JS_ZARR", filename="x.zip")
    monkeypatch.setattr(bfs, "_get_init_zarr_file", lambda: fake_init)

    import brimfile
    from brimfile import file_abstraction
    monkeypatch.setattr(
        file_abstraction,
        "_zarrFile",
        lambda zf, filename: calls.update(zf=zf, filename=filename) or "ZF",
        raising=False,
    )
    monkeypatch.setattr(brimfile, "File", lambda zf: ("bls.File", zf))

    assert bfs.open_browser_zarr(["x.zip"]) == ("bls.File", "ZF")
    assert calls == {"zf": "JS_ZARR", "filename": "x.zip"}


def test_is_pyodide_ui_respects_prerender_env(monkeypatch):
    monkeypatch.delenv("BRIMVIEW_PYODIDE_PRERENDER", raising=False)
    assert environment.is_pyodide_ui() is False

    monkeypatch.setenv("BRIMVIEW_PYODIDE_PRERENDER", "1")
    assert environment.is_pyodide_ui() is True
