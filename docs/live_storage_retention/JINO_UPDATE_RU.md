# Jino: установка, очистка и откат

Команды подготовлены для оператора; автор их на VPS не выполнял.
Пути предполагаются прежние. При отличиях остановиться, не подменять их
предположениями. Токен не читать/копировать/передавать. PAPER не трогать.

## 1. Обслуживание только офлайн

```bash
sudo systemctl is-active gldrubf-live.service
df -h /var/lib/gldrubf-live
df -i /var/lib/gldrubf-live
```

Продолжать только для inactive/failed. Если active — нужна отдельная
операторская остановка после проверки текущих заявок: прежний shutdown может
их отменять. Эти команды торговую остановку/отмену не выполняют.
Во время plan/archive/purge не выполнять параллельно sync/status --refresh.

## 2. Получить код, сохранить старые файлы

```bash
git clone --single-branch --branch fix/live-storage-retention https://github.com/Nablydatel3000/mx.git ~/mx-storage-review
cd ~/mx-storage-review
git log -1 --oneline
```

Сверить SHA с итоговым отчётом. Затем:

```bash
LIVE_STORAGE_CODE_BACKUP="/opt/gldrubf-live/code-before-storage-$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -o root -g root -m 0750 "$LIVE_STORAGE_CODE_BACKUP"
sudo cp -a /opt/gldrubf-live/mx/src/gldrubf_bot/live.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_api.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_recovery.py /opt/gldrubf-live/mx/src/gldrubf_bot/live_recovery_upgrade.py "$LIVE_STORAGE_CODE_BACKUP/"
sudo cp -a /etc/systemd/system/gldrubf-live.service "$LIVE_STORAGE_CODE_BACKUP/gldrubf-live.service"
printf '%s\n' "$LIVE_STORAGE_CODE_BACKUP"
```

Сохранить путь. Если unit находится не в /etc/systemd/system, сначала уточнить
его `systemctl show -p FragmentPath --value gldrubf-live.service`.
Не перезаписывать существующую резервную копию. Установить семь файлов:

```bash
sudo install -o root -g root -m 0644 \
  src/gldrubf_bot/live.py src/gldrubf_bot/live_api.py \
  src/gldrubf_bot/live_recovery.py src/gldrubf_bot/live_recovery_upgrade.py \
  src/gldrubf_bot/live_storage.py src/gldrubf_bot/live_storage_upgrade.py \
  src/gldrubf_bot/live_storage_maintenance.py /opt/gldrubf-live/mx/src/gldrubf_bot/
sudo systemd-analyze verify deploy/live/gldrubf-live.service
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage
```

При любой ошибке не продолжать. Пробник выводит free_bytes, required_bytes,
sqlite_bytes, free_inodes и sufficient. Низкий резерв не исправляется удалением
торговой базы. До миграции старый fingerprint намеренно не допускает запуск
нового торгового кода. На этом этапе команды market-cleanup допускают известный
старый bundle 2bca83e и не меняют БД.

## 3. Проверить старые snapshot и создать проверенный архив

```bash
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_maintenance plan
```

Ожидается history_plan_created с eligible/retained. Plan записан в
`/var/lib/gldrubf-live/history-cleanup-plan.json`. Существующий plan не
перезаписывается. Если он уже есть — сохранить/разобрать предыдущую операцию,
не удалять автоматически plan, receipt или archive.

```bash
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_maintenance quarantine --plan /var/lib/gldrubf-live/history-cleanup-plan.json --acknowledge ARCHIVED_LIVE_MARKET_HISTORY_ONLY
```

Команда сначала создаёт приватный `history.tar.gz`, проверяет все файлы и хеши,
затем переименовывает только eligible каталоги в карантин. Она возвращает поле
run: `storage-maintenance/<32-символьный ID>`. Сохранить его. **Место пока не
освободилось.** Архив ограничен 3 GiB, во время записи проверяется резерв.
Сжатие заранее не гарантируется. Ошибка архива не удаляет исходники; повторное
накопление незавершённых архивов блокируется до разбора предыдущей операции.

## 4. Освободить место отдельным подтверждением

Вместо ACTUAL_RUN_ID везде подставить ID из предыдущего результата:

```bash
sudo du -sh /var/lib/gldrubf-live/storage-maintenance/ACTUAL_RUN_ID/history.tar.gz
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_maintenance purge --run /var/lib/gldrubf-live/storage-maintenance/ACTUAL_RUN_ID --acknowledge ARCHIVED_LIVE_MARKET_HISTORY_ONLY
df -h /var/lib/gldrubf-live
sudo du -sh /var/lib/gldrubf-live/history /var/lib/gldrubf-live/storage-maintenance
```

Purge снова проверяет архив, receipt и оставшиеся файлы карантина. Только после
этого удаляет их; архив остаётся для отката. Failed/blocked/неподтверждённые
каталоги остаются в history. Фактически освобождается объём eligible исходников
минус размер архива, а не гарантированные 2,6 ГБ. Нельзя удалять archive/plan/
receipt до получения проверенной внешней копии, если нужна возможность отката.
Не копировать резервную SQLite поверх рабочей и не применять rm -rf к state.

Возврат market-файлов до или после purge:

