import hashlib
import textwrap
import json
import numpy as np
import time
import os
import re
from pathlib import Path
from functools import reduce
from operator import mul
import shutil
import tempfile as tf
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any, TypeAlias

# What darr accepts wherever it takes a file system path.
PathLike: TypeAlias = str | os.PathLike[str]

# believe it or not Python <3.8 does not have such a function
# and numpy.product returns int32 by default (!) causing disaster
# when calculating the size of large files
def product(iterable: Iterable[int]) -> int:
    return reduce(mul, iterable, 1)


def check_accessmode(accessmode: str,
                     validmodes: Iterable[str] = ('r', 'r+'),
                     makebinary: bool = False) -> str:
    if accessmode not in validmodes:
        raise ValueError(f"Mode should be one of {validmodes}, not "
                         f"'{accessmode}'")
    if makebinary:
        accessmode += 'b'
    return accessmode


class DDJSONEncoder(json.JSONEncoder):
    """This JSON encoder fixes the problem that numpy objects aren't
    serialized to JSON with the json library default JSONEncode. Since data
    often involves numpy, and many scientific libraries produce numpy objects,
    we convert these silently to something that is a Python primitive type

    """
    def default(self, obj: Any) -> Any:
        if isinstance(obj, np.integer):
            return int(obj)
        elif isinstance(obj, np.floating):
            return float(obj)
        elif isinstance(obj, np.datetime64):
            return str(obj)
        elif isinstance(obj, np.ndarray):
            return obj.tolist()
        elif hasattr(obj, 'decode'):
            return obj.decode("utf-8")
        else:
            return super(DDJSONEncoder, self).default(obj)


def write_jsonfile(path: PathLike, data: Any, sort_keys: bool = True,
                   indent: int | None = 4, ensure_ascii: bool = True,
                   skipkeys: bool = False,
                   cls: type[json.JSONEncoder] | None = None,
                   overwrite: bool = False) -> None:
    path = Path(path)
    if cls is None:
        cls = DDJSONEncoder
    if path.exists() and not overwrite:
        raise OSError(f"'{path}' exists, use 'overwrite' argument")
    try:
        json_string = json.dumps(data, sort_keys=sort_keys, skipkeys=skipkeys,
                                 ensure_ascii=ensure_ascii, indent=indent,
                                 cls=cls)
    except TypeError:
        s = f"Unable to serialize the metadata to JSON: {data}.\n" \
            f"Use character strings as dictionary keys, and only " \
            f"character strings, numbers, booleans, None, lists, " \
            f"and dictionaries as objects."
        raise TypeError(s)
    else:
        # utf-8 is ascii compatible
        if waituntilfileisfree(path):
            with open(path, 'w', encoding='utf-8') as fp:
                fp.write(json_string)
        else:
            raise PermissionError(f"Unable to write to '{path}'")


