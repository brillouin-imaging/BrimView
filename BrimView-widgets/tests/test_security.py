"""Regression tests for security hardening across BrimView and brimview_widgets."""
import socket
import zipfile
from pathlib import Path

from types import SimpleNamespace

import panel as pn
import pytest

from brimview_widgets import browser_file_selectors as bfs
from brimview_widgets import local_file_selectors
from brimview_widgets.bls_data_visualizer import BlsDataVisualizer
from brimview_widgets.bls_file_input import BlsFileInput
from brimview_widgets.s3file_selector import S3FileSelector, validate_s3_url
from brimview_widgets.utils import catch_and_notify, sanitize_filename

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# SEC-2: S3 URL validation & separate local vs S3 open callbacks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "/etc/passwd",
        "/app/data.zarr",
        "../secret.zip",
        "file:///etc/passwd",
        "ftp://example.com/data.zarr",
    ],
)
def test_validate_s3_url_rejects_local_paths_and_disallowed_schemes(bad_input):
    with pytest.raises(ValueError):
        validate_s3_url(bad_input, require_public_host=False)


@pytest.mark.parametrize(
    "ssrf_url",
    [
        "http://example.com/dataset.zarr",  # plain http disallowed when require_public_host=True
        "https://localhost:9100/metrics",
        "https://sub.localhost/dataset.zarr",
        "https://127.0.0.1:5006/admin",
        "https://[::1]/dataset.zarr",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal.zarr",
        "https://192.168.1.10/internal.zarr",
        "https://100.64.0.1/cgnat.zarr",
    ],
)
def test_validate_s3_url_rejects_non_public_hosts_in_server_mode(ssrf_url):
    with pytest.raises(ValueError):
        validate_s3_url(ssrf_url, require_public_host=True)


def test_validate_s3_url_rejects_dns_resolving_to_private_ip(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))],
    )
    with pytest.raises(ValueError, match="non-public"):
        validate_s3_url("https://rebind.example.org/dataset.zarr", require_public_host=True)


def test_validate_s3_url_accepts_public_https_and_s3_urls(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("193.62.193.80", 0))],
    )
    url = "https://livingobjects.ebi.ac.uk/bioimaging-integrator-data/S-BIAD3424/drosophila_LSBM.brim.zarr"
    assert validate_s3_url(url, require_public_host=True) == url
    assert validate_s3_url("s3://public-bucket/sample.brim.zarr", require_public_host=True) == (
        "s3://public-bucket/sample.brim.zarr"
    )


def test_s3_file_selector_blocks_local_path_and_notifies(monkeypatch):
    errors = []

    class ClassicNotificationSpy:
        def error(self, msg, duration=None):
            errors.append(msg)

    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: ClassicNotificationSpy()))
    forwarded = []
    selector = S3FileSelector()
    selector.set_update_function(forwarded.append)
    selector.s3_link.value = "/app/requests.db"
    selector._load_s3_file(None)

    assert forwarded == []
    assert len(errors) == 1
    assert "ValueError" in errors[0]


def test_tinker_file_selector_separates_local_and_s3_callbacks(monkeypatch, tmp_path):
    monkeypatch.setattr(local_file_selectors, "_running_from_docker", False)
    monkeypatch.setattr(local_file_selectors.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("193.62.193.80", 0))],
    )

    local_calls = []
    s3_calls = []
    selector = local_file_selectors.TinkerFileSelector()
    selector.set_update_function(local_calls.append, s3_func=s3_calls.append)

    local_path = tmp_path / "local.bls.zip"
    local_path.touch()
    selector._after_path_select(str(local_path))

    selector.s3FileSelector.s3_link.value = "https://livingobjects.ebi.ac.uk/bucket/data.zarr"
    selector.s3FileSelector._load_s3_file(None)

    assert local_calls == [str(local_path)]
    assert s3_calls == ["https://livingobjects.ebi.ac.uk/bucket/data.zarr"]


# ---------------------------------------------------------------------------
# SEC-4: Path traversal mitigation in download_tiff & dead FileDropper removal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sample.brim.zarr", "sample.brim.zarr"),
        ("../../etc/passwd", "etc_passwd"),
        ("..\\..\\Windows\\win.ini", "Windows_win.ini"),
        ("group/sub:1*2?3", "group_sub_1_2_3"),
        ("...", ""),
        ("/", ""),
        ("", ""),
    ],
)
def test_sanitize_filename_strips_separators_and_traversal(raw, expected):
    result = sanitize_filename(raw, default="fallback")
    assert "/" not in result
    assert "\\" not in result
    assert ".." not in result
    if expected:
        assert result == expected
    else:
        assert result == "fallback"


