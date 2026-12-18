import brimfile as bls
import holoviews as hv
import numpy as np
import pandas as pd
import panel as pn
import pytest

import brimview_widgets.bls_data_visualizer as visualizer_module
from brimview_widgets.bls_data_visualizer import BlsDataVisualizer
from brimview_widgets.bls_file_input import BlsFileInput
from brimview_widgets.bls_spectrum import BlsSpectrumVisualizer
from brimview_widgets.models import BlsProcessingModels, CurveFitModel

FREQ = np.linspace(-10, 10, 128)
PIXEL_SIZE_UM = (1.0, 2.0, 3.0)


def _make_brim_file(
    path,
    *,
    shape=(1, 3, 4),
    anti_stokes_offset="omit",
    stokes_offset="omit",
    include_amplitude=True,
    with_analysis=True,
    nan_psd_indices=(),
    nan_freq_indices=(),
    fit_model=bls.Data.AnalysisResults.FitModel.Lorentzian,
):
    z, y, x = np.meshgrid(*(range(n) for n in shape), indexing="ij")
    shift = 5.0 + 0.1 * y + 0.05 * x
    width = np.full(shape, 0.6)
    amplitude = (400.0 + 20.0 * y + 10.0 * x + 0.0 * z).astype(float)

    as_offset_val = 0.0 if anti_stokes_offset == "omit" else np.nan_to_num(anti_stokes_offset, nan=0.0)
    s_offset_val = 0.0 if stokes_offset == "omit" else np.nan_to_num(stokes_offset, nan=0.0)

    freq = FREQ.copy()
    psd = (
        CurveFitModel.lorentzian(freq, as_offset_val, amplitude[..., None], shift[..., None], width[..., None])
        + CurveFitModel.lorentzian(freq, s_offset_val, amplitude[..., None], -shift[..., None], width[..., None])
    )
    if nan_psd_indices:
        psd[..., list(nan_psd_indices)] = np.nan
    if nan_freq_indices:
        freq[list(nan_freq_indices)] = np.nan

    def make_peak(sign, offset_spec):
        peak = dict(
            shift=sign * shift,
            shift_units="GHz",
            width=width,
            width_units="GHz",
        )
        if include_amplitude:
            peak["amplitude"] = amplitude
            peak["amplitude_units"] = "a.u."
        if offset_spec != "omit":
            peak["offset"] = np.full(shape, offset_spec, dtype=float)
            peak["offset_units"] = "a.u."
        return peak

    f = bls.File.create(str(path))
    data = f.create_data_group(psd, freq, PIXEL_SIZE_UM, name="Data1")
    if with_analysis:
        data.create_analysis_results_group(
            make_peak(1, anti_stokes_offset),
            make_peak(-1, stokes_offset),
            name="Fit1",
            fit_model=fit_model,
        )
    f.close()
    return shift, width, amplitude


@pytest.fixture
def spectrum_env(monkeypatch):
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

    file_input = BlsFileInput()
    file_input.__panel__()
    visualizer = BlsDataVisualizer(file_input)
    visualizer.__panel__()
    spectrum = BlsSpectrumVisualizer(visualizer, dark_theme=False)
    spectrum.__panel__()

    class Env:
        notifications = shown

        @staticmethod
        def load(path):
            file_input.external_file_update(bls.File(str(path), mode="r"))

        @staticmethod
        def click(z=0, y=0, x=0):
            visualizer.img_axis_3_slice = z
            visualizer._update_click_param(
                x=x * PIXEL_SIZE_UM[2], y=y * PIXEL_SIZE_UM[1]
            )

        @staticmethod
        def problems():
            return [n for n in shown if n[0] in ("warning", "error")]

    Env.file_input = file_input
    Env.visualizer = visualizer
    Env.spectrum = spectrum
    return Env


