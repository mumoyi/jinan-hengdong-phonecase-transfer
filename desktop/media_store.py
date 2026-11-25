"""Owned media files, durable maintenance jobs, and frozen-product restoration."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import threading
import uuid
from contextlib import nullcontext
from PIL import Image
from phonecase import encode, digest

ACTIVE = ('waiting_claim','running','timeout_waiting_exit')


def file_hash(path):
    with open(path,'rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def checked_path(value):
    path = Path(value).expanduser().absolute()
    if not Path(value).is_absolute() or str(path).startswith('\\\\') or path == Path(path.anchor):
        raise ValueError('请选择本机磁盘中的文件夹，不能使用盘符根目录')
    for part in [path,*path.parents]:
        if part.is_symlink() or (hasattr(part,'is_junction') and part.is_junction()):
            raise ValueError('目录不能包含快捷链接或目录联接')
    return path


def replace_paths(value, old, new):
    if isinstance(value,dict):return {k:replace_paths(v,old,new) for k,v in value.items()}
    if isinstance(value,list):return [replace_paths(v,old,new) for v in value]
    if isinstance(value,str) and (value == old or value.startswith(old+'\\') or value.startswith(old+'/')):
        return new+value[len(old):]
    return value


class MediaStore:
    def __init__(self, scheduler, error):
        self.s,self.Error = scheduler,error
        self.worker = threading.Lock()
        with self.s._connection() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS media_settings(id INTEGER PRIMARY KEY, root TEXT NOT NULL, signal TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS media_roots(batch TEXT PRIMARY KEY, root TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS media_files(path TEXT PRIMARY KEY, owner TEXT NOT NULL, product TEXT NOT NULL,
                cache_key TEXT NOT NULL, source_url TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL, kind TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS media_products(product TEXT PRIMARY KEY, state TEXT NOT NULL, message TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS media_jobs(id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
                status TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}', message TEXT NOT NULL DEFAULT '');
            ''')
            c.execute('INSERT OR IGNORE INTO media_settings VALUES(1,?,?)',
                      (str(self.s.data_dir),str(self.s.signals_dir/'p4')))
            c.commit()
        self.bootstrap()

    def config(self):
        with self.s._connection() as c:
            row=c.execute('SELECT * FROM media_settings WHERE id=1').fetchone()
        return {'mediaDirectory':row['root'],'signalDirectory':row['signal']}

    def root(self,batch):
        with self.s._connection() as c:
            row=c.execute('SELECT root FROM media_roots WHERE batch=?',(batch,)).fetchone()
        return Path(row[0]) if row else Path(self.config()['mediaDirectory'])/'batches'/batch/'p4'

    def bootstrap(self):
        with self.s._connection() as c:
            rows=c.execute('SELECT * FROM link_products').fetchall()
            items=[dict(r) for r in c.execute('SELECT * FROM transfer_items')]
            items.extend(json.loads(r[0]) for r in c.execute('SELECT previous_item FROM transfer_resets'))
        for row in rows:
            doc=json.loads(row['document']);root=Path(self.config()['mediaDirectory'])/'batches'/row['batch_id']/'p4'
            raw=doc.get('originalSource',doc.get('source',{})).get('rawResult',{})
            for item in items:
                if item['owner']!=doc.get('ownerId') or item.get('cloud_task')!=raw.get('task_id') or not raw.get('task_id'):continue
                key=item.get('collection_key') or item['id']
                for kind,group in [('main','main'),('detail','detail'),('sku','skus'),('video','video')]:
                    for m in raw.get(group,[]) or []:
                        url=m.get('image_url','');index=m.get('index')
                        if not url or type(index) is not int:continue
                        suffix = '.mp4' if kind == 'video' else '.jpg'
                        path=Path(self.config()['mediaDirectory'])/'link-cache'/key/f'{kind}-{index}-{hashlib.sha256(url.encode()).hexdigest()[:12]}{suffix}'
                        with self.s._connection() as c:known=c.execute('SELECT 1 FROM media_files WHERE path=?',(str(path),)).fetchone()
                        if path.is_file() and not known:self.register(path,item['owner'],cache_key=key,url=url)
            with self.s._connection() as c:
                existing=c.execute('SELECT root FROM media_roots WHERE batch=?',(row['batch_id'],)).fetchone()
                if existing:continue
                c.execute('INSERT INTO media_roots VALUES(?,?)',(row['batch_id'],str(root)));c.commit()
            for m in doc.get('materials',[])+doc.get('auxiliaryMaterials',[]):
                path=root/m['relativePath']
                if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                    self.register(path,doc.get('ownerId',''),row['id'],'',m.get('sourceUrl',''),m['kind'],m.get('sha256'))
                if m.get('kind')=='main' and not doc.get('auxiliaryMaterials'):
                    number=int(m['id'].split(':')[1])+1
                    duplicate=Path(doc['materialDir'])/'1比1主图'/f'主图 ({number}).jpg'
                    if duplicate.is_file() and duplicate.resolve().is_relative_to(root.resolve()):
                        self.register(duplicate,doc.get('ownerId',''),row['id'],'','','main-copy')
            title=Path(doc.get('materialDir',str(root)))/'标题.txt'
            if title.is_file() and title.resolve().is_relative_to(root.resolve()):
                self.register(title,doc.get('ownerId',''),row['id'],'','','title')

    def register(self,path,owner,product='',cache_key='',url='',kind='cache',sha=None):
        path=checked_path(str(path))
        sha=sha or file_hash(path)
        with self.s._transaction() as c:
            c.execute('INSERT OR REPLACE INTO media_files VALUES(?,?,?,?,?,?,?,?)',
                      (str(path),owner,product,cache_key,url,sha,path.stat().st_size,kind))

    def register_product(self,product):
        doc=product['document'];root=self.root(product['batch_id'])
        with self.s._transaction() as c:
            c.execute('INSERT OR REPLACE INTO media_roots VALUES(?,?)',(product['batch_id'],str(root)))
        for m in doc['materials']+doc.get('auxiliaryMaterials',[]):
            self.register(root/m['relativePath'],doc.get('ownerId',''),product['id'],'',m.get('sourceUrl',''),m['kind'],m['sha256'])
        self.register(Path(doc['materialDir'])/'标题.txt',doc.get('ownerId',''),product['id'],kind='title')

    def busy(self):
        with self.s._connection() as c:
            return bool(c.execute("SELECT 1 FROM media_jobs WHERE kind IN ('migrate','cleanup') AND status IN ('queued','running')").fetchone())

    def guard(self):
        if self.busy():raise self.Error(409,'图片正在整理，请完成后再操作')

    def public(self,owner):
        with self.s._connection() as c:
            jobs=[dict(r) for r in c.execute("SELECT id,kind,status,message,result FROM media_jobs WHERE owner=? OR kind='migrate' ORDER BY rowid DESC LIMIT 15",(owner,))]
        for j in jobs:
            result=json.loads(j['result'])
            j['result']={k:v for k,v in result.items() if k!='files'}
        return {**self.config(),'jobs':jobs,'busy':self.busy()}

    def enqueue(self,owner,kind,payload,request_id):
        if not isinstance(request_id,str) or not 1<=len(request_id)<=128:raise self.Error(400,'请刷新后重试')
        key=owner+':'+request_id
        with self.s._transaction() as c:
            old=c.execute('SELECT * FROM media_jobs WHERE id=?',(key,)).fetchone()
            if old:
                if old['kind']!=kind or old['payload']!=encode(payload):raise self.Error(409,'操作内容已变化')
                return {'jobId':key,'status':old['status']}
            self.guard()
            c.execute('INSERT INTO media_jobs(id,owner,kind,status,payload) VALUES(?,?,?,\'queued\',?)',
                      (key,owner,kind,encode(payload)))
        return {'jobId':key,'status':'queued'}

    def directories(self,payload):
        owner=self.s.transfer.owner();old=self.config()
        key=owner+':'+str(payload.get('requestId',''))
        with self.s._connection() as c:previous_job=c.execute('SELECT * FROM media_jobs WHERE id=?',(key,)).fetchone()
        if previous_job:
            prior=json.loads(previous_job['payload'])
            if previous_job['kind']!='migrate' or any(prior[k]!=payload.get(k) for k in ('mediaDirectory','signalDirectory')):
                raise self.Error(409,'操作内容已变化')
            return {'jobId':key,'status':previous_job['status']}
        try:
            media=checked_path(payload['mediaDirectory']);signal=checked_path(payload['signalDirectory'])
            if signal.is_relative_to(media) or media.is_relative_to(signal):
                # The legacy default signals folder is deliberately separate from managed batches/cache.
                if not (media==self.s.data_dir and signal==self.s.signals_dir/'p4'):
                    raise ValueError('图片目录与监听文件夹不能相互包含')
            previous=Path(old['mediaDirectory'])
            if media!=previous and (media.is_relative_to(previous) or previous.is_relative_to(media)):
                raise ValueError('请选择旧图片目录以外的新目录')
            for p in [media,signal]:
                p.mkdir(parents=True,exist_ok=True)
                probe=p/('.phonecase-check-'+uuid.uuid4().hex);probe.write_bytes(b'');probe.unlink()
        except (KeyError,OSError,ValueError) as exc:raise self.Error(400,'目录不可用：'+str(exc)) from None
        with self.s._lock:
            with self.s._connection() as c:
                active=c.execute("SELECT 1 FROM runs WHERE status IN ('waiting_claim','running','timeout_waiting_exit') LIMIT 1").fetchone()
                uncertain=c.execute("SELECT 1 FROM link_products WHERE state IN ('claimed','publishing','pending_verification') LIMIT 1").fetchone()
            if active or uncertain:raise self.Error(409,'请先结束当前运行并核实上架结果，再修改目录')
            result=self.enqueue(owner,'migrate',{'old':old,'mediaDirectory':str(media),'signalDirectory':str(signal)},payload.get('requestId'))
        self.kick();return result

    def update_job(self,key,**fields):
        with self.s._transaction() as c:
            c.execute('UPDATE media_jobs SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),key))

    def kick(self):
        if self.s.stop_event.is_set() or not self.worker.acquire(False):return
        def work():
            try:self.run_one()
            finally:self.worker.release()
        threading.Thread(target=work,daemon=True,name='media-maintenance').start()

    def run_one(self):
        with self.s.cloud_imports.lock:
            with self.s._connection() as c:
                row=c.execute("SELECT * FROM media_jobs WHERE status IN ('queued','running') AND (kind='migrate' OR owner=?) ORDER BY rowid LIMIT 1",(self.s.cloud_imports.account_id(),)).fetchone()
            if not row:return
            job=dict(row);payload=json.loads(job['payload'])
            try:
                self.update_job(job['id'],status='running',message={'migrate':'正在迁移图片','cleanup':'正在清理图片','restore':'恢复图片'}[job['kind']])
                result=getattr(self,job['kind'])(job,payload)
                self.update_job(job['id'],status='done',result=encode(result),message='处理完成')
            except Exception as exc:
                if self.s.stop_event.is_set():return
                self.update_job(job['id'],status='failed',message=str(exc))
                if job['kind']=='restore':self.set_state(payload['product'],'restore_failed',str(exc))

    def check_stop(self):
        if self.s.stop_event.is_set():raise RuntimeError('服务正在退出，下次启动继续')

    def migrate(self,job,payload):
        new=Path(payload['mediaDirectory']);old=Path(payload['old']['mediaDirectory'])
        with self.s._connection() as c:
            saved=json.loads(c.execute('SELECT result FROM media_jobs WHERE id=?',(job['id'],)).fetchone()[0])
        if 'files' not in saved:
            with self.s._connection() as c:files=[dict(r) for r in c.execute('SELECT * FROM media_files')]
            for f in files:
                source=checked_path(f['path']);relative=source.relative_to(old)
                if relative.parts[0] not in ('batches','link-cache'):raise ValueError('图片路径不属于受管目录')
                f['destination']=str(new/relative)
            saved={'files':files,'switched':False}
            self.update_job(job['id'],result=encode(saved))
        if not saved['switched']:
            for f in saved['files']:
                self.check_stop();src=checked_path(f['path']);dst=checked_path(f['destination'])
                if src==dst:continue
                if not src.exists():continue
                dst.parent.mkdir(parents=True,exist_ok=True)
                if dst.exists():
                    if file_hash(dst)!=file_hash(src):raise ValueError('目标目录存在不同内容的同名文件：'+str(dst))
                else:
                    temp=dst.with_name(dst.name+'.migrating-'+hashlib.sha256(job['id'].encode()).hexdigest()[:12])
                    shutil.copyfile(src,temp)
                    if file_hash(temp)!=file_hash(src):raise ValueError('图片复制校验失败')
                    temp.replace(dst)
            with self.s._transaction() as c:
                for row in c.execute('SELECT * FROM link_products').fetchall():
                    doc=replace_paths(json.loads(row['document']),str(old),str(new))
                    c.execute('UPDATE link_products SET document=?,snapshot_hash=?,revision=revision+1 WHERE id=?',
                              (encode(doc),digest(doc) if row['snapshot_hash'] else '',row['id']))
                for row in c.execute('SELECT * FROM media_roots').fetchall():
                    c.execute('UPDATE media_roots SET root=? WHERE batch=?',(replace_paths(row['root'],str(old),str(new)),row['batch']))
                for row in c.execute("SELECT batch_id,app_id,material_path FROM batch_apps WHERE material_path IS NOT NULL").fetchall():
                    c.execute('UPDATE batch_apps SET material_path=? WHERE batch_id=? AND app_id=?',
                              (replace_paths(row['material_path'],str(old),str(new)),row['batch_id'],row['app_id']))
                for f in saved['files']:c.execute('UPDATE media_files SET path=? WHERE path=?',(f['destination'],f['path']))
                c.execute('UPDATE media_settings SET root=?,signal=? WHERE id=1',(str(new),payload['signalDirectory']))
                saved['switched']=True;c.execute('UPDATE media_jobs SET result=? WHERE id=?',(encode(saved),job['id']))
        pending=[]
        for f in saved['files']:
            if f['path']==f['destination']:continue
            try:
                src=checked_path(f['path']);dst=checked_path(f['destination'])
                if src.is_file():
                    if not dst.is_file() or file_hash(src)!=file_hash(dst):raise ValueError('原文件内容变化，已保留')
                    src.unlink()
            except (OSError,ValueError) as exc:pending.append({'path':f['path'],'reason':str(exc)})
        old_signal=Path(payload['old']['signalDirectory'])
        if old_signal!=Path(payload['signalDirectory']):
            with self.s._connection() as c:names=[r[0] for r in c.execute('SELECT trigger_file FROM runs')]
            for name in names:
                if name and Path(name).name==name:
                    try:checked_path(str(old_signal/name)).unlink(missing_ok=True)
                    except OSError:pass
        return {'files':saved['files'],'switched':True,'pendingOldFiles':pending,'message':'目录已保存；请同步修改影刀监听目录'}

    def state(self,pid):
        with self.s._connection() as c:row=c.execute('SELECT state,message FROM media_products WHERE product=?',(pid,)).fetchone()
        return dict(row) if row else {'state':'available','message':''}

    def set_state(self,pid,state,message=''):
        with self.s._transaction() as c:c.execute('INSERT OR REPLACE INTO media_products VALUES(?,?,?)',(pid,state,message))

    def missing(self,product):
        return any(not (self.root(product['batch_id'])/m['relativePath']).is_file() for m in product['document']['materials']+product['document'].get('auxiliaryMaterials',[]))

    def candidates(self,owner):
        with self.s._connection() as c:
            products={r['id']:dict(r) for r in c.execute('SELECT * FROM link_products')}
            files=[dict(r) for r in c.execute('SELECT * FROM media_files WHERE owner=?',(owner,))]
            active={r[0] for r in c.execute("SELECT batch_id FROM runs WHERE status IN ('waiting_claim','running','timeout_waiting_exit')")}
            items=[dict(r) for r in c.execute('SELECT * FROM transfer_items')]
            migrations=[json.loads(r[0]) for r in c.execute("SELECT result FROM media_jobs WHERE kind='migrate' AND status='done'")]
            registered={r[0] for r in c.execute('SELECT path FROM media_files')}
        allowed=[];skipped=set()
        for f in files:
            path=Path(f['path'])
            if not path.is_file() or f['kind']=='title':continue
            product=products.get(f['product'])
            if product:
                doc=json.loads(product['document'])
                valid=(product['state'] in ('success','failed','cancelled') and product['batch_id'] not in active
                       and all(m.get('sourceUrl') for m in doc['materials']+doc.get('auxiliaryMaterials',[]))
                       and self.state(product['id'])['state']!='restoring')
            else:
                linked=[i for i in items if (i['collection_key'] or i['id'])==f['cache_key']]
                valid=bool(linked) and all(i['status'] not in ('queued','collecting','downloading','preparing','retry_source') and i['product_id'] in products
                    and not self.missing({'batch_id':products[i['product_id']]['batch_id'],'document':json.loads(products[i['product_id']]['document'])}) for i in linked)
                # Old rounds are no longer referenced by a live collection job.
                if not linked:valid=bool(f['source_url'])
            if valid:allowed.append(f)
            else:skipped.add(f['product'] or f['cache_key'])
        # Retained old copies are safe to remove only when they still match our manifest.
        for migration in migrations:
            pending={f['path'] for f in migration.get('pendingOldFiles',[])}
            for f in migration.get('files',[]):
                if f['owner']==owner and f['path'] in pending and f['path'] not in registered and Path(f['path']).is_file():
                    allowed.append({**f,'product':'','kind':'old-copy'})
        return allowed,len(skipped)

    def cleanup_preview(self,owner):
        files,skipped=self.candidates(owner)
        return {'bytes':sum(f['size'] for f in files),'files':len(files),'products':len({f['product'] for f in files if f['product']}),'skipped':skipped,
                'skipReason':'正在使用、结果待核实或缺少原图片来源的商品已保留' if skipped else ''}

    def cleanup(self,job,payload):
        files,skipped=self.candidates(job['owner']);freed=0;products=set();errors=[]
        for f in files:
            self.check_stop()
            try:
                path=checked_path(f['path'])
                if not path.exists():continue
                if file_hash(path)!=f['sha']:raise ValueError('文件已被修改，保留')
                size=path.stat().st_size;path.unlink();freed+=size
                if f['product']:self.set_state(f['product'],'cleared','图片已清理')
                if f['product']:products.add(f['product'])
                with self.s._transaction() as c:c.execute('DELETE FROM media_files WHERE path=?',(f['path'],))
            except (OSError,ValueError) as exc:errors.append(str(exc))
        with self.s._transaction() as c:
            for row in c.execute("SELECT id,result FROM media_jobs WHERE kind='migrate' AND status='done'").fetchall():
                result=json.loads(row['result'])
                result['pendingOldFiles']=[f for f in result.get('pendingOldFiles',[]) if Path(f['path']).exists()]
                c.execute('UPDATE media_jobs SET result=? WHERE id=?',(encode(result),row['id']))
        return {'bytes':freed,'products':len(products),'skipped':skipped+len(errors),'errors':errors}

    def request_restore(self,product,owner,connection=None):
        self.guard()
        if product['state'] not in ('draft','confirmed','failed','cancelled'):raise self.Error(409,'当前商品不能恢复上架')
        if not all(m.get('sourceUrl') for m in product['document']['materials']+product['document'].get('auxiliaryMaterials',[])):raise self.Error(409,'原图片来源缺失，请重新采集')
        with (nullcontext(connection) if connection is not None else self.s._transaction()) as c:
            old=c.execute("SELECT id FROM media_jobs WHERE kind='restore' AND status IN ('queued','running') AND json_extract(payload,'$.product')=?",(product['id'],)).fetchone()
            if old:return {'jobId':old[0],'status':'restoring'}
            key=uuid.uuid4().hex
            c.execute("INSERT INTO media_jobs(id,owner,kind,status,payload) VALUES(?,?,'restore','queued',?)",(key,owner,encode({'product':product['id'],'revision':product['revision']})))
            c.execute("INSERT OR REPLACE INTO media_products VALUES(?,'restoring','恢复图片')",(product['id'],))
        self.kick();return {'jobId':key,'status':'restoring'}

    def restore(self,job,payload):
        product=self.s.transfer.product(payload['product'],job['owner']);doc=product['document']
        if product['state'] not in ('draft','confirmed','failed','cancelled') or product['revision']!=payload['revision']:
            raise ValueError('商品已变化，请刷新后重新操作')
        root=self.root(product['batch_id'])
        for m in doc['materials']+doc.get('auxiliaryMaterials',[]):
            self.check_stop();path=checked_path(str(root/m['relativePath']))
            if not path.is_relative_to(root):raise ValueError('图片路径不属于商品目录')
            if m['kind'] == 'video':
                self.s.cloud_imports.download_video(m['sourceUrl'],path)
            elif not path.is_file():
                raw=self.s.cloud_imports.request(m['sourceUrl'],binary=True)
                with Image.open(io.BytesIO(raw)) as image:
                    if image.width*image.height>50_000_000:raise ValueError('图片尺寸过大')
                    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.restoring')
                    image.convert('RGB').save(tmp,'JPEG',quality=95);tmp.replace(path)
            m['sha256']=file_hash(path)
            self.register(path,job['owner'],product['id'],'',m['sourceUrl'],m['kind'],m['sha256'])
        with self.s._transaction() as c:
            current=c.execute('SELECT * FROM link_products WHERE id=?',(product['id'],)).fetchone()
            if current['revision']!=payload['revision'] or current['state'] not in ('draft','confirmed','failed','cancelled'):raise ValueError('商品已变化')
            c.execute("UPDATE link_products SET document=?,snapshot_hash=?,revision=revision+1,state='confirmed',run_id=NULL,message='' WHERE id=?",(encode(doc),digest(doc),product['id']))
            c.execute("INSERT OR REPLACE INTO media_products VALUES(?,'available','')",(product['id'],))
            row=dict(current);row.update(document=doc,revision=current['revision']+1)
            self.s.links.enqueue_in_transaction(c,row)
            c.execute("UPDATE transfer_items SET status='ready',message='' WHERE product_id=?",(product['id'],))
            c.execute("UPDATE media_jobs SET status='done' WHERE id=?",(job['id'],))
        return {'productId':product['id'],'message':'图片已恢复，已排队上架'}
