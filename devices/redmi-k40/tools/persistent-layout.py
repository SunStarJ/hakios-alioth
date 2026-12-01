#!/usr/bin/env python3
"""Plan a separate iOS partition without changing Android or the phone.

Consumes persistent-probe.py's immutable snapshot. New GPTs are candidates,
not installation commands: they must never be written before a verified
filesystem shrink and a fresh read of both live GPT copies.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import uuid
import zlib

BS = 4096
APFS = uuid.UUID('7c3457ef-0000-11aa-aa11-00306543ecac')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def gpt_copy(blob, base, expected_lba):
    at = (expected_lba - base) * BS
    h = bytearray(blob[at:at + BS])
    require(h[:8] == b'EFI PART', 'missing GPT signature')
    length, crc = struct.unpack_from('<II', h, 12)
    require(92 <= length <= BS, 'invalid GPT header length')
    struct.pack_into('<I', h, 16, 0)
    require(zlib.crc32(h[:length]) == crc, 'bad GPT header CRC')
    my, other, first, last = struct.unpack_from('<QQQQ', h, 24)
    require(my == expected_lba and first <= last, 'invalid GPT bounds')
    table_lba, count, size, table_crc = struct.unpack_from('<QIII', h, 72)
    require(0 < count <= 256 and size == 128, 'unsupported GPT entry layout')
    offset = (table_lba - base) * BS
    require(0 <= offset <= len(blob) - count * size, 'GPT table outside saved region')
    table = blob[offset:offset + count * size]
    require(zlib.crc32(table) == table_crc, 'bad GPT table CRC')
    entries = []
    for i in range(count):
        e = table[i * size:(i + 1) * size]
        if e[:16] == bytes(16):
            continue
        start, end, attrs = struct.unpack_from('<QQQ', e, 32)
        name = e[56:128].decode('utf-16le').split('\0', 1)[0]
        require(first <= start <= end <= last, 'partition outside usable disk')
        entries.append(dict(index=i, name=name, first=start, last=end, attrs=attrs,
                            unique=str(uuid.UUID(bytes_le=e[16:32]))))
    ordered = sorted(entries, key=lambda e: e['first'])
    require(all(a['last'] < b['first'] for a, b in zip(ordered, ordered[1:])), 'overlapping GPT entries')
    return dict(table=table, entries=entries, offset=offset, header_at=at, length=length,
                other=other, first=first, last=last, count=count, size=size)


def paired_gpt(head, tail, blocks):
    require(len(head) == len(tail) == 8 * BS, 'incomplete GPT snapshot')
    a = gpt_copy(head, 0, 1)
    b = gpt_copy(tail, blocks - 8, blocks - 1)
    require(a['other'] == blocks - 1 and b['other'] == 1, 'GPT copies do not reference each other')
    require(a['table'] == b['table'] and (a['first'], a['last']) == (b['first'], b['last']),
            'GPT copies disagree')
    return a, b


def seal(blob, info, table):
    result = bytearray(blob)
    result[info['offset']:info['offset'] + len(table)] = table
    at = info['header_at']
    struct.pack_into('<I', result, at + 88, zlib.crc32(table))
    struct.pack_into('<I', result, at + 16, 0)
    struct.pack_into('<I', result, at + 16, zlib.crc32(result[at:at + info['length']]))
    return bytes(result)


def plan(snapshot, gib, unique):
    snapshot = Path(snapshot)
    facts = json.loads((snapshot / 'device.json').read_text())
    require(facts['device'] in ('alioth', 'aliothin'), 'not a K40')
    require(facts['slot'] in ('_a', '_b'), 'unknown Android slot')
    require(facts['data_fstype'] == 'f2fs', 'only F2FS planning supported')
    require(isinstance(gib, int) and gib >= 12, 'at least 12 GiB required for the existing var-store layout')
    require(int(facts['data_available_kib']) * 1024 >= (gib + 4) * 2**30, 'insufficient Android free space')
    for name, digest in facts['sha256'].items():
        require(Path(name).name == name, 'unsafe snapshot filename')
        require(hashlib.sha256((snapshot / name).read_bytes()).hexdigest() == digest,
                'snapshot changed: ' + name)
    disk = re.sub(r'[0-9]+$', '', facts['userdata_node']).rsplit('/', 1)[-1]
    blocks = facts['gpt'][disk]['blocks']
    head = (snapshot / f'{disk}-gpt-head.bin').read_bytes()
    tail = (snapshot / f'{disk}-gpt-tail.bin').read_bytes()
    a, b = paired_gpt(head, tail, blocks)
    users = [e for e in a['entries'] if e['name'] == 'userdata']
    require(len(users) == 1, 'userdata is not unique')
    u = users[0]
    require(u['last'] == a['last'], 'userdata does not end at the last usable LBA')
    require((u['last'] - u['first'] + 1) * BS == facts['partitions']['userdata']['bytes'],
            'userdata size and GPT disagree')
    require(not any(e['name'] == 'darwin' for e in a['entries']), 'darwin already exists')
    slot = max(e['index'] for e in a['entries']) + 1
    require(slot < a['count'], 'no unused GPT entry after userdata')
    raw = (snapshot / 'userdata-f2fs-super.bin').read_bytes()
    sb, second = raw[1024:2048], raw[5120:6144]
    require(sb[:108] == second[:108], 'F2FS superblocks disagree')
    require(struct.unpack_from('<I', sb)[0] == 0xf2f52010, 'decrypted source is not F2FS')
    log_block, log_segment = struct.unpack_from('<II', sb, 16)
    require(log_block == 12 and log_segment == 9, 'unsupported F2FS geometry')
    fs_blocks = struct.unpack_from('<Q', sb, 36)[0]
    segments = struct.unpack_from('<I', sb, 68)[0]
    main = struct.unpack_from('<I', sb, 92)[0]
    require(main + segments * 512 <= fs_blocks <= u['last'] - u['first'] + 1, 'F2FS exceeds partition')
    cut = gib * 2**30 // BS
    require(segments > cut // 512, 'not enough F2FS main segments')
    new_segments, new_fs = segments - cut // 512, fs_blocks - cut
    resize_target = main + new_segments * 512
    first = (u['first'] + new_fs + 511) // 512 * 512
    require(first > u['first'] and first <= u['last'], 'invalid new partition')
    occupied = {}
    for line in (snapshot / 'segment_info.txt').read_text().splitlines():
        match = re.match(r'^\s*(\d+)\s+(.*)$', line)
        if match:
            for i, entry in enumerate(match[2].split()):
                if '|' in entry:
                    occupied[int(match[1]) + i] = int(entry.split('|')[1])
    require(len(occupied) == segments and set(occupied) == set(range(segments)), 'incomplete segment census')
    table = bytearray(a['table'])
    struct.pack_into('<Q', table, u['index'] * 128 + 40, u['first'] + new_fs - 1)
    entry = bytearray(128)
    entry[:16], entry[16:32] = APFS.bytes_le, uuid.UUID(unique).bytes_le
    struct.pack_into('<QQ', entry, 32, first, u['last'])
    entry[56:68] = 'darwin'.encode('utf-16le')
    table[slot * 128:(slot + 1) * 128] = entry
    new_head, new_tail = seal(head, a, table), seal(tail, b, table)
    paired_gpt(new_head, new_tail, blocks)
    changed = [i for i in range(a['count']) if a['table'][i*128:(i+1)*128] != table[i*128:(i+1)*128]]
    require(changed == sorted([u['index'], slot]), 'unexpected partition table changes')
    info = dict(version=1, status='plan-only-not-installed', device=facts['device'], android_slot=facts['slot'],
                ios_slot='_b' if facts['slot'] == '_a' else '_a', disk=disk, disk_blocks=blocks,
                reserve_gib=gib, userdata_first=u['first'], userdata_old_last=u['last'],
                userdata_new_last=u['first'] + new_fs - 1, userdata_unique=u['unique'],
                f2fs_old_blocks=fs_blocks, f2fs_new_blocks=new_fs, f2fs_resize_target=resize_target,
                tail_valid_blocks=sum(occupied[i] for i in range(new_segments, segments)),
                darwin=dict(first=first, last=u['last'], partn=slot+1, unique=unique, type=str(APFS)),
                metadata_encrypted=facts['data_source'] != facts['userdata_node'],
                backup_sha256=facts['sha256'],
                requirements=['verified full Android data backup', 'fresh GPT and filesystem recheck',
                              'successful F2FS shrink through the mounted decrypted filesystem',
                              'verify both superblocks after shrink before writing either GPT copy',
                              'preserve userdata GUID, metadata and Android active boot image'])
    return info, new_head, new_tail


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('snapshot', type=Path)
    p.add_argument('--gib', type=int, default=16)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    info, head, tail = plan(args.snapshot, args.gib, str(uuid.uuid4()))
    for name, content in [('gpt-head.candidate', head), ('gpt-tail.candidate', tail)]:
        (args.out / name).write_bytes(content)
    (args.out / 'plan.json').write_text(json.dumps(info, indent=2) + '\n')
    (args.out / 'darwin.json').write_text(json.dumps(info['darwin'], indent=2) + '\n')
    print(f"PLAN ONLY: Android {info['android_slot']}, iOS {info['ios_slot']}, reserve {args.gib} GiB")
    print(f"darwin: {info['disk']}{info['darwin']['partn']}, LBA {info['darwin']['first']}..{info['darwin']['last']}")
    print(f"Tail holds {info['tail_valid_blocks']} valid F2FS blocks; no device writes performed")


if __name__ == '__main__':
    main()