```bash
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_maintenance restore --run /var/lib/gldrubf-live/storage-maintenance/ACTUAL_RUN_ID --acknowledge ARCHIVED_LIVE_MARKET_HISTORY_ONLY
```

Целый карантин возвращается переименованием без второй полной копии. Если он
уже удалён, распаковке нужно свободное место для исходных данных и резерва;
команда проверяет это и не перезаписывает отличающиеся файлы. Все эти команды
касаются только market-history; БД/сигналы/заявки/исполнения не восстанавливаются
из старых копий. Операция с interrupted restore/staging требует разбора, не
слепого повторения с созданием новых копий.

## 5. Явно обновить fingerprint существующей SQLite

```bash
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_upgrade
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_upgrade --apply --acknowledge OFFLINE_LIVE_STORAGE_UPGRADE
```

Первый вызов — dry-run, второй — подтверждение. При отказе остановиться.
При успехе сохранить backup `storage-upgrades/<timestamp>`. Созданы проверенная
копия SQLite и markers, состояние и halt сохранены. STOP сохраняется/создаётся,
LIVE_PERMISSION не обновляется. Нельзя править config_hash вручную.

## 6. Ограничить только журнал LIVE

Вернуться в каталог полученной ветки:

```bash
cd ~/mx-storage-review
sudo install -d -o root -g root -m 0755 /etc/systemd/journald@gldrubf-live.conf.d
sudo test ! -e /etc/systemd/journald@gldrubf-live.conf.d/storage.conf
sudo install -o root -g root -m 0644 deploy/live/journald-limits.conf /etc/systemd/journald@gldrubf-live.conf.d/storage.conf
sudo install -o root -g root -m 0644 deploy/live/gldrubf-live.service /etc/systemd/system/gldrubf-live.service
sudo systemctl daemon-reload
```

Если storage.conf уже есть — сначала сравнить/согласовать его, не затирать.
Нужен systemd с LogNamespace (поддержка namespace проверяется на реальном VPS).
Обычный systemd-journald и PAPER не перезапускать. Общий journalctl --vacuum
не применять: он может удалить журналы других служб. Старые записи default
journal остаются под прежней политикой, новая конфигурация действует на namespace.

## 7. Сверка без реальных заявок

Используется уже установленный LoadCredential helper:

```bash
sudo /usr/local/sbin/gldrubf-live-manage credential-check
sudo /usr/local/sbin/gldrubf-live-manage diagnose
sudo /usr/local/sbin/gldrubf-live-manage sync
```

После каждой команды нужен exit code 0; actual position/orders должны совпасть
с журналом. Halt/STOP не снимаются. Если helper отсутствует, сначала отдельно
применить инструкцию `docs/live_credential_recovery/JINO_PLAN_RU.md`.
Снятие остановки, выдача нового LIVE-разрешения и запуск — отдельное явное
решение оператора после сверки. Эта инструкция arm/resume/run не выполняет.

После отдельно разрешённого запуска проверять:

```bash
sudo journalctl --namespace=gldrubf-live -u gldrubf-live.service -n 100 --no-pager
sudo journalctl --namespace=gldrubf-live --disk-usage
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage
sudo du -sh /var/lib/gldrubf-live/history /var/lib/gldrubf-live/live.sqlite3
```

History не должна получать новые timestamp-каталоги. WAIT_STORAGE означает
запрет новых заявок; при нём health.json может быть старым. После освобождения
места требуется STORAGE_RECOVERY_RECONCILED; критические halt не снимаются.

## Откат кода/версии

Только офлайн, новым исполнением/заявками после миграции откат блокируется.
Сначала вернуть версию с помощью **нового кода**, указав фактический backup:

```bash
cd /opt/gldrubf-live/mx
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_upgrade --rollback-backup /var/lib/gldrubf-live/storage-upgrades/ACTUAL_TIMESTAMP
sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m src.gldrubf_bot.live_storage_upgrade --rollback-backup /var/lib/gldrubf-live/storage-upgrades/ACTUAL_TIMESTAMP --apply --acknowledge OFFLINE_LIVE_STORAGE_UPGRADE
sudo cp -a "$LIVE_STORAGE_CODE_BACKUP/live.py" "$LIVE_STORAGE_CODE_BACKUP/live_api.py" "$LIVE_STORAGE_CODE_BACKUP/live_recovery.py" "$LIVE_STORAGE_CODE_BACKUP/live_recovery_upgrade.py" /opt/gldrubf-live/mx/src/gldrubf_bot/
sudo cp -a "$LIVE_STORAGE_CODE_BACKUP/gldrubf-live.service" /etc/systemd/system/gldrubf-live.service
sudo systemctl daemon-reload
```

В новой shell сначала задать LIVE_STORAGE_CODE_BACKUP сохранённым точным путём.
При изменившихся исполнениях не обходить отказ восстановлением старой SQLite.
STOP/halt остаются. Namespace-конфиг можно оставить неиспользуемым; его журнал
нельзя слепо удалять. Для старого робота прошлые history-каталоги не обязательны:
первый запуск создаст новый snapshot, а канонические свечи уже есть в SQLite.
Старый код снова будет накапливать полные snapshot; это временный откат.
