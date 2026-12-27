"""GeoBaker game map compiler. Independent of the legacy QTR reader."""

__version__ = "2.0.0a2"

from .compiler import compile_map
from .pack import MapReader, pack

__all__ = ["MapReader", "compile_map", "pack"]
