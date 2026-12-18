"""Regression tests for BlsDoTreatment."""

import asyncio
import re
from types import SimpleNamespace

import brimfile as bls
import holoviews as hv
import numpy as np
import panel as pn
import pytest

from brimview_widgets.bls_do_treatment import BlsDoTreatment
from brimview_widgets.bls_file_input import BlsFileInput

FREQ = np.linspace(-10, 10, 128)
PIXEL_SIZE_UM = (1.0, 2.0, 3.0)


def _lorentzian(nu, amplitude, center, width):
    return amplitude * (width / 2) ** 2 / ((nu - center) ** 2 + (width / 2) ** 2)


def _create_brim_file(
    path,
    shape=(1, 2, 3),
    frequency_units: str | None = None,
    psd_units: str | None = None,
):
    rng = np.random.default_rng(0)
    z, y, x = np.meshgrid(*(range(n) for n in shape), indexing="ij")
    shift = 5.5 + 0.05 * y + 0.03 * x + 0 * z
    amplitude = 400.0 + 20.0 * y + 10.0 * x
    psd = (
        _lorentzian(FREQ, amplitude[..., None], shift[..., None], 0.6)
        + _lorentzian(FREQ, amplitude[..., None], -shift[..., None], 0.6)
        + 30.0
        + rng.normal(0, 1.0, shape + (len(FREQ),))
    )
    f = bls.File.create(str(path))
    try:
        data = f.create_data_group(psd, FREQ, PIXEL_SIZE_UM, name="Data1")
        if frequency_units is not None:
            bls.units.add_to_object(f._file, f"{data._path}/Frequency", frequency_units)
        if psd_units is not None:
            bls.units.add_to_object(f._file, f"{data._path}/PSD", psd_units)
    finally:
        f.close()


def _make_treatment(path):
    hv.extension("bokeh")
    pn.extension(notifications=True)
    file_input = BlsFileInput()
    file_input.__panel__()
    treatment = BlsDoTreatment(file_input)
    treatment.__panel__()
    file_input.external_file_update(bls.File(str(path), mode="a"))
    return file_input, treatment


def test_saved_treatment_units_and_group_name_default(tmp_path):
    """BUG-1: saved width/shift/offset/amplitude units and group name are valid."""
    brim_path = tmp_path / "default_units.brim.zip"
    _create_brim_file(brim_path)
    file_input, treatment = _make_treatment(brim_path)
    try:
        asyncio.run(treatment.process_and_save_treatment())

        ar_groups = file_input.data.list_AnalysisResults(retrieve_custom_name=True)
        assert len(ar_groups) == 1
        ar = file_input.data.get_analysis_results(ar_groups[0]["index"])

        expected_model = bls.Data.AnalysisResults.FitModel.Lorentzian
        assert ar.fit_model == expected_model
        assert re.fullmatch(r"BrimView_Lorentzian_\d{8}-\d{6}", ar.get_name())
        assert "FitModel." not in ar.get_name()

        Q = bls.Data.AnalysisResults.Quantity
        PT = bls.Data.AnalysisResults.PeakType
        for pt in (PT.AntiStokes, PT.Stokes):
            assert ar.get_units(Q.Shift, pt) == "GHz"
            assert ar.get_units(Q.Width, pt) == "GHz"
            assert ar.get_units(Q.Amplitude, pt) == "a.u."
            assert ar.get_units(Q.Offset, pt) == "a.u."
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()


def test_saved_treatment_preserves_dataset_units(tmp_path):
    """BUG-1: frequency and PSD units from the dataset propagate to saved analysis results."""
    brim_path = tmp_path / "custom_units.brim.zip"
    _create_brim_file(brim_path, frequency_units="MHz", psd_units="counts")
    file_input, treatment = _make_treatment(brim_path)
    try:
        asyncio.run(treatment.process_and_save_treatment())

        ar_groups = file_input.data.list_AnalysisResults()
        assert len(ar_groups) == 1
        ar = file_input.data.get_analysis_results(ar_groups[0]["index"])

        Q = bls.Data.AnalysisResults.Quantity
        PT = bls.Data.AnalysisResults.PeakType
        for pt in (PT.AntiStokes, PT.Stokes):
            assert ar.get_units(Q.Shift, pt) == "MHz"
            assert ar.get_units(Q.Width, pt) == "MHz"
            assert ar.get_units(Q.Amplitude, pt) == "counts"
            assert ar.get_units(Q.Offset, pt) == "counts"
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()


@pytest.mark.parametrize(
    ("model_option", "expected_enum", "expected_name_part"),
    [
        ("Lorentzian", bls.Data.AnalysisResults.FitModel.Lorentzian, "Lorentzian"),
        ("DHO", bls.Data.AnalysisResults.FitModel.DHO, "DHO"),
        ("Gaussian", bls.Data.AnalysisResults.FitModel.Gaussian, "Gaussian"),
        ("Lorentzian elastic", bls.Data.AnalysisResults.FitModel.Undefined, "Undefined"),
        ("DHO elastic", bls.Data.AnalysisResults.FitModel.Undefined, "Undefined"),
    ],
)
def test_save_bls_treatment_model_name_and_single_peak(
    tmp_path, model_option, expected_enum, expected_name_part
):
    """BUG-1: group name uses FitModel.name across all model options (including 1-peak save)."""
    brim_path = tmp_path / f"{expected_name_part}.brim.zip"
    shape = (1, 2, 2)
    _create_brim_file(brim_path, shape=shape)
    file_input, treatment = _make_treatment(brim_path)
    try:
        n_spectra = int(np.prod(shape))
        treatment.bls_options.model_fit = model_option
        treatment._psd_shape = shape + (len(FREQ),)
        treatment.bls_treat = SimpleNamespace(
            shift=np.full((n_spectra, 1), 5.5),
            amplitude=np.full((n_spectra, 1), 400.0),
            linewidth=np.full((n_spectra, 1), 0.6),
            offset=np.full((n_spectra, 1), 30.0),
        )

        asyncio.run(treatment._save_bls_treatment())

        ar_groups = file_input.data.list_AnalysisResults()
        assert len(ar_groups) == 1
        ar = file_input.data.get_analysis_results(ar_groups[0]["index"])
        assert ar.fit_model == expected_enum
        assert re.fullmatch(
            rf"BrimView_{expected_name_part}_\d{{8}}-\d{{6}}", ar.get_name()
        )
        Q = bls.Data.AnalysisResults.Quantity
        PT = bls.Data.AnalysisResults.PeakType
        assert ar.get_units(Q.Shift, PT.AntiStokes) == "GHz"
        assert ar.get_units(Q.Width, PT.AntiStokes) == "GHz"
        assert ar.get_units(Q.Amplitude, PT.AntiStokes) == "a.u."
        assert ar.get_units(Q.Offset, PT.AntiStokes) == "a.u."
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()
