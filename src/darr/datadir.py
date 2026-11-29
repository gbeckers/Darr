import json
import tarfile
import shutil
from collections.abc import Iterable, Iterator
from pathlib import Path
from contextlib import contextmanager
from typing import IO, Any

from .utils import filesha256, write_jsonfile, waituntilfileisfree, PathLike

class DataDir(object):
    """A directory for managing data. Has methods for reading
    and writing json data, and text data.

    Parameters
    ----------
    path: str or pathlib.Path
    protectedpaths: sequence | None
      Sequence of paths that should be considered part of the data,
      and that will not be changed using the normal methods of DataDir.
      Default: None.

    """

    def __init__(self, path: PathLike,
                 protectedpaths: Iterable[str] | None = None) -> None:
        path = Path(path)
        if not path.exists():
            raise OSError(f"'{path}' does not exist")
        self._path = path
        if protectedpaths is None:
            protectedpaths = set()
        self._protectedpaths = set(protectedpaths)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def protectedfiles(self) -> set[str]:
        """Files that methods will not overwrite"""
        return self._protectedpaths

    @property
    def sha256(self) -> dict[str, str]:
        """Checksums (sha256) of files."""
        return self.sha256checksums()

    def __repr__(self) -> str:
        return f'DataDir at "{self._path}"'

    __str__ = __repr__

    def read_jsonfile(self, filename: PathLike) -> Any:
        path = self._path.joinpath(filename)
        with open(path, 'r') as fp:
            return json.load(fp)

    def _write_jsonfile(self, filename: PathLike, data: Any,
                        sort_keys: bool = True, skipkeys: bool = False,
                        indent: int | None = 4, cls: type[json.JSONEncoder] | None = None,
                        overwrite: bool = False) -> None:
        path = self._path.joinpath(filename)
        write_jsonfile(path, data=data, sort_keys=sort_keys,
                       skipkeys=skipkeys, indent=indent,
                       ensure_ascii=True, cls=cls, overwrite=overwrite)

    def write_jsonfile(self, filename: PathLike, data: Any,
                       sort_keys: bool = True, skipkeys: bool = False,
                       indent: int | None = 4,
                       overwrite: bool = False) -> None:
        self._check_writeprotected(filename=filename, accessmode='w')
        self._write_jsonfile(filename=filename, data=data,
                             sort_keys=sort_keys, skipkeys=skipkeys,
                             indent=indent,
                             overwrite=overwrite)

    def read_jsondict(self, filename: PathLike,
                      requiredkeys: Iterable[str] | None = None
                      ) -> dict[str, Any]:
        d = self.read_jsonfile(filename=filename)
        if not isinstance(d, dict):
            raise TypeError('json data must be a dictionary')
        if requiredkeys is not None:
            keys = set(d.keys())
            requiredkeys = set(requiredkeys)
            if not requiredkeys.issubset(keys):
                difference = requiredkeys.difference(keys)
                raise ValueError(f"required keys {difference} not present")
        return d

    def _write_jsondict(self, filename: PathLike, d: dict[str, Any],
                        skipkeys: bool = False, cls: type[json.JSONEncoder] | None = None,
                        overwrite: bool = False) -> None:
        if not isinstance(d, dict):
            raise TypeError('json data must be a dictionary')
        return self._write_jsonfile(filename=filename, data=d,
                                    skipkeys=skipkeys, cls=cls,
                                    overwrite=overwrite)

    def write_jsondict(self, filename: PathLike, d: dict[str, Any],
                       skipkeys: bool = False, cls: type[json.JSONEncoder] | None = None,
                       overwrite: bool = False) -> None:
        self._check_writeprotected(filename=filename, accessmode='w')
        return self._write_jsondict(filename=filename, d=d, skipkeys=skipkeys,
                                    cls=cls, overwrite=overwrite)

    def _update_jsondict(self, filename: PathLike, *args: Any,
                         **kwargs: Any) -> dict[str, Any]:
        d2 = self.read_jsondict(filename)
        d2.update(*args, **kwargs)
        self._write_jsondict(filename=filename, d=d2, overwrite=True)
        return d2

    def update_jsondict(self, filename: PathLike, *args: Any,
                        **kwargs: Any) -> dict[str, Any]:
        self._check_writeprotected(filename=filename, accessmode='w')
        return self._update_jsondict(filename, *args, **kwargs)

    def _write_txt(self, filename: PathLike, text: str,
                   overwrite: bool = False) -> None:
        path = self._path.joinpath(filename)
        if not path.exists() or overwrite:
            # utf-8 is ascii-compatible
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
                f.flush()
        else:
            raise OSError(f'File "{path}" exists, use `overwrite` parameter"')

    def write_txt(self, filename: PathLike, text: str,
                  overwrite: bool = False) -> None:
        self._check_writeprotected(filename=filename, accessmode='w')
        self._write_txt(filename, text=text, overwrite=overwrite)

    def read_txt(self, filename: PathLike) -> str:
        path = self._path.joinpath(filename)
        if waituntilfileisfree(path):
            with open(path, 'r') as fp:
                return fp.read()
        else:
            raise PermissionError(f'File "{path}" is locked')

    def sha256checksums(self) -> dict[str, str]:
        """Checksums (sha256) of all files, including those in
        subdirectories (e.g. the values and indices of a ragged array)."""
        checksums = {}
        for filepath in sorted(self.path.rglob('*')):
            if filepath.is_file():
                checksums[str(filepath)] = filesha256(filepath)
        return checksums

    def _delete_files(self, filenames: Iterable[PathLike]) -> None:
        for filename in filenames:
            path = self.path.joinpath(filename)
            if path.exists():
                path.unlink()

    def delete_files(self, filenames: Iterable[PathLike]) -> None:
        for filename in filenames:
            self._check_writeprotected(filename=filename, accessmode='w')
        return self._delete_files(filenames=filenames)

    def _isprotected(self, filename: PathLike) -> bool:
        # Compare resolved paths, not strings, so that Path objects and
        # spellings like './README.txt' or 'sub/../README.txt' are caught.
        # A protected directory (e.g. 'values') also protects its contents.
        target = (self._path / filename).resolve()
        for name in self._protectedpaths:
            protected = (self._path / name).resolve()
            if target == protected or protected in target.parents:
                return True
        return False

    def _check_writeprotected(self, filename: PathLike,
                              accessmode: str) -> None:
        # open() writes with any of these mode characters; 'r' and 'rb' read
        writing = any(c in accessmode for c in 'wax+')
        if writing and self._isprotected(filename):
            raise OSError(f'Cannot modify protected file "{filename}"')

    @contextmanager
    def open_file(self, filename: PathLike, accessmode: str = 'r',
                  buffering: int = -1, encoding: str | None = None,
                  errors: str | None = None, newline: str | None = None,
                  closefd: bool = True) -> Iterator[IO[Any]]:
        """Open a file in the darr array directory and yield a file object.
        Protected files, i.e. those that are part of the darr array may only be
        opened for reading (mode='r').

        This method is a thin wrapper of the that of the Python 'open'
        function. The parameters are therefore the same. Whether an existing
        file is overwritten, appended to, or left untouched is determined by
        `accessmode` (e.g. 'w', 'a', 'x'), just as with the builtin `open`.

        Examples
        --------
        >>> with d.open_file('notes.txt', 'a') as f:
        ...     n = f.write('excellent recording\\n')

        """
        self._check_writeprotected(filename=filename, accessmode=accessmode)
        filepath = self.path / filename
        if waituntilfileisfree(filepath):
            with open(file=filepath, mode=accessmode, buffering=buffering,
                      encoding=encoding, errors=errors, newline=newline,
                      closefd=closefd) as f:
                yield f
        else:
            raise PermissionError(f'File "{filepath}" is locked')

    def archive(self, filepath: PathLike | None = None,
                compressiontype: str = 'xz', overwrite: bool = False) -> Path:
        """Archive disk-based data into a single compressed file.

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
        if filepath is None:
            filepath = f'{self.path}.tar.{compressiontype}'
        if overwrite:
            filemode = 'w'
        else:
            filemode = 'x'
        supported_compressiontypes = ('xz', 'gz', 'bz2')
        if compressiontype not in supported_compressiontypes:
            raise ValueError(f'"{compressiontype}" is not a valid '
                             f'compressiontype, use one of '
                             f'{supported_compressiontypes}.')
        # typeshed has one overload per literal mode; this one is built at
        # runtime from values validated above
        mode = f"{filemode}:{compressiontype}"
        with tarfile.open(filepath, mode) as tf:  # type: ignore[call-overload]
            tf.add(self.path, arcname=self.path.name)
        return Path(filepath)

    def copy(self, dst: PathLike) -> 'DataDir':
        if Path(dst).exists():
            raise OSError(f"'{dst}' already exist")
        p = shutil.copytree(self.path, dst, symlinks=False, ignore=None,
                            ignore_dangling_symlinks=False,
                            dirs_exist_ok=False)
        return DataDir(p)


def create_datadir(path: PathLike, overwrite: bool = False) -> DataDir:
    """
    Parameters
    ----------
    path: str or pathlib.Path
    overwrite: True or False, optional
        Default False

    Returns
    -------
    DataDir

    """
    path = Path(path)
    if path.exists() and not overwrite:
        raise OSError(f"'{path}' directory already exists; "
                      f"use `overwrite` parameter to overwrite")
    else:
        if not path.exists():
            Path.mkdir(path)
            path = Path(path)
    return DataDir(path)
