"""Configuration: env var reads, model mapping, multi-backend globals,
backend model polling, YAML parser, SSL context, utility functions.

This is the heaviest module (root of the dependency DAG).
"""

import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

import yaml

from . import (
    env_validate,  # строгий разбор bool/int env (лист DAG, v0.9.6)
    probe_json,  # JSON-дампы опроса моделей в var/ (лист DAG)
)

# ==================== НАСТРОЙКИ ====================
PROXY_PORT = env_validate.parse_int(os.environ.get("ADAPTER_PROXY_PORT", "9999"), 9999)
# Адрес (host), на котором слушает HTTP-эндпоинт адаптера. Пусто / не задано —
# дефолт 127.0.0.1 (localhost). "0.0.0.0" — слушать на всех интерфейсах
# (доступ из сети). Идиом `or "127.0.0.1"`, а не get(name, default): пустая
# env-переменная в bind-кортеже socketserver означала бы INADDR_ANY (все
# интерфейсы) — с `or` и незаданная, и пустая дают безопасный localhost.
ADAPTER_ENDPOINT_HOST = os.environ.get("ADAPTER_ENDPOINT_HOST", "") or "127.0.0.1"
# Мастер-выключатель ФАЙЛОВОЙ записи debug/trace-логов и *.parts дампов:
#   ADAPTER_DEBUG_ENABLE=1 — файлы пишутся в ADAPTER_DATA_ROOT/log;
#   0 (по умолчанию) — на диск ничего не пишется (консольные debug-блоки
#   при этом БЕЗУСЛОВНЫ — печатаются всегда, независимо от этого флага).
ADAPTER_DEBUG = env_validate.parse_bool(os.environ.get("ADAPTER_DEBUG_ENABLE", "0"))
# Корень ДАННЫХ адаптера (v0.9.9, переименован из ADAPTER_DEBUG_LOGPATH): здесь
# живёт корень веб-интерфейса (WEBUI), а всё содержимое разложено по двум
# подпапкам (см. log_dir/var_dir ниже). ВСЕГДА непуст: пусто / не задано →
# дефолт ~/.ba — та же домашняя папка, что у --root (v0.9.13): `--root` и
# ADAPTER_DATA_ROOT совпадают, конфиги (adapter.yaml/tariffs.yaml) и данные
# (log/ + var/) лежат в одной папке. Корень создаётся на старте адаптера;
# лог-ФАЙЛЫ в log/ пишутся только при ADAPTER_DEBUG_ENABLE=1 (см.
# ADAPTER_DEBUG выше). Режим «один файл» удалён — путь всегда директория.
ADAPTER_DATA_ROOT = os.environ.get("ADAPTER_DATA_ROOT", "") or os.path.expanduser("~/.ba")


def log_dir() -> str:
    """``ADAPTER_DATA_ROOT/log`` — логи, трейсы, ``*.parts``, ``.err``.

    Живое чтение модульного глобала (не снимок): тесты и смена точки хранения
    должны видеть актуальный путь. Директория создаётся на старте
    (backend-adapter.py), запись в неё — по гейту ADAPTER_DEBUG_ENABLE
    (см. session_log).
    """
    return os.path.join(ADAPTER_DATA_ROOT, "log")


def var_dir() -> str:
    """``ADAPTER_DATA_ROOT/var`` — состояние: PID, ``model-usage.yaml``,
    ``state.yaml``, ``<бэкенд>.models.json``.

    Живое чтение модульного глобала (см. log_dir). Директория создаётся на
    старте (backend-adapter.py).
    """
    return os.path.join(ADAPTER_DATA_ROOT, "var")


# Жёсткое переименование ADAPTER_DEBUG_LOGPATH → ADAPTER_DATA_ROOT (v0.9.9):
# старое имя больше НЕ читается (fallback нет — иначе раскладка данных
# разъезжалась бы между двумя корнями). Если оператор задал только старое имя,
# печатаем одну подсказку и стартуем на дефолте: молчаливое игнорирование
# выглядело бы как «данные пропали».
if (
    os.environ.get("ADAPTER_DEBUG_LOGPATH", "").strip()
    and not os.environ.get("ADAPTER_DATA_ROOT", "").strip()
):
    print(
        "[WARN] ADAPTER_DEBUG_LOGPATH больше не читается (v0.9.9) — переменная "
        "переименована в ADAPTER_DATA_ROOT (внутри появились подпапки log/ и "
        "var/). Старое значение игнорируется, используется дефолт "
        f"{ADAPTER_DATA_ROOT!r}. Перенесите настройку в ADAPTER_DATA_ROOT."
    )


# Имя файла перманентного состояния runtime-пула (v0.9.6, state_store.py):
# только ИМЯ, путь — os.path.join(ADAPTER_DATA_ROOT/var, ADAPTER_STATE) (папка
# состояния рядом с PID-файлом и model-usage.yaml). Хранит значения
# RUNTIME_CONFIG_POOL, изменённые через /config: применяется на старте ПОВЕРХ
# env и перезаписывается при каждом изменении пула. Пер-сессионные настройки
# сюда не попадают (см. state_store).
ADAPTER_STATE = os.environ.get("ADAPTER_STATE", "state.yaml")
ADAPTER_DETACH = env_validate.parse_bool(os.environ.get("ADAPTER_DETACH_ENABLE", "0"))
ADAPTER_TIMEOUT = env_validate.parse_int(os.environ.get("ADAPTER_TIMEOUT", "300"), 300)
ADAPTER_RETRY = env_validate.parse_int(os.environ.get("ADAPTER_RETRY_COUNT", "3"), 3)
# Адаптивный ретрай при `reasoning_budget_exhausted` (v0.9.9): reasoning-модель
# тратит весь `max_tokens` на внутренние рассуждения и бэкенд отвечает HTTP 502
# с рецептом «Увеличить max_tokens». На эту КОНКРЕТНУЮ ошибку адаптер поднимает
# `max_tokens` и немедленно повторяет запрос (без sleep: тело изменилось, а не
# сеть подвела). Механизм включается ТОЛЬКО на этот тип ошибки и не добавляет
# бэкофф-паузы; сам повтор идёт в общем цикле попыток, поэтому расходует слот
# ADAPTER_RETRY_COUNT — общее число HTTP-запросов к бэкенду остаётся ≤ него
# (при ADAPTER_RETRY_COUNT=1 подъём уже не отправить). Сколько именно из этих
# попыток могут поднимать бюджет, ограничивает СВОЙ счётчик
# ADAPTER_REASONING_RETRY (0 выключает механизм целиком).
# ADAPTER_REASONING_MIN_TOKENS — нижняя граница подъёма (пол);
# см. docs/environment.md §2.
ADAPTER_REASONING_MIN_TOKENS = env_validate.parse_int(
    os.environ.get("ADAPTER_REASONING_MIN_TOKENS", "8192"), 8192
)
ADAPTER_REASONING_RETRY = env_validate.parse_int(os.environ.get("ADAPTER_REASONING_RETRY", "2"), 2)
# Лимит консольного debug-вывода (v0.8.6-реформа): консоль — единственный
# ВСЕГДА-включённый канал, поэтому любая строка обрезается до N символов
# (0 = без обрезки). Файловый канал (session-*.log при ADAPTER_DEBUG_ENABLE=1)
# лимит НЕ уважает — туда пишутся полные части (см. trim_limit() и logger.py).
# v0.9.13: ADAPTER_DEBUG_TRIM → ADAPTER_LOG_TRIM, дефолт 3000 → 1000 (старое
# имя больше не читается — см. [WARN] ниже).
ADAPTER_LOG_TRIM = env_validate.parse_int(os.environ.get("ADAPTER_LOG_TRIM", "1000"), 1000)
ADAPTER_TRACE_REASONING_MAX_CHARS = env_validate.parse_int(
    os.environ.get("ADAPTER_TRACE_REASONING_MAX_CHARS", "0"), 0
)
ADAPTER_TRACE_TOOL_FIELD_MAX_CHARS = env_validate.parse_int(
    os.environ.get("ADAPTER_TRACE_TOOL_FIELD_MAX_CHARS", "0"), 0
)


ADAPTER_STRICT_MODELS = env_validate.parse_bool(os.environ.get("ADAPTER_STRICT_MODELS", "1"), True)


def trim_limit() -> int:
    """Живой лимит обрезки консольного debug-вывода (0 = без обрезки).

    Читает модульный глобал ADAPTER_LOG_TRIM на каждый вызов — тот входит
    в RUNTIME_CONFIG_POOL и может быть изменён через /config без перезапуска
    (см. комментарий над RUNTIME_CONFIG_POOL: live-доступ `config.X`, не
    `from .config import X` — иначе снимок на импорте).
    """
    return ADAPTER_LOG_TRIM


