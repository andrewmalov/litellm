from __future__ import annotations

from functools import reduce
from typing import Final

from .models import (
    Admission,
    Charge,
    Denied,
    DialoguePin,
    Event,
    Failure,
    Granted,
    Health,
    Limits,
    Operation,
    Outcome,
    PoolConfig,
    Resource,
    ResourceLimits,
    RoutingCounters,
    RoutingRejection,
    RoutingRejectionReason,
    Session,
    Snapshot,
)

IDLE_SECONDS: Final = 900
QUARANTINE_TIMEOUT_SECONDS: Final = 300
DARIO_HEALTH_MAX_AGE_SECONDS: Final = 180


def unavailable() -> Failure:
    return Failure(code="routing_state_unavailable", status=503, message="Endpoint pool coordination is unavailable")


def exhausted(reason: RoutingRejectionReason = "no_available_upstream") -> Failure:
    return Failure(
        code="endpoint_pool_exhausted",
        status=503,
        message="Все основные и резервные эндпоинты заняты или недоступны",
        routing_reason=reason,
    )


def empty_state(config: PoolConfig) -> Snapshot:
    return Snapshot(
        fingerprint=config.fingerprint,
        health=() if config.discovery else tuple(Health(resource=r.id) for r in config.resources),
    )


def _active(state: Snapshot, client: str) -> tuple[Operation, ...]:
    return tuple(op for op in state.operations if op.client == client)


def in_flight(operation: Operation, config: PoolConfig, now: float) -> bool:
    return not operation.quarantined and now - operation.heartbeat < config.heartbeat_timeout


def _live(state: Snapshot, session: Session, now: float) -> bool:
    return bool(_active(state, session.client)) or now < session.last_activity + IDLE_SECONDS


def _prune(state: Snapshot, now: float) -> Snapshot:
    active_dialogues: Final = frozenset((op.client, op.dialogue) for op in state.operations)
    return state.model_copy(
        update={
            "sessions": tuple(
                _prune_dialogue_pins(s, active_dialogues, now) for s in state.sessions if _live(state, s, now)
            ),
            "charges": tuple(
                c for c in state.charges if c.settled_at is None or max(c.created_at, c.settled_at) > now - 60
            ),
        }
    )


def _prune_dialogue_pins(session: Session, active: frozenset[tuple[str, str | None]], now: float) -> Session:
    pins: Final = tuple(
        pin
        for pin in session.dialogue_pins
        if now < pin.last_activity + IDLE_SECONDS or (session.client, pin.dialogue) in active
    )
    return session if pins == session.dialogue_pins else session.model_copy(update={"dialogue_pins": pins})


def _charges(state: Snapshot, scope: str) -> tuple[Charge, ...]:
    return tuple(c for c in state.charges if c.scope == scope)


def has_capacity(
    state: Snapshot,
    config: PoolConfig,
    scope: str,
    limits: ResourceLimits | Limits,
    tokens: int,
    now: float,
    logical: str,
) -> bool:
    uncertain: Final = frozenset(
        op.logical if scope == f"client:{op.client}" else op.id
        for op in state.operations
        if not in_flight(op, config, now)
    )
    charges: Final = tuple(
        c
        for c in _charges(state, scope)
        if c.created_at > now - 60
        or (c.settled_at is None and c.operation not in uncertain)
        or (c.settled_at is not None and c.settled_at > now - 60)
    )
    existing: Final = next((c for c in charges if c.operation == logical), None)
    count: Final = sum(c.created_at > now - 60 for c in charges)
    reserved: Final = sum(c.tokens for c in charges)
    return count + (existing is None) <= limits.rpm and reserved + (0 if existing else tokens) <= limits.tpm


def _scope_operations(state: Snapshot, config: PoolConfig, resource: Resource) -> tuple[Operation, ...]:
    ids: Final = frozenset(r.id for r in config.resources if r.scope == resource.scope)
    return tuple(op for op in state.operations if op.resource in ids)


