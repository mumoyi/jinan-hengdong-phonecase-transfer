"""Run business regression against code actually embedded in the customer EXE."""
import argparse
import importlib.abc
import importlib.util
from pathlib import Path
import sys
import unittest
from PyInstaller.archive.readers import CArchiveReader

parser=argparse.ArgumentParser()
parser.add_argument('exe',type=Path)
args=parser.parse_args()
root=Path(__file__).resolve().parents[1]
archive=CArchiveReader(str(args.exe.resolve())).open_embedded_archive('PYZ.pyz')
local={p.stem for p in (root/'desktop').glob('*.py')}
loaded=[]
class BundledCode(importlib.abc.MetaPathFinder,importlib.abc.Loader):
    def find_spec(self,fullname,path=None,target=None):
        if fullname in local and fullname in archive.toc:
            return importlib.util.spec_from_loader(fullname,self)
    def create_module(self,spec):return None
    def exec_module(self,module):
        module.__file__=str(root/'desktop'/(module.__name__+'.py'))
        exec(archive.extract(module.__name__),module.__dict__)
        loaded.append(module.__name__)
sys.meta_path.insert(0,BundledCode())
sys.path[:0]=[str(root/'tests'),str(root/'desktop')]
import service_version
assert service_version.VERSION=='1.0.23'
suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(name) for name in
    ('test_title_processing','test_video_materials','test_listing_retry','test_listing_history','test_bulk_publish','test_listing_settings','test_manual_prices','test_tmall_transfer','test_detail_fallback'))
result=unittest.TextTestRunner(verbosity=1).run(suite)
assert {'title_processing','video_files','listing_retry','listing_history','listing_history_ui','bulk_publish','bulk_publish_ui','listing_settings','listing_settings_ui','transfer','phonecase','phonecase_http'}.issubset(loaded),loaded
print('BUNDLED_VERSION='+service_version.VERSION+'; EMBEDDED_MODULES='+','.join(sorted(loaded)))
sys.exit(not result.wasSuccessful())