# Жёсткое удаление ADAPTER_DEBUG_PARTS (v0.9.10): второй флаг объёма записи
# (per-session дампы частей протокола, *.parts) снят — части собираются ВМЕСТЕ
# с логами по одному ADAPTER_DEBUG_ENABLE. Старое имя больше не читается:
# задано → одна подсказка и старт, а не молчаливое «стало писаться больше/
# меньше». Ключ ADAPTER_DEBUG_PARTS в state.yaml игнорируется state_store как
# неизвестный и исчезает при ближайшей перезаписи файла.
if os.environ.get("ADAPTER_DEBUG_PARTS", "").strip():
    print(
        "[WARN] ADAPTER_DEBUG_PARTS больше не читается (v0.9.10) — второй флаг "
        "объёма записи снят: части протокола (*.parts) собираются вместе с "
        "логами по одному ADAPTER_DEBUG_ENABLE. Старое значение игнорируется; "
        "уберите переменную (переключатель — ADAPTER_DEBUG_ENABLE / /config)."
    )

# Переименование ADAPTER_DEBUG_TRIM → ADAPTER_LOG_TRIM (v0.9.13): лимит
# обрезки консольного вывода больше не привязан к семейству ADAPTER_DEBUG_*
# (обрезается всегда-включённая консоль, а не отладочный канал) и мягче —
# дефолт 1000 символов вместо 3000. Старое имя больше не читается: задано →
# одна подсказка и старт на новом дефолте, а не молчаливая смена предела.
# Ключ ADAPTER_DEBUG_TRIM в state.yaml игнорируется state_store как
# неизвестный и исчезает при ближайшей перезаписи файла.
if os.environ.get("ADAPTER_DEBUG_TRIM", "").strip():
    print(
        "[WARN] ADAPTER_DEBUG_TRIM больше не читается (v0.9.13) — переменная "
        "переименована в ADAPTER_LOG_TRIM (дефолт 1000). Старое значение "
        "игнорируется; перенесите настройку в ADAPTER_LOG_TRIM "
        "(переключатель — /config)."
    )

# ==================== RUNTIME-ПЕРЕКЛЮЧАЕМЫЙ ПУЛ (см. /config эндпойнт) ====================
# Подмножество переменных выше, которые можно менять НЕ ПЕРЕЗАПУСКАЯ адаптер —
# через HTTP API /config (webui_config_api.py), эндпойнт общего WEBUI-сервера
# (WEBUI поднимается всегда — см. backend-adapter.py).
# Идея: включать накопление логов/трейсов/*.parts-дампов на время диагностики
# конкретной проблемы и выключать обратно, без остановки самого прокси.
#
# Пул управляет только тем, что БЕЗОПАСНО менять на лету: объём записи на
# диск (логи/трейсы/дампы) и поведение НОВЫХ запросов (рубильники стриминга,
# строгая валидация моделей, санитайзер логов). Принцип отбора — значение
# применяется на следующем же вызове/запросе и не рвёт активные соединения.
# Сеть/бэкенды/порты/адреса/точка хранения сюда не входят — их
# runtime-переключение требует пересоздания слушателей, повторной
# инициализации бэкендов или смены раскладки файлов посреди сессии
# (подробный разбор — в docs/environment.md, «Runtime-пул»).
#
# ВАЖНО для того, кто ЧИТАЕТ эти переменные в других модулях: все места
# использования (server.py, streaming.py, convert.py, tracer.py, logger.py)
# переведены на "живое" чтение через `config.ADAPTER_X`, а НЕ через
# `from .config import ADAPTER_X` на уровне модуля — второе сделало бы
# разовый снимок при импорте, и set_runtime_config() ниже не имел бы эффекта
# нигде, кроме этого файла. Если добавляете сюда новую переменную — проверьте
# ВСЕ её точки чтения на этот же паттерн. Исключение — ADAPTER_MODELS_MAPPING:
# его читает не сам server.py, а словарь _MAP, который server.py импортирует
# ПО ССЫЛКЕ; поэтому set_runtime_config мутирует _MAP на месте (см. ниже),
# а не переприсваивает словарь.
#
# ПРИМЕЧАНИЕ: ADAPTER_DATA_ROOT сюда сознательно НЕ входит — это точка
# хранения (корень WEBUI и лог-директория), а не «переключатель объёма»:
# смена пути на лету потребовала бы пересоздания корня веб-сервера и
# раскладки файлов посреди сессии — за рамками задачи. (Файловая запись
# переключается пулом через ADAPTER_DEBUG: заданный корень данных всегда непуст,
# поэтому 1 через /config сразу начнёт писать в него.)
RUNTIME_CONFIG_POOL = (
    "ADAPTER_DEBUG",
    "ADAPTER_LOG_TRIM",
    "ADAPTER_SENSITIVE_LOGGING_ENABLE",
    "ADAPTER_STREAMING_ENABLE",
    "ADAPTER_STREAM_INCLUDE_USAGE",
    "ADAPTER_STRICT_MODELS",
    "ADAPTER_TRACE_REASONING_MAX_CHARS",
    "ADAPTER_TRACE_TOOL_FIELD_MAX_CHARS",
    # TARGET-маршрутизация входов (v0.9.1): целевой формат/режим каждого из
    # трёх входных эндпоинтов. Значение применяется на следующем же запросе
    # (routing.target_for_input читает config.ADAPTER_*_TARGET на каждый
    # вызов) и влияет только на НОВЫЕ запросы, не рвя активные соединения —
    # потому входит в пул, хотя меняет «топологию восприятия» входов (см.
    # блок «РОУТИНГ ВХОДНЫХ ЭНДПОИНТОВ» ниже: там же объявления из env).
    "ADAPTER_MESSAGES_TARGET",
    "ADAPTER_COMPLETIONS_TARGET",
    "ADAPTER_RESPONSES_TARGET",
    # Маппинг моделей agent→backend (v0.9.3): строка формата
    # ``agent:backend,agent2:backend2``. Меняется на лету через /config —
    # set_runtime_config мутирует config._MAP НА МЕСТЕ (server.py держит
    # ссылку на словарь через `from .config import _MAP`), поэтому следующий
    # же запрос резолвит модель по новому маппингу без перезапуска.
    "ADAPTER_MODELS_MAPPING",
)

# Допустимые значения TARGET-переменных (конкретный формат-цель
# messages|completions|responses → прямое преобразование, passthrough →
# дословная передача без преобразования, none → вход выключен).
# Единый источник: объявления выше и _parse_target читают этот кортеж,
# routing.decide валидирует значение assert-ом по нему (routing.py),
# WEBUI /config рендерит выпадающий список из него.
TARGET_ALLOWED_VALUES = ("messages", "completions", "responses", "passthrough", "none")

# Пул настроек, которые можно переопределить ДЛЯ ОТДЕЛЬНОЙ СЕССИИ (v0.9.5,
# session_settings.py): дефолт каждого — соответствующая общая настройка
# приложения (config.X), а переопределение живёт в памяти процесса и
# адресуется session_id. Логгирование — объём записи на диск для трафика
# этой сессии; роутинг — три TARGET-переменные входов (см. §«РОУТИНГ
# ВХОДНЫХ ЭНДПОИНТОВ» ниже: те же имена и тот же домен, что в
# RUNTIME_CONFIG_POOL). Точка хранения/порты/лимиты в пул не входят — они
# не «объём на сессию».
SESSION_CONFIG_POOL = (
    "ADAPTER_DEBUG",
    "ADAPTER_MESSAGES_TARGET",
    "ADAPTER_COMPLETIONS_TARGET",
    "ADAPTER_RESPONSES_TARGET",
)

# Типы пер-сессионных переопределений (валидация в session_settings).
# TARGET-поля — тот же enum-домен, что у глобальной настройки
# (TARGET_ALLOWED_VALUES): состояния «inherit» у них больше нет (v0.9.9) —
# «не задано» и есть живое наследование общей настройки.
_SESSION_CONFIG_TYPES = {
    "ADAPTER_DEBUG": bool,
    "ADAPTER_MESSAGES_TARGET": ("enum", TARGET_ALLOWED_VALUES),
    "ADAPTER_COMPLETIONS_TARGET": ("enum", TARGET_ALLOWED_VALUES),
    "ADAPTER_RESPONSES_TARGET": ("enum", TARGET_ALLOWED_VALUES),
}

