import contextlib
import hashlib
import io
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import inspect_g30
import workflow as w


class Bench:
    def __init__(self):
        self.memory = bytearray(range(256)) * 512
        for offset in (0, w.START):
            struct.pack_into('<II', self.memory, offset, 0x20001200, w.BASE + offset + 0x101)
        self.calls = []
        self.limit = None

    def read_memory_block8(self, address, count):
        i = address - w.BASE
        return bytes(self.memory[i:i+count])

    def write_page(self, address, data):
        i = address - w.BASE
        assert i in range(w.START, w.END, w.PAGE) and len(data) == w.PAGE
        self.calls.append(i)
        self.memory[i:i+w.PAGE] = b'\xff' * w.PAGE
        if len(self.calls) == self.limit:
            raise IOError('SWD disconnected after page erase')
        self.memory[i:i+w.PAGE] = data

    def check_ready(self):
        pass


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'unit' / 'session'
        self.bench = Bench()
        self.original = w.prepare(self.folder, self.bench, 'unit')
        if os.environ.get('G30_TEST_IMAGE'):
            self.fw = Path(os.environ['G30_TEST_IMAGE']).read_bytes()
            self.assertEqual(hashlib.sha256(self.fw).hexdigest(), w.DIGEST)
        else:
            self.fw = b'a' * w.IMAGE_LEN
            self.enterContext(patch.object(w, 'DIGEST', w.sha(self.fw)))

    def program(self, fw=None):
        w.program(self.bench, self.bench, self.folder, 'unit', fw)

    def test_round_trip(self):
        self.program(self.fw)
        expected = self.original[:w.START] + self.fw + self.original[w.START + w.IMAGE_LEN:]
        self.assertEqual(self.bench.memory, expected)
        self.assertEqual(self.bench.calls[-1], w.START)
        self.bench.memory[-4:] = b'live'
        self.program()
        self.assertEqual(self.bench.memory, self.original[:-4] + b'live')

    def test_interruption(self):
        self.bench.limit = 5
        with self.assertRaises(IOError):
            self.program(self.fw)
        self.assertEqual(inspect_g30.jobs(self.folder.parents[1], 'unit'), [(self.folder, 'pending')])
        self.program()
        self.assertEqual(self.bench.memory, self.original)

    def test_readback(self):
        with patch.object(self.bench, 'write_page'):
            with self.assertRaises(IOError):
                self.program(self.fw)
        self.assertEqual(inspect_g30.jobs(self.folder.parents[1], 'unit'), [(self.folder, 'pending')])

    def test_wrong_inputs(self):
        with self.assertRaises(ValueError):
            self.program(self.fw[:-1])
        self.bench.memory[0] ^= 1
        with self.assertRaises(ValueError):
            self.program(self.fw)
        with self.assertRaises(ValueError):
            self.program()
        with self.assertRaises(ValueError):
            w.load_backup(self.folder, 'other-unit')
        (self.folder / 'flash.bin').write_bytes(b'oops')
        with self.assertRaises(ValueError):
            self.program()
        self.assertEqual(self.bench.calls, [])

    def test_bad_backup(self):
        with patch.object(self.bench, 'read_memory_block8', return_value=b''):
            with self.assertRaises(IOError):
                w.prepare(self.folder.parent / 'short', self.bench, 'unit')
        with patch.object(w, 'read_flash', side_effect=[self.original, bytes(w.SIZE)]):
            with self.assertRaises(IOError):
                w.prepare(self.folder.parent / 'mismatch', self.bench, 'unit')
        self.assertFalse((self.folder.parent / 'mismatch' / 'job.json').exists())

    def test_recovery_can_itself_be_interrupted(self):
        self.program(self.fw)
        self.bench.limit = len(self.bench.calls) + 5
        with self.assertRaisesRegex(IOError, 'after page erase'):
            self.program()
        journal = json.loads((self.folder / 'job.json').read_text())
        self.assertEqual(journal['status'], 'pending')
        self.assertEqual(journal['active_page'], self.bench.calls[-1])
        self.assertEqual(journal['other_pages_sha256'],
                         w.other_pages_digest(self.bench.memory, self.bench.calls[-1]))
        self.program()
        self.assertEqual(self.bench.memory, self.original)

    def test_journal_failure_before_erase(self):
        with patch.object(w, 'store', side_effect=OSError('volume full')):
            with self.assertRaisesRegex(OSError, 'volume full'):
                self.program(self.fw)
        self.assertEqual(self.bench.calls, [])
        self.assertEqual(json.loads((self.folder / 'job.json').read_text())['status'], 'backup')

    def test_journal_failure_after_verified_page(self):
        store = w.store
        before_next_erase = 0

        def fail_second(path, contents):
            nonlocal before_next_erase
            before_next_erase += 1
            if before_next_erase == 2:
                raise OSError('volume full')
            store(path, contents)

        with patch.object(w, 'store', side_effect=fail_second), self.assertRaises(OSError):
            self.program(self.fw)
        self.assertEqual(len(self.bench.calls), 1)
        self.program()
        self.assertEqual(self.bench.memory, self.original)

    def test_unrelated_change_after_install(self):
        self.program(self.fw)
        count = len(self.bench.calls)
        for offset in (w.START + 256, w.END - 1):
            self.bench.memory[offset] ^= 1
            with self.assertRaisesRegex(ValueError, 'application changed'):
                self.program()
            self.bench.memory[offset] ^= 1
        self.assertEqual(len(self.bench.calls), count)

    def test_unrelated_change_after_interruption(self):
        self.bench.limit = 5
        with self.assertRaises(IOError):
            self.program(self.fw)
        count = len(self.bench.calls)
        self.bench.memory[w.START + 32] ^= 1
        with self.assertRaisesRegex(ValueError, 'outside the interrupted page'):
            self.program()
        self.assertEqual(len(self.bench.calls), count)

    def test_offline_legacy_pending_record(self):
        self.bench.limit = 3
        with self.assertRaises(IOError):
            self.program(self.fw)
        w.save_state(self.folder, 'unit', w.sha(self.original), 'pending')
        with patch.object(w, 'image', side_effect=AssertionError('attempted firmware fetch')):
            self.program()
        self.assertEqual(self.bench.memory, self.original)

    def test_read_only_salvage_and_invalid_application(self):
        self.bench.memory[w.START:w.START + 8] = bytes(8)
        path = self.folder.parent / 'salvage'
        w.prepare(path, self.bench, 'unit', validate_vectors=False)
        self.assertEqual((path / 'flash.bin').read_bytes(), self.bench.memory)
        with self.assertRaisesRegex(ValueError, 'vector'):
            w.program(self.bench, self.bench, path, 'unit', self.fw)
        self.assertEqual(self.bench.calls, [])

    def test_motor_filter(self):
        self.assertTrue(inspect_g30.legacy_motor('ANC363509Z12345678'))
        self.assertTrue(inspect_g30.legacy_motor('6Z12345678'))
        for value in ('', '9', '5Z12345678', 'PCAH12345678'):
            self.assertFalse(inspect_g30.legacy_motor(value))
