# Jino: обновление, enrollment и rollback

Это подготовленная инструкция, не выполненное развёртывание. Токен не читать,
не копировать в код/GitHub/чат. Тестовые SIGKILL/reboot к рабочему VPS не применять.
PAPER и его конфигурацию/SQLite/systemd не менять.

## 1. Проверить и согласовать окно обслуживания

```bash
sudo systemctl is-active gldrubf-live.service
sudo systemctl is-enabled gldrubf-live.service
sudo systemctl show -p FragmentPath --value gldrubf-live.service
```

Дальнейшие изменения — только при inactive/failed. Если робот active, нужна
отдельная операторская остановка после актуальной проверки заявок; прежний
shutdown способен отменять собственную pending-заявку. Здесь такую операцию
автоматически не выполняем. Если уже есть STOP/halt, сохранить его причину.
Нельзя объявлять PROCESS_STOP_OR_FAILURE от 6 декабря безопасным только по boot ID.

## 2. Получить код и сохранить предыдущие файлы

```bash
git clone --single-branch --branch fix/live-reboot-recovery https://github.com/Nablydatel3000/mx.git ~/mx-reboot-review
cd ~/mx-reboot-review
git log -1 --oneline
```

Сверить SHA с отчётом. Предполагаются существующие пути /opt/gldrubf-live/mx,
/etc/gldrubf-live/config.json, /var/lib/gldrubf-live. При других путях остановиться.
Backup кода не содержит токен:

```bash
LIVE_REBOOT_CODE_BACKUP="/opt/gldrubf-live/code-before-reboot-recovery-$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -o root -g root -m 0750 "$LIVE_REBOOT_CODE_BACKUP"
sudo cp -a /opt/gldrubf-live/mx/src/gldrubf_bot/live.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_recovery.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_recovery_upgrade.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_credential_entrypoint.py "$LIVE_REBOOT_CODE_BACKUP/"
sudo cp -a /etc/systemd/system/gldrubf-live.service "$LIVE_REBOOT_CODE_BACKUP/gldrubf-live.service"
printf '%s\n' "$LIVE_REBOOT_CODE_BACKUP"
```

Сохранить путь. Если FragmentPath другой, сначала исправить путь unit в плане,
а не копировать случайный файл. При любой ошибке не продолжать.

## 3. Установить файлы и выполнить dry-run совместимости

```bash
sudo install -o root -g root -m 0644 \
  src/gldrubf_bot/live.py src/gldrubf_bot/live_recovery.py \
  src/gldrubf_bot/live_recovery_upgrade.py src/gldrubf_bot/live_credential_entrypoint.py \
  src/gldrubf_bot/live_lifecycle.py src/gldrubf_bot/live_watchdog.py \
  src/gldrubf_bot/live_process_control.py src/gldrubf_bot/live_reboot_upgrade.py \
  /opt/gldrubf-live/mx/src/gldrubf_bot/
sudo systemd-analyze verify deploy/live/gldrubf-live.service
sudo install -o root -g root -m 0755 deploy/live/stop.sh /usr/local/sbin/gldrubf-live-stop
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_reboot_upgrade
```

Dry-run должен вернуть offline_upgrade_compatible, без изменения SQLite.
При отказе сохранить данные и остановиться; не редактировать config_hash.
При неизвестном исходном fingerprint либо незавершённых заявках миграция
запрещена. До успешной миграции новый торговый код не запускать.

## 4. Явно обновить fingerprint и сделать проверенную SQLite backup

```bash
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_reboot_upgrade --apply --acknowledge OFFLINE_LIVE_REBOOT_RECOVERY_UPGRADE
```

Сохранить backup из ответа: reboot-upgrades/<timestamp>. Команда делает
согласованную копию SQLite, quick_check/SHA256, copies initialized/highwater/
permission/STOP и имеющуюся process metadata. Схема БД не меняется. Ledger_id,
сигналы, заявки, fills и halt сохраняются. STOP сохраняется/создаётся;
LIVE_PERMISSION не переписывается и не продлевается.

## 5. Установить unit без запуска

```bash
cd ~/mx-reboot-review
sudo install -o root -g root -m 0644 deploy/live/gldrubf-live.service /etc/systemd/system/gldrubf-live.service
sudo systemctl daemon-reload
sudo systemctl show gldrubf-live.service -p Type -p WatchdogUSec -p Restart -p RestartPreventExitStatus -p StartLimitIntervalUSec -p StartLimitBurst
```

Ожидаются Type=notify, WatchdogUSec=3min, Restart=on-failure, prevention exit 78,
3 старта за 1h. LoadCredential, namespace журнала и права master токена остаются
прежними. Default journald/PAPER не перезапускать. Команд start/enable здесь нет.

## 6. Пройти read-only приёмку

```bash
sudo /usr/local/sbin/gldrubf-live-manage credential-check
sudo /usr/local/sbin/gldrubf-live-manage diagnose
sudo /usr/local/sbin/gldrubf-live-manage sync
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage
```