# Типы для валидации входа /config (POST): bool, int или enum-домен — кортеж
# (str, допустимые_значения) для строковых полей с фиксированным набором
# значений (в пуле это три TARGET-переменные). Остальное отклоняем.
_RUNTIME_CONFIG_TYPES = {
    "ADAPTER_DEBUG": bool,
    "ADAPTER_LOG_TRIM": int,
    "ADAPTER_SENSITIVE_LOGGING_ENABLE": bool,
    "ADAPTER_STREAMING_ENABLE": bool,
    "ADAPTER_STREAM_INCLUDE_USAGE": bool,
    "ADAPTER_STRICT_MODELS": bool,
    "ADAPTER_TRACE_REASONING_MAX_CHARS": int,
    "ADAPTER_TRACE_TOOL_FIELD_MAX_CHARS": int,
    "ADAPTER_MESSAGES_TARGET": ("enum", TARGET_ALLOWED_VALUES),
    "ADAPTER_COMPLETIONS_TARGET": ("enum", TARGET_ALLOWED_VALUES),
    "ADAPTER_RESPONSES_TARGET": ("enum", TARGET_ALLOWED_VALUES),
    # Строка маппинга моделей — свободный текст (домен не фиксирован;
    # синтаксис разбирает _parse_models_mapping, лояльный как у env).
    "ADAPTER_MODELS_MAPPING": str,
}


def accepts_value(expected, value) -> bool:
    """Соответствует ли ``value`` объявленному типу пула.

    ``expected`` — значение из ``_RUNTIME_CONFIG_TYPES`` (или домена
    пер-сессионных переопределений, см. session_settings): ``bool``, ``int``,
    ``str`` либо ``("enum", допустимые_значения)``. bool — подкласс int в
    Python, поэтому для int-поля он отклоняется ЯВНО: иначе int-настройка
    молча приняла бы True/False как 1/0. Общий валидатор: set_runtime_config
    (общий пул) и session_settings (переопределения сессии) проверяют значения
    одним правилом — домены у пулов разные, а правило одно."""
    if expected is bool:
        return isinstance(value, bool)
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is str:
        return isinstance(value, str)
    if isinstance(expected, tuple) and expected[0] == "enum":
        return isinstance(value, str) and value in expected[1]
    return False


def get_runtime_config() -> dict:
    """Текущие значения runtime-переключаемого пула — для GET /config."""
    return {name: globals()[name] for name in RUNTIME_CONFIG_POOL}


# Колбеки, вызываемые ПОСЛЕ применения set_runtime_config (v0.9.6): канал
# уведомления о смене пула, чтобы персистентность (state_store) не была
# вплетена в корень DAG. config.py НЕ импортирует state_store — наоборот,
# state_store при старте регистрирует здесь свою функцию записи
# (config.set_on_change(state_store.save-обёртка)); цикл импорта невозможен.
# Список — под _ON_CHANGE_LOCK: регистрация идёт со старта, вызовы — из
# потоков WEBUI.
_ON_CHANGE: list = []
_ON_CHANGE_LOCK = threading.Lock()


def set_on_change(callback) -> None:
    """Зарегистрировать колбек, вызываемый после успешного применения пула.

    Колбек получает снимок ``get_runtime_config()``. Регистрируется один раз
    на старте (state_store.apply_on_startup). Повторная регистрация того же
    объекта игнорируется (идемпотентность на случай переинициализации).
    """
    with _ON_CHANGE_LOCK:
        if callback not in _ON_CHANGE:
            _ON_CHANGE.append(callback)


def set_runtime_config(**kwargs) -> dict:
    """Меняет подмножество RUNTIME_CONFIG_POOL — для POST /config.

    Тот же приём, что уже применяется в этом файле для _AVAILABLE_MODELS/
    _MODEL_TO_BACKEND (см. refresh_models() ниже) — переприсваивание
    модульных глобалов через `global`. Для _AVAILABLE_MODELS/_MODEL_TO_BACKEND
    там используется МУТАЦИЯ НА МЕСТЕ (.clear()+.update()), т.к. это словари
    и их импортируют по ссылке в других модулях; здесь же пул — bool/int/
    str-скаляры, которые в Python в принципе нельзя мутировать на месте,
    поэтому единственный рабочий вариант — переприсваивание через `global`
    ЗДЕСЬ, в сочетании с тем, что все читатели переведены на live-доступ
    `config.X` (см. комментарий над RUNTIME_CONFIG_POOL).

    Неизвестные ключи и ключи вне пула ИГНОРИРУЮТСЯ МОЛЧА (не 400 — иначе
    один опечатанный лишний ключ в теле запроса откатил бы все остальные
    валидные изменения; вызывающий (webui_config_api.py) сверяет ответ с тем,
    что послал, и сам решает, как об этом сообщить). Значение неверного типа
    для известного ключа — тоже игнорируется (не применяется), остальные
    ключи всё равно применяются. Возвращает get_runtime_config() ПОСЛЕ
    применения — вызывающий видит, что реально изменилось.

    Если применён ХОТЯ БЫ один ключ — вызываются колбеки из _ON_CHANGE
    (v0.9.6, set_on_change): так state_store персистит новое состояние на
    диск, оставаясь в стороне от корня DAG.
    """
    global ADAPTER_DEBUG, ADAPTER_LOG_TRIM
    global ADAPTER_SENSITIVE_LOGGING_ENABLE, ADAPTER_STREAMING_ENABLE
    global ADAPTER_STREAM_INCLUDE_USAGE, ADAPTER_STRICT_MODELS
    global ADAPTER_TRACE_REASONING_MAX_CHARS, ADAPTER_TRACE_TOOL_FIELD_MAX_CHARS
    global ADAPTER_MESSAGES_TARGET, ADAPTER_COMPLETIONS_TARGET, ADAPTER_RESPONSES_TARGET
    global ADAPTER_MODELS_MAPPING

    changed = False
    for name, value in kwargs.items():
        if name not in RUNTIME_CONFIG_POOL:
            continue
        expected = _RUNTIME_CONFIG_TYPES[name]
        # Тип/домен — общим валидатором (bool/int/str/enum; bool не проходит
        # в int-поле). Несоответствие — ключ игнорируется, остальные — нет.
        if not accepts_value(expected, value):
            continue
        globals()[name] = value
        changed = True
        # Маппинг моделей — особый случай: server.py держит ССЫЛКУ на словарь
        # _MAP (`from .config import _MAP`), поэтому переприсваивание
        # ADAPTER_MODELS_MAPPING в одиночку не обновило бы живой резолвер.
        # Мутируем _MAP НА МЕСТЕ (clear+update), как _AVAILABLE_MODELS/
        # _MODEL_TO_BACKEND в _init_multi_backends — новый маппинг виден
        # следующему же запросу.
        if name == "ADAPTER_MODELS_MAPPING":
            _MAP.clear()
            _MAP.update(_parse_models_mapping(value))

    if changed:
        with _ON_CHANGE_LOCK:
            callbacks = list(_ON_CHANGE)
        snapshot = get_runtime_config()
        for cb in callbacks:
            cb(snapshot)

    return get_runtime_config()


# ===================================================

