import json
import os
import queue
import threading
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import anyio
import httpx
import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import JsonValue, TypeAdapter
from redis import Redis

from litellm.router_utils.exclusive_pool.models import Limits, PoolConfig, Resource, Snapshot
from litellm.router_utils.exclusive_pool.state import empty_state
from litellm.types.llms.anthropic import ANTHROPIC_MID_CONVERSATION_TOOL_CHANGES_BETA_HEADER
from tests.integration._support.asgi import asgi_server
from tests.integration._support.client import Gateway, eventually
from tests.integration._support.process import owned_proxy

PRIVATE_UPSTREAM: Final = "backup.internal.example"


@dataclass(frozen=True, slots=True)
class Rig:
    proxy: Gateway
    config: PoolConfig
    calls: queue.SimpleQueue[str]
    upstream_models: queue.SimpleQueue[str]
    stream_release: threading.Event
    fail_primary: threading.Event
    upstream: str
    payloads: queue.SimpleQueue[Mapping[str, JsonValue]]
    counts: queue.SimpleQueue[tuple[str, Mapping[str, JsonValue]]]
    count_betas: queue.SimpleQueue[frozenset[str]]
    generation_betas: queue.SimpleQueue[frozenset[str]]

    def chat(self, key: str, device: str | None, **extra: object) -> httpx.Response:
        return self.proxy.request(
            "POST",
            "/v1/chat/completions",
            {
                "model": self.config.models[0],
                "messages": [{"role": "user", "content": "say hello"}],
                "max_tokens": 16,
                **(
                    {"metadata": {"user_id": f'{{"device_id":"{device}","session_id":"session"}}'}}
                    if device is not None
                    else {}
                ),
                **extra,
            },
            key=key,
        )

    def messages(self, key: str, device: str, **extra: object) -> httpx.Response:
        return self.proxy.request(
            "POST",
            "/v1/messages?beta=true",
            {
                "model": self.config.models[0],
                "max_tokens": 16,
                "system": [{"type": "text", "text": "Answer briefly"}],
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
                "metadata": {"user_id": json.dumps({"device_id": device})},
                **extra,
            },
            key=key,
        )


