# OnlineSchool - приём работ и анализ сходства

В ЛР 1 пакет принимает студенческие работы, проверяет их и запускает анализаторы.
В ЛР 2 добавлен поиск похожих сдач по коду и сравнение полного перебора с токеновым индексом.
В ЛР 3 анализ можно поставить в очередь, опросить его состояние или отменить.
Траектория **Backend**, основной уровень.

## Установка и проверка

Нужен Python 3.12 или новее. Из корня репозитория установи пакет и собери учебный корпус ЛР 2.
Файлы `data/lab2/` создаёт скрипт. Они нужны для полного прогона тестов.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python scripts/build_similarity_corpus.py
python -m pytest
ruff check .
mypy src
```

## Запуск

### ЛР 1. Приём работ и расширяемые анализаторы

```bash
school-lab import data/submissions.jsonl            
school-lab import data/invalid_submissions.jsonl    
school-lab analyze data/submissions.jsonl --assignments data/assignments.json
school-lab analyze data/submissions.jsonl --assignments data/assignments.json --analyzer template

python examples/example.py     # 201 → 200 → 409, импорт с ошибками, третий анализатор
```

### ЛР 2. Анализ сходства и оценка качества

Если после клонирования папки `data/lab2/` ещё нет, создай её вместе с учебными данными:

```bash
python scripts/build_similarity_corpus.py
```

Скрипт создаёт три файла в `data/lab2/`:

- `submissions.jsonl` - сдачи с исходным кодом для сравнения.
- `manifest.jsonl` - происхождение сдач, семейства и разбиение на настройку и оценку.
- `pairs.jsonl` - размеченные пары для подбора порога и оценки качества.

```bash
school-lab compare data/lab2/submissions.jsonl --assignments data/assignments.json \
  --submission-id squares-loop-original --top-k 3 > similarity_report.json

school-lab compare data/lab2/submissions.jsonl --assignments data/assignments.json \
  --submission-id squares-loop-original --top-k 3 --index --threshold 0.47

python scripts/evaluate_similarity.py
python scripts/measure_similarity.py
```

В примере `compare` ищет до трёх похожих работ других студентов по тому же заданию
и сохраняет ответ в `similarity_report.json`. Для каждой пары в отчёте есть оценка
Жаккара и номера строк, по которым найдено сходство. Разрешённый шаблон указан
отдельно. Другие сдачи того же студента по этому заданию перечислены
в `same_student_versions`.

По умолчанию используется полный перебор. С `--index` кандидаты отбираются по трём
редким токенам исходной сдачи, затем для них считается та же оценка Жаккара.
`--threshold` включает сигнал `review_required` для совпадений от заданного порога.
Порог `0.47` выбран на учебном наборе настройки. Сигнал предназначен для ручного разбора.
Результаты двух экспериментов сохранены в `experiments/`.

Коды завершения CLI - `0` при успехе, `1` при ошибках обработки отдельных записей или анализа,
`2` при ошибке параметров или невозможности загрузить данные.

### ЛР 3. Конкурентный анализ и хранение

#### Исполнитель в памяти

```bash
python examples/jobs_example.py
python scripts/measure_jobs.py
```

`create_job_service()` создаёт исполнитель. `submit()` ставит задание, `get()` читает
его состояние, `get_report()` возвращает готовый отчёт, а `cancel()` отменяет задание.
`concurrency_limit` задаёт число активных анализов, `queue_limit` - размер очереди ожидания,
`timeout_seconds` - время на выполнение после старта. При переполнении возникает
`JobQueueFull`. Выйди из `async with`, чтобы остановить исполнитель и закрыть активные процессы.
В этом примере история хранится в памяти приложения и теряется при перезапуске.

#### HTTP API и PostgreSQL

Создаем базу PostgreSQL и задай строку подключения с драйвером `asyncpg`. Пример для
локального сокета, если у твоего пользователя PostgreSQL уже есть доступ к базе
`school_lab`.

```bash
export SCHOOL_LAB_DATABASE_URL="postgresql+asyncpg:///school_lab?host=/var/run/postgresql"
alembic upgrade head
```

Создаем локальный файл с двумя учебными токенами. У студента `subject` - это
`student_id`, у преподавателя - `assignment_id`.

```bash
export SCHOOL_LAB_AUTH_FILE="$(mktemp)"
python - <<'PY'
import json
import os
from pathlib import Path
from secrets import token_urlsafe