# Веб-интерфейс — общий статус адаптера + просмотр сессий. Поднимается
# ВСЕГДА (флага отключения нет): статус-страница "/" (версия, режим,
# LLM-эндпоинты, таблица «Models in use») + health-эндпоинты (/healthz,
# /live, /ready) + /session (просмотр *.parts сессий; при ADAPTER_DEBUG_ENABLE=0
# логов нет — вкладки сессий пусты) + /config (runtime-пул). Корень —
# директория ADAPTER_DATA_ROOT (см. выше; дефолт ~/.ba) — в var/
# лежит model-usage.yaml. Порт — ADAPTER_WEBUI_PORT; адрес — ADAPTER_WEBUI_HOST
# (пусто/не задано → дефолт 127.0.0.1, только локально).
ADAPTER_WEBUI_PORT = env_validate.parse_int(os.environ.get("ADAPTER_WEBUI_PORT", "8765"), 8765)
# Адрес, на котором слушает веб-интерфейс; дефолт 127.0.0.1 (только
# локально). "0.0.0.0" — доступ из сети (внимание: содержимое сессий —
# git log, файлы, reasoning — не должно случайно утечь).
ADAPTER_WEBUI_HOST = os.environ.get("ADAPTER_WEBUI_HOST", "") or "127.0.0.1"
# Prometheus-экспортёр — отдельный лёгкий слушатель метрик (см.
# prometheus_exporter.py): включается вместе с WEBUI по умолчанию
# (ADAPTER_EXPORTER_ENABLE=1), адрес — тот же ADAPTER_WEBUI_HOST, порт —
# ADAPTER_EXPORTER_PORT. /metrics — text exposition 0.0.4 без библиотек.
ADAPTER_EXPORTER_ENABLE = env_validate.parse_bool(
    os.environ.get("ADAPTER_EXPORTER_ENABLE", "1"), True
)
ADAPTER_EXPORTER_PORT = env_validate.parse_int(
    os.environ.get("ADAPTER_EXPORTER_PORT", "9100"), 9100
)
# Отключение санитайзера: при 1 — _d(), _dr() и _trace() записывают строки
# без вызова redact(), логируются полные токены, заголовки, ключи.
# По умолчанию false — санитайзер активен, секреты маскируются.
ADAPTER_SENSITIVE_LOGGING_ENABLE = env_validate.parse_bool(
    os.environ.get("ADAPTER_SENSITIVE_LOGGING_ENABLE", "0")
)
# Управляющий флаг для двух режимов работы адаптера:
#   1 (по умолчанию) — "потоковый" режим: если клиент (Claude Code) просит
#     stream=true, адаптер честно пробрасывает это бэкенду и стримит SSE
#     построчно (см. stream_openai_to_anthropic) — это и есть исправление
#     первопричины BrokenPipeError, разобранное выше.
#   0/false/no — "совместимый" режим: полный откат к старому поведению —
#     адаптер ВСЕГДА шлёт бэкенду stream=False и ждёт ответ целиком,
#     независимо от того, что просил клиент. Оставлено как аварийный
#     рубильник — например, если конкретный backend плохо/нестандартно
#     стримит SSE и надёжнее временно вернуться к нестриминговому пути,
#     не откатывая сам файл адаптера.
ADAPTER_STREAMING_ENABLE = env_validate.parse_bool(
    os.environ.get("ADAPTER_STREAMING_ENABLE", "1"), True
)
# БАГ 2026-08-27: в потоковом режиме адаптер НЕ просил backend прислать
# usage в SSE (OpenAI-совместимый стриминг отдаёт usage только при явном
# stream_options.include_usage=true) — из-за этого клиент (Claude Code)
# всю сессию видел input_tokens=0 и не мог корректно оценивать заполнение
# контекстного окна (см. stream_openai_to_anthropic и message_delta ниже).
# Флаг-рубильник на случай backend'а, который не понимает stream_options
# и падает на неизвестном поле (такое встречается у части OpenAI-совместимых
# серверов старых версий) — тогда можно откатиться, не трогая сам файл.
ADAPTER_STREAM_INCLUDE_USAGE = env_validate.parse_bool(
    os.environ.get("ADAPTER_STREAM_INCLUDE_USAGE", "1"), True
)
# ===================================================

# ==================== МАППИНГ МОДЕЛЕЙ (agent -> backend) ====================
# Строка формата ``agent_model:backend_model,agent2:backend2``. Входит в
# RUNTIME_CONFIG_POOL (v0.9.3): правится на лету через /config — при
# применении set_runtime_config перестраивает словарь _MAP НА МЕСТЕ
# (см. ниже), поэтому server.py (`from .config import _MAP`) видит новый
# маппинг без перезапуска адаптера.
ADAPTER_MODELS_MAPPING = os.environ.get("ADAPTER_MODELS_MAPPING", "")
# ===================================================

# ==================== BACKEND CONFIG ====================
ADAPTER_BACKEND_CONFIG = os.environ.get("ADAPTER_BACKEND_CONFIG", "")
# Таблица использованных моделей (см. backend_adapter/model_usage.py): учёт
# клиентских моделей, прошедших strict-проверку (имя из BODY, до маппинга).
# Таблица персистентна: сохраняется в YAML-файл model-usage.yaml в корне
# WEBUI (см. ADAPTER_MODEL_USAGE_SAVE_INTERVAL ниже) и загружается при
# старте; в RUNTIME_CONFIG_POOL не входит.
ADAPTER_MODEL_USAGE_ENABLE = env_validate.parse_bool(
    os.environ.get("ADAPTER_MODEL_USAGE_ENABLE", "1"), True
)

# ==================== РОУТИНГ ВХОДНЫХ ЭНДПОИНТОВ (TARGET) ====================
# Три env-переменные — по одной на каждый входной POST-эндпоинт адаптера
# (префикс имени переменной = входной эндпоинт): ADAPTER_MESSAGES_TARGET
# управляет приёмом на /v1/messages, ADAPTER_COMPLETIONS_TARGET — на
# /v1/chat/completions, ADAPTER_RESPONSES_TARGET — на /v1/responses.
# Значение задаёт, ЧТО делать с запросом на этом входе:
#   messages|completions|responses — конкретный формат-цель: ПРЯМОЕ
#       преобразование запроса входа в указанный формат (реестр
#       routing.IMPLEMENTED_CONVERSIONS; сейчас messages→completions,
#       messages→messages — сортировка system в начало, responses→responses,
#       responses→completions и completions→completions — дословная
#       передача E→E). Нереализованная
#       пара даёт ошибку агенту (400 «conversion … is not implemented»);
#   passthrough — передать на соответствующий входу эндпойнт бэкенда БЕЗ
#       преобразования: тело и SSE уходят дословно (E→E);
#   none — входной эндпоинт выключен (404).
# Zero-config дефолты описывают текущие возможности конвертера: все три
# входа принимаются и ведут к chat completions — MESSAGES=completions
# (конвертация messages→completions), COMPLETIONS=completions (копирование
# E→E), RESPONSES=completions (конвертация responses→completions).
# Входят в RUNTIME_CONFIG_POOL (см. выше): значение меняется на лету через
# /config (routing.target_for_input читает config.ADAPTER_*_TARGET на каждый
# запрос) и влияет только на НОВЫЕ запросы, не рвя активные соединения.
# Допустимый набор значений — единая константа TARGET_ALLOWED_VALUES в блоке
# пула (тип ("enum", …) в _RUNTIME_CONFIG_TYPES). Невалидное/пустое значение
# env при импорте НЕ роняет старт: консольный [WARN] + трактовка как 'none'
# (безопасное выключение входа). Это же покрывает значение 'auto' прежних
# версий (удалено в v0.9.4): [WARN] + 'none'.


def _parse_target(value: str, var_name: str) -> str:
    """Нормализация значения TARGET-переменной (нижний регистр, strip).

    Невалидное/пустое значение не роняет старт (это рубильник поведения,
    а не жёсткое требование как ADAPTER_BACKEND_CONFIG): печатается
    консольный [WARN], значение трактуется как 'none' — вход выключен
    (безопасный дефолт). Значение 'auto' прежних версий попадает сюда же."""
    raw = (value or "").strip().lower()
    if raw in TARGET_ALLOWED_VALUES:
        return raw
    if value and value.strip():
        print(
            f"[WARN] {var_name}: invalid value {value!r} (expected "
            f"messages|completions|responses|passthrough|none) — treating as 'none'"
        )
    return "none"


# Объявления из env (импорт): значения попадают в модульные глобалы, которые
# входят в RUNTIME_CONFIG_POOL и могут быть переприсвоены на лету через /config
# (set_runtime_config). Дефолты — zero-config поведение (см. комментарий выше).
ADAPTER_MESSAGES_TARGET = _parse_target(
    os.environ.get("ADAPTER_MESSAGES_TARGET", "completions"), "ADAPTER_MESSAGES_TARGET"
)
ADAPTER_COMPLETIONS_TARGET = _parse_target(
    os.environ.get("ADAPTER_COMPLETIONS_TARGET", "completions"), "ADAPTER_COMPLETIONS_TARGET"
)
ADAPTER_RESPONSES_TARGET = _parse_target(
    os.environ.get("ADAPTER_RESPONSES_TARGET", "completions"), "ADAPTER_RESPONSES_TARGET"
)

# Период персистентного сохранения таблицы использованных моделей в YAML
# (сек). «Грязная» таблица сохраняется не чаще раза в
# ADAPTER_MODEL_USAGE_SAVE_INTERVAL; создание новой строки модели, сброс
# строки и завершение работы адаптера сохраняют сразу (flush_table).
# Дефолт 300 — приемлемая потеря хвоста ≤ 300 с (5 мин) при жёстком kill;
# при штатном завершении таблица сохраняется всегда.
ADAPTER_MODEL_USAGE_SAVE_INTERVAL = env_validate.parse_int(
    os.environ.get("ADAPTER_MODEL_USAGE_SAVE_INTERVAL", "300"), 300
)

# Тихий период фоновой отрисовки артефактов сессии (v0.9.10), секунды.
# Артефакты (artifact_refresh.py) собираются вместе с логами и частями, но
# рендер дерева (PlantUML/Graphviz — внешние процессы с таймаутом 60 с каждый)
# никогда не должен ждать запрос прокси: после последней записи части
# выдерживается эта пауза, и только затем фоновый демон-поток пересобирает
# дерево (инкрементально, от чекпойнта). Меньше — дерево свежее, но чаще
# внешние рендеры; больше — реже нагрузка. В runtime-пул (/config) не входит:
# смена — с рестартом, как у прочих лимитов.
ADAPTER_ARTIFACT_DEBOUNCE = env_validate.parse_int(
    os.environ.get("ADAPTER_ARTIFACT_DEBOUNCE", "20"), 20
)

