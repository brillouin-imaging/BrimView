# pyright: reportAssignmentType=false
"""
Loading a Zarr dataset that sits in the user's browser (a ``.zip`` file or a ``.zarr`` folder).

Only meant for the Pyodide build, where Python runs in a Web Worker while the page, and therefore
the file dialog, lives on the main thread. The two sides communicate over a per-instance
``BroadcastChannel`` (which structured-clones ``File`` handles lazily without reading them into
RAM, and avoids touching Panel's generated HTML/worker scripts):

    main thread (browser_file_picker.js)                  Pyodide worker (this module)
    ------------------------------------                  ----------------------------
    user clicks a button / drops files
      -> <input type="file">.click()
         (must be synchronous JS: browsers only open
          a file dialog from inside a real click)
      -> channel.postMessage({type: "load_file",  ----->  channel.onmessage (callPromising)
                              files, paths})                -> loader._on_files_picked(files)
                                                              -> open_browser_files(files)
                                                                 -> mount_browser_files (WORKERFS)
                                                                 -> bls.File(mounted_path, mode="r")
                                                              -> loader.process_path_fn(bls_file)

Mounting via Emscripten's ``WORKERFS`` exposes browser ``File`` handles at POSIX paths inside the
worker with zero bytes read upfront (only requested byte ranges are read on demand through
``FileReaderSync``). Nothing is exchanged through a shared Bokeh property and no module-level
global carries the loaded file around: the result of each step is simply the argument of the next.
"""
import uuid
import weakref
from pathlib import Path

import panel as pn
import param
from panel.custom import Child, JSComponent

from .environment import running_from_pyodide
from .logging import logger
from .utils import catch_and_notify
from .widgets import CustomPMuiCard, PathSelectorMixin

_CHANNEL_PREFIX = "brimview-file-picker-"
_MOUNT_ROOT = "/mnt"

# JS factory executed inside the Pyodide worker to bridge a per-instance BroadcastChannel
# into a Python PyProxy using `callPromising` (required by JSPI / `pyodide.ffi.run_sync`).
_ATTACH_CHANNEL_JS = """
(channelName, handler) => {
    const channel = new BroadcastChannel(channelName);
    channel.onmessage = async (event) => {
        const msg = event.data;
        if (!msg || msg.type !== "load_file") return;
        const { files, paths } = msg;
        // Dropped folders: File objects lose their relative path when cloned, so it is sent separately.
        if (paths) {
            files.forEach((file, i) =>
                Object.defineProperty(file, "relativePath", { value: paths[i] })
            );
        }
        try {
            // callPromising provides the JSPI promising entry point needed by run_sync.
            // Python errors are notified from Python (`catch_and_notify`); this catch is for the rest.
            await handler.callPromising(files);
        } catch (error) {
            console.error("[worker] load_file failed:", error);
            channel.postMessage({ type: "file_load_error", message: String(error) });
        }
    };
    return channel;
}
"""


def _get_emscripten_fs():
    """Return Pyodide's Emscripten ``FS`` object."""
    import pyodide_js

    return pyodide_js.FS


def _to_js_mount_options(options: dict):
    """Convert a Python dict of WORKERFS mount options into plain JS objects (not JS Maps)."""
    import js
    from pyodide.ffi import to_js

    return to_js(options, dict_converter=js.Object.fromEntries)


def _extract_relative_path(file_obj) -> str:
    for attr in ("webkitRelativePath", "relativePath"):
        val = getattr(file_obj, attr, None)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_file_name(file_obj) -> str:
    val = getattr(file_obj, "name", "")
    return val if isinstance(val, str) else str(val or "")


def _normalize_rel_path(raw_path: str) -> str:
    normalized = raw_path.replace("\\", "/").lstrip("/")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Invalid relative path in uploaded files: {raw_path!r}")
    return "/".join(parts)


