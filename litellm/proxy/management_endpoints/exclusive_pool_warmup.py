from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

import litellm
from litellm.proxy._types import LitellmUserRoles, UserAPIKeyAuth
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.router_utils.exclusive_pool.admin import quota_warmup_drained, set_quota_warmup
from litellm.router_utils.exclusive_pool.callback import ExclusiveEndpointPool
from litellm.router_utils.exclusive_pool.models import Denied, Failure, FrozenModel
from litellm.router_utils.exclusive_pool.store import RedisPoolStore

router: Final = APIRouter(prefix="/model/exclusive-pool/warmup")


class WarmupAction(FrozenModel):
    upstream: Annotated[str, Field(pattern=r"^gw-[0-9]+$", max_length=40)]
    cycle: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    action: Literal["disable", "release"]


class WarmupStatus(FrozenModel):
    drained: bool


def _pool(auth: UserAPIKeyAuth) -> RedisPoolStore:
    if auth.user_role != LitellmUserRoles.PROXY_ADMIN:
        raise HTTPException(status_code=403, detail="Proxy admin required")
    callbacks: Final = tuple(
        callback
        for callback in litellm.logging_callback_manager.get_custom_loggers_for_type(ExclusiveEndpointPool)
        if isinstance(callback, ExclusiveEndpointPool)
    )
    if len(callbacks) != 1:
        raise HTTPException(status_code=503, detail="Exclusive pool unavailable")
    return callbacks[0].store


@router.get("")
async def warmup_upstreams(auth: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)]) -> tuple[str, ...]:
    store: Final = _pool(auth)
    snapshot: Final = await store.read()
    if isinstance(snapshot, Failure):
        raise HTTPException(status_code=snapshot.status, detail=snapshot.message)
    config: Final = store.config.resolve(snapshot)
    return tuple(sorted(frozenset(resource.upstream_id for resource in config.primaries)))


@router.post("")
async def update_warmup(
    request: WarmupAction, auth: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)]
) -> WarmupStatus:
    store: Final = _pool(auth)
    result: Final = await store.transact(
        lambda snapshot, _now: set_quota_warmup(
            snapshot,
            store.config.resolve(snapshot),
            request.upstream,
            request.cycle,
            release=request.action == "release",
        )
    )
    if isinstance(result, Denied):
        raise HTTPException(status_code=result.failure.status, detail=result.failure.message)
    if isinstance(result, Failure):
        raise HTTPException(status_code=result.status, detail=result.message)
    if request.action == "release":
        return WarmupStatus(drained=True)
    deployments: Final = store.config.resolve(result).upstream_deployments(request.upstream)
    return WarmupStatus(drained=quota_warmup_drained(result, deployments))
