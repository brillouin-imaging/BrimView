import io
import pandas as pd
import panel as pn
import param
import holoviews as hv
import numpy as np
import yaml
import scipy

import time
import brimfile as bls
from .models import BlsProcessingModels, MultiPeakModel
from .fit_initial_guess import initial_peak_guess, water_shift_and_width
from .bls_data_visualizer import BlsDataVisualizer

from .utils import catch_and_notify, safe_get, loading_spinner, notify
from .logging import logger

from panel.widgets.base import WidgetBase
from panel.custom import PyComponent
from .bls_types import bls_param
from .widgets import SwitchWithLabels, CustomPMuiCard

import panel_material_ui as pmui

from bokeh.models.widgets.tables import HTMLTemplateFormatter


# Colour of the acquired data points, for the light and the dark (key: `dark_theme`)
# theme of the page. The plot background follows the theme, but black points would
# be invisible on the dark background.
RAW_POINTS_COLORS = {False: "black", True: "lightgrey"}


def _is_missing_value(value) -> bool:
    """Return True if a scalar quantity value is missing (None or NaN/NA)."""
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _convert_numpy(obj):
    """
    Utility function to convert a Dict with numpy object into a Dict with "pure" python object.
    Usefull if you plan on serializing / dumping the dict.
    """
    if isinstance(obj, dict):
        return {k: _convert_numpy(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_convert_numpy(v) for v in obj]
    elif isinstance(obj, np.generic):
        return obj.item()  # Convert NumPy scalar to Python scalar
    else:
        return obj


class FitParam(pn.viewable.Viewer):
    """
    Storing as a sub-parameterized to avoid polluting the main param space
    """

    # TODO: move this as it's own widget ?

    process = param.Boolean(
        default=True,
        label="Auto re-fit when clicking on a new pixel",
        doc="If enabled, the fit will be recomputed when clicking on a new pixel. If disabled, the previous fit will be used.",
        allow_refs=True,
    )

    model = param.Selector(
        objects=BlsProcessingModels.to_param_dict(),
        doc="Select which processing model to use",
        instantiate=True,
        allow_refs=True,
    )

    fitted_parameters = param.DataFrame(
        default=None,
        doc="""Parameters from the fit. This is expected to be in the form:
        {
            "peak_name": {"param1": value1, "param2": value2, ...}, 
            "peak_name2": {...},
            ...
        }""",
    )

    # Fires ONLY when the user edits a cell in `_table`. 
    # Deliberately separate from # `fitted_parameters`/`_table.value`: 
    # those also change every time a fit completes (`_update_table` 
    # below writes the result back into `_table`),
    # so a consumer that wants to react to "the user changed a constraint"
    # must not depend on `_table.value` directly - that value is also the
    # fit's own write-back target, and depending on it would let a fit's own
    # write trigger another fit (see `BlsSpectrumVisualizer.plot_spectrum`).
    constraints_edited = param.Event(
        doc="Triggered when the user edits a fit-constraint cell in the table."
    )

    def __init__(self, **params):
        super().__init__(**params)
        # Whether the user changed a fit constraint since the last reset
        self.user_edited = False
        # Creating some widget
        self._process_switch = SwitchWithLabels(
            name="",
            value=True,
            label_true="Enable",
            label_false="Disable",
        )
        self.process = self._process_switch.param.value

        self._model_dropdown = pn.widgets.Select.from_param(self.param.model, width=200)

        self._table = pn.ui.Tabulator(
            self._default_dataframe(),
            show_index=False,
            disabled=False,
            groupby=["Peak"],
            hidden_columns=["Peak", "Description"],
            configuration={
                "groupStartOpen": True  # This makes all groups collapsed initially
            },
            editors={
                # Making sure these 2 columns are not editable
                "Parameter": None,
                "Value": None,
                "Description": None,
                "Lower bound": {"type": "number"},
                "Starting value": {"type": "number"},
                "Upper bound": {"type": "number"},
            },
            groups={
                "Fit constraints (🖉)": ["Lower bound", "Starting value", "Upper bound"]
            },
            formatters={
                "Parameter": HTMLTemplateFormatter(
                    template="""
                    <% if (typeof Description !== "undefined" && Description) { %>
                        <span class="dotted-tooltip" title="<%= Description %>"><%= value %></span>
                    <% } else { %>
                        <span><%= value %></span>
                    <% } %>
                    """
                )
            },
            stylesheets=[
                """
                .dotted-tooltip {
                    border-bottom: 1px dotted #333;  /* dotted underline */
                    cursor: help;                    /* cursor hint */
                }        
                """
            ],
            visible = False
        )
        # `on_edit` fires only for a genuine user cell edit - never for a
        # programmatic `.value = ...` assignment (e.g. `_update_table` below)
        self._table.on_edit(self._on_constraint_edit)

        self._reset_button = pn.ui.Button(
            label="Reset constraints", color="primary", visible=False
        )
        self._reset_button.align = ("start", "end")
        self._reset_button.on_click(self._reset_fitted_parameters)

        # For type annotation
        self.model: BlsProcessingModels
        self.fitted_parameters
        self.process: bool

    def set_enabled(self, enabled: bool):
        """
        Enable/disable the controls of this fit (e.g. when the file has no analysis results,
        so there is no fit to display or to start a re-fit from).
        """
        with pn.io.hold():
            self._process_switch._switch.disabled = not enabled
            self._reset_button.disabled = not enabled
            if enabled:
                # whether the model dropdown is usable depends on the number of models
                self._update_model_widget()
            else:
                self._model_dropdown.disabled = True

    def _on_constraint_edit(self, event):
        # (remembered until the constraints are reset)
        self.user_edited = True
        self.param.trigger("constraints_edited")

    def _update_model_widget(self):
        if len(self.param.model.objects) == 1:
            self._model_dropdown.disabled = True
            self._model_dropdown.description = self.param.model.doc
        else:
            self._model_dropdown.disabled = False
            self._model_dropdown.description = self.param.model.doc

    def _reset_fitted_parameters(self, _event):
        self.user_edited = False
        self.fitted_parameters = None
        # trigger the constraints_edited event to update the table
        self.param.trigger("constraints_edited")

    def _default_dataframe(self, with_fitting_constraint: bool = True):
        if with_fitting_constraint:
            return pd.DataFrame(
                {
                    "Parameter": [],
                    "Value": [],
                    "Description": [],
                    "Lower bound": [],
                    "Starting value": [],
                    "Upper bound": [],
                }
            )
        else:
            return pd.DataFrame(
                {
                    "Parameter": [],
                    "Value": [],
                    "Description": [],
                }
            )

    def force_single_model(
        self, model: BlsProcessingModels, tooltip_text: None | str = None
    ):
        with pn.io.hold():
            # Assign the objets first, otherwise updating the model will trigger a ValueError
            self.param.model.objects = [model]
            self.model = model
            # Drive the widget's displayed label directly from the {label: value} dict,
            # but keep the param's own .objects a plain list of values - assigning a dict
            # straight to a Selector's .objects can leave the widget's labels unpopulated.
            # N.B. Updating the dropdown's options before the `model` param can cause an infinite recursion
            self._model_dropdown.options = {model.label: model}
            if tooltip_text is not None:
                self.param.model.doc = tooltip_text
        self._update_model_widget()

    @pn.depends(
        "fitted_parameters",
        watch=True,
    )
    def _update_table(self):
        if self.fitted_parameters is None:
            self._table.visible = False
            self._table.value = self._default_dataframe()
            return
        
        self._table.value = self.fitted_parameters
        self._table.visible = True

    def __panel__(self):
        return pn.ui.Card(
            self._process_switch,
            pn.ui.Row(self._model_dropdown, self._reset_button),
            self._table,
            title=self.name,
            margin=5,
            collapsed = True,
        )


class BlsSpectrumVisualizer(WidgetBase, PyComponent):
    """Class to display a spectrum from a pixel in the image."""

    text = param.String(
        default="Click on the image to get pixel coordinates", precedence=-1
    )

    dataset_zyx_coord = param.NumericTuple(
        default=None, length=3, allow_refs=True, doc=""
    )
    busy = param.Boolean(default=False, doc="Is the widget busy?")

    def get_coordinates(self) -> tuple[int, int, int]:
        """
        Returns:
            (z, y, x): as int/pixel coordinates
        """
        z = self.dataset_zyx_coord[0]
        y = self.dataset_zyx_coord[1]
        x = self.dataset_zyx_coord[2]
        return (z, y, x)


    value = param.ClassSelector(
        class_=bls_param,
        default=None,
        precedence=-1,
        doc="BLS file/data/analysis",
        allow_refs=True,
    )

    results_at_point = param.Dict(label="Result values at this point", precedence=-1)

    dark_theme = param.Boolean(
        default=False,
        precedence=-1,
        doc="Whether the page uses the dark theme (linked to the light/dark toggle of the page).",
        allow_refs=True,
    )

    def __init__(self, result_plot: BlsDataVisualizer, **params):
        self.spinner = pmui.CircularProgress(
            value=False, size=20, label="Idle", visible=True
        )
        self.bls_spectrum_in_image = None
        # `_source_key` of the displayed spectrum
        self._spectrum_source = None
        # (data, (water shift, water width) or None) used by `_initial_guess`
        self._water_cache = None
        params["label"] = "Spectrum visualization"
        super().__init__(**params)
        self.tooltip = "**Click on the image** to display the spectrum at the selected pixel. If a fit model is available, it will be displayed as well."
        self._csv_download = pn.ui.FileDownload(
            callback=self.csv_export,
            filename="raw_data.csv",
            color="primary",
            auto=True,
            disabled=True,
        )
        # Watch tap stream updates

        # Reference to the "main" plot_click
        self.dataset_zyx_coord = result_plot.param.dataset_zyx_click

        self.saved_fit = FitParam(name="Saved fit")
        self.auto_refit = FitParam(name="Auto re-fit")
        # make the auto_refit off by default
        self.auto_refit._process_switch.value = False

        # Configure saved_fit widget
        self.saved_fit.force_single_model(
            BlsProcessingModels.Lorentzian, "Using default peak model"
        )

        # Configure autore_fit widget
        self.auto_refit._reset_button.visible = True

        # Shown when the file has no analysis results (see `_update_analysis_availability`)
        self._no_analysis_alert = pn.ui.Alert(
            object=(
                "No analysis results present in the file: there is no saved fit to show. "
                "The “Auto re-fit” can still be used to fit the spectrum."
            ),
            severity="info",  # (the default one is "success")
            visible=False,
            sizing_mode="stretch_width",
            margin=5,
        )

        # Set last: `_update_analysis_availability` listens to it and needs the widgets above
        self.value: bls_param = bls_param(
            file=result_plot.param.bls_file,
            data=result_plot.param.bls_data,
            analysis=result_plot.param.bls_analysis,
        )

        # Annoation help
        self.model_fit: BlsProcessingModels

    @pn.depends("value.data", "value.analysis", watch=True)
    def _update_analysis_availability(self):
        """
        Without analysis results there is no saved fit to show. The auto re-fit does not need
        them (it starts from values estimated from the spectrum, see `_initial_guess`).
        """
        no_analysis = (
            self.value is not None
            and self.value.data is not None
            and self.value.analysis is None
        )
        with pn.io.hold():
            self._no_analysis_alert.visible = no_analysis
            self.saved_fit.set_enabled(not no_analysis)
            if no_analysis:
                self.saved_fit.fitted_parameters = None
            if self.value is None or self.value.data is None:
                self.bls_spectrum_in_image = None
            self._csv_download.disabled = not self._has_spectrum()

    def _source_key(self):
        """Identifies the data group a spectrum comes from: (file, data group index)"""
        try:
            return (self.value.file.filename, self.value.data.get_index())
        except Exception:
            return None

    @pn.depends("value.analysis", watch=True)
    def _refresh_spectrum_on_new_analysis(self):
        """
        The analysis results of the data group changed (e.g. the spectra were just analyzed
        from the "(Re-)analyze spectra" tab, or another result was selected): update the
        displayed spectrum, so that it doesn't keep showing the previous ones until
        another pixel is clicked. Nothing to do for a different data group, whose pixel
        coordinates have no relation with the displayed ones.
        """
        if (
            self.bls_spectrum_in_image is None
            or self.dataset_zyx_coord is None
            or self._spectrum_source is None
            or self._spectrum_source != self._source_key()
        ):
            return
        self.retrieve_point_rawdata()

    @staticmethod
    def _get_peak_quantities(qts, peak, default=None) -> dict:
        """
        Look up width/shift/amplitude/offset for a single peak from the
        `results_at_point` quantities dict (as produced by
        `get_spectrum_and_all_quantities_in_image`), using `default` for any
        quantity that's missing at that point — except `offset`, which is
        optional in BRIM analysis results and assumed to be 0 when missing.

        Shared by `_compute_fitted_curves` (saved fit) and `auto_refit_and_plot`
        (auto re-fit), which both need the same four values per peak.
        """
        offset = safe_get(
            qts, bls.Data.AnalysisResults.Quantity.Offset.name, peak.name, default=0
        )
        if _is_missing_value(offset):
            offset = 0
        return {
            "width": safe_get(
                qts, bls.Data.AnalysisResults.Quantity.Width.name, peak.name, default=default
            ),
            "shift": safe_get(
                qts, bls.Data.AnalysisResults.Quantity.Shift.name, peak.name, default=default
            ),
            "amplitude": safe_get(
                qts, bls.Data.AnalysisResults.Quantity.Amplitude.name, peak.name, default=default
            ),
            "offset": offset,
        }

    @catch_and_notify(prefix="<b>Compute fitted curves: </b>")
    def _compute_fitted_curves(self, x_range: np.ndarray, z, y, x):
        if self.saved_fit.process is False:
            return []
        if self.value.analysis is None:
            # no analysis results -> no saved fit
            self.saved_fit.fitted_parameters = None
            return {}

        fits = {}
        qts = self.results_at_point
        df_rows = []

        for peak in self.value.analysis.list_existing_peak_types():
            quantities = self._get_peak_quantities(qts, peak, default=None)
            width = quantities["width"]
            shift = quantities["shift"]
            amplitude = quantities["amplitude"]
            offset = quantities["offset"]

            for parameter, value in quantities.items():
                df_rows.append({"Peak": peak.name, "Parameter": parameter, "Value": value})

            if width is None or shift is None or amplitude is None:
                notify(
                    "warning",
                    f"Skipping peak {peak.name} due to missing parameters: "
                    f"width={width}, shift={shift}, amplitude={amplitude}",
                )
                continue
            try:
                y_values = self.saved_fit.model.func_with_bls_args(
                    x_range, shift, width, amplitude, offset
                )
                fits[peak.name] = y_values
            except Exception as e:
                notify("error", f"Error computing fit for peak {peak.name}: {e}")
                continue

        self.saved_fit.fitted_parameters = pd.DataFrame(df_rows)
        return fits

    @pn.depends("loading", watch=True)
    def _on_loading(self):
        loading_spinner(self)  # Call the function from utils.py

    def fitted_curves(self, x_range: np.ndarray, z, y, x):
        logger.info(f"Computing fitted curves at ({time.time()})")
        fits = self._compute_fitted_curves(x_range, z, y, x)
        curves = []
        for fit in fits:
            # TODO: check if self.saved_fit.model.name is updated before this function is called, otherwise the label will be wrong
            curves.append(
                hv.Curve((x_range, fits[fit]), label=f"Fitted {self.saved_fit.model.name} ({fit})").opts(
                    axiswise=True
                )
            )

        return curves

    def _initial_guess(self, PSD, frequency) -> tuple[int, dict]:
        """
        Number of peaks and starting values of the auto re-fit when the file has no analysis
        results: the maximum of the spectrum around the shift and linewidth of water.
        """
        data = self.value.data
        if self._water_cache is None or self._water_cache[0] is not data:
            try:
                water = water_shift_and_width(data)
            except ValueError as e:
                water = None
                notify(
                    "warning",
                    f"Auto re-fit: the shift and linewidth of water cannot be computed ({e}). "
                    "The starting values are estimated from the spectrum only.",
                    duration=8000,
                )
            # kept for the other pixels (and the notification is shown only once per data group)
            self._water_cache = (data, water)
        water = self._water_cache[1]
        water_shift, water_width = water if water is not None else (None, None)
        return initial_peak_guess(PSD, frequency, water_shift, water_width)

    # TODO: rename to something better
    def auto_refit_and_plot(self, x_range, PSD, frequency, PSD_units, frequency_units):
        if self.auto_refit.process is False:
            return []

        logger.info("Re-fitting curves...")
        psd_arr = np.asarray(PSD, dtype=float).ravel()
        freq_arr = np.asarray(frequency, dtype=float).ravel()
        valid = np.isfinite(psd_arr) & np.isfinite(freq_arr)
        valid_PSD = psd_arr[valid]
        valid_frequency = freq_arr[valid]

        has_analysis = self.value.analysis is not None
        if has_analysis:
            n_peaks = len(self.value.analysis.list_existing_peak_types())
            guess = None
        else:
            # No saved fit to start from: estimate the starting values from the spectrum
            n_peaks, guess = self._initial_guess(valid_PSD, valid_frequency)
        # Creating the multipeak model function
        multi_peak_model = MultiPeakModel(
            base_model=self.auto_refit.model, n_peaks=n_peaks
        )
        if valid_frequency.size < multi_peak_model.n_args:
            raise ValueError(
                f"Not enough finite points ({valid_frequency.size}) to fit "
                f"{multi_peak_model.n_args} parameters"
            )

        # Retrieving paramters from saved fit
        previous_fits = {}
        qts = self.results_at_point
        i = 0
        if has_analysis:
            for peak in self.value.analysis.list_existing_peak_types():
                quantities = self._get_peak_quantities(qts, peak, default=0)

                # Converting to HDF5_BLS_treat naming
                previous_fits[f"b{i}"] = quantities["offset"]
                previous_fits[f"a{i}"] = quantities["amplitude"]
                previous_fits[f"nu0{i}"] = quantities["shift"]
                previous_fits[f"gamma{i}"] = quantities["width"]
                i += 1
        else:
            previous_fits = guess

        logger.info(f"[TRACE] saved fit: {previous_fits}")

        # If possible, we use existing/previous information for the fit
        # This allows for GUI interaction
        stored_fitted_parameters = {}
        stored_upper_bounds = {}
        stored_starting_values = {}
        stored_lower_bounds = {}
        # Only reuse stored starting values/bounds when the user explicitly edited them;
        # otherwise every pixel starts from its own saved fit (or estimated initial guess).
        if self.auto_refit.fitted_parameters is not None and self.auto_refit.user_edited:
            rows: pd.DataFrame = self.auto_refit.fitted_parameters
            # Converting from pd.DataFrame into the dict of parameters
            for (
                index,
                row,
            ) in (
                rows.iterrows()
            ):  # TODO: supposedly very slow, probably best to change this (make the model accept dataframes ? )
                peak = row["Peak"]
                param = row["Parameter"]

                stored_fitted_parameters[f"{param}{peak}"] = row["Value"]
                stored_upper_bounds[f"{param}{peak}"] = row["Upper bound"]
                stored_starting_values[f"{param}{peak}"] = row["Starting value"]
                stored_lower_bounds[f"{param}{peak}"] = row["Lower bound"]

        # Checking if what we got is still compatible with what we want
        # (ie parameters for 2 peaks and we want 2 peaks)
        if len(stored_starting_values) == multi_peak_model.n_args:
            # Using the values from the table for the fit
            p0 = multi_peak_model._flatten_kwargs(stored_starting_values)
            lower_bounds = multi_peak_model._flatten_kwargs(stored_lower_bounds)
            upper_bounds = multi_peak_model._flatten_kwargs(stored_upper_bounds)

        else:
            # Using "default" values: values from the saved fit + no bounds
            p0 = multi_peak_model._flatten_kwargs(previous_fits)
            lower_bounds = [-np.inf] * len(p0)
            upper_bounds = [np.inf] * len(p0)

        try:
            # perform fit
            logger.info(
                "[TRACE] scipy.curve_fit called with: \n"
                + f"p0 = {p0} \n"
                + f"lower bounds = {lower_bounds} \n"
                + f"upper bounds = {upper_bounds}"
            )

            popt, pcov = scipy.optimize.curve_fit(
                multi_peak_model.function_flat,
                valid_frequency,
                valid_PSD,
                p0=p0,
                bounds=(lower_bounds, upper_bounds),
            )
            y_fit = multi_peak_model.function_flat(x_range, *popt)

            return [
                hv.Curve((x_range, y_fit), label=f"{multi_peak_model.label}").opts(
                    axiswise=True, line_dash="dotted", color="green", line_width=4
                )
            ]
        except Exception as e:
            # TODO: Make a cleaner way to put some values in storage
            popt = p0
            raise e
        finally:  # Whether the fit fails or not, we want to store the arguments
            arg_description = self.auto_refit.model.arguments_documentation

            # Saving the different informations from the curve_fit as dict.
            # These are combined into a single DataFrame below and assigned to
            # `fitted_parameters` in one write, so only one update/redraw is triggered.

            fitted_parameters = multi_peak_model.unflatten_args_grouped(popt)
            upper_bounds = multi_peak_model.unflatten_args_grouped(upper_bounds)
            starting_values = multi_peak_model.unflatten_args_grouped(p0)
            lower_bounds = multi_peak_model.unflatten_args_grouped(lower_bounds)
            rows = []
            for name, value in fitted_parameters.items():
                for param_name, param_value in value.items():
                    rows.append(
                        {
                            "Peak": name,
                            "Parameter": param_name,
                            "Value": param_value,
                            "Upper bound": upper_bounds[name][param_name],
                            "Starting value": starting_values[name][param_name],
                            "Lower bound": lower_bounds[name][param_name],
                            "Description": arg_description.get(
                                param_name, "Fitting variable"
                            ),
                        }
                    )

            self.auto_refit.fitted_parameters = pd.DataFrame(rows)

    @pn.depends("dataset_zyx_coord", watch=True, on_init=False)
    @catch_and_notify(prefix="<b>Retrieve data: </b>")
    def retrieve_point_rawdata(self):
        self.loading = True
        now = time.time()
        logger.info(f"retrieve_point_rawdata at {now:.4f} seconds")

        (z, y, x) = self.get_coordinates()
        if self.value is not None and self.value.data is not None:
            if self.value.analysis is None:
                # No analysis results in the file: there are no quantities and no saved fit,
                # but the acquired spectrum can still be displayed
                self.bls_spectrum_in_image = self.value.data.get_spectrum_in_image(
                    (z, y, x)
                )
                # `results_at_point` is what `plot_spectrum` listens to, but it is empty
                # for every pixel: assigning an empty dict again would not notify it.
                if self.results_at_point == {}:
                    self.param.trigger("results_at_point")
                else:
                    self.results_at_point = {}
            else:
                # First updating self.saved_fit.model
                try:
                    used_model = self.value.analysis.fit_model
                    used_model = BlsProcessingModels.from_brimfile_models(used_model)
                    tooltip_text = "The peak model was retrieved from the file's metadata"
                except Exception as e:

                    # If the user is not wanting to display the saved_fit, then let's just do this silently
                    if self.saved_fit.process:
                        notify(
                            "warning",
                            f"`Saved fit`: Continuing with default peak function \n ({e})",
                        )
                    used_model = BlsProcessingModels.Lorentzian
                    tooltip_text = f"Impossible to use file's metadata to determine the peak model. Using a default peak model instead. \n(Reported error: *{e}*)"

                self.saved_fit.force_single_model(used_model, tooltip_text)

                # Then updating the rest
                self.bls_spectrum_in_image, self.results_at_point = (
                    self.value.data.get_spectrum_and_all_quantities_in_image(
                        self.value.analysis, (z, y, x)
                    )
                )
        else:
            self.bls_spectrum_in_image = None

        self._spectrum_source = (
            self._source_key() if self.bls_spectrum_in_image is not None else None
        )
        self._csv_download.disabled = not self._has_spectrum()

        now = time.time()
        logger.info(f"retrieve_point_rawdata at {now:.4f} seconds [done]")
        self.loading = False

    # `auto_refit.constraints_edited` fires only for a genuine user edit of a
    # Lower/Starting/Upper bound cell (see `FitParam._on_constraint_edit`).
    # Deliberately NOT `auto_refit._table.value`/`auto_refit.fitted_parameters`:
    # those are also the write-back target of `auto_refit_and_plot` below, so
    # depending on them here would make this method's own side effect
    # re-trigger itself - plot_spectrum -> auto_refit_and_plot ->
    # auto_refit.fitted_parameters -> auto_refit._table.value -> plot_spectrum
    # -> ... 
    @pn.depends(
        "results_at_point",
        "saved_fit.process",
        # "saved_fit.model", #this is not user changeable anymore - read from the brimfile instead
        "auto_refit.process",
        "auto_refit.model",
        "auto_refit.constraints_edited",
        "value",
        "dark_theme",  # the colour of the data points depends on the theme
        on_init=False,
    )
    @catch_and_notify(prefix="<b>Plot spectrum: </b>")
    def plot_spectrum(self):
        self.loading = True
        now = time.time()
        logger.debug(f"plot_spectrum at {now:.4f} seconds")
        (z, y, x) = self.get_coordinates()
        # Generate a fake spectrum for demonstration purposes
        curves = []
        # The fits are computed from the analysis results, which a file may not have
        has_analysis = self.value is not None and self.value.analysis is not None
        if (
            self.value is not None
            and self.value.data is not None
            and self.bls_spectrum_in_image is not None
            # (the pixels without any spectrum, in sparse data, give None)
            and self.bls_spectrum_in_image[0] is not None
        ):
            (PSD, frequency, PSD_units, frequency_units) = self.bls_spectrum_in_image
            finite_freq = np.asarray(frequency, dtype=float)
            finite_freq = finite_freq[np.isfinite(finite_freq)]
            if finite_freq.size >= 2 and finite_freq.min() < finite_freq.max():
                x_range = np.arange(finite_freq.min(), finite_freq.max(), 0.1)
            else:
                x_range = np.array([], dtype=float)

            # Try catch clauses, so that an error in one curve doesn't
            # block the others to be displayed
            try:
                if self.saved_fit.process and has_analysis:
                    saved_curves = self.fitted_curves(x_range, z, y, x)
                    curves.extend(saved_curves)
            except Exception as e:
                notify("warning", f"`Plot saved fit:` {e}")

            try:
                if self.auto_refit.process:
                    refit_curves = self.auto_refit_and_plot(
                        x_range, PSD, frequency, PSD_units, frequency_units
                    )
                    curves.extend(refit_curves)
            except Exception as e:
                notify("warning", f"`Auto-refit:` {e}")

        else:
            logger.warning("No BLS data available. Cannot plot spectrum.")
            # If no data is available, we create empty values
            (PSD, frequency, PSD_units, frequency_units) = ([], [], "", "")
        logger.info(f"Retrieving spectrum took {time.time() - now:.4f} seconds")
        # Get and plot raw spectrum
        h = [
            hv.Points(
                (frequency, PSD),
                kdims=[
                    hv.Dimension("Frequency", unit=frequency_units),
                    hv.Dimension("PSD", unit=PSD_units),
                ],
                label=f"Acquired points",
            ).opts(
                color=RAW_POINTS_COLORS[self.dark_theme],
                axiswise=True,
                marker="+",
                size=10,
                tools=["hover"],  # tooltip with the frequency and PSD (with units) of the point
            )
            # * hv.Curve((frequency, PSD), label=f"interpolation").opts(
            #     color="black",
            #     axiswise=True,
            # )
        ]

        h.extend(curves)

        logger.info(f"Creating holoview object took {time.time() - now:.4f} seconds")
        self.loading = False

        return hv.Overlay(h).opts(
            axiswise=True,
            legend_position="bottom",
            legend_cols=3,
            responsive=True,
            show_grid=True,
            title=f"Spectrum at index (z={z}, y={y}, x={x})",
        )

    @catch_and_notify(prefix="<b>Export metadata: </b>")
    def _export_experiment_metadata(self) -> str:
        full_metadata = {}
        for type_name, type_dict in (
            self.value.data.get_metadata().all_to_dict().items()
        ):
            full_metadata[type_name] = {}
            # metadata_dict = metadata.to_dict(type)
            for parameter, item in type_dict.items():
                full_metadata[type_name][parameter] = {}
                full_metadata[type_name][parameter]["value"] = item.value
                full_metadata[type_name][parameter]["units"] = item.units

        metadata_dict = {
            "filename": self.value.file.filename,
            "dataset": {
                "name": self.value.data.get_name(),
                "metadata": full_metadata,
            },
        }
        return yaml.dump(metadata_dict, default_flow_style=False, sort_keys=False)

    def _csv_export_header(self):
        metadata = _convert_numpy(self.results_at_point)
        (z, y, x) = self.get_coordinates()
        header = f"Spectrum from a single point (z={z}, y={y}, x={x}).\n"
        header += " ==== Experiment Metadata ==== \n"
        header += self._export_experiment_metadata()
        header += " ==== Spectrum Metadata ==== \n"
        header += yaml.dump(metadata, default_flow_style=False, sort_keys=False)
        header += "\n"
        header = "\n".join(f"# {line}" for line in header.splitlines())
        return header

    def _has_spectrum(self) -> bool:
        """Return True when a valid, non-empty pixel spectrum is currently loaded."""
        return (
            self.value is not None
            and self.value.data is not None
            and self.dataset_zyx_coord is not None
            and self.bls_spectrum_in_image is not None
            and self.bls_spectrum_in_image[0] is not None
            and self.bls_spectrum_in_image[1] is not None
        )

    @catch_and_notify(prefix="<b>Export CSV: </b>")
    def csv_export(self):
        """
        Create an in-memory CSV buffer with the data from the current plot for download.

        The buffer has a header part (in comment style #), with all the metadata regarding this specific acquisition point.

        Rough structure:
        ```
        # Spectrum from (z, y, x)
        #
        # {Metadata from the bls file}
        #
        # {Metadata from the specific spectrum}
        Frequency,PSD,[fits, ...]
        -5.086766652931395,705.0,537.789088340407,1035.9203244463108
        -5.245067426251495,995.0,537.681849973285,1206.9780168102159
        -5.403368199571595,1372.0,537.5790197104791,1473.234854548628
        ```

        """
        if not self._has_spectrum():
            notify("warning", "No spectrum available to export.")
            return None

        (z, y, x) = self.get_coordinates()
        PSD, frequency, PSD_unit, freq_unit = self.bls_spectrum_in_image
        if self.value.analysis is not None:
            fits = self._compute_fitted_curves(frequency, z, y, x)
        else:
            fits = {}  # no analysis results -> no saved fit

        # Prepare DataFrame
        df = pd.DataFrame(
            {
                "Frequency": frequency,
                "PSD": PSD,
            }
        )
        for fit in fits:
            df[fit] = fits[fit]

        buf = io.StringIO()
        buf.write(self._csv_export_header())
        buf.write("\n")  # Starting at a new line
        df.to_csv(buf, index=False)
        buf.seek(0)
        return buf

    def __panel__(self):

        return CustomPMuiCard(
            self._no_analysis_alert,
            pn.ui.HoloViews(
                self.plot_spectrum,
                height=300,  # Not the greatest solution
                sizing_mode="stretch_width",
            ),
            self._csv_download,
            pn.ui.FlexBox(self.auto_refit, self.saved_fit),
            title=self.label,
            spinner=self.spinner,
            tooltip=self.tooltip,
            sizing_mode="stretch_width",
        )
