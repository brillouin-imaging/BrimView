import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from packaging.version import Version

# region === Settings ===

MIN_PANEL_VERSION = (1, 11, 2)
# Git ref (branch, tag, or commit SHA) of `brimfile` cloned on each build; defaults to `main`
# so every webapp build pulls the latest `brimfile` wheel and `zarr_file.js` together.
BRIMFILE_GIT_REF = os.environ.get("BRIMFILE_GIT_REF", "main")

WIDGETS_PROJECT_DIR = pathlib.Path("./BrimView-widgets")
ZARR_FILE_JS = WIDGETS_PROJECT_DIR / "brimview_widgets" / "zarr_file.js"
PROJECT_FILE = pathlib.Path("./src/index.py")
NO_JSPI_FILE = pathlib.Path("./src/no_jspi.html")
LOGO_FILE = pathlib.Path("./src/BrimView.png")
OUTPUT_DIR = pathlib.Path("pyodide")

# Explicit PyPI packages installed alongside Panel, Bokeh, and the packed local wheels.
PYODIDE_REQUIREMENTS = [
    "HDF5_BLS_treat",
    "holoviews",
    "numpy",
    "scipy",
    "tifffile",
    "xarray",
]

# Use the pre-compiled (pyc) Pyodide build (faster startup; set False if debugging pyc issues,
# see https://github.com/pyodide/pyodide/issues/3269).
USE_COMPILED_FLAG = True

# endregion


# region === Helper functions ===

def check_panel_version():
    panel_version = version("panel")
    print("Installed Panel version:", panel_version)
    parsed = Version(panel_version)
    if parsed.release < MIN_PANEL_VERSION:
        min_str = ".".join(map(str, MIN_PANEL_VERSION))
        raise ValueError(
            f"Panel version {panel_version} is not supported; please upgrade to >={min_str}."
        )


def build_local_widgets_wheel(widgets_project_dir, output_dir) -> pathlib.Path:
    widgets_project_path = pathlib.Path(widgets_project_dir)
    if not widgets_project_path.exists():
        raise FileNotFoundError(f"Widgets project directory not found: {widgets_project_path}")

    output_path = pathlib.Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as dist_dir:
        print(f">> Building BrimView-widgets wheel from {widgets_project_path}...")
        subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--outdir", dist_dir, str(widgets_project_path)],
            check=True,
        )
        wheels = sorted(pathlib.Path(dist_dir).glob("*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not wheels:
            raise RuntimeError(f"No wheel was built in {dist_dir}")
        destination = output_path / wheels[0].name
        shutil.copy2(wheels[0], destination)
        print(f">> Built local widget wheel: {destination.name}")
        return destination


def build_brimfile_wheel(
    output_dir,
    zarr_js_dest: pathlib.Path | None = ZARR_FILE_JS,
    git_ref: str = BRIMFILE_GIT_REF,
) -> pathlib.Path:
    output_path = pathlib.Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as temp_dir:
        project_path = pathlib.Path(temp_dir) / "brimfile"
        dist_dir = pathlib.Path(temp_dir) / "dist"
        print(f">> Cloning and building brimfile wheel from GitHub ({git_ref})...")
        subprocess.run(
            ["git", "clone", "https://github.com/brillouin-imaging/brimfile.git", str(project_path)],
            check=True,
        )
        subprocess.run(["git", "-C", str(project_path), "fetch", "--tags"], check=True)
        subprocess.run(["git", "-C", str(project_path), "checkout", git_ref], check=True)

        brimfile_zarr_js = project_path / "src" / "js" / "zarr_file.js"
        if not brimfile_zarr_js.is_file():
            raise FileNotFoundError(
                f"Expected zarr_file.js not found in brimfile checkout: {brimfile_zarr_js}"
            )
        if zarr_js_dest is not None:
            zarr_js_target = pathlib.Path(zarr_js_dest)
            zarr_js_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(brimfile_zarr_js, zarr_js_target)
            print(f">> Pulled latest zarr_file.js from brimfile -> {zarr_js_target}")

        subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist_dir), str(project_path)],
            check=True,
        )
        wheels = list(dist_dir.glob("brimfile-*.whl"))
        if len(wheels) != 1:
            raise RuntimeError(f"Expected one brimfile wheel in {dist_dir}, found {len(wheels)}")
        destination = output_path / wheels[0].name
        shutil.copy2(wheels[0], destination)
        print(f">> Built brimfile wheel: {destination.name}")
        return destination


def _wheel_requirement(wheel_path: pathlib.Path) -> str:
    # Using `file:` with POSIX slashes works reliably in `panel.io.convert` on both POSIX and Windows.
    return f"file:{wheel_path.resolve().as_posix()}"


def clean_generated_outputs(output_dir: pathlib.Path, app_stem: str):
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in [
        output_dir / f"{app_stem}.html",
        output_dir / f"{app_stem}.js",
        output_dir / f"{app_stem}.resources.zip",
        output_dir / "zarr_file.js",
        *output_dir.glob("*.whl"),
    ]:
        if stale.exists():
            stale.unlink()


# endregion


def main():
    check_panel_version()

    app_stem = PROJECT_FILE.stem
    clean_generated_outputs(OUTPUT_DIR, app_stem)

    with tempfile.TemporaryDirectory() as wheels_dir:
        brimfile_wheel = build_brimfile_wheel(wheels_dir, zarr_js_dest=ZARR_FILE_JS)
        widgets_wheel = build_local_widgets_wheel(WIDGETS_PROJECT_DIR, wheels_dir)

        requirements = [
            _wheel_requirement(brimfile_wheel),
            _wheel_requirement(widgets_wheel),
            *PYODIDE_REQUIREMENTS,
        ]

        cmd = [
            sys.executable,
            "-m",
            "panel",
            "convert",
            str(PROJECT_FILE),
            "--to",
            "pyodide-worker",
            "--out",
            str(OUTPUT_DIR),
            "--requirements",
            *requirements,
        ]
        if USE_COMPILED_FLAG:
            cmd.append("--compiled")

        # Prerender the static loading preview using the Pyodide UI (CustomJSFileInput +
        # S3FileSelector) without faking `sys.modules["pyodide"]`.
        env = {**os.environ, "BRIMVIEW_PYODIDE_PRERENDER": "1"}

        print(">> Converting with panel...")
        subprocess.run(cmd, check=True, env=env)

    # `panel convert` logs conversion errors without returning a non-zero exit code,
    # so verify all expected build artifacts were produced.
    for expected in (
        OUTPUT_DIR / f"{app_stem}.html",
        OUTPUT_DIR / f"{app_stem}.js",
        OUTPUT_DIR / f"{app_stem}.resources.zip",
    ):
        if not expected.is_file():
            raise RuntimeError(f"Expected converted artifact was not generated: {expected}")

    print(">> Copying static assets (no_jspi.html, BrimView.png, zarr_file.js) to output folder...")
    shutil.copy2(NO_JSPI_FILE, OUTPUT_DIR)
    shutil.copy2(LOGO_FILE, OUTPUT_DIR)
    shutil.copy2(ZARR_FILE_JS, OUTPUT_DIR / "zarr_file.js")
    if not (OUTPUT_DIR / "zarr_file.js").is_file():
        raise RuntimeError(f"Expected zarr_file.js artifact was not copied: {OUTPUT_DIR / 'zarr_file.js'}")
    (OUTPUT_DIR / "src").mkdir(parents=True, exist_ok=True)
    shutil.copy2(LOGO_FILE, OUTPUT_DIR / "src")

    print(f"Build complete. Converted webapp saved to {OUTPUT_DIR}/")


if __name__ == "__main__":
    main()