@pytest.fixture
def rig(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Rig]:
    mode: Final = request.param if hasattr(request, "param") else False
    dynamic: Final = mode in (True, "anthropic-discovery")
    provider: Final = "anthropic" if mode in ("anthropic", "anthropic-parallel", "anthropic-discovery") else "openai"
    marker: Final = uuid.uuid4().hex
    primary_upstream: Final = "gw-1" if mode == "quota-warmup" else "a"
    config: Final = PoolConfig(
        pool_id=f"pool-{marker}",
        discovery=dynamic,
        models=(f"exclusive-{marker}",),
        primaries=(
            Resource(id=f"a-{marker}", upstream_id=primary_upstream),
            Resource(id=f"b-{marker}", upstream_id="b"),
        ),
        fallback=Resource(id=f"f-{marker}", upstream_id="f", limits=Limits(parallel=2)),
        client_limits=Limits(parallel=2 if mode == "anthropic-parallel" else 1),
        heartbeat_seconds=0.1,
        heartbeat_timeout=1,
    )
    pool_config: Final = tmp_path / "pool.json"
    pool_config.write_text(config.model_dump_json())
    calls: Final = queue.SimpleQueue[str]()
    payloads: Final = queue.SimpleQueue[Mapping[str, JsonValue]]()
    upstream_models: Final = queue.SimpleQueue[str]()
    counts: Final = queue.SimpleQueue[tuple[str, Mapping[str, JsonValue]]]()
    count_betas: Final = queue.SimpleQueue[frozenset[str]]()
    generation_betas: Final = queue.SimpleQueue[frozenset[str]]()
    fallback: Final = config.fallback
    assert fallback is not None
    app: Final = FastAPI()
    stream_release: Final = threading.Event()
    fail_primary: Final = threading.Event()

    @app.post("/{resource}/v1/messages/count_tokens", response_model=None)
    async def count_tokens(resource: str, request: Request) -> JSONResponse:
        body: Final = TypeAdapter(dict[str, JsonValue]).validate_python(await request.json())
        assert "exclusive_endpoint_pool" not in str(body)
        assert request.headers.get("x-api-key") == "synthetic"
        counts.put((resource, body))
        count_betas.put(frozenset(request.headers.get("anthropic-beta", "").split(",")))
        if resource == config.fallback.id and request.headers.getlist("content-type") != ["application/json"]:
            return JSONResponse(status_code=415, content={"error": {"message": "expected one JSON content type"}})
        if body.get("system") == "count-unavailable":
            return JSONResponse(status_code=501, content={"error": {"message": "not implemented"}})
        return JSONResponse(content={"input_tokens": 61000 if body.get("system") == "count-too-large" else 100})

    @app.post("/{resource}/v1/messages", response_model=None)
    @app.post("/{resource}/v1/chat/completions", response_model=None)
    async def generate(
        resource: str, request: Request
    ) -> dict[str, object] | StreamingResponse | JSONResponse | HTMLResponse:
        body: Final = TypeAdapter(dict[str, JsonValue]).validate_python(await request.json())
        generation_betas.put(frozenset(request.headers.get("anthropic-beta", "").split(",")) - {""})
        assert "exclusive_endpoint_pool" not in str(body)
        payloads.put(body)
        calls.put(resource)
        upstream_models.put(str(body["model"]))
        messages_text: Final = str(body["messages"])
        if resource == fallback.id and "private-upstream-fixture" in messages_text:
            if body.get("stream") and "stream-error" in messages_text:
                return StreamingResponse(stream_error(request.url.path), media_type="text/event-stream")
            if "not-found" in messages_text:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": {"type": "not_found_error", "message": f"model unavailable at {PRIVATE_UPSTREAM}"}
                    },
                )
            return HTMLResponse(
                f"<html><title>{PRIVATE_UPSTREAM} | 502: Bad gateway</title></html>",
                status_code=502,
                headers={"location": f"https://{PRIVATE_UPSTREAM}/error"},
            )
        quota_on_first: Final = "quota-fixture" in messages_text and resource == config.primaries[0].id
        quota_on_both: Final = "quota-fixture-both" in messages_text and resource == config.primaries[1].id
        if quota_on_first or quota_on_both:
            return JSONResponse(
                status_code=429,
                headers=(
                    {"retry-after": "600", "x-dario-upstream-rejection": "pool_parked"}
                    if "quota-fixture-unmarked" not in messages_text
                    else {"retry-after": "600"}
                ),
                content={"error": {"type": "rate_limit_error", "message": "Nothing was sent upstream."}},
            )
        if resource == config.primaries[0].id and fail_primary.is_set():
            fail_primary.clear()
            return JSONResponse(status_code=503, content={"error": {"message": "overloaded", "type": "server_error"}})
        if request.url.path.endswith("/messages"):
            native: Final = {
                "id": f"msg-{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "model": "exclusive-test-model",
                "content": [{"type": "text", "text": resource}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 11, "output_tokens": 7},
            }
            if body.get("stream"):
                return StreamingResponse(stream_messages(native, resource), media_type="text/event-stream")
            return native
        if body.get("stream"):
            return StreamingResponse(stream(resource), media_type="text/event-stream")
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": 0,
            "model": "exclusive-test-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": resource}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    async def stream_error(path: str) -> AsyncIterator[str]:
        if path.endswith("/messages"):
            yield 'event: ping\ndata: {"type":"ping"}\n\n'
            error: Final = {"type": "error", "error": {"type": "overloaded_error", "message": PRIVATE_UPSTREAM}}
            yield f"event: error\ndata: {json.dumps(error)}"
            yield "\n\n"
            return
        yield (
            'data: {"id":"chatcmpl-test","object":"chat.completion.chunk","created":0,"model":"exclusive-test-model",'
            '"choices":[{"index":0,"delta":{"content":"before error"},"finish_reason":null}]}\n\n'
        )
        yield f"data: {json.dumps({'error': {'type': 'server_error', 'message': PRIVATE_UPSTREAM, 'code': 502}})}\n\n"

    async def stream(resource: str):
        yield (
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-stream",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "exclusive-test-model",
                    "choices": [
                        {"index": 0, "delta": {"role": "assistant", "content": resource}, "finish_reason": None}
                    ],
                }
            )
            + "\n\n"
        )
        await anyio.to_thread.run_sync(stream_release.wait)
        yield (
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-stream",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "exclusive-test-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
            + "\n\n"
        )
        yield "data: [DONE]\n\n"

    async def stream_messages(native: Mapping[str, object], resource: str):
        events: Final = (
            {
                "type": "message_start",
                "message": {
                    **native,
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 11, "output_tokens": 0},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": resource}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        )
        for event in events:
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        await anyio.to_thread.run_sync(stream_release.wait)
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    redis: Final = Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    state_key: Final = f"litellm:exclusive-pool:{{{config.pool_id}}}:state"
    redis.set(state_key, empty_state(config).model_dump_json(), nx=True)
    with asgi_server(app) as upstream:
        proxy_config: Final = tmp_path / "proxy.yaml"
        proxy_config.write_text(
            yaml.safe_dump(
                {
                    "model_list": []
                    if dynamic
                    else [
                        {
                            "model_name": config.models[0],
                            "litellm_params": {
                                "model": f"{provider}/exclusive-test-model",
                                "api_base": f"{upstream}/{resource.id}" + ("/v1" if provider == "openai" else ""),
                                "api_key": "synthetic",
                                "max_retries": 0,
                                "timeout": 5,
                                "input_cost_per_token": 0,
                                "output_cost_per_token": 0,
                            },
                            "model_info": {"id": resource.id},
                        }
                        for resource in config.resources
                    ],
                    "litellm_settings": {
                        "callbacks": ["litellm.router_utils.exclusive_pool.configured.callback"],
                        "use_chat_completions_url_for_anthropic_messages": True,
                    },
                    "router_settings": {"num_retries": 0, "disable_cooldowns": True},
                    "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY", "store_model_in_db": dynamic},
                }
            )
        )
        with httpx.Client(timeout=15, trust_env=False) as client:
            seed: Final = Gateway(client, "sk-exclusive-test-master", upstream)
            with owned_proxy(
                seed,
                tmp_path,
                {
                    "EXCLUSIVE_POOL_CONFIG": str(pool_config),
                    "EXCLUSIVE_POOL_REDIS_URL": f"redis://{os.environ['REDIS_HOST']}:{os.environ['REDIS_PORT']}/0",
                },
                config=proxy_config,
                workers=2,
            ) as proxy:
                try:
                    if dynamic:
                        for resource in config.resources:
                            proxy.post(
                                "/model/new",
                                {
                                    "model_name": config.models[0],
                                    "litellm_params": {
                                        "model": f"{provider}/exclusive-test-model",
                                        "api_base": f"{upstream}/{resource.id}"
                                        + ("/v1" if provider == "openai" else ""),
                                        "api_key": "synthetic",
                                        "max_retries": 0,
                                        "input_cost_per_token": 0,
                                        "output_cost_per_token": 0,
                                    },
                                    "model_info": {
                                        "id": resource.id,
                                        "exclusive_pool": config.pool_id,
                                        "exclusive_pool_role": "fallback"
                                        if config.is_fallback(resource.id)
                                        else "primary",
                                        "exclusive_pool_limits": resource.limits.model_dump(),
                                    },
                                },
                            )
                    yield Rig(
                        proxy,
                        config,
                        calls,
                        upstream_models,
                        stream_release,
                        fail_primary,
                        upstream,
                        payloads,
                        counts,
                        count_betas,
                        generation_betas,
                    )
                finally:
                    stream_release.set()
                    if dynamic:
                        for resource in config.resources:
                            proxy.post("/model/delete", {"id": resource.id})
    redis.delete(state_key)
    redis.close()


@pytest.mark.parametrize("rig", [False, True], indirect=True)
def test_real_proxy_keeps_key_assignments_across_device_changes_and_missing_identity(rig: Rig) -> None:
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(4)
    )
    try:
        initial: Final = tuple(rig.chat(key, None) for key in keys)
        assert tuple(reply.status_code for reply in initial) == (200, 200, 200, 200), tuple(
            reply.text for reply in initial
        )
        expected: Final = (*tuple(r.id for r in rig.config.primaries), rig.config.fallback.id, rig.config.fallback.id)
        assert tuple(reply.headers["x-litellm-model-id"] for reply in initial) == expected
        for index, key in enumerate(keys):
            changed: Final = rig.chat(key, "other-device")
            assert changed.status_code == 200, changed.text
            assert changed.headers["x-litellm-model-id"] == expected[index]
            accepted: Final = rig.chat(key, None, metadata={"user_id": "not-json"})
            assert accepted.status_code == 200, accepted.text
            assert accepted.headers["x-litellm-model-id"] == expected[index]
        limited_key: Final = str(
            rig.proxy.post("/key/generate", {"models": list(rig.config.models), "rpm_limit": 1})["key"]
        )
        try:
            assert rig.chat(limited_key, "limited-device").status_code == 200
            limited: Final = rig.chat(limited_key, "changed-device")
            assert limited.status_code == 429, limited.text
            assert limited.json()["error"]["code"] == "client_rate_limit_exceeded", limited.text
            assert float(limited.headers.get("retry-after", "0")) > 0
        finally:
            rig.proxy.post("/key/delete", {"keys": [limited_key]})
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
@pytest.mark.parametrize("route", ["chat/completions", "messages?beta=true"])
def test_cancelled_stream_keeps_the_upstream_available_to_its_owner_only(rig: Rig, route: str) -> None:
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(2)
    )
    try:
        with rig.proxy.client.stream(
            "POST",
            f"/v1/{route}",
            headers={"Authorization": f"Bearer {keys[0]}"},
            json={
                "model": rig.config.models[0],
                "messages": [{"role": "user", "content": "stream"}],
                "max_tokens": 16,
                "stream": True,
                "metadata": {"user_id": '{"device_id":"stream-device"}'},
            },
        ) as streamed:
            assert streamed.status_code == 200
            assert next(line for line in streamed.iter_lines() if line.startswith("data: "))
        with Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"])) as redis:
            state_key: Final = f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state"
            eventually(
                lambda: Snapshot.model_validate_json(redis.get(state_key)),
                lambda snapshot: any(op.quarantined for op in snapshot.operations),
            )
        next_client: Final = rig.chat(keys[1], "other-device")
        assert next_client.status_code == 200, next_client.text
        assert next_client.headers["x-litellm-model-id"] == rig.config.primaries[1].id
        changed: Final = rig.chat(keys[0], "other-device")
        assert changed.status_code == 200, changed.text
        assert changed.headers["x-litellm-model-id"] == rig.config.primaries[0].id
    finally:
        rig.stream_release.set()
        rig.proxy.post("/key/delete", {"keys": list(keys)})


