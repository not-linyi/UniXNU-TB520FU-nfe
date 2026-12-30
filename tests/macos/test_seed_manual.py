"""Verify manual setup policy without mounting or changing any disk."""
import contextlib
import importlib.util
import io
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location('manual_seed', SCRIPTS / 'make-macos-data-seed.py')
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


class ManualSetup(unittest.TestCase):
    def test_reject_conflicting_options_before_input(self):
        for option in (['--skip-setup'], ['--auto-login'], ['--user-stdin'],
                       ['--interactive-user'], ['--user', 'example:unused'], ['--real-name', 'Example']):
            argv = ['seed', 'os', 'output', '--gib', '48', '--manual-setup', *option]
            with self.subTest(option=option), patch.object(sys, 'argv', argv), \
                    patch.object(seed.os, 'geteuid', return_value=0, create=True), \
                    patch.object(seed, 'read_account') as read, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    seed.main()
                read.assert_not_called()

    def test_no_configuration_flags_needed(self):
        argv = ['seed', 'os', 'output', '--gib', '48', '--manual-setup']
        with patch.object(sys, 'argv', argv), patch.object(seed.os, 'geteuid', return_value=0, create=True), \
                patch.object(seed, 'build') as build:
            seed.main()
        args = build.call_args.args[1]
        self.assertTrue(args.manual_setup)
        self.assertFalse(args.user or args.skip_setup or args.auto_login)

    def test_template_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            users = root / seed.DSLOCAL / 'users'
            users.mkdir(parents=True)
            (users / 'root.plist').write_bytes(plistlib.dumps({'uid': ['0']}))
            seed.check_manual_setup(root)
            for name, contents in (
                ('private/var/db/.AppleSetupDone', b''),
                (seed.SETUP_SKIP, b''),
                (seed.KCPASSWORD, b''),
                (seed.LOGINWINDOW_PREFS, plistlib.dumps({'autoLoginUser': 'example'})),
                (users / 'example.plist', plistlib.dumps({'uid': ['501']})),
            ):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
                with self.subTest(name=name), self.assertRaises(SystemExit):
                    seed.check_manual_setup(root)
                path.unlink()


if __name__ == '__main__':
    unittest.main()
