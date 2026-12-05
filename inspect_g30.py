"""Windows entry point for the Pico G30 bench programmer."""
import argparse
import contextlib
import json
import logging
import sys
import tempfile
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import workflow

ROOT = Path(__file__).resolve().parent
BOOT_HASH = 'f7496ece765709a0dc94071f8c4b4969f3b8c3595a6b41a48f3476019e251d16'


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


def jobs(directory, uid):
    result = []
    for path in sorted((directory / uid).glob('*/job.json'), reverse=True):
        state = json.loads(path.read_text())
        if state['uid'] != uid:
            raise ValueError(f'Unexpected controller ID in {path}')
        if state['status'] in ('pending', 'installed'):
            result.append((path.parent, state['status']))
        elif state['status'] not in ('backup', 'restored'):
            raise ValueError(f'Unrecognized recovery state in {path}')
    return result


def identify(target):
    cpuid = target.read32(0xE000ED00)
    part = (cpuid >> 4) & 0xfff
    core = {0xc20: 'Cortex-M0', 0xc23: 'Cortex-M3', 0xc24: 'Cortex-M4',
            0xc27: 'Cortex-M7', 0xc60: 'Cortex-M0+'}.get(part, 'unrecognized core')
    print(f'Connected. CPU ID {cpuid:#010x} ({core})')
    if cpuid >> 24 == 0x41 and part == 0xc24:
        product = target.read32(0xE0042000)
        print(f'Cortex-M4 debug product ID: {product:#010x}')
        if product == 0x700301c5:
            project = target.read8(0x1ffff7f3)
            size = target.read16(0x1ffff7e0)
            if project == 5 and size == 128:
                revision = (target.read8(0x1ffff7f1) >> 4) & 7
                label = {1: 'B', 2: 'C', 3: 'D'}.get(revision, f'code {revision}')
                raise ValueError(f'AT32F415CB-family, silicon revision {label}, 128 KiB. '
                                 'DRV 1.6.3 image is STM32-only.')
    if cpuid >> 24 != 0x41 or part != 0xc23:
        raise ValueError('Unsupported processor for this image. Only the Gen 1 Cortex-M3 profile can proceed.')
    ident = target.read32(0xE0042000)
    print(f'Device {ident & 0xfff:#05x}, silicon revision {ident >> 16:#06x}')
    if ident & 0xfff != 0x410:
        raise ValueError('Unsupported device family. Expected STM32F1 medium-density ID 0x410.')
    size = target.read16(0x1ffff7e0)
    print(f'Factory flash size: {size} KiB')
    if size != 128:
        raise ValueError('Unsupported flash geometry. This profile requires 128 KiB.')
    if target.read32(0x4002201C) & 3:
        raise ValueError('Flash read protection or option-byte error. Cannot verify a backup.')
    uid = bytes(target.read_memory_block8(0x1ffff7e8, 12))
    if len(uid) != 12 or len(set(uid)) == 1:
        raise IOError('Unreadable controller unique ID.')
    print(f'STM32F103 medium-density candidate. Silicon UID: {uid.hex()}')
    return uid.hex()


def confirm_model(ask):
    print('Check the Global retail G30 Gen 1 single-capacitor v1.0 PCB against the README photo, stock motor and 36 V pack, '
          'and the ST logo and STM32F103CBT6 marking on the ESC. '
          'Exclude rental, G2, special edition, clone and modified hardware.')
    return ask('If all match, enter the full MCU marking: ').strip().upper() == 'STM32F103CBT6'


def legacy_motor(serial):
    serial = serial.strip().upper().removeprefix('ANC36350').strip()
    return serial.isascii() and serial.isalnum() and len(serial) >= 8 and serial.startswith(('9', '6Z'))


