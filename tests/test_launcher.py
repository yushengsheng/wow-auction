"""Exercise the actual Windows VBS entry without opening the app or the game."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'nt' and shutil.which('cscript.exe') and shutil.which('pythonw.exe'),
                     'Windows Script Host and pythonw are required')
class LauncherTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get('WAA_LAUNCHER_TEST_ROOT', ROOT / '测试文件夹' / 'launcher-tests'))
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='launcher-', dir=base)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / '中文 空格'
        self.path.mkdir()
        self.script = self.path / '启动助手.vbs'
        shutil.copy2(ROOT / '启动助手.vbs', self.script)
        self.env = dict(os.environ, TEMP=str(self.path), TMP=str(self.path))

    def run_launcher(self):
        result = subprocess.run([shutil.which('cscript.exe'), '//nologo', str(self.script)],
                                cwd=self.path.parent, env=self.env, capture_output=True,
                                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)

    def source_fixture(self):
        (self.path / 'desktop.py').write_text(
            "from pathlib import Path\nimport json,sys\n"
            "p=Path(__file__).resolve().parent\n"
            "(p/'started.json').write_text(json.dumps({'cwd':str(Path.cwd()),"
            "'source':str(Path(__file__).resolve()),'no_bytecode':sys.dont_write_bytecode}),encoding='utf-8')\n",
            encoding='utf-8')

    def verify_source_started(self, source_name='desktop.py'):
        marker = self.path / 'started.json'
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(marker.exists(), 'VBS did not dispatch the current source')
        result = json.loads(marker.read_text('utf-8'))
        self.assertEqual(Path(result['cwd']), self.path)
        self.assertEqual(Path(result['source']), self.path / source_name)
        self.assertTrue(result['no_bytecode'])

    def test_updated_source_wins_over_old_executable(self):
        self.source_fixture()
        (self.path / 'WoWAuctionAssist.exe').write_bytes(b'old executable must not run')
        self.run_launcher()
        self.verify_source_started()

    def test_new_main_entry_wins_over_legacy_source(self):
        self.source_fixture()
        (self.path / 'desktop.py').rename(self.path / 'main.py')
        (self.path / 'desktop.py').write_text("raise RuntimeError('legacy source must not run')", encoding='utf-8')
        self.run_launcher()
        self.verify_source_started('main.py')

    def test_portable_executable_still_launches_without_source(self):
        # This inert Windows utility exits without touching any application data.
        executable = self.path / 'WoWAuctionAssist.exe'
        shutil.copy2(Path(os.environ['SystemRoot']) / 'System32/where.exe',
                     executable)
        self.run_launcher()
        deadline = time.monotonic() + 5
        while True:
            try:
                with executable.open('ab'):
                    break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)


if __name__ == '__main__':
    unittest.main()