def _recovery_allowed(
    state: Snapshot, config: PoolConfig, resource: Resource, health: Health, request: Admission, now: float
) -> bool:
    if request.requires_binding or (health.status == "cooldown" and health.retry_at > now):
        return False
    if health.status == "disabled" and not any(
        item.upstream == resource.upstream_id
        and item.status == "oauth_refreshed"
        and now - DARIO_HEALTH_MAX_AGE_SECONDS <= item.observed_at <= now
        and item.observed_at > (health.failed_at if health.failed_at is not None else health.retry_at)
        for item in state.dario_health
    ):
        return False
    return health.status in ("cooldown", "disabled") and not any(
        in_flight(op, config, now) for op in _scope_operations(state, config, resource)
    )


def _dario_unavailable(state: Snapshot, resource: Resource, now: float) -> bool:
    return any(
        item.upstream == resource.upstream_id
        and item.status in ("unavailable", "rate_limited")
        and (
            now < item.retry_at
            if item.status == "rate_limited" and item.retry_at
            else now - DARIO_HEALTH_MAX_AGE_SECONDS <= item.observed_at <= now
        )
        for item in state.dario_health
    )


def _resource_available(
    state: Snapshot, config: PoolConfig, resource: Resource, request: Admission, now: float
) -> bool:
    health: Final = next(h for h in state.health if h.resource == resource.id)
    exclusive: Final = not config.is_fallback(resource.id)
    if resource.id not in request.eligible:
        return False
    if health.account_on_hold or _dario_unavailable(state, resource, now):
        return False
    if exclusive and health.status != "ready" and not _recovery_allowed(state, config, resource, health, request, now):
        return False
    limit: Final = resource.limits.parallel
    if limit is not None and sum(
        in_flight(op, config, now) for op in _scope_operations(state, config, resource)
    ) >= min(limit, (health.capacity if exclusive else None) or limit):
        return False
    upstream_ids: Final = config.upstream_deployments(resource.upstream_id)
    if exclusive and any(s.client != request.client and s.resource in upstream_ids for s in state.sessions):
        return False
    if any(
        op.resource in upstream_ids
        and not op.probe
        and op.client != request.client
        and (exclusive or (limit is not None and not in_flight(op, config, now)))
        for op in state.operations
    ):
        return False
    return has_capacity(
        state, config, f"resource:{resource.scope}", resource.limits, request.tokens, now, request.operation
    )


def _ordered_primaries(state: Snapshot, config: PoolConfig) -> tuple[Resource, ...]:
    upstreams: Final = tuple(dict.fromkeys(r.upstream_id for r in config.primaries))
    previous: Final = next((r.upstream_id for r in config.resources if r.id == state.cursor), None)
    offset: Final = upstreams.index(previous) + 1 if previous in upstreams else 0
    ordered: Final = (*upstreams[offset:], *upstreams[:offset])
    ranks: Final = {upstream: index for index, upstream in enumerate(ordered)}
    return tuple(sorted(config.primaries, key=lambda resource: ranks[resource.upstream_id]))


