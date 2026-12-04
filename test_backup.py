import contextlib
import hashlib
import io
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

    def test_motor_filter(self):
        self.assertTrue(inspect_g30.legacy_motor('ANC363509Z12345678'))
        self.assertTrue(inspect_g30.legacy_motor('6Z12345678'))
        for value in ('', '9', '5Z12345678', 'PCAH12345678'):
            self.assertFalse(inspect_g30.legacy_motor(value))
