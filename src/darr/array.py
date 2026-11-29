"""Darr is a Python library for storing numeric data arrays in a format that
is as open and simple as possible. It also provides easy memory-mapped
access to such disk-based data using numpy indexing.

Darr objects can be created from array-like objects, such as numpy arrays
and lists, using the **asarray** function. Alternatively, darr arrays can be
created from scratch by the **create_array** function. Existing Darr data on
disk can be accessed through the **Array** constructor. To remove a Darr
array from disk, use **delete_array**.

"""
import json
import os
import warnings
import numpy as np

from contextlib import contextmanager
from pathlib import Path
from collections.abc import Callable, Iterable, Iterator, Sequence
from types import TracebackType
from typing import Any, IO, Literal, Self, cast
from numpy.typing import ArrayLike, DTypeLike

from .datadir import DataDir, create_datadir
from .metadata import MetaData
from .numtype import arrayinfotodtype, arraynumtypeinfo, numtypesdescr
from .readcodearray import readcode, readcodefunc, shapeexplanationtextarray
from .utils import (fit_frames, wrap, check_accessmode, product, tempdirfile,
                    waituntilfileisfree, compare_versionstrings, PathLike)


# Design considerations
# ---------------------
# - All text is written in UTF-8. This is compatible with ASCII, widely used
#   and capable of encoding all 1,112,064 valid code points in Unicode

__all__ = ['Array', 'asarray', 'create_array', 'create_temparray',
           'delete_array', 'truncate_array']


class AppendDataError(Exception):
    pass

