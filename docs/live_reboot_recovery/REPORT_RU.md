# GLDRUBF: безопасный restart/reboot

Основа `4c815bbf365df2f92c102b7a9d3023843a9c11da`, ветка
`fix/live-reboot-recovery`. Изменения не развёрнуты на Jino.

## Причина инцидента и граница исправления

В 4c815bb обработчик SIGTERM всегда создавал STOP; cleanup затем записывал
PROCESS_STOP_OR_FAILURE. Systemd отправляет SIGTERM и при reboot, поэтому
обычная остановка ОС превращалась в сохраняемую торговую блокировку. Выход 78
на следующей загрузке соответствует этому коду. Сообщённые пользователем boot
ID и успешная диагностика подтверждают наблюдение, но состояние VPS автором
не исследовалось. Старый halt не получает право на автоматическое снятие.

Новый управляемый режим включается флагом --supervised в unit. Он требует
однократного явного enrollment после обновления и действующего разрешения.
Read-only команды и прежний ручной CLI не включают supervision автоматически.
Нельзя заменять unit ручным запуском run для обхода отказа supervised-режима.

## Происхождение предыдущего процесса

Три ограниченных файла в существующем приватном state, каждый не более 8 KiB:

- process-state.json: boot ID ядра, PID/start-time, systemd invocation ID,
  run UUID, ledger/fingerprint, фаза процесса и счётчик автостартов;
- process-stop-request.json: адресный stop intent текущему run от ExecStop;
- process-supervisor-exit.json: безопасные SERVICE_RESULT/EXIT_CODE/EXIT_STATUS
  от ExecStopPost, привязанные к boot/invocation/run.

Файлы заменяются атомарно с fsync файла и каталога, не накапливаются по циклам.
Проверяются тип, владелец, приватные права, отсутствие ссылок, schema и identity.
Журнал SQL содержит отдельные факты candidate/verified; критические события
не удаляются. Работает прежний physical/account lock, включая проверку inode.

ExecStop не читает токен и не обращается к брокеру. Он читает подтверждённое
состояние systemd через is-system-running (timeout 3 s) и SERVICE_RESULT.
Официальная семантика SystemState=stopping — «system is shutting down»;
источники и SHA256: SYSTEMD_SOURCES.json. Затем systemd штатно посылает SIGTERM.

| Событие | Поведение |
|---|---|
| Штатная остановка ОС, адресный host intent, новый boot ID, нет STOP/halt | Разрешена только новая полная сверка; торговля до её завершения запрещена |
| SIGTERM до регистрации Python-handler | Дополнительно нужен matching supervisor report о завершении 0/TERM; один request без подтверждения недостаточен |
| Systemd подтвердил SIGKILL/native fatal signal/OOM/watchdog; старый процесс исчез | Ограниченный повторный старт и полная сверка, без повторного PostOrder |
| Смена boot ID без достаточного свидетельства завершения | Неоднозначность, блокировка; не объявляется штатным reboot |
| Ручной STOP/systemctl stop активной службы | STOP сохраняется; смена boot ID не разрешает восстановление |
| Critical halt, UNKNOWN/SENDING, неизвестный exit, exit 78, чужая identity | Блокировка до отдельного операторского разбора |
| Старый PROCESS_STOP_OR_FAILURE | Остаётся блокирующим; нового происхождения у него нет |

Для намеренной остановки предусмотрен gldrubf-live-stop: сначала durable STOP,
затем systemctl stop. Это работает и когда процесс завис/уже завершился.
Голый systemctl stop не сохраняет отдельное намерение, если служба уже мертва;
поэтому пользоваться нужно wrapper. Прямой kill -9 — авария, не команда
постоянной ручной остановки. Неопознанный manager state трактуется как ручная/
неподтверждённая остановка, а не как разрешение reboot.

## Проверки до возобновления

ProcessSession не меняет позицию и не снимает SQL halt. Перед продолжением:
действующий неизменённый по сроку LIVE_PERMISSION; существующая SQLite с полным
validate/quick_check; software/config/ledger/initialized/highwater; место/inode;
API/accounts/full access; все известные заявки и исполнения; совпадение
фактической позиции с журналом; финансовые источники/ГО/capacity/расчёт риска;
полная история операций; свежие завершённые DAY-свечи с защитой от ревизий.
UNKNOWN/SENDING не переотправляются и автоматически не разрешаются.

Только после чистого прохода без нового transient retry фаза становится READY,
и дополнительный Controls.guard допускает обычные проверки отправки.
Далее прежние точный UID, актуальный NORMAL_TRADING/API/LIMIT, торговое окно,
котировка/стакан, комиссия, capacity и капитал проверяются перед каждой заявкой.
READY=1 для systemd означает локально запущенный контролируемый процесс,
а не разрешение брокерских операций: API outage может продолжаться в ожидании.

