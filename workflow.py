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
        if os.name == 'nt':
            # Request write-through on Windows as well as flushing file contents.
            import ctypes
            from ctypes import wintypes
            move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
            move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
            move.restype = wintypes.BOOL
            if not move(str(temp), str(path.resolve()), 0x1 | 0x8):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(temp, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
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


def save_state(folder, uid, digest, status, **details):
    state = dict(uid=uid, sha256=digest, status=status, **details)
    store(folder / 'job.json', json.dumps(state, indent=2).encode())


def prepare(folder, target, uid, *, validate_vectors=True):
    folder.mkdir(parents=True, exist_ok=False)
    original = read_flash(target)
    if original != read_flash(target):
        raise IOError('Two full flash reads differ. Check power and SWD wiring.')
    if validate_vectors:
        check_vectors(original)
    store(folder / 'flash.bin', original)
    digest = sha(original)
    if sha((folder / 'flash.bin').read_bytes()) != digest:
        raise IOError('Backup file verification failed.')
    save_state(folder, uid, digest, 'backup')
    print(f'Verified 128 KiB backup: {folder}')
    return original


def check_vectors(original):
    for offset, limit in ((0, START), (START, 0x10000)):
        stack, reset = struct.unpack_from('<II', original, offset)
        if not (0x20000000 < stack <= 0x20005000 and stack % 4 == 0 and
                BASE + offset < reset < BASE + limit and reset & 1):
            raise ValueError(f'Unrecognized boot or application vector at {BASE + offset:#x}.')


def load_backup(folder, uid, state=None):
    if state is None:
        state = json.loads((folder / 'job.json').read_text())
    original = (folder / 'flash.bin').read_bytes()
    if state['uid'] != uid or len(original) != SIZE or sha(original) != state['sha256']:
        raise ValueError('Backup identity, length or checksum mismatch.')
    return original


def other_pages_digest(content, offset):
    return sha(content[START:offset] + content[offset + PAGE:END])


def program(target, backend, folder, uid, firmware=None):
    state = json.loads((folder / 'job.json').read_text())
    original = load_backup(folder, uid, state)
    backend.check_ready()
    live = read_flash(target)
    if firmware is None:
        # The ESC may update its own settings after a successful boot. Restoration
        # writes application pages only. Verify against the current settings.
        if live[:START] != original[:START] or live[END:0x10000] != original[END:0x10000]:
            raise ValueError('Bootloader or adjacent application data changed since backup.')
        if state['status'] == 'installed':
            if (sha(live[START:START + IMAGE_LEN]) != DIGEST or
                    live[START + IMAGE_LEN:END] != original[START + IMAGE_LEN:END]):
                raise ValueError('Installed application changed since the recorded downgrade.')
        elif state['status'] == 'pending':
            # Older sessions lack page checkpoints. Their original UID, backup
            # digest, bootloader and adjacent data checks still apply.
            if 'active_page' in state or 'other_pages_sha256' in state:
                offset = state.get('active_page')
                if type(offset) is not int or offset not in range(START, END, PAGE):
                    raise ValueError('Invalid interrupted-write page in recovery record.')
                if other_pages_digest(live, offset) != state.get('other_pages_sha256'):
                    raise ValueError('Application changed outside the interrupted page.')
        else:
            raise ValueError('This backup has no recorded write to restore.')
        wanted = live[:START] + original[START:END] + live[END:]
        done = 'restored'
    else:
        if state['status'] != 'backup':
            raise ValueError('Downgrade requires a fresh verified backup.')
        check_vectors(original)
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
    current = bytearray(live)
    for count, offset in enumerate(changed, 1):
        # Persist the allowable damage boundary before erasing. If power or USB
        # fails here, this is the only page that may contain arbitrary bytes.
        save_state(folder, uid, digest, 'pending', active_page=offset,
                   other_pages_sha256=other_pages_digest(current, offset))
        print(f'Programming page {count}/{len(changed)} at {BASE + offset:#010x}', flush=True)
        page = wanted[offset:offset + PAGE]
        backend.write_page(BASE + offset, page)
        current[offset:offset + PAGE] = page
    if read_flash(target) != wanted:
        raise IOError('Full flash verification failed. Keep the controller isolated and run recovery.')
    save_state(folder, uid, digest, done)
    print(f'{done.capitalize()}. Verified all {SIZE} bytes. Power down the bench before disconnecting.')