class Array:
    """Instantiate a Darr array from disk.

    A darr array corresponds to a directory containing 1) a binary file with
    the raw numeric array values, 2) a text file (json format) describing the
    numeric type, array shape, and other format information, 3) a README text
    file documenting the data format, including code to read the array data
    in other languages.

    Parameters
    ----------
    path : str or pathlib.Path
        Path to disk-based array directory.
    accessmode : {'r', 'r+'}, default 'r'
       File access mode of the darr data. `r` means read-only, `r+` means
       read-write. `w` does not exist. To create new darr arrays, potentially
       overwriting an other one, use the `asarray` or `create_array`
       functions.

    Notes
    -----
    Any number of processes may read an array at the same time, also while
    one other process appends to it or changes its metadata. Only one
    process at a time may change an array: darr does not lock files, and two
    processes changing the same array can corrupt it. Truncate an array only
    when no other process is reading it, because readers access the data
    through a memory map, which the truncation cuts short.

    """
    _datafilename = 'arrayvalues.bin'
    _arraydescrfilename = 'arraydescription.json'
    _metadatafilename = 'metadata.json'
    _readmefilename = 'README.txt'
    _protectedfiles = {_arraydescrfilename, _datafilename,
                       _readmefilename,
                       _metadatafilename}
    _formatversion = '0.6.3'

    def __init__(self, path: PathLike, accessmode: str = 'r') -> None:
        self._datadir = DataDir(path=path,
                                protectedpaths=self._protectedfiles)
        self._path = self._datadir._path
        self._datapath = self._path / self._datafilename
        self._accessmode = check_accessmode(accessmode)
        self._arraydescrpath = self._path / self._arraydescrfilename
        self._memmap: np.ndarray | None = None
        self._valuesfd: IO[bytes] | None = None
        self._memmapmode = 'r'
        self._check_arrayinfoconsistency()
        with self._open_array() as (ar, _):
            self._dtype = ar.dtype
            self._shape: tuple[int, ...] = ar.shape
            self._size: int = ar.size
        self._metadata = MetaData(self._path / self._metadatafilename,
                                  accessmode=accessmode,
                                  callatfilecreationordeletion=self._update_readmetxt)

    @property
    def _arrayinfo(self) -> dict[str,Any]:
        """dict with info on numeric data type and layout"""
        return self._read_arraydescr()

    @property
    def accessmode(self) -> str:
        """Data access mode of metadata, {'r', 'r+'}."""
        return self._accessmode

    @accessmode.setter
    def accessmode(self, value: str) -> None:
        self._accessmode = check_accessmode(value, validmodes=('r', 'r+'),
                                            makebinary=False)
        self._metadata.accessmode = value

    @property
    def datadir(self) -> DataDir:
        """Data directory object with many useful methods, such as
        writing information to text or json files, archiving all data,
        calculating checksums etc."""
        return self._datadir

    @property
    def dtype(self) -> np.dtype[Any]:
        """Numpy data type of the array values."""
        return self._dtype

    @property
    def metadata(self) -> MetaData:
        """Dictionary-like interface to metadata."""
        return self._metadata

    @property
    def itemsize(self) -> int:
        """The size in bytes of each item in the array."""
        return self._dtype.itemsize

    @property
    def nbytes(self) -> int:
        """Array size in bytes, excluding metadata."""
        return self._size * self._dtype.itemsize

    @property
    def mb(self) -> float:
        """Array size in megabytes, excluding metadata."""
        return self.nbytes / 1e6

    @property
    def ndim(self) -> int:
        """Number of dimensions """
        return len(self._shape)

    @property
    def path(self) -> Path:
        """File system path to array data"""
        return self._path

    @property
    def shape(self) -> tuple[int, ...]:
        """Tuple with sizes of each axis of the data array."""
        return self._shape

    @property
    def size(self) -> int:
        """Total number of values in the data array."""
        return int(self._size)

    @property
    def readcodelanguages(self) -> tuple[str, ...]:
        """Tuple of the languages that the `readcode` method can produce
        reading code for. Code in these languages is also included in the
        README.txt file that is stored as part of the array ."""
        languages = []
        for lang in readcodefunc.keys():
            if readcode(self, language=lang) is not None:
                languages.append(lang)
        return tuple(sorted(languages))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_val: BaseException | None,
                 exc_tb: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        """Explicitly close file handles and memory maps"""
        if self._memmap is not None:
            # a plain ndarray (empty array) has nothing to flush or close;
            # _mmap is a private numpy attribute, hence getattr
            mm = getattr(self._memmap, '_mmap', None)
            if isinstance(self._memmap, np.memmap) and mm is not None:
                self._memmap.flush()  # not sure if needed
                mm.close()  # *may need this for Windows*
            self._memmap = None
        if self._valuesfd is not None:
            self._valuesfd.close()
            self._valuesfd = None

    def __getitem__(self, index: Any) -> np.ndarray:
        with self._open_array() as (ar, _):
            values = np.array(ar[index], copy=True)
        return values

    def __setitem__(self, index: Any, value: ArrayLike) -> None:
        with self._open_array() as (ar, _):
            self.check_arraywriteable()
            ar[index] = value

    def __len__(self) -> int:
        return self._shape[0]

    def __eq__(self, other: object) -> bool:
        """Whole-array content equality.

        Returns ``True`` if `other` is array-like with the same shape as this
        array and all elements are equal, else ``False``. This is a single
        bool, not an elementwise comparison; use ``self[:] == other`` for the
        latter.
        """
        if isinstance(other, Array):
            other = other[:]
        with self._open_array() as (ar, _):
            return bool(np.array_equal(ar, cast(ArrayLike, other)))

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    # content equality makes the array unhashable, like numpy arrays and lists
    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        with self._open_array() as (ar, fd):
            # next needed because class name may be longer than "memmap"
            s = '\n   '.join(repr(ar).lstrip('memmap').splitlines())
        return f"darr array {s} ({self.accessmode})"

    def __str__(self) -> str:
        with self._open_array() as (ar, fd):
            s = str(ar)
        return s

    @contextmanager
    def _open_array(self, accessmode: str | None = None
                    ) -> Iterator[tuple[np.ndarray, IO[bytes]]]:
        # Yields a np.memmap, or a plain (zero-size) ndarray for an empty
        # array, which cannot be memory-mapped.

        if accessmode is None:
            accessmode = self._accessmode
        # need different mode strings for file and memmap; memmap does not
        # take 'b', whereas file should have it.
        memmapmode = check_accessmode(accessmode, validmodes=('r', 'r+'),
                                      makebinary=False)
        filemode = check_accessmode(accessmode, validmodes=('r', 'r+'),
                                    makebinary=True)
        if self._memmap is not None:
            # already open in an enclosing context; the file is open too
            yield self._memmap, cast(IO[bytes], self._valuesfd)
        else:
            try:
                # we must do it like this instead of providing a filename
                # to np.mmemap, otherwise accessing temporary dirs on
                # windows will fail
                if not waituntilfileisfree(self._datapath):
                    raise PermissionError(
                        f"Cannot access '{self._datapath}': it is in use by "
                        f"another process.")
                with open(file=self._datapath, mode=filemode) as fd:
                    self._valuesfd = fd
                    self._memmapmode = memmapmode
                    self._memmap = self._map(fd, memmapmode)
                    yield self._memmap, fd
            finally:
                self.close()

    def _map(self, fd: IO[bytes], memmapmode: str) -> np.ndarray:
        """Map the open data file according to the array description."""
        d = self._arrayinfo
        dtypedescr = arrayinfotodtype(d)
        if product(d['shape']) == 0:  # empty file/array, cannot be mapped
            ar = np.zeros(d['shape'], dtype=dtypedescr,
                          order=d['arrayorder'])
            # so that check_arraywriteable gives the same answer as for a
            # non-empty array opened in the same mode
            ar.flags.writeable = (memmapmode == 'r+')
            return ar
        mode = cast(Literal['r', 'r+'], memmapmode)
        return np.memmap(filename=fd, mode=mode, shape=d['shape'],
                         dtype=dtypedescr, order=d['arrayorder'])

    def _remap(self) -> None:
        """Renew the memory map after the length of the array has changed
        while it is open (e.g. appending inside `open_array`), so that
        subsequent indexing sees the new data. Does nothing if not open."""
        if self._memmap is not None and self._valuesfd is not None \
                and not self._valuesfd.closed:
            self._memmap = self._map(self._valuesfd, self._memmapmode)

    @contextmanager
    def open(self, accessmode: str | None = None) -> Iterator[None]:
        warnings.warn("The use of the `open` method is deprecated in "
                      "versions of Darr >= 0.4 Use `open_array` instead.",
                      FutureWarning)
        with self.open_array(accessmode=accessmode):
            yield None


    @contextmanager
    def open_array(self, accessmode: str | None = None) -> Iterator[None]:
        """Open the array for efficient multiple read or write operations.

        Although read and write operations can be performed conveniently using
        indexing notation on the Darr object, this can be relatively slow
        when performing multiple access operations after each other. To read
        data, the disk file needs to be opened, data copied into memory, and
        after which the file is closed. In such cases, it is much faster to
        first open the disk-based data.

        Parameters
        ----------
        accessmode: {'r', 'r+', None}, default None
            File access mode of the disk array data. `r` means read-only, `r+`
            means read-write. None means the access mode of the array itself
            (its `accessmode` attribute). On an array that is read-only, 'r+'
            is deprecated: it will raise an error in darr 0.7. To change a
            read-only array, set its `accessmode` attribute to 'r+' instead.

        Yields
        -------
        None

        Examples
        --------
        >>> import darr as da
        >>> d = da.create_array('test.da', shape=(1000,3), overwrite=True)
        >>> with d.open_array():
                s1 = d[:10,1:].sum()
                s2 = d[20:25,:2].sum()
                d[500:] = 3.33

        """
        self._warn_accessmode_override(accessmode, stacklevel=4)
        with self._open_array(accessmode=accessmode) as (memmap, _):
            yield None

    def _warn_accessmode_override(self, accessmode: str | None,
                                  stacklevel: int) -> None:
        """Warn when 'r+' is requested on a read-only array (deprecated)."""
        if accessmode == 'r+' and self._accessmode == 'r':
            warnings.warn(
                "Using accessmode='r+' to write to an array that was opened "
                "read-only is deprecated and will raise an error in darr "
                "0.7. Set the array's `accessmode` attribute to 'r+' "
                "instead.", FutureWarning, stacklevel=stacklevel)

    def _read_arraydescr(self) -> dict[str,Any]:
        """
        Private method to read everything we need to know about the numeric
        data type and layout from the json file that holds this info

        There are 4 essential parameters in this file:

        numtype: the numeric types that Darr supports; these are listed in
                 the 'numtypes' dict in the numtype module, like 'int8' etc.
        shape: a list with dimension lengths
        arrayorder: 'C' or 'F'
        darrversion: a string in loose version format


        """
        requiredkeys = {'numtype', 'shape', 'arrayorder', 'darrversion'}
        try:
            d = self._datadir.read_jsondict(filename=self._arraydescrfilename,
                                            requiredkeys=requiredkeys)
        except Exception as e:
            # A note instead of re-instantiating type(e), which fails for
            # exception types with other constructor signatures (e.g.
            # json.JSONDecodeError).
            e.add_note(f"Could not read array description from "
                       f"'{self._arraydescrpath}'")
            raise
        vfile = d['darrversion']
        vlib = self._formatversion
        # for now, in beta stage, we do not recommend the use of newer files
        # with older libraries
        if compare_versionstrings(vlib, vfile) == -1:
            warnings.warn(f"Format version of file ({d['darrversion']}) "
                          f"is newer than your version of Darr "
                          f"{self._formatversion}. At this stage this is not "
                          f"guaranteed to work", UserWarning)
        d['shape'] = tuple(d['shape'])  # json does not have tuples
        if not all(isinstance(d, int) for d in d['shape']):  # all ints?
            raise TypeError(f"'{d['shape']}' is not a valid array shape")
        d['dtypedescr'] = arrayinfotodtype(d)
        if d['arrayorder'] not in {'C', 'F'}:
            raise ValueError(
                f"'{d['arrayorder']}' is not a valid numpy arrayorder")
        return d

    def _check_arrayinfoconsistency(self) -> None:
        """Check that the data file holds at least the data described.

        The description is authoritative. A data file that is longer than
        described is accepted: that is the normal state while another
        process appends (darr writes new data before updating the
        description), or after an append was killed before it could clean
        up. Only the described part is used, and the next append discards
        the rest. A data file that is shorter than described cannot hold the
        array, and raises a ValueError.

        """
        ai = self._arrayinfo
        dtype = np.dtype(arrayinfotodtype(ai))
        expectedfilesize = product(ai['shape']) * dtype.itemsize
        actualfilesize = self._datapath.stat().st_size
        if actualfilesize < expectedfilesize:
            raise ValueError(
                f"binary file size ({actualfilesize}) is smaller than the "
                f"file size expected from array info file "
                f"({expectedfilesize})")

    def _discard_trailing(self) -> None:
        """Cut off data beyond the described array (see
        `_check_arrayinfoconsistency`), so that an append starts right after
        the described data.

        Must be called before the file is memory-mapped: Windows refuses to
        shorten a mapped file, also when this process holds the map. Only
        truncates if there is something to cut, which is rare (an append
        that was killed before it could clean up).

        """
        nbytes = self._size * self._dtype.itemsize
        if self._datapath.stat().st_size <= nbytes:
            return
        if self._valuesfd is not None and not self._valuesfd.closed:
            # open in an enclosing open_array context (works on POSIX only)
            self._valuesfd.flush()
            self._valuesfd.truncate(nbytes)
        else:
            os.truncate(self._datapath, nbytes)

    def check_arraywriteable(self) -> None:
        with self._open_array() as (ar, fd):
            if not ar.flags.writeable:
                raise OSError("darr array not writeable; change 'accessmode' "
                              "attribute to 'r+'")

    def _update_arrayinfo(self, *args: Any, **kwargs: Any) -> None:
        arrayinfo = self._arrayinfo
        arrayinfo.update( *args, **kwargs)
        self._datadir._write_jsondict(filename=self._arraydescrfilename,
                                      d=arrayinfo, overwrite=True)

    def _update_len(self, lenincrease: int) -> None:
        newshape = list(self.shape)
        newshape[0] += lenincrease
        self._shape = tuple(newshape)
        self._size = product(self._shape)
        self._update_arrayinfo(shape=self._shape)
        self._remap()
        self._update_readmetxt()

    def _update_readmetxt(self) -> None:
        txt = readcodetxt(self)
        self._datadir._write_txt(self._readmefilename, txt, overwrite=True)

    def append(self, array: ArrayLike) -> None:
        """ Add array-like objects to darr to the end of the dataset.

        Data will be appended along the first axis. The shape of the data and
        the darr must be compliant. When appending data repeatedly it is
        more efficient to use `iterappend`.

        Data is converted to the numeric type of the array, following the
        same rules as assigning to a NumPy array (`x[:] = data`): floats
        are truncated when appended to an integer array, integer values
        outside the range of the type wrap around, and NumPy warns about
        NaN or complex values that cannot be represented.


        Parameters
        ----------
        array: array-like object
            This can be a numpy array, a sequence that can be converted into a
            numpy array.

        Returns
        -------
            None

        Examples
        --------
        >>> import darr as da
        >>> d = da.create_array('test.da', shape=(4,2), overwrite=True)
        >>> d.append([[1,2],[3,4],[5,6]])
        >>> print(d)
        [[ 0.  0.]
         [ 0.  0.]
         [ 0.  0.]
         [ 0.  0.]
         [ 1.  2.]
         [ 3.  4.]
         [ 5.  6.]]

        """
        self.iterappend([array])

    def _checkarrayforappend(self, array: ArrayLike) -> np.ndarray:
        """Private function to format input arrays correctly for append.

        Parameters
        ----------
        array: array-like object
            Input data, in any form that can be converted to an array, including
            lists, lists of tuples, tuples, tuples of tuples, tuples of lists, ndarrays.

        """
        if hasattr(array, '__len__'):
            array = np.asarray(array, dtype=self._dtype)
        else:
            array = np.array(array, dtype=self._dtype, ndmin=1)
        if not array.shape[1:] == self.shape[1:]:
            raise TypeError(
                f"array shape {array.shape} not compatible with darr "
                f"shape {self.shape}")
        if isinstance(array, np.ma.MaskedArray):
            raise TypeError("Masked arrays are not supported")
        return array

    def _append(self, array: ArrayLike, fd: IO[bytes]) -> int:
        """
        Private method to append array data to file descriptor, ensuring the array
        is properly prepared before appending, and moves the file descriptor pointer
        to the appropriate position. Does *not* update attributes, json
        array info file, or readme file.

        Parameters
        ----------
        array : ArrayLike
            The array to be appended to the file. Must be formatted properly before
            appending.
        fd
            The file descriptor to which the array data will be written.

        Returns
        -------
        int
            The number of elements in the appended array.
        """
        array = self._checkarrayforappend(array)
        fd.seek(0, 2)  # move to end
        array.tofile(fd)
        fd.flush()
        return int(array.shape[0])

    def iterappend(self, arrayiterable: Iterable[ArrayLike]) -> None:
        """Iteratively append data from a data iterable.

        The iterable has to yield chunks of data that are array-like objects
        compliant with Darr arrays.

        Data is converted to the numeric type of the array, following the
        same rules as assigning to a NumPy array (`x[:] = data`): floats
        are truncated when appended to an integer array, integer values
        outside the range of the type wrap around, and NumPy warns about
        NaN or complex values that cannot be represented.

        Parameters
        ----------
        arrayiterable: an iterable that yields array-like objects

        Returns
        -------
            None

        Examples
        --------
        >>> import darr as da
        >>> d = da.create_array('test.da', shape=(3,2), overwrite=True)
        >>> def ga():
                yield [[1,2],[3,4]]
                yield [[5,6],[7,8],[9,10]]
        >>> d.iterappend(ga())
        >>> print(d)
        [[  0.   0.]
         [  0.   0.]
         [  0.   0.]
         [  1.   2.]
         [  3.   4.]
         [  5.   6.]
         [  7.   8.]
         [  9.  10.]]

        """
        if self._accessmode != 'r+':
            raise OSError(f"Accesmode should be 'r+' "
                          f"(now is '{self._accessmode}')")
        if not hasattr(arrayiterable, '__iter__'):
            raise TypeError("'arrayiterable' is not iterable")
        self.check_arraywriteable()
        arrayiterable = iter(arrayiterable)
        if np.prod(self._shape) == 0:
            # numpy cannot write to a fd of an empty file.
            # Hence we overwrite the file. It is not beautiful but it works.
            first = next(arrayiterable, None)
            if first is None:  # nothing to append
                return
            firstarray = self._checkarrayforappend(first)
            firstarray.tofile(str(self._datapath))
            self._update_len(lenincrease=firstarray.shape[0])
        oldshape = self._shape
        lenincrease = 0
        self._discard_trailing()
        try:
            with self._open_array() as (_, fd):
                for array in arrayiterable:
                    lenincrease += self._append(array=array, fd=fd)
        except BaseException as exception:
            # Keep the chunks that were written completely and cut off a
            # partially written one, so that the data file and the array
            # description agree again. This must also happen for
            # KeyboardInterrupt and the like, or the array becomes
            # unreadable.
            self._rollback_len(lenincrease)
            if not isinstance(exception, Exception):
                raise
            s = f"{exception}\nAppending of data did not (completely) " \
                f"succeed. Shape of array was {oldshape} and is now " \
                f"{self._shape} after an increase in length " \
                f"(along first dimension) of {lenincrease}."
            raise AppendDataError(s) from exception
        self._update_len(lenincrease=lenincrease)

    def _rollback_len(self, lenincrease: int) -> None:
        """Private method to make the data file and array description
        consistent after an interrupted append: the description is set to the
        current length plus `lenincrease` and the data file is truncated to
        match, discarding anything written beyond that."""
        self._update_len(lenincrease=lenincrease)
        nbytes = self._size * self._dtype.itemsize
        if self._valuesfd is not None and not self._valuesfd.closed:
            # still open in an enclosing open_array context
            self._valuesfd.flush()
            self._valuesfd.truncate(nbytes)
        else:
            os.truncate(self._datapath, nbytes)

    def iterindices(self, chunklen: int, stepsize: int | None = None,
                    startindex: int | None = None, endindex: int | None = None,
                    include_remainder: bool = True) -> Iterator[tuple[int, int]]:
        """Generate indices of chunks of a given length and with a given
        stepsize.

        This method keeps the underlying data file open during iteration,
        and is therefore relatively fast.

        Parameters
        ----------
        chunklen: int
            Size of chunk for across the first axis. Note that the last chunk
            may be smaller than `chunklen`, depending on the size of the
            first axis.
        stepsize: <int, None>
            Size of the shift per iteration across the first axis.
            Default is None, which means that `stepsize` equals `chunklen`.
        include_remainder: <bool, True>
            Determines whether remainder (< chunklen) should be included.
        startindex: <int, None>
            Start index value.
            Default is None, which means to start at the beginning.
        endindex: <int, None>
            End index value.
            Default is None, which means to end at the end.
        include_remainder: <True, False>
            Determines if the remainder at the end of the array, if it exist,
            should be yielded or not. The remainder is smaller than `chunklen`.
            Default is True.
        accessmode:  {'r', 'r+'}, default 'r'
            File access mode of the darr data. `r` means read-only, `r+`
            means read-write.

        Returns
        -------
        generator
            a generator that produces numpy array chunks.

        Examples
        --------
        >>> import darr as da
        >>> d = da.create_array('test.da', shape=(12,), accesmode= 'r+')
        >>> for start, end in enumerate(d.iterindices(chunklen=2, stepsize=3)):
                d[:] = 1
        >>> print(d)
        [ 1.  1.  0.  1.  1.  0.  1.  1.  0.  1.  1.  0.]

        """

        if stepsize is None:
            stepsize = chunklen
        if startindex is None:
            startindex = 0
        if endindex is None:
            endindex = self.shape[0]
        if endindex > self.shape[0]:
            raise ValueError("endindex is too high")
        if startindex >= endindex:
            raise ValueError("startindex should be lower than endindex")
        nframes, _, remainder = fit_frames(
            totallen=(endindex - startindex),
            chunklen=chunklen,
            steplen=stepsize)
        framestart = startindex
        frameend = framestart + chunklen
        for _ in range(nframes):
            yield (framestart, frameend)
            framestart += stepsize
            frameend = framestart + chunklen
        if include_remainder and (remainder > 0) and (
                framestart < endindex):
            yield (framestart, endindex)

    def iterchunks(self, chunklen: int, stepsize: int | None = None, startindex: int | None = None,
                   endindex: int | None = None, include_remainder: bool = True,
                   accessmode: str | None = None) -> Iterator[np.ndarray]:
        """Iterate over array array yielding chunks of a given length and with
        a given stepsize.

        This method keeps the underlying data file open during iteration,
        and is therefore relatively fast.

        Parameters
        ----------
        chunklen: int
            Size of chunk for across the first axis. Note that the last chunk
            may be smaller than `chunklen`, depending on the size of the
            first axis.
        stepsize: <int, None>
            Size of the shift per iteration across the first axis.
            Default is None, which means that `stepsize` equals `chunklen`.
        include_remainder: <bool, True>
            Determines whether remainder (< chunklen) should be included.
        startindex: <int, None>
            Start index value.
            Default is None, which means to start at the beginning.
        endindex: <int, None>
            End index value.
            Default is None, which means to end at the end.
        include_remainder: <True, False>
            Determines if the remainder at the end of the array, if it exist,
            should be yielded or not. The remainder is smaller than `chunklen`.
            Default is True.
        accessmode:  {'r', 'r+', None}, default None
            File access mode of the darr data. `r` means read-only, `r+`
            means read-write. None means the access mode of the array itself.
            On a read-only array, 'r+' is deprecated (see `open_array`).

        Returns
        -------
        generator
            a generator that produces numpy array chunks.

        Examples
        --------
        >>> import darr as da
        >>> fillfunc = lambda i: i # fill with index number
        >>> d1 = da.create_array('test1.da', shape=(12,), fillfunc=fillfunc)
        >>> print(d1)
        [  0.   1.   2.   3.   4.   5.   6.   7.   8.   9.  10.  11.]
        >>> d2 = darr.asarray('test2.da', d.iterchunks(chunklen=2, stepsize=3))
        >>> print(d2)
        [  0.   1.   3.   4.   6.   7.   9.  10.]

        """
        self._warn_accessmode_override(accessmode, stacklevel=3)
        with self._open_array(accessmode=accessmode) as (ar, _):
            for framestart, frameend in \
                    self.iterindices(chunklen, stepsize=stepsize,
                                     startindex=startindex, endindex=endindex,
                                     include_remainder=include_remainder):
                yield np.array(ar[framestart:frameend], copy=True)

    def copy(self, path: PathLike, dtype: DTypeLike | None = None,
             chunklen: int | None = None, accessmode: str = 'r',
             overwrite: bool = False) -> 'Array':
        """Copy darr to a different path, potentially changing its dtype.

        The copying is performed in chunks to avoid RAM memory overflow for
        very large darr arrays.

        Parameters
        ----------
        path: str or pathlib.Path
        dtype: <dtype, None>
            Numpy data type of the copy. Default is None, which corresponds to
            the dtype of the darr to be copied.
        chunklen: <int, None>
            The length of chunks (along first axis) that are written during
            creation. If None, it is chosen so that chunks are 10 Mb in total
            size.
        accessmode: {'r', 'r+'}, default 'r'
            File access mode of the darr data of the returned Darr
            object. `r` means read-only, `r+` means read-write.
        overwrite: (True, False), optional
            Overwrites existing darr data if it exists. Note that a
            darr path is a directory. If that directory contains
            additional files, these will not be removed and an OSError is
            raised. Default is `False`.

        Returns
        -------
        Array
           copy of the darr array

        """
        metadata = dict(self.metadata)
        return asarray(path=path, array=self, dtype=dtype,
                       accessmode=accessmode, metadata=metadata,
                       chunklen=chunklen, overwrite=overwrite)

    def readcode(self, language: str, abspath: bool = False,
                 basepath: PathLike | None = None) -> str | None:
        """Generate code to read the array in a different language.

        Note that this does not include reading the metadata, which is just
        based on a text file in JSON format.
        
        Parameter
        ---------
        language: str
            One of the languages that are supported. Choose from:
            'darr', 'idl', 'julia_ver0', 'julia_ver1', 'mathematica',
            'matlab', 'maple', 'numpy', 'numpymemmap', 'R'.
        abspath: bool
            Should the paths to the data files be absolute or not? Default:
            True.
        basepath: str or pathlib.Path or None
            Path relative to which the binary array data file should be
            provided. Default: None.

        Example
        -------
        >>> import darr
        >>> a = darr.asarray('test.darr', [[1,2,3],[4,5,6]])
        >>> print(a.readcode('matlab'))
        fileid = fopen('arrayvalues.bin');
        a = fread(fileid, [3, 2], '*int32', 'ieee-le');
        fclose(fileid);

        """
        if language not in readcodefunc.keys():
            raise ValueError(f'Language "{language}" not supported, choose '
                             f'from {readcodefunc.keys()}')
        return readcode(self, language=language, basepath=basepath,
                        abspath=abspath)

    def archive(self, filepath: PathLike | None = None,
                compressiontype: str = 'xz', overwrite: bool = False) -> Path:
        """Archive array data into a single compressed file.

        Parameters
        ----------
        filepath: str
            Name of the archive. In None, it will be derived from the data's
            path name.
        compressiontype: str
            One of 'xz', 'gz', or 'bz2', corresponding to the gzip, bz2 and
            lzma compression algorithms supported by the Python standard
            library.
        overwrite: (True, False), optional
            Overwrites existing archive if it exists. Default is False.

        Returns
        -------
        pathlib.Path
            The path of the created archive

        Notes
        -----
        See the `tarfile library`_ for more info on archiving formats

        .. _tarfile library:
           https://docs.python.org/3/library/tarfile.html

        """
        return self._datadir.archive(filepath=filepath,
                                     compressiontype=compressiontype,
                                     overwrite=overwrite)


