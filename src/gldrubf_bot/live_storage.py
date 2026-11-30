"""LIVE-only memory history and bounded disposable diagnostics. No PAPER changes."""
from dataclasses import dataclass
import json
import os
import shutil

from .api import quotation
from .history import candle_hash,candle_identity,compare_rows,digest,encoded,validate_rows
from .live_store import Store as LedgerStore
from .models import DataError,instant,iso

MIB=1024*1024
MAX_HISTORY_ROWS=10000
MAX_HISTORY_BYTES=8*MIB
MAX_RAW_BYTES=4*MIB
SNAPSHOT_LIMITS={'ACCOUNT':64,'HISTORY_AGE':8,'OPERATIONS':2,'RECOVERY_RISK':8,
                 'CAPITAL':32,'CAPITAL_PREFLIGHT':8}
DEDUP_KINDS=set(SNAPSHOT_LIMITS)|{'ORDER_REPORT'}
MIN_FREE_BYTES=256*MIB
MIN_FREE_INODES=256


class StorageLow(DataError):pass


class HistoryRevision(DataError):
    def __init__(self,before,after):
        super().__init__('Previously completed LIVE candle changed/disappeared')
        self.details=dict(category='history_revision',kind='completed_disappeared' if after is None else 'completed_revised',
            before=candle_identity(before),after=candle_identity(after) if after is not None else None)


def verify_accepted(store,rows):
    complete={r['provider_day']:r for r in rows if r['is_complete']}
    with store.db() as db:
        for old in db.execute('SELECT day,hash,payload FROM live_bars ORDER BY day'):
            new=complete.get(old['day'])
            if new is None or candle_hash(new)!=old['hash']:raise HistoryRevision(json.loads(old['payload']),new)


def space(state):
    state=os.fspath(state)
    free=shutil.disk_usage(state).free
    try:size=os.stat(os.path.join(state,'live.sqlite3')).st_size
    except FileNotFoundError:size=0
    required=max(MIN_FREE_BYTES,2*size+64*MIB)
    inodes=None
    if hasattr(os,'statvfs'):
        stats=os.statvfs(state)
        if stats.f_files:inodes=stats.f_favail
    return dict(free_bytes=free,required_bytes=required,sqlite_bytes=size,free_inodes=inodes,
                sufficient=free>=required and (inodes is None or inodes>=MIN_FREE_INODES))


def require_space(state):
    if not space(state)['sufficient']:raise StorageLow('LIVE_STORAGE_RESERVE_LOW')


@dataclass(frozen=True)
class MemoryHistory:
    manifest:dict
    rows:list

    def load(self):
        m=self.manifest;raw=encoded(self.rows)
        if len(self.rows)>MAX_HISTORY_ROWS or len(raw)>MAX_HISTORY_BYTES or digest(raw)!=m['candles_sha256']:
            raise DataError('Memory history size/hash mismatch')
        if m['status']!='valid_with_limits' or m['schema']!=1 or instant(m['from'])>=instant(m['to']) or instant(m['to'])>instant(m['captured_at']):
            raise DataError('Memory history manifest invalid')
        validate_rows(self.rows,m['uid'],instant(m['from']),instant(m['to']))
        if any(instant(r['observed_at'])>instant(m['captured_at']) for r in self.rows):raise DataError('Memory history future observation')
        return m,self.rows


