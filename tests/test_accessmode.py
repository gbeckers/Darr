"""Tests for the deprecation of accessmode='r+' on read-only arrays.

Until darr 0.7, requesting 'r+' when opening a read-only array still works
but gives a FutureWarning, which must point at the caller's code.

"""
import shutil
import tempfile
import unittest
import warnings
from pathlib import Path

import numpy as np

from darr.array import Array, asarray
from darr.raggedarray import RaggedArray, asraggedarray


class AccessmodeOverride(unittest.TestCase):

    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp())
        asarray(self.tempdir / 'a', [1, 2, 3])
        asraggedarray(self.tempdir / 'r', [[1, 2], [3]])

    def tearDown(self):
        shutil.rmtree(self.tempdir)

    def assertWarnsHere(self, f):
        """f() gives exactly one FutureWarning, attributed to this file."""
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter('always')
            f()
        futurewarnings = [x for x in w if x.category is FutureWarning]
        self.assertEqual(len(futurewarnings), 1, [str(x.message) for x in w])
        self.assertEqual(futurewarnings[0].filename, __file__)
        self.assertIn("darr 0.7", str(futurewarnings[0].message))

    def assertNoWarning(self, f):
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            f()

    def test_open_array_rplus_on_readonly_warns_and_still_writes(self):
        a = Array(self.tempdir / 'a', accessmode='r')

        def write():
            with a.open_array(accessmode='r+'):
                a[0] = 9

        self.assertWarnsHere(write)
        np.testing.assert_array_equal(Array(a.path)[:], [9, 2, 3])

    def test_iterchunks_rplus_on_readonly_warns(self):
        a = Array(self.tempdir / 'a', accessmode='r')
        self.assertWarnsHere(
            lambda: list(a.iterchunks(chunklen=2, accessmode='r+')))

    def test_ragged_open_arrays_rplus_on_readonly_warns(self):
        ra = RaggedArray(self.tempdir / 'r', accessmode='r')

        def use():
            with ra.open_arrays(accessmode='r+'):
                pass

        self.assertWarnsHere(use)

    def test_ragged_iter_arrays_rplus_on_readonly_warns(self):
        ra = RaggedArray(self.tempdir / 'r', accessmode='r')
        self.assertWarnsHere(lambda: list(ra.iter_arrays(accessmode='r+')))

    def test_no_warning_when_allowed(self):
        a = Array(self.tempdir / 'a', accessmode='r+')
        ro = Array(self.tempdir / 'a', accessmode='r')
        ra = RaggedArray(self.tempdir / 'r', accessmode='r+')

        def use():
            with a.open_array(accessmode='r+'):
                a[0] = 5
            with a.open_array():
                pass
            with ro.open_array():  # read-only, default mode
                pass
            with a.open_array(accessmode='r'):  # narrowing is fine
                pass
            list(ro.iterchunks(chunklen=2))
            with ra.open_arrays(accessmode='r+'):
                pass
            list(ra.iter_arrays())
            # internal use of open_arrays must not warn either
            ra.append([4, 5])

        self.assertNoWarning(use)


if __name__ == '__main__':
    unittest.main()
