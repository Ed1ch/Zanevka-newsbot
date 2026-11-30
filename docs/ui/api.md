# Zanevka Newsbot — HTTP API (v1)

Серверная часть WebUI. Все пути относительно настроенного prefix, один origin для HTML, API и SSE. Клиент — [admin.md](admin.md), общая архитектура — [system.md](../architecture/system.md), HTTPS и службы — [deployment.md](../operations/deployment.md).

## Архитектура

webui_server.py обслуживает HTML, ресурсы и API через Flask/Waitress.

| Компонент | Ответственность |
| --- | --- |
| Settings | Безопасный разбор литералов config.py, allowlist, валидация, ревизия, атомарное сохранение |
| BotControl | Статус процесса, запуск отдельного prelaunch, контроль стартового окна, stderr, обнаружение cron |
| LogHub | Общий файловый читатель, снимок истории, replay и очереди SSE |
| ProxyBoundary | Удаление недоверенных forwarding headers, применение доверенного hop и prefix |
| create_app | Маршруты, реестр сессий, авторизация, CSRF, ошибки |

## Доступ и авторизация

- Одна административная учётная запись; локальные credentials хранятся в webui_server.local.json (хеш пароля, ключ сессии). init-admin/change-password — в эксплуатационной инструкции. Рабочего пароля по умолчанию нет.
- GET api/session, POST api/login и GET api/logs/preview доступны до входа. Остальные API требуют действующей сессии. Публичный preview отдаёт тот же ограниченный снимок, что и защищённая history, без отдельной фильтрации. Доступ к серверу ограничивается сетевой конфигурацией.
- Для изменяющих запросов, включая login/logout, нужен X-CSRF-Token из текущей сессии. При успешном входе создаются новый sid и csrf_token.
- Cookie newsbot_session: HttpOnly, SameSite=Strict, Secure в HTTPS, path с учётом prefix. Фиксированный срок по умолчанию 8 часов (1–24), не продлевается запросами. Серверный реестр до 64 сессий. При 10 неудачных попытках входа с одного IP за последние 60 секунд следующая блокируется с 429. Logout, изменение хеша/ключа, истечение и перезапуск API отзывают сессии.
- HTTPS завершается внешним прокси; Waitress по умолчанию loopback:8081. Доверяется только явно заданному непосредственному proxy IP, один hop X-Forwarded-For/Proto/Host/Port; X-Forwarded-Prefix не используется. Prefix сохраняется upstream. HTTPS-режим отклоняет незащищённый запрос; явный локальный HTTP только на loopback, без доверия proxy headers и Secure-cookie.
- Ответы имеют Cache-Control: no-store, X-Content-Type-Options: nosniff, Referrer-Policy: same-origin и X-Frame-Options: DENY. Максимальный размер тела 64 КиБ.

## Маршруты

JSON-тела; для мутаций указан обязательный набор полей. Ошибка API: `{error:{code,message,fields?}}`; при частичном Debug также поля результата.

| Запрос | Тело | Успешный ответ |
| --- | --- | --- |
| GET api/session | — | `{authenticated,csrf_token,expires_at}` |
| POST api/login | `{username,password}` | Представление сессии |
| POST api/logout | `{}` | Представление сессии |
| GET api/status | — | `{process_state,can_run,schedule}` |
| POST api/run | `{}` | 202 `{accepted:true}` |
| GET api/settings | — | `{values,configured_secrets,revision}` |
| PUT api/settings | `{values:{FIELD:value},revision}` | Безопасное представление настроек |
| POST api/settings/reset | `{tab,revision}` | Безопасное представление настроек |
| GET api/cron | — | Свежий снимок schedule |
| PUT api/cron | `{expression,revision}` | `{schedule,changed}` |
| PUT api/schedule | `{enabled:boolean}` | Представление schedule |
| POST api/debug/reset-flags | `{}` | `{reset,deleted,errors}` |
| GET api/logs/preview | — | Тот же снимок, что history |
| GET api/logs/history | — | `{files,lines,cursor,truncated}` |
| GET api/events?cursor=… | — | SSE; Last-Event-ID приоритетнее cursor |

Основные ошибки: 400 — неверный запрос/неподдерживаемое действие или превышение размера тела (body_too_large), 401 — нет сессии/неверный вход, 403 — CSRF/граница доступа, 409 — конфликт, 429 — ограничение входа, 500 — внутренняя ошибка/частичный reset, 503 — недоступность операции или неизвестное состояние.

## Запуск и состояние

