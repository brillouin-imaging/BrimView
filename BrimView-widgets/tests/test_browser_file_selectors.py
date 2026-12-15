"""Python-side tests for the browser file loader (no browser, no Pyodide needed)."""
import gc
import types

import brimfile as bls
import panel as pn
import pytest

from brimview_widgets import BlsFileInput
from brimview_widgets import browser_file_selectors as bfs
from brimview_widgets import environment


class FakeEmscriptenFS:
    """In-memory spy for Pyodide's ``pyodide_js.FS`` (WORKERFS mount/unmount)."""

    class filesystems:
        WORKERFS = "WORKERFS_SENTINEL"

    def __init__(self, *, fail_mount: Exception | None = None):
        self.events: list[tuple] = []
        self.mounted: dict[str, dict] = {}
        self._fail_mount = fail_mount

    def mkdirTree(self, path: str):
        self.events.append(("mkdirTree", path))

    def mount(self, fs_type, opts, mountpoint: str):
        self.events.append(("mount", fs_type, opts, mountpoint))
        if self._fail_mount is not None:
            raise self._fail_mount
        self.mounted[mountpoint] = opts

    def unmount(self, mountpoint: str):
        self.events.append(("unmount", mountpoint))
        self.mounted.pop(mountpoint, None)

    def rmdir(self, mountpoint: str):
        self.events.append(("rmdir", mountpoint))


def _fake_file(name: str, *, webkit_rel_path: str = "", rel_path: str | None = None):
    attrs = {"name": name, "webkitRelativePath": webkit_rel_path}
    if rel_path is not None:
        attrs["relativePath"] = rel_path
    return types.SimpleNamespace(**attrs)


@pytest.fixture
def fake_fs(monkeypatch):
    fs = FakeEmscriptenFS()
    monkeypatch.setattr(bfs, "_get_emscripten_fs", lambda: fs)
    monkeypatch.setattr(bfs, "_to_js_mount_options", lambda opts: opts)
    return fs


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
def fake_open(monkeypatch):
    opened = []
    monkeypatch.setattr(
        bfs, "open_browser_files", lambda files: opened.append(files) or f"bls_file({files})"
    )
    return opened


def test_picked_files_reach_the_update_function(fake_open):
    received = []
    loader = bfs.CustomJSFileInput()
    loader.set_update_function(received.append)

    loader._on_files_picked(["a.zip"])

    assert fake_open == [["a.zip"]]
    assert received == ["bls_file(['a.zip'])"]


def test_each_loader_gets_its_own_channel_uid_and_files(fake_open):
    first, second = bfs.CustomJSFileInput(), bfs.CustomJSFileInput()
    assert first._uid != second._uid
    assert first._picker.uid == first._uid
    assert second._picker.uid == second._uid

    got = {"first": [], "second": []}
    first.set_update_function(got["first"].append)
    second.set_update_function(got["second"].append)

    second._on_files_picked(["b.zip"])

    assert got == {"first": [], "second": ["bls_file(['b.zip'])"]}


def test_error_in_update_function_is_notified(fake_open, notifications):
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


def test_mount_browser_files_single_zip(fake_fs):
    z = _fake_file("sample.brim.ZIP")
    mountpoint, target_path, store_type = bfs.mount_browser_files([z])

    assert mountpoint.startswith("/mnt/brim_")
    assert target_path == f"{mountpoint}/sample.brim.ZIP"
    assert store_type == bls.StoreType.ZIP
    assert fake_fs.mounted[mountpoint] == {"files": [z]}
    assert fake_fs.events[0] == ("mkdirTree", mountpoint)
    assert fake_fs.events[1][:2] == ("mount", FakeEmscriptenFS.filesystems.WORKERFS)


def test_mount_browser_files_webkitdirectory_folder(fake_fs):
    f1 = _fake_file("zarr.json", webkit_rel_path="exp.brim.zarr/zarr.json")
    f2 = _fake_file("0", webkit_rel_path="exp.brim.zarr/Brillouin_data/Data_0/PSD/c/0/0/0/0")
    mountpoint, target_path, store_type = bfs.mount_browser_files([f1, f2])

    assert target_path == f"{mountpoint}/exp.brim.zarr"
    assert store_type == bls.StoreType.ZARR
    assert fake_fs.mounted[mountpoint] == {
        "blobs": [
            {"name": "exp.brim.zarr/zarr.json", "data": f1},
            {"name": "exp.brim.zarr/Brillouin_data/Data_0/PSD/c/0/0/0/0", "data": f2},
        ]
    }


