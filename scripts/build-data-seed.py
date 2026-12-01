#!/usr/bin/env python3
"""Build the writable Data seed for the payload from the iPadOS 17.7.11 (21H461) OS volume.

`unixnu build payload --data-ramdisk` wants a packed ramdisk holding one APFS
volume with the initial `/private/var` of the target OS. UniXNU ships the two
halves of this as `scripts/prepare-owner-data-fixture.py` (make the volume) and
`scripts/seed-data-grow.py` (grow an existing one), but both are pinned to the
iPadOS 17.7.11 input the project is developed against: the first refuses any
whose `sbin/launchd` does not hash to that image's, and the second grows a
packed seed this port does not have. This does the whole thing for iOS 16.5 and
prints what it made.

Every step needs macOS: `hdiutil` formats and attaches the container. Run it
there, or let `.github/workflows/data-seed.yml` run it on a hosted macOS runner.

  1. an APFS volume named OwnerData at the size asked for, holding the OS
     volume's `private/var` without `staged_system_apps`, plus the empty
     directories the userland and the kernel expect to find (notably `vm`, where
     the kernel creates its swap files and which it never creates itself)
  2. packed with DarwinBoot's DBRDISK1 writer, so only the non-zero pages travel

The container is created at its final size rather than grown into it: APFS lays
its metadata out differently at 32 MiB and at 256 MiB, and growing from the
smaller one is an extra round of attach and resize for no benefit here.

The volume UUID is new on every run, so it goes in the report and the kernel
takes whatever volume is on the seed window rather than looking one up.

Usage:
    scripts/build-data-seed.py --os-mount /Volumes/Image \\
        --output out/nx769j-data.dbr --size-mib 256
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path

MIB = 1024 * 1024
# APFS spends a noticeable part of a small container on its own metadata, so a
# seed is only worth building when the tree it holds is comfortably smaller.
FILL_LIMIT = 0.85
# Directories the Data root (the volume this seed becomes, mounted at /private/var)
# must hold even when the OS image has none, with the mode to create them with.
#
# 'vm' is not cosmetic: the kernel creates its swap files with
# `vnode_open("/private/var/vm/swapfile0", O_CREAT | O_TRUNC | ...)`
# (bsd/vm/vm_compressor_backing_file.c: vm_swapfile_open), and O_CREAT creates the
# file but never the directory, so an image without it boots with no swap at all.
# The 21H461 OS volume does ship private/var/vm (root:wheel 0755) and the seed
# inherits it; listing it here keeps the guarantee local to this builder instead
# of relying on the image.
EMPTY_DIRS = (
    ('vm', 0o755),
    ('keybags', 0o755),
    ('mobile/tmp', 0o755),
    ('tmp', 0o1777),
    ('run', 0o755),
)
# Modes reapplied to directories whether or not the image shipped them. Only the
# two the boot depends on are here: 'tmp' must be the sticky world-writable scratch
# space, and 'vm' must be Apple's 0755. Everything else keeps the image's mode --
# notably 'run', which 21H461 ships as 0775 root:daemon.
FORCED_MODES = (('tmp', 0o1777), ('vm', 0o755))
# Copied into the seed but huge and replaceable on first boot.
SKIP_DIRS = ('staged_system_apps',)

# Preference and launchd files the reference port (UniXNU-merlinx, MT6768) ships in its Data seed.
# Without them the boot stops before the home screen: watchdogd kills a slow user space, Setup
# Assistant keeps purplebuddy in front of SpringBoard, and backboardd asks for framebuffer
# features this board does not implement. Entries are (path, uid, gid, mode, plist content).
SEED_FILES = (
    #
    # UniXNU main (docs/guide/skip-setup.md, scripts/seed-data-skip-setup.py) is the authority.
    # The Data seed carries the OS private/var tree plus exactly these preference files; the job
    # policy itself belongs to BootProgress (sheng-disable-watchdogd / sheng-disable-jobs), which
    # writes /private/var/db/com.apple.xpc.launchd/disabled.plist at boot.  We still provide that
    # plist in the seed because this board does not link BootProgress yet, but only with the jobs the
    # main-branch guide says block the first boot -- no display/render services.
    #
    ('db/com.apple.xpc.launchd/disabled.plist', 0, 0, 0o644, {
        'com.apple.identityservicesd': True,
        'com.apple.locationd': True,
        'com.apple.CommCenter': True,
        'com.apple.iconservices.iconservicesagent': True,
        'com.apple.watchdogd': True,
        'com.apple.bluetoothd': True,
        'com.apple.coreduetd': True,
    }),
    #
    # The 501 file is the mobile user's domain, and it is the one that matters for the services that keep
    # respawning: measured on sr69, bluetoothd launched 98 times, fairplayd.A2 62 and com.apple.datamigrator
    # 14, all with ppid 1, while the three labels above sat at one launch each.  The system-domain plist
    # lists bluetoothd too and it makes no difference, which is what identified the domain as the problem:
    # these are user-domain jobs, so they belong here.  Denying their exec is not enough -- launchd simply
    # SIGKILLs and respawns them, 98 times in 40 minutes -- so the job has to be disabled instead.
    ('db/com.apple.xpc.launchd/disabled.501.plist', 0, 0, 0o644, {
        'com.apple.ScreenTimeAgent': True,
        'com.apple.dmd': True,
        'com.apple.UsageTrackingAgent': True,
        #
        # sr80 measured what the stall is made of: the failing services exit in 0.2-0.6 s and launchd's default
        # ThrottleInterval puts 10 s between attempts, so a client waits out about 140 cycles.  fairplayd.A2 is
        # the largest churn (55 launches) and the first candidate for the service SpringBoard waits for, so this
        # seed disables it alone -- bluetoothd stays enabled, because disabling that stalled the boot at two
        # processes.
        'com.apple.fairplayd': True,
        'com.apple.fairplayd.A2': True,
    }),
    ('mobile/Library/Preferences/com.apple.migration.plist', 501, 501, 0o600, {
        'LastSystemVersion': '21H461',
        'DMUserDataDisposition': {'SyntheticDidUpgrade': False, 'buildVersion': '21H461'},
    }),
    ('mobile/Library/Preferences/com.apple.springboard.plist', 501, 501, 0o600, {
        'BKNoWatchdogs': True,
        'FBLaunchWatchdogExceptions': {'com.apple.purplebuddy': 100.0},
        'MCForceShowCloudConfigurationUI': False,
        # main's --no-auto-dim: a board without input would turn the display off after ~30 s.
        'SBDisableAutoDim': True,
        'SBDontDimOrLockOnAC': True,
        'SBDisableIdleSleep': True,
    }),
    ('mobile/Library/Preferences/com.apple.purplebuddy.plist', 501, 501, 0o600, {
        'SetupDone': True,
        'SetupFinishedAllSteps': True,
        'SetupVersion': 11,
        'daemonizeNeedsToRun': False,
    }),
    ('mobile/Library/Preferences/com.apple.purplebuddy.notbackedup.plist', 501, 501, 0o600, {
        'ShouldRunDiagnosticsMiniBuddy': False,
        'ShouldRunHSA2MiniBuddy': False,
        'ShouldRunKeychainSyncMiniBuddy': False,
        'ShouldRunMesaMiniBuddy': False,
        'ShouldRunPaymentMiniBuddy': False,
        'ShouldRunStandardMiniBuddy': False,
        'SilentICDPUpgrade': False,
    }),
    ('mobile/Library/Preferences/com.apple.managedconfiguration.notbackedup.plist',
        501, 501, 0o600, {
        'LockdownActivationIndicatesCloudConfigurationAvailable': False,
    }),
)

def write_seed_files(root: Path) -> int:
    """Write SEED_FILES under root; returns how many were written."""
    written = 0
    for relative, uid, gid, mode, content in SEED_FILES:
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('wb') as stream:
            plistlib.dump(content, stream)
        os.chmod(destination, mode)
        try:
            os.chown(destination, uid, gid)
        except PermissionError:
            # Ownership needs root; the mode and contents are what the boot depends on.
            pass
        written += 1
    return written


def fail(message: str) -> None:
    # The workflow runner turns this into a run annotation, which is the one
    # part of a failed run that is readable without repository access.
    print(f'::error title=build-data-seed::{message}', flush=True)
    raise SystemExit('build-data-seed: ' + message)


def step(message: str) -> None:
    print(f'build-data-seed: {message}', flush=True)


def run(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def packed_ramdisk(unixnu: Path | None):
    """DarwinBoot's DBRDISK1 writer.

    It lives in the DarwinBoot component, which is a submodule of UniXNU rather
    than part of it, so either the UniXNU checkout or the component on its own
    is accepted -- `git submodule update --init drivers/DarwinBoot` is enough,
    and cloning every other submodule for one file is not.
    """
    candidates = []
    for root in (unixnu, Path('../UniXNU'), Path('../DarwinBoot'),
                 Path.home() / 'build/UniXNU'):
        if root is None:
            continue
        candidates += [root / 'drivers/DarwinBoot/Test', root / 'Test', root]
    for module in candidates:
        if (module / 'packed_ramdisk.py').is_file():
            sys.path.insert(0, str(module))
            import packed_ramdisk
            return packed_ramdisk
    fail('packed_ramdisk.py not found. Point --unixnu at a UniXNU checkout whose '
         'drivers/DarwinBoot submodule is initialised, or at the DarwinBoot repo itself')


def check_mount(source: Path) -> int:
    """Refuse a mount that is not an OS volume, and report its launchd hash."""
    launchd = source / 'sbin/launchd'
    var = source / 'private/var'
    if not launchd.is_file():
        fail(f'{source} has no sbin/launchd; mount the IPSW OS volume, not another one')
    if not var.is_dir():
        fail(f'{source} has no private/var; there is no initial var tree to seed with')
    digest = hashlib.sha256(launchd.read_bytes()).hexdigest()
    entries = sum(1 for _ in var.rglob('*'))
    if entries < 2:
        fail(f'{var} holds {entries} entries, which is not an initial var tree')
    return digest


def copy_var(source: Path, target: Path) -> tuple[int, int]:
    """The OS volume's private/var, minus the directories that only bloat the seed."""
    count = total = 0
    for current, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        destination = target / Path(current).relative_to(source)
        destination.mkdir(parents=True, exist_ok=True)
        os.chmod(destination, stat.S_IMODE(Path(current).stat().st_mode))
        for name in list(dirs) + files:
            here, there = Path(current) / name, destination / name
            if here.is_symlink():
                there.symlink_to(os.readlink(here))
                if name in dirs:
                    dirs.remove(name)
            elif here.is_file():
                shutil.copy2(here, there)
                count += 1
                total += here.stat().st_size
    return count, total


