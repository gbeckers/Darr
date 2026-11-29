import hashlib
import textwrap
import json
import numpy as np
import time
import os
import re
import secrets
import stat
from pathlib import Path
from functools import reduce
from operator import mul
import shutil
import tempfile as tf
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any, TypeAlias

# Windows holds files that other processes have open, so file access is
# retried briefly there (see read_textfile, _replace, waituntilfileisfree).
# A module constant, so tests can exercise those paths on any system.
_WINDOWS = os.name == 'nt'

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
        write_textfile_atomic(path, json_string)


def read_textfile(path: PathLike, timeout: float = 2,
                  interval: float = 0.05) -> str:
    """Read a UTF-8 text file, retrying briefly on Windows.

    On Windows, opening a file fails with PermissionError at the moment
    another process replaces it (see `write_textfile_atomic`), so a reader
    retries for up to `timeout` seconds. Elsewhere it reads at once.

    """
    start_time = time.monotonic()
    while True:
        try:
            with open(path, 'r', encoding='utf-8') as fp:
                return fp.read()
        except PermissionError:
            if not _WINDOWS or time.monotonic() - start_time > timeout:
                raise
            time.sleep(interval)


def write_textfile_atomic(path: PathLike, text: str) -> None:
    """Replace the contents of a text file (UTF-8) in one step.

    The text is written to a temporary file in the same directory, which then
    replaces `path`. Another process reading `path` at the same time
    therefore sees either the complete old or the complete new contents,
    never a partly written file.

    """
    path = Path(path)
    exists = path.exists()
    # Replacing a file only needs write permission on the directory, so
    # check the file itself, as writing it in place would: a file made
    # read-only (e.g. to protect raw data) must stay unchanged.
    if exists and not os.access(path, os.W_OK):
        raise PermissionError(f"'{path}' is not writeable")
    # Not tempfile.mkstemp: that creates the file with mode 0600, which would
    # make the result unreadable for other users. open(..., 'x') applies the
    # normal umask, as writing the file in place did.
    tmpname = path.parent / f'.{path.name}.{os.getpid()}.' \
                            f'{secrets.token_hex(4)}.tmp'
    try:
        with open(tmpname, 'x', encoding='utf-8') as fp:
            fp.write(text)
        if exists:  # keep the permissions the file had
            os.chmod(tmpname, stat.S_IMODE(os.stat(path).st_mode))
        _replace(tmpname, path)
    except BaseException:
        if os.path.exists(tmpname):
            os.unlink(tmpname)
        raise


def _replace(src: PathLike, dst: PathLike, timeout: float = 2,
             interval: float = 0.05) -> None:
    """os.replace, retried for a short while on Windows, where it fails
    while another process has `dst` open (e.g. a reader, or a virus
    scanner)."""
    start_time = time.monotonic()
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not _WINDOWS or time.monotonic() - start_time > timeout:
                raise
            time.sleep(interval)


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


def waituntilfileisfree(path: PathLike, timeout: float = 2,
                        interval: float = 0.05) -> bool:
    """Wait until a file can be opened, on Windows only.

    On Windows, a file cannot be opened while another process holds it in
    a conflicting way, which can happen briefly (e.g. a virus scanner or
    indexer reading a new file). There, this function retries opening the
    file for reading until it succeeds or `timeout` seconds have passed.

    On other systems files are never held like that, so it returns `True`
    immediately and leaves any error (such as missing permissions) to the
    actual open call, which reports it accurately.

    Parameters
    ----------
    path : str or pathlib.Path
        The file path to check for availability.
    timeout : float, optional, default=2
        The maximum time (in seconds) to wait for the file to become available.
    interval : float, optional, default=0.05
        The time (in seconds) to wait between attempts.

    Returns
    -------
    bool
        `True` if the file can be opened (or does not exist, or this is not
        Windows), `False` if it was still held by another process after
        `timeout` seconds.

    """
    if not _WINDOWS:
        return True
    start_time = time.monotonic()
    while True:
        try:
            # read-binary, so that a missing file is not created as a side
            # effect; a missing file counts as free (the actual open call
            # will report it)
            if not os.path.exists(path):
                return True
            with open(path, 'rb'):
                return True
        except PermissionError:
            if time.monotonic() - start_time > timeout:
                return False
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