def test_download_tiff_prevents_path_traversal_from_custom_names(monkeypatch, tmp_path):
    import tempfile

    export_dir = tmp_path / "export_tmp"
    export_dir.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda: str(export_dir))

    saved_calls = []

    def fake_save_image(quantity, peak, index=0, filename=None):
        saved_calls.append(filename)
        Path(filename).write_bytes(b"FAKE_TIFF")
        return filename

    dummy = SimpleNamespace(
        bls_file=SimpleNamespace(filename="https://example.org/bucket/../../sample.brim.zarr/"),
        bls_data=SimpleNamespace(get_name=lambda: "../../outside_data"),
        bls_analysis=SimpleNamespace(
            get_name=lambda: "../nested/analysis",
            save_image_to_OMETiff=fake_save_image,
        ),
        result_quantity="Shift",
        result_peak=SimpleNamespace(name="../Brillouin"),
        result_download=SimpleNamespace(filename=""),
    )

    out_path = BlsDataVisualizer.download_tiff(dummy)
    assert out_path is not None
    resolved_out = Path(out_path).resolve()
    assert resolved_out.parent == export_dir.resolve()
    assert resolved_out.is_file()
    assert len(saved_calls) == 1
    assert ".." not in dummy.result_download.filename
    assert "/" not in dummy.result_download.filename
    assert "\\" not in dummy.result_download.filename
    assert dummy.result_download.filename.endswith(".ome.tif")


def test_bls_file_input_removes_unused_filedropper_temp_writers():
    assert not hasattr(BlsFileInput, "_process_fileDropper")
    assert not hasattr(BlsFileInput, "_load_file")
    assert "local_file" not in BlsFileInput.param


# ---------------------------------------------------------------------------
# SEC-6: Bundled zarr_file.js pulled fresh on every build (no runtime @main CDN fetch)
# ---------------------------------------------------------------------------


def test_zarr_file_js_is_bundled_and_configured_for_webapp_build(tmp_path, monkeypatch):
    import importlib.resources
    import importlib.util
    import runpy

    zarr_js_path = REPO_ROOT / "BrimView-widgets" / "brimview_widgets" / "zarr_file.js"
    assert zarr_js_path.is_file()
    assert importlib.resources.files("brimview_widgets").joinpath("zarr_file.js").is_file()
    js_text = zarr_js_path.read_text(encoding="utf-8")
    assert "export { ZarrFile, init_file}" in js_text

    # Verify browser_file_selectors no longer references @main on jsDelivr.
    py_source = Path(bfs.__file__).read_text(encoding="utf-8")
    assert "brimfile@main" not in py_source

    # Verify build_webapp.py points to the bundled zarr_file.js, defaults to pulling `main`,
    # and enforces Panel >= 1.11.2.
    monkeypatch.chdir(REPO_ROOT)
    build_webapp = runpy.run_path(str(REPO_ROOT / "src" / "build_webapp.py"))
    assert Path(build_webapp["ZARR_FILE_JS"]).resolve() == zarr_js_path.resolve()
    assert build_webapp["BRIMFILE_GIT_REF"] == "main"
    assert build_webapp["MIN_PANEL_VERSION"] >= (1, 11, 2)

    if importlib.util.find_spec("hatchling") is not None:
        import hatchling.build

        monkeypatch.chdir(REPO_ROOT / "BrimView-widgets")
        wheel_name = hatchling.build.build_wheel(str(tmp_path))
        with zipfile.ZipFile(tmp_path / wheel_name) as zf:
            assert "brimview_widgets/zarr_file.js" in zf.namelist()
            assert "brimview_widgets/browser_file_picker.js" in zf.namelist()


