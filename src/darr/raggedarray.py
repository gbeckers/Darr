from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from contextlib import contextmanager
from types import TracebackType
from typing import IO, Any, Self
import warnings
import numpy as np
from numpy.typing import ArrayLike, DTypeLike

from .array import Array, AppendDataError, asarray, delete_array, \
    create_array, truncate_array
from .datadir import DataDir, create_datadir
from .metadata import MetaData
from .readcoderaggedarray import readcode, readcodefunc, \
    shapeindexexplanationtextraggedarray
from .utils import check_accessmode, wrap, PathLike

__all__ = ['RaggedArray', 'asraggedarray', 'create_raggedarray',
           'delete_raggedarray', 'truncate_raggedarray']

class RaggedArray:
    """Instantiate a Darr ragged array from disk.

    A ragged array is a sequence of subarrays that may be multidimesional,
    with the restriction that their dimensional shape is the same except for
    their first axis. In the simplest case it is a sequence of variable-length
    one-dimensional subarrays, e.g.::

        [[1,2],
         [3,4,5],
         [6],
         [7,8,9,10]]

    , but the subarrays can also be multidimensional, e.g.::

        [[[1,2],[3,4]],
         [[5,6],[7,8],[9,10]],
         [[11,12]],
         [[13,14],[15,16]]]

    In the latter case they are they are two-dimensional, and the length of
    their second axis is fixed: length 2. The atom shape of the array is
    said to be (2,). If subarrays were four-dimensional their atom shape
    could be, e.g. (2,7,5), and their dimensionality (N,2,7,5), where N is
    an integer. In Darr N can also be zero.

    Ragged arrays are often used for time series data that has been
    collected in multiple episodes of varying duration, although other use
    cases exist.

    On disk, a Darr ragged array corresponds to a directory containing 1) a
    Darr array called 'values' in which all subarrays have been concatenated
    along their first dimension. 2) a Darr array called 'indices', which is
    two-dimensional an hold the indices to obtain the subarrays from the values
    array. 3) a text file (JSON format) describing the numeric type, array size
    and length, and other format information, and 4) a README text file
    documenting the data format, including code to read the array data in other
    programming languages.

    A RaggedArray can be indexed with an integer to get the subarrays as NumPy
    arrays.

    Parameters
    ----------
    path : str or pathlib.Path
        Path to disk-based array directory.
    accessmode : {'r', 'r+'}, default 'r'
       File access mode of the darr data. `r` means read-only, `r+` means
       read-write. `w` does not exist. To create new darr arrays, potentially
       overwriting an other one, use the `asarray` or `create_array`
       functions.

    Examples
    --------
    >>> import darr
    >>> ra = darr.asraggedarray('test.darr', [[1,2],[1,2,3,4],[5,6,7]], dtype='int32')
    >>> ra
    RaggedArray (3 subarrays with atom shape (), r+)
    >>> del ra
    >>> ra = darr.RaggedArray('test.darr')
    >>> ra[1] # will return a NumPy array
    array([1, 2, 3, 4], dtype=int32)


    """
    _valuesdirname = 'values'
    _indicesdirname = 'indices'
    _arraydescrfilename = 'arraydescription.json'
    _metadatafilename = 'metadata.json'
    _readmefilename = 'README.txt'
    _protectedfiles = {_valuesdirname, _indicesdirname,
                       _readmefilename, _metadatafilename,
                       _arraydescrfilename}
    _formatversion = _formatversion = '0.6.3'

    def __init__(self, path: PathLike, accessmode: str = 'r') -> None:

        self._datadir = DataDir(path=path,
                                protectedpaths=self._protectedfiles)
        self._path = self._datadir._path
        self._accessmode = check_accessmode(accessmode)
        self._valuespath = self._path / self._valuesdirname
        self._indicespath = self._path / self._indicesdirname
        self._arraydescrpath = self._path / self._arraydescrfilename
        self._values = Array(self._valuespath, accessmode=self._accessmode)
        self._indices = Array(self._indicespath, accessmode=self._accessmode)
        self._metadata = MetaData(self._path / self._metadatafilename,
                                  accessmode=accessmode)
        arrayinfo: dict[str, Any] = {}
        arrayinfo['len'] = len(self._indices)
        arrayinfo['size'] = self._values.size
        arrayinfo['atom'] = self._values.shape[1:]
        arrayinfo['numtype'] = self._values._arrayinfo['numtype']
        arrayinfo['darrversion'] = RaggedArray._formatversion
        arrayinfo['darrobject'] = 'RaggedArray'
        self._arrayinfo = arrayinfo

    @property
    def accessmode(self) -> str:
        """Data access mode of metadata, {'r', 'r+'}."""
        return self._accessmode

    @accessmode.setter
    def accessmode(self, value: str) -> None:
        self._accessmode = check_accessmode(value)
        self._metadata.accessmode = value
        self._values.accessmode = value
        self._indices.accessmode = value

    @property
    def dtype(self) -> np.dtype[Any]:
        """Numpy data type of the array values.

        """
        return self._values._dtype

    @property
    def atom(self) -> tuple[int, ...]:
        """Dimensions of the non-variable axes of the arrays.

        """
        return tuple(self._values._shape[1:])

    @property
    def datadir(self) -> DataDir:
        """Data directory object with many useful methods, such as
        writing information to text or json files, archiving all data,
        calculating checksums etc."""
        return self._datadir

    @property
    def narrays(self) -> int:
        """number of subarrays in the RaggedArray.

        """
        return self._indices.shape[0]

    @property
    def metadata(self) -> MetaData:
        """
        Dictionary of meta data.

        """
        return self._metadata

    @property
    def mb(self) -> float:
        """Storage size in megabytes of the ragged array.

        """
        return self._values.mb + self._indices.mb

    @property
    def path(self) -> Path:
        """File system path to array data"""
        return self._path

    @property
    def size(self) -> int:
        """Total number of values in the ragged array."""
        return int(self._values._size)

    @property
    def readcodelanguages(self) -> tuple[str, ...]:
        """Tuple of the languages that the `readcode` method can produce
        reading code for. Code in these languages is also included in the
        README.txt file that is stored as part of the array ."""
        languages = []
        for lang in readcodefunc.keys():
            if readcode(self, lang) is not None:
                languages.append(lang)
        return tuple(sorted(languages))

    def __getitem__(self, item: int) -> np.ndarray:
        if not np.issubdtype(type(item), np.integer):
            raise TypeError("Only integers can be used for indexing " \
                            "RaggedArrays, which '{}' is not".format(item))
        index = slice(*self._indices[item])
        return self._values[index]

    def __len__(self) -> int:
        return self._indices.shape[0]

    def __repr__(self) -> str:
        return f'RaggedArray ({self.narrays} subarrays with atom shape '\
               f'{self.atom}, {self.accessmode})'

    __str__ = __repr__

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_val: BaseException | None,
                 exc_tb: TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        self._indices.close()
        self._values.close()

    def _update_readmetxt(self) -> None:
        txt = readcodetxt(self)
        self._datadir._write_txt(self._readmefilename, txt, overwrite=True)

    def _update_arraydescr(self, **kwargs: Any) -> None:
        self._arrayinfo.update(kwargs)
        self._datadir._write_jsondict(filename=self._arraydescrfilename,
                                      d=self._arrayinfo, overwrite=True)

    def _append(self, array: ArrayLike, fdv: IO[bytes], fdi: IO[bytes],
                vlen: int) -> tuple[int, int]:
        subarray = np.asarray(array, dtype=self.dtype)
        size = len(subarray)
        vlenincr = self._values._append(subarray, fdv)
        ilenincr = self._indices._append([[vlen, vlen + size]], fdi)
        return (vlenincr, ilenincr)

    def append(self, array: ArrayLike) -> None:
        """Append array-like objects to the ragged array.

        The shape of the data and the darr must be compliant. The length of
        its first axis may vary, but if the are more axes, these should
        have the same lengths as all other subarrays (which is the `atom` of
        the raged array). When appending data repeatedly it is more efficient
        to use `iterappend`.

        Data is converted to the numeric type of the ragged array, following
        the same rules as assigning to a NumPy array (`x[:] = data`): floats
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

        """
        self.iterappend([array])

    def copy(self, path: PathLike, dtype: DTypeLike | None = None,
             accessmode: str = 'r', overwrite: bool = False) -> 'RaggedArray':
        """Copy darr to a different path, potentially changing its dtype.

        The copying is performed in chunks to avoid RAM memory overflow for
        very large darr arrays.

        Parameters
        ----------
        path: str or pathlib.Path
        dtype: <dtype, None>
            Numpy data type of the copy. Default is None, which corresponds to
            the dtype of the darr to be copied.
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
        arrayiterable = (self[i] for i in range(len(self)))
        metadata = dict(self.metadata)
        if dtype is None:
            dtype = self.dtype
        return asraggedarray(path=path, arrayiterable=arrayiterable,
                             dtype=dtype, metadata=metadata,
                             accessmode=accessmode, overwrite=overwrite)

    @contextmanager
    def _view(self, accessmode: str | None = None
              ) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        warnings.warn("The use of the `_view` method is deprecated in "
                      "versions of Darr >= 0.6 Use `open_arrays` instead.",
                      FutureWarning)
        with self._indices._open_array(accessmode=accessmode) as (iv, _), \
             self._values._open_array(accessmode=accessmode) as (vv, _):
            yield iv, vv

    @contextmanager
    def open_arrays(self, accessmode: str | None = None
                    ) -> Iterator[tuple[tuple[np.ndarray, np.ndarray],
                                        tuple[IO[bytes], IO[bytes]]]]:
        """Open the indices and values arrays for efficient repeated access.

        accessmode: {'r', 'r+', None}, default None
            None means the access mode of the ragged array itself. On a
            read-only ragged array, 'r+' is deprecated: it will raise an error
            in darr 0.7. Set the `accessmode` attribute to 'r+' instead.

        """
        self._values._warn_accessmode_override(accessmode, stacklevel=4)
        with self._open_arrays(accessmode=accessmode) as arrays:
            yield arrays

    @contextmanager
    def _open_arrays(self, accessmode: str | None = None
                     ) -> Iterator[tuple[tuple[np.ndarray, np.ndarray],
                                         tuple[IO[bytes], IO[bytes]]]]:
        with self._indices._open_array(accessmode=accessmode) as (iv, fdi), \
                self._values._open_array(accessmode=accessmode) as (vv, fdv):
            yield (iv, vv), (fdv, fdi)

    def iter_arrays(self, startindex: int = 0, endindex: int | None = None,
                    stepsize: int = 1,
                    accessmode: str | None = None) -> Iterator[np.ndarray]:
        """Iterate over ragged array yielding subarrays.

        startindex: <int, None>
            Start index value.
            Default is None, which means to start at the beginning.
        endindex: <int, None>
            End index value.
            Default is None, which means to end at the end.
        stepsize: <int, None>
            Size of the shift per iteration across the first axis.
            Default is None, which means that `stepsize` equals `chunklen`.
        accessmode: {'r', 'r+', None}, default None
            None means the access mode of the ragged array itself. On a
            read-only ragged array, 'r+' is deprecated (see `open_arrays`).

        """
        self._values._warn_accessmode_override(accessmode, stacklevel=3)
        if endindex is None:
            endindex = self.narrays
        with self._open_arrays(accessmode=accessmode):
            for i in range(startindex, endindex, stepsize):
                yield np.array(self[i], copy=True)

    def iterappend(self, arrayiterable: Iterable[ArrayLike]) -> None:
        """Iteratively append data from a data iterable.

        The iterable has to yield array-like objects compliant with darr.
        The length of first dimension of these objects may be different,
        but the length of other dimensions, if any, has to be the same.

        Data is converted to the numeric type of the ragged array, following
        the same rules as assigning to a NumPy array (`x[:] = data`): floats
        are truncated when appended to an integer array, integer values
        outside the range of the type wrap around, and NumPy warns about
        NaN or complex values that cannot be represented.

        Parameters
        ----------
        arrayiterable: an iterable that yield array-like objects

        Returns
        -------
            None

        """

        if self._accessmode != 'r+':
            raise OSError(f"Accessmode should be 'r+' "
                          f"(now is '{self._accessmode}')")
        vlenincr = 0
        ilenincr = 0
        # drop leftovers of an append that was killed before it could clean
        # up, so new data follows the described data (before mapping, see
        # Array._discard_trailing)
        self._values._discard_trailing()
        self._indices._discard_trailing()
        try:
            with self._open_arrays() as (_, (fdv, fdi)):
                vlen = self._values.shape[0]
                for a in arrayiterable:
                    vli, ili = self._append(a, fdv, fdi, vlen + vlenincr)
                    # only count a subarray once both its values and its
                    # index have been written
                    vlenincr += vli
                    ilenincr += ili
        except BaseException as exception:
            # Keep the subarrays that were written completely and cut off
            # the rest, so that files and descriptions agree again.
            self._values._rollback_len(vlenincr)
            self._indices._rollback_len(ilenincr)
            self._update_arraydescr(len=len(self._indices),
                                    size=self._values.size)
            self._update_readmetxt()
            if not isinstance(exception, Exception):
                raise
            raise AppendDataError(
                f"{exception}\nAppending of data did not (completely) "
                f"succeed; {ilenincr} subarrays were appended.") \
                from exception
        self._values._update_len(lenincrease=vlenincr)
        self._indices._update_len(lenincrease=ilenincr)
        self._update_arraydescr(len=len(self._indices),
                                size=self._values.size)
        self._update_readmetxt()

    def readcode(self, language: str, abspath: bool = False,
                 basepath: PathLike | None = None) -> str | None:
        """Generate code to read the array in a different language.

        Note that this does not include reading the metadata, which is just
        based on a text file in JSON format.

        Parameters
        ----------
        language: str
            One of the languages that are supported. Choose from:
            'matlab', 'numpymemmap', 'R'.
        abspath: bool
            Should the paths to the data files be absolute or not? Default:
            True.
        basepath: str or pathlib.Path or None
            Path relative to which the binary array data file should be
            provided. Default: None.

        Example
        -------
        >>> import darr
        >>> a = darr.asraggedarray('test.darr', [[1],[2,3],[4,5,6],[7,8,9,10]], overwrite=True)
        >>> print(a.readcode('matlab'))
        fileid = fopen('indices/arrayvalues.bin');
        i = fread(fileid, [2, 4], '*int64', 'ieee-le');
        fclose(fileid);
        fileid = fopen('values/arrayvalues.bin');
        v = fread(fileid, 10, '*int32', 'ieee-le');
        fclose(fileid);
        % example to read third subarray
        startindex = i(1,3) + 1;  % matlab starts counting from 1
        endindex = i(2,3);  % matlab has inclusive end index
        a = v(startindex:endindex);

        """
        if language not in readcodefunc.keys():
            raise ValueError(f'Language "{language}" not supported, choose '
                             f'from {readcodefunc.keys()}')
        return readcode(self, language, basepath=basepath, abspath=abspath)

    def archive(self, filepath: PathLike | None = None,
                compressiontype: str = 'xz', overwrite: bool = False) -> Path:
        """Archive ragged array data into a single compressed file.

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


