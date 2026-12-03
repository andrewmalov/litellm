from collections.abc import Mapping
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

import pytest
from pydantic import InstanceOf, TypeAdapter

from litellm.caching.dual_cache import DualCache
from litellm.proxy._types import UserAPIKeyAuth
from litellm.proxy.types_utils.utils import get_instance_fn
from litellm.router_utils.exclusive_pool.context import estimate_input_tokens
from litellm.router_utils.exclusive_pool.models import Failure
from litellm.router_utils.exclusive_pool.request import PoolProxyException, RequestView, Ticket, verified_ticket
from litellm.types.utils import CallTypesLiteral


@runtime_checkable
class _UserAgentCallback(Protocol):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: Mapping[str, object],
        call_type: CallTypesLiteral,
    ) -> object: ...


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    (
        ("claude-cli/2.1.3 (external, claude-desktop-3p)", "claude-cli/2.1.3 (external, cli)"),
        ("claude-cli/2.1.3 (external, claude-desktop-3p, extra parameter)", "claude-cli/2.1.3 (external, cli)"),
        ("claude-cli/2.1.3 (external, cli, extra parameter)", None),
    ),
)
async def test_pool_rewrites_claude_desktop_user_agent(user_agent: str, expected: str | None) -> None:
    config_path: Final = Path(__file__).resolve().parents[4] / "docker" / "exclusive-pool" / "proxy.yaml"
    callback: Final = TypeAdapter(InstanceOf[_UserAgentCallback]).validate_python(
        get_instance_fn("rewrite_user_agent.handler", config_file_path=str(config_path))
    )
    result: Final = await callback.async_pre_call_hook(
        UserAPIKeyAuth(),
        DualCache(),
        {"proxy_server_request": {"headers": {"user-agent": user_agent, "x-app": "desktop"}}},
        "anthropic_messages",
    )
    if expected is None:
        assert result is None
        return
    assert result == {"proxy_server_request": {"headers": {"user-agent": expected, "x-app": "desktop"}}}


def test_pool_error_preserves_http_status_and_machine_readable_body_code() -> None:
    error: Final = PoolProxyException(Failure(code="endpoint_pool_exhausted", status=503, message="unavailable"))
    assert error.code == "503"
    assert error.to_dict()["code"] == "endpoint_pool_exhausted"


def test_ticket_cannot_be_forged_or_moved_to_another_operation() -> None:
    ticket: Final = Ticket(operation="one", client="c", device="d", resource="a")
    signed: Final = ticket.sign(b"worker-secret")
    assert verified_ticket(signed, b"worker-secret") == ticket
    assert verified_ticket(signed, b"other-worker") is None
    assert (
        verified_ticket(
            {"ticket": ticket.model_copy(update={"operation": "two"}).model_dump(), "signature": signed.signature},
            b"worker-secret",
        )
        is None
    )


def test_reservation_covers_text_and_output_without_storing_content() -> None:
    body: Final = RequestView(model="alias", messages=({"role": "user", "content": "hello"},), max_tokens=12)
    assert _estimate(body) > 0
    assert body.counted_reservation(_estimate(body), 12) == _estimate(body) + 12
    assert body.output_limit(256) == 12
    assert body.model_copy(update={"max_tokens": None}).output_limit(256) == 256


@pytest.mark.parametrize(
    "message", [{"role": "user", "content": [{"type": "image_url"}]}, {"role": "user", "content": 42}]
)
def test_unsupported_content_is_rejected_before_admission(message: dict[str, object]) -> None:
    assert not RequestView(model="alias", messages=(message,)).text_only


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_key": "sk-client-override"},
        {"api_base": "https://other.invalid"},
        {"extra_headers": {"Authorization": "Bearer other"}},
        {"specific_deployment": True},
        {"mock_response": "fake"},
    ],
)
def test_pool_requests_cannot_override_the_configured_upstream(overrides: dict[str, object]) -> None:
    from litellm.router_utils.exclusive_pool.request import has_upstream_override

    assert has_upstream_override(overrides)
    assert not has_upstream_override({"model": "public-alias", "max_tokens": 16})


def test_stream_eof_alone_does_not_prove_upstream_completion() -> None:
    from litellm import ModelResponseStream
    from litellm.router_utils.exclusive_pool.request import StreamProgress

    partial: Final = ModelResponseStream(choices=[{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}])
    terminal: Final = ModelResponseStream(
        choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    )
    unfinished: Final = StreamProgress().feed(partial)
    assert not unfinished.terminal
    finished: Final = unfinished.feed(terminal)
    assert finished.terminal
    assert finished.tokens == 2