Каждая команда должна завершиться exit 0. Sync проверяет фактические позиции,
заявки/исполнения и операции, пишет в прежнюю SQLite. Нельзя считать старые
сведения «позиция 0/заявок 0» доказательством текущего состояния. Halt/STOP
автоматически не снимаются. Если helper отсутствует, сначала применить прежний
проверенный LoadCredential workflow; не переносить токен в аргументы/логи.

## 7. Enrollment — только после отдельного операторского разрешения

Новый fingerprint намеренно делает старое разрешение несовместимым. Выдача
разрешения для новой версии и ручное снятие обслуживающего STOP/halt — отдельные
согласованные действия по действующей процедуре arm/resume. Здесь эти действия
не автоматизируются. Старый срок expires_at сохраняется; истёкшее разрешение
требует нового отдельного решения, а не автоматического продления.

Если есть UNKNOWN/SENDING, position mismatch, непонятный legacy halt, повреждение
БД или неудачная приёмка, enrollment запрещён. После успешного ручного разбора,
действующего разрешения и отсутствия STOP/halt выполнить:

```bash
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_process_control authorize --acknowledge AUTHORIZE_EXISTING_LIVE_REBOOT_RECOVERY
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_process_control inspect
```

Authorize не обращается к брокеру, не создаёт/продлевает LIVE_PERMISSION и не
удаляет STOP/halt; при блокировках он отказывает. Он только явно разрешает
новую цепочку подтверждённых process recovery с bound ledger/fingerprint.
Отсутствующую provenance служба сама не принимает. Ожидается фаза APPROVED.

Фактические enable/start и проверочный reboot рабочего VPS должны выполняться
только после отдельного подтверждения. Не экспериментировать kill/reboot при
открытых заявках. После согласованного запуска сначала должен пройти полный
reconciliation; при WAIT_API/WAIT_STORAGE процесс жив, но новые заявки запрещены.
READY для systemd не равен разрешению торговли.

## Контроль и безопасная ручная остановка

```bash
sudo journalctl --namespace=gldrubf-live -u gldrubf-live.service -n 100 --no-pager
sudo systemctl show gldrubf-live.service -p Result -p NRestarts -p WatchdogTimestampMonotonic
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_process_control inspect
```

Намеренная остановка после согласования:

```bash
sudo /usr/local/sbin/gldrubf-live-stop
```

Wrapper сначала сохраняет STOP, потом останавливает службу. Пользоваться им
вместо прямого kill -9 и вместо systemctl stop уже упавшей службы: так намерение
остаётся после reboot независимо от состояния Python. Проверять exit code.
Если запись STOP не удалась, wrapper откажется выполнять systemctl stop.
Остановка может отменять собственную pending-заявку по прежним правилам;
позиция не ликвидируется автоматически. В ходе разработки этот wrapper не запускали.

При AUTO_RECOVERY_BUDGET_EXHAUSTED/exit 78/UNKNOWN/новом legacy halt не выполнять
reset-failed в цикле и не удалять process metadata/STOP. Сохранить журнал,
проверить брокера read-only; отдельное operator authorize допускается лишь после
решения причины. Abrupt power loss без достоверной записи — ручной разбор.

## Rollback без удаления текущей базы

Только офлайн; при новых заявках/исполнениях после миграции откат версии
откажет. Сначала, ещё новым кодом, указать фактический backup:

```bash
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_reboot_upgrade --rollback-backup /var/lib/gldrubf-live/reboot-upgrades/ACTUAL_TIMESTAMP
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_reboot_upgrade --rollback-backup /var/lib/gldrubf-live/reboot-upgrades/ACTUAL_TIMESTAMP --apply --acknowledge OFFLINE_LIVE_REBOOT_RECOVERY_UPGRADE
sudo cp -a "$LIVE_REBOOT_CODE_BACKUP/live.py" "$LIVE_REBOOT_CODE_BACKUP/live_recovery.py" "$LIVE_REBOOT_CODE_BACKUP/live_recovery_upgrade.py" "$LIVE_REBOOT_CODE_BACKUP/live_credential_entrypoint.py" /opt/gldrubf-live/mx/src/gldrubf_bot/
sudo cp -a "$LIVE_REBOOT_CODE_BACKUP/gldrubf-live.service" /etc/systemd/system/gldrubf-live.service
sudo systemctl daemon-reload
```

В новой shell задать LIVE_REBOOT_CODE_BACKUP точным сохранённым путём.
Текущая SQLite не заменяется backup, новые журналы остаются. STOP/halt и
необходимость отдельного допуска сохраняются. Process JSON не удалять: старый
код его игнорирует, для нового enrollment потребуется новый явный review.
Возврат к 4c815bb возвращает и прежнее ручное восстановление после reboot.
При refusal не обходить проверку копированием старой SQLite.