# Глубина таблицы активных сессий агентов на странице WEBUI "/sessions"
# (v0.9.5; v0.9.2 — секция «Sessions» статус-страницы): сколько последних
# СТРОК держать в памяти. Строка —
# кортеж (session, agent, model, backend, route), поэтому одна сессия может
# занимать несколько строк (смена модели/обработчика); лимит считает строки,
# а не сессии. Таблица НЕ персистится — при каждом запуске адаптера пуста.
# Значение — живой лимит: читается session_registry._limit() при каждой
# регистрации обращения; 0 — таблица отключена (ничего не хранится). В
# runtime-пул (/config) не входит — смена требует перезапуска, как у прочих
# лимитов.
ADAPTER_SESSIONS_TABLE = env_validate.parse_int(os.environ.get("ADAPTER_SESSIONS_TABLE", "10"), 10)

# ADAPTER_SESSION_HEADER — список имён HTTP-заголовков (через запятую), из
# которых адаптер берёт идентификатор сессии агента. Побеждает ПЕРВЫЙ непустой
# из списка; если ни одного — сессия протоколируется как «unknown». Имена
# сверяются без учёта регистра (штатное поведение email.message.Message).
# Зачем список: разные агенты называют заголовок по-разному. [CC] CLI шлёт
# X-Claude-Code-Session-Id; QwenCode id по умолчанию не шлёт вовсе и
# настраивается через customHeaders — имя выбирает пользователь, штатно
# указывают то же X-Claude-Code-Session-Id, второй кандидат (x-opencode-session)
# — для клиентов с отдельным именем (см. docs/environment.md, раздел
# «Настройка агента (QwenCode)»). Пустое значение переменной трактуется как
# дефолт. В runtime-пул (/config) не входит — смена требует перезапуска.
#
# Синтаксис элемента списка: «Имя-заголовка» — плоский заголовок (как раньше),
# либо «Имя-заголовка:ключ» — значение разбирается как JSON-объект и берётся
# строковое поле «ключ» верхнего уровня (Codex CLI шлёт id внутри
# x-codex-turn-metadata как {"session_id": "...", ...}). Битый JSON, отсутствие
# ключа или нестроковое значение — кандидат молча пропускается. Двоеточие в
# имени HTTP-заголовка невозможно, поэтому старые значения без «:» трактуются
# ровно как прежде. x-client-request-id — пример opt-in: Codex дублирует в нём
# тот же uuid, но имя generic (у части клиентов это per-request id), поэтому в
# дефолт не входит.
_DEFAULT_SESSION_HEADERS = (
    "X-Claude-Code-Session-Id,x-opencode-session,x-codex-turn-metadata:session_id"
)
ADAPTER_SESSION_HEADER = (
    os.environ.get("ADAPTER_SESSION_HEADER", "").strip() or _DEFAULT_SESSION_HEADERS
)

# ADAPTER_MODELS_TARIFFS — путь к YAML-файлу с тарифами моделей (для колонки
# Cost таблицы «Models in use» на статус-странице WEBUI). Формат (запятая —
# десятичный разделитель цен):
#   tariffs:
#     - name: model-name        # имя клиентской модели (как в BODY запроса)
#       backend: provider-name  # опционально; при задании тариф матчится
#                               #   только для этого бэкенда, без поля — для
#                               #   любого бэкенда (wildcard)
#       input_price: 10         # цена за price_per входных токенов
#       output_price: 20        # цена за price_per выходных токенов
#       currency: RUB           # 3-буквенный код валюты (USD, RUB, …)
#       price_per: 1000000      # база — на сколько токенов дана цена
#                               #   (дефолт 1; 0/None трактуется как 1)
# Пусто / не задано / файл не читается — колонка Cost показывает «--».
# Нулевые цены — бесплатная модель (не ошибка; Cost тоже «--»: токены есть,
# цена 0 → сумма 0). Список перечитывается с диска при загрузке накопленных
# счётчиков из model-usage.yaml и при добавлении новой модели в таблицу
# работающего адаптера (см. model_usage._load_tariffs_locked) — стоимость
# всегда считается по тарифу на момент отображения.
ADAPTER_MODELS_TARIFFS = os.environ.get("ADAPTER_MODELS_TARIFFS", "")

# Глобальные структуры конфигурации бэкендов (единственный режим — YAML).
# _BACKENDS — список [{name, base, bases, key}, …]
# _BACKEND_BY_NAME — name → config
# _MODEL_TO_BACKEND — model_id → (backend_name, backend_config)
# _DEFAULT_BACKEND — первый бэкенд в списке (fallback)
_BACKENDS: list[dict] = []
_BACKEND_BY_NAME: dict[str, dict] = {}
_MODEL_TO_BACKEND: dict[str, tuple] = {}
_DEFAULT_BACKEND: dict | None = None
_ACTIVE_BASE: dict[str, str] = {}


def backend_bases(cfg: dict) -> list[str]:
    return cfg.get("bases") or [cfg["base"]]


def set_active_base(name: str, base: str) -> None:
    _ACTIVE_BASE[name] = base


def active_base(name: str) -> str | None:
    return _ACTIVE_BASE.get(name)


# ===================================================


def _parse_models_mapping(raw: str) -> dict[str, str]:
    """Разбирает строку вида ``a:b,c:d`` в {a: b, c: d}.
    Пустая строка → пустой словарь (маппинг отключён)."""
    if not raw or not raw.strip():
        return {}
    result: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if ":" not in pair:
            continue
        agent_model, backend_model = pair.split(":", 1)
        agent_model = agent_model.strip()
        backend_model = backend_model.strip()
        if agent_model and backend_model:
            result[agent_model] = backend_model
    return result


_MAP: dict[str, str] = _parse_models_mapping(ADAPTER_MODELS_MAPPING)


# ==================== MULTI-BACKEND: YAML PARSER ====================
_BACKEND_FIELDS = ("name", "base", "key")