def test_multiple_choices_cannot_bypass_output_reservation() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RequestView(model="alias", messages=({"role": "user", "content": "hello"},), n=100)


def test_legacy_functions_and_response_schema_are_included_in_input_reservation() -> None:
    base: Final = RequestView(model="alias", messages=({"role": "user", "content": "hello"},))
    legacy: Final = RequestView.model_validate(
        {
            **base.model_dump(),
            "functions": [{"name": "f", "description": "x" * 5000}],
            "response_format": {"type": "json_schema", "schema": {"description": "y" * 5000}},
        }
    )
    assert _estimate(legacy) > _estimate(base)


def test_router_stamped_deployment_identity_takes_precedence_over_caller_metadata() -> None:
    from litellm.router_utils.exclusive_pool.request import MetadataCarriers

    carriers: Final = MetadataCarriers.model_validate(
        {
            "model_info": {"id": "actual", "exclusive_pool": "main"},
            "metadata": {"model_info": {"id": "fake"}},
            "litellm_metadata": {"model_info": {"id": "another-fake"}},
        }
    )
    assert carriers.deployment == "actual"
    assert carriers.pool == "main"


def test_malformed_pool_label_on_another_model_does_not_break_model_classification() -> None:
    from litellm.router_utils.exclusive_pool.request import marked_model

    deployments: Final = (
        {"model_name": "bad", "model_info": {"id": "bad-id", "exclusive_pool": 123}},
        {"model_name": "ordinary", "model_info": {"id": "ordinary-id"}},
    )
    assert not marked_model("ordinary", deployments)
    assert marked_model("bad", deployments)
    assert marked_model("bad-id", deployments)


@pytest.mark.parametrize("call_type", ["anthropic_messages", "aanthropic_messages"])
def test_anthropic_context_blocks_are_admitted_without_changing_chat_restrictions(call_type: str) -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "system": [{"type": "text", "text": "system prompt"}],
            "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-1", "name": "lookup", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "result"}]},
            ],
        }
    )
    assert request.supports(call_type)
    assert not request.supports("acompletion")
    assert not request.supports("aresponses")
    assert not request.model_copy(update={"previous_response_id": "server-state"}).supports(call_type)


def test_anthropic_system_prompt_is_included_in_token_reservation() -> None:
    base: Final = {"model": "alias", "messages": [{"role": "user", "content": "hi"}]}
    short: Final = RequestView.model_validate(base)
    long: Final = RequestView.model_validate({**base, "system": [{"type": "text", "text": "s" * 5000}]})
    assert _estimate(long) > _estimate(short)


@pytest.mark.parametrize("content_fields", ({"content": []}, {}))
def test_anthropic_effort_only_message_is_admitted(content_fields: dict[str, object]) -> None:
    turn: Final = {"role": "system", **content_fields}
    request: Final = RequestView.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": "hello"}, turn]}
    )
    assert not request.supports("anthropic_messages")
    with_effort: Final = RequestView.model_validate(
        {**request.model_dump(), "messages": [request.messages[0], {**turn, "output_config": {"effort": "high"}}]}
    )
    assert with_effort.supports("anthropic_messages")
    assert _estimate(with_effort) > 0
    assert not with_effort.pin_upstream


@pytest.mark.parametrize(
    "message",
    (
        {"role": "unknown", "content": "hello"},
        {"role": "user", "content": [], "output_config": {"effort": "high"}},
        {"role": "system", "content": [], "output_config": {}},
        {"role": "system", "content": [], "output_config": {"effort": 1}},
        {"role": "system", "content": [{"type": "image", "source": {"type": "url", "url": "https://example.test"}}]},
        {"role": "user", "content": [{"type": "text"}]},
        {"role": "user", "content": [{"type": "browser_state", "tabs": []}]},
        {"role": "user", "content": [{"type": "tool_removal", "tool": {"type": "tool_reference", "name": "lookup"}}]},
        {"role": "assistant", "content": [{"type": "unrecognized_tool_result"}]},
    ),
)
def test_anthropic_invalid_messages_are_rejected_before_admission(message: dict[str, object]) -> None:
    request: Final = RequestView.model_validate({"model": "alias", "messages": [message]})
    assert not request.supports("anthropic_messages")


