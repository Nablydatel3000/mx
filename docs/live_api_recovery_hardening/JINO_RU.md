# Jino • GLDRUBF LIVE • переход с cd95ed6 и откат

Инструкция для оператора. На VPS ничего не выполнялось. Работать в закрытой
консоли. При любом расхождении, ошибке команды, неоднозначной заявке,
невыясненном halt или недоступности брокера оставить LIVE остановленным.
Не трогать PAPER, системный журнал по умолчанию, секреты и торговые параметры.

## 1. До окна обслуживания

Подготовить чистую проверенную копию ветки fix/live-api-recovery-hardening
из доверенного источника. Ветка создавалась локально, наличие на GitHub не предполагается.
Зафиксировать SHA одобренной версии отдельно. Проверить родителя коммита с
исправлениями и контрольные суммы. Все блоки рассчитаны на одну сессию Bash.
Не выполнять ограничения запуска по одному в обход проверок.

```bash
set -euo pipefail
review="$HOME/mx-reviewed"  # каталог проверенной копии
cd "$review"
git log -2 --oneline
test -z "$(git status --porcelain)"
sha256sum -c docs/live_api_recovery_hardening/RELEASE.sha256
unit=gldrubf-live.service
app=/opt/gldrubf-live/mx
pkg=src/gldrubf_bot
state=/var/lib/gldrubf-live
sudo systemctl show "$unit" -p ActiveState -p MainPID -p FragmentPath -p RestartPreventExitStatus -p WatchdogUSec -p LogNamespace
sudo systemctl cat "$unit"
sudo cmp deploy/live/gldrubf-live.service /etc/systemd/system/gldrubf-live.service
sudo cmp deploy/live/journald-limits.conf /etc/systemd/journald@gldrubf-live.conf.d/storage.conf
sudo cmp deploy/live/stop.sh /usr/local/sbin/gldrubf-live-stop
sudo cmp deploy/live/manage.sh /usr/local/sbin/gldrubf-live-manage
sudo systemd-analyze verify /etc/systemd/system/gldrubf-live.service
sudo journalctl --namespace=gldrubf-live --disk-usage
sudo df -h "$state"
sudo df -i "$state"
sudo du -sh "$state"
```

Проверить также drop-in и фактические пути. Нужен запас сверх 256 МиБ и
256 inode для отдельной полной копии SQLite при каждом переходе и откате.
Проверить позиции, активные заявки и исполнения через актуальную независимую
сверку оператора. Для этого плана выбрать момент без позиции и без заявок.
Остановка может отменить собственную активную заявку. Позиции не закрываются
автоматически. Сохранить исходные причины STOP и halt и срок разрешения.
Сначала собрать данные инцидента по REPORT_RU.md.

## 2. Только после согласования остановки

Если служба активна, штатная команда оператора — `sudo /usr/local/sbin/gldrubf-live-stop`.
Если уже остановлена, сохранить существующие блокировки. Исключить параллельный
старт и обслуживание до окончания перехода. Не использовать kill или reboot.

```bash
check_offline() {
  case "$(sudo systemctl show "$unit" -p ActiveState --value)" in
    inactive|failed) ;; *) return 1 ;;
  esac
  test "$(sudo systemctl show "$unit" -p MainPID --value)" = 0
}
check_offline
cd "$review"
backup=$(sudo mktemp -d /opt/gldrubf-live/before-api-hardening.XXXXXXXX)
printf 'Code backup %s\n' "$backup"
files=(live.py live_recovery.py live_lifecycle.py)
for name in "${files[@]}"; do
  sudo cp -a "$app/$pkg/$name" "$backup/"
done
sudo test ! -e "$app/$pkg/live_api_recovery_upgrade.py"
(cd "$app" && sudo sha256sum -c "$review/docs/live_api_recovery_hardening/BASE.sha256")
check_offline
for name in "${files[@]}" live_api_recovery_upgrade.py; do
  sudo install -o root -g root -m 0644 "$review/$pkg/$name" "$app/$pkg/$name"
done
cd "$app"
sudo sha256sum -c "$review/docs/live_api_recovery_hardening/RELEASE.sha256"
live_module() {
  sudo -u gldrubf-live env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m "src.gldrubf_bot.$1" "${@:2}"
}
live_module live_storage
live_module live_api_recovery_upgrade
```

