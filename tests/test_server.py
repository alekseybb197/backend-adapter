"""Integration tests for backend_adapter.server — HTTP server with fake backend."""
import json
import os
import socket
import sys
import threading
import time
from unittest import mock

import pytest


def _send_http(host, port, method, path, body=None, headers=None, timeout=3):
    """Send HTTP request and return decoded response."""
    sock = socket.create_connection((host, port), timeout=5)
    try:
        request = f"{method} {path} HTTP/1.0\r\n"
        request += f"Host: localhost\r\n"
        if headers:
            for k, v in headers.items():
                request += f"{k}: {v}\r\n"
        if body is not None:
            body_bytes = json.dumps(body).encode()
            request += f"Content-Type: application/json\r\n"
            request += f"Content-Length: {len(body_bytes)}\r\n"
            request += "\r\n"
            request += body_bytes.decode()
        else:
            request += "\r\n"
        sock.sendall(request.encode())
        response = b""
        while True:
            try:
                sock.settimeout(timeout)
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
            except socket.timeout:
                break
        response_text = response.decode()
        parts = response_text.split("\r\n", 1)
        if not parts[0].strip():
            return {"status": 0, "body": ""}
        status_code = int(parts[0].split(" ")[1])
        parts2 = response_text.split("\r\n\r\n", 1)
        body_part = parts2[1] if len(parts2) > 1 else ""
        return {"status": status_code, "body": body_part}
    finally:
        sock.close()


class ServerSetupMixin:
    """Настройка адаптера поверх fake-бэкенда.

    Общий для TestServer и TestErrFileProtocol. Отдельный класс (не
    TestServer-наследование), чтобы тесты TestErrFileProtocol не тянули
    унаследованные тесты родителя.
    """

    def _setup_adapter(self, fake_backend, mock_logger=True, mock_err=True):
        """Set up adapter pointing at fake backend (single-backend YAML config).

        Uses direct attribute patching on already-loaded modules to avoid
        circular import issues from module deletion + reimport. The backend
        config is a one-entry multi-backend structure — единственный режим
        конфигурации бэкендов.

        mock_logger=False оставляет реальные logger._d/_dr (нужно тестам
        консольного вывода — они проверяют печать через capsys).
        """
        from backend_adapter import config, server as server_mod
        from backend_adapter import session_log as session_log_mod

        cfg = {"name": "test", "base": fake_backend.base_url, "key": "test-key"}
        config._BACKENDS = [cfg]
        config._BACKEND_BY_NAME = {"test": cfg}
        config._MODEL_TO_BACKEND = {"test-model": ("test", cfg)}
        config._DEFAULT_BACKEND = cfg
        config._AVAILABLE_MODELS["test-model"] = {"id": "test-model"}

        # Patch server's logger helpers to avoid file I/O blocking
        if mock_logger:
            server_mod._d = lambda *a, **kw: None
            server_mod._dr = lambda *a, **kw: None
        server_mod._trace = lambda *a, **kw: None
        server_mod.write_debug_json = lambda *a, **kw: None
        # .err-канал (v0.9.0 инциденты + v0.9.1 WARN) безусловен (не зависит от
        # ADAPTER_DEBUG_ENABLE) — в unit-контексте без лог-папки его надо
        # мокать, иначе записи уходят в дефолтный ~/.ba/log. Тесты
        # самого .err ставят путь на tmp_path и вызывают
        # _setup_adapter(mock_err=False), чтобы
        # канал был живым (в т.ч. WARN «First message is NOT system»).
        if mock_err:
            server_mod.write_error_file = lambda *a, **kw: None
            server_mod.write_warn_file = lambda *a, **kw: None
            # v0.9.7: обобщённый .err-блок «ранней» ошибки (write_session_error)
            # тоже безусловен — мокаем, иначе unit-тесты без лог-папки пишут
            # в дефолтный ~/.ba/log (HOME подменён conftest).
            server_mod.write_session_error = lambda *a, **kw: None

        # Used-models table: reset so tests start from an empty table (no
        # network involved — v0.9.9 removed the per-model endpoint probe).
        from backend_adapter import model_usage as model_usage_mod
        model_usage_mod.reset_model_usage()

        # Disable SSL so the adapter can connect to the plain-HTTP fake backend.
        # `server.py` does `from .config import SSL_CTX` — patch both the
        # captured reference and the global SSL_CTX in config.
        import ssl as ssl_mod
        server_mod.SSL_CTX = None
        config.SSL_CTX = None

        # Patch urllib.request.urlopen globally to strip SSL context.
        # The adapter calls urllib.request.urlopen(req, context=SSL_CTX, ...)
        # but the fake backend is plain HTTP. We intercept and remove context
        # so urllib uses plain HTTP instead of attempting an SSL handshake.
        import urllib.request as req_mod
        orig_urlopen = req_mod.urlopen
        server_mod._orig_urlopen = orig_urlopen  # save for cleanup
        def no_ssl_urlopen(url, data=None, context=None, *args, **kwargs):
            return orig_urlopen(url, data=data, context=None, *args, **kwargs)
        req_mod.urlopen = no_ssl_urlopen

        from backend_adapter.server import QuietThreadingHTTPServer, Adapter
        server = QuietThreadingHTTPServer(("127.0.0.1", 0), Adapter)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        server.port = server.server_address[1]
        # Wait for server to actually accept connections
        time.sleep(0.3)
        return server


