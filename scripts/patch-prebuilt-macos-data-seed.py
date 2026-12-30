#!/usr/bin/env python3
"""Add one preset local administrator to an existing packed macOS Data seed.

This is for a seed that was already built from the matching macOS template with
--manual-setup.  It mounts that seed on macOS, writes the account through the
same on-disk dslocal format as make-macos-data-seed.py, and repacks it without
downloading or mounting the system image again.  It never enables automatic
login.  Credentials are read only from standard input and are never printed.
"""
import argparse
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid

DSLOCAL = 'private/var/db/dslocal/nodes/Default'
SETUP_SKIP = 'Library/Managed Preferences/com.apple.SetupAssistant.managed.plist'
LOGINWINDOW_PREFS = 'Library/Preferences/com.apple.loginwindow.plist'
KCPASSWORD = 'private/etc/kcpassword'
SETUP_SKIP_ITEMS = ['Accessibility', 'AdditionalPrivacySettings', 'Appearance', 'AppleID', 'AppStore', 'Biometric', 'Diagnostics',
                    'DisplayTone', 'EnableLockdownMode', 'FileVault', 'iCloudDiagnostics', 'iCloudStorage', 'Intelligence', 'Location',
                    'OSShowcase', 'Privacy', 'Restore', 'Safety', 'ScreenTime', 'Siri', 'SoftwareUpdate', 'TermsOfAddress', 'TextSize',
                    'TOS', 'TouchIDPrompt', 'UnlockWithWatch', 'Wallpaper', 'Welcome']
UID = 501
GID = 20


def fail(message):
    raise SystemExit(message)


def load_packed_ramdisk(path):
    spec = importlib.util.spec_from_file_location('packed_ramdisk', path)
    if spec is None or spec.loader is None:
        fail('cannot load packed_ramdisk.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_account():
    """Read one account object without ever putting its values in error text."""
    try:
        record = json.load(sys.stdin)
    except (OSError, ValueError):
        fail('invalid account input on standard input')
    if not isinstance(record, dict):
        fail('account input must be a JSON object')
    name, password = record.get('name'), record.get('password')
    real_name = record.get('real_name') or name
    if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,63}', name)
            or '..' in name or name in ('.', '..')):
        fail('invalid macOS short name')
    if (not isinstance(password, str) or not password or len(password) > 1024
            or any(ch in password for ch in '\x00\r\n')):
        fail('invalid password input')
    if (not isinstance(real_name, str) or not real_name.strip() or len(real_name) > 256
            or any(ord(ch) < 32 for ch in real_name)):
        fail('invalid display name input')
    return name, password, real_name


def fletcher64(data):
    lo = hi = 0
    for (word,) in struct.iter_unpack('<I', data):
        lo = (lo + word) % 0xFFFFFFFF
        hi = (hi + lo) % 0xFFFFFFFF
    c0 = 0xFFFFFFFF - ((lo + hi) % 0xFFFFFFFF)
    c1 = 0xFFFFFFFF - ((lo + c0) % 0xFFFFFFFF)
    return struct.pack('<II', c0, c1)


