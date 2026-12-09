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
                                                              -> open_browser_zarr(files) -> bls.File
                                                              -> loader.process_path_fn(bls_file)

Nothing is exchanged through a shared Bokeh property and no module-level global carries the
loaded file around: the result of each step is simply the argument of the next one.
"""
import uuid
import weakref
from pathlib import Path

import panel as pn
import param
from panel.custom import Child, JSComponent

from .environment import running_from_pyodide
from .utils import catch_and_notify
from .widgets import CustomPMuiCard, PathSelectorMixin

_ZARR_FILE_JS_PATH = Path(__file__).with_name("zarr_file.js")
_CHANNEL_PREFIX = "brimview-file-picker-"

_init_zarr_file = None

# Import the bundled `zarr_file.js`: prefer `./zarr_file.js` co-located with the Pyodide worker
# script (same-origin `'self'`, friendly to strict CSPs without `blob:`), and fall back to a Blob
# module constructed from the `zarr_file.js` packaged inside the `brimview_widgets` wheel.
_LOAD_ZARR_FILE_JS = """
async (bundledSource) => {
    try {
        const siblingUrl = new URL("./zarr_file.js", self.location.href).href;
        return await import(siblingUrl);
    } catch (_err) {
        const blobUrl = URL.createObjectURL(
            new Blob([bundledSource], { type: "text/javascript" })
        );
        try {
            return await import(blobUrl);
        } finally {
            URL.revokeObjectURL(blobUrl);
        }
    }
}
"""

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


def _get_init_zarr_file():
    """
    Lazily dynamically-import ``init_file`` from the bundled ``zarr_file.js`` inside the Pyodide
    worker and cache it for subsequent loads.
    """
    global _init_zarr_file
    if _init_zarr_file is None:
        import pyodide.code
        import pyodide.ffi

        bundled_source = _ZARR_FILE_JS_PATH.read_text(encoding="utf-8")
        load_module = pyodide.code.run_js(_LOAD_ZARR_FILE_JS)
        module = pyodide.ffi.run_sync(load_module(bundled_source))
        _init_zarr_file = module.init_file
    return _init_zarr_file


def open_browser_zarr(sources):
    """
    Open, as a ``brimfile.File``, a Zarr store that the browser can reach. Pyodide only.

    `sources` is whatever ``init_file`` (brimfile's zarr_file.js) accepts: a JS array holding one
    ``.zip`` File, the Files of a picked folder, or a list with a single URL (e.g. ``[s3_url]``).
    """
    import brimfile as bls
    from brimfile.file_abstraction import _zarrFile  # private, but brimfile has no public hook for JS-backed stores

    init_file = _get_init_zarr_file()
    js_zarr = init_file(sources)
    return bls.File(_zarrFile(js_zarr.zarr_file_js, filename=js_zarr.filename))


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
        self._after_path_select(open_browser_zarr(files))

    def __panel__(self):
        return self._card