class TestServer(ServerSetupMixin):
    """Integration tests for the HTTP server."""

    def test_full_message_flow(self, fake_backend):
        """Full POST /v1/messages cycle: convert + response."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat123",
            "model": "test-model",
            "choices": [{
                "message": {"role": "assistant", "content": "Hello world"},
                "finish_reason": "stop"
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={
                                      "model": "test-model",
                                      "messages": [{"role": "user", "content": "Hi"}],
                                      "max_tokens": 100,
                                  })
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                assert data["role"] == "assistant"
                assert data["type"] == "message"
                assert any("Hello world" in str(c) for c in data.get("content", []))
            finally:
                server.shutdown()

    def test_strict_models_blocks_unknown(self, fake_backend):
        """ADAPTER_STRICT_MODELS should reject unknown models."""
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        fake_backend.completions_response = {}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={
                                      "model": "unknown-model",
                                      "messages": [{"role": "user", "content": "Hi"}],
                                      "max_tokens": 100,
                                  })
                assert resp["status"] == 400
            finally:
                server.shutdown()

    def test_get_models(self, fake_backend):
        """GET /v1/models should return available models."""
        fake_backend.models_response = {"data": [{"id": "m1"}, {"id": "m2"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            # Add extra model to _AVAILABLE_MODELS to simulate model probing
            from backend_adapter import config as cfg
            cfg._AVAILABLE_MODELS["m1"] = {"id": "m1"}
            cfg._AVAILABLE_MODELS["m2"] = {"id": "m2"}
            try:
                resp = _send_http("127.0.0.1", server.port, "GET", "/v1/models")
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                assert data["object"] == "list"
                assert len(data["data"]) == 3  # test-model + m1 + m2
            finally:
                server.shutdown()

    def test_head_request(self, fake_backend):
        """HEAD request should return 200 without body."""
        fake_backend.models_response = {"data": []}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "HEAD", "/health")
                assert resp["status"] == 200
            finally:
                server.shutdown()

    def test_unknown_path(self, fake_backend):
        """Unknown path should return 404."""
        fake_backend.models_response = {"data": []}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "GET", "/unknown")
                assert resp["status"] == 404
            finally:
                server.shutdown()

    # -- Used-models table (v0.8.4) --------------------------------------

    def test_post_records_model_usage(self, fake_backend):
        """Successful POST records the client model in the usage table."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert len(rows) == 1
                assert rows[0]["model"] == "test-model"
                assert rows[0]["calls"] == 1
                assert rows[0]["backend"] == "test"
            finally:
                server.shutdown()

    # -- Usage counters (input/output tokens from backend usage blocks) ----

    def test_post_records_usage_tokens(self, fake_backend):
        """Non-stream POST with usage in the answer: input_tokens ==
        usage.prompt_tokens, output_tokens == usage.completion_tokens."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 34},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 12
                assert rows[0]["output_tokens"] == 34
            finally:
                server.shutdown()

    def test_post_without_usage_zero_tokens(self, fake_backend):
        """Backend answer without usage → input/output stay 0 (not counted)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["calls"] == 1
                assert rows[0]["input_tokens"] == 0
                assert rows[0]["output_tokens"] == 0
            finally:
                server.shutdown()

    def test_repeat_post_increments_tokens(self, fake_backend):
        """Two POSTs of the same model double the token counters."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 34},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                body = {"model": "test-model",
                        "messages": [{"role": "user", "content": "Hi"}],
                        "max_tokens": 100}
                for _ in range(2):
                    resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages", body=body)
                    assert resp["status"] == 200
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["calls"] == 2
                assert rows[0]["input_tokens"] == 24
                assert rows[0]["output_tokens"] == 68
            finally:
                server.shutdown()

    def test_backend_error_no_tokens(self, fake_backend):
        """Backend 400 (non-retry): client gets 400; error bodies carry no
        usage → input/output stay 0 (only the calls counter grows)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        # 400 не входит в retry-список (429/502/503/504) — ровно одна попытка
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {}
        fake_backend.completions_status = 400
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 400
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["calls"] == 1
                assert rows[0]["input_tokens"] == 0
                assert rows[0]["output_tokens"] == 0
            finally:
                server.shutdown()

    def test_backend_502_retries_no_tokens(self, fake_backend):
        """Backend 502 is retried (default ADAPTER_RETRY=3): every attempt
        fails with an error body (no usage) → tokens stay 0, calls == 1."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {}
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                # 3 попытки с backoff (2+4 с) — таймаут клиента больше
                # суммарной задержки, чтобы адаптер успел ответить 502.
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100},
                                  timeout=10)
                assert resp["status"] == 502  # все 3 попытки исчерпаны
                attempts = len(fake_backend.requests)
                assert attempts == 3  # было три HTTP-запроса к бэкенду
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["calls"] == 1
                assert rows[0]["input_tokens"] == 0
                assert rows[0]["output_tokens"] == 0
            finally:
                server.shutdown()

    def test_strict_invalid_model_not_recorded(self, fake_backend):
        """Rejected model (400) must not be recorded in the usage table."""
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        fake_backend.completions_response = {}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "unknown-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 400
                from backend_adapter import model_usage as mu
                assert mu.usage_snapshot() == []
            finally:
                server.shutdown()

    def test_flag_off_records_calls_no_tokens(self, fake_backend):
        """ADAPTER_MODEL_USAGE_ENABLE=0 → счётчик обращений растёт, токены
        не накапливаются (гейт add_usage_tokens): строка есть, calls==1,
        input/output==0 даже при usage в ответе бэкенда."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = False
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 34},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert len(rows) == 1
                assert rows[0]["calls"] == 1
                assert rows[0]["input_tokens"] == 0
                assert rows[0]["output_tokens"] == 0
            finally:
                server.shutdown()

    def test_tool_result_content_block_unconditional(self, fake_backend, capsys):
        """[TOOL_RESULT] content=… печатается БЕЗУСЛОВНО (флага
        ADAPTER_DEBUG_TOOLS больше нет — удалён реформой v0.8.6):
        tool_result в user-сообщении даёт content-блок в консоли через
        реальный logger._dr (не замокан), независимо от значения
        (отсутствующего) ADAPTER_DEBUG_TOOLS."""
        from backend_adapter import config, server as server_mod
        from backend_adapter.logger import _d as real_d, _dr as real_dr
        config.ADAPTER_SENSITIVE_LOGGING_ENABLE = True

        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend, mock_logger=False)
            # Реальные logger-хелперы печатают в stdout — восстанавливаем
            # оригиналы, которые _setup_adapter(mock_logger=False) не тронул.
            server_mod._d = real_d
            server_mod._dr = real_dr
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={
                        "model": "test-model",
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "result of the tool:"},
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_abc123",
                                    "content": "The temperature is 21 C.",
                                },
                            ],
                        }],
                        "max_tokens": 100,
                    },
                )
                assert resp["status"] == 200
                out = capsys.readouterr().out
                assert "[TOOL_RESULT] content=" in out
                assert "The temperature is 21 C." in out
            finally:
                server.shutdown()


# ===========================================================================
# Входные эндпоинты роутинга (v0.9.0): /v1/chat/completions и /v1/responses
# ===========================================================================

