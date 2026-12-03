import re
from typing import Final

from litellm.caching.dual_cache import DualCache
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import CallTypesLiteral

DESKTOP_UA: Final = re.compile(r"(claude-cli/[0-9]+(?:\.[0-9]+)*) \(external, claude-desktop-3p(?:, [^()\r\n]+)?\)")


class RewriteClaudeDesktopUserAgent(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict[str, object],
        call_type: CallTypesLiteral,
    ) -> dict[str, object] | None:
        if call_type != "anthropic_messages":
            return None

        proxy_request: Final = data.get("proxy_server_request")
        if not isinstance(proxy_request, dict):
            return None

        headers: Final = proxy_request.get("headers")
        if not isinstance(headers, dict):
            return None

        user_agent: Final = headers.get("user-agent")
        match: Final = DESKTOP_UA.fullmatch(user_agent) if isinstance(user_agent, str) else None
        if match is None:
            return None

        return {
            **data,
            "proxy_server_request": {
                **proxy_request,
                "headers": {**headers, "user-agent": f"{match[1]} (external, cli)"},
            },
        }


handler: Final = RewriteClaudeDesktopUserAgent()