def test_build_brimfile_wheel_pulls_fresh_zarr_file_js_on_every_build(tmp_path, monkeypatch):
    import runpy

    monkeypatch.chdir(REPO_ROOT)
    build_webapp = runpy.run_path(str(REPO_ROOT / "src" / "build_webapp.py"))
    build_brimfile_wheel = build_webapp["build_brimfile_wheel"]

    upstream_js_payload = {"content": "// upstream revision 1\nexport { ZarrFile, init_file };\n"}
    checked_out_refs = []

    def fake_subprocess_run(cmd, check=True, **kwargs):
        if cmd[:2] == ["git", "clone"]:
            clone_dir = Path(cmd[-1])
            js_file = clone_dir / "src" / "js" / "zarr_file.js"
            js_file.parent.mkdir(parents=True, exist_ok=True)
            js_file.write_text(upstream_js_payload["content"], encoding="utf-8")
        elif len(cmd) >= 4 and cmd[0] == "git" and cmd[3] == "checkout":
            checked_out_refs.append(cmd[4])
        elif "-m" in cmd and "build" in cmd:
            outdir = Path(cmd[cmd.index("--outdir") + 1])
            outdir.mkdir(parents=True, exist_ok=True)
            (outdir / "brimfile-1.8.0-py3-none-any.whl").write_bytes(b"WHEEL")

    monkeypatch.setattr(build_brimfile_wheel.__globals__["subprocess"], "run", fake_subprocess_run)

    target_js = tmp_path / "zarr_file.js"
    target_js.write_text("// stale copy\n", encoding="utf-8")
    wheels_out = tmp_path / "wheels"

    wheel_1 = build_brimfile_wheel(wheels_out, zarr_js_dest=target_js)
    assert wheel_1.is_file()
    assert target_js.read_text(encoding="utf-8") == "// upstream revision 1\nexport { ZarrFile, init_file };\n"

    # Simulate an upstream commit to zarr_file.js in brimfile and rebuild.
    upstream_js_payload["content"] = "// upstream revision 2\nexport { ZarrFile, init_file };\n"
    build_brimfile_wheel(wheels_out, zarr_js_dest=target_js)
    assert target_js.read_text(encoding="utf-8") == "// upstream revision 2\nexport { ZarrFile, init_file };\n"
    assert checked_out_refs == ["main", "main"]


# ---------------------------------------------------------------------------
# SEC-8: Analytics IP normalization (IPv6 scope_id rejection)
# ---------------------------------------------------------------------------


def test_analytics_normalize_public_ip_rejects_ipv6_scope_id_and_private_ranges():
    import ast

    source = (REPO_ROOT / "analytics" / "request_logger_setup.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func_node = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_normalize_public_ip"
    )
    ns = {"ipaddress": __import__("ipaddress")}
    exec(compile(ast.Module(body=[func_node], type_ignores=[]), "<request_logger_setup>", "exec"), ns)
    normalize = ns["_normalize_public_ip"]

    assert normalize("2606:4700:4700::1111") == "2606:4700:4700::1111"
    assert normalize("8.8.8.8") == "8.8.8.8"
    assert normalize("2606:4700:4700::1111%23evil") is None
    assert normalize("2606:4700:4700::1111%eth0") is None
    assert normalize("127.0.0.1") is None
    assert normalize("10.0.0.1") is None
    assert normalize("100.64.0.1") is None
    assert normalize("169.254.169.254") is None
    assert normalize("not-an-ip") is None


# ---------------------------------------------------------------------------
# SEC-9: catch_and_notify classic HTML escaping & missing notification safety
# ---------------------------------------------------------------------------


def test_catch_and_notify_escapes_html_for_classic_notifications_and_handles_none(monkeypatch):
    # 1. Headless / standalone context where pn.state.notifications is None: must not crash.
    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: None))

    @catch_and_notify(prefix="<b>Test: </b>")
    def boom():
        raise ValueError("<img src=x onerror=alert(1)>")

    assert boom() is None

    # 2. Classic non-MUI notification area: exception text is HTML-escaped.
    captured = []

    class ClassicNotyf:
        def error(self, msg, duration=None):
            captured.append(msg)

    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: ClassicNotyf()))
    boom()
    assert captured == ["<b>Test: </b>ValueError: &lt;img src=x onerror=alert(1)&gt;"]

    # 3. MUI NotificationArea (plain React text): exception text is not double-escaped into HTML entities.
    mui_area = pn.ui.notifications.NotificationArea()
    sent = []
    monkeypatch.setattr(mui_area, "error", lambda msg, duration=None: sent.append(msg))
    monkeypatch.setattr(type(pn.state), "notifications", property(lambda self: mui_area))
    boom()
    assert sent == ["<b>Test: </b>ValueError: <img src=x onerror=alert(1)>"]