Сохранить путь code backup. Ожидается offline_upgrade_compatible, rollback=false.
Модуль проверяет исходный отпечаток конфигурации и 14 файлов, маркеры ledger и
highwater, схему, состояние заявок и блокировки. Старая SQLite пока несовместима
с новым запуском. Если dry-run отказал до применения, вернуть три старых файла
из code backup и проверить BASE.sha256. При прерывании apply сначала установить
по резервной копии и журналу, состоялась ли транзакция. Не запускать повторно вслепую.

## 3. Отдельно одобренная миграция и приёмка

```bash
check_offline
live_module live_api_recovery_upgrade --apply --acknowledge OFFLINE_LIVE_API_RECOVERY_UPGRADE
```

Ожидается offline_upgrade_completed. Сохранить точное поле backup вида
reboot-upgrades/ВРЕМЯ. Используется существующий каталог миграций. Переход
создаёт закрытую копию SQLite и метаданных, сохраняет halt, устанавливает STOP
при его отсутствии, меняет config_hash и добавляет запись аудита. Схема,
ордера, исполнения и разрешение остаются прежними. Старое разрешение не подходит.

Следующие проверки на Jino обращаются к брокеру и предназначены только для
оператора после отдельного согласования. Разрешены только чтения у брокера.
Sync обновляет локальные данные. Ждать успеха каждой проверки.

```bash
check_offline
sudo /usr/local/sbin/gldrubf-live-manage credential-check
sudo /usr/local/sbin/gldrubf-live-manage diagnose
sudo /usr/local/sbin/gldrubf-live-manage sync
sudo /usr/local/sbin/gldrubf-live-manage preflight
live_module live_storage
live_module live status
```

Статус приватный. Сверить фактические позиции, операции и заявки, капитал,
срок разрешения, отсутствие UNKNOWN/SENDING, расхождений и необъяснённых блокировок.
Не удалять STOP, не править SQLite и не восстанавливать старое разрешение вручную.
Для нового отпечатка нужны раздельные операторские решения по штатным arm и resume
с проверкой всех причин STOP/halt и без автоматического продления срока.
manage.sh не поддерживает resume. Если нет проверенной процедуры безопасной
доставки credential для ручного resume, остановиться. Не менять права токена.
После разрешённой ручной разблокировки и при действующем разрешении:

```bash
check_offline
live_module live_process_control authorize --acknowledge AUTHORIZE_EXISTING_LIVE_REBOOT_RECOVERY
live_module live_process_control inspect
```

Ожидается APPROVED. Только по отдельному решению оператора выполнить
`sudo systemctl start gldrubf-live.service`. Это разрешает реальные заявки после
сверки. Контроль через inspect, health.json, приватный status и
`sudo journalctl --namespace=gldrubf-live -u gldrubf-live.service --utc -n 100`.
READY от systemd сам по себе недостаточен. Проверить фазу процесса READY,
свежесть данных и состояние у брокера. При ожидании следить за прогрессом,
не перезапускать в цикле. При 78 сохранить диагностику и остановиться.

## 4. Откат после apply

Повторить проверку отсутствия позиции и заявок, штатную остановку и check_offline.
Использовать новый код до завершения обратной миграции. Задать backup из шага 2
и relative_backup из ответа прямого apply. Не выбирать последнюю копию по дате.

```bash
cd "$app"
check_offline
: "${backup:?code backup required}" "${relative_backup:?original backup field required}"
rollback="$state/$relative_backup"
live_module live_api_recovery_upgrade --rollback-backup "$rollback"
```

Только при offline_upgrade_compatible и rollback=true:

```bash
check_offline
live_module live_api_recovery_upgrade --rollback-backup "$rollback" --apply --acknowledge OFFLINE_LIVE_API_RECOVERY_UPGRADE
for name in "${files[@]}"; do
  sudo cp -a "$backup/$name" "$app/$pkg/$name"
done
sudo mv "$app/$pkg/live_api_recovery_upgrade.py" "$backup/"
sudo sha256sum -c "$review/docs/live_api_recovery_hardening/BASE.sha256"
```

Если изменились заявки либо исполнения, обратный переход запрещён. Нужен отдельный
аудит и совместимое исправление. Никогда не копировать старую SQLite или highwater
поверх текущих. После отката повторить приёмку и ручные решения из шага 3.
