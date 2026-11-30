"""OFFLINE market-history cleanup. Never touches the trading DB or credentials.

    plan -> quarantine (verified archive first) -> purge
    restore reads the verified archive, never an old SQLite copy.
"""
import argparse
import csv
from contextlib import ExitStack,closing,contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path,PurePosixPath
import re
import sqlite3
import stat
import tarfile
from uuid import uuid4

from . import live
from .history import FIELDS,candle_hash,digest,encoded,load_snapshot
from .live_api import UID
from .live_credential_entrypoint import service_identity
from .live_storage import require_space
from .live_storage_upgrade import source_fingerprint
from .live_recovery_upgrade import sync_directory
from .locking import runner_lock
from .models import DataError,UTC
from .operations import atomic_json

ACK='ARCHIVED_LIVE_MARKET_HISTORY_ONLY'
STAMP=re.compile(r'^\d{8}T\d{6}_\d{6}Z$')
ROOT_FILES={'candles.csv','candles.json','instrument.json','manifest.json','validation.json'}
MAX_FILES=200000
MAX_PLAN_BYTES=64*1024*1024
MAX_ARCHIVE_BYTES=3*1024**3


def file_hash(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def regular(path):
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise DataError('Non-regular or linked history file')
    return info


@contextmanager
def locked(config,state):
    service_identity();state=Path(state).resolve();paper=Path('/var/lib/gldrubf').resolve()
    if state==paper or paper in state.parents or state in paper.parents:raise DataError('PAPER forbidden')
    if not state.is_dir() or state.stat().st_mode&0o077:raise DataError('Private LIVE state required')
    path=state/'live.sqlite3';regular(path)
    c=live.load_config(config)
    key=hashlib.sha256(c['account_id'].encode()).hexdigest()+'.lock'
    if not live.ACCOUNT_LOCK_ROOT.is_dir():raise DataError('Account lock directory missing')
    with ExitStack() as stack:
        stack.enter_context(runner_lock(live.ACCOUNT_LOCK_ROOT/key));check=stack.enter_context(runner_lock(path))
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory=sqlite3.Row
            required={'live_meta','live_bars','live_signals','live_orders','live_trades','live_events','live_snapshots'}
            if {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}!=required:raise DataError('Unknown LIVE schema')
            meta=dict(db.execute('SELECT * FROM live_meta WHERE id=1').fetchone())
            if meta['config_hash'] not in (source_fingerprint(c),live.fingerprint(c)):raise DataError('Unsupported LIVE fingerprint')
            store=live.Store.__new__(live.Store);store.path=path;store.validate(db)
            for name in ('LEDGER_INITIALIZED.json','live.highwater.json'):regular(state/name)
            marker=json.loads((state/'LEDGER_INITIALIZED.json').read_text());water=json.loads((state/'live.highwater.json').read_text())
            if marker.get('ledger_id')!=meta['ledger_id'] or water.get('ledger_id')!=meta['ledger_id'] or set(water['request_ids'])!={r[0] for r in db.execute('SELECT request_id FROM live_orders')}:
                raise DataError('Ledger/highwater mismatch')
            yield state,db,meta,check


def inventory(root):
    if root.is_symlink() or not root.is_dir():raise DataError('Physical history directory required')
    files={};names=[]
    for folder in sorted(root.iterdir()):
        if folder.is_symlink() or not folder.is_dir() or not STAMP.fullmatch(folder.name):raise DataError('Unknown history root entry')
        names.append(folder.name)
        for path in sorted(folder.rglob('*')):
            if path.is_symlink():raise DataError('History symlink refused')
            if path.is_dir():
                if path!=folder/'raw':raise DataError('Unknown history subdirectory')
                continue
            info=regular(path);relative=path.relative_to(root).as_posix()
            files[relative]=dict(size=info.st_size,sha256=file_hash(path))
            if len(files)>MAX_FILES:raise DataError('History inventory exceeds bound')
    return names,files


def make_plan(state,db,meta):
    root=state/'history';names,files=inventory(root);eligible=[];retained={}
    accepted={r['day']:r['hash'] for r in db.execute('SELECT day,hash FROM live_bars')}
    refs=set()
    for table in ('live_meta','live_bars','live_signals','live_orders','live_trades','live_events','live_snapshots'):
        for row in db.execute('SELECT * FROM '+table):
            for value in row:
                if isinstance(value,str):refs.update(re.findall(r'\d{8}T\d{6}_\d{6}Z',value))
    for name in names:
        folder=root/name
        try:
            if name in refs:raise DataError('referenced')
            relative=[p[len(name)+1:] for p in files if p.startswith(name+'/')]
            if not ROOT_FILES<={p for p in relative if '/' not in p} or any(
                    p not in ROOT_FILES and not re.fullmatch(r'raw/\d{4}\.json',p) for p in relative):raise DataError('layout')
            manifest,rows=load_snapshot(folder)
            with (folder/'candles.csv').open(encoding='utf-8-sig',newline='') as csvfile:
                reader=csv.DictReader(csvfile)
                if tuple(reader.fieldnames or ())!=FIELDS or list(reader)!=[{k:str(r[k]) for k in FIELDS} for r in rows]:raise DataError('CSV disagrees with canonical JSON')
            instrument=json.loads((folder/'instrument.json').read_text())
            if manifest['uid']!=UID or manifest['from']!=meta['source_from'] or instrument.get('uid')!=UID or instrument.get('ticker')!='GLDRUBF':raise DataError('identity')
            if not rows or not any(r['is_complete'] for r in rows):raise DataError('no completed rows')
            if any(accepted.get(r['provider_day'])!=candle_hash(r) for r in rows if r['is_complete']):raise DataError('unaccepted or revised')
        except (DataError,ValueError,KeyError,TypeError,OSError):retained[name]='unverified_or_referenced_keep'
        else:eligible.append(name)
    info=root.stat()
    result=dict(schema=1,ledger_id=meta['ledger_id'],database_sha256=file_hash(state/'live.sqlite3'),
        history_identity=[info.st_dev,info.st_ino],files=files,eligible=eligible,retained=retained,
        markers={name:file_hash(state/name) for name in ('LEDGER_INITIALIZED.json','live.highwater.json')})
    if len(encoded(result))>MAX_PLAN_BYTES:raise DataError('History plan exceeds bound')
    return result


def selected(plan):
    return {name:info for name,info in plan['files'].items() if name.split('/')[0] in plan['eligible']}


def safe_relative(name):
    path=PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or len(path.parts) not in (2,3) or not STAMP.fullmatch(path.parts[0]):raise DataError('Unsafe archive member')
    if not (len(path.parts)==2 and path.parts[1] in ROOT_FILES or len(path.parts)==3 and path.parts[1]=='raw' and re.fullmatch(r'\d{4}\.json',path.parts[2])):
        raise DataError('Unknown archive member')
    return path


def verify_archive(archive,files,destination=None,restore_names=None):
    seen=set()
    with tarfile.open(archive,'r|gz') as tar:
        for member in tar:
            rel=safe_relative(member.name)
            if not member.isfile() or member.name not in files or member.name in seen or member.size!=files[member.name]['size']:
                raise DataError('Archive inventory mismatch')
            seen.add(member.name);h=hashlib.sha256()
            with closing(tar.extractfile(member)) as src:
                output=None
                if destination is not None and (restore_names is None or rel.parts[0] in restore_names):
                    target=destination/str(rel);target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);output=os.fdopen(fd,'wb')
                try:
                    for block in iter(lambda:src.read(1024*1024),b''):
                        h.update(block)
                        if output is not None:output.write(block)
                    if output is not None:output.flush();os.fsync(output.fileno())
                finally:
                    if output is not None:output.close()
            if h.hexdigest()!=files[member.name]['sha256']:raise DataError('Archive content mismatch')
    if seen!=set(files):raise DataError('Incomplete archive')


