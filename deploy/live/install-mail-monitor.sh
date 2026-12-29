#!/bin/bash
set -euo pipefail
test "$(id -u)" = 0
id gldrubf-live >/dev/null
test -s /var/lib/gldrubf-live/live.sqlite3
test -d /var/lib/gldrubf-live
if [ ! -e /etc/gldrubf-mail.env ]; then
    test -s /etc/forex-mail.env || { echo SMTP_CONFIG_MISSING; exit 78; }
    install -o root -g root -m 0600 /etc/forex-mail.env /etc/gldrubf-mail.env
fi
test -f /etc/gldrubf-mail.env && test ! -L /etc/gldrubf-mail.env
test "$(stat -c '%u:%a' /etc/gldrubf-mail.env)" = "0:600"
install -d -o root -g root -m 0755 /opt/gldrubf-mail
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cat > "$tmp/monitor.py" <<'PYTHON'
"""Read-only GLDRUBF email monitor; no broker credentials or trading API."""
import datetime as dt
import json
import os
import shutil
import smtplib
import sqlite3
import ssl
import subprocess
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

LIVE = Path('/var/lib/gldrubf-live')
STATE = Path('/var/lib/gldrubf-mail/state.json')
ZONE = ZoneInfo('Europe/Saratov')
UTC = dt.timezone.utc

def read_snapshot(root=LIVE):
    with sqlite3.connect((root/'live.sqlite3').resolve().as_uri()+'?mode=ro', uri=True, timeout=2) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        meta = dict(db.execute('SELECT ledger_id,halt FROM live_meta WHERE id=1').fetchone())
        fills = [dict(r) for r in db.execute('SELECT t.trade_id,t.request_id,t.time,t.qty,t.price,o.side,o.phase FROM live_trades t JOIN live_orders o USING(request_id) ORDER BY t.time,t.trade_id')]
        adverse = [dict(r) for r in db.execute("SELECT request_id,status FROM live_orders WHERE status IN ('UNKNOWN','REJECTED','CANCELLED','NOT_SENT')")]
        row = db.execute("SELECT time,payload FROM live_snapshots WHERE kind='ACCOUNT' ORDER BY id DESC LIMIT 1").fetchone()
        account = json.loads(row['payload']) if row else {}
        as_of = row['time'] if row else None
    try:
        health = json.loads((root/'health.json').read_text())
    except (OSError, ValueError):
        health = {}
    return dict(meta=meta,fills=fills,adverse=adverse,account=account,as_of=as_of,health=health,stop=(root/'STOP').exists())

def service_state():
    result = subprocess.run(['/usr/bin/systemctl','show','gldrubf-live.service','-p','ActiveState','--value'],capture_output=True,text=True,timeout=5,check=True)
    return result.stdout.strip()

def age_seconds(value, now):
    try:
        return (now - dt.datetime.fromisoformat(value.replace('Z','+00:00'))).total_seconds()
    except (AttributeError, ValueError, TypeError):
        return float('inf')

def health_status(snap, service, now):
    if snap['stop']:
        return 'STOP установлен'
    if snap['meta']['halt']:
        return 'HALT: '+str(snap['meta']['halt'])
    if service != 'active':
        return 'Служба: '+service
    h = snap['health']
    if not 0 <= age_seconds(h.get('time'),now) <= 360:
        return 'Нет свежего heartbeat (более 6 минут)'
    if not h.get('broker_state_fresh'):
        return 'Торговля ожидает: '+str(h.get('event','UNKNOWN'))
    return 'Работает'

def key(fill):
    return fill['request_id']+':'+fill['trade_id']

