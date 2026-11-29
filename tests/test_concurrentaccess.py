"""Tests for reading arrays while another process changes them.

darr supports any number of readers next to a single writer that appends
or changes metadata (see the Notes in the Array docstring). This relies on:
atomic replacement of JSON files, data being written before the description
is updated, and readers accepting a data file that is longer than described.
Truncation is not covered: readers use memory maps, which a truncation by
another process cuts short.

"""
import json
import multiprocessing as mp
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

import darr
from darr.array import Array, asarray, create_array
from darr.raggedarray import RaggedArray, asraggedarray
from darr.utils import waituntilfileisfree, write_jsonfile

NWRITES = 150  # enough to hit the race windows reliably, still fast


def _writer(path, ragged):
    """Append and change metadata."""
    if ragged:
        ra = RaggedArray(path, accessmode='r+')
        for i in range(NWRITES):
            ra.append(np.full(i % 5, i, dtype='int64'))
            ra.metadata['i'] = i
    else:
        a = Array(path, accessmode='r+')
        for i in range(NWRITES):
            a.append(np.full(10, i, dtype='int64'))
            a.metadata['i'] = i


def _reader(path, ragged, stop, errors):
    while not stop.is_set():
        try:
            if ragged:
                ra = RaggedArray(path)
                for k in range(len(ra)):
                    ra[k]
            else:
                darr.open(path)[:]
            dict(darr.open(path).metadata)
        except Exception as e:
            errors.put(f"{type(e).__name__}: {e}")


class ConcurrentReaders(unittest.TestCase):
    """A reader process never fails while a writer process changes the
    array. Before darr 0.6.5 this produced JSONDecodeErrors (half-written
    description files) and size-mismatch ValueErrors."""

    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tempdir)

    def run_concurrently(self, path, ragged):
        # spawn, like Windows and macOS, so the test behaves the same on all
        ctx = mp.get_context('spawn')
        stop, errors = ctx.Event(), ctx.Queue()
        reader = ctx.Process(target=_reader, args=(path, ragged, stop, errors))
        reader.start()
        try:
            writer = ctx.Process(target=_writer, args=(path, ragged))
            writer.start()
            writer.join(timeout=120)
            self.assertEqual(writer.exitcode, 0, "writer failed")
        finally:
            stop.set()
            reader.join(timeout=30)
        found = []
        while not errors.empty():
            found.append(errors.get())
        self.assertEqual(found, [], f"{len(found)} reader errors, e.g. "
                                   f"{found[:3]}")

    def test_array(self):
        p = self.tempdir / 'a'
        create_array(p, shape=(0,), dtype='int64')
        self.run_concurrently(p, ragged=False)
        Array(p)._check_arrayinfoconsistency()

    def test_raggedarray(self):
        p = self.tempdir / 'r'
        asraggedarray(p, [[0]], dtype='int64')
        self.run_concurrently(p, ragged=True)
        RaggedArray(p)


class LongerDataFile(unittest.TestCase):
    """A data file longer than its description is valid: the description
    is authoritative, and the next append discards the extra bytes."""

    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tempdir)

    def add_garbage(self, datapath, nbytes=12):
        with open(datapath, 'ab') as f:
            f.write(b'\xff' * nbytes)

    def test_array_opens_and_append_discards(self):
        a = asarray(self.tempdir / 'a', np.arange(3, dtype='int32'),
                    accessmode='r+')
        self.add_garbage(a._datapath)
        a2 = Array(a.path, accessmode='r+')
        np.testing.assert_array_equal(a2[:], [0, 1, 2])
        a2.append([3])
        np.testing.assert_array_equal(Array(a.path)[:], [0, 1, 2, 3])
        self.assertEqual(a._datapath.stat().st_size, 4 * 4)

    def test_ragged_opens_and_append_discards(self):
        ra = asraggedarray(self.tempdir / 'r', [[1, 2], [3]], dtype='int32')
        self.add_garbage(ra._values._datapath)
        self.add_garbage(ra._indices._datapath, nbytes=16)
        ra2 = RaggedArray(ra.path, accessmode='r+')
        ra2.append([4, 5, 6])
        ra3 = RaggedArray(ra.path)
        self.assertEqual(len(ra3), 3)
        np.testing.assert_array_equal(ra3[2], [4, 5, 6])

    def test_shorter_data_file_raises(self):
        a = asarray(self.tempdir / 'a', np.arange(3, dtype='int32'))
        os.truncate(a._datapath, 8)
        self.assertRaises(ValueError, Array, a.path)


class AtomicJson(unittest.TestCase):

    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_no_temporary_files_left(self):
        a = asarray(self.tempdir / 'a', [1, 2], accessmode='r+')
        for i in range(5):
            a.metadata['i'] = i
            a.append([i])
        names = sorted(p.name for p in a.path.iterdir())
        self.assertEqual(names, ['README.txt', 'arraydescription.json',
                                 'arrayvalues.bin', 'metadata.json'])

    def test_failed_serialization_leaves_file_and_no_temp(self):
        p = self.tempdir / 'x.json'
        write_jsonfile(p, {'a': 1})
        with self.assertRaises(TypeError):
            write_jsonfile(p, {'a': object()}, overwrite=True)
        self.assertEqual(json.loads(p.read_text()), {'a': 1})
        self.assertEqual([q.name for q in self.tempdir.iterdir()], ['x.json'])

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_permissions_kept(self):
        p = self.tempdir / 'x.json'
        write_jsonfile(p, {'a': 1})
        os.chmod(p, 0o640)
        write_jsonfile(p, {'a': 2}, overwrite=True)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_new_file_follows_umask(self):
        # not mode 0600, as a tempfile.mkstemp-based write would give
        old = os.umask(0o022)
        try:
            p = self.tempdir / 'x.json'
            write_jsonfile(p, {'a': 1})
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0,
                     'POSIX permissions, not as root')
    def test_readonly_file_not_replaced(self):
        a = asarray(self.tempdir / 'a', [1, 2], accessmode='r+')
        a.metadata['x'] = 1
        os.chmod(a.metadata.path, 0o444)
        try:
            with self.assertRaises(PermissionError):
                a.metadata['x'] = 2
        finally:
            os.chmod(a.metadata.path, 0o644)
        self.assertEqual(a.metadata['x'], 1)


@unittest.skipIf(os.name == 'nt', 'the wait only exists on Windows')
class NoWaitOutsideWindows(unittest.TestCase):

    def test_returns_immediately(self):
        with tempfile.NamedTemporaryFile() as f:
            t = time.monotonic()
            self.assertTrue(waituntilfileisfree(f.name))
            self.assertLess(time.monotonic() - t, 0.1)

    @unittest.skipIf(sys.platform != 'win32' and os.geteuid() == 0,
                     'root can read anything')
    def test_unreadable_file_fails_fast_with_real_error(self):
        d = Path(tempfile.mkdtemp())
        try:
            a = asarray(d / 'a', [1, 2])
            os.chmod(a._datapath, 0)
            t = time.monotonic()
            with self.assertRaises(PermissionError) as cm:
                a[:]
            self.assertLess(time.monotonic() - t, 1)
            self.assertIn('Permission denied', str(cm.exception))
        finally:
            os.chmod(a._datapath, 0o644)
            shutil.rmtree(d)


if __name__ == '__main__':
    unittest.main()
