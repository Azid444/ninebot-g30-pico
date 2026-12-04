import unittest
from enum import Enum
from unittest.mock import Mock, patch

import stm32_backend as backend


class Operation(Enum):
    ERASE = 1
    PROGRAM = 2


class PageTests(unittest.TestCase):
    def setUp(self):
        self.target = Mock()
        self.target.get_state.return_value.name = "HALTED"
        self.regs = {
            0xE000ED00: 0x410FC231, 0xE0042000: 0x20030410,
            backend.FLASH_OBR: 4, backend.FLASH_WRPR: 0xFFFFFFFF,
            backend.FLASH_CR: backend.LOCK, backend.FLASH_SR: 0,
        }
        self.target.read32.side_effect = self.regs.__getitem__
        self.target.read16.return_value = 128
        self.driver = backend.STM32Backend(self.target)
        self.flash = Mock(Operation=Operation)
        self.driver.flash = self.flash
        # Focus tests on the page/protection contract. Loader bring-up is
        # checked separately using the real pyOCD driver and a CPU emulator.
        self.driver.prepared = True
        self.data = bytes(range(256)) * 4

    def test_exact_last_page(self):
        address = backend.APP_END - 1024
        self.target.read_memory_block8.side_effect = [b"\xff" * 1024, self.data]
        self.driver.write_page(address, self.data)
        self.flash.erase_sector.assert_called_once_with(address)
        self.flash.program_page.assert_called_once_with(address, self.data)
        self.flash.cleanup.assert_called_once()

    def test_invalid_ranges_and_length(self):
        for address, size in [(backend.APP_START - 1024, 1024), (backend.APP_END, 1024),
                              (backend.APP_START + 1, 1024), (backend.APP_START, 1023)]:
            with self.subTest(address=address, size=size), self.assertRaises(ValueError):
                self.driver.write_page(address, bytes(size))
        self.flash.init.assert_not_called()

    def test_last_group_protected_blocks_first_erase(self):
        self.regs[backend.FLASH_WRPR] &= ~(1 << 8)
        with self.assertRaisesRegex(RuntimeError, "write protection"):
            self.driver.write_page(backend.APP_START, self.data)
        self.flash.erase_sector.assert_not_called()

    def test_bad_device_state(self):
        for reg, value in [(0xE0042000, 0x414), (backend.FLASH_OBR, 2),
                           (backend.FLASH_SR, 1), (backend.FLASH_CR, 0)]:
            with patch.dict(self.regs, {reg: value}), self.assertRaises(RuntimeError):
                self.driver.check_ready()

    def test_erase_mismatch_prevents_programming(self):
        self.target.read_memory_block8.return_value = self.data
        with self.assertRaisesRegex(IOError, "Erase readback"):
            self.driver.write_page(backend.APP_START, self.data)
        self.flash.program_page.assert_not_called()
        self.target.halt.assert_called_once()

    def test_program_mismatch_halts_and_locks(self):
        self.target.read_memory_block8.return_value = b"\xff" * 1024
        with self.assertRaisesRegex(IOError, "verification"):
            self.driver.write_page(backend.APP_START, self.data)
        self.target.halt.assert_called_once()
        self.target.write32.assert_called_once_with(backend.FLASH_CR, backend.LOCK)
