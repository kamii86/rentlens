import json
import os
import subprocess
import sys

import httpx
import pytest
from pydantic_ai import models
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel

from scripts import agent_chat

TASK_ID = "11111111-1111-4111-8111-111111111111"


def test_console_entrypoint():
    env = os.environ | {
        "LLM_API_KEY": "test-key",
        "LLM_BASE_URL": "http://llm.test/v1",
    }
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(agent_chat.ROOT / "scripts/agent_chat.py")],
        input="/exit\n",
        text=True,
        capture_output=True,
        cwd=agent_chat.ROOT,
        env=env,
        timeout=20,
        check=True,
    )
    assert "RentLens Assistant" in result.stdout
    assert "pydantic-ai v" not in result.stderr


@pytest.fixture(autouse=True)
def disable_real_llm_requests(monkeypatch):
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)


def scripted_model(*parts):
    responses = iter(parts)

    def respond(messages, info):
        return ModelResponse(parts=[next(responses)])

    return FunctionModel(respond)


def tool_results(result):
    return [
        part.content
        for message in result.all_messages()
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


@pytest.mark.asyncio
async def test_guessed_area_does_not_create_task():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(202, json={"task_id": TASK_ID})

    model = scripted_model(
        ToolCallPart(
            "create_prediction",
            {"apartment": {"square_feet": 800, "bedrooms": 2}},
            tool_call_id="guessed-area",
        ),
        TextPart("Укажи площадь в квадратных футах."),
    )
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(handle),
    ) as api:
        result = await agent_chat.create_agent(api, model).run(
            "Рассчитай аренду: две спальни.",
            deps="Рассчитай аренду: две спальни.",
        )

    assert not requests
    assert "площадь" in result.output


@pytest.mark.asyncio
async def test_area_mismatch_must_be_corrected():
    payloads = []

    def handle(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(202, json={"task_id": TASK_ID, "status": "ACCEPTED"})

    model = scripted_model(
        ToolCallPart(
            "create_prediction",
            {"apartment": {"square_feet": 800}},
            tool_call_id="wrong-area",
        ),
        ToolCallPart(
            "create_prediction",
            {"apartment": {"square_feet": 900}},
            tool_call_id="correct-area",
        ),
        TextPart("Задача создана."),
    )
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(handle),
    ) as api:
        await agent_chat.create_agent(api, model).run(
            "Создай прогноз: 900 квадратных футов.",
            deps="Создай прогноз: 900 квадратных футов.",
        )

    assert payloads == [{"square_feet": 900.0}]


@pytest.mark.asyncio
async def test_create_prediction_and_wait_for_result(monkeypatch):
    monkeypatch.setattr(agent_chat, "POLL_INTERVAL_SECONDS", 0)
    requests = []
    get_count = 0

    def handle(request):
        nonlocal get_count
        requests.append(request)
        if request.method == "POST":
            assert request.url.path == "/api/v1/tasks"
            assert json.loads(request.content) == {
                "square_feet": 900.0,
                "bedrooms": 2,
                "bathrooms": 1.0,
            }
            return httpx.Response(
                202,
                json={"task_id": TASK_ID, "status": "ACCEPTED"},
            )
        assert request.url.path == f"/api/v1/tasks/{TASK_ID}"
        get_count += 1
        completed = get_count >= 2
        return httpx.Response(
            200,
            json={
                "task_id": TASK_ID,
                "status": "COMPLETED" if completed else "PROCESSING",
                "predicted_price": 1200.0 if completed else None,
                "currency": "USD",
                "error": None,
            },
        )

    model = scripted_model(
        ToolCallPart(
            "create_prediction",
            {"apartment": {"square_feet": 900, "bedrooms": 2, "bathrooms": 1}},
            tool_call_id="create-1",
        ),
        ToolCallPart(
            "get_prediction_result",
            {"task_id": TASK_ID},
            tool_call_id="result-1",
        ),
        TextPart("Прогноз: 1200 USD в месяц."),
        ToolCallPart(
            "get_prediction_result",
            {"task_id": TASK_ID},
            tool_call_id="result-2",
        ),
        TextPart("Задача завершена."),
    )
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(handle),
    ) as api:
        agent = agent_chat.create_agent(api, model)
        result = await agent.run(
            "Рассчитай аренду квартиры: 900 квадратных футов.",
            deps="Рассчитай аренду квартиры: 900 квадратных футов.",
        )
        followup = await agent.run(
            "Проверь эту задачу.", message_history=result.all_messages()
        )

    assert [request.method for request in requests] == ["POST", "GET", "GET", "GET"]
    assert tool_results(result)[-1]["predicted_price"] == 1200.0
    assert tool_results(followup)[-1]["status"] == "COMPLETED"
    assert len(followup.all_messages()) > len(result.all_messages())


@pytest.mark.asyncio
async def test_api_error_does_not_repeat_submission():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(503, json={"detail": "Очередь заполнена"})

    model = scripted_model(
        ToolCallPart(
            "create_prediction",
            {"apartment": {"square_feet": 900}},
            tool_call_id="create-1",
        ),
        TextPart("Сервис временно не может принять задачу."),
    )
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(handle),
    ) as api:
        result = await agent_chat.create_agent(api, model).run(
            "Создай прогноз: 900 квадратных футов.",
            deps="Создай прогноз: 900 квадратных футов.",
        )

    assert len(requests) == 1
    assert tool_results(result)[0]["error"] == "RentLens вернул HTTP 503."


@pytest.mark.asyncio
async def test_unavailable_api_returns_error():
    def handle(request):
        raise httpx.ConnectError("Connection refused", request=request)

    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(handle),
    ) as api:
        result = await agent_chat.api_request(api, "GET", f"/api/v1/tasks/{TASK_ID}")

    assert "Нет ответа от RentLens" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"not json", b"[]"])
async def test_unexpected_api_response(body):
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=body)
        ),
    ) as api:
        result = await agent_chat.api_request(api, "GET", "/api/v1/tasks")

    assert "error" in result


@pytest.mark.asyncio
async def test_wait_timeout_preserves_task_status(monkeypatch):
    monkeypatch.setattr(agent_chat, "RESULT_WAIT_SECONDS", 0.01)
    model = scripted_model(
        ToolCallPart(
            "get_prediction_result",
            {"task_id": TASK_ID},
            tool_call_id="result-1",
        ),
        TextPart("Задача ещё выполняется."),
    )
    async with httpx.AsyncClient(
        base_url="http://rentlens.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"task_id": TASK_ID, "status": "PROCESSING", "error": None},
            )
        ),
    ) as api:
        result = await agent_chat.create_agent(api, model).run("Проверь задачу.")

    assert tool_results(result)[0]["task_id"] == TASK_ID
    assert tool_results(result)[0]["status"] == "PROCESSING"
