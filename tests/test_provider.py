"""Kimi Code and other OpenAI-compatible providers use the same application flow without Orca-only services."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI

from aihawk import llm
from aihawk import session as session_module
from aihawk.apply import Outcome, server_parameters
from aihawk.config import load_config
from aihawk.database import Job
from aihawk.resume_integration import configure_kimi
from aihawk.scoring import fits, question
from aihawk.session import Session
from aihawk.store import Store
from aihawk.telemetry import Telemetry

KIMI_URL = "https://api.kimi.ai/coding/v1"
JOB = Job("g:a:1", "Acme", "Python Engineer", "Singapore", "https://u", "https://u/apply", "Build services")


def kimi_workspace(tmp_path: Path, model: str = "kimi-for-coding") -> Path:
    configure_kimi(tmp_path, model)
    return tmp_path


def test_kimi_configuration_uses_its_own_endpoint_credential_and_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kimi_workspace(tmp_path, "k3.1-pro")
    monkeypatch.setenv("KIMI_API_KEY", "kimi-secret")
    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-secret")
    config = load_config(tmp_path)
    assert config.base_url == KIMI_URL and config.key_env == "KIMI_API_KEY"
    assert config.api_key() == "kimi-secret" and config.key_from_environment()
    assert config.model == config.quick_model == config.decision_model == "k3.1-pro"
    assert config.provider_name == "Kimi Code" and not config.orcarouter


def test_a_session_resolves_a_relative_workspace_for_browser_uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path.parent)
    session = Session(Path(tmp_path.name))
    assert session.workspace.is_absolute()
    assert session.config.data_dir.is_absolute() and session.config.browser_profile.is_absolute()
    session.close()


def test_a_custom_kimi_credential_variable_is_supported(tmp_path: Path) -> None:
    configure_kimi(tmp_path, "kimi-for-coding", key_env="KIMI_CODE_WINDOWS")
    assert load_config(tmp_path).key_env == "KIMI_CODE_WINDOWS"


def test_open_platform_configuration_is_distinct_from_kimi_code(tmp_path: Path) -> None:
    configure_kimi(tmp_path, "kimi-k3.1-pro", open_platform=True)
    config = load_config(tmp_path)
    assert config.base_url == "https://api.moonshot.ai/v1"
    assert config.provider_name == "Kimi Open Platform" and not config.orcarouter


def test_the_client_names_aihawk_and_uses_the_configured_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kimi_workspace(tmp_path)
    monkeypatch.setenv("KIMI_API_KEY", "kimi-secret")
    made: dict[str, Any] = {}

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            made.update(kwargs)

    monkeypatch.setattr(llm, "AsyncOpenAI", FakeClient)
    llm.make_client(load_config(tmp_path))
    assert made["base_url"] == KIMI_URL and made["api_key"] == "kimi-secret"
    assert made["default_headers"]["User-Agent"].startswith("AIHawk/1.0 ")


def test_the_browser_environment_omits_both_provider_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIMI_API_KEY", "kimi-secret")
    monkeypatch.setenv("ORCAROUTER_API_KEY", "orca-secret")
    environment = server_parameters(tmp_path, tmp_path, "KIMI_API_KEY").env
    assert "KIMI_API_KEY" not in environment and "ORCAROUTER_API_KEY" not in environment


def test_a_non_orca_provider_never_calls_the_orca_balance_endpoint(tmp_path: Path) -> None:
    config = load_config(kimi_workspace(tmp_path))

    def forbidden(_: str) -> Any:
        raise AssertionError("Orca balance endpoint called")

    self = SimpleNamespace(config=config, key_client=forbidden)
    assert asyncio.run(Session.credit_left(self, "key")) is None


def test_a_non_orca_application_skips_price_loading_and_charge_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = kimi_workspace(tmp_path)
    (workspace / "cv.md").write_text("synthetic CV", encoding="utf-8")
    session = Session(workspace)
    session._client = SimpleNamespace()  # type: ignore[assignment]
    called: list[str] = []

    class Spend:
        async def load_prices(self, _: Any) -> None:
            called.append("load")

        async def settle(self, _: Any) -> None:
            called.append("settle")

        def since(self, _: Any) -> tuple[float, dict[str, tuple[int, int, int]]]:
            return 0.0, {"kimi-for-coding": (10, 2, 0)}

    monkeypatch.setattr(session_module, "SPEND", Spend())
    store = Store(workspace / "data" / "jobs.db")
    store.add(JOB)
    item = store.get(JOB.id)
    assert item is not None
    used = asyncio.run(session._record(item, "jobs.lever.co", Outcome("submitted", "sent"), (0.0, {})))
    assert called == [] and used["kimi-for-coding"] == (10, 2, 0)
    store.close()
    session.close()


def test_telemetry_names_the_actual_provider(tmp_path: Path, tracked: list[dict[str, Any]]) -> None:
    run = Telemetry(tmp_path, KIMI_URL)
    run.application("submitted", "", 1, 1.0, None, "jobs.lever.co", "kimi-for-coding", "kimi-for-coding", {})
    assert tracked[0]["properties"]["gateway"] == "api.kimi.ai"


def test_non_orca_scoring_uses_structured_chat_completions() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = {"answers": {"p00_fit": {"noul": 0.8}}}
        return httpx.Response(200, json={
            "id": "chatcmpl-test",
            "choices": [{"message": {"role": "assistant", "content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        })

    client = AsyncOpenAI(base_url=KIMI_URL, api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    values = asyncio.run(fits(client, "kimi-for-coding", "synthetic CV", [JOB], question("Backend work", "Singapore"), lambda _: None))
    assert values == [0.8]
    (request,) = seen
    assert str(request.url) == KIMI_URL + "/chat/completions"
    body = json.loads(request.content)
    assert body["model"] == "kimi-for-coding"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["answers"]["required"] == ["p00_fit"]