def test_saved_fit_assumes_zero_when_offset_dataset_is_missing(spectrum_env, tmp_path):
    path = tmp_path / "no_offset.brim.zip"
    shift, width, amplitude = _make_brim_file(
        path, anti_stokes_offset="omit", stokes_offset="omit"
    )

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=1, x=2)
    overlay = spectrum_env.spectrum.plot_spectrum()

    # Acquired points + AntiStokes curve + Stokes curve
    assert len(overlay) == 3
    assert spectrum_env.problems() == []
    hv.renderer("bokeh").get_plot(overlay)

    curves = {el.label: el for el in overlay if isinstance(el, hv.Curve)}
    as_curve = curves["Fitted Lorentzian (AntiStokes)"]
    s_curve = curves["Fitted Lorentzian (Stokes)"]

    x_vals = as_curve.dimension_values(0)
    expected_as = CurveFitModel.lorentzian(
        x_vals, 0.0, amplitude[0, 1, 2], shift[0, 1, 2], width[0, 1, 2]
    )
    expected_s = CurveFitModel.lorentzian(
        x_vals, 0.0, amplitude[0, 1, 2], -shift[0, 1, 2], width[0, 1, 2]
    )
    np.testing.assert_allclose(as_curve.dimension_values(1), expected_as)
    np.testing.assert_allclose(s_curve.dimension_values(1), expected_s)

    # Saved-fit table shows 0 (not NaN) for offset
    table_df = spectrum_env.spectrum.saved_fit.fitted_parameters.set_index(
        ["Peak", "Parameter"]
    )
    assert table_df.loc[("AntiStokes", "offset"), "Value"] == 0
    assert table_df.loc[("Stokes", "offset"), "Value"] == 0

    # CSV export also includes the fitted curves with offset=0
    csv_df = pd.read_csv(spectrum_env.spectrum.csv_export(), comment="#")
    assert set(["Frequency", "PSD", "AntiStokes", "Stokes"]).issubset(csv_df.columns)
    np.testing.assert_allclose(
        csv_df["AntiStokes"].to_numpy(),
        CurveFitModel.lorentzian(
            FREQ, 0.0, amplitude[0, 1, 2], shift[0, 1, 2], width[0, 1, 2]
        ),
    )


def test_saved_fit_per_peak_offset_mixes_present_and_missing(spectrum_env, tmp_path):
    path = tmp_path / "mixed_offset.brim.zip"
    shift, width, amplitude = _make_brim_file(
        path, anti_stokes_offset=25.0, stokes_offset="omit"
    )

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=2, x=1)
    overlay = spectrum_env.spectrum.plot_spectrum()

    assert len(overlay) == 3
    assert spectrum_env.problems() == []

    curves = {el.label: el for el in overlay if isinstance(el, hv.Curve)}
    as_curve = curves["Fitted Lorentzian (AntiStokes)"]
    s_curve = curves["Fitted Lorentzian (Stokes)"]

    x_vals = as_curve.dimension_values(0)
    np.testing.assert_allclose(
        as_curve.dimension_values(1),
        CurveFitModel.lorentzian(
            x_vals, 25.0, amplitude[0, 2, 1], shift[0, 2, 1], width[0, 2, 1]
        ),
    )
    np.testing.assert_allclose(
        s_curve.dimension_values(1),
        CurveFitModel.lorentzian(
            x_vals, 0.0, amplitude[0, 2, 1], -shift[0, 2, 1], width[0, 2, 1]
        ),
    )


