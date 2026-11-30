"""Explicit cleanup/restore of synthetic files; protected SQLite stays identical."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import io
import json
import os
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.gldrubf_bot import live,live_storage_maintenance as maintenance,live_storage_upgrade as upgrade
from src.gldrubf_bot import live_recovery_upgrade as base
from src.gldrubf_bot.history import download_daily
from src.gldrubf_bot.live_api import UID
from src.gldrubf_bot.locking import runner_lock
from src.gldrubf_bot.models import DataError
from src.gldrubf_bot.operations import atomic_json
from tests.helpers import SQLiteResourceTestCase,UP
from tests import history_helpers as hh,test_live as fixtures


@unittest.skipUnless(os.name=='posix','Linux offline maintenance tools')
class MaintenanceTests(SQLiteResourceTestCase):
    def setUp(self):
        super().setUp();self.tmp=TemporaryDirectory(prefix='market history cleanup ');self.addCleanup(self.tmp.cleanup)
        self.state=Path(self.tmp.name);self.c=fixtures.config();self.cfg=self.state/'config.json';self.cfg.write_text(json.dumps(self.c))
        self.locks=self.state/'locks';self.locks.mkdir();self.enterContext(patch.object(live,'ACCOUNT_LOCK_ROOT',self.locks))
        self.enterContext(patch.object(maintenance,'service_identity'));self.enterContext(patch.object(base,'service_identity'))
        self.store=live.Store(self.state/'live.sqlite3',live.fingerprint(self.c),hh.START,hh.NOW)
        self.store.ingest(fixtures.rows(UP+[1,1],hh.NOW),hh.NOW)
        self.store.halt('MANUAL_KEEP',hh.NOW)
        atomic_json(self.state/'LEDGER_INITIALIZED.json',dict(ledger_id=self.store.meta()['ledger_id']))
        atomic_json(self.state/'STOP',dict(reason='manual'))
        atomic_json(self.state/'LIVE_PERMISSION.json',dict(config_hash=live.fingerprint(self.c)))
        self.names=[]
        for i in range(2):
            now=hh.NOW+timedelta(seconds=i);name=now.strftime('%Y%m%dT%H%M%S_%fZ');self.names.append(name)
            c,_,_=hh.client_for(hh.candles())
            download_daily(c,replace(hh.INST,uid=UID),hh.START,now,self.state/'history'/name,clock=lambda:now,make_template=False)

    @contextmanager
    def locked(self):
        with maintenance.locked(self.cfg,self.state) as result:yield result

    def protected(self):
        return {name:(self.state/name).read_bytes() for name in ('live.sqlite3','LEDGER_INITIALIZED.json','live.highwater.json','STOP','LIVE_PERMISSION.json','config.json')}

    def quarantine(self):
        with self.locked() as (state,db,meta,check):
            plan=maintenance.make_plan(state,db,meta)
            return maintenance.quarantine(state,db,meta,plan,maintenance.ACK)

    def test_plan_verifies_accepted_rows_and_has_no_database_writes(self):
        before=self.protected()
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            self.assertEqual(plan['eligible'],self.names);self.assertEqual(plan['retained'],{})
            self.assertEqual(len(plan['files']),12)
        self.assertEqual(self.protected(),before)

    def test_archive_quarantine_purge_restore_preserves_all_original_bytes(self):
        before=self.protected();_,original=maintenance.inventory(self.state/'history')
        run=self.quarantine();self.assertEqual(list((self.state/'history').iterdir()),[])
        with self.locked() as (state,db,meta,_):
            result=maintenance.purge(state,meta,run,maintenance.ACK)
            self.assertGreater(result['files_removed'],0)
            self.assertTrue((run/'history.tar.gz').exists())
            maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertEqual(maintenance.inventory(self.state/'history')[1],original)
        self.assertEqual(self.protected(),before)

    def test_unknown_files_failed_and_corrupt_snapshots_are_retained(self):
        bad=self.state/'history'/self.names[0];(bad/'evidence_template.json').write_text('{"manual":"keep"}')
        (self.state/'history'/self.names[1]/'raw/0000.json').write_text('corrupt')
        before=self.protected()
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            self.assertEqual(plan['eligible'],[]);self.assertEqual(set(plan['retained']),set(self.names))
            with self.assertRaises(DataError):maintenance.quarantine(state,db,meta,plan,maintenance.ACK)
        self.assertEqual(self.protected(),before)

    def test_unknown_top_level_symlinks_and_hardlinks_refuse_cleanup(self):
        file=self.state/'history'/self.names[0]/'candles.csv'
        saved=file.read_bytes();file.unlink();file.symlink_to(self.store.path)
        with self.locked() as (state,db,meta,_):
            with self.assertRaises(DataError):maintenance.make_plan(state,db,meta)
        file.unlink();file.write_bytes(saved)
        target=self.state/'history'/self.names[1]/'candles.csv';target.unlink();os.link(file,target)
        with self.locked() as (state,db,meta,_):
            with self.assertRaises(DataError):maintenance.make_plan(state,db,meta)

    def test_changed_plan_or_missing_ack_cannot_move_files(self):
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            with self.assertRaises(DataError):maintenance.quarantine(state,db,meta,plan,None)
            (state/'history'/self.names[0]/'candles.csv').write_text('changed')
            with self.assertRaises(DataError):maintenance.quarantine(state,db,meta,plan,maintenance.ACK)
        self.assertEqual(sorted(p.name for p in (self.state/'history').iterdir()),self.names)

    def test_purge_checks_archive_before_removing_any_file(self):
        run=self.quarantine();before=maintenance.inventory(run/'quarantine')[1]
        with (run/'history.tar.gz').open('ab') as archive:archive.write(b'corrupt')
        with self.locked() as (state,db,meta,_):
            with self.assertRaises(DataError):maintenance.purge(state,meta,run,maintenance.ACK)
        self.assertEqual(maintenance.inventory(run/'quarantine')[1],before)

    def test_changed_quarantine_refuses_all_deletion(self):
        run=self.quarantine();(run/'quarantine'/self.names[0]/'candles.csv').write_text('changed')
        with self.locked() as (state,db,meta,_):
            with self.assertRaises(DataError):maintenance.purge(state,meta,run,maintenance.ACK)
        self.assertTrue((run/'quarantine'/self.names[1]/'candles.csv').exists())

    def test_restore_partial_quarantine_and_interrupted_purge(self):
        run=self.quarantine()
        # One already removed file simulates a crash during a verified purge.
        (run/'quarantine'/self.names[0]/'candles.csv').unlink()
        with self.locked() as (state,db,meta,_):
            maintenance.purge(state,meta,run,maintenance.ACK)
            maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertTrue((self.state/'history'/self.names[0]/'candles.csv').exists())

    def test_restore_refuses_overwrite_of_a_different_existing_snapshot(self):
        run=self.quarantine();folder=self.state/'history'/self.names[0];folder.mkdir();(folder/'manual').write_text('keep')
        with self.locked() as (state,db,meta,_):
            with self.assertRaises(DataError):maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertEqual((folder/'manual').read_text(),'keep')
        self.assertFalse(any(p.name.startswith('restore-') for p in run.iterdir()))

    def test_restore_is_idempotent_and_does_not_accumulate_staging_copies(self):
        run=self.quarantine()
        with self.locked() as (state,db,meta,_):
            maintenance.restore(state,meta,run,maintenance.ACK)
            maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertFalse(any(p.name.startswith('restore-') for p in run.iterdir()))

    def test_intact_quarantine_rolls_back_by_rename_without_space_for_second_copy(self):
        run=self.quarantine()
        with self.locked() as (state,db,meta,_),patch.object(maintenance,'require_space',side_effect=DataError('no copy budget')):
            maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertEqual(sorted(p.name for p in (self.state/'history').iterdir()),self.names)
        self.assertEqual(list((run/'quarantine').iterdir()),[])

    def test_csv_manual_changes_are_retained_even_with_valid_json(self):
        (self.state/'history'/self.names[0]/'candles.csv').write_text('manual unrelated data')
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            self.assertEqual(plan['eligible'],[self.names[1]])

    def test_archive_budget_failure_leaves_sources_and_blocks_repeat_accumulation(self):
        before=self.protected()
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            with patch.object(maintenance,'MAX_ARCHIVE_BYTES',1):
                with self.assertRaises(DataError):maintenance.quarantine(state,db,meta,plan,maintenance.ACK)
            with self.assertRaises(DataError):maintenance.quarantine(state,db,meta,plan,maintenance.ACK)
        self.assertEqual(self.protected(),before)
        self.assertEqual(sorted(p.name for p in (self.state/'history').iterdir()),self.names)

    def test_tar_path_traversal_is_rejected_without_extracting_anything(self):
        path=self.state/'malicious.tar.gz'
        with tarfile.open(path,'w:gz') as tar:
            item=tarfile.TarInfo('../live.sqlite3');item.size=3;tar.addfile(item,io.BytesIO(b'bad'))
        before=self.protected()
        with self.assertRaises(DataError):maintenance.verify_archive(path,{'../live.sqlite3':dict(size=3,sha256='bad')},self.state/'unused')
        self.assertEqual(self.protected(),before);self.assertFalse((self.state/'unused').exists())

    def test_restore_after_purge_refuses_insufficient_space_without_touching_database(self):
        run=self.quarantine();before=self.protected()
        with self.locked() as (state,db,meta,_):
            maintenance.purge(state,meta,run,maintenance.ACK)
            with patch.object(maintenance,'require_space',side_effect=DataError('no restore space')):
                with self.assertRaises(DataError):maintenance.restore(state,meta,run,maintenance.ACK)
        self.assertEqual(self.protected(),before);self.assertTrue((run/'history.tar.gz').exists())

    def test_sqlite_path_reference_and_unaccepted_revision_are_retained(self):
        self.store.snapshot('AUDIT_REFERENCE',dict(path=str(self.state/'history'/self.names[0])),hh.NOW)
        with self.locked() as (state,db,meta,_):
            plan=maintenance.make_plan(state,db,meta)
            self.assertEqual(plan['eligible'],[self.names[1]])

    def test_concurrent_runner_prevents_offline_maintenance(self):
        with runner_lock(self.store.path):
            with self.assertRaises(DataError):
                with self.locked():pass

    def test_unknown_sqlite_table_requires_review_before_history_deletion(self):
        with self.store.db() as db:db.execute('CREATE TABLE foreign_history_reference(path TEXT)')
        before=self.protected()
        with self.assertRaises(DataError):
            with self.locked():pass
        self.assertEqual(self.protected(),before)
        self.assertEqual(sorted(p.name for p in (self.state/'history').iterdir()),self.names)

    def test_new_upgrade_from_exact_recovery_version_and_rollback(self):
        with self.store.db() as db:db.execute('UPDATE live_meta SET config_hash=?',(upgrade.source_fingerprint(self.c),))
        before={n:(self.state/n).read_bytes() for n in ('STOP','LIVE_PERMISSION.json','live.highwater.json')}
        result=upgrade.upgrade(self.cfg,self.state,apply=True,acknowledge=upgrade.ACK)
        self.assertEqual(self.store.meta()['config_hash'],live.fingerprint(self.c))
        self.assertTrue(result['backup'].startswith('storage-upgrades/'))
        upgrade.upgrade(self.cfg,self.state,apply=True,acknowledge=upgrade.ACK,rollback_backup=self.state/result['backup'])
        self.assertEqual(self.store.meta()['config_hash'],upgrade.source_fingerprint(self.c))
        for name,raw in before.items():self.assertEqual((self.state/name).read_bytes(),raw)
        self.assertEqual(self.store.meta()['halt'],'MANUAL_KEEP')

    def test_storage_upgrade_refuses_unknown_version(self):
        with self.store.db() as db:db.execute("UPDATE live_meta SET config_hash='unsupported'")
        with self.assertRaises(DataError):upgrade.upgrade(self.cfg,self.state,apply=True,acknowledge=upgrade.ACK)
        self.assertEqual(self.store.meta()['config_hash'],'unsupported')
