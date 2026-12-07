"""Non-trading systemd hooks and explicit process enrollment. No broker token/API."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from . import live
from .live_credential_entrypoint import service_identity
from .live_lifecycle import ACK,STATE,REQUEST,EXIT,PHASES,MAX_AUTO_STARTS,boot_id,read_record,durable,approval
from .locking import runner_lock
from .models import DataError,UTC
from datetime import datetime


def private_state(state):
    state=Path(state).resolve();paper=Path('/var/lib/gldrubf').resolve()
    if state==paper or paper in state.parents or state in paper.parents or not state.is_dir() or state.stat().st_mode&0o077:raise DataError('Private LIVE state required')
    return state


def system_state():
    try:
        result=subprocess.run(['/usr/bin/systemctl','is-system-running'],capture_output=True,text=True,timeout=3)
        value=result.stdout.strip()
        return value if result.returncode in (0,1) and value in ('running','degraded','stopping','starting','initializing','maintenance','offline') else 'unknown'
    except (OSError,subprocess.TimeoutExpired):return 'unknown'


def live_pid(pid):
    try:
        parts=Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()
        return parts[19] if parts[0]!='Z' else None
    except (OSError,IndexError):return None


def operator_stop(state):
    if not (state/'STOP').exists():durable(state/'STOP',dict(reason='OPERATOR_SERVICE_STOP'))


def stop_request(state):
    frame=read_record(state/STATE,optional=True)
    pid=os.environ.get('MAINPID','')
    if not pid.isascii() or not pid.isdigit() or int(pid)<=0 or live_pid(int(pid)) is None:return 'no_running_main_process'
    invocation=os.environ.get('INVOCATION_ID','')
    if not frame or frame.get('invocation_id')!=invocation or frame.get('boot_id')!=boot_id() or frame.get('pid')!=int(pid) or frame.get('proc_start')!=live_pid(int(pid)):
        operator_stop(state);return 'unverified_stop_blocked'
    result=os.environ.get('SERVICE_RESULT','unknown')
    state_value=system_state()
    kind='watchdog' if result in ('watchdog','oom-kill') else ('host' if result=='success' and state_value=='stopping' else 'manual')
    request=dict(schema=1,boot_id=frame['boot_id'],run_id=frame['run_id'],invocation_id=invocation,
                 kind=kind,system_state=state_value)
    durable(state/REQUEST,request)
    if kind=='manual':operator_stop(state)
    return kind


def exit_report(state):
    frame=read_record(state/STATE,optional=True);boot=boot_id();invocation=os.environ.get('INVOCATION_ID','')
    if not re.fullmatch('[0-9a-f]{32}',invocation):raise DataError('systemd invocation missing')
    run=frame.get('run_id') if frame and frame.get('invocation_id')==invocation and frame.get('boot_id')==boot else None
    result=os.environ.get('SERVICE_RESULT','other');code=os.environ.get('EXIT_CODE','other');status=os.environ.get('EXIT_STATUS','other')
    if result not in ('success','signal','core-dump','watchdog','timeout','oom-kill','exit-code'):result='other'
    if code not in ('exited','killed','dumped'):code='other'
    if status not in ('0','75','78','1','2','4','6','7','8','9','11','KILL','ABRT','SEGV','BUS','FPE','ILL','TERM','INT'):status='other'
    durable(state/EXIT,dict(schema=1,boot_id=boot,invocation_id=invocation,run_id=run,result=result,exit_code=code,exit_status=status))


def authorize(config,state,acknowledge):
    if acknowledge!=ACK:raise DataError('Explicit process recovery acknowledgement required')
    c=live.load_config(config);dbpath=state/'live.sqlite3'
    if not dbpath.is_file() or not dbpath.stat().st_size:raise DataError('Existing ledger required')
    if not dbpath.with_suffix('.highwater.json').is_file() or not (state/'LEDGER_INITIALIZED.json').is_file():raise DataError('Existing markers required')
    key=hashlib.sha256(c['account_id'].encode()).hexdigest()+'.lock'
    if not live.ACCOUNT_LOCK_ROOT.is_dir():raise DataError('Existing account locks required')
    with ExitStack() as stack:
        stack.enter_context(runner_lock(live.ACCOUNT_LOCK_ROOT/key));stack.enter_context(runner_lock(dbpath))
        store=live.Store(dbpath,live.fingerprint(c),datetime.now(UTC),datetime.now(UTC))
        marker=json.loads((state/'LEDGER_INITIALIZED.json').read_text())
        if marker.get('ledger_id')!=store.meta()['ledger_id']:raise DataError('Initialized marker mismatch')
        approval(store,live.Controls(state,store,c,True))


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['stop-request','exit-report','operator-stop','authorize','inspect'])
    p.add_argument('--config',type=Path,default=Path('/etc/gldrubf-live/config.json'))
    p.add_argument('--state',type=Path,default=Path('/var/lib/gldrubf-live'));p.add_argument('--acknowledge')
    a=p.parse_args(argv)
    try:
        service_identity();state=private_state(a.state)
        if a.command=='stop-request':result=stop_request(state)
        elif a.command=='exit-report':exit_report(state);result='supervisor_exit_recorded'
        elif a.command=='operator-stop':operator_stop(state);result='manual_stop_persisted'
        elif a.command=='authorize':authorize(a.config,state,a.acknowledge);result='process_recovery_authorized_no_trade'
        else:
            record=read_record(state/STATE,optional=True)
            phase=record.get('phase') if record else None;count=record.get('auto_attempts') if record else None
            print(json.dumps(dict(enrolled=record is not None,phase=phase if isinstance(phase,str) and phase in PHASES else 'unrecognized',
                same_boot=record.get('boot_id')==boot_id() if record else None,
                auto_attempts=count if type(count) is int and 0<=count<=MAX_AUTO_STARTS else None)));return 0
        print(json.dumps(dict(category=result,no_broker_requests=True)));return 0
    except Exception:
        print(json.dumps(dict(category='process_control_refused',no_broker_requests=True)));return 78


if __name__=='__main__':raise SystemExit(main())
