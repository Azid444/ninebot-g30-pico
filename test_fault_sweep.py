"""Simulate power loss at every application page during update and recovery."""
import contextlib
import io
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import workflow


class LostPower(OSError):
    pass


class Controller:
    def __init__(self, contents):
        self.memory = bytearray(contents)

    def read_memory_block8(self, address, size):
        offset = address - workflow.BASE
        return self.memory[offset:offset + size]


class InterruptibleFlash:
    def __init__(self, target, stop_on=None, programmed=None):
        self.target = target
        self.stop_on = stop_on
        self.programmed = programmed
        self.calls = 0

    def check_ready(self):
        pass

    def write_page(self, address, data):
        offset = address - workflow.BASE
        page = workflow.PAGE
        if offset not in range(workflow.START, workflow.END, page) or len(data) != page:
            raise AssertionError('Write escaped the application page range')
        self.calls += 1
        memory = self.target.memory
        memory[offset:offset + page] = bytes([0xff]) * page
        if self.calls == self.stop_on:
            # A disconnect can leave a blank page, a partially programmed page,
            # or a fully programmed page whose completion never reached the host.
            memory[offset:offset + self.programmed] = data[:self.programmed]
            raise LostPower()
        memory[offset:offset + page] = data


class PowerLossSweep(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.uid = '00112233445566778899aabb'
        fixture = os.getenv('G30_TEST_IMAGE')
        if fixture:
            self.firmware = Path(fixture).read_bytes()
            self.assertEqual(workflow.sha(self.firmware), workflow.DIGEST)
        else:
            self.firmware = bytes([0x57]) * workflow.IMAGE_LEN
            self.enterContext(patch.object(workflow, 'DIGEST', workflow.sha(self.firmware)))
        prior = bytearray(range(256)) * (workflow.SIZE // 256)
        for offset in (0, workflow.START):
            struct.pack_into('<II', prior, offset, 0x20001500, workflow.BASE + offset + 0x151)
        self.original = bytes(prior)
        self.pages = len(range(workflow.START, workflow.END, workflow.PAGE))

    def sweep(self, during_restore):
        for ordinal in range(1, self.pages + 1):
            for programmed in (0, workflow.PAGE // 2, workflow.PAGE):
                with self.subTest(page=ordinal, programmed_bytes=programmed, restore=during_restore):
                    target = Controller(self.original)
                    folder = self.root / f'{ordinal}-{programmed}'
                    workflow.prepare(folder, target, self.uid)
                    payload = self.firmware
                    if during_restore:
                        complete = InterruptibleFlash(target)
                        workflow.program(target, complete, folder, self.uid, self.firmware)
                        self.assertEqual(complete.calls, self.pages)
                        payload = None
                    interrupted = InterruptibleFlash(target, ordinal, programmed)
                    with self.assertRaises(LostPower):
                        workflow.program(target, interrupted, folder, self.uid, payload)
                    self.assertEqual(interrupted.calls, ordinal)
                    state = json.loads((folder / 'job.json').read_text())
                    self.assertEqual(state['status'], 'pending')
                    self.assertEqual((folder / 'flash.bin').read_bytes(), self.original)
                    self.assertEqual(target.memory[:workflow.START], self.original[:workflow.START])
                    self.assertEqual(target.memory[workflow.END:], self.original[workflow.END:])
                    workflow.program(target, InterruptibleFlash(target), folder, self.uid)
                    self.assertEqual(target.memory, self.original)
                    self.assertEqual(json.loads((folder / 'job.json').read_text())['status'], 'restored')

    def test_power_loss_during_install(self):
        self.sweep(during_restore=False)

    def test_power_loss_during_restore(self):
        self.sweep(during_restore=True)
