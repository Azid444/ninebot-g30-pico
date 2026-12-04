"""Check the PC, fetch the pinned assets and validate the driver without connecting a probe."""
import argparse
import json
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import stm32_backend
import workflow


def recovery_available(root):
    for path in (root / 'backups').glob('*/*/job.json'):
        try:
            state = json.loads(path.read_text())
            if state['status'] in ('pending', 'installed'):
                workflow.load_backup(path.parent, path.parent.parent.name, state)
                return True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False


def check(root, allow_recovery=False):
    if version('pyocd') != '0.36.0':
        raise RuntimeError('Run run.cmd to install the tested pyOCD version.')
    if sys.platform == 'win32':
        import libusb_package
        if libusb_package.get_libusb1_backend() is None:
            raise RuntimeError('Cannot load the Windows libusb backend. Reinstall the project environment.')
    # Exercise the same durable file-replacement mechanism used during flashing.
    backups = root / 'backups'
    backups.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backups) as temp:
        path = Path(temp) / 'storage-check'
        workflow.store(path, b'first')
        workflow.store(path, b'second')
        if path.read_bytes() != b'second':
            raise IOError('Failed to replace a recovery record in the backup folder.')
    driver = stm32_backend.build_flash_driver(None)
    if (driver.region.start != workflow.BASE + workflow.START or
            driver.region.end + 1 != workflow.BASE + workflow.END or
            driver.region.blocksize != workflow.PAGE or driver.is_erase_all_supported):
        raise RuntimeError('The flash driver and application layout disagree.')
    try:
        workflow.image(root)
    except (OSError, ValueError) as exc:
        if not allow_recovery or not recovery_available(root):
            raise
        print(f'Downgrade image unavailable: {exc}')
        print('A verified backup and the flash driver are available. Select r to restore that controller.')
        return
    print('PC ready. Backup storage, flash algorithm and stock DRV 1.6.3 verified.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-recovery', action='store_true')
    args = parser.parse_args()
    try:
        check(Path(__file__).resolve().parent, args.allow_recovery)
    except Exception as exc:
        print(f'PC check failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        sys.exit(1)