@pytest.mark.parametrize(
    "missing_offset",
    [None, np.nan, float("nan"), np.float32("nan"), np.float64("nan"), pd.NA],
)
def test_saved_fit_and_auto_refit_assume_zero_for_none_or_nan_offset(
    spectrum_env, tmp_path, missing_offset
):
    path = tmp_path / "nan_offset.brim.zip"
    shift, width, amplitude = _make_brim_file(
        path, anti_stokes_offset=np.nan, stokes_offset=-7.5
    )

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=1, x=1)

    # Override the AntiStokes offset item with the exact missing representation under test
    spectrum_env.spectrum.results_at_point = {
        **spectrum_env.spectrum.results_at_point,
        "Offset": {
            **spectrum_env.spectrum.results_at_point["Offset"],
            "AntiStokes": bls.Metadata.Item(missing_offset, "a.u."),
        },
    }

    spectrum_env.spectrum.auto_refit._process_switch.value = True
    overlay = spectrum_env.spectrum.plot_spectrum()

    # Acquired points + 2 saved-fit curves + 1 auto-refit curve
    assert len(overlay) == 4
    assert spectrum_env.problems() == []

    curves = {el.label: el for el in overlay if isinstance(el, hv.Curve)}
    as_curve = curves["Fitted Lorentzian (AntiStokes)"]
    s_curve = curves["Fitted Lorentzian (Stokes)"]
    x_vals = as_curve.dimension_values(0)

    np.testing.assert_allclose(
        as_curve.dimension_values(1),
        CurveFitModel.lorentzian(
            x_vals, 0.0, amplitude[0, 1, 1], shift[0, 1, 1], width[0, 1, 1]
        ),
    )
    np.testing.assert_allclose(
        s_curve.dimension_values(1),
        CurveFitModel.lorentzian(
            x_vals, -7.5, amplitude[0, 1, 1], -shift[0, 1, 1], width[0, 1, 1]
        ),
    )


def test_saved_fit_still_warns_and_skips_when_required_parameter_missing(
    spectrum_env, tmp_path
):
    path = tmp_path / "no_amplitude.brim.zip"
    _make_brim_file(path, include_amplitude=False)

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=1, x=1)
    overlay = spectrum_env.spectrum.plot_spectrum()

    # Only acquired points are plotted when amplitude is missing
    assert len(overlay) == 1
    warnings = [n for n in spectrum_env.notifications if n[0] == "warning"]
    assert len(warnings) >= 2
    assert all("Skipping peak" in msg for _, msg in warnings)


def test_func_with_bls_args_defaults_offset_to_zero():
    x = np.linspace(1.0, 10.0, 20)
    for model in (
        BlsProcessingModels.Lorentzian,
        BlsProcessingModels.Gaussian,
        BlsProcessingModels.DHO,
    ):
        expected = model.func_with_bls_args(x, 5.0, 0.6, 100.0, 0.0)
        np.testing.assert_allclose(
            model.func_with_bls_args(x, 5.0, 0.6, 100.0), expected
        )
        np.testing.assert_allclose(
            model.func_with_bls_args(x, 5.0, 0.6, 100.0, None), expected
        )


@pytest.mark.parametrize("with_analysis", [True, False])
@pytest.mark.parametrize(
    "nan_psd_indices, nan_freq_indices",
    [
        ((0, 10, 64, 127), ()),
        ((), (0, 20, 64, 127)),
        ((5, 64, 100), (0, 64, 120)),
    ],
)
def test_auto_refit_ignores_nans_in_psd_and_frequency(
    spectrum_env, tmp_path, with_analysis, nan_psd_indices, nan_freq_indices
):
    path = tmp_path / "nan_spectrum.brim.zip"
    shift, width, amplitude = _make_brim_file(
        path,
        with_analysis=with_analysis,
        nan_psd_indices=nan_psd_indices,
        nan_freq_indices=nan_freq_indices,
    )

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=1, x=2)
    spectrum_env.spectrum.auto_refit._process_switch.value = True
    overlay = spectrum_env.spectrum.plot_spectrum()

    # Without analysis, water reference warning is expected (no wavelength in test file)
    problems = [
        n for n in spectrum_env.problems() if "water" not in n[1]
    ]
    assert problems == []

    expected_elements = 4 if with_analysis else 2
    assert len(overlay) == expected_elements
    hv.renderer("bokeh").get_plot(overlay)

    fit = spectrum_env.spectrum.auto_refit.fitted_parameters.set_index(
        ["Peak", "Parameter"]
    )
    assert fit.loc[("0", "nu0"), "Value"] == pytest.approx(shift[0, 1, 2], abs=0.05)
    assert fit.loc[("1", "nu0"), "Value"] == pytest.approx(-shift[0, 1, 2], abs=0.05)
    assert abs(fit.loc[("0", "gamma"), "Value"]) == pytest.approx(
        width[0, 1, 2], abs=0.05
    )
    assert fit.loc[("0", "a"), "Value"] == pytest.approx(amplitude[0, 1, 2], rel=0.05)