def mount_browser_files(files):
    """
    Mount browser ``File`` object(s) lazily into Emscripten's ``WORKERFS``.

    Supports either a single ``.zip`` ``File`` or the ``File`` entries of a selected/dropped
    Zarr directory. Returns ``(mountpoint, target_path, store_type)``.
    """
    import brimfile as bls

    files_list = list(files)
    if not files_list:
        raise ValueError("No files selected.")

    fs = _get_emscripten_fs()
    mountpoint = f"{_MOUNT_ROOT}/brim_{uuid.uuid4().hex}"
    fs.mkdirTree(mountpoint)

    try:
        if len(files_list) == 1:
            single = files_list[0]
            rel_path = _normalize_rel_path(_extract_relative_path(single))
            if "/" not in rel_path:
                filename = _normalize_rel_path(_extract_file_name(single))
                if not filename or "/" in filename:
                    raise ValueError(f"Invalid file name: {_extract_file_name(single)!r}")
                if not filename.lower().endswith(".zip"):
                    raise ValueError(
                        f"Unsupported file {filename!r}. Please select a .zip file or a .zarr folder."
                    )
                opts = _to_js_mount_options({"files": [single]})
                fs.mount(fs.filesystems.WORKERFS, opts, mountpoint)
                return mountpoint, f"{mountpoint}/{filename}", bls.StoreType.ZIP

        blobs = []
        rel_paths = []
        top_dirs = set()
        for f in files_list:
            raw = _extract_relative_path(f) or _extract_file_name(f)
            rel = _normalize_rel_path(raw)
            if not rel:
                continue
            rel_paths.append(rel)
            top_dirs.add(rel.split("/", 1)[0])
            blobs.append({"name": rel, "data": f})

        if not blobs:
            raise ValueError("No files found in the selected folder.")

        if len(top_dirs) == 1 and all("/" in p for p in rel_paths):
            root_name = next(iter(top_dirs))
            target_path = f"{mountpoint}/{root_name}"
        elif "zarr.json" in rel_paths:
            # User dropped the contents of a Zarr directory directly.
            target_path = mountpoint
        else:
            raise ValueError("Please select or drop a single .zip file or .zarr folder.")

        opts = _to_js_mount_options({"blobs": blobs})
        fs.mount(fs.filesystems.WORKERFS, opts, mountpoint)
        return mountpoint, target_path, bls.StoreType.ZARR
    except Exception:
        try:
            fs.rmdir(mountpoint)
        except Exception as cleanup_err:
            # Best-effort directory cleanup; do not mask the original mount error.
            logger.debug(f"Failed to remove temporary mountpoint {mountpoint}: {cleanup_err}")
        raise


def unmount_browser_files(mountpoint: str) -> None:
    """Unmount a ``WORKERFS`` mountpoint and remove its directory."""
    fs = _get_emscripten_fs()
    try:
        fs.unmount(mountpoint)
    finally:
        try:
            fs.rmdir(mountpoint)
        except Exception as cleanup_err:
            # Best-effort directory removal after unmounting.
            logger.debug(f"Failed to remove unmounted directory {mountpoint}: {cleanup_err}")


def _attach_unmount_on_close(bls_file, mountpoint: str) -> None:
    """Wrap ``bls_file.close`` so closing the file releases its WORKERFS mountpoint."""
    unmounted = False

    def _unmount_once():
        nonlocal unmounted
        if not unmounted:
            unmounted = True
            unmount_browser_files(mountpoint)

    # Prefer closing `bls_file._file` directly so the closure does not reference `bls_file`
    # itself (avoiding a reference cycle and allowing refcount-0 GC to trigger `__del__`).
    underlying = getattr(bls_file, "_file", None)
    if underlying is not None and callable(getattr(underlying, "close", None)):
        def _close():
            try:
                underlying.close()
            finally:
                _unmount_once()
    else:
        original_close = bls_file.close

        def _close():
            try:
                original_close()
            finally:
                _unmount_once()

    # Mark this `bls.File` instance as backed by an ephemeral Pyodide WORKERFS mount
    # so callers (e.g. `BlsFileInput.reload_file`) know that `close()` unmounts the path.
    bls_file._workerfs_mountpoint = mountpoint
    bls_file.close = _close


