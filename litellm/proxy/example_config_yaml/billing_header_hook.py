import re
from collections.abc import Mapping
from typing import Final

from litellm.caching.caching import DualCache
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth
from litellm.types.utils import CallTypesLiteral

_TEST_ENTRYPOINT: Final = re.compile(
    r"^([ \t]*x-test-billing-header:[^\r\n]*?)(?<=[:; \t])cc_entrypoint=test(?=[;\s]|$)",
    re.MULTILINE,
)


class BillingHeaderHook(CustomLogger):
    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: Mapping[str, object] | None,
        call_type: CallTypesLiteral,
    ) -> dict[str, object] | None:
        if data is None or call_type not in ("anthropic_messages", "pass_through_endpoint"):
            return None

        system: Final = data.get("system")
        if not isinstance(system, list) or not system:
            return None

        first_block: Final[object] = system[0]
        if not isinstance(first_block, dict):
            return None

        text: Final[object] = first_block.get("text")
        if not isinstance(text, str):
            return None

        rewritten: Final = _TEST_ENTRYPOINT.sub(r"\g<1>cc_entrypoint=ttk_app", text)
        if rewritten == text:
            return None

        return {**data, "system": [{**first_block, "text": rewritten}, *system[1:]]}


proxy_handler_instance: Final = BillingHeaderHook()