@pytest.mark.parametrize("with_analysis", [True, False])
@pytest.mark.parametrize(
    "nan_psd_indices, nan_freq_indices",
    [
        (tuple(range(len(FREQ))), ()),  # all-NaN PSD
        ((), tuple(range(len(FREQ)))),  # all-NaN frequency
        (tuple(range(len(FREQ) - 3)), ()),  # too few finite points for fit
    ],
)
def test_auto_refit_warns_cleanly_when_too_few_finite_points(
    spectrum_env, tmp_path, with_analysis, nan_psd_indices, nan_freq_indices
):
    path = tmp_path / "insufficient_finite.brim.zip"
    _make_brim_file(
        path,
        with_analysis=with_analysis,
        nan_psd_indices=nan_psd_indices,
        nan_freq_indices=nan_freq_indices,
    )

    spectrum_env.load(path)
    spectrum_env.click(z=0, y=1, x=1)
    spectrum_env.spectrum.auto_refit._process_switch.value = True
    overlay = spectrum_env.spectrum.plot_spectrum()

    assert overlay is not None
    hv.renderer("bokeh").get_plot(overlay)
    refit_warnings = [
        msg for kind, msg in spectrum_env.notifications if kind == "warning" and "Auto-refit" in msg
    ]
    assert len(refit_warnings) >= 1
    assert spectrum_env.spectrum.auto_refit.fitted_parameters is None


def test_auto_refit_with_analysis_uses_each_pixels_saved_fit_unless_user_edited(
    spectrum_env, tmp_path
):
    """BUG-3: clicking a new pixel with analysis results uses that pixel's saved fit as p0."""
    path = tmp_path / "multi_pixel_analysis.brim.zip"
    shift, width, amplitude = _make_brim_file(
        path,
        shape=(1, 3, 4),
        anti_stokes_offset=10.0,
        stokes_offset=10.0,
        with_analysis=True,
    )

    spectrum_env.load(path)
    refit = spectrum_env.spectrum.auto_refit
    refit._process_switch.value = True

    # Pixel 1: starting values come from Pixel 1's saved fit
    spectrum_env.click(z=0, y=0, x=1)
    spectrum_env.spectrum.plot_spectrum()
    assert spectrum_env.problems() == []
    p1 = refit.fitted_parameters.set_index(["Peak", "Parameter"])
    assert p1.loc[("0", "nu0"), "Starting value"] == pytest.approx(shift[0, 0, 1])
    assert p1.loc[("1", "nu0"), "Starting value"] == pytest.approx(-shift[0, 0, 1])
    assert p1.loc[("0", "a"), "Starting value"] == pytest.approx(amplitude[0, 0, 1])

    # Pixel 2 (no user edit): starting values must update to Pixel 2's saved fit, not Pixel 1's
    spectrum_env.click(z=0, y=2, x=3)
    spectrum_env.spectrum.plot_spectrum()
    assert spectrum_env.problems() == []
    p2 = refit.fitted_parameters.set_index(["Peak", "Parameter"])
    assert p2.loc[("0", "nu0"), "Starting value"] == pytest.approx(shift[0, 2, 3])
    assert p2.loc[("1", "nu0"), "Starting value"] == pytest.approx(-shift[0, 2, 3])
    assert p2.loc[("0", "a"), "Starting value"] == pytest.approx(amplitude[0, 2, 3])
    assert not np.isclose(
        p2.loc[("0", "nu0"), "Starting value"], p1.loc[("0", "nu0"), "Starting value"]
    )
    assert not np.isclose(
        p2.loc[("0", "a"), "Starting value"], p1.loc[("0", "a"), "Starting value"]
    )

    # Once the user edits constraints, those starting values/bounds persist across pixel clicks
    mask = (refit.fitted_parameters["Peak"] == "0") & (
        refit.fitted_parameters["Parameter"] == "nu0"
    )
    refit.fitted_parameters.loc[mask, "Starting value"] = 5.15
    refit.fitted_parameters.loc[mask, "Lower bound"] = 4.0
    refit.fitted_parameters.loc[mask, "Upper bound"] = 6.5
    chosen_starts = refit.fitted_parameters.set_index(["Peak", "Parameter"])[
        "Starting value"
    ].copy()
    refit._on_constraint_edit(None)

    spectrum_env.click(z=0, y=1, x=1)
    spectrum_env.spectrum.plot_spectrum()
    assert spectrum_env.problems() == []
    p3_edited = refit.fitted_parameters.set_index(["Peak", "Parameter"])
    np.testing.assert_allclose(
        p3_edited["Starting value"].values, chosen_starts.values
    )
    assert p3_edited.loc[("0", "nu0"), "Lower bound"] == pytest.approx(4.0)
    assert p3_edited.loc[("0", "nu0"), "Upper bound"] == pytest.approx(6.5)

    # Resetting constraints restores per-pixel saved fit starting values and infinite bounds
    refit._reset_fitted_parameters(None)
    assert not refit.user_edited
    spectrum_env.spectrum.plot_spectrum()
    p3_reset = refit.fitted_parameters.set_index(["Peak", "Parameter"])
    assert p3_reset.loc[("0", "nu0"), "Starting value"] == pytest.approx(shift[0, 1, 1])
    assert p3_reset.loc[("0", "a"), "Starting value"] == pytest.approx(
        amplitude[0, 1, 1]
    )
    assert np.isneginf(p3_reset.loc[("0", "nu0"), "Lower bound"])
    assert np.isposinf(p3_reset.loc[("0", "nu0"), "Upper bound"])