class BudgetWriter:
    def __init__(self,file,state):self.file=file;self.state=state;self.count=0
    def write(self,data):
        require_space(self.state);self.count+=len(data)
        if self.count>MAX_ARCHIVE_BYTES:raise DataError('Archive exceeds disk budget')
        return self.file.write(data)


def quarantine(state,db,meta,plan,acknowledge):
    if acknowledge!=ACK or make_plan(state,db,meta)!=plan:raise DataError('Plan changed or acknowledgement missing')
    files=selected(plan)
    if not files:raise DataError('No verified disposable snapshots')
    require_space(state)
    runs=state/'storage-maintenance';runs.mkdir(mode=0o700,exist_ok=True)
    for prior in runs.iterdir():
        if prior.is_symlink() or not prior.is_dir() or not (prior/'receipt.json').is_file():raise DataError('Previous incomplete maintenance requires review')
        if (prior/'plan.json').is_file() and json.loads((prior/'plan.json').read_text())==plan:raise DataError('Reuse the existing maintenance archive')
    run=runs/uuid4().hex;run.mkdir(mode=0o700)
    archive=run/'history.tar.gz';fd=os.open(archive,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as out:
        with tarfile.open(fileobj=BudgetWriter(out,state),mode='w|gz',bufsize=1024*1024) as tar:
            for name,info in files.items():
                path=state/'history'/name;regular(path)
                item=tarfile.TarInfo(name);item.size=info['size'];item.mode=0o600
                with path.open('rb') as src:tar.addfile(item,src)
        out.flush();os.fsync(out.fileno())
    verify_archive(archive,files)
    # Re-check the source before moving, including unexpected additions.
    if make_plan(state,db,meta)!=plan:raise DataError('History changed during archival')
    atomic_json(run/'plan.json',plan)
    receipt=dict(schema=1,ledger_id=meta['ledger_id'],archive_sha256=file_hash(archive),plan_sha256=digest(encoded(plan)),stage='archived')
    atomic_json(run/'receipt.json',receipt);(run/'quarantine').mkdir(mode=0o700)
    sync_directory(run);sync_directory(runs);sync_directory(state)
    for name in plan['eligible']:os.rename(state/'history'/name,run/'quarantine'/name)
    sync_directory(state/'history');sync_directory(run/'quarantine')
    receipt['stage']='quarantined';atomic_json(run/'receipt.json',receipt)
    sync_directory(run)
    return run


def load_run(state,meta,run):
    run=Path(run).resolve()
    if run.parent!=state/'storage-maintenance' or not re.fullmatch('[0-9a-f]{32}',run.name):raise DataError('Local maintenance run required')
    for name in ('plan.json','receipt.json','history.tar.gz'):regular(run/name)
    if (run/'plan.json').stat().st_size>MAX_PLAN_BYTES:raise DataError('Plan exceeds bound')
    plan=json.loads((run/'plan.json').read_text());receipt=json.loads((run/'receipt.json').read_text())
    if receipt['ledger_id']!=meta['ledger_id'] or digest(encoded(plan))!=receipt['plan_sha256'] or file_hash(run/'history.tar.gz')!=receipt['archive_sha256']:
        raise DataError('Archive receipt mismatch')
    files=selected(plan);verify_archive(run/'history.tar.gz',files)
    return run,plan,receipt,files


def purge(state,meta,run,acknowledge):
    if acknowledge!=ACK:raise DataError('Explicit purge acknowledgement required')
    run,plan,receipt,files=load_run(state,meta,run)
    if receipt['stage'] not in ('quarantined','purged','restored'):raise DataError('Quarantine not complete; restore first')
    root=run/'quarantine'
    # Validate EVERYTHING remaining before unlinking anything; missing files are
    # allowed for safe continuation after interrupted purge, archive is complete.
    _,remaining=inventory(root)
    if any(name not in files or info!=files[name] for name,info in remaining.items()):raise DataError('Quarantine changed')
    for name in remaining:regular(root/name)
    for name in remaining:(root/name).unlink()
    for folder in sorted(root.rglob('*'),key=lambda p:len(p.parts),reverse=True):
        if folder.is_dir():folder.rmdir()
    sync_directory(root)
    receipt['stage']='purged';atomic_json(run/'receipt.json',receipt)
    sync_directory(run)
    return dict(category='history_purged',files_removed=len(remaining),archive_retained=True)


def restore(state,meta,run,acknowledge):
    if acknowledge!=ACK:raise DataError('Explicit restore acknowledgement required')
    run,plan,receipt,files=load_run(state,meta,run)
    from .live_storage import space
    history=state/'history'
    if history.is_symlink():raise DataError('History symlink refused')
    history.mkdir(mode=0o700,exist_ok=True)
    # Existing copies may be a previous interrupted restore, never overwrite.
    needed=[]
    for name in plan['eligible']:
        target=history/name
        if target.exists():
            _,current=inventory_for_one(history,name)
            expected={key:info for key,info in files.items() if key.startswith(name+'/')}
            if current!=expected:raise DataError('Restore destination differs')
        else:needed.append(name)
    if any(p.name.startswith('restore-') for p in run.iterdir()):raise DataError('Previous interrupted restore requires review')
    _,remaining=inventory(run/'quarantine')
    if any(name not in files or info!=files[name] for name,info in remaining.items()):raise DataError('Quarantine changed')
    movable=[name for name in needed if {k:v for k,v in remaining.items() if k.startswith(name+'/')}=={k:v for k,v in files.items() if k.startswith(name+'/')}]
    copied=set(needed)-set(movable);stage=None
    if copied:
        require_space(state)
        if space(state)['free_bytes']<sum(i['size'] for name,i in files.items() if name.split('/')[0] in copied)+space(state)['required_bytes']:raise DataError('Restore space insufficient')
        stage=run/('restore-'+uuid4().hex);stage.mkdir(mode=0o700)
        try:verify_archive(run/'history.tar.gz',files,stage,copied)
        except BaseException:
            cleanup_stage(stage,files)
            raise
    for name in needed:
        if (history/name).exists():raise DataError('Restore destination appeared concurrently')
        os.rename((run/'quarantine' if name in movable else stage)/name,history/name)
    # Staging copies left by existing identical destinations are disposable;
    # no recursive delete is used on a caller-supplied path.
    if stage is not None:cleanup_stage(stage,files)
    receipt['stage']='restored';atomic_json(run/'receipt.json',receipt)
    sync_directory(history);sync_directory(run)
    return dict(category='history_restored',database_not_replaced=True)


def cleanup_stage(stage,files):
    paths=list(stage.rglob('*'))
    for path in paths:
        if path.is_symlink():raise DataError('Unexpected staged symlink')
        if not path.is_dir():
            regular(path)
            if path.relative_to(stage).as_posix() not in files:raise DataError('Unknown staged file')
    for path in sorted(paths,key=lambda p:len(p.parts),reverse=True):
        if path.is_dir():path.rmdir()
        else:path.unlink()
    stage.rmdir()


def inventory_for_one(history,name):
    # inventory() accepts a root of timestamp folders; build only this folder's
    # map without touching its neighbours (which may be retained failures).
    folder=history/name
    if folder.is_symlink() or not folder.is_dir():raise DataError('Invalid restore destination')
    files={}
    for path in folder.rglob('*'):
        if path.is_symlink():raise DataError('Restore symlink refused')
        if path.is_dir():continue
        info=regular(path);files[path.relative_to(history).as_posix()]=dict(size=info.st_size,sha256=file_hash(path))
    return [name],files


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['plan','quarantine','purge','restore'])
    p.add_argument('--config',type=Path,default=Path('/etc/gldrubf-live/config.json'))
    p.add_argument('--state',type=Path,default=Path('/var/lib/gldrubf-live'))
    p.add_argument('--plan',type=Path);p.add_argument('--run',type=Path);p.add_argument('--acknowledge')
    a=p.parse_args(argv)
    try:
        with locked(a.config,a.state) as (state,db,meta,check):
            if a.command=='plan':
                result=make_plan(state,db,meta);require_space(state)
                output=state/'history-cleanup-plan.json'
                if output.exists():raise DataError('Previous plan exists; preserve it')
                atomic_json(output,result)
                result=dict(category='history_plan_created',eligible=len(result['eligible']),retained=len(result['retained']),plan=output.name)
            elif a.command=='quarantine':
                if a.plan is None or a.plan.stat().st_size>MAX_PLAN_BYTES:raise DataError('Bounded plan required')
                run=quarantine(state,db,meta,json.loads(a.plan.read_text()),a.acknowledge)
                result=dict(category='history_quarantined',run='storage-maintenance/'+run.name,space_not_yet_freed=True)
            elif a.command=='purge':result=purge(state,meta,a.run,a.acknowledge)
            else:result=restore(state,meta,a.run,a.acknowledge)
            check();print(json.dumps(result));return 0
    except Exception:
        print(json.dumps(dict(category='history_maintenance_refused',database_not_deleted=True)));return 78


if __name__=='__main__':raise SystemExit(main())