@pytest.mark.parametrize(
    ("message", "requires_binding"),
    (
        (
            {
                "role": "user",
                "content": [
                    {
                        "type": "search_result",
                        "source": "urn:example",
                        "title": "Example",
                        "content": [{"type": "text", "text": "result"}],
                    }
                ],
            },
            False,
        ),
        ({"role": "assistant", "content": [{"type": "compaction", "content": None}]}, False),
        (
            {
                "role": "assistant",
                "content": [{"type": "compaction", "content": "summary", "encrypted_content": "opaque"}],
            },
            True,
        ),
        (
            {
                "role": "assistant",
                "content": [
                    {"type": "mcp_tool_use", "id": "mcp-1", "server_name": "demo", "name": "lookup", "input": {}},
                    {"type": "mcp_tool_result", "tool_use_id": "mcp-1", "content": "result"},
                    {"type": "mcp_tool_listing", "mcp_server_name": "demo", "tools": []},
                ],
            },
            False,
        ),
        (
            {"role": "assistant", "content": [{"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}}]},
            False,
        ),
        (
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "content": [{"type": "browser_state", "tabs": []}],
                    },
                ],
            },
            False,
        ),
    ),
)
def test_anthropic_history_blocks_are_admitted_with_expected_affinity(
    message: dict[str, object], requires_binding: bool
) -> None:
    request: Final = RequestView.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": "hello"}, message]}
    )
    assert request.supports("anthropic_messages")
    assert request.requires_binding is requires_binding
    assert _estimate(request) > 0


@pytest.mark.parametrize("kind", ("search_result", "compaction", "mcp_tool_result"))
def test_anthropic_history_estimate_grows_with_text(kind: str) -> None:
    def request(text: str) -> RequestView:
        block: Final = (
            {"type": kind, "source": "urn:example", "title": "Example", "content": [{"type": "text", "text": text}]}
            if kind == "search_result"
            else {"type": kind, "content": text, **({"tool_use_id": "mcp-1"} if kind == "mcp_tool_result" else {})}
        )
        return RequestView.model_validate(
            {
                "model": "alias",
                "messages": [{"role": "user" if kind == "search_result" else "assistant", "content": [block]}],
            }
        )

    assert _estimate(request("result " * 5000)) > _estimate(request("result"))


@pytest.mark.parametrize("action", ("tool_addition", "tool_removal"))
def test_anthropic_tool_changes_are_admitted_and_counted(action: str) -> None:
    def request(value: str) -> RequestView:
        tool: Final = (
            {
                "type": "tool_definition",
                "definition": {"name": "lookup", "description": value, "input_schema": {"type": "object"}},
            }
            if action == "tool_addition"
            else {"type": "tool_reference", "name": value}
        )
        return RequestView.model_validate(
            {
                "model": "alias",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "system", "content": [{"type": action, "tool": tool}]},
                ],
            }
        )

    short: Final = request("lookup")
    long: Final = request("lookup_additional_details")
    assert short.supports("anthropic_messages")
    assert not short.supports("acompletion")
    assert _estimate(long) > _estimate(short)


def test_anthropic_tool_search_reference_in_tool_result_is_admitted() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tool-1", "name": "search", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tool-1",
                            "content": [{"type": "tool_reference", "tool_name": "lookup"}],
                        }
                    ],
                },
            ],
        }
    )
    assert request.supports("anthropic_messages")


def test_anthropic_response_usage_counts_cached_input_as_well_as_output() -> None:
    from litellm.router_utils.exclusive_pool.request import actual_usage

    assert (
        actual_usage(
            {
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 7,
                    "cache_creation_input_tokens": 13,
                    "cache_read_input_tokens": 17,
                }
            }
        )
        == 48
    )


@pytest.mark.parametrize("wire", [False, True])
def test_anthropic_stream_requires_message_stop_and_merges_usage(wire: bool) -> None:
    import json

    from litellm.router_utils.exclusive_pool.request import StreamProgress

    start: Final = {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 11,
                "output_tokens": 0,
                "cache_creation_input_tokens": 13,
                "cache_read_input_tokens": 17,
            }
        },
    }
    delta: Final = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}}
    stop: Final = {"type": "message_stop"}
    progress: Final = StreamProgress().feed(json.dumps(start).join(("data: ", "\n\n")).encode() if wire else start)
    ended: Final = progress.feed(json.dumps(delta).join(("data: ", "\n\n")).encode() if wire else delta)
    assert not ended.terminal
    assert ended.tokens == 48
    finished: Final = ended.feed(b'data: {"type":"message_stop"}\n\n' if wire else stop)
    assert finished.terminal
    assert finished.tokens == 48


