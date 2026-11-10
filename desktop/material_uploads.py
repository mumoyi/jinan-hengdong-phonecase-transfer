"""Unconfirmed materials stay separate until their rename preview is accepted."""
import hashlib
import os
from pathlib import Path
import shutil
import time
import uuid

import image_renamer


class MaterialUploads:
    def __init__(self, scheduler, error_type):
        self.scheduler = scheduler
        self.error = error_type
        self.sessions = {}
        self.root = scheduler.data_dir / 'upload-previews'
        # No preview survives a restart. Only this private temporary tree is removed.
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir()

    def check_draft(self, batch, app):
        s = self.scheduler
        s._check_id(batch)
        s._require_app(app)
        self.check_stop()
        with s._connection() as c:
            row = c.execute('SELECT status FROM batches WHERE id=?', (batch,)).fetchone()
            if not row:
                raise self.error(404, '批次不存在')
            if row['status'] != 'draft':
                raise self.error(409, '批次已变化，请重新选择材料')
            row = c.execute('SELECT upload_started FROM batch_apps WHERE batch_id=? AND app_id=?', (batch, app)).fetchone()
            if row['upload_started']:
                raise self.error(409, '该类目正在进行另一项上传，请先完成或删除未完成材料')

    def check_stop(self):
        if self.scheduler.stop_event.is_set():
            raise self.error(503, '服务正在关闭，请重新选择材料')

    def expire(self):
        for uid, session in list(self.sessions.items()):
            if time.monotonic() - session['updatedAt'] > 900:
                self._discard(uid)

    def pending(self, batch, app=None):
        self.expire()
        return any(v['batchId'] == batch and (app is None or v['appId'] == app)
                   for v in self.sessions.values())

    def begin(self, batch, app, mode='copy', source=None, convert_sku_to_jpg=False):
        if not isinstance(convert_sku_to_jpg, bool):
            raise self.error(400, 'convertSkuToJpg 必须是布尔值')
        with self.scheduler._lock:
            self.check_draft(batch, app)
            # Selecting again replaces only the unconfirmed session, never the card.
            for uid, session in list(self.sessions.items()):
                if session['batchId'] == batch and session['appId'] == app:
                    self._discard(uid)
            uid = uuid.uuid4().hex
            folder = self.root / uid
            folder.mkdir()
            self.sessions[uid] = {'batchId': batch, 'appId': app, 'mode': mode,
                                  'folder': folder, 'source': source, 'updatedAt': time.monotonic(),
                                  'previewId': '', 'files': {}, 'sourceProcessed': False,
                                  'convertSkuToJpg': convert_sku_to_jpg}
            return {'uploadId': uid, 'batchId': batch, 'appId': app, 'uploadStarted': True}

    def get(self, batch, app, uid):
        self.expire()
        session = self.sessions.get(uid)
        if not session or session['batchId'] != batch or session['appId'] != app:
            raise self.error(410, '本次上传或预览已失效，请重新选择材料')
        self.check_draft(batch, app)
        return session

    def write(self, batch, app, uid, relative, length, stream):
        with self.scheduler._lock:
            session = self.get(batch, app, uid)
            if session['mode'] != 'copy' or session['previewId']:
                raise self.error(409, '当前上传已进入预览，请重新选择材料')
            parts = self.scheduler._safe_relative_path(relative)
            relative = '/'.join(parts)
            if self.scheduler.ignored_material_file(parts[-1]):
                session['updatedAt'] = time.monotonic()
                return self.scheduler.discard_upload(relative, length, stream)
            if relative in session['files']:
                raise self.error(409, '重复文件路径：' + relative)
            target = session['folder'].joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + '.upload.part')
            digest = hashlib.sha256()
            remaining = length
            try:
                with temporary.open('xb') as output:
                    while remaining:
                        self.check_stop()
                        chunk = stream.read(min(1024 * 1024, remaining))
                        self.check_stop()
                        if not chunk:
                            raise self.error(400, '上传连接提前结束，请重新上传')
                        output.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                self.check_stop()
                os.replace(temporary, target)
                session['files'][relative] = (length, digest.hexdigest())
                session['updatedAt'] = time.monotonic()
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            return {'relativePath': relative, 'bytes': length, 'sha256': digest.hexdigest()}

    def scan(self, session):
        root = session['source'] if session['mode'] == 'source' else session['folder']
        self.check_stop()
        # Do not rename files reached through a link outside the selected directory.
        if any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()) for p in root.rglob('*')):
            raise self.error(422, '材料中包含链接目录或文件，请移除链接后重新选择')
        if session['mode'] == 'source':
            if image_renamer.looks_like_style_dir(root):
                raise self.error(422, '请选择类目目录，目录内应直接包含款号文件夹')
            roots = [root]
        else:
            roots = self.scheduler._listing_roots_for_rename(root)
        actions, errors, reports = [], [], []
        count = 0
        for listing in roots:
            self.check_stop()
            report, planned, problems = image_renamer.preview_root(listing, convert_sku_to_jpg=session['convertSkuToJpg'], app_id=session['appId'])
            # Keep only per-product rows; the script's header/footer expose implementation details.
            lines = report.splitlines()
            first = next((i for i, line in enumerate(lines) if line.startswith('[')), len(lines))
            reports.extend(line for line in lines[first:] if line != '当前为只读预览，没有修改任何文件。')
            actions.extend(planned)
            errors.extend(problems)
            count += len(image_renamer.resolve_style_dirs(listing))
        files = sorted(self.scheduler._index_draft_tree(root))
        self.check_stop()
        sanitize = lambda value: str(value).replace(str(root) + os.sep, '').replace(str(root), '.')
        public = {'ok': not errors, 'report': sanitize('\n'.join(reports)).strip(),
                  'errors': [sanitize(e) for e in errors], 'productCount': count,
                  'renamed': len(actions), 'convertedToJpg': sum(a.convert_to_jpg for a in actions)}
        if not actions and not errors:
            public['report'] = '文件名已符合要求\n' + public['report']
        gifs = sum(a.actual_format == 'GIF' for a in actions)
        public['report'] = ('SKU 图片转为 JPG：' + ('是' if session['convertSkuToJpg'] else '否') + '\n'
                            + f'GIF 保留格式：{gifs}\n' + public['report'])
        return public, actions, files

    def preview(self, batch, app, uid):
        with self.scheduler._lock:
            session = self.get(batch, app, uid)
            try:
                public, actions, files = self.scan(session)
            except Exception as error:
                root = session['source'] or session['folder']
                message = str(error).replace(str(root) + os.sep, '').replace(str(root), '.')
                public, actions, files = {'ok': False, 'report': message, 'errors': [message],
                                         'productCount': 0, 'renamed': 0, 'convertedToJpg': 0}, [], []
            session.update(previewId=uuid.uuid4().hex, actions=actions, snapshot=files,
                           public=public, updatedAt=time.monotonic())
            return {**public, 'uploadId': uid, 'previewId': session['previewId']}

    def source_preview(self, batch, app, root, convert_sku_to_jpg=False):
        root = root.expanduser().resolve()
        if root.is_relative_to(self.scheduler.data_dir) or self.scheduler.data_dir.is_relative_to(root):
            raise self.error(422, '请选择独立的材料目录')
        uid = self.begin(batch, app, 'source', root, convert_sku_to_jpg)['uploadId']
        return self.preview(batch, app, uid)

    def find_preview(self, preview_id):
        self.expire()
        for uid, session in self.sessions.items():
            if preview_id and session['previewId'] == preview_id:
                return uid, session
        raise self.error(410, '预览已失效，请重新选择材料')

    def cancel_preview(self, preview_id):
        with self.scheduler._lock:
            try:
                uid, session = self.find_preview(preview_id)
            except self.error:
                return {'cancelled': True}
            return self.cancel(session['batchId'], session['appId'], uid)

    def cancel(self, batch, app, uid):
        with self.scheduler._lock:
            session = self.sessions.get(uid)
            if session and (session['batchId'] != batch or session['appId'] != app):
                raise self.error(404, '上传会话不存在')
            processed = bool(session and session['sourceProcessed'])
            self._discard(uid)
            return {'cancelled': True, 'sourceProcessed': processed}

    def _discard(self, uid):
        session = self.sessions.pop(uid, None)
        if session:
            shutil.rmtree(session['folder'], ignore_errors=True)

    def confirm(self, batch, app, uid, preview_id):
        with self.scheduler._lock:
            session = self.get(batch, app, uid)
            if not preview_id or preview_id != session['previewId']:
                raise self.error(409, '预览已变化，请重新预览')
            if not session['public']['ok']:
                raise self.error(422, '请先解决预览中的错误')
            if session['sourceProcessed']:
                raise self.error(409, '原目录已处理，请重新预览后重试上传', {'sourceProcessed': True})
            public, actions, files = self.scan(session)
            if not public['ok'] or files != session['snapshot'] or actions != session['actions']:
                raise self.error(409, '材料已发生变化，请重新预览后确认')
            try:
                self.check_stop()
                image_renamer.apply_actions(actions)
                if session['mode'] == 'source':
                    session['sourceProcessed'] = True
                    root = session['source']
                    def ignore_links(directory, names):
                        return {name for name in names if self.scheduler.ignored_material_file(name)
                                or Path(directory, name).is_symlink()}
                    def copy_file(source, target):
                        self.check_stop()
                        with open(source, 'rb') as reader, open(target, 'wb') as writer:
                            while True:
                                self.check_stop()
                                chunk = reader.read(1024 * 1024)
                                if not chunk:
                                    break
                                writer.write(chunk)
                        shutil.copystat(source, target)
                        return target
                    shutil.copytree(root, session['folder'] / root.name, ignore=ignore_links, copy_function=copy_file)
                self.scheduler.remove_material_caches(session['folder'])
                files = self.scheduler._index_draft_tree(session['folder'])
                if not files:
                    raise self.error(422, '没有可保存的材料文件')
                self.check_stop()
                self.install(batch, app, session['folder'], files)
            except Exception as error:
                processed = session['sourceProcessed']
                # A partially processed copy is never reusable with an old preview.
                self._discard(uid)
                message = '原目录已处理，材料上传失败，请重新选择目录预览后重试。' if processed else '材料处理失败，原卡片材料已保留，请重新选择材料。'
                root = session['source'] or session['folder']
                detail = str(error).replace(str(root) + os.sep, '').replace(str(root), '.')
                detail = detail.replace(str(self.scheduler.data_dir), '材料目录')
                raise self.error(422, message + '\n' + detail, {'sourceProcessed': processed, 'reselect': True}) from error
            self._discard(uid)
            return {'batchId': batch, 'appId': app, 'uploaded': True, 'fileCount': len(files),
                    'renamed': len(actions), 'convertedToJpg': public['convertedToJpg']}

    def install(self, batch, app, folder, files):
        s = self.scheduler
        staging = s.drafts_dir / batch / app
        staging.parent.mkdir(parents=True, exist_ok=True)
        backup = staging.with_name('.material-backup-' + uuid.uuid4().hex)
        had_old = staging.exists()
        installed = False
        try:
            with s._transaction() as c:
                self.check_draft(batch, app)
                if had_old:
                    os.replace(staging, backup)
                os.replace(folder, staging)
                installed = True
                c.execute('DELETE FROM draft_files WHERE batch_id=? AND app_id=?', (batch, app))
                c.executemany('INSERT INTO draft_files (batch_id,app_id,relative_path,bytes,sha256) VALUES (?,?,?,?,?)',
                              [(batch, app, relative, size, digest) for relative, size, digest in files])
                first_parts = {Path(relative).parts[0] for relative, *_ in files}
                root_name = next(iter(first_parts)) if len(first_parts) == 1 else ''
                c.execute("UPDATE batch_apps SET uploaded=1,upload_started=0,root_name=?,file_count=?,status='not_uploaded',validation_json='{}',result_json='{}' WHERE batch_id=? AND app_id=?",
                          (root_name, len(files), batch, app))
                s._log(c, f'{app} 材料处理完成，共 {len(files)} 个文件', scope=batch)
        except Exception:
            if installed:
                os.replace(staging, folder)
            if backup.exists():
                os.replace(backup, staging)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
