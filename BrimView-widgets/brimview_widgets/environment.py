import os
import sys

running_from_pyodide = ("pyodide" in sys.modules)


def is_pyodide_ui() -> bool:
    """
    Return True when building the Pyodide webapp UI: either actually running
    inside Pyodide, or prerendering the static HTML preview during `panel convert`
    (signaled via ``BRIMVIEW_PYODIDE_PRERENDER=1``).
    """
    return running_from_pyodide or os.environ.get("BRIMVIEW_PYODIDE_PRERENDER") == "1"


def is_running_from_docker():
    """
        Check if the current panel application is running from a docker image
    """
    # Check if panel serve was passed 'from-docker' as one of the --args
    return 'from-docker' in sys.argv