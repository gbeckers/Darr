"""Regression tests for defects found in the 2026-11 correctness audit.

Each test names the audit finding it covers (see scripts/audit_probe.py for
the original reproductions).

"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from darr.array import Array, AppendDataError, asarray, create_array, \
    delete_array
from darr.raggedarray import RaggedArray, asraggedarray, \
    create_raggedarray, truncate_raggedarray
from darr.utils import compare_versionstrings


class TempDirTestCase(unittest.TestCase):

    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp())
        self._n = 0

    def tearDown(self):
        shutil.rmtree(self.tempdir)

    def newpath(self):
        self._n += 1
        return self.tempdir / f'a{self._n}'


class FormatVersion(TempDirTestCase):
    """Finding 1: non-numeric version strings made arrays unopenable."""

    def test_compare_localversions(self):
        self.assertEqual(compare_versionstrings('0.6.3', '0.5.5+3.gabc.dirty'), 1)
        self.assertEqual(compare_versionstrings('0.6.3', '0+unknown'), 1)
        self.assertEqual(compare_versionstrings('0.6.3', '0.6.3rc1'), 0)
        self.assertEqual(compare_versionstrings('0.6.3', '0.7.0.dev2'), -1)

    def test_open_array_with_versioneer_version(self):
        a = asarray(self.newpath(), [1, 2, 3])
        p = a.path / 'arraydescription.json'
        d = json.loads(p.read_text())
        d['darrversion'] = '0.5.5+3.gabc1234.dirty'
        p.write_text(json.dumps(d))
        np.testing.assert_array_equal(Array(a.path)[:], [1, 2, 3])


class RaggedAppendRollback(TempDirTestCase):
    """Finding 2: failed ragged appends left the array unreadable."""

    def test_iterappend_bad_subarray(self):
        ra = asraggedarray(self.newpath(), [[1, 2], [3]], dtype='int32')
        with self.assertRaises(AppendDataError):
            ra.iterappend([[4, 5], [[1, 2]]])
        ra2 = RaggedArray(ra.path)
        # the good subarray before the bad one is kept, as with Array
        self.assertEqual(len(ra2), 3)
        np.testing.assert_array_equal(ra2[2], [4, 5])
        descr = ra2.datadir.read_jsondict('arraydescription.json')
        self.assertEqual(descr['len'], 3)
        self.assertEqual(descr['size'], 5)

    def test_asraggedarray_index_overflow(self):
        p = self.newpath()
        with self.assertRaises(AppendDataError):
            asraggedarray(p, [np.zeros(200), np.zeros(100)],
                          indextype='uint8')
        ra = RaggedArray(p)
        self.assertEqual(len(ra), 1)
        self.assertEqual(ra.size, 200)

    def test_append_readonly(self):
        ra = asraggedarray(self.newpath(), [[1, 2]], accessmode='r')
        self.assertRaises(OSError, ra.append, [3])
        self.assertEqual(len(RaggedArray(ra.path)), 1)


class RaggedTruncate(TempDirTestCase):
    """Finding 3: truncation with trailing empty subarrays half-finished."""

    def test_trailing_empty_subarray(self):
        ra = asraggedarray(self.newpath(), [[1, 2], []], dtype='int32')
        truncate_raggedarray(ra, 1)
        ra2 = RaggedArray(ra.path)
        self.assertEqual(len(ra2), 1)
        self.assertEqual(
            ra2.datadir.read_jsondict('arraydescription.json')['len'], 1)
        np.testing.assert_array_equal(ra2[0], [1, 2])

    def test_truncate_to_zero_with_empty_subarrays(self):
        ra = asraggedarray(self.newpath(), [[], []], dtype='int32')
        truncate_raggedarray(ra, 0)
        self.assertEqual(len(RaggedArray(ra.path)), 0)


class ArrayAppendInterrupt(TempDirTestCase):
    """Finding 4: KeyboardInterrupt during iterappend corrupted the array."""

    def test_keyboardinterrupt(self):
        a = asarray(self.newpath(), np.arange(3), accessmode='r+')

        def gen():
            yield [3, 4]
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            a.iterappend(gen())
        np.testing.assert_array_equal(Array(a.path)[:], [0, 1, 2, 3, 4])

    def test_appenddataerror_chains_cause(self):
        a = asarray(self.newpath(), np.arange(3), accessmode='r+')
        with self.assertRaises(AppendDataError) as cm:
            a.iterappend([[3], [[1, 2]]])
        self.assertIsInstance(cm.exception.__cause__, TypeError)


class CopyDtype(TempDirTestCase):
    """Finding 5: dtype was ignored when the source is a darr Array."""

    def test_copy_dtype(self):
        a = asarray(self.newpath(), np.arange(4, dtype='int32'))
        self.assertEqual(a.copy(self.newpath(), dtype='float64').dtype,
                         np.float64)

    def test_asarray_from_array_dtype(self):
        a = asarray(self.newpath(), np.arange(4, dtype='int32'))
        self.assertEqual(asarray(self.newpath(), a, dtype='float32').dtype,
                         np.float32)


class AppendWhileOpen(TempDirTestCase):
    """Finding 6: appending inside open_array left a stale memory map."""

    def test_array(self):
        a = asarray(self.newpath(), np.arange(10), accessmode='r+')
        with a.open_array():
            a.append([10, 11])
            np.testing.assert_array_equal(a[:], np.arange(12))
        np.testing.assert_array_equal(a[:], np.arange(12))

    def test_ragged_readme_after_append(self):
        ra = asraggedarray(self.newpath(), [[1]] * 7, dtype='int32',
                           accessmode='r+')
        ra.append([1, 2, 3, 4])
        lines = ra.datadir.read_txt('README.txt').splitlines()
        self.assertIn('    7: (4, )', lines)


class CreateRaggedIndextype(TempDirTestCase):
    """Finding 7: create_raggedarray ignored indextype."""

    def test_indextype(self):
        ra = create_raggedarray(self.newpath(), indextype='int32')
        self.assertEqual(ra._indices.dtype, np.int32)


class MetadataPop(TempDirTestCase):
    """Finding 8: pop with a default and no metadata file raised."""

    def test_pop_default_nofile(self):
        a = asarray(self.newpath(), [1, 2], accessmode='r+')
        self.assertIsNone(a.metadata.pop('x', None))
        self.assertFalse((a.path / 'metadata.json').exists())

    def test_pop_missing_raises_keyerror(self):
        a = asarray(self.newpath(), [1, 2], accessmode='r+')
        self.assertRaises(KeyError, a.metadata.pop, 'x')


class DataDirProtection(TempDirTestCase):
    """Finding 9: protection was bypassed by Path names and too strict on
    binary reads."""

    def test_path_name_is_protected(self):
        a = asarray(self.newpath(), [1, 2])
        for name in (Path('README.txt'), './README.txt',
                     'sub/../README.txt'):
            self.assertRaises(OSError, a.datadir.write_txt, name, 'x',
                              overwrite=True)
        self.assertIn('Darr', (a.path / 'README.txt').read_text())

    def test_binary_read_allowed(self):
        a = asarray(self.newpath(), np.arange(2, dtype='int8'))
        with a.datadir.open_file('arrayvalues.bin', 'rb') as f:
            self.assertEqual(len(f.read()), 2)

    def test_binary_write_refused(self):
        a = asarray(self.newpath(), [1, 2])
        for mode in ('rb+', 'r+', 'ab', 'w', 'x'):
            with self.assertRaises(OSError):
                with a.datadir.open_file('arrayvalues.bin', mode):
                    pass


class RaggedChecksums(TempDirTestCase):
    """Finding 10: sha256 failed on directories with subdirectories."""

    def test_sha256(self):
        ra = asraggedarray(self.newpath(), [[1, 2], [3]], dtype='int32')
        checksums = ra.datadir.sha256
        self.assertIn(str(ra.path / 'values' / 'arrayvalues.bin'), checksums)
        self.assertTrue(all(len(v) == 64 for v in checksums.values()))


class CorruptDescription(TempDirTestCase):
    """Finding 11: a corrupt json file gave an unrelated TypeError."""

    def test_corrupt_json(self):
        a = asarray(self.newpath(), [1, 2])
        (a.path / 'arraydescription.json').write_text('{bad json')
        with self.assertRaises(json.JSONDecodeError) as cm:
            Array(a.path)
        self.assertTrue(any('arraydescription.json' in n
                            for n in cm.exception.__notes__))


class EmptyReadonly(TempDirTestCase):
    """Finding 13: an empty array opened read-only counted as writeable."""

    def test_check_arraywriteable(self):
        p = self.newpath()
        create_array(p, shape=(0,))
        a = Array(p, accessmode='r')
        self.assertRaises(OSError, a.check_arraywriteable)

    def test_delete_readonly_empty(self):
        p = self.newpath()
        create_array(p, shape=(0,))
        self.assertRaises(OSError, delete_array, Array(p, accessmode='r'))
        self.assertTrue(p.exists())

    def test_empty_readwrite_still_appendable(self):
        p = self.newpath()
        a = create_array(p, shape=(0,), dtype='int64', accessmode='r+')
        a.append([1, 2])
        a.iterappend([])
        np.testing.assert_array_equal(a[:], [1, 2])


class ReadCode(TempDirTestCase):
    """Findings 15-19: errors in generated reading code."""

    def test_matlab_complex_3d(self):
        a = asarray(self.newpath(), np.zeros((2, 2, 2), dtype='complex128'))
        code = a.readcode('matlab')
        self.assertIn("'*float64', 8, 'ieee-le')", code)
        self.assertNotIn("'8, ieee-le'", code)

    def test_mathematica_ragged_no_stray_colon(self):
        ra = asraggedarray(self.newpath(), [[1, 2], [3]], dtype='int32')
        self.assertNotIn('*):', ra.readcode('mathematica'))

    def test_maple_ragged_assignment(self):
        ra = asraggedarray(self.newpath(), [[1, 2], [3]], dtype='int32')
        self.assertIn('sa := getsubarray(2);', ra.readcode('maple'))

    def test_darr_ragged_index(self):
        for n, k in ((1, 0), (2, 1), (4, 2)):
            ra = asraggedarray(self.newpath(), [[1]] * n, dtype='int32')
            code = ra.readcode('darr')
            self.assertIn(f'sa = a[{k}]', code)

    def test_python_uses_filepath(self):
        a = asarray(self.newpath(), np.arange(3, dtype='int32'))
        code = a.readcode('python', basepath='some/dir')
        self.assertIn("open('some/dir/arrayvalues.bin', 'rb')", code)


if __name__ == '__main__':
    unittest.main()
