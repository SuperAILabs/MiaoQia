"""Internal data-api endpoints and their request-local read admission."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import re

from miaoqia.acquisition.api import DISPLAYS, ID as SOURCE_ID, inputs as source_inputs
from miaoqia.evidence.api import Unbound
from miaoqia.evidence.api.chunks import MAX_NOTICE_CHUNKS
from miaoqia.kernel import reqctx
from miaoqia.kernel.internal_http import INTERACTIVE, SERVICE_PURPOSES, PreparedResponse, Problem, closed
from miaoqia.sdk.canon import brand_owner_orgs, classify_brand, expand_org_aliases, extract_brands_from_text, owner_brands_for_org, strip_cjk_inner_spaces
from miaoqia.sdk.fingerprint import dice_3gram, region_compatible

from ..api import Basis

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
_ORG_DOSSIER_SECTIONS = frozenset({
    "summary", "registration", "won_history", "procured_history", "supplied_brands", "statistics",
})
_WON_HISTORY_ROLES = ("winner", "supplier", "consortium_member")
_PROCURED_HISTORY_ROLES = ("buyer", "project_owner", "agency")
_BRAND_ROLES = ("winner", "supplier", "consortium_member", "manufacturer")
_BID_RESULT_PATH_RE = re.compile(r"^/lots/(\d+)/bid_results/(\d+)(?:/|$)")
_NON_WIN_NOTICE_TYPES = frozenset({"candidate", "tender", "prequalification", "amendment", "clarification", "termination", "failure", "intent", "plan"})
RIGHTS_OPERATIONS = {
    "data.get_fact": "fact_read", "data.get_facts_batch": "fact_read",
    "data.fact_history": "fact_read", "data.query_facts": "fact_read",
    "data.bid_result_units": "fact_read", "data.fact_units": "fact_read",
    _GET_ORGANIZATION_DOSSIER: "fact_read",
    _LOOKUP_ORGANIZATIONS: "fact_read",
    "data.resolve_evidence": "evidence_resolve",
    "data.get_notice_chunk": "evidence_resolve",
    _GET_PUBLIC_ORGANIZATION: "evidence_resolve",
}

_admitted = ContextVar("miaoqia_admitted_evidence", default=(frozenset(), "none"))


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
                self.identity.resolve(deadline=remaining_deadline)
            self.rights.status(deadline=remaining_deadline)

        if operation not in RIGHTS_OPERATIONS:
            raise ValueError("unsupported data-read operation")
        if check_current:
            current(deadline)
        return current

    def prepare(self, operation, inputs, deadline):
        _admitted.set((frozenset(), "none"))
        current = self._validate_and_current(operation, deadline, check_current=True)
        if not inputs:
            return current

        try:
            groups = source_inputs(inputs)
        except ValueError:
            raise Problem(503) from None
        request = {"operation": RIGHTS_OPERATIONS[operation], "inputs": [source.dto() for source in groups]}
        decision = self.rights.resolve(request, deadline=deadline)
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

        def confirm(remaining_deadline):
            current(remaining_deadline)
            result = self.rights.confirm({**request, "receipt": decision["receipt"]}, deadline=remaining_deadline)
            if result.get("allowed") is not True or result.get("display") != display:
                raise PermissionError("authorization expired or revoked")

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
        current = self._validate_and_current(operation, deadline, check_current=check_current)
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
            request = {"operation": right_op, "inputs": [source.dto() for source in groups]}
            display = decision["display"]
            receipt = decision["receipt"]

            def confirm(remaining_deadline):
                current(remaining_deadline)
                result = self.rights.confirm({**request, "receipt": receipt}, deadline=remaining_deadline)
                if result.get("allowed") is not True or result.get("display") != display:
                    raise PermissionError("authorization expired or revoked")

            return confirm

        admit_map: dict[str, bool] = {}
        confirms: list = []
        for start in range(0, len(ordered), _MAX_RIGHTS_INPUTS):
            chunk_sids = ordered[start:start + _MAX_RIGHTS_INPUTS]
            try:
                slice_groups = source_inputs([{"source_id": sid, "tags": [f"public:{sid}"]} for sid in chunk_sids])
            except ValueError:
                raise Problem(503) from None

            slice_decision = _resolve_chunk(slice_groups)
            if slice_decision is not None:
                for sid in chunk_sids:
                    admit_map[sid] = True
                confirms.append(_make_confirm(slice_groups, slice_decision))
                continue

            passing_chunks: list[tuple[tuple, dict]] = []

            def _isolate(sub_groups) -> None:
                dec = _resolve_chunk(sub_groups)
                if dec is not None:
                    for g in sub_groups:
                        admit_map[g.source_id] = True
                    passing_chunks.append((sub_groups, dec))
                    return
                if len(sub_groups) == 1:
                    admit_map[sub_groups[0].source_id] = False
                    return
                mid = len(sub_groups) // 2
                _isolate(sub_groups[:mid])
                _isolate(sub_groups[mid:])

            if len(slice_groups) == 1:
                admit_map[slice_groups[0].source_id] = False
            else:
                mid = len(slice_groups) // 2
                _isolate(slice_groups[:mid])
                _isolate(slice_groups[mid:])

            if not passing_chunks:
                continue
            if len(passing_chunks) == 1:
                sub_groups, sub_decision = passing_chunks[0]
                confirms.append(_make_confirm(sub_groups, sub_decision))
            else:
                admitted_groups = tuple(g for grp, _ in passing_chunks for g in grp)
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


def _is_confirmed_win_mention(mention, fmeta: dict) -> bool:
    """Reject candidate/non-win bid results (e.g. legacy Rank-3 consortium_member rows) from win dossiers."""
    role = getattr(mention, "role", None)
    ntype = fmeta.get("notice_type")
    if role == "supplier":
        return ntype not in _NON_WIN_NOTICE_TYPES
    if role not in ("winner", "consortium_member"):
        return False
    if ntype in _NON_WIN_NOTICE_TYPES:
        return False
    br_map = fmeta.get("_bid_results_meta")
    fpath = getattr(mention, "field_path", "") or ""
    if isinstance(br_map, dict) and (match := _BID_RESULT_PATH_RE.match(fpath)):
        brm = br_map.get(f"{match.group(1)}:{match.group(2)}")
        if isinstance(brm, dict):
            return (
                brm.get("stage") == "award"
                and brm.get("result_kind") != "framework_shortlist"
                and brm.get("is_winner") is not False
            )
    return True


def _org_won_amount_for_fact(win_mentions: list, fmeta: dict) -> float | None:
    """Attribute only the lot/bid-result award amounts earned by this org on a notice."""
    br_map = fmeta.get("_bid_results_meta")
    if isinstance(br_map, dict):
        matched_lot_prices: dict[str, list[float]] = {}
        matched_lot_awards: dict[str, float] = {}
        matched_keys: set[str] = set()
        matched_lots: set[str] = set()
        contract_amt: float | None = None
        for m in win_mentions:
            if not _is_confirmed_win_mention(m, fmeta):
                continue
            if m.role == "supplier":
                raw_ctr = fmeta.get("_contract_amount_cny")
                if not isinstance(raw_ctr, (int, float)):
                    raw_ctr = fmeta.get("award_amount_cny")
                if isinstance(raw_ctr, (int, float)):
                    contract_amt = float(raw_ctr)
                continue
            fpath = getattr(m, "field_path", "") or ""
            if match := _BID_RESULT_PATH_RE.match(fpath):
                lot_key = match.group(1)
                br_key = f"{lot_key}:{match.group(2)}"
                if br_key in matched_keys:
                    continue
                matched_keys.add(br_key)
                matched_lots.add(lot_key)
                brm = br_map.get(br_key)
                if isinstance(brm, dict):
                    if isinstance(brm.get("price_cny"), (int, float)):
                        matched_lot_prices.setdefault(lot_key, []).append(float(brm["price_cny"]))
                    elif (
                        lot_key not in matched_lot_awards
                        and brm.get("lot_winner_count") == 1
                        and isinstance(brm.get("lot_award_cny"), (int, float))
                    ):
                        matched_lot_awards[lot_key] = float(brm["lot_award_cny"])
        lot_totals = [
            sum(matched_lot_prices[lk]) if lk in matched_lot_prices else matched_lot_awards[lk]
            for lk in sorted(matched_lots)
            if lk in matched_lot_prices or lk in matched_lot_awards
        ]
        if lot_totals:
            return sum(lot_totals)
        if contract_amt is not None:
            return contract_amt
        if fmeta.get("_notice_winner_count") == 1 and isinstance(fmeta.get("award_amount_cny"), (int, float)):
            return float(fmeta["award_amount_cny"])
        return None
    # Unit-test / lightweight stubs without _bid_results_meta: fall back cleanly to award_amount_cny.
    for m in win_mentions:
        if _is_confirmed_win_mention(m, fmeta) and isinstance(fmeta.get("award_amount_cny"), (int, float)):
            return float(fmeta["award_amount_cny"])
    return None


def _parse_iso_dt(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _build_deduped_won_entries(verified_mentions: list, fact_map: dict[str, dict]) -> list[dict]:
    """Single shared deduplicated win pipeline used 1:1 by both won_history and statistics."""
    win_mentions_by_fact: dict[str, list] = {}
    for m in verified_mentions:
        fmeta = fact_map[m.fact_id]
        if _is_confirmed_win_mention(m, fmeta):
            win_mentions_by_fact.setdefault(m.fact_id, []).append(m)

    role_prio = {"winner": 0, "consortium_member": 1, "supplier": 2}
    best_by_cluster: dict[str, tuple[tuple, dict, dict, bool]] = {}

    for fid, win_ms in win_mentions_by_fact.items():
        fmeta = fact_map[fid]
        rep_m = min(win_ms, key=lambda m: (role_prio.get(m.role, 9), getattr(m, "field_path", "") or ""))
        entry: dict = {
            "notice_id": rep_m.fact_id,
            "notice_version": rep_m.fact_version,
            "role": rep_m.role,
            "title": fmeta["title"],
            "notice_type": fmeta["notice_type"],
            "source_id": rep_m.source_id,
            "evidence_ref": rep_m.evidence_ref,
            "observed_at": _isoformat_utc(rep_m.observed_at),
        }
        for opt_k in ("procurement_project_id", "published_at", "region", "budget_cny", "award_amount_cny", "effective_amount_cny", "categories"):
            if opt_k in fmeta and fmeta[opt_k] is not None:
                entry[opt_k] = fmeta[opt_k]

        br_map = fmeta.get("_bid_results_meta")
        is_consortium = any(m.role == "consortium_member" for m in win_ms)
        consortium_member_count = 0
        if isinstance(br_map, dict):
            org_amt = _org_won_amount_for_fact(win_ms, fmeta)
            if org_amt is not None:
                entry["award_amount_cny"] = org_amt
            else:
                entry.pop("award_amount_cny", None)
            for m in win_ms:
                fpath = getattr(m, "field_path", "") or ""
                if match := _BID_RESULT_PATH_RE.match(fpath):
                    brm = br_map.get(f"{match.group(1)}:{match.group(2)}")
                    if isinstance(brm, dict) and brm.get("is_consortium"):
                        is_consortium = True
                        consortium_member_count = max(consortium_member_count, int(brm.get("consortium_member_count") or 0))
        if is_consortium:
            entry["is_consortium"] = True
            entry["consortium_role"] = "lead" if any(m.role == "winner" for m in win_ms) else "member"
            entry["consortium_member_count"] = max(consortium_member_count, 2)
        else:
            entry["is_consortium"] = False

        is_contract_only = all(m.role == "supplier" for m in win_ms) and fmeta.get("notice_type") == "contract"
        dedup_key = fmeta.get("cluster_id") or rep_m.fact_id
        rank = (
            0 if fmeta.get("is_content_dup") else 1,
            1 if entry.get("award_amount_cny") is not None else 0,
            1 if entry["role"] == "winner" else 0,
            1 if entry.get("effective_amount_cny") is not None else 0,
            int(fmeta.get("completeness_score") or 0),
            -int(fmeta.get("source_tier") or 3),
            entry.get("published_at") or entry["observed_at"],
            entry["notice_id"],
        )
        prev_best = best_by_cluster.get(dedup_key)
        if prev_best is None or rank > prev_best[0]:
            best_by_cluster[dedup_key] = (rank, entry, fmeta, is_contract_only)

    awards: list[tuple[tuple, dict, dict]] = []
    contracts: list[tuple[tuple, dict, dict]] = []
    for rank, entry, fmeta, is_ctr in best_by_cluster.values():
        if is_ctr:
            contracts.append((rank, entry, fmeta))
        else:
            awards.append((rank, entry, fmeta))

    award_by_pp: dict[str, int] = {}
    for idx, (_, a_entry, _) in enumerate(awards):
        pp_id = a_entry.get("procurement_project_id")
        if isinstance(pp_id, str) and pp_id and pp_id not in award_by_pp:
            award_by_pp[pp_id] = idx

    kept_contracts: list[dict] = []
    for _, c_entry, c_fmeta in contracts:
        pp_id = c_entry.get("procurement_project_id")
        if isinstance(pp_id, str) and pp_id in award_by_pp:
            a_idx = award_by_pp[pp_id]
            _, a_entry, a_fmeta = awards[a_idx]
            if a_entry.get("award_amount_cny") is None and c_entry.get("award_amount_cny") is not None:
                # Contract has verified award amount whereas linked award lacked it: keep the contract entry cleanly
                awards[a_idx] = (awards[a_idx][0], c_entry, c_fmeta)
            continue

        c_amt = c_entry.get("award_amount_cny")
        c_reg = c_entry.get("region")
        c_dt = _parse_iso_dt(c_entry.get("published_at") or c_entry.get("observed_at"))
        c_core = c_fmeta.get("_core_title") or ""
        c_buyer = c_fmeta.get("_buyer_norm") or ""
        matched_dup = False
        if isinstance(c_amt, (int, float)) and c_amt > 0:
            for _, a_entry, a_fmeta in awards:
                a_amt = a_entry.get("award_amount_cny")
                if not isinstance(a_amt, (int, float)) or a_amt <= 0:
                    continue
                if abs(float(c_amt) - float(a_amt)) / max(float(c_amt), float(a_amt)) > 0.01:
                    continue
                if not region_compatible(a_entry.get("region"), c_reg):
                    continue
                a_dt = _parse_iso_dt(a_entry.get("published_at") or a_entry.get("observed_at"))
                if a_dt is not None and c_dt is not None:
                    delta_days = (c_dt - a_dt).total_seconds() / 86400.0
                    if delta_days < -7.0 or delta_days > 365.0:
                        continue
                a_core = a_fmeta.get("_core_title") or ""
                a_buyer = a_fmeta.get("_buyer_norm") or ""
                title_sim = bool(
                    a_core
                    and c_core
                    and (
                        dice_3gram(a_core, c_core) >= 0.65
                        or (min(len(a_core), len(c_core)) >= 8 and (a_core in c_core or c_core in a_core))
                    )
                )
                same_buyer = bool(a_buyer and c_buyer and a_buyer == c_buyer)
                if title_sim or same_buyer:
                    matched_dup = True
                    break
        if not matched_dup:
            kept_contracts.append(c_entry)

    out_items = [pair[1] for pair in awards] + kept_contracts
    out_items.sort(
        key=lambda it: (it.get("published_at") or it["observed_at"], it["observed_at"], it["notice_id"]),
        reverse=True,
    )
    return out_items


def routes(facts, evidence, *, admit, evidence_groups, notice_chunks=None, bind_public_organizations=None, org_profiles=None):
    """Authorize a frozen fact DTO or a fixed evidence handle, then confirm before sending."""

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
                basis.view == "current"
                and isinstance(value.fact, dict)
                and isinstance(value.fact.get("id"), str)
                and value.fact["id"].startswith("ntc_")
            ):
                if hasattr(facts, "project_links_batch"):
                    try:
                        pl = facts.project_links_batch([value.fact], deadline=deadline).get(value.fact["id"])
                    except (ValueError, TypeError):
                        raise Problem(503) from None
                    if pl is not None:
                        payload["project_link"] = pl
                if hasattr(facts, "notice_temporal_for_fact"):
                    try:
                        nt = facts.notice_temporal_for_fact(value.fact, deadline=deadline)
                    except (ValueError, TypeError):
                        raise Problem(503) from None
                    if nt is not None:
                        payload["notice_temporal"] = nt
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
            and hasattr(facts, "project_link_sources_batch")
            and hasattr(facts, "project_links_batch")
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
                admit_pl_map, pl_confirms = _admit_sources_batched("data.get_fact", extra_pl_sids, deadline)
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
                                _base(final_deadline)
                                for fn in _fns:
                                    fn(final_deadline)

                            resp = PreparedResponse(resp.payload, _confirm_pl)
        if not include_related or resp.payload is None or not fact_id.startswith("pp_") or not hasattr(facts, "related_project_candidates"):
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
        admit_map, rel_confirms = _admit_sources_batched("data.get_fact", cand_sources, deadline) if cand_sources else ({}, [])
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
                primary_confirm(final_deadline)
                for fn in rel_confirms:
                    fn(final_deadline)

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

        if hasattr(facts, "prepare_read_batch"):
            try:
                loaded = facts.prepare_read_batch(pairs_req, deadline=deadline)
            except (ValueError, TypeError):
                raise Problem(503) from None
        else:
            loaded = []
            for fid, ver in pairs_req:
                try:
                    value, groups = facts.prepare_read(
                        lambda query, _fid=fid: query.get_fact(_fid, basis, deadline=deadline),
                        deadline=deadline,
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None
                if value is not None and value.fact.get("version") == ver:
                    loaded.append((value.fact, groups))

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

        confirmations = [
            admit("data.get_facts_batch", unique_groups[i:i + 64], deadline)
            for i in range(0, len(unique_groups), 64)
        ]

        loaded_facts = [fact for fact, _ in loaded]
        has_pl_sources = hasattr(facts, "project_link_sources_batch")
        has_cluster_sibs = (
            hasattr(facts, "cluster_sibling_sources_batch")
            and hasattr(facts, "notice_clusters_batch")
        )
        verified_sources: set[str] | None = None
        if loaded and (has_pl_sources or has_cluster_sibs):
            admitted_public_sources = {
                g["source_id"]
                for g in unique_groups
                if set(g.get("tags", ())) == {f"public:{g['source_id']}"}
            }
            verified_sources = set(admitted_public_sources)
            if requested_approved is not None:
                verified_sources &= requested_approved
            extra_candidate_sources: set[str] = set()
            if has_cluster_sibs:
                try:
                    extra_candidate_sources.update(facts.cluster_sibling_sources_batch(loaded_facts, deadline=deadline))
                except (ValueError, TypeError):
                    raise Problem(503) from None
            if has_pl_sources:
                try:
                    extra_candidate_sources.update(facts.project_link_sources_batch(loaded_facts, deadline=deadline))
                except (ValueError, TypeError):
                    raise Problem(503) from None
            candidate_extra = extra_candidate_sources - admitted_public_sources
            if requested_approved is not None:
                candidate_extra &= requested_approved
            for sid in sorted(candidate_extra):
                try:
                    extra_confirm = admit(
                        "data.get_facts_batch",
                        [{"source_id": sid, "tags": [f"public:{sid}"]}],
                        deadline,
                    )
                except PermissionError:
                    continue
                confirmations.append(extra_confirm)
                verified_sources.add(sid)

        project_links: dict[str, dict] = {}
        if loaded and hasattr(facts, "project_links_batch"):
            try:
                if has_pl_sources and verified_sources is not None:
                    project_links = facts.project_links_batch(
                        loaded_facts,
                        approved_sources=frozenset(verified_sources),
                        deadline=deadline,
                    )
                else:
                    project_links = facts.project_links_batch(loaded_facts, deadline=deadline)
            except (ValueError, TypeError):
                raise Problem(503) from None

        notice_temporals: dict[str, dict] = {}
        if loaded and hasattr(facts, "notice_temporals_batch"):
            try:
                notice_temporals = facts.notice_temporals_batch(loaded_facts, deadline=deadline)
            except (ValueError, TypeError):
                raise Problem(503) from None

        notice_clusters: dict[str, dict] = {}
        if loaded and has_cluster_sibs and verified_sources is not None:
            try:
                notice_clusters = facts.notice_clusters_batch(
                    loaded_facts,
                    approved_sources=frozenset(verified_sources),
                    deadline=deadline,
                )
            except (ValueError, TypeError):
                raise Problem(503) from None

        def confirm_all(remaining_deadline):
            for confirm_fn in confirmations:
                confirm_fn(remaining_deadline)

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
            ctx_meta = (
                facts.evidence_context(value.source_id, value.source_key, deadline=deadline)
                if hasattr(facts, "evidence_context") else None
            )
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

    _read_authz = (
        getattr(admit, "__self__", None)
        if isinstance(getattr(admit, "__self__", None), ReadAuthorization)
        and getattr(admit, "__func__", None) is ReadAuthorization.prepare
        else None
    )

    def _admit_sources_batched(
        operation: str,
        candidate_sources: set[str],
        deadline,
        *,
        current_verified: bool = False,
    ) -> tuple[dict[str, bool], list]:
        if _read_authz is not None:
            return _read_authz.prepare_subset(
                operation, candidate_sources, deadline, check_current=not current_verified,
            )
        if not candidate_sources:
            return {}, []
        ordered = sorted(candidate_sources)
        admit_map: dict[str, bool] = {}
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
        if org_profiles is not None and hasattr(org_profiles, "get_profile_with_sibling"):
            profile, sibling_profile, profile_sources_raw, sibling_sources_raw = org_profiles.get_profile_with_sibling(
                org_id, deadline=deadline,
            )
        else:
            profile = org_profiles.get_profile_by_id(org_id, deadline=deadline) if org_profiles is not None else None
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
        raw_sources = (profile_sources_raw | sibling_sources_raw) if include_name_only_sibling else profile_sources_raw

        confirmations = extra_confirms if (_read_authz is not None and extra_confirms) else [req_confirm, *extra_confirms]

        def confirm_all(remaining_deadline):
            for fn in confirmations:
                fn(remaining_deadline)

        if not admitted_sources and reg_info is None:
            return PreparedResponse(None, confirm_all)

        use_award_lines = bool(
            cutoff is None
            and section in ("won_history", "procured_history", "supplied_brands", "statistics")
            and hasattr(facts, "org_statistics_from_award_lines")
        )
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

        roles_filter: tuple[str, ...] | None = None
        fetch_limit = 200
        if section == "won_history":
            roles_filter = _WON_HISTORY_ROLES
            fetch_limit = max(limit * 10, 5000)
        elif section == "procured_history":
            roles_filter = _PROCURED_HISTORY_ROLES
            fetch_limit = max(limit * 3, 200)
        elif section == "supplied_brands":
            roles_filter = _BRAND_ROLES
            fetch_limit = max(limit * 10, 1000)
        elif section in ("summary", "registration"):
            fetch_limit = 20
        elif section == "statistics":
            fetch_limit = 10000

        mentions = []
        later_count = 0
        fact_map: dict[str, dict] = {}
        if profile is not None and admitted_sources and not use_award_lines:
            try:
                mention_kwargs = {
                    "allowed_sources": frozenset(admitted_sources),
                    "roles": roles_filter,
                    "recorded_cutoff": cutoff,
                    "limit": fetch_limit,
                    "deadline": deadline,
                }
                if include_name_only_sibling:
                    mention_kwargs["include_name_only"] = True
                mentions, later_count = org_profiles.profile_mentions(profile, **mention_kwargs)
                if section == "statistics" and len(mentions) >= fetch_limit:
                    seen_m_keys = {
                        (m.fact_id, m.fact_version, m.role, getattr(m, "field_path", ""))
                        for m in mentions
                    }
                    extra_role_sets = [_WON_HISTORY_ROLES]
                    total_buyer_cnt = profile.buyer_count + (
                        consolidated_name_profile.buyer_count if consolidated_name_profile is not None else 0
                    )
                    if total_buyer_cnt > 0:
                        extra_role_sets.append(_PROCURED_HISTORY_ROLES)
                    for supp_roles in extra_role_sets:
                        supp_kwargs = {**mention_kwargs, "roles": supp_roles, "limit": 10000}
                        supp_mentions, _ = org_profiles.profile_mentions(profile, **supp_kwargs)
                        for sm in supp_mentions:
                            mk = (sm.fact_id, sm.fact_version, sm.role, getattr(sm, "field_path", ""))
                            if mk not in seen_m_keys:
                                seen_m_keys.add(mk)
                                mentions.append(sm)
            except (ValueError, TypeError):
                raise Problem(503) from None
            if mentions:
                pairs = list(dict.fromkeys((m.fact_id, m.fact_version) for m in mentions))
                try:
                    fact_map = facts.org_mention_facts_batch(
                        pairs,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None

        verified_mentions = [m for m in mentions if m.fact_id in fact_map]
        if section in ("summary", "registration") and reg_info is None and not verified_mentions:
            return PreparedResponse(None, confirm_all)

        reg_read, reg_groups = reg_info if reg_info is not None else (None, ())
        rights_tags = sorted(
            {*(f"public:{s}" for s in admitted_sources), *(g.tags[0] for g in reg_groups if g.tags)}
        )
        as_of_dt = None
        for m in verified_mentions:
            if as_of_dt is None or m.recorded_at > as_of_dt:
                as_of_dt = m.recorded_at
        if reg_read is not None:
            reg_rec = reg_read.organization.recorded_at
            if as_of_dt is None or reg_rec > as_of_dt:
                as_of_dt = reg_rec
        if as_of_dt is None and profile is not None and cutoff is None:
            as_of_dt = profile.last_seen_at

        canonical_id = reg_read.organization.org_id if reg_read is not None else profile.canonical_org_id
        display_name = reg_read.organization.name if reg_read is not None else profile.display_name
        uscc_val = reg_read.organization.identifier.value if reg_read is not None else profile.uscc
        identity_basis = profile.identity_basis if profile is not None else "uscc"
        source_coverage = profile.source_coverage if profile is not None else "public_procurement_notice"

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
        if uscc_val is not None:
            payload["uscc"] = uscc_val
            uscc_ev: str | None = None
            if reg_read is not None:
                cand_ev = reg_read.organization.fields[1].evidence_ref
                if isinstance(cand_ev, str) and _STRICT_EV_ID.fullmatch(cand_ev):
                    uscc_ev = cand_ev
            if uscc_ev is None:
                for m in sorted(
                    verified_mentions,
                    key=lambda item: (item.observed_at, item.recorded_at, item.fact_id),
                    reverse=True,
                ):
                    fmeta = fact_map.get(m.fact_id) or {}
                    ev_map = fmeta.get("_uscc_evidence_refs")
                    cand_ev = ev_map.get(uscc_val) if isinstance(ev_map, dict) else None
                    if isinstance(cand_ev, str) and _STRICT_EV_ID.fullmatch(cand_ev):
                        uscc_ev = cand_ev
                        break
                    if getattr(m, "uscc", None) == uscc_val and isinstance(m.evidence_ref, str) and _STRICT_EV_ID.fullmatch(m.evidence_ref):
                        uscc_ev = m.evidence_ref
                        break
            if (
                uscc_ev is None
                and profile is not None
                and profile.uscc == uscc_val
                and admitted_profile_sources
                and org_profiles is not None
            ):
                try:
                    uscc_ms, _ = org_profiles.profile_mentions(
                        profile,
                        allowed_sources=frozenset(admitted_profile_sources),
                        recorded_cutoff=cutoff,
                        limit=1,
                        deadline=deadline,
                    )
                except (ValueError, TypeError):
                    uscc_ms = []
                if uscc_ms:
                    um = uscc_ms[0]
                    try:
                        um_map = facts.org_mention_facts_batch(
                            [(um.fact_id, um.fact_version)],
                            allowed_sources=frozenset(admitted_profile_sources),
                            recorded_cutoff=cutoff,
                            deadline=deadline,
                        )
                    except (ValueError, TypeError):
                        um_map = {}
                    if um.fact_id in um_map:
                        ev_map = um_map[um.fact_id].get("_uscc_evidence_refs")
                        cand_ev = ev_map.get(uscc_val) if isinstance(ev_map, dict) else None
                        if isinstance(cand_ev, str) and _STRICT_EV_ID.fullmatch(cand_ev):
                            uscc_ev = cand_ev
                        elif getattr(um, "uscc", None) == uscc_val and isinstance(um.evidence_ref, str) and _STRICT_EV_ID.fullmatch(um.evidence_ref):
                            uscc_ev = um.evidence_ref
            if uscc_ev is not None:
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

        if section == "won_history":
            if use_award_lines:
                try:
                    history_items = (
                        facts.org_won_history_lines(
                            target_org_ids,
                            allowed_sources=frozenset(admitted_sources),
                            limit=limit,
                            deadline=deadline,
                        )
                        if target_org_ids and admitted_sources
                        else []
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None
                payload["history_items"] = history_items[:limit]
                payload["later_count"] = 0
            else:
                history_items = _build_deduped_won_entries(verified_mentions, fact_map)
                payload["history_items"] = history_items[:limit]
                payload["later_count"] = later_count

        if section == "procured_history":
            if use_award_lines:
                try:
                    history_items = (
                        facts.org_procured_history_lines(
                            target_org_ids,
                            allowed_sources=frozenset(admitted_sources),
                            limit=limit,
                            deadline=deadline,
                        )
                        if target_org_ids and admitted_sources
                        else []
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None
                payload["history_items"] = history_items[:limit]
                payload["later_count"] = 0
            else:
                best_by_cluster: dict[str, tuple[tuple, dict]] = {}
                seen_facts: set[str] = set()
                for m in verified_mentions:
                    fmeta = fact_map[m.fact_id]
                    if m.fact_id in seen_facts:
                        continue
                    seen_facts.add(m.fact_id)
                    entry: dict = {
                        "notice_id": m.fact_id,
                        "notice_version": m.fact_version,
                        "role": m.role,
                        "title": fmeta["title"],
                        "notice_type": fmeta["notice_type"],
                        "source_id": m.source_id,
                        "evidence_ref": m.evidence_ref,
                        "observed_at": _isoformat_utc(m.observed_at),
                    }
                    for opt_k in ("procurement_project_id", "published_at", "region", "budget_cny", "award_amount_cny", "effective_amount_cny", "categories"):
                        if opt_k in fmeta and fmeta[opt_k] is not None:
                            entry[opt_k] = fmeta[opt_k]
                    dedup_key = fmeta.get("cluster_id") or m.fact_id
                    rank = (
                        0 if fmeta.get("is_content_dup") else 1,
                        1 if entry["role"] == "buyer" else 0,
                        1 if (
                            entry.get("award_amount_cny") is not None
                            or entry.get("budget_cny") is not None
                            or entry.get("effective_amount_cny") is not None
                        ) else 0,
                        int(fmeta.get("completeness_score") or 0),
                        -int(fmeta.get("source_tier") or 3),
                        entry.get("published_at") or entry["observed_at"],
                        entry["notice_id"],
                    )
                    prev_best = best_by_cluster.get(dedup_key)
                    if prev_best is None or rank > prev_best[0]:
                        best_by_cluster[dedup_key] = (rank, entry)
                history_items = [pair[1] for pair in best_by_cluster.values()]
                history_items.sort(
                    key=lambda it: (it.get("published_at") or it["observed_at"], it["observed_at"], it["notice_id"]),
                    reverse=True,
                )
                payload["history_items"] = history_items[:limit]
                payload["later_count"] = later_count

        if section == "supplied_brands":
            if use_award_lines:
                owner_brands = owner_brands_for_org(display_name)
                try:
                    sb_res = (
                        facts.org_supplied_brands_from_award_lines(
                            target_org_ids,
                            owner_brands=owner_brands,
                            allowed_sources=frozenset(admitted_sources),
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
                    if rec is None:
                        brand_acc[brand] = {
                            "brand": brand,
                            "notice_count": 1,
                            "direct_notice_count": 1,
                            "channel_notice_count": 0,
                            "attribution_mode": "direct",
                            "latest_at": ts_iso,
                            "sample_notice_id": fid,
                            "sample_evidence_ref": ev_ref,
                            "categories": list(row.get("categories") or ()),
                        }
                    else:
                        rec["direct_notice_count"] += 1
                        rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                        for c_code in row.get("categories") or ():
                            if c_code not in rec["categories"]:
                                rec["categories"].append(c_code)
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
                                "categories": list(row.get("categories") or ()),
                            }
                        else:
                            rec["channel_notice_count"] += ch_cnt
                            rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                            rec["attribution_mode"] = "direct_and_channel" if rec["direct_notice_count"] > 0 else "oem_channel"
                            for c_code in row.get("categories") or ():
                                if c_code not in rec["categories"]:
                                    rec["categories"].append(c_code)
                            if ch_ts > rec["latest_at"]:
                                rec["latest_at"] = ch_ts
                                rec["sample_notice_id"] = sample_nid
                                rec["sample_evidence_ref"] = sample_ev
                    if admitted_channel_sources:
                        payload["rights_tags"] = sorted(
                            {*payload["rights_tags"], *(f"public:{s}" for s in admitted_channel_sources)}
                        )
                payload["supplied_brands"] = sorted(
                    brand_acc.values(),
                    key=lambda b: (-b["notice_count"], b["brand"]),
                )[:limit]
                payload["later_count"] = 0
            else:
                def _has_per_winner_brands(fmeta: dict) -> bool:
                    br_map = fmeta.get("_bid_results_meta")
                    return isinstance(br_map, dict) and any(
                        isinstance(v, dict) and bool(v.get("brands")) for v in br_map.values()
                    )

                def _mention_brands(m, fmeta: dict, tender_brands_by_pp: dict[str, list[str]]) -> list[str] | tuple[str, ...]:
                    br_map = fmeta.get("_bid_results_meta")
                    fpath = getattr(m, "field_path", "") or ""
                    if isinstance(br_map, dict):
                        if match := _BID_RESULT_PATH_RE.match(fpath):
                            brm = br_map.get(f"{match.group(1)}:{match.group(2)}")
                            if isinstance(brm, dict) and (brm_brands := brm.get("brands")):
                                return brm_brands
                        if int(fmeta.get("_notice_winner_count") or 0) > 1 and _has_per_winner_brands(fmeta):
                            return ()
                    return fmeta.get("brands") or tender_brands_by_pp.get(fmeta.get("procurement_project_id") or "") or ()

                eligible_brand_mentions: list = []
                missing_brand_pp_ids: list[str] = []
                seen_missing_pp: set[str] = set()
                for m in verified_mentions:
                    fmeta = fact_map[m.fact_id]
                    if m.role in _WON_HISTORY_ROLES and not _is_confirmed_win_mention(m, fmeta):
                        continue
                    eligible_brand_mentions.append(m)
                    if not _mention_brands(m, fmeta, {}) and not (
                        int(fmeta.get("_notice_winner_count") or 0) > 1 and _has_per_winner_brands(fmeta)
                    ):
                        pp_id = fmeta.get("procurement_project_id")
                        if isinstance(pp_id, str) and pp_id and pp_id not in seen_missing_pp:
                            seen_missing_pp.add(pp_id)
                            missing_brand_pp_ids.append(pp_id)
                pp_tender_brands: dict[str, list[str]] = {}
                if missing_brand_pp_ids and hasattr(facts, "project_tender_brands_batch"):
                    pp_tender_brands = facts.project_tender_brands_batch(
                        missing_brand_pp_ids,
                        allowed_sources=frozenset(admitted_sources),
                        recorded_cutoff=cutoff,
                        deadline=deadline,
                    )

                owner_brands = owner_brands_for_org(display_name)
                brand_acc: dict[str, dict] = {}
                seen_notice_brand: set[tuple[str, str]] = set()
                direct_fact_ids: set[str] = set()
                has_ch_summary = cutoff is None and hasattr(facts, "brand_channel_summary")
                for m in eligible_brand_mentions:
                    fmeta = fact_map[m.fact_id]
                    latest_ts = fmeta.get("published_at") or _isoformat_utc(m.observed_at)
                    eff_brands = _mention_brands(m, fmeta, pp_tender_brands)
                    is_mfr = m.role == "manufacturer"
                    if is_mfr and owner_brands:
                        eff_brands = tuple(b for b in eff_brands if b in owner_brands) or owner_brands
                    elif not eff_brands and owner_brands and m.role in _WON_HISTORY_ROLES:
                        eff_brands = owner_brands
                    for brand in eff_brands:
                        if is_mfr and brand in owner_brands and has_ch_summary:
                            # Consolidated via brand_channel_summary below without inflating direct_notice_count.
                            continue
                        if not is_mfr and brand in owner_brands:
                            direct_fact_ids.add(m.fact_id)
                        if (m.fact_id, brand) in seen_notice_brand:
                            continue
                        seen_notice_brand.add((m.fact_id, brand))
                        rec = brand_acc.get(brand)
                        direct_inc = 0 if is_mfr else 1
                        channel_inc = 1 if is_mfr else 0
                        if rec is None:
                            brand_acc[brand] = {
                                "brand": brand,
                                "notice_count": 1,
                                "direct_notice_count": direct_inc,
                                "channel_notice_count": channel_inc,
                                "attribution_mode": "oem_channel" if is_mfr else "direct",
                                "latest_at": latest_ts,
                                "sample_notice_id": m.fact_id,
                                "sample_evidence_ref": m.evidence_ref,
                                "categories": list(fmeta.get("categories") or ()),
                            }
                        else:
                            rec["direct_notice_count"] += direct_inc
                            rec["channel_notice_count"] += channel_inc
                            rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                            if rec["direct_notice_count"] > 0 and rec["channel_notice_count"] > 0:
                                rec["attribution_mode"] = "direct_and_channel"
                            elif rec["channel_notice_count"] > 0:
                                rec["attribution_mode"] = "oem_channel"
                            else:
                                rec["attribution_mode"] = "direct"
                            for c_code in fmeta.get("categories") or ():
                                if c_code not in rec["categories"]:
                                    rec["categories"].append(c_code)
                            if latest_ts > rec["latest_at"]:
                                rec["latest_at"] = latest_ts
                                rec["sample_notice_id"] = m.fact_id
                                rec["sample_evidence_ref"] = m.evidence_ref
                if owner_brands and cutoff is None and hasattr(facts, "brand_channel_summary"):
                    raw_ch_rows = facts.brand_channel_summary(
                        owner_brands,
                        exclude_fact_ids=sorted(direct_fact_ids),
                        deadline=deadline,
                    )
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
                                "categories": list(row.get("categories") or ()),
                            }
                        else:
                            rec["channel_notice_count"] += ch_cnt
                            rec["notice_count"] = rec["direct_notice_count"] + rec["channel_notice_count"]
                            rec["attribution_mode"] = "direct_and_channel" if rec["direct_notice_count"] > 0 else "oem_channel"
                            for c_code in row.get("categories") or ():
                                if c_code not in rec["categories"]:
                                    rec["categories"].append(c_code)
                            if ch_ts > rec["latest_at"]:
                                rec["latest_at"] = ch_ts
                                rec["sample_notice_id"] = sample_nid
                                rec["sample_evidence_ref"] = sample_ev
                    if admitted_channel_sources:
                        payload["rights_tags"] = sorted(
                            {*payload["rights_tags"], *(f"public:{s}" for s in admitted_channel_sources)}
                        )
                brands_out = sorted(
                    brand_acc.values(),
                    key=lambda b: (-b["notice_count"], b["brand"]),
                )[:limit]
                payload["supplied_brands"] = brands_out
                payload["later_count"] = later_count

        if section == "statistics":
            if use_award_lines:
                try:
                    al_st = (
                        facts.org_statistics_from_award_lines(
                            target_org_ids,
                            allowed_sources=frozenset(admitted_sources),
                            deadline=deadline,
                        )
                        if target_org_ids and admitted_sources
                        else facts.org_statistics_from_award_lines([], allowed_sources=frozenset())
                    )
                except (ValueError, TypeError):
                    raise Problem(503) from None
                agency_cnt = 0
                if profile is not None and admitted_sources and hasattr(org_profiles, "count_role_facts"):
                    agency_cnt = int(
                        org_profiles.count_role_facts(
                            profile,
                            role="agency",
                            allowed_sources=frozenset(admitted_sources),
                            include_name_only=include_name_only_sibling,
                            deadline=deadline,
                        )
                        or 0
                    )
                roles_bd = dict(al_st.get("roles_breakdown") or {})
                if agency_cnt > 0:
                    roles_bd["agency"] = agency_cnt
                all_sources_admitted = bool(
                    profile is not None and raw_sources and admitted_sources == raw_sources and cutoff is None
                )
                min_obs = None
                max_obs = None
                if consolidated_name_profile is not None and profile is not None:
                    mention_count = (
                        int(profile.mention_count + consolidated_name_profile.mention_count)
                        if all_sources_admitted
                        else int(al_st.get("distinct_notice_count") or 0)
                    )
                    if all_sources_admitted:
                        min_obs = min(profile.first_seen_at, consolidated_name_profile.first_seen_at)
                        max_obs = max(profile.last_seen_at, consolidated_name_profile.last_seen_at)
                elif profile is not None:
                    mention_count = (
                        int(profile.mention_count)
                        if all_sources_admitted
                        else int(al_st.get("distinct_notice_count") or 0)
                    )
                    if all_sources_admitted:
                        min_obs = profile.first_seen_at
                        max_obs = profile.last_seen_at
                else:
                    mention_count = int(al_st.get("distinct_notice_count") or 0)

                stats_obj: dict = {
                    "mention_count": int(mention_count),
                    "distinct_notice_count": int(al_st.get("distinct_notice_count") or 0),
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
                if f_iso := _isoformat_utc(min_obs):
                    stats_obj["first_seen_at"] = f_iso
                if l_iso := _isoformat_utc(max_obs):
                    stats_obj["last_seen_at"] = l_iso
                payload["statistics"] = stats_obj
            else:
                distinct_facts: set[str] = set()
                role_facts: dict[str, set[str]] = {}
                role_clusters: dict[str, set[str]] = {}
                best_cluster_meta: dict[str, tuple[tuple, dict]] = {}
                budget_by_cluster: dict[str, tuple[tuple, float, str | None]] = {}
                spend_fallback_by_cluster: dict[str, tuple[tuple, float, str | None]] = {}
                budget_pp_ids: set[str] = set()
                min_obs = None
                max_obs = None
                for m in verified_mentions:
                    distinct_facts.add(m.fact_id)
                    fmeta = fact_map[m.fact_id]
                    cid = fmeta.get("cluster_id") or m.fact_id
                    eff_role = m.role
                    if m.role in _WON_HISTORY_ROLES and not _is_confirmed_win_mention(m, fmeta):
                        eff_role = "candidate"
                    role_facts.setdefault(eff_role, set()).add(m.fact_id)
                    role_clusters.setdefault(eff_role, set()).add(cid)
                    if min_obs is None or m.observed_at < min_obs:
                        min_obs = m.observed_at
                    if max_obs is None or m.observed_at > max_obs:
                        max_obs = m.observed_at
                    meta_rank = (
                        0 if fmeta.get("is_content_dup") else 1,
                        int(fmeta.get("completeness_score") or 0),
                        -int(fmeta.get("source_tier") or 3),
                    )
                    prev_meta = best_cluster_meta.get(cid)
                    if prev_meta is None or meta_rank > prev_meta[0]:
                        best_cluster_meta[cid] = (meta_rank, fmeta)
                    if eff_role in ("buyer", "project_owner"):
                        pp_id = fmeta.get("procurement_project_id")
                        b_val = fmeta.get("budget_cny")
                        if isinstance(b_val, (int, float)):
                            fval = float(b_val)
                            val_rank = (*meta_rank, fval)
                            prev_b = budget_by_cluster.get(cid)
                            if prev_b is None or val_rank > prev_b[0]:
                                budget_by_cluster[cid] = (val_rank, fval, pp_id)
                            if isinstance(pp_id, str) and pp_id:
                                budget_pp_ids.add(pp_id)
                        elif fmeta.get("notice_type") not in ("award", "contract", "acceptance"):
                            fb_val = fmeta.get("max_price_cny")
                            if not isinstance(fb_val, (int, float)):
                                fb_val = fmeta.get("effective_amount_cny")
                            if isinstance(fb_val, (int, float)):
                                fval = float(fb_val)
                                val_rank = (*meta_rank, fval)
                                prev_fb = spend_fallback_by_cluster.get(cid)
                                if prev_fb is None or val_rank > prev_fb[0]:
                                    spend_fallback_by_cluster[cid] = (val_rank, fval, pp_id)

                deduped_won_items = _build_deduped_won_entries(verified_mentions, fact_map)
                solo_award_cny = round(
                    sum(
                        float(it["award_amount_cny"])
                        for it in deduped_won_items
                        if isinstance(it.get("award_amount_cny"), (int, float)) and not it.get("is_consortium")
                    ),
                    2,
                )
                consortium_award_cny = round(
                    sum(
                        float(it["award_amount_cny"])
                        for it in deduped_won_items
                        if isinstance(it.get("award_amount_cny"), (int, float)) and it.get("is_consortium")
                    ),
                    2,
                )
                consortium_award_pro_rata_cny = round(
                    sum(
                        float(it["award_amount_cny"]) / max(2, int(it.get("consortium_member_count") or 2))
                        for it in deduped_won_items
                        if isinstance(it.get("award_amount_cny"), (int, float)) and it.get("is_consortium")
                    ),
                    2,
                )
                total_award = round(solo_award_cny + consortium_award_cny, 2)

                reg_counts: dict[str, int] = {}
                cat_counts: dict[str, int] = {}
                for _, fmeta in best_cluster_meta.values():
                    if r_code := fmeta.get("region"):
                        reg_counts[r_code] = reg_counts.get(r_code, 0) + 1
                    for c_code in fmeta.get("categories") or ():
                        cat_counts[c_code] = cat_counts.get(c_code, 0) + 1
                seen_budget_pps: set[str] = set()
                total_budget = 0.0
                for _, val, pp_id in budget_by_cluster.values():
                    if isinstance(pp_id, str) and pp_id:
                        if pp_id in seen_budget_pps:
                            continue
                        seen_budget_pps.add(pp_id)
                    total_budget += val
                for cid, (_, val, pp_id) in spend_fallback_by_cluster.items():
                    if cid in budget_by_cluster:
                        continue
                    if isinstance(pp_id, str) and pp_id:
                        if pp_id in budget_pp_ids or pp_id in seen_budget_pps:
                            continue
                        seen_budget_pps.add(pp_id)
                    total_budget += val

                all_sources_admitted = bool(
                    profile is not None
                    and raw_sources
                    and admitted_sources == raw_sources
                    and cutoff is None
                    and len(verified_mentions) == len(mentions)
                )
                if consolidated_name_profile is not None:
                    mention_count = (
                        (profile.mention_count + consolidated_name_profile.mention_count)
                        if all_sources_admitted else len(verified_mentions)
                    )
                    if all_sources_admitted:
                        min_obs = min(profile.first_seen_at, consolidated_name_profile.first_seen_at)
                        max_obs = max(profile.last_seen_at, consolidated_name_profile.last_seen_at)
                else:
                    mention_count = profile.mention_count if all_sources_admitted else len(verified_mentions)
                    if profile is not None and all_sources_admitted:
                        min_obs = profile.first_seen_at
                        max_obs = profile.last_seen_at

                # Guarantee statistics.award_count == len(won_history) (all _WON_HISTORY_ROLES, cluster/lot deduped)
                # and statistics.buyer_count == procured_history buyer|project_owner cluster count.
                award_count = len(deduped_won_items)
                buyer_count = len(role_clusters.get("buyer", set()) | role_clusters.get("project_owner", set()))

                stats_obj: dict = {
                    "mention_count": int(mention_count),
                    "distinct_notice_count": len(distinct_facts),
                    "award_count": int(award_count),
                    "buyer_count": int(buyer_count),
                    "agency_count": len(role_clusters.get("agency", set())),
                    "candidate_count": len(role_clusters.get("candidate", set())),
                    "supplier_count": len(role_clusters.get("supplier", set())),
                    "total_award_cny": total_award,
                    "solo_award_cny": solo_award_cny,
                    "consortium_award_cny": consortium_award_cny,
                    "consortium_award_pro_rata_cny": consortium_award_pro_rata_cny,
                    "consortium_attribution_mode": "full_contract_value",
                    "total_budget_cny": round(total_budget, 2),
                    "roles_breakdown": {r: len(cids) for r, cids in sorted(role_clusters.items())},
                    "top_regions": [k for k, _ in sorted(reg_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
                    "top_categories": [k for k, _ in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]],
                }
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
        siblings_by_pkey = {}
        if hasattr(org_profiles, "lookup_profiles_with_siblings"):
            candidates, siblings_by_pkey = org_profiles.lookup_profiles_with_siblings(
                query=query_val, name=name_val, uscc=uscc_val, limit=limit, deadline=deadline,
            )
        else:
            candidates = org_profiles.lookup_profiles(
                query=query_val, name=name_val, uscc=uscc_val, limit=limit, deadline=deadline,
            )
        search_terms = [t.strip() for t in (query_val, name_val) if isinstance(t, str) and t.strip()]
        raw_brand_rows = (
            facts.brand_matches_summary(search_terms, limit=5, deadline=deadline)
            if search_terms and hasattr(facts, "brand_matches_summary")
            else []
        )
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
        lookup_exact_lower: set[str] = set()
        lookup_prefixes_list: list[str] = []
        lookup_prefixes_seen: set[str] = set()
        for raw_term in search_terms:
            for exp in [raw_term, *expand_org_aliases(raw_term)]:
                low = strip_cjk_inner_spaces(exp).lower()
                if low:
                    lookup_exact_lower.add(low)
                    if len(low) >= 2 and (not low.isascii() or len(low) > 2) and low not in lookup_prefixes_seen:
                        lookup_prefixes_seen.add(low)
                        lookup_prefixes_list.append(low)
            b_cands: list[str] = []
            for is_med in (True, False):
                bc = classify_brand(raw_term, is_medical=is_med)
                if bc.tier == "A" and bc.canonical and bc.canonical not in b_cands:
                    b_cands.append(bc.canonical)
                for eb in extract_brands_from_text(raw_term, is_medical=is_med):
                    if eb not in b_cands:
                        b_cands.append(eb)
            for cb in b_cands:
                for src_org in (*brand_owner_orgs(cb), cb):
                    for exp in [src_org, *expand_org_aliases(src_org)]:
                        low = strip_cjk_inner_spaces(exp).lower()
                        if low:
                            lookup_exact_lower.add(low)
                            if len(low) >= 2 and (not low.isascii() or len(low) > 2) and low not in lookup_prefixes_seen:
                                lookup_prefixes_seen.add(low)
                                lookup_prefixes_list.append(low)
        lookup_prefixes_lower = tuple(lookup_prefixes_list[:12])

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
        if prepared_candidates and hasattr(facts, "org_award_and_buyer_counts_batch"):
            by_sources: dict[frozenset[str], dict[str, list[str]]] = {}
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
                by_sources.setdefault(frozenset(eff_sources), {})[cid] = oids
            for src_group, id_groups in by_sources.items():
                reconciled_counts.update(
                    facts.org_award_and_buyer_counts_batch(
                        id_groups,
                        allowed_sources=src_group,
                        deadline=deadline,
                    )
                )
        elif prepared_candidates and hasattr(org_profiles, "profiles_mentions_batch"):
            dedup_batch_profiles = list({p.profile_key: p for p in batch_profiles}.values())
            mentions_by_pkey = org_profiles.profiles_mentions_batch(
                dedup_batch_profiles,
                allowed_sources=frozenset(all_admitted_union),
                roles=(*_WON_HISTORY_ROLES, *_PROCURED_HISTORY_ROLES),
                deadline=deadline,
            )
            all_pairs = list(
                dict.fromkeys(
                    (m.fact_id, m.fact_version)
                    for ms in mentions_by_pkey.values()
                    for m in ms
                )
            )
            cand_fact_map = (
                facts.org_mention_facts_batch(
                    all_pairs,
                    allowed_sources=frozenset(all_admitted_union),
                    deadline=deadline,
                )
                if all_pairs
                else {}
            )
            for profile, sib_profile, include_sib, _raw_union, eff_sources, cid in prepared_candidates:
                raw_ms = list(mentions_by_pkey.get(profile.profile_key, ()))
                if include_sib and sib_profile is not None:
                    raw_ms.extend(mentions_by_pkey.get(sib_profile.profile_key, ()))
                verified_ms = [m for m in raw_ms if m.source_id in eff_sources and m.fact_id in cand_fact_map]
                reconciled_aw = len(_build_deduped_won_entries(verified_ms, cand_fact_map))
                reconciled_buy = len({
                    cand_fact_map[m.fact_id].get("cluster_id") or m.fact_id
                    for m in verified_ms
                    if m.role in _PROCURED_HISTORY_ROLES
                })
                reconciled_counts[cid] = (reconciled_aw, reconciled_buy)

        scored_items: list[tuple[tuple[int, int, int, int, float, str], dict]] = []
        for profile, sib_profile, include_sib, raw_union, eff_sources, cid in prepared_candidates:
            if eff_sources == raw_union:
                if include_sib and sib_profile is not None:
                    m_cnt = int(profile.mention_count) + int(sib_profile.mention_count)
                    a_cnt = int(profile.award_count) + int(sib_profile.award_count)
                    b_cnt = int(profile.buyer_count) + int(sib_profile.buyer_count)
                    last_dt = max(profile.last_seen_at, sib_profile.last_seen_at)
                else:
                    m_cnt, a_cnt, b_cnt = int(profile.mention_count), int(profile.award_count), int(profile.buyer_count)
                    last_dt = profile.last_seen_at
            else:
                pm_kwargs = {"allowed_sources": frozenset(eff_sources), "limit": 200, "deadline": deadline}
                if include_sib:
                    pm_kwargs["include_name_only"] = True
                filtered_mentions, _ = org_profiles.profile_mentions(profile, **pm_kwargs)
                if not filtered_mentions:
                    continue
                m_cnt = len(filtered_mentions)
                a_cnt = sum(1 for m in filtered_mentions if m.role == "winner")
                b_cnt = sum(1 for m in filtered_mentions if m.role == "buyer")
                last_dt = max(m.observed_at for m in filtered_mentions)
            if cid in reconciled_counts:
                a_cnt, b_cnt = reconciled_counts[cid]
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
            elif norm_low in lookup_exact_lower:
                rank_tier = 1
            elif any(norm_low.startswith(pref) for pref in lookup_prefixes_lower):
                rank_tier = 2
            else:
                rank_tier = 3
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
                        "latest_at": None,
                        "sample_notice_id": None,
                        "categories": [],
                        "_seen_cats": set(),
                        "_sources": set(),
                    },
                )
                grp["notice_count"] += int(r.get("notice_count") or 0)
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

    result = {
        "/internal/v1/data/get-fact": ("data.get_fact", get_fact),
        "/internal/v1/data/get-facts-batch": ("data.get_facts_batch", get_facts_batch),
        "/internal/v1/data/fact-history": ("data.fact_history", history),
        "/internal/v1/data/query-facts": ("data.query_facts", query_facts),
        "/internal/v1/data/bid-result-units": ("data.bid_result_units", units),
        "/internal/v1/data/fact-units": ("data.fact_units", unified_units),
        "/internal/v1/data/resolve-evidence": ("data.resolve_evidence", resolve),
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
    return result