def _choose(
    state: Snapshot, config: PoolConfig, request: Admission, session: Session | None, pinned: str | None, now: float
) -> Resource | RoutingRejectionReason:
    operations: Final = _active(state, request.client)
    active_resources: Final = frozenset(op.resource for op in operations if in_flight(op, config, now))
    if pinned is not None:
        deployments: Final = config.upstream_deployments(pinned)
        if active_resources - deployments or (session is not None and session.resource is None and active_resources):
            return "server_binding"
        return next(
            (
                r
                for r in config.selectable
                if r.id in deployments and _resource_available(state, config, r, request, now)
            ),
            "server_binding",
        )
    if session is not None and session.resource is None and active_resources:
        rate_limited: Final = any(
            h.resource in active_resources and h.status == "cooldown" and h.rate_limited for h in state.health
        )
        if request.pin_upstream or (request.logical is None and not rate_limited):
            return "active_operation"
    previous: Final = next((r for r in config.resources if session is not None and r.id == session.resource), None)
    prefer_primary: Final = (
        previous is not None and any(r.upstream_id == previous.upstream_id for r in config.fallbacks) and not operations
    )
    if previous is not None and not prefer_primary:
        siblings: Final = tuple(
            r for r in config.selectable if r.upstream_id == previous.upstream_id and r.id in request.eligible
        )
        selected: Final = next((r for r in siblings if _resource_available(state, config, r, request, now)), None)
        if selected is not None:
            return selected
        if active_resources and (siblings or request.pin_upstream):
            return "active_operation"
        sibling_ids: Final = frozenset(r.id for r in siblings)
        if not _dario_unavailable(state, previous, now) and any(
            h.status in ("ready", "probing") and h.resource in sibling_ids for h in state.health
        ):
            return "assigned_upstream_unavailable"
    candidates: Final = tuple(
        r for r in (*_ordered_primaries(state, config), *config.fallbacks) if r.id in request.eligible
    )
    if not candidates:
        return "no_eligible_deployment"
    return next((r for r in candidates if _resource_available(state, config, r, request, now)), "no_available_upstream")


def catalog_is_current(state: Snapshot, config: PoolConfig, now: float) -> bool:
    return not config.discovery or (
        state.discovered_at is not None and now - state.discovered_at < config.heartbeat_timeout
    )


def _count_routing(
    state: Snapshot, model: str | None, *, fallback_transition: bool = False, failure: Failure | None = None
) -> Snapshot:
    if model is None:
        return state
    counter: Final = next((c for c in state.routing_counters if c.model == model), RoutingCounters(model=model))
    reason: Final = failure.routing_reason if failure else None
    previous: Final = next((r.count for r in counter.rejections if r.reason == reason), 0)
    rejections: Final = (
        (
            *tuple(r for r in counter.rejections if r.reason != reason),
            RoutingRejection(reason=reason, count=previous + 1),
        )
        if reason is not None
        else counter.rejections
    )
    updated: Final = counter.model_copy(
        update={
            "fallback_transitions": counter.fallback_transitions + int(fallback_transition),
            "exhausted": counter.exhausted + int(failure is not None and failure.code == "endpoint_pool_exhausted"),
            "rejections": rejections,
        }
    )
    return state.model_copy(
        update={"routing_counters": (*tuple(c for c in state.routing_counters if c.model != model), updated)}
    )


def _routing_denied(state: Snapshot, config: PoolConfig, model: str | None, failure: Failure) -> Denied:
    return Denied(state=_count_routing(state, _routing_model(config, model), failure=failure), failure=failure)


def _routing_model(config: PoolConfig, model: str | None) -> str | None:
    return model if model in config.models else None


def _dialogue_pin(session: Session | None, dialogue: str | None) -> DialoguePin | None:
    if session is None:
        return None
    pin: Final = next((p for p in session.dialogue_pins if p.dialogue == dialogue), None)
    if pin is None and dialogue is None and session.pinned_upstream is not None:
        return DialoguePin(dialogue=None, upstream=session.pinned_upstream, last_activity=session.last_activity)
    return pin


def _reference_routing_failure(
    state: Snapshot, config: PoolConfig, request: Admission, upstream: str, now: float
) -> Failure:
    matching: Final = frozenset(r.id for r in config.selectable if r.upstream_id == upstream)
    eligible: Final = matching.intersection(request.eligible)
    known_available: Final = frozenset(
        r.id for r in config.selectable if r.id in eligible and not _dario_unavailable(state, r, now)
    )
    if any(
        h.resource in known_available
        and not h.account_on_hold
        and (h.status in ("ready", "probing") or config.is_fallback(h.resource))
        for h in state.health
    ):
        return Failure(
            code="pool_reference_upstream_busy",
            routing_reason="server_binding",
            status=503,
            message="Аккаунт, к которому привязаны серверные данные этого диалога, сейчас занят. Повторите запрос позже.",
        )
    return Failure(
        code="pool_reference_upstream_unavailable",
        routing_reason="server_binding",
        status=409,
        message="Аккаунт, к которому привязаны серверные данные этого диалога, недоступен. "
        "Начните новый диалог, чтобы продолжить работу.",
    )