process_state: idle / starting / running / unknown. can_run учитывает состояние и паузу 1 секунда после наблюдаемого завершения. API защищает промежуток принятого запуска до появления running; общую блокировку партии удерживает лаунчер. Неизвестное состояние запрещает запуск (503), занятость — 409.

Запуск создаёт отдельный процесс sys.executable -u prelaunch.py с cwd проекта, без shell, не импортирует конвейер для исполнения. На Unix отдельная сессия, на Windows detached process. stdout — DEVNULL, stderr — обычный временный файл flags/.api-stderr-*, не PIPE. Диагностика ограничена первыми 64 КиБ, до 2000 символов на строку, известные секреты маскируются; watcher удаляет временный файл. Остатки после сбоя API можно очистить при простое через Debug. Обычные события бота идут из журналов. Завершение API не завершает конвейер на уровне приложения. 202 подтверждает принятие запроса, а не публикацию. Отдельного поля режима отсрочки нет.

### Расписание

Объект `schedule` содержит `platform` (Unix/cron или Windows/manual), `enabled` по фактическому флагу disabled, `expression`, `task_state`, `service_state`, `editable`, `detail` и отдельную `revision` точных байтов таблицы с учётом её отсутствия. Статус кэшируется на 30 секунд. GET cron перечитывает данные. Возможные состояния задания — present, absent (нет crontab), missing (нет записи), duplicates, ambiguous, frequency, syntax, read_failed, write_failed, unavailable и unsupported. Для загруженной cron.service API распознаёт active и остановку (inactive/failed). Неопределённый ответ даёт unknown.