def test_mount_browser_files_dropped_folder_without_zarr_suffix(fake_fs):
    f1 = _fake_file("zarr.json", rel_path="/plain_folder/zarr.json")
    f2 = _fake_file("zarr.json", rel_path=r"plain_folder\Brillouin_data\zarr.json")
    mountpoint, target_path, store_type = bfs.mount_browser_files([f1, f2])

    assert target_path == f"{mountpoint}/plain_folder"
    assert store_type == bls.StoreType.ZARR
    assert [b["name"] for b in fake_fs.mounted[mountpoint]["blobs"]] == [
        "plain_folder/zarr.json",
        "plain_folder/Brillouin_data/zarr.json",
    ]


def test_mount_browser_files_direct_zarr_root_contents(fake_fs):
    f1 = _fake_file("zarr.json", rel_path="zarr.json")
    f2 = _fake_file("zarr.json", rel_path="Brillouin_data/zarr.json")
    mountpoint, target_path, store_type = bfs.mount_browser_files([f1, f2])

    assert target_path == mountpoint
    assert store_type == bls.StoreType.ZARR


def test_mount_browser_files_validation_and_error_cleanup(monkeypatch):
    fs = FakeEmscriptenFS()
    monkeypatch.setattr(bfs, "_get_emscripten_fs", lambda: fs)
    monkeypatch.setattr(bfs, "_to_js_mount_options", lambda opts: opts)

    with pytest.raises(ValueError, match="No files"):
        bfs.mount_browser_files([])

    # Unsupported single non-zip file removes empty mountpoint
    with pytest.raises(ValueError, match="Unsupported file"):
        bfs.mount_browser_files([_fake_file("notes.txt")])
    assert fs.events[-1][0] == "rmdir"

    # Path traversal segment rejected
    with pytest.raises(ValueError, match="Invalid relative path"):
        bfs.mount_browser_files([_fake_file("evil", rel_path="../escape/zarr.json")])
    assert fs.events[-1][0] == "rmdir"

    # Multiple unrelated top-level folders rejected
    with pytest.raises(ValueError, match="single .zip file or .zarr folder"):
        bfs.mount_browser_files([
            _fake_file("zarr.json", rel_path="a.zarr/zarr.json"),
            _fake_file("zarr.json", rel_path="b.zarr/zarr.json"),
        ])
    assert fs.events[-1][0] == "rmdir"

    # If fs.mount itself raises, mountpoint directory is removed
    failing_fs = FakeEmscriptenFS(fail_mount=RuntimeError("not in worker"))
    monkeypatch.setattr(bfs, "_get_emscripten_fs", lambda: failing_fs)
    with pytest.raises(RuntimeError, match="not in worker"):
        bfs.mount_browser_files([_fake_file("a.zip")])
    assert failing_fs.events[-1][0] == "rmdir"


def test_open_browser_files_opens_and_unmounts_after_close(fake_fs, monkeypatch):
    order = []

    class FakeUnderlying:
        def close(self):
            order.append("store.close")

    class FakeBrimFile:
        def __init__(self, path, mode="r", store_type=None):
            order.append(("bls.File", path, mode, store_type))
            self._file = FakeUnderlying()
            self.filename = path

        def close(self):
            self._file.close()

    monkeypatch.setattr(bls, "File", FakeBrimFile)
    orig_unmount = fake_fs.unmount

    def tracked_unmount(mp):
        order.append(("unmount", mp))
        orig_unmount(mp)

    monkeypatch.setattr(fake_fs, "unmount", tracked_unmount)

    opened = bfs.open_browser_files([_fake_file("demo.brim.zip")])
    mountpoint = opened.filename.rsplit("/", 1)[0]

    assert order == [
        ("bls.File", f"{mountpoint}/demo.brim.zip", "r", bls.StoreType.ZIP),
    ]
    assert mountpoint in fake_fs.mounted

    # Closing closes the underlying store BEFORE unmounting, and repeated close is idempotent.
    opened.close()
    opened.close()
    assert order == [
        ("bls.File", f"{mountpoint}/demo.brim.zip", "r", bls.StoreType.ZIP),
        "store.close",
        ("unmount", mountpoint),
        "store.close",
    ]
    assert mountpoint not in fake_fs.mounted


