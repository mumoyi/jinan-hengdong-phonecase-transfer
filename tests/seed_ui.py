"""Seed only an isolated, already-running UI test data directory. No network calls."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
from main import Scheduler
from cloud_product import convert_result
from test_desktop import sample
from PIL import Image

root=Path(__file__).resolve().parents[1]/'evidence'/'launch-test-data'
s=Scheduler(root)
image=root/'ui-test.png';Image.new('RGB',(180,180),'#dae7fa').save(image)
settings={'owner':'ui-fixture','id':'0'*32,'adjustment':'3.00','stock':20}
product=s.links.create('ui-fixture:example',convert_result(sample()),[{'kind':'main','index':0,'path':str(image),'name':''}],settings=settings)
with s._transaction() as c:
    c.execute("INSERT OR IGNORE INTO transfer_batches VALUES('ui-batch','ui-fixture','ui-key','{}','3.00',1,20)")
    c.execute("INSERT OR IGNORE INTO transfer_items(id,transfer_batch,owner,url,product_id,status) VALUES(?,'ui-batch','ui-fixture','https://douyin.com/ui-fixture',?,'ready')",('0'*32,product['id']))
s.cloud_imports.save_config({'access_token':'local-ui-test-only','user':{'id':'ui-fixture','username':'本地界面测试'}})
print('UI_FIXTURE_READY; no cloud collection or real publishing')
