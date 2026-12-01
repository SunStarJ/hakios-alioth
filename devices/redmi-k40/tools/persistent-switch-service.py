#!/usr/bin/env python3
"""Generate the root switch service and its exact, device-specific GPT transition.

Generation is offline. The generated service refuses to switch until a host
installer has recorded a successful real boot in a root-owned verified marker.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import struct

spec = importlib.util.spec_from_file_location('layout', Path(__file__).with_name('persistent-layout.py'))
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)

CONTROL = r'''#!/system/bin/sh
set -eu
set -o pipefail
P=/data/adb/hakios
die() { echo "hakios: $*" >&2; exit 1; }
sum() { sha256sum "$1" | cut -d' ' -f1; }
range_sum() { dd if="$1" bs=4096 skip="$2" count="$3" 2>/dev/null | sha256sum | cut -d' ' -f1; }
owned() { [ ! -L "$1" ] && [ "$(stat -c '%u:%a' "$1")" = "0:$2" ]; }
preflight() {
    [ "$(id -u)" = 0 ] || die 'root required'
    battery=$(dumpsys battery)
    level=$(printf '%s\n' "$battery" | sed -n 's/^[[:space:]]*level: //p')
    case "$level" in ''|*[!0-9]*) die 'battery status unavailable';; esac
    [ "$level" -ge 20 ] || die 'charge to at least 20 percent before switching'
    [ "$(getprop ro.product.device)" = '@DEVICE@' ] || die 'different device'
    [ "$(getprop ro.boot.slot_suffix)" = '@ANDROID_SLOT@' ] || die 'Android slot changed'
    owned "$P" 700 || die 'unsafe installation directory'
    owned "$P/install.json" 600 || die 'unsafe installation record'
    owned "$P/verified" 600 || die 'persistent iOS has not been verified'
    [ "$(cat "$P/verified")" = '@INSTALL_ID@' ] || die 'different installation'
    for f in ios-gpt-head.bin ios-gpt-tail.bin empty-block.bin; do
        owned "$P/$f" 600 || die 'unsafe switch data'
    done
    [ "$(sum "$P/ios-gpt-head.bin")" = '@IOS_HEAD_SHA@' ] || die 'switch header corrupted'
    [ "$(sum "$P/ios-gpt-tail.bin")" = '@IOS_TAIL_SHA@' ] || die 'switch backup corrupted'
    [ "$(sum "$P/empty-block.bin")" = '@EMPTY_SHA@' ] || die 'boot state reset block corrupted'
    [ "$(sum /dev/block/by-name/boot@ANDROID_SLOT@)" = '@ANDROID_BOOT_SHA@' ] || die 'Android boot changed'
    [ "$(sum /dev/block/by-name/boot@IOS_SLOT@)" = '@IOS_BOOT_SHA@' ] || die 'iOS boot changed'
    [ "$(range_sum /dev/block/@BOOT_DISK@ 0 8)" = '@ANDROID_HEAD_SHA@' ] || die 'boot GPT changed'
    [ "$(range_sum /dev/block/@BOOT_DISK@ @BOOT_TAIL@ 8)" = '@ANDROID_TAIL_SHA@' ] || die 'backup boot GPT changed'
    [ "$(range_sum /dev/block/@DATA_DISK@ 0 8)" = '@DATA_HEAD_SHA@' ] || die 'storage GPT changed'
    [ "$(range_sum /dev/block/@DATA_DISK@ @DATA_TAIL@ 8)" = '@DATA_TAIL_SHA@' ] || die 'backup storage GPT changed'
    [ "$(readlink -f /dev/block/by-name/darwin)" = '/dev/block/@DARWIN_NODE@' ] || die 'different iOS partition'
    [ "$(blockdev --getsize64 /dev/block/by-name/darwin)" = '@DARWIN_BYTES@' ] || die 'different iOS partition size'
    [ "$(range_sum /dev/block/by-name/darwin 0 @SYSTEM_BLOCKS@)" = '@SYSTEM_SHA@' ] || die 'iOS system corrupted'
    [ "$(range_sum /dev/block/by-name/darwin @BUNDLE_BLOCK@ @BUNDLE_BLOCKS@)" = '@BUNDLE_SHA@' ] || die 'iOS bundle corrupted'
    # An update must finish before any A/B transition; known update states are rejected.
    case "$(getprop sys.boot_completed)" in 1) ;; *) die 'Android still booting';; esac
    case "$(getprop sys.snapshot.merge.status)" in ''|none|completed) ;; *) die 'snapshot merge in progress';; esac
    case "$(getprop ro.boot.snapshot_merge_status)" in ''|none|completed) ;; *) die 'snapshot merge in progress';; esac
}
case "${1:-}" in
    check) preflight; echo ok ;;
    switch-ios)
        die 'Disabled: native Qualcomm GUID and UFS boot-LUN transition is not validated'
        mkdir /dev/.hakios-switch-lock 2>/dev/null || die 'another switch is in progress'
        trap 'rmdir /dev/.hakios-switch-lock 2>/dev/null || true' EXIT
        preflight
        # An explicit iOS request clears the previous Android menu selection/failed-boot counter.
        dd if="$P/empty-block.bin" of=/dev/block/by-name/darwin bs=4096 seek=@STATE_BLOCK@ count=1 conv=notrunc,fsync
        # Backup table, backup header, primary table, primary header; no partition content is written.
        dd if="$P/ios-gpt-tail.bin" of=/dev/block/@BOOT_DISK@ bs=4096 skip=@BACKUP_OFFSET@ seek=@BACKUP_TABLE@ count=@TABLE_BLOCKS@ conv=notrunc,fsync
        dd if="$P/ios-gpt-tail.bin" of=/dev/block/@BOOT_DISK@ bs=4096 skip=7 seek=@BACKUP_HEADER@ count=1 conv=notrunc,fsync
        dd if="$P/ios-gpt-head.bin" of=/dev/block/@BOOT_DISK@ bs=4096 skip=@PRIMARY_TABLE@ seek=@PRIMARY_TABLE@ count=@TABLE_BLOCKS@ conv=notrunc,fsync
        dd if="$P/ios-gpt-head.bin" of=/dev/block/@BOOT_DISK@ bs=4096 skip=1 seek=1 count=1 conv=notrunc,fsync
        [ "$(range_sum /dev/block/@BOOT_DISK@ 0 8)" = '@IOS_HEAD_SHA@' ] || die 'primary readback failed; not rebooting'
        [ "$(range_sum /dev/block/@BOOT_DISK@ @BOOT_TAIL@ 8)" = '@IOS_TAIL_SHA@' ] || die 'backup readback failed; not rebooting'
        sync
        reboot
        ;;
    *) die 'use check or switch-ios';;
esac
'''


def sha(data):
    return hashlib.sha256(data).hexdigest()


def transition(head, tail, blocks, android_slot):
    a, b = layout.paired_gpt(head, tail, blocks)
    entries = {e['name']: e for e in a['entries']}
    if not all(k in entries for k in ('boot_a', 'boot_b')):
        raise ValueError('missing boot A/B entries')
    ia, ib = entries['boot_a']['index'], entries['boot_b']['index']
    table = bytearray(a['table'])
    ba, bb = table[ia*128+54], table[ib*128+54]
    active = '_a' if bool(ba & 4) and not bool(bb & 4) else '_b' if bool(bb & 4) and not bool(ba & 4) else None
    if active != android_slot:
        raise ValueError('GPT active bits disagree with Android')
    table[ia*128+54], table[ib*128+54] = bb, ba
    changed = [i for i, (x, y) in enumerate(zip(a['table'], table)) if x != y]
    if changed != sorted([ia*128+54, ib*128+54]):
        raise ValueError('unexpected A/B changes')
    new_head, new_tail = layout.seal(head, a, table), layout.seal(tail, b, table)
    layout.paired_gpt(new_head, new_tail, blocks)
    return new_head, new_tail, a, b


def clean_boot_image(image, partition_bytes):
    if image[:8] != b'ANDROID!' or image[48:56] != b'HACKiOS\0':
        raise ValueError('not the installed HakiOS loader image')
    if partition_bytes <= 0 or partition_bytes % 4096 or len(image) > partition_bytes:
        raise ValueError('invalid spare boot partition size')
    return image + bytes(partition_bytes-len(image))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--snapshot', type=Path, required=True)
    p.add_argument('--layout', type=Path, required=True)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--boot-image', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    facts = json.loads((args.snapshot / 'device.json').read_text())
    plan = json.loads((args.layout / 'plan.json').read_text())
    artifacts = json.loads((args.bundle / 'artifacts.json').read_text())
    android, ios = plan['android_slot'], plan['ios_slot']
    boot_disk = facts['partitions']['boot'+android]['node'].rsplit('/', 1)[-1].rstrip('0123456789')
    blocks = facts['gpt'][boot_disk]['blocks']
    head = (args.snapshot / (boot_disk+'-gpt-head.bin')).read_bytes()
    tail = (args.snapshot / (boot_disk+'-gpt-tail.bin')).read_bytes()
    ih, it, a, b = transition(head, tail, blocks, android)
    # Never retain the previous Android kernel, ramdisk or AVB footer.
    image = clean_boot_image(args.boot_image.read_bytes(), facts['partitions']['boot'+ios]['bytes'])
    old_boot = image
    data_head = (args.layout / 'gpt-head.candidate').read_bytes()
    data_tail = (args.layout / 'gpt-tail.candidate').read_bytes()
    table_blocks = (len(a['table']) + 4095) // 4096
    primary_table = struct.unpack_from('<Q', head, 4096+72)[0]
    backup_table = struct.unpack_from('<Q', tail, 7*4096+72)[0]
    install_id = plan['darwin']['unique'] + ':' + artifacts['payload_sha256']
    values = dict(DEVICE=plan['device'], ANDROID_SLOT=android, IOS_SLOT=ios, INSTALL_ID=install_id,
        IOS_HEAD_SHA=sha(ih), IOS_TAIL_SHA=sha(it), EMPTY_SHA=sha(bytes(4096)),
        ANDROID_BOOT_SHA=facts['sha256']['boot'+android+'.img'], IOS_BOOT_SHA=sha(old_boot),
        ANDROID_HEAD_SHA=sha(head), ANDROID_TAIL_SHA=sha(tail), BOOT_DISK=boot_disk, BOOT_TAIL=blocks-8,
        DATA_DISK=plan['disk'], DATA_HEAD_SHA=sha(data_head), DATA_TAIL_SHA=sha(data_tail),
        DATA_TAIL=plan['disk_blocks']-8, DARWIN_NODE=plan['disk']+str(plan['darwin']['partn']),
        DARWIN_BYTES=(plan['darwin']['last']-plan['darwin']['first']+1)*4096,
        SYSTEM_BLOCKS=artifacts['system_blocks'], SYSTEM_SHA=artifacts['system_sha256'],
        BUNDLE_BLOCK=artifacts['bundle_block'], BUNDLE_BLOCKS=artifacts['bundle_bytes']//4096,
        BUNDLE_SHA=artifacts['bundle_sha256'], STATE_BLOCK=artifacts['boot_state_block'],
        BACKUP_OFFSET=backup_table-(blocks-8), BACKUP_TABLE=backup_table, BACKUP_HEADER=blocks-1,
        TABLE_BLOCKS=table_blocks, PRIMARY_TABLE=primary_table)
    control = CONTROL
    for key, value in values.items():
        control = control.replace('@'+key+'@', str(value))
    if '@' in control:
        raise ValueError('unexpanded switch service parameter')
    args.out.mkdir(parents=True, exist_ok=False)
    for name, content in [('ios-gpt-head.bin', ih), ('ios-gpt-tail.bin', it),
                          ('empty-block.bin', bytes(4096)), ('loader-padded.img', image)]:
        (args.out / name).write_bytes(content)
    (args.out / 'control').write_text(control)
    (args.out / 'control').chmod(0o700)
    manifest = dict(version=1, status='prepared', verified_ios_boot=False, device=plan['device'],
                    android_slot=android, ios_slot=ios, android_boot_sha256=values['ANDROID_BOOT_SHA'],
                    ios_boot_sha256=values['IOS_BOOT_SHA'], control_sha256=sha(control.encode()),
                    install_id=install_id)
    (args.out / 'install.pending.json').write_text(json.dumps(manifest, indent=2)+'\n')
    print('Switch service prepared; verification marker intentionally absent: switching remains disabled')


if __name__ == '__main__':
    main()
