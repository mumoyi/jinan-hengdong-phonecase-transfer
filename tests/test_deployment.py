import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT=Path(__file__).resolve().parents[1]


class DeploymentTests(unittest.TestCase):
    def test_patch_replay_and_rollback(self):
        baseline=ROOT/'evidence/BASELINE.zip'
        if not baseline.exists():self.skipTest('requires delivery baseline artifact')
        bundle=ROOT/'cloud_patch'
        manifest=json.loads((bundle/'manifest.json').read_text())
        with tempfile.TemporaryDirectory() as directory:
            target=Path(directory)
            with zipfile.ZipFile(baseline) as z:
                for name in z.namelist():
                    if name.startswith('cloud/') and not name.endswith('/'):
                        path=target/name.removeprefix('cloud/');path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(z.read(name))
            for action,expected in [('check','BASELINE_MATCH'),('apply','APPLIED'),('apply','ALREADY_APPLIED'),('rollback','ROLLED_BACK')]:
                r=subprocess.run([sys.executable,str(bundle/'apply_cloud_patch.py'),action,str(target)],capture_output=True,text=True)
                self.assertEqual(r.returncode,0,r.stderr)
                self.assertEqual(r.stdout.strip(),expected)
            for name,entry in manifest.items():
                path=target/name;actual=hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
                self.assertEqual(actual,entry['baseline'])

    def test_patch_blocks_changed_source_before_writes(self):
        bundle=ROOT/'cloud_patch'
        with tempfile.TemporaryDirectory() as directory:
            target=Path(directory);(target/'app/api').mkdir(parents=True)
            original=target/'app/api/open_api.py';original.write_text('changed source')
            r=subprocess.run([sys.executable,str(bundle/'apply_cloud_patch.py'),'apply',str(target)],capture_output=True,text=True)
            self.assertNotEqual(r.returncode,0)
            self.assertEqual(original.read_text(),'changed source')
            self.assertFalse((target/'.jinan-desktop-patch-backup').exists())