principals = {
    token_urlsafe(24): {"role": "student", "subject": "student-001"},
    token_urlsafe(24): {"role": "teacher", "subject": "assignment-01", "teacher_id": "teacher-001"},
}
Path(os.environ["SCHOOL_LAB_AUTH_FILE"]).write_text(json.dumps(principals), encoding="utf-8")
PY
uvicorn school_lab.http:create_app --factory --workers 1
```

Открываем `http://127.0.0.1:8000/docs`, нажми **Authorize** и введи токен из
локального файла. Для постановки анализа передай заголовок `Idempotency-Key`,
например `sub-001-run-1`, и тело `{"analyzer_id": "length"}`.

| Метод и путь | Что делает |
|---|---|
| `POST /submissions` | Принимает сдачу авторизованного студента. Для примера можно взять первую строку `data/submissions.jsonl`. |
| `POST /submissions/{submission_id}/analysis` | Ставит анализ, возвращает `202` и `job_id`. |
| `GET /jobs/{job_id}` | Показывает статус и номер попытки. |
| `GET /submissions/{submission_id}/reports` | Возвращает готовые отчёты по сдаче. |
| `POST /jobs/{job_id}/cancel` | Отменяет ожидающий или работающий анализ. |

Повтор ключа с теми же данными возвращает прежний `job_id`. Если данные изменились,
сервер возвращает `409`. Для новой попытки после ошибки задай новый ключ.
Студент видит свои сдачи, преподаватель - сдачи по своему заданию. Для
постороннего объекта сервер возвращает `404`. В версии ЛР 3 после перезапуска ожидающие
задания возвращаются в очередь, а прерванные получают `failed`. В ЛР 4 восстановление
учитывает оставшиеся попытки.

Проверки PostgreSQL создают отдельные временные схемы. У роли подключения
должно быть право их создавать. Без `SCHOOL_LAB_TEST_DATABASE_URL` тесты, которым
нужна рабочая PostgreSQL, пропускаются.

```bash
export SCHOOL_LAB_TEST_DATABASE_URL="$SCHOOL_LAB_DATABASE_URL"
python -m pytest -q
```

### ЛР 4. Повторы и диагностика

Перед запуском примените `alembic upgrade head`. Миграция добавляет историю попыток
и сохраняет уже готовые отчёты. Временный отказ анализатора и тайм-аут могут вызвать
повтор. Некорректный Python завершает анализ с `failed` и кодом `invalid_code`.

| Настройка | Значение по умолчанию |
|---|---:|
| `SCHOOL_LAB_MAX_ATTEMPTS` - максимум попыток одного запуска | 3 |
| `SCHOOL_LAB_RETRY_BASE_SECONDS` - базовая задержка в секундах | 0,1 |
| `SCHOOL_LAB_RETRY_MAX_SECONDS` - потолок задержки в секундах | 2 |

`GET /live` проверяет, отвечает ли приложение, `GET /ready` - готово ли оно
принимать анализы. `GET /jobs/{job_id}/attempts` показывает историю попыток тем,
кому доступна сдача. `GET /diagnostics` даёт преподавателю сводку по своему заданию:
число заданий по статусам, среднее время попытки и число повторов.

В журнале один JSON-объект на событие попытки. По `correlation_id` можно найти
строки одного запуска, по `error_code` - понять причину отказа.

#### Релиз в Docker Compose

Понадобятся Docker с Compose и Python 3.12. Из корня репозитория создай `.env`
по [`.env.example`](.env.example). Команда ниже заполнит его случайными локальными
значениями и остановится, если файл уже существует.

```bash
python3.12 - <<'PY'
import os
from pathlib import Path
from secrets import token_urlsafe

template = Path(".env.example").read_text(encoding="utf-8").splitlines()
descriptor = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "w", encoding="utf-8") as file:
    for line in template:
        key, value = line.split("=", 1)
        file.write(f"{key}={value or token_urlsafe(24)}\n")
PY
docker compose up --build --wait
docker compose ps -a
```