def _parse_backend_yaml(path: str) -> list[dict] | None:
    """Разбор YAML-файла бэкендов (PyYAML, ``BaseLoader``).

    Ожидаемая структура:
        backend:
          - name: AAA
            base: https://llm.service.example.com
            key: ADAPTER_BACKEND_KEY_AAA
          - name: BBB
            base: https://llm.service.another.com
            key: ADAPTER_BACKEND_KEY_BBB

    Читаются только ключи ``name``/``base``/``key``; любые другие ключи
    записи (в т.ч. подблоки) молча игнорируются. Порядок ключей внутри
    записи значения не имеет, допустимы flow-стиль и любые формы YAML.

    ``BaseLoader`` — сознательно, а не ``safe_load``: все скаляры остаются
    строками ровно в том виде, как написаны (``name: yes`` → ``"yes"``, а не
    ``True``; ``name: 0123`` → ``"0123"``, а не ``123``). Он не создаёт
    Python-объекты по тегам и безопасен для недоверенного ввода так же, как
    ``SafeLoader``. Та же функция загрузки используется в ``--check``
    (``env_check._check_adapter_yaml``) — офлайн-проверка и рантайм читают
    файл одинаково.

    До v1.0.1 здесь был построчный регэксп-парсер: новая запись начиналась
    только со строки ``- name:``, и запись с другим первым ключом молча
    склеивалась с предыдущей (токен одного бэкенда уходил на адрес другого).

    Возвращает {name, base, bases, key}: base — первый URL, bases — все URL."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.load(f, Loader=yaml.BaseLoader)  # noqa: S506 — BaseLoader безопасен
    except (OSError, UnicodeDecodeError) as e:
        # UnicodeDecodeError не подкласс OSError: файл adapter.yaml не в UTF-8
        # обязан давать тот же [WARN]+None, а не вылетать из фонового потока
        # перечитывания (reload_backend_config).
        print(f"[BACKEND_CONFIG] Failed to read {path}: {e}")
        return None
    except yaml.YAMLError as e:
        print(f"[BACKEND_CONFIG] {path} is not valid YAML: {e}")
        return None

    entries = data.get("backend") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        print(
            f"[WARN] adapter.yaml: {path} — ожидается корневой ключ backend: "
            "со списком записей name/base/key"
        )
        return None

    blocks: list[dict] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            print(f"[WARN] adapter.yaml: запись backend[{i}] пропущена — это не словарь")
            continue
        block: dict = {}
        for field in _BACKEND_FIELDS:
            value = entry.get(field)
            if isinstance(value, str) and value.strip():
                block[field] = value.strip()
            elif field == "base" and isinstance(value, list) and value:
                block[field] = value
        blocks.append(block)

    # Валидация + раскрытие переменных окружения в поле key
    valid_blocks: list[dict] = []
    for b in blocks:
        # Явная причина пропуска (v0.9.6): раньше печатался весь блок целиком
        # («Skipping invalid entry: {...}») — по нему не всегда видно, какого
        # именно поля не хватает, особенно когда в блоке есть секрет key.
        missing = [k for k in ("name", "base", "key") if not b.get(k)]
        if missing:
            print(
                f"[WARN] adapter.yaml: запись {b.get('name') or '<без имени>'!r} "
                f"пропущена — не хватает поля: {', '.join(missing)}"
            )
            continue
        raw_bases = b["base"]
        bases = [raw_bases] if isinstance(raw_bases, str) else raw_bases
        invalid = next(
            (
                i
                for i, url in enumerate(bases, 1)
                if not isinstance(url, str) or not _is_http_url(url)
            ),
            None,
        )
        if invalid is not None:
            label = f"элемент base №{invalid}" if isinstance(raw_bases, list) else "base"
            # Сохраняем значение в диагностике старого скалярного формата.
            if isinstance(raw_bases, str):
                label += f" {raw_bases!r}"
            print(
                f"[WARN] adapter.yaml: бэкенд {b['name']!r} пропущен — {label} не является http(s)-URL"
            )
            continue
        b["bases"] = [url.strip() for url in bases]
        b["base"] = b["bases"][0]
        # key из YAML — имя переменной окружения (например "ADAPTER_HOME_KEY");
        # заменяем на реальное значение. Если переменная не задана — оставляем
        # строку как есть (будет ошибка при использовании, но конфиг валиден).
        env_var = b["key"]
        resolved = os.environ.get(env_var, env_var)
        b["key"] = resolved
        valid_blocks.append(b)

    return valid_blocks if valid_blocks else None


def _is_http_url(value: str) -> bool:
    """Похоже ли значение на http(s)-URL (схема + хост). Без сети.

    Требуем схему http/https и непустой хост после неё; порт/путь/параметры
    допускаются. Проверка лексическая — задача отсеять опечатки (``localhost``
    без схемы, ``file://``), а не провалидировать URL по RFC."""
    m = re.match(r"^https?://([^/\s]+)", value.strip(), re.IGNORECASE)
    return bool(m and m.group(1))


# ==================== MULTI-BACKEND: INIT ====================
_AVAILABLE_MODELS: dict[str, dict] = {}


def _cap(text: str, max_chars: int) -> str:
    """Обрезает text до max_chars, если max_chars > 0. 0/не задано — без
    ограничения (используется по умолчанию для reasoning/tool-полей trace,
    в отличие от старого поведения, которое обрезало их безусловно)."""
    if not text or max_chars <= 0:
        return text
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"...[TRUNCATED {len(text) - max_chars} chars]"


SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def _fetch_models(base: str, key: str, timeout: float | None = None) -> list[dict]:
    """Запрашивает GET /v1/models у бэкенда, возвращает список dict.

    ``base`` — URL бэкенда, ``key`` — уже раскрытый токен (в т.ч. из
    ADAPTER_BACKEND_CONFIG). Извлечение из os.environ — в _parse_backend_yaml.
    ``timeout`` — таймаут urlopen в секундах; None → ADAPTER_TIMEOUT
    (используется refresh-ом из веб-страницы с коротким таймаутом, чтобы
    страница статуса не висела по 300 с при недоступном бэкенде).
    """
    url = base.rstrip("/") + "/v1/models"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        },
        method="GET",
    )
    try:
        resp = urllib.request.urlopen(
            req, context=SSL_CTX, timeout=ADAPTER_TIMEOUT if timeout is None else timeout
        )
    except Exception as e:
        print(f"[FETCH_ERROR] Failed to fetch models from {url}: {e}")
        raise
    raw = resp.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[FETCH_ERROR] json decode failed: {e} raw={raw[:500]}")
        raise
    if isinstance(data, list):
        return data
    return data.get("data", [])


def _probe_backend(b: dict, *, startup: bool = False, timeout: float | None = None) -> list[dict]:
    name = b["name"]
    bases = backend_bases(b)
    for i, base in enumerate(bases):
        if startup:
            print(f"[INIT] Probing backend '{name}' at {base} ...")
        try:
            models = (
                _fetch_models(base, b["key"])
                if startup
                else _fetch_models(base, b["key"], timeout=timeout)
            )
        except urllib.error.HTTPError:
            raise
        except (OSError, http.client.RemoteDisconnected, http.client.IncompleteRead):
            if i == len(bases) - 1:
                raise
            continue
        set_active_base(name, base)
        if startup:
            print(f"[INIT] Backend '{name}' at {base}: ok ({len(models)} models)")
        return models
    raise AssertionError("Список адресов бэкенда пуст")


def _write_models_snapshot(
    bname: str,
    bmodels: list[dict] | None,
    error: str | None = None,
) -> None:
    """JSON-дамп результата проверки бэкенда на доступные модели.

    Безусловный наблюдательный канал (v0.9.0): файл
    ``<имя_бэкенда>.models.json`` пишется в ADAPTER_DATA_ROOT/var при каждой
    проверке — стартовой (_init_multi_backends) и фоновой (refresh_models /
    reload-перечитывания) — каждый раз перезаписываясь целиком. Вне
    ADAPTER_DEBUG_ENABLE / TRIM (гейт — только наличие var/); снимок
    содержит ПОЛНЫЕ записи моделей из ответа /v1/models
    (redact-маскирование секретов — внутри probe_json). Провал записи молча
    глотается модулем probe_json — проверку не роняет."""
    payload = {
        "backend": bname,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ok": error is None and bmodels is not None,
    }
    if error is not None:
        payload["error"] = error
    if bmodels is not None:
        payload["count"] = len(bmodels)
        # Копии записей ответа — в файл уходит снимок на момент проверки
        # (бэкенд мог поменять список моделей к следующему чтению).
        payload["models"] = [dict(m) for m in bmodels]
    probe_json.write_models_json(bname, payload)


def _init_multi_backends(config_path: str) -> None:
    """Загрузить YAML-конфиг, пробовать модели, построить model → backend map.

    Алгоритм префиксов:
    1) Собрать все model id со всех бэкендов.
    2) Обнаружить коллизии — id, которые встречаются более чем на одном бэкенде.
    3) Для коллизирующих заменить id на ``<backend_name>.<model_id>``.
    4) Для некллизирующих оставить как есть.

    ADAPTER_MODELS_MAPPING не учитывает префиксы — маппинг применяется
    к имени модели до разрешения бэкенда (по lookup в _MODEL_TO_BACKEND)."""
    blocks = _parse_backend_yaml(config_path)
    if blocks is None:
        print(f"[FATAL] Failed to parse backend config: {config_path}")
        sys.exit(1)

    global _BACKENDS, _BACKEND_BY_NAME, _DEFAULT_BACKEND, _AVAILABLE_MODELS, _MODEL_TO_BACKEND

    # Инвариант (v0.9.8): КОЛЛЕКЦИИ бэкендов/моделей мутируются на месте,
    # СКАЛЯРЫ переприсваиваются. Причина — модули и точка входа делают
    # `from .config import _BACKENDS` на импорте и держат ссылку на
    # ОРИГИНАЛЬНЫЙ объект списка/словаря: переприсваивание оставило бы им
    # пустой/устаревший кэш (501/400 на живых моделях; стартовый баннер
    # печатал «0 configured», держа исходный пустой список).
    _BACKENDS.clear()
    _BACKENDS.extend(blocks)
    _BACKEND_BY_NAME.clear()
    _BACKEND_BY_NAME.update({b["name"]: b for b in blocks})
    _DEFAULT_BACKEND = blocks[0]

    # 1) Собрать все модели: (model_dict_copy, backend_config)
    all_models: list[tuple[dict, dict]] = []
    for b in blocks:
        name = b["name"]
        try:
            bmodels = _probe_backend(b, startup=True)
        except Exception as e:
            addresses = ", ".join(backend_bases(b))
            print(f"[WARN] Failed to probe backend '{name}' at {addresses}: {e}")
            _write_models_snapshot(name, None, error=str(e))
            continue
        # JSON-дамп результата стартовой проверки (v0.9.0) — пишется при
        # каждом init, перезаписывая файл целиком.
        _write_models_snapshot(name, bmodels)
        for m in bmodels:
            # Делаем копию, чтобы не мутировать оригинальный ответ бэкенда
            all_models.append((dict(m), b))

    if not all_models:
        print("[FATAL] No models retrieved from any backend — exiting.")
        sys.exit(1)

    available, model_to_backend = _rebuild_index(all_models)
    # Мутация на месте — см. комментарий выше (импортированные ссылки живые).
    _AVAILABLE_MODELS.clear()
    _AVAILABLE_MODELS.update(available)
    _MODEL_TO_BACKEND.clear()
    _MODEL_TO_BACKEND.update(model_to_backend)

    print(f"[INIT] Loaded {len(_AVAILABLE_MODELS)} models from {len(blocks)} backends")
    for mid in sorted(_AVAILABLE_MODELS.keys()):
        print(f"  model={mid}")