def acquire(state: Snapshot, config: PoolConfig, request: Admission, now: float) -> Outcome:
    if not catalog_is_current(state, config, now):
        return Denied(state=state, failure=unavailable())
    if state.fingerprint != config.fingerprint:
        return Denied(state=state, failure=unavailable())
    current: Final = _prune(state, now)
    session: Final = next((s for s in current.sessions if s.client == request.client), None)
    repeated: Final = next((op for op in current.operations if op.id == request.operation), None)
    if repeated is not None:
        if repeated.client != request.client or not in_flight(repeated, config, now):
            return Denied(state=state, failure=unavailable())
        return Granted(state=current, resource=repeated.resource, operation=repeated.id)
    pin: Final = _dialogue_pin(session, request.dialogue) if request.requires_binding else None
    pinned: Final = pin.upstream if pin is not None else None
    if request.requires_binding and pinned is None:
        return _routing_denied(
            state,
            config,
            request.model,
            Failure(
                code="pool_reference_binding_required",
                routing_reason="server_binding",
                status=409,
                message="Не удалось найти исходный аккаунт для серверных данных этого диалога. "
                "Начните новый диалог, чтобы продолжить работу.",
            ),
        )
    logical: Final = request.logical or request.operation
    client_limits: Final = request.limits or config.client_limits
    parallel: Final = sum(in_flight(op, config, now) for op in _active(current, request.client))
    if parallel >= client_limits.parallel or not has_capacity(
        current, config, f"client:{request.client}", client_limits, request.tokens, now, logical
    ):
        return Denied(
            state=record_event(
                state, config, Event(time=now, kind="client_rate_limit", client=request.client, device=request.device)
            ),
            failure=Failure(
                code="client_rate_limit_exceeded", status=429, message="Client rate limit exceeded", retry_after=60
            ),
        )
    resource: Final = _choose(current, config, request, session, pinned, now)
    if not isinstance(resource, Resource):
        failure: Final = (
            _reference_routing_failure(current, config, request, pinned, now) if pinned else exhausted(resource)
        )
        return _routing_denied(state, config, request.model, failure)
    fallback_transition: Final = (
        config.is_fallback(resource.id)
        and (session is None or session.resource is None or not config.is_fallback(session.resource))
        and pinned is None
    )
    bound: Final = Session(
        client=request.client,
        device=request.device,
        generation=session.generation if session else request.operation,
        resource=resource.id,
        last_activity=session.last_activity if session else now,
        established=session.established if session else False,
        pinned_upstream=session.pinned_upstream if session is not None else None,
        dialogue_pins=session.dialogue_pins if session is not None else (),
    )
    health: Final = next(h for h in current.health if h.resource == resource.id)
    recovery_from: Final = (
        health.status if not config.is_fallback(resource.id) and health.status in ("cooldown", "disabled") else None
    )
    upstream_ids: Final = config.upstream_deployments(resource.upstream_id)
    operation: Final = Operation(
        id=request.operation,
        logical=logical,
        client=request.client,
        generation=bound.generation,
        resource=resource.id,
        heartbeat=now,
        health_generation=request.operation if recovery_from is not None else health.generation,
        recovery_from=recovery_from,
        counted=not request.needs_count,
        fallback_transition_model=_routing_model(config, request.model) if fallback_transition else None,
        pending_pin=resource.upstream_id if request.pin_upstream else None,
        dialogue=request.dialogue,
    )
    client_charge: Final = (
        ()
        if any(c.scope == f"client:{request.client}" and c.operation == logical for c in current.charges)
        else (Charge(scope=f"client:{request.client}", operation=logical, created_at=now, tokens=request.tokens),)
    )
    updated: Final = current.model_copy(
        update={
            "sessions": (*tuple(s for s in current.sessions if s.client != request.client), bound),
            "operations": (*current.operations, operation),
            "health": tuple(
                h.model_copy(update={"status": "probing", "generation": operation.id})
                if recovery_from is not None and h.resource in upstream_ids
                else h
                for h in current.health
            ),
            "charges": (
                *tuple(
                    c.model_copy(update={"settled_at": None, "tokens": request.tokens})
                    if request.logical is not None and c.scope == f"client:{request.client}" and c.operation == logical
                    else c
                    for c in current.charges
                ),
                *client_charge,
                Charge(
                    scope=f"resource:{resource.scope}",
                    operation=request.operation,
                    created_at=now,
                    tokens=request.tokens,
                ),
            ),
            "cursor": resource.id
            if not config.is_fallback(resource.id) and (session is None or session.resource != resource.id)
            else current.cursor,
        }
    )
    return Granted(state=updated, resource=resource.id, operation=operation.id)


