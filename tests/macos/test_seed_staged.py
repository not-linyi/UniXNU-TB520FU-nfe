"""Only synthetic new directories. Never reads an account database or a credential."""
import contextlib
import io
from pathlib import Path
import plistlib
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[2] / 'scripts'
sys.path.insert(0, str(scripts))
seed = runpy.run_path(str(scripts / 'make-macos-data-seed.py'))


class StagedTests(unittest.TestCase):
    def test_incompatible_input(self):
        for arg in (['--skip-setup'], ['--manual-setup'], ['--auto-login'], ['--user-stdin'], ['--interactive-user'],
                    ['--user', 'dummy:fixture-only'], ['--real-name', 'QA'], ['--gib', '64']):
            with self.subTest(arg=arg), patch.object(sys, 'argv', ['seed','os','out','--stage-local-admin','--gib','48',*arg]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                seed['main']()

    def test_flags(self):
        with patch.object(sys, 'argv', ['seed','os','out','--gib','48','--stage-local-admin']), \
                patch.object(seed['os'], 'geteuid', return_value=0, create=True), \
                patch.dict(seed['main'].__globals__, {'build':lambda p,a,o: self.assertTrue(
                    a.stage_local_admin and not (a.auto_login or a.manual_setup or a.user))}):
            seed['main']()

    def test_reserved_slot_and_matching_new_account(self):
        with tempfile.TemporaryDirectory() as d, patch.object(seed['os'], 'chown', create=True):
            p = Path(d)
            ds = p/seed['DSLOCAL']
            (ds/'groups').mkdir(parents=True)
            for group in ('staff','admin'):
                (ds/'groups'/(group+'.plist')).write_bytes(plistlib.dumps({'name':[group]}))
            slot = seed['reserve_new_account'](ds)
            for name in ('Users/lapis/.skipbuddy', 'private/var/db/.AppleSetupDone', seed['SETUP_SKIP']):
                (p/name).parent.mkdir(parents=True,exist_ok=True)
                (p/name).touch()
            seed['check_staged_admin'](p,slot)
            self.assertTrue(slot.startswith(seed['RESERVATION']))
            with self.assertRaises(plistlib.InvalidFileException):
                plistlib.loads(slot)
            guid = slot[len(seed['RESERVATION']):].split(b'\0',1)[0].decode('ascii')
            for i in range(10):
                salt, entropy = seed['os'].urandom(32), seed['os'].urandom(128)
                account = seed['account_record']('lapis',guid,salt,entropy,real_name='Lapis')
                self.assertEqual(len(slot), len(account))
                self.assertEqual((account.count(salt),account.count(entropy)),(1,1))
                parsed = plistlib.loads(account)
                self.assertEqual(parsed['name'],['lapis'])
                self.assertEqual(parsed['generateduid'],[guid])
                shadow = plistlib.loads(parsed['ShadowHashData'][0])['SALTED-SHA512-PBKDF2']
                self.assertEqual((shadow['iterations'],shadow['salt'],shadow['entropy']),(50000,salt,entropy))
            with self.assertRaises(SystemExit):
                seed['reserve_new_account'](ds)
            (p/seed['KCPASSWORD']).parent.mkdir(parents=True,exist_ok=True)
            (p/seed['KCPASSWORD']).touch()
            with self.assertRaises(SystemExit):
                seed['check_staged_admin'](p,slot)


if __name__ == '__main__':
    unittest.main()