def create_empty_dirs(root: Path) -> list:
    """Create EMPTY_DIRS under root; returns their names.

    Runs after copy_var, so a directory the OS image already provides keeps its
    contents and its mode (the image's `run` is 0775 root:daemon) and only a new
    one gets the mode from EMPTY_DIRS. FORCED_MODES then reapplies the two modes
    the boot depends on.
    """
    created = []
    for name, mode in EMPTY_DIRS:
        directory = root / name
        existed = directory.is_dir()
        directory.mkdir(parents=True, exist_ok=True)
        if not existed:
            os.chmod(directory, mode)
        created.append(name)
    for name, mode in FORCED_MODES:
        os.chmod(root / name, mode)
    return created


def attached_device(attach: dict) -> str:
    return attach['system-entities'][0]['dev-entry']


def tree_bytes(source: Path) -> int:
    """How much of private/var would actually be copied."""
    total = 0
    for current, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        for name in files:
            here = Path(current) / name
            if here.is_file() and not here.is_symlink():
                total += here.stat().st_size
    return total


def verify_container(image: Path, size_mib: int) -> int:
    """The image must start with an APFS container that fills it."""
    with image.open('rb') as stream:
        header = stream.read(4096)
    if header[32:36] != b'NXSB':
        fail('the image does not start with an APFS container')
    block_size = int.from_bytes(header[36:40], 'little')
    blocks = int.from_bytes(header[40:48], 'little')
    target = size_mib * MIB
    if block_size != 4096 or blocks * block_size > target or blocks * block_size < target - 64 * MIB:
        fail(f'the container is {blocks * block_size} bytes, not the {target} asked for')
    return blocks * block_size


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--os-mount', type=Path, required=True,
                        help='the IPSW OS volume, mounted read-only')
    parser.add_argument('--output', type=Path, required=True,
                        help='where to write the packed seed (.dbr)')
    parser.add_argument('--size-mib', type=int, default=256,
                        help='Data container size in MiB (default 256, a RAM seed)')
    parser.add_argument('--unixnu', type=Path, default=None,
                        help='the UniXNU checkout holding drivers/DarwinBoot/Test/packed_ramdisk.py')
    parser.add_argument('--work', type=Path, default=None,
                        help='scratch directory (default: beside --output)')
    args = parser.parse_args()

    if args.size_mib < 32:
        fail(f'--size-mib {args.size_mib} is too small to hold an APFS container')
    if args.output.exists():
        fail(f'{args.output} exists; this tool never overwrites a seed')

    source = args.os_mount.resolve()
    if not source.is_dir():
        fail(f'{source} is not a directory')
    step(f'checking {source} is an iOS OS volume')
    launchd_hash = check_mount(source)

    tree = source / 'private/var'
    needed = tree_bytes(tree)
    budget = args.size_mib * MIB
    step(f'private/var holds {needed} bytes to copy; the container is {budget} bytes')
    if needed > budget * FILL_LIMIT:
        fail(f'private/var is {needed} bytes and --size-mib {args.size_mib} gives {budget} '
             f'before APFS metadata; raise --size-mib')

    args.output.parent.mkdir(parents=True, exist_ok=True)
    work = (args.work or args.output.parent / 'data-seed-work').resolve()
    work.mkdir(parents=True, exist_ok=True)
    image = work / 'owner-data.cdr'
    mount = work / 'mount'
    if image.exists():
        fail(f'{image} exists; clear the scratch directory first')
    packer = packed_ramdisk(args.unixnu.resolve() if args.unixnu else None)

    step(f'creating a {args.size_mib} MiB APFS OwnerData volume at {image}')
    run('hdiutil', 'create', '-size', f'{args.size_mib}m', '-layout', 'NONE', '-fs', 'APFS',
        '-volname', 'OwnerData', '-type', 'UDTO', str(image))
    if not image.is_file():
        fail(f'hdiutil did not write {image}')
    mount.mkdir(exist_ok=True)
    attached = plistlib.loads(subprocess.check_output(
        ['hdiutil', 'attach', '-nobrowse', '-owners', 'off', '-mountpoint', str(mount),
         '-plist', str(image)]))
    device = attached_device(attached)
    volume_uuid = None
    try:
        volumes = [e for e in attached['system-entities'] if e.get('mount-point') == str(mount)]
        if len(volumes) != 1:
            fail('expected exactly one newly formatted scratch volume')
        info = plistlib.loads(subprocess.check_output(
            ['diskutil', 'info', '-plist', volumes[0]['dev-entry']]))
        volume_uuid = info['VolumeUUID']
        step('copying private/var into the seed')
        count, total = copy_var(source / 'private/var', mount)
        empty_dirs = create_empty_dirs(mount)
        step(f'created {len(empty_dirs)} expected directories: {" ".join(empty_dirs)}')
        step('writing the preference and launchd files the boot needs')
        seed_files = write_seed_files(mount)
        extra_job = 'ngpu/daemons/com.apple.iomfb_fdr_loader.plist'
        extra_job_path = mount / extra_job
        extra_job_path.parent.mkdir(parents=True, exist_ok=True)
        with extra_job_path.open('wb') as stream:
            plistlib.dump({
                'Label': 'com.apple.iomfb_fdr_loader',
                'RunAtLoad': True,
                'ProgramArguments': [
                    '/usr/bin/hidutil', 'dump', 'system', '-o',
                    '/private/var/tmp/hid-state.txt', '-f', 'text',
                ],
            }, stream)
        seed_files += 1
        print(f'seed extra job: {extra_job}', flush=True)
        extra_manifest = 'ngpu/xpc/launchd.plist'
        extra_manifest_path = mount / extra_manifest
        extra_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(__file__).resolve().parents[1] / 'seed' / extra_manifest,
                     extra_manifest_path)
        seed_files += 1
        print(f'seed extra manifest: {extra_manifest}', flush=True)
    finally:
        subprocess.run(['hdiutil', 'detach', device], check=True)

    container_bytes = verify_container(image, args.size_mib)
    step('packing the seed')
    metadata = packer.pack(image, args.output)

    report = {
        'os_mount': str(source),
        'os_launchd_sha256': launchd_hash,
        'volume_uuid': volume_uuid,
        'size_mib': args.size_mib,
        'container_bytes': container_bytes,
        'files': count,
        'file_bytes': total,
        'seed_files': seed_files,
        'empty_dirs': empty_dirs,
        'skipped_dirs': list(SKIP_DIRS),
        'output': str(args.output),
        'output_sha256': hashlib.sha256(args.output.read_bytes()).hexdigest(),
        'output_bytes': args.output.stat().st_size,
        'hardware_tested': False,
        **metadata,
    }
    report_path = Path(str(args.output) + '.json')
    report_path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))
    print(f'\nbuild-data-seed: {args.output} ({args.output.stat().st_size} bytes)')
    print(f'  Data volume UUID {volume_uuid}')
    print(f'  pass it as: ./unixnu build payload --data-ramdisk {args.output}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as error:  # noqa: BLE001 - the annotation is the point
        print(f'::error title=build-data-seed::{type(error).__name__}: {error}', flush=True)
        raise