Compose запускает PostgreSQL, применяет миграции сервисом `migrate` и только
затем поднимает API. Проверка готовности API использует `/ready`.
По умолчанию Swagger доступен по адресу `http://127.0.0.1:8000/docs`.
Если порт занят, измени `SCHOOL_LAB_HTTP_PORT` в `.env`. Пароль базы и токены
читаются из окружения, `.env` исключён из Git и контекста сборки.

Для сквозной демонстрации выполни:

```bash
set -a
source .env
set +a
python3.12 examples/release_demo.py
```

Скрипт отправляет синтетическую сдачу с декларацией об ИИ, ждёт отчёт и делает два
запроса от имени преподавателя. Затем от имени студента выводит отчёт и историю
обратной связи. Те же действия можно выполнить вручную в Swagger.

| Метод и путь | Что делает |
|---|---|
| `POST /reports/{report_id}/decisions` | Записывает ручное решение. Доступен преподавателю своего задания. |
| `GET /reports/{report_id}/decisions` | Показывает историю по доступному отчёту. Студент видит статус и обоснование. ID преподавателя виден преподавателям. |

Допустимые решения - `no_issue`, `needs_clarification` и `policy_violation`.
Для `policy_violation` требуется непустое `rationale`. Обоснование видит студент,
поэтому сюда записывается только предназначенная ему обратная связь.

`docker compose down` останавливает сервисы, а именованный том PostgreSQL
сохраняет историю. Для повторного запуска используй тот же `.env`.

Проверки GitHub Actions запускают весь набор с PostgreSQL. Локально его можно
повторить с `SCHOOL_LAB_TEST_DATABASE_URL`, как описано в разделе ЛР 3.

## Архитектура

```
src/school_lab/
  domain/                 чистый домен: нет Pydantic, HTTP, файлов, stdin
    similarity.py         токеновые признаки и Jaccard
    templates.py          общий поиск точного шаблона
    jobs.py               состояние задания
    decisions.py          решение преподавателя по отчёту
    models.py             
    errors.py             
    validation.py         
    hashing.py            
    analysis.py           
  services/               сценарии приложения
    similarity.py         кеш признаков и ранжирование top-k
    token_index.py        отбор кандидатов по редким токенам
    jobs.py               очередь и управление выполнением
    persistent_jobs.py    идемпотентность и восстановление заданий
    ports.py              
    intake.py             
    analysis.py           
  adapters/               конкретные реализации и внешние интерфейсы
    api.py                
    memory.py             
    sources.py            
    analyzers.py          
    process_analysis.py   запуск синхронного анализа в отдельном процессе
    postgres.py           хранение сдач, заданий и отчётов
    http_auth.py          локальные токены студента и преподавателя
    declaration.py        
  app.py                  AppConfig + build_application(): сборка зависимостей
  cli.py                  CLI-адаптер
  http.py                 маршруты FastAPI
```

### Конфигурация и третий анализатор

```python
app = build_application(assignments)                                   # length, template
app = build_application(assignments, extra_analyzers={"declaration": DeclarationAnalyzer})
app = build_application(assignments, config=AppConfig(config_version="2"))  # другой config_hash отчётов
```

`AnalysisService` выбирает анализатор по имени в реестре, поэтому для нового анализатора меняется только вызов build_application (добавляется extra_analyzers). AppConfig (config_version, mode) не меняется. `BUILTIN_ANALYZERS` - неизменяемая таблица (`MappingProxyType`), а реестр создаётся
заново для каждого приложения.

## Тесты