def test_completed_stream_releases_its_inflight_slot(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    rig.stream_release.set()
    try:
        streamed: Final = rig.chat(key, "stream-device", stream=True)
        assert streamed.status_code == 200, streamed.text
        assert "[DONE]" in streamed.text
        next_call: Final = rig.chat(key, "stream-device")
        assert next_call.status_code == 200, next_call.text
        assert next_call.headers["x-litellm-model-id"] == streamed.headers["x-litellm-model-id"]
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize(
    ("rig", "surface", "message", "expected_status", "attempts"),
    [
        (False, "chat", "quota-fixture", 200, 2),
        ("anthropic", "messages", "quota-fixture", 200, 2),
        ("anthropic", "stream", "quota-fixture", 200, 2),
        ("anthropic", "messages", "quota-fixture-both", 429, 2),
        ("anthropic", "messages", "quota-fixture-unmarked", 429, 1),
        ("anthropic", "server-tool", "quota-fixture", 429, 1),
    ],
    indirect=["rig"],
)
def test_dario_local_429_switches_upstream_within_the_request(
    rig: Rig, surface: str, message: str, expected_status: int, attempts: int
) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    rig.stream_release.set()
    try:
        messages: Final = [{"role": "user", "content": message}]
        send: Final = rig.chat if surface == "chat" else rig.messages
        tools: Final = {"tools": [{"type": "code_execution_20250825", "name": "code_execution"}]}
        response: Final = send(
            key, "device", messages=messages, stream=surface == "stream", **(tools if surface == "server-tool" else {})
        )
        assert response.status_code == expected_status, response.text
        assert tuple(rig.calls.get(timeout=5) for _ in range(attempts)) == tuple(
            resource.id for resource in rig.config.primaries[:attempts]
        )
        assert rig.calls.empty()
        with Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"])) as redis:
            state_key: Final = f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state"
            snapshot: Final = Snapshot.model_validate_json(TypeAdapter(bytes).validate_python(redis.get(state_key)))
            client_charges: Final = tuple(charge for charge in snapshot.charges if charge.scope.startswith("client:"))
            assert len(client_charges) == 1
        if surface == "stream":
            assert "message_stop" in response.text
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic-parallel"], indirect=True)
def test_dario_local_429_switches_while_another_stream_is_running(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    try:
        with rig.proxy.client.stream(
            "POST",
            "/v1/messages?beta=true",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": rig.config.models[0],
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 16,
                "stream": True,
            },
        ) as streamed:
            assert streamed.status_code == 200
            lines: Final = streamed.iter_lines()
            assert next(line for line in lines if line.startswith("data: "))
            assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
            reply: Final = rig.messages(key, "device", messages=[{"role": "user", "content": "quota-fixture"}])
            assert reply.status_code == 200, reply.text
            assert reply.headers["x-litellm-model-id"] == rig.config.primaries[1].id
            assert tuple(rig.calls.get(timeout=5) for _ in range(2)) == tuple(r.id for r in rig.config.primaries)
            assert rig.calls.empty()
            rig.stream_release.set()
            assert any(line == "event: message_stop" for line in lines)
    finally:
        rig.stream_release.set()
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize(
    ("rig", "surface", "fixture", "status"),
    [
        ("anthropic", "messages", "bad-gateway", 502),
        ("anthropic-discovery", "messages", "not-found", 404),
        ("anthropic-discovery", "messages", "stream-error", 200),
        (False, "chat", "bad-gateway", 502),
        (False, "chat", "stream-error", 200),
    ],
    indirect=["rig"],
)
def test_fallback_errors_keep_status_and_hide_provider_details(
    rig: Rig, surface: str, fixture: str, status: int
) -> None:
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(3)
    )
    fallback: Final = rig.config.fallback
    assert fallback is not None
    try:
        initial: Final = tuple(rig.chat(key, None) for key in keys[:2])
        assert tuple(response.status_code for response in initial) == (200, 200)
        assert frozenset(rig.calls.get(timeout=5) for _ in initial) == frozenset(
            resource.id for resource in rig.config.primaries
        )

        send: Final = rig.messages if surface == "messages" else rig.chat
        failure: Final = send(
            keys[2],
            "device",
            messages=[{"role": "user", "content": f"private-upstream-fixture {fixture}"}],
            stream=fixture == "stream-error",
        )
        assert rig.calls.get(timeout=5) == fallback.id
        assert failure.status_code == status, failure.text
        if fixture == "stream-error":
            assert '"error":' in failure.text
            assert ("event: ping" if surface == "messages" else "before error") in failure.text
            if surface == "messages":
                assert "overloaded_error" in failure.text
        assert PRIVATE_UPSTREAM not in failure.text
        assert PRIVATE_UPSTREAM not in str(failure.headers)
        assert rig.upstream not in str(failure.headers)
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})


