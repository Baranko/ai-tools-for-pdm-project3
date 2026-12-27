# Runbook: запуск, импорт и сброс

Все команды выполняются из каталога `return-dispatcher-starter`.
Рабочая база по умолчанию — `data/runtime/return_dispatcher.sqlite3`.
Путь можно задать через `RETURN_DISPATCHER_DATABASE`; относительный путь
считается от каталога проекта. Исходные JSON и политики не изменяются.

## 1. Первое развёртывание

Требуются Python 3.13 с SQLite 3.35+ и доступ к установке зависимостей из PyPI.
Для реального анализа также нужны интернет и доступ к Yandex AI Studio.
Очередь, импорт и просмотр сохранённых результатов работают без API-ключа.

Windows, PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "import sys, sqlite3; print(sys.version); print(sqlite3.sqlite_version)"
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

macOS/Linux, POSIX shell:

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c "import sys, sqlite3; print(sys.version); print(sqlite3.sqlite_version)"
test -f .env || cp .env.example .env
```

Для анализа заполните `YANDEX_API_KEY` и `YANDEX_FOLDER_ID` в `.env` по
[инструкции README](README.md#анализ-через-yandex-ai-studio). Не публикуйте
`.env`. Далее в командах приведён путь Python для Windows; на macOS/Linux
используйте `.venv/bin/python`.

## 2. Первоначальный импорт

```powershell
.\.venv\Scripts\python.exe -m flask --app return_dispatcher init-db
.\.venv\Scripts\python.exe -m flask --app return_dispatcher db-info
```

Ожидаемые количества для новой базы:

| Таблица | Записей |
|---|---:|
| orders | 16 |
| order_items | 17 |
| cases | 16 |
| return_history | 4 |
| agent_results | 0 |
| manager_decisions | 0 |
| audit_log | 0 |
| return_history_items | 0 |

`init-db` создаёт схему и импортирует отсутствующие записи. В существующей
базе он также применяет предусмотренные миграции, сохраняя результаты.

## 3. Обычный запуск и остановка

```powershell
.\.venv\Scripts\python.exe -m flask --app return_dispatcher run --no-reload --no-debugger
```

Откройте `http://127.0.0.1:5000`. Оставьте терминал сервера открытым.
Для остановки нажмите `Ctrl+C`. Если порт занят, укажите `--port 5001`
и используйте `http://127.0.0.1:5001`. Это локальный сервер разработки.

Проверка во втором терминале PowerShell:

```powershell
(Invoke-RestMethod -Uri http://127.0.0.1:5000/api/cases -TimeoutSec 10).cases.Count
```

Результат — 16. На macOS/Linux можно открыть этот адрес API в браузере
либо выполнить `curl --max-time 10 http://127.0.0.1:5000/api/cases`.

В интерфейсе выберите обращение, изучите письмо, заказ и историю.
Нажатие «Проанализировать обращение» вызывает внешнюю модель и сохраняет
новую версию ответа. Дождитесь завершения синхронного запроса.
Проверьте маршрут, факты, правила и оба черновика, затем при необходимости
зафиксируйте решение менеджера. Сам анализ не меняет статус обращения.
Разрешение создаётся только после подтверждённого одобрения менеджером.

## 4. Повторный импорт без сброса

```powershell
.\.venv\Scripts\python.exe -m flask --app return_dispatcher db-info
.\.venv\Scripts\python.exe -m flask --app return_dispatcher import-data
.\.venv\Scripts\python.exe -m flask --app return_dispatcher db-info
```

Повторный импорт не создаёт дубли и сохраняет существующие статусы, ответы
агента и решения. Числа до и после совпадут, если исходные записи уже были
импортированы и параллельно не выполнялась обработка.

## 5. Сброс учебной базы

Сброс удаляет все анализы, решения, новые записи истории и аудит, возвращая
исходный набор. Сначала остановите Flask и убедитесь, что выбран правильный
путь базы. Если результаты нужны, сохраните копию остановленной базы
вне репозитория. Не копируйте только основной файл работающей SQLite-базы.

```powershell
.\.venv\Scripts\python.exe -m flask --app return_dispatcher reset-db
.\.venv\Scripts\python.exe -m flask --app return_dispatcher db-info
```

Подтвердите удаление в запросе команды. Для автоматизированной проверки
на отдельной временной базе предусмотрен `reset-db --yes`.
После сброса количества должны совпасть с таблицей в разделе 2.
При ошибке импорта транзакция откатывается; исходные JSON не удаляются.

Чтобы проверить сброс отдельно от рабочей базы, в новом PowerShell-терминале
до команд задайте путь к новой тестовой базе:

```powershell
$env:RETURN_DISPATCHER_DATABASE = Join-Path $env:TEMP ('return-dispatcher-check-' + [guid]::NewGuid().ToString() + '.sqlite3')
```

В этом терминале выполните `init-db`, `import-data`, `reset-db --yes` и
`db-info` указанными выше командами. Затем закройте тестовый терминал;
рабочую базу эти команды не затронут. Аналог для POSIX-терминала:

```sh
export RETURN_DISPATCHER_DATABASE="$(mktemp -d)/return-dispatcher-check.sqlite3"
```

## 6. Отчёт и проверки

Формирование [таблиц ответов](docs/agent-results.md) описано в
[README](README.md#таблицы-результатов-анализа). Документ содержит одну таблицу
на обращение и все версии из `agent_results`. Он не является решением
менеджера и не включает технические ошибки из аудита.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

Тесты используют временные базы и тестовые ответы модели; реальные запросы
к агенту не отправляются. Ручная проверка качества маршрутов и черновиков
остаётся за аналитиком согласно `PLAN.md`.

## 7. Если запуск или анализ не работают

| Симптом | Действие |
|---|---|
| `No module named flask` | Установите `requirements.txt` тем же Python из `.venv`, которым запускаете сервер. |
| API сообщает о недоступной базе | Проверьте `RETURN_DISPATCHER_DATABASE`, права каталога и выполните `init-db`. |
| `MODEL_CONFIGURATION_ERROR` | Проверьте заполнение `.env`, URL, URI модели и переменные оболочки; перезапустите сервер. |
| HTTP 401/403 от модели | Проверьте ключ и доступ сервисного аккаунта к выбранному каталогу и модели. |
| `MODEL_OUTPUT_TRUNCATED` | Увеличьте `YANDEX_MAX_TOKENS` в пределах 32000, перезапустите сервер и повторите анализ. |
| Анализ долго ожидает ответа | `YANDEX_TIMEOUT` относится к одной попытке; возможны три попытки. Короткий клиентский таймаут не останавливает серверный запрос. Дождитесь результата, затем проверьте сохранённые версии. |
| `CONTEXT_CHANGED` или устаревший анализ | Откройте актуальную карточку и заново запустите анализ. |

Фактическая проверка запуска выполнена на Windows с Python 3.13.18;
запуск на macOS в текущей среде не проверялся.
