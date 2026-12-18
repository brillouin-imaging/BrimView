import brimfile as bls
import holoviews as hv
import numpy as np
import pandas as pd
import panel as pn
import pytest
import xarray as xr

import brimview_widgets.bls_data_visualizer as visualizer_module
from brimview_widgets.bls_data_visualizer import (
    BlsDataVisualizer,
    _sanitize_pixel_sizes,
)
from brimview_widgets.bls_file_input import BlsFileInput


def image_dataset(nx, ny, nz=2, x_step=1, y_step=1):
    data = np.arange(nz * ny * nx).reshape(nz, ny, nx)
    return hv.Dataset(
        xr.DataArray(
            data,
            dims=["z", "y", "x"],
            coords={
                "x": np.arange(nx) * x_step,
                "y": np.arange(ny) * y_step,
                "z": np.arange(nz),
            },
            name="value",
        )
    )


@pytest.fixture
def visualizer():
    hv.extension("bokeh")
    pn.extension(notifications=True)
    widget = BlsDataVisualizer(BlsFileInput())
    widget.__panel__()
    return widget


def test_initial_image_and_label():
    widget = BlsDataVisualizer(BlsFileInput())
    assert widget.label == "Data Analysis visualization"
    np.testing.assert_array_equal(widget.img_data, np.zeros((512, 512)))


def test_initial_image_can_be_supplied():
    image = np.ones((2, 3))
    widget = BlsDataVisualizer(BlsFileInput(), img_data=image)
    np.testing.assert_array_equal(widget.img_data, image)


def test_image_geometry_updates_each_render_and_preserves_zoom(visualizer):
    plots = [hv.renderer("bokeh").get_plot(visualizer._masked_dmap) for _ in range(2)]
    figures = [plot.state for plot in plots]

    visualizer.img_dataset = image_dataset(20, 10)
    for fig in figures:
        assert fig.aspect_ratio == pytest.approx(2)
        assert (fig.x_range.start, fig.x_range.end) == pytest.approx((-0.5, 19.5))
        assert (fig.y_range.start, fig.y_range.end) == pytest.approx((9.5, -0.5))
        assert (fig.x_range.reset_start, fig.x_range.reset_end) == pytest.approx(
            (-0.5, 19.5)
        )
        assert (fig.y_range.reset_start, fig.y_range.reset_end) == pytest.approx(
            (9.5, -0.5)
        )
        fig.x_range.update(start=2, end=8)
        fig.y_range.update(start=4, end=1)

    visualizer.img_axis_3_slice = 1
    for plot, fig in zip(plots, figures):
        assert (fig.x_range.start, fig.x_range.end) == (2, 8)
        assert (fig.y_range.start, fig.y_range.end) == (4, 1)
        image = plot.subplots[("Image", "I")].handles["source"].data["image"][0]
        assert image[0, 0] == 200

    visualizer.autoscale = False
    visualizer.colorrange = (210, 230)
    visualizer.param.trigger("_colorrange_committed")
    for plot, fig in zip(plots, figures):
        mapper = plot.subplots[("Image", "I")].handles["color_mapper"]
        assert (mapper.low, mapper.high) == (210, 230)
        assert (fig.x_range.start, fig.x_range.end) == (2, 8)

    visualizer.img_axis_1 = "z"
    for fig in figures:
        assert fig.aspect_ratio == pytest.approx(0.2)
        assert (fig.x_range.start, fig.x_range.end) == pytest.approx((-0.5, 1.5))
        assert (fig.y_range.start, fig.y_range.end) == pytest.approx((9.5, -0.5))
        assert (fig.x_range.reset_start, fig.x_range.reset_end) == pytest.approx(
            (-0.5, 1.5)
        )
        assert (fig.y_range.reset_start, fig.y_range.reset_end) == pytest.approx(
            (9.5, -0.5)
        )
        assert fig.xaxis[0].axis_label == "z"


def test_physical_pixel_spacing_changes_aspect(visualizer):
    plot = hv.renderer("bokeh").get_plot(visualizer._masked_dmap)
    visualizer.img_dataset = image_dataset(20, 10, x_step=0.5, y_step=2)
    assert plot.state.aspect_ratio == pytest.approx(0.5)
    plot.state.x_range.update(start=1, end=3)
    visualizer.img_dataset = image_dataset(20, 10, x_step=0.5, y_step=2).redim(
        x=hv.Dimension("x", unit="um"),
        y=hv.Dimension("y", unit="um"),
    )
    assert (plot.state.x_range.start, plot.state.x_range.end) == pytest.approx(
        (-0.25, 9.75)
    )


def test_colorbar_label_updates_with_quantity(visualizer):
    plot = hv.renderer("bokeh").get_plot(visualizer._masked_dmap)
    visualizer.img_vunit = hv.Dimension("frequency", unit="GHz")
    visualizer.img_dataset = image_dataset(20, 10)
    colorbar = plot.subplots[("Image", "I")].handles["colorbar"]
    assert colorbar.title == "frequency (GHz)"