def _rebuild_index(all_models: list[tuple[dict, dict]]) -> tuple[dict[str, dict], dict[str, tuple]]:
    """Построить (_AVAILABLE_MODELS, _MODEL_TO_BACKEND) из ``all_models``.

    ``all_models`` — список ``(модель, backend_config)``, где модель — уже
    копия (``dict(m)``), чтобы переименование при коллизии не мутировало
    оригинальный ответ бэкенда.

    Алгоритм префиксов (общий для init и refresh):
    1) Собрать все model id со всех бэкендов.
    2) Обнаружить коллизии — id, встречающиеся более чем на одном бэкенде.
    3) Для коллизирующих заменить id на ``<backend_name>.<model_id>``.
    4) Для некколлизирующих оставить как есть.

    Возвращает новые словари (глобалы обновляет вызывающий)."""
    id_counter: dict[str, int] = {}
    for m, _ in all_models:
        mid = m.get("id", "")
        id_counter[mid] = id_counter.get(mid, 0) + 1
    colliding_ids = {k for k, v in id_counter.items() if v > 1}

    available: dict[str, dict] = {}
    model_to_backend: dict[str, tuple] = {}
    for m, backend in all_models:
        mid = m.get("id", "")
        if mid in colliding_ids:
            prefixed = f"{backend['name']}.{mid}"
            m["id"] = prefixed
            available[prefixed] = m
            model_to_backend[prefixed] = (backend["name"], backend)
        else:
            available[mid] = m
            model_to_backend[mid] = (backend["name"], backend)
    return available, model_to_backend


def reload_backend_config() -> list[dict] | None:
    """Перечитать ADAPTER_BACKEND_CONFIG и подменить глобалы бэкендов.

    Кнопка 🔃 «Перепроверить бэкенды» на статус-странице должна не только
    перепроверять все настроенные бэкенды, но и заново читать YAML-конфиг — добавление/
    удаление бэкендов работает БЕЗ рестарта адаптера. Парсер и без того
    выбирает только ключ ``backend`` (прочие ключи файла игнорируются).

    Возвращает список новых блоков при успехе; None — файл битый/
    недоступный/пустой: глобалы бэкендов НЕ трогаются (решение о дальнейших
    действиях — за вызывающим: start_refresh логирует [WARN] и продолжает
    фоновую проверку прежних бэкендов).

    Меняет ТОЛЬКО бэкенды:
      - ``_BACKENDS``/``_BACKEND_BY_NAME`` — мутируются НА МЕСТЕ (clear +
        extend/update, v0.9.8: импортированные ссылки обязаны остаться
        живыми, иначе точка входа и другие модули видят прежний список);
        ``_DEFAULT_BACKEND`` — скаляр, переприсваивается (читается как
        атрибут модуля);
      - модели/индексы (``_AVAILABLE_MODELS``/``_MODEL_TO_BACKEND``) НЕ
        трогаются — их пересоберёт refresh_models по новому списку бэкендов
        (in-place clear+update уже реализован там). Этот вызов — только про
        бэкенды; мутация словарей-кэшей на месте — в refresh_models."""
    blocks = _parse_backend_yaml(ADAPTER_BACKEND_CONFIG)
    if not blocks:
        return None
    global _BACKENDS, _BACKEND_BY_NAME, _DEFAULT_BACKEND
    _BACKENDS.clear()
    _BACKENDS.extend(blocks)
    _BACKEND_BY_NAME.clear()
    _BACKEND_BY_NAME.update({b["name"]: b for b in blocks})
    _DEFAULT_BACKEND = blocks[0]
    for name in _ACTIVE_BASE.copy().keys() - _BACKEND_BY_NAME.keys():
        _ACTIVE_BASE.pop(name, None)
    print(f"[BACKEND_CONFIG] Reloaded {len(blocks)} backend(s) from {ADAPTER_BACKEND_CONFIG}")
    return blocks


def refresh_models(timeout: float | None = None) -> dict:
    """Пере-опросить бэкенды и обновить кэш моделей ``_AVAILABLE_MODELS`` /
    ``_MODEL_TO_BACKEND``.

    Вызывается только по явному сигналу: при старте адаптера (init), из
    фонового воркера проверки (config.start_refresh — старт адаптера /
    первый GET "/" статус-страницы WEBUI / кнопка 🔃 «Перепроверить
    бэкенды»).
    Периодического фонового обновления НЕТ. Бэкенд может добавлять модели
    между стартами; refresh подхватывает их без перезапуска адаптера.

    ``timeout`` — таймаут на один бэкенд (None → ADAPTER_TIMEOUT). Страница
    статуса передаёт короткий (REFRESH_TIMEOUT), чтобы не висеть по 300 с.

    Основной путь — в процессе адаптера: ``_BACKENDS`` заполнен при старте;
    refresh опрашивает каждый бэкенд и пересобирает оба словаря.
    Если ``_BACKENDS`` пуст (viewer вне адаптера): блоки YAML перечитываются
    из ADAPTER_BACKEND_CONFIG, бэкенды опрашиваются — кнопка 🔃
    «Перепроверить бэкенды» работает и без процесса адаптера.

    Возвращает ``{"ok": bool, "count": int, "errors": {имя_бэкенда: текст}}``:
    - ``ok=True`` — кэш пересобран из ответивших бэкендов. При частичном
      успехе модели упавших бэкендов выпадают из кэша (бэкенд недоступен —
      это честное состояние); текст ошибок — в ``errors``.
    - ``ok=False`` — ни один бэкенд не ответил (или нет ни одного
      настроенного бэкенда: standalone без env); старый кэш НЕ тронут,
      ``count`` — размер прежнего списка (на странице показывается он)."""
    global _AVAILABLE_MODELS, _MODEL_TO_BACKEND, _BACKENDS, _BACKEND_BY_NAME, _DEFAULT_BACKEND

    # Опрашиваем каждый бэкенд, ошибки копим по имени. _BACKENDS может быть
    # пуст — standalone: перечитываем YAML (тот же путь, что адаптер взял бы
    # при старте), чтобы кнопка работала.
    backends = _BACKENDS
    if not backends:
        # standalone: адаптер в этом процессе не инициализировался —
        # поднимаем глобалы бэкендов из YAML, чтобы _collect_endpoints
        # нашёл эндпоинты, а _resolve_backend маршрутизировал запросы.
        blocks = _parse_backend_yaml(ADAPTER_BACKEND_CONFIG)
        if not blocks:
            # Env не задаёт ни одного бэкенда — обновлять нечего.
            return {"ok": False, "count": len(_AVAILABLE_MODELS), "errors": {}}
        backends = blocks
        # Мутация на месте (v0.9.8) — см. инвариант в _init_multi_backends.
        _BACKENDS.clear()
        _BACKENDS.extend(blocks)
        _BACKEND_BY_NAME.clear()
        _BACKEND_BY_NAME.update({b["name"]: b for b in blocks})
        _DEFAULT_BACKEND = blocks[0]
    all_models: list[tuple[dict, dict]] = []
    errors: dict[str, str] = {}
    for b in backends:
        bname = b["name"]
        try:
            bmodels = _probe_backend(b, timeout=timeout)
        except Exception as e:
            addresses = ", ".join(backend_bases(b))
            print(f"[WARN] Failed to probe backend '{bname}' at {addresses}: {e}")
            errors[bname] = str(e)
            # JSON-дамп результата проверки упавшего бэкенда (v0.9.0).
            _write_models_snapshot(bname, None, error=str(e))
            continue
        # JSON-дамп результата фоновой проверки бэкенда (v0.9.0) — пишется
        # при каждом refresh, перезаписывая файл целиком.
        _write_models_snapshot(bname, bmodels)
        for m in bmodels:
            all_models.append((dict(m), b))

    if not all_models:
        return {"ok": False, "count": len(_AVAILABLE_MODELS), "errors": errors}

    available, model_to_backend = _rebuild_index(all_models)
    # Мутация на месте — см. комментарий в _init_multi_backends: модули,
    # импортировавшие глобалы (server.py и др.), держат ссылку на исходные
    # объекты словарей и должны видеть обновлённый кэш.
    _AVAILABLE_MODELS.clear()
    _AVAILABLE_MODELS.update(available)
    _MODEL_TO_BACKEND.clear()
    _MODEL_TO_BACKEND.update(model_to_backend)
    print(f"[REFRESH] Reloaded {len(_AVAILABLE_MODELS)} models from {len(backends)} backends")
    result = {"ok": True, "count": len(_AVAILABLE_MODELS), "errors": errors}
    return result