def reserve_counted_tokens(
    state: Snapshot,
    config: PoolConfig,
    operation: str,
    tokens: int,
    limits: Limits | None,
    now: float,
    model: str | None = None,
) -> Outcome:
    active: Final = next((op for op in state.operations if op.id == operation), None)
    if active is None or active.quarantined or active.started or now - active.heartbeat >= config.heartbeat_timeout:
        return Denied(state=state, failure=unavailable())
    resource: Final = next(r for r in config.resources if r.id == active.resource)
    charge_keys: Final = frozenset(
        ((f"client:{active.client}", active.logical), (f"resource:{resource.scope}", active.id))
    )
    remaining: Final = state.model_copy(
        update={
            "charges": tuple(c for c in state.charges if (c.scope, c.operation) not in charge_keys),
        }
    )
    if tokens <= 0:
        return Denied(state=state, failure=unavailable())
    if not has_capacity(
        remaining, config, f"client:{active.client}", limits or config.client_limits, tokens, now, active.logical
    ):
        return Denied(
            state=state,
            failure=Failure(
                code="client_rate_limit_exceeded",
                status=429,
                message="Client rate limit exceeded",
                retry_after=60,
            ),
        )
    if not has_capacity(remaining, config, f"resource:{resource.scope}", resource.limits, tokens, now, operation):
        return _routing_denied(state, config, model, exhausted("upstream_token_capacity"))
    return Granted(
        resource=active.resource,
        operation=active.id,
        state=state.model_copy(
            update={
                "charges": tuple(
                    c.model_copy(update={"tokens": tokens}) if (c.scope, c.operation) in charge_keys else c
                    for c in state.charges
                ),
                "operations": tuple(
                    op.model_copy(update={"counted": True}) if op.id == operation else op for op in state.operations
                ),
            }
        ),
    )


def _pin_dialogue(session: Session, active: Operation, now: float) -> Session:
    if session.client != active.client or session.generation != active.generation or active.pending_pin is None:
        return session
    previous: Final = _dialogue_pin(session, active.dialogue)
    pins: Final = tuple(pin for pin in session.dialogue_pins if pin.dialogue != active.dialogue)
    origin: Final = None if previous is not None and previous.upstream != active.pending_pin else active.pending_pin
    return session.model_copy(
        update={
            "dialogue_pins": (*pins, DialoguePin(dialogue=active.dialogue, upstream=origin, last_activity=now)),
            "pinned_upstream": session.pinned_upstream if active.dialogue is not None else None,
        }
    )