def test_interaction_streams_survive_image_updates(visualizer, monkeypatch):
    monkeypatch.setattr(visualizer_module, "_defer_param_update", lambda fn: fn())
    visualizer.img_dataset = image_dataset(8, 4)
    hv.renderer("bokeh").get_plot(visualizer._masked_dmap)
    visualizer.img_axis_3_slice = 1

    tap = visualizer._image_streams[0]
    tap.event(x=2, y=3)
    assert visualizer.dataset_zyx_click == (1, 3, 2)

    if not visualizer_module._GUI_ROI_SELECTION:
        pytest.skip("Lasso selection requires scipy")
    lasso, reset = visualizer._image_streams[1:]
    lasso.event(geometry=np.array([(0, -1), (4, -1), (4, 3), (0, 3)]))
    assert visualizer.mask.shape == (4, 8)
    assert visualizer.mask.values.any()
    reset.event(resetting=True)
    assert visualizer.mask is None


@pytest.mark.parametrize("selected", [False, True])
def test_mask_overlay_has_fixed_color_range_and_transparent_selection(
    visualizer, selected
):
    """
    The overlay is patched in place in the browser, so its colour range must not depend on
    what was drawn first: 0 (not selected) → grey, 1 (selected) → fully transparent.
    """
    visualizer.img_dataset = image_dataset(20, 10)
    if selected:
        mask = np.zeros((10, 20), dtype=bool)
        mask[2:7, 3:10] = True
        visualizer.mask = xr.DataArray(
            mask, dims=["y", "x"], coords={"x": np.arange(20), "y": np.arange(10)}
        )
    else:
        visualizer.mask = None  # the placeholder must be invisible too

    plot = hv.renderer("bokeh").get_plot(visualizer._plot_mask())
    mapper = plot.handles["color_mapper"]
    assert (mapper.low, mapper.high) == (0, 1)
    assert list(mapper.palette) == visualizer_module.MASK_CMAP
    assert mapper.palette[1].endswith("00") and len(mapper.palette[1]) == 9
    assert plot.handles["glyph"].global_alpha == visualizer_module.MASK_ALPHA


@pytest.mark.parametrize(
    "missing",
    [
        None,
        np.nan,
        float("nan"),
        np.float32("nan"),
        np.float64("nan"),
        np.inf,
        -np.inf,
        0,
        0.0,
        -1.5,
        True,
        False,
        pd.NA,
        pd.NaT,
    ],
)
@pytest.mark.parametrize("axis_idx", [0, 1, 2])
def test_sanitize_pixel_sizes_replaces_missing_component(missing, axis_idx):
    raw_values = [1.5, 2.5, 3.5]
    raw_values[axis_idx] = missing

    # Tuple of Metadata.Item (standard brimfile output)
    items = tuple(bls.Metadata.Item(v, "um") for v in raw_values)
    sanitized = _sanitize_pixel_sizes(items)
    for i, item in enumerate(sanitized):
        assert isinstance(item, bls.Metadata.Item)
        if i == axis_idx:
            assert item.value == 1
            assert item.units == "px"
        else:
            assert item.value == raw_values[i]
            assert item.units == "um"

    # Tuple of raw values (legacy / non-Metadata.Item output)
    sanitized_raw = _sanitize_pixel_sizes(tuple(raw_values))
    for i, item in enumerate(sanitized_raw):
        assert isinstance(item, bls.Metadata.Item)
        if i == axis_idx:
            assert item.value == 1
            assert item.units == "px"
        else:
            assert item.value == raw_values[i]
            assert item.units == "Unknown"


def test_sanitize_pixel_sizes_handles_missing_container_and_empty_units():
    for bad_container in (None, (1.0, 2.0), "abc"):
        sanitized = _sanitize_pixel_sizes(bad_container)
        assert [(p.value, p.units) for p in sanitized] == [
            (1, "px"),
            (1, "px"),
            (1, "px"),
        ]

    # Valid numeric values with None / empty / non-string units
    items = (
        bls.Metadata.Item(1.0, None),
        bls.Metadata.Item(2.0, ""),
        bls.Metadata.Item(3.0, np.nan),
    )
    sanitized_units = _sanitize_pixel_sizes(items)
    assert [(p.value, p.units) for p in sanitized_units] == [
        (1.0, None),
        (2.0, None),
        (3.0, None),
    ]


def _create_brim_with_pixel_size(path, px_size, *, shape=(2, 4, 5), with_analysis=True):
    freq = np.linspace(-10, 10, 32)
    psd = np.ones(shape + (len(freq),), dtype=float)
    f = bls.File.create(str(path))
    data = f.create_data_group(psd, freq, px_size, name="Data1")
    if with_analysis:
        peak = dict(
            shift=np.arange(np.prod(shape), dtype=float).reshape(shape) + 5.0,
            shift_units="GHz",
            width=np.full(shape, 0.5),
            width_units="GHz",
            amplitude=np.full(shape, 100.0),
            amplitude_units="a.u.",
            offset=np.full(shape, 10.0),
            offset_units="a.u.",
        )
        data.create_analysis_results_group(peak, name="Fit1")
    f.close()