def build(snap, previous, service, now, free):
    local = now.astimezone(ZONE)
    day = local.date().isoformat()
    state = previous.copy()
    messages = []
    health = health_status(snap, service, now)
    disk_low = free < 1024**3
    if not previous:
        messages.append('Почтовый монитор MOEX подключён.')
    elif previous.get('ledger') != snap['meta']['ledger_id']:
        messages.append('Внимание: идентификатор торгового журнала изменился.')
    if health != previous.get('health'):
        messages.append('Состояние: '+health)
    if disk_low != previous.get('disk_low',False):
        messages.append('Диск: '+('меньше 1 ГиБ свободно' if disk_low else 'свободное место восстановлено'))
    same = previous.get('ledger') == snap['meta']['ledger_id']
    seen = set(previous.get('seen',[])) if same else set()
    for f in snap['fills']:
        if key(f) not in seen:
            direction = 'ПОКУПКА' if f['side'] == 1 else 'ПРОДАЖА'
            messages.append(f"Исполнение: {direction}, {f['qty']} контракт(а), цена {f['price']} пт, этап {f['phase']}, время UTC {f['time']}")
    adverse = {x['request_id']:x['status'] for x in snap['adverse']}
    old_adverse = previous.get('adverse',{}) if same else {}
    for request,status in adverse.items():
        if old_adverse.get(request) != status:
            messages.append('Изменение статуса заявки: '+status)
    daily = local.hour >= 22 and previous.get('last_daily') != day
    if daily:
        messages.append('Ежедневный отчёт на 22:00 по Саратову.')
        state['last_daily'] = day
    account = snap['account']
    if messages:
        messages.extend(['','GLDRUBF LIVE — '+health,
            'Позиция в журнале: '+str(sum(f['qty']*f['side'] for f in snap['fills'])),
            'Последний снимок счёта UTC: '+str(snap['as_of']),
            'Баланс по снимку, ₽: '+str(account.get('balance_rub','нет данных')),
            'Свободно на диске: %.2f ГиБ'%(free/1024**3),
            'Исполнений с начала нового журнала: '+str(len(snap['fills']))])
    state.update(ledger=snap['meta']['ledger_id'],seen=[key(f) for f in snap['fills']],adverse=adverse,health=health,disk_low=disk_low)
    return state,messages

def send(lines):
    msg=EmailMessage()
    msg['From']=os.environ['FX_SMTP_USER']
    msg['To']=os.environ['FX_MAIL_TO']
    msg['Subject']='MOEX | GLDRUBF'
    msg.set_content('\n'.join(lines))
    with smtplib.SMTP_SSL(os.environ['FX_SMTP_HOST'],465,timeout=20,context=ssl.create_default_context()) as server:
        server.login(os.environ['FX_SMTP_USER'],os.environ['FX_SMTP_PASSWORD'])
        server.send_message(msg)

def save(state):
    tmp=STATE.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(state,f,ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,STATE)

def main():
    try:
        previous=json.loads(STATE.read_text()) if STATE.exists() else {}
        now=dt.datetime.now(UTC)
        service=service_state()
        free=shutil.disk_usage(LIVE).free
        try:
            snap=read_snapshot()
        except (OSError, sqlite3.Error, TypeError, ValueError):
            failure='Снимок торгового журнала недоступен; служба: '+service
            if previous.get('read_failure') != failure:
                send([failure])
                previous['read_failure']=failure
                save(previous)
            print('MOEX mail: snapshot unavailable')
            return 0
        recovering=previous.pop('read_failure',None)
        state,lines=build(snap,previous,service,now,free)
        if recovering:
            lines.insert(0,'Чтение торгового журнала восстановлено.')
        if lines:
            send(lines)
        save(state)
        print('MOEX mail: sent' if lines else 'MOEX mail: no change')
        return 0
    except Exception as e:
        print('MOEX mail failure:',type(e).__name__)
        return 1

if __name__=='__main__':
    raise SystemExit(main())
PYTHON
cat > "$tmp/gldrubf-mail.service" <<'UNIT'
[Unit]
Description=GLDRUBF LIVE read-only email monitor
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=gldrubf-live
Group=gldrubf-live
EnvironmentFile=/etc/gldrubf-mail.env
ExecStart=/usr/bin/python3 /opt/gldrubf-mail/monitor.py
StateDirectory=gldrubf-mail
StateDirectoryMode=0700
UMask=0077
TimeoutStartSec=75
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadOnlyPaths=/var/lib/gldrubf-live
InaccessiblePaths=/etc/gldrubf-live
LimitCORE=0
UNIT
cat > "$tmp/gldrubf-mail.timer" <<'UNIT'
[Unit]
Description=GLDRUBF LIVE check every minute

[Timer]
OnBootSec=60
OnUnitInactiveSec=60
AccuracySec=5s
Unit=gldrubf-mail.service

[Install]
WantedBy=timers.target
UNIT
install -o root -g root -m 0644 "$tmp/monitor.py" /opt/gldrubf-mail/monitor.py
install -o root -g root -m 0644 "$tmp/gldrubf-mail.service" /etc/systemd/system/gldrubf-mail.service
install -o root -g root -m 0644 "$tmp/gldrubf-mail.timer" /etc/systemd/system/gldrubf-mail.timer
systemd-analyze verify /etc/systemd/system/gldrubf-mail.service /etc/systemd/system/gldrubf-mail.timer
systemctl daemon-reload
systemctl enable --now gldrubf-mail.timer
systemctl start gldrubf-mail.service
systemctl list-timers gldrubf-mail.timer --no-pager
journalctl -u gldrubf-mail.service -n 8 --no-pager
systemctl is-active gldrubf-live.service
