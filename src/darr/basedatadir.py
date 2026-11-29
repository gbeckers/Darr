# REMOVE this module in 1.0 version of Darr

import warnings
from collections.abc import Iterable

from .datadir import DataDir, create_datadir
from .utils import PathLike

def warn() -> None:
    warnings.warn("The use of `BaseDataDir` is deprecated in "
                  "versions of Darr >= 0.3. Use `DataDir`, and its "
                  "associated function `create_datadir` instead.",
                  FutureWarning)

class BaseDataDir(DataDir):

    def __init__(self, path: PathLike,
                 filenames: Iterable[str] | None = None) -> None:
        warn()
        DataDir.__init__(self, path=path, protectedpaths=filenames)


def create_basedatadir(path: PathLike, overwrite: bool = False) -> DataDir:
    warn()
    return create_datadir(path=path, overwrite=overwrite)