def asraggedarray(path: PathLike, arrayiterable: Iterable[ArrayLike],
                  dtype: DTypeLike | None = None,
                  metadata: dict[str, Any] | None = None,
                  accessmode: str = 'r+', indextype: str = 'int64',
                  overwrite: bool = False) -> RaggedArray:
    """Creates an empty RaggedArray.

        Parameters
        ----------
        path : str or pathlib.Path
            Path to disk-based array directory.
        arrayiterable: iterator yielding array-like objects
            This can be a numpy array, a sequence that can be converted into a
            numpy array, or an iterator that yields such objects. The latter
            will be concatenated along the first dimension.
        dtype : dtype, optional
            The numeric type of the ragged array. Default is None, which
            means the type of the first subarray. Later subarrays are
            converted to it as in NumPy assignment, so floats are truncated
            if the first subarray holds integers. Provide `dtype` if
            subarrays may differ in type.
        metadata: {None, dict}
            Dictionary with metadata to be saved in a separate JSON file. Default
            None
        accessmode : {'r', 'r+'}, default 'r'
           File access mode of the darr data. `r` means read-only, `r+` means
           read-write. `w` does not exist. To create new darr arrays, potentially
           overwriting an other one, use the `asarray` or `create_array`
           functions.
        indextype : dtype, optional
            The dtype of the index array underlying the disk-based ragged array
            format. Defaults to 'int64'. But other possibilities are int8','uint8',
            'int16', 'uint16', 'int32', 'uint32', 'int64'. This determines the
            maximum length of the ragged array, but also how compatible the
            array is with other languages.
        overwrite: <True, False>, optional
            Overwrites existing darr data if it exists. Note that a darr
            paths is a directory. If that directory contains additional files,
            these will not be removed and an OSError is raised.
            Default is `False`.

        Returns
        -------
        RaggedArray
            A Darr RaggedArray instance.

        """
    path = Path(path)
    supportedindextypes = ('int8','uint8', 'int16', 'uint16', 'int32',
                           'uint32', 'int64')
    if not indextype in supportedindextypes:
        raise ValueError(f'`indextype` {indextype} not one of '
                         f'{supportedindextypes}')
    # ('next' was the Python 2 iterator method, so the old hasattr check here
    # always wrapped the iterable; iter() does the same, more directly)
    arrays = iter(arrayiterable)
    try:
        first = next(arrays)
    except StopIteration:
        raise ValueError(
            "'arrayiterable' is empty; the subarray shape and dtype cannot be "
            "inferred. To create an empty ragged array use 'create_raggedarray' "
            "with an explicit 'atom' shape instead.")
    bd = create_datadir(path=path, overwrite=overwrite)
    firstarray = np.asarray(first, dtype=dtype)
    dtype = firstarray.dtype
    valuespath = bd.path.joinpath(RaggedArray._valuesdirname)
    indicespath = bd.path.joinpath(RaggedArray._indicesdirname)
    valuesda = asarray(path=valuespath, array=firstarray, dtype=dtype,
                       accessmode='r+', overwrite=overwrite)
    firstindices = [[0, len(firstarray)]]
    indicesda = asarray(path=indicespath, array=firstindices,
                        dtype=indextype, accessmode='r+',
                        overwrite=overwrite)
    datainfo: dict[str, Any] = {}
    datainfo['len'] = len(indicesda)
    datainfo['size'] = valuesda.size
    datainfo['atom'] = valuesda.shape[1:]
    datainfo['numtype'] = valuesda._arrayinfo['numtype']
    datainfo['darrversion'] = Array._formatversion
    datainfo['darrobject'] = 'RaggedArray'
    bd._write_jsondict(filename=RaggedArray._arraydescrfilename,
                       d=datainfo, overwrite=overwrite)
    metadatapath = path.joinpath(Array._metadatafilename)
    if metadata is not None:
        bd._write_jsondict(filename=Array._metadatafilename,
                           d=metadata, overwrite=overwrite)
    elif metadatapath.exists():  # no metadata but file exists, remove it
        metadatapath.unlink()
    # The rest is appended to a complete, consistent ragged array, so that if
    # a subarray fails (wrong shape, index overflow) the subarrays before it
    # are kept and the array on disk remains readable.
    ra = RaggedArray(path=path, accessmode='r+')
    ra.iterappend(arrays)  # also writes the README
    return RaggedArray(path=path, accessmode=accessmode)


