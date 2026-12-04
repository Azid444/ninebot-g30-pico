"""Stock Gen 1 G30 application update and same-controller recovery."""
import hashlib
import json
import os
import struct
import tempfile
import urllib.request
from pathlib import Path

BASE = 0x08000000
SIZE = 128 * 1024
PAGE = 1024
START = 0x1000
IMAGE_LEN = 31212
END = START + ((IMAGE_LEN + PAGE - 1) // PAGE) * PAGE
DIGEST = '27f40c815b853dec7c6223713722cef970bad1c2cba62fbbd2f574e680c1d3f2'
URL = ('https://raw.githubusercontent.com/scooterhacking/firmware/'
       'af0ce271a5b83900d836de3b70fce8440c737b9d/max/DRV/1.6.3.bin')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def store(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def image(folder):
    path = folder / 'DRV-1.6.3.bin'
    if path.is_file():
        data = path.read_bytes()
    else:
        print('Downloading stock DRV 1.6.3 from the pinned community archive.')
        with urllib.request.urlopen(URL, timeout=30) as response:
            data = response.read(IMAGE_LEN + 1)
    if len(data) != IMAGE_LEN or sha(data) != DIGEST:
        raise ValueError(f'Wrong firmware digest or size. Remove {path} and retry.')
    if not path.exists():
        store(path, data)
    return data


def read_flash(target):
    result = bytearray()
    for offset in range(0, SIZE, PAGE):
        block = target.read_memory_block8(BASE + offset, PAGE)
        if len(block) != PAGE:
            raise IOError(f'Short read at {BASE + offset:#x}')
        result.extend(block)
    return bytes(result)


def save_state(folder, uid, digest, status):
    store(folder / 'job.json', json.dumps(dict(uid=uid, sha256=digest, status=status),
                                          indent=2).encode())


def prepare(folder, target, uid):
    folder.mkdir(parents=True, exist_ok=False)
    original = read_flash(target)
    if original != read_flash(target):
        raise IOError('Two full flash reads differ. Check power and SWD wiring.')
    for offset, limit in ((0, START), (START, 0x10000)):
        stack, reset = struct.unpack_from('<II', original, offset)
        if not (0x20000000 < stack <= 0x20005000 and stack % 4 == 0 and
                BASE + offset < reset < BASE + limit and reset & 1):
            raise ValueError(f'Unrecognized boot or application vector at {BASE + offset:#x}.')
    store(folder / 'flash.bin', original)
    digest = sha(original)
    if sha((folder / 'flash.bin').read_bytes()) != digest:
        raise IOError('Backup file verification failed.')
    save_state(folder, uid, digest, 'backup')
    print(f'Verified 128 KiB backup: {folder}')
    return original


def load_backup(folder, uid):
    state = json.loads((folder / 'job.json').read_text())
    original = (folder / 'flash.bin').read_bytes()
    if state['uid'] != uid or len(original) != SIZE or sha(original) != state['sha256']:
        raise ValueError('Backup identity, length or checksum mismatch.')
    return original


def program(target, backend, folder, uid, firmware=None):
    original = load_backup(folder, uid)
    backend.check_ready()
    live = read_flash(target)
    if firmware is None:
        # The ESC may update its own settings after a successful boot. Restoration
        # writes application pages only. Verify against the current settings.
        if live[:START] != original[:START] or live[END:0x10000] != original[END:0x10000]:
            raise ValueError('Bootloader or adjacent application data changed since backup.')
        wanted = live[:START] + original[START:END] + live[END:]
        done = 'restored'
    else:
        if sha(firmware) != DIGEST or len(firmware) != IMAGE_LEN:
            raise ValueError('Unsupported firmware.')
        if live != original:
            raise ValueError('Controller contents changed since backup.')
        wanted = live[:START] + firmware + live[START + len(firmware):]
        done = 'installed'
    changed = [i for i in range(START, END, PAGE) if live[i:i+PAGE] != wanted[i:i+PAGE]]
    # Write the vector table last. Never run the target mid-update.
    changed.sort(key=lambda i: i == START)
    digest = sha(original)
    save_state(folder, uid, digest, 'pending')
    for count, offset in enumerate(changed, 1):
        print(f'Programming page {count}/{len(changed)} at {BASE + offset:#010x}', flush=True)
        backend.write_page(BASE + offset, wanted[offset:offset + PAGE])
    if read_flash(target) != wanted:
        raise IOError('Full flash verification failed. Keep the controller isolated and run recovery.')
    save_state(folder, uid, digest, done)
    print(f'{done.capitalize()}. Verified all {SIZE} bytes. Power down the bench before disconnecting.')
