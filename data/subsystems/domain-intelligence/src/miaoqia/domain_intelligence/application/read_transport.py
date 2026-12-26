"""Internal data-api endpoints and their request-local read admission."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
import re
import threading
import time

from miaoqia.acquisition.api import DISPLAYS, ID as SOURCE_ID, inputs as source_inputs
from miaoqia.evidence.api import ResolvedEvidence, SnapshotURLReader, Unbound
from miaoqia.evidence.api.chunks import MAX_NOTICE_CHUNKS
from miaoqia.kernel import reqctx
from miaoqia.kernel.internal_http import INTERACTIVE, SERVICE_PURPOSES, PreparedResponse, Problem, closed
from miaoqia.sdk.canon import brand_owner_orgs, classify_brand, expand_org_aliases, expand_org_query, extract_brands_from_text, owner_brands_exact_or_branch, strip_cjk_inner_spaces

from ..api import Basis
from .capabilities import DomainCapabilitiesReader
from .source_catalog import load_default_excluded_sources

_FACT_ID = re.compile(r"(?:ntc|pp)_[A-Za-z0-9_-]{1,128}")
_NOTICE_ID = re.compile(r"ntc_[0-9A-HJKMNP-TV-Z]{26}")
_ORG_ID = re.compile(r"org_[0-9A-HJKMNP-TV-Z]{26}")
_USCC_ID = re.compile(r"[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}")
_EVIDENCE_ID = re.compile(r"ev_[A-Za-z0-9_-]{1,128}")
_STRICT_EV_ID = re.compile(r"ev_[0-9A-HJKMNP-TV-Z]{26}")
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", re.ASCII | re.IGNORECASE)
_MAX_INT64 = (1 << 63) - 1
_MAX_RIGHTS_INPUTS = 64
_GET_PUBLIC_ORGANIZATION = "data.get_public_organization"
_GET_ORGANIZATION_DOSSIER = "data.get_organization_dossier"
_LOOKUP_ORGANIZATIONS = "data.lookup_organizations"
_GET_CAPABILITIES = "data.get_capabilities"
_SEARCH_AWARD_ITEMS = "data.search_award_items"
_ORG_DOSSIER_SECTIONS = frozenset({
    "summary", "registration", "won_history", "procured_history", "supplied_brands", "statistics",
})
RIGHTS_OPERATIONS = {
    "data.get_fact": "fact_read", "data.get_facts_batch": "fact_read",
    "data.fact_history": "fact_read", "data.query_facts": "fact_read",
    "data.bid_result_units": "fact_read", "data.fact_units": "fact_read",
    _GET_ORGANIZATION_DOSSIER: "fact_read",
    _LOOKUP_ORGANIZATIONS: "fact_read",
    _GET_CAPABILITIES: "fact_read",
    _SEARCH_AWARD_ITEMS: "fact_read",
    "data.resolve_evidence": "evidence_resolve",
    "data.get_notice_chunk": "evidence_resolve",
    _GET_PUBLIC_ORGANIZATION: "evidence_resolve",
}

_admitted = ContextVar("miaoqia_admitted_evidence", default=(frozenset(), "none"))
_READ_IO_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mq-read-io")
_DENIED_HINT_TTL_SECONDS = 300.0
_DENIED_HINT_MAX_ENTRIES = 256


def _submit_with_ctx(fn, *args, **kwargs):
    """Run a leaf I/O callable on _READ_IO_POOL with a copy of the caller ContextVar state."""
    return _READ_IO_POOL.submit(copy_context().run, fn, *args, **kwargs)


def _await_futures(futs):
    """Collect futures in order, cancelling remaining work on the first failure."""
    out = []
    for idx, fut in enumerate(futs):
        try:
            out.append(fut.result())
        except Exception:
            for rem in futs[idx + 1:]:
                rem.cancel()
            raise
    return out


def _run_confirmations(confirmations: list, remaining_deadline) -> None:
    """Confirm multiple prepared rights callbacks in parallel when 2+ are present."""
    if not confirmations:
        return
    if len(confirmations) == 1:
        confirmations[0](remaining_deadline)
        return
    _await_futures([_submit_with_ctx(fn, remaining_deadline) for fn in confirmations])


def admitted_display(groups, purpose):
    """Only evidence from the groups explicitly admitted in this request can display."""
    admitted, display = _admitted.get()
    if not groups or not set(groups) <= admitted:
        return "none"
    return display


class ReadAuthorization:
    """Confirm the same operation, caller, exact source inputs and display."""

    def __init__(self, rights, identity):
        self.rights, self.identity = rights, identity
        # Non-authoritative ordering hint only: speeds up suspect-source partitioning without caching permits or skipping live checks.
        self._recently_denied: dict[str, float] = {}
        self._denied_lock = threading.Lock()

    def _snapshot_denied_hints(self, now: float) -> set[str]:
        with self._denied_lock:
            expired = [sid for sid, ts in self._recently_denied.items() if now - ts > _DENIED_HINT_TTL_SECONDS]
            for sid in expired:
                self._recently_denied.pop(sid, None)
            return set(self._recently_denied.keys())

    def _record_denied_hints(self, sids, now: float) -> None:
        if not sids:
            return
        with self._denied_lock:
            expired = [sid for sid, ts in self._recently_denied.items() if now - ts > _DENIED_HINT_TTL_SECONDS]
            for sid in expired:
                self._recently_denied.pop(sid, None)
            for sid in sids:
                self._recently_denied[sid] = now
            if len(self._recently_denied) > _DENIED_HINT_MAX_ENTRIES:
                by_age = sorted(self._recently_denied.items(), key=lambda kv: kv[1])
                for sid, _ in by_age[: len(self._recently_denied) - _DENIED_HINT_MAX_ENTRIES]:
                    self._recently_denied.pop(sid, None)

    def _clear_denied_hints(self, sids) -> None:
        if not sids:
            return
        with self._denied_lock:
            for sid in sids:
                self._recently_denied.pop(sid, None)

    def _confirm_subset_parallel(
        self, confirm_req: dict, display: str, is_interactive: bool, remaining_deadline
    ) -> None:
        status_fut = _submit_with_ctx(self.rights.status, deadline=remaining_deadline)
        confirm_fut = _submit_with_ctx(self.rights.confirm, confirm_req, deadline=remaining_deadline)
        if is_interactive:
            try:
                self.identity.resolve(deadline=remaining_deadline)
            except Exception:
                status_fut.cancel()
                confirm_fut.cancel()
                raise
        try:
            status_fut.result()
        except Exception:
            confirm_fut.cancel()
            raise
        result = confirm_fut.result()
        if result.get("allowed") is not True or result.get("display") != display:
            raise PermissionError("authorization expired or revoked")

    def _validate_and_current(self, operation: str, deadline, *, check_current: bool = True):
        ctx = reqctx.current()
        ctx.validate()
        if not ctx.tenant or not ctx.cell:
            raise PermissionError("tenant context required")
        if ctx.purpose == INTERACTIVE:
            if ctx.principal.kind != "user":
                raise PermissionError("active user context required")
        elif ctx.purpose in SERVICE_PURPOSES:
            if ctx.principal.kind != "service" or not ctx.principal.id.startswith("svc:"):
                raise PermissionError("delegated service context required")
        else:
            raise PermissionError("unsupported purpose")

        def current(remaining_deadline):
            if ctx.purpose == INTERACTIVE:
                status_fut = _submit_with_ctx(self.rights.status, deadline=remaining_deadline)
                try:
                    self.identity.resolve(deadline=remaining_deadline)
                except Exception:
                    status_fut.cancel()
                    raise
                status_fut.result()
            else:
                self.rights.status(deadline=remaining_deadline)

        if operation not in RIGHTS_OPERATIONS:
            raise ValueError("unsupported data-read operation")
        if check_current:
            current(deadline)
        return current

    def prepare(self, operation, inputs, deadline):
        _admitted.set((frozenset(), "none"))
        current = self._validate_and_current(operation, deadline, check_current=False)
        is_interactive = reqctx.current().purpose == INTERACTIVE
        if not inputs:
            current(deadline)
            return current

        try:
            groups = source_inputs(inputs)
        except ValueError:
            raise Problem(503) from None
        request = {"operation": RIGHTS_OPERATIONS[operation], "inputs": [source.dto() for source in groups]}
        status_fut = _submit_with_ctx(self.rights.status, deadline=deadline)
        resolve_fut = _submit_with_ctx(self.rights.resolve, request, deadline=deadline)
        if is_interactive:
            try:
                self.identity.resolve(deadline=deadline)
            except Exception:
                status_fut.cancel()
                resolve_fut.cancel()
                raise
        try:
            status_fut.result()
        except Exception:
            resolve_fut.cancel()
            raise
        decision = resolve_fut.result()
        if decision.get("allowed") is not True:
            raise PermissionError("source groups denied")
        display = decision.get("display")
        if "receipt" not in decision or display not in DISPLAYS[1:]:
            raise Problem(503)
        if operation == _GET_PUBLIC_ORGANIZATION:
            if display != "full_text":
                raise PermissionError("full public organization proof access required")
        elif RIGHTS_OPERATIONS[operation] == "evidence_resolve":
            _admitted.set((frozenset(groups), display))

        confirm_req = {**request, "receipt": decision["receipt"]}

        def confirm(remaining_deadline):
            self._confirm_subset_parallel(confirm_req, display, is_interactive, remaining_deadline)

        return confirm

    def prepare_subset(
        self,
        operation: str,
        source_ids,
        deadline,
        *,
        check_current: bool = True,
    ) -> tuple[dict[str, bool], list]:
        """Partition candidate fact_read source_ids into admitted/denied via binary split and <=64-input receipts."""
        if RIGHTS_OPERATIONS.get(operation) != "fact_read":
            raise ValueError("subset admission is only valid for fact_read")
        is_interactive = reqctx.current().purpose == INTERACTIVE
        self._validate_and_current(operation, deadline, check_current=check_current)
        ordered = sorted(set(source_ids))
        if not ordered:
            return {}, []

        right_op = RIGHTS_OPERATIONS[operation]

        def _resolve_chunk(groups):
            request = {"operation": right_op, "inputs": [source.dto() for source in groups]}
            decision = self.rights.resolve(request, deadline=deadline)
            allowed = decision.get("allowed")
            if allowed is True:
                if "receipt" not in decision or decision.get("display") not in DISPLAYS[1:]:
                    raise Problem(503)
                return decision
            if allowed is False:
                return None
            raise Problem(503)

        def _make_confirm(groups, decision):
            confirm_req = {
                "operation": right_op,
                "inputs": [source.dto() for source in groups],
                "receipt": decision["receipt"],
            }
            display = decision["display"]

            def confirm(remaining_deadline):
                self._confirm_subset_parallel(confirm_req, display, is_interactive, remaining_deadline)

            return confirm

        def _resolve_wave(sub_list):
            if not sub_list:
                return []
            if len(sub_list) == 1:
                return [_resolve_chunk(sub_list[0])]
            return _await_futures([_submit_with_ctx(_resolve_chunk, sub) for sub in sub_list])

        def _parallel_binary_split(initial_groups, passing_chunks: list[tuple[tuple, dict]], newly_denied: list[str], admit_map: dict[str, bool]) -> None:
            if len(initial_groups) == 1:
                sid = initial_groups[0].source_id
                admit_map[sid] = False
                newly_denied.append(sid)
                return
            mid0 = len(initial_groups) // 2
            wave = [initial_groups[:mid0], initial_groups[mid0:]]
            while wave:
                decs = _resolve_wave(wave)
                next_wave = []
                for sub, dec in zip(wave, decs):
                    if dec is not None:
                        for g in sub:
                            admit_map[g.source_id] = True
                        passing_chunks.append((sub, dec))
                    elif len(sub) == 1:
                        sid = sub[0].source_id
                        admit_map[sid] = False
                        newly_denied.append(sid)
                    else:
                        m = len(sub) // 2
                        next_wave.append(sub[:m])
                        next_wave.append(sub[m:])
                wave = next_wave

        now = time.monotonic()
        denied_hints = self._snapshot_denied_hints(now)
        admit_map: dict[str, bool] = {}
        confirms: list = []
        for start in range(0, len(ordered), _MAX_RIGHTS_INPUTS):
            chunk_sids = ordered[start:start + _MAX_RIGHTS_INPUTS]
            try:
                slice_groups = source_inputs([{"source_id": sid, "tags": [f"public:{sid}"]} for sid in chunk_sids])
            except ValueError:
                raise Problem(503) from None

            likely_ok = tuple(g for g in slice_groups if g.source_id not in denied_hints)
            suspect = tuple(g for g in slice_groups if g.source_id in denied_hints)

            passing_chunks: list[tuple[tuple, dict]] = []
            newly_denied: list[str] = []
            restored_hints: list[str] = []
            refreshed_hints: list[str] = []

            if suspect:
                probe_targets: list[tuple] = []
                if likely_ok:
                    probe_targets.append(likely_ok)
                for g in suspect:
                    probe_targets.append((g,))
                probe_decisions = _resolve_wave(probe_targets)
                idx = 0
                likely_ok_dec = None
                if likely_ok:
                    likely_ok_dec = probe_decisions[0]
                    idx = 1
                for g, s_dec in zip(suspect, probe_decisions[idx:]):
                    if s_dec is not None:
                        admit_map[g.source_id] = True
                        restored_hints.append(g.source_id)
                        passing_chunks.append(((g,), s_dec))
                    else:
                        admit_map[g.source_id] = False
                        refreshed_hints.append(g.source_id)
                if likely_ok:
                    if likely_ok_dec is not None:
                        for g in likely_ok:
                            admit_map[g.source_id] = True
                        passing_chunks.append((likely_ok, likely_ok_dec))
                    else:
                        _parallel_binary_split(likely_ok, passing_chunks, newly_denied, admit_map)
            else:
                slice_decision = _resolve_chunk(slice_groups)
                if slice_decision is not None:
                    for sid in chunk_sids:
                        admit_map[sid] = True
                    confirms.append(_make_confirm(slice_groups, slice_decision))
                    continue
                _parallel_binary_split(slice_groups, passing_chunks, newly_denied, admit_map)

            if restored_hints:
                self._clear_denied_hints(restored_hints)
            if newly_denied or refreshed_hints:
                self._record_denied_hints([*newly_denied, *refreshed_hints], now)

            if not passing_chunks:
                continue
            if len(passing_chunks) == 1:
                sub_groups, sub_decision = passing_chunks[0]
                confirms.append(_make_confirm(sub_groups, sub_decision))
            else:
                admitted_groups = tuple(
                    sorted((g for grp, _ in passing_chunks for g in grp), key=lambda x: x.source_id)
                )
                unified_decision = _resolve_chunk(admitted_groups)
                if unified_decision is None:
                    raise Problem(503)
                confirms.append(_make_confirm(admitted_groups, unified_decision))

        return admit_map, confirms


def _basis(value):
    value = closed(value, {"view", "recorded_cutoff"})
    view, cutoff = value["view"], value["recorded_cutoff"]
    if view == "known_at":
        if not isinstance(cutoff, str) or not _INSTANT.fullmatch(cutoff):
            raise ValueError("known_at cutoff required")
        cutoff = datetime.fromisoformat(cutoff.upper().replace("Z", "+00:00"))
    return Basis(view, cutoff)


def _basis_dto(basis):
    return {"view": basis.view, "recorded_cutoff": basis.recorded_cutoff.isoformat() if basis.recorded_cutoff else None}


def _identifier(value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def _bounded(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("integer out of bounds")
    return value


def _fact_request(body):
    if not isinstance(body, dict) or not {"fact_id", "basis", "version"} <= set(body) <= {"fact_id", "basis", "version", "include_related"}:
        raise ValueError("invalid object")
    if "include_related" in body and type(body["include_related"]) is not bool:
        raise ValueError("invalid include_related")
    version = body["version"]
    return (_identifier(body["fact_id"], _FACT_ID), _basis(body["basis"]),
            None if version is None else _bounded(version, 1, _MAX_INT64))


def _page(page):
    return {"basis": _basis_dto(page.basis), "items": list(page.items), "next_cursor": page.next_cursor}


class _NonPublicOrganization(Exception):
    pass


def _parse_approved_sources(body: dict) -> frozenset[str] | None:
    if "approved_sources" not in body or body["approved_sources"] is None:
        return None
    raw_approved = body["approved_sources"]
    if not isinstance(raw_approved, list) or len(raw_approved) > 256:
        raise ValueError("approved_sources must be a list of <= 256 strings")
    validated_approved: list[str] = []
    for src in raw_approved:
        if not isinstance(src, str) or not SOURCE_ID.fullmatch(src):
            raise ValueError("invalid approved source_id")
        validated_approved.append(src)
    return frozenset(validated_approved)


def _isoformat_utc(dt: object) -> str | None:
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _public_organization(bind, admit):
    operation = _GET_PUBLIC_ORGANIZATION

    def read(body, deadline):
        body = closed(body, {"org_id", "version"})
        org_id = _identifier(body["org_id"], _ORG_ID)
        version = _bounded(body["version"], 1, _MAX_INT64)
        request_confirmation = admit(operation, [], deadline)
        admitted_groups = ()
        source_confirmation = None

        def select(read_deadline):
            def authorize(caller, owner_operation, groups):
                nonlocal admitted_groups, source_confirmation
                if caller != reqctx.current() or owner_operation != "get_entity":
                    raise PermissionError("public organization read scope required")
                if not groups:
                    return lambda: True  # The request already passed its separate admission.
                if any(group.tags != (f"public:{group.source_id}",) for group in groups):
                    raise _NonPublicOrganization
                if source_confirmation is None:
                    admitted_groups = groups
                    source_confirmation = admit(operation, [group.dto() for group in groups], read_deadline)
                elif admitted_groups != groups:
                    raise Problem(503)

                def confirm():
                    source_confirmation(read_deadline)
                    return True

                return confirm

            try:
                return bind(authorize, read_deadline).get_entity(org_id, version=version, require_current=True)
            except _NonPublicOrganization:
                return None
            except (Problem, PermissionError):
                raise
            except Exception:
                raise Problem(503) from None

        result = select(deadline)
        if result is None or result.organization.identifier.namespace != "cn-uscc":
            # A selected head might cease to be current during proof. Reconfirm any grant already used.
            return PreparedResponse(None, source_confirmation or request_confirmation)
        organization = result.organization
        if source_confirmation is None or (organization.org_id, organization.version) != (org_id, version):
            raise Problem(503)

        def confirm_current(final_deadline):
            if select(final_deadline) != result:
                raise Problem(503)
            source_confirmation(final_deadline)

        return PreparedResponse({
            "org_id": org_id, "version": version, "name": organization.name, "uscc": organization.identifier.value,
            "rights_tags": sorted({group.tags[0] for group in admitted_groups}),
        }, confirm_current)

    return read


def routes(facts, evidence, *, admit, evidence_groups, notice_chunks=None, bind_public_organizations=None, org_profiles=None, capabilities=None):
    """Authorize a frozen fact DTO or a fixed evidence handle, then confirm before sending."""
    _raw_admit = admit
    _read_authz = (
        getattr(_raw_admit, "__self__", None)
        if isinstance(getattr(_raw_admit, "__self__", None), ReadAuthorization)
        and getattr(_raw_admit, "__func__", None) is ReadAuthorization.prepare
        else None
    )
    excluded_sources = load_default_excluded_sources(
        capabilities.packs_dir if isinstance(capabilities, DomainCapabilitiesReader) else None
    )

    def _admit_checked(operation, groups, deadline):
        if excluded_sources and groups:
            for g in groups:
                sid = g.get("source_id") if isinstance(g, dict) else getattr(g, "source_id", None)
                if sid and sid in excluded_sources:
                    raise PermissionError(f"source excluded: {sid}")
        return _raw_admit(operation, groups, deadline)

    admit = _admit_checked

    def prepare_fact(operation, select, dto, deadline):
        try:
            value, groups = facts.prepare_read(select, deadline=deadline)
        except (ValueError, TypeError):
            # After request validation these errors originate in owner data/closure.
            raise Problem(503) from None
        confirm = admit(operation, groups, deadline)
        return PreparedResponse(dto(value), confirm)

    def get_fact(body, deadline):
        fact_id, basis, version = _fact_request(body)
        include_related = bool(body.get("include_related", False))

        def _dto(value):
            if value is None:
                return None
            payload = {"basis": _basis_dto(value.basis), "fact": value.fact}
            if (
                isinstance(value.fact, dict)
                and isinstance(value.fact.get("id"), str)
                and value.fact["id"].startswith("ntc_")
            ):
                if basis.view == "current":
                    try:
                        pl = facts.project_links_batch([value.fact], deadline=deadline).get(value.fact["id"])
                    except (ValueError, TypeError):
                        raise Problem(503) from None
                    if pl is not None:
                        payload["project_link"] = pl
                    try:
                        nt = facts.notice_temporal_for_fact(value.fact, deadline=deadline)
                    except (ValueError, TypeError):
                        raise Problem(503) from None
                    if nt is not None:
                        payload["notice_temporal"] = nt
                snap_ref = value.fact.get("snapshot_ref")
                if isinstance(evidence, SnapshotURLReader) and isinstance(snap_ref, str) and snap_ref.startswith("snp_"):
                    try:
                        s_url = evidence.snapshot_source_url(snap_ref, deadline=deadline)
                    except (ValueError, TypeError):
                        s_url = None
                    if isinstance(s_url, str) and s_url.startswith(("http://", "https://")):
                        payload["source_url"] = s_url
            return payload

        resp = prepare_fact(
            "data.get_fact",
            lambda query: query.get_fact(fact_id, basis, version=version, deadline=deadline),
            _dto,
            deadline,
        )
        if (
            basis.view == "current"
            and resp.payload is not None
            and isinstance(resp.payload.get("fact"), dict)
            and fact_id.startswith("ntc_")
            and "project_link" not in resp.payload
        ):
            notice_fact = resp.payload["fact"]
            own_pub_sources = {
                t[len("public:"):]
                for t in (notice_fact.get("rights_tags") or ())
                if isinstance(t, str) and t.startswith("public:")
            }
            try:
                pl_sources = facts.project_link_sources_batch([notice_fact], deadline=deadline)
            except (ValueError, TypeError):
                raise Problem(503) from None
            extra_pl_sids = pl_sources - own_pub_sources
            if extra_pl_sids:
                admit_pl_map, pl_confirms = _admit_sources_batched(
                    "data.get_fact", extra_pl_sids, deadline, current_verified=True,
                )
                admitted_pl_sids = {s for s, ok in admit_pl_map.items() if ok}
                if admitted_pl_sids:
                    try:
                        pl = facts.project_links_batch(
                            [notice_fact],
                            approved_sources=frozenset(own_pub_sources | admitted_pl_sids),
                            deadline=deadline,
                        ).get(fact_id)
                    except (ValueError, TypeError):
                        raise Problem(503) from None
                    if pl is not None:
                        resp.payload["project_link"] = pl
                        if pl_confirms:
                            base_confirm = resp.before_send

                            def _confirm_pl(final_deadline, _base=base_confirm, _fns=pl_confirms):
                                _run_confirmations([_base, *_fns], final_deadline)

                            resp = PreparedResponse(resp.payload, _confirm_pl)
        if not include_related or resp.payload is None or not fact_id.startswith("pp_"):
            return resp
        try:
            raw_cands = facts.related_project_candidates(resp.payload["fact"], basis, deadline=deadline)
        except (ValueError, TypeError):
            raise Problem(503) from None
        if not raw_cands:
            return resp
        cand_sources = {
            g["source_id"]
            for _, _, cand_groups in raw_cands
            for g in cand_groups
            if isinstance(g, dict) and g.get("source_id") and g.get("tags") == [f"public:{g['source_id']}"]
        }
        admit_map, rel_confirms = (
            _admit_sources_batched("data.get_fact", cand_sources, deadline, current_verified=True)
            if cand_sources
            else ({}, [])
        )
        related_items: list[dict] = []
        for cfact, rel_type, cand_groups in raw_cands:
            c_sids: list[str] = []
            pure_public = True
            for g in cand_groups:
                if not isinstance(g, dict) or not g.get("source_id") or g.get("tags") != [f"public:{g['source_id']}"]:
                    pure_public = False
                    break
                c_sids.append(g["source_id"])
            if not pure_public or not c_sids or not all(admit_map.get(s) for s in c_sids):
                continue
            title_obj = cfact.get("title") if isinstance(cfact.get("title"), dict) else {}
            title_val = (title_obj.get("value") or "").strip()[:512] if isinstance(title_obj.get("value"), str) else ""
            if not title_val:
                continue
            item: dict = {
                "project_id": cfact["id"],
                "relation_type": rel_type,
                "scope": cfact.get("_scope") or "main",
                "title": title_val,
                "stage": str(cfact.get("stage") or "announced"),
                "rights_tags": sorted({f"public:{s}" for s in c_sids}),
            }
            if isinstance(cfact.get("project_code"), dict) and isinstance(cfact["project_code"].get("value"), str):
                pc = cfact["project_code"]["value"].strip()[:160]
                if pc:
                    item["project_code"] = pc
            if isinstance(cfact.get("buyer"), dict) and isinstance(cfact["buyer"].get("name_raw"), str):
                bn = cfact["buyer"]["name_raw"].strip()[:512]
                if bn:
                    item["buyer_name"] = bn
            if isinstance(cfact.get("budget"), dict) and cfact["budget"].get("currency") == "CNY":
                try:
                    bval = float(cfact["budget"]["value"])
                    if bval >= 0:
                        item["budget_cny"] = bval
                except (KeyError, TypeError, ValueError):
                    pass
            if isinstance(cfact.get("award_amount"), dict) and cfact["award_amount"].get("currency") == "CNY":
                try:
                    aval = float(cfact["award_amount"]["value"])
                    if aval >= 0:
                        item["award_amount_cny"] = aval
                except (KeyError, TypeError, ValueError):
                    pass
            if isinstance(cfact.get("first_published_at"), dict) and isinstance(cfact["first_published_at"].get("value"), str):
                fp = cfact["first_published_at"]["value"].strip()
                if _INSTANT.fullmatch(fp):
                    item["first_published_at"] = fp
            if isinstance(title_obj.get("prov"), dict) and isinstance(title_obj["prov"].get("evidence_ref"), str):
                ev_ref = title_obj["prov"]["evidence_ref"]
                if _EVIDENCE_ID.fullmatch(ev_ref):
                    item["evidence_ref"] = ev_ref
            related_items.append(item)
        if related_items:
            resp.payload["related_projects"] = related_items
        if rel_confirms:
            primary_confirm = resp.before_send

            def _confirm_all(final_deadline):
                _run_confirmations([primary_confirm, *rel_confirms], final_deadline)

            return PreparedResponse(resp.payload, _confirm_all)
        return resp

    def get_facts_batch(body, deadline):
        if not isinstance(body, dict) or not {"basis", "items"} <= set(body) <= {"basis", "items", "approved_sources"}:
            raise ValueError("invalid object")
        basis = _basis(body["basis"])
        if basis.view != "current":
            raise ValueError("batch read requires current basis")
        raw_items = body["items"]
        if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 64:
            raise ValueError("batch items must have length 1..64")
        requested_approved = _parse_approved_sources(body)
        seen_versions: dict[str, int] = {}
        pairs_req: list[tuple[str, int]] = []
        for entry in raw_items:
            entry = closed(entry, {"fact_id", "version"})
            fid = _identifier(entry["fact_id"], _FACT_ID)
            ver = _bounded(entry["version"], 1, _MAX_INT64)
            prior = seen_versions.get(fid)
            if prior is None:
                seen_versions[fid] = ver
                pairs_req.append((fid, ver))
            elif prior != ver:
                raise ValueError("conflicting versions for fact_id in batch")

        preloaded_extras = None
        try:
            loaded, bundle_sibs, bundle_pls, bundled_temps, preloaded_extras = (
                facts.prepare_facts_batch_with_preloaded(pairs_req, current_only=True, deadline=deadline)
            )
        except (ValueError, TypeError):
            raise Problem(503) from None
        bundled_extra_sources = bundle_sibs | bundle_pls

        # Deduplicate distinct source groups and admit every source upfront (fails closed on any denied source).
        unique_groups: list[dict] = []
        seen_groups: set[tuple[str, tuple[str, ...]]] = set()
        for _, groups in loaded:
            for g in groups:
                key = (g["source_id"], tuple(sorted(g.get("tags", ()))))
                if key not in seen_groups:
                    seen_groups.add(key)
                    unique_groups.append(g)

        if not unique_groups:
            confirm = admit("data.get_facts_batch", [], deadline)
            return PreparedResponse({"basis": _basis_dto(basis), "items": []}, confirm)

        admitted_public_sources = {
            g["source_id"]
            for g in unique_groups
            if set(g.get("tags", ())) == {f"public:{g['source_id']}"}
        }
        candidate_extra = set(bundled_extra_sources) - admitted_public_sources
        if requested_approved is not None:
            candidate_extra &= requested_approved

        extra_fut = None
        if loaded and candidate_extra:
            extra_fut = _submit_with_ctx(
                _admit_sources_batched,
                "data.get_facts_batch",
                candidate_extra,
                deadline,
                current_verified=True,
            )
        try:
            confirmations = [
                admit("data.get_facts_batch", unique_groups[i:i + 64], deadline)
                for i in range(0, len(unique_groups), 64)
            ]
        except Exception:
            if extra_fut is not None:
                extra_fut.cancel()
            raise

        loaded_facts = [fact for fact, _ in loaded]
        notice_temporals: dict[str, dict] = bundled_temps
        project_links: dict[str, dict] = {}
        notice_clusters: dict[str, dict] = {}
        if loaded:
            verified_sources = set(admitted_public_sources)
            if requested_approved is not None:
                verified_sources &= requested_approved
            if extra_fut is not None:
                extra_admit_map, extra_confirms = extra_fut.result()
                confirmations.extend(extra_confirms)
                verified_sources.update(sid for sid, ok in extra_admit_map.items() if ok)

            try:
                extra_kwargs = (
                    {"preloaded_extras": preloaded_extras}
                    if preloaded_extras is not None
                    else {}
                )
                project_links, notice_clusters = facts.resolve_facts_batch_extras(
                    loaded_facts,
                    approved_sources=frozenset(verified_sources),
                    need_project_links=True,
                    need_clusters=True,
                    deadline=deadline,
                    **extra_kwargs,
                )
            except (ValueError, TypeError):
                raise Problem(503) from None

        def confirm_all(remaining_deadline):
            _run_confirmations(confirmations, remaining_deadline)

        payload: dict = {"basis": _basis_dto(basis), "items": [fact for fact, _ in loaded]}
        if project_links:
            payload["project_links"] = project_links
        if notice_temporals:
            payload["notice_temporals"] = notice_temporals
        if notice_clusters:
            payload["notice_clusters"] = notice_clusters
        return PreparedResponse(payload, confirm_all)

    def history(body, deadline):
        body = closed(body, {"fact_id", "basis", "after", "limit"})
        fact_id, basis = _identifier(body["fact_id"], _FACT_ID), _basis(body["basis"])
        after, limit = _bounded(body["after"], 0, _MAX_INT64), _bounded(body["limit"], 1, 100)
        return prepare_fact("data.fact_history",
                            lambda query: query.get_fact_history(fact_id, basis, after=after, limit=limit, deadline=deadline),
                            _page, deadline)

    def query_facts(body, deadline):
        body = closed(body, {"info_domain", "object_type", "basis", "after", "limit"})
        domain, object_type, after = body["info_domain"], body["object_type"], body["after"]
        if not all(isinstance(v, str) and v for v in (domain, object_type)) or not isinstance(after, str):
            raise ValueError("invalid query")
        basis, limit = _basis(body["basis"]), _bounded(body["limit"], 1, 100)
        return prepare_fact("data.query_facts",
                            lambda query: query.query_facts(domain, object_type, basis, after=after, limit=limit, deadline=deadline),
                            _page, deadline)

    def units(body, deadline):
        fact_id, basis, version = _fact_request(body)
        return prepare_fact("data.bid_result_units",
                            lambda query: query.bid_result_units(fact_id, basis, version=version, deadline=deadline),
                            _page, deadline)

    def unified_units(body, deadline):
        fact_id, basis, version = _fact_request(body)
        return prepare_fact("data.fact_units",
                            lambda query: query.fact_units(fact_id, basis, version=version, deadline=deadline),
                            _page, deadline)

    def resolve(body, deadline):
        ref = _identifier(closed(body, {"evidence_ref"})["evidence_ref"], _EVIDENCE_ID)
        token = _admitted.set((frozenset(), "none"))
        try:
            try:
                groups = evidence_groups(ref, deadline)
            except Unbound:
                groups = []
            confirm = admit("data.resolve_evidence", groups, deadline)
            value = evidence.resolve(ref, deadline=deadline) if groups else None
            if value is None:
                return PreparedResponse(None, confirm)
            _, display = _admitted.get()
            if (value.id != ref or value.derivation is not None or value.display_level != display
                    or value.source_id not in {group["source_id"] for group in groups}):
                raise Problem(503)
            ev_payload = {
                "id": value.id, "display_level": value.display_level,
                "snapshot_ref": value.snapshot_ref, "source_id": value.source_id,
                "source_key": value.source_key, "observed_at": value.observed_at.isoformat(),
                "locator": value.locator, "snippet": value.snippet,
                "context": value.context, "derivation": None,
            }
            ctx_meta = facts.evidence_context(value.source_id, value.source_key, deadline=deadline)
            if isinstance(ctx_meta, dict):
                for opt_key in ("object_id", "notice_id", "region_code", "source_title"):
                    val = ctx_meta.get(opt_key)
                    if isinstance(val, str) and val:
                        ev_payload[opt_key] = val
            src_url = getattr(value, "source_url", None)
            if isinstance(src_url, str) and src_url.startswith(("http://", "https://")):
                ev_payload["source_url"] = src_url
            elif isinstance(value.source_key, str) and value.source_key.startswith(("http://", "https://")):
                ev_payload["source_url"] = value.source_key
            rk = value.record_key if isinstance(value, ResolvedEvidence) else None
            if isinstance(rk, str) and rk and value.display_level in ("full_text", "excerpt"):
                ev_payload["record_key"] = rk
            rv = value.record_value if isinstance(value, ResolvedEvidence) else None
            if isinstance(rv, str) and rv and value.display_level == "full_text":
                ev_payload["record_value"] = rv
            return PreparedResponse({"kind": "doc", "evidence": ev_payload}, confirm)
        except (ValueError, TypeError, AttributeError):
            raise Problem(503) from None
        finally:
            _admitted.reset(token)

    def chunk(body, deadline):
        from .search_projection import _chunk_metadata

        operation = "data.get_notice_chunk"
        body = closed(body, {"fact_id", "version", "ordinal"})
        fact_id = _identifier(body["fact_id"], _NOTICE_ID)
        version = _bounded(body["version"], 1, _MAX_INT64)
        ordinal = _bounded(body["ordinal"], 0, MAX_NOTICE_CHUNKS - 1)

        def select(query):
            value = query.get_fact(fact_id, Basis("current"), deadline=deadline)
            if value is not None and value.fact["version"] == version:
                return value
            return None

        token = _admitted.set((frozenset(), "none"))
        try:
            value, groups = facts.prepare_read(select, deadline=deadline)
            confirm = admit(operation, groups if value else [], deadline)
            if value is None:
                return PreparedResponse(None, confirm)
            fact = value.fact
            if fact["info_domain"] != "INF-PROC" or fact["classification"] != "public":
                return PreparedResponse(None, confirm)
            fixed_groups = source_inputs(groups)
            tags = tuple(f"public:{source.source_id}" for source in fixed_groups)
            if (any(source.tags != (tag,) for source, tag in zip(fixed_groups, tags))
                    or sorted(fact["rights_tags"]) != sorted(tags)):
                return PreparedResponse(None, confirm)

            result = notice_chunks.read(
                fact["snapshot_ref"], lambda sources: admitted_display(sources, reqctx.current().purpose) == "full_text",
                deadline=deadline,
            )
            if result is None or ordinal >= len(result.spans):
                return PreparedResponse(None, confirm)
            span = result.spans[ordinal]

            def confirm_current(final_deadline):
                def check(query):
                    return query.get_fact(fact_id, Basis("current"), deadline=final_deadline)

                head, current_groups = facts.prepare_read(check, deadline=final_deadline)
                if head is None or head.fact != fact or current_groups != groups:
                    raise Problem(503)
                confirm(final_deadline)

            return PreparedResponse({
                "fact_id": fact_id, "version": version, "ordinal": ordinal,
                "snapshot_ref": result.snapshot, "locator": span.locator(), "text": span.text,
                "rights_tags": fact["rights_tags"], "metadata": _chunk_metadata(fact),
            }, confirm_current)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise Problem(503) from None
        finally:
            _admitted.reset(token)

    def _confirmed_registry_org(org_id: str, cutoff: datetime | None, deadline):
        if bind_public_organizations is None:
            return None, None
        admitted_groups = ()
        source_confirmation = None

        def authorize(caller, owner_operation, groups):
            nonlocal admitted_groups, source_confirmation
            if caller != reqctx.current() or owner_operation != "get_entity":
                raise PermissionError("public organization read scope required")
            if not groups:
                return lambda: True
            if any(group.tags != (f"public:{group.source_id}",) for group in groups):
                raise _NonPublicOrganization
            if source_confirmation is None:
                admitted_groups = groups
                source_confirmation = admit(_GET_PUBLIC_ORGANIZATION, [group.dto() for group in groups], deadline)
            elif admitted_groups != groups:
                raise Problem(503)

            def confirm():
                source_confirmation(deadline)
                return True

            return confirm

        try:
            read_res = bind_public_organizations(authorize, deadline).get_entity(
                org_id,
                recorded_cutoff=cutoff,
                require_current=(cutoff is None),
            )
        except (_NonPublicOrganization, LookupError, ValueError):
            return None, None
        except PermissionError:
            return None, None
        except Problem:
            raise
        except Exception:
            raise Problem(503) from None
        if read_res is None or read_res.organization.identifier.namespace != "cn-uscc":
            return None, None
        if source_confirmation is None or read_res.organization.org_id != org_id:
            raise Problem(503)
        return (read_res, admitted_groups), source_confirmation

    def _admit_sources_batched(
        operation: str,
        candidate_sources: set[str],
        deadline,
        *,
        current_verified: bool = False,
    ) -> tuple[dict[str, bool], list]:
        if not candidate_sources:
            return {}, []
        excluded_map: dict[str, bool] = {}
        if excluded_sources:
            excluded_hit = candidate_sources & excluded_sources
            if excluded_hit:
                excluded_map = {sid: False for sid in excluded_hit}
                candidate_sources = candidate_sources - excluded_hit
                if not candidate_sources:
                    return excluded_map, []
        if _read_authz is not None:
            admit_map, fns = _read_authz.prepare_subset(
                operation, candidate_sources, deadline, check_current=not current_verified,
            )
            if excluded_map:
                admit_map = {**excluded_map, **admit_map}
            return admit_map, fns
        ordered = sorted(candidate_sources)
        admit_map: dict[str, bool] = dict(excluded_map)
        fns: list = []
        for start in range(0, len(ordered), _MAX_RIGHTS_INPUTS):
            chunk_sids = ordered[start:start + _MAX_RIGHTS_INPUTS]
            chunk_dtos = [{"source_id": sid, "tags": [f"public:{sid}"]} for sid in chunk_sids]
            try:
                c_fn = admit(operation, chunk_dtos, deadline)
            except PermissionError:
                passing_chunks: list[tuple[list[dict], object]] = []

                def _isolate_dtos(sub_dtos: list[dict]) -> None:
                    try:
                        sub_fn = admit(operation, sub_dtos, deadline)
                    except PermissionError:
                        if len(sub_dtos) == 1:
                            admit_map[sub_dtos[0]["source_id"]] = False
                            return
                        mid = len(sub_dtos) // 2
                        _isolate_dtos(sub_dtos[:mid])
                        _isolate_dtos(sub_dtos[mid:])
                        return
                    for d in sub_dtos:
                        admit_map[d["source_id"]] = True
                    passing_chunks.append((sub_dtos, sub_fn))

                if len(chunk_dtos) == 1:
                    admit_map[chunk_dtos[0]["source_id"]] = False
                else:
                    mid = len(chunk_dtos) // 2
                    _isolate_dtos(chunk_dtos[:mid])
                    _isolate_dtos(chunk_dtos[mid:])

                if len(passing_chunks) == 1:
                    fns.append(passing_chunks[0][1])
                elif len(passing_chunks) >= 2:
                    admitted_dtos = [d for dtos, _ in passing_chunks for d in dtos]
                    try:
                        unified_fn = admit(operation, admitted_dtos, deadline)
                    except PermissionError:
                        raise Problem(503) from None
                    fns.append(unified_fn)
            else:
                for sid in chunk_sids:
                    admit_map[sid] = True
                fns.append(c_fn)
        return admit_map, fns

    def get_organization_dossier(body, deadline):
        if not isinstance(body, dict) or not {"org_id", "basis"} <= set(body) <= {
            "org_id", "basis", "section", "limit", "approved_sources",
        }:
            raise ValueError("invalid object")
        org_id = _identifier(body["org_id"], _ORG_ID)
        basis = _basis(body["basis"])
        section = body.get("section", "summary")
        if not isinstance(section, str) or section not in _ORG_DOSSIER_SECTIONS:
            raise ValueError("invalid organization dossier section")
        limit = _bounded(body.get("limit", 200), 1, 200)
        requested_approved = _parse_approved_sources(body)
        cutoff = basis.recorded_cutoff if basis.view == "known_at" else None

        req_confirm = admit(_GET_ORGANIZATION_DOSSIER, [], deadline)
        extra_confirms: list = []
        try:
            reg_info, reg_confirm = _confirmed_registry_org(org_id, cutoff, deadline)
        except Problem:
            raise
        if reg_confirm is not None:
            extra_confirms.append(reg_confirm)

        sibling_profile = None
        profile_sources_raw: set[str] = set()
        sibling_sources_raw: set[str] = set()
        if org_profiles is not None:
            profile, sibling_profile, profile_sources_raw, sibling_sources_raw = org_profiles.get_profile_with_sibling(
                org_id, deadline=deadline,
            )
        else:
            profile = None
        if reg_info is None and profile is not None and profile.linked_org_id and profile.linked_org_id != org_id:
            try:
                reg_info, reg_confirm = _confirmed_registry_org(profile.linked_org_id, cutoff, deadline)
            except Problem:
                raise
            if reg_confirm is not None:
                extra_confirms.append(reg_confirm)
        if profile is None and reg_info is None:
            missing_confirms = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]

            def _confirm_missing(rem):
                for fn in missing_confirms:
                    fn(rem)

            return PreparedResponse(None, _confirm_missing)

        if profile is not None and not profile_sources_raw and not sibling_sources_raw:
            profile_sources_raw = org_profiles.profile_sources(profile, deadline=deadline)

        # Normalize sibling orientation so an unambiguous name_only target promotes ONLY if its USCC sibling has >=1 admitted/registered source.
        uscc_sib = sibling_profile if (profile is not None and profile.uscc is None and sibling_profile is not None and sibling_profile.uscc is not None) else None
        if uscc_sib is not None and reg_info is None and uscc_sib.linked_org_id:
            try:
                sib_reg_info, sib_reg_confirm = _confirmed_registry_org(uscc_sib.linked_org_id, cutoff, deadline)
            except Problem:
                sib_reg_info, sib_reg_confirm = None, None
        else:
            sib_reg_info, sib_reg_confirm = None, None

        combined_raw = profile_sources_raw | sibling_sources_raw
        candidate_all = (combined_raw & requested_approved) if requested_approved is not None else combined_raw
        admit_cache, batch_confirms = _admit_sources_batched(
            _GET_ORGANIZATION_DOSSIER, candidate_all, deadline, current_verified=True,
        )
        extra_confirms.extend(batch_confirms)

        admitted_profile_sources = {s for s in profile_sources_raw if admit_cache.get(s) is True}
        admitted_sibling_sources = {s for s in sibling_sources_raw if admit_cache.get(s) is True}

        include_name_only_sibling = False
        consolidated_name_profile = None
        if profile is not None and uscc_sib is not None:
            if admitted_sibling_sources or sib_reg_info is not None:
                consolidated_name_profile = profile
                profile = uscc_sib
                if sib_reg_info is not None and reg_info is None:
                    reg_info = sib_reg_info
                    if sib_reg_confirm is not None:
                        extra_confirms.append(sib_reg_confirm)
                profile_sources_raw, sibling_sources_raw = sibling_sources_raw, profile_sources_raw
                admitted_profile_sources, admitted_sibling_sources = admitted_sibling_sources, admitted_profile_sources
                include_name_only_sibling = True
        elif profile is not None and profile.uscc is not None and sibling_profile is not None and sibling_profile.uscc is None:
            if admitted_profile_sources or reg_info is not None:
                consolidated_name_profile = sibling_profile
                include_name_only_sibling = True

        admitted_sources = (admitted_profile_sources | admitted_sibling_sources) if include_name_only_sibling else admitted_profile_sources
        direct_admitted_sources = admitted_sources
        raw_sources = (profile_sources_raw | sibling_sources_raw) if include_name_only_sibling else profile_sources_raw

        confirmations = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]

        def confirm_all(remaining_deadline):
            for fn in confirmations:
                fn(remaining_deadline)

        target_org_ids: list[str] = []
        for cand_oid in (
            reg_info[0].organization.org_id if reg_info is not None else None,
            profile.canonical_org_id if profile is not None else None,
            profile.public_org_id if profile is not None else None,
            consolidated_name_profile.canonical_org_id if (include_name_only_sibling and consolidated_name_profile is not None) else None,
            consolidated_name_profile.public_org_id if (include_name_only_sibling and consolidated_name_profile is not None) else None,
        ):
            if isinstance(cand_oid, str) and cand_oid and cand_oid not in target_org_ids:
                target_org_ids.append(cand_oid)

        reg_read, reg_groups = reg_info if reg_info is not None else (None, ())
        canonical_id = reg_read.organization.org_id if reg_read is not None else profile.canonical_org_id
        display_name = reg_read.organization.name if reg_read is not None else profile.display_name
        uscc_val = reg_read.organization.identifier.value if reg_read is not None else profile.uscc
        identity_basis = profile.identity_basis if profile is not None else "uscc"
        source_coverage = profile.source_coverage if profile is not None else "public_procurement_notice"
        owner_brands = owner_brands_exact_or_branch(display_name, allow_branch_strip=True)

        reg_uscc_ev = None
        if reg_read is not None:
            cand_ev = reg_read.organization.fields[1].evidence_ref
            if isinstance(cand_ev, str) and _STRICT_EV_ID.fullmatch(cand_ev):
                reg_uscc_ev = cand_ev

        summary_meta = {
            "has_rows": False,
            "latest_recorded_at": None,
            "uscc_evidence_ref": None,
            "channel_source_latest": {},
        }
        need_summary_meta = (
            (bool(target_org_ids and admitted_sources) and (
                section in ("summary", "statistics", "registration") or (uscc_val is not None and reg_uscc_ev is None)
            ))
            or (bool(owner_brands) and (section in ("summary", "statistics", "registration") or not admitted_sources))
        )
        if need_summary_meta:
            try:
                summary_meta = facts.org_summary_meta_from_award_lines(
                    target_org_ids,
                    allowed_sources=frozenset(admitted_sources),
                    uscc=uscc_val,
                    owner_brands=owner_brands,
                    org_name=display_name,
                    recorded_cutoff=cutoff,
                    deadline=deadline,
                )
            except (ValueError, TypeError):
                raise Problem(503) from None

            ch_source_latest = summary_meta.get("channel_source_latest") or {}
            ch_sources = {s for s in ch_source_latest if isinstance(s, str) and s}
            if requested_approved is not None:
                ch_sources &= requested_approved
            new_ch_sources = {s for s in ch_sources if s not in admit_cache}
            if new_ch_sources:
                ch_admit, ch_confirms = _admit_sources_batched(
                    _GET_ORGANIZATION_DOSSIER, new_ch_sources, deadline, current_verified=True,
                )
                admit_cache.update(ch_admit)
                extra_confirms.extend(ch_confirms)
                confirmations[:] = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]
            admitted_ch_sources = {s for s in ch_sources if admit_cache.get(s) is True}
            if admitted_ch_sources:
                admitted_sources = admitted_sources | admitted_ch_sources
                latest_dt = summary_meta.get("latest_recorded_at")
                for sid in admitted_ch_sources:
                    ch_dt = ch_source_latest.get(sid)
                    if ch_dt is not None and (latest_dt is None or ch_dt > latest_dt):
                        latest_dt = ch_dt
                summary_meta = {**summary_meta, "has_rows": True, "latest_recorded_at": latest_dt}

        if not admitted_sources and reg_info is None:
            return PreparedResponse(None, confirm_all)

        rights_tags = sorted(
            {*(f"public:{s}" for s in admitted_sources), *(g.tags[0] for g in reg_groups if g.tags)}
        )

        if section in ("summary", "registration") and reg_info is None and not summary_meta.get("has_rows"):
            has_any_mention = False
            if cutoff is None and profile is not None and admitted_sources:
                has_any_mention = bool(
                    org_profiles.profile_mentions(
                        profile,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        limit=1,
                        include_name_only=include_name_only_sibling,
                        deadline=deadline,
                    )
                )
            if not has_any_mention:
                return PreparedResponse(None, confirm_all)

        as_of_dt = summary_meta.get("latest_recorded_at")
        if reg_read is not None:
            reg_rec = reg_read.organization.recorded_at
            if as_of_dt is None or reg_rec > as_of_dt:
                as_of_dt = reg_rec
        if as_of_dt is None and profile is not None and cutoff is None:
            as_of_dt = profile.last_seen_at

        payload: dict = {
            "basis": _basis_dto(basis),
            "org_id": canonical_id,
            "requested_org_id": org_id,
            "name": display_name,
            "identity_basis": identity_basis,
            "registry_confirmed": reg_read is not None,
            "source_coverage": source_coverage,
            "rights_tags": rights_tags,
        }
        if isinstance(summary_meta.get("section_availability"), dict):
            payload["section_availability"] = dict(summary_meta["section_availability"])
        if uscc_val is not None:
            payload["uscc"] = uscc_val
            uscc_ev = reg_uscc_ev or summary_meta.get("uscc_evidence_ref")
            if isinstance(uscc_ev, str) and _STRICT_EV_ID.fullmatch(uscc_ev):
                payload["uscc_evidence_ref"] = uscc_ev
        if as_of_iso := _isoformat_utc(as_of_dt):
            payload["as_of"] = as_of_iso

        if section in ("summary", "statistics") and profile is not None:
            aliases = org_profiles.org_aliases(profile, deadline=deadline)
            if aliases:
                payload["aliases"] = aliases

        if section == "registration" and reg_read is not None:
            org_v = reg_read.organization
            payload["registration"] = {
                "org_id": org_v.org_id,
                "version": int(org_v.version),
                "name": org_v.name,
                "uscc": org_v.identifier.value,
                "name_evidence_ref": org_v.fields[0].evidence_ref,
                "identifier_evidence_ref": org_v.fields[1].evidence_ref,
                "source_id": org_v.source.source_id,
            }

        def _later_count(sec_name: str) -> int:
            if cutoff is None or not target_org_ids or not admitted_sources:
                return 0
            try:
                return int(
                    facts.org_later_count_from_award_lines(
                        target_org_ids,
                        section=sec_name,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                    or 0
                )
            except (ValueError, TypeError):
                raise Problem(503) from None

        if section == "won_history":
            try:
                history_items = (
                    facts.org_won_history_lines(
                        target_org_ids,
                        allowed_sources=frozenset(admitted_sources),
                        limit=limit,
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                    if target_org_ids and admitted_sources
                    else []
                )
            except (ValueError, TypeError):
                raise Problem(503) from None
            payload["history_items"] = history_items[:limit]
            payload["later_count"] = _later_count("won_history")

        if section == "procured_history":
            try:
                history_items = (
                    facts.org_procured_history_lines(
                        target_org_ids,
                        allowed_sources=frozenset(admitted_sources),
                        limit=limit,
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                    if target_org_ids and admitted_sources
                    else []
                )
            except (ValueError, TypeError):
                raise Problem(503) from None
            payload["history_items"] = history_items[:limit]
            payload["later_count"] = _later_count("procured_history")

        if section == "supplied_brands":
            owner_brands = owner_brands_exact_or_branch(display_name, allow_branch_strip=True)
            try:
                sb_res = (
                    facts.org_supplied_brands_from_award_lines(
                        target_org_ids,
                        owner_brands=owner_brands,
                        org_name=display_name,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                    if (target_org_ids and admitted_sources) or owner_brands
                    else {"direct_rows": [], "channel_rows": []}
                )
            except (ValueError, TypeError):
                raise Problem(503) from None
            brand_acc: dict[str, dict] = {}
            seen_notice_brand: set[tuple[str, str]] = set()
            for row in sb_res.get("direct_rows") or ():
                brand = row.get("brand")
                fid = row.get("fact_id")
                ev_ref = row.get("evidence_ref")
                raw_ts = row.get("published_at")
                ts_iso = _isoformat_utc(raw_ts) if isinstance(raw_ts, datetime) else (str(raw_ts) if raw_ts else "")
                if (
                    not isinstance(brand, str)
                    or not brand
                    or not isinstance(fid, str)
                    or not isinstance(ev_ref, str)
                    or not _STRICT_EV_ID.fullmatch(ev_ref)
                    or not ts_iso
                ):
                    continue
                if (fid, brand) in seen_notice_brand:
                    continue
                seen_notice_brand.add((fid, brand))
                rec = brand_acc.get(brand)
                d_cats = [str(c).strip() for c in (row.get("categories") or ()) if isinstance(c, str) and c.strip()]
                if rec is None:
                    cat_counts: dict[str, int] = {}
                    for c_code in d_cats:
                        cat_counts[c_code] = cat_counts.get(c_code, 0) + 1
                    brand_acc[brand] = {
                        "brand": brand,
                        "notice_count": 1,
                        "direct_notice_count": 1,
                        "channel_notice_count": 0,
                        "attribution_mode": "direct",
                        "latest_at": ts_iso,
                        "sample_notice_id": fid,
                        "sample_evidence_ref": ev_ref,
                        "categories": [],
                        "_cat_counts": cat_counts,
                    }
                else:
                    rec["direct_notice_count"] += 1
                    rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                    cat_counts = rec["_cat_counts"]
                    for c_code in d_cats:
                        cat_counts[c_code] = cat_counts.get(c_code, 0) + 1
                    if ts_iso > rec["latest_at"]:
                        rec["latest_at"] = ts_iso
                        rec["sample_notice_id"] = fid
                        rec["sample_evidence_ref"] = ev_ref

            raw_ch_rows = sb_res.get("channel_rows") or []
            if raw_ch_rows:
                ch_sources = {
                    r["source_id"]
                    for r in raw_ch_rows
                    if isinstance(r.get("source_id"), str) and r["source_id"]
                }
                if requested_approved is not None:
                    ch_sources &= requested_approved
                new_ch_sources = {s for s in ch_sources if s not in admit_cache}
                if new_ch_sources:
                    ch_admit, ch_confirms = _admit_sources_batched(
                        _GET_ORGANIZATION_DOSSIER,
                        new_ch_sources,
                        deadline,
                        current_verified=True,
                    )
                    admit_cache.update(ch_admit)
                    extra_confirms.extend(ch_confirms)
                    confirmations[:] = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]
                admitted_channel_sources: set[str] = set()
                for row in raw_ch_rows:
                    sid = row.get("source_id")
                    if not isinstance(sid, str) or admit_cache.get(sid) is not True:
                        continue
                    if requested_approved is not None and sid not in requested_approved:
                        continue
                    brand = row.get("brand")
                    sample_nid = row.get("sample_notice_id")
                    sample_ev = row.get("sample_evidence_ref")
                    ch_cnt = int(row.get("notice_count") or 0)
                    raw_ts = row.get("latest_at")
                    ch_ts = _isoformat_utc(raw_ts) if isinstance(raw_ts, datetime) else (str(raw_ts) if raw_ts else "")
                    if (
                        not isinstance(brand, str)
                        or not brand
                        or ch_cnt <= 0
                        or not isinstance(sample_nid, str)
                        or not isinstance(sample_ev, str)
                        or not _STRICT_EV_ID.fullmatch(sample_ev)
                        or not ch_ts
                    ):
                        continue
                    admitted_channel_sources.add(sid)
                    rec = brand_acc.get(brand)
                    ch_cat_counts = row.get("category_counts")
                    if not isinstance(ch_cat_counts, dict):
                        ch_cat_counts = {str(c).strip(): 1 for c in (row.get("categories") or ()) if isinstance(c, str) and c.strip()}
                    if rec is None:
                        brand_acc[brand] = {
                            "brand": brand,
                            "notice_count": ch_cnt,
                            "direct_notice_count": 0,
                            "channel_notice_count": ch_cnt,
                            "attribution_mode": "oem_channel",
                            "latest_at": ch_ts,
                            "sample_notice_id": sample_nid,
                            "sample_evidence_ref": sample_ev,
                            "categories": [],
                            "_cat_counts": {str(k): int(v) for k, v in ch_cat_counts.items() if k},
                        }
                    else:
                        rec["channel_notice_count"] += ch_cnt
                        rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                        rec["attribution_mode"] = "direct_and_channel" if rec["direct_notice_count"] > 0 else "oem_channel"
                        dst_counts = rec["_cat_counts"]
                        for k, v in ch_cat_counts.items():
                            if k:
                                dst_counts[str(k)] = dst_counts.get(str(k), 0) + int(v)
                        if ch_ts > rec["latest_at"]:
                            rec["latest_at"] = ch_ts
                            rec["sample_notice_id"] = sample_nid
                            rec["sample_evidence_ref"] = sample_ev
                if admitted_channel_sources:
                    payload["rights_tags"] = sorted(
                        {*payload["rights_tags"], *(f"public:{s}" for s in admitted_channel_sources)}
                    )
            for rec in brand_acc.values():
                cat_counts = rec.pop("_cat_counts", {})
                ranked_cats = sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                if rec["notice_count"] >= 5:
                    filtered_cats = [(c, cnt) for c, cnt in ranked_cats if not (cnt == 1 and cnt * 20 < rec["notice_count"])]
                    if filtered_cats:
                        ranked_cats = filtered_cats
                rec["categories"] = [c for c, _ in ranked_cats[:32]]
            payload["supplied_brands"] = sorted(
                brand_acc.values(),
                key=lambda b: (-b["notice_count"], b["brand"]),
            )[:limit]
            payload["later_count"] = _later_count("supplied_brands")

        if section == "statistics":
            try:
                al_st = (
                    facts.org_statistics_from_award_lines(
                        target_org_ids,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                    if target_org_ids and admitted_sources
                    else facts.org_statistics_from_award_lines([], allowed_sources=frozenset())
                )
            except (ValueError, TypeError):
                raise Problem(503) from None
            agency_fids: set[str] = set()
            mfr_fids: set[str] = set()
            if cutoff is None and profile is not None and admitted_sources:
                agency_fids = set(
                    org_profiles.role_fact_ids(
                        profile,
                        role="agency",
                        allowed_sources=frozenset(admitted_sources),
                        include_name_only=include_name_only_sibling,
                        deadline=deadline,
                    )
                    or ()
                )
                mfr_fids = set(
                    org_profiles.role_fact_ids(
                        profile,
                        role="manufacturer",
                        allowed_sources=frozenset(admitted_sources),
                        include_name_only=include_name_only_sibling,
                        deadline=deadline,
                    )
                    or ()
                )
            agency_cnt = len(agency_fids)
            mfr_cnt = len(mfr_fids)
            roles_bd = dict(al_st.get("roles_breakdown") or {})
            if agency_cnt > 0:
                roles_bd["agency"] = agency_cnt
            if mfr_cnt > 0:
                roles_bd["manufacturer"] = mfr_cnt
            base_distinct = int(al_st.get("distinct_notice_count") or 0)
            base_fids = {str(fid) for fid in (al_st.get("fact_ids") or ()) if isinstance(fid, str) and fid}
            union_fids = base_fids | agency_fids | mfr_fids
            distinct_notice_count = max(base_distinct, len(union_fids))
            all_sources_admitted = bool(
                profile is not None and raw_sources and direct_admitted_sources == raw_sources and cutoff is None
            )
            min_obs = None
            max_obs = None
            if consolidated_name_profile is not None and profile is not None:
                mention_count = (
                    int(profile.mention_count + consolidated_name_profile.mention_count)
                    if all_sources_admitted
                    else distinct_notice_count
                )
                if all_sources_admitted:
                    min_obs = min(profile.first_seen_at, consolidated_name_profile.first_seen_at)
                    max_obs = max(profile.last_seen_at, consolidated_name_profile.last_seen_at)
            elif profile is not None:
                mention_count = (
                    int(profile.mention_count)
                    if all_sources_admitted
                    else distinct_notice_count
                )
                if all_sources_admitted:
                    min_obs = profile.first_seen_at
                    max_obs = profile.last_seen_at
            else:
                mention_count = distinct_notice_count

            stats_obj: dict = {
                "mention_count": int(mention_count),
                "distinct_notice_count": int(distinct_notice_count),
                "award_count": int(al_st.get("award_count") or 0),
                "buyer_count": int(al_st.get("buyer_count") or 0),
                "agency_count": int(agency_cnt),
                "candidate_count": int(al_st.get("candidate_count") or 0),
                "supplier_count": int(al_st.get("supplier_count") or 0),
                "total_award_cny": float(al_st.get("total_award_cny") or 0.0),
                "solo_award_cny": float(al_st.get("solo_award_cny") or 0.0),
                "consortium_award_cny": float(al_st.get("consortium_award_cny") or 0.0),
                "consortium_award_pro_rata_cny": float(al_st.get("consortium_award_pro_rata_cny") or 0.0),
                "consortium_attribution_mode": "full_contract_value",
                "total_budget_cny": float(al_st.get("total_budget_cny") or 0.0),
                "roles_breakdown": roles_bd,
                "top_regions": list(al_st.get("top_regions") or ()),
                "top_categories": list(al_st.get("top_categories") or ()),
            }
            proc_aw_val = float(al_st.get("total_procured_award_cny") or 0.0)
            if proc_aw_val > 0.0:
                stats_obj["total_procured_award_cny"] = proc_aw_val
            oem_ch_cnt = 0
            owner_brands = owner_brands_exact_or_branch(display_name, allow_branch_strip=True)
            if owner_brands and admitted_sources:
                try:
                    sb_st = facts.org_supplied_brands_from_award_lines(
                        target_org_ids,
                        owner_brands=owner_brands,
                        org_name=display_name,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None
                ch_rows = sb_st.get("channel_rows") or []
                ch_distinct = sb_st.get("channel_source_distinct_counts")
                ch_sources: set[str] = set()
                if isinstance(ch_distinct, dict) and ch_distinct:
                    ch_sources.update(s for s in ch_distinct if isinstance(s, str) and s)
                for r in ch_rows:
                    sid = r.get("source_id")
                    if isinstance(sid, str) and sid:
                        ch_sources.add(sid)
                if requested_approved is not None:
                    ch_sources &= requested_approved
                new_ch_sources = {s for s in ch_sources if s not in admit_cache}
                if new_ch_sources:
                    ch_admit, ch_confirms = _admit_sources_batched(
                        _GET_ORGANIZATION_DOSSIER,
                        new_ch_sources,
                        deadline,
                        current_verified=True,
                    )
                    admit_cache.update(ch_admit)
                    extra_confirms.extend(ch_confirms)
                    confirmations[:] = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]
                admitted_channel_sources: set[str] = set()
                if isinstance(ch_distinct, dict) and ch_distinct:
                    for sid, cnt_raw in ch_distinct.items():
                        if not isinstance(sid, str) or admit_cache.get(sid) is not True:
                            continue
                        if requested_approved is not None and sid not in requested_approved:
                            continue
                        cnt_i = max(0, int(cnt_raw or 0))
                        if cnt_i > 0:
                            oem_ch_cnt += cnt_i
                            admitted_channel_sources.add(sid)
                else:
                    per_src_max: dict[str, int] = {}
                    for r in ch_rows:
                        sid = r.get("source_id")
                        if not isinstance(sid, str) or admit_cache.get(sid) is not True:
                            continue
                        if requested_approved is not None and sid not in requested_approved:
                            continue
                        cnt_i = max(0, int(r.get("notice_count") or 0))
                        if cnt_i > 0:
                            per_src_max[sid] = max(per_src_max.get(sid, 0), cnt_i)
                            admitted_channel_sources.add(sid)
                    oem_ch_cnt = sum(per_src_max.values())
                if admitted_channel_sources:
                    payload["rights_tags"] = sorted(
                        {*payload["rights_tags"], *(f"public:{s}" for s in admitted_channel_sources)}
                    )
                    ch_award_total = 0.0
                    ch_cat_counts: dict[str, int] = {}
                    ch_reg_counts: dict[str, int] = {}
                    for r in ch_rows:
                        sid = r.get("source_id")
                        if not isinstance(sid, str) or sid not in admitted_channel_sources:
                            continue
                        ch_award_total += float(r.get("channel_award_cny") or 0.0)
                        for ck, cv in (r.get("category_counts") or {}).items():
                            if isinstance(ck, str) and ck:
                                ch_cat_counts[ck] = ch_cat_counts.get(ck, 0) + int(cv or 0)
                        for rk, rv in (r.get("region_counts") or {}).items():
                            if isinstance(rk, str) and rk:
                                ch_reg_counts[rk] = ch_reg_counts.get(rk, 0) + int(rv or 0)
                    if ch_award_total > 0.0:
                        stats_obj["oem_channel_award_cny"] = round(ch_award_total, 2)
                    if not stats_obj["top_categories"] and ch_cat_counts:
                        stats_obj["top_categories"] = [
                            k for k, _ in sorted(ch_cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
                        ]
                    if not stats_obj["top_regions"] and ch_reg_counts:
                        stats_obj["top_regions"] = [
                            k for k, _ in sorted(ch_reg_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
                        ]
            if oem_ch_cnt > 0:
                stats_obj["oem_channel_notice_count"] = int(oem_ch_cnt)
                rb = stats_obj.setdefault("roles_breakdown", {})
                if isinstance(rb, dict):
                    rb["manufacturer"] = max(int(rb.get("manufacturer", 0)), int(oem_ch_cnt))
            max_role_cnt = max(
                (int(v) for v in (stats_obj.get("roles_breakdown") or {}).values() if isinstance(v, (int, float))),
                default=0,
            )
            stats_obj["distinct_notice_count"] = max(
                int(stats_obj.get("distinct_notice_count") or 0),
                int(oem_ch_cnt),
                max_role_cnt,
            )
            stats_obj["mention_count"] = max(
                int(stats_obj.get("mention_count") or 0),
                int(stats_obj["distinct_notice_count"]),
            )
            if f_iso := _isoformat_utc(min_obs):
                stats_obj["first_seen_at"] = f_iso
            if l_iso := _isoformat_utc(max_obs):
                stats_obj["last_seen_at"] = l_iso
            payload["statistics"] = stats_obj

        return PreparedResponse(payload, confirm_all)

    def lookup_organizations(body, deadline):
        if not isinstance(body, dict) or not set(body) <= {"query", "name", "uscc", "limit", "approved_sources"}:
            raise ValueError("invalid object")
        query_val = body.get("query")
        name_val = body.get("name")
        uscc_val = body.get("uscc")
        if query_val is not None and (not isinstance(query_val, str) or len(query_val.strip()) > 256):
            raise ValueError("invalid query")
        if name_val is not None and (not isinstance(name_val, str) or len(name_val.strip()) > 256):
            raise ValueError("invalid name")
        if uscc_val is not None and (not isinstance(uscc_val, str) or not _USCC_ID.fullmatch(uscc_val.strip().upper())):
            raise ValueError("invalid uscc")
        if not any(isinstance(v, str) and v.strip() for v in (query_val, name_val, uscc_val)):
            raise ValueError("at least one of query, name, or uscc is required")
        limit = _bounded(body.get("limit", 10), 1, 50)
        requested_approved = _parse_approved_sources(body)

        req_confirm = admit(_LOOKUP_ORGANIZATIONS, [], deadline)
        search_terms = [t.strip() for t in (query_val, name_val) if isinstance(t, str) and t.strip()]
        brand_fut = (
            _submit_with_ctx(facts.brand_matches_summary, search_terms, limit=5, deadline=deadline)
            if search_terms
            else None
        )
        siblings_by_pkey = {}
        try:
            candidates, siblings_by_pkey = org_profiles.lookup_profiles_with_siblings(
                query=query_val, name=name_val, uscc=uscc_val, limit=limit, deadline=deadline,
            )
        except Exception:
            if brand_fut is not None:
                brand_fut.cancel()
            raise
        raw_brand_rows = brand_fut.result() if brand_fut is not None else []
        all_sources: set[str] = set()
        for _, srcs in candidates:
            all_sources |= srcs
        for _, sib_srcs in siblings_by_pkey.values():
            all_sources |= sib_srcs
        for r in raw_brand_rows:
            sid = r.get("source_id")
            if isinstance(sid, str) and sid:
                all_sources.add(sid)
        if requested_approved is not None:
            all_sources &= requested_approved
        admit_cache, batch_confirms = _admit_sources_batched(
            _LOOKUP_ORGANIZATIONS, all_sources, deadline, current_verified=True,
        )
        confirmations = batch_confirms if (_read_authz is not None and batch_confirms) else [req_confirm, *batch_confirms]

        clean_uscc_target = uscc_val.strip().upper() if isinstance(uscc_val, str) and uscc_val.strip() else None
        if clean_uscc_target is None and isinstance(query_val, str) and _USCC_ID.fullmatch(query_val.strip().upper()):
            clean_uscc_target = query_val.strip().upper()
        direct_exact_lower: set[str] = set()
        direct_prefixes_list: list[str] = []
        direct_prefixes_seen: set[str] = set()
        umbrella_exact_lower: set[str] = set()
        umbrella_prefixes_list: list[str] = []
        umbrella_prefixes_seen: set[str] = set()
        from miaoqia.sdk.canon import is_conglomerate_shared_brand, owner_brands_for_org
        _med_org_cues = ("医疗", "医学", "健康", "器械", "诊断", "影像", "医院")
        _med_quals = ("医疗", "医学", "健康", "healthcare")
        _med_owner_exact = frozenset({"飞利浦(中国)投资有限公司", "飞利浦（中国）投资有限公司"})
        for raw_term in search_terms:
            has_med_qual = any(q in raw_term.lower() for q in _med_quals)
            for de in [raw_term, *expand_org_aliases(raw_term)]:
                low = strip_cjk_inner_spaces(de).lower()
                if low:
                    direct_exact_lower.add(low)
                    if len(low) >= 2 and (not low.isascii() or len(low) > 2) and low not in direct_prefixes_seen:
                        direct_prefixes_seen.add(low)
                        direct_prefixes_list.append(low)
            q_terms, _q_excludes = expand_org_query(raw_term)
            for exp in [raw_term, *q_terms]:
                low = strip_cjk_inner_spaces(exp).lower()
                if low and low not in direct_exact_lower:
                    umbrella_exact_lower.add(low)
                    if (
                        len(low) >= 2
                        and (not low.isascii() or len(low) > 2)
                        and low not in direct_prefixes_seen
                        and low not in umbrella_prefixes_seen
                    ):
                        umbrella_prefixes_seen.add(low)
                        umbrella_prefixes_list.append(low)
            b_cands: list[str] = []
            for is_med in (True, False):
                bc = classify_brand(raw_term, is_medical=is_med)
                if bc.tier == "A" and bc.canonical and bc.canonical not in b_cands:
                    b_cands.append(bc.canonical)
                for eb in extract_brands_from_text(raw_term, is_medical=is_med):
                    if eb not in b_cands:
                        b_cands.append(eb)
            raw_term_norm = strip_cjk_inner_spaces(raw_term).lower()
            for cb in b_cands:
                owners = brand_owner_orgs(cb)
                med_scoped = has_med_qual and is_conglomerate_shared_brand(cb)
                if med_scoped:
                    owners = tuple(
                        o for o in owners
                        if any(c in o for c in _med_org_cues) or o in _med_owner_exact
                    )
                cb_norm = strip_cjk_inner_spaces(cb).lower()
                expand_list = list(owners) if (med_scoped or (owners and len(cb_norm) < len(raw_term_norm))) else [*owners, cb]
                for src_org in expand_list:
                    for exp in [src_org, *expand_org_aliases(src_org)]:
                        low = strip_cjk_inner_spaces(exp).lower()
                        if low and low not in direct_exact_lower:
                            umbrella_exact_lower.add(low)
                            if (
                                len(low) >= 2
                                and (not low.isascii() or len(low) > 2)
                                and low not in direct_prefixes_seen
                                and low not in umbrella_prefixes_seen
                            ):
                                umbrella_prefixes_seen.add(low)
                                umbrella_prefixes_list.append(low)
        direct_prefixes_lower = tuple(direct_prefixes_list[:32])
        umbrella_prefixes_lower = tuple(umbrella_prefixes_list[:32])

        prepared_candidates: list[tuple] = []
        seen_org_ids: set[str] = set()
        suppressed_name_keys: set[str] = set()
        batch_profiles: list = []
        all_admitted_union: set[str] = set()
        for profile, srcs in candidates:
            if profile.profile_key in suppressed_name_keys:
                continue
            sib_entry = siblings_by_pkey.get(profile.profile_key)
            sib_profile = None
            sib_srcs: set[str] = set()
            include_sib = False
            if sib_entry is not None:
                sib_profile, sib_srcs = sib_entry
                sib_eff_sources = {s for s in sib_srcs if admit_cache.get(s) is True}
                self_eff_sources = {s for s in srcs if admit_cache.get(s) is True}
                if profile.uscc is None and sib_profile.uscc is not None:
                    # Only promote name_only -> USCC if the USCC sibling itself has >=1 admitted source!
                    if sib_eff_sources:
                        profile, srcs, sib_profile, sib_srcs = sib_profile, sib_srcs, profile, srcs
                        include_sib = True
                        suppressed_name_keys.add(sib_profile.profile_key)
                elif profile.uscc is not None and sib_profile.uscc is None:
                    if self_eff_sources:
                        include_sib = True
                        suppressed_name_keys.add(sib_profile.profile_key)

            raw_union = (srcs | sib_srcs) if include_sib else srcs
            eff_sources = {s for s in raw_union if admit_cache.get(s) is True}
            if not eff_sources:
                continue
            cid = profile.canonical_org_id
            if cid in seen_org_ids:
                continue
            seen_org_ids.add(cid)
            all_admitted_union |= eff_sources
            batch_profiles.append(profile)
            if include_sib and sib_profile is not None:
                batch_profiles.append(sib_profile)
            prepared_candidates.append((profile, sib_profile, include_sib, raw_union, eff_sources, cid))

        reconciled_counts: dict[str, tuple[int, int]] = {}
        if prepared_candidates:
            by_sources: dict[frozenset[str], dict[str, list[str]]] = {}
            all_id_groups: dict[str, list[str]] = {}
            sources_by_cid: dict[str, frozenset[str]] = {}
            for profile, sib_profile, include_sib, _raw_union, eff_sources, cid in prepared_candidates:
                oids = [cid]
                for cand_oid in (
                    profile.canonical_org_id,
                    profile.public_org_id,
                    sib_profile.canonical_org_id if (include_sib and sib_profile is not None) else None,
                    sib_profile.public_org_id if (include_sib and sib_profile is not None) else None,
                ):
                    if isinstance(cand_oid, str) and cand_oid and cand_oid not in oids:
                        oids.append(cand_oid)
                f_srcs = frozenset(eff_sources)
                by_sources.setdefault(f_srcs, {})[cid] = oids
                all_id_groups[cid] = oids
                sources_by_cid[cid] = f_srcs
            if len(by_sources) > 1:
                reconciled_counts.update(
                    facts.org_award_and_buyer_counts_by_sources(
                        all_id_groups,
                        allowed_sources_by_cid=sources_by_cid,
                        deadline=deadline,
                    )
                )
            else:
                for src_group, id_groups in by_sources.items():
                    reconciled_counts.update(
                        facts.org_award_and_buyer_counts_batch(
                            id_groups,
                            allowed_sources=src_group,
                            deadline=deadline,
                        )
                    )

        all_role_profiles: list = []
        seen_role_keys: set[str] = set()
        all_eff_sources: set[str] = set()
        for profile, sib_profile, include_sib, _raw_union, eff_sources, _cid in prepared_candidates:
            all_eff_sources.update(eff_sources)
            if profile.profile_key not in seen_role_keys:
                seen_role_keys.add(profile.profile_key)
                all_role_profiles.append(profile)
            if include_sib and sib_profile is not None and sib_profile.profile_key not in seen_role_keys:
                seen_role_keys.add(sib_profile.profile_key)
                all_role_profiles.append(sib_profile)
        roles_by_key = (
            org_profiles.profiles_roles_batch(
                all_role_profiles,
                allowed_sources=frozenset(all_eff_sources),
                deadline=deadline,
            )
            if all_role_profiles and all_eff_sources
            else {}
        )

        scored_items: list[tuple[tuple[int, int, int, int, float, str], dict]] = []
        for profile, sib_profile, include_sib, raw_union, eff_sources, cid in prepared_candidates:
            a_cnt, b_cnt = reconciled_counts.get(cid, (0, 0))
            observed_roles: set[str] = set(roles_by_key.get(profile.profile_key, ()))
            if include_sib and sib_profile is not None:
                observed_roles.update(roles_by_key.get(sib_profile.profile_key, ()))
            owner_mfr = bool(owner_brands_exact_or_branch(profile.display_name, allow_branch_strip=True))
            if eff_sources == raw_union:
                if include_sib and sib_profile is not None:
                    m_cnt = int(profile.mention_count) + int(sib_profile.mention_count)
                    last_dt = max(profile.last_seen_at, sib_profile.last_seen_at)
                else:
                    m_cnt = int(profile.mention_count)
                    last_dt = profile.last_seen_at
            else:
                has_eff_agency = "agency" in observed_roles
                agency_cnt = (
                    int(
                        org_profiles.count_role_facts(
                            profile,
                            role="agency",
                            allowed_sources=frozenset(eff_sources),
                            include_name_only=include_sib,
                            deadline=deadline,
                        )
                        or 0
                    )
                    if has_eff_agency
                    else 0
                )
                extra_roles = observed_roles - {"winner", "buyer", "agency"}
                if a_cnt + b_cnt + agency_cnt == 0 and not extra_roles and not owner_mfr:
                    continue
                m_cnt = max(a_cnt + b_cnt + agency_cnt, len(extra_roles))
                last_dt = profile.last_seen_at
            item: dict = {
                "org_id": cid,
                "name": profile.display_name,
                "identity_basis": profile.identity_basis,
                "registry_confirmed": profile.linked_org_id is not None,
                "mention_count": m_cnt,
                "award_count": a_cnt,
                "buyer_count": b_cnt,
                "rights_tags": sorted(f"public:{s}" for s in sorted(eff_sources)),
            }
            if profile.uscc is not None:
                item["uscc"] = profile.uscc
            if ls := _isoformat_utc(last_dt):
                item["last_seen_at"] = ls
            norm_low = (profile.name_norm or strip_cjk_inner_spaces(profile.display_name)).lower()
            if clean_uscc_target and profile.uscc == clean_uscc_target:
                rank_tier = 0
            elif norm_low in direct_exact_lower:
                rank_tier = 1
            elif any(norm_low.startswith(pref) for pref in direct_prefixes_lower):
                rank_tier = 2
            elif norm_low in umbrella_exact_lower or any(norm_low.startswith(pref) for pref in umbrella_prefixes_lower):
                rank_tier = 3
            else:
                rank_tier = 4
            match_type = {0: "uscc", 1: "exact", 2: "prefix", 3: "alias", 4: "contains"}[rank_tier]
            item["match_type"] = match_type
            roles_out: list[str] = []
            if a_cnt > 0 or "winner" in observed_roles:
                roles_out.append("winner")
            if b_cnt > 0 or "buyer" in observed_roles:
                roles_out.append("buyer")
            if owner_mfr or "manufacturer" in observed_roles:
                roles_out.append("manufacturer")
            if "agency" in observed_roles:
                roles_out.append("agency")
            for extra_role in ("candidate", "supplier", "project_owner", "consortium_member"):
                if extra_role in observed_roles and extra_role not in roles_out:
                    roles_out.append(extra_role)
            if roles_out:
                item["roles"] = roles_out
            last_ts = last_dt.timestamp() if last_dt is not None else 0.0
            sort_key = (
                rank_tier,
                -(a_cnt + b_cnt),
                -m_cnt,
                0 if profile.identity_basis == "uscc" else 1,
                -last_ts,
                profile.profile_key,
            )
            scored_items.append((sort_key, item))

        scored_items.sort(key=lambda pair: pair[0])
        items = [pair[1] for pair in scored_items[:limit]]

        brand_matches: list[dict] = []
        if raw_brand_rows:
            grouped_brands: dict[str, dict] = {}
            for r in raw_brand_rows:
                sid = r.get("source_id")
                if not isinstance(sid, str) or (requested_approved is not None and sid not in requested_approved):
                    continue
                if admit_cache.get(sid) is not True:
                    continue
                brand_key = r["brand"]
                grp = grouped_brands.setdefault(
                    brand_key,
                    {
                        "brand": brand_key,
                        "matched_alias": r.get("matched_alias"),
                        "notice_count": 0,
                        "award_notice_count": 0,
                        "latest_at": None,
                        "sample_notice_id": None,
                        "categories": [],
                        "_seen_cats": set(),
                        "_sources": set(),
                    },
                )
                grp["notice_count"] += int(r.get("notice_count") or 0)
                grp["award_notice_count"] += int(r.get("award_notice_count") or 0)
                grp["_sources"].add(sid)
                if not grp["matched_alias"] and r.get("matched_alias"):
                    grp["matched_alias"] = r["matched_alias"]
                lat = r.get("latest_at")
                if isinstance(lat, datetime) and (grp["latest_at"] is None or lat > grp["latest_at"]):
                    grp["latest_at"] = lat
                    if isinstance(r.get("sample_notice_id"), str) and _NOTICE_ID.fullmatch(r["sample_notice_id"]):
                        grp["sample_notice_id"] = r["sample_notice_id"]
                elif grp["sample_notice_id"] is None and isinstance(r.get("sample_notice_id"), str) and _NOTICE_ID.fullmatch(r["sample_notice_id"]):
                    grp["sample_notice_id"] = r["sample_notice_id"]
                for c_code in r.get("categories") or ():
                    if isinstance(c_code, str) and c_code and c_code not in grp["_seen_cats"] and len(grp["categories"]) < 32:
                        grp["_seen_cats"].add(c_code)
                        grp["categories"].append(c_code)

            for grp in sorted(grouped_brands.values(), key=lambda g: (-g["notice_count"], g["brand"]))[:5]:
                if grp["notice_count"] < 1 or not grp["_sources"]:
                    continue
                b_item: dict = {
                    "brand": grp["brand"],
                    "notice_count": grp["notice_count"],
                    "award_notice_count": grp["award_notice_count"],
                    "rights_tags": sorted(f"public:{s}" for s in sorted(grp["_sources"])),
                }
                if isinstance(grp.get("matched_alias"), str) and grp["matched_alias"].strip():
                    b_item["matched_alias"] = grp["matched_alias"].strip()[:128]
                if l_iso := _isoformat_utc(grp["latest_at"]):
                    b_item["latest_at"] = l_iso
                if grp["sample_notice_id"]:
                    b_item["sample_notice_id"] = grp["sample_notice_id"]
                if grp["categories"]:
                    b_item["categories"] = grp["categories"]
                brand_matches.append(b_item)

        def confirm_all(remaining_deadline):
            for fn in confirmations:
                fn(remaining_deadline)

        payload_out: dict = {"items": items}
        if brand_matches:
            payload_out["brand_matches"] = brand_matches
        return PreparedResponse(payload_out, confirm_all)

    def search_award_items(body, deadline):
        allowed_keys = {
            "query", "brand", "model", "category", "region", "buyer", "winner",
            "unit", "tax_regime", "quote_sources", "date_from", "date_to",
            "comparable_only", "include_unpriced", "sort", "limit", "offset",
        }
        if not isinstance(body, dict) or not (set(body) <= allowed_keys):
            raise ValueError("invalid object")

        def _opt_str(key: str, min_len: int, max_len: int) -> str | None:
            val = body.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise ValueError(f"invalid {key}")
            s = val.strip()
            if not (min_len <= len(s) <= max_len):
                raise ValueError(f"{key} length out of bounds")
            return s

        def _opt_dt(key: str) -> datetime | None:
            val = body.get(key)
            if val is None:
                return None
            if not isinstance(val, str) or not _INSTANT.fullmatch(val):
                raise ValueError(f"invalid {key}")
            return datetime.fromisoformat(val.upper().replace("Z", "+00:00")).astimezone(timezone.utc)

        query_v = _opt_str("query", 1, 200)
        brand_v = _opt_str("brand", 1, 128)
        model_v = _opt_str("model", 1, 128)
        category_v = _opt_str("category", 1, 64)
        region_v = _opt_str("region", 2, 16)
        buyer_v = _opt_str("buyer", 1, 128)
        winner_v = _opt_str("winner", 1, 128)
        unit_v = _opt_str("unit", 1, 32)

        tax_regime_v = body.get("tax_regime")
        if tax_regime_v is not None and tax_regime_v not in (
            "tax_included", "tax_excluded", "vat_rate_stated", "unknown",
        ):
            raise ValueError("invalid tax_regime")

        quote_sources_v = body.get("quote_sources")
        if quote_sources_v is not None:
            if not isinstance(quote_sources_v, list) or not (1 <= len(quote_sources_v) <= 3):
                raise ValueError("invalid quote_sources")
            for qs in quote_sources_v:
                if qs not in ("body_item", "contract_item", "boq_attachment"):
                    raise ValueError("invalid quote_source entry")

        date_from_v = _opt_dt("date_from")
        date_to_v = _opt_dt("date_to")
        if date_from_v is not None and date_to_v is not None and date_from_v > date_to_v:
            raise ValueError("date_from after date_to")

        comparable_only_v = body.get("comparable_only", False)
        if type(comparable_only_v) is not bool:
            raise ValueError("invalid comparable_only")

        include_unpriced_v = body.get("include_unpriced", False)
        if type(include_unpriced_v) is not bool:
            raise ValueError("invalid include_unpriced")

        sort_v = body.get("sort", "published_desc")
        if sort_v not in ("published_desc", "unit_price_asc", "unit_price_desc"):
            raise ValueError("invalid sort")

        limit_v = _bounded(body.get("limit", 20), 1, 50)
        offset_v = _bounded(body.get("offset", 0), 0, 200)

        req_confirm = admit(_SEARCH_AWARD_ITEMS, [], deadline)
        filter_kwargs = {
            "query": query_v,
            "brand": brand_v,
            "model": model_v,
            "category": category_v,
            "region": region_v,
            "buyer": buyer_v,
            "winner": winner_v,
            "unit": unit_v,
            "tax_regime": tax_regime_v,
            "quote_sources": quote_sources_v,
            "date_from": date_from_v,
            "date_to": date_to_v,
            "comparable_only": comparable_only_v,
            "include_unpriced": include_unpriced_v,
        }
        try:
            candidate_sources = facts.search_award_items_candidate_sources(
                **filter_kwargs, deadline=deadline,
            )
        except (ValueError, TypeError):
            raise Problem(503) from None

        non_active = load_default_excluded_sources(
            capabilities.packs_dir if capabilities is not None else None,
        )
        candidate_sources = {sid for sid in candidate_sources if sid not in non_active}
        if capabilities is not None:
            active_ids = set(capabilities._catalog().get("active_source_ids") or ())
            if active_ids:
                candidate_sources &= active_ids

        admit_cache, batch_confirms = _admit_sources_batched(
            _SEARCH_AWARD_ITEMS, candidate_sources, deadline, current_verified=True,
        )
        confirmations = (
            batch_confirms
            if (_read_authz is not None and batch_confirms)
            else [req_confirm, *batch_confirms]
        )
        allowed_sources = frozenset(
            sid for sid, ok in admit_cache.items()
            if ok and sid in candidate_sources
        )

        try:
            payload = facts.search_award_items(
                allowed_sources=allowed_sources,
                sort=sort_v,
                limit=limit_v,
                offset=offset_v,
                deadline=deadline,
                **filter_kwargs,
            )
        except (ValueError, TypeError):
            raise Problem(503) from None

        def confirm_all(remaining_deadline):
            for fn in confirmations:
                fn(remaining_deadline)

        return PreparedResponse(payload, confirm_all)

    result = {
        "/internal/v1/data/get-fact": ("data.get_fact", get_fact),
        "/internal/v1/data/get-facts-batch": ("data.get_facts_batch", get_facts_batch),
        "/internal/v1/data/fact-history": ("data.fact_history", history),
        "/internal/v1/data/query-facts": ("data.query_facts", query_facts),
        "/internal/v1/data/bid-result-units": ("data.bid_result_units", units),
        "/internal/v1/data/fact-units": ("data.fact_units", unified_units),
        "/internal/v1/data/resolve-evidence": ("data.resolve_evidence", resolve),
        "/internal/v1/data/search-award-items": (_SEARCH_AWARD_ITEMS, search_award_items),
    }
    if notice_chunks is not None:
        result["/internal/v1/data/get-notice-chunk"] = ("data.get_notice_chunk", chunk)
    if bind_public_organizations is not None:
        result["/internal/v1/data/get-public-organization"] = (
            _GET_PUBLIC_ORGANIZATION, _public_organization(bind_public_organizations, admit),
        )
    if org_profiles is not None:
        result["/internal/v1/data/get-organization-dossier"] = (
            _GET_ORGANIZATION_DOSSIER, get_organization_dossier,
        )
        result["/internal/v1/data/lookup-organizations"] = (
            _LOOKUP_ORGANIZATIONS, lookup_organizations,
        )
    if capabilities is not None:
        def get_capabilities(body, deadline):
            if body is None:
                body = {}
            if not isinstance(body, dict) or body:
                raise ValueError("invalid object")
            confirm = admit(_GET_CAPABILITIES, [], deadline)
            return PreparedResponse(capabilities.read(deadline=deadline), confirm)

        result["/internal/v1/data/capabilities"] = (_GET_CAPABILITIES, get_capabilities)
    return result