def start(state: Snapshot, operation: str, now: float, config: PoolConfig | None = None) -> Snapshot:
    active: Final = next((op for op in state.operations if op.id == operation), None)
    if active is None or active.quarantined or not active.counted:
        return state
    resource: Final = next((r for r in config.resources if r.id == active.resource), None) if config else None
    if (resource is not None and _dario_unavailable(state, resource, now)) or any(
        h.resource == active.resource and h.account_on_hold for h in state.health
    ):
        return state
    if active.recovery_from is not None and not any(
        h.resource == active.resource and h.status == "probing" and h.generation == active.health_generation
        for h in state.health
    ):
        return state
    if active.pending_pin is not None and not any(
        s.client == active.client
        and s.generation == active.generation
        and s.resource is not None
        and (config is None or s.resource in config.upstream_deployments(active.pending_pin))
        for s in state.sessions
    ):
        return state
    counted: Final = (
        state if active.started else _count_routing(state, active.fallback_transition_model, fallback_transition=True)
    )
    return counted.model_copy(
        update={
            "sessions": tuple(_pin_dialogue(s, active, now) for s in state.sessions),
            "operations": tuple(
                op.model_copy(update={"started": True, "heartbeat": now}) if op.id == operation else op
                for op in state.operations
            ),
        }
    )


def heartbeat(state: Snapshot, config: PoolConfig, operation: str, now: float) -> Snapshot:
    return state.model_copy(
        update={
            "operations": tuple(
                op.model_copy(update={"heartbeat": now}) if op.id == operation and in_flight(op, config, now) else op
                for op in state.operations
            ),
        }
    )


def quarantine(state: Snapshot, operation: str) -> Snapshot:
    return state.model_copy(
        update={
            "operations": tuple(
                op.model_copy(update={"quarantined": True}) if op.id == operation else op for op in state.operations
            ),
        }
    )


def complete(
    state: Snapshot,
    config: PoolConfig,
    operation: str,
    now: float,
    actual_tokens: int | None = None,
    *,
    successful: bool = True,
) -> Snapshot:
    active: Final = next((op for op in state.operations if op.id == operation), None)
    if active is None:
        return state
    if not in_flight(active, config, now):
        return _release_uncertain(state, config, active, actual_tokens)
    remaining: Final = tuple(op for op in state.operations if op.id != operation)
    client_still_active: Final = any(op.client == active.client and in_flight(op, config, now) for op in remaining)
    resource: Final = next(r for r in config.resources if r.id == active.resource)
    upstream_ids: Final = config.upstream_deployments(resource.upstream_id)
    return state.model_copy(
        update={
            "operations": remaining,
            "sessions": tuple(_finish_session(s, active, client_still_active, now) for s in state.sessions),
            "charges": tuple(_settle(c, active, resource, now, actual_tokens) for c in state.charges),
            "health": tuple(
                _released_probe(_successful_health(h, active, resource, upstream_ids, now) if successful else h, active)
                for h in state.health
            ),
        }
    )


def _finish_session(session: Session, active: Operation, still_active: bool, now: float) -> Session:
    if session.client != active.client or session.generation != active.generation:
        return session
    pins: Final = tuple(
        pin.model_copy(update={"last_activity": now})
        if pin.dialogue == active.dialogue and active.started and active.pending_pin is not None
        else pin
        for pin in session.dialogue_pins
    )
    if still_active:
        return session.model_copy(update={"dialogue_pins": pins})
    return session.model_copy(update={"last_activity": now, "established": True, "dialogue_pins": pins})


def _settle(charge: Charge, operation: Operation, resource: Resource, now: float | None, actual: int | None) -> Charge:
    if (charge.scope, charge.operation) not in (
        (f"client:{operation.client}", operation.logical),
        (f"resource:{resource.scope}", operation.id),
    ):
        return charge
    return charge.model_copy(
        update={
            "settled_at": charge.created_at if now is None else now,
            "tokens": charge.tokens if actual is None else max(0, actual),
        }
    )


def abort(state: Snapshot, config: PoolConfig, operation: str, now: float) -> Snapshot:
    active: Final = next((op for op in state.operations if op.id == operation), None)
    if active is None:
        return state
    if active.started:
        return quarantine(state, operation)
    finished: Final = state.model_copy(
        update={"operations": tuple(op for op in state.operations if op.id != operation)}
    )
    return finished.model_copy(
        update={
            "sessions": tuple(s for s in finished.sessions if s.established or bool(_active(finished, s.client))),
            "charges": tuple(c for c in finished.charges if c.operation not in (active.id, active.logical)),
            "health": tuple(_released_probe(h, active) for h in state.health),
        }
    )


