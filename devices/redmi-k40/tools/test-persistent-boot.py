#!/usr/bin/env python3
"""Check boot bundle sealing, A/B transitions and identity generation offline."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import unittest
import uuid

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + '.py'))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


bundle = load('persistent-bundle')
switch = load('persistent-switch-service')
config = load('persistent-config')
fixtures = load('test-persistent-layout')
installer = load('persistent-install')


class BootTests(unittest.TestCase):
    def payload(self):
        boot = bytearray(4096); boot[32:36] = b'NXSB'
        return bundle.payload(b'\xcf\xfa\xed\xfe' + bytes(128), bytes(boot), 'rd=md0 ufs=2')

    def test_header_matches_loader(self):
        data = self.payload(); sealed = bundle.seal_bundle(data, 7, 'test boot')
        self.assertEqual(sealed[:8], b'HKBOOT02')
        self.assertEqual(struct.unpack_from('<QQQ', sealed, 8), (7, len(data), 0))
        self.assertEqual(sealed[64:96], hashlib.sha256(data).digest())
        self.assertEqual(struct.unpack_from('<Q', sealed, 160)[0], bundle.fnv(sealed[:160]))
        self.assertEqual(sealed[4096:4096+len(data)], data)
        self.assertEqual(len(sealed) % 4096, 0)
        bad = bytearray(sealed[:160]); bad[8] ^= 1
        self.assertNotEqual(bundle.fnv(bad), struct.unpack_from('<Q', sealed, 160)[0])

    def test_replacement_boot_partition_has_no_stale_tail(self):
        raw = bytearray(100); raw[:8] = b'ANDROID!'; raw[48:56] = b'HACKiOS\0'
        padded = switch.clean_boot_image(bytes(raw),8192)
        self.assertEqual(padded[:100],raw)
        self.assertEqual(padded[100:],bytes(8092))
        with self.assertRaises(ValueError): switch.clean_boot_image(bytes(raw),99)
        with self.assertRaises(ValueError): switch.clean_boot_image(bytes(100),8192)

    def test_snapshot_interval_starts_after_save_finishes(self):
        source = '\t\t\tlast = (uint64_t)tv.tv_sec;\n\t\t\tif (asked)'
        result = config.prepared_var_store(source)
        self.assertIn('gettimeofday(&tv, NULL);\n' + source, result)
        with self.assertRaises(ValueError): config.prepared_var_store('unexpected source')

    def test_refuses_invalid_payload(self):
        with self.assertRaises(ValueError): bundle.payload(b'not a kernel', bytes(4096), '')
        with self.assertRaises(ValueError): bundle.seal_bundle(bytes(40), 1, 'bad')
        with self.assertRaises(ValueError): bundle.seal_bundle(self.payload(), 0, 'bad')
        with self.assertRaises(ValueError): bundle.seal_bundle(self.payload(), 1, 'x'*32)

    def test_refuses_unbounded_command_line(self):
        b = bytearray(4096); b[32:36] = b'NXSB'
        with self.assertRaises(ValueError): bundle.payload(b'\xcf\xfa\xed\xfe', b, 'x'*901)

    def test_kernel_write_identity_is_pinned(self):
        source = 'not the expected source'
        identity = dict(first=1, last=4194304, type=str(switch.layout.APFS), unique=str(uuid.uuid4()))
        with self.assertRaises(ValueError): config.kernel_ufs(source, identity)
        identity['first'] = -1
        with self.assertRaises(ValueError): config.kernel_ufs(source, identity)
        identity['kind'] = 'file'
        with self.assertRaises(ValueError): config.kernel_ufs(source, identity)


class InstallerTests(unittest.TestCase):
    def test_requires_both_post_resize_superblocks(self):
        plan = dict(f2fs_new_blocks=100000, f2fs_resize_target=99993)
        raw = bytearray(8192)
        for off in (1024, 5120):
            struct.pack_into('<I', raw, off, 0xf2f52010)
            struct.pack_into('<Q', raw, off+36, 100000)
            struct.pack_into('<I', raw, off+68, 190)
            struct.pack_into('<I', raw, off+92, 2713)
        installer.shrunk_superblocks(raw, plan)
        struct.pack_into('<Q', raw, 5120+36, 100001)
        with self.assertRaisesRegex(RuntimeError, 'block count'):
            installer.shrunk_superblocks(raw, plan)
        with self.assertRaisesRegex(RuntimeError, 'short'):
            installer.shrunk_superblocks(raw[:4096], plan)

    def test_rejects_modified_disk_offsets_before_opening_images(self):
        for key in ('bundle_block', 'boot_state_block', 'var_header_blocks'):
            artifacts = dict(version=1, bundle_block=2042368, previous_header_block=2066944,
                             boot_state_block=2091520, var_header_blocks=[2097152,2621440],
                             data_slot_bytes=2 << 30, periodic_save_seconds=60)
            artifacts[key] = 0
            with self.assertRaisesRegex(RuntimeError, 'write offsets'):
                installer.validate_artifacts(artifacts, Path('/nonexistent'), Path('/nonexistent'), {}, {}, {})


class SwitchTests(fixtures.LayoutTests):
    def boot_table(self):
        head = (self.path/'sda-gpt-head.bin').read_bytes(); tail = (self.path/'sda-gpt-tail.bin').read_bytes()
        a, b = switch.layout.paired_gpt(head, tail, self.disk)
        table = bytearray(a['table'])
        for i, name, flags in [(0, 'boot_a', 0x77), (1, 'boot_b', 0xf3)]:
            table[i*128+56:i*128+128] = bytes(72)
            table[i*128+56:i*128+56+len(name)*2] = name.encode('utf-16le')
            table[i*128+54] = flags
        return switch.layout.seal(head, a, table), switch.layout.seal(tail, b, table)

    def test_switch_changes_only_two_slot_attribute_bytes(self):
        head, tail = self.boot_table(); ih, it, a, b = switch.transition(head, tail, self.disk, '_a')
        new, _ = switch.layout.paired_gpt(ih, it, self.disk)
        changes = [i for i, (x,y) in enumerate(zip(a['table'],new['table'])) if x != y]
        self.assertEqual(changes, [54, 182])
        # This is also the transition the standalone loader uses to go back to Android.
        oldh, oldt, _, _ = switch.transition(ih, it, self.disk, '_b')
        self.assertEqual((oldh, oldt), (head, tail))

    def test_refuses_wrong_active_slot(self):
        head, tail = self.boot_table()
        with self.assertRaisesRegex(ValueError, 'active bits'):
            switch.transition(head, tail, self.disk, '_b')


if __name__ == '__main__': unittest.main()