# ==================== MULTI-BACKEND: ФОНОВАЯ ПРОВЕРКА ====================
# Статус-страница WEBUI запускает refresh_models (опрос списка моделей)
# в фоновом потоке, чтобы HTTP-ответ "/" не висел, пока бэкенды
# опрашиваются. Состояние проверки — модульный снимок-словарь _REFRESH_JOB,
# заменяемый ЦЕЛИКОМ (никогда не мутируется после публикации): читатели
# (webui_status) берут refresh_state() без лока — замена ссылки атомарна.
# Запуск сериализуется _REFRESH_LOCK: две кнопки подряд не создадут два потока.
# Периодического фонового refresh нет — проверка только по явному
# start_refresh(): при старте адаптера, на первом GET "/" (автостарт) и по
# кнопке 🔃 «Перепроверить бэкенды» (POST "/").

_REFRESH_JOB: dict | None = None
_REFRESH_LOCK = threading.Lock()


def _refresh_state_default() -> dict:
    """Состояние «проверок ещё не было» — дефолт для refresh_state()."""
    return {
        "running": False,
        "started_at": None,
        "done_at": None,
        "ok": None,
        "count": None,
        "providers": None,
        "errors": None,
        "checked_at": None,
    }


def _refresh_worker(timeout: float | None) -> None:
    """Тело фонового потока проверки: refresh_models + публикация результата.

    refresh_models сам мутирует конфиг-глобалы (_AVAILABLE_MODELS/
    _MODEL_TO_BACKEND) — это уже было при синхронном вызове
    со страницы, отдельный Lock вокруг них не добавляем (чтение словарей из
    HTTP-потоков прокси при clear+update — существующий компромисс проекта).

    ``finally`` гарантирует публикацию running=False даже при исключении
    (проверка не может «зависнуть навсегда»: refresh_models ограничен
    таймаутами запросов). Исключение логируется в состояние, а не роняет
    поток."""
    result = None
    error_text = None
    try:
        result = refresh_models(timeout=timeout)
    except Exception as e:  # noqa: BLE001 — воркер не должен ронять поток
        error_text = str(e)
    global _REFRESH_JOB
    snapshot = _refresh_state_default()
    snapshot["running"] = False
    snapshot["started_at"] = (_REFRESH_JOB or {}).get("started_at")
    snapshot["done_at"] = time.time()
    if error_text is not None:
        snapshot["errors"] = {"__worker__": error_text}
        snapshot["ok"] = False
        snapshot["count"] = (_REFRESH_JOB or {}).get("count")
        print(f"[REFRESH] Worker failed: {error_text}")
    elif result is not None:
        snapshot["ok"] = result.get("ok")
        snapshot["count"] = result.get("count")
        snapshot["errors"] = result.get("errors")
    # Число настроенных бэкендов на момент финальной публикации — для футера
    # «(N провайдеров, M моделей)» (см. webui_status). reload_backend_config
    # мог поменять _BACKENDS до запуска refresh_models; standalone без конфига
    # — 0. refresh_state() возвращает снимок, а не живой len(_BACKENDS).
    snapshot["providers"] = len(_BACKENDS)
    snapshot["checked_at"] = time.strftime("%H:%M:%S")
    _REFRESH_JOB = snapshot


def start_refresh(timeout: float | None = None, reload: bool = True) -> bool:
    """Запустить фоновую проверку бэкендов (опрос списка моделей).

    ``reload=True`` (по умолчанию) — перед проверкой конфиг
    ADAPTER_BACKEND_CONFIG перечитывается (reload_backend_config): кнопка 🔃
    «Перепроверить бэкенды» добавляет/удаляет бэкенды БЕЗ рестарта адаптера.
    Битый/недоступный YAML при reload — прежние бэкенды остаются ([WARN]),
    фоновая проверка всё равно перепроверяет их (reload_backend_config
    вернул None — глобалы не тронуты; refresh_models идёт по прежним).

    Возвращает True, если проверка запущена этим вызовом; False — если она
    уже выполняется (повторный запуск не создаёт второй поток). HTTP-ответ
    страницы не блокируется: поток daemon, результат появится в состоянии
    (refresh_state) по завершении. Никакого периодического refresh — только
    явный вызов: старт адаптера (backend-adapter.py), первый GET "/"
    (автостарт, webui_status._autostart_first_check) или кнопка 🔃
    «Перепроверить бэкенды» (POST "/")."""
    global _REFRESH_JOB
    if reload and reload_backend_config() is None:
        print(
            f"[WARN] Backend config reload failed ({ADAPTER_BACKEND_CONFIG}) — "
            "keeping current backends"
        )
    with _REFRESH_LOCK:
        if _REFRESH_JOB is not None and _REFRESH_JOB.get("running"):
            return False
        snapshot = _refresh_state_default()
        snapshot["running"] = True
        snapshot["started_at"] = time.time()
        _REFRESH_JOB = snapshot
        threading.Thread(target=_refresh_worker, args=(timeout,), daemon=True).start()
        return True


def stop_refresh(timeout: float = 2.0) -> None:
    """Дождаться завершения идущей фоновой проверки бэкендов (до timeout).

    Вызывается при вежливом завершении адаптера (Ctrl-C/SIGTERM): если
    refresh_worker в процессе сетевого опроса, ждём его завершения, чтобы
    снимок состояния (refresh_state) и кэш моделей были консистентны на
    момент выхода, а консоль не обрывалась посреди [REFRESH]-строк. Поток
    daemon: если не успел за
    timeout, выходим без ожидания — процесс завершится сам, воркер оборвётся.
    Никаких флагов остановки воркеру не передаётся (сеть ограничена
    таймаутами запросов; дождаться текущей итерации — достаточная
    вежливость)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _REFRESH_LOCK:
            running = _REFRESH_JOB is not None and _REFRESH_JOB.get("running")
        if not running:
            return
        time.sleep(0.05)


def refresh_state() -> dict:
    """Снимок состояния проверки (копия — мутация результата безопасна).

    Поля: running (идёт ли проверка), started_at/done_at (time.time()),
    ok/count/providers/errors — итог последней проверки refresh_models
    (providers — число настроенных бэкендов на момент публикации, для
    футера страницы), checked_at — "HH:MM:SS" её завершения. До первой
    проверки — дефолт (все None/False)."""
    job = _REFRESH_JOB
    if job is None:
        return _refresh_state_default()
    return dict(job)


# ==================== MULTI-BACKEND: ROUTING ====================
def _resolve_backend(model: str) -> tuple[dict, str]:
    """Определить целевой бэкенд для модели.

    Возвращает ``(backend_cfg, resolved_model_name)``.

    Логика:
    1. Явный префикс ``<backend_name>.<model>`` → stripping, routing.
    2. Lookup в ``_MODEL_TO_BACKEND`` → первый найденный бэкенд.
    3. Fallback → ``_DEFAULT_BACKEND``.
    """
    # 1) Явный префикс: модель начинается с имени одного из бэкендов + '.'
    for bname, bcfg in _BACKEND_BY_NAME.items():
        prefix = bname + "."
        if model.startswith(prefix):
            actual = model[len(prefix) :]
            return bcfg, actual

    # 2) Lookup по известному списку
    entry = _MODEL_TO_BACKEND.get(model)
    if entry:
        # Если модель prefixed (имя из colliding_ids) — stripping префикса:
        # "kl.qwen3.6-35b-a3b" → "qwen3.6-35b-a3b"
        actual = model
        for bname in _BACKEND_BY_NAME:
            prefix = bname + "."
            if model.startswith(prefix):
                actual = model[len(prefix) :]
                break
        return entry[1], actual

    # 3) Fallback
    if _DEFAULT_BACKEND:
        return _DEFAULT_BACKEND, model
    # Должно быть недостижимо при корректном старте (пустой конфиг — fatal,
    # см. startup), но на случай неожиданных путей — явная ошибка, а не
    # тихий fallback на несуществующий конфиг.
    raise RuntimeError(f"no backend resolved for model {model!r}")