def fetch_history(client,instrument,start,end,*,previous=None,clock):
    start,end,now=instant(start),instant(end),instant(clock())
    if instrument.ticker!='GLDRUBF' or not instrument.uid or start>=end or end>now:raise DataError('Invalid LIVE memory history range')
    observed={};last=now;count=0
    def record(payload,raw):
        nonlocal last,count
        received=instant(clock())
        if received<last or payload.get('instrumentId')!=instrument.uid or payload.get('interval')!='CANDLE_INTERVAL_DAY':
            raise DataError('LIVE history clock/UID/interval changed')
        if len(raw)>MAX_RAW_BYTES:raise DataError('LIVE history raw response too large')
        last=received;items=json.loads(raw).get('candles',[])
        if not isinstance(items,list):raise DataError('LIVE history candle array invalid')
        times=[];count+=len(items)
        if count>2*MAX_HISTORY_ROWS:raise DataError('LIVE history record count exceeded')
        for r in items:
            t=instant(r['time']);times.append(t)
            if start<=t<end:observed[iso(t)]=iso(received)
        if times!=sorted(times):raise DataError('LIVE raw history not chronological')
    prior=client.on_candles;client.on_candles=record
    try:
        candles=client.candles(instrument.uid,start,end)
        if len(candles)>MAX_HISTORY_ROWS:raise DataError('LIVE history row count exceeded')
        rows=[]
        for raw in candles:
            stamp=iso(raw['time'])
            rows.append(dict(uid=instrument.uid,time=stamp,provider_day=instant(stamp).date().isoformat(),
                **{k:format(quotation(raw[k]).normalize(),'f') for k in ('open','high','low','close')},
                volume=int(raw['volume']),is_complete=raw['isComplete'],observed_at=observed[stamp]))
        validate_rows(rows,instrument.uid,start,end)
        if previous is not None:
            old_m,old_rows=previous.load()
            change=next((c for c in compare_rows(old_m,old_rows,instrument.uid,rows,start,end) if c['kind'].startswith('completed_')),None)
            if change:
                before=next(r for r in old_rows if r['time']==change['time']);after=next((r for r in rows if r['time']==change['time']),None)
                raise HistoryRevision(before,after)
        batch=MemoryHistory(dict(schema=1,uid=instrument.uid,**{'from':iso(start),'to':iso(end)},
            captured_at=iso(last),status='valid_with_limits',candles_sha256=digest(encoded(rows))),rows)
        batch.load();return batch
    finally:client.on_candles=prior


class StorageStore(LedgerStore):
    """Schema unchanged; prune only explicitly disposable snapshot kinds.

    Bars/signals/orders/trades/events and unknown future kinds are never pruned.
    Freed SQLite pages are reused; no live VACUUM or replacement of the database.
    """
    def snapshot(self,kind,payload,now):
        if kind in SNAPSHOT_LIMITS:require_space(self.path.parent)
        raw=encoded(payload)
        maximum=16*MIB if kind=='OPERATIONS' else 64*1024
        if kind in DEDUP_KINDS and len(raw)>maximum:raise DataError('LIVE diagnostic payload exceeds bound')
        text=raw.decode()
        with self.db() as db:
            last=db.execute('SELECT id,payload FROM live_snapshots WHERE kind=? ORDER BY id DESC LIMIT 1',(kind,)).fetchone()
            if kind in DEDUP_KINDS and last and last['payload']==text:
                db.execute('UPDATE live_snapshots SET time=? WHERE id=?',(iso(now),last['id']))
            else:db.execute('INSERT INTO live_snapshots(time,kind,payload) VALUES(?,?,?)',(iso(now),kind,text))
            if kind in SNAPSHOT_LIMITS:
                db.execute('DELETE FROM live_snapshots WHERE kind=? AND id NOT IN (SELECT id FROM live_snapshots WHERE kind=? ORDER BY id DESC LIMIT ?)',
                    (kind,kind,SNAPSHOT_LIMITS[kind]))

    def trim_diagnostics(self):
        with self.db() as db:
            for kind,limit in SNAPSHOT_LIMITS.items():
                db.execute('DELETE FROM live_snapshots WHERE kind=? AND id NOT IN (SELECT id FROM live_snapshots WHERE kind=? ORDER BY id DESC LIMIT ?)',(kind,kind,limit))


def main(argv=None):
    import argparse
    from pathlib import Path
    p=argparse.ArgumentParser(description='Read-only LIVE disk/inode reserve probe; no API or credentials.')
    p.add_argument('--state',type=Path,default=Path('/var/lib/gldrubf-live'))
    a=p.parse_args(argv)
    try:
        result=space(a.state);print(json.dumps(result));return 0 if result['sufficient'] else 75
    except OSError:
        print(json.dumps(dict(category='storage_probe_failed')));return 78


if __name__=='__main__':raise SystemExit(main())
