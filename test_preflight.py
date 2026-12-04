import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pyocd.probe.pydapaccess import DAPAccess
from pyocd.probe.debug_probe import DebugProbe

import inspect_g30 as cli
import preflight
import workflow


class PCChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        flash = self.enterContext(patch('stm32_backend.build_flash_driver')).return_value
        flash.region.start = workflow.BASE + workflow.START
        flash.region.end = workflow.BASE + workflow.END - 1
        flash.region.blocksize = workflow.PAGE
        flash.is_erase_all_supported = False
        self.image = self.enterContext(patch('workflow.image', side_effect=OSError('network unavailable')))

    def test_strict_preflight_fails_when_offline_without_image(self):
        with self.assertRaises(OSError):
            preflight.check(self.root)

    def test_offline_recovery_requires_valid_backup(self):
        folder = self.root / 'backups' / 'unitA' / 'session'
        folder.mkdir(parents=True)
        raw = bytes(workflow.SIZE)
        (folder / 'flash.bin').write_bytes(raw)
        workflow.save_state(folder, 'unitA', workflow.sha(raw), 'installed')
        preflight.check(self.root, allow_recovery=True)
        self.assertIn('available. Select r', self.out.getvalue())
        (folder / 'flash.bin').write_bytes(b'damaged')
        with self.assertRaises(OSError):
            preflight.check(self.root, allow_recovery=True)

    def test_driver_mismatch(self):
        with patch('stm32_backend.build_flash_driver') as wrong, self.assertRaisesRegex(RuntimeError, 'layout'):
            wrong.return_value.region.start = 0x8000000
            preflight.check(self.root)
        self.image.assert_not_called()


class ProbeSelection(unittest.TestCase):
    def test_wrong_usb_identity_and_delayed_enumeration(self):
        unrelated = Mock(vidpid=(0x0483, 0x1234))
        pico = Mock(vidpid=(0x2e8a, 0x000c))
        with patch.object(DAPAccess, 'get_connected_devices', side_effect=[[unrelated], [unrelated, pico]]), \
                patch('inspect_g30.time.sleep'), patch('pyocd.probe.cmsis_dap_probe.CMSISDAPProbe') as probe:
            self.assertIs(cli.pico_probe(), probe.return_value)
            probe.assert_called_once_with(pico)

    def test_no_matching_or_multiple_probes(self):
        pico = Mock(vidpid=(0x2e8a, 0x000c))
        for links in ([], [pico, pico]):
            with self.subTest(count=len(links)), patch.object(DAPAccess, 'get_connected_devices', return_value=links), \
                    patch('inspect_g30.time.monotonic', side_effect=[0, 9]), self.assertRaises(IOError):
                cli.pico_probe()

    def test_probe_only_skips_target_initialization(self):
        probe = Mock(supported_wire_protocols=[DebugProbe.Protocol.SWD])
        with patch.object(cli, 'pico_probe', return_value=probe), patch('pyocd.core.session.Session') as session, \
                contextlib.redirect_stdout(io.StringIO()), patch.object(cli, 'run') as run:
            cli.main(probe_only=True)
            session.return_value.__enter__.return_value.open.assert_called_once_with(init_board=False)
            run.assert_not_called()
