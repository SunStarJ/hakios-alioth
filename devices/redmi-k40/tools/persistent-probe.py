#!/usr/bin/env python3
"""Read-only Android storage snapshot for a K40 dual-boot installation.

Never writes a block device or changes slots. Backups stay on the host and
contain partition tables and optionally both boot images, not account keys.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--serial')
    p.add_argument('--backup-boot', action='store_true')
    args = p.parse_args()
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=False)
    adb = ['adb'] + (['-s', args.serial] if args.serial else [])
    if not args.serial:
        rows = subprocess.check_output(['adb', 'devices'], text=True).splitlines()[1:]
        devices = [row.split()[0] for row in rows if len(row.split()) >= 2 and row.split()[1] == 'device']
        if len(devices) != 1:
            raise SystemExit('Select exactly one Android device with --serial')
        adb += ['-s', devices[0]]

    def read(script):
        return subprocess.check_output(adb + ['exec-out', 'su -c ' + shlex.quote(script)], timeout=300)

    def text(script):
        return read(script).decode().strip()

    facts = {}
    for key, command in {
        'device': 'getprop ro.product.device',
        'slot': 'getprop ro.boot.slot_suffix',
        'kernel': 'uname -r',
        'crypto_state': 'getprop ro.crypto.state',
        'crypto_type': 'getprop ro.crypto.type',
        'data_source': "awk '$2 == \"/data\" {print $1}' /proc/mounts",
        'data_fstype': "awk '$2 == \"/data\" {print $3}' /proc/mounts",
        'userdata_node': 'readlink -f /dev/block/by-name/userdata',
        'data_available_kib': "df -k /data | tail -1 | awk '{print $4}'",
    }.items():
        facts[key] = text(command)
    if facts['device'] not in ('alioth', 'aliothin') or facts['slot'] not in ('_a', '_b'):
        raise SystemExit('Not a K40 with a known active A/B slot')
    if not re.fullmatch(r'/dev/block/sd[a-z]+[0-9]+', facts['userdata_node']):
        raise SystemExit('Unknown userdata block node')
    if not re.fullmatch(r'/dev/block/(dm-[0-9]+|sd[a-z]+[0-9]+)', facts['data_source']):
        raise SystemExit('Unknown /data mount source')

    # Only the f2fs superblocks, never dm-default-key key material.
    for name, source in [('userdata-raw-super.bin', '/dev/block/by-name/userdata'),
                         ('userdata-f2fs-super.bin', facts['data_source'])]:
        data = read(f'dd if={source} bs=4096 count=2 2>/dev/null')
        if len(data) != 8192:
            raise SystemExit('Short superblock read')
        (args.out / name).write_bytes(data)
    mount_name = facts['data_source'].rsplit('/', 1)[-1]
    segment = text(f'cat /proc/fs/f2fs/{mount_name}/segment_info')
    (args.out / 'segment_info.txt').write_text(segment + '\n')

    parts = {}
    for name in ('userdata', 'metadata', 'super', 'boot_a', 'boot_b', 'vendor_boot_a', 'vendor_boot_b',
                 'dtbo_a', 'dtbo_b', 'vbmeta_a', 'vbmeta_b'):
        node = text('readlink -f /dev/block/by-name/' + name)
        if not re.fullmatch(r'/dev/block/sd[a-z]+[0-9]+', node):
            raise SystemExit('Unknown partition node: ' + name)
        parts[name] = {'node': node, 'bytes': int(text('blockdev --getsize64 ' + node))}
    facts['partitions'] = parts
    facts['gpt'] = {}
    disks = sorted({re.sub(r'[0-9]+$', '', v['node']) for v in parts.values()})
    for disk in disks:
        block_size = int(text('blockdev --getss ' + disk))
        size = int(text('blockdev --getsize64 ' + disk))
        if block_size != 4096 or size % block_size:
            raise SystemExit('Only 4096-byte UFS logical blocks are supported')
        blocks = size // block_size
        name = disk.rsplit('/', 1)[-1]
        for side, skip in [('head', 0), ('tail', blocks - 8)]:
            data = read(f'dd if={disk} bs=4096 skip={skip} count=8 2>/dev/null')
            if len(data) != 32768:
                raise SystemExit('Short GPT read')
            (args.out / f'{name}-gpt-{side}.bin').write_bytes(data)
        facts['gpt'][name] = {'block_size': block_size, 'blocks': blocks}
    if args.backup_boot:
        for name in ('boot_a', 'boot_b'):
            path = args.out / (name + '.img')
            with path.open('wb') as f:
                subprocess.run(adb + ['exec-out', 'su -c ' + shlex.quote(
                    f'dd if=/dev/block/by-name/{name} bs=1048576 2>/dev/null')],
                    stdout=f, check=True, timeout=300)
            if path.stat().st_size != parts[name]['bytes']:
                raise SystemExit('Short boot backup: ' + name)
    hashes = {f.name: hashlib.sha256(f.read_bytes()).hexdigest()
              for f in args.out.iterdir() if f.is_file()}
    facts['sha256'] = hashes
    (args.out / 'device.json').write_text(json.dumps(facts, indent=2) + '\n')
    print(f"Snapshot saved: Android {facts['slot']}, {facts['data_fstype']}, "
          f"{int(facts['data_available_kib']) / 1024**2:.1f} GiB free")
    print('No partition, filesystem or slot changed')


if __name__ == '__main__':
    main()