def test_anthropic_stream_handles_fragmented_utf8_and_coalesced_events() -> None:
    from litellm.router_utils.exclusive_pool.request import StreamProgress

    frame: Final = 'data: {"type":"content_block_delta","delta":{"text":"привет"}}\r\n\r\n'.encode()
    cut: Final = frame.index("п".encode()) + 1
    partial: Final = StreamProgress().feed(frame[:cut])
    assert not partial.terminal
    done: Final = partial.feed(frame[cut:] + b'data: {"type":"message_stop"}\r\n\r\n')
    assert done.terminal
    assert not StreamProgress().feed(b'data: {"type":"message_stop"}').terminal


def test_chat_ticket_is_not_valid_for_nested_anthropic_adapter_calls() -> None:
    from litellm.types.utils import CallTypes

    chat: Final = Ticket(operation="one", client="c", device="d", resource="a")
    native: Final = chat.model_copy(update={"anthropic": True})
    assert not chat.is_adapter_call(CallTypes.acompletion)
    assert native.is_adapter_call(CallTypes.acompletion)
    assert native.is_adapter_call(CallTypes.aresponses)
    assert not native.is_adapter_call(CallTypes.anthropic_messages)


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "container_upload", "file_id": "file-1"}],
        [{"type": "document", "source": {"type": "file", "file_id": "file-1"}}],
        [{"type": "image", "source": {"type": "url", "url": "https://example.invalid/image"}}],
        [
            {
                "type": "tool_result",
                "tool_use_id": "tool-1",
                "content": [
                    {"type": "document", "source": {"type": "url", "url": "https://example.invalid/document"}},
                ],
            }
        ],
    ],
)
def test_anthropic_media_and_file_references_are_supported(content: list[dict[str, object]]) -> None:
    request: Final = RequestView.model_validate({"model": "alias", "messages": [{"role": "user", "content": content}]})
    assert request.supports("anthropic_messages")
    baseline: Final = RequestView(model="alias", messages=({"role": "user", "content": ""},))
    assert _estimate(request) > _estimate(baseline)


def test_anthropic_container_reference_requires_existing_account_binding() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [{"role": "user", "content": "hello"}],
            "container": "container-1",
        }
    )
    assert request.supports("anthropic_messages")
    assert request.requires_binding
    assert request.pin_upstream


def test_anthropic_empty_tool_result_content_is_portable() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tool-1", "content": []},
                    ],
                }
            ],
        }
    )
    assert request.supports("anthropic_messages")


@pytest.mark.parametrize("field", ["output_config", "output_format"])
def test_anthropic_output_schema_is_included_in_input_reservation(field: str) -> None:
    base: Final = {"model": "alias", "messages": [{"role": "user", "content": "hello"}]}
    plain: Final = RequestView.model_validate(base)
    schema: Final = RequestView.model_validate({**base, field: {"schema": {"description": "x" * 5000}}})
    assert _estimate(schema) > _estimate(plain)


def test_anthropic_error_event_cannot_be_followed_by_successful_completion() -> None:
    from litellm.router_utils.exclusive_pool.request import StreamProgress

    failed: Final = StreamProgress().feed({"type": "error", "error": {"type": "overloaded_error"}})
    assert not failed.feed({"type": "message_stop"}).terminal


@pytest.mark.parametrize(
    "source",
    [
        {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="},
        {"type": "url", "url": "https://example.invalid/image.png"},
    ],
)
def test_inline_and_url_images_can_move_between_accounts(source: dict[str, str]) -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [{"role": "user", "content": [{"type": "image", "source": source}]}],
        }
    )
    assert request.supports("anthropic_messages")
    assert not request.requires_binding
    assert not request.pin_upstream


def test_server_tool_creation_pins_account_before_references_are_returned() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [{"role": "user", "content": "run code"}],
            "tools": [{"type": "code_execution_20250825", "name": "code_execution"}],
        }
    )
    assert request.supports("anthropic_messages")
    assert request.pin_upstream
    assert not request.requires_binding