def fit_frames(totallen: float, chunklen: float,
               steplen: float | None = None) -> tuple[int, int, int]:
    """
    Calculates how many frames of 'chunklen' fit in 'totallen',
    given a step size of 'steplen'. This is intended for discrete cases (
    i.e. all lengths are integer numbers. Floats that can safely be casted
    to integers are silently allowed as input).

    Parameters
    ----------
    totallen: int
        Size of total. Must be 0 or larger.
    chunklen: int
        Size of frame. Must be 1 or larger.
    steplen: int
        Step size, defaults to chunksize (i.e. no overlap). Must be 1 or larger

    """

    if ((totallen % 1) != 0) or (totallen < 0):
        raise ValueError(f"invalid totalsize ({totallen})")
    if ((chunklen % 1) != 0) or (chunklen <= 0):
        raise ValueError(f"invalid chunklen ({chunklen})")
    if chunklen > totallen:
        return 0, 0, int(totallen)
    if steplen is None:
        steplen = chunklen
    else:
        if ((steplen % 1) != 0) or (steplen <= 0):
            raise ValueError("invalid stepsize")
    totallen = int(totallen)
    chunklen = int(chunklen)
    steplen = int(steplen)
    nchunks = ((totallen - chunklen) // steplen) + 1
    newsize = nchunks * steplen + (chunklen - steplen)
    remainder = totallen - newsize
    return nchunks, newsize, remainder

def filesha256(filepath: PathLike, blocksize: int = 2 ** 20) -> str:
    """Compute the checksum of a file."""
    m = hashlib.sha256()
    if waituntilfileisfree(filepath):
        with open(filepath, 'rb') as f:
            while True:
                buf = f.read(blocksize)
                if not buf:
                    break
                m.update(buf)
    else:
        raise PermissionError(f"Unable to read from '{filepath}'")   
    return m.hexdigest()

def wrap(s: str) -> str:
    return textwrap.fill(s, width=78, replace_whitespace=False)



@contextmanager
def tempdir(dirname: PathLike | None = '.', keep: bool = False,
            report: bool = False) -> Iterator[Path]:
    """Yields a temporary directory which is removed when context is closed."""
    tempdirname = tf.mkdtemp(dir=dirname)
    if report:
        print(f'created temporary directory {tempdirname}')
    try:
        yield Path(tempdirname)
    finally:
        if not keep:
            shutil.rmtree(tempdirname)
        if report:
            verb = 'kept' if keep else 'removed'
            print(f'{verb} temporary directory {tempdirname}')


@contextmanager
def tempdirfile(dirname: PathLike | None = None, keep: bool = False,
                report: bool = False) -> Iterator[Path]:
    """Yields a filename "tempfile" in a temporary directory which is
    removed when context is closed. Note that the directory is created,
    but the file "tempfile" not."""
    with tempdir(dirname=dirname, keep=keep, report=report) as tempdirname:
        yield tempdirname / "tempfile"


def waituntilfileisfree(path: PathLike, timeout: float = 10,
                        interval: float = 0.5) -> bool:
    """
    Waits until a file is free for access or a specified timeout is reached.

    This function repeatedly attempts to open a file in append mode, checking if it is
    locked or in use by another process. If the file becomes available, the function
    returns `True`. If the specified timeout duration is exceeded without the file
    becoming available, the function returns `False`. The check intervals can be
    configured using the `interval` parameter.

    Parameters
    ----------
    path : str
        The file path to check for availability.
    timeout : float, optional, default=10
        The maximum time (in seconds) to wait for the file to become available.
    interval : float, optional, default=0.5
        The time (in seconds) to wait between successive attempts to access the file.

    Returns
    -------
    bool
        Returns `True` if the file becomes available for access within the specified
        timeout duration, otherwise `False`.
    """
    start_time = time.time()
    while True:
        try:
            # open in read-binary so we do not create the file as a side
            # effect when it does not exist; a missing file is considered
            # 'free' (open/read elsewhere will raise the appropriate error)
            if not os.path.exists(path):
                return True
            with open(path, 'rb'):
                return True  # File is available
        except PermissionError:
            if time.time() - start_time > timeout:
                return False  # Timeout exceeded
            time.sleep(interval)


def _releasenumbers(v: str) -> list[int]:
    """Leading numeric release components of a version string.

    '0.5.5+3.gabc1234.dirty' -> [0, 5, 5], '0.7.0.dev2' -> [0, 7, 0],
    '0.6.3rc1' -> [0, 6, 3], '0+unknown' -> [0]. Older darr versions wrote
    versioneer strings like these into array description files.

    """
    match = re.match(r'\s*v?(\d+(?:\.\d+)*)', str(v))
    if match is None:
        raise ValueError(f"'{v}' is not a valid version string")
    return [int(p) for p in match.group(1).split('.')]


def compare_versionstrings(v1: str, v2: str) -> int:
    """Compare the release numbers of two version strings.

    Returns -1 if v1 < v2, 0 if equal, 1 if v1 > v2. Anything after the
    numeric release part (pre-release, dev or local labels) is ignored.

    """
    parts1 = _releasenumbers(v1)
    parts2 = _releasenumbers(v2)

    # Normalize length by padding with zeros
    max_len = max(len(parts1), len(parts2))
    parts1 += [0] * (max_len - len(parts1))
    parts2 += [0] * (max_len - len(parts2))

    # Compare parts
    for p1, p2 in zip(parts1, parts2):
        if p1 < p2:
            return -1  # v1 < v2
        elif p1 > p2:
            return 1  # v1 > v2
    return 0  # equal