def set_packed_volume_uuid(path, packed_ramdisk, new):
    """Give the one APFS volume in a packed seed the UUID the kernel mounts."""
    data = bytearray(path.read_bytes())
    size, regions = packed_ramdisk.regions(data)
    if not regions or regions[0][0] or regions[0][1][32:36] != b'NXSB':
        fail('missing container superblock')
    header = regions[0][1][:4096]
    if struct.unpack_from('<IQ', header, 36) != (4096, size // 4096) or fletcher64(header[8:]) != header[:8]:
        fail('invalid container size or checksum')
    originals = set()
    for _, region in regions:
        for offset in range(0, len(region), 4096):
            block = region[offset:offset + 4096]
            if block[32:36] != b'APSB' or fletcher64(block[8:]) != block[:8]:
                continue
            originals.add(bytes(block[240:256]))
            block[240:256] = new.bytes
            block[:8] = fletcher64(block[8:])
    if len(originals) != 1:
        fail('expected exactly one APFS volume in the seed')
    path.write_bytes(data)


def unpack_sparse(source, destination, packed_ramdisk):
    blob = source.read_bytes()
    logical, extents = packed_ramdisk.regions(blob)
    with destination.open('wb') as stream:
        stream.truncate(logical)
        for offset, data in extents:
            stream.seek(offset)
            stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    destination.chmod(0o600)
    return logical, len(extents)


@contextlib.contextmanager
def mounted_apfs(image, mountpoint):
    mountpoint.mkdir(parents=True)
    attached = subprocess.run(
        ['hdiutil', 'attach', '-nobrowse', '-owners', 'on', '-readwrite', '-mountpoint', str(mountpoint),
         '-plist', str(image)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        info = plistlib.loads(attached.stdout)
    except Exception:
        fail('cannot parse hdiutil attach output')
    matches = [item for item in info.get('system-entities', []) if item.get('mount-point') == str(mountpoint)]
    if len(matches) != 1 or not matches[0].get('dev-entry'):
        fail('mounted Data volume was not uniquely identified')
    device = matches[0]['dev-entry']
    try:
        yield
    finally:
        for attempt in range(12):
            result = subprocess.run(['hdiutil', 'detach', device], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode == 0:
                break
            if attempt == 11:
                fail('cannot detach the patched Data image')
            time.sleep(2)
        else:
            fail('cannot detach the patched Data image')


def remove_volume_logs(mount):
    for name in ('.fseventsd', '.Spotlight-V100'):
        path = mount / name
        if name == '.fseventsd' and path.is_dir():
            (path / 'no_log').touch()
        for _ in range(10):
            if subprocess.run(['rm', '-rf', str(path)]).returncode == 0 and not path.exists():
                break
            time.sleep(1)
        else:
            fail('cannot remove mounted-volume state')


def write_root(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chown(path, 0, 0)
    path.chmod(mode)


def account_record(name, guid, salt, entropy, real_name):
    if len(salt) != 32 or len(entropy) != 128:
        fail('invalid credential format')
    shadow = plistlib.dumps({'SALTED-SHA512-PBKDF2': {'entropy': entropy, 'iterations': 50000, 'salt': salt}},
                            fmt=plistlib.FMT_BINARY)
    return plistlib.dumps({
        'name': [name], 'realname': [real_name], 'uid': [str(UID)], 'gid': [str(GID)], 'home': ['/Users/' + name],
        'shell': ['/bin/zsh'], 'generateduid': [guid], 'passwd': ['********'],
        'authentication_authority': [';ShadowHash;HASHLIST:<SALTED-SHA512-PBKDF2>'],
        'ShadowHashData': [shadow], '_writers_passwd': [name], '_writers_realname': [name], '_writers_hint': [name]},
        fmt=plistlib.FMT_BINARY)


def add_memberships(dslocal, name, guid):
    for group in ('admin', 'staff'):
        path = dslocal / 'groups' / (group + '.plist')
        record = plistlib.loads(path.read_bytes())
        record['users'] = [user for user in record.get('users', []) if user != name] + [name]
        record['groupmembers'] = [member for member in record.get('groupmembers', []) if member != guid] + [guid]
        write_root(path, plistlib.dumps(record, fmt=plistlib.FMT_BINARY), 0o600)


def add_user(dslocal, name, password, real_name):
    salt = os.urandom(32)
    entropy = hashlib.pbkdf2_hmac('sha512', password.encode(), salt, 50000, 128)
    guid = str(uuid.uuid4()).upper()
    record = account_record(name, guid, salt, entropy, real_name)
    write_root(dslocal / 'users' / (name + '.plist'), record, 0o600)
    add_memberships(dslocal, name, guid)
    return guid


def locate_user_template():
    candidates = (Path('/System/Library/Templates/Data/Library/User Template'), Path('/System/Library/User Template'))
    for candidate in candidates:
        if (candidate / 'Non_localized').is_dir() or (candidate / 'English.lproj').is_dir():
            return candidate
    fail('no macOS user template found on this runner')


def add_home(user_template, mount, name):
    home = mount / 'Users' / name
    home.mkdir(parents=True)
    copied = 0
    for part in ('Non_localized', 'English.lproj'):
        source = user_template / part
        if source.is_dir():
            subprocess.run(['ditto', str(source), str(home)], check=True)
            copied += 1
    if not copied:
        fail('empty macOS user template')
    (home / '.skipbuddy').touch()
    subprocess.run(['chown', '-R', f'{UID}:{GID}', str(home)], check=True)
    home.chmod(0o750)
    for private in ('Desktop', 'Documents', 'Downloads', 'Library', 'Movies', 'Music', 'Pictures'):
        if (home / private).is_dir():
            (home / private).chmod(0o700)
    permissions = user_template / '__permissions.plist'
    if permissions.is_file():
        for entry in plistlib.loads(permissions.read_bytes()):
            if entry.get('Command') != 'CHMOD':
                continue
            for path in entry.get('Paths', []):
                target = home / path.lstrip('/')
                if target.exists():
                    target.chmod(int(entry['Argument'], 8))


def ensure_no_account_or_setup(dslocal, mount):
    for relative in ('private/var/db/.AppleSetupDone', SETUP_SKIP, KCPASSWORD):
        if os.path.lexists(mount / relative):
            fail('base seed is not in the expected manual-setup state')
    users = dslocal / 'users'
    if not users.is_dir():
        fail('base seed has no local account database')
    for path in users.glob('*.plist'):
        record = plistlib.loads(path.read_bytes())
        if any(UID <= int(uid) < 65534 for uid in record.get('uid', [])):
            fail('base seed already has a regular local account')
    prefs = mount / LOGINWINDOW_PREFS
    if os.path.lexists(prefs) and 'autoLoginUser' in plistlib.loads(prefs.read_bytes()):
        fail('base seed has automatic login enabled')


def verify_result(dslocal, mount, name, password, guid):
    record_path = dslocal / 'users' / (name + '.plist')
    record = plistlib.loads(record_path.read_bytes())
    if (record.get('name') != [name] or record.get('uid') != [str(UID)] or record.get('gid') != [str(GID)]
            or record.get('home') != ['/Users/' + name] or record.get('generateduid') != [guid]):
        fail('created account record did not verify')
    if stat.S_IMODE(record_path.stat().st_mode) != 0o600:
        fail('created account record has unexpected permissions')
    shadow = plistlib.loads(record['ShadowHashData'][0])['SALTED-SHA512-PBKDF2']
    if shadow['iterations'] != 50000 or len(shadow['salt']) != 32 or len(shadow['entropy']) != 128:
        fail('created password record has unexpected parameters')
    obtained = hashlib.pbkdf2_hmac('sha512', password.encode(), shadow['salt'], shadow['iterations'], 128)
    if not hmac.compare_digest(obtained, shadow['entropy']):
        fail('created password record did not verify')
    for group in ('admin', 'staff'):
        group_record = plistlib.loads((dslocal / 'groups' / (group + '.plist')).read_bytes())
        if group_record.get('users', []).count(name) != 1 or group_record.get('groupmembers', []).count(guid) != 1:
            fail('created group membership did not verify')
    prefs = mount / LOGINWINDOW_PREFS
    if os.path.lexists(mount / KCPASSWORD):
        fail('automatic login credential unexpectedly exists')
    if os.path.lexists(prefs) and 'autoLoginUser' in plistlib.loads(prefs.read_bytes()):
        fail('automatic login unexpectedly enabled')
    if not (mount / 'private/var/db/.AppleSetupDone').is_file():
        fail('Setup Assistant completion marker missing')
    managed = mount / SETUP_SKIP
    if not managed.is_file() or plistlib.loads(managed.read_bytes()).get('SkipSetupItems') != SETUP_SKIP_ITEMS:
        fail('managed skip-setup settings did not verify')
    home = mount / 'Users' / name
    if not home.is_dir() or not (home / '.skipbuddy').is_file():
        fail('user home did not verify')
    for private in ('Desktop', 'Documents', 'Downloads', 'Library', 'Movies', 'Music', 'Pictures'):
        if (home / private).is_dir() and stat.S_IMODE((home / private).stat().st_mode) != 0o700:
            fail('private user directory permissions did not verify')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--packed-ramdisk', required=True, type=Path)
    parser.add_argument('--volume-uuid', required=True, type=uuid.UUID)
    parser.add_argument('--expected-base-sha256', required=True)
    parser.add_argument('--user-stdin', action='store_true', required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        fail('run as root to preserve Data ownership')
    if args.output.exists():
        fail('refuse to overwrite an existing output seed')
    if not re.fullmatch(r'[0-9a-f]{64}', args.expected_base_sha256):
        fail('invalid expected base digest')
    actual_base = hashlib.sha256(args.base.read_bytes()).hexdigest()
    if not hmac.compare_digest(actual_base, args.expected_base_sha256):
        fail('base seed digest mismatch')
    name, password, real_name = read_account()
    packed_ramdisk = load_packed_ramdisk(str(args.packed_ramdisk))
    user_template = locate_user_template()
    with tempfile.TemporaryDirectory(prefix='patch-macos-data-') as directory:
        work = Path(directory)
        raw = work / 'data.raw'
        mount = work / 'mnt'
        logical, extent_count = unpack_sparse(args.base, raw, packed_ramdisk)
        if logical != 48 << 30:
            fail('base seed is not the expected 48 GiB Data template')
        with mounted_apfs(raw, mount):
            dslocal = mount / DSLOCAL
            ensure_no_account_or_setup(dslocal, mount)
            guid = add_user(dslocal, name, password, real_name)
            add_home(user_template, mount, name)
            done = mount / 'private/var/db/.AppleSetupDone'
            done.touch()
            os.chown(done, 0, 0)
            done.chmod(0o644)
            write_root(mount / SETUP_SKIP,
                       plistlib.dumps({'SkipSetupItems': SETUP_SKIP_ITEMS}, fmt=plistlib.FMT_XML), 0o644)
            verify_result(dslocal, mount, name, password, guid)
            remove_volume_logs(mount)
        candidate = work / 'preset.dbr'
        packed_ramdisk.pack(raw, candidate)
        set_packed_volume_uuid(candidate, packed_ramdisk, args.volume_uuid)
        if args.output.exists():
            fail('refuse to overwrite an existing output seed')
        subprocess.run(['cp', str(candidate), str(args.output)], check=True)
    print(json.dumps(dict(account_record_verified=True, password_record_verified=True, administrator_group=True,
                          staff_group=True, home_created=True, user_template_located=True,
                          skip_setup=True, auto_login=False, volume_uuid=str(args.volume_uuid),
                          output_bytes=args.output.stat().st_size, source_digest_verified=True), sort_keys=True))


if __name__ == '__main__':
    main()