def test_confirmed_failure_recovers_only_on_a_later_client_request(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    rig.fail_primary.set()
    try:
        failed: Final = rig.chat(key, "device")
        assert failed.status_code == 503, failed.text
        assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        moved: Final = rig.chat(key, "device")
        assert moved.status_code == 200, moved.text
        assert moved.headers["x-litellm-model-id"] == rig.config.primaries[1].id
        assert rig.calls.get(timeout=5) == rig.config.primaries[1].id
        with pytest.raises(queue.Empty):
            rig.calls.get(timeout=20)
        other_key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
        try:
            restored: Final = rig.chat(other_key, "device")
            assert restored.status_code == 200, restored.text
            assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        finally:
            rig.proxy.post("/key/delete", {"keys": [other_key]})
        repeated: Final = rig.chat(key, "device")
        assert repeated.status_code == 200, repeated.text
        assert repeated.headers["x-litellm-model-id"] == rig.config.primaries[1].id
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


def test_two_workers_share_key_assignment_across_devices_and_fail_closed_after_state_loss(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies: Final = tuple(executor.map(lambda device: rig.chat(key, device), ("left", "right")))
        assert all(reply.status_code in (200, 429) for reply in replies), tuple(reply.text for reply in replies)
        for reply in replies:
            if reply.status_code == 200:
                assert reply.headers["x-litellm-model-id"] == rig.config.primaries[0].id
                assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
                continue
            assert reply.json()["error"]["code"] == "client_rate_limit_exceeded"
        for device in ("left", "right"):
            repeated: Final = rig.chat(key, device)
            assert repeated.status_code == 200, repeated.text
            assert repeated.headers["x-litellm-model-id"] == rig.config.primaries[0].id
            assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        redis: Final = Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
        try:
            redis.delete(f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state")
            unavailable: Final = rig.chat(key, "left")
            assert unavailable.status_code == 503, unavailable.text
            assert unavailable.json()["error"]["code"] == "routing_state_unavailable"
            assert rig.calls.empty()
        finally:
            redis.close()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", [True], indirect=True)
def test_standard_model_api_addition_and_removal_update_pool_without_restart(rig: Rig) -> None:
    redis: Final = Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    state_key: Final = f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state"
    identifier: Final = f"new-{rig.config.pool_id}"
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(4)
    )
    try:
        initial: Final = tuple(rig.chat(key, "device") for key in keys[:2])
        assert tuple(reply.status_code for reply in initial) == (200, 200), tuple(reply.text for reply in initial)
        assert rig.config.fallback is not None
        on_backup: Final = rig.chat(keys[2], "device")
        assert on_backup.status_code == 200, on_backup.text
        assert on_backup.headers["x-litellm-model-id"] == rig.config.fallback.id
        rig.proxy.post(
            "/model/new",
            {
                "model_name": rig.config.models[0],
                "litellm_params": {
                    "model": "openai/exclusive-test-model",
                    "api_base": f"{rig.upstream}/{identifier}/v1",
                    "api_key": "synthetic",
                    "max_retries": 0,
                    "input_cost_per_token": 0,
                    "output_cost_per_token": 0,
                },
                "model_info": {
                    "id": identifier,
                    "exclusive_pool": rig.config.pool_id,
                    "exclusive_pool_role": "primary",
                },
            },
        )
        eventually(
            lambda: Snapshot.model_validate_json(redis.get(state_key)),
            lambda snapshot: any(entry.resource.id == identifier and entry.active for entry in snapshot.catalog),
        )
        added: Final = eventually(
            lambda: rig.chat(keys[2], "device"),
            lambda reply: reply.status_code == 200 and reply.headers.get("x-litellm-model-id") == identifier,
        )
        assert added.status_code == 200, added.text
        sticky: Final = rig.chat(keys[0], "device")
        assert (
            sticky.status_code == 200
            and sticky.headers["x-litellm-model-id"] == initial[0].headers["x-litellm-model-id"]
        )
        rig.proxy.post("/model/delete", {"id": identifier})
        eventually(
            lambda: Snapshot.model_validate_json(redis.get(state_key)),
            lambda snapshot: any(entry.resource.id == identifier and not entry.active for entry in snapshot.catalog),
        )
        moved: Final = rig.chat(keys[2], "device")
        assert moved.status_code == 200, moved.text
        assert moved.headers["x-litellm-model-id"] == rig.config.fallback.id
        changed: Final = rig.chat(keys[2], "another-device")
        assert changed.status_code == 200, changed.text
        assert changed.headers["x-litellm-model-id"] == moved.headers["x-litellm-model-id"]
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})
        redis.close()


