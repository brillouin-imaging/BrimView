import panel as pn

import brimfile as bls
import HDF5_BLS_treat.treat as bls_processing
import brimview_widgets
import sys
import importlib.metadata

from .environment import running_from_pyodide


def get_url():
    """
    Returns the current page URL if available in a running Panel server context.
    """
    location = pn.state.location
    href = getattr(location, "href", None) if location is not None else None
    return f"url: {href or 'Unknown'}"

def browser_info():
    curdoc = pn.state.curdoc
    ctx = getattr(curdoc, "session_context", None) if curdoc is not None else None
    request = getattr(ctx, "request", None) if ctx is not None else None
    if request is not None:
        headers = getattr(request, "headers", None) or {}
        ua = headers.get("User-Agent", "Unknown")
        lang = headers.get("Accept-Language", "Unknown")
        return f"User-Agent: {ua}\nLanguage: {lang}"
    return "No browser info (probably not in a server context)"

def python_version() -> str:
    return f"Python {sys.version.split()[0]} on {sys.platform}"

def bls_versions() -> str:
    s = ""
    s += f"is_pyodide: {running_from_pyodide}\n"
    s += f"brimfile: {bls.__version__}\n"
    s += f"brimview_widgets: {brimview_widgets.__version__}\n"
    s += f"HDF5_BLS_treat: {bls_processing.Treat_version}"
    return s

def get_loaded_third_party_versions():
    packages = {}
    for module_name in sys.modules.keys():
        try:
            dist = importlib.metadata.distribution(module_name)
            packages[dist.metadata["Name"]] = dist.version
        except importlib.metadata.PackageNotFoundError:
            # Not a package with distribution metadata (e.g., built-in or local module)
            continue
        except Exception:
            # Handle any other rare issues gracefully
            continue
    return packages

class DebugReport(pn.viewable.Viewer):

    def __init__(self, **params):
        super().__init__(**params)
        self._debug_markdown = pn.ui.Typography(variant='body1')
        self._debug_report = pn.ui.Dialog(
            self._debug_markdown,
            title="Debug report",
            width_option="md",
            sx={
                "zIndex": 2000,
                "& .MuiDialog-paper": {
                    # make sure the dialog is not taller than the viewport height 
                    # (the navbar is 64px and the dialog is vertically centered)
                    "maxHeight": "calc(98vh - 128px)",
                }
            },
            close_on_click=True,
            show_close_button=True,
        )
        self._debug_button = pn.ui.Button(
            label="Display debug report",
            icon="bug_report",
            variant="outlined",
            icon_size="1.1em",
        )
        self._debug_button.on_click(self._show_report)
    
    def _show_report(self, event=None):
        # Update dialog content only when shown
        self._debug_markdown.object = self._env_report()
        # `pmui.Dialog` is opened/closed via the `open` boolean param
        # (the older `pn.Modal` used `.show()`/`.hide()` instead).
        self._debug_report.open = True

    def _env_report(self):
        other_libs = get_loaded_third_party_versions()  
        other_libs_v = ""  
        for mod, ver in other_libs.items():
            other_libs_v += f"{mod}: {ver} \n"
        
        # The markdown string needs to be without tabs to be properly displayed in the widget. 
        return f"""
## General environment information:  

```
{get_url()}
{browser_info()}
{python_version()}  
```

## Brillouin libraries: 

```
{bls_versions()}
```

## 3rd party libraries:  

```
{other_libs_v}
```
            """

        
    def __panel__(self):
        return pn.ui.FlexBox(self._debug_button, self._debug_report, margin=5, align='center')