class TestInputEndpoints(ServerSetupMixin):
    """Новые входные POST-эндпоинты адаптера. TARGET-константы config
    выставляются прямым присваиванием (как runtime). Пробы эндпойнтов сняты
    в v0.9.9: маршрут выбирается всегда (disabled только при TARGET=none),
    запрос уходит в бэкенд. Дефолты conftest (v1.0.0) — zero-config:
    ВСЕ три входа принимаются и ведут к chat completions
    (/v1/messages — конвертация, /v1/chat/completions — дословная копия,
    /v1/responses — конвертация)."""

    def _enable(self, **targets: str) -> None:
        """Включить входы: установить TARGET-константы config."""
        from backend_adapter import config as cfg
        for var, value in targets.items():
            setattr(cfg, f"ADAPTER_{var.upper()}_TARGET", value)

    # -- нулевой конфиг: все три входа принимаются ------------------------

    def test_new_inputs_enabled_by_default(self, fake_backend):
        """Дефолт (v1.0.0): оба новых входа принимаются и уходят в бэкенд.

        /v1/chat/completions — дословная копия (completions→completions):
        ответ бэкенда отдаётся как есть. /v1/responses — конвертация
        responses→completions: ответ — Responses-объект. Оба запроса уходят
        на /v1/chat/completions бэкенда.
        """
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                # /v1/chat/completions: дословная копия E→E
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model", "messages": []},
                )
                assert resp["status"] == 200
                assert json.loads(resp["body"]) == fake_backend.completions_response
                # /v1/responses: конвертация → Responses-объект
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={
                        "model": "test-model",
                        "instructions": "Be terse.",
                        "input": [{"type": "message", "role": "user", "content": "Hi"}],
                    },
                )
                assert resp["status"] == 200
                assert json.loads(resp["body"])["object"] == "response"
                # оба запроса ушли на вход бэкенда chat completions
                posts = [p for p, _m, _b in fake_backend.requests if _m == "POST"]
                assert posts == ["/v1/chat/completions"] * 2
                # messages-дефолт жив: конвертация работает
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                )
                assert resp["status"] == 200
            finally:
                server.shutdown()

    def test_new_inputs_explicitly_disabled(self, fake_backend):
        """TARGET=none (явное выключение): POST на вход → 404 «disabled»."""
        self._enable(completions="none", responses="none")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                for path, env in (("/v1/chat/completions", "ADAPTER_COMPLETIONS_TARGET"),
                                  ("/v1/responses", "ADAPTER_RESPONSES_TARGET")):
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", path,
                        body={"model": "test-model", "messages": []},
                    )
                    assert resp["status"] == 404
                    # Точное равенство текста ошибки (v0.9.4): substring
                    # пропускал дублирование префикса ADAPTER_.
                    assert json.loads(resp["body"])["error"] == (
                        f"endpoint is disabled ({env}=none)"
                    )
            finally:
                server.shutdown()

    # -- /v1/chat/completions (passthrough E→E) ---------------------------

    def test_completions_passthrough_non_stream(self, fake_backend):
        """ADAPTER_COMPLETIONS_TARGET=passthrough + поддержка бэкендом
        /v1/chat/completions: тело уходит дословно (только model → resolved),
        ответ бэкенда отдаётся дословно, usage — prompt/completion."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(completions="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat123",
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "Hello"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model", "messages": [{"role": "user", "content": "Hi"}]},
                )
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                # дословный ответ бэкенда
                assert data == fake_backend.completions_response
                # запрос ушёл на /v1/chat/completions с resolved model
                assert len(fake_backend.requests) == 1
                path, method, body = fake_backend.requests[0]
                assert path == "/v1/chat/completions"
                sent = json.loads(body)
                assert sent["model"] == "test-model"
                assert sent["messages"] == [{"role": "user", "content": "Hi"}]
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 5
                assert rows[0]["output_tokens"] == 7
            finally:
                server.shutdown()

    # -- /v1/responses (passthrough E→E) ---------------------------------

    def test_responses_passthrough_non_stream(self, fake_backend):
        """ADAPTER_RESPONSES_TARGET=passthrough + поддержка бэкендом
        /v1/responses: дословный passthrough, usage — input/output."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(responses="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.responses_response = {
            "id": "resp_1",
            "model": "test-model",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hello"}]}],
            "usage": {"input_tokens": 11, "output_tokens": 22},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model", "input": [{"role": "user", "content": "Hi"}]},
                )
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                assert data == fake_backend.responses_response
                assert len(fake_backend.requests) == 1
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/responses"
                sent = json.loads(body)
                assert sent["model"] == "test-model"
                assert sent["input"] == [{"role": "user", "content": "Hi"}]
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 11
                assert rows[0]["output_tokens"] == 22
            finally:
                server.shutdown()

    # -- convert messages→messages (TARGET=messages) ----------------------

    def test_messages_passthrough_when_target_messages(self, fake_backend):
        """ADAPTER_MESSAGES_TARGET=messages + поддержка /v1/messages: прямое
        преобразование messages→messages (сортировка system) — запрос уходит
        на /v1/messages, а не конвертируется в completions; антропик-поля
        сохраняются, ответ — дословно."""
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        # /v1/messages на fake-бэкенде отвечает 200 без тела (extra_post_paths);
        # суть теста — маршрут: запрос ушёл на /v1/messages дословно (а не
        # конвертирован в /v1/chat/completions).
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            # /v1/messages на fake-бэкенде — 200 без тела через extra_post_paths
            fake_backend.extra_post_paths = {"/v1/messages": 200}
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                )
                assert resp["status"] == 200
                # запрос ушёл НА /v1/messages дословно (без конвертации)
                assert len(fake_backend.requests) == 1
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/messages"
                sent = json.loads(body)
                assert sent["model"] == "test-model"
                assert "max_tokens" in sent  # антропик-поле не вычищено
            finally:
                server.shutdown()

    # -- convert messages→messages: system переносится в начало (v0.9.2) --

    def test_messages_passthrough_system_reordered(self, fake_backend):
        """ADAPTER_MESSAGES_TARGET=messages (convert messages→messages):
        system-сообщения, разбросанные по диалогу, переносятся в начало (без
        склейки), чтобы бэкенд с Jinja-шаблоном (raise_exception 'System
        message must be at the beginning') не упал 400. Остальное тело — как
        пришло (единственное преобразование — сортировка)."""
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            fake_backend.extra_post_paths = {"/v1/messages": 200}
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "max_tokens": 100,
                          "messages": [
                              {"role": "user", "content": "Хелло"},
                              {"role": "system", "content": "Правила"},
                              {"role": "user", "content": "Пока"},
                          ]},
                )
                assert resp["status"] == 200
                assert len(fake_backend.requests) == 1
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/messages"
                sent = json.loads(body)
                # system — первым; остальные роли сохраняют относительный порядок
                assert sent["messages"][0]["role"] == "system"
                assert sent["messages"][0]["content"] == "Правила"
                roles = [m["role"] for m in sent["messages"]]
                assert roles == ["system", "user", "user"]
                assert sent["messages"][1]["content"] == "Хелло"
                assert sent["messages"][2]["content"] == "Пока"
                # антропик-поля не вычищены (не конвертация), model/маппинг применён
                assert sent["model"] == "test-model"
                assert "max_tokens" in sent
            finally:
                server.shutdown()

    def test_messages_passthrough_system_first_unchanged(self, fake_backend):
        """Если system уже первым — тело уходит дословно (без перестановки)."""
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            fake_backend.extra_post_paths = {"/v1/messages": 200}
            try:
                body = {"model": "test-model",
                        "messages": [
                            {"role": "system", "content": "rules"},
                            {"role": "user", "content": "Hi"},
                        ],
                        "max_tokens": 100}
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages", body=body)
                assert resp["status"] == 200
                sent = json.loads(fake_backend.requests[0][2])
                assert [m["role"] for m in sent["messages"]] == ["system", "user"]
            finally:
                server.shutdown()

    def test_messages_passthrough_stream_system_reordered(self, fake_backend):
        """messages→messages + stream=true: нормализация system в начало
        применяется и к стрим-запросу (тело запроса уходит до SSE-релея)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.sse_lines = [
            b'data: {"type": "message_start", "message": {"role": "assistant", "content": []}}\n\n',
            b'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}\n\n',
            b'data: {"type": "message_stop"}\n\n',
        ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "max_tokens": 100,
                          "stream": True,
                          "messages": [
                              {"role": "user", "content": "first"},
                              {"role": "system", "content": "rules"},
                          ]},
                )
                assert resp["status"] == 200
                # запрос на бэкенд ушёл с system первым
                assert len(fake_backend.requests) == 1
                assert fake_backend.requests[0][0] == "/v1/messages"
                sent = json.loads(fake_backend.requests[0][2])
                assert sent["messages"][0]["role"] == "system"
                assert sent["messages"][1]["role"] == "user"
            finally:
                server.shutdown()

    # -- passthrough messages (TARGET=passthrough): дословно, без сортировки --

    def test_messages_passthrough_value_is_verbatim(self, fake_backend):
        """ADAPTER_MESSAGES_TARGET=passthrough (в отличие от TARGET=messages —
        convert): тело уходит на /v1/messages ДОСЛОВНО, включая порядок
        messages — system НЕ переставляется (никакого преобразования)."""
        self._enable(messages="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            fake_backend.extra_post_paths = {"/v1/messages": 200}
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "max_tokens": 100,
                          "messages": [
                              {"role": "user", "content": "Хелло"},
                              {"role": "system", "content": "Правила"},
                              {"role": "user", "content": "Пока"},
                          ]},
                )
                assert resp["status"] == 200
                assert len(fake_backend.requests) == 1
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/messages"
                sent = json.loads(body)
                # порядок ролей НЕ изменён (system остался в середине)
                assert [m["role"] for m in sent["messages"]] == [
                    "user", "system", "user"
                ]
                assert sent["messages"][1]["content"] == "Правила"
                # антропик-поля не вычищены (не конвертация)
                assert "max_tokens" in sent
            finally:
                server.shutdown()

    # -- маршрут всегда оптимистичен (v0.9.9: пробы сняты) ----------------

    def test_completions_passthrough_goes_to_backend(self, fake_backend):
        """TARGET=passthrough: пробы нет — маршрут не проверяется заранее,
        запрос уходит в бэкенд дословно. Неверный эндпойнт фиксируется по
        факту: ошибка бэкенда отдаётся клиенту как есть, адаптер 502 не
        синтезирует."""
        self._enable(completions="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"message": "unknown endpoint"}}
        fake_backend.completions_status = 404
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model", "messages": []},
                )
                assert resp["status"] == 404  # ответ бэкенда, не 502 адаптера
                assert "unknown endpoint" in resp["body"]
                assert len(fake_backend.requests) == 1  # запрос дошёл до бэкенда
            finally:
                server.shutdown()

    # -- strict-модель на новых входах ------------------------------------

    def test_strict_models_on_completions_input(self, fake_backend):
        """strict-проверка модели работает и на новом входе: неизвестная
        модель → 400 ДО роутинга/бэкенда."""
        self._enable(completions="passthrough")
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "unknown-model", "messages": []},
                )
                assert resp["status"] == 400
                assert "not available" in resp["body"]
                assert fake_backend.requests == []
            finally:
                server.shutdown()

    # -- SSE-релей (passthrough-стрим) ------------------------------------

    def test_completions_passthrough_stream_relay(self, fake_backend):
        """ADAPTER_COMPLETIONS_TARGET=passthrough + stream=true: поток
        бэкенда передаётся клиенту ДОСЛОВНО (SSE-релей E→E, без
        конвертации в антропик-события), usage — из финального чанка."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(completions="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.sse_lines = [
            'data: {"choices": [{"delta": {"content": "Hello"}}]}\n\n',
            'data: {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 4, "completion_tokens": 6}}\n\n',
            "data: [DONE]\n\n",
        ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "stream": True},
                )
                assert resp["status"] == 200
                # поток ушёл дословно, [OI]-формат не тронут
                assert "event: message_start" not in resp["body"]
                assert "message_stop" not in resp["body"]
                for line in fake_backend.sse_lines:
                    assert line in resp["body"]
                # usage из финального чанка попал в учёт
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 4
                assert rows[0]["output_tokens"] == 6
            finally:
                server.shutdown()

    def test_responses_passthrough_stream_relay_usage(self, fake_backend):
        """responses-стрим: usage читается из вложенного response.usage
        события response.completed (не верхнеуровневого usage)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(responses="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.sse_lines = [
            b'data: {"type": "response.output_text.delta", "delta": "Hi"}\n\n',
            b'data: {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 9}}}\n\n',
        ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model",
                          "input": [{"role": "user", "content": "Hi"}],
                          "stream": True},
                )
                assert resp["status"] == 200
                # поток дословно (ни одного антропик-события)
                assert "message_start" not in resp["body"]
                assert "response.completed" in resp["body"]
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 3
                assert rows[0]["output_tokens"] == 9
            finally:
                server.shutdown()

    # -- convert responses→completions (TARGET=completions, v0.9.7) --------

    def test_responses_to_completions_non_stream(self, fake_backend):
        """ADAPTER_RESPONSES_TARGET=completions + поддержка /v1/chat/completions:
        тело Responses конвертируется в messages (instructions → system
        первым), уходит на /v1/chat/completions, ответ completions
        конвертируется обратно в Responses-объект; usage — input/output."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1",
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "Hello"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 22},
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={
                        "model": "test-model",
                        "instructions": "Be terse.",
                        "input": [{"type": "message", "role": "user", "content": "Hi"}],
                    },
                )
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                # ответ — Responses-объект, а не сырой completions
                assert data["object"] == "response"
                assert data["status"] == "completed"
                assert data["model"] == "test-model"
                assert data["output"][0]["type"] == "message"
                assert data["output"][0]["content"][0]["text"] == "Hello"
                assert data["usage"]["input_tokens"] == 11
                assert data["usage"]["output_tokens"] == 22
                # запрос ушёл на /v1/chat/completions в формате messages
                assert len(fake_backend.requests) == 1
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/chat/completions"
                sent = json.loads(body)
                assert sent["model"] == "test-model"
                assert sent["messages"][0] == {"role": "system", "content": "Be terse."}
                assert sent["messages"][1] == {"role": "user", "content": "Hi"}
                # usage учтён в таблице Models in use
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 11
                assert rows[0]["output_tokens"] == 22
            finally:
                server.shutdown()

    def test_responses_to_completions_stream(self, fake_backend):
        """TARGET=completions + stream=true: completions-SSE бэкенда
        конвертируется в поток событий Responses API (response.created /
        output_text.delta / response.completed), а не релеится дословно."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_MODEL_USAGE_ENABLE = True
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.sse_lines = [
            'data: {"choices": [{"delta": {"content": "Hel"}}]}\n\n',
            'data: {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]}\n\n',
            'data: {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 5, "completion_tokens": 7}}\n\n',
            "data: [DONE]\n\n",
        ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={
                        "model": "test-model",
                        "input": [{"type": "message", "role": "user", "content": "Hi"}],
                        "stream": True,
                    },
                )
                assert resp["status"] == 200
                # поток — Responses-события, не completions-чанки
                assert "response.created" in resp["body"]
                assert "response.output_text.delta" in resp["body"]
                assert "response.output_text.done" in resp["body"]
                assert "response.completed" in resp["body"]
                assert '"Hel"' in resp["body"]
                # запрос ушёл на /v1/chat/completions со stream=true
                path, _method, body = fake_backend.requests[0]
                assert path == "/v1/chat/completions"
                sent = json.loads(body)
                assert sent["stream"] is True
                from backend_adapter import model_usage as mu
                rows = mu.usage_snapshot()
                assert rows[0]["input_tokens"] == 5
                assert rows[0]["output_tokens"] == 7
            finally:
                server.shutdown()

    def test_responses_to_completions_session_route(self, fake_backend):
        """Строка таблицы Sessions показывает маршрут
        «convert responses→completions»."""
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1",
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model",
                          "input": [{"role": "user", "content": "Hi"}]},
                    headers={"X-Claude-Code-Session-Id": "sess-rc"},
                )
                assert resp["status"] == 200
                from backend_adapter import session_registry
                rows = session_registry.sessions_snapshot()
                assert rows[0]["route"] == "convert responses→completions"
            finally:
                server.shutdown()

    def test_responses_to_completions_model_switch(self, fake_backend):
        """«/model <имя>» при TARGET=completions: команда перехватывается ДО
        бэкенда (никакого POST к нему), ответ — синтетический ack, строка
        сессии с route=model_switch."""
        from backend_adapter import session_settings
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model",
                          "stream": False,
                          "input": [{"role": "user", "content": "/model qwen3-coder"}]},
                    headers={"X-Claude-Code-Session-Id": "sess-sw"},
                )
                assert resp["status"] == 200
                data = json.loads(resp["body"])
                assert data["object"] == "response"
                assert "qwen3-coder" in data["output"][0]["content"][0]["text"]
                # реальный бэкенд не вызывался
                assert fake_backend.requests == []
                # оверрайд сохранён для сессии
                assert session_settings.model_override("sess-sw") == "qwen3-coder"
                from backend_adapter import session_registry
                rows = session_registry.sessions_snapshot()
                assert rows[0]["route"] == "model_switch"
                assert rows[0]["model"] == "qwen3-coder"
            finally:
                session_settings.clear_session("sess-sw")
                server.shutdown()

    def test_responses_to_completions_goes_to_backend(self, fake_backend):
        """TARGET=completions: пробы нет — конвертированный запрос уходит в
        бэкенд, ошибка эндпойнта приходит от бэкенда как есть (не 502)."""
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"message": "unknown endpoint"}}
        fake_backend.completions_status = 404
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model",
                          "input": [{"role": "user", "content": "Hi"}]},
                )
                assert resp["status"] == 404  # ответ бэкенда, не 502 адаптера
                assert "unknown endpoint" in resp["body"]
                assert len(fake_backend.requests) == 1
            finally:
                server.shutdown()


# ===========================================================================
# Адаптивный ретрай при reasoning_budget_exhausted (v0.9.9)
# ===========================================================================

_REASONING_ERR = {
    "error": {
        "message": "весь заданный вами max_tokens ушёл на внутренние рассуждения",
        "type": "reasoning_budget_exhausted",
        "code": 502,
    }
}
_OK_COMPLETIONS = {
    "id": "chat1",
    "model": "test-model",
    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4},
}


class TestReasoningBudgetRetry(ServerSetupMixin):
    """502 `reasoning_budget_exhausted` → подъём max_tokens и повтор БЕЗ
    обычного backoff; счётчик подъёмов свой (ADAPTER_REASONING_RETRY)."""

    def _enable(self, **targets: str) -> None:
        from backend_adapter import config as cfg
        for var, value in targets.items():
            setattr(cfg, f"ADAPTER_{var.upper()}_TARGET", value)

    @staticmethod
    def _sent_bodies(fake_backend):
        return [json.loads(body) for _p, _m, body in fake_backend.requests]

    def test_bump_then_success(self, fake_backend):
        """Первый ответ — reasoning_budget_exhausted, второй — 200: клиент
        получает 200, а max_tokens второго запроса больше первого."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_statuses = [(502, _REASONING_ERR), (200, _OK_COMPLETIONS)]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                )
                assert resp["status"] == 200
                sent = self._sent_bodies(fake_backend)
                assert len(sent) == 2
                assert sent[0]["max_tokens"] == 100
                # max(100 * 4, ADAPTER_REASONING_MIN_TOKENS=8192) = 8192
                assert sent[1]["max_tokens"] == 8192
            finally:
                server.shutdown()

    def test_exhausted_bumps_return_502(self, fake_backend):
        """Все ответы — reasoning_budget_exhausted: число запросов ограничено
        ADAPTER_RETRY (повтор идёт в том же цикле попыток), клиент — 502."""
        from backend_adapter import server as server_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = _REASONING_ERR
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            with mock.patch.object(server_mod, "ADAPTER_REASONING_RETRY", 2):
                with mock.patch.object(server_mod, "ADAPTER_RETRY", 3):
                    try:
                        resp = _send_http(
                            "127.0.0.1", server.port, "POST", "/v1/messages",
                            body={"model": "test-model",
                                  "messages": [{"role": "user", "content": "Hi"}],
                                  "max_tokens": 100},
                        )
                        assert resp["status"] == 502
                        sent = self._sent_bodies(fake_backend)
                        # 3 попытки: 1-я без подъёма, 2-я и 3-я с подъёмом
                        # (счётчик < ADAPTER_REASONING_RETRY=2).
                        assert len(sent) == 3
                        assert [b["max_tokens"] for b in sent] == [100, 8192, 32768]
                    finally:
                        server.shutdown()

    def test_no_bump_on_last_attempt(self, fake_backend, capsys):
        """На последней попытке подъём не делается даже при свободном счётчике:
        повторять некуда, а правка тела попала бы в `.err` как неотправленная."""
        from backend_adapter import server as server_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = _REASONING_ERR
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            # Счётчика хватает на все попытки — ограничителем работает ровно
            # страховка attempt < ADAPTER_RETRY.
            with mock.patch.object(server_mod, "ADAPTER_REASONING_RETRY", 5):
                with mock.patch.object(server_mod, "ADAPTER_RETRY", 2):
                    try:
                        resp = _send_http(
                            "127.0.0.1", server.port, "POST", "/v1/messages",
                            body={"model": "test-model",
                                  "messages": [{"role": "user", "content": "Hi"}],
                                  "max_tokens": 100},
                        )
                        assert resp["status"] == 502
                        sent = self._sent_bodies(fake_backend)
                        assert [b["max_tokens"] for b in sent] == [100, 8192]
                        # Ровно один подъём (на 1-й попытке): на 2-й — страховка.
                        bumps = [
                            ln
                            for ln in capsys.readouterr().out.splitlines()
                            if "[RETRY] reasoning budget exhausted" in ln
                        ]
                        assert len(bumps) == 1
                    finally:
                        server.shutdown()

    def test_disabled_by_zero(self, fake_backend):
        """ADAPTER_REASONING_RETRY=0 — прежнее поведение: подъёма нет."""
        from backend_adapter import server as server_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = _REASONING_ERR
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            with mock.patch.object(server_mod, "ADAPTER_REASONING_RETRY", 0):
                with mock.patch.object(server_mod, "ADAPTER_RETRY", 1):
                    try:
                        resp = _send_http(
                            "127.0.0.1", server.port, "POST", "/v1/messages",
                            body={"model": "test-model",
                                  "messages": [{"role": "user", "content": "Hi"}],
                                  "max_tokens": 100},
                        )
                        assert resp["status"] == 502
                        sent = self._sent_bodies(fake_backend)
                        assert len(sent) == 1
                        assert sent[0]["max_tokens"] == 100
                    finally:
                        server.shutdown()

    def test_other_502_body_not_bumped(self, fake_backend):
        """502 с ДРУГИМ телом (не reasoning_budget_exhausted) подъёма не даёт."""
        from backend_adapter import server as server_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"type": "internal_error"}}
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            with mock.patch.object(server_mod, "ADAPTER_RETRY", 1):
                try:
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": "test-model",
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                    )
                    assert resp["status"] == 502
                    sent = self._sent_bodies(fake_backend)
                    assert len(sent) == 1
                    assert sent[0]["max_tokens"] == 100
                finally:
                    server.shutdown()

    def test_passthrough_tract_bumps(self, fake_backend):
        """Тот же механизм в passthrough-тракте (E→E): тело правится, второй
        запрос уходит с поднятым max_tokens."""
        self._enable(completions="passthrough")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_statuses = [(502, _REASONING_ERR), (200, _OK_COMPLETIONS)]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                )
                assert resp["status"] == 200
                sent = self._sent_bodies(fake_backend)
                assert len(sent) == 2
                assert sent[0]["max_tokens"] == 100
                assert sent[1]["max_tokens"] == 8192
            finally:
                server.shutdown()

    def test_responses_to_completions_tract_bumps(self, fake_backend):
        """Механизм в тракте responses→completions.

        Клиентский `max_tokens` в Responses-теле не используется (там
        `max_output_tokens`), поэтому тело к бэкенду уходит с дефолтом
        санитайзера 8192 — подъём идёт от него: 8192 -> 32768.
        """
        self._enable(responses="completions")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_statuses = [(502, _REASONING_ERR), (200, _OK_COMPLETIONS)]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/responses",
                    body={"model": "test-model",
                          "input": [{"role": "user", "content": "Hi"}],
                          "max_output_tokens": 100},
                )
                assert resp["status"] == 200
                sent = self._sent_bodies(fake_backend)
                assert len(sent) == 2
                assert sent[0]["max_tokens"] == 8192
                assert sent[1]["max_tokens"] == 32768
            finally:
                server.shutdown()