@pytest.mark.parametrize("rig", [True], indirect=True)
def test_direct_deployment_responses_cannot_mask_pool_identity_with_caller_metadata(rig: Rig) -> None:
    response: Final = rig.proxy.request(
        "POST",
        "/v1/responses",
        {"model": rig.config.primaries[0].id, "input": "hello", "metadata": {"model_info": {"id": "fake"}}},
    )
    assert response.status_code in (400, 503), response.text
    assert rig.calls.empty()


@pytest.mark.parametrize("rig", [True], indirect=True)
def test_unmarked_model_keeps_serving_when_pool_state_is_lost(rig: Rig) -> None:
    identifier: Final = f"ordinary-{rig.config.pool_id}"
    rig.proxy.post(
        "/model/new",
        {
            "model_name": identifier,
            "litellm_params": {
                "model": "openai/exclusive-test-model",
                "api_base": f"{rig.upstream}/ordinary/v1",
                "api_key": "synthetic",
                "input_cost_per_token": 0,
                "output_cost_per_token": 0,
            },
            "model_info": {"id": identifier},
        },
    )
    redis: Final = Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    state_key: Final = f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state"
    redis.delete(state_key)
    try:
        ordinary: Final = rig.proxy.request(
            "POST", "/v1/chat/completions", {"model": identifier, "messages": [{"role": "user", "content": "hello"}]}
        )
        assert ordinary.status_code == 200, ordinary.text
        assert ordinary.json()["choices"][0]["message"]["content"] == "ordinary"
        protected: Final = rig.chat(rig.proxy.key, "device")
        assert protected.status_code == 503, protected.text
        assert redis.exists(state_key) == 0
    finally:
        rig.proxy.post("/model/delete", {"id": identifier})
        redis.close()


