from importlib import metadata as _metadata
from .array import *
from .raggedarray import *
from .datadir import DataDir, create_datadir
from .utils import PathLike

try:
    __version__ = _metadata.version('darr')
except _metadata.PackageNotFoundError:  # source tree that is not installed
    __version__ = 'unknown'


def open(path: PathLike, accessmode: str = 'r') -> Array | RaggedArray:
    """Open disk-based Darr array data for access.

    Instantiates the appropriate Darr object (Array or RaggedArray, detected
    automatically from the stored array description) through which the
    disk-based data can be read and, depending on `accessmode`, written using
    numpy indexing. No data is loaded into memory.

    Parameters
    ----------
    path: Path to the array directory
    accessmode: File access mode ('r' for read-only, 'r+' for read/write)

    Returns
    -------
    Array or RaggedArray object, based on the array type

    Raises
    ------
    ValueError: If array type is not supported

    """
    dd = DataDir(path)
    arraytype = dd.read_jsondict('arraydescription.json')['darrobject']
    if arraytype == 'Array':
        return Array(path=path, accessmode=accessmode)
    elif arraytype == 'RaggedArray':
        return RaggedArray(path=path, accessmode=accessmode)
    else:
        raise ValueError(f"'{arraytype}' not supported in this version of "
                         f"Darr")
