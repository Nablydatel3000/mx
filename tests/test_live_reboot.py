"""Systemd/boot simulation, real temporary SQLite, mock broker only."""
import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import selectors
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from src.gldrubf_bot import live,live_lifecycle as life,live_process_control as control
from src.gldrubf_bot import live_reboot_upgrade as upgrade,live_recovery_upgrade as base
from src.gldrubf_bot.live_recovery import RecoveryLoop,ReadRetries
from src.gldrubf_bot.live_watchdog import ProgressWatchdog
from src.gldrubf_bot.live_storage import StorageLow
from src.gldrubf_bot.history import encoded
from src.gldrubf_bot.models import DataError,iso
from src.gldrubf_bot.operations import atomic_json
from src.gldrubf_bot.locking import runner_lock
from tests.helpers import SQLiteResourceTestCase,UP
from tests import test_live as fixtures,history_helpers as hh


@unittest.skipUnless(os.name=='posix','Linux/systemd lifecycle')
class RebootTests(SQLiteResourceTestCase):
    def setUp(self):
        super().setUp();self.tmp=TemporaryDirectory(prefix='live reboot ');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.now=hh.NOW;self.mono=0.;self.c=fixtures.config()
        self.store=live.Store(self.root/'live.sqlite3',live.fingerprint(self.c),hh.START,self.now)
        self.controls=live.Controls(self.root,self.store,self.c,True,lambda:self.now)
        atomic_json(self.root/'LEDGER_INITIALIZED.json',dict(ledger_id=self.store.meta()['ledger_id']))
        self.permission()
        self.broker=fixtures.FakeBroker(lambda:self.now);self.broker.operations=Mock(return_value=[])
        self.broker.retries=ReadRetries(sleep=Mock(),log=Mock());self.broker.guard=self.controls.guard
        self.engine=live.Engine(self.store,self.broker,self.controls,lambda:self.now)
        self.warm=UP[:50]+[UP[49]];self.store.ingest(fixtures.rows(self.warm,self.now),self.now)
        self.boot='00000000-0000-0000-0000-000000000001';self.tick='100';self.invocation=1
        self.enterContext(patch.object(life,'boot_id',side_effect=lambda:self.boot))
        self.enterContext(patch.object(control,'boot_id',side_effect=lambda:self.boot))
        self.enterContext(patch.object(life,'process_identity',side_effect=lambda pid:self.tick if pid==os.getpid() else None))
        self.enterContext(patch.object(control,'live_pid',side_effect=lambda pid:self.tick if pid==os.getpid() else None))
        self.enterContext(patch.dict(os.environ,INVOCATION_ID=f'{self.invocation:032x}',MAINPID=str(os.getpid()),SERVICE_RESULT='success',EXIT_CODE='exited',EXIT_STATUS='0'))
        life.approval(self.store,self.controls,lambda:self.now)

    signal=fixtures.LiveEngineTests.signal
    open_two=fixtures.LiveEngineTests.open_two
    cli_environment=fixtures.LiveEngineTests.cli_environment

    def permission(self):
        atomic_json(self.root/'LIVE_PERMISSION.json',dict(ack=live.ACK,config_hash=live.fingerprint(self.c),ledger_id=self.store.meta()['ledger_id'],
            issued_at=iso(self.now-timedelta(seconds=1)),expires_at=iso(self.now+timedelta(days=2))))

    def start(self):
        session=life.ProcessSession(self.store,self.controls,clock=lambda:self.now,monotonic=lambda:self.mono)
        session.begin();return session

    def loop(self,session):
        loop=RecoveryLoop(self.engine,Mock(),clock=lambda:self.now,sleep=Mock(),log=Mock(),lifecycle=session)
        def history(force=False):loop.history_fresh=True;return True
        loop.history=Mock(side_effect=history);return loop

    def ready(self,session):return self.loop(session).run(once=True)

    def host_stop(self,session):
        with patch.object(control,'system_state',return_value='stopping'):
            self.assertEqual(control.stop_request(self.root),'host')
        session.signal_stop();session.finish(0);control.exit_report(self.root)

    def next_process(self,reboot=False,seconds=15):
        self.tick=str(int(self.tick)+1);self.invocation+=1
        os.environ['INVOCATION_ID']=f'{self.invocation:032x}'
        self.now+=timedelta(seconds=seconds)
        if reboot:self.boot=f'00000000-0000-0000-0000-{self.invocation:012d}'

    def crash(self,result='signal',status='KILL'):
        with patch.dict(os.environ,SERVICE_RESULT=result,EXIT_CODE='killed',EXIT_STATUS=status):control.exit_report(self.root)
        self.next_process()

    def test_normal_reboot_flat_requires_reconciliation_and_preserves_permission(self):
        before=(self.root/'LIVE_PERMISSION.json').read_bytes();session=self.start();self.assertEqual(self.ready(session),0)
        self.host_stop(session);self.assertFalse((self.root/'STOP').exists());self.assertIsNone(self.store.meta()['halt'])
        self.next_process(reboot=True);restored=self.start();self.assertFalse(restored.authorized)
        self.assertEqual(restored.frame['reason'],'CONFIRMED_REBOOT');self.assertEqual(self.ready(restored),0)
        self.assertTrue(restored.authorized);self.assertFalse(self.broker.posts)
        self.assertEqual((self.root/'LIVE_PERMISSION.json').read_bytes(),before)

    def test_reboot_open_position_does_not_open_it_again(self):
        session=self.start();self.ready(session);self.open_two();before=len(self.broker.posts)
        self.host_stop(session);self.next_process(reboot=True);restored=self.start()
        self.assertEqual(self.ready(restored),0);self.assertEqual(self.store.position(),2)
        self.assertEqual(len(self.broker.posts),before)

    def test_reboot_active_order_monitors_same_uuid_without_repost(self):
        session=self.start();self.ready(session);self.signal();self.engine.step();key=self.broker.posts[0]['orderId']
        self.host_stop(session);self.next_process(reboot=True,seconds=30);restored=self.start()
        self.assertEqual(self.ready(restored),0);self.assertEqual(self.store.orders()[0]['request_id'],key)
        self.assertEqual(len(self.broker.posts),1);self.assertFalse(self.broker.cancels)
        self.broker.fill(2);self.assertEqual(self.ready(restored),0);self.assertEqual(self.store.position(),2)
        self.assertEqual(len(self.broker.posts),1)

    def test_expired_active_order_after_reboot_preserves_ttl_stop(self):
        session=self.start();self.ready(session);self.signal();self.engine.step()
        self.host_stop(session);self.next_process(reboot=True,seconds=900);restored=self.start()
        self.assertEqual(self.ready(restored),78);self.assertEqual(self.store.meta()['halt'],'ORDER_TTL_REVIEW')
        self.assertEqual(len(self.broker.posts),1)

    def test_attested_process_crash_same_boot_is_bounded_and_reconciled(self):
        session=self.start();self.ready(session);self.crash();restored=self.start()
        self.assertEqual(restored.frame['reason'],'ATTESTED_PROCESS_CRASH');self.assertFalse(restored.authorized)
        self.assertEqual(self.ready(restored),0);self.assertFalse(self.broker.posts)

    def test_real_child_sigkill_leaves_durable_checkpoint_and_releases_lock(self):
        from datetime import datetime
        self.now=datetime.now(hh.UTC);self.permission();self.boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        cfg=self.root/'config.json';cfg.write_text(json.dumps(self.c))
        script="""import json,sys,time
from pathlib import Path
from datetime import datetime,timezone
from src.gldrubf_bot import live
from src.gldrubf_bot.live_lifecycle import ProcessSession
from src.gldrubf_bot.locking import runner_lock
state=Path(sys.argv[1]);config=live.load_config(state/'config.json');now=datetime.now(timezone.utc)
with runner_lock(state/'live.sqlite3'):
    store=live.Store(state/'live.sqlite3',live.fingerprint(config),now,now)
    controls=live.Controls(state,store,config,True)
    session=ProcessSession(store,controls);session.begin();session.reconciled()
    print('TECHNICAL_CHECKPOINT_READY',flush=True)
    time.sleep(60)
"""
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1');env.pop('T_INVEST_TOKEN',None)
        child=subprocess.Popen([sys.executable,'-c',script,str(self.root)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout,selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=5),'child checkpoint timeout')
                self.assertEqual(child.stdout.readline().strip(),'TECHNICAL_CHECKPOINT_READY')
            child.kill();child.wait(timeout=3)
            self.assertLess(child.returncode,0)
            with runner_lock(self.store.path):pass
            with patch.dict(os.environ,SERVICE_RESULT='signal',EXIT_CODE='killed',EXIT_STATUS='KILL'):control.exit_report(self.root)
            self.next_process();restored=self.start()
            self.assertEqual(restored.frame['reason'],'ATTESTED_PROCESS_CRASH');self.assertFalse(restored.authorized)
            self.assertFalse(self.broker.posts)
        finally:
            if child.poll() is None:child.kill();child.wait(timeout=3)
            child.stdout.close();child.stderr.close()

    def test_boot_change_alone_never_clears_legacy_halt(self):
        session=self.start();self.ready(session);self.store.halt('PROCESS_STOP_OR_FAILURE',self.now)
        self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertEqual(self.store.meta()['halt'],'PROCESS_STOP_OR_FAILURE')

    def test_unattested_powerloss_or_same_boot_shutdown_is_ambiguous(self):
        session=self.start();self.ready(session);self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()
        # A claimed host shutdown without a changed boot must also fail closed.
        life.approval(self.store,self.controls,lambda:self.now);session=self.start();self.host_stop(session)
        self.next_process(reboot=False)
        with self.assertRaises(life.RecoveryRefused):self.start()

    def test_manual_service_stop_followed_by_reboot_remains_blocked(self):
        session=self.start();self.ready(session)
        with patch.object(control,'system_state',return_value='running'):self.assertEqual(control.stop_request(self.root),'manual')
        original=(self.root/'STOP').read_bytes();session.signal_stop();session.finish(0);self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertEqual((self.root/'STOP').read_bytes(),original);self.assertFalse(self.broker.posts)

    def test_operator_stop_is_durable_even_if_worker_cannot_handle_signals(self):
        session=self.start();self.ready(session);control.operator_stop(self.root)
        self.crash();self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertTrue((self.root/'STOP').exists())

    def test_direct_unverified_signal_is_manual_not_a_reboot(self):
        session=self.start();self.ready(session);session.signal_stop()
        self.assertEqual(session.frame['phase'],'MANUAL_STOP');self.assertTrue((self.root/'STOP').exists())

    def test_second_reboot_during_reconciliation_is_idempotent_and_budget_limited(self):
        session=self.start()
        for i in range(3):
            self.host_stop(session);self.next_process(reboot=True);session=self.start()
            self.assertEqual(session.frame['auto_attempts'],i+1)
        before=(self.root/life.STATE).read_bytes();self.host_stop(session);self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused) as exc:self.start()
        self.assertEqual(exc.exception.details['reason'],'AUTO_RECOVERY_BUDGET_EXHAUSTED')
        self.assertFalse(self.broker.posts)

    def test_shutdown_between_durable_stop_request_and_signal_handler_is_recoverable(self):
        session=self.start()
        with patch.object(control,'system_state',return_value='stopping'):control.stop_request(self.root)
        # Simulate default SIGTERM before handler registration, without Python cleanup.
        with patch.dict(os.environ,SERVICE_RESULT='success',EXIT_CODE='killed',EXIT_STATUS='TERM'):control.exit_report(self.root)
        self.next_process(reboot=True);restored=self.start()
        self.assertEqual(restored.frame['reason'],'CONFIRMED_REBOOT');self.assertEqual(self.ready(restored),0)
        self.assertFalse(self.broker.posts)

    def test_dec15_supervised_timeline_with_hypothetical_validation_failure(self):
        from src.gldrubf_bot.api import APIError
        cfg,credential,locks,clock,factory=self.cli_environment()
        start=self.now
        method='MarketDataService/GetCandles'
        times=[]
        def at(seconds):
            self.now=start+timedelta(seconds=seconds)
            times.append(seconds)
        def history(loop,force=False):
            if not force and times==[0,31]:
                for failed,restored in ((31,31),(47,48)):
                    if times[-1]!=failed:at(failed)
                    error=APIError('private',method=method,http_status=503,grpc_code=14,category='server_error')
                    self.broker.retries.call(method,Mock(side_effect=[error,{}]))
                    at(restored)
                at(53)
            return True
        def wait(loop,seconds):
            if times==[0]:at(31)
            elif times[-1]==53:
                self.assertTrue(15<=seconds<=30)
                self.assertFalse(loop.lifecycle.authorized)
                at(72)
            else:raise AssertionError('unexpected cycle')
        at(0)
        self.broker.accounts=Mock(side_effect=[None,DataError('private')])
        from src.gldrubf_bot.live_recovery import log_event
        self.broker.retries.log=log_event
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(live,'Broker',side_effect=factory), \
             patch.object(live,'ProgressWatchdog',return_value=Mock()),patch.object(RecoveryLoop,'history',history), \
             patch.object(RecoveryLoop,'wait',wait),contextlib.redirect_stderr(io.StringIO()) as log,contextlib.redirect_stdout(io.StringIO()):
            code=live.main(['run','--allow-live','--supervised','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)])
        self.assertEqual(code,78)
        events=[json.loads(line)['event'] for line in log.getvalue().splitlines()]
        self.assertEqual(events,['NO_SIGNAL']+['API_READ_RETRY','API_READ_RESPONSE_RESTORED']*2+['WAIT_API_RECOVERY','LIVE_RUN_FAILED'])
        self.assertEqual(self.store.meta()['halt'],'LIVE_DATA_ERROR')
        self.assertEqual(life.read_record(self.root/life.STATE)['phase'],'CRITICAL')
        self.assertFalse(self.broker.posts);self.assertFalse(self.broker.cancels)

    def test_dec15_flapping_candles_then_broker_outage_and_clean_pass(self):
        from src.gldrubf_bot.api import APIError
        session=self.start();loop=self.loop(session);retries=self.broker.retries
        self.assertEqual(loop.run(once=True),0)
        loop.log.assert_called_with('NO_SIGNAL',position=0)
        def unavailable(method):
            return APIError('private',method=method,http_status=503,grpc_code=14,category='server_error')
        candles='MarketDataService/GetCandles'
        def pages(force=False):
            for _ in range(2):
                retries.call(candles,Mock(side_effect=[unavailable(candles),{}]))
            return True
        good_history=loop.history.side_effect
        loop.history.side_effect=pages
        self.assertEqual(loop.run(once=True),75)
        self.assertEqual(retries.generation,2)
        self.assertEqual(sum(a[0][0]=='API_READ_RESPONSE_RESTORED' for a in retries.log.call_args_list),2)
        loop.log.assert_called_with('WAIT_API_RECOVERY',position=0)
        self.assertFalse(session.authorized)
        loop.history.reset_mock()
        method='UsersService/GetAccounts'
        original=self.broker.accounts
        self.broker.accounts=lambda:retries.call(method,Mock(side_effect=unavailable(method)))
        with self.store.db() as db:count=db.execute('SELECT count(*) FROM live_events').fetchone()[0]
        for _ in range(8):
            self.assertEqual(loop.run(once=True),75)
            self.assertFalse(session.authorized)
        with self.store.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM live_events').fetchone()[0],count)
        self.broker.accounts=lambda:retries.call(method,Mock(side_effect=[unavailable(method),{}]))
        self.assertEqual(loop.run(once=True),75)
        loop.history.assert_not_called()
        self.assertFalse(self.broker.posts);self.assertEqual(self.store.orders(),[])
        self.assertIsNone(self.store.meta()['halt'])
        self.broker.accounts=Mock(side_effect=original)
        loop.history.side_effect=good_history
        self.assertEqual(loop.run(once=True),0)
        self.broker.accounts.assert_called_once();self.assertTrue(session.authorized)
        self.assertFalse(retries.required);self.assertFalse(self.broker.posts)

    def test_stale_history_after_ready_requires_full_pass(self):
        session=self.start();loop=self.loop(session)
        self.assertEqual(loop.run(once=True),0)
        loop.history_fresh=False
        loop.history.side_effect=lambda force=False:False
        loop.run(once=True)
        self.assertFalse(session.authorized)
        self.broker.accounts=Mock(side_effect=self.broker.accounts)
        loop.history.side_effect=lambda force=False:True
        loop.history_fresh=True
        self.assertEqual(loop.run(once=True),0)
        self.broker.accounts.assert_called_once();self.assertTrue(session.authorized)

    def test_watchdog_progress_during_capped_wait_without_reauthorizing(self):
        session=self.start();loop=self.loop(session)
        sent=[]
        watchdog=ProgressWatchdog(monotonic=lambda:self.mono,notify=sent.append)
        session.progress=watchdog.pulse
        def advance(seconds):
            self.mono+=seconds
            if self.mono%10==0:watchdog.tick()
        loop.sleep=advance;loop.wait(300)
        self.assertEqual(sent,['WATCHDOG=1']*30)
        self.assertFalse(session.authorized);self.assertFalse(self.broker.posts)
        self.mono+=181;self.assertFalse(watchdog.tick())

    def test_api_unavailable_after_boot_waits_without_halt_or_trade(self):
        session=self.start();self.ready(session);self.host_stop(session);self.next_process(reboot=True);session=self.start()
        original=self.broker.accounts
        self.broker.accounts=Mock(side_effect=fixtures.APIError('private',method='OrdersService/GetOrders',category='transport_or_request_error'))
        loop=self.loop(session);self.assertEqual(loop.run(once=True),75)
        self.assertFalse(session.authorized);self.assertEqual(session.frame['phase'],'RECONCILING');self.assertIsNone(self.store.meta()['halt'])
        self.broker.accounts=original;self.assertEqual(loop.run(once=True),0);self.assertTrue(session.authorized)

    def test_unknown_post_outcome_never_recovered_automatically(self):
        session=self.start();self.ready(session);self.signal();self.broker.timeout=True
        with self.assertRaises(fixtures.APIError):self.engine.step()
        self.crash();self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertEqual(self.store.orders()[0]['status'],'UNKNOWN');self.assertEqual(len(self.broker.posts),1)

    def test_unknown_without_halt_and_mismatch_remain_blocking(self):
        session=self.start();self.ready(session);self.signal();self.engine.step()
        with self.store.db() as db:db.execute("UPDATE live_orders SET status='UNKNOWN'")
        self.crash()
        with self.assertRaises(life.RecoveryRefused):self.start()

    def test_broker_mismatch_after_reboot_is_critical(self):
        session=self.start();self.ready(session);self.host_stop(session);self.next_process(reboot=True);session=self.start();self.broker.positions=1
        self.assertEqual(self.ready(session),78);self.assertEqual(self.store.meta()['halt'],'POSITION_RECONCILIATION_REQUIRED')
        self.assertFalse(session.authorized);self.assertFalse(self.broker.posts)

    def test_expired_permission_is_never_renewed(self):
        session=self.start();self.ready(session);self.host_stop(session);self.next_process(reboot=True,seconds=3*86400)
        before=(self.root/'LIVE_PERMISSION.json').read_bytes()
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertEqual((self.root/'LIVE_PERMISSION.json').read_bytes(),before)

    def test_corrupt_json_wrong_fingerprint_and_boot_failure_block(self):
        saved=(self.root/life.STATE).read_bytes();(self.root/life.STATE).write_text('broken')
        with self.assertRaises(life.RecoveryRefused):self.start()
        (self.root/life.STATE).write_bytes(saved)
        record=json.loads(saved);record['config_hash']='wrong';atomic_json(self.root/life.STATE,record)
        with self.assertRaises(life.RecoveryRefused):self.start()
        (self.root/life.STATE).write_bytes(saved)
        with patch.object(life,'boot_id',side_effect=life.RecoveryRefused('BOOT_ID_UNAVAILABLE')):
            with self.assertRaises(life.RecoveryRefused):self.start()

    def test_low_disk_blocks_and_does_not_adopt_process(self):
        before=(self.root/life.STATE).read_bytes()
        with patch.object(life,'require_space',side_effect=StorageLow('fixture')):
            with self.assertRaises(StorageLow):self.start()
        self.assertEqual((self.root/life.STATE).read_bytes(),before);self.assertFalse(self.broker.posts)

    def test_actual_main_refuses_corrupt_sqlite_without_resetting_it(self):
        cfg,credential,locks,clock,factory=self.cli_environment()
        self.store.path.write_bytes(b'broken sqlite')
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(live,'Broker',side_effect=factory),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live.main(['run','--allow-live','--supervised','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)]),78)
        self.assertEqual(self.store.path.read_bytes(),b'broken sqlite');self.assertFalse(self.broker.posts)

    def test_second_process_is_refused_under_physical_sqlite_lock(self):
        cfg,credential,locks,clock,factory=self.cli_environment();before=(self.root/life.STATE).read_bytes()
        with runner_lock(self.store.path),patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(live,'Broker',side_effect=factory),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live.main(['run','--allow-live','--supervised','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)]),78)
        self.assertEqual((self.root/life.STATE).read_bytes(),before);self.assertFalse(self.broker.posts)

    def test_absent_enrollment_or_highwater_is_not_automatically_recreated(self):
        saved=(self.root/life.STATE).read_bytes();(self.root/life.STATE).unlink()
        with self.assertRaises(life.RecoveryRefused):self.start()
        self.assertFalse((self.root/life.STATE).exists());(self.root/life.STATE).write_bytes(saved)
        self.store.path.with_suffix('.highwater.json').unlink()
        cfg,credential,locks,clock,factory=self.cli_environment()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(live,'Broker',side_effect=factory),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live.main(['run','--allow-live','--supervised','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)]),78)
        self.assertFalse(self.store.path.with_suffix('.highwater.json').exists())

    def test_stop_hook_skips_dead_process_and_unknown_manager_state_blocks(self):
        session=self.start()
        with patch.object(control,'live_pid',return_value=None):self.assertEqual(control.stop_request(self.root),'no_running_main_process')
        self.assertFalse((self.root/'STOP').exists())
        with patch.object(control,'system_state',return_value='unknown'):self.assertEqual(control.stop_request(self.root),'manual')
        self.assertTrue((self.root/'STOP').exists())

    def test_forged_supervisor_request_and_live_previous_process_are_refused(self):
        session=self.start();self.ready(session);self.crash()
        with patch.object(life,'process_identity',return_value=session.frame['proc_start']):
            with self.assertRaises(life.RecoveryRefused):self.start()
        record=life.read_record(self.root/life.STATE);record['phase']='HOST_SHUTDOWN';life.durable(self.root/life.STATE,record)
        self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()

    def test_supervised_credentials_flag_is_explicit_and_maintenance_cannot_use_it(self):
        from src.gldrubf_bot import live_credential_entrypoint as entry
        with patch.object(entry,'service_identity'),patch.object(entry,'delivered_credential') as delivered,contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(entry.main(['sync','--supervised']),78)
        delivered.assert_not_called()

    def test_authorize_is_explicit_offline_and_does_not_change_trading_permission(self):
        cfg,credential,locks,clock,factory=self.cli_environment();before=(self.root/'LIVE_PERMISSION.json').read_bytes()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(control,'datetime',clock),patch.object(life,'datetime',clock),patch.object(live,'Broker') as broker:
            control.authorize(cfg,self.root,life.ACK);broker.assert_not_called()
        self.assertEqual((self.root/'LIVE_PERMISSION.json').read_bytes(),before)
        self.assertEqual(life.read_record(self.root/life.STATE)['phase'],'APPROVED')

    def test_authorize_never_clears_stop_or_halt_and_cannot_override_runner(self):
        cfg,credential,locks,clock,factory=self.cli_environment();before=(self.root/life.STATE).read_bytes()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(control,'datetime',clock),patch.object(life,'datetime',clock):
            with runner_lock(self.store.path):
                with self.assertRaises(DataError):control.authorize(cfg,self.root,life.ACK)
            self.store.halt('CRITICAL_REVIEW',self.now);control.operator_stop(self.root)
            with self.assertRaises(life.RecoveryRefused):control.authorize(cfg,self.root,life.ACK)
        self.assertEqual((self.root/life.STATE).read_bytes(),before);self.assertEqual(self.store.meta()['halt'],'CRITICAL_REVIEW')
        self.assertTrue((self.root/'STOP').exists())

    def test_inspect_does_not_echo_arbitrary_metadata(self):
        record=life.read_record(self.root/life.STATE);record['phase']='private-secret';record['auto_attempts']='private-secret'
        life.durable(self.root/life.STATE,record)
        with patch.object(control,'service_identity'),contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(control.main(['inspect','--state',str(self.root)]),0)
        self.assertNotIn('private-secret',output.getvalue())

    def test_explicit_migration_from_4c815bb_preserves_state_and_metadata_backup(self):
        import hashlib
        cfg,credential,locks,clock,factory=self.cli_environment()
        source=hashlib.sha256(encoded(dict(config=self.c,software=upgrade.SOURCE_SOFTWARE))).hexdigest()
        with self.store.db() as db:db.execute('UPDATE live_meta SET config_hash=?',(source,))
        before=self.store.meta();frame=(self.root/life.STATE).read_bytes();permission=(self.root/'LIVE_PERMISSION.json').read_bytes()
        with patch.object(base,'service_identity'),patch.object(live,'ACCOUNT_LOCK_ROOT',locks):
            result=upgrade.upgrade(cfg,self.root,apply=True,acknowledge=upgrade.ACK)
            backup=self.root/result['backup'];self.assertEqual((backup/life.STATE).read_bytes(),frame)
            self.assertEqual(self.store.meta()['config_hash'],live.fingerprint(self.c))
            upgrade.upgrade(cfg,self.root,apply=True,acknowledge=upgrade.ACK,rollback_backup=backup)
        self.assertEqual(self.store.meta(),before);self.assertEqual((self.root/life.STATE).read_bytes(),frame)
        self.assertEqual((self.root/'LIVE_PERMISSION.json').read_bytes(),permission);self.assertTrue((self.root/'STOP').exists())

    def test_offline_hardening_transition_and_rollback_preserve_blocks(self):
        import hashlib
        from src.gldrubf_bot import live_api_recovery_upgrade as fix
        cfg,_,locks,_,_=self.cli_environment()
        source=hashlib.sha256(encoded(dict(config=self.c,software=fix.SOURCE_SOFTWARE))).hexdigest()
        with self.store.db() as db:db.execute('UPDATE live_meta SET config_hash=?',(source,))
        self.store.halt('PROCESS_STOP_OR_FAILURE',self.now)
        atomic_json(self.root/'STOP',dict(reason='manual'))
        saved={p:p.read_bytes() for p in (self.root/'STOP',self.root/'LIVE_PERMISSION.json',self.root/life.STATE)}
        before=self.store.meta()
        with patch.object(base,'service_identity'),patch.object(live,'ACCOUNT_LOCK_ROOT',locks):
            self.assertTrue(fix.upgrade(cfg,self.root)['halt_preserved'])
            self.assertEqual(self.store.meta(),before)
            result=fix.upgrade(cfg,self.root,apply=True,acknowledge=fix.ACK)
            self.assertEqual(self.store.meta()['config_hash'],live.fingerprint(self.c))
            backup=self.root/result['backup']
            self.assertTrue(fix.upgrade(cfg,self.root,rollback_backup=backup)['rollback'])
            fix.upgrade(cfg,self.root,apply=True,acknowledge=fix.ACK,rollback_backup=backup)
        self.assertEqual(self.store.meta(),before)
        for path,data in saved.items():self.assertEqual(path.read_bytes(),data)

    def test_flapping_reverification_does_not_append_process_events(self):
        session=self.start();loop=self.loop(session)
        for _ in range(10):
            self.broker.retries.required=True
            self.assertEqual(loop.run(once=True),0)
            self.assertTrue(session.authorized)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM live_events WHERE category='PROCESS_RECOVERY_VERIFIED'").fetchone()[0],1)

    def test_budget_reset_requires_30_minutes_continuous_healthy_progress(self):
        session=self.start();self.ready(session);self.crash();session=self.start();self.ready(session)
        self.assertEqual(session.frame['auto_attempts'],1)
        self.mono=1700;session.checkpoint(True);self.assertEqual(session.frame['auto_attempts'],1)
        session.checkpoint(False);self.mono=1900;session.checkpoint(True)
        self.assertEqual(session.frame['auto_attempts'],1)
        self.mono=3800;session.checkpoint(True);self.assertEqual(session.frame['auto_attempts'],0)

    def test_supervisor_exit_78_cannot_be_treated_as_signal_crash(self):
        session=self.start();self.ready(session)
        with patch.dict(os.environ,SERVICE_RESULT='exit-code',EXIT_CODE='exited',EXIT_STATUS='78'):control.exit_report(self.root)
        self.next_process(reboot=True)
        with self.assertRaises(life.RecoveryRefused):self.start()

    def test_supervisor_records_filter_arbitrary_environment_secrets(self):
        self.start()
        with patch.dict(os.environ,SERVICE_RESULT='private-token',EXIT_CODE='private-token',EXIT_STATUS='private-token'):control.exit_report(self.root)
        self.assertNotIn('private-token',(self.root/life.EXIT).read_text())

    def test_process_state_size_is_constant_and_does_not_create_per_cycle_files(self):
        session=self.start();self.ready(session);before=set(p.name for p in self.root.iterdir())
        for _ in range(1000):session.checkpoint(True)
        self.assertEqual(set(p.name for p in self.root.iterdir()),before)
        self.assertLess((self.root/life.STATE).stat().st_size,8192)

    def test_post_guard_cannot_use_unreconciled_process(self):
        session=self.start();self.signal()
        self.assertEqual(self.engine.step(),'WAIT_PROCESS_RECOVERY');self.assertEqual(self.store.orders(),[])
        self.assertFalse(session.authorized)

    def test_actual_supervised_main_accepts_confirmed_shutdown_without_stop_or_cancel(self):
        cfg,credential,locks,clock,factory=self.cli_environment()
        def shutdown(loop,once=False):
            with patch.object(control,'system_state',return_value='stopping'):control.stop_request(self.root)
            import signal
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM,None)
        watchdog=Mock()
        with patch.object(live,'ACCOUNT_LOCK_ROOT',locks),patch.object(live,'datetime',clock),patch.object(live,'Broker',side_effect=factory), \
             patch.object(live,'ProgressWatchdog',return_value=watchdog),patch.object(RecoveryLoop,'run',shutdown),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live.main(['run','--allow-live','--supervised','--config',str(cfg),'--state',str(self.root),'--credential-file',str(credential)]),0)
        self.assertIsNone(self.store.meta()['halt']);self.assertFalse((self.root/'STOP').exists());self.assertFalse(self.broker.cancels)
        self.assertEqual(json.loads((self.root/life.STATE).read_text())['phase'],'HOST_SHUTDOWN');watchdog.close.assert_called_once()


class WatchdogTests(unittest.TestCase):
    def test_main_thread_progress_required_for_independent_watchdog_pings(self):
        now=[0.];notify=Mock();watchdog=ProgressWatchdog(monotonic=lambda:now[0],notify=notify)
        self.assertTrue(watchdog.tick());now[0]=121;self.assertFalse(watchdog.tick());self.assertEqual(notify.call_count,1)
        watchdog.pulse();self.assertTrue(watchdog.tick());self.assertEqual(notify.call_count,2)
        now[0]=130;self.assertFalse(watchdog.tick());self.assertEqual(notify.call_count,2)

    @unittest.skipUnless(os.name=='posix','Unix notification socket')
    def test_real_unix_socket_notifications_without_pid1_or_service_start(self):
        with TemporaryDirectory() as folder,socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as receiver:
            path=str(Path(folder)/'notify');receiver.bind(path);receiver.settimeout(1)
            with patch.dict(os.environ,NOTIFY_SOCKET=path,WATCHDOG_USEC='180000000'):
                watchdog=ProgressWatchdog();watchdog.start()
                try:
                    self.assertIn(b'READY=1',receiver.recv(1024));watchdog.tick();self.assertEqual(receiver.recv(1024),b'WATCHDOG=1')
                finally:watchdog.close()
                self.assertEqual(receiver.recv(1024),b'STOPPING=1')

    def test_systemd_unit_bounds_restarts_and_does_not_rearm(self):
        text=Path('deploy/live/gldrubf-live.service').read_text()
        for value in ('Type=notify','--supervised','WatchdogSec=180','WatchdogSignal=SIGKILL','StartLimitIntervalSec=3600','StartLimitBurst=3','RestartPreventExitStatus=78','LimitCORE=0'):
            self.assertIn(value,text)
        execs='\n'.join(line for line in text.splitlines() if line.startswith('Exec'))
        self.assertNotIn(' resume',execs);self.assertNotIn(' arm',execs)
        self.assertIn('operator-stop',Path('deploy/live/stop.sh').read_text())
