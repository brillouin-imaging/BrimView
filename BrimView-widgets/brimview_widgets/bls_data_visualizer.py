import io
import math
import numbers
import tempfile
import warnings

import panel as pn
import panel_material_ui as pmui
import param
import holoviews as hv
from holoviews import streams

from pathlib import Path

from .utils import points_in_polygon, loading_spinner, sanitize_filename
try:
    import scipy

    _GUI_ROI_SELECTION = True
except ImportError:
    _GUI_ROI_SELECTION = False


import numpy as np
import xarray as xr

from .logging import logger

import brimfile as bls
from .bls_file_input import BlsFileInput
from .utils import only_on_change, catch_and_notify, notify
from .widgets import CustomPMuiCard
import colorcet as cc
import pandas as pd


# DEBUG
import time

from panel.widgets.base import WidgetBase
from panel.custom import PyComponent


def _defer_param_update(fn):
    """
    Schedule `fn` (which should update one or more params) to run shortly after
    the current callback returns, instead of running it immediately.

    Workaround for HoloViews stream callbacks (Tap/Lasso/PlotReset): a param
    update triggered directly from inside one of these callbacks doesn't reach
    the GUI right away - something downstream (either a Bokeh model lock, or
    some Panel-side batching) holds it back until *after* the callback returns.
    In particular, a `widget.loading = True` set here would only become visible
    once the whole callback had finished, defeating the point of a loading
    indicator.

    Deferring the update via a one-shot periodic callback sidesteps whatever is
    holding it back, so the GUI updates immediately as expected. Verified to
    work with both `panel serve` and `panel convert`.
    """
    pn.state.add_periodic_callback(fn, period=200, count=1)


# What is displayed when the data group has no analysis results (see
# `BlsDataVisualizer._compute_psd_image`): the maximum of each spectrum (PSD).
PSD_IMAGE_DESCRIPTION = "the maximum of each spectrum (PSD)"
NO_ANALYSIS_MESSAGE = (
    "No analysis results present in the file, "
    f"showing {PSD_IMAGE_DESCRIPTION} instead."
)


# Style of the overlay showing the selected region (see `BlsDataVisualizer._plot_mask`):
# unselected pixels (0) are dimmed with a semi-transparent grey, selected pixels (1) are
# fully transparent (an 8-digit hex colour with alpha 00).
MASK_CMAP = ["#808080", "#00000000"]
MASK_ALPHA = 0.6


def _is_valid_pixel_size_value(value) -> bool:
    """Return True if `value` is a finite, positive real number suitable as a pixel size."""
    if isinstance(value, (bool, np.bool_)):
        return False
    if not isinstance(value, (numbers.Real, np.integer, np.floating)):
        return False
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(numeric) and numeric > 0


def _sanitize_pixel_size_item(item) -> bls.Metadata.Item:
    """
    Normalize a single pixel-size component into a valid `bls.Metadata.Item`.

    Missing or invalid values — including `None`, `np.nan`, non-finite or non-positive
    numbers, booleans, and non-numeric values (e.g. `pd.NA`) — fall back to
    `bls.Metadata.Item(1, "px")`.
    """
    if isinstance(item, bls.Metadata.Item):
        value = item.value
        units = item.units
        default_units = None
    else:
        value = item
        units = "Unknown"
        default_units = "Unknown"

    if not _is_valid_pixel_size_value(value):
        return bls.Metadata.Item(1, "px")

    if not isinstance(units, str) or not units:
        units = default_units

    return bls.Metadata.Item(value, units)


def _sanitize_pixel_sizes(
    px_sizes,
) -> tuple[bls.Metadata.Item, bls.Metadata.Item, bls.Metadata.Item]:
    """
    Normalize a 3-component `(z, y, x)` pixel-size sequence into 3 valid `bls.Metadata.Item`s.

    If `px_sizes` itself is `None` or does not have 3 elements, every component falls
    back to `bls.Metadata.Item(1, "px")`.
    """
    if isinstance(px_sizes, (str, bytes)):
        items = []
    else:
        try:
            items = list(px_sizes)
        except TypeError:
            items = []

    if len(items) != 3:
        return (
            bls.Metadata.Item(1, "px"),
            bls.Metadata.Item(1, "px"),
            bls.Metadata.Item(1, "px"),
        )

    return tuple(_sanitize_pixel_size_item(item) for item in items)


def get_linear_colormaps() -> dict:
    """
    Creates the dictionnary of of colorpalettes to be displayed in the app.
    Returns { cmap_human_name : cmap }
    """
    cmap_list = cc.all_original_names(only_aliased=True, not_group="glasbey")
    cmap_name_list = [cc.get_aliases(cmap).split(", ")[0] for cmap in cmap_list]
    cmap_dict = {cmap_name: cc.palette_n[cmap_name] for cmap_name in cmap_name_list}
    # logger.debug(cmap_dict)
    return cmap_dict