def create_raggedarray(path: PathLike, atom: Sequence[int] = (),
                       dtype: DTypeLike = 'float64',
                       metadata: dict[str, Any] | None = None,
                       accessmode: str = 'r+', indextype: str = 'int64',
                       overwrite: bool = False) -> RaggedArray:
    """Creates an empty RaggedArray.

    Parameters
    ----------
    path : str or pathlib.Path
        Path to disk-based array directory.
    atom: tuple
        shape of the subarray dimensions, except the first dimension.
        Default is (), meaning that the ragged array consists of
        one-dimensional subarrays. If subarrays, e.g., have a second and
        third dimension of length 4 and 7, the atom would be (4,7).
    dtype : dtype, optional
        The type of the `darr`. Default is 'float64'
    metadata: {None, dict}
        Dictionary with metadata to be saved in a separate JSON file. Default
        None
    accessmode : {'r', 'r+'}, default 'r'
       File access mode of the darr data. `r` means read-only, `r+` means
       read-write. `w` does not exist. To create new darr arrays, potentially
       overwriting an other one, use the `asarray` or `create_array`
       functions.
    indextype : dtype, optional
        The dtype of the index array underlying the disk-based ragged array
        format. Defaults to 'int64'. But other possibilities are int8','uint8',
        'int16', 'uint16', 'int32', 'uint32', 'int64'. This determines the
        maximum length of the ragged array, but also how compatible the
        array is with other languages.
    overwrite: <True, False>, optional
        Overwrites existing darr data if it exists. Note that a darr
        paths is a directory. If that directory contains additional files,
        these will not be removed and an OSError is raised.
        Default is `False`.

    Returns
    -------
    RaggedArray
        A Darr RaggedArray instance.

    """
    if not hasattr(atom, '__len__'):
        raise TypeError(f'shape "{atom}" is not a sequence of dimensions.\n'
                        f'If you want just a list of 1-dimensional arrays, '
                        f'use "()"')
    shape = [0] + list(atom)
    ar = np.zeros(shape, dtype=dtype)
    ra = asraggedarray(path=path, arrayiterable=[ar], metadata=metadata,
                       accessmode=accessmode, indextype=indextype,
                       overwrite=overwrite)
    # the current ragged array has one element, which is an empty array
    # but we want an empty ragged array => we should get rid of the indices
    create_array(path=ra._indicespath, shape=(0,2), dtype=indextype,
                 overwrite=True)
    ra._update_arraydescr(len=0, size=0)
    return RaggedArray(ra.path, accessmode=accessmode)