def _released_probe(health: Health, operation: Operation) -> Health:
    if health.status == "probing" and health.generation == operation.health_generation:
        if operation.recovery_from is not None:
            return health.model_copy(update={"status": operation.recovery_from})
        if operation.probe:
            return health.model_copy(update={"status": "cooldown"})
    return health


def _successful_health(
    health: Health, operation: Operation, resource: Resource, upstream_ids: frozenset[str], now: float
) -> Health:
    if health.resource not in upstream_ids or operation.probe or health.account_on_hold:
        return health
    if (
        health.status == "probing"
        and operation.recovery_from is not None
        and operation.started
        and health.generation == operation.health_generation
    ):
        return health.model_copy(
            update={"status": "ready", "success_since": now, "capacity": None, "retry_at": 0, "rate_limited": False}
        )
    if health.status != "ready":
        return health
    successful_since: Final = health.success_since if health.success_since is not None else now
    limit: Final = resource.limits.parallel
    return health.model_copy(
        update={
            "success_since": successful_since,
            "cycles": 0 if now - successful_since >= 300 else health.cycles,
            "capacity": min(limit, health.capacity + 1) if limit is not None and health.capacity is not None else None,
        }
    )


def reject(state: Snapshot, config: PoolConfig, operation: str, now: float) -> Snapshot:
    active: Final = next((op for op in state.operations if op.id == operation), None)
    if active is None:
        return state
    remaining: Final = tuple(op for op in state.operations if op.id != operation)
    finished: Final = complete(state, config, operation, now, actual_tokens=0, successful=False)
    return finished.model_copy(
        update={
            "sessions": tuple(
                s for s in state.sessions if s.established or any(op.client == s.client for op in remaining)
            ),
            "health": tuple(_released_probe(h, active) for h in state.health),
        }
    )


def record_event(state: Snapshot, config: PoolConfig, event: Event) -> Snapshot:
    retained: Final = tuple(item for item in state.events if item.time > event.time - config.event_retention_seconds)
    return state.model_copy(update={"events": (*retained, event)[-256:]})


def _release_uncertain(
    state: Snapshot, config: PoolConfig, operation: Operation, actual_tokens: int | None
) -> Snapshot:
    resource: Final = next(r for r in config.resources if r.id == operation.resource)
    return state.model_copy(
        update={
            "operations": tuple(op for op in state.operations if op.id != operation.id),
            "charges": tuple(_settle(charge, operation, resource, None, actual_tokens) for charge in state.charges),
            "health": tuple(_released_probe(health, operation) for health in state.health),
        }
    )


def sweep(state: Snapshot, config: PoolConfig, now: float) -> Snapshot:
    expired: Final = tuple(
        op for op in state.operations if not op.started and now - op.heartbeat >= config.heartbeat_timeout
    )
    released: Final = reduce(lambda current, op: abort(current, config, op.id, now), expired, state)
    quarantined: Final = released.model_copy(
        update={
            "operations": tuple(
                op.model_copy(update={"quarantined": True}) if now - op.heartbeat >= config.heartbeat_timeout else op
                for op in released.operations
            ),
            "events": tuple(event for event in released.events if event.time > now - config.event_retention_seconds),
        }
    )
    timed_out: Final = tuple(
        op for op in quarantined.operations if op.quarantined and now - op.heartbeat >= QUARANTINE_TIMEOUT_SECONDS
    )
    recovered: Final = reduce(lambda current, op: _release_uncertain(current, config, op, None), timed_out, quarantined)
    return _prune(
        recovered.model_copy(
            update={
                "health": tuple(
                    Health(resource=h.resource)
                    if config.is_fallback(h.resource) and h.status != "ready" and not h.account_on_hold
                    else h
                    for h in recovered.health
                ),
            }
        ),
        now,
    )