class BlsDataVisualizer(WidgetBase, PyComponent):
    """
    Class to display a single data group from the HDF5 file.

    bls_data
        -> result_index
        ->
    """

    # The 3 selectors below are empty (None) when the data group has no analysis results
    result_index = param.ObjectSelector(
        default="Treatment 1",
        objects=["Treatment 1", "Treatment 2", "Treatment 3"],
        allow_None=True,
    )
    result_quantity = param.ObjectSelector(
        default="Shift", objects=["Shift", "Linewidth", "Amplitude"], allow_None=True
    )

    result_peak = param.ObjectSelector(
        default=bls.Data.AnalysisResults.PeakType.average,
        objects=[bls.Data.AnalysisResults.PeakType.average],
        allow_None=True,
    )

    colormap = param.ObjectSelector(default=cc.palette["fire"], objects=cc.palette)
    colorrange = param.Range(default=(0, 1), bounds=None)
    # a parameter controlling whether the autoscale for the color range should be enabled
    autoscale = param.Boolean(default=True)
    # Fired to tell `_plot_data` specifically to redraw with the current `colorrange`.
    # `colorrange` itself keeps updating live (continuously) so the widget and the
    # histogram vlines (`_overlay_histogram`) stay responsive while dragging; only
    # `_plot_data` (the expensive recompute) should wait for this event, which fires
    # once the user releases the colorrange_picker slider (`value_throttled`), or
    # immediately when `colorrange` is set from Python (see `_update_colorrange`).
    _colorrange_committed = param.Event()

    # === **Internal Param**
    #   we need then to pass some signals, but we don't want them to
    #   be diplayed on the UI. Puting precedence=-1 seems to do the trick
    # ===
    # This allows to have Param triggers, to automatically call the correct functions
    bls_data = param.ClassSelector(class_=bls.Data, default=None, allow_refs=True)
    bls_file = param.ClassSelector(
        class_=bls.File, default=None, allow_refs=True
    )  # usefull to keep the reference, in case we want to get some metadata

    bls_analysis = param.ClassSelector(
        class_=bls.Data.AnalysisResults, default=None, precedence=-1
    )

    # The numpy array to be displayed
    img_data = param.Array(default=None, instantiate=False, precedence=-1)
    mask = param.Parameter(default=None, instantiate=False, precedence=-1)

    img_axis_1 = param.Selector(
        default="x", objects=["x", "y", "z"], label="Horizontal axis"
    )
    img_axis_2 = param.Selector(
        default="y", objects=["x", "y", "z"], label="Vertical axis"
    )
    img_axis_3 = param.Selector(default="z", objects=["x", "y", "z"])
    img_axis_3_slice = param.Integer(default=0, label="3rd axis slice selector")
    slices = param.List(default=[0], precedence=-1)
    img_dataset = param.ClassSelector(
        class_=hv.Dataset,
        default=hv.Dataset(
            xr.DataArray(
                np.zeros((1, 250, 250)),  # shape: (z, y, x)
                dims=["z", "y", "x"],
                coords={
                    "x": range(250),
                    "y": range(250),
                    "z": [0],  # 1-length z
                },
                name="value",
            )
        ),
    )
    img_vunit = param.ClassSelector(
        class_=hv.Dimension, default=hv.Dimension("default"), precedence=-1
    )

    # 1px -> physical value conversion
    use_physical_units = param.Boolean(
        default=True,
        label="Use physical units",
        doc="If false, uses pixel indexing. If right, converts the pixel index into the proper physical units",
    )
    x_px = param.ClassSelector(
        class_=bls.Metadata.Item, default=bls.Metadata.Item(1, "px")
    )
    y_px = param.ClassSelector(
        class_=bls.Metadata.Item, default=bls.Metadata.Item(1, "px")
    )
    z_px = param.ClassSelector(
        class_=bls.Metadata.Item, default=bls.Metadata.Item(1, "px")
    )

    # Records where the user clicked on the (main) plot
    # + as a param, allows other function to react to that
    # plot_clicks = param.NumericTuple(length=3, instantiate=False)
    dataset_zyx_click = param.NumericTuple(default=(0, 0, 0))

    def __init__(self, Bh5file: BlsFileInput, **params):

        self.spinner = pmui.CircularProgress(
            value=False, size=20, label="Idle", visible=True
        )

        # Guards `_update_axis_1`/`_update_axis_2` against re-entrant nested
        # calls (see the comment on `_update_axis_1`). Set before super() as
        # a plain instance attribute.
        self._axis_reconciling = False

        # (bls_data, result) of the last `_compute_psd_image` call
        self._psd_image_cache = None

        # Bh5file.param.watch(self._update_data, ["data"])
        # self.get_bh5_file = Bh5file.get_bh5_file
        params.setdefault("img_data", np.zeros((512, 512)))
        self.index = -1

        # self.img_dataset = hv.Dataset(
        #     (range(512), range(512), range(1), np.zeros((1, 512, 512))),
        #     ['x', 'y', 'z'], "value"
        # )
        logger.debug(f"Dataset from init {self.img_dataset}")
        self.histogram = hv.Histogram([])
        # Vlines are driven by a Pipe->DynamicMap instead of being rebuilt as a
        # plain returned object on every `colorrange` change. Pushing the new positions through a stream
        # lets HoloViews/Bokeh patch the existing plot's vline glyphs in
        # place, with no DOM churn, while still tracking the drag live.
        self._vline_pipe = streams.Pipe(data=self.colorrange)
        self._vlines_dmap = hv.DynamicMap(self._make_vlines, streams=[self._vline_pipe])

        params["label"] = "Data Analysis visualization"
        super().__init__(**params)

        # The image and the mask overlay are DynamicMaps created once: when a
        # parameter changes, HoloViews patches the existing Bokeh figure in place
        # instead of replacing it, so the user's zoom/pan is kept.
        self._image_dmap = hv.DynamicMap(self._plot_data)
        self._mask_dmap = hv.DynamicMap(self._plot_mask)
        self._masked_dmap = (self._image_dmap * self._mask_dmap).opts(
            hooks=[self._reset_view_if_needed]
        )
        self._init_image_streams()

        # Explicit annotation, because param and type hinting is not working properly
        self.bls_data: bls.Data = Bh5file.param.data
        self.bls_file: bls.File = Bh5file.param.bls_file

    @pn.depends("loading", watch=True)
    def _on_loading(self):
        loading_spinner(self)  # Call the function from utils.py

    @param.depends("bls_data", watch=True)
    @catch_and_notify(prefix="<b>File loading: </b>")
    def _read_bls_data(self):
        """
        This function is called when the bls_data is changed.

        It will manually call the correct function to update everything.
        Some caching mechanism at the function levels will help to not recompute everything unnecessarily.
        """
        logger.debug("_read_bls_data")
        self.loading = True

        with param.parameterized.batch_call_watchers(self):
            self._update_result_list()  # Read the list of available results
            self._update_result_variable()  # Read the list of available quantities and peaks
            self._update_img_data()  # Read the actual data

            self._autoscale_colorrange()  # Update the colorrange to the new data
            self._update_axis_3()  # Update the 3rd axis slice to the new data
            self._compute_histogram()

        self.loading = False

    @catch_and_notify(prefix="<b>Update results: </b>")
    def _update_result_list(self):
        logger.debug("_update_result_list")
        if self.bls_data is None:
            self.result_index_dropdown.disabled = True
            return

        # Update Analysis
        results_list = self.bls_data.list_AnalysisResults(retrieve_custom_name=True)
        cleaned_results_list = {
            result["custom_name"]: result["index"] for result in results_list
        }
        self.param.result_index.objects = cleaned_results_list
        if not cleaned_results_list:
            # No analysis results in this data group: there is nothing to select.
            # `_update_result_variable` takes care of the rest (see `_update_img_data`
            # for what is displayed instead)
            self.result_index = None
            self.result_index_dropdown.disabled = True
            return
        self.result_index = list(cleaned_results_list.values())[0]
        if len(cleaned_results_list) > 1:
            self.result_index_dropdown.disabled = False
        else:
            self.result_index_dropdown.disabled = True

    @param.depends("result_index", watch=True)  # User IO
    @only_on_change("bls_data", "result_index")
    @catch_and_notify(prefix="<b>Update results: </b>")
    def _update_result_variable(self):
        logger.debug("_update_result_variable")
        if self.bls_data is None:
            self._update_result_selection_state()
            return

        if self.result_index is None:
            # No analysis results in this data group. Make sure that nothing of the
            # previously loaded analysis stays around (it would not match the new data)
            with param.parameterized.batch_call_watchers(self):
                self.bls_analysis = None
                self.param.result_peak.objects = []
                self.result_peak = None
                self.param.result_quantity.objects = []
                self.result_quantity = None
            self._update_result_selection_state()
            return

        # Synchronously update the param variables
        with param.parameterized.batch_call_watchers(self):
            self.bls_analysis = self.bls_data.get_analysis_results(self.result_index)

            # Placeholder until a list_AnalysisQuantites or similar exist
            quantity_list_AS = self.bls_analysis.list_existing_quantities(bls.AnalysisResults.PeakType.AntiStokes)
            quantity_list_S = self.bls_analysis.list_existing_quantities(bls.AnalysisResults.PeakType.Stokes)
            # generate the union of the two lists with elements in the same order 
            # as they appear in the `Quantity` enum (a union would change the order)
            quantity_list = tuple([q for q in bls.AnalysisResults.Quantity if q in quantity_list_AS or q in quantity_list_S])

            # Update peak types
            peak_list = list(self.bls_analysis.list_existing_peak_types())
            if len(peak_list) >= 2:
                # We can only do an average, if we have 2 peaks
                peak_list.insert(0, bls.Data.AnalysisResults.PeakType.average)

            self.param.result_peak.objects = peak_list
            self.result_peak = peak_list[0]
            if len(peak_list) > 1:
                self.result_peak_dropdown.disabled = False
            else:
                self.result_peak_dropdown.disabled = True

            self.param.result_quantity.objects = quantity_list
            self.result_quantity = quantity_list[0]
            if len(quantity_list) > 1:
                self.result_quantity_dropdown.disabled = False
            else:
                self.result_quantity_dropdown.disabled = True
        self._update_result_selection_state()

    def _update_result_selection_state(self):
        """
        Reflect in the "Result display selection" card whether the loaded data group
        has analysis results to choose from.

        Without them, the image is computed from the PSD (see `_update_img_data`), so
        the selection widgets are disabled and the card explains what is shown instead.
        Otherwise the widgets are enabled again: whether each dropdown is actually
        usable depends on how many options it has, which is decided by
        `_update_result_list` and `_update_result_variable`.
        """
        no_analysis = self.bls_data is not None and self.bls_analysis is None
        with pn.io.hold():
            self.result_download.disabled = no_analysis
            self._no_analysis_alert.visible = no_analysis
            if no_analysis:
                self.result_index_dropdown.disabled = True
                self.result_quantity_dropdown.disabled = True
                self.result_peak_dropdown.disabled = True

    @param.depends(
        "result_quantity",  # User IO
        "result_peak",  # User IO
        "use_physical_units",  # User IO
        watch=True,
    )
    @only_on_change(
        "bls_data",
        "bls_analysis",
        "result_quantity",
        "result_peak",
        "use_physical_units",
    )
    @catch_and_notify(prefix="<b>Update image: </b>")
    def _update_img_data(self):
        logger.debug("_update_img_data")
        if self.bls_data is None:
            self.img_data = np.zeros((512, 512))
            return

        if self.bls_analysis is None:
            # No analysis results in this data group: show an image computed from the PSD
            img_data, px_units, vunit = self._compute_psd_image()
            self.img_vunit = vunit
        else:
            (img_data, px_units) = self.bls_analysis.get_image(
                self.result_quantity, self.result_peak
            )
            # img_data = img_data[1, :, :]
            # TODO remove this hack once we have updated brimfile
            target_peak = self.result_peak
            if target_peak == bls.Data.AnalysisResults.PeakType.average:
                target_peak = self.bls_analysis.list_existing_peak_types()[0]

            self.img_vunit = hv.Dimension(
                self.result_quantity.name,
                unit=self.bls_analysis.get_units(self.result_quantity, target_peak),
            )

        # Converting into a holoview Dataset, with the correct dimension and metadata.
        # Any missing/invalid component (None, np.nan, etc.) falls back to 1 px.
        px_units = _sanitize_pixel_sizes(px_units)
        if self.use_physical_units:
            (self.z_px, self.y_px, self.x_px) = px_units
            # There seems to be a bug in the current BLS software, so placeholder
            # self.x_px.units = "um"
            # self.y_px.units = "um"
            # self.z_px.units = "um"
        else:
            (self.z_px, self.y_px, self.x_px) = (
                bls.Metadata.Item(1, "px"),
                bls.Metadata.Item(1, "px"),
                bls.Metadata.Item(1, "px"),
            )
        (z, y, x) = img_data.shape

        # We want a Xarray backed dataset
        xr_data = xr.DataArray(
            img_data,
            dims=["z", "y", "x"],
            coords={
                "x": np.arange(x) * self.x_px.value,
                "y": np.arange(y) * self.y_px.value,
                "z": np.arange(z) * self.z_px.value,
            },
            name="value",
        )

        # We add the correct units in the hv.Dataset metadata
        self.img_dataset = hv.Dataset(xr_data).redim(
            value=self.img_vunit,
            x=hv.Dimension("x", label="x", unit=self.x_px.units),
            y=hv.Dimension("y", unit=self.y_px.units),
            z=hv.Dimension("z", unit=self.z_px.units),
        )

        # self.img_data = img_data[1, :, :]

    def _compute_psd_image(self):
        """
        Image to display when the data group has no analysis results: the maximum
        of each spectrum (PSD).

        Returns
        -------
        (img_data, px_size, vunit)
            `img_data` is a (z, y, x) array (NaN for the pixels without a spectrum),
            `px_size` the pixel size as a tuple of 3 `bls.Metadata.Item` in the order
            (z, y, x) and `vunit` the `hv.Dimension` describing the displayed values.

        The result is cached for the current `bls_data`, since reading the PSD can be
        slow and the image is requested again e.g. when switching physical units.
        """
        cached = self._psd_image_cache
        if cached is not None and cached[0] is self.bls_data:
            return cached[1]

        data = self.bls_data
        # TODO: this loads the whole PSD in memory (as the "(Re-)analyze spectra" tab also does)
        # just to keep the maximum of each spectrum. It could be made more efficient, e.g. by
        # reading the PSD by chunks and keeping only the maximum of each, or by computing it
        # lazily (and not for the whole dataset) in brimfile.
        PSD, _, PSD_units, _ = data.get_PSD_as_spatial_map(broadcast_frequency=False)
        # The PSD is (z, y, x, [parameters], spectrum): the maximum is along the spectrum
        with warnings.catch_warnings():
            # a spectrum with only NaNs gives a NaN pixel, which is what we want
            warnings.simplefilter("ignore", category=RuntimeWarning)
            img_data = np.nanmax(PSD, axis=-1).astype(float)
        while img_data.ndim > 3:
            # Only the first value of any additional parameter is displayed
            img_data = img_data[..., 0]

        # TODO: brimfile doesn't (yet) expose the spatial map and the pixel size of a data
        # group without going through its analysis results, so this reads internal attributes.
        # Sparse data: the pixels without any spectrum are marked with a negative index
        spatial_map = getattr(data, "_spatial_map", None)
        if getattr(data, "_sparse", False) and spatial_map is not None:
            img_data[np.asarray(spatial_map) < 0] = np.nan
        px_size = _sanitize_pixel_sizes(getattr(data, "_spatial_map_px_size", None))

        vunit = hv.Dimension("max_PSD", label="Max PSD", unit=PSD_units)
        result = (img_data, px_size, vunit)
        self._psd_image_cache = (data, result)
        return result

    @param.depends("_update_img_data")
    def phys_unit_widget(self):
        return pd.DataFrame(
            index=["x", "y", "z"],
            data={
                "physical size": [self.x_px.value, self.y_px.value, self.z_px.value],
                "unit": [self.x_px.units, self.y_px.units, self.z_px.units],
            },
        )

    @param.depends("img_axis_1", watch=True)
    def _update_axis_1(self):
        # `_update_axis_1` and `_update_axis_2` can each write the param the
        # other watches (to resolve an axis-1/axis-2 collision), so a change
        # to one can nest synchronously into the other while the first is
        # still running. This currently converges on its own - Param only
        # refires a watcher on an actual value change, and each function
        # always steers the *other* axis to a value different from its own
        # new one - but that safety comes from careful ordering, not from the
        # code guaranteeing it. Making it self-terminating by construction is
        # more robust;
        logger.debug(f"_update_axis_1")
        if self._axis_reconciling:
            return
        self._axis_reconciling = True
        try:
            dims = ["x", "y", "z"]
            # Make sure axis_1 and axis_2 are different
            dims.remove(self.img_axis_1)
            if self.img_axis_1 == self.img_axis_2:
                self.img_axis_2 = dims[0]
            dims.remove(self.img_axis_2)
            self.img_axis_3 = dims[0]
        finally:
            self._axis_reconciling = False

    @param.depends("img_axis_2", watch=True)
    def _update_axis_2(self):
        # See `_update_axis_1` above - same guard, same reason.
        logger.debug(f"_update_axis_2")
        if self._axis_reconciling:
            return
        self._axis_reconciling = True
        try:
            dims = ["x", "y", "z"]
            dims.remove(self.img_axis_2)
            # Make sure axis_1 and axis_2 are different
            if self.img_axis_1 == self.img_axis_2:
                self.img_axis_1 = dims[0]

            dims.remove(self.img_axis_1)
            self.img_axis_3 = dims[0]
        finally:
            self._axis_reconciling = False

    @param.depends("img_axis_3", "_update_img_data", watch=True)
    def _update_axis_3(self):
        logger.debug(f"_update_axis_3")
        self.slices = self.img_dataset.data.coords[
            self.img_axis_3
        ].values.tolist()  # This works because it's an Xarray backed dataset
        self.param.img_axis_3_slice.bounds = (
            0,
            len(self.slices) - 1,
        )
        self.img_axis_3_slice = 0
        self.img_axis_3_slice_widget.fixed_end = len(self.slices) - 1
        self.img_axis_3_slice_widget.fixed_start = 0
        if len(self.slices) > 0:
            self.img_axis_3_slice_widget.disabled = False
        else:
            self.img_axis_3_slice_widget.disabled = True
        logger.debug(
            f"Updating img_axis_3_slice with {self.slices} - value {self.img_axis_3_slice}"
        )

    def _get_datasetslice(self) -> hv.Dataset:
        # Updating the 3rd axis slices, in case we swapped between
        # index and physical units - This doesn't change the length of the list, but it's values
        self.slices = self.img_dataset.data.coords[self.img_axis_3].values.tolist()
        match self.img_axis_3:
            case "x":
                frame = self.img_dataset.select(x=self.slices[self.img_axis_3_slice])
            case "y":
                frame = self.img_dataset.select(y=self.slices[self.img_axis_3_slice])
            case "z":
                frame = self.img_dataset.select(z=self.slices[self.img_axis_3_slice])

        # Reindexing:
        # 1) puts the dimension in the 'correct' order
        # 2) flattens the dataset (3rd axis is non-varying, so it disappears from the kdims) -> we get a 2D array
        return frame.reindex(kdims=[self.img_axis_1, self.img_axis_2])

    def _img_dimension_label(self):
        if self.use_physical_units:
            match self.img_axis_3:
                case "x":
                    unit = self.x_px.units
                case "y":
                    unit = self.y_px.units
                case "z":
                    unit = self.z_px.units
        else:
            unit = "px"
        label = f"{self.img_axis_1}{self.img_axis_2}-{self.img_axis_3}:{self.slices[self.img_axis_3_slice]}{unit or ''}"
        return label

    # Clearing the mask is deliberately its own watcher, not something
    # `_plot_data` does itself. `_plot_data` and `_plot_mask` are combined in
    # `_masked_dmap`, so if `_plot_data` set `mask` directly, that write
    # would re-enter `_plot_data` while the outer call
    # is still on the stack (mask is a dependency of `_plot_mask`).
    @param.depends(
        "img_dataset",
        "_update_axis_1",
        "_update_axis_2",
        "_update_axis_3",
        "img_axis_3_slice",
        watch=True,
    )
    @only_on_change(
            "img_dataset",
            "img_axis_1",
            "img_axis_2",
            "img_axis_3_slice",
        )
    def _reset_mask_on_replot(self):
        logger.debug(f"_reset_mask_on_replot")
        self._reset_mask(True)

    @(
        param.depends(
            "img_dataset",  # variable
            "_update_axis_1",  # func
            "_update_axis_2",  # func
            "_update_axis_3",  # func
            "img_axis_3_slice",  # variable
            "colormap",  # variable
            "_colorrange_committed",  # fires on colorrange_picker release, or immediately from python (autoscale)
            watch=False,  # This function returns something
        )
    )
    @only_on_change(
        "img_dataset",
        "img_axis_1",
        "img_axis_2",
        "img_axis_3_slice",
        "colormap",
        "colorrange",
    )
    def _plot_data(self):
        """
        When one of the parameter changes, we recreate the correct plot.

        If this appears to be to slow/expensive, we could try to replace this by some streams.pipe
        We don't really have a stream of data, so we don't really need streams.pipe.
        """
        logger.debug("_plot_data")
        frame = self._get_datasetslice()
        img = hv.Image(frame)

        if self.bls_data is None:
            title = "Load data"
        elif self.bls_analysis is None:
            # No analysis results: the image is computed from the PSD
            title = f"{self.bls_data.get_name()}/PSD maximum ({self._img_dimension_label()})"
        elif self.result_peak is None:
            title = "Load data"
        else:
            # title = f"{self.bls_data.get_name()}/{self.bls_analysis.get_name()}/{self.result_peak} "
            title = f"{self.bls_data.get_name()}/{self.bls_analysis.get_name()}/{self.result_peak} ({self._img_dimension_label()})"

        if _GUI_ROI_SELECTION:
            tools = ["hover", "tap", "lasso_select"]
        else:
            tools = ["hover", "tap"]
            logger.warning("Matplotlib not found, lasso selection disabled.")

        img = img.opts(
            invert_yaxis=True,  # origin at the top left, as usual for images
            cmap=self.colormap,
            colorbar=True,
            clim=self.colorrange,
            clabel=self._colorbar_label(),  # Mimics the hover tool display
            hooks=[self._update_colorbar_label],
            aspect="equal",
            data_aspect=1,
            axiswise=True,  # Give independent axis
            # Not `framewise`: the ranges must not be recomputed on every update,
            # otherwise the user's zoom is lost (see `_reset_view_if_needed`)
            tools=tools,
            title=title,
            # padding=0.2,
            # repsonsive is not exactly working as expected, and breaks a bit the whole thing
            # See for example: https://github.com/holoviz/panel/issues/5054
            responsive=True,
        )

        return img

    def _colorbar_label(self) -> str:
        # The unit is not always known (e.g. the PSD of a file may not have one)
        if self.img_vunit.unit:
            return f"{self.img_vunit.label} ({self.img_vunit.unit})"
        return self.img_vunit.label

    def _update_colorbar_label(self, plot, element):
        # HoloViews updates the color mapper but not an existing colorbar title.
        colorbar = plot.handles.get("colorbar")
        if colorbar is not None:
            colorbar.title = self._colorbar_label()

    def _reset_view_if_needed(self, plot, element):
        """
        Bokeh hook of the image overlay: runs on the first render and on every update.

        The user's zoom/pan is kept when only the *values* change (slice, quantity,
        colormap, colour range, ...). It is reset (together with the target of the
        Reset tool) when the displayed axes or the extent of the image change, since
        the old zoom then points at a meaningless region (and the aspect ratio changes).
        """
        image = element.get(0)
        extent = tuple(image.bounds.lbrt())  # (left, bottom, right, top)
        key = (tuple((dim.name, dim.unit) for dim in image.kdims), extent)
        previous = getattr(plot, "_brimview_view_key", None)
        if previous == key:
            return
        plot._brimview_view_key = key
        left, bottom, right, top = extent
        fig = plot.state
        # HoloViews preserves the initial responsive aspect ratio on DynamicMap
        # updates, even when the image's physical dimensions change.
        fig.aspect_ratio = abs((right - left) / (top - bottom))
        if previous is None:
            return

        # The y axis may be inverted (start > end): keep its orientation
        if fig.y_range.start > fig.y_range.end:
            bottom, top = top, bottom
        fig.x_range.update(start=left, end=right, reset_start=left, reset_end=right)
        fig.y_range.update(start=bottom, end=top, reset_start=bottom, reset_end=top)

    def _init_image_streams(self):
        """
        Streams recording the user's interaction with the image.

        They are attached to the (persistent) `_image_dmap`, not to the element
        returned by `_plot_data`, so they keep working when the plot is updated
        in place, and nothing has to be re-created on every redraw.
        """
        tap = streams.Tap(source=self._image_dmap, x=np.nan, y=np.nan)
        tap.add_subscriber(self._update_click_param)
        self._image_streams = [tap]

        if _GUI_ROI_SELECTION:
            lasso = streams.Lasso(source=self._image_dmap)
            lasso.add_subscriber(self._create_mask_from_lasso)

            reset_stream = streams.PlotReset(source=self._image_dmap)
            reset_stream.add_subscriber(
                lambda resetting: self._reset_mask(resetting=resetting)
            )
            # keep references to the streams, so they are not garbage collected
            self._image_streams += [lasso, reset_stream]

    def _reset_mask(self, resetting=True):
        """
        Reset the selection mask to None.

        Parameters
        ----------
        resetting : bool
            Indicates if the reset is triggered by a user action.
            Needed to match the signature of the PlotReset stream.
            Not actually used.
        """
        logger.debug("Resetting selection mask")
        self.mask = None

    def _create_mask_from_lasso(self, geometry):
        # Coordinates of the currently displayed image (read now, not at render time,
        # since the stream outlives individual renders)
        x_coords = self.img_dataset.data.coords[self.img_axis_1].values.tolist()
        y_coords = self.img_dataset.data.coords[self.img_axis_2].values.tolist()
        mask_shape = (x_coords, y_coords)

        def lasso_to_mask(lasso_xy, coordinates_xy):
            """
            Convert a lasso polygon into a boolean pixel mask.

            Parameters
            ----------
            lasso_xy : (N, 2) array
                Polygon vertices in (x, y) data coordinates
            coordinates_xy : tuple
                (x_coords, y_coords) coordinates of the image

            Returns
            -------
            mask : (ny, nx) bool array
                True for pixels inside the lasso
            """
            nx, ny = (len(coordinates_xy[0]), len(coordinates_xy[1]))

            # Pixel centers
            xv, yv = np.meshgrid(coordinates_xy[0], coordinates_xy[1])  # yx coordinates
            points = np.column_stack([xv.ravel(), yv.ravel()])

            mask = points_in_polygon(points, lasso_xy)
            mask = mask.reshape((ny, nx))
            mask = xr.DataArray(
                mask,
                dims=[
                    "y",
                    "x",
                ],  # This should be fine, because that's what hv.Image expects
                coords={
                    "x": coordinates_xy[0],
                    "y": coordinates_xy[1],
                },
                name="value",
            )

            return mask

        logger.debug("Updating selection mask")

        def _apply():
            self.mask = lasso_to_mask(geometry, mask_shape)

        _defer_param_update(_apply)

    @(
        param.depends(
            "mask",  # variable
        )
    )
    def _plot_mask(self):
        """
        Return an HoloViews Image overlay of the current mask.

        The mask should be a boolean array of the same shape as the image.
        True pixels (the selected region) are fully transparent, so the image is
        displayed unaltered there; False pixels are dimmed with a semi-transparent grey.
        """
        logger.debug(f"_plot_mask")
        if self.mask is None:
            # Nothing to overlay: a dummy image whose only pixel is transparent.
            mask_data = np.ones((1, 1), dtype=int)
        else:
            # Convert boolean mask to 0/1
            mask_data = self.mask.astype(int)[::-1]

        # `clim` must be explicit: the overlay is patched in place on the existing
        # Bokeh glyph, and the colour mapper otherwise keeps the range computed for
        # whatever was drawn first (e.g. the dummy image above), which maps *every*
        # pixel to the same colour.
        return hv.Image(mask_data).opts(
            cmap=MASK_CMAP,  # 0 → grey (not selected), 1 → transparent (selected)
            clim=(0, 1),
            alpha=MASK_ALPHA,  # opacity of the grey
            tools=[],  # no tools for mask
        )

    def _update_click_param(self, x, y):
        """
        This function takes the (x,y) coordinate from a click on the displayed picture,
        and converts it back into the (z,y,z) coordinates of the dataset
        """
        logger.debug(f"Clicked {time.time()}")

        # Getting (z, y, x) in the choosen coordinate system (either px or real_units)
        horizontal_coord = x
        vertical_coord = y
        match self.img_axis_1:
            case "x":
                x = horizontal_coord
            case "y":
                y = horizontal_coord
            case "z":
                z = horizontal_coord

        match self.img_axis_2:
            case "x":
                x = vertical_coord
            case "y":
                y = vertical_coord
            case "z":
                z = vertical_coord

        match self.img_axis_3:
            # self.img_axis_3_slice is an index, so we need to convert it into the units used
            case "x":
                x = self.img_axis_3_slice * self.x_px.value
            case "y":
                y = self.img_axis_3_slice * self.y_px.value
            case "z":
                z = self.img_axis_3_slice * self.z_px.value

        def _apply():
            self.dataset_zyx_click = (
                round(z / self.z_px.value),
                round(y / self.y_px.value),
                round(x / self.x_px.value),
            )
            def _format_coord(axis, coord, px):
                return f"{axis}={coord:.2f} {px.units}" if px.units else f"{axis}={coord:.2f}"

            unit = (
                f"({_format_coord('z', z, self.z_px)}, "
                f"{_format_coord('y', y, self.y_px)}, "
                f"{_format_coord('x', x, self.x_px)})"
            )
            index = f"(z={ self.dataset_zyx_click[0]}, y={ self.dataset_zyx_click[1]}, x={self.dataset_zyx_click[2]})"
            user_msg = f"Clicked on pixel: \n 🌍: {unit} \n 🔢: {index}"
            logger.info(user_msg)
            notify("info", user_msg)

        _defer_param_update(_apply)

    @(
        param.depends(
            "img_dataset",  # variable
            "_update_axis_1",  # func
            "_update_axis_2",  # func
            "_update_axis_3",  # func
            "img_axis_3_slice",  # variable",
            watch=True,
        )
    )
    @only_on_change(
        # NOTE: only_on_change compares raw attribute values with `!=`. Passing
        # method names here (as the outer @param.depends does, to piggyback on
        # their own dependency lists) doesn't work for that: two bound-method
        # objects for the same instance always compare equal in Python, so
        # such an entry can never register as "changed" and is dead weight.
        # List the actual params that `_get_datasetslice()` reads instead.
        "img_dataset",
        "img_axis_1",
        "img_axis_2",
        "img_axis_3",
        "img_axis_3_slice",
    )
    def _compute_histogram(self):
        # Seperate function, so we don't recompute the histogram
        # unless necessary
        logger.debug(f"_compute_histogram")
        frame = self._get_datasetslice()
        self.histogram = frame.hist(adjoin=False)

    @param.depends(
        "bls_file", watch=True
    )  # always update the colorange when a new file is loaded
    @only_on_change(
        # See the note in `_compute_histogram` above: method names never
        # register as "changed" here, so list the real params instead.
        "img_dataset",
        "img_axis_1",
        "img_axis_2",
        "img_axis_3",
        "img_axis_3_slice",
    )
    def _update_colorrange(self):
        logger.debug(f"_update_colorrange")
        frame = self._get_datasetslice()
        self.param.colorrange.bounds = frame.range(frame.vdims[0])
        self.colorrange = frame.range(frame.vdims[0])
        # This is a python-driven change (not a user drag), so _plot_data
        # should redraw immediately rather than waiting for a slider release.
        self.param.trigger("_colorrange_committed")

    # this function only updates the colorange
    # if autoscale is on
    @(
        param.depends(
            "img_dataset",  # variable
            "_update_axis_1",  # func
            "_update_axis_2",  # func
            "_update_axis_3",  # func
            "img_axis_3_slice",  # variable",
            watch=True,
        )
    )
    def _autoscale_colorrange(self):
        if self.autoscale:
            self._update_colorrange()

    def _make_vlines(self, data):
        """Build the vline overlay from the current pipe data (a (lo, hi) tuple)."""
        lo, hi = data
        return hv.Overlay(
            [
                hv.VLine(lo).opts(color="red", line_dash="dotted").opts(axiswise=True),
                hv.VLine(hi).opts(color="red", line_dash="dotted").opts(axiswise=True),
            ]
        ).opts(axiswise=True)

    @param.depends("colorrange", watch=True)
    def _push_colorrange_to_vlines(self):
        # Cheap: just pushes new data through the pipe, which patches the
        # already-rendered vline glyphs in place (see `_vline_pipe` in
        # `__init__`). Deliberately NOT part of `_overlay_histogram`'s own
        # dependency list below, so dragging the slider never causes
        # `pn.pane.HoloViews` to treat the histogram pane as returning a new
        # object.
        logger.debug(f"_push_colorrange_to_vlines")
        self._vline_pipe.send(self.colorrange)

    @param.depends("_compute_histogram")
    def _overlay_histogram(self):
        return (self.histogram * self._vlines_dmap).opts(axiswise=True)

    def download_tiff(self):
        """
        Converts the current selected and displayed data into an OME-TIFF buffer.

        The file is written inside a short-lived temporary directory, read into an
        in-memory ``io.BytesIO`` buffer, and the temporary directory is immediately
        removed before returning the buffer to ``pn.ui.FileDownload``.
        """
        if self.bls_data is None or self.bls_analysis is None:
            # (the export button is disabled in these cases, see `_update_result_selection_state`)
            logger.error("No data or no analysis results loaded, cannot download tiff")
            return

        # Extract the basename across POSIX/Windows/URL separators and sanitize every untrusted segment
        # (custom data/analysis group names inside `.brim` files may otherwise contain `/` or `..`).
        raw_file_name = str(self.bls_file.filename).rstrip("/\\")
        bls_file_name = sanitize_filename(
            raw_file_name.replace("\\", "/").split("/")[-1],
            default="file",
        )
        data_name = sanitize_filename(self.bls_data.get_name(), default="data")
        analysis_name = sanitize_filename(self.bls_analysis.get_name(), default="analysis")
        peak_name = sanitize_filename(self.result_peak.name, default="peak")
        filename = sanitize_filename(
            f"{bls_file_name}_{data_name}_{analysis_name}_{peak_name}.ome.tif"
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir).resolve()
            file_path_obj = (tmpdir_path / filename).resolve()
            if not file_path_obj.is_relative_to(tmpdir_path) or file_path_obj == tmpdir_path:
                raise ValueError(f"Refusing to write outside temporary export directory: {filename!r}")
            file_path = str(file_path_obj)

            logger.info(f"Saving tiff to {file_path}")
            saved_path = self.bls_analysis.save_image_to_OMETiff(
                self.result_quantity, self.result_peak, index=0, filename=file_path
            )
            saved_path_obj = Path(saved_path).resolve()
            if not saved_path_obj.is_relative_to(tmpdir_path) or not saved_path_obj.is_file():
                raise ValueError(
                    f"Unexpected OME-TIFF export path outside temporary directory: {saved_path!r}"
                )
            logger.info(f"Saved tiff to {saved_path_obj}")
            tiff_bytes = saved_path_obj.read_bytes()

        self.result_download.filename = filename
        return io.BytesIO(tiff_bytes)

    def __panel__(self):
        """Use some fancier widget for some parameters"""

        self.result_index_dropdown = pmui.Select.from_param(
            self.param.result_index, width=150
        )
        self.result_quantity_dropdown = pmui.Select.from_param(
            self.param.result_quantity, width=150
        )
        self.result_peak_dropdown = pmui.Select.from_param(
            self.param.result_peak, width=150
        )

        self.result_download = pn.ui.FileDownload(
            label="Export as OME-tiff",
            filename="brimview_default.tiff",
            color="primary",
            auto=True,
            callback=self.download_tiff,
        )

        # Explains why the selection above is disabled when the file has no analysis
        # results (see `_update_result_selection_state`). A visible message rather than
        # a tooltip: the tooltip of a disabled widget is never shown.
        self._no_analysis_alert = pn.ui.Alert(
            object=NO_ANALYSIS_MESSAGE,
            severity="info",  # (the default one is "success")
            visible=False,
            sizing_mode="stretch_width",
            margin=5,
        )

        self.result_options = CustomPMuiCard(
            self._no_analysis_alert,
            pn.ui.FlexBox(
                self.result_index_dropdown,
                self.result_quantity_dropdown,
                self.result_peak_dropdown,
                self.result_download,
            ),
            title="Result display selection",
            collapsed=False,
            collapsible=True,
            sizing_mode="stretch_width",
            margin=5,
        )

        colormap_picker = pn.widgets.ColorMap.from_param(
            self.param.colormap, options=get_linear_colormaps(), ncols=3
        )
        autoscale_checkbox = pmui.Checkbox.from_param(
            self.param.autoscale, label="Autoscale"
        )
        # `colorrange` stays a plain, live, two-way `.from_param()` link: it's
        # also assigned directly from Python (`_update_colorrange`, autoscale),
        # and passing `throttled=True` here would make that link try to push
        # Python-side updates into the widget's `value_throttled` too, which
        # panel-material-ui's RangeSlider declares read-only, raising
        # "TypeError: Read-only parameter 'value_throttled' cannot be
        # modified" as soon as autoscale changes `colorrange`.
        #
        # `colorrange` itself is intentionally NOT throttled, so the widget
        # stays responsive and the vlines keep tracking the drag live (via
        # `_push_colorrange_to_vlines`/`_vline_pipe`, see `__init__` and
        # `_overlay_histogram` - a plain `colorrange` dependency there used to
        # rebuild the whole histogram+vlines plot on every drag pixel, which
        # was enough DOM churn to make the browser jump-scroll to the top).
        # Only `_plot_data` (the expensive recompute) waits for a release: it
        # depends on `_colorrange_committed` instead of `colorrange` (see its
        # definition), which we fire here only once the drag ends.
        colorrange_picker = pmui.RangeSlider.from_param(
            self.param.colorrange,
            start=0,
            end=1,
            step=0.01,
            disabled=self.autoscale,
        )

        def _commit_colorrange(event):
            self.param.trigger("_colorrange_committed")

        colorrange_picker.param.watch(_commit_colorrange, "value_throttled")

        rendering_options = CustomPMuiCard(
            pn.ui.FlexBox(
                colormap_picker,
                autoscale_checkbox,
                colorrange_picker,
                pn.ui.HoloViews(self._overlay_histogram),
                align_items="center",
            ),
            title="Rendering options",
            collapsed=True,
            collapsible=True,
            sizing_mode="stretch_width",
            margin=5,
        )

        # add a callback function which is called when the
        # autoscale_checkbox is toggled
        @param.depends(self.param.autoscale, watch=True)
        def autoscale_toggled(value):
            self.param.autoscale = value
            colorrange_picker.disabled = self.autoscale

        # Seems like we need to manually update the widget's bounds
        self.img_axis_3_slice_widget = pmui.EditableIntSlider.from_param(
            self.param.img_axis_3_slice,
            format="0",
            label="3rd axis",
            width=150,
            fixed_end=0,
            fixed_start=0,  # These will be updated in _update_axis_3
            disabled=True,
            margin=5,
            inline_layout=True,
            size="small"
        )
        axis_options = CustomPMuiCard(
            pn.ui.FlexBox(
                # RadioButton has no working name
                pmui.Select.from_param(self.param.img_axis_1, width=150),
                pmui.Select.from_param(self.param.img_axis_2, width=150),
                pn.ui.Column(
                    pmui.Select.from_param(
                        self.param.img_axis_3, disabled=True, width=150
                    ),
                ),
                pmui.Checkbox.from_param(self.param.use_physical_units),
                self.phys_unit_widget,
            ),
            title="Axis options",
            collapsed=True,
            collapsible=True,
            sizing_mode="stretch_width",
            margin=5,
        )

        main_card = CustomPMuiCard(
            pn.ui.Row(self.img_axis_3_slice_widget, align="center"),
            # wrap the HoloViews pane in a Column to circumvent the bug https://github.com/panel-extensions/panel-material-ui/issues/548
            pn.ui.Column(
                pn.ui.HoloViews(self._masked_dmap, sizing_mode="stretch_width"),
            ),
            self.result_options,
            axis_options,
            rendering_options,
            title=self.label,
            spinner=self.spinner,
        )
        return main_card
