"""Bounded process provenance; never clears STOP/halt or renews permission."""
from datetime import datetime
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import time
from uuid import UUID,uuid4

from .history import encoded
from .models import DataError,UTC,iso,instant
from .operations import atomic_json,process_identity
from .live_storage import require_space

STATE='process-state.json'
REQUEST='process-stop-request.json'
EXIT='process-supervisor-exit.json'
ACK='AUTHORIZE_EXISTING_LIVE_REBOOT_RECOVERY'
MAX_AUTO_STARTS=3
HEALTHY_RESET_SECONDS=1800
PHASES={'APPROVED','RECONCILING','READY','HOST_SHUTDOWN','MANUAL_STOP','CRITICAL','COMPLETED'}


class RecoveryRefused(DataError):
    def __init__(self,reason):
        super().__init__('Managed process recovery refused')
        self.details=dict(category='process_recovery_blocked',reason=reason)


def boot_id():
    try:return str(UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
    except (OSError,ValueError):raise RecoveryRefused('BOOT_ID_UNAVAILABLE') from None


def read_record(path,optional=False):
    try:info=path.lstat()
    except FileNotFoundError:
        if optional:return None
        raise RecoveryRefused('PROCESS_ENROLLMENT_REQUIRED') from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>8192 or (os.name=='posix' and (info.st_uid!=os.geteuid() or info.st_mode&0o077)):
        raise RecoveryRefused('PROCESS_METADATA_PERMISSIONS')
    try:result=json.loads(path.read_bytes())
    except (OSError,ValueError):raise RecoveryRefused('PROCESS_METADATA_INVALID') from None
    if not isinstance(result,dict) or result.get('schema')!=1:raise RecoveryRefused('PROCESS_METADATA_INVALID')
    if path.name in (REQUEST,EXIT):
        fields={'schema','boot_id','run_id','invocation_id'}|({'kind','system_state'} if path.name==REQUEST else {'result','exit_code','exit_status'})
        try:
            if set(result)!=fields:raise ValueError()
            UUID(result['boot_id'])
            if result['run_id'] is not None:UUID(result['run_id'])
            if not isinstance(result['invocation_id'],str) or not re.fullmatch('[0-9a-f]{32}',result['invocation_id']):raise ValueError()
            if path.name==REQUEST and (result['run_id'] is None or result['kind'] not in ('manual','host','watchdog') or result['system_state'] not in ('running','degraded','stopping','starting','initializing','maintenance','offline','unknown')):raise ValueError()
            if path.name==EXIT and (result['result'] not in ('success','signal','core-dump','watchdog','timeout','oom-kill','exit-code','other') or result['exit_code'] not in ('exited','killed','dumped','other') or result['exit_status'] not in ('0','75','78','1','2','4','6','7','8','9','11','KILL','ABRT','SEGV','BUS','FPE','ILL','TERM','INT','other')):raise ValueError()
        except (ValueError,TypeError,KeyError):raise RecoveryRefused('SUPERVISOR_RECORD_INVALID') from None
    return result


def durable(path,value):
    atomic_json(path,value)
    if os.name=='posix':
        fd=os.open(path.parent,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
        try:os.fsync(fd)
        finally:os.close(fd)


def record_digest(record):return hashlib.sha256(encoded(record)).hexdigest() if record is not None else None


def matches(record,frame):
    return record is not None and all(record.get(k)==frame.get(k) for k in ('boot_id','run_id','invocation_id'))


def validate_frame(frame,ledger,config_hash):
    required={'schema','ledger_id','config_hash','boot_id','run_id','invocation_id','pid','proc_start','phase',
              'auto_attempts','approved_exit_sha256','started_at','previous_boot_id','previous_run_id','reason'}
    try:
        if set(frame)!=required:raise ValueError()
        UUID(frame['boot_id']);UUID(frame['run_id'])
        if frame['ledger_id']!=ledger or frame['config_hash']!=config_hash or frame['phase'] not in PHASES:raise ValueError()
        instant(frame['started_at'])
        for key in ('previous_boot_id','previous_run_id'):
            if frame[key] is not None:UUID(frame[key])
        if frame['approved_exit_sha256'] is not None and not re.fullmatch('[0-9a-f]{64}',frame['approved_exit_sha256']):raise ValueError()
        if frame['phase']!='APPROVED' and not re.fullmatch('[0-9a-f]{32}',frame['invocation_id']):raise ValueError()
        if type(frame['auto_attempts']) is not int or not 0<=frame['auto_attempts']<=MAX_AUTO_STARTS:raise ValueError()
        if frame['phase']!='APPROVED' and (type(frame['pid']) is not int or frame['pid']<1 or not str(frame['proc_start']).isdigit()):raise ValueError()
    except (ValueError,TypeError,KeyError):raise RecoveryRefused('PROCESS_METADATA_IDENTITY') from None


def approval(store,controls,clock=lambda:datetime.now(UTC)):
    from .live import fingerprint
    if not controls.permitted() or store.meta()['halt']:raise RecoveryRefused('MANUAL_BLOCK_OR_PERMISSION')
    if any(r['status'] in ('UNKNOWN','SENDING') for r in store.orders()):raise RecoveryRefused('UNKNOWN_EXECUTION')
    require_space(controls.state)
    exit_record=read_record(controls.state/EXIT,optional=True)
    frame=dict(schema=1,ledger_id=store.meta()['ledger_id'],config_hash=fingerprint(controls.config),boot_id=boot_id(),
        run_id=str(uuid4()),invocation_id=None,pid=None,proc_start=None,phase='APPROVED',auto_attempts=0,
        approved_exit_sha256=record_digest(exit_record),started_at=iso(clock()),previous_boot_id=None,previous_run_id=None,reason='OPERATOR_APPROVED')
    durable(controls.state/STATE,frame)
    return frame


class ProcessSession:
    def __init__(self,store,controls,*,clock=lambda:datetime.now(UTC),monotonic=time.monotonic,pulse=lambda:None):
        self.store=store;self.controls=controls;self.state=controls.state;self.clock=clock;self.monotonic=monotonic
        self.verified_logged=False
        self.progress=pulse;self.frame=None;self.authorized=False;self.stopping=False
        self.host_shutdown=False;self.watchdog_exit=False;self.healthy_since=None

    def pulse(self):self.progress()

    def save(self,phase,reason):
        self.frame.update(phase=phase,reason=reason);durable(self.state/STATE,self.frame)

    def begin(self):
        from .live import fingerprint
        if not self.controls.permitted() or self.store.meta()['halt']:raise RecoveryRefused('MANUAL_BLOCK_OR_PERMISSION')
        require_space(self.state)
        current_boot=boot_id();invocation=os.environ.get('INVOCATION_ID','')
        if len(invocation)!=32 or any(c not in '0123456789abcdef' for c in invocation):raise RecoveryRefused('SYSTEMD_INVOCATION_REQUIRED')
        old=read_record(self.state/STATE);validate_frame(old,self.store.meta()['ledger_id'],fingerprint(self.controls.config))
        if instant(old['started_at'])>self.clock():raise RecoveryRefused('PROCESS_CLOCK_ROLLBACK')
        marker=json.loads((self.state/'live.highwater.json').read_text())
        if marker.get('ledger_id')!=old['ledger_id'] or set(marker.get('request_ids',[]))!={r['request_id'] for r in self.store.orders()}:
            raise RecoveryRefused('PROCESS_HIGHWATER_MISMATCH')
        report=read_record(self.state/EXIT,optional=True);request=read_record(self.state/REQUEST,optional=True)
        if report and report.get('exit_status')=='78' and record_digest(report)!=old['approved_exit_sha256']:
            raise RecoveryRefused('PRIOR_SUPERVISOR_CRITICAL_EXIT')
        if matches(request,old) and request.get('kind')=='manual':raise RecoveryRefused('MANUAL_STOP_REQUEST')
        if any(r['status'] in ('UNKNOWN','SENDING') for r in self.store.orders()):raise RecoveryRefused('UNKNOWN_EXECUTION')
        if old['phase']=='APPROVED':reason='OPERATOR_APPROVED';attempts=0
        else:
            host_exit_proven=old['phase']=='HOST_SHUTDOWN' or (matches(report,old) and report.get('result') in ('success','signal') and report.get('exit_code') in ('exited','killed') and report.get('exit_status') in ('0','TERM'))
            if old['phase'] in ('HOST_SHUTDOWN','READY','RECONCILING') and host_exit_proven and current_boot!=old['boot_id'] and matches(request,old) and request.get('kind')=='host' and request.get('system_state')=='stopping':
                reason='CONFIRMED_REBOOT'
            elif old['phase'] in ('READY','RECONCILING') and matches(report,old) and (
                report.get('result') in ('watchdog','oom-kill') or report.get('exit_code') in ('killed','dumped') and report.get('exit_status') in ('KILL','ABRT','SEGV','BUS','FPE','ILL','9','6','11','7','8','4')):
                reason='ATTESTED_PROCESS_CRASH'
            else:raise RecoveryRefused('PREVIOUS_EXIT_AMBIGUOUS_OR_BLOCKED')
            if current_boot==old['boot_id'] and process_identity(old['pid'])==old['proc_start']:
                raise RecoveryRefused('PREVIOUS_PROCESS_STILL_PRESENT')
            attempts=old['auto_attempts']+1
            if attempts>MAX_AUTO_STARTS:raise RecoveryRefused('AUTO_RECOVERY_BUDGET_EXHAUSTED')
        pid=os.getpid();identity=process_identity(pid)
        if identity is None:raise RecoveryRefused('PROCESS_IDENTITY_UNAVAILABLE')
        self.frame=dict(schema=1,ledger_id=old['ledger_id'],config_hash=old['config_hash'],boot_id=current_boot,
            run_id=str(uuid4()),invocation_id=invocation,pid=pid,proc_start=identity,phase='RECONCILING',auto_attempts=attempts,
            approved_exit_sha256=old['approved_exit_sha256'],started_at=iso(self.clock()),previous_boot_id=old['boot_id'],previous_run_id=old['run_id'],reason=reason)
        durable(self.state/STATE,self.frame)
        self.audit('PROCESS_RECOVERY_CANDIDATE')
        self.controls.process_session=self

    def audit(self,category):
        with self.store.db() as db:db.execute('INSERT INTO live_events(time,category,details) VALUES(?,?,?)',
            (iso(self.clock()),category,encoded(dict(reason=self.frame['reason'],attempts=self.frame['auto_attempts'])).decode()))

    def reconciling(self):
        self.authorized=False;self.healthy_since=None
        if self.frame['phase']!='RECONCILING':self.save('RECONCILING','DATA_RECONCILIATION_REQUIRED')
        self.pulse()

    def reconciled(self):
        if self.stopping or not self.controls.permitted() or self.store.meta()['halt'] or boot_id()!=self.frame['boot_id']:
            raise RecoveryRefused('RECOVERY_FINAL_GUARD_FAILED')
        self.save('READY','BROKER_RECONCILED');self.authorized=True;self.healthy_since=self.monotonic()
        # One durable process verification per run. Subsequent API recoveries
        # update the same phase file and are reported by RecoveryLoop.
        if not self.verified_logged:
            self.audit('PROCESS_RECOVERY_VERIFIED')
            self.verified_logged=True
        self.pulse()

    def checkpoint(self,healthy):
        self.pulse()
        if not healthy:self.reconciling();return
        if self.healthy_since is None:self.healthy_since=self.monotonic()
        if self.frame['auto_attempts'] and self.monotonic()-self.healthy_since>=HEALTHY_RESET_SECONDS and self.controls.permitted():
            self.frame['auto_attempts']=0;durable(self.state/STATE,self.frame)

    def signal_stop(self):
        self.stopping=True;self.authorized=False
        request=read_record(self.state/REQUEST,optional=True)
        if matches(request,self.frame) and request.get('kind')=='host' and request.get('system_state')=='stopping' and not (self.state/'STOP').exists() and not self.store.meta()['halt']:
            self.host_shutdown=True;self.save('HOST_SHUTDOWN','CONFIRMED_HOST_SHUTDOWN')
        elif matches(request,self.frame) and request.get('kind')=='watchdog' and not (self.state/'STOP').exists() and not self.store.meta()['halt']:
            self.watchdog_exit=True;self.save('RECONCILING','SUPERVISOR_WATCHDOG')
        else:
            if not (self.state/'STOP').exists():durable(self.state/'STOP',dict(reason='OPERATOR_OR_UNVERIFIED_PROCESS_STOP',at=iso(self.clock())))
            self.save('MANUAL_STOP','MANUAL_OR_UNVERIFIED_SIGNAL')

    def finish(self,code):
        self.authorized=False
        if self.store.meta()['halt'] or (self.state/'STOP').exists():self.save('CRITICAL','PERSISTENT_BLOCK_RETAINED')
        elif self.host_shutdown:self.save('HOST_SHUTDOWN','CONFIRMED_HOST_SHUTDOWN')
        elif self.watchdog_exit:self.save('RECONCILING','SUPERVISOR_WATCHDOG')
        else:self.save('COMPLETED' if code==0 else 'CRITICAL','PROCESS_EXIT')
