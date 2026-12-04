"""Optional integration test. Run from the project root with python -m tests.emulate."""
import contextlib
import json
import os
import struct
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_MEM_WRITE, UC_HOOK_INTR
from unicorn import arm_const as regs
from pyocd.core.target import Target
import stm32_backend as b
import inspect_g30 as cli
import workflow as w


class MockFPEC:
    """Cortex-M3 emulator with a simplified flash peripheral and SWD target interface."""
    def __init__(self):
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        self.uc.mem_map(b.FLASH_BASE, 131072)
        self.uc.mem_map(0x20000000, 20480)
        self.uc.mem_map(0x40000000, 0x30000)
        self.uc.mem_map(0xe0042000, 0x1000)
        self.uc.mem_map(0xe000e000, 0x1000)
        self.uc.mem_map(0x1ffff000, 0x1000)
        self.uc.mem_write(b.FLASH_BASE, bytes(range(256))*512)
        self.session = SimpleNamespace(options={'flash.timeout.init': 10,'flash.timeout.erase_sector': 10,'flash.timeout.program': 10})
        self.write32(0xe0042000, 0x20030410)
        self.write32(0xe000ed00, 0x410fc231)
        self.write32(0x1ffff7e0, 128)
        self.write32(b.FLASH_CR, b.LOCK)
        self.write32(b.FLASH_OBR, 4)
        self.write32(b.FLASH_WRPR, 0xffffffff)
        self.write32(0x40021000, 3)
        self.uc.hook_add(UC_HOOK_MEM_WRITE,self.store)
        self.uc.hook_add(UC_HOOK_INTR,self.trap)
        self.erases = []
        self.key_stage = 0
        self.reset = 0
        self.state = Target.State.HALTED

    def trap(self, uc, n, data):
        assert n == 7
        self.state = Target.State.HALTED
        uc.emu_stop()

    def store(self, uc, typ, addr, size, val, data):
        if b.FLASH_BASE <= addr < b.FLASH_BASE+0x20000:
            assert self.read32(b.FLASH_CR) & 0x81 == 1
            assert size == 2 and addr in range(b.APP_START,b.APP_END)
        if addr == b.FLASH_CR:
            assert not val & (1<<2 | 1<<4 | 1<<5 | 1<<8)
            if val & (1<<6) and val & 2:
                address = self.read32(b.FLASH_CR + 4)
                assert self.read32(b.FLASH_CR) & 0x80 == 0
                assert address%1024 == 0 and address in range(b.APP_START,b.APP_END)
                self.erases.append(address)
                uc.mem_write(address,b'\xff'*1024)
        if addr == b.FLASH_CR-12:
            if val == 0x45670123: self.key_stage = 1
            if val == 0xcdef89ab and self.key_stage == 1:
                self.write32(b.FLASH_CR,self.read32(b.FLASH_CR)&~0x80)
                self.key_stage = 0
        assert addr != b.FLASH_CR - 8 and not 0x1ffff800 <= addr < 0x1ffff810

    def write32(self, addr, val): self.uc.mem_write(addr,struct.pack('<I',val))
    def read32(self, addr):
        # STRT auto-clears in the physical flash controller, emulate on reads.
        val = int.from_bytes(self.uc.mem_read(addr,4),'little')
        return val & ~0x40 if addr == b.FLASH_CR else val
    def read16(self, addr): return self.read32(addr)&0xffff
    def flush(self): pass
    def halt(self): self.state=Target.State.HALTED
    def get_state(self): return self.state
    def is_halted(self): return self.state == Target.State.HALTED
    def reset_and_halt(self, reset_type):
        assert reset_type == Target.ResetType.SW_SYSRESETREQ
        self.reset += 1
        self.halt()
    def write_memory_block32(self, addr, data): self.uc.mem_write(addr,struct.pack('<'+'I'*len(data),*data))
    def write_memory_block8(self, addr, data): self.uc.mem_write(addr,bytes(data))
    def read_memory_block8(self, addr, size): return list(self.uc.mem_read(addr,size))
    def read_core_register(self, name): return self.uc.reg_read(getattr(regs,'UC_ARM_REG_'+name.upper()))
    def write_core_registers_raw(self,names,values):
        for name,value in zip(names,values): self.uc.reg_write(getattr(regs,'UC_ARM_REG_'+name.upper()),value)
    def resume(self):
        self.state = Target.State.RUNNING
        self.uc.emu_start(self.read_core_register('pc')|1,0,timeout=1000000,count=100000)



def main():
    board = MockFPEC()
    board.uc.mem_write(0x1ffff7e8, bytes(range(12)))
    fixture = os.getenv('G30_TEST_REFERENCE')
    if fixture:
        initial = Path(fixture).read_bytes()
        if len(initial) != w.SIZE or w.sha(initial) != '9235b466a2f7449b8184560dbef9012d7c12b099e4076100a223ef68d204bb68':
            raise ValueError('Expected the archived G30 esc126_fulldump.bin reference fixture.')
        board.uc.mem_write(b.FLASH_BASE, initial)
        fingerprint = contextlib.nullcontext()
    else:
        board.uc.mem_write(b.FLASH_BASE, struct.pack('<II', 0x20001000, b.FLASH_BASE + 0x101))
        board.uc.mem_write(b.APP_START, struct.pack('<II', 0x20002bc8, b.APP_START + 0x101))
        initial = bytes(board.read_memory_block8(b.FLASH_BASE, w.SIZE))
        fingerprint = patch.object(cli, 'BOOT_HASH', w.sha(initial[:3104]))
    image = w.image(Path(__file__).resolve().parents[1])
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        jobs = root / 'backups'
        (root / 'DRV-1.6.3.bin').write_bytes(image)
        with patch.object(cli, 'ROOT', root), fingerprint:
            with patch('builtins.input', side_effect=['d', 'STM32F103CBT6', '9TEST123', 'CANCEL']):
                cli.run(board, jobs)
            assert not board.erases
            with patch('builtins.input', side_effect=['d', 'STM32F103CBT6', '9TEST123', 'FLASH']):
                cli.run(board, jobs)
            expected = initial[:w.START] + image + initial[w.START + len(image):]
            assert bytes(board.read_memory_block8(b.FLASH_BASE, w.SIZE)) == expected
            with patch('builtins.input', side_effect=['r', 'STM32F103CBT6', 'RESTORE']):
                cli.run(board, jobs)
            assert 'restored' in [json.loads(p.read_text())['status'] for p in jobs.glob('*/*/job.json')]
            assert bytes(board.read_memory_block8(b.FLASH_BASE, w.SIZE)) == initial
    print('Verified cancellation, installation and restoration with the real Keil flash algorithm.')


if __name__ == '__main__':
    main()