def run(target, directory, interaction=None):
    ask = input if interaction is None else interaction.ask
    uid = identify(target)
    # These reads give an eligibility report before any prompts, even if the
    # operator has not yet identified the motor or exposed the MCU marking.
    from stm32_backend import FLASH_WRPR, PROTECTION_MASK
    boot = bytes(target.read_memory_block8(workflow.BASE, 3104))
    boot_ok = workflow.sha(boot) == BOOT_HASH
    protected = target.read32(FLASH_WRPR) & PROTECTION_MASK != PROTECTION_MASK
    print('Bootloader fingerprint:', 'matched' if boot_ok else 'unrecognized')
    print('Application pages:', 'write protected' if protected else 'write protection clear')
    print('PCB revision and motor serial need a visual check. Neither scooter serial identifies the connected parts.')
    history = jobs(directory, uid)
    pending = [path for path, status in history if status == 'pending']
    if interaction is None:
        print('d = downgrade to 1.6.3, b = backup only, r = restore a previous session, Enter = exit')
        action = ask('Select: ').strip().lower()
    else:
        writable = boot_ok and not protected
        action = interaction.choose(downgrade=writable and not pending,
                                    restore=writable and bool(history))
    if action not in ('d', 'b', 'r'):
        return
    if action in ('d', 'r') and (not boot_ok or protected):
        raise ValueError('Controller is outside the writable profile. Inspect the detection report above.')
    if not confirm_model(ask):
        print('Hardware identification incomplete. Stopped.')
        return
    if pending and action == 'd':
        raise ValueError('An interrupted write is recorded. Run again and select r to recover.')
    if action == 'r':
        choices = pending or [path for path, _ in history]
        if not choices:
            raise ValueError('No matching write session saved for this controller.')
        for i, path in enumerate(choices, 1):
            print(f'{i}. {path.name} UTC')
        index = 1 if len(choices) == 1 else int(ask('Choose session number: '))
        if not 1 <= index <= len(choices):
            raise ValueError('Invalid session number.')
        folder = choices[index - 1]
        workflow.load_backup(folder, uid)
    if action == 'd':
        if not legacy_motor(ask('Motor serial from the original hub (see README): ')):
            raise ValueError('Motor outside the supported legacy retail 6Z / 9 families.')
        firmware = workflow.image(ROOT)
    # Freeze watchdog counters only during debug halts on this confirmed STM32.
    target.write32(0xE0042004, target.read32(0xE0042004) | 0x300)
    target.flush()
    target.halt()
    if not target.is_halted():
        raise IOError('Controller did not halt.')
    if action != 'r':
        folder = directory / uid / stamp()
        original = workflow.prepare(folder, target, uid, validate_vectors=action == 'd')
        if action == 'b':
            print('Backup complete. Power down the isolated controller.')
            return
        if workflow.sha(original[:3104]) != BOOT_HASH:
            raise ValueError('Bootloader fingerprint is outside the supported profile. Backup retained.')
        if original[workflow.START:workflow.START + len(firmware)] == firmware:
            print('The controller already contains this exact DRV 1.6.3 image. Power down the bench.')
            return
    from stm32_backend import STM32Backend
    backend = STM32Backend(target)
    backend.check_ready()
    word = 'RESTORE' if action == 'r' else 'FLASH'
    print(f'Controller {uid}; backup {folder}. Keep stable bench power throughout the write.')
    if ask(f'Type {word} to program the ESC application pages: ').strip() != word:
        print('Cancelled. Power down the isolated controller.')
        return
    if identify(target) != uid:
        raise IOError('Controller changed during confirmation.')
    workflow.program(target, backend, folder, uid, None if action == 'r' else firmware)


class Transcript:
    def __init__(self, console, log):
        self.console, self.log = console, log

    def write(self, data):
        self.log.write(data)
        self.log.flush()
        return self.console.write(data)

    def flush(self):
        self.console.flush()
        self.log.flush()


def pico_probe():
    from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe
    from pyocd.probe.pydapaccess import DAPAccess
    # Windows may report the composite parent before its WinUSB interface is ready.
    deadline = time.monotonic() + 8
    while True:
        links = [link for link in DAPAccess.get_connected_devices() if link.vidpid == (0x2e8a, 0x000c)]
        if links or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if len(links) != 1:
        raise IOError(f'Expected one Raspberry Pi CMSIS-DAP probe, found {len(links)}. '
                      'Check the data cable, Debugprobe setup and WinUSB driver.')
    return CMSISDAPProbe(links[0])


def main(probe_only=False, interaction=None):
    from pyocd.core.session import Session
    from pyocd.probe.debug_probe import DebugProbe
    probe = pico_probe()
    print(f'Probe: {probe.description}')
    with tempfile.TemporaryDirectory() as project:
        options = dict(target_override='cortex_m', connect_mode='attach', auto_unlock=False,
                       frequency=100000, resume_on_disconnect=False, no_config=True, project_dir=project)
        previous_dir = Path.cwd()
        try:
            with Session(probe, auto_open=False, options=options) as session:
                session.open(init_board=not probe_only)
                if probe_only:
                    if DebugProbe.Protocol.SWD not in probe.supported_wire_protocols:
                        raise IOError('Connected probe does not advertise SWD.')
                    print('Pico USB and CMSIS-DAP SWD capability verified. Controller connection is next.')
                else:
                    run(session.target, ROOT / 'backups', interaction)
        finally:
            os.chdir(previous_dir)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe-only', action='store_true', help='Check only the Pico USB transport')
    args = parser.parse_args()
    logs = ROOT / 'logs'
    logs.mkdir(exist_ok=True)
    log = logs / (stamp() + '.txt')
    print(f'Diagnostic log: {log}')
    with log.open('a', encoding='utf-8') as output, contextlib.redirect_stdout(Transcript(sys.stdout, output)):
        logging.basicConfig(stream=sys.stdout, level=logging.WARNING)
        try:
            main(args.probe_only)
        except (Exception, KeyboardInterrupt) as exc:
            print(f'Stopped: {type(exc).__name__}: {exc}')
            if args.probe_only:
                print('Check the Pico USB connection. Leave the controller disconnected for this check.')
                sys.exit(1)
            print('Power down the isolated bench before disconnecting. If writing had begun, '
                  'leave the motor disconnected and run again with r to restore the saved application.')
            sys.exit(1)