def test_csv_export_returns_stringio_and_guards_missing_or_sparse_spectrum(
    spectrum_env, tmp_path
):
    """BUG-11: csv_export uses in-memory StringIO and guards missing/empty pixel spectra."""
    import io

    spectrum = spectrum_env.spectrum

    # Before loading any file or clicking a pixel
    assert spectrum._csv_download.disabled is True
    assert spectrum.csv_export() is None
    assert any(
        kind == "warning" and "No spectrum" in msg
        for kind, msg in spectrum_env.notifications
    )

    # Create a sparse brimfile where pixel (0, 0, 1) has no spectrum and (0, 0, 2) has one
    pixel_map = np.array([[[-1, -1, 0]]])
    psd = np.full((1, len(FREQ)), 42.0)
    sparse_path = tmp_path / "sparse_csv.brim.zip"
    f = bls.File.create(str(sparse_path))
    try:
        f.create_data_group_sparse(
            psd,
            FREQ,
            dict(
                Cartesian_visualisation=pixel_map,
                Cartesian_visualisation_pixel=PIXEL_SIZE_UM,
            ),
            name="Sparse",
        )
    finally:
        f.close()

    spectrum_env.load(sparse_path)
    # Still no pixel clicked
    assert spectrum._csv_download.disabled is True
    assert spectrum.csv_export() is None

    # Click an empty sparse pixel -> bls_spectrum_in_image has None arrays
    spectrum_env.click(z=0, y=0, x=1)
    assert spectrum.bls_spectrum_in_image[0] is None
    assert spectrum._csv_download.disabled is True
    assert spectrum.csv_export() is None

    # Click a valid pixel -> StringIO returned and FileDownload transfer succeeds
    spectrum_env.click(z=0, y=0, x=2)
    assert spectrum._csv_download.disabled is False
    buf = spectrum.csv_export()
    assert isinstance(buf, io.StringIO)
    df = pd.read_csv(buf, comment="#")
    assert list(df.columns) == ["Frequency", "PSD"]
    assert len(df) == len(FREQ)

    spectrum._csv_download._transfer()
    assert spectrum._csv_download.data.startswith("data:text/plain")
    assert spectrum._csv_download.filename == "raw_data.csv"


