"""Synthetic API/storage tests only. No real trading or VPS access."""
import contextlib
import errno
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from src.gldrubf_bot import live,live_recovery,live_storage as storage
from src.gldrubf_bot.history import download_daily,load_snapshot,encoded,digest
from src.gldrubf_bot.live_api import UID
from src.gldrubf_bot.live_recovery import RecoveryLoop
from src.gldrubf_bot.models import DataError,iso
from src.gldrubf_bot.operations import atomic_json
from tests.helpers import SQLiteResourceTestCase,UP
from tests import history_helpers as hh,test_live as fixtures
from tests.test_api import FakeResponse,make_client

INST=replace(hh.INST,uid=UID)


def client(rows=None):return hh.client_for(hh.candles() if rows is None else rows)[0]


class MemoryHistoryTests(unittest.TestCase):
    def fetch(self,rows=None,previous=None,clock=hh.NOW):
        return storage.fetch_history(client(rows),INST,hh.START,clock,previous=previous,clock=lambda:clock)

    def test_identical_rows_to_original_downloader_without_persistent_files(self):
        with TemporaryDirectory() as folder:
            original=download_daily(client(),INST,hh.START,hh.NOW,Path(folder)/'snapshot',clock=lambda:hh.NOW,make_template=False)
            old,rows=load_snapshot(original);batch=self.fetch();manifest,new=batch.load()
            self.assertEqual(rows,new)
            self.assertEqual(old['candles_sha256'],digest(encoded(rows)+b'\n'))
            self.assertEqual(manifest['candles_sha256'],digest(encoded(rows)))
            self.assertEqual(manifest['from'],old['from']);self.assertEqual(manifest['to'],old['to'])

    def test_incomplete_to_complete_is_allowed_but_completed_revision_or_removal_is_not(self):
        rows=hh.candles();rows[-1]['isComplete']=False
        previous=self.fetch(rows);complete=self.fetch(hh.candles(),previous)
        self.assertTrue(complete.rows[-1]['is_complete'])
        revised=hh.candles();revised[0]['close']=hh.candles()[1]['close'];revised[0]['high']=dict(units='1000',nano=0)
        with self.assertRaises(DataError):self.fetch(revised,complete)
        with self.assertRaises(DataError):self.fetch(hh.candles()[1:],complete)
        with self.assertRaises(DataError):self.fetch(rows,complete)

    def test_duplicates_order_future_and_callback_restoration(self):
        rows=hh.candles()
        self.assertEqual(len(self.fetch(rows+[rows[-1]]).rows),len(rows))
        # A repeated endpoint inside sorted data is supported, unsorted source is not.
        with self.assertRaises(DataError):self.fetch(list(reversed(rows)))
        conflict=json.loads(json.dumps(rows[-1]));conflict['volume']='11'
        with self.assertRaises(DataError):self.fetch(rows+[conflict])
        c=client();prior=Mock();c.on_candles=prior
        with patch.object(c,'candles',side_effect=DataError('fixture')):
            with self.assertRaises(DataError):storage.fetch_history(c,INST,hh.START,hh.NOW,clock=lambda:hh.NOW)
        self.assertIs(c.on_candles,prior)
        with self.assertRaises(DataError):storage.fetch_history(c,INST,hh.START,hh.NOW+timedelta(days=1),clock=lambda:hh.NOW)

    def test_future_observation_size_and_tamper_are_rejected(self):
        batch=self.fetch();batch.rows[0]['close']='101'
        with self.assertRaises(DataError):batch.load()
        with patch.object(storage,'MAX_HISTORY_ROWS',1):
            with self.assertRaises(DataError):self.fetch()
        with patch.object(storage,'MAX_RAW_BYTES',1):
            with self.assertRaises(DataError):self.fetch()
        clock=Mock(side_effect=[hh.NOW,hh.NOW-timedelta(seconds=1)])
        with self.assertRaises(DataError):storage.fetch_history(client(),INST,hh.START,hh.NOW,clock=clock)

    def test_three_virtual_days_do_not_create_any_history_files_or_extra_requests(self):
        previous=None
        with TemporaryDirectory() as folder:
            path=Path(folder);before=list(path.iterdir());now=hh.NOW
            c,requests,_=hh.client_for(hh.candles())
            for i in range(3*24*60):
                at=now+timedelta(minutes=i)
                previous=storage.fetch_history(c,INST,hh.START,at,previous=previous,clock=lambda:at)
            self.assertEqual(list(path.iterdir()),before)
            self.assertEqual(len(requests),3*24*60)  # Same one <90-day chunk per refresh.
            self.assertEqual(len(previous.rows),len(hh.candles()))

    def test_chunk_boundaries_use_same_number_of_api_requests_and_deduplicate(self):
        raw=[dict(hh.candles()[0],time=iso(hh.START+timedelta(days=i))) for i in range(200)]
        requests=[]
        def transport(request,timeout):
            payload=json.loads(request.data);requests.append(payload)
            rows=[r for r in raw if payload['from'][:10]<=r['time'][:10]<=payload['to'][:10]]
            return FakeResponse(json.dumps(dict(candles=rows)).encode())
        c=make_client(transport=transport);end=hh.START+timedelta(days=200)
        batch=storage.fetch_history(c,INST,hh.START,end,clock=lambda:end)
        self.assertEqual(len(batch.rows),200);self.assertEqual(len(requests),3)