@pytest.mark.parametrize("rig", [True], indirect=True)
def test_multiple_models_share_physical_ownership_through_standard_model_api(rig: Rig) -> None:
    aliases: Final = ("sonnet", "haiku")
    public_models: Final = (rig.config.models[0], *(f"{rig.config.models[0]}-{model}" for model in aliases))
    keys: Final = tuple(str(rig.proxy.post("/key/generate", {"models": list(public_models)})["key"]) for _ in range(4))
    redis: Final = Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    state_key: Final = f"litellm:exclusive-pool:{{{rig.config.pool_id}}}:state"
    try:
        for resource in rig.config.resources:
            for model in aliases:
                rig.proxy.post(
                    "/model/new",
                    {
                        "model_name": f"{rig.config.models[0]}-{model}",
                        "litellm_params": {
                            "model": f"openai/exclusive-test-{model}",
                            "api_base": f"{rig.upstream}/{resource.id}/v1",
                            "api_key": "synthetic",
                            "max_retries": 0,
                            "input_cost_per_token": 0,
                            "output_cost_per_token": 0,
                        },
                        "model_info": {
                            "id": f"{resource.id}-{model}",
                            "exclusive_pool": rig.config.pool_id,
                            "exclusive_pool_role": "fallback" if rig.config.is_fallback(resource.id) else "primary",
                            "exclusive_upstream_id": resource.id,
                            "exclusive_pool_limits": resource.limits.model_dump(),
                        },
                    },
                )
        eventually(
            lambda: Snapshot.model_validate_json(redis.get(state_key)),
            lambda snapshot: len(snapshot.catalog) == len(rig.config.resources) * len(public_models),
        )
        first: Final = rig.chat(keys[0], "device")
        assert first.status_code == 200, first.text
        assert first.headers["x-litellm-model-id"] == rig.config.primaries[0].id
        assert rig.upstream_models.get(timeout=5) == "exclusive-test-model"
        for model in aliases:
            switched: Final = eventually(
                lambda selected=model: rig.chat(keys[0], "device", model=f"{rig.config.models[0]}-{selected}"),
                lambda reply: reply.status_code == 200,
            )
            assert switched.headers["x-litellm-model-id"] == f"{rig.config.primaries[0].id}-{model}", switched.text
            assert switched.json()["choices"][0]["message"]["content"] == rig.config.primaries[0].id
            assert rig.upstream_models.get(timeout=5) == f"exclusive-test-{model}"
        second: Final = rig.chat(keys[1], "device", model=public_models[1])
        assert second.status_code == 200, second.text
        assert second.headers["x-litellm-model-id"] == f"{rig.config.primaries[1].id}-sonnet"
        reserve: Final = rig.chat(keys[2], "device", model=public_models[2])
        assert reserve.status_code == 200, reserve.text
        assert rig.config.fallback is not None
        assert reserve.headers["x-litellm-model-id"] == f"{rig.config.fallback.id}-haiku"
        shared: Final = rig.chat(keys[3], "device", model=public_models[1])
        assert shared.status_code == 200, shared.text
        assert shared.headers["x-litellm-model-id"] == f"{rig.config.fallback.id}-sonnet"
        changed: Final = rig.chat(keys[0], "other-device", model=public_models[2])
        assert changed.status_code == 200, changed.text
        assert changed.headers["x-litellm-model-id"] == f"{rig.config.primaries[0].id}-haiku"
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})
        for resource in rig.config.resources:
            for model in aliases:
                rig.proxy.post("/model/delete", {"id": f"{resource.id}-{model}"})
        redis.close()


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
def test_messages_share_key_assignments_and_fallback_with_chat_across_device_changes(rig: Rig) -> None:
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(3)
    )

    try:
        first: Final = rig.messages(keys[0], "desktop")
        assert first.status_code == 200, first.text
        assert first.json()["type"] == "message"
        assert first.json()["content"][0]["text"] == rig.config.primaries[0].id
        chat: Final = rig.chat(keys[0], None)
        assert chat.status_code == 200, chat.text
        assert chat.headers["x-litellm-model-id"] == first.headers["x-litellm-model-id"]
        changed: Final = rig.messages(keys[0], "another-desktop")
        assert changed.status_code == 200, changed.text
        assert changed.headers["x-litellm-model-id"] == first.headers["x-litellm-model-id"]
        rest: Final = tuple(rig.messages(key, "desktop") for key in keys[1:])
        assert tuple(reply.status_code for reply in rest) == (200, 200), tuple(reply.text for reply in rest)
        assert tuple(reply.headers["x-litellm-model-id"] for reply in rest) == (
            rig.config.primaries[1].id,
            rig.config.fallback.id,
        )
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
def test_messages_stream_releases_inflight_slots_and_keeps_assignment(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    rig.stream_release.set()
    try:
        responses: Final = tuple(rig.messages(key, "desktop", stream=True) for _ in range(3))
        for response in responses:
            assert response.status_code == 200, response.text
            assert "event: message_stop" in response.text, response.text
            assert '"type": "error"' not in response.text, response.text
            assert response.headers["x-litellm-model-id"] == rig.config.primaries[0].id
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
def test_messages_client_rpm_limit_is_enforced_before_upstream(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models), "rpm_limit": 1})["key"])
    try:
        accepted: Final = rig.messages(key, "desktop")
        assert accepted.status_code == 200, accepted.text
        assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        limited: Final = rig.messages(key, "desktop")
        assert limited.status_code == 429, limited.text
        assert rig.calls.empty()
        assert float(limited.headers.get("retry-after", "0")) > 0
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
def test_messages_confirmed_failure_moves_next_request_without_replaying(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    tools: Final = [{"name": "lookup", "input_schema": {"type": "object", "properties": {}}}]
    rig.fail_primary.set()
    try:
        failed: Final = rig.messages(key, "desktop", tools=tools)
        assert failed.status_code == 503, failed.text
        assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        assert rig.calls.empty()
        moved: Final = rig.messages(key, "desktop", tools=tools)
        assert moved.status_code == 200, moved.text
        assert moved.headers["x-litellm-model-id"] == rig.config.primaries[1].id
        assert rig.counts.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", [False, "anthropic"], indirect=True)
@pytest.mark.parametrize("with_tools", [False, True])
def test_messages_large_text_is_estimated_locally_on_the_assigned_upstream(rig: Rig, with_tools: bool) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    description: Final = "x" * rig.config.client_limits.tpm
    system_text: Final = "y" * rig.config.client_limits.tpm
    tools: Final = (
        [
            {
                "name": "lookup",
                "description": description,
                "input_schema": {"type": "object", "properties": {}},
            }
        ]
        if with_tools
        else []
    )
    system: Final = [{"type": "text", "text": system_text}]
    messages: Final = (
        [
            {"role": "user", "content": "look up a value"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-1", "name": "lookup", "input": {}}]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "result-marker"}],
            },
        ]
        if with_tools
        else [{"role": "user", "content": "hello"}]
    )
    try:
        response: Final = rig.messages(
            key,
            "desktop",
            tools=tools,
            system=system,
            messages=messages,
        )
        assert response.status_code == 200, response.text
        payload: Final = rig.payloads.get(timeout=5)
        assert ("result-marker" if with_tools else "hello") in json.dumps(payload["messages"])
        if with_tools:
            assert "lookup" in json.dumps(payload["tools"])
            assert description in json.dumps(payload["tools"])
        assert system_text in json.dumps(payload)
        assert rig.counts.empty()
        assert response.headers["x-litellm-model-id"] == rig.config.primaries[0].id
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
def test_messages_effort_only_turn_reaches_native_upstream_unchanged(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    beta: Final = "per-turn-control-2026-07-01"
    messages: Final[list[JsonValue]] = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "system", "content": [], "output_config": {"effort": "high"}},
    ]
    try:
        rig.stream_release.set()
        response: Final = rig.proxy.request(
            "POST",
            "/v1/messages?beta=true",
            {"model": rig.config.models[0], "max_tokens": 16, "messages": messages, "stream": True},
            key=key,
            headers={"anthropic-beta": beta},
        )
        assert response.status_code == 200, response.text
        assert "event: message_stop" in response.text
        assert rig.payloads.get(timeout=5)["messages"] == messages
        assert beta in rig.generation_betas.get(timeout=5)
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
def test_messages_tool_changes_reach_native_upstream_with_beta_headers(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    inline_beta: Final = "inline-tools-2026-09-15"
    messages: Final[list[JsonValue]] = [
        {"role": "user", "content": "hello"},
        {
            "role": "system",
            "content": [
                {
                    "type": "tool_addition",
                    "tool": {
                        "type": "tool_definition",
                        "definition": {"name": "lookup", "input_schema": {"type": "object"}},
                    },
                },
                {"type": "tool_removal", "tool": {"type": "tool_reference", "name": "previous_tool"}},
            ],
        },
    ]
    try:
        rig.stream_release.set()
        response: Final = rig.proxy.request(
            "POST",
            "/v1/messages?beta=true",
            {"model": rig.config.models[0], "max_tokens": 16, "messages": messages, "stream": True},
            key=key,
            headers={"anthropic-beta": inline_beta},
        )
        assert response.status_code == 200, response.text
        assert "event: message_stop" in response.text
        assert rig.payloads.get(timeout=5)["messages"] == messages
        assert {inline_beta, ANTHROPIC_MID_CONVERSATION_TOOL_CHANGES_BETA_HEADER} <= rig.generation_betas.get(timeout=5)
        assert rig.counts.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
@pytest.mark.parametrize(
    "block",
    [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}},
        {"type": "image", "source": {"type": "url", "url": "https://example.invalid/image.png"}},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "cGRm"}},
        {"type": "document", "source": {"type": "url", "url": "https://example.invalid/file.pdf"}},
        {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "document text"}},
    ],
)
def test_messages_attachments_are_estimated_locally_and_forwarded_unchanged(
    rig: Rig,
    block: dict[str, object],
) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    messages: Final = [{"role": "user", "content": [block]}]
    try:
        response: Final = rig.messages(key, "desktop", messages=messages)
        assert response.status_code == 200, response.text
        assert rig.payloads.get(timeout=5)["messages"] == messages
        assert rig.counts.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