def test_open_browser_files_unmounts_if_brimfile_open_fails(fake_fs, monkeypatch):
    def fail_open(path, mode="r", store_type=None):
        raise ValueError("corrupted brim file")

    monkeypatch.setattr(bls, "File", fail_open)

    with pytest.raises(ValueError, match="corrupted brim file"):
        bfs.open_browser_files([_fake_file("bad.brim.zip")])

    assert fake_fs.mounted == {}
    assert [ev[0] for ev in fake_fs.events] == ["mkdirTree", "mount", "unmount", "rmdir"]


def test_bls_file_input_closes_previous_file_on_switch_and_strips_trailing_slash(tmp_path):
    events = []
    p1 = tmp_path / "one.brim.zarr"
    p2 = tmp_path / "two.brim.zarr"
    bls.File.create(str(p1)).close()
    bls.File.create(str(p2)).close()

    f1 = bls.File(str(p1), mode="r")
    orig_close = f1.close

    def tracked_close():
        events.append("f1.close")
        orig_close()

    f1.close = tracked_close

    f2 = bls.File(str(p2), mode="r")
    # Simulate an S3 URL with trailing slash on filename display
    f2._file.filename = "https://example.org/bucket/two.brim.zarr/"

    file_input = BlsFileInput()
    file_input.__panel__()
    file_input.external_file_update(f1)
    assert events == []

    file_input.external_file_update(f2)
    assert events == ["f1.close"]
    assert file_input._main_card.header[0].object == "File: two.brim.zarr"
    f2.close()


def test_is_pyodide_ui_respects_prerender_env(monkeypatch):
    monkeypatch.delenv("BRIMVIEW_PYODIDE_PRERENDER", raising=False)
    assert environment.is_pyodide_ui() is False

    monkeypatch.setenv("BRIMVIEW_PYODIDE_PRERENDER", "1")
    assert environment.is_pyodide_ui() is True


def test_s3_file_selector_input_and_load_triggers_synchronously_when_loaded(monkeypatch):
    from brimview_widgets.s3file_selector import S3FileSelector

    loaded = []
    selector = S3FileSelector()
    selector.set_update_function(loaded.append)
    monkeypatch.setattr(pn.state, "onload", lambda cb: cb())

    url = "https://livingobjects.ebi.ac.uk/bioimaging-integrator-data/S-BIAD3424/drosophila_LSBM.brim.zarr"
    selector.input_and_load_s3_file(url)

    assert selector.s3_link.value == url
    assert loaded == [url]


def test_parse_query_params_handles_async_location_in_pyodide(monkeypatch):
    import ast
    from pathlib import Path
    from panel.io.location import Location
    from panel.util import edit_readonly

    index_path = Path(__file__).resolve().parents[2] / "src" / "index.py"
    tree = ast.parse(index_path.read_text(encoding="utf-8"))
    func_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "parse_query_params"
    )

    loc = Location()
    monkeypatch.setattr(type(pn.state), "location", property(lambda self: loc))

    ns = {"pn": pn, "use_pyodide_ui": True}
    exec(compile(ast.Module(body=[func_node], type_ignores=[]), "<index.py>", "exec"), ns)
    parse_query_params = ns["parse_query_params"]

    calls = []
    fake_widget = types.SimpleNamespace(input_and_load_s3_file=calls.append)

    # Initial call in pyodide-worker has empty search; watcher should wait for location message.
    parse_query_params(fake_widget)
    assert calls == []

    # Simulate the worker receiving window.location from the main thread.
    url = "https://livingobjects.ebi.ac.uk/bioimaging-integrator-data/S-BIAD3424/drosophila_LSBM.brim.zarr"
    with edit_readonly(loc):
        loc.param.update({"search": f"?S3_loc={url}"})
    assert calls == [url]

    # Subsequent search updates must not re-trigger the initial S3_loc load.
    with edit_readonly(loc):
        loc.param.update({"search": "?S3_loc=https://example.org/other.brim.zarr"})
    assert calls == [url]
