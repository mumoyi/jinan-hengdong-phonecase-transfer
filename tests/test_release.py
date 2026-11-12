import ctypes
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
import build_release as release
from desktop_launcher import require_webview_runtime


def hashes(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in path.rglob('*') if p.is_file()}


def artifacts(root, text):
    root.mkdir(parents=True, exist_ok=True)
    (root / release.NAME).mkdir()
    (root / release.NAME / (release.NAME + '.exe')).write_text(text)
    for name in release.OUTPUTS[1:]:
        (root / name).write_text(text)


class ReleaseTests(unittest.TestCase):
    def test_repeated_publish_replaces_fixed_names_without_old_residue(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); out = root / 'release'
            artifacts(out, 'old')
            (out / release.NAME / 'old-source.py').write_text('old')
            (out / 'unrelated-history.zip').write_text('keep')
            for revision in ['one', 'two']:
                stage = root / revision
                artifacts(stage, revision)
                release.publish(stage, out)
                self.assertEqual((out / release.ARCHIVE).read_text(), revision)
                self.assertFalse((out / release.NAME / 'old-source.py').exists())
                self.assertFalse((stage / 'previous').exists())
            self.assertEqual((out / 'unrelated-history.zip').read_text(), 'keep')
            self.assertEqual({p.name for p in out.iterdir()}, set(release.OUTPUTS) | {'unrelated-history.zip'})

    def test_replacement_failure_restores_entire_previous_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); out = root / 'release'; stage = root / 'stage'
            artifacts(out, 'old'); artifacts(stage, 'new'); before = hashes(out)
            replace = release.os.replace
            def fail(source, target):
                if source == stage / release.ARCHIVE:
                    raise PermissionError('simulated sharing race')
                return replace(source, target)
            with patch.object(release.os, 'replace', side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, '旧交付包已恢复'):
                    release.publish(stage, out)
            self.assertEqual(hashes(out), before)

    def test_locked_zip_rejected_before_any_move(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); out = root / 'release'; stage = root / 'stage'
            artifacts(out, 'old'); artifacts(stage, 'new'); before = hashes(out)
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                               ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
            create.restype = ctypes.c_void_p
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = create(str(out / release.ARCHIVE), 0x80000000, 0, None, 3, 0x80, None)
            self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
            try:
                with self.assertRaisesRegex(RuntimeError, '占用'):
                    release.publish(stage, out)
                self.assertFalse((stage / 'previous').exists())
            finally:
                kernel.CloseHandle(handle)
            self.assertEqual(hashes(out), before)

    def test_compiler_failure_preserves_release(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); out = root / 'release'; artifacts(out, 'old'); before = hashes(out)
            with patch.object(release, 'WORK', root / 'work'), patch.object(release, 'OUT', out), \
                 patch.object(release.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'compiler')):
                with self.assertRaises(subprocess.CalledProcessError):
                    release.main()
            self.assertEqual(hashes(out), before)
            self.assertEqual([p.name for p in (root / 'work').iterdir()], ['build.lock'])

    def test_customer_package_rejects_private_data_and_source(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp)
            for name in [release.NAME + '.exe', '使用说明.txt', '停止搬货.cmd']:
                (package / name).write_text('file')
            internal = package / '_internal'; (internal / 'licenses').mkdir(parents=True)
            (internal / 'licenses/Python-LICENSE.txt').write_text('license')
            release.validate_package(package)
            for name in ['scheduler.sqlite3', 'rpa_handshake.py', '.env', 'root.pem']:
                file = internal / name; file.write_text('private')
                with self.assertRaises(RuntimeError):
                    release.validate_package(package)
                file.unlink()

    def test_missing_webview_has_customer_message(self):
        native = Mock()
        native.GetAvailableCoreWebView2BrowserVersionString.return_value = -1
        with patch('desktop_launcher.ctypes.WinDLL', return_value=native):
            with self.assertRaisesRegex(RuntimeError, '缺少 Microsoft Edge WebView2'):
                require_webview_runtime()


if __name__ == '__main__':
    unittest.main()
