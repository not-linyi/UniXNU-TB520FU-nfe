"""Fetch the pinned OS member for the TB520FU 26C5035r Data template on an ephemeral Mac."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import shutil
import subprocess
import time
import tomllib
import urllib.request


URL = ('https://updates.cdn-apple.com/2026FallSeed/53df7654-4865-4259-8dae-30177b76f104/'
       'UniversalMac_27.3_26C5035r_Restore.ipsw')
ARCHIVE_SIZE = 27206093542
OFFSET = 4790822099
LENGTH = 11408506880
CHUNK = 16 << 20
OS_BYTES = 14493417472
MEMBER_SHA256 = 'b7dbb5c6c3ee18ba43fcccb2e865aee008e4388f634bcfbd611b93bf9907d434'
OS_SHA256 = '40d8282eb8650da9b4d7437a981764c48d47ee4bdc5b8b362248f25ecbce0e70'


def read_member(start):
    first = OFFSET + start
    n = min(CHUNK, LENGTH - start)
    last = first + n - 1
    req = urllib.request.Request(URL, headers={'Range': f'bytes={first}-{last}',
                                               'Accept-Encoding': 'identity', 'User-Agent': 'UniXNU'})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=65) as response:
                if (response.status != 206 or not response.geturl().startswith('https://updates.cdn-apple.com/')
                        or response.headers.get('Content-Range') != f'bytes {first}-{last}/{ARCHIVE_SIZE}'):
                    raise ValueError('unexpected IPSW range')
                block = response.read(n + 1)
                if len(block) != n:
                    raise ValueError('incomplete IPSW range')
                return block
        except (OSError, ValueError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def verify(path, length, expected):
    with path.open('rb') as stream:
        if path.stat().st_size != length or hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
            raise ValueError(f'unexpected {path.name} size or digest')


def main():
    board = tomllib.loads(Path('board.toml').read_text())
    if (board['board']['name'] != 'tb520fu' or board['board']['os_profile'] != 'macos-27.3-26C5035r'
            or board['payload']['runtime']['build'] != '26C5035r'):
        raise ValueError('unexpected device profile')
    member = Path('141-22233-021.dmg.aea')
    image = member.with_suffix('')
    if image.exists() or shutil.disk_usage('.').free < OS_BYTES + (52 << 30):
        raise ValueError('need a new directory with space for the OS and a full-size Data volume')
    with member.open('xb') as target, ThreadPoolExecutor(max_workers=5) as pool:
        for start in range(0, LENGTH, 10 * CHUNK):
            offsets = range(start, min(start + 10 * CHUNK, LENGTH), CHUNK)
            for block in pool.map(read_member, offsets):
                target.write(block)
            if start % (80 * CHUNK) == 0:
                print('Received MiB', target.tell() >> 20, flush=True)
    verify(member, LENGTH, MEMBER_SHA256)
    with open('extract.log', 'xb') as log:
        subprocess.run(['./ipsw', 'fw', 'aea', str(member.absolute()), '-o', str(Path.cwd()), '--no-color'],
                       check=True, timeout=900, stdout=log, stderr=subprocess.STDOUT)
    verify(image, OS_BYTES, OS_SHA256)
    member.unlink()
    print('Verified the 26C5035r system image')


if __name__ == '__main__':
    main()
