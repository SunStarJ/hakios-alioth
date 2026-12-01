#!/usr/bin/env python3
"""Build the loader's persistent boot slot locally; never writes to the phone."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct

BS = 4096
AREA_FIRST = 2042368
SLOT_BLOCKS = 24576
STATE_BLOCK = AREA_FIRST + 2 * SLOT_BLOCKS
VAR_FIRST = 2097152


def fnv(data):
    h = 0xcbf29ce484222325
    for b in data:
        h = ((h ^ b) * 0x100000001b3) & 0xffffffffffffffff
    return h


def payload(kernel, boot, cmdline):
    if kernel[:4] != b'\xcf\xfa\xed\xfe' or boot[32:36] != b'NXSB' or len(boot) % BS:
        raise ValueError('Expected a Mach-O kernel and a block-aligned APFS boot image')
    encoded = cmdline.encode() + b'\0'
    if len(encoded) > 900:
        raise ValueError('Leave room in the 1024-byte init line for loader arguments')
    body = bytearray()
    for name, data in [('kernel', kernel), ('ramdisk', boot), ('cmdline', encoded)]:
        body += struct.pack('<16sII', name.encode(), len(data), 0) + data + bytes(-len(data) % 16)
    body += bytes(24)
    result = struct.pack('<II', 0x50554e58, len(body)) + body
    if len(result) > 63 << 20:
        raise ValueError('Boot payload exceeds the loader RAM window')
    return bytes(result)


def seal_bundle(data, generation, label):
    if not 0 < generation < 2**64 or len(label.encode()) > 31:
        raise ValueError('Invalid boot generation or label')
    if len(data) <= 16 or len(data) > (SLOT_BLOCKS - 1) * BS:
        raise ValueError('Invalid boot bundle size')
    if data[:4] != b'XNUP' or struct.unpack_from('<I', data, 4)[0] != len(data) - 8:
        raise ValueError('Invalid XNUP payload')
    prefix = struct.pack('<8sQQQ32s32s64s', b'HKBOOT02', generation, len(data), 0,
                         label.encode(), hashlib.sha256(data).digest(), bytes(64))
    assert len(prefix) == 160
    header = prefix + struct.pack('<Q', fnv(prefix))
    return header + bytes(BS - len(header)) + data + bytes(-len(data) % BS)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--kernel', type=Path, required=True)
    p.add_argument('--boot', type=Path, required=True)
    p.add_argument('--system', type=Path, required=True)
    p.add_argument('--args', type=Path, required=True)
    p.add_argument('--wifi-mac', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--generation', type=int, default=1)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    words = args.args.read_text().split()
    keys = ('rd=', 'ufs=', 'ufs_write=', 'ufs_native=', 'var_store=', 'root_apfs=', 'root_prepared=',
            'wifi_file=', 'wifi_mac=', 'loader_return_after=', 'epoch=', 'var_save_ms=')
    words = [w for w in words if not w.startswith(keys)]
    mac = args.wifi_mac.read_text().strip()
    if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', mac):
        raise ValueError('Invalid Wi-Fi MAC input')
    words += ['rd=md0', 'ufs=2', 'ufs_native=0', 'ufs_write=1', 'var_store=1',
              'root_apfs=ufs_darwin', 'root_prepared=1', 'var_save_ms=120000', 'wifi_file=0', 'wifi_mac=' + mac]
    data = payload(args.kernel.read_bytes(), args.boot.read_bytes(), ' '.join(words))
    sealed = seal_bundle(data, args.generation, 'K40 persistent iOS 16.5')
    (args.out / 'run-persistent.bin').write_bytes(data)
    (args.out / 'boot-slot-0.bin').write_bytes(sealed)
    (args.out / 'empty-block.bin').write_bytes(bytes(BS))
    system = args.system.resolve()
    if system.stat().st_size % BS or system.stat().st_size // BS >= AREA_FIRST:
        raise ValueError('System overlaps boot slots or is not block aligned')
    sha = hashlib.sha256()
    with system.open('rb') as f:
        for b in iter(lambda: f.read(4 << 20), b''):
            sha.update(b)
    info = dict(version=1, generation=args.generation, system=str(system), system_blocks=system.stat().st_size // BS,
                system_sha256=sha.hexdigest(), bundle_sha256=hashlib.sha256(sealed).hexdigest(),
                payload_sha256=hashlib.sha256(data).hexdigest(), bundle_bytes=len(sealed),
                bundle_block=AREA_FIRST, previous_header_block=AREA_FIRST+SLOT_BLOCKS,
                boot_state_block=STATE_BLOCK, var_header_blocks=[VAR_FIRST, VAR_FIRST+(2 << 30)//BS],
                periodic_save_seconds=60, data_slot_bytes=2 << 30)
    (args.out / 'artifacts.json').write_text(json.dumps(info, indent=2) + '\n')
    print(f'Persistent boot bundle: {len(sealed)} bytes; system on UFS: {system.stat().st_size} bytes')
    print('No session timeout; Wi-Fi credentials are entered on the phone; no phone writes performed')


if __name__ == '__main__':
    main()
