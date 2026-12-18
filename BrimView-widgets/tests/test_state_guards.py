"""Regression tests for headless pn.state guards and BlsFileInput.reload_file edge cases (BUG-13)."""

from types import SimpleNamespace

import brimfile as bls
import holoviews as hv
import numpy as np
import panel as pn

import brimview_widgets.bls_data_visualizer as visualizer_module
from brimview_widgets import browser_file_selectors as bfs
from brimview_widgets import debug_report_widget
from brimview_widgets.bls_data_visualizer import BlsDataVisualizer
from brimview_widgets.bls_file_input import BlsFileInput
from brimview_widgets.bls_spectrum import BlsSpectrumVisualizer
from brimview_widgets.utils import notify


def test_notify_noops_when_notifications_none_and_forwards_when_active(monkeypatch):
    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: None))
    # Must not raise
    notify("warning", "headless warning", duration=1000)
    notify("info", "headless info")
    notify("error", "headless error")

    recorded = []

    class Spy:
        def warning(self, msg, **kwargs):
            recorded.append(("warning", msg, kwargs))

        def info(self, msg, **kwargs):
            recorded.append(("info", msg, kwargs))

    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: Spy()))
    notify("warning", "hello", duration=2500)
    notify("info", "clicked")
    assert recorded == [
        ("warning", "hello", {"duration": 2500}),
        ("info", "clicked", {}),
    ]


def test_debug_report_handles_none_location_and_curdoc(monkeypatch):
    monkeypatch.setattr(type(pn.state), "location", property(lambda self: None))
    monkeypatch.setattr(type(pn.state), "curdoc", property(lambda self: None))

    assert debug_report_widget.get_url() == "url: Unknown"
    assert "No browser info" in debug_report_widget.browser_info()

    report = debug_report_widget.DebugReport()
    text = report._env_report()
    assert "url: Unknown" in text
    assert "No browser info" in text

    # Also verify populated location/curdoc path still works
    fake_loc = SimpleNamespace(href="https://brimview.example/app")
    fake_doc = SimpleNamespace(
        session_context=SimpleNamespace(
            request=SimpleNamespace(
                headers={"User-Agent": "TestBrowser/1.0", "Accept-Language": "en-US"}
            )
        )
    )
    monkeypatch.setattr(type(pn.state), "location", property(lambda self: fake_loc))
    monkeypatch.setattr(type(pn.state), "curdoc", property(lambda self: fake_doc))
    assert debug_report_widget.get_url() == "url: https://brimview.example/app"
    assert "User-Agent: TestBrowser/1.0" in debug_report_widget.browser_info()
    assert "Language: en-US" in debug_report_widget.browser_info()


def test_visualizer_and_spectrum_work_when_notifications_none(monkeypatch, tmp_path):
    hv.extension("bokeh")
    monkeypatch.setattr(visualizer_module, "_defer_param_update", lambda fn: fn())
    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: None))

    freq = np.linspace(-10, 10, 32)
    psd = np.full((1, 2, 2, len(freq)), np.nan)
    path = tmp_path / "headless.brim.zip"
    f = bls.File.create(str(path))
    try:
        data = f.create_data_group(psd, freq, (1.0, 2.0, 3.0), name="Data1")
        # Omit amplitude so saved-fit triggers missing-parameter warning
        data.create_analysis_results_group(
            dict(
                shift=np.full((1, 2, 2), 5.0),
                shift_units="GHz",
                width=np.full((1, 2, 2), 0.6),
                width_units="GHz",
            ),
            name="Fit1",
        )
    finally:
        f.close()

    file_input = BlsFileInput()
    file_input.__panel__()
    visualizer = BlsDataVisualizer(file_input)
    visualizer.__panel__()
    spectrum = BlsSpectrumVisualizer(visualizer, dark_theme=False)
    spectrum.__panel__()

    try:
        file_input.external_file_update(bls.File(str(path), mode="r"))
        # Clicking emits an info notification; must not fail when notifications is None
        visualizer._update_click_param(x=3.0, y=2.0)
        # Saved fit warning + auto-refit warning (all-NaN PSD); must not fail
        spectrum.auto_refit._process_switch.value = True
        overlay = spectrum.plot_spectrum()
        assert overlay is not None
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()


def test_reload_file_handles_none_data_and_preserves_selected_group(tmp_path):
    # 1. Empty brimfile (no data groups -> file_input.data is None)
    empty_path = tmp_path / "empty.brim.zip"
    bls.File.create(str(empty_path)).close()

    file_input = BlsFileInput()
    file_input.__panel__()
    try:
        # Calling reload_file with no file loaded is a safe no-op
        file_input.reload_file()
        assert file_input.bls_file is None

        file_input.external_file_update(bls.File(str(empty_path), mode="a"))
        assert file_input.data is None
        file_input.reload_file()
        assert file_input.bls_file is not None
        assert file_input.data is None

        # 2. Multi-group file: reload preserves the currently selected data group
        multi_path = tmp_path / "multi.brim.zip"
        f = bls.File.create(str(multi_path))
        try:
            freq = np.linspace(-5, 5, 16)
            psd = np.ones((1, 2, 2, len(freq)))
            f.create_data_group(psd, freq, (1.0, 1.0, 1.0), name="Group0")
            f.create_data_group(psd * 2, freq, (1.0, 1.0, 1.0), name="Group1")
        finally:
            f.close()

        file_input.external_file_update(bls.File(str(multi_path), mode="a"))
        file_input.data_group = 1
        assert file_input.data.get_index() == 1

        file_input.reload_file()
        assert file_input.data_group == 1
        assert file_input.data is not None
        assert file_input.data.get_index() == 1
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()


def test_reload_file_skips_workerfs_mounted_file_without_unmounting(monkeypatch, tmp_path):
    brim_path = tmp_path / "browser.brim.zip"
    f = bls.File.create(str(brim_path))
    try:
        f.create_data_group(
            np.ones((1, 2, 2, 16)),
            np.linspace(-5, 5, 16),
            (1.0, 1.0, 1.0),
            name="Group0",
        )
    finally:
        f.close()

    unmounted = []
    monkeypatch.setattr(bfs, "unmount_browser_files", lambda mp: unmounted.append(mp))

    opened = bls.File(str(brim_path), mode="r")
    bfs._attach_unmount_on_close(opened, "/mnt/brim_test123")

    file_input = BlsFileInput()
    file_input.__panel__()
    try:
        file_input.external_file_update(opened)
        file_input.reload_file()

        # File must remain open and WORKERFS mountpoint must NOT have been unmounted
        assert unmounted == []
        assert file_input.bls_file is opened
        assert file_input.data is not None
        assert file_input.data.get_name() == "Group0"
    finally:
        if file_input.bls_file is not None:
            file_input.bls_file.close()
    assert unmounted == ["/mnt/brim_test123"]
