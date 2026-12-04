import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import inspect_g30 as cli
import workflow


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.t = Mock()
        self.words = {0xe000ed00: 0x410fc231, 0xe0042000: 0x20030410,
                      0x4002201c: 4, 0x40022020: 0xffffffff}
        self.t.read32.side_effect = self.words.__getitem__
        self.t.read16.return_value = 128
        self.boot = bytes(range(100)) * 31 + b'ABCD'
        self.uid = bytes(range(12))
        self.t.read_memory_block8.side_effect = self.read
        self.enterContext(patch.object(cli, 'BOOT_HASH', workflow.sha(self.boot)))

    def read(self, address, size):
        return {0x1ffff7e8: self.uid, workflow.BASE: self.boot}[address][:size]

    def check_stop(self, inputs, message):
        with patch('builtins.input', side_effect=inputs), self.assertRaisesRegex(ValueError, message):
            cli.run(self.t, self.root)
        self.t.halt.assert_not_called()
        self.t.write32.assert_not_called()

    def test_stm32_identification(self):
        self.assertEqual(cli.identify(self.t), self.uid.hex())

    def test_at32_identification(self):
        self.words.update({0xe000ed00: 0x410fc241, 0xe0042000: 0x700301c5})
        self.t.read8.side_effect = {0x1ffff7f3: 5, 0x1ffff7f1: 0x20}.__getitem__
        self.check_stop([], 'AT32F415CB-family, silicon revision C')

    def test_shared_pid_other_family(self):
        self.words.update({0xe000ed00: 0x410fc241, 0xe0042000: 0x700301c5})
        self.t.read8.return_value = 4
        self.check_stop([], 'Unsupported processor')

    def test_unknown_family(self):
        self.words[0xe0042000] = 0
        self.check_stop([], 'Unsupported device')

    def test_wrong_density(self):
        self.t.read16.return_value = 64
        self.check_stop([], 'geometry')

    def test_read_protection(self):
        self.words[0x4002201c] |= 2
        self.check_stop([], 'read protection')

    def test_write_protection(self):
        self.words[0x40022020] = 0
        self.check_stop(['d'], 'writable profile')

    def test_unknown_bootloader(self):
        self.boot = b'x' * 3104
        self.check_stop(['d'], 'writable profile')

    def test_motor_unknown_or_incompatible(self):
        for motor in ('', 'PCAH123456'):
            self.check_stop(['d', 'STM32F103CBT6', motor], 'Motor outside')

    def test_inspect_exit(self):
        with patch('builtins.input', return_value=''):
            cli.run(self.t, self.root)
        self.t.halt.assert_not_called()
        self.t.write32.assert_not_called()