| Файл | Тестов | Что проверяет |
|---|---:|---|
| `test_validation.py` | 36 | доменный парсер: валидная запись, 25 ошибочных случаев, неизменность входа, строгий JSON, хеш |
| `test_api.py` | 50 | Pydantic DTO → домен; одинаковые ошибки двух путей; статусы 201/200/400/409/422/404 |
| `test_intake.py` | 10 | accepted / duplicate / conflict, отсутствие перезаписи, импорт после битой строки |
| `test_cli.py` | 3 | `import`: коды 0/1/2, номер строки для каждой строки `invalid_submissions.jsonl` |
| `test_sources.py` | 13 | **общий контракт** JSONL и in-memory; закрытие файла при `break`/исключении |
| `test_analyzers.py` | 57 | **общий контракт** обоих анализаторов на 12 сдачах; диапазоны evidence; отказ дефектных отчётов |
| `test_analysis_service.py` | 9 | реестр, ошибка анализатора, дефектный отчёт, новый анализатор без правки сервиса |
| `test_app.py` | 12 | сборка из конфигурации, **подмена источника in-memory**, независимость приложений, третий анализатор, сквозной сценарий, CLI `analyze` |
| `test_similarity.py` | 14 | Жаккар, шаблон и evidence, top-k, кеш, индекс, порог, разбиение корпуса и CLI `compare` |
| `test_jobs.py` | 5 | 20 заданий с лимитом 3, переполнение, тайм-аут, отмена, ошибки и остановка |
| `test_postgres_http.py` | 18 | HTTP, права, транзакции, восстановление, повторы, сбой базы и история решений |
| `test_decisions.py` | 5 | обоснование нарушения, настройка ролей и параметров PostgreSQL |

### ЛР 4. Проверки этапа А

В [`tests/test_postgres_http.py`](tests/test_postgres_http.py) добавлено пять тестовых
функций, которые дают девять проверок с учётом параметризации.

| Тест | Проверок | Ожидаемый результат |
|---|---:|---|
| `test_temporary_failure_exhausts_retries_and_logs_only_safe_fields` | 1 | Три попытки, два повтора с заданными задержками. Сводка показывает повторы, журналы сохраняют код ошибки без токенов, исходника сдачи и текста исключения. |
| `test_invalid_python_is_permanent_and_never_retried` | 2 | Сломанный синтаксис и `return` вне функции дают `invalid_code` после одной попытки. |
| `test_restart_on_either_side_of_result_commit_preserves_attempts` | 3 | Остановка до записи даёт новую попытку с тем же `job_id`, после записи сохраняется прежний отчёт, при исчерпанном лимите задание получает `failed`. |
| `test_result_write_retry_is_idempotent_after_rollback_or_lost_ack` | 2 | Ошибка перед `COMMIT` и потеря подтверждения после него приводят к повтору записи с тем же `report_id`. В базе остаётся один отчёт. |
| `test_liveness_stays_ok_when_postgres_is_unavailable` | 1 | При недоступной базе `/live` возвращает `200`, а `/ready` и постановка анализа - `503`. |

Чтобы увидеть эти девять проверок по отдельности, запусти PostgreSQL, задай
`SCHOOL_LAB_DATABASE_URL` по инструкции выше и выполни:

```bash
SCHOOL_LAB_TEST_DATABASE_URL="$SCHOOL_LAB_DATABASE_URL" python -m pytest -v tests/test_postgres_http.py \
  -k 'exhausts_retries or permanent or either_side or result_write_retry or liveness'
```

Тест недоступности PostgreSQL использует заведомо отсутствующий сокет и проходит
без рабочей базы. Остальные восемь проверок требуют PostgreSQL.

### ЛР 4. Проверки этапа Б

| Тест | Ожидаемый результат |
|---|---|
| `test_teacher_history_persists_and_student_sees_public_feedback` | После анализа история пуста. Два преподавательских решения сохраняются после перезапуска, студент видит обратную связь, исходный отчёт сохраняется. |
| `test_decision_requires_teacher_access_and_violation_rationale` | Чужие пользователи не читают историю и не записывают решения. Пустое обоснование нарушения и подмена ID преподавателя получают `422`. |
| `tests/test_decisions.py` | Три варианта пустого обоснования отклоняются. Токены ролей и параметры базы читаются из окружения. |

## Отчёты

- [ЛР 1 «Приём работ и расширяемые анализаторы»](REPORT.md)
- [ЛР 2 «Анализ сходства и оценка качества»](REPORT_LAB2.md)
- [ЛР 3 «Конкурентная обработка и состояние системы»](REPORT_LAB3.md)
- [ЛР 4 «Надёжность интеллектуального сервиса и релиз»](REPORT_LAB4.md)
