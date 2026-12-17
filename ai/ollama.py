"""Optional local-only Ollama discovery and code analysis."""

from __future__ import annotations

import ast
import json
import logging
import shutil
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_STDLIB_URLOPEN = urllib.request.urlopen


class OllamaError(RuntimeError):
    """Raised when the local Ollama service cannot fulfill a request."""


@dataclass(frozen=True)
class OllamaStatus:
    installed: bool
    running: bool
    models: tuple[str, ...]
    message: str


def _local_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in {
        "localhost", "127.0.0.1", "::1",
    }:
        raise ValueError("Ollama must use a local HTTP address.")
    if parsed.username or parsed.password:
        raise ValueError("Credentials are not supported in the Ollama URL.")
    _ = parsed.port  # raises ValueError if port is invalid
    return base_url.rstrip("/")


def _open_local(request: urllib.request.Request, timeout: float):
    # Preserve monkeypatched urlopen in unit tests; bypass proxies otherwise.
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


class OllamaClient:
    def __init__(self, base_url: str = DEFAULT_OLLAMA_URL, timeout: float = 3.0) -> None:
        self.base_url = _local_base_url(base_url)
        self.timeout = timeout

    def status(self) -> OllamaStatus:
        installed = shutil.which("ollama") is not None
        try:
            request = urllib.request.Request(f"{self.base_url}/api/tags")
            with _open_local(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
            if not isinstance(body, dict):
                return OllamaStatus(
                    installed, False, (), "Ollama returned an invalid model list."
                )
            raw_models = body.get("models", [])
            if not isinstance(raw_models, list):
                return OllamaStatus(
                    installed, False, (), "Ollama returned an invalid model list."
                )
            models = tuple(
                item["name"] for item in raw_models
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            )
        except (
            OSError, urllib.error.URLError, UnicodeError, json.JSONDecodeError, KeyError,
        ):
            message = "Ollama is installed but not running." if installed else "Ollama is not installed."
            return OllamaStatus(installed, False, (), message)
        return OllamaStatus(installed, True, models, "Ollama is running locally.")

    def analyze(self, model: str, code: str, filename: str = "source code") -> str:
        if not model.strip():
            raise ValueError("Choose an Ollama model first.")
        prompt = (
            "Analyze this source code for likely bugs, syntax issues, and unclear "
            "behavior. Do not rewrite the code. Give concise findings only.\n"
            f"File: {filename}\n\n```text\n{code}\n```"
        )
        payload = json.dumps(
            {"model": model, "prompt": prompt, "stream": False}
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _open_local(request, timeout=max(self.timeout, 60)) as response:
                result = json.loads(response.read().decode("utf-8"))
            if not isinstance(result, dict):
                raise OllamaError("Ollama returned an invalid analysis response.")
            answer = result.get("response")
            if not isinstance(answer, str) or not answer.strip():
                raise OllamaError("Ollama returned an empty analysis.")
            return answer.strip()
        except (
            OSError, urllib.error.URLError, UnicodeError, json.JSONDecodeError,
        ) as exc:
            logger.warning("Local Ollama analysis failed: %s", exc)
            raise OllamaError(f"Local Ollama analysis failed: {exc}") from exc


def syntax_errors(filename: str, code: str) -> list[str]:
    """Run built-in syntax checks where CodeFlow has a reliable parser."""
    if filename.casefold().endswith((".py", ".pyw")):
        try:
            ast.parse(code, filename=filename)
        except SyntaxError as exc:
            location = f"line {exc.lineno}" if exc.lineno is not None else "unknown line"
            return [f"{location}: {exc.msg}"]
        return []
    if filename.casefold().endswith(".json"):
        try:
            json.loads(code)
        except json.JSONDecodeError as exc:
            return [f"line {exc.lineno}, column {exc.colno}: {exc.msg}"]
        return []
    return []