PUT cron принимает только выражение из пяти полей и ревизию. В первом поле нужна одна минута 0–59. Для остальных полей действует документированный синтаксис Vixie cron из пакета Debian/Ubuntu `cron`. Допустимы звёздочка, числа, числовые диапазоны и их списки. Шаг задаётся после звёздочки или числового диапазона. В поле месяца или дня недели можно указать одно трёхбуквенное английское имя в любом регистре. Для нескольких дней используйте, например, `1-5` или `1,3,5`. При невалидном вводе API возвращает 400. [Руководство crontab(5)](https://manpages.debian.org/bookworm/cron/crontab.5.en.html)

Команду `/bin/sh` с абсолютным путём к cron-newsbot.sh определяет сервер. Существующий прямой вызов обёртки, sh и /bin/sh распознаются при точном совпадении пути. Вызовы относительных `prelaunch.py` и `main.py` с признаками каталога проекта (например, `cd /opt/newsbot && .venv/bin/python prelaunch.py`) считаются неоднозначными. До ручной проверки такой записи API блокирует изменение расписания, включая создание задания и очистку дублей. Запись также блокируется при ошибке чтения или подтверждённой остановке службы.

API сериализует изменения. При сохранении перечитывает crontab своего пользователя, сверяет ревизию, заменяет первую запись и удаляет её однозначно распознанные дубли. При отсутствии записи добавляет её перед переменными окружения. Остальные строки сохраняются побайтно. После установки через `crontab -` сервер перечитывает таблицу и проверяет полученную ревизию и выражение. Конфликт возвращает 409, ошибка записи — 503. Между последним чтением и установкой возможна гонка с внешним редактором. При ошибке установки повторная запись той же ревизии временно блокируется на период кэша (30 секунд). После отказа клиент перечитывает снимок. Только подтверждённое изменение из формы добавляет запись OK в Newsbot speaking.

PUT schedule меняет только flags/.newsbot.disabled при исправном расписании, затем обновляет снимок. Windows/manual возвращает 400. Ручной запуск по-прежнему учитывает занятость процесса.

### Debug

POST api/debug/reset-flags только при простое под общей блокировкой очищает все записи flags/, кроме существующего .main.lock. Каталог и inode lock сохраняются, ссылки удаляются без обхода целей. Занятость/старт/занятый lock — 409, неизвестное состояние или небезопасный доступ — 503. Частичный сбой — 500 с error и списками deleted/errors, операция не атомарна. Удаление disabled разрешает cron; delayed.publish и метки пустых журналов также удаляются. Debug не останавливает процесс, не удаляет журналы, не меняет IMAP и не восстанавливает партию. В интерфейсе контрола нет.

## Настройки

Settings разбирает config.py как UTF-8/BOM с отдельными литеральными присваиваниями и комментариями, не исполняет Python. Импорты, вычисляемые значения, повторные/сложные присваивания, отсутствие обязательных полей или symlink отклоняются без изменения файла.

Разрешённые поля определены SETTING_FIELDS:

| Группа | Поля |
| --- | --- |
| Строки IMAP | IMAP_HOST, IMAP_USERNAME, IMAP_MAILBOX, IMAP_TRASH, IMAP_SUBJECT, IMAP_OUTPUT_DIR |
| Строки WordPress | WP_URL, WP_USERNAME, POST_STATUS, GALLERY_SIZE |
| Строки VK | VK_API_VERSION |
| Секреты | IMAP_PASSWORD, WP_APP_PASSWORD, VK_ACCESS_TOKEN |
| Целые числа | IMAP_PORT, IMAP_TIMEOUT, IMAP_RETRY_COUNT, IMAP_RETRY_DELAY, WP_API_TIMEOUT, GALLERY_COLUMNS, VK_API_TIMEOUT |

Числа — JSON integer, диапазоны определены INTEGER_FIELDS. Строки до 4096 символов без CR/LF/NUL; URL WordPress HTTP(S), без userinfo/query/fragment; POST_STATUS draft/publish/pending, GALLERY_SIZE thumbnail/medium/large/full, VK_API_VERSION числовая версия вида 5.199. IMAP_OUTPUT_DIR относительный, без родительского обхода; текущий валидатор исключает первые компоненты flags, webui, gpt_context, probe, .git и logs. LOG_DIR не редактируется формой. Валидатор не исключает все опасные каталоги; правила выбора выделенного каталога — [deployment.md](../operations/deployment.md).

GET возвращает только несекретные values, булевы configured_secrets и revision (SHA-256 точных байтов). PUT принимает изменённые разрешённые значения и revision; пустые/пропущенные секреты сохраняются, *** отвергается. Неизменённые литералы и комментарии сохраняются. Проверка ревизии и повторная проверка файла перед атомарной заменой; конфликт 409, ошибка записи 503. Настройки действуют со следующего запуска.

POST settings/reset принимает tab (`mail`, `wordpress` или `vk`) и ревизию config.py. Сервер читает config.example.py тем же редактором литералов и атомарно записывает только разрешённые поля вкладки, включая пустые секреты. Обычный PUT проверяет только переданные изменения, поэтому незаполненные настройки после сброса можно восстанавливать поэтапно.

## История и SSE

- LogHub одним потоком читает последние десять доступных журналов в хронологическом порядке по байтовым позициям, с накоплением неполного UTF-8, без постоянных открытых handle. Опрос раз в 0,5 секунды.
- Снимок ограничен 10 000 физическими строками и 4 МиБ доступного конца истории. truncated=true означает усечение; строки свыше 64 КиБ ограничиваются с diagnostic. Снимок и его cursor берутся под одним lock.
- Строка: `{identity,file,type,text,level,time,block}`. identity — поколение файла и байтовое смещение; type: header/detail/blank; block — исходный заголовок. text сохраняет табуляцию, timestamp и исходный уровень; клиентское время не подставляется.
- SSE id — epoch:sequence. События line (строка), status (статус), diagnostic (text, level), resync (reason). Replay после cursor из кольца до 2048 событий, затем живой поток. Очередь каждого клиента до 256; отдельных файловых читателей нет.
- Устаревший/чужой cursor, изменение/удаление файла или медленный клиент вызывают resync. Клиент получает новый снимок, дедуплицирует identity, сохраняет показанные/очищенные строки и продолжает с новым cursor. Исчезнувший при чтении/обнаружении журнал исключается без read-error diagnostic; прочие ошибки чтения обрабатываются как ошибки, history/preview при недоступности возвращают 503.
- Heartbeat каждые 10 секунд при простое, проверка действительности сессии примерно каждую секунду, также перед выдачей события; logout/смена пароля/истечение закрывают SSE. Ответ text/event-stream; X-Accel-Buffering: no.

## Ручные запросы

Обычный вход/выход выполняются штатными контролами. После входа, на основной странице, можно проверить GET api/status в DevTools без изменения состояния:

```js
const base = new URL('api/', document.baseURI);
const response = await fetch(new URL('status', base));
console.log(response.status, await response.json());
```

Для Debug только при отдельно согласованном сбросе (удаляет служебные флаги, включая запрет расписания):

```js
{
  const base = new URL('api/', document.baseURI);
  const state = await (await fetch(new URL('session', base))).json();
  const response = await fetch(new URL('debug/reset-flags', base), {
    method: 'POST',
    headers: {'Content-Type':'application/json', 'X-CSRF-Token':state.csrf_token},
    body: '{}'
  });
  console.log(response.status, await response.json());
}
```

URL сохраняют prefix. Не выводить секреты, session cookie или токены в URL/команды/отчёты. Офлайн-проверки — [trial-run.md](../operations/trial-run.md).