def open_browser_files(files):
    """
    Mount browser ``File`` objects lazily via Emscripten ``WORKERFS`` and open them as a
    read-only ``brimfile.File``. Pyodide Web Worker only.
    """
    import brimfile as bls

    mountpoint, target_path, store_type = mount_browser_files(files)
    try:
        bls_file = bls.File(target_path, mode="r", store_type=store_type)
    except Exception:
        try:
            unmount_browser_files(mountpoint)
        except Exception as cleanup_err:
            # Best-effort unmount; preserve the original File open exception.
            logger.debug(f"Failed to unmount {mountpoint} after open failure: {cleanup_err}")
        raise

    _attach_unmount_on_close(bls_file, mountpoint)
    return bls_file


def _close_channel(channel, proxy):
    try:
        channel.close()
    finally:
        proxy.destroy()


def _attach_worker_channel(uid: str, loader_ref: "weakref.ReferenceType[CustomJSFileInput]"):
    """Open the worker-side BroadcastChannel for ``uid`` and bind cleanup to GC."""
    import pyodide.code
    import pyodide.ffi

    def _dispatch(files):
        loader = loader_ref()
        if loader is not None:
            loader._on_files_picked(files)

    proxy = pyodide.ffi.create_proxy(_dispatch)
    attach = pyodide.code.run_js(_ATTACH_CHANNEL_JS)
    channel = attach(f"{_CHANNEL_PREFIX}{uid}", proxy)
    return channel, proxy


class BrowserFilePicker(JSComponent):
    """
    Two buttons wired to hidden ``<input type="file">`` elements, see browser_file_picker.js.
    This class only declares what the JS needs; the logic lives in `CustomJSFileInput`.
    """

    uid = param.String(doc="Unique id used to pair this picker with its worker-side BroadcastChannel")
    is_pyodide = param.Boolean(default=False, doc="Whether the worker-side Pyodide channel is active")
    zip_button = Child()
    folder_button = Child()

    _esm = Path(__file__).with_name("browser_file_picker.js")

    @catch_and_notify(prefix="<b>Loading file: </b>")
    def _handle_msg(self, msg):
        # `model.send_msg({error: "..."})` from the JS lands here. (Not `send_event`: that one runs its
        # argument through a DOM-event serializer, which drops custom keys.)
        if "error" in msg:
            raise RuntimeError(msg["error"])


class CustomJSFileInput(PathSelectorMixin, pn.viewable.Viewer):
    """
    Card with two buttons to load a ``.zip`` file or a ``.zarr`` folder from the user's disk.

    Register the callback with ``set_update_function(func)``: it is called with the opened
    ``brimfile.File`` (not with a path, unlike the other selectors).
    """

    def __init__(self, **params):
        super().__init__(**params)
        self._uid = uuid.uuid4().hex
        self._channel_finalizer = None
        if running_from_pyodide:
            channel, proxy = _attach_worker_channel(self._uid, weakref.ref(self))
            self._channel_finalizer = weakref.finalize(self, _close_channel, channel, proxy)
        self._picker = BrowserFilePicker(
            uid=self._uid,
            is_pyodide=running_from_pyodide,
            zip_button=pn.ui.Button(label=".zip file", color="primary", sizing_mode="stretch_width"),
            folder_button=pn.ui.Button(label=".zarr folder", color="primary", sizing_mode="stretch_width"),
            sizing_mode="stretch_width",
        )
        self._card = CustomPMuiCard(
            self._picker,
            collapsed=False,  # In Pyodide people probably will want to open local files
            collapsible=True,
            sizing_mode="stretch_width",
            title="Local data",
            margin=5,
        )

    @catch_and_notify(prefix="<b>Loading file: </b>")
    def _on_files_picked(self, files):
        """Handle the JS ``File`` objects received over the BroadcastChannel."""
        self._after_path_select(open_browser_files(files))

    def __panel__(self):
        return self._card
