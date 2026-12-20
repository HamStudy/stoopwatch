"""Retry native Sentry notifications without ever repeating agent execution."""

import asyncio
from uuid import uuid4

from .domain import Principal, Scope, StoopwatchError
from .native_seer import HOOK


class NativeDelivery:
    def __init__(self, settings, store, bridge, activity):
        self.settings, self.store, self.bridge, self.activity = settings, store, bridge, activity
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self.loop(str(uuid4())))

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def loop(self, owner):
        # Two bounded HTTP requests fit within each outbox lease. The deadline
        # also fences a stalled callback without blocking command workers.
        lease = max(self.settings.lease_seconds, 4 * self.settings.sentry.timeout_seconds)
        while True:
            delivery = None
            try:
                delivery = await self.store.native.claim(owner, lease)
                if delivery is None:
                    await asyncio.sleep(self.settings.poll_seconds)
                    continue
                async with asyncio.timeout(lease * 0.75):
                    await self.deliver(delivery)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                fields = self.fields(delivery) if delivery else {}
                self.activity.failure("native_delivery_failed", error, **fields)
                if delivery is not None:
                    try:
                        await self.record_failure(delivery, error)
                    except Exception as persistence_error:
                        self.activity.failure("native_delivery_persistence_failed", persistence_error, **fields)
                await asyncio.sleep(self.settings.poll_seconds)

    async def record_failure(self, delivery, error):
        kind = error.kind if isinstance(error, StoopwatchError) else "sentry_unavailable"
        http_status = getattr(error, "details", {}).get("http_status")
        # Revocation/deletion and invalid callbacks require an operator decision.
        # Rate limits, request timeouts and server/network errors remain durable
        # retries; there is no hidden attempt count that discards notifications.
        permanent = kind in {"forbidden", "not_found", "invalid_request", "unsupported"} or (
            type(http_status) is int and 400 <= http_status < 500 and http_status not in {408, 425, 429})
        status = "dead_letter" if permanent else "pending"
        changed = await self.store.native.advance(delivery, delivery["phase"], error=kind, status=status,
            http_status=http_status if type(http_status) is int else None,
            retry_seconds=0 if permanent else min(60, self.settings.poll_seconds * 2 ** min(delivery["attempts"], 6)))
        if changed and permanent:
            self.activity.emit("native_delivery_dead_letter", "warn", **self.fields(delivery),
                               reason=kind, http_status=http_status)
        return changed

    @staticmethod
    def fields(delivery):
        return {key: delivery[key] for key in ("organization_id", "project_id", "group_id", "run_id", "stage")} | {
            "command_id": str(delivery["command_id"])}

    async def deliver(self, delivery):
        scope = Scope.model_validate({key: delivery[key] for key in ("organization_id", "project_id", "group_id")})
        principal = Principal.model_validate(delivery["principal"])
        # Sentry creates the mirror before submitting, but its outbox stores the
        # returned state ID afterwards. Do not lose a fast result in that gap.
        if not await self.bridge.native_mirror_ready(scope, principal, delivery["run_id"], str(delivery["run_uuid"])):
            await self.store.native.advance(delivery, delivery["phase"], error="mirror_pending",
                                            retry_seconds=self.settings.poll_seconds)
            return
        if delivery["phase"] == "result":
            success = delivery["status"] == "completed"
            await self.bridge.native_callback(principal, "deliver_feature_result", {
                "organization_id": scope.organization_id, "feature_id": "autofix",
                "run_uuid": str(delivery["run_uuid"]), "status": "completed" if success else "error",
                "result": {} if success else None,
                "error": None if success else delivery["error_message"] or "Hunch did not complete"})
            hook = delivery["request"]["hook"]
            phase = "hook" if success or hook["call_on_failure"] else "done"
        else:
            # Only our pinned Autofix hook is ever called. The state metadata
            # declares the actual stopping point so it cannot trigger coding.
            await self.bridge.native_callback(principal, "call_on_completion_hook", {
                "organization_id": scope.organization_id, "module_path": HOOK, "run_id": delivery["run_id"]})
            phase = "done"
        advanced = await self.store.native.advance(delivery, phase)
        if advanced and phase == "done":
            # Native hooks may swallow downstream errors. This confirms the
            # RPC acknowledgement, not exactly-once notification effects.
            self.activity.emit("native_delivery_accepted", **self.fields(delivery))