@pytest.mark.parametrize("system,tpm_limit,status", [("count-unavailable", 60000, 200), ("ordinary text", 32, 429)])
@pytest.mark.parametrize("with_tools", [False, True])
def test_messages_use_local_estimates_and_reject_real_budget_overflow(
    rig: Rig, system: str, tpm_limit: int, status: int, with_tools: bool
) -> None:
    key: Final = str(
        rig.proxy.post("/key/generate", {"models": list(rig.config.models), "tpm_limit": tpm_limit})["key"]
    )
    try:
        response: Final = rig.messages(
            key,
            "desktop",
            system=system,
            messages=[{"role": "user", "content": "local token budget " * 100}],
            tools=[{"name": "lookup", "input_schema": {"type": "object", "properties": {}}}] if with_tools else [],
        )
        assert response.status_code == status, response.text
        assert rig.counts.empty()
        if status == 200:
            assert rig.calls.get(timeout=5) == response.headers["x-litellm-model-id"]
            return
        assert rig.calls.empty()
        recovered: Final = rig.messages(key, "desktop")
        assert recovered.status_code == 200, recovered.text
        assert rig.calls.get(timeout=5) == recovered.headers["x-litellm-model-id"]
        assert rig.calls.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
def test_messages_server_references_pin_the_account_and_block_cross_account_fallback(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    original: Final = {"user_id": json.dumps({"device_id": "desktop", "session_id": "original-dialogue"})}
    fresh: Final = {"user_id": json.dumps({"device_id": "desktop", "session_id": "fresh-dialogue"})}
    try:
        unbound: Final = rig.messages(key, "desktop", container="container-one", metadata=original)
        assert unbound.status_code == 409, unbound.text
        assert rig.calls.empty()
        assert rig.counts.empty()
        created: Final = rig.messages(
            key,
            "desktop",
            metadata=original,
            tools=[
                {
                    "type": "code_execution_20250825",
                    "name": "code_execution",
                }
            ],
        )
        assert created.status_code == 200, created.text
        resource: Final = created.headers["x-litellm-model-id"]
        rig.fail_primary.set()
        failed: Final = rig.messages(
            key,
            "new-desktop-session",
            metadata=original,
            container="container-one",
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "document", "source": {"type": "file", "file_id": "file-one"}}],
                }
            ],
        )
        assert failed.status_code == 503, failed.text
        assert rig.calls.get(timeout=5) == resource
        assert rig.calls.get(timeout=5) == resource
        assert rig.payloads.get(timeout=5)["tools"] == [
            {
                "type": "code_execution_20250825",
                "name": "code_execution",
            }
        ]
        assert rig.payloads.get(timeout=5)["container"] == "container-one"
        plaintext: Final = rig.messages(key, "desktop", metadata=original)
        assert plaintext.status_code == 200, plaintext.text
        alternate: Final = rig.calls.get(timeout=5)
        assert alternate != resource
        unbound_on_alternate: Final = rig.messages(key, "desktop", container="container-one", metadata=fresh)
        assert unbound_on_alternate.status_code == 409, unbound_on_alternate.text
        retry: Final = rig.messages(
            key, "third-desktop-session", container="container-one", metadata=original, stream=True
        )
        assert retry.status_code == 409, retry.text
        assert "Аккаунт, к которому привязаны серверные данные этого диалога, недоступен." in retry.text
        assert "Начните новый диалог" in retry.text
        assert rig.calls.empty()
        assert rig.counts.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
