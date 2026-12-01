#!/usr/bin/env python3
"""Phased K40 installation. Default 'check' is read only; no automatic slot switch.

apply-layout requires explicit confirmation of a current Android data backup.
It shrinks through Android's mounted, decrypted F2FS, checks both superblocks,
then updates the backup GPT before the primary GPT. Reboot/check Android before
install-images. mark-verified is only for a completed real boot/retention test.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shlex
import struct
import subprocess
import time
import uuid

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('layout', HERE / 'persistent-layout.py')
layout = importlib.util.module_from_spec(spec); spec.loader.exec_module(layout)
BS = 4096
BACKUP_ACK = 'I_HAVE_A_CURRENT_ANDROID_DATA_BACKUP'


def need(ok, text):
    if not ok: raise RuntimeError(text)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda: f.read(4 << 20), b''): h.update(b)
    return h.hexdigest()


def shrunk_superblocks(raw, plan):
    need(len(raw) == 8192, 'short post-shrink superblock read: GPT must not be changed')
    for offset in (1024, 5120):
        s = raw[offset:offset+1024]
        need(struct.unpack_from('<I', s)[0] == 0xf2f52010, 'post-shrink F2FS magic wrong')
        need(struct.unpack_from('<Q', s, 36)[0] == plan['f2fs_new_blocks'], 'post-shrink block count wrong')
        segment_count, main = struct.unpack_from('<I', s, 68)[0], struct.unpack_from('<I', s, 92)[0]
        need(main + segment_count * 512 == plan['f2fs_resize_target'], 'post-shrink main area wrong')


def validate_artifacts(artifacts, bundle_dir, service_dir, pending, plan, facts):
    constants = dict(version=1, bundle_block=2042368, previous_header_block=2066944,
                     boot_state_block=2091520, var_header_blocks=[2097152, 2621440],
                     data_slot_bytes=2 << 30, periodic_save_seconds=60)
    need(all(artifacts.get(k) == v for k, v in constants.items()), 'unexpected disk write offsets')
    system = Path(artifacts['system'])
    size = system.stat().st_size
    need(size > 0 and size % BS == 0 and size // BS == artifacts['system_blocks']
         and size // BS < constants['bundle_block'], 'system image overlaps reserved boot area')
    sealed = (bundle_dir/'boot-slot-0.bin').read_bytes()
    need(len(sealed) == artifacts['bundle_bytes'] and len(sealed) % BS == 0
         and BS < len(sealed) <= 24576*BS, 'invalid boot slot extent')
    need(sealed[:8] == b'HKBOOT02', 'invalid boot slot header')
    payload_size = struct.unpack_from('<Q', sealed, 16)[0]
    need(0 < payload_size <= len(sealed)-BS, 'invalid boot payload size')
    payload = sealed[BS:BS+payload_size]
    need(hashlib.sha256(payload).hexdigest() == artifacts['payload_sha256']
         and sealed[64:96] == hashlib.sha256(payload).digest(), 'boot payload digest mismatch')
    need((bundle_dir/'empty-block.bin').read_bytes() == bytes(BS)
         and (service_dir/'empty-block.bin').read_bytes() == bytes(BS), 'invalid clearing block')
    need((plan['darwin']['last']-plan['darwin']['first']+1)*BS >= 12 << 30, 'data slots exceed partition')
    need(pending['android_slot'] == plan['android_slot'] and pending['ios_slot'] == plan['ios_slot']
         and pending['android_boot_sha256'] == facts['sha256']['boot'+plan['android_slot']+'.img'],
         'service Android recovery identity mismatch')
    loader_size = (service_dir/'loader-padded.img').stat().st_size
    need(0 < loader_size <= 201326592 and loader_size % BS == 0, 'invalid inactive boot image size')


class Phone:
    def __init__(self, serial=None):
        self.adb = ['adb']
        if not serial:
            rows = subprocess.check_output(['adb', 'devices'], text=True).splitlines()[1:]
            devices = [r.split()[0] for r in rows if len(r.split()) >= 2 and r.split()[1] == 'device']
            need(len(devices) == 1, 'select exactly one Android device with --serial')
            serial = devices[0]
        self.adb += ['-s', serial]

    def root(self, command, timeout=300):
        r = subprocess.run(self.adb + ['exec-out', 'su -c ' + shlex.quote(command)], capture_output=True, timeout=timeout)
        need(r.returncode == 0, 'phone command failed; stop and inspect: ' + r.stderr.decode(errors='replace')[-300:])
        return r.stdout

    def text(self, command): return self.root(command).decode().strip()

    def read(self, disk, block, count):
        need(re.fullmatch(r'/dev/block/(sd[a-z]+[0-9]*|dm-[0-9]+|by-name/[a-z0-9_]+)', disk), 'unsafe device path')
        return self.root(f'dd if={disk} bs=4096 skip={int(block)} count={int(count)} 2>/dev/null')

    def range_hash(self, disk, block, count):
        need(re.fullmatch(r'/dev/block/(by-name/[a-z0-9_]+|sd[a-z]+[0-9]*)', disk), 'unsafe hash device')
        need(block >= 0 and count > 0, 'invalid hash range')
        # Pipefail prevents a failed/short dd from masquerading as a successful digest.
        command = f'set -o pipefail; dd if={disk} bs=4096 skip={block} count={count} 2>/dev/null | sha256sum'
        value = self.text(command).split()[0]
        need(re.fullmatch(r'[a-f0-9]{64}', value), 'invalid readback digest')
        return value

    def stage(self, files, token):
        stage = '/data/local/tmp/hakios-install-' + token + '-' + uuid.uuid4().hex
        need(re.fullmatch(r'[a-f0-9-]+(?:-images|-verified|-test)?', token), 'invalid staging token')
        # A new shell-owned directory for adb push, sealed root-only after all files arrive.
        subprocess.run(self.adb + ['shell', 'mkdir', '-m', '700', stage], check=True)
        for name, path in files.items():
            need(re.fullmatch(r'[A-Za-z0-9_.-]+', name), 'unsafe staged name')
            subprocess.run(self.adb + ['push', str(path), stage+'/'+name], check=True, timeout=600)
        self.root(f'chown -R 0:0 {stage}; chmod 700 {stage}')
        for name, path in files.items():
            got = self.text(f'sha256sum {stage}/{name}').split()[0]
            need(got == digest(path), 'staged file checksum wrong: ' + name)
        return stage


def live_check(phone, plan, facts, layout_dir, installed_layout):
    need(phone.text('id -u') == '0', 'root required')
    need(phone.text('getprop ro.product.device') == plan['device'], 'different phone model')
    need(phone.text('getprop ro.boot.slot_suffix') == plan['android_slot'], 'Android slot changed')
    need(phone.text('getprop sys.boot_completed') == '1', 'wait until Android finishes booting')
    battery = phone.text('dumpsys battery')
    match = re.search(r'^\s*level: (\d+)', battery, re.M)
    need(match and int(match[1]) >= 50, 'charge to at least 50 percent before installation')
    for prop in ('sys.snapshot.merge.status', 'ro.boot.snapshot_merge_status'):
        need(phone.text('getprop '+prop) in ('', 'none', 'completed'), 'snapshot merge in progress')
    updates = phone.text('dumpsys android.os.UpdateEngineService 2>/dev/null || true')
    need(not re.search(r'UPDATE_STATUS_(DOWNLOADING|FINALIZING|VERIFYING|UPDATED_NEED_REBOOT)', updates),
         'Android update is active or awaiting reboot')
    source = phone.text("awk '$2 == \"/data\" {print $1}' /proc/mounts")
    need(re.fullmatch(r'/dev/block/(dm-[0-9]+|sd[a-z]+[0-9]+)', source), 'unknown mounted /data source')
    # Both GPT copies, not merely the by-name symlink, bind this operation to the inspected layout.
    for disk, info in facts['gpt'].items():
        for side, at in [('head', 0), ('tail', info['blocks']-8)]:
            got = hashlib.sha256(phone.read('/dev/block/'+disk, at, 8)).hexdigest()
            expected = (digest(layout_dir / f'gpt-{side}.candidate') if installed_layout and disk == plan['disk']
                        else facts['sha256'][f'{disk}-gpt-{side}.bin'])
            need(got == expected, 'live GPT changed: '+disk+' '+side)
    android = '/dev/block/by-name/boot'+plan['android_slot']
    need(phone.text('sha256sum '+android).split()[0] == facts['sha256']['boot'+plan['android_slot']+'.img'],
         'Android boot no longer matches the recovery backup')
    raw = phone.read(source, 0, 2)
    if installed_layout:
        shrunk_superblocks(raw, plan)
    else:
        need(len(raw) == 8192 and raw[1024:1132] == raw[5120:5228]
             and struct.unpack_from('<I', raw, 1024)[0] == 0xf2f52010
             and struct.unpack_from('<Q', raw, 1024+36)[0] == plan['f2fs_old_blocks'],
             'filesystem geometry changed since planning')
    return source


def write_gpt(phone, stage, disk, blocks, head_name, tail_name, head, tail):
    a, b = layout.paired_gpt(head, tail, blocks)
    primary = a['offset'] // BS
    backup_offset = b['offset'] // BS
    count = (len(a['table']) + BS-1)//BS
    backup_lba = blocks-8+backup_offset
    phone.root(f'''set -eu
dd if={stage}/{tail_name} of=/dev/block/{disk} bs=4096 skip={backup_offset} seek={backup_lba} count={count} conv=notrunc,fsync
dd if={stage}/{tail_name} of=/dev/block/{disk} bs=4096 skip=7 seek={blocks-1} count=1 conv=notrunc,fsync
dd if={stage}/{head_name} of=/dev/block/{disk} bs=4096 skip={primary} seek={primary} count={count} conv=notrunc,fsync
dd if={stage}/{head_name} of=/dev/block/{disk} bs=4096 skip=1 seek=1 count=1 conv=notrunc,fsync
''')
    need(phone.read('/dev/block/'+disk, 0, 8) == head, 'primary GPT readback failed; do not reboot')
    need(phone.read('/dev/block/'+disk, blocks-8, 8) == tail, 'backup GPT readback failed; do not reboot')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['check', 'apply-layout', 'install-images', 'update-boot', 'test-standalone', 'mark-verified'])
    p.add_argument('--snapshot', type=Path, required=True)
    p.add_argument('--layout', type=Path, required=True)
    p.add_argument('--bundle', type=Path)
    p.add_argument('--service', type=Path)
    p.add_argument('--resize-tool', type=Path)
    p.add_argument('--serial')
    p.add_argument('--backup-ack')
    p.add_argument('--confirmed-standalone-boot-and-data-retention', action='store_true')
    args = p.parse_args()
    need(args.action not in ('test-standalone', 'mark-verified'),
         'Disabled: Qualcomm slot transitions also require GUID and UFS boot-LUN synchronization; Android recovery must finish first')
    facts = json.loads((args.snapshot/'device.json').read_text())
    plan = json.loads((args.layout/'plan.json').read_text())
    recomputed, head, tail = layout.plan(args.snapshot, plan['reserve_gib'], plan['darwin']['unique'])
    need(plan == recomputed, 'plan was edited or no longer derives from the snapshot')
    need(head == (args.layout/'gpt-head.candidate').read_bytes() and tail == (args.layout/'gpt-tail.candidate').read_bytes(),
         'GPT candidates differ from the plan')
    phone = Phone(args.serial)
    receipt_path = args.layout/'install-receipt.json'
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    def journal(phase):
        receipt.update(phase=phase, updated=int(time.time()), darwin_unique=plan['darwin']['unique'])
        receipt_path.write_text(json.dumps(receipt, indent=2)+'\n')
    if args.action == 'check':
        live_check(phone, plan, facts, args.layout, bool(receipt.get('layout_installed')))
        print('Read-only checks passed; layout=' + ('installed' if receipt.get('layout_installed') else 'original'))
        return
    need(args.backup_ack == BACKUP_ACK, 'explicit current Android data backup acknowledgement required')
    if args.action == 'apply-layout':
        need(not receipt.get('layout_installed'), 'layout already installed; use check')
        need(not receipt.get('phase'), 'prior resize attempt recorded; inspect filesystem/GPT before retrying')
        need(args.resize_tool is not None and args.resize_tool.is_file(), 'provide the compiled F2FS resize helper')
        source = live_check(phone, plan, facts, args.layout, False)
        stage = phone.stage({'head.bin': args.layout/'gpt-head.candidate', 'tail.bin': args.layout/'gpt-tail.candidate',
                             'resize': args.resize_tool}, plan['darwin']['unique'])
        phone.root(f'chmod 700 {stage}/resize')
        journal('about-to-shrink-f2fs')
        phone.root(f'{stage}/resize /data {plan["f2fs_resize_target"]}', timeout=1800)
        shrunk_superblocks(phone.read(source, 0, 2), plan)
        # No GPT writes if resize failed or either superblock disagrees.
        for side, at in [('head',0),('tail',plan['disk_blocks']-8)]:
            need(hashlib.sha256(phone.read('/dev/block/'+plan['disk'],at,8)).hexdigest()
                 == facts['sha256'][plan['disk']+'-gpt-'+side+'.bin'], 'GPT changed during resize; stop')
        journal('filesystem-shrunk-writing-gpt')
        write_gpt(phone, stage, plan['disk'], plan['disk_blocks'], 'head.bin', 'tail.bin', head, tail)
        receipt['layout_installed'] = True; journal('layout-installed-awaiting-android-reboot')
        print('Layout read back correctly. Android slot unchanged. Reboot Android and verify its data before install-images.')
        return
    need(receipt.get('layout_installed'), 'apply-layout and reboot/check Android first')
    live_check(phone, plan, facts, args.layout, True)
    need(args.bundle is not None and args.service is not None, 'provide bundle and switch-service directories')
    artifacts = json.loads((args.bundle/'artifacts.json').read_text())
    pending = json.loads((args.service/'install.pending.json').read_text())
    need(pending['install_id'].startswith(plan['darwin']['unique']+':'), 'service belongs to another installation')
    if args.action == 'install-images':
        need(not receipt.get('images_installed'), 'images already installed; refusing to erase iOS data')
        validate_artifacts(artifacts, args.bundle, args.service, pending, plan, facts)
        boot = '/dev/block/by-name/boot'+plan['ios_slot']
        need(phone.text('sha256sum '+boot).split()[0] == facts['sha256']['boot'+plan['ios_slot']+'.img'],
             'inactive Android boot changed since backup; refusing to overwrite it')
        old_boot = bytearray(facts['partitions']['boot'+plan['ios_slot']]['bytes'])
        loader = (args.service/'loader-padded.img').read_bytes()
        old_boot[:len(loader)] = loader
        need(hashlib.sha256(old_boot).hexdigest() == pending['ios_boot_sha256'], 'inactive boot expected checksum mismatch')
        need(phone.text('[ ! -e /data/adb/hakios ] && echo absent') == 'absent', 'existing installation service; stop before writes')
        need(digest(artifacts['system']) == artifacts['system_sha256'], 'system image changed')
        need(digest(args.bundle/'boot-slot-0.bin') == artifacts['bundle_sha256'], 'boot bundle changed')
        need(digest(args.service/'control') == pending['control_sha256'], 'switch service changed')
        files = {'system.apfs': Path(artifacts['system']), 'bundle.bin': args.bundle/'boot-slot-0.bin',
                 'empty-block.bin': args.bundle/'empty-block.bin', 'loader.img': args.service/'loader-padded.img'}
        for name in ('control','install.pending.json','ios-gpt-head.bin','ios-gpt-tail.bin'):
            files[name] = args.service/name
        print('Image preflight passed; staging System APFS and boot bundle over USB', flush=True)
        stage = phone.stage(files, plan['darwin']['unique']+'-images')
        dev = '/dev/block/by-name/darwin'
        need(phone.text('readlink -f '+dev) == f'/dev/block/{plan["disk"]}{plan["darwin"]["partn"]}', 'unexpected darwin node')
        need(int(phone.text('blockdev --getsize64 '+dev)) == (plan['darwin']['last']-plan['darwin']['first']+1)*BS,
             'unexpected darwin size')
        journal('writing-only-darwin-and-inactive-boot')
        phone.root(f'dd if={stage}/system.apfs of={dev} bs=4096 conv=notrunc,fsync', timeout=600)
        for block in [artifacts['bundle_block'], artifacts['previous_header_block'], artifacts['boot_state_block']] + artifacts['var_header_blocks']:
            phone.root(f'dd if={stage}/empty-block.bin of={dev} bs=4096 seek={block} count=1 conv=notrunc,fsync')
        start = artifacts['bundle_block']
        phone.root(f'dd if={stage}/bundle.bin of={dev} bs=4096 skip=1 seek={start+1} conv=notrunc,fsync', timeout=300)
        phone.root(f'dd if={stage}/bundle.bin of={dev} bs=4096 count=1 seek={start} conv=notrunc,fsync')
        need(phone.range_hash(dev, 0, artifacts['system_blocks']) == artifacts['system_sha256'], 'system readback failed')
        need(phone.range_hash(dev, start, artifacts['bundle_bytes']//BS) == artifacts['bundle_sha256'], 'bundle readback failed')
        boot = '/dev/block/by-name/boot'+plan['ios_slot']
        phone.root(f'dd if={stage}/loader.img of={boot} bs=4096 conv=notrunc,fsync')
        need(phone.text('sha256sum '+boot).split()[0] == pending['ios_boot_sha256'], 'inactive boot readback failed')
        phone.root(f'''set -eu
[ ! -e /data/adb/hakios ]
mkdir -m 700 /data/adb/hakios
for f in control empty-block.bin ios-gpt-head.bin ios-gpt-tail.bin; do cp {stage}/$f /data/adb/hakios/$f; done
cp {stage}/install.pending.json /data/adb/hakios/install.json
chmod 600 /data/adb/hakios/*
chmod 700 /data/adb/hakios/control
''')
        receipt['images_installed'] = True; journal('images-installed-switching-disabled-until-tested')
        print('Images read back correctly. Android remains active; real standalone boot/retention test required.')
    elif args.action == 'update-boot':
        need(receipt.get('images_installed'), 'install images before updating boot')
        validate_artifacts(artifacts,args.bundle,args.service,pending,plan,facts)
        need(digest(args.bundle/'boot-slot-0.bin') == artifacts['bundle_sha256'], 'boot bundle changed')
        need(digest(args.service/'control') == pending['control_sha256'], 'switch service changed')
        need(phone.text('sha256sum /dev/block/by-name/boot'+plan['ios_slot']).split()[0]
             == pending['ios_boot_sha256'], 'boot loader changed; this action only updates the iOS boot bundle')
        need(phone.range_hash('/dev/block/by-name/darwin',0,artifacts['system_blocks'])
             == artifacts['system_sha256'], 'installed system does not match update')
        need(phone.text('stat -c %u:%a /data/adb/hakios') == '0:700', 'unsafe installation directory')
        stage = phone.stage({'bundle.bin':args.bundle/'boot-slot-0.bin',
                             'empty-block.bin':args.bundle/'empty-block.bin',
                             'control':args.service/'control', 'install.json':args.service/'install.pending.json'},
                            plan['darwin']['unique']+'-images')
        start = artifacts['bundle_block']
        journal('updating-ios-boot-bundle-preserving-system-and-data-slots')
        phone.root(f'dd if={stage}/empty-block.bin of=/dev/block/by-name/darwin bs=4096 seek={start} count=1 conv=notrunc,fsync')
        phone.root(f'dd if={stage}/bundle.bin of=/dev/block/by-name/darwin bs=4096 skip=1 seek={start+1} conv=notrunc,fsync')
        phone.root(f'dd if={stage}/bundle.bin of=/dev/block/by-name/darwin bs=4096 count=1 seek={start} conv=notrunc,fsync')
        need(phone.range_hash('/dev/block/by-name/darwin',start,artifacts['bundle_bytes']//BS)
             == artifacts['bundle_sha256'], 'updated boot bundle readback failed')
        phone.root(f'set -eu; rm -f /data/adb/hakios/verified; cp {stage}/control /data/adb/hakios/control; '
                   f'cp {stage}/install.json /data/adb/hakios/install.json; '
                   'chmod 700 /data/adb/hakios/control; chmod 600 /data/adb/hakios/install.json')
        receipt['verified'] = False; journal('boot-bundle-updated-awaiting-real-validation')
        print('Boot bundle updated and read back; system and data slots preserved; APK disabled until validated again.')
    elif args.action == 'test-standalone':
        need(receipt.get('images_installed'), 'images must be installed before a standalone test')
        need(phone.text('sha256sum /dev/block/by-name/boot'+plan['ios_slot']).split()[0]
             == pending['ios_boot_sha256'], 'iOS boot changed')
        need(phone.text('sha256sum /data/adb/hakios/control').split()[0] == pending['control_sha256'],
             'switch service changed')
        boot_disk = facts['partitions']['boot'+plan['android_slot']]['node'].rsplit('/',1)[1].rstrip('0123456789')
        blocks = facts['gpt'][boot_disk]['blocks']
        ios_head = (args.service/'ios-gpt-head.bin').read_bytes()
        ios_tail = (args.service/'ios-gpt-tail.bin').read_bytes()
        spec = importlib.util.spec_from_file_location('switch', HERE/'persistent-switch-service.py')
        switch = importlib.util.module_from_spec(spec); spec.loader.exec_module(switch)
        expected_head, expected_tail, _, _ = switch.transition(
            (args.snapshot/(boot_disk+'-gpt-head.bin')).read_bytes(),
            (args.snapshot/(boot_disk+'-gpt-tail.bin')).read_bytes(), blocks, plan['android_slot'])
        need((ios_head,ios_tail) == (expected_head,expected_tail), 'test A/B transition differs from original')
        stage = phone.stage({'head.bin':args.service/'ios-gpt-head.bin',
                             'tail.bin':args.service/'ios-gpt-tail.bin'},plan['darwin']['unique']+'-test')
        journal('standalone-test-changing-only-boot-slot-attributes')
        write_gpt(phone,stage,boot_disk,blocks,'head.bin','tail.bin',ios_head,ios_tail)
        journal('standalone-test-awaiting-boot-and-return-to-android')
        phone.root('sync')
        subprocess.run(phone.adb+['reboot'],check=True)
        print('Standalone iOS test started; APK stays disabled until real boot, data retention and Android return are confirmed.')
    else:
        need(receipt.get('images_installed') and args.confirmed_standalone_boot_and_data_retention,
             'a real standalone boot and data-retention test must be confirmed first')
        need(phone.text('sha256sum /dev/block/by-name/boot'+plan['ios_slot']).split()[0] == pending['ios_boot_sha256'], 'iOS boot changed')
        ready = dict(pending, status='installed', verified_ios_boot=True)
        local = args.layout/'install.verified.json'; local.write_text(json.dumps(ready,indent=2)+'\n')
        marker = args.layout/'verified'; marker.write_text(ready['install_id']+'\n')
        stage = phone.stage({'install.json':local,'verified':marker},plan['darwin']['unique']+'-verified')
        phone.root(f'cp {stage}/install.json /data/adb/hakios/install.json; cp {stage}/verified /data/adb/hakios/verified; chmod 600 /data/adb/hakios/install.json /data/adb/hakios/verified')
        receipt['verified'] = True; journal('verified-ready-for-apk-preflight')
        print('APK may now run its full preflight; no boot slot changed by this command')


if __name__ == '__main__': main()
