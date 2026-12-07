# Фактически выполнено 07.12.2026

Локальный Linux, Python 3.12 и 3.13, непривилегированный uid=1000.
Без реального счёта/токена/брокерских заявок и без доступа к Jino.

| Проверка | Результат |
|---|---|
| `python3 -W error::ResourceWarning -m unittest discover -s tests` | 546 тестов, 545 успешно, 1 пропущен; 51.752 s |
| `/usr/bin/python3.13 -W error::ResourceWarning -m unittest discover -s tests` | 546 тестов, 545 успешно, 1 пропущен; 49.280 s |
| `python3 -m compileall -q src tests` | успешно |
| `systemd-analyze verify deploy/live/gldrubf-live.service` | успешно, без установки/старта |
| `bash -n deploy/live/stop.sh` и manage.sh | успешно |
| `git diff --check` | успешно |
| Источник миграции | 12 hash побайтово совпали с git show 4c815bb:<source> |

Добавлено 39 offline-тестов. Прежние 507 включены в полный прогон; пропущен
старый тест root/chown/setuid credential-доставки. Root-эскалация не выполнялась.

| Обязательный случай | Проверка |
|---|---|
| Плановый reboot flat | Bound stop request + новый boot, полный barrier, без PostOrder |
| Reboot с позицией | 2 контракта сохранены, нет повторного OPEN |
| Reboot с активной заявкой | тот же request UUID, наблюдение/fill без повторного post; отдельно TTL review |
| Аварийный выход | attested signal crash; дополнительно фактический SIGKILL дочернего Python с настоящими JSON/SQLite и освобождением lock |
| Reboot во время reconciliation | повторные boot, сохранение счётчика; отказ четвёртого автостарта |
| API недоступно после boot | WAIT_API_RECOVERY/backoff, без нового halt/заявки; чистый barrier до READY |
| Ручной stop → reboot | durable STOP сохраняется, в том числе если worker не обработал сигнал |
| Неизвестный PostOrder | UNKNOWN/halt остаются, повторного запроса нет |
| Position mismatch | сохраняемый POSITION_RECONCILIATION_REQUIRED, нет adoption |
| Expired permission | блокировка, байты разрешения не меняются |
| Corrupt SQLite | реальный main вернул 78, повреждённые байты не пересозданы |
| Мало места | start отклонён, provenance не принята; прежние runtime storage/ENOSPC регрессии зелёные |
| Второй runner | physical SQLite lock блокирует запуск до API/изменения provenance |
| Hang | thread не пингует без нового progress; AF_UNIX READY/WATCHDOG/STOPPING проверены реально, PID1-kill не запускался |

Дополнительно: legacy PROCESS_STOP_OR_FAILURE не снимается при смене boot;
неподтверждённый power loss блокируется; same-boot host exit не считается reboot;
проверены промежуток stop request→signal handler, повреждённая metadata,
неизвестный manager state, exit 78, фильтрация приватных диагностических строк,
отказ отсутствующей enrollment/highwater, 30 min healthy budget reset;
1 000 checkpoint не создают файлов по циклам; JSON меньше 8 KiB.

Фактический SIGKILL-тест — технический дочерний процесс без Broker, без токена
в окружении и без PID1. Полная финансовая/рыночная сверка отдельно тестируется
с fake broker. Нельзя выдавать это за reboot рабочего VPS или реальные исполнения.

Миграция 4c815bb и rollback проверены на реальной временной SQLite: ledger/meta,
permission и process metadata сохраняются, backup проверяется, старый файл БД
поверх текущего не копируется. На настоящей Jino БД нужен dry-run.

Стратегия, shared API/PAPER/Store/history не менялись. CI матрица Ubuntu/Windows
подключена к ветке; прохождение удалённого CI/Windows здесь не заявляется.
Не выполнялись реальные reboot/enable/start/stop на Jino, NTP/manager access,
реальный watchdog PID1, broker/IOC или установка токена.