class StorageTests(SQLiteResourceTestCase):
    cli_environment=fixtures.LiveEngineTests.cli_environment
    def setUp(self):
        super().setUp();self.tmp=TemporaryDirectory(prefix='bounded live storage ');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.c=fixtures.config();self.now=hh.NOW
        self.store=storage.StorageStore(self.root/'live.sqlite3',live.fingerprint(self.c),hh.START,self.now)
        self.controls=live.Controls(self.root,self.store,self.c,True,lambda:self.now)
        self.broker=fixtures.FakeBroker(lambda:self.now);self.broker.operations=Mock(return_value=[])
        self.engine=live.Engine(self.store,self.broker,self.controls,lambda:self.now)
        atomic_json(self.root/'LEDGER_INITIALIZED.json',dict(ledger_id=self.store.meta()['ledger_id']))
        atomic_json(self.root/'LIVE_PERMISSION.json',dict(ack=live.ACK,config_hash=live.fingerprint(self.c),ledger_id=self.store.meta()['ledger_id'],
            issued_at=iso(self.now-timedelta(seconds=1)),expires_at=iso(self.now+timedelta(days=10))))

    def test_actual_loop_uses_memory_and_sqlite_after_restart(self):
        c=client();self.broker.read=c;c.instrument=Mock(return_value=INST)
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now)
        self.assertTrue(loop.history());self.assertFalse((self.root/'history').exists())
        accepted=self.store.meta()['bootstrap']
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now)
        self.assertTrue(loop.history());self.assertEqual(self.store.meta()['bootstrap'],accepted)
        self.assertEqual(self.store.signal(),None)
        with patch.object(c,'candles',wraps=c.candles) as calls:
            self.assertTrue(loop.history());calls.assert_not_called()

    def test_restart_still_rejects_missing_and_revised_accepted_bars(self):
        self.engine.ingest(storage.fetch_history(client(),INST,hh.START,self.now,clock=lambda:self.now))
        for raw in (hh.candles()[1:],hh.candles()):
            if len(raw)==len(hh.candles()):raw[0]['volume']='11'
            batch=storage.fetch_history(client(raw),INST,hh.START,self.now,clock=lambda:self.now)
            with self.assertRaises(DataError):self.engine.ingest(batch)

    def test_incomplete_candle_does_not_enter_sqlite_or_create_signal(self):
        raw=hh.candles();raw[-1]['isComplete']=False
        self.engine.ingest(storage.fetch_history(client(raw),INST,hh.START,self.now,clock=lambda:self.now))
        with self.store.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM live_bars').fetchone()[0],len(raw)-1)
        self.assertIsNone(self.store.signal())

    def test_diagnostic_counts_and_physical_size_plateau_without_deleting_events(self):
        self.store.halt('CRITICAL_KEEP',self.now);before=self.store.meta()
        for i in range(1500):
            for kind in storage.SNAPSHOT_LIMITS:self.store.snapshot(kind,dict(sequence=i),self.now+timedelta(seconds=i))
            if i==749:middle=self.store.path.stat().st_size
        self.assertLessEqual(self.store.path.stat().st_size,middle+64*1024)
        self.assertEqual(self.store.meta(),before)
        with self.store.db() as db:
            for kind,limit in storage.SNAPSHOT_LIMITS.items():self.assertEqual(db.execute('SELECT COUNT(*) FROM live_snapshots WHERE kind=?',(kind,)).fetchone()[0],limit)
            self.assertEqual(db.execute('SELECT category FROM live_events').fetchone()[0],'CRITICAL_KEEP')
            self.assertEqual(db.execute('PRAGMA quick_check').fetchone()[0],'ok')

    def test_identical_report_dedup_keeps_changed_order_reports_and_latest_time(self):
        for i in range(100):self.store.snapshot('ORDER_REPORT',dict(request_id='fixture',status='NEW'),self.now+timedelta(seconds=i))
        self.store.snapshot('ORDER_REPORT',dict(request_id='fixture',status='PARTIALLYFILL'),self.now+timedelta(seconds=100))
        with self.store.db() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM live_snapshots WHERE kind='ORDER_REPORT'").fetchone()[0],2)
        self.store.trim_diagnostics()
        with self.store.db() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM live_snapshots WHERE kind='ORDER_REPORT'").fetchone()[0],2)

    def test_existing_diagnostics_trim_and_protected_tables_unchanged(self):
        # Previous implementation, then new bounded view of the SAME physical DB.
        legacy=storage.LedgerStore.__new__(storage.LedgerStore);legacy.path=self.store.path
        for i in range(100):legacy.snapshot('ACCOUNT',dict(i=i),self.now)
        legacy.snapshot('UNKNOWN_FUTURE_AUDIT',dict(keep=True),self.now)
        before=self.store.meta();marker=self.store.path.with_suffix('.highwater.json').read_bytes()
        self.store.trim_diagnostics();self.assertEqual(self.store.meta(),before)
        self.assertEqual(self.store.path.with_suffix('.highwater.json').read_bytes(),marker)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM live_snapshots WHERE kind='ACCOUNT'").fetchone()[0],64)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM live_snapshots WHERE kind='UNKNOWN_FUTURE_AUDIT'").fetchone()[0],1)

    def test_low_bytes_and_inodes_block_before_broker_or_intent_then_full_recovery(self):
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now,log=Mock())
        with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=1)):
            self.assertEqual(loop.run(once=True),75)
            self.assertFalse((self.root/'health.json').exists());self.broker.operations.assert_not_called()
            self.assertEqual(self.store.orders(),[]);self.assertIsNone(self.store.meta()['halt'])
            with patch.object(self.store,'orders',return_value=[dict(request_id='fixture')]):
                with self.assertRaises(storage.StorageLow):self.controls.guard('OrdersService/PostOrder',dict(orderId='fixture',accountId=self.c['account_id']))
        if hasattr(os,'statvfs'):
            with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=1024**3)),patch.object(storage.os,'statvfs',return_value=SimpleNamespace(f_files=100,f_favail=0)):
                with self.assertRaises(storage.StorageLow):storage.require_space(self.root)
        loop.history=Mock(return_value=True)
        self.assertEqual(loop.run(once=True),0)
        self.assertFalse(loop.recovering);self.assertFalse(loop.had_storage_wait)
        self.broker.operations.assert_called_once()

    def test_low_space_never_clears_manual_stop_or_critical_halt(self):
        self.store.halt('UNKNOWN_POST_OUTCOME',self.now);atomic_json(self.root/'STOP',dict(reason='manual'))
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now,log=Mock())
        with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
            self.assertEqual(loop.run(once=True),78)
        self.assertEqual(self.store.meta()['halt'],'UNKNOWN_POST_OUTCOME');self.assertTrue((self.root/'STOP').exists())

    def test_payload_limit_and_disk_reserve_include_sqlite_journal_headroom(self):
        with self.assertRaises(DataError):self.store.snapshot('ACCOUNT',dict(raw='x'*65536),self.now)
        with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=100*1024**2)):
            self.assertFalse(storage.space(self.root)['sufficient'])

    def test_readonly_disk_probe_returns_metrics_and_no_secret(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:self.assertEqual(storage.main(['--state',str(self.root)]),0)
        self.assertTrue(json.loads(output.getvalue())['sufficient'])
        with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=0)),contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(storage.main(['--state',str(self.root)]),75)
        self.assertFalse(json.loads(output.getvalue())['sufficient'])

    def test_space_loss_during_history_read_blocks_sqlite_ingestion(self):
        c=client();c.instrument=Mock(return_value=INST);self.broker.read=c
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now)
        with patch.object(live_recovery,'require_space',side_effect=[None,storage.StorageLow('fixture')]):
            with self.assertRaises(storage.StorageLow):loop.history()
        with self.store.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM live_bars').fetchone()[0],0)
        self.assertFalse((self.root/'history').exists())

    def test_actual_enospc_is_critical_and_never_treated_as_api_outage(self):
        cfg,credential,locks,clock,factory=self.cli_environment()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock), \
             patch.object(live,'Broker',side_effect=factory),patch.object(storage.StorageStore,'snapshot',side_effect=OSError(errno.ENOSPC,'fixture')), \
             contextlib.redirect_stdout(io.StringIO()):
            result=live.main(['run','--allow-live','--once','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)])
        self.assertEqual(result,78);self.assertTrue(self.store.meta()['halt']);self.assertFalse(self.broker.posts)

    def test_revision_evidence_is_preserved_in_critical_events_without_raw_files(self):
        self.engine.ingest(storage.fetch_history(client(),INST,hh.START,self.now,clock=lambda:self.now))
        changed=hh.candles();changed[0]['volume']='11'
        c=client(changed);c.instrument=Mock(return_value=INST);self.broker.read=c
        cfg,credential,locks,clock,factory=self.cli_environment()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock), \
             patch.object(live,'Broker',side_effect=factory),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live.main(['run','--allow-live','--once','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)]),78)
        with self.store.db() as db:detail=json.loads(db.execute('SELECT details FROM live_events ORDER BY id DESC LIMIT 1').fetchone()[0])
        self.assertEqual(detail['category'],'history_revision');self.assertEqual(detail['before']['volume'],10);self.assertEqual(detail['after']['volume'],11)
        self.assertFalse((self.root/'history').exists());self.assertFalse(self.broker.posts)

    def test_retention_preserves_signals_orders_fills_and_highwater(self):
        warm=UP[:50]+[UP[49]];self.store.ingest(fixtures.rows(warm,self.now),self.now)
        self.now+=timedelta(seconds=1);self.store.ingest(fixtures.rows(warm+[UP[-1]],self.now),self.now)
        self.now+=timedelta(seconds=1);self.broker.guard=self.controls.guard
        self.assertEqual(self.engine.step(),'ORDER_SENT_OPEN');self.now+=timedelta(seconds=1);self.broker.fill(2)
        self.assertEqual(self.engine.step(),'TARGET_CONFIRMED')
        def state():
            with self.store.db() as db:return {t:[tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in ('live_meta','live_bars','live_signals','live_orders','live_trades','live_events')}
        before=state();water=self.store.path.with_suffix('.highwater.json').read_bytes()
        for i in range(100):self.store.snapshot('ACCOUNT',dict(i=i),self.now)
        self.store.trim_diagnostics()
        self.assertEqual(state(),before);self.assertEqual(self.store.path.with_suffix('.highwater.json').read_bytes(),water)


class JournalTests(unittest.TestCase):
    def test_only_live_has_namespace_and_byte_limits(self):
        unit=Path('deploy/live/gldrubf-live.service').read_text()
        self.assertIn('LogNamespace=gldrubf-live',unit)
        conf=Path('deploy/live/journald-limits.conf').read_text()
        for value in ('SystemMaxUse=32M','RuntimeMaxUse=8M','MaxRetentionSec=7day'):self.assertIn(value,conf)
        self.assertNotIn('LogNamespace=gldrubf-live',Path('deploy/linux/gldrubf-paper.service').read_text())
