import ast
import io
import re
import runpy
import zipfile
from pathlib import Path

from bokeh.embed.util import standalone_docs_json_and_render_items
from panel.io.convert import convert_app, script_to_html
from panel.io.server import html_page_for_render_items

from brimview_widgets.widgets import BrimViewPage

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_WEBAPP = runpy.run_path(str(REPO_ROOT / "src" / "build_webapp.py"))
PYODIDE_REQUIREMENTS = BUILD_WEBAPP["PYODIDE_REQUIREMENTS"]
_wheel_requirement = BUILD_WEBAPP["_wheel_requirement"]


def _extract_jspi_template() -> str:
    source = (REPO_ROOT / "src" / "index.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PYODIDE_JSPI_TEMPLATE":
                    return ast.literal_eval(node.value)
    raise AssertionError("PYODIDE_JSPI_TEMPLATE not found in src/index.py")


def test_panel_convert_packs_local_wheels_in_both_install_attempts(tmp_path):
    brim_wheel = tmp_path / "brimfile-1.7.7-py3-none-any.whl"
    widgets_wheel = tmp_path / "brimview_widgets-0.6.0-py3-none-any.whl"
    for wheel in (brim_wheel, widgets_wheel):
        with zipfile.ZipFile(wheel, "w") as zf:
            zf.writestr("WHEEL", "Wheel-Version: 1.0\n")

    app_file = tmp_path / "mini_app.py"
    app_file.write_text("import panel as pn\npn.ui.Markdown('hi').servable()\n", encoding="utf-8")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    result = convert_app(
        app_file,
        dest_path=out_dir,
        requirements=[_wheel_requirement(brim_wheel), _wheel_requirement(widgets_wheel), "numpy"],
        runtime="pyodide-worker",
        prerender=False,
        compiled=True,
        verbose=False,
    )
    assert result == ("mini app", "mini_app.html")

    with zipfile.ZipFile(out_dir / "mini_app.resources.zip") as zf:
        assert set(zf.namelist()) == {
            "packed_wheels/brimfile-1.7.7-py3-none-any.whl",
            "packed_wheels/brimview_widgets-0.6.0-py3-none-any.whl",
        }

    worker = (out_dir / "mini_app.js").read_text(encoding="utf-8")
    installs = re.findall(r"await\s+micropip\.install\((\[.*?\])\)", worker)
    assert len(installs) == 2
    for install in installs:
        reqs = ast.literal_eval(install)
        assert "emfs:packed_wheels/brimfile-1.7.7-py3-none-any.whl" in reqs
        assert "emfs:packed_wheels/brimview_widgets-0.6.0-py3-none-any.whl" in reqs
        assert "numpy" in reqs


def test_jspi_template_injects_redirect_only_in_pyodide_html():
    tmpl = _extract_jspi_template()

    # 1. Pyodide conversion (`pyodide=True`) must include the redirect in <head>.
    mini_source = (
        "from brimview_widgets.widgets import BrimViewPage\n"
        f"BrimViewPage(title='Test', main=['hi'], template={tmpl!r}).servable()\n"
    )
    pyodide_html, _ = script_to_html(
        io.StringIO(mini_source),
        requirements=["panel"],
        runtime="pyodide-worker",
        prerender=False,
    )
    assert 'window.location.replace("./no_jspi.html")' in pyodide_html
    assert pyodide_html.index("no_jspi.html") < pyodide_html.index("</head>")

    # 2. Server-rendered HTML (`panel serve`) must NOT include the Pyodide redirect.
    page = BrimViewPage(title="Test", main=["hi"], template=tmpl)
    doc = page.server_doc()
    docs_json, render_items = standalone_docs_json_and_render_items(doc)
    server_html = html_page_for_render_items(
        ("", ""),
        docs_json,
        render_items,
        doc.title,
        template=doc.template,
        template_variables=doc.template_variables,
    )
    assert "no_jspi.html" not in server_html


def test_prerender_with_pyodide_ui_flag_renders_pyodide_widgets(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIMVIEW_PYODIDE_PRERENDER", "1")
    monkeypatch.chdir(REPO_ROOT)

    out_dir = tmp_path / "out"
    out_dir.mkdir()

    result = convert_app(
        REPO_ROOT / "src" / "index.py",
        dest_path=out_dir,
        requirements=PYODIDE_REQUIREMENTS,
        runtime="pyodide-worker",
        prerender=True,
        compiled=True,
        verbose=False,
    )
    assert result == ("index", "index.html")

    html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert 'window.location.replace("./no_jspi.html")' in html
    assert "BrowserFilePicker" in html
    assert "S3 online data" in html
    assert "Zarr file information" in html
    assert "not available in this web application build" not in html
    assert "Open with Write Access" not in html
    assert "TinkerFileSelector" not in html