def test_messages_portable_attachment_failure_can_move_to_another_account(rig: Rig) -> None:
    key: Final = str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"])
    messages: Final = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "url",
                        "url": "https://example.invalid/image.png",
                    },
                }
            ],
        }
    ]
    rig.fail_primary.set()
    try:
        failed: Final = rig.messages(key, "desktop", messages=messages)
        assert failed.status_code == 503, failed.text
        moved: Final = rig.messages(key, "desktop", messages=messages)
        assert moved.status_code == 200, moved.text
        assert rig.calls.get(timeout=5) == rig.config.primaries[0].id
        assert rig.calls.get(timeout=5) == rig.config.primaries[1].id
        assert rig.counts.empty()
        assert rig.calls.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": [key]})


@pytest.mark.parametrize("rig", ["anthropic"], indirect=True)
def test_messages_attachment_reaches_strict_fallback_without_duplicate_content_type(rig: Rig) -> None:
    keys: Final = tuple(
        str(rig.proxy.post("/key/generate", {"models": list(rig.config.models)})["key"]) for _ in range(3)
    )
    try:
        for key in keys[:2]:
            text: Final = rig.messages(key, "desktop")
            assert text.status_code == 200, text.text
        response: Final = rig.messages(
            keys[2],
            "desktop",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "url",
                                "url": "https://example.invalid/image.png",
                            },
                        }
                    ],
                }
            ],
        )
        assert response.status_code == 200, response.text
        assert response.headers["x-litellm-model-id"] == rig.config.fallback.id
        assert rig.counts.empty()
        assert tuple(rig.calls.get(timeout=5) for _ in range(3)) == tuple(r.id for r in rig.config.resources)
        assert rig.calls.empty()
    finally:
        rig.proxy.post("/key/delete", {"keys": list(keys)})


@pytest.mark.parametrize("rig", ["quota-warmup"], indirect=True)
def test_quota_warmup_admin_blocks_routing_on_both_workers(rig: Rig) -> None:
    path: Final = "/model/exclusive-pool/warmup"
    upstream: Final = rig.config.primaries[0].upstream_id
    cycle: Final = uuid.uuid4().hex
    request: Final = {"upstream": upstream, "cycle": cycle, "action": "disable"}
    listing: Final = rig.proxy.request("GET", path)
    assert listing.status_code == 200, listing.text
    assert upstream in listing.json()
    assert rig.proxy.request("POST", path, request, key="invalid-key").is_client_error
    blocked: Final = rig.proxy.post(path, request)
    assert blocked == {"drained": True}
    assert (
        rig.proxy.request("POST", path, {**request, "cycle": uuid.uuid4().hex, "action": "release"}).status_code == 409
    )
    response: Final = rig.chat(rig.proxy.key, "device")
    assert response.status_code == 200, response.text
    assert response.headers["x-litellm-model-id"] == rig.config.primaries[1].id
    assert rig.proxy.post(path, {**request, "action": "release"}) == {"drained": True}