Известная NEW/PARTIALLYFILL сопровождается по прежнему UUID. Подтверждённый fill
попадает в существующий журнал; совпадение target/position не открывает позицию
повторно. Прежний TTL сохраняется: истёкшая заявка вызывает review, а не новую
заменяющую заявку. Расхождение позиций не принимается автоматически.

## Ограничение повторов и зависаний

Не более трёх последовательных автостартов до 30 минут непрерывно здоровой
работы; бюджет устойчив к reboot во время reconciliation и не сбрасывается
простым рестартом. WAIT_API/WAIT_HISTORY/WAIT_STORAGE прерывают период здоровья.
Исчерпание — сохраняемая AUTO_RECOVERY_BUDGET_EXHAUSTED, выход 78.
Дополнительно StartLimitBurst=3 / StartLimitIntervalSec=3600,
RestartPreventExitStatus=78. Периодическое reset-failed не устанавливается.

Type=notify, NotifyAccess=main, WatchdogSec=180, WatchdogSignal=SIGKILL,
TimeoutStartSec=120, LimitCORE=0. Независимый таймер принадлежит PID1. Python
thread посылает WATCHDOG=1 только при новом прогрессе основного потока, а не
просто потому, что сам thread жив. Долгий hang/GIL/SIGSTOP прекращает пинги;
systemd завершает процесс и применяет прежние торговые блокировки при старте.
Сокет уведомления реальный AF_UNIX; отдельные фоновые процессы не торгуют.
Сетевые попытки/ожидания дают progress checkpoints, так что нормальный backoff
не выглядит зависанием. Один запрос всё ещё ограничен прежним socket timeout;
watchdog страхует зависание всего процесса, а не гарантирует завершение RPC.

## Хранение и совместимость

Схема SQLite, стратегия SMA20/50 DAY, капитал 15 000 RUB, два контракта,
исполнение IOC/FAK, финансовые параметры и PAPER не меняются. Memory history,
snapshot retention и отдельный namespace 32/8 MiB из 4c815bb сохранены.
Частота брокерских запросов в нормальном цикле не увеличена: новые проверки
используют существующую recovery barrier, добавлены только локальные записи.
Срок торгового разрешения не продлевается автоматически.

**Fingerprint меняется:** live.py/live_recovery.py и два новых защищённых
модуля. live_reboot_upgrade принимает только точный bundle 4c815bb с тем же
config, делает проверенную SQLite backup и копии markers/STOP/permission/новой
process metadata, сохраняет ledger_id/историю/позицию/halt, ставит/сохраняет STOP.
Текущая реальная БД не получена; совместимость доказывается dry-run на Jino,
а не предположением. Неизвестный fingerprint и незавершённое исполнение
при миграции отклоняются. Нет автоматического adoption или переписывания
контрольных хешей вручную.

Rollback меняет версию при неизменившихся заявках/исполнениях и сохраняет
текущую БД, включая новые журналы. Он не копирует старую SQLite поверх новой.
Возврат старого unit отключает supervised recovery; STOP/halt остаются.

## Оставшиеся ограничения

Настоящий reboot/PID1/watchdog и доступ gldrubf-live к manager state на Jino
не испытывались. Аварийное отключение питания без достоверной записи о
завершении, непонятный exit code, повреждённая provenance — ручной разбор.
Не гарантируется автоматический restart после произвольной ошибки приложения.
Если диск физически не позволяет сохранить состояние, продолжение запрещено.
Открытая позиция имеет рыночный риск во время downtime; робот не выдумывает
её закрытие. Продолжение возможно лишь в пределах ещё действующего разрешения.

Никаких реальных токенов, запросов к торговому счёту, заявок, deployment,
merge, enable/start/reboot на VPS в ходе разработки не было.

## Изменённые файлы

- live.py — supervised mode, lifecycle gate, корректное завершение.
- live_recovery.py — progress hook, связка reconciliation/lifecycle.
- live_credential_entrypoint.py — явная передача --supervised, прежний LoadCredential.
- live_lifecycle.py — bounded provenance, state machine, restart budget.
- live_watchdog.py — progress-based systemd notifications.
- live_process_control.py — stop/exit hooks, operator-stop, authorize, inspect;
  ни одной функции брокерской записи.
- live_reboot_upgrade.py, live_recovery_upgrade.py — явный переход версии/backup.
- deploy/live/gldrubf-live.service, stop.sh — unit/watchdog/надёжная ручная остановка.
- tests/test_live_reboot.py — offline проверки; .github/workflows/tests.yml — CI branch.
- docs/live_reboot_recovery/* — инструкция, отчёт, источники и результаты.

Все Python-модули перечислены относительно src/gldrubf_bot.