# TODO, simplify explanation if subarrays are 1-dimensional
def readmetxt(ra: RaggedArray) -> str:
    n = len(ra)
    ndsa  = len(ra.atom)
    txt = wrap('This directory stores a numeric ragged array (also '
               'called a jagged array), which is a sequence of '
               'subarrays that may be multidimensional and that '
               'can vary in the length of their first dimension.') + ' \n\n'
    txt += wrap('The ragged array can be read using the NumPy-based Python '
                'library Darr (https://pypi.org/project/darr/), which was '
                'used to create the data. If that is not available, you can '
                'use the code snippets below to read the data in a number of '
                'other environments. If code for your environment is not '
                'provided, use the description of how the data can be read '
                'in the next section.') + '\n\n'
    txt += 'Description of ragged array\n' \
           '===========================\n\n'
    txt += wrap(f'This ragged array is a sequence of {n} '
                f'subarrays, each of which is {ndsa + 1}-dimensional and '
                f'can vary in the length of its first dimension. The array '
                f'consists of {ra.dtype.name} numbers.') \
                + ' \n\n'
    dimtxt = 'The dimensions of the '
    if len(ra) > 5:
        dimtxt += 'first five '
    if len(ra) > 6:
        dimtxt += 'and last '
    dimtxt = wrap(f'{dimtxt}subarrays is (subarray index: dimensions):') + '\n\n'
    txt += dimtxt + dimensionstxt(ra, firstnmax=5) + '\n\n'
    itxt = 'These index numbers are based on Python ' \
           'indexing, which starts at 0.'
    if len(ra.atom) >0:
        itxt = f'{itxt} Dimensions are based on row-major memory layout. When ' \
               f'using the code provided below to read subarrays, dimensions ' \
               f'will be inversed in column-major languages (see Note below).'
    txt += wrap(itxt) + '\n\n'
    txt += 'Description of storage on disk\n' \
           '==============================\n\n'
    txt += wrap('There are two subdirectories, "values" and "indices", each '
                'containing an array stored in a self-explanatory format. '
                'You first need to read these two arrays using '
                'the information in the README.txt files in their '
                'subdirectories. "values" holds the ragged array, where '
                'subarrays are simply concatenated along their variable '
                'length dimension (first axis). The n-th subarray can be '
                'retrieved from the values array by using the appropriate '
                'start and end index on the first axis of the values '
                'array. These indices are stored in the two-dimensional '
                'array in "indices". The first axis of the index array '
                'corresponds to the sequence numbers of the subarrays, while '
                'the length-2 second axis holds the start and end indices to '
                'be used on the values array to retrieve a subarray. To '
                'read the n-th subarray, read the nt-h start and end indices '
                'from the indices array and use these to read the array data '
                'from the values array. Note that the indices start counting '
                'from zero, and end indices are non-inclusive.') + '\n\n\n'
    return txt


