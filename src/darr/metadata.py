from collections.abc import Callable, ItemsView, KeysView, ValuesView
from pathlib import Path
from typing import Any
import json

from .utils import write_jsonfile, check_accessmode, read_textfile, PathLike


class MetaData:
    """Dictionary-like access to disk based metadata.

    If there is no metadata, the metadata file does not exist, rather than
    being empty. This saves a block of disk space (potentially 4kb).

    """

    def __init__(self, path: PathLike, accessmode: str = 'r',
                 callatfilecreationordeletion: Callable[[], Any] | None = None
                 ) -> None:

        path = Path(path)
        if callatfilecreationordeletion is None:
            callatfilecreationordeletion = lambda *args: None
        self._path = path
        self._accessmode = check_accessmode(accessmode)
        self._callatfilecreationordeletion = callatfilecreationordeletion

    @property
    def path(self) -> Path:
        return self._path

    @property
    def accessmode(self) -> str:
        """
        Set data access mode of metadata.

        Parameters
        ----------
        accessmode: {'r', 'r+'}, default 'r'
            File access mode of the data. `r` means read-only, `r+`
            means read-write.

        """
        return self._accessmode

    @accessmode.setter
    def accessmode(self, value: str) -> None:
        self._accessmode = check_accessmode(value)

    def __getitem__(self, item: str) -> Any:
        return self._read()[item]

    def __setitem__(self, key: str, value: Any) -> None:
        self.update({key: value})

    def __delitem__(self, key: str) -> None:
        self.pop(key)

    def __len__(self) -> int:
        return len(self.keys())

    def __repr__(self) -> str:
        return str(self._read())

    def __contains__(self, item: object) -> bool:
        return item in self.keys()

    __str__ = __repr__

    def _read(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        # may be replaced by another process at any moment, see
        # utils.read_textfile
        metadata: dict[str, Any] = json.loads(read_textfile(self._path))
        return metadata

    def get(self, *args: Any) -> Any:
        """metadata.get(k[,d]) -> D[k] if k in D, else d.  d defaults to None.

        """
        return self._read().get(*args)

    def items(self) -> ItemsView[str, Any]:
        """a set-like object providing a view on D's items"""
        return self._read().items()

    def keys(self) -> KeysView[str]:
        """D.keys() -> a set-like object providing a view on D's keys"""
        return self._read().keys()

    def _check_writeable(self) -> None:
        if self._accessmode == 'r':
            raise OSError("metadata not writeable; change 'accessmode' to "
                          "'r+'")

    def _save(self, metadata: dict[str, Any]) -> None:
        """Write `metadata` to disk, or delete the file (and run the
        creation/deletion callback) if `metadata` is empty."""
        if metadata:
            write_jsonfile(self.path, data=metadata, sort_keys=True,
                           ensure_ascii=True, overwrite=True)
        elif self._path.exists():  # e.g. not after pop(key, default) on {}
            self._path.unlink()
            self._callatfilecreationordeletion()

    def pop(self, *args: Any) -> Any:
        """D.pop(k[,d]) -> v, remove specified key and return the corresponding
        value. If key is not found, d is returned if given, otherwise KeyError
        is raised
        """
        self._check_writeable()
        metadata = self._read()
        val = metadata.pop(*args)
        self._save(metadata)
        return val

    def popitem(self) -> tuple[str, Any]:
        """D.pop() -> k, v, returns and removes an arbitrary element (key,
        value) pair from the dictionary.
        """
        self._check_writeable()
        metadata = self._read()
        key, val = metadata.popitem()
        self._save(metadata)
        return key, val

    def values(self) -> ValuesView[Any]:
        return self._read().values()

    def update(self, *arg: Any, **kwargs: Any) -> None:
        """Updates metadata.

        Metadata are written to disk.

        Parameters
        ----------
        arg: a dictionary with metadata keys and values, optional
        kwargs: keyword arguments, corresponding to keys and values, optional

        Returns
        -------
            None

        Examples
        --------
        >>> import darr as da
        >>> d = da.create_array('test.da', shape=(12,), accesmode= 'r+')
        >>> d.metadata.update({'starttime': '2017-08-31T17:00:00'})
        >>> print(d.metadata)
        {'starttime': '2017-08-31T17:00:00'}
        >>> d.metadata['samplingrate'] = 22050)
        >>> print(d.metadata)
        {'samplingrate': 22050, 'starttime': '2017-08-31T17:00:00'}

        """
        self._check_writeable()
        metadata = self._read()
        metadata.update(*arg, **kwargs)

        write_jsonfile(self.path, data=metadata, sort_keys=True,
                       ensure_ascii=True, overwrite=True)
        if metadata:
            self._callatfilecreationordeletion()