def test_nested_tool_document_file_reference_requires_current_account() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tool-1",
                            "content": [
                                {
                                    "type": "document",
                                    "source": {"type": "file", "file_id": "file-1"},
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    )
    assert request.supports("anthropic_messages")
    assert request.requires_binding
    assert request.pin_upstream


def test_custom_tool_input_field_names_do_not_create_server_reference_semantics() -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "local-tool",
                            "name": "read_document",
                            "input": {"file_id": "local-document", "type": "image"},
                        }
                    ],
                }
            ],
        }
    )
    assert request.supports("anthropic_messages")
    assert not request.requires_binding
    assert not request.pin_upstream


def test_local_reservation_includes_output_schema_and_output_allowance() -> None:
    plain: Final = RequestView(model="alias", messages=({"role": "user", "content": "hello"},))
    schema: Final = plain.model_copy(update={"output_format": {"schema": {"description": "x" * 5000}}})
    assert plain.counted_reservation(100, 16) == 116
    assert schema.counted_reservation(_estimate(schema), 16) > plain.counted_reservation(_estimate(plain), 16)


@pytest.mark.parametrize("kind", ["computer", "bash", "text_editor", "memory"])
def test_client_executed_builtin_tools_keep_portable_context_and_fallback(kind: str) -> None:
    request: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [{"role": "user", "content": "hello"}],
            "tools": [{"type": f"{kind}_version", "name": kind}],
        }
    )
    assert request.supports("anthropic_messages")
    assert not request.pin_upstream


def _estimate(request: RequestView) -> int:
    result: Final = estimate_input_tokens(request, {"litellm_params": {"model": "unknown-pool-model"}})
    assert isinstance(result, int)
    return result


def test_unknown_attachment_estimates_preserve_surrounding_text_and_each_reference() -> None:
    text: Final = {"type": "text", "text": "long context " * 1000}
    upload: Final = {"type": "container_upload", "file_id": "file-1"}
    base: Final = RequestView.model_validate({"model": "alias", "messages": [{"role": "user", "content": [text]}]})
    attached: Final = RequestView.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": [text, upload, upload]}]}
    )
    from litellm.constants import DEFAULT_IMAGE_TOKEN_COUNT

    assert _estimate(attached) == _estimate(base) + 2 * DEFAULT_IMAGE_TOKEN_COUNT


def test_tool_array_schema_without_items_is_estimated_locally() -> None:
    base: Final = RequestView(model="alias", messages=({"role": "user", "content": "hello"},))
    request: Final = RequestView.model_validate(
        {
            **base.model_dump(),
            "tools": [
                {"name": "lookup", "input_schema": {"type": "object", "properties": {"values": {"type": "array"}}}}
            ],
        }
    )
    assert _estimate(request) > _estimate(base)


@pytest.mark.parametrize("encoding", ["text", "content"])
def test_inline_document_text_is_tokenized_as_content(encoding: str) -> None:
    base: Final = RequestView(model="alias", messages=({"role": "user", "content": "hello"},))
    source: Final = (
        {"type": "text", "data": "document text " * 1000}
        if encoding == "text"
        else {"type": "content", "content": [{"type": "text", "text": "document text " * 1000}]}
    )
    request: Final = RequestView.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": [{"type": "document", "source": source}]}]}
    )
    assert _estimate(request) > _estimate(base)


def test_inline_image_reservation_does_not_charge_base64_bytes_as_tokens() -> None:
    source: Final = {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="}
    small: Final = RequestView.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": [{"type": "image", "source": source}]}]}
    )
    large: Final = RequestView.model_validate(
        {
            "model": "alias",
            "messages": [
                {"role": "user", "content": [{"type": "image", "source": {**source, "data": "aGVsbG8=" * 20000}}]}
            ],
        }
    )
    assert _estimate(large) == _estimate(small) > 0


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_provider_prefix_does_not_change_local_model_tokenizer(provider: str) -> None:
    from litellm.litellm_core_utils.token_counter import token_counter

    model: Final = "claude-opus-5-5"
    request: Final = RequestView(
        model="public-alias", messages=({"role": "user", "content": "Compare local token estimates"},)
    )
    expected: Final = token_counter(model=model, messages=request.messages)
    assert estimate_input_tokens(request, {"litellm_params": {"model": model}}) == expected
    assert estimate_input_tokens(request, {"litellm_params": {"model": f"{provider}/{model}"}}) == expected