@pytest.mark.parametrize("with_analysis", [True, False])
@pytest.mark.parametrize(
    "px_size,expected",
    [
        ((None, 2.0, 3.0), [(1, "px"), (2.0, "um"), (3.0, "um")]),
        ((1.5, None, 3.0), [(1.5, "um"), (1, "px"), (3.0, "um")]),
        ((1.5, 2.0, None), [(1.5, "um"), (2.0, "um"), (1, "px")]),
        ((None, None, None), [(1, "px"), (1, "px"), (1, "px")]),
        ((np.nan, 2.0, 3.0), [(1, "px"), (2.0, "um"), (3.0, "um")]),
        ((1.5, np.nan, np.nan), [(1.5, "um"), (1, "px"), (1, "px")]),
    ],
)
def test_visualizer_handles_none_and_nan_pixel_sizes(
    tmp_path, monkeypatch, with_analysis, px_size, expected
):
    hv.extension("bokeh")
    pn.extension(notifications=True)
    monkeypatch.setattr(visualizer_module, "_defer_param_update", lambda fn: fn())

    shown = []

    class Capture:
        def __getattr__(self, kind):
            return lambda message, *args, **kwargs: shown.append((kind, message))

    monkeypatch.setattr(
        type(pn.state), "notifications", property(lambda self: Capture())
    )

    path = tmp_path / "missing_px.brim.zip"
    _create_brim_with_pixel_size(path, px_size, with_analysis=with_analysis)

    file_input = BlsFileInput()
    file_input.__panel__()
    viz = BlsDataVisualizer(file_input)
    viz.__panel__()

    file_input.external_file_update(bls.File(str(path), mode="r"))

    assert [(viz.z_px.value, viz.z_px.units), (viz.y_px.value, viz.y_px.units), (viz.x_px.value, viz.x_px.units)] == expected
    assert [n for n in shown if n[0] in ("warning", "error")] == []

    # Rendering, axis switching, physical-units table, clicking, and toggling all work
    plot = hv.renderer("bokeh").get_plot(viz._masked_dmap)
    assert np.isfinite(plot.state.aspect_ratio)
    assert "None" not in viz._img_dimension_label()

    df = viz.phys_unit_widget()
    assert list(df["physical size"]) == [expected[2][0], expected[1][0], expected[0][0]]
    assert list(df["unit"]) == [expected[2][1], expected[1][1], expected[0][1]]

    viz.img_axis_3_slice = 1
    viz._update_click_param(x=2 * viz.x_px.value, y=1 * viz.y_px.value)
    assert viz.dataset_zyx_click == (1, 1, 2)

    viz.img_axis_1 = "z"
    assert np.isfinite(plot.state.aspect_ratio)

    viz.use_physical_units = False
    assert [(viz.z_px.value, viz.z_px.units), (viz.y_px.value, viz.y_px.units), (viz.x_px.value, viz.x_px.units)] == [
        (1, "px"),
        (1, "px"),
        (1, "px"),
    ]
    assert [n for n in shown if n[0] in ("warning", "error")] == []


def test_download_tiff_returns_bytesio_and_cleans_up_tempdir(tmp_path, monkeypatch):
    """BUG-11: download_tiff streams OME-TIFF via BytesIO and removes its temp directory."""
    import io
    import tempfile
    from pathlib import Path

    hv.extension("bokeh")
    pn.extension(notifications=True)
    monkeypatch.setattr(visualizer_module, "_defer_param_update", lambda fn: fn())

    created_dirs = []
    real_tempdir = tempfile.TemporaryDirectory

    def tracking_tempdir(*args, **kwargs):
        td = real_tempdir(dir=tmp_path)
        created_dirs.append(Path(td.name))
        return td

    monkeypatch.setattr(tempfile, "TemporaryDirectory", tracking_tempdir)

    path = tmp_path / "export.brim.zip"
    _create_brim_with_pixel_size(path, (1.0, 2.0, 3.0), with_analysis=True)

    file_input = BlsFileInput()
    file_input.__panel__()
    viz = BlsDataVisualizer(file_input)
    viz.__panel__()

    try:
        file_input.external_file_update(bls.File(str(path), mode="r"))
        buf = viz.download_tiff()
        assert isinstance(buf, io.BytesIO)
        data = buf.read()
        # Standard TIFF / BigTIFF header starts with little-endian 'II' or big-endian 'MM'
        assert data[:2] in (b"II", b"MM")
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

        # Also verify end-to-end FileDownload transfer works with the BytesIO callback
        viz.result_download._transfer()
        assert viz.result_download.data.startswith("data:image/tiff;base64,")
        assert viz.result_download.filename.endswith(".ome.tif")
        assert len(created_dirs) == 2
        assert not created_dirs[1].exists()
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()