def _fillgenerator(shape: int | Sequence[int], dtype: DTypeLike = 'float64',
                   fill: ArrayLike | None = 0.,
                   fillfunc: Callable[[np.ndarray], ArrayLike] | None = None,
                   chunklen: int | None = None) -> Iterator[np.ndarray]:
    """Private generator function to yield chunks of numpy arrays with
    requested values. To be used to write new large arrays to disk without
    flooding RAM.

    Parameters
    ----------
    shape : int ot sequence of ints
        Shape of the `darr`.
    dtype: <dtype>
        Numpy data type of the copy. Default is `float64`.
    fill : number, optional
        The value used to fill the array with. Default is `0`
    fillfunc : function, optional
        A function that generates the fill values, potentially on the basis of
        the index numbers of axis 0. This function should only have one
        argument, which will be automatically provided during filling and
        which represents the index numbers along axis 0 for all dimensions (see
        example below). If `fillfunc` is provided, `fill` should be `None`.
        And vice versa. Default is None.
    chunklen: <int, None>
        The length of chunks (along first axis) that are read and written
        during the process. Default is None, which corresponds to a
        reasonable preset value in many cases amounting to 10 Mb.

    Returns
    -------
    generator
        A generator that yields numpy arrays

    """
    if not hasattr(shape, '__len__'):  # probably integer
        shape = (shape,)
    shape = tuple(cast(Sequence[int], shape))
    if shape[0] == 0:  # empty array, we yield immediately
        yield np.empty(shape, dtype=dtype)
    dtype = np.dtype(dtype)
    if fill is None and fillfunc is None:
        fill = 0
    elif fill is not None and fillfunc is not None:
        raise ValueError("either 'fill' or 'fillfunc' should be provided, "
                         "not both")
    if chunklen is None:
        rowsize = product(shape[1:]) * dtype.itemsize
        # rowsize is 0 if a non-first axis has length 0; the array holds no
        # data, so a single chunk covering the whole first axis is fine
        if rowsize == 0:
            chunklen = max(shape[0], 1)
        else:
            chunklen = max((80 * 1024 ** 2) // rowsize, 1)
    nchunks, restlen = divmod(shape[0], chunklen)
    chunkshape = [chunklen] + list(shape[1:])
    chunk = np.empty(chunkshape, dtype=dtype)
    i = np.empty(chunkshape, dtype='int64')
    i.T[:] = np.arange(chunklen, dtype='int64')
    # after the checks above, exactly one of fill and fillfunc is not None
    if nchunks > 0:
        for _ in range(nchunks):
            chunk[:] = fill if fillfunc is None else fillfunc(i)
            yield chunk
            i += chunklen
    if restlen > 0:
        chunk[:] = fill if fillfunc is None else fillfunc(i)
        yield chunk[:restlen]


def _archunkgenerator(array: Any, dtype: DTypeLike | None = None,
                      chunklen: int | None = None) -> Iterator[np.ndarray]:
    if chunklen is None:  # we try to make a reasonable guess
        if hasattr(array, 'shape') and hasattr(array, 'dtype'):
            rowsize = product(array.shape[1:]) * array.dtype.itemsize
            # rowsize is 0 if a non-first axis has length 0; the array holds
            # no data, so a single chunk over the whole first axis is fine
            if rowsize == 0:
                chunklen = max(array.shape[0], 1)
            else:
                chunklen = (80 * 1024 ** 2) // rowsize
        else:
            chunklen = 1024 ** 2
    chunklen = max(chunklen, 1)
    if hasattr(array, '__next__'):  # is already an iterator, ignore chunklen
        for chunk in array:
            yield np.asarray(chunk, dtype=dtype)
    elif isinstance(array, Array):
        for chunk in array.iterchunks(chunklen=chunklen):
            yield np.asarray(chunk, dtype=dtype)
    elif hasattr(array, '__len__') and not hasattr(array, 'keys'):
        # may be numpy array or sequence
        totallen = len(array)
        if totallen == 0:
            yield np.asarray(array, dtype=dtype)
        else:
            nchunks, _, remainder = fit_frames(totallen=totallen,
                                               chunklen=chunklen)
            for i in range(nchunks):
                yield np.asarray(array[i * chunklen:(i + 1) * chunklen],
                                 dtype=dtype)
            if remainder:
                yield np.asarray(array[-remainder:], dtype=dtype)
    elif np.isscalar(array): # a number
        yield np.array(array, dtype=dtype, ndmin=1)
    else:
        raise TypeError(
            f"cannot convert object of type '{type(array)}' to an array")


def asarray(path: PathLike, array: 'ArrayLike | Iterable[ArrayLike] | Array',
            dtype: DTypeLike | None = None, accessmode: str = 'r',
            metadata: dict[str, Any] | None = None,
            chunklen: int | None = None, overwrite: bool = False) -> Array:
    """Save an array or array generator as a Darr array to file system path.

    Data is always written in ‘C’ order to disk, independent of the order of
    `array`.

    Parameters
    ----------
    path : str or pathlib.Path
        File system path to which the array will be saved. Note that this will 
        be a directory containing multiple files.
    array : array-like object or generator yielding array-like objects
        This can be a numpy array, a sequence that can be converted into a 
        numpy array, or a generator that yields such objects. The latter will 
        be concatenated along the first dimension.
    dtype : `numpy dtype`, optional
        Is inferred from the data if `None`. If `dtype` is provided the data 
        will be cast to `dtype`. Default is `None`. When `array` is a
        generator or iterator, a `None` dtype is taken from the first chunk,
        and later chunks are converted to it as in NumPy assignment, so
        floats in later chunks are truncated if the first chunk holds
        integers. Provide `dtype` if chunks may differ in type.
    accessmode : {`r`, `r+`}, optional
        File access mode of the darr that is returned. `r` means
        read-only, `r+` means read-write. In the latter case, data can be 
        changed. Default `r`.
    metadata: {None, dict}
        Dictionary with metadata to be saved in a separate JSON file.
        Default is None. If so, and the array has a 'metadata' attribute,
        Darr will try to use it as metadata of the output array.
    chunklen: <int, None>
        The length of chunks (along first axis) that are read and written
        during the process. If None and the `array` is a numpy array or
        darr, it is chosen so that chunks are 10 Mb in total size. If
        None and `array` is a generator or sequence, chunklen will be 1.
    overwrite: (True, False), optional
        Overwrites existing darr data if it exists. Note that a darr
        path is a directory. If that directory contains additional files,
        these will not be removed and an OSError is raised. Default is `False`.

    Returns
    -------
    Array
        A Darr `array` instance.

    See Also
    --------
    create_array : create an array from scratch.

    Examples
    --------
    >>> asarray('data.da', [0,1,2,3])
    darr([0, 1, 2, 3])
    >>> asarray('data.da', [0,1,2,3], dtype='float64', overwrite=True)
    darr([ 0.,  1.,  2.,  3.])
    >>> ar = asarray('data_rw.da', [0,1,2,3,4,5], accessmode='r+')
    >>> ar
    darr([0, 1, 2, 3, 4, 5]) (r+)
    >>> ar[-1] = 8
    >>> ar
    darr([0, 1, 2, 3, 4, 8]) (r+)
    >>> ar[::2] = 9
    darr([9, 1, 9, 3, 9, 8]) (r+)


    """
    path = Path(path)
    if metadata is None and hasattr(array, 'attrs'):  # e.g. zarr array
        try:  # see if we can use it as json dict
            metadata = dict(array.attrs)
            json.dumps(metadata, ensure_ascii=True)
        except Exception:
            warnings.warn("Found metadata but could not read it as a " 
                          "dictionary. Not saving it as part of darr array")
    if isinstance(array, Array) and (path == array.path):
        raise ValueError(f"'{path}' is the same as the path of the "
                         f"source darr.")
    chunkiter = _archunkgenerator(array, dtype=dtype, chunklen=chunklen)
    firstchunk = next(chunkiter)
    if firstchunk.ndim == 0:  # we received a number instead of an array
        firstchunk = np.array(firstchunk, ndmin=1, dtype=dtype)
    if firstchunk.dtype.name not in numtypesdescr.keys():
        raise TypeError(f"darr cannot have type "
                        f"'{firstchunk.dtype.name}'")
    dtype = firstchunk.dtype
    bd = create_datadir(path=path, overwrite=overwrite)
    datapath = path.joinpath(Array._datafilename)
    arraylen = firstchunk.shape[0]

    trailingshape = firstchunk.shape[1:]
    if waituntilfileisfree(datapath):
        with open(datapath, 'wb') as df:
            firstchunk.tofile(df)
            for chunk in chunkiter:
                if chunk.ndim == 0:
                    chunk = np.array(chunk, ndmin=1, dtype=dtype)
                if chunk.shape[1:] != trailingshape:
                    raise ValueError(
                        f"shape of a subsequent chunk {chunk.shape} is not "
                        f"compatible with that of the first chunk "
                        f"{firstchunk.shape}; all chunks must have the same "
                        f"shape except for their first dimension")
                chunk.astype(dtype).tofile(df)  # is always C order
                arraylen += chunk.shape[0]
    else:
        raise PermissionError(f"Cannot write to '{datapath}'. "
                              f"Please make sure that the file is not "
                              f"open in another process.")
    shape = list(firstchunk.shape)
    shape[0] = arraylen
    datainfo = arraynumtypeinfo(firstchunk)
    if datainfo['arrayorder'] == 'F':
        # numpy's tofile always writes C order, hence we too
        warnings.warn("Warning: array is F_CONTIGUOUS, but data in file will "
                      "be C_CONTIGUOUS")
        datainfo['arrayorder'] = 'C'
    datainfo['shape'] = shape
    datainfo['darrversion'] = Array._formatversion
    datainfo['darrobject'] = 'Array'
    bd._write_jsondict(filename=Array._arraydescrfilename,
                       d=datainfo, overwrite=overwrite)
    metadatapath = path.joinpath(Array._metadatafilename)
    if (metadata is not None) and (metadata != {}):
        bd._write_jsondict(filename=Array._metadatafilename,
                           d=metadata, overwrite=overwrite)
    elif metadatapath.exists():  # no metadata but file exists, remove it
        metadatapath.unlink()
    d = Array(path, accessmode=accessmode)
    d._update_readmetxt()
    return d


def create_array(path: PathLike, shape: int | Sequence[int],
                 dtype: DTypeLike = 'float64', fill: ArrayLike | None = None,
                 fillfunc: Callable[[np.ndarray], ArrayLike] | None = None,
                 accessmode: str = 'r+', chunklen: int | None = None,
                 metadata: dict[str, Any] | None = None,
                 overwrite: bool = False) -> Array:
    """Create a new `darr array` of given shape and type, filled with
    predetermined values. Data is always written in ‘C’ order to disk.

    Parameters
    ----------
    path : str or pathlib.Path
        File system path to which the array will be saved. Note that this will
        be a directory containing multiple files.
    shape : int ot sequence of ints
        Shape of the `darr`.
    dtype : dtype, optional
        The type of the `darr`. Default is 'float64'
    fill : number, optional
        The value used to fill the array with. Default is `None`, which will
        lead to the array being filled with zeros.
    fillfunc : function, optional
        A function that generates the fill values, potentially on the basis of
        the index numbers of the first axis of the array. This function should
        only have one argument, which will be automatically provided during
        filling and which represents the index numbers along the first axis for
        all dimensions (see example below). If `fillfunc` is provided, `fill`
        should be `None`.  And vice versa. Default is None.
    accessmode : <`r`, `r+`>, optional
        File access mode of the darr data. `r` means real-only, `r+`
        means read-write, i.e. values can be changed. Default `r`.
    chunklen: <int, None>
        The length of chunks (along first axis) that are written during
        creation. If None, it is chosen so that chunks are 10 Mb in total size.
    metadata: {None, dict}
        Dictionary with metadata to be saved in a separate JSON file. Default
        None
    overwrite: <True, False>, optional
        Overwrites existing darr data if it exists. Note that a darr
        paths is a directory. If that directory contains additional files, 
        these will not be removed and an OSError is raised.
        Default is `False`.

    Returns
    -------
    Array
        A Darr `array` instance.

    See Also
    --------
    asarray : create a darr array from existing array-like object or
        generator.

    Examples
    --------
    >>> import darr as da
    >>> da.create_array('testarray0', shape=(5,2))
    darr([[ 0.,  0.],
       [ 0.,  0.],
       [ 0.,  0.],
       [ 0.,  0.],
       [ 0.,  0.]]) (r+)
    >>> da.create_array('testarray1', shape=(5,2), dtype='int16')
    darr([[0, 0],
       [0, 0],
       [0, 0],
       [0, 0],
       [0, 0]], dtype=int16) (r+)
    >>> da.create_array('testarray3', shape=(5,2), fill=23.4)
    darr([[ 23.4,  23.4],
       [ 23.4,  23.4],
       [ 23.4,  23.4],
       [ 23.4,  23.4],
       [ 23.4,  23.4]]) (r+)
    >>> fillfunc = lambda i: i * 2
    >>> da.create_array('testarray4', shape=(5,), fillfunc=fillfunc)
    darr([ 0.,  2.,  4.,  6.,  8.]) (r+)
    >>> fillfunc = lambda i: i * [1, 2]
    >>> da.create_array('testarray4', shape=(5,2), fillfunc=fillfunc)
    darr([[ 0.,  0.],
       [ 1.,  2.],
       [ 2.,  4.],
       [ 3.,  6.],
       [ 4.,  8.]]) (r+)

    """
    gen = _fillgenerator(shape=shape, dtype=dtype, fill=fill,
                         fillfunc=fillfunc, chunklen=chunklen)
    return asarray(path=path, array=gen, accessmode=accessmode,
                   metadata=metadata, overwrite=overwrite)

@contextmanager
def create_temparray(shape: int | Sequence[int], dtype: DTypeLike = 'float64',
                     fill: ArrayLike | None = None,
                     fillfunc: Callable[[np.ndarray], ArrayLike] | None = None,
                     accessmode: str = 'r+', chunklen: int | None = None,
                     metadata: dict[str, Any] | None = None,
                     report: bool = True,
                     overwrite: bool = False) -> Iterator[Array]:
    """Creates a temporary darr array that is deleted automatically after
    use.

    Parameters
    ----------
    shape : int ot sequence of ints
        Shape of the `darr`.
    dtype : dtype, optional
        The type of the `darr`. Default is 'float64'
    fill : number, optional
        The value used to fill the array with. Default is `None`, which will
        lead to the array being filled with zeros.
    fillfunc : function, optional
        A function that generates the fill values, potentially on the basis of
        the index numbers of the first axis of the array. This function should
        only have one argument, which will be automatically provided during
        filling and which represents the index numbers along the first axis for
        all dimensions (see example below). If `fillfunc` is provided, `fill`
        should be `None`.  And vice versa. Default is None.
    accessmode : <`r`, `r+`>, optional
        File access mode of the darr data. `r` means real-only, `r+`
        means read-write, i.e. values can be changed. Default `r`.
    chunklen: <int, None>
        The length of chunks (along first axis) that are written during
        creation. If None, it is chosen so that chunks are 10 Mb in total size.
    metadata: {None, dict}
        Dictionary with metadata to be saved in a separate JSON file. Default
        None
    report: bool
        Prints info on the path of the array when it is created, and when it
        is deleted. This is handy in case something goes wrong, and you need
        to delete the array by hand.
    overwrite: <True, False>, optional
        Overwrites existing darr data if it exists. Note that a darr
        paths is a directory. If that directory contains additional files,
        these will not be removed and an OSError is raised.
        Default is `False`.

    Returns
    -------
    Array
        A Darr `array` instance.

    See Also
    --------
    create_array : create a non-temporary darr array.

    Examples
    --------
    >>> import darr
    >>> import numpy as np
    >>> with darr.create_temparray(shape=(5,2)) as a:
        a[:] = 3
        b = np.prod(a)
    created temporary directory C://Users/Gabriel/AppData/Local/Temp/tmpc8z0alnh
    removed temporary directory C://Users/Gabriel/AppData/Local/Temp/tmpc8z0alnh

    >>> b
        59049.0

    """
    with tempdirfile(report=report) as path:
        yield create_array(path=path, shape=shape, dtype=dtype, fill=fill,
                           fillfunc=fillfunc, accessmode=accessmode,
                           chunklen=chunklen, metadata=metadata,
                           overwrite=overwrite)


def delete_array(da: Array | PathLike) -> None:
    """
    Delete Darr array data from disk.
    
    Parameters
    ----------
    da: Array or str or pathlib.Path
        The darr object to be deleted or file system path to it.

    """
    try:
        if not isinstance(da, Array):
            da = Array(da, accessmode='r+')
    except Exception:
        raise TypeError(f"'{da}' not recognized as a Darr array")
    da.check_arraywriteable()
    for fn in da._protectedfiles:
        path = da.path.joinpath(fn)
        if path.exists():
            path.unlink()
    try:
        da._path.rmdir()
    except OSError as error:
        message = f"Error: could not fully delete Darr array directory " \
                  f"'{da.path}'. It may contain additional files that are " \
                  f"not part of the darr. If so, these should be removed " \
                  f"manually."
        raise OSError(message) from error


def truncate_array(a: Array | PathLike, index: int) -> None:
    """Truncate darr data.

    Parameters
    ----------
    a: array or str or pathlib.Path
       The darr object to be truncated or file system path to it.
    index: int
        The index along the first axis at which the darr should be
        truncated. Negative indices can be used but the resulting length of
        the truncated darr should be larger than 0 and smaller than the
        current length.

    Examples
    --------
    >>> import darr as da
    >>> fillfunc = lambda i: i
    >>> a = da.create_array('testarray.da', shape=(5,2), fillfunc=fillfunc)
    >>> a
    darr([[ 0.,  0.],
               [ 1.,  1.],
               [ 2.,  2.],
               [ 3.,  3.],
               [ 4.,  4.]]) (r+)
    >>> da.truncate_array(a, 3)
    >>> a
    darr([[ 0.,  0.],
               [ 1.,  1.],
               [ 2.,  2.]]) (r+)
    >>> da.truncate_array(a, -1)
    >>> a
    darr([[ 0.,  0.],
               [ 1.,  1.]]) (r+)

    """

    try:
        if not isinstance(a, Array):
            a = Array(a, accessmode='r+')
    except Exception:
        raise TypeError(f"'{a}' not recognized as a darr Array")
    a.check_arraywriteable()
    if not isinstance(index, (int, np.integer)):
        raise TypeError(f"'index' should be an int (is {type(index)})")
    with a._open_array() as (mmap, _):
        newlen = len(mmap[:index])
    del mmap # need this for Windows
    lenincrease = newlen - len(a)
    if 0 <= newlen < len(a):
        i = newlen * product(a.shape[1:]) * a.dtype.itemsize
        # Description first, then the data file: a reader at any moment
        # then sees a data file at least as long as described.
        a._update_len(lenincrease)
        os.truncate(a._datapath, i)
    else:
        raise IndexError(f"'index' {index} would yield an array of length "
                         f"{newlen}, which is invalid (current length is "
                         f"{len(a)})")


def readcodetxt(da: Array) -> str:
    """Returns text on how to read a Darr array numeric binary data in various
    programming languages.

    Parameters
    ----------
    da: Darr array

    """

    s = numtypedescriptiontxt(da)
    s += "Code for reading the numeric data\n" \
         "=================================\n\n"
    if len(da.shape) > 1:
        s += wrap(f"Note that the array is {len(da.shape)}-dimensional and "
                  f"stored with a row-major memory layout. In column-major "
                  f"languages (see Note below), the code provided here will "
                  f"lead to an array that has its dimensions reversed "
                  f"{da.shape[::-1]} with respect to the format description "
                  f"above {da.shape}.") + '\n\n'
    languages = (
        ("Python:", 'python'),
        ("Python with Darr:", "darr"),
        ("Python with Numpy:", "numpy"),
        ("Python with Numpy (memmap):", "numpymemmap"),
        ("R:", "R"),
        ("Scilab:", "scilab"),
        ("Matlab/Octave:", "matlab"),
        ("Julia (version < 1.0):", "julia_ver0"),
        ("Julia (version >= 1.0):", "julia_ver1"),
        ("IDL/GDL:", "idl"),
        ("Mathematica:", "mathematica"),
        ("Maple:", "maple")
    )
    for heading, language in languages:
        codetext = readcode(da, language)
        if codetext is not None:
            s += f"{heading}\n{'-'*len(heading)}\n{codetext}\n"
    if len(da.shape) > 1:
        return f'{s}\n{shapeexplanationtextarray}'
    else:
        return f'{s}\n'



def numtypedescriptiontxt(da: Array) -> str:
    """Returns a paragraph of text that describes Darr array type and layout
    information, as well as some additional info on how metadata is stored etc.

    Parameters
    ----------
    da: Darr array


    """
    d = da._arrayinfo
    shape = d['shape']
    if len(shape) > 1:
        ismultid = True
    else:
        ismultid = False
    typedescr = numtypesdescr[d['numtype']]
    arrayorder = d['arrayorder']
    endianness = d['byteorder']
    if endianness == 'little':
        endiannessdescr = 'most-significant byte last'
    elif endianness == 'big':
        endiannessdescr = 'most-significant byte first'
    if arrayorder == 'C':
        arrayorderdescr = 'Row-major; last dimension varies most rapidly ' \
                          'with memory address'
    elif arrayorder == 'F':
        arrayorderdescr = 'Column-major; first dimension varies most rapidly ' \
                          'with memory address'
    else:
        raise ValueError(f'arrayorder type "{arrayorder}" unknown')
    s = wrap("This directory stores a numeric array in an open and simple "
             "format that is universally readable (Darr, see: "
             "https://pypi.org/project/darr/). It is easiest to read the "
             "array data using the code provided below for a number "
             "of popular analysis environments. If your language is not "
             "included, the data format description specifies all information "
             "needed to read the data.") + "\n\n"
    s += "Data format description" \
         "\n=======================\n\n"
    s += wrap("The file 'arrayvalues.bin' contains the raw binary values of "
              "the numeric array, without header information, in the "
              "following format:") + "\n\n"
    s +=f"  Numeric type: {typedescr}\n" \
        f"  Byte order: {endianness} ({endiannessdescr})\n"
    if da.ndim == 1:
        s += f"  Array length: {shape[0]}\n"
    else:
        s += f"  Array dimensions: {shape}\n"
    if ismultid:  # we include arrayorder info only if array is multidimensional
        s += f"  Array order layout:  {arrayorder} ({arrayorderdescr})\n"
    s += wrap("\nThis information is also stored in JSON format in the "
              "separate UTF-8 text file, 'arraydescription.json'.") + "\n\n"
    if len(da.metadata) > 0:
        s += wrap("The file 'metadata.json' contains metadata in JSON UTF-8 "\
                  "text format.") + "\n\n\n"
    return s
