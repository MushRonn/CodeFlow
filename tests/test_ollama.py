from __future__ import annotations

import json

import pytest

from ai.ollama import OllamaClient, OllamaError, syntax_errors


class FakeResponse:
    def __init__(self, value):
        self.payload = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self):
        return self.payload


def test_ollama_status_detects_models_locally(monkeypatch):
    monkeypatch.setattr("ai.ollama.shutil.which", lambda name: "ollama.exe")
    monkeypatch.setattr(
        "ai.ollama.urllib.request.urlopen",
        lambda request, timeout: FakeResponse({"models": [{"name": "qwen2.5-coder"}]}),
    )
    status = OllamaClient().status()
    assert status.installed and status.running
    assert status.models == ("qwen2.5-coder",)


def test_missing_ollama_is_reported_without_failing(monkeypatch):
    monkeypatch.setattr("ai.ollama.shutil.which", lambda name: None)

    def unavailable(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("ai.ollama.urllib.request.urlopen", unavailable)
    status = OllamaClient().status()
    assert not status.installed and not status.running


def test_invalid_ollama_model_response_is_reported(monkeypatch):
    monkeypatch.setattr("ai.ollama.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "ai.ollama.urllib.request.urlopen",
        lambda request, timeout: FakeResponse([]),
    )
    status = OllamaClient().status()
    assert not status.running
    assert "invalid model list" in status.message


def test_client_refuses_nonlocal_urls():
    with pytest.raises(ValueError, match="local HTTP"):
        OllamaClient("https://example.com")


def test_analysis_returns_local_model_response(monkeypatch):
    captured = {}

    def respond(request, timeout):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data)
        return FakeResponse({"response": "Possible off-by-one error."})

    monkeypatch.setattr("ai.ollama.urllib.request.urlopen", respond)
    result = OllamaClient().analyze("local-model", "x = 1", "main.py")
    assert result == "Possible off-by-one error."
    assert captured["url"] == "http://127.0.0.1:11434/api/generate"
    assert "main.py" in captured["body"]["prompt"]
    assert captured["body"]["stream"] is False


def test_invalid_analysis_response_is_explicit(monkeypatch):
    monkeypatch.setattr(
        "ai.ollama.urllib.request.urlopen",
        lambda request, timeout: FakeResponse([]),
    )
    with pytest.raises(OllamaError, match="invalid analysis"):
        OllamaClient().analyze("local-model", "x = 1")


def test_syntax_validation_reports_python_and_json_errors():
    assert syntax_errors("valid.py", "print('ok')") == []
    assert "invalid syntax" in syntax_errors("broken.py", "def (")[0]
    assert syntax_errors("bad.json", "{")


def test_local_base_url_rejects_invalid_port():
    with pytest.raises(ValueError):
        OllamaClient("http://127.0.0.1:notaport")


def test_ollama_bypasses_environment_proxies(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")

    class FakeOpener:
        def __init__(self):
            self.handlers = []

        def open(self, request, timeout=None):
            return FakeResponse({"models": [{"name": "local-test"}]})

    captured_handlers = []

    def fake_build_opener(*handlers):
        captured_handlers.extend(handlers)
        return FakeOpener()

    monkeypatch.setattr("ai.ollama.urllib.request.build_opener", fake_build_opener)
    status = OllamaClient().status()
    assert status.running and status.models == ("local-test",)
    assert any(getattr(h, "proxies", None) == {} for h in captured_handlers)
