#!/bin/bash
# Prepare a small boot volume for the already-built, prepared system.apfs on UFS.
# This only writes build artifacts, never the phone.
set -euo pipefail
DEVICE_DIR=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$DEVICE_DIR/../.." && pwd)
export PERSISTENT_PREPARED=1
python3 "$DEVICE_DIR/prepare.py" userland
source "$ROOT/xnu-env.sh"
U="$ROOT/out/redmi-k40/userland-build/userland"
OUT="$ROOT/out/redmi-k40/persistent"
mkdir -p "$OUT"
cd "$U"
CC=(xnu-clang -arch arm64 -Os -static -nostdlib -ffreestanding -fno-stack-protector -fno-builtin -Wall -Wextra)
LD=(-Wl,-e,_start -Wl,-pagezero_size,0x100000000)
"${CC[@]}" -Ilibmini -c libmini/mini.c -o "$OUT/mini.o"
"${CC[@]}" -c libmini/start.S -o "$OUT/start.o"
for name in init persistent_stage0 persistent_bootok var_store; do
    "${CC[@]}" -Ilibmini "${LD[@]}" -o "$OUT/$name" "src/$name.c" "$OUT/mini.o" "$OUT/start.o"
done
python3 - "$U" "$OUT" "$ROOT" <<'PY'
from pathlib import Path
import plistlib, shutil, subprocess, sys
u, out, root = map(Path, sys.argv[1:])
boot = out / 'boot-root'
if boot.exists(): shutil.rmtree(boot)
shutil.copytree(u / 'root', boot, symlinks=True)
for path in ('dev', 'redwood', 'flash', 'private/var', 'private/preboot'):
    (boot / path).mkdir(parents=True, exist_ok=True)
shutil.copy2(out / 'persistent_stage0', boot / 'sbin/launchd')
shutil.copy2(out / 'init', boot / 'sbin/init')
shutil.copy2(out / 'var_store', boot / 'bin/var_store')
shutil.copy2(out / 'persistent_bootok', boot / 'bin/persistent_bootok')
# Audio is initialized before init switches root, so its firmware must be in the small boot volume.
for p in (root / 'fw-audio').glob('adsp.*'):
    shutil.copy2(p, boot / 'fw' / p.name)
job = boot / 'LaunchDaemons/com.hakios.varstore.plist'
config = plistlib.loads(job.read_bytes()); config['ProgramArguments'] = ['/redwood/bin/var_store', 'watch', '60']
job.write_bytes(plistlib.dumps(config))
job = boot / 'LaunchDaemons/com.hakios.persistent-bootok.plist'
job.write_bytes(plistlib.dumps(dict(Label='com.hakios.persistent-bootok', RunAtLoad=True,
    ProgramArguments=['/redwood/bin/persistent_bootok'], StandardOutPath='/dev/console', StandardErrorPath='/dev/console')))
assert not (boot / 'fw/network').exists(), 'Do not embed Wi-Fi credentials in the persistent image'
subprocess.run([sys.executable, str(root / 'tools/apfs/mkapfs.py'), '-z', '--plain', 'fw',
                '-o', str(out / 'boot.apfs'), 'Boot=' + str(boot)], check=True)
print('Persistent boot image:', out / 'boot.apfs')
PY
