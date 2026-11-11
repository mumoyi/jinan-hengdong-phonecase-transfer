"""Apply this versioned source patch only to its verified source baseline."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['check','apply','rollback'])
    parser.add_argument('target',type=Path)
    args=parser.parse_args()
    bundle=Path(__file__).resolve().parent
    manifest=json.loads((bundle/'manifest.json').read_text(encoding='utf-8'))
    root=args.target.resolve()
    if not (root/'app').is_dir():raise SystemExit('TARGET must contain app/')
    backup=root/'.jinan-desktop-patch-backup'
    for name,entry in manifest.items():
        path=root/name
        if not path.resolve().is_relative_to(root) or path.is_symlink():raise SystemExit('Invalid patch path: '+name)
        if digest(bundle/name)!=entry['modified']:raise SystemExit('PATCH HASH MISMATCH: '+name)
    if args.action=='apply' and all(digest(root/name)==entry['modified'] for name,entry in manifest.items()):
        print('ALREADY_APPLIED');return
    expected='modified' if args.action=='rollback' else 'baseline'
    for name,entry in manifest.items():
        if digest(root/name)!=entry[expected]:raise SystemExit('SOURCE HASH MISMATCH: '+name)
        if args.action=='rollback' and entry['baseline'] is not None and digest(backup/name)!=entry['baseline']:
            raise SystemExit('BACKUP HASH MISMATCH: '+name)
    if args.action=='check':print('BASELINE_MATCH');return
    if args.action=='apply':
        if backup.exists():raise SystemExit('Backup already exists; inspect it before applying')
        backup.mkdir()
        for name,entry in manifest.items():
            if entry['baseline'] is not None:
                destination=backup/name;destination.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(root/name,destination)
        for name in manifest:
            destination=root/name;destination.parent.mkdir(parents=True,exist_ok=True)
            temporary=destination.with_suffix(destination.suffix+'.jinan-tmp')
            shutil.copy2(bundle/name,temporary);temporary.replace(destination)
        print('APPLIED')
    else:
        for name,entry in manifest.items():
            destination=root/name
            if entry['baseline'] is None:destination.unlink()
            else:shutil.copy2(backup/name,destination)
        print('ROLLED_BACK')


if __name__=='__main__':main()