# ===========================================================================
# Учёт сессий (v0.9.2): реестр session_registry заполняется в do_POST
# ===========================================================================

class TestSessionAccounting(ServerSetupMixin):
    """Точки учёта таблицы WEBUI «Sessions»: register после routing.decide
    (включая reject/disabled) и в 400-ветках до него (пустой кортеж);
    record_error — из общих _send_json/_send_raw по финальному статусу >= 400
    (no-op для незарегистрированной сессии). Ключ строки — кортеж
    (session, agent, model, backend, route): смена модели/маршрута даёт
    новую строку, возврат к прежнему кортежу — ту же (calls++)."""

    def _enable(self, **targets: str) -> None:
        from backend_adapter import config as cfg
        for var, value in targets.items():
            setattr(cfg, f"ADAPTER_{var.upper()}_TARGET", value)

    def _sessions(self):
        from backend_adapter import session_registry
        return session_registry.sessions_snapshot()

    def test_session_registered_with_route(self, fake_backend):
        """Запрос convert messages→messages: строка сессии с
        agent/model/backend/route."""
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.extra_post_paths = {"/v1/messages": 200}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"X-Claude-Code-Session-Id": "sess-abc",
                             "User-Agent": "claude-cli/2.1.236 (external, cli)"},
                )
                assert resp["status"] == 200
                rows = self._sessions()
                assert len(rows) == 1
                row = rows[0]
                assert row["session"] == "sess-abc"
                # агент — User-Agent до первого пробела
                assert row["agent"] == "claude-cli/2.1.236"
                assert row["model"] == "test-model"
                assert row["backend"] == "test"
                assert row["route"] == "convert messages→messages"
                assert row["calls"] == 1
                assert row["errors"] == 0
            finally:
                server.shutdown()

    # ── Session id: список заголовков-кандидатов (v0.9.4) ──

    def test_session_from_opencode_header(self, fake_backend):
        """QwenCode шлёт id не в [CC]-заголовке: id берётся из второго
        кандидата дефолтного списка, а не подменяется на «unknown»."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"x-opencode-session": "261d9bea-eefd-44f8-aa6d-d2d3b210ad90",
                             "User-Agent": "QwenCode/0.23.2 (darwin; arm64)"},
                )
                assert resp["status"] == 200
                row = self._sessions()[0]
                assert row["session"] == "261d9bea-eefd-44f8-aa6d-d2d3b210ad90"
                assert row["agent"] == "QwenCode/0.23.2"
            finally:
                server.shutdown()

    def test_both_session_headers_first_wins(self, fake_backend):
        """Оба заголовка заданы — побеждает ПЕРВЫЙ в списке
        (X-Claude-Code-Session-Id), значение второго игнорируется."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"X-Claude-Code-Session-Id": "sess-first",
                             "x-opencode-session": "sess-second"},
                )
                assert resp["status"] == 200
                assert self._sessions()[0]["session"] == "sess-first"
            finally:
                server.shutdown()

    def test_custom_session_header_list(self, fake_backend):
        """ADAPTER_SESSION_HEADER=x-opencode-session: [CC]-заголовок больше не
        читается, id берётся только из явно указанного."""
        from backend_adapter import config as cfg
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        old = cfg.ADAPTER_SESSION_HEADER
        cfg.ADAPTER_SESSION_HEADER = "x-opencode-session"
        try:
            with fake_backend:
                server = self._setup_adapter(fake_backend)
                try:
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": "test-model",
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"X-Claude-Code-Session-Id": "sess-ignored",
                                 "x-opencode-session": "sess-opencode"},
                    )
                    assert resp["status"] == 200
                    assert self._sessions()[0]["session"] == "sess-opencode"
                finally:
                    server.shutdown()
        finally:
            cfg.ADAPTER_SESSION_HEADER = old

    def test_no_session_header_is_unknown(self, fake_backend):
        """Ни одного заголовка-кандидата → session == «unknown» (штатный
        фолбэк, не падение)."""
        from backend_adapter import session_log as session_log_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"User-Agent": "curl/8.0"},
                )
                assert resp["status"] == 200
                assert self._sessions()[0]["session"] == session_log_mod.UNKNOWN_SESSION_ID
            finally:
                server.shutdown()

    # ── Session id: JSON-заголовки (Codex CLI, v0.9.4) ──

    _CODEX_METADATA = (
        '{"installation_id":"4b895ef6-f5d3-4694-bc42-9a4df0fe23a9",'
        '"session_id":"01a09245-ca32-7343-a9a7-3a4c879ede7b",'
        '"thread_id":"01a09245-ca32-7343-a9a7-3a4c879ede7b",'
        '"request_kind":"turn"}'
    )

    def test_session_from_codex_json_header(self, fake_backend):
        """Codex CLI шлёт id внутри JSON-заголовка x-codex-turn-metadata:
        кандидат «Имя:ключ» разбирает значение и берёт session_id."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"x-codex-turn-metadata": self._CODEX_METADATA,
                             "User-Agent": "codex_cli_rs/0.20.0"},
                )
                assert resp["status"] == 200
                assert self._sessions()[0]["session"] == \
                    "01a09245-ca32-7343-a9a7-3a4c879ede7b"
            finally:
                server.shutdown()

    def test_codex_json_header_bad_value_is_unknown(self, fake_backend):
        """Битый JSON / отсутствие ключа / нестроковое значение → кандидат
        пропускается, сессия остаётся «unknown» (не падение)."""
        from backend_adapter import session_log as session_log_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        bad_values = [
            "not-json-at-all",
            '{"thread_id":"01a09245-ca32-7343-a9a7-3a4c879ede7b"}',
            '{"session_id":12345}',
        ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                for value in bad_values:
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": "test-model",
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"x-codex-turn-metadata": value},
                    )
                    assert resp["status"] == 200
                assert self._sessions()[0]["session"] == \
                    session_log_mod.UNKNOWN_SESSION_ID
            finally:
                server.shutdown()

    def test_codex_json_header_custom_list(self, fake_backend):
        """ADAPTER_SESSION_HEADER=x-codex-turn-metadata:session_id: читается
        только JSON-кандидат, штатный X-Claude-Code-Session-Id игнорируется."""
        from backend_adapter import config as cfg
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        old = cfg.ADAPTER_SESSION_HEADER
        cfg.ADAPTER_SESSION_HEADER = "x-codex-turn-metadata:session_id"
        try:
            with fake_backend:
                server = self._setup_adapter(fake_backend)
                try:
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": "test-model",
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"X-Claude-Code-Session-Id": "sess-ignored",
                                 "x-codex-turn-metadata": self._CODEX_METADATA},
                    )
                    assert resp["status"] == 200
                    assert self._sessions()[0]["session"] == \
                        "01a09245-ca32-7343-a9a7-3a4c879ede7b"
                finally:
                    server.shutdown()
        finally:
            cfg.ADAPTER_SESSION_HEADER = old

    def test_client_request_id_not_in_default_list(self, fake_backend):
        """x-client-request-id — opt-in (generic per-request заголовок): без
        явного указания в списке он не подменяет сессию, фолбэк «unknown»."""
        from backend_adapter import session_log as session_log_mod
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"x-client-request-id": "01a09245-ca32-7343-a9a7-3a4c879ede7b"},
                )
                assert resp["status"] == 200
                assert self._sessions()[0]["session"] == \
                    session_log_mod.UNKNOWN_SESSION_ID
            finally:
                server.shutdown()

    def test_codex_json_beats_client_request_id(self, fake_backend):
        """Оба codex-заголовка заданы с разными uuid: побеждает JSON-кандидат
        (он раньше в дефолтном списке), x-client-request-id игнорируется."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"x-codex-turn-metadata": self._CODEX_METADATA,
                             "x-client-request-id": "other-request-uuid"},
                )
                assert resp["status"] == 200
                assert self._sessions()[0]["session"] == \
                    "01a09245-ca32-7343-a9a7-3a4c879ede7b"
            finally:
                server.shutdown()

    def test_convert_route_recorded(self, fake_backend):
        """messages→completions (дефолт): route = convert messages→completions."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"X-Claude-Code-Session-Id": "sess-conv"},
                )
                assert resp["status"] == 200
                row = self._sessions()[0]
                assert row["route"] == "convert messages→completions"
            finally:
                server.shutdown()

    def test_error_increments_counter(self, fake_backend):
        """400 валидации (неизвестная модель, strict) → errors +1."""
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        fake_backend.completions_response = {}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "unknown-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"X-Claude-Code-Session-Id": "sess-err"},
                )
                assert resp["status"] == 400
                row = self._sessions()[0]
                assert row["errors"] == 1
                # маршрут не доехал (400 до routing.decide) — model пуст
                assert row["model"] == ""
            finally:
                server.shutdown()

    def test_disabled_increments_errors_and_records_route(self, fake_backend):
        """TARGET=none (disabled) → 404 + строка с route=disabled и errors=1."""
        self._enable(completions="none")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model", "messages": []},
                    headers={"X-Claude-Code-Session-Id": "sess-dis"},
                )
                assert resp["status"] == 404
                row = self._sessions()[0]
                assert row["route"] == "disabled"
                assert row["model"] == "test-model"
                assert row["backend"] == "test"
                assert row["errors"] == 1
            finally:
                server.shutdown()

    def test_repeated_calls_accumulate(self, fake_backend):
        """Повторные обращения одной сессии: calls растёт, строка одна."""
        self._enable(messages="messages")
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.extra_post_paths = {"/v1/messages": 200}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                for _ in range(3):
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": "test-model",
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"X-Claude-Code-Session-Id": "sess-rep"},
                    )
                    assert resp["status"] == 200
                rows = self._sessions()
                assert len(rows) == 1
                assert rows[0]["calls"] == 3
                assert rows[0]["errors"] == 0
            finally:
                server.shutdown()

    def test_model_change_creates_new_row(self, fake_backend):
        """Смена модели агентом в одной сессии → НОВАЯ строка (кортеж иной)."""
        from backend_adapter import config as cfg
        self._enable(messages="messages")
        fake_backend.models_response = {
            "data": [{"id": "test-model"}, {"id": "test-model-2"}]
        }
        fake_backend.extra_post_paths = {"/v1/messages": 200}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            cfg._MODEL_TO_BACKEND["test-model-2"] = ("test", cfg._BACKENDS[0])
            cfg._AVAILABLE_MODELS["test-model-2"] = {"id": "test-model-2"}
            try:
                for model in ("test-model", "test-model-2"):
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": model,
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"X-Claude-Code-Session-Id": "sess-mm",
                                 "User-Agent": "claude-cli/2.1.236"},
                    )
                    assert resp["status"] == 200
                rows = self._sessions()
                assert len(rows) == 2
                assert {r["model"] for r in rows} == {"test-model", "test-model-2"}
                assert all(r["calls"] == 1 for r in rows)
            finally:
                server.shutdown()

    def test_return_to_previous_model_reuses_row(self, fake_backend):
        """m1 → m2 → m1: возврат к прежнему кортежу — ТА ЖЕ строка, calls++."""
        from backend_adapter import config as cfg
        self._enable(messages="messages")
        fake_backend.models_response = {
            "data": [{"id": "test-model"}, {"id": "test-model-2"}]
        }
        fake_backend.extra_post_paths = {"/v1/messages": 200}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            cfg._MODEL_TO_BACKEND["test-model-2"] = ("test", cfg._BACKENDS[0])
            cfg._AVAILABLE_MODELS["test-model-2"] = {"id": "test-model-2"}
            try:
                for model in ("test-model", "test-model-2", "test-model"):
                    resp = _send_http(
                        "127.0.0.1", server.port, "POST", "/v1/messages",
                        body={"model": model,
                              "messages": [{"role": "user", "content": "Hi"}],
                              "max_tokens": 100},
                        headers={"X-Claude-Code-Session-Id": "sess-rt",
                                 "User-Agent": "claude-cli/2.1.236"},
                    )
                    assert resp["status"] == 200
                rows = self._sessions()
                assert len(rows) == 2
                m1 = next(r for r in rows if r["model"] == "test-model")
                assert m1["calls"] == 2
                assert next(
                    r for r in rows if r["model"] == "test-model-2"
                )["calls"] == 1
            finally:
                server.shutdown()

    def test_unknown_path_does_not_create_session(self, fake_backend):
        """404 на не-входной путь строку НЕ создаёт (register после return)."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/embeddings",
                    body={"model": "test-model"},
                    headers={"X-Claude-Code-Session-Id": "sess-404"},
                )
                assert resp["status"] == 404
                assert self._sessions() == []
            finally:
                server.shutdown()

    def test_invalid_json_creates_session_without_route(self, fake_backend):
        """400 «Invalid JSON»: register с пустым кортежем, маршрута нет."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
            try:
                raw = b"{not json"
                sock.sendall(
                    b"POST /v1/messages HTTP/1.0\r\nHost: localhost\r\n"
                    b"X-Claude-Code-Session-Id: sess-badjson\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(raw)).encode() + b"\r\n\r\n" + raw
                )
                response = b""
                while True:
                    try:
                        sock.settimeout(3)
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        response += chunk
                    except socket.timeout:
                        break
                assert b" 400 " in response.split(b"\r\n", 1)[0]
            finally:
                sock.close()
                server.shutdown()
            row = self._sessions()[0]
            assert row["session"] == "sess-badjson"
            assert row["route"] == ""  # до routing.decide не дошли
            assert row["errors"] == 1

class TestErrFileProtocol(ServerSetupMixin):
    """Протокол .err-инцидентов (v0.9.0): финальный 4xx/5xx реального
    прокси-запроса пишет session-<ts>-<safe8>.err в лог-папку (безусловный
    канал — вне ADAPTER_DEBUG_ENABLE/PARTS/TRIM). Тесты ставят путь на
    tmp_path и НЕ мокают write_error_file (mock_err=False)."""

    def _setup(self, fake_backend, tmp_path, mock_logger=True):
        """Настроить сессионные пути на tmp_path и адаптер с живым .err-каналом."""
        from backend_adapter import session_log as session_log_mod
        session_log_mod._DEBUG_IS_DIR = True
        session_log_mod._TRACE_IS_DIR = True
        session_log_mod._DEBUG_PATH = str(tmp_path)
        session_log_mod._TRACE_PATH = str(tmp_path)
        session_log_mod._session_logs.clear()
        session_log_mod._session_file_ts.clear()
        return self._setup_adapter(fake_backend, mock_logger=mock_logger, mock_err=False)

    def _err_files(self, tmp_path):
        return sorted(tmp_path.glob("session-*.err"))

    # -- 400 от бэкенда (не-retry) ---------------------------------------

    def test_backend_400_writes_err_file(self, fake_backend, tmp_path):
        """400-ответ бэкенда → .err создан; не-стрим ветка; тело и запрос полные."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_DEBUG = False  # файловая запись debug выключена — .err всё равно пишется
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"message": "bad request from backend"}}
        fake_backend.completions_status = 400
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 400
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=400" in content
        assert 'model=test-model' in content
        assert "/v1/chat/completions" in content
        # Полный запрос [OI] (out_body) и полная ошибка бэкенда
        assert '"max_tokens": 100' in content
        assert "bad request from backend" in content
        assert "==================== ERROR ====================" in content

    def test_backend_400_stream_writes_err_file(self, fake_backend, tmp_path):
        """400 в стрим-ветке (stream=true, ошибка до начала потока) → .err."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"message": "stream denied"}}
        fake_backend.completions_status = 400
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100,
                                        "stream": True})
                assert resp["status"] == 400
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=400" in content
        assert "stream denied" in content

    # -- 502 после ретраев -------------------------------------------------

    def test_backend_502_retries_writes_err_file(self, fake_backend, tmp_path):
        """502 (3 попытки с backoff) → .err один (финальный инцидент)."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {"error": {"message": "upstream boom"}}
        fake_backend.completions_status = 502
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100},
                                  timeout=15)
                assert resp["status"] == 502
                assert len(fake_backend.requests) == 3
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1  # один .err на запрос, не на попытку
        assert "final_status=502" in errs[0].read_text(encoding="utf-8")

    # -- успех / локальные 400 адаптера — .err НЕ пишется ------------------

    def test_success_no_err_file(self, fake_backend, tmp_path):
        """200-успех с инвариантом в порядке (первое сообщение system) →
        .err не создан."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "system", "content": "Sys"},
                                                     {"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
            finally:
                server.shutdown()
        assert self._err_files(tmp_path) == []

    def test_success_non_system_first_writes_warn(self, fake_backend, tmp_path):
        """200-успех, но первое сообщение user → WARNING-блок в .err (v0.9.1):
        инвариант конвертации нарушен — пишется безусловно, на успешном ответе."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 200
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        # ERROR-блока нет — только WARNING (запрос прошёл успешно)
        assert "==================== ERROR ====================" not in content
        assert "==================== WARNING ====================" in content
        assert "==================== END WARNING ====================" in content
        assert "final_status" not in content
        assert "model=test-model" in content
        # Полный [OI]-запрос и текст WARN
        assert '"max_tokens": 100' in content
        assert '"role": "user"' in content
        assert "[WARN]" in content
        assert "First message is NOT system" in content

    def test_local_400_writes_err_file(self, fake_backend, tmp_path):
        """400 ДО бэкенда (strict-модель) → .err СОЗДАН (v0.9.5, задача 7):
        любая ошибка, учтённая в таблице Sessions, пишет блок, даже если
        запрос до бэкенда не дошёл. Блок помечен [ADAPTER_ERROR] и несёт
        ВХОДЯЩЕЕ тело запроса агента; backend_url у него нет.

        Не-входной GET /unknown 404 строки в таблице не создаёт — .err от него
        не появляется (проверяем по единственному файлу и его содержимому)."""
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        fake_backend.completions_response = {}
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "GET", "/unknown")
                assert resp["status"] == 404
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "unknown-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 400
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=400" in content
        assert "[ADAPTER_ERROR]" in content
        assert "is not available" in content
        # [REQUEST] — входящее тело запроса агента (не исходящее к бэкенду)
        assert '"model": "unknown-model"' in content
        assert "backend_url" not in content

    def test_err_file_redacts_by_default(self, fake_backend, tmp_path):
        """Санитайзер .err по умолчанию (SENSITIVE=0): секреты маскируются."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_SENSITIVE_LOGGING_ENABLE = False
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "error": {"message": "invalid Authorization: Bearer sk-live-abcdef123456"}
        }
        fake_backend.completions_status = 401
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 401
            finally:
                server.shutdown()
        content = self._err_files(tmp_path)[0].read_text(encoding="utf-8")
        assert "sk-live-abcdef123456" not in content
        assert "REDACTED" in content

    def test_err_file_full_at_sensitive_one(self, fake_backend, tmp_path):
        """При SENSITIVE=1 .err несёт полные данные (без redact)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_SENSITIVE_LOGGING_ENABLE = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "error": {"message": "invalid Authorization: Bearer sk-live-abcdef123456"}
        }
        fake_backend.completions_status = 401
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http("127.0.0.1", server.port, "POST", "/v1/messages",
                                  body={"model": "test-model",
                                        "messages": [{"role": "user", "content": "Hi"}],
                                        "max_tokens": 100})
                assert resp["status"] == 401
            finally:
                server.shutdown()
        content = self._err_files(tmp_path)[0].read_text(encoding="utf-8")
        assert "sk-live-abcdef123456" in content
        assert "REDACTED" not in content

    # -- полнота канала (v0.9.7) -------------------------------------------

    def test_local_400_writes_err_without_sessions_table(self, fake_backend, tmp_path):
        """Локальный 400 адаптера (strict-модель) при
        ADAPTER_SESSIONS_TABLE=0: строки в таблице нет (счётчик не ведётся),
        но .err пишется — канал не зависит от таблицы сессий (v0.9.7).

        Раньше полноту канала на этом пути проверял reject-502 маршрута; в
        v0.9.9 маршрут всегда оптимистичен (502-отказа нет), поэтому проверка
        идёт на ближайшем локальном 400 — strict-проверке модели."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_SESSIONS_TABLE = 0
        fake_backend.models_response = {"data": [{"id": "known-model"}]}
        fake_backend.completions_response = {}
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "unknown-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                    headers={"X-Claude-Code-Session-Id": "sess-rej"},
                )
                assert resp["status"] == 400
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=400" in content
        assert "[ADAPTER_ERROR]" in content
        assert "is not available" in content
        # Таблица отключена — строк не появилось (счётчик «Ошибок» не ведётся)
        from backend_adapter import session_registry
        assert session_registry.sessions_snapshot() == []

    def test_models_501_writes_err(self, fake_backend, tmp_path):
        """GET /v1/models до прогрева списка моделей → 501 и .err (v0.9.7)."""
        fake_backend.models_response = {"data": []}
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            from backend_adapter import config as cfg
            cfg._AVAILABLE_MODELS.clear()
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "GET", "/v1/models",
                    headers={"X-Claude-Code-Session-Id": "sess-models"},
                )
                assert resp["status"] == 501
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=501" in content
        assert "[ADAPTER_ERROR]" in content

    def test_unsupported_method_writes_err(self, fake_backend, tmp_path):
        """Неподдерживаемый метод (DELETE) → JSON-501 и .err (v0.9.7), а не
        HTML send_error базового класса."""
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "DELETE", "/v1/messages",
                    headers={"X-Claude-Code-Session-Id": "sess-del"},
                )
                assert resp["status"] == 501
                assert "Unsupported method: DELETE" in resp["body"]
            finally:
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        assert "final_status=501" in errs[0].read_text(encoding="utf-8")

    def test_mid_stream_abort_writes_err(self, fake_backend, tmp_path):
        """Обрыв потока после _start_sse(200) → .err с пометкой mid-stream
        abort и final_status=200 (v0.9.7): заголовки уже ушли, откат на JSON
        невозможен, но инцидент фиксируется."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_COMPLETIONS_TARGET = "passthrough"
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.sse_lines = ['data: {"choices": [{"delta": {"content": "Hi"}}]}\n\n']
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            from backend_adapter import server as server_mod
            orig_relay = server_mod.relay_sse

            def boom(resp, wfile, req_id, inp_fmt):
                raise RuntimeError("backend stream broke")

            server_mod.relay_sse = boom
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/chat/completions",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "stream": True},
                    headers={"X-Claude-Code-Session-Id": "sess-mid"},
                )
                assert resp["status"] == 200
            finally:
                server_mod.relay_sse = orig_relay
                server.shutdown()
        errs = self._err_files(tmp_path)
        assert len(errs) == 1
        content = errs[0].read_text(encoding="utf-8")
        assert "final_status=200" in content
        assert "mid-stream abort" in content
        assert "backend stream broke" in content


