#!/usr/bin/env python3
"""Offline recovery planner: validate paired boot-LUN GPTs; emit only headers/table.
Never talks to a phone. Reject changes beyond paired slot type GUIDs and boot attributes.
"""
import argparse, hashlib, importlib.util, json, struct
from pathlib import Path
spec=importlib.util.spec_from_file_location('layout',Path(__file__).with_name('persistent-layout.py'))
layout=importlib.util.module_from_spec(spec);spec.loader.exec_module(layout)

def prepare(snapshot,current,out):
    facts=json.loads((snapshot/'device.json').read_text())
    disk=facts['partitions']['boot'+facts['slot']]['node'].rsplit('/',1)[1].rstrip('0123456789')
    blocks=facts['gpt'][disk]['blocks']; old=[]; live=[]
    for side in ('head','tail'):
        name=f'{disk}-gpt-{side}.bin'; data=(snapshot/name).read_bytes()
        layout.require(hashlib.sha256(data).hexdigest()==facts['sha256'][name],'backup checksum mismatch')
        old.append(data);live.append((current/name).read_bytes())
    a,b=layout.paired_gpt(*old,blocks);c,d=layout.paired_gpt(*live,blocks)
    for original,now,og,ng in zip(old,live,(a,b),(c,d)):
        h1=bytearray(original[og['header_at']:og['header_at']+4096])
        h2=bytearray(now[ng['header_at']:ng['header_at']+4096])
        for off in (16,88):h1[off:off+4]=h2[off:off+4]=bytes(4)
        layout.require(h1==h2,'disk identity or geometry changed; refuse recovery')
    names={e['name']:e['index'] for e in a['entries']};changed=[]
    for i in range(a['count']):
        x=a['table'][i*128:(i+1)*128];y=c['table'][i*128:(i+1)*128]
        if x==y:continue
        name=x[56:128].decode('utf-16le').split('\0')[0]
        layout.require(name.endswith(('_a','_b')),'non-slot partition changed')
        partner=name[:-1]+('b' if name[-1]=='a' else 'a')
        layout.require(partner in names,'missing slot pair')
        other=a['table'][names[partner]*128:(names[partner]+1)*128]
        layout.require(y[:16] in (x[:16],other[:16]),'unexpected partition type GUID')
        layout.require(x[16:48]==y[16:48] and x[56:]==y[56:],'partition bounds, unique GUID or name changed')
        if name in ('boot_a','boot_b'):
            layout.require(x[48:54]==y[48:54] and x[55:56]==y[55:56],'unexpected boot attribute change')
        else:layout.require(x[48:56]==y[48:56],'unexpected non-boot attribute change')
        changed.append(name)
    out.mkdir(parents=True,exist_ok=False);writes=[]
    for filename,data,lba in [('table.bin',a['table'],a['offset']//4096),
                              ('primary-header.bin',old[0][4096:8192],1),
                              ('backup-header.bin',old[1][7*4096:8*4096],blocks-1)]:
        (out/filename).write_bytes(data)
    # Backup first, primary last; never write protective MBR or partition content.
    for name,lba in [('table.bin',blocks-8+b['offset']//4096),('backup-header.bin',blocks-1),
                     ('table.bin',a['offset']//4096),('primary-header.bin',1)]:
        writes.append(dict(file=name,lba=lba,bytes=(out/name).stat().st_size))
    for side,original,now,og,ng in zip(('head','tail'),old,live,(a,b),(c,d)):
        target=bytearray(now);target[ng['offset']:ng['offset']+len(a['table'])]=a['table']
        target[ng['header_at']:ng['header_at']+4096]=original[og['header_at']:og['header_at']+4096]
        (out/f'expected-{side}.bin').write_bytes(target)
    info=dict(disk=disk,blocks=blocks,changed_slot_entries=changed,writes=writes)
    (out/'repair.json').write_text(json.dumps(info,indent=2)+'\n')
    return info

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('snapshot','current','out'):p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args();r=prepare(args.snapshot,args.current,args.out)
    print(f"Validated {len(r['changed_slot_entries'])} slot entries; emitted headers/table only. No device writes.")
