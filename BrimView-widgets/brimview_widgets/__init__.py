__version__ = "0.6.1"

from .bls_file_input import BlsFileInput
from .bls_data_visualizer import BlsDataVisualizer
from .bls_subtypes import BlsRawDataVisualizer
from .bls_spectrum import BlsSpectrumVisualizer
from .s3file_selector import S3FileSelector
from . sampledata_loader import SampledataLoader
from .bls_metadata import BlsMetadata
from .debug_report_widget import DebugReport
from .environment import running_from_pyodide
from .bls_statistics import BlsStatistics
from .bls_zarr_info import BlsZarrInfo

from .browser_file_selectors import CustomJSFileInput

# Keep desktop-only widgets out of the wasm package
if not running_from_pyodide:
    from .local_file_selectors import TinkerFileSelector
    from .bls_do_treatment import BlsDoTreatment