def dimensionstxt(ra: RaggedArray, firstnmax: int = 5) -> str:
    end = min(len(ra), firstnmax)
    lengths = np.diff(ra._indices[:end], axis=-1).flatten()
    if len(ra.atom) > 0:
        astr = str(ra.atom)[1:-1] + ')'
    else:
        astr = ')'
    lines = []
    for i, l in enumerate(lengths):
        lines.append(f'    {i}: ({l}, {astr}')
    if len(ra) > (firstnmax + 1):
        lines.append('    ...')
    if len(ra) > firstnmax:
        lastdiff = np.diff(ra._indices[-1], axis=-1)[0]
        lines.append(f'    {len(ra)-1}: ({lastdiff}, {astr}')
    return '\n'.join(lines)


def readcodetxt(ra: RaggedArray) -> str:
    """Returns text on how to read a Darr ragged array numeric binary data in
    various programming languages.

    Parameters
    ----------
    ra: Darr raggedarray

    """

    s = readmetxt(ra)
    s += wrap('Example code for reading the data') + '\n' + \
         wrap('=================================') + '\n\n'
    languages = (
        ("Python with Darr:", "darr"),
        ("Python with Numpy (memmap):", "numpymemmap"),
        ("R:", "R"),
        ("IDL/GDL", "idl"),
        ("Julia (version >= 1.0):", "julia"),
        ("Maple:", "maple"),
        ("Matlab/Octave:", "matlab"),
        ("Mathematica:", "mathematica"),
        ("Scilab:", "scilab")
    )
    for heading, language in languages:
        codetext = readcode(ra, language)
        if codetext is not None:
            s += f"{heading}\n{'-' * len(heading)}\n{codetext}\n"
    return f'{s}\n{shapeindexexplanationtextraggedarray}'


