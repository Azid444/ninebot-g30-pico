"""Program confirmed STM32F103CB G30 application pages using Keil's exact-device FLM."""
import hashlib
import io
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

FLASH_BASE = 0x08000000
APP_START = FLASH_BASE + 0x1000
APP_END = FLASH_BASE + 0x8C00
PAGE = 0x400

# Arm Keil DFP 2.4.1, STM32F103CB device stanza, main flash algorithm.
PACK_URL = "https://www.keil.com/pack/Keil.STM32F1xx_DFP.2.4.1.pack"
PACK_SHA = "807ea15da5b172b916bbc47b2b87f1e621240ad208d38e82a417a2ef8191e9d1"
FLM_NAME = "Flash/STM32F10x_128.FLM"
FLM_SHA = "27642ba08e5dc56c7c90573f808ece013efabc68776cb8057ebafdfa60a59648"
CACHE = Path(__file__).parent / ".drivers" / "STM32F10x_128.FLM"

# ST programming manual PM0075, sections on main flash and protection.
FLASH_SR = 0x4002200C
FLASH_CR = 0x40022010
FLASH_OBR = 0x4002201C
FLASH_WRPR = 0x40022020
LOCK = 1 << 7
ERROR_OR_BUSY = 0x15
# Medium-density write protection covers four 1 KiB erase pages per bit.
PROTECTION_MASK = sum(1 << group for group in range(1, 9))


def _get_flm():
    if CACHE.exists():
        data = CACHE.read_bytes()
        if hashlib.sha256(data).hexdigest() == FLM_SHA:
            return data
    print("Downloading the STM32F103CB flash driver from Arm Keil (48 MiB)...", flush=True)
    with tempfile.TemporaryFile() as tmp, urlopen(PACK_URL, timeout=45) as response:
        digest = hashlib.sha256()
        while block := response.read(1024 * 1024):
            tmp.write(block)
            digest.update(block)
            if tmp.tell() > 64 * 1024 * 1024:
                raise IOError("Unexpected Keil pack size.")
        if digest.hexdigest() != PACK_SHA:
            raise IOError("Keil pack digest mismatch.")
        with zipfile.ZipFile(tmp) as archive:
            data = archive.read(FLM_NAME)
    if hashlib.sha256(data).hexdigest() != FLM_SHA:
        raise IOError("Keil flash driver digest mismatch.")
    CACHE.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=CACHE.parent, delete=False) as pending:
        temp_path = Path(pending.name)
    try:
        temp_path.write_bytes(data)
        temp_path.replace(CACHE)
    finally:
        temp_path.unlink(missing_ok=True)
    return data


def build_flash_driver(target):
    from pyocd.core.memory_map import FlashRegion, RamRegion
    from pyocd.flash.flash import Flash
    from pyocd.target.pack.flash_algo import PackFlashAlgo

    pack = PackFlashAlgo(io.BytesIO(_get_flm()))
    if (pack.flash_start, pack.flash_size, pack.page_size, pack.sector_sizes) != (
        FLASH_BASE, 128 * 1024, PAGE, [(0, PAGE)]
    ):
        raise IOError("Unexpected geometry in Keil flash driver.")
    algo = pack.get_pyocd_flash_algo(PAGE, RamRegion(start=0x20000000, length=20 * 1024))
    del algo["pc_eraseAll"]
    class CheckedFlash(Flash):
        def wait_for_completion(self, timeout=None):
            result = super().wait_for_completion(timeout)
            if result != self.TIMEOUT_ERROR and (
                target.read_core_register("pc") != self.flash_algo["load_address"]
                or target.read_core_register("ipsr") != 0
            ):
                raise IOError("Flash driver stopped outside its return breakpoint.")
            return result

    flash = CheckedFlash(target, algo)
    flash.region = FlashRegion(start=APP_START, length=APP_END - APP_START, blocksize=PAGE)
    return flash


class STM32Backend:
    def __init__(self, target):
        self.target = target
        self.flash = None
        self.prepared = False
        self.failed = False

    def check_ready(self):
        if self.failed:
            raise RuntimeError("The previous write failed. Reconnect and use recovery.")
        target = self.target
        if target.get_state().name != "HALTED":
            raise RuntimeError("The core must be halted before programming.")
        if ((target.read32(0xE000ED00) >> 4) & 0xFFF) != 0xC23:
            raise RuntimeError("Expected Cortex-M3.")
        if (target.read32(0xE0042000) & 0xFFF) != 0x410 or target.read16(0x1FFFF7E0) != 128:
            raise RuntimeError("Unsupported device identity or density.")
        if target.read32(FLASH_OBR) & 3:
            raise RuntimeError("Read protection or option-byte error is active.")
        if target.read32(FLASH_WRPR) & PROTECTION_MASK != PROTECTION_MASK:
            raise RuntimeError("An application page has write protection.")
        if target.read32(FLASH_SR) & ERROR_OR_BUSY:
            raise RuntimeError("Flash controller is busy or reports an error.")
        # Reject an in-progress application/option-byte flash operation.
        if target.read32(FLASH_CR) != LOCK:
            raise RuntimeError("Unexpected FLASH_CR state. Power-cycle the isolated board and retry.")
        if self.flash is None:
            self.flash = build_flash_driver(target)

    def write_page(self, address, data):
        if address % PAGE or not APP_START <= address < APP_END or len(data) != PAGE:
            raise ValueError("Programming requires one aligned application page.")
        data = bytes(data)
        self.check_ready()
        target = self.target
        if not self.prepared:
            # Start from thread mode on the reset HSI clock. The FLM sets zero
            # flash wait states and uses SRAM for its code, stack and buffers.
            from pyocd.core.target import Target
            target.reset_and_halt(Target.ResetType.SW_SYSRESETREQ)
            self.check_ready()
            if target.read32(0x40021000) & 3 != 3 or target.read32(0x40021004) & 0xF:
                raise RuntimeError("Reset did not select the internal HSI clock.")
            # Freeze the two watchdogs only while the debugger has halted the CPU.
            target.write32(0xE0042004, target.read32(0xE0042004) | 0x300)
            target.flush()
            self.prepared = True
        flash = self.flash
        try:
            flash.init(flash.Operation.ERASE, address, reset=False)
            flash.erase_sector(address)
            if target.read32(FLASH_SR) & ERROR_OR_BUSY:
                raise IOError(f"Flash erase failed at {address:#010x}.")
            if bytes(target.read_memory_block8(address, PAGE)) != b"\xff" * PAGE:
                raise IOError(f"Erase readback failed at {address:#010x}.")
            flash.init(flash.Operation.PROGRAM, address, reset=False)
            flash.program_page(address, data)
            flash.cleanup()
            if target.read32(FLASH_SR) & ERROR_OR_BUSY or target.read32(FLASH_CR) != LOCK:
                raise IOError(f"Flash controller error after programming {address:#010x}.")
            if bytes(target.read_memory_block8(address, PAGE)) != data:
                raise IOError(f"Page verification failed at {address:#010x}.")
        except BaseException:
            self.failed = True
            # Never run another loader routine after a failed transfer. If
            # communication survives, leave the core halted and FPEC locked.
            try:
                target.halt()
                if not target.read32(FLASH_SR) & 1:
                    target.write32(FLASH_CR, LOCK)
                    target.flush()
            except Exception:
                pass
            raise
