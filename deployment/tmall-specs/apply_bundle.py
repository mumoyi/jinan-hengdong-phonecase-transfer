"""Hash-checked source deployment and rollback; does not modify runtime data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import zipfile


def sha(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('check', 'apply', 'rollback'))
    parser.add_argument('component', choices=('desktop', 'cloud'))
    parser.add_argument('root', type=Path)
    parser.add_argument('--bundle', type=Path, default=Path(__file__).with_name('MODIFIED_FILE.zip'))
    args = parser.parse_args()
    root = args.root.resolve()
    with zipfile.ZipFile(args.bundle) as archive:
        manifest = json.loads(archive.read('manifest.json'))[args.component]
        changes = []
        for entry in manifest:
            target = (root / entry['path']).resolve()
            if not target.is_relative_to(root):
                raise RuntimeError('Path escapes source root')
            current = sha(target.read_bytes()) if target.exists() else None
            before, after = ('after','before') if args.mode=='rollback' else ('before','after')
            if current != entry[before+'Hash']:
                raise RuntimeError('Source changed: '+entry['path'])
            data = archive.read(args.component+'/'+after+'/'+entry['path']) if entry[after+'Hash'] else None
            if sha(data) != entry[after+'Hash']:
                raise RuntimeError('Bundle checksum mismatch')
            changes.append((target,data))
        if args.mode != 'check':
            for target,data in changes:
                if data is None:
                    target.unlink()
                else:
                    target.parent.mkdir(parents=True,exist_ok=True)
                    temporary=target.with_name(target.name+'.tmall-update')
                    temporary.write_bytes(data)
                    os.replace(temporary,target)
        print(args.mode.upper()+'_OK '+args.component+' files='+str(len(changes)))


if __name__=='__main__':main()