def delete_raggedarray(ra: RaggedArray | PathLike) -> None:
    """
    Delete Darr ragged array data from disk.

    Parameters
    ----------
    ra: RaggedArray or path to RaggedArray to be deleted.

    """
    try:
        if not isinstance(ra, RaggedArray):
            ra = RaggedArray(ra, accessmode='r+')
    except Exception:
        raise TypeError(f"'{ra}' not recognized as a Darr ragged array")

    if not ra.accessmode == 'r+':
        raise OSError('Darr ragged array is read-only; set accessmode to '
                      '"r+" to change')
    for fn in ra._protectedfiles:
        path = ra.path.joinpath(fn)
        if path.exists() and not path.is_dir():
            path.unlink()
    delete_array(ra._values)
    delete_array(ra._indices)
    try:
        ra._path.rmdir()
    except OSError as error:
        message = f"Error: could not fully delete Darr ragged array " \
                  f"directory " \
                  f"'{ra.path}'. It may contain additional files that are " \
                  f"not part of the darr. If so, these should be removed " \
                  f"manually."
        raise OSError(message) from error


def truncate_raggedarray(ra: RaggedArray | PathLike, index: int) -> None:
    """Truncate darr ragged array.

    Parameters
    ----------
    ra: array or str or pathlib.Path
       The darr object to be truncated or file system path to it.
    index: int
        The index along the first axis at which the darr ragged array should
        be truncated. Negative indices can be used but the resulting length of
        the truncated darr should be 0 or larger and smaller than the
        current length.

    """
    try:
        if not isinstance(ra, RaggedArray):
            ra = RaggedArray(ra, accessmode='r+')
    except Exception:
        raise TypeError(f"'{ra}' not recognized as a darr Ragged Array")
    if not isinstance(index, (int, np.integer)):
        raise TypeError(f"'index' should be an int (is {type(index)})")
    with ra._indices._open_array() as (mmap, _):
        newlen = len(mmap[:index])
    del mmap
    ra._values.check_arraywriteable()
    ra._indices.check_arraywriteable()
    if 0 <= newlen < len(ra):
        # Work out the new values length before changing anything. It can
        # equal the current one (when the subarrays cut off are all empty),
        # in which case the values array is left as it is.
        if newlen == 0:
            vi = 0
        else:
            vi = int(ra._indices[newlen - 1][-1])
        # Indices first, then values: a reader at any moment then only sees
        # indices that point at values that are still there.
        truncate_array(ra._indices, index=newlen)
        if vi < len(ra._values):
            truncate_array(ra._values, index=vi)
        ra._update_readmetxt()
        ra._update_arraydescr(len=len(ra._indices), size=ra._values.size)
    else:
        raise IndexError(f"'index' {index} would yield a ragged array of "
                         f"length {newlen}, which is invalid (current length "
                         f"is {len(ra)})")


