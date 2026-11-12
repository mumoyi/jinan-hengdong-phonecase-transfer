"""Short-lived, account-bound background Excel previews; never submit products."""
import base64
import concurrent.futures
import threading
import time
import uuid
from excel_links import parse_excel, MAX_FILE


class ExcelJobs:
    def __init__(self,error):
        self.Error=error;self.lock=threading.Lock();self.jobs={}
        self.executor=concurrent.futures.ThreadPoolExecutor(max_workers=1,thread_name_prefix='excel-import')

    def submit(self,owner,body):
        try:
            raw=base64.b64decode(body.get('data',''),validate=True)
            if len(raw)>MAX_FILE:raise ValueError('Excel文件不能超过20 MB')
            filename=body['filename'];sheets=body.get('sheets')
            if body.get('inspect') is True:sheets=[]
            if not isinstance(filename,str):raise ValueError('请选择Excel文件')
        except (ValueError,KeyError,TypeError) as exc:raise self.Error(400,str(exc)) from None
        with self.lock:
            self.jobs={k:v for k,v in self.jobs.items() if time.monotonic()-v['created']<1800 or not v['future'].done()}
            while len(self.jobs)>=8:
                completed=next((k for k,v in self.jobs.items() if v['future'].done()),None)
                if completed is None:break
                del self.jobs[completed]
            if sum(not j['future'].done() for j in self.jobs.values())>=2:raise self.Error(409,'正在读取表格，请稍候')
            key=uuid.uuid4().hex
            self.jobs[key]={'owner':owner,'created':time.monotonic(),'future':self.executor.submit(parse_excel,filename,raw,sheets)}
        return {'jobId':key}

    def get(self,owner,key):
        with self.lock:job=self.jobs.get(key)
        if not job or job['owner']!=owner:raise self.Error(404,'导入预览已过期，请重新选择文件')
        if not job['future'].done():return {'status':'reading'}
        try:return {'status':'done',**job['future'].result()}
        except Exception as exc:return {'status':'failed','message':str(exc)}