class TestLogGatePerSession(ServerSetupMixin):
    """Гейт файловой записи (логи + части) — СЕССИОННЫЙ (v0.9.8, требование 5;
    один флаг — v0.9.10).

    Глобальный ``ADAPTER_DEBUG`` функционал не включает: он лишь попадает в
    СНИМОК новой сессии (``ensure_session``). Здесь канал записи ЖИВОЙ
    (write_debug_json не мокается) и направлен в tmp_path, поэтому проверяется
    реальное появление ``*.parts/*.json`` на диске."""

    def _setup(self, fake_backend, tmp_path):
        from backend_adapter import session_log as session_log_mod
        from backend_adapter import server as server_mod
        session_log_mod._DEBUG_IS_DIR = True
        session_log_mod._DEBUG_PATH = str(tmp_path)
        server = self._setup_adapter(fake_backend)
        # Вернуть настоящий канал: _setup_adapter глушит write_debug_json.
        server_mod.write_debug_json = session_log_mod.write_debug_json
        return server

    def _request(self, server, session_id: str):
        return _send_http(
            "127.0.0.1", server.port, "POST", "/v1/messages",
            body={"model": "test-model",
                  "messages": [{"role": "user", "content": "Hi"}],
                  "max_tokens": 100},
            headers={"X-Claude-Code-Session-Id": session_id},
        )

    def _parts_files(self, tmp_path):
        return sorted(tmp_path.glob("*.parts/*.json"))

    def test_global_log_seeds_new_session(self, fake_backend, tmp_path):
        """Глобально Log=on → НОВАЯ сессия получает его снимком и пишет дампы
        (шаблон для новых сессий)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_DEBUG = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "c1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                assert self._request(server, "sess-parts-on")["status"] == 200
            finally:
                server.shutdown()
        assert self._parts_files(tmp_path), "дампы новой сессии должны появиться"

    def test_session_log_off_beats_global_on(self, fake_backend, tmp_path):
        """Обратный случай: глобально Log=on, но сессия выключила его явно —
        дампов НЕТ (глобальный флаг не включает функционал)."""
        from backend_adapter import config as cfg
        from backend_adapter import session_settings
        cfg.ADAPTER_DEBUG = True
        session_settings.set_config("sess-parts-off", {"ADAPTER_DEBUG": False})
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "c1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                assert self._request(server, "sess-parts-off")["status"] == 200
            finally:
                server.shutdown()
        assert self._parts_files(tmp_path) == []

    def test_session_log_on_writes_without_global(self, fake_backend, tmp_path):
        """Сессионный Log=on при ГЛОБАЛЬНО выключенном — дампы пишутся
        (до v0.9.8 внешний гейт читал глобальный флаг и глушил их)."""
        from backend_adapter import config as cfg
        from backend_adapter import session_settings
        cfg.ADAPTER_DEBUG = False
        session_settings.set_config("sess-parts-local", {"ADAPTER_DEBUG": True})
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "c1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                assert self._request(server, "sess-parts-local")["status"] == 200
            finally:
                server.shutdown()
        assert self._parts_files(tmp_path), "сессионный флаг обязан включить сбор"

    def test_removed_parts_key_alone_writes_nothing(self, fake_backend, tmp_path):
        """Снятый ADAPTER_DEBUG_PARTS (v0.9.10) ничего не включает: при
        выключенном Log сессия с этим ключом дампов не создаёт."""
        from backend_adapter import config as cfg
        from backend_adapter import session_settings
        cfg.ADAPTER_DEBUG = False
        session_settings.set_config("sess-parts-gone", {"ADAPTER_DEBUG_PARTS": True})
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "c1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                assert self._request(server, "sess-parts-gone")["status"] == 200
            finally:
                server.shutdown()
        assert self._parts_files(tmp_path) == []

    def test_no_session_header_writes_nothing(self, fake_backend, tmp_path):
        """Запрос без заголовка сессии дампов не создаёт даже при глобально
        включённом Log (логирование — сессионная функция)."""
        from backend_adapter import config as cfg
        cfg.ADAPTER_DEBUG = True
        fake_backend.models_response = {"data": [{"id": "test-model"}]}
        fake_backend.completions_response = {
            "id": "c1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        with fake_backend:
            server = self._setup(fake_backend, tmp_path)
            try:
                resp = _send_http(
                    "127.0.0.1", server.port, "POST", "/v1/messages",
                    body={"model": "test-model",
                          "messages": [{"role": "user", "content": "Hi"}],
                          "max_tokens": 100},
                )
                assert resp["status"] == 200
            finally:
                server.shutdown()
        assert self._parts_files(tmp_path) == []


class TestBackendBaseFailover(ServerSetupMixin):
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/responses", "/v1/chat/completions"])
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("failure", ["transport", "http", "denied", "midstream"])
    def test_base_failover(self, fake_backend, monkeypatch, path, stream, failure):
        import io
        from urllib.error import HTTPError
        from backend_adapter import config, server as server_mod

        if failure == "midstream" and not stream:
            pytest.skip("Обрыв SSE проверяется только для потока")
        for name in ("MESSAGES", "RESPONSES", "COMPLETIONS"):
            monkeypatch.setattr(config, f"ADAPTER_{name}_TARGET", "completions")
        monkeypatch.setattr(server_mod, "ADAPTER_RETRY", 2)
        fake_backend.completions_response = {
            "id": "chat1", "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        }
        if stream:
            fake_backend.sse_lines = [
                'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]
        with fake_backend:
            server = self._setup_adapter(fake_backend)
            try:
                cfg = config._DEFAULT_BACKEND
                first = "http://primary.invalid"
                cfg.update(base=first, bases=[first, fake_backend.base_url])
                urlopen = server_mod.urllib.request.urlopen
                def open_url(req, **kwargs):
                    if req.full_url.startswith(first) and failure != "midstream":
                        if failure == "transport":
                            raise ConnectionResetError("before headers")
                        code = 503 if failure == "http" else 401
                        raise HTTPError(req.full_url, code, "test", {}, io.BytesIO(b"denied"))
                    if failure == "midstream":
                        return mock.Mock(status=200)
                    return urlopen(req, **kwargs)

                def abort(*args, **kwargs):
                    raise TimeoutError("SSE timed out")

                for name in ("relay_sse", "stream_openai_to_anthropic", "stream_openai_completions_to_responses"):
                    if failure == "midstream":
                        monkeypatch.setattr(server_mod, name, abort)
                with (mock.patch.object(server_mod.urllib.request, "urlopen", side_effect=open_url) as opened,
                      mock.patch.object(server_mod.time, "sleep") as sleep,
                      mock.patch.object(server_mod, "_trace") as trace):
                    reply = _send_http("127.0.0.1", server.port, "POST", path, body={
                        "model": "test-model", "stream": stream, "max_tokens": 100,
                        "input": "Hi", "messages": [{"role": "user", "content": "Hi"}],
                    })
                upstream = "/v1/chat/completions"
                urls = [call.args[0].full_url for call in opened.call_args_list]
                expected = [first + upstream] * (2 if failure == "http" else 1)
                if failure in ("http", "transport"):
                    expected.append(fake_backend.base_url + upstream)
                assert urls == expected
                assert sleep.call_args_list == ([mock.call(2)] if failure == "http" else [])
                assert reply["status"] == (401 if failure == "denied" else 200)
                assert config.active_base("test") == expected[-1].removesuffix(upstream)
                assert [c.kwargs["backend_url"] for c in trace.call_args_list
                        if c.args[2] == "backend_attempt"] == expected
                if failure == "midstream":
                    assert "SSE timed out" in reply["body"]
            finally:
                server.shutdown()
                server.server_close()
                server_mod.urllib.request.urlopen = server_mod._orig_urlopen
