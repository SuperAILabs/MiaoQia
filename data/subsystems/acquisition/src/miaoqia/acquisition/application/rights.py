"""No reusable positive permits: confirmation binds every input and caller and rechecks time/current rights.

A current public-source revocation denies every tag combination from that source. Otherwise, admitted
tenants and purposes can read exact public:<source_id> inputs from registered sources in full, without
redistribution. Frozen-corpus inputs require their active policy, and mixed inputs take the intersection.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time

from miaoqia.acquisition.api import DISPLAYS, OPERATIONS, PURPOSES, SERVICE_PURPOSES, inputs, instant
from miaoqia.kernel import reqctx
from miaoqia.kernel.jsoncodec import closed


class Decisions:
    def __init__(self, registry, *, secret=None):
        self.registry = registry
        # Ephemeral response-integrity key; restart invalidates receipts, never restores permission.
        self.secret = secret or secrets.token_bytes(32)

    def _mac(self, context, request, epoch, expires, nonce):
        body = json.dumps(
            [context.encode(), request, epoch, expires, nonce],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return hmac.new(self.secret, body, hashlib.sha256).hexdigest()

    def evaluate(self, request, *, confirm=False, deadline=None):
        closed(
            request,
            {"operation", "inputs", "receipt"} if confirm else {"operation", "inputs"},
        )
        operation = request["operation"]
        if operation not in OPERATIONS:
            raise ValueError("unsupported operation")
        sources = inputs(request["inputs"])
        c = reqctx.current()
        # Current user membership and the exact service delegation are checked
        # at EVERY HTTP route before reaching here; this is an independent layer.
        if not c.tenant or not c.cell or c.purpose not in PURPOSES:
            raise PermissionError("invalid scope")
        if c.purpose in SERVICE_PURPOSES:
            if c.principal.kind != "service" or not c.principal.id.startswith("svc:"):
                raise PermissionError("service purpose requires a service principal")
        elif c.principal.kind != "user":
            raise PermissionError("interactive purpose requires a user principal")
        original = {"operation": operation, "inputs": [s.dto() for s in sources]}
        with self.registry.snapshot(deadline=deadline) as snap:
            display, redistribute, allowed = "full_text", True, True
            revocations = snap.public_revocations(source.source_id for source in sources)
            selected = []
            for source in sources:
                if revocations.get(source.source_id):
                    allowed = False
                elif source.source_id in revocations and source.tags == (f"public:{source.source_id}",):
                    redistribute = False
                else:
                    selected.append((source, snap.versions(source)))
            now = snap.current_time()
            for source, versions in selected:
                if versions is None:
                    allowed = False
                    continue
                for p in versions:
                    if (
                        p["source_id"] != source.source_id
                        or {"tenant": c.tenant, "cell": c.cell} not in p["scopes"]
                        or c.purpose not in p["purposes"]
                        or not instant(p["effective_at"])
                        <= now
                        < instant(p["expires_at"])
                    ):
                        allowed = False
                    display = DISPLAYS[
                        min(DISPLAYS.index(display), DISPLAYS.index(p["display"]))
                    ]
                    redistribute = redistribute and p["redistribution"]
            allowed = allowed and display != "none"
            receipt = None
            if confirm:
                r = closed(request["receipt"], {"epoch", "expires", "nonce", "mac"})
                if (
                    type(r["epoch"]) is not int
                    or type(r["expires"]) is not int
                    or not isinstance(r["nonce"], str)
                    or len(r["nonce"]) != 32
                    or not isinstance(r["mac"], str)
                    or len(r["mac"]) != 64
                ):
                    raise ValueError("invalid receipt")
                expected = self._mac(c, original, r["epoch"], r["expires"], r["nonce"])
                allowed = (
                    allowed
                    and r["epoch"] == snap.epoch
                    and now.timestamp() < r["expires"]
                    and hmac.compare_digest(r["mac"], expected)
                )
            elif allowed:
                expires = int(now.timestamp()) + 30
                nonce = secrets.token_hex(16)
                receipt = {
                    "epoch": snap.epoch,
                    "expires": expires,
                    "nonce": nonce,
                    "mac": self._mac(c, original, snap.epoch, expires, nonce),
                }
            result = {
                "allowed": bool(allowed),
                "display": display if allowed else "none",
                "redistribution": bool(redistribute and allowed),
                "epoch": snap.epoch,
            }
            if receipt is not None:
                result["receipt"] = receipt
            return result

    def status(self, *, deadline=None):
        with self.registry.snapshot(deadline=deadline):
            return {
                "domain_service": "not_live",
                "capability": "frozen_and_public_source_rights",
            }

    def health(self, request=None, *, deadline=None):
        if request is None:
            payload = {}
        else:
            if not isinstance(request, dict) or not set(request) <= {"source_ids"}:
                raise ValueError("invalid object")
            payload = request
        raw_sources = payload.get("source_ids")
        source_ids = None
        if raw_sources is not None:
            if not isinstance(raw_sources, list) or len(raw_sources) > 512:
                raise ValueError("invalid source_ids")
            source_ids = []
            for item in raw_sources:
                if not isinstance(item, str) or not 1 <= len(item) <= 128:
                    raise ValueError("invalid source_id")
                source_ids.append(item)
        cache_key = None if source_ids is None else tuple(sorted(set(source_ids)))
        now = time.monotonic()
        with self.registry._health_lock:
            cached = self.registry._health_cache.get(cache_key)
            if cached is not None and cached[0] > now:
                return dict(cached[1])
        with self.registry.snapshot(deadline=deadline) as snap:
            summary = snap.source_health_summary(source_ids)
        with self.registry._health_lock:
            self.registry._health_cache[cache_key] = (now + 45.0, dict(summary))
        return summary
