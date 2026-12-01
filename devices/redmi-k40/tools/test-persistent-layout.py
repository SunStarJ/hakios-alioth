#!/usr/bin/env python3
"""Offline safety checks for the actual dual-boot GPT planner."""
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import unittest
import uuid
import zlib

spec = importlib.util.spec_from_file_location('layout', Path(__file__).with_name('persistent-layout.py'))
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)
BS = 4096


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.blocks = 32 * 2**30 // BS
        self.disk = 1024 + self.blocks + 5
        self.last = self.disk - 6
        self.user_uuid = uuid.uuid4()
        table = bytearray(128 * 128)
        for index, name, first, last, unique in [(0, 'metadata', 64, 127, uuid.uuid4()),
                                                (1, 'userdata', 1024, self.last, self.user_uuid)]:
            at = index * 128
            table[at:at + 16] = uuid.uuid4().bytes_le
            table[at + 16:at + 32] = unique.bytes_le
            struct.pack_into('<QQQ', table, at + 32, first, last, 0x1234)
            table[at + 56:at + 56 + len(name) * 2] = name.encode('utf-16le')
        self.table = bytes(table)
        head, tail = bytearray(8 * BS), bytearray(8 * BS)
        for blob, base, my, other, elba in [(head, 0, 1, self.disk-1, 2),
                                           (tail, self.disk-8, self.disk-1, 1, self.disk-5)]:
            h = bytearray(BS); h[:8] = b'EFI PART'
            struct.pack_into('<IIII', h, 8, 0x10000, 92, 0, 0)
            struct.pack_into('<QQQQ', h, 24, my, other, 34, self.last)
            h[56:72] = uuid.UUID(int=123).bytes_le
            struct.pack_into('<QIII', h, 72, elba, 128, 128, zlib.crc32(table))
            struct.pack_into('<I', h, 16, zlib.crc32(h[:92]))
            at = (my - base) * BS; blob[at:at + BS] = h
            at = (elba - base) * BS; blob[at:at + len(table)] = table
        (self.path / 'sda-gpt-head.bin').write_bytes(head)
        (self.path / 'sda-gpt-tail.bin').write_bytes(tail)
        sb = bytearray(1024); struct.pack_into('<I', sb, 0, 0xf2f52010)
        struct.pack_into('<II', sb, 16, 12, 9); struct.pack_into('<Q', sb, 36, self.blocks)
        self.segments = (self.blocks - 4096) // 512
        struct.pack_into('<I', sb, 68, self.segments); struct.pack_into('<I', sb, 92, 4096)
        raw = bytearray(8192); raw[1024:2048] = sb; raw[5120:6144] = sb
        (self.path / 'userdata-f2fs-super.bin').write_bytes(raw)
        (self.path / 'segment_info.txt').write_text(''.join(
            f'{i} ' + ' '.join('0|0' for _ in range(min(16, self.segments-i))) + '\n'
            for i in range(0, self.segments, 16)))
        self.facts = dict(device='alioth', slot='_a', data_fstype='f2fs', data_source='/dev/block/dm-47',
                          userdata_node='/dev/block/sda35', data_available_kib=str(30*1024**2),
                          partitions={'userdata': {'bytes': self.blocks*BS}},
                          gpt={'sda': {'blocks': self.disk}})
        self.save_facts()

    def save_facts(self):
        self.facts['sha256'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                for p in self.path.iterdir() if p.name != 'device.json'}
        (self.path / 'device.json').write_text(json.dumps(self.facts))

    def test_preserves_android_and_both_valid_gpts(self):
        info, head, tail = layout.plan(self.path, 16, str(uuid.uuid4()))
        a, b = layout.paired_gpt(head, tail, self.disk)
        self.assertEqual(a['table'], b['table'])
        self.assertEqual(a['table'][:128], self.table[:128])
        self.assertEqual(a['table'][128:168], self.table[128:168])
        self.assertEqual(info['userdata_unique'], str(self.user_uuid))
        self.assertEqual(info['android_slot'], '_a')
        self.assertEqual(info['ios_slot'], '_b')
        self.assertEqual(info['darwin']['first'] % 512, 0)
        self.assertEqual(info['tail_valid_blocks'], 0)
        self.assertEqual(info['status'], 'plan-only-not-installed')

    def test_refuses_tampered_snapshot(self):
        (self.path / 'segment_info.txt').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'snapshot changed'):
            layout.plan(self.path, 16, str(uuid.uuid4()))

    def test_refuses_invalid_gpt_crc(self):
        p = self.path / 'sda-gpt-head.bin'; b = bytearray(p.read_bytes()); b[4096+24] ^= 1; p.write_bytes(b)
        self.save_facts()
        with self.assertRaisesRegex(ValueError, 'header CRC'):
            layout.plan(self.path, 16, str(uuid.uuid4()))

    def test_refuses_insufficient_space(self):
        self.facts['data_available_kib'] = '1024'; self.save_facts()
        with self.assertRaisesRegex(ValueError, 'free space'):
            layout.plan(self.path, 16, str(uuid.uuid4()))

    def test_refuses_small_store(self):
        with self.assertRaisesRegex(ValueError, '12 GiB'):
            layout.plan(self.path, 8, str(uuid.uuid4()))

    def test_refuses_incomplete_segment_census(self):
        (self.path / 'segment_info.txt').write_text('0 0|0\n'); self.save_facts()
        with self.assertRaisesRegex(ValueError, 'segment census'):
            layout.plan(self.path, 16, str(uuid.uuid4()))


if __name__ == '__main__':
    unittest.main()
