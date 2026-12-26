"""公共事实的本地读取绑定。先选取时间口径下的版本，再校验当前来源权利，不回退到有权的旧版本。

权利判定由部署单元注入，回调通过 reqctx.current() 取得调用主体、租户、单元与用途；缺省拒绝。
全部查询在数据库只读事务内运行；不接收 SQL、任意字段路径或任意查询模板。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import re
import threading

from sqlalchemy import text

from miaoqia.kernel import db, reqctx
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.derivation import fingerprint
from miaoqia.sdk.fingerprint import (
    classify_project_scope,
    dice_3gram,
    normalize_buyer_equiv_name,
    normalize_core_title,
)

from ..api import Basis, FactRead, Page
from ..domain.award_item_quotes import normalize_model, normalize_unit
from ..domain.notice_projection import (
    TERMINAL_PROJECT_STAGES,
    _cny_decimal,
    derive_project_effective_amount_cny,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_awarded_item_brands,
    extract_search_metadata_fields,
    has_junk_project_code,
    is_junk_project_code,
    repair_fact_money_fields,
    resolve_cluster_finer_region,
    resolve_effective_published_at,
    sanitize_published_at,
)
from ..domain.program_grouping import ProgramStemPolicy
from ..domain.views import _LIFECYCLE_WATCH_NOTICE_TYPES, _OPPORTUNITY_NOTICE_MAP, bid_result_units, fact_units, lot_opportunity_units
from .facts import fact_version
from .search_enrichments import fetch_notice_search_enrichments, overlay_notice_enrichments
from .source_catalog import load_default_excluded_sources

_PROJECT_LINK_DERIVED_LOCK = threading.Lock()
_PROJECT_LINK_DERIVED_CACHE: dict[tuple, tuple[int, dict]] = {}
_PROJECT_LINK_DERIVED_MAX = 4096


def _project_link_cache_key(project_id: str, content: dict) -> tuple | None:
    if not isinstance(project_id, str) or not project_id or not isinstance(content, dict):
        return None
    ver = content.get("version")
    if type(ver) is not int or ver < 1:
        return None
    refs = content.get("notice_refs")
    if not isinstance(refs, (list, tuple)):
        return None
    pairs: list[tuple[str, int]] = []
    for ref in refs:
        if (
            not isinstance(ref, dict)
            or not isinstance(ref.get("id"), str)
            or type(ref.get("version")) is not int
        ):
            return None
        pairs.append((ref["id"], ref["version"]))
    return (project_id, ver, tuple(sorted(pairs)))


def _get_cached_project_link_derived(key: tuple | None) -> tuple[int, dict] | None:
    if key is None:
        return None
    with _PROJECT_LINK_DERIVED_LOCK:
        hit = _PROJECT_LINK_DERIVED_CACHE.get(key)
        if hit is None:
            return None
        return hit[0], dict(hit[1])


def _put_cached_project_link_derived(key: tuple | None, cnt: int, extra: dict) -> None:
    if key is None:
        return
    with _PROJECT_LINK_DERIVED_LOCK:
        if key not in _PROJECT_LINK_DERIVED_CACHE and len(_PROJECT_LINK_DERIVED_CACHE) >= _PROJECT_LINK_DERIVED_MAX:
            drop = max(1, len(_PROJECT_LINK_DERIVED_CACHE) // 2)
            for old_key in list(_PROJECT_LINK_DERIVED_CACHE.keys())[:drop]:
                _PROJECT_LINK_DERIVED_CACHE.pop(old_key, None)
        _PROJECT_LINK_DERIVED_CACHE[key] = (cnt, dict(extra))

_STRICT_EV_ID_RE = re.compile(r"^ev_[0-9A-HJKMNP-TV-Z]{26}$")


def _record_org_uscc_ev(org: object, dst: dict[str, str]) -> None:
    if not isinstance(org, dict):
        return
    uscc = org.get("uscc")
    if not isinstance(uscc, str) or not uscc.strip():
        return
    uscc_clean = uscc.strip().upper()
    u_prov = org.get("uscc_prov")
    ev = u_prov.get("evidence_ref") if isinstance(u_prov, dict) else None
    if not (isinstance(ev, str) and _STRICT_EV_ID_RE.fullmatch(ev)):
        prov = org.get("prov")
        ev = prov.get("evidence_ref") if isinstance(prov, dict) else None
    if isinstance(ev, str) and _STRICT_EV_ID_RE.fullmatch(ev):
        dst.setdefault(uscc_clean, ev)


def _collect_uscc_evidence_refs(fact: object) -> dict[str, str]:
    """Collect grounded {USCC: ev_*} mappings across notice org roles and lot bid_results."""
    refs: dict[str, str] = {}
    if not isinstance(fact, dict):
        return refs
    for top_org_key in ("buyer", "agency", "project_owner", "single_source_supplier"):
        _record_org_uscc_ev(fact.get(top_org_key), refs)
    if isinstance(fact.get("contract"), dict):
        _record_org_uscc_ev(fact["contract"].get("supplier"), refs)
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            _record_org_uscc_ev(br.get("bidder"), refs)
            for cm in br.get("consortium_members") or ():
                _record_org_uscc_ev(cm, refs)
    return refs


def _prov_ev_ref(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return None
    prov = obj.get("prov")
    if not isinstance(prov, dict):
        return None
    ev = prov.get("evidence_ref")
    if isinstance(ev, str) and _STRICT_EV_ID_RE.fullmatch(ev):
        return ev
    return None


def _item_matches_brand(item: dict, brand: str, *, is_medical: bool) -> bool:
    for key in ("brand", "brand_required", "model", "model_required", "name"):
        val_obj = item.get(key)
        raw = val_obj.get("value") if isinstance(val_obj, dict) else None
        if isinstance(raw, str) and raw.strip():
            if brand.lower() in raw.lower():
                return True
            if _canon.classify_brand(raw, is_medical=is_medical).canonical == brand:
                return True
            if brand in _canon.extract_brands_from_text(raw, is_medical=is_medical, strong_only=False):
                return True
    mfr = item.get("manufacturer")
    if isinstance(mfr, dict) and isinstance(mfr.get("name_raw"), str):
        raw_m = mfr["name_raw"]
        if brand.lower() in raw_m.lower() or brand in _canon.extract_brands_from_text(raw_m, is_medical=is_medical, strong_only=False):
            return True
    return False


def _extract_brand_sample_evidence_ref(fact: dict, brand: str) -> str | None:
    if not isinstance(fact, dict):
        return None
    is_med = any(
        isinstance(sc, dict)
        and isinstance(sc.get("category"), dict)
        and sc["category"].get("code") in ("medical_equipment", "medical_consumables")
        for sc in (fact.get("subject_categories") or ())
    )
    lots = fact.get("lots") if isinstance(fact.get("lots"), list) else []
    candidate_items: list[dict] = []
    for lot in lots:
        if not isinstance(lot, dict):
            continue
        for key in ("bid_results", "winners"):
            for br in lot.get(key) or ():
                if isinstance(br, dict):
                    for ai in br.get("awarded_items") or ():
                        if isinstance(ai, dict):
                            candidate_items.append(ai)
        for it in lot.get("items") or ():
            if isinstance(it, dict):
                candidate_items.append(it)
    ctr = fact.get("contract")
    if isinstance(ctr, dict):
        for ci in ctr.get("items") or ():
            if isinstance(ci, dict):
                candidate_items.append(ci)

    for it in candidate_items:
        if not _item_matches_brand(it, brand, is_medical=is_med):
            continue
        for k in ("brand", "brand_required", "manufacturer", "model", "model_required", "name"):
            if ev := _prov_ev_ref(it.get(k)):
                return ev

    for k in ("title", "buyer"):
        if ev := _prov_ev_ref(fact.get(k)):
            return ev
    if isinstance(ctr, dict):
        if ev := _prov_ev_ref(ctr.get("supplier")):
            return ev
    for lot in lots:
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if isinstance(br, dict):
                if ev := _prov_ev_ref(br.get("bidder")):
                    return ev
    return None


def _collect_bid_results_meta(
    raw_lots: object,
    *,
    is_medical: bool = False,
    include_rich: bool = True,
    uscc_ev_refs: dict[str, str] | None = None,
) -> tuple[dict[str, dict], int]:
    """Parse lot bid_results into normalized metadata for award attribution and win counting."""
    br_meta: dict[str, dict] = {}
    notice_winner_count = 0
    if not isinstance(raw_lots, list):
        return br_meta, notice_winner_count
    for l_idx, lot in enumerate(raw_lots):
        if not isinstance(lot, dict):
            continue
        brs = lot.get("bid_results")
        if not isinstance(brs, list):
            continue
        lot_win_entries: list[tuple[int, dict, float | None]] = []
        for b_idx, br in enumerate(brs):
            if not isinstance(br, dict):
                continue
            b_stage = br.get("stage")
            b_is_win = br.get("is_winner")
            b_rk = br.get("result_kind")
            b_pk = br.get("price_kind")
            price_cny: float | None = None
            if b_pk in (None, "", "total"):
                dec_p = _cny_decimal(br.get("price"))
                if dec_p is not None:
                    price_cny = float(dec_p)
            entry_meta: dict = {
                "stage": b_stage,
                "is_winner": b_is_win,
                "result_kind": b_rk,
                "price_cny": price_cny,
            }
            if include_rich:
                if uscc_ev_refs is not None:
                    _record_org_uscc_ev(br.get("bidder"), uscc_ev_refs)
                    if isinstance(br.get("consortium_members"), list):
                        for cm in br["consortium_members"]:
                            _record_org_uscc_ev(cm, uscc_ev_refs)
                lead_raw = ((br.get("bidder") or {}).get("name_raw") or "").strip() if isinstance(br.get("bidder"), dict) else ""
                raw_parts = _canon.split_consortium_orgs(lead_raw) if lead_raw else []
                raw_cm = br.get("consortium_members")
                if isinstance(raw_cm, list):
                    for cm in raw_cm:
                        if isinstance(cm, dict) and isinstance(cm.get("name_raw"), str) and cm["name_raw"].strip():
                            raw_parts.extend(_canon.split_consortium_orgs(cm["name_raw"].strip()))
                cleaned_members: list[str] = []
                seen_cm: set[str] = set()
                for mp in raw_parts:
                    cmp = _canon.clean_org_name(mp) or mp.strip()
                    if cmp and cmp not in seen_cm:
                        seen_cm.add(cmp)
                        cleaned_members.append(cmp)
                is_consortium = bool(raw_cm) or (
                    len(cleaned_members) > 1
                    and (b_stage == "candidate" or _canon.has_explicit_consortium_cue(lead_raw))
                )
                entry_meta["is_consortium"] = is_consortium
                if is_consortium:
                    entry_meta["consortium_member_count"] = max(len(cleaned_members), 2)
                br_brands = extract_awarded_item_brands(br.get("awarded_items"), is_medical=is_medical)
                if br_brands:
                    entry_meta["brands"] = br_brands
            br_meta[f"{l_idx}:{b_idx}"] = entry_meta
            if b_stage == "award" and b_rk != "framework_shortlist" and b_is_win is not False:
                lot_win_entries.append((b_idx, entry_meta, price_cny))
        lot_win_cnt = len(lot_win_entries)
        notice_winner_count += lot_win_cnt
        lot_aw_dec = _cny_decimal(lot.get("award_amount"), allow_multi_lot=True)
        lot_aw_val = float(lot_aw_dec) if lot_aw_dec is not None else None
        if lot_aw_val is None and lot_win_entries and all(p is not None for _, _, p in lot_win_entries):
            lot_aw_val = sum(p for _, _, p in lot_win_entries if p is not None)
        for _, entry_meta, _ in lot_win_entries:
            entry_meta["lot_winner_count"] = lot_win_cnt
            if lot_aw_val is not None:
                entry_meta["lot_award_cny"] = lot_aw_val
    return br_meta, notice_winner_count


def _extract_contract_amount_cny(contract_obj: object, raw_award_amount: object) -> float | None:
    if not isinstance(contract_obj, dict):
        return None
    ctr_ak = contract_obj.get("amount_kind")
    ctr_dec = None if ctr_ak in ("ceiling", "estimated") else _cny_decimal(contract_obj.get("amount"))
    if ctr_dec is None:
        ctr_dec = _cny_decimal(raw_award_amount, allow_multi_lot=True)
    return float(ctr_dec) if ctr_dec is not None else None


def _attach_cluster_row_meta(item: dict, row) -> None:
    if isinstance(row.get("cluster_id"), str) and row["cluster_id"]:
        item["cluster_id"] = row["cluster_id"]
    if row.get("source_tier") is not None:
        item["source_tier"] = int(row["source_tier"])
    if row.get("is_content_dup") is not None:
        item["is_content_dup"] = bool(row["is_content_dup"])
    if row.get("completeness_score") is not None:
        item["completeness_score"] = int(row["completeness_score"])


def _build_full_org_mention_item(row, *, recorded_cutoff: datetime | None) -> dict | None:
    fact = row["content"]
    if not isinstance(fact, dict):
        return None
    fid = row["fact_id"]
    extracted = extract_search_metadata_fields(fact)
    title_obj = fact.get("title")
    title = title_obj.get("value", "").strip() if isinstance(title_obj, dict) and isinstance(title_obj.get("value"), str) else ""
    if not title:
        title = fid

    obs_raw = fact.get("observed_at")
    obs_dt = None
    if isinstance(obs_raw, str) and obs_raw.strip():
        try:
            obs_dt = datetime.fromisoformat(obs_raw.strip().replace("Z", "+00:00"))
        except ValueError:
            obs_dt = None
    body_pub_raw = (fact.get("published_at") or {}).get("value") if isinstance(fact.get("published_at"), dict) else None
    body_pub_dt = None
    if isinstance(body_pub_raw, str) and body_pub_raw.strip():
        try:
            body_pub_dt = datetime.fromisoformat(body_pub_raw.strip().replace("Z", "+00:00"))
        except ValueError:
            body_pub_dt = None
    if body_pub_dt is not None and body_pub_dt.tzinfo is None:
        body_pub_dt = body_pub_dt.replace(tzinfo=timezone.utc)
    if obs_dt is not None and obs_dt.tzinfo is None:
        obs_dt = obs_dt.replace(tzinfo=timezone.utc)

    cn_pub = row["cur_published_at"]
    cn_src = row["cur_pub_src"]
    if recorded_cutoff is None and isinstance(cn_pub, datetime) and isinstance(cn_src, str) and cn_src:
        eff_pub_dt = cn_pub
    else:
        eff_pub_dt, _, _ = resolve_effective_published_at(
            sanitize_published_at(body_pub_dt, obs_dt), None, row["cur_first_obs"], obs_dt,
        )

    item: dict = {
        "notice_id": fid,
        "notice_version": int(row["fact_version"]),
        "source_id": row["source_id"],
        "title": title,
        "notice_type": str(fact.get("notice_type") or "tender"),
        "recorded_at": row["recorded_at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if eff_pub_dt is not None:
        item["published_at"] = eff_pub_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    proj_id = row["project_id"]
    if recorded_cutoff is None and isinstance(proj_id, str) and proj_id.startswith("pp_"):
        item["procurement_project_id"] = proj_id
    if reg := effective_region_code(fact):
        item["region"] = reg
    for money_key in ("budget_cny", "award_amount_cny", "effective_amount_cny"):
        if money_key in extracted and extracted[money_key] is not None:
            item[money_key] = float(extracted[money_key])
    if cats := extracted.get("categories"):
        item["categories"] = list(cats)
    if brands := extracted.get("brands"):
        item["brands"] = list(brands)
    _attach_cluster_row_meta(item, row)

    uscc_ev_refs: dict[str, str] = {}
    for top_org_key in ("buyer", "agency", "project_owner", "single_source_supplier"):
        _record_org_uscc_ev(fact.get(top_org_key), uscc_ev_refs)
    if isinstance(fact.get("contract"), dict):
        _record_org_uscc_ev(fact["contract"].get("supplier"), uscc_ev_refs)
    is_medical = any(c in ("medical_equipment", "medical_consumables") for c in (extracted.get("categories") or ()))
    br_meta, notice_winner_count = _collect_bid_results_meta(
        fact.get("lots"), is_medical=is_medical, include_rich=True, uscc_ev_refs=uscc_ev_refs,
    )
    if br_meta:
        item["_bid_results_meta"] = br_meta
        item["_notice_winner_count"] = notice_winner_count
    if item["notice_type"] == "contract":
        ctr_amt = _extract_contract_amount_cny(fact.get("contract"), fact.get("award_amount"))
        if ctr_amt is not None:
            item["_contract_amount_cny"] = ctr_amt
    buyer_obj = fact.get("buyer") if isinstance(fact.get("buyer"), dict) else {}
    item["_buyer_norm"] = normalize_buyer_equiv_name(buyer_obj.get("name_raw"))
    item["_core_title"] = normalize_core_title(item["title"])
    if uscc_ev_refs:
        item["_uscc_evidence_refs"] = uscc_ev_refs
    return item


def _first_valid_ev_ref(node: object) -> str | None:
    if isinstance(node, dict):
        if ev := _prov_ev_ref(node):
            return ev
        for val in node.values():
            if found := _first_valid_ev_ref(val):
                return found
    elif isinstance(node, list):
        for item in node:
            if found := _first_valid_ev_ref(item):
                return found
    elif isinstance(node, str) and _STRICT_EV_ID_RE.fullmatch(node):
        return node
    return None


def _isoformat_utc(val: object) -> str | None:
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return None


class Queries:
    def __init__(self, database: db.Database, allowed: Callable[[tuple[str, ...], str], bool] | None = None, *, authorize=None, provenance=None):
        if allowed is not None and authorize is not None:
            raise ValueError("choose one authorization mode")
        self.authorize, self.provenance = authorize, provenance
        self.database = database
        self.allowed = allowed
        self._collect_requirements = None

    def _detect_read_tables(self, conn) -> tuple[bool, bool]:
        return True, True

    def _detect_opt_tables(self, conn) -> tuple[bool, bool, bool, bool]:
        return True, True, True, True

    def _require_access(self):
        context = reqctx.current()
        context.validate()
        if not context.purpose or (self.allowed is None and self.authorize is None and self._collect_requirements is None):
            raise PermissionError("未装配来源权利判定或缺少用途")
        return context

    def requirements(self, fact_id, version, *, deadline=None):
        """Return the owner-verified immutable closure for one fixed version."""
        from . import requirements
        from miaoqia.evidence.api import Unbound
        if type(version) is not int or version < 1:
            raise ValueError("fixed positive version required")
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            fact = fact_version(conn, fact_id, version)
            if fact is None:
                raise Unbound("fact unavailable")
            return requirements.read(conn, fact).with_dependency("fact", fact["id"]+":"+str(fact["version"]), fingerprint(fact))

    def _allowed(self, conn, fact, *, deadline=None):
        context = self._require_access()
        if self._collect_requirements is not None:
            from miaoqia.evidence.api import Unbound
            from . import requirements

            closure = requirements.read(conn, fact)
            if not (closure.sources or closure.references):
                raise Unbound("fact closure has no source proof")
            self._collect_requirements(closure)
            return True
        if self.authorize is not None:
            from miaoqia.evidence.api import Unbound
            if self.provenance is None:
                return False
            try:
                from . import requirements
                groups = self.provenance.resolve(requirements.read(conn, fact), deadline=deadline)
            except Unbound:
                return False
            return self.authorize(groups, context.purpose) is True
        return self.allowed(tuple(fact["rights_tags"]), context.purpose) is True

    @staticmethod
    def _limit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1–100 之间")

    def _select_fact(self, conn, fact_id, basis, version, *, deadline=None):
        if version is not None and (type(version) is not int or version < 1):
            raise ValueError("version 必须为正整数")
        if version is not None or basis.view == "current":
            fact = fact_version(conn, fact_id, version)
        else:
            fact = conn.execute(text("SELECT content FROM dom_fact_versions WHERE fact_id=:f AND recorded_at<=:r ORDER BY version DESC LIMIT 1"),
                                {"f": fact_id, "r": basis.recorded_cutoff}).scalar_one_or_none()
        if fact is not None and basis.view == "known_at":
            if datetime.fromisoformat(fact["recorded_at"].replace("Z", "+00:00")) > basis.recorded_cutoff:
                return None
        if fact is None or not self._allowed(conn, fact, deadline=deadline):
            return None
        if basis.view == "current" and version is None:
            is_ret = conn.execute(
                text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :f AND fact_version >= :v"),
                {"f": fact["id"], "v": int(fact["version"])},
            ).first()
            if is_ret is not None:
                return None
            if str(fact.get("id") or "").startswith("ntc_"):
                enrich = fetch_notice_search_enrichments(conn, [fact["id"]]).get(fact["id"])
                fact = overlay_notice_enrichments(fact, enrich)
        return fact

    def get_fact(self, fact_id: str, basis: Basis, *, version: int | None = None, deadline=None) -> FactRead | None:
        self._require_access()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            fact = self._select_fact(conn, fact_id, basis, version, deadline=deadline)
            return FactRead(basis, repair_fact_money_fields(fact)) if fact is not None else None

    def related_project_candidates(
        self,
        project_fact: dict,
        basis: Basis,
        *,
        limit: int = 20,
        deadline=None,
    ) -> list[tuple[dict, str, list[dict]]]:
        """Resolve cross-scope sibling and same-approval procurement project candidates with durable closures."""
        from miaoqia.evidence.api.provenance import ProvenanceIntegrityError, Unbound
        from . import requirements

        context = reqctx.current()
        context.validate()
        if not context.purpose or self.provenance is None:
            raise ProvenanceIntegrityError("unbound source requirements reader")
        if not isinstance(project_fact, dict) or not str(project_fact.get("id") or "").startswith("pp_"):
            return []

        pid = project_fact["id"]
        pver = int(project_fact.get("version") or 1)
        cutoff = basis.recorded_cutoff if basis.view == "known_at" else None
        target_buyer = normalize_buyer_equiv_name(((project_fact.get("buyer") or {}).get("name_raw")) if isinstance(project_fact.get("buyer"), dict) else None)
        target_reg = effective_region_code(project_fact)
        target_prov = target_reg[:2] if target_reg and len(target_reg) >= 2 and target_reg != "000000" else ""
        approval_code = ((project_fact.get("approval_code") or {}).get("value") or "").strip() if isinstance(project_fact.get("approval_code"), dict) else ""

        candidates: dict[str, tuple[str, str]] = {}  # cand_pid -> (relation_type, scope)
        loaded: list[tuple[dict, str, str, object]] = []

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            has_cur, has_clusters, _, has_req = self._detect_opt_tables(conn)
            if not has_req:
                return []
            member_ids = list(
                conn.execute(
                    text("SELECT notice_id FROM dom_project_dependencies WHERE project_id = :pid AND project_version = :ver"),
                    {"pid": pid, "ver": pver},
                ).scalars().all()
            )
            if not member_ids:
                member_ids = [
                    r["id"]
                    for r in (project_fact.get("notice_refs") or ())
                    if isinstance(r, dict) and isinstance(r.get("id"), str)
                ] or list(project_fact.get("notice_ids") or ())

            if member_ids:
                cur_join = "LEFT JOIN dom_proc_notices_current cur2 ON cur2.fact_id = k2.fact_id" if has_cur else ""
                proj_expr = "COALESCE(k2.project_id, cur2.project_id)" if has_cur else "k2.project_id"
                ck_rows = conn.execute(
                    text(f"""
                        WITH seed AS (
                            SELECT fact_id, scope, code_high_entropy, code_norm, code_base_norm,
                                   buyer_equiv_key, buyer_name_norm, core_title_norm, title_stem_len, subproject_token
                            FROM dom_notice_canonical_keys
                            WHERE fact_id = ANY(:mids)
                        ),
                        raw_matches AS (
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.code_high_entropy AND k2.code_high_entropy
                             AND s.code_norm IS NOT NULL AND k2.code_norm = s.code_norm
                             AND k2.scope <> s.scope AND k2.fact_id <> s.fact_id
                            UNION ALL
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.code_high_entropy AND k2.code_high_entropy
                             AND s.code_base_norm IS NOT NULL AND length(s.code_base_norm) >= 8
                             AND k2.code_base_norm = s.code_base_norm
                             AND k2.fact_id <> s.fact_id
                             AND (s.scope <> k2.scope OR s.subproject_token IS DISTINCT FROM k2.subproject_token)
                            UNION ALL
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.buyer_equiv_key IS NOT NULL AND k2.buyer_equiv_key = s.buyer_equiv_key
                             AND s.code_norm IS NOT NULL AND k2.code_norm = s.code_norm
                             AND k2.scope <> s.scope AND k2.fact_id <> s.fact_id
                            UNION ALL
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.buyer_name_norm IS NOT NULL AND k2.buyer_name_norm = s.buyer_name_norm
                             AND s.code_norm IS NOT NULL AND k2.code_norm = s.code_norm
                             AND k2.scope <> s.scope AND k2.fact_id <> s.fact_id
                            UNION ALL
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.buyer_equiv_key IS NOT NULL AND k2.buyer_equiv_key = s.buyer_equiv_key
                             AND s.title_stem_len >= 10 AND k2.title_stem_len >= 10
                             AND s.core_title_norm IS NOT NULL AND k2.core_title_norm = s.core_title_norm
                             AND k2.fact_id <> s.fact_id
                             AND (s.scope <> k2.scope OR s.subproject_token IS DISTINCT FROM k2.subproject_token)
                            UNION ALL
                            SELECT k2.fact_id, k2.project_id, s.scope AS src_scope, k2.scope AS cand_scope
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON s.buyer_name_norm IS NOT NULL AND k2.buyer_name_norm = s.buyer_name_norm
                             AND s.title_stem_len >= 10 AND k2.title_stem_len >= 10
                             AND s.core_title_norm IS NOT NULL AND k2.core_title_norm = s.core_title_norm
                             AND k2.fact_id <> s.fact_id
                             AND (s.scope <> k2.scope OR s.subproject_token IS DISTINCT FROM k2.subproject_token)
                        )
                        SELECT DISTINCT
                            {proj_expr} AS cand_pid,
                            k2.src_scope,
                            k2.cand_scope
                        FROM raw_matches k2
                        {cur_join}
                        WHERE {proj_expr} IS NOT NULL
                          AND {proj_expr} <> :pid
                        LIMIT 64
                    """),
                    {"mids": member_ids, "pid": pid},
                ).mappings().all()
                for row in ck_rows:
                    cpid = row["cand_pid"]
                    if not isinstance(cpid, str) or not cpid.startswith("pp_"):
                        continue
                    s_scope = row["src_scope"] or "main"
                    c_scope = row["cand_scope"] or "main"
                    if s_scope == c_scope:
                        rel = "sibling_scope"
                    elif s_scope != "main" and c_scope == "main":
                        rel = "parent_main"
                    elif s_scope == "main" and c_scope != "main":
                        rel = "child_ancillary"
                    else:
                        rel = "sibling_scope"
                    candidates.setdefault(cpid, (rel, c_scope))

                if has_clusters:
                    cluster_rows = conn.execute(
                        text(f"""
                            SELECT DISTINCT
                                {proj_expr} AS cand_pid,
                                k2.scope AS cand_scope
                            FROM dom_project_cluster_members m1
                            JOIN dom_project_cluster_members m2
                              ON m2.cluster_id = m1.cluster_id
                             AND m2.fact_id <> m1.fact_id
                            JOIN dom_notice_canonical_keys k2
                              ON k2.fact_id = m2.fact_id
                            {cur_join}
                            WHERE m1.fact_id = ANY(:mids)
                              AND {proj_expr} IS NOT NULL
                              AND {proj_expr} <> :pid
                            LIMIT 64
                        """),
                        {"mids": member_ids, "pid": pid},
                    ).mappings().all()
                    for row in cluster_rows:
                        cpid = row["cand_pid"]
                        if isinstance(cpid, str) and cpid.startswith("pp_"):
                            candidates.setdefault(cpid, ("same_cluster", row["cand_scope"] or "main"))

                # Same-program stem & cross-scope stem matching within same buyer (equiv_key or buyer_name_norm), compatible province, and +-365d window
                stem_rows = conn.execute(
                    text(f"""
                        WITH seed AS (
                            SELECT fact_id, scope, buyer_equiv_key, buyer_name_norm, province_prefix,
                                   core_title_norm, effective_pub_at
                            FROM dom_notice_canonical_keys
                            WHERE fact_id = ANY(:mids)
                              AND core_title_norm IS NOT NULL
                        ),
                        stem_cands AS (
                            SELECT
                                k2.fact_id,
                                k2.project_id,
                                s.scope AS src_scope,
                                k2.scope AS cand_scope,
                                s.core_title_norm AS src_title,
                                k2.core_title_norm AS cand_title,
                                k2.effective_pub_at
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON k2.fact_id <> s.fact_id
                             AND s.buyer_equiv_key IS NOT NULL
                             AND k2.buyer_equiv_key = s.buyer_equiv_key
                             AND (s.province_prefix = '' OR k2.province_prefix = '' OR s.province_prefix = k2.province_prefix)
                             AND k2.core_title_norm IS NOT NULL
                             AND k2.effective_pub_at BETWEEN s.effective_pub_at - interval '365 days'
                                                         AND s.effective_pub_at + interval '365 days'
                            UNION ALL
                            SELECT
                                k2.fact_id,
                                k2.project_id,
                                s.scope AS src_scope,
                                k2.scope AS cand_scope,
                                s.core_title_norm AS src_title,
                                k2.core_title_norm AS cand_title,
                                k2.effective_pub_at
                            FROM seed s
                            JOIN dom_notice_canonical_keys k2
                              ON k2.fact_id <> s.fact_id
                             AND s.buyer_name_norm IS NOT NULL
                             AND k2.buyer_name_norm = s.buyer_name_norm
                             AND (s.province_prefix = '' OR k2.province_prefix = '' OR s.province_prefix = k2.province_prefix)
                             AND k2.core_title_norm IS NOT NULL
                             AND k2.effective_pub_at BETWEEN s.effective_pub_at - interval '365 days'
                                                         AND s.effective_pub_at + interval '365 days'
                        )
                        SELECT
                            {proj_expr} AS cand_pid,
                            k2.src_scope,
                            k2.cand_scope,
                            k2.src_title,
                            k2.cand_title
                        FROM stem_cands k2
                        {cur_join}
                        WHERE {proj_expr} IS NOT NULL
                          AND {proj_expr} <> :pid
                        ORDER BY k2.effective_pub_at DESC
                        LIMIT 256
                    """),
                    {"mids": member_ids, "pid": pid},
                ).mappings().all()
                for row in stem_rows:
                    cpid = row["cand_pid"]
                    if not isinstance(cpid, str) or not cpid.startswith("pp_") or cpid in candidates:
                        continue
                    s_scope = row["src_scope"] or "main"
                    c_scope = row["cand_scope"] or "main"
                    if ProgramStemPolicy.matches_same_program(
                        row["src_title"],
                        row["cand_title"],
                        src_scope=s_scope,
                        cand_scope=c_scope,
                    ):
                        rel = ProgramStemPolicy.classify_relation(s_scope, c_scope)
                        candidates.setdefault(cpid, (rel, c_scope))

            if len(approval_code) >= 10:
                if cutoff is None:
                    ac_sql = """
                        SELECT pac.project_id AS cand_pid, v.content AS content
                        FROM public.dom_project_approval_codes pac
                        JOIN dom_facts df ON df.id = pac.project_id
                        JOIN dom_fact_versions v ON v.fact_id = df.id AND v.version = df.current_version
                        WHERE pac.approval_code = :ac
                          AND pac.project_id <> :pid
                          AND NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          )
                        LIMIT 24
                    """
                else:
                    ac_sql = """
                        SELECT pac.project_id AS cand_pid, selected.content AS content
                        FROM public.dom_project_approval_codes pac
                        JOIN LATERAL (
                            SELECT v.content
                            FROM dom_fact_versions v
                            WHERE v.fact_id = pac.project_id
                              AND v.recorded_at <= :cutoff
                            ORDER BY v.version DESC
                            LIMIT 1
                        ) selected ON true
                        WHERE pac.approval_code = :ac
                          AND pac.project_id <> :pid
                        LIMIT 24
                    """
                ac_rows = conn.execute(text(ac_sql), {"pid": pid, "ac": approval_code, "cutoff": cutoff}).mappings().all()
                for row in ac_rows:
                    cpid = row["cand_pid"]
                    cobj = row["content"]
                    if cpid in candidates or not isinstance(cobj, dict):
                        continue
                    cbuyer = normalize_buyer_equiv_name(((cobj.get("buyer") or {}).get("name_raw")) if isinstance(cobj.get("buyer"), dict) else None)
                    creg = effective_region_code(cobj)
                    cprov = creg[:2] if creg and len(creg) >= 2 and creg != "000000" else ""
                    if (target_buyer and cbuyer and target_buyer == cbuyer) or (target_prov and cprov and target_prov == cprov):
                        cscope = classify_project_scope(((cobj.get("title") or {}).get("value") or ""))
                        candidates[cpid] = ("same_approval_code", cscope)

            if not candidates:
                return []

            cand_ids = list(candidates)[:limit]
            fact_rows = conn.execute(
                text("""
                    SELECT df.id AS cand_pid, selected.content AS content
                    FROM dom_facts df
                    JOIN LATERAL (
                        SELECT v.content
                        FROM dom_fact_versions v
                        WHERE v.fact_id = df.id
                          AND (CAST(:cutoff AS timestamptz) IS NULL OR v.recorded_at <= :cutoff)
                        ORDER BY v.version DESC
                        LIMIT 1
                    ) selected ON true
                    WHERE df.id = ANY(:cids)
                      AND df.info_domain = 'INF-PROC'
                      AND df.object_type = 'tendering.procurement_project'
                      AND (CAST(:cutoff AS timestamptz) IS NOT NULL OR NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                      ))
                """),
                {"cids": cand_ids, "cutoff": cutoff},
            ).mappings().all()
            eligible_cfacts: list[tuple[str, dict]] = []
            for row in fact_rows:
                cpid = row["cand_pid"]
                cfact = row["content"]
                if not isinstance(cfact, dict) or cfact.get("classification") != "public":
                    continue
                if cutoff is not None:
                    rec_str = cfact.get("recorded_at")
                    if not isinstance(rec_str, str) or datetime.fromisoformat(rec_str.replace("Z", "+00:00")) > cutoff:
                        continue
                eligible_cfacts.append((cpid, cfact))
            closures_by_key = requirements.read_batch(
                conn, [cf for _, cf in eligible_cfacts],
            )
            for cpid, cfact in eligible_cfacts:
                c_res = closures_by_key.get((cfact["id"], int(cfact["version"])))
                if isinstance(c_res, Unbound) or c_res is None:
                    continue
                if isinstance(c_res, Exception):
                    raise c_res
                closure = c_res
                if not (closure.sources or closure.references):
                    continue
                rel_type, c_scope = candidates[cpid]
                if not c_scope:
                    c_scope = classify_project_scope(((cfact.get("title") or {}).get("value") or ""))
                loaded.append((cfact, rel_type, c_scope, closure))

        out: list[tuple[dict, str, list[dict]]] = []
        for cfact, rel_type, c_scope, closure in loaded:
            try:
                groups = self.provenance.resolve(closure, deadline=deadline)
            except (Unbound, ProvenanceIntegrityError):
                continue
            if not groups:
                continue
            out.append(({**cfact, "_scope": c_scope}, rel_type, [g.dto() for g in groups]))
        return out

    def _page(self, conn, statement, params, basis, limit, *, history=False, deadline=None):
        permitted = []
        # 单条 SELECT 的一致快照；流式扫描先按权利过滤，再按可见结果分页，游标不暴露被过滤的对象标识。
        result = conn.execution_options(stream_results=True).execute(text(statement), params)
        try:
            while len(permitted) <= limit:
                rows = result.fetchmany(100)
                for row in rows:
                    if self._allowed(conn, row[0], deadline=deadline):
                        permitted.append(row)
                        if len(permitted) > limit:
                            break
                if len(rows) < 100:
                    break
        finally:
            result.close()
        selected = permitted[:limit]
        items = tuple({"fact": r[0], "changed_fields": r[1]} if history else r[0] for r in selected)
        cursor = str(selected[-1][0]["version" if history else "id"]) if len(permitted) > limit else None
        return Page(basis, items, cursor)

    def get_fact_history(self, fact_id: str, basis: Basis, *, after: int = 0, limit: int = 50, deadline=None) -> Page:
        self._require_access()
        self._limit(limit)
        if type(after) is not int or after < 0:
            raise ValueError("历史游标必须为非负版本号")
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return self._page(conn, """SELECT content, changed_fields FROM dom_fact_versions
                                      WHERE fact_id = :f AND version > :a
                                        AND (CAST(:r AS timestamptz) IS NULL OR recorded_at <= :r)
                                      ORDER BY version""",
                              {"f": fact_id, "a": after, "r": basis.recorded_cutoff}, basis, limit, history=True, deadline=deadline)

    def query_facts(self, info_domain: str, object_type: str, basis: Basis, *, after: str = "", limit: int = 50, deadline=None) -> Page:
        self._require_access()
        self._limit(limit)
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return self._page(conn, """SELECT selected.content FROM dom_facts f
                                      JOIN LATERAL (
                                          SELECT content FROM dom_fact_versions v WHERE v.fact_id = f.id
                                            AND (CAST(:r AS timestamptz) IS NULL OR v.recorded_at <= :r)
                                          ORDER BY v.version DESC LIMIT 1
                                      ) selected ON true
                                      WHERE f.info_domain = :d AND f.object_type = :t AND f.id > :a
                                        AND (
                                            CAST(:r AS timestamptz) IS NOT NULL
                                            OR NOT EXISTS (
                                                SELECT 1 FROM dom_fact_retractions fr
                                                WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                                            )
                                        )
                                      ORDER BY f.id""",
                              {"d": info_domain, "t": object_type, "a": after, "r": basis.recorded_cutoff}, basis, limit, deadline=deadline)

    def _topic_context(self, conn, fact, basis, *, deadline=None):
        if not fact.get("subject_categories"):
            return None
        link = conn.execute(text("SELECT * FROM dom_notice_links WHERE notice_id=:n AND notice_version=:v"),
                            {"n": fact["id"], "v": fact["version"]}).mappings().one_or_none()
        if not link or link["status"] != "confirmed" or not link["project_id"]:
            return None
        project = self._select_fact(conn, link["project_id"], basis, link["reason"].get("project_version"), deadline=deadline) if link["reason"].get("project_version") else None
        if not project:
            return None
        deps = conn.execute(text("SELECT notice_id,notice_version FROM dom_project_dependencies WHERE project_id=:p AND project_version=:v"),
                            {"p": project["id"], "v": project["version"]}).all()
        if ({(d[0], d[1]) for d in deps} != {(d["id"], d["version"]) for d in project.get("notice_refs", [])}
                or (fact["id"], fact["version"]) not in deps):
            return None
        if any(self._select_fact(conn, d[0], basis, d[1], deadline=deadline) is None for d in deps):
            return None
        receipts = conn.execute(text("""SELECT * FROM dom_enrichment_receipts WHERE notice_id=:n AND output_version<=:v
            AND recipe='proc.building-topic@0.1.0' AND (CAST(:r AS timestamptz) IS NULL OR recorded_at<=:r)
            ORDER BY output_version DESC, recorded_at DESC"""),
            {"n": fact["id"], "v": fact["version"], "r": basis.recorded_cutoff}).mappings().all()
        for receipt in receipts:
            source = self._select_fact(conn, fact["id"], basis, receipt["source_base_version"], deadline=deadline)
            output_fact = self._select_fact(conn, fact["id"], basis, receipt["output_version"], deadline=deadline)
            outputs = receipt["outputs"]
            if not source or not output_fact or len(outputs) != 1:
                continue
            output = outputs[0]
            guard = output.get("scope_check", {})
            if (set(output) != {"path", "value", "evidence_ref", "scope_check", "diagnostics"}
                    or output["path"] != "/subject_categories" or not output["value"]
                    or output["value"] != fact["subject_categories"] or output["value"] != output_fact.get("subject_categories")
                    or source["revision_ref"] != fact["revision_ref"] or source["snapshot_ref"] != fact["snapshot_ref"]
                    or fingerprint(source) != receipt["source_hash"] or guard.get("source_hash") != receipt["source_hash"]
                    or guard.get("reference_hash") != receipt["reference_hash"] or guard.get("snapshot_ref") != fact["snapshot_ref"]
                    or guard.get("eligible") is not True or not guard.get("review_ref") or not guard.get("review_sha256")
                    or guard.get("title_evidence_ref") != source["title"]["prov"]["evidence_ref"]
                    or fingerprint({"fact": output_fact, "outputs": outputs}) != receipt["output_hash"]):
                continue
            return {"project": project, "categories": output["value"]}
        return None

    def prepare_read(self, select, *, deadline):
        """Freeze a result and its claimed inputs from the same owner read.

        The selector uses the normal queries and records the durable closure
        of every fact they consult, including lookahead and derived dependencies.
        Only the transport may release the result after admitting this union.
        """
        from miaoqia.evidence.api.provenance import Closure, ProvenanceIntegrityError

        if self.provenance is None:
            raise ProvenanceIntegrityError("unbound source requirements reader")
        closures = []
        selected = Queries(self.database)
        selected._collect_requirements = closures.append
        value = select(selected)
        groups = self.provenance.resolve(Closure.merge(*closures), deadline=deadline) if closures else ()
        has_payload = isinstance(value, FactRead) or (
            isinstance(value, Page) and (value.items or value.next_cursor is not None)
        )
        if not groups and has_payload:
            raise ProvenanceIntegrityError("nonempty read has no source proof")
        return value, [source.dto() for source in groups]

    def _load_batch_closures_conn(
        self, conn, items: list[tuple[str, int]], *, current_only: bool = False
    ) -> tuple[list[dict], dict[tuple[str, int], dict]]:
        from miaoqia.evidence.api.provenance import Unbound

        wanted: dict[str, int] = {}
        ordered_ids: list[str] = []
        for fact_id, version in items:
            prior = wanted.get(fact_id)
            if prior is None:
                wanted[fact_id] = version
                ordered_ids.append(fact_id)
            elif prior != version:
                raise ValueError("conflicting versions requested in batch")

        rows = conn.execute(
            text("""SELECT f.id, v.version, v.content
                    FROM unnest(CAST(:ids AS text[]), CAST(:vers AS integer[])) AS req(fact_id, version)
                    JOIN dom_facts f ON f.id = req.fact_id AND (:current_only = false OR f.current_version = req.version)
                    JOIN dom_fact_versions v ON v.fact_id = req.fact_id AND v.version = req.version
                    WHERE NOT EXISTS (
                        SELECT 1 FROM dom_fact_retractions fr
                        WHERE fr.fact_id = f.id
                          AND (fr.fact_version >= f.current_version OR fr.fact_version >= v.version)
                    )"""),
            {"ids": ordered_ids, "vers": [wanted[fid] for fid in ordered_ids], "current_only": current_only},
        ).all()
        by_id = {row[0]: row[2] for row in rows if row[1] == wanted.get(row[0])}
        matched = [by_id[fid] for fid in ordered_ids if fid in by_id]
        if not matched:
            return [], {}
        _, _, _, has_req = self._detect_opt_tables(conn)
        if not has_req:
            raise Unbound("fact closure schema unavailable")
        req_rows = conn.execute(
            text("""SELECT r.fact_id, r.version, r.subject_hash, r.closure, r.proof_hash
                    FROM unnest(CAST(:ids AS text[]), CAST(:vers AS integer[])) AS req(fact_id, version)
                    JOIN dom_version_requirements r
                      ON r.fact_id = req.fact_id AND r.version = req.version"""),
            {"ids": [f["id"] for f in matched], "vers": [int(f["version"]) for f in matched]},
        ).mappings().all()
        return matched, {(r["fact_id"], r["version"]): dict(r) for r in req_rows}

    def _resolve_batch_closures(
        self, matched: list[dict], req_by_key: dict[tuple[str, int], dict], *, deadline=None
    ) -> list[tuple[dict, list[dict]]]:
        from miaoqia.evidence.api.provenance import Closure, ProvenanceIntegrityError, Unbound

        resolved_by_closure: dict[tuple, list[dict]] = {}
        out: list[tuple[dict, list[dict]]] = []
        for fact in matched:
            row = req_by_key.get((fact["id"], fact["version"]))
            if row is None:
                raise Unbound("fact closure unavailable")
            closure = Closure.parse(row["closure"])
            if not (closure.sources or closure.references):
                raise Unbound("fact closure has no source proof")
            digest = fingerprint(fact)
            if row["subject_hash"] != digest or row["proof_hash"] != closure.proof(digest):
                raise ProvenanceIntegrityError("fact closure mismatch")
            cache_key = (closure.sources, closure.references)
            groups = resolved_by_closure.get(cache_key)
            if groups is None:
                resolved = self.provenance.resolve(closure, deadline=deadline)
                if not resolved:
                    raise ProvenanceIntegrityError("nonempty read has no source proof")
                groups = [source.dto() for source in resolved]
                resolved_by_closure[cache_key] = groups
            out.append((repair_fact_money_fields(fact), groups))
        return out

    def prepare_facts_batch_bundle(
        self, items: list[tuple[str, int]], *, deadline=None
    ) -> tuple[list[tuple[dict, list[dict]]], set[str], set[str], dict[str, dict]]:
        """Load facts, closures, extra candidate sources, and notice temporals in one DB transaction."""
        prepared, cluster_sibs, pl_sources, temporals, _ = self.prepare_facts_batch_with_preloaded(
            items, deadline=deadline
        )
        return prepared, cluster_sibs, pl_sources, temporals

    def prepare_facts_batch_with_preloaded(
        self, items: list[tuple[str, int]], *, current_only: bool = False, deadline=None
    ) -> tuple[list[tuple[dict, list[dict]]], set[str], set[str], dict[str, dict], tuple[list, list]]:
        """Load facts, closures, and raw project-link/cluster rows in one DB transaction so extras need no re-query."""
        from miaoqia.evidence.api.provenance import ProvenanceIntegrityError

        context = reqctx.current()
        context.validate()
        if not context.purpose or self.provenance is None:
            raise ProvenanceIntegrityError("unbound source requirements reader")
        if not items:
            return [], set(), set(), {}, ([], [])
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            matched, req_by_key = self._load_batch_closures_conn(conn, items, current_only=current_only)
            if not matched:
                return [], set(), set(), {}, ([], [])
            notices = [
                f for f in matched
                if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
                and isinstance(f.get("version"), int)
            ]
            pl_rows = list(self._resolve_project_link_rows(conn, notices)) if notices else []
            pl_sources = self._project_link_sources_from_rows(pl_rows)
            public_notice_ids = [f["id"] for f in notices if f.get("classification") == "public"]
            cluster_rows = list(self._notice_clusters_rows_conn(conn, public_notice_ids)) if public_notice_ids else []
            cluster_sibs = {
                r["source_id"]
                for r in cluster_rows
                if isinstance(r.get("source_id"), str) and r["source_id"]
            }
            temp_rows = self._notice_temporals_rows_conn(conn, matched)
            enrich_by_fid = (
                fetch_notice_search_enrichments(conn, [f["id"] for f in notices])
                if notices else {}
            )
            seed_keys = {(f["id"], f["version"]) for f in notices}
            member_ref_pairs: set[tuple[str, int]] = set()
            for _nid, _pid, pcontent in pl_rows:
                if not isinstance(pcontent, dict) or pcontent.get("classification") != "public":
                    continue
                if _get_cached_project_link_derived(_project_link_cache_key(_pid, pcontent)) is not None:
                    continue
                for ref in pcontent.get("notice_refs") or ():
                    if (
                        isinstance(ref, dict)
                        and isinstance(ref.get("id"), str)
                        and isinstance(ref.get("version"), int)
                    ):
                        pair = (ref["id"], ref["version"])
                        if pair not in seed_keys:
                            member_ref_pairs.add(pair)
            preloaded_members = (
                self._load_member_contents_conn(conn, member_ref_pairs)
                if member_ref_pairs else {}
            )
        prepared = self._resolve_batch_closures(matched, req_by_key, deadline=deadline)
        if enrich_by_fid:
            prepared = [
                (
                    overlay_notice_enrichments(f, enrich_by_fid.get(f.get("id")))
                    if isinstance(f, dict) and str(f.get("id") or "").startswith("ntc_")
                    else f,
                    groups,
                )
                for f, groups in prepared
            ]
        return prepared, cluster_sibs, pl_sources, self._format_notice_temporals(temp_rows), (pl_rows, cluster_rows, preloaded_members)

    def _resolve_project_link_rows(self, conn, notices: list[dict]) -> list:
        """Resolve latest confirmed/fallback ProcurementProject content rows for a batch of notice facts."""
        notice_ids = [f["id"] for f in notices]
        notice_versions = [f["version"] for f in notices]
        has_curr, has_clusters, has_res, _ = self._detect_opt_tables(conn)
        res_expr = (
            "(SELECT r.project_id FROM dom_notice_link_resolutions r "
            "WHERE r.notice_id = t.notice_id AND r.notice_version = t.notice_version "
            "AND r.status = 'confirmed' "
            "AND NOT EXISTS (SELECT 1 FROM dom_fact_retractions rf WHERE rf.fact_id = r.project_id) "
            "ORDER BY r.recorded_at DESC LIMIT 1)"
            if has_res else "CAST(NULL AS text)"
        )
        curr_expr = (
            "(SELECT c.project_id FROM dom_proc_notices_current c "
            "WHERE c.fact_id = t.notice_id AND c.project_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM dom_fact_retractions rf WHERE rf.fact_id = c.project_id) "
            "LIMIT 1)"
            if has_curr else "CAST(NULL AS text)"
        )
        same_src_sibling_pp_expr = (
            "(SELECT c2.project_id "
            "FROM dom_project_cluster_members m1 "
            "JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id "
            "JOIN dom_proc_notices_current c1 ON c1.fact_id = m1.fact_id "
            "JOIN dom_proc_notices_current c2 ON c2.fact_id = m2.fact_id "
            "JOIN dom_facts pf2 ON pf2.id = c2.project_id "
            "WHERE m1.fact_id = t.notice_id "
            "  AND c2.project_id IS NOT NULL "
            "  AND c2.source_id = c1.source_id "
            "  AND NOT EXISTS (SELECT 1 FROM dom_fact_retractions rf WHERE rf.fact_id = pf2.id AND rf.fact_version >= pf2.current_version) "
            "ORDER BY c2.project_id ASC "
            "LIMIT 1)"
            if (has_clusters and has_curr) else "CAST(NULL AS text)"
        )
        cross_src_sibling_pp_expr = (
            "(SELECT MIN(c2.project_id) "
            "FROM dom_project_cluster_members m1 "
            "JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id "
            "JOIN dom_proc_notices_current c2 ON c2.fact_id = m2.fact_id "
            "JOIN dom_facts df2 ON df2.id = m2.fact_id "
            "JOIN dom_fact_versions dv2 ON dv2.fact_id = df2.id AND dv2.version = df2.current_version "
            "JOIN dom_facts pf2 ON pf2.id = c2.project_id "
            "WHERE m1.fact_id = t.notice_id "
            "  AND c2.project_id IS NOT NULL "
            "  AND dv2.content->>'classification' = 'public' "
            "  AND dv2.rights_tags = jsonb_build_array('public:' || m2.source_id) "
            "  AND NOT EXISTS (SELECT 1 FROM dom_fact_retractions rf WHERE rf.fact_id = pf2.id AND rf.fact_version >= pf2.current_version) "
            "HAVING count(DISTINCT c2.project_id) = 1)"
            if (has_clusters and has_curr) else "CAST(NULL AS text)"
        )
        sibling_pp_expr = (
            f"COALESCE({same_src_sibling_pp_expr}, {cross_src_sibling_pp_expr})"
            if (has_clusters and has_curr) else "CAST(NULL AS text)"
        )
        return conn.execute(
            text(f"""
                WITH targets AS (
                    SELECT * FROM unnest(CAST(:ids AS text[]), CAST(:vers AS integer[]))
                        AS t(notice_id, notice_version)
                ),
                resolved AS (
                    SELECT t.notice_id,
                           COALESCE(
                               {curr_expr},
                               {res_expr},
                               (SELECT l.project_id FROM dom_notice_links l
                                WHERE l.notice_id = t.notice_id AND l.notice_version = t.notice_version
                                  AND l.status = 'confirmed'
                                  AND NOT EXISTS (SELECT 1 FROM dom_fact_retractions rf WHERE rf.fact_id = l.project_id)
                                LIMIT 1),
                               {sibling_pp_expr}
                           ) AS project_id
                    FROM targets t
                )
                SELECT res.notice_id, res.project_id,
                       jsonb_build_object(
                           'version', pv.version,
                           'classification', pv.content->'classification',
                           'project_code', pv.content->'project_code',
                           'rights_tags', pv.content->'rights_tags',
                           'stage', pv.content->'stage',
                           'title', pv.content->'title',
                           'budget', pv.content->'budget',
                           'max_price', pv.content->'max_price',
                           'award_amount', pv.content->'award_amount',
                           'lots', COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_object(
                                           'lot_key', elem->'lot_key',
                                           'budget', elem->'budget',
                                           'max_price', elem->'max_price',
                                           'award_amount', elem->'award_amount',
                                           'procurement_category', elem->'procurement_category'
                                       )
                                   )
                                   FROM jsonb_array_elements(
                                       CASE WHEN jsonb_typeof(pv.content->'lots') = 'array' THEN pv.content->'lots' ELSE '[]'::jsonb END
                                   ) AS elem
                               ),
                               '[]'::jsonb
                           ),
                           'location', pv.content->'location',
                           'procurement_category', pv.content->'procurement_category',
                           'notice_ids', pv.content->'notice_ids',
                           'notice_refs', pv.content->'notice_refs'
                       ) AS content
                FROM resolved res
                JOIN dom_facts pf ON pf.id = res.project_id
                JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                WHERE res.project_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                  )
            """),
            {
                "ids": notice_ids,
                "vers": notice_versions,
            },
        ).all()

    @staticmethod
    def _project_link_sources_from_rows(rows: Sequence) -> set[str]:
        sources: set[str] = set()
        for _, _, content in rows:
            if not isinstance(content, dict) or content.get("classification") != "public":
                continue
            if has_junk_project_code(content):
                continue
            proj_rights = content.get("rights_tags") or ()
            if proj_rights and all(isinstance(t, str) and t.startswith("public:") for t in proj_rights):
                sources.update(t[len("public:"):] for t in proj_rights)
        return sources

    def _project_link_sources_conn(self, conn, items: list[dict]) -> set[str]:
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int)
        ]
        if not notices:
            return set()
        return self._project_link_sources_from_rows(self._resolve_project_link_rows(conn, notices))

    def project_link_sources_batch(self, items: list[dict], *, deadline=None) -> set[str]:
        """Return public source_ids referenced by linked ProcurementProjects so read transport can admit them."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int)
        ]
        if not notices:
            return set()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return self._project_link_sources_conn(conn, notices)

    @staticmethod
    def _filter_eligible_project_links(
        notices: list[dict],
        rows: Sequence,
        *,
        approved_sources: frozenset[str] | None = None,
    ) -> tuple[dict[str, tuple[str, dict]], set[tuple[str, int]]]:
        notice_rights = {f["id"]: set(f.get("rights_tags") or ()) for f in notices}
        approved_public_tags = (
            {f"public:{s}" for s in approved_sources if isinstance(s, str) and s}
            if approved_sources is not None else None
        )
        eligible_projects: dict[str, tuple[str, dict]] = {}
        member_ref_pairs: set[tuple[str, int]] = set()
        for notice_id, project_id, content in rows:
            if not isinstance(content, dict) or content.get("classification") != "public":
                continue
            if has_junk_project_code(content):
                continue
            proj_rights = set(content.get("rights_tags") or ())
            allowed_rights = notice_rights.get(notice_id, set())
            if (
                approved_public_tags is not None
                and proj_rights
                and all(isinstance(t, str) and t.startswith("public:") for t in proj_rights)
            ):
                allowed_rights = allowed_rights | approved_public_tags
            if not proj_rights or not proj_rights <= allowed_rights:
                continue
            stage = content.get("stage")
            if not isinstance(stage, str) or not stage:
                continue
            eligible_projects[notice_id] = (project_id, content)
            for ref in content.get("notice_refs") or ():
                if (
                    isinstance(ref, dict)
                    and isinstance(ref.get("id"), str)
                    and isinstance(ref.get("version"), int)
                ):
                    member_ref_pairs.add((ref["id"], ref["version"]))
        return eligible_projects, member_ref_pairs

    @staticmethod
    def _load_member_contents_conn(
        conn, member_ref_pairs: set[tuple[str, int]], seed: dict[tuple[str, int], dict] | None = None
    ) -> dict[tuple[str, int], dict]:
        member_contents: dict[tuple[str, int], dict] = dict(seed) if seed else {}
        missing = member_ref_pairs - set(member_contents)
        if missing:
            sorted_missing = sorted(missing)
            m_ids = [pair[0] for pair in sorted_missing]
            m_vers = [pair[1] for pair in sorted_missing]
            m_rows = conn.execute(
                text("""
                    SELECT v.fact_id, v.version,
                           jsonb_build_object(
                               'id', v.content->'id',
                               'version', v.content->'version',
                               'notice_type', v.content->'notice_type',
                               'title', v.content->'title',
                               'published_at', v.content->'published_at',
                               'observed_at', v.content->'observed_at',
                               'recorded_at', v.content->'recorded_at',
                               'location', v.content->'location',
                               'buyer', CASE WHEN jsonb_typeof(v.content->'buyer') = 'object'
                                             THEN jsonb_build_object('name_raw', v.content->'buyer'->'name_raw', 'uscc', v.content->'buyer'->'uscc')
                                             ELSE NULL END,
                               'project_owner', CASE WHEN jsonb_typeof(v.content->'project_owner') = 'object'
                                                     THEN jsonb_build_object('name_raw', v.content->'project_owner'->'name_raw', 'uscc', v.content->'project_owner'->'uscc')
                                                     ELSE NULL END,
                               'decision_brief', CASE WHEN jsonb_typeof(v.content->'decision_brief') = 'object'
                                                      THEN jsonb_build_object('summary', v.content->'decision_brief'->'summary')
                                                      ELSE NULL END,
                               'project_code', v.content->'project_code',
                               'notice_code', v.content->'notice_code',
                               'approval_code', v.content->'approval_code',
                               'source_key', v.content->'source_key',
                               'rights_tags', v.content->'rights_tags',
                               'budget', v.content->'budget',
                               'max_price', v.content->'max_price',
                               'award_amount', v.content->'award_amount',
                               'contract', v.content->'contract',
                               'lots', COALESCE(
                                   (SELECT jsonb_agg(jsonb_build_object(
                                       'lot_key', elem->'lot_key',
                                       'budget', elem->'budget',
                                       'max_price', elem->'max_price',
                                       'award_amount', elem->'award_amount',
                                       'bid_results', elem->'bid_results',
                                       'deadlines', elem->'deadlines',
                                       'conditions', CASE WHEN jsonb_typeof(elem->'conditions') = 'object'
                                                          THEN jsonb_build_object(
                                                              'delivery_location', elem->'conditions'->'delivery_location',
                                                              'submission_place', elem->'conditions'->'submission_place',
                                                              'opening_place', elem->'conditions'->'opening_place'
                                                          )
                                                          ELSE NULL END
                                   ))
                                   FROM jsonb_array_elements(
                                       CASE WHEN jsonb_typeof(v.content->'lots') = 'array'
                                            THEN v.content->'lots' ELSE '[]'::jsonb END
                                   ) elem),
                                   '[]'::jsonb
                               )
                           ),
                           cur.observed_at, cm.cluster_id, cm.is_content_dup
                    FROM unnest(CAST(:mids AS text[]), CAST(:mvers AS integer[])) AS req(fid, ver)
                    JOIN dom_fact_versions v ON v.fact_id = req.fid AND v.version = req.ver
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = req.fid
                    LEFT JOIN dom_project_cluster_members cm ON cm.fact_id = req.fid
                """),
                {"mids": m_ids, "mvers": m_vers},
            ).all()
            for m_fid, m_ver, m_content, m_obs, m_cid, m_dup in m_rows:
                if isinstance(m_content, dict):
                    enriched = dict(m_content)
                    if not enriched.get("observed_at") and m_obs is not None:
                        enriched["observed_at"] = m_obs
                    if m_cid:
                        enriched["cluster_id"] = str(m_cid)
                    if m_dup:
                        enriched["is_content_dup"] = True
                    member_contents[(m_fid, int(m_ver))] = enriched
        return member_contents

    @staticmethod
    def _finalize_project_links(
        eligible_projects: dict[str, tuple[str, dict]],
        member_contents: dict[tuple[str, int], dict],
    ) -> dict[str, dict]:
        from ..domain.notice_projection import collapsed_project_notice_count

        links: dict[str, dict] = {}
        project_deadlines_cache: dict[str, dict[str, str]] = {}
        project_cnt_cache: dict[str, int] = {}
        for notice_id, (project_id, content) in eligible_projects.items():
            stage = content["stage"]
            member_ids = content.get("notice_ids")
            raw_cnt = max(1, len(member_ids) if isinstance(member_ids, list) else 1)
            if project_id not in project_deadlines_cache:
                ckey = _project_link_cache_key(project_id, content)
                cached = _get_cached_project_link_derived(ckey)
                if cached is not None:
                    project_cnt_cache[project_id], project_deadlines_cache[project_id] = cached
                else:
                    nrefs = content.get("notice_refs") or ()
                    members = [
                        member_contents[(ref["id"], ref["version"])]
                        for ref in nrefs
                        if isinstance(ref, dict)
                        and isinstance(ref.get("id"), str)
                        and isinstance(ref.get("version"), int)
                        and (ref["id"], ref["version"]) in member_contents
                    ]
                    cnt = collapsed_project_notice_count(members) if members else raw_cnt
                    extra: dict = dict(derive_project_effective_deadlines(stage, members))
                    finer_reg = resolve_cluster_finer_region(content, members)
                    if (
                        isinstance(finer_reg, str)
                        and len(finer_reg) == 6
                        and finer_reg not in ("000000", "100000")
                        and not finer_reg.endswith("0000")
                    ):
                        extra["project_region"] = finer_reg
                    p_eff = derive_project_effective_amount_cny(content, members)
                    if p_eff is not None:
                        extra["project_effective_amount_cny"] = p_eff
                    project_cnt_cache[project_id] = cnt
                    project_deadlines_cache[project_id] = extra
                    if ckey is not None and len(members) == len(nrefs):
                        _put_cached_project_link_derived(ckey, cnt, extra)
            link_entry = {"project_id": project_id, "stage": stage, "notice_count": project_cnt_cache.get(project_id, raw_cnt)}
            link_entry.update(project_deadlines_cache[project_id])
            links[notice_id] = link_entry
        return links

    def _project_links_conn(
        self, conn, items: list[dict], *, approved_sources: frozenset[str] | None = None
    ) -> dict[str, dict]:
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int)
        ]
        if not notices:
            return {}
        rows = self._resolve_project_link_rows(conn, notices)
        eligible_projects, member_ref_pairs = self._filter_eligible_project_links(
            notices, rows, approved_sources=approved_sources
        )
        member_contents = self._load_member_contents_conn(conn, member_ref_pairs) if member_ref_pairs else {}
        return self._finalize_project_links(eligible_projects, member_contents)

    def project_links_batch(
        self,
        items: list[dict],
        *,
        approved_sources: frozenset[str] | None = None,
        deadline=None,
    ) -> dict[str, dict]:
        """Resolve public-safe project links for a batch of notice facts in one read-only roundtrip."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int)
        ]
        if not notices:
            return {}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            return self._project_links_conn(conn, notices, approved_sources=approved_sources)

    def _opportunity_project_context(self, conn, fact, basis, *, deadline=None):
        """Resolve confirmed public ProcurementProject link for opportunity notices without N+1 scans or poisoning rights."""
        from miaoqia.evidence.api.provenance import Unbound
        from . import requirements

        notice_id, notice_ver = fact["id"], fact["version"]
        project_id = conn.execute(
            text("""
                SELECT project_id FROM dom_notice_link_resolutions
                WHERE notice_id = :n AND notice_version = :v AND status = 'confirmed' AND project_id IS NOT NULL
                  AND (CAST(:r AS timestamptz) IS NULL OR recorded_at <= :r)
                ORDER BY recorded_at DESC LIMIT 1
            """),
            {"n": notice_id, "v": notice_ver, "r": basis.recorded_cutoff},
        ).scalar_one_or_none()
        if project_id is None:
            project_id = conn.execute(
                text("""
                    SELECT project_id FROM dom_notice_links
                    WHERE notice_id = :n AND notice_version = :v AND status = 'confirmed' AND project_id IS NOT NULL
                    LIMIT 1
                """),
                {"n": notice_id, "v": notice_ver},
            ).scalar_one_or_none()
        if project_id is None and basis.view == "current":
            project_id = conn.execute(
                text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :n AND project_id IS NOT NULL LIMIT 1"),
                {"n": notice_id},
            ).scalar_one_or_none()
        if not project_id:
            return None

        if basis.view == "current":
            project = fact_version(conn, project_id)
        else:
            project = conn.execute(
                text("SELECT content FROM dom_fact_versions WHERE fact_id = :p AND recorded_at <= :r ORDER BY version DESC LIMIT 1"),
                {"p": project_id, "r": basis.recorded_cutoff},
            ).scalar_one_or_none()
        if not isinstance(project, dict) or project.get("classification") != "public":
            return None
        if basis.view == "current":
            is_ret = conn.execute(
                text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :p AND fact_version >= :v"),
                {"p": project_id, "v": int(project["version"])},
            ).first()
            if is_ret is not None:
                return None
        if has_junk_project_code(project):
            return None

        if self._collect_requirements is not None:
            try:
                notice_closure = requirements.read(conn, fact)
                pp_closure = requirements.read(conn, project)
            except Unbound:
                return None
            # A multi-notice pp_ spans more exr_ references than any single notice, so check
            # source closure and public rights_tags containment rather than reference equality.
            if not (
                frozenset(pp_closure.sources).issubset(notice_closure.sources)
                and set(project.get("rights_tags") or ()).issubset(set(fact.get("rights_tags") or ()))
            ):
                return None
            self._collect_requirements(pp_closure)
        elif not self._allowed(conn, project, deadline=deadline):
            return None

        out = {"id": project["id"], "version": project["version"]}
        if isinstance(project.get("stage"), str) and project["stage"].strip():
            out["stage"] = project["stage"].strip()
        return out

    def _notice_temporals_rows_conn(self, conn, items: list[dict]) -> list:
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int) and f["version"] > 0
        ]
        if not notices:
            return []
        has_curr, _ = self._detect_read_tables(conn)
        if not has_curr:
            return []
        return conn.execute(
            text("""
                WITH targets AS (
                    SELECT * FROM unnest(CAST(:ids AS text[]), CAST(:vers AS integer[]))
                        AS t(notice_id, notice_version)
                )
                SELECT c.fact_id, c.published_at, c.published_at_source, c.published_at_estimated, c.first_observed_at,
                       f.source_key
                FROM targets t
                JOIN dom_proc_notices_current c
                  ON c.fact_id = t.notice_id AND c.current_version = t.notice_version
                LEFT JOIN dom_facts f ON f.id = c.fact_id
                WHERE c.published_at_source IN ('notice_body', 'portal_list', 'observed_fallback')
            """),
            {"ids": [f["id"] for f in notices], "vers": [f["version"] for f in notices]},
        ).all()

    @staticmethod
    def _format_notice_temporals(rows: list) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for row in rows:
            fact_id, pub_at, pub_src, pub_est, first_obs = row[:5]
            src_key = row[5] if len(row) > 5 else None
            if not isinstance(pub_src, str):
                continue
            entry: dict = {
                "published_at_source": pub_src,
                "published_at_estimated": bool(pub_est),
            }
            if isinstance(pub_at, datetime):
                entry["published_at"] = pub_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if isinstance(first_obs, datetime):
                entry["first_observed_at"] = first_obs.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if isinstance(src_key, str) and src_key:
                entry["source_key"] = src_key
            out[fact_id] = entry
        return out

    def notice_temporals_batch(self, items: list[dict], *, deadline=None) -> dict[str, dict]:
        """Load effective Tier 1/2/3 temporal metadata from dom_proc_notices_current for immutable notice facts."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = self._notice_temporals_rows_conn(conn, items)
        return self._format_notice_temporals(rows)

    def _cluster_sibling_sources_conn(self, conn, items: list[dict]) -> set[str]:
        notice_ids = [
            f["id"]
            for f in items
            if isinstance(f, dict)
            and f.get("classification") == "public"
            and isinstance(f.get("id"), str)
            and f["id"].startswith("ntc_")
        ]
        if not notice_ids:
            return set()
        _, has_clusters = self._detect_read_tables(conn)
        if not has_clusters:
            return set()
        rows = conn.execute(
            text("""
                SELECT DISTINCT m2.source_id
                FROM dom_project_cluster_members m1
                JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id
                JOIN dom_facts df ON df.id = m2.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE m1.fact_id = ANY(:fids)
                  AND dv.content->>'classification' = 'public'
                  AND dv.rights_tags = jsonb_build_array('public:' || m2.source_id)
            """),
            {"fids": notice_ids},
        ).scalars().all()
        return {s for s in rows if isinstance(s, str) and s}

    def _notice_clusters_rows_conn(self, conn, notice_ids: list[str]) -> list:
        _, has_clusters = self._detect_read_tables(conn)
        if not has_clusters:
            return []
        return conn.execute(
            text("""
                WITH target_clusters AS (
                    SELECT DISTINCT cluster_id
                    FROM dom_project_cluster_members
                    WHERE fact_id = ANY(:fids)
                )
                SELECT m.cluster_id, m.fact_id, m.source_id, m.is_content_dup,
                       k.notice_type, k.completeness_score, k.source_tier,
                       k.effective_pub_at, k.has_amount, k.has_budget, k.has_award,
                       k.subproject_token, k.code_norm,
                       dv.content->'title'->>'value' AS member_title,
                       dv.content->'acceptance'->>'result' AS acceptance_result,
                       cur.bid_submission_at AS bid_deadline_at,
                       cur.project_id AS member_project_id,
                       cur.project_stage AS member_project_stage,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN jsonb_array_length(dv.content->'lots') ELSE 0 END AS lot_count,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->>'lot_key' ELSE NULL END AS lot0_key,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->'name'->>'value' ELSE NULL END AS lot0_name,
                       COALESCE(cur.award_amount_cny, cur.budget_cny) AS effective_amount_cny
                FROM target_clusters tc
                JOIN dom_project_cluster_members m ON m.cluster_id = tc.cluster_id
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                JOIN dom_facts df ON df.id = m.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE dv.content->>'classification' = 'public'
                  AND dv.rights_tags = jsonb_build_array('public:' || m.source_id)
            """),
            {"fids": notice_ids},
        ).mappings().all()

    @staticmethod
    def _build_notice_clusters(
        notice_ids: list[str], cluster_rows: list, approved_sources: frozenset[str]
    ) -> dict[str, dict]:
        if not cluster_rows:
            return {}
        from ..domain.clustering import elect_cluster_representatives
        from ..domain.notice_projection import derive_fallback_project_stage

        members_by_cluster: dict[str, list[dict]] = {}
        cluster_by_fact: dict[str, str] = {}
        target_set = set(notice_ids)
        for cr in cluster_rows:
            rec = dict(cr)
            rec["project_stage"] = derive_fallback_project_stage({
                "notice_type": rec.get("notice_type"),
                "title": {"value": rec.get("member_title") or ""},
                "acceptance": {"result": rec.pop("acceptance_result", None)},
            })
            cid = rec["cluster_id"]
            members_by_cluster.setdefault(cid, []).append(rec)
            if rec["fact_id"] in target_set:
                cluster_by_fact[rec["fact_id"]] = cid

        elected_by_cluster: dict[str, dict] = {}
        out: dict[str, dict] = {}
        for fid in notice_ids:
            cid = cluster_by_fact.get(fid)
            if not cid:
                continue
            members = members_by_cluster[cid]
            self_member = next((m for m in members if m["fact_id"] == fid), None)
            if self_member is None or self_member.get("source_id") not in approved_sources:
                continue
            elected = elected_by_cluster.get(cid)
            if elected is None:
                elected = elect_cluster_representatives(members, approved_sources)
                elected_by_cluster[cid] = elected
            cluster_stage = elected["cluster_stage"]
            if not isinstance(cluster_stage, str) or not cluster_stage:
                continue
            is_dup = bool(self_member["is_content_dup"])
            self_election = elected["by_fact"].get(fid) or {
                "is_cluster_rep": not is_dup,
                "is_content_dup": is_dup,
            }
            out[fid] = {
                "cluster_id": cid,
                "cluster_stage": cluster_stage,
                "member_count": max(1, int(elected["approved_member_count"] or 1)),
                "is_content_dup": bool(self_election["is_content_dup"]),
                "is_cluster_rep": bool(self_election["is_cluster_rep"]),
            }
        return out

    def resolve_facts_batch_extras(
        self,
        items: list[dict],
        *,
        approved_sources: frozenset[str],
        need_project_links: bool = True,
        need_clusters: bool = True,
        preloaded_extras: tuple[list, list] | None = None,
        deadline=None,
    ) -> tuple[dict[str, dict], dict[str, dict]]:
        """Resolve project links and notice cluster summaries in one read-only DB transaction."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        notices = [
            f
            for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
        ]
        if not notices:
            return {}, {}
        public_notice_ids = [f["id"] for f in notices if f.get("classification") == "public"]
        project_links: dict[str, dict] = {}
        cluster_rows: list = []
        if preloaded_extras is not None:
            if len(preloaded_extras) == 3:
                pl_rows, cluster_rows, preloaded_members = preloaded_extras
            else:
                pl_rows, cluster_rows = preloaded_extras
                preloaded_members = None
            if need_project_links and pl_rows:
                eligible_projects, member_ref_pairs = self._filter_eligible_project_links(
                    notices, pl_rows, approved_sources=approved_sources
                )
                if eligible_projects:
                    seed_members = {
                        (f["id"], f["version"]): f
                        for f in notices
                        if isinstance(f.get("version"), int)
                    }
                    if preloaded_members:
                        for pair, mcontent in preloaded_members.items():
                            if pair not in seed_members:
                                seed_members[pair] = mcontent
                    if member_ref_pairs - set(seed_members):
                        with self.database.tx(deadline=deadline) as conn:
                            conn.execute(text("SET TRANSACTION READ ONLY"))
                            member_contents = self._load_member_contents_conn(
                                conn, member_ref_pairs, seed=seed_members
                            )
                    else:
                        member_contents = seed_members
                    project_links = self._finalize_project_links(eligible_projects, member_contents)
        else:
            with self.database.tx(deadline=deadline) as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                if need_project_links:
                    project_links = self._project_links_conn(conn, notices, approved_sources=approved_sources)
                if need_clusters and public_notice_ids:
                    cluster_rows = self._notice_clusters_rows_conn(conn, public_notice_ids)
        clusters = (
            self._build_notice_clusters(public_notice_ids, cluster_rows, approved_sources)
            if need_clusters and public_notice_ids
            else {}
        )
        return project_links, clusters

    def notice_temporal_for_fact(self, fact: dict, *, deadline=None) -> dict | None:
        if not isinstance(fact, dict) or not isinstance(fact.get("id"), str):
            return None
        return self.notice_temporals_batch([fact], deadline=deadline).get(fact["id"])

    @staticmethod
    def _normalize_fact_version_pairs(pairs: list[tuple[str, int]]) -> tuple[list[str], list[int]]:
        dedup_pairs: dict[str, int] = {}
        for fid, ver in pairs:
            if isinstance(fid, str) and fid.startswith("ntc_") and type(ver) is int and ver >= 1:
                if fid not in dedup_pairs or ver > dedup_pairs[fid]:
                    dedup_pairs[fid] = ver
        ids = list(dedup_pairs.keys())
        return ids, [dedup_pairs[fid] for fid in ids]

    def org_award_and_buyer_counts_batch(
        self,
        org_id_groups: dict[str, list[str]],
        *,
        allowed_sources: frozenset[str],
        deadline=None,
    ) -> dict[str, tuple[int, int]]:
        """Compute exact cluster/project win and buyer counts across multiple org_ids from dom_award_lines."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        if not org_id_groups or not allowed_sources:
            return {cid: (0, 0) for cid in org_id_groups}

        cids: list[str] = []
        oids: list[str] = []
        for canonical_id, group_oids in org_id_groups.items():
            seen_g: set[str] = set()
            for oid in group_oids:
                if isinstance(oid, str) and oid and oid not in seen_g:
                    seen_g.add(oid)
                    cids.append(canonical_id)
                    oids.append(oid)
        out: dict[str, tuple[int, int]] = {cid: (0, 0) for cid in org_id_groups}
        if not cids:
            return out

        srcs = sorted(allowed_sources)
        uniq_oids = sorted(set(oids))
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    WITH mapping AS MATERIALIZED (
                        SELECT cid, oid
                        FROM UNNEST(CAST(:cids AS text[]), CAST(:oids AS text[])) AS m(cid, oid)
                    ),
                    win_agg AS (
                        SELECT m.cid,
                               count(DISTINCT COALESCE(al.cluster_id, al.fact_id))::bigint AS win_cnt
                        FROM mapping m
                        JOIN dom_award_lines al ON al.winner_org_id = m.oid
                        WHERE al.is_project_active = true
                          AND al.stage IN ('award', 'contract')
                          AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                          AND al.source_id = ANY(:sources)
                        GROUP BY m.cid
                    ),
                    buyer_lines AS MATERIALIZED (
                        SELECT COALESCE(al.cluster_id, al.fact_id) AS ckey,
                               al.buyer_org_id,
                               al.buyer_org_ids
                        FROM dom_award_lines al
                        WHERE al.is_stage_active = true
                          AND al.source_id = ANY(:sources)
                          AND (
                              al.buyer_org_id = ANY(CAST(:uniq_oids AS text[]))
                              OR al.buyer_org_ids && CAST(:uniq_oids AS text[])
                          )
                    ),
                    buy_agg AS (
                        SELECT m.cid,
                               count(DISTINCT bl.ckey)::bigint AS buy_cnt
                        FROM buyer_lines bl
                        JOIN mapping m
                          ON bl.buyer_org_id = m.oid
                          OR (bl.buyer_org_ids IS NOT NULL AND m.oid = ANY(bl.buyer_org_ids))
                        GROUP BY m.cid
                    )
                    SELECT COALESCE(w.cid, b.cid) AS cid,
                           COALESCE(w.win_cnt, 0)::bigint AS win_cnt,
                           COALESCE(b.buy_cnt, 0)::bigint AS buy_cnt
                    FROM win_agg w
                    FULL OUTER JOIN buy_agg b ON b.cid = w.cid
                """),
                {"cids": cids, "oids": oids, "uniq_oids": uniq_oids, "sources": srcs},
            ).all()

        for cid, win_cnt, buy_cnt in rows:
            scid = str(cid)
            if scid in out:
                out[scid] = (int(win_cnt or 0), int(buy_cnt or 0))
        return out

    def org_award_and_buyer_counts_by_sources(
        self,
        org_id_groups: dict[str, list[str]],
        *,
        allowed_sources_by_cid: dict[str, frozenset[str]],
        deadline=None,
    ) -> dict[str, tuple[int, int]]:
        """Compute exact win and buyer counts across multiple org_ids with per-org allowed_sources in one query."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        out: dict[str, tuple[int, int]] = {cid: (0, 0) for cid in org_id_groups}
        if not org_id_groups:
            return out

        cids: list[str] = []
        oids: list[str] = []
        src_cids: list[str] = []
        src_sids: list[str] = []
        all_sources_set: set[str] = set()
        for canonical_id, group_oids in org_id_groups.items():
            srcs_for_cid = allowed_sources_by_cid.get(canonical_id)
            if not srcs_for_cid:
                continue
            seen_g: set[str] = set()
            has_oid = False
            for oid in group_oids:
                if isinstance(oid, str) and oid and oid not in seen_g:
                    seen_g.add(oid)
                    cids.append(canonical_id)
                    oids.append(oid)
                    has_oid = True
            if not has_oid:
                continue
            for sid in sorted(srcs_for_cid):
                if isinstance(sid, str) and sid:
                    src_cids.append(canonical_id)
                    src_sids.append(sid)
                    all_sources_set.add(sid)

        if not cids or not src_cids:
            return out

        all_sources = sorted(all_sources_set)
        uniq_oids = sorted(set(oids))
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    WITH mapping AS MATERIALIZED (
                        SELECT cid, oid
                        FROM UNNEST(CAST(:cids AS text[]), CAST(:oids AS text[])) AS m(cid, oid)
                    ),
                    cid_sources AS MATERIALIZED (
                        SELECT cid, sid
                        FROM UNNEST(CAST(:src_cids AS text[]), CAST(:src_sids AS text[])) AS s(cid, sid)
                    ),
                    win_agg AS (
                        SELECT m.cid,
                               count(DISTINCT COALESCE(al.cluster_id, al.fact_id))::bigint AS win_cnt
                        FROM mapping m
                        JOIN dom_award_lines al ON al.winner_org_id = m.oid
                        JOIN cid_sources cs ON cs.cid = m.cid AND cs.sid = al.source_id
                        WHERE al.is_project_active = true
                          AND al.stage IN ('award', 'contract')
                          AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                          AND al.source_id = ANY(CAST(:all_sources AS text[]))
                        GROUP BY m.cid
                    ),
                    buyer_lines AS MATERIALIZED (
                        SELECT COALESCE(al.cluster_id, al.fact_id) AS ckey,
                               al.source_id,
                               al.buyer_org_id,
                               al.buyer_org_ids
                        FROM dom_award_lines al
                        WHERE al.is_stage_active = true
                          AND al.source_id = ANY(CAST(:all_sources AS text[]))
                          AND (
                              al.buyer_org_id = ANY(CAST(:uniq_oids AS text[]))
                              OR al.buyer_org_ids && CAST(:uniq_oids AS text[])
                          )
                    ),
                    buy_agg AS (
                        SELECT m.cid,
                               count(DISTINCT bl.ckey)::bigint AS buy_cnt
                        FROM buyer_lines bl
                        JOIN mapping m
                          ON bl.buyer_org_id = m.oid
                          OR (bl.buyer_org_ids IS NOT NULL AND m.oid = ANY(bl.buyer_org_ids))
                        JOIN cid_sources cs ON cs.cid = m.cid AND cs.sid = bl.source_id
                        GROUP BY m.cid
                    )
                    SELECT COALESCE(w.cid, b.cid) AS cid,
                           COALESCE(w.win_cnt, 0)::bigint AS win_cnt,
                           COALESCE(b.buy_cnt, 0)::bigint AS buy_cnt
                    FROM win_agg w
                    FULL OUTER JOIN buy_agg b ON b.cid = w.cid
                """),
                {
                    "cids": cids,
                    "oids": oids,
                    "src_cids": src_cids,
                    "src_sids": src_sids,
                    "all_sources": all_sources,
                    "uniq_oids": uniq_oids,
                },
            ).all()

        for cid, win_cnt, buy_cnt in rows:
            scid = str(cid)
            if scid in out:
                out[scid] = (int(win_cnt or 0), int(buy_cnt or 0))
        return out

    def org_won_history_lines(
        self,
        org_ids: Sequence[str],
        *,
        allowed_sources: frozenset[str],
        limit: int = 200,
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> list[dict]:
        """Return project-deduped won_history items with inline enrichment directly from dom_award_lines."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValueError("limit must be in [1, 200]")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        if not oids or not allowed_sources:
            return []

        cut_join = (
            "JOIN dom_fact_versions dv_cut ON dv_cut.fact_id = al.fact_id AND dv_cut.version = al.fact_version "
            if recorded_cutoff is not None else ""
        )
        cut_where = "AND dv_cut.recorded_at <= :cutoff " if recorded_cutoff is not None else ""
        q_params: dict = {"oids": oids, "sources": sorted(allowed_sources), "limit": limit}
        if recorded_cutoff is not None:
            q_params["cutoff"] = recorded_cutoff

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    WITH dedup_lots AS MATERIALIZED (
                        SELECT DISTINCT ON (COALESCE(al.cluster_id, al.fact_id), al.lot_key_norm)
                            COALESCE(al.cluster_id, al.fact_id) AS ckey,
                            al.lot_key_norm,
                            al.lot_name,
                            al.fact_id,
                            al.fact_version,
                            al.source_id,
                            al.notice_type,
                            al.stage_rank,
                            al.winner_role,
                            al.winner_name,
                            al.buyer_name,
                            al.project_id,
                            al.project_stage,
                            al.region_code,
                            al.categories,
                            al.brands,
                            al.consortium_size,
                            al.is_lead,
                            al.full_lot_award_cny,
                            al.pro_rata_amount_cny,
                            al.winner_evidence_ref,
                            al.amount_evidence_ref,
                            al.published_at,
                            al.observed_at
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                          AND al.is_project_active = true
                          AND al.stage IN ('award', 'contract')
                          AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                        ORDER BY
                            COALESCE(al.cluster_id, al.fact_id),
                            al.lot_key_norm,
                            al.stage_rank DESC,
                            al.is_lead DESC,
                            al.full_lot_award_cny DESC NULLS LAST,
                            al.published_at DESC,
                            al.fact_id DESC,
                            al.line_id ASC
                    ),
                    cluster_rep AS (
                        SELECT DISTINCT ON (dl.ckey)
                            dl.ckey,
                            dl.fact_id,
                            dl.fact_version,
                            dl.source_id,
                            dl.notice_type,
                            dl.winner_role,
                            dl.winner_name,
                            dl.buyer_name,
                            dl.project_id,
                            dl.project_stage,
                            dl.region_code,
                            dl.categories,
                            dl.winner_evidence_ref,
                            dl.amount_evidence_ref,
                            dl.published_at,
                            dl.observed_at
                        FROM dedup_lots dl
                        ORDER BY
                            dl.ckey,
                            dl.stage_rank DESC,
                            (dl.full_lot_award_cny IS NOT NULL) DESC,
                            dl.published_at DESC,
                            dl.observed_at DESC,
                            dl.fact_id DESC
                    ),
                    cluster_brands AS (
                        SELECT
                            dl.ckey,
                            array_agg(DISTINCT b ORDER BY b) FILTER (WHERE b IS NOT NULL AND b <> '') AS brands
                        FROM dedup_lots dl
                        LEFT JOIN LATERAL unnest(dl.brands) AS b ON true
                        GROUP BY dl.ckey
                    ),
                    cluster_agg AS (
                        SELECT
                            dl.ckey,
                            count(*)::int AS lot_count,
                            CASE WHEN count(*) = 1 THEN min(dl.lot_name) ELSE NULL END AS lot_name,
                            sum(dl.full_lot_award_cny) AS award_amount_cny,
                            sum(dl.pro_rata_amount_cny) AS pro_rata_amount_cny,
                            bool_or(dl.consortium_size > 1) AS is_consortium,
                            COALESCE(bool_or(dl.is_lead) FILTER (WHERE dl.consortium_size > 1), false) AS is_cons_lead,
                            max(dl.consortium_size) FILTER (WHERE dl.consortium_size > 1) AS cons_member_count
                        FROM dedup_lots dl
                        GROUP BY dl.ckey
                    ),
                    top_rows AS (
                        SELECT
                            cr.*,
                            cb.brands AS won_brands,
                            ca.lot_count,
                            ca.lot_name,
                            ca.award_amount_cny,
                            ca.pro_rata_amount_cny,
                            ca.is_consortium,
                            ca.is_cons_lead,
                            ca.cons_member_count
                        FROM cluster_agg ca
                        JOIN cluster_rep cr ON cr.ckey = ca.ckey
                        LEFT JOIN cluster_brands cb ON cb.ckey = ca.ckey
                        ORDER BY cr.published_at DESC, cr.observed_at DESC, cr.fact_id DESC
                        LIMIT :limit
                    )
                    SELECT
                        tr.*,
                        c.title AS cur_title,
                        c.winner_names AS cur_winner_names,
                        c.budget_cny AS cur_budget_cny,
                        c.brands AS cur_brands,
                        dv.content AS content
                    FROM top_rows tr
                    JOIN dom_facts df
                      ON df.id = tr.fact_id AND df.info_domain = 'INF-PROC' AND df.object_type = 'tendering.notice'
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = df.id AND dv.version = df.current_version
                    LEFT JOIN dom_proc_notices_current c
                      ON c.fact_id = df.id AND c.current_version = df.current_version
                    WHERE dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                    ORDER BY tr.published_at DESC, tr.observed_at DESC, tr.fact_id DESC
                """),
                q_params,
            ).mappings().all()

        items: list[dict] = []
        for r in rows:
            ev_ref = r["winner_evidence_ref"] or r["amount_evidence_ref"]
            if not (isinstance(ev_ref, str) and _STRICT_EV_ID_RE.fullmatch(ev_ref)):
                content = r["content"] if isinstance(r["content"], dict) else {}
                ev_ref = _prov_ev_ref(content.get("title")) or _first_valid_ev_ref(content)
            if not (isinstance(ev_ref, str) and _STRICT_EV_ID_RE.fullmatch(ev_ref)):
                continue
            obs_iso = _isoformat_utc(r["observed_at"])
            if not obs_iso:
                continue
            title = (r["cur_title"] or "").strip() if isinstance(r["cur_title"], str) else ""
            if not title and isinstance(r["content"], dict):
                t_val = (r["content"].get("title") or {}).get("value")
                title = t_val.strip() if isinstance(t_val, str) else ""
            item: dict = {
                "notice_id": str(r["fact_id"]),
                "notice_version": int(r["fact_version"]),
                "role": str(r["winner_role"] or "winner"),
                "title": title or str(r["fact_id"]),
                "notice_type": str(r["notice_type"] or "award"),
                "source_id": str(r["source_id"]),
                "evidence_ref": ev_ref,
                "observed_at": obs_iso,
            }
            if pub_iso := _isoformat_utc(r["published_at"]):
                item["published_at"] = pub_iso
            if isinstance(r["project_id"], str) and r["project_id"].startswith("pp_"):
                item["procurement_project_id"] = r["project_id"]
            if isinstance(r["region_code"], str) and r["region_code"]:
                item["region"] = r["region_code"]
            if r["cur_budget_cny"] is not None:
                item["budget_cny"] = round(float(r["cur_budget_cny"]), 2)
            if r["award_amount_cny"] is not None:
                aw_val = round(float(r["award_amount_cny"]), 2)
                item["award_amount_cny"] = aw_val
                item["effective_amount_cny"] = aw_val
            if r["pro_rata_amount_cny"] is not None:
                item["pro_rata_amount_cny"] = round(float(r["pro_rata_amount_cny"]), 2)
            cats = [c for c in (r["categories"] or ()) if isinstance(c, str) and c]
            if cats:
                item["categories"] = cats
            if r["is_consortium"]:
                item["is_consortium"] = True
                item["consortium_role"] = "lead" if r["is_cons_lead"] else "member"
                if r["cons_member_count"]:
                    item["consortium_member_count"] = int(r["cons_member_count"])
            else:
                item["is_consortium"] = False
            if isinstance(r["buyer_name"], str) and r["buyer_name"].strip():
                item["buyer_name"] = r["buyer_name"].strip()[:512]
            winners_raw = [w.strip() for w in (r["cur_winner_names"] or ()) if isinstance(w, str) and w.strip()]
            if not winners_raw and isinstance(r["winner_name"], str) and r["winner_name"].strip():
                winners_raw = [r["winner_name"].strip()]
            if winners_raw:
                item["winners"] = winners_raw[:16]
            brands_raw = [b.strip() for b in (r["won_brands"] or ()) if isinstance(b, str) and b.strip()]
            if brands_raw:
                item["brands"] = brands_raw[:16]
            if isinstance(r["project_stage"], str) and r["project_stage"].strip():
                p_stage = r["project_stage"].strip()[:64]
                if item["notice_type"] == "award" and p_stage in ("announced", "amended", "candidate_published"):
                    p_stage = "awarded"
                item["project_stage"] = p_stage
            if int(r["lot_count"] or 0) >= 1:
                item["lot_count"] = int(r["lot_count"])
            if int(r["lot_count"] or 0) == 1 and isinstance(r["lot_name"], str) and r["lot_name"].strip():
                item["lot_name"] = r["lot_name"].strip()[:512]
            items.append(item)
        return items

    def org_procured_history_lines(
        self,
        org_ids: Sequence[str],
        *,
        allowed_sources: frozenset[str],
        limit: int = 200,
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> list[dict]:
        """Return project-deduped procured_history items with inline enrichment directly from dom_award_lines."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        if type(limit) is not int or not (1 <= limit <= 200):
            raise ValueError("limit must be in [1, 200]")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        if not oids or not allowed_sources:
            return []

        cut_join = (
            "JOIN dom_fact_versions dv_cut ON dv_cut.fact_id = al.fact_id AND dv_cut.version = al.fact_version "
            if recorded_cutoff is not None else ""
        )
        cut_where = "AND dv_cut.recorded_at <= :cutoff " if recorded_cutoff is not None else ""
        q_params: dict = {"oids": oids, "sources": sorted(allowed_sources), "limit": limit}
        if recorded_cutoff is not None:
            q_params["cutoff"] = recorded_cutoff

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    WITH buyer_lines AS MATERIALIZED (
                        SELECT
                            al.cluster_id,
                            al.fact_id,
                            al.fact_version,
                            al.source_id,
                            al.notice_type,
                            al.buyer_name,
                            al.project_id,
                            al.project_stage,
                            al.region_code,
                            al.categories,
                            al.amount_evidence_ref,
                            al.published_at,
                            al.observed_at,
                            al.is_project_active,
                            al.stage_rank,
                            al.lot_key_norm,
                            al.lot_name,
                            al.budget_cny,
                            al.max_price_cny,
                            al.is_budget_active
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.buyer_org_id = ANY(CAST(:oids AS text[]))
                          AND al.is_stage_active = true
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                        UNION ALL
                        SELECT
                            al.cluster_id,
                            al.fact_id,
                            al.fact_version,
                            al.source_id,
                            al.notice_type,
                            al.buyer_name,
                            al.project_id,
                            al.project_stage,
                            al.region_code,
                            al.categories,
                            al.amount_evidence_ref,
                            al.published_at,
                            al.observed_at,
                            al.is_project_active,
                            al.stage_rank,
                            al.lot_key_norm,
                            al.lot_name,
                            al.budget_cny,
                            al.max_price_cny,
                            al.is_budget_active
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.buyer_org_ids && CAST(:oids AS text[])
                          AND NOT (COALESCE(al.buyer_org_id, '') = ANY(CAST(:oids AS text[])))
                          AND al.is_stage_active = true
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                    ),
                    cluster_rep AS (
                        SELECT DISTINCT ON (COALESCE(bl.cluster_id, bl.fact_id))
                            COALESCE(bl.cluster_id, bl.fact_id) AS ckey,
                            bl.fact_id,
                            bl.fact_version,
                            bl.source_id,
                            bl.notice_type,
                            bl.buyer_name,
                            bl.project_id,
                            bl.project_stage,
                            bl.region_code,
                            bl.categories,
                            bl.amount_evidence_ref,
                            bl.published_at,
                            bl.observed_at
                        FROM buyer_lines bl
                        ORDER BY
                            COALESCE(bl.cluster_id, bl.fact_id),
                            bl.is_project_active DESC,
                            bl.stage_rank DESC,
                            bl.published_at DESC,
                            bl.observed_at DESC,
                            bl.fact_id DESC
                    ),
                    cluster_agg AS (
                        SELECT
                            COALESCE(bl.cluster_id, bl.fact_id) AS ckey,
                            count(DISTINCT bl.lot_key_norm)::int AS lot_count,
                            CASE WHEN count(DISTINCT bl.lot_key_norm) = 1 THEN min(bl.lot_name) ELSE NULL END AS lot_name,
                            sum(COALESCE(bl.budget_cny, bl.max_price_cny)) FILTER (WHERE bl.is_budget_active) AS cluster_budget_cny
                        FROM buyer_lines bl
                        GROUP BY COALESCE(bl.cluster_id, bl.fact_id)
                    ),
                    top_rows AS (
                        SELECT cr.*, ca.lot_count, ca.lot_name, ca.cluster_budget_cny
                        FROM cluster_rep cr
                        JOIN cluster_agg ca ON ca.ckey = cr.ckey
                        ORDER BY cr.published_at DESC, cr.observed_at DESC, cr.fact_id DESC
                        LIMIT :limit
                    )
                    SELECT
                        tr.*,
                        c.title AS cur_title,
                        c.buyer_name AS cur_buyer_name,
                        c.winner_names AS cur_winner_names,
                        c.brands AS cur_brands,
                        c.budget_cny AS cur_budget_cny,
                        c.award_amount_cny AS cur_award_amount_cny,
                        dv.content->'buyer'->'prov'->>'evidence_ref' AS buyer_ev_ref,
                        dv.content->'project_owner'->'prov'->>'evidence_ref' AS owner_ev_ref,
                        dv.content->'title'->'prov'->>'evidence_ref' AS title_ev_ref,
                        dv.content->'title'->>'value' AS dv_title_val
                    FROM top_rows tr
                    JOIN dom_facts df
                      ON df.id = tr.fact_id AND df.info_domain = 'INF-PROC' AND df.object_type = 'tendering.notice'
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = df.id AND dv.version = df.current_version
                    LEFT JOIN dom_proc_notices_current c
                      ON c.fact_id = df.id AND c.current_version = df.current_version
                    WHERE dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                    ORDER BY tr.published_at DESC, tr.observed_at DESC, tr.fact_id DESC
                """),
                q_params,
            ).mappings().all()

            def _valid_ev(raw: object) -> str | None:
                return raw if (isinstance(raw, str) and _STRICT_EV_ID_RE.fullmatch(raw)) else None

            missing_ev_pairs = [
                (str(r["fact_id"]), int(r["fact_version"]))
                for r in rows
                if not (
                    _valid_ev(r["buyer_ev_ref"])
                    or _valid_ev(r["owner_ev_ref"])
                    or _valid_ev(r["title_ev_ref"])
                    or _valid_ev(r["amount_evidence_ref"])
                )
            ]
            fallback_contents: dict[str, dict] = {}
            if missing_ev_pairs:
                fb_fids = [fid for fid, _ in missing_ev_pairs]
                fb_vers = [ver for _, ver in missing_ev_pairs]
                fb_rows = conn.execute(
                    text("""
                        SELECT dv.fact_id, dv.content AS content
                        FROM unnest(CAST(:fids AS text[]), CAST(:vers AS int[])) AS req(fid, ver)
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = req.fid AND dv.version = req.ver
                    """),
                    {"fids": fb_fids, "vers": fb_vers},
                ).mappings().all()
                fallback_contents = {
                    str(fr["fact_id"]): fr["content"]
                    for fr in fb_rows
                    if isinstance(fr["content"], dict)
                }

        items: list[dict] = []
        for r in rows:
            fid_str = str(r["fact_id"])
            ev_ref = (
                _valid_ev(r["buyer_ev_ref"])
                or _valid_ev(r["owner_ev_ref"])
                or _valid_ev(r["title_ev_ref"])
                or _valid_ev(r["amount_evidence_ref"])
                or _first_valid_ev_ref(fallback_contents.get(fid_str) or {})
            )
            if not (isinstance(ev_ref, str) and _STRICT_EV_ID_RE.fullmatch(ev_ref)):
                continue
            obs_iso = _isoformat_utc(r["observed_at"])
            if not obs_iso:
                continue
            title = (r["cur_title"] or "").strip() if isinstance(r["cur_title"], str) else ""
            if not title and isinstance(r["dv_title_val"], str):
                title = r["dv_title_val"].strip()
            item: dict = {
                "notice_id": str(r["fact_id"]),
                "notice_version": int(r["fact_version"]),
                "role": "buyer",
                "title": title or str(r["fact_id"]),
                "notice_type": str(r["notice_type"] or "tender"),
                "source_id": str(r["source_id"]),
                "evidence_ref": ev_ref,
                "observed_at": obs_iso,
            }
            if pub_iso := _isoformat_utc(r["published_at"]):
                item["published_at"] = pub_iso
            if isinstance(r["project_id"], str) and r["project_id"].startswith("pp_"):
                item["procurement_project_id"] = r["project_id"]
            if isinstance(r["region_code"], str) and r["region_code"]:
                item["region"] = r["region_code"]
            b_amt = r["cluster_budget_cny"] if r["cluster_budget_cny"] is not None else r["cur_budget_cny"]
            a_amt = r["cur_award_amount_cny"]
            if b_amt is not None:
                item["budget_cny"] = round(float(b_amt), 2)
            if a_amt is not None:
                item["award_amount_cny"] = round(float(a_amt), 2)
            eff = a_amt if (str(r["notice_type"]) in ("award", "contract") and a_amt is not None) else (b_amt if b_amt is not None else a_amt)
            if eff is not None:
                item["effective_amount_cny"] = round(float(eff), 2)
            cats = [c for c in (r["categories"] or ()) if isinstance(c, str) and c]
            if cats:
                item["categories"] = cats
            b_name = r["buyer_name"] or r["cur_buyer_name"]
            if isinstance(b_name, str) and b_name.strip():
                item["buyer_name"] = b_name.strip()[:512]
            winners_raw = [w.strip() for w in (r["cur_winner_names"] or ()) if isinstance(w, str) and w.strip()]
            if winners_raw:
                item["winners"] = winners_raw[:16]
            brands_raw = [b.strip() for b in (r["cur_brands"] or ()) if isinstance(b, str) and b.strip()]
            if brands_raw:
                item["brands"] = brands_raw[:16]
            if isinstance(r["project_stage"], str) and r["project_stage"].strip():
                p_stage = r["project_stage"].strip()[:64]
                if item["notice_type"] == "award" and p_stage in ("announced", "amended", "candidate_published"):
                    p_stage = "awarded"
                item["project_stage"] = p_stage
            if int(r["lot_count"] or 0) >= 1:
                item["lot_count"] = int(r["lot_count"])
            if int(r["lot_count"] or 0) == 1 and isinstance(r["lot_name"], str) and r["lot_name"].strip():
                item["lot_name"] = r["lot_name"].strip()[:512]
            items.append(item)
        return items

    def org_statistics_from_award_lines(
        self,
        org_ids: Sequence[str],
        *,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict:
        """Compute exact organization statistics directly from dom_award_lines (<15ms)."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        empty = {
            "distinct_notice_count": 0,
            "award_count": 0,
            "buyer_count": 0,
            "candidate_count": 0,
            "supplier_count": 0,
            "total_award_cny": 0.0,
            "solo_award_cny": 0.0,
            "consortium_award_cny": 0.0,
            "consortium_award_pro_rata_cny": 0.0,
            "consortium_attribution_mode": "full_contract_value",
            "total_budget_cny": 0.0,
            "roles_breakdown": {},
            "top_regions": [],
            "top_categories": [],
        }
        if not oids or not allowed_sources:
            return empty

        srcs = sorted(allowed_sources)
        cut_join = (
            "JOIN dom_fact_versions dv_cut ON dv_cut.fact_id = al.fact_id AND dv_cut.version = al.fact_version "
            if recorded_cutoff is not None else ""
        )
        cut_where = "AND dv_cut.recorded_at <= :cutoff " if recorded_cutoff is not None else ""
        q_params: dict = {"oids": oids, "sources": srcs}
        if recorded_cutoff is not None:
            q_params["cutoff"] = recorded_cutoff

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            row = conn.execute(
                text(f"""
                    WITH won_lots AS MATERIALIZED (
                        SELECT DISTINCT ON (COALESCE(al.cluster_id, al.fact_id), al.lot_key_norm)
                            COALESCE(al.cluster_id, al.fact_id) AS ckey,
                            al.fact_id,
                            al.winner_role,
                            al.consortium_size,
                            al.allocation_method,
                            al.full_lot_award_cny,
                            al.pro_rata_amount_cny,
                            al.effective_amount_cny,
                            al.region_code,
                            al.categories,
                            al.stage_rank,
                            al.published_at
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                          AND al.is_project_active = true
                          AND al.stage IN ('award', 'contract')
                          AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                        ORDER BY
                            COALESCE(al.cluster_id, al.fact_id),
                            al.lot_key_norm,
                            al.stage_rank DESC,
                            al.is_lead DESC,
                            al.full_lot_award_cny DESC NULLS LAST,
                            al.published_at DESC,
                            al.fact_id DESC,
                            al.line_id ASC
                    ),
                    buyer_lines AS MATERIALIZED (
                        SELECT al.fact_id, al.cluster_id, al.is_budget_active, al.budget_cny, al.max_price_cny,
                               al.is_project_active, al.stage, al.lot_key_norm, al.full_lot_award_cny,
                               al.region_code, al.categories, al.stage_rank, al.published_at
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.buyer_org_id = ANY(CAST(:oids AS text[]))
                          AND al.is_stage_active = true
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                        UNION ALL
                        SELECT al.fact_id, al.cluster_id, al.is_budget_active, al.budget_cny, al.max_price_cny,
                               al.is_project_active, al.stage, al.lot_key_norm, al.full_lot_award_cny,
                               al.region_code, al.categories, al.stage_rank, al.published_at
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.buyer_org_ids && CAST(:oids AS text[])
                          AND NOT (COALESCE(al.buyer_org_id, '') = ANY(CAST(:oids AS text[])))
                          AND al.is_stage_active = true
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                    ),
                    buyer_awarded_lots AS (
                        SELECT DISTINCT ON (COALESCE(cluster_id, fact_id), lot_key_norm)
                            full_lot_award_cny
                        FROM buyer_lines
                        WHERE is_project_active = true
                          AND stage IN ('award', 'contract')
                          AND full_lot_award_cny IS NOT NULL
                        ORDER BY
                            COALESCE(cluster_id, fact_id),
                            lot_key_norm,
                            stage_rank DESC,
                            full_lot_award_cny DESC NULLS LAST,
                            published_at DESC,
                            fact_id DESC
                    ),
                    cand_lines AS MATERIALIZED (
                        SELECT al.fact_id, COALESCE(al.cluster_id, al.fact_id) AS ckey,
                               al.region_code, al.categories, al.stage_rank, al.published_at
                        FROM dom_award_lines al
                        {cut_join}
                        WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                          AND al.is_stage_active = true
                          AND al.stage = 'candidate'
                          AND al.source_id = ANY(:sources)
                          {cut_where}
                    ),
                    won_agg AS (
                        SELECT
                            count(DISTINCT ckey)::bigint AS award_count,
                            count(DISTINCT ckey) FILTER (WHERE winner_role = 'supplier')::bigint AS supplier_count,
                            count(DISTINCT ckey) FILTER (WHERE winner_role = 'consortium_member')::bigint AS cons_cluster_count,
                            count(DISTINCT ckey) FILTER (WHERE winner_role IN ('winner', 'consortium_member'))::bigint AS winner_cluster_count,
                            COALESCE(sum(
                                CASE WHEN allocation_method = 'equal_split'
                                     THEN COALESCE(pro_rata_amount_cny, effective_amount_cny, full_lot_award_cny)
                                     ELSE full_lot_award_cny
                                END
                            ) FILTER (WHERE consortium_size = 1), 0) AS solo_award_cny,
                            COALESCE(sum(full_lot_award_cny) FILTER (WHERE consortium_size > 1), 0) AS consortium_award_cny,
                            COALESCE(sum(pro_rata_amount_cny) FILTER (WHERE consortium_size > 1), 0) AS consortium_award_pro_rata_cny
                        FROM won_lots
                    ),
                    buyer_agg AS (
                        SELECT
                            count(DISTINCT COALESCE(cluster_id, fact_id))::bigint AS buyer_count,
                            COALESCE(sum(COALESCE(budget_cny, max_price_cny)) FILTER (WHERE is_budget_active), 0) AS total_budget_cny,
                            COALESCE((SELECT sum(full_lot_award_cny) FROM buyer_awarded_lots), 0) AS total_procured_award_cny
                        FROM buyer_lines
                    ),
                    cand_agg AS (
                        SELECT count(DISTINCT ckey)::bigint AS candidate_count FROM cand_lines
                    ),
                    all_facts AS (
                        SELECT fact_id, ckey, region_code, categories, stage_rank, published_at FROM won_lots
                        UNION ALL
                        SELECT fact_id, COALESCE(cluster_id, fact_id) AS ckey, region_code, categories, stage_rank, published_at FROM buyer_lines
                        UNION ALL
                        SELECT fact_id, ckey, region_code, categories, stage_rank, published_at FROM cand_lines
                    ),
                    cluster_reg AS (
                        SELECT DISTINCT ON (ckey) ckey, region_code
                        FROM all_facts
                        WHERE region_code IS NOT NULL AND region_code <> '' AND region_code NOT IN ('000000', '100000')
                        ORDER BY ckey, stage_rank DESC, published_at DESC, fact_id DESC
                    ),
                    cluster_cats AS (
                        SELECT DISTINCT ckey, cat
                        FROM all_facts, unnest(categories) AS cat
                        WHERE cat IS NOT NULL AND cat <> ''
                    ),
                    top_reg AS (
                        SELECT array_agg(region_code ORDER BY cnt DESC, region_code ASC) AS regions
                        FROM (
                            SELECT region_code, count(*) AS cnt
                            FROM cluster_reg
                            GROUP BY region_code
                            ORDER BY cnt DESC, region_code ASC
                            LIMIT 10
                        ) r
                    ),
                    top_cat AS (
                        SELECT jsonb_agg(jsonb_build_object('cat', cat, 'cnt', cnt) ORDER BY cnt DESC, cat ASC) AS cats
                        FROM (
                            SELECT cat, count(*) AS cnt
                            FROM cluster_cats
                            GROUP BY cat
                            ORDER BY cnt DESC, cat ASC
                            LIMIT 10
                        ) c
                    )
                    SELECT
                        (SELECT count(DISTINCT fact_id)::bigint FROM all_facts) AS distinct_notice_count,
                        w.award_count,
                        w.supplier_count,
                        w.cons_cluster_count,
                        w.winner_cluster_count,
                        w.solo_award_cny,
                        w.consortium_award_cny,
                        w.consortium_award_pro_rata_cny,
                        b.buyer_count,
                        b.total_budget_cny,
                        b.total_procured_award_cny,
                        ca.candidate_count,
                        COALESCE(tr.regions, '{{}}'::text[]) AS top_regions,
                        COALESCE(tc.cats, '[]'::jsonb) AS top_categories,
                        ARRAY(SELECT DISTINCT fact_id FROM all_facts ORDER BY fact_id) AS fact_ids
                    FROM won_agg w, buyer_agg b, cand_agg ca, top_reg tr, top_cat tc
                """),
                q_params,
            ).mappings().one()

        solo = round(float(row["solo_award_cny"] or 0.0), 2)
        cons = round(float(row["consortium_award_cny"] or 0.0), 2)
        cons_pr = round(float(row["consortium_award_pro_rata_cny"] or 0.0), 2)
        total_aw = round(solo + cons, 2)
        aw_cnt = int(row["award_count"] or 0)
        sup_cnt = int(row["supplier_count"] or 0)
        win_cl_cnt = int(row["winner_cluster_count"] or 0)
        buy_cnt = int(row["buyer_count"] or 0)
        cand_cnt = int(row["candidate_count"] or 0)
        roles_breakdown: dict[str, int] = {}
        if win_cl_cnt > 0:
            roles_breakdown["winner"] = win_cl_cnt
        if buy_cnt > 0:
            roles_breakdown["buyer"] = buy_cnt
        if cand_cnt > 0:
            roles_breakdown["candidate"] = cand_cnt
        if sup_cnt > 0:
            roles_breakdown["supplier"] = sup_cnt

        return {
            "distinct_notice_count": int(row["distinct_notice_count"] or 0),
            "award_count": aw_cnt,
            "buyer_count": buy_cnt,
            "candidate_count": cand_cnt,
            "supplier_count": sup_cnt,
            "total_award_cny": total_aw,
            "solo_award_cny": solo,
            "consortium_award_cny": cons,
            "consortium_award_pro_rata_cny": cons_pr,
            "consortium_attribution_mode": "full_contract_value",
            "total_budget_cny": round(float(row["total_budget_cny"] or 0.0), 2),
            "total_procured_award_cny": round(float(row["total_procured_award_cny"] or 0.0), 2),
            "roles_breakdown": roles_breakdown,
            "top_regions": [str(x) for x in (row["top_regions"] or ()) if x][:10],
            "top_categories": self._rank_and_filter_categories(
                {
                    str(it["cat"]): int(it["cnt"])
                    for it in (row["top_categories"] or ())
                    if isinstance(it, dict) and it.get("cat")
                },
                int(row["distinct_notice_count"] or 0),
                limit=10,
            ),
            "fact_ids": [str(x) for x in (row["fact_ids"] or ()) if x],
        }

    _CONGLOMERATE_MEDICAL_OWNER_ORGS = frozenset({"飞利浦(中国)投资有限公司", "飞利浦（中国）投资有限公司"})
    _MEDICAL_SUBSIDIARY_ORG_RE = re.compile(r"医疗|医学|健康|生命科学|器械|诊断|影像")
    _MEDICAL_TERM_QUALIFIER_RE = re.compile(r"医疗|医学|健康|healthcare", re.IGNORECASE)
    _NON_MEDICAL_SUBSIDIARY_ORG_RE = re.compile(r"工业|自动化|软件|家电|照明|能源|电梯|电机|机电|轨道|交通|通讯|电子|风电|发电|电力|电网|燃气|涡轮|输变电")

    @staticmethod
    def _rank_and_filter_categories(
        cat_counts: dict[str, int],
        total_notices: int,
        *,
        limit: int = 32,
    ) -> list[str]:
        if not cat_counts:
            return []
        ranked = sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if total_notices >= 5:
            filtered = [(c, cnt) for c, cnt in ranked if not (cnt == 1 and cnt * 20 < total_notices)]
            if filtered:
                ranked = filtered
        return [c for c, _ in ranked[:limit]]

    @classmethod
    def _conglomerate_channel_mode(cls, org_name: str | None, brands: Sequence[str]) -> str | None:
        if not isinstance(org_name, str) or not org_name.strip():
            return None
        if not any(_canon.is_conglomerate_shared_brand(b) for b in brands):
            return None
        norm_org = re.sub(r"\s+", "", org_name.strip())
        if norm_org in cls._CONGLOMERATE_MEDICAL_OWNER_ORGS or cls._MEDICAL_SUBSIDIARY_ORG_RE.search(org_name):
            return "medical_only"
        if cls._NON_MEDICAL_SUBSIDIARY_ORG_RE.search(org_name):
            return "non_medical_only"
        return None

    @classmethod
    def _conglomerate_channel_sql(cls, fact_col: str, org_name: str | None, brands: Sequence[str]) -> str:
        mode = cls._conglomerate_channel_mode(org_name, brands)
        if mode == "medical_only":
            return (
                f"AND EXISTS (SELECT 1 FROM dom_award_lines al_cg WHERE al_cg.fact_id = {fact_col} "
                "AND al_cg.categories && ARRAY['medical_equipment','medical_consumables']::text[])"
            )
        if mode == "non_medical_only":
            return (
                f"AND NOT EXISTS (SELECT 1 FROM dom_award_lines al_cg WHERE al_cg.fact_id = {fact_col} "
                "AND cardinality(al_cg.categories) > 0 "
                "AND al_cg.categories <@ ARRAY['medical_equipment','medical_consumables']::text[])"
            )
        return ""

    def org_supplied_brands_from_award_lines(
        self,
        org_ids: Sequence[str],
        *,
        owner_brands: list[str] | tuple[str, ...],
        org_name: str | None = None,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict:
        """Return direct brand records and OEM channel summaries from dom_award_brand_lines + dom_award_lines."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        clean_owner_brands = [b.strip() for b in owner_brands if isinstance(b, str) and b.strip()][:16]
        if (not oids or not allowed_sources) and (not clean_owner_brands or recorded_cutoff is not None):
            return {"direct_rows": [], "channel_rows": []}

        srcs = sorted(allowed_sources)
        direct_rows: list[dict] = []
        direct_fids: set[str] = set()
        channel_rows: list[dict] = []
        abl_cut_join = (
            "JOIN dom_fact_versions dv_cut ON dv_cut.fact_id = abl.fact_id AND dv_cut.version = abl.fact_version "
            if recorded_cutoff is not None else ""
        )
        al_cut_join = (
            "JOIN dom_fact_versions dv_cut ON dv_cut.fact_id = al.fact_id AND dv_cut.version = al.fact_version "
            if recorded_cutoff is not None else ""
        )
        tb_cut_join = (
            "JOIN dom_fact_versions dv_tb ON dv_tb.fact_id = tb.fact_id AND dv_tb.version = tb.fact_version "
            if recorded_cutoff is not None else ""
        )
        cut_where = "AND dv_cut.recorded_at <= :cutoff " if recorded_cutoff is not None else ""
        tb_cut_where = "AND dv_tb.recorded_at <= :cutoff " if recorded_cutoff is not None else ""
        q_params: dict = {"oids": oids, "sources": srcs}
        if recorded_cutoff is not None:
            q_params["cutoff"] = recorded_cutoff

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if oids and allowed_sources:
                # 1a) Direct brand lines on active award / contract / single_source notices
                explicit_rows = conn.execute(
                    text(f"""
                        SELECT
                            abl.brand,
                            abl.fact_id,
                            abl.source_id,
                            abl.published_at,
                            abl.brand_evidence_ref,
                            COALESCE(
                                (SELECT al.categories FROM dom_award_lines al WHERE al.fact_id = abl.fact_id LIMIT 1),
                                '{{}}'::text[]
                            ) AS categories
                        FROM dom_award_brand_lines abl
                        {abl_cut_join}
                        WHERE abl.winner_org_ids && CAST(:oids AS text[])
                          AND abl.is_project_active = true
                          AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                          AND abl.source_id = ANY(:sources)
                          {cut_where}
                    """),
                    q_params,
                ).mappings().all()

                # 1b) Cluster tender-brand inheritance ONLY when the won award notice has 0 brand rows
                # and does NOT cross-contaminate multiple distinct winners on the same notice/lot.
                inherited_rows = conn.execute(
                    text(f"""
                        WITH won_no_brand AS MATERIALIZED (
                            SELECT DISTINCT ON (al.fact_id, al.lot_key_norm)
                                al.cluster_id,
                                al.fact_id,
                                al.lot_key_norm,
                                al.source_id,
                                al.published_at,
                                al.categories,
                                NOT EXISTS (
                                    SELECT 1 FROM dom_award_lines w2
                                    WHERE w2.fact_id = al.fact_id
                                      AND w2.winner_org_id IS DISTINCT FROM al.winner_org_id
                                ) AS is_single_winner_notice
                            FROM dom_award_lines al
                            {al_cut_join}
                            WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                              AND al.is_project_active = true
                              AND al.stage IN ('award', 'contract')
                              AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                              AND al.source_id = ANY(:sources)
                              {cut_where}
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_award_brand_lines self_abl
                                  WHERE self_abl.fact_id = al.fact_id
                                    AND self_abl.lot_key_norm = al.lot_key_norm
                              )
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_award_lines peer
                                  WHERE peer.fact_id = al.fact_id
                                    AND peer.lot_key_norm = al.lot_key_norm
                                    AND cardinality(peer.brands) > 0
                              )
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_award_lines lw
                                  WHERE lw.fact_id = al.fact_id
                                    AND lw.lot_key_norm = al.lot_key_norm
                                    AND lw.winner_org_id IS DISTINCT FROM al.winner_org_id
                              )
                            ORDER BY al.fact_id, al.lot_key_norm, al.line_id ASC
                        )
                        SELECT DISTINCT ON (tb.brand, w.fact_id)
                            tb.brand,
                            w.fact_id,
                            w.source_id,
                            w.published_at,
                            tb.brand_evidence_ref,
                            tb.fact_id AS tender_fact_id,
                            w.categories
                        FROM won_no_brand w
                        JOIN (
                            SELECT abl.cluster_id, abl.fact_id, abl.lot_key_norm, abl.brand,
                                   abl.brand_evidence_ref, abl.published_at, abl.fact_version, abl.source_id
                            FROM dom_award_brand_lines abl
                            WHERE abl.stage IN ('tender', 'candidate', 'award', 'contract')
                              AND (abl.is_stage_active = true OR abl.is_project_active = true)
                              AND abl.source_id = ANY(:sources)
                            UNION ALL
                            SELECT q.cluster_id, q.fact_id, q.lot_key_norm, q.brand_canonical AS brand,
                                   COALESCE(q.brand_evidence_ref, q.item_evidence_ref) AS brand_evidence_ref,
                                   q.published_at, q.fact_version, q.source_id
                            FROM dom_award_item_quotes q
                            WHERE q.brand_canonical IS NOT NULL AND q.brand_canonical <> ''
                              AND q.is_project_active = true
                              AND NOT q.is_content_dup
                              AND q.source_id = ANY(:sources)
                        ) tb
                          ON tb.cluster_id = w.cluster_id
                         AND tb.fact_id <> w.fact_id
                         AND (w.is_single_winner_notice OR (w.lot_key_norm IS NOT NULL AND tb.lot_key_norm = w.lot_key_norm))
                        {tb_cut_join}
                        {tb_cut_where}
                        ORDER BY tb.brand, w.fact_id, tb.published_at DESC
                    """),
                    q_params,
                ).mappings().all()

                seen_fact_brand: set[tuple[str, str]] = set()
                for row in [*explicit_rows, *inherited_rows]:
                    brand = row["brand"]
                    fid = str(row["fact_id"])
                    if not isinstance(brand, str) or not brand.strip():
                        continue
                    b_clean = brand.strip()
                    if (fid, b_clean) in seen_fact_brand:
                        continue
                    seen_fact_brand.add((fid, b_clean))
                    direct_rows.append({
                        "brand": b_clean,
                        "fact_id": fid,
                        "source_id": str(row["source_id"]),
                        "published_at": row["published_at"],
                        "evidence_ref": row["brand_evidence_ref"],
                        "fallback_content_fact_id": str(row.get("tender_fact_id") or fid),
                        "categories": [str(c) for c in (row["categories"] or ()) if c],
                    })
                    if b_clean in clean_owner_brands:
                        direct_fids.add(fid)

                # 1c) OEM own-brand fallback on direct won notices with zero extracted brands
                if clean_owner_brands:
                    fb_rows = conn.execute(
                        text(f"""
                            SELECT DISTINCT ON (al.fact_id)
                                al.fact_id,
                                al.source_id,
                                al.published_at,
                                COALESCE(al.winner_evidence_ref, al.amount_evidence_ref) AS ev_ref,
                                al.categories
                            FROM dom_award_lines al
                            {al_cut_join}
                            WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                              AND al.is_project_active = true
                              AND al.stage IN ('award', 'contract')
                              AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                              AND al.source_id = ANY(:sources)
                              {cut_where}
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_award_brand_lines peer WHERE peer.fact_id = al.fact_id
                              )
                            ORDER BY al.fact_id, al.line_id ASC
                        """),
                        q_params,
                    ).mappings().all()
                    for r in fb_rows:
                        fid = str(r["fact_id"])
                        if any(existing["fact_id"] == fid for existing in direct_rows):
                            continue
                        row_cats = [str(c) for c in (r["categories"] or ()) if c]
                        is_non_med_notice = bool(row_cats) and not ({"medical_equipment", "medical_consumables"} & set(row_cats))
                        conglom_mode = self._conglomerate_channel_mode(org_name, clean_owner_brands)
                        for own_b in clean_owner_brands:
                            if is_non_med_notice and (
                                any(("医疗" in o or "医学" in o) for o in _canon.brand_owner_orgs(own_b))
                                or conglom_mode == "medical_only"
                            ):
                                continue
                            if conglom_mode == "non_medical_only" and row_cats and not is_non_med_notice:
                                continue
                            if (fid, own_b) in seen_fact_brand:
                                continue
                            seen_fact_brand.add((fid, own_b))
                            direct_rows.append({
                                "brand": own_b,
                                "fact_id": fid,
                                "source_id": str(r["source_id"]),
                                "published_at": r["published_at"],
                                "evidence_ref": r["ev_ref"],
                                "fallback_content_fact_id": fid,
                                "categories": row_cats,
                            })
                            direct_fids.add(fid)

                # Resolve missing evidence_refs from dom_fact_versions in 1 tiny lookup if needed
                need_ev_fids = sorted({
                    r["fallback_content_fact_id"]
                    for r in direct_rows
                    if not (isinstance(r.get("evidence_ref"), str) and _STRICT_EV_ID_RE.fullmatch(r["evidence_ref"]))
                })
                if need_ev_fids:
                    ev_contents = {
                        str(sr["fact_id"]): sr["content"]
                        for sr in conn.execute(
                            text("""
                                SELECT df.id AS fact_id, dv.content
                                FROM dom_facts df
                                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                                WHERE df.id = ANY(CAST(:ids AS text[]))
                            """),
                            {"ids": need_ev_fids},
                        ).mappings().all()
                    }
                    for r in direct_rows:
                        if not (isinstance(r.get("evidence_ref"), str) and _STRICT_EV_ID_RE.fullmatch(r["evidence_ref"])):
                            content = ev_contents.get(r["fallback_content_fact_id"]) or {}
                            r["evidence_ref"] = _extract_brand_sample_evidence_ref(content, r["brand"]) or _first_valid_ev_ref(content)

            if clean_owner_brands and recorded_cutoff is None:
                excl_fids = sorted(direct_fids)
                excl_sql = "AND NOT (abl.fact_id = ANY(CAST(:excl_fids AS text[])))" if excl_fids else ""
                conglom_sql = self._conglomerate_channel_sql("abl.fact_id", org_name, clean_owner_brands)
                ch_params: dict = {"brands": clean_owner_brands}
                if excl_fids:
                    ch_params["excl_fids"] = excl_fids
                raw_ch = conn.execute(
                    text(f"""
                        SELECT
                            abl.brand,
                            abl.source_id,
                            count(DISTINCT abl.fact_id)::bigint AS notice_count,
                            COALESCE(sum(COALESCE(abl.award_amount_cny, abl.effective_amount_cny)), 0)::numeric(18, 2) AS channel_award_cny,
                            max(abl.published_at) AS latest_at,
                            (array_agg(abl.fact_id ORDER BY abl.published_at DESC, abl.fact_id DESC))[1] AS sample_notice_id,
                            (array_agg(abl.brand_evidence_ref ORDER BY abl.published_at DESC, abl.fact_id DESC) FILTER (WHERE abl.brand_evidence_ref IS NOT NULL))[1] AS sample_evidence_ref,
                            jsonb_agg(COALESCE(al_cats.cats, '{{}}'::text[])) AS cat_lists,
                            jsonb_agg(al_cats.reg) FILTER (WHERE al_cats.reg IS NOT NULL AND al_cats.reg <> '') AS region_list
                        FROM dom_award_brand_lines abl
                        LEFT JOIN LATERAL (
                            SELECT al.categories AS cats, al.province_code AS reg FROM dom_award_lines al WHERE al.fact_id = abl.fact_id LIMIT 1
                        ) al_cats ON true
                        WHERE abl.brand = ANY(CAST(:brands AS text[]))
                          AND abl.is_project_active = true
                          AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                          {excl_sql}
                          {conglom_sql}
                        GROUP BY abl.brand, abl.source_id
                        ORDER BY notice_count DESC, abl.brand ASC, abl.source_id ASC
                    """),
                    ch_params,
                ).mappings().all()

                need_ch_ev = sorted({
                    str(r["sample_notice_id"])
                    for r in raw_ch
                    if r["sample_notice_id"] and not (isinstance(r["sample_evidence_ref"], str) and _STRICT_EV_ID_RE.fullmatch(r["sample_evidence_ref"]))
                })
                ch_contents: dict[str, dict] = {}
                if need_ch_ev:
                    ch_contents = {
                        str(sr["fact_id"]): sr["content"]
                        for sr in conn.execute(
                            text("""
                                SELECT df.id AS fact_id, dv.content
                                FROM dom_facts df
                                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                                WHERE df.id = ANY(CAST(:ids AS text[]))
                            """),
                            {"ids": need_ch_ev},
                        ).mappings().all()
                        if isinstance(sr["content"], dict)
                    }
                for row in raw_ch:
                    b_str = str(row["brand"] or "").strip()
                    s_nid = row["sample_notice_id"]
                    s_ev = row["sample_evidence_ref"]
                    if not b_str or not isinstance(s_nid, str):
                        continue
                    if not (isinstance(s_ev, str) and _STRICT_EV_ID_RE.fullmatch(s_ev)):
                        s_ev = _extract_brand_sample_evidence_ref(ch_contents.get(s_nid) or {}, b_str) or _first_valid_ev_ref(ch_contents.get(s_nid))
                    if not (isinstance(s_ev, str) and _STRICT_EV_ID_RE.fullmatch(s_ev)):
                        continue
                    cat_counts: dict[str, int] = {}
                    for cat_arr in row["cat_lists"] or ():
                        if isinstance(cat_arr, list):
                            for c_code in cat_arr:
                                if isinstance(c_code, str) and c_code.strip():
                                    ck = c_code.strip()
                                    cat_counts[ck] = cat_counts.get(ck, 0) + 1
                    ch_notice_cnt = int(row["notice_count"] or 0)
                    cats = self._rank_and_filter_categories(cat_counts, ch_notice_cnt)
                    reg_counts: dict[str, int] = {}
                    for r_code in row.get("region_list") or ():
                        if isinstance(r_code, str) and r_code.strip():
                            rk = r_code.strip()
                            reg_counts[rk] = reg_counts.get(rk, 0) + 1
                    channel_rows.append({
                        "brand": b_str[:128],
                        "source_id": str(row["source_id"]),
                        "notice_count": ch_notice_cnt,
                        "channel_award_cny": float(row.get("channel_award_cny") or 0.0),
                        "latest_at": row["latest_at"],
                        "sample_notice_id": s_nid,
                        "sample_evidence_ref": s_ev,
                        "categories": cats,
                        "category_counts": cat_counts,
                        "region_counts": reg_counts,
                    })

                if channel_rows:
                    ch_src_params = {
                        **ch_params,
                        "vb": [r["brand"] for r in channel_rows],
                        "vs": [r["source_id"] for r in channel_rows],
                    }
                    raw_ch_src = conn.execute(
                        text(f"""
                            SELECT
                                abl.source_id,
                                count(DISTINCT abl.fact_id)::bigint AS distinct_notice_count
                            FROM dom_award_brand_lines abl
                            JOIN unnest(CAST(:vb AS text[]), CAST(:vs AS text[])) AS valid(brand, source_id)
                              ON valid.brand = abl.brand AND valid.source_id = abl.source_id
                            WHERE abl.brand = ANY(CAST(:brands AS text[]))
                              AND abl.is_project_active = true
                              AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                              {excl_sql}
                              {conglom_sql}
                            GROUP BY abl.source_id
                        """),
                        ch_src_params,
                    ).mappings().all()
                    channel_source_distinct_counts = {
                        str(r["source_id"]): int(r["distinct_notice_count"] or 0)
                        for r in raw_ch_src
                        if r["source_id"]
                    }
                else:
                    channel_source_distinct_counts = {}
            else:
                channel_source_distinct_counts = {}

        return {
            "direct_rows": direct_rows,
            "channel_rows": channel_rows,
            "channel_source_distinct_counts": channel_source_distinct_counts,
        }

    def org_summary_meta_from_award_lines(
        self,
        org_ids: Sequence[str],
        *,
        allowed_sources: frozenset[str],
        uscc: str | None = None,
        owner_brands: Sequence[str] = (),
        org_name: str | None = None,
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict:
        """Resolve existence, latest recorded_at, and grounded USCC evidence_ref from award/brand lines."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        srcs = sorted(s for s in allowed_sources if isinstance(s, str) and s)
        clean_owner_brands = sorted({b.strip() for b in owner_brands if isinstance(b, str) and b.strip()})
        if not clean_owner_brands and (not oids or not srcs):
            return {
                "has_rows": False,
                "latest_recorded_at": None,
                "uscc_evidence_ref": None,
                "channel_source_latest": {},
            }

        clean_uscc = uscc.strip().upper() if isinstance(uscc, str) and uscc.strip() else None
        cut_where = "AND dv.recorded_at <= :cutoff" if recorded_cutoff is not None else ""
        has_direct_rows = False
        latest_recorded_at: datetime | None = None
        uscc_ev: str | None = None
        channel_source_latest: dict[str, datetime] = {}

        has_won = False
        has_procured = False
        has_brands = False
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if oids and srcs:
                q_params: dict = {"oids": oids, "sources": srcs, "uscc": clean_uscc}
                if recorded_cutoff is not None:
                    q_params["cutoff"] = recorded_cutoff
                row = conn.execute(
                    text(f"""
                        WITH matched AS (
                            SELECT al.fact_id, al.fact_version, al.winner_uscc, al.buyer_uscc,
                                   al.winner_evidence_ref, al.observed_at,
                                   'won' AS m_kind,
                                   (cardinality(al.brands) > 0) AS m_has_brand
                            FROM dom_award_lines al
                            WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                              AND al.source_id = ANY(:sources)
                              AND al.superseded_reason IS DISTINCT FROM 'source_excluded'
                            UNION ALL
                            SELECT al.fact_id, al.fact_version, al.winner_uscc, al.buyer_uscc,
                                   al.winner_evidence_ref, al.observed_at,
                                   'procured' AS m_kind,
                                   false AS m_has_brand
                            FROM dom_award_lines al
                            WHERE al.buyer_org_id = ANY(CAST(:oids AS text[]))
                              AND al.source_id = ANY(:sources)
                              AND al.superseded_reason IS DISTINCT FROM 'source_excluded'
                            UNION ALL
                            SELECT al.fact_id, al.fact_version, al.winner_uscc, al.buyer_uscc,
                                   al.winner_evidence_ref, al.observed_at,
                                   'procured' AS m_kind,
                                   false AS m_has_brand
                            FROM dom_award_lines al
                            WHERE al.buyer_org_ids && CAST(:oids AS text[])
                              AND NOT (COALESCE(al.buyer_org_id, '') = ANY(CAST(:oids AS text[])))
                              AND al.source_id = ANY(:sources)
                              AND al.superseded_reason IS DISTINCT FROM 'source_excluded'
                        ),
                        filtered AS (
                            SELECT m.fact_id, m.fact_version, m.winner_uscc, m.buyer_uscc,
                                   m.winner_evidence_ref, m.observed_at, m.m_kind, m.m_has_brand, dv.recorded_at
                            FROM matched m
                            JOIN dom_fact_versions dv
                              ON dv.fact_id = m.fact_id AND dv.version = m.fact_version
                            WHERE 1=1 {cut_where}
                        ),
                        uscc_cand AS (
                            SELECT f.fact_id, f.fact_version, f.winner_evidence_ref, dv.content
                            FROM filtered f
                            JOIN dom_fact_versions dv
                              ON dv.fact_id = f.fact_id AND dv.version = f.fact_version
                            WHERE CAST(:uscc AS text) IS NOT NULL
                              AND (f.winner_uscc = :uscc OR f.buyer_uscc = :uscc)
                            ORDER BY f.observed_at DESC, f.recorded_at DESC, f.fact_id DESC
                            LIMIT 1
                        )
                        SELECT
                            (SELECT count(*)::bigint FROM filtered) AS row_cnt,
                            (SELECT bool_or(m_kind = 'won') FROM filtered) AS has_won,
                            (SELECT bool_or(m_kind = 'procured') FROM filtered) AS has_procured,
                            (SELECT bool_or(m_has_brand) FROM filtered) AS has_direct_brand,
                            (SELECT EXISTS(
                                SELECT 1 FROM dom_award_brand_lines abl
                                JOIN dom_fact_versions dv_abl
                                  ON dv_abl.fact_id = abl.fact_id AND dv_abl.version = abl.fact_version
                                WHERE abl.winner_org_ids && CAST(:oids AS text[])
                                  AND abl.is_project_active = true
                                  AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                                  AND abl.source_id = ANY(:sources)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_fact_retractions fr
                                      WHERE fr.fact_id = abl.fact_id AND fr.fact_version >= abl.fact_version
                                  )
                                  {"AND dv_abl.recorded_at <= :cutoff" if recorded_cutoff is not None else ""}
                            ) OR EXISTS(
                                SELECT 1 FROM dom_award_item_quotes q
                                JOIN dom_fact_versions dv_q
                                  ON dv_q.fact_id = q.fact_id AND dv_q.version = q.fact_version
                                WHERE q.winner_org_id = ANY(CAST(:oids AS text[]))
                                  AND q.brand_canonical IS NOT NULL AND q.brand_canonical <> ''
                                  AND q.is_project_active = true
                                  AND NOT q.is_content_dup
                                  AND q.source_id = ANY(:sources)
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_fact_retractions fr
                                      WHERE fr.fact_id = q.fact_id AND fr.fact_version >= q.fact_version
                                  )
                                  {"AND dv_q.recorded_at <= :cutoff" if recorded_cutoff is not None else ""}
                            ) OR EXISTS(
                                SELECT 1
                                FROM dom_award_lines w
                                JOIN dom_fact_versions dv_w
                                  ON dv_w.fact_id = w.fact_id AND dv_w.version = w.fact_version
                                WHERE w.winner_org_id = ANY(CAST(:oids AS text[]))
                                  AND w.is_project_active = true
                                  AND NOT w.is_content_dup
                                  AND w.stage IN ('award', 'contract')
                                  AND w.winner_role IN ('winner', 'consortium_member', 'supplier')
                                  AND w.source_id = ANY(:sources)
                                  AND w.cluster_id IS NOT NULL
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_fact_retractions fr
                                      WHERE fr.fact_id = w.fact_id AND fr.fact_version >= w.fact_version
                                  )
                                  {"AND dv_w.recorded_at <= :cutoff" if recorded_cutoff is not None else ""}
                                  AND NOT EXISTS (
                                      SELECT 1 FROM dom_award_lines lw
                                      WHERE lw.fact_id = w.fact_id
                                        AND lw.lot_key_norm = w.lot_key_norm
                                        AND lw.winner_org_id IS DISTINCT FROM w.winner_org_id
                                  )
                                  AND (
                                      EXISTS(
                                          SELECT 1 FROM dom_award_brand_lines abl2
                                          JOIN dom_fact_versions dv_abl2
                                            ON dv_abl2.fact_id = abl2.fact_id AND dv_abl2.version = abl2.fact_version
                                          WHERE abl2.cluster_id = w.cluster_id
                                            AND abl2.fact_id <> w.fact_id
                                            AND abl2.stage IN ('tender', 'candidate', 'award', 'contract')
                                            AND (abl2.is_stage_active = true OR abl2.is_project_active = true)
                                            AND abl2.source_id = ANY(:sources)
                                            AND (
                                                NOT EXISTS (
                                                    SELECT 1 FROM dom_award_lines w2
                                                    WHERE w2.fact_id = w.fact_id
                                                      AND w2.winner_org_id IS DISTINCT FROM w.winner_org_id
                                                )
                                                OR (w.lot_key_norm IS NOT NULL AND abl2.lot_key_norm = w.lot_key_norm)
                                            )
                                            AND NOT EXISTS (
                                                SELECT 1 FROM dom_fact_retractions fr
                                                WHERE fr.fact_id = abl2.fact_id AND fr.fact_version >= abl2.fact_version
                                            )
                                            {"AND dv_abl2.recorded_at <= :cutoff" if recorded_cutoff is not None else ""}
                                      )
                                      OR EXISTS(
                                          SELECT 1 FROM dom_award_item_quotes q2
                                          JOIN dom_fact_versions dv_q2
                                            ON dv_q2.fact_id = q2.fact_id AND dv_q2.version = q2.fact_version
                                          WHERE q2.cluster_id = w.cluster_id
                                            AND q2.fact_id <> w.fact_id
                                            AND q2.brand_canonical IS NOT NULL AND q2.brand_canonical <> ''
                                            AND q2.is_project_active = true
                                            AND NOT q2.is_content_dup
                                            AND q2.source_id = ANY(:sources)
                                            AND (
                                                NOT EXISTS (
                                                    SELECT 1 FROM dom_award_lines w2
                                                    WHERE w2.fact_id = w.fact_id
                                                      AND w2.winner_org_id IS DISTINCT FROM w.winner_org_id
                                                )
                                                OR (w.lot_key_norm IS NOT NULL AND q2.lot_key_norm = w.lot_key_norm)
                                            )
                                            AND NOT EXISTS (
                                                SELECT 1 FROM dom_fact_retractions fr
                                                WHERE fr.fact_id = q2.fact_id AND fr.fact_version >= q2.fact_version
                                            )
                                            {"AND dv_q2.recorded_at <= :cutoff" if recorded_cutoff is not None else ""}
                                      )
                                  )
                            )) AS has_abl_brand,
                            (SELECT max(recorded_at) FROM filtered) AS latest_recorded_at,
                            (SELECT winner_evidence_ref FROM uscc_cand) AS uscc_winner_ev,
                            (SELECT content FROM uscc_cand) AS uscc_content
                    """),
                    q_params,
                ).mappings().one()
                has_direct_rows = int(row["row_cnt"] or 0) > 0
                has_won = bool(row["has_won"])
                has_procured = bool(row["has_procured"])
                has_brands = bool(row["has_direct_brand"] or row["has_abl_brand"])
                latest_recorded_at = row["latest_recorded_at"]
                if clean_uscc:
                    content = row["uscc_content"] if isinstance(row["uscc_content"], dict) else None
                    if content is not None:
                        ev_map = _collect_uscc_evidence_refs(content)
                        cand_ev = ev_map.get(clean_uscc)
                        if isinstance(cand_ev, str) and _STRICT_EV_ID_RE.fullmatch(cand_ev):
                            uscc_ev = cand_ev
                    if uscc_ev is None:
                        w_ev = row["uscc_winner_ev"]
                        if isinstance(w_ev, str) and _STRICT_EV_ID_RE.fullmatch(w_ev):
                            uscc_ev = w_ev

            if clean_owner_brands:
                ch_params: dict = {"owner_brands": clean_owner_brands}
                if recorded_cutoff is not None:
                    ch_params["cutoff"] = recorded_cutoff
                conglom_sql = self._conglomerate_channel_sql("abl.fact_id", org_name, clean_owner_brands)
                ch_rows = conn.execute(
                    text(f"""
                        SELECT abl.source_id, max(dv.recorded_at) AS latest_recorded_at
                        FROM dom_award_brand_lines abl
                        JOIN dom_fact_versions dv
                          ON dv.fact_id = abl.fact_id AND dv.version = abl.fact_version
                        WHERE abl.brand = ANY(CAST(:owner_brands AS text[]))
                          AND abl.is_project_active = true
                          AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                          {cut_where}
                          {conglom_sql}
                        GROUP BY abl.source_id
                    """),
                    ch_params,
                ).mappings().all()
                for cr in ch_rows:
                    sid = cr["source_id"]
                    if isinstance(sid, str) and sid and cr["latest_recorded_at"] is not None:
                        channel_source_latest[sid] = cr["latest_recorded_at"]

        has_rows = has_direct_rows
        for sid, dt in channel_source_latest.items():
            if sid in allowed_sources:
                has_rows = True
                has_brands = True
                if latest_recorded_at is None or dt > latest_recorded_at:
                    latest_recorded_at = dt

        return {
            "has_rows": has_rows,
            "latest_recorded_at": latest_recorded_at,
            "uscc_evidence_ref": uscc_ev,
            "channel_source_latest": channel_source_latest,
            "section_availability": {
                "won_history": "available" if has_won else "empty",
                "procured_history": "available" if has_procured else "empty",
                "supplied_brands": "available" if has_brands else "empty",
            },
        }

    def org_later_count_from_award_lines(
        self,
        org_ids: Sequence[str],
        *,
        section: str,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime,
        deadline=None,
    ) -> int:
        """Count distinct notices recorded strictly after recorded_cutoff for known_at dossiers."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        oids = sorted({o for o in org_ids if isinstance(o, str) and o})
        if not oids or not allowed_sources:
            return 0

        srcs = sorted(allowed_sources)
        if section == "won_history":
            branch_sql = """
                SELECT al.fact_id
                FROM dom_award_lines al
                JOIN dom_fact_versions dv ON dv.fact_id = al.fact_id AND dv.version = al.fact_version
                WHERE al.winner_org_id = ANY(CAST(:oids AS text[]))
                  AND al.is_project_active = true
                  AND al.stage IN ('award', 'contract')
                  AND al.winner_role IN ('winner', 'consortium_member', 'supplier')
                  AND al.source_id = ANY(:sources)
                  AND dv.recorded_at > :cutoff
            """
        elif section == "procured_history":
            branch_sql = """
                SELECT al.fact_id
                FROM dom_award_lines al
                JOIN dom_fact_versions dv ON dv.fact_id = al.fact_id AND dv.version = al.fact_version
                WHERE al.buyer_org_id = ANY(CAST(:oids AS text[]))
                  AND al.is_stage_active = true
                  AND al.source_id = ANY(:sources)
                  AND dv.recorded_at > :cutoff
                UNION ALL
                SELECT al.fact_id
                FROM dom_award_lines al
                JOIN dom_fact_versions dv ON dv.fact_id = al.fact_id AND dv.version = al.fact_version
                WHERE al.buyer_org_ids && CAST(:oids AS text[])
                  AND NOT (COALESCE(al.buyer_org_id, '') = ANY(CAST(:oids AS text[])))
                  AND al.is_stage_active = true
                  AND al.source_id = ANY(:sources)
                  AND dv.recorded_at > :cutoff
            """
        else:
            branch_sql = """
                SELECT abl.fact_id
                FROM dom_award_brand_lines abl
                JOIN dom_fact_versions dv ON dv.fact_id = abl.fact_id AND dv.version = abl.fact_version
                WHERE abl.winner_org_ids && CAST(:oids AS text[])
                  AND abl.is_project_active = true
                  AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                  AND abl.source_id = ANY(:sources)
                  AND dv.recorded_at > :cutoff
            """

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            cnt = conn.execute(
                text(f"SELECT count(DISTINCT fact_id)::bigint FROM ({branch_sql}) s"),
                {"oids": oids, "sources": srcs, "cutoff": recorded_cutoff},
            ).scalar_one()
        return int(cnt or 0)

    def org_mention_facts_batch(
        self,
        pairs: list[tuple[str, int]],
        *,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict[str, dict]:
        """Batch-read rights-verified notice summaries for organization mention enrichment."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        if not pairs or not allowed_sources:
            return {}
        ids, vers = self._normalize_fact_version_pairs(pairs)
        if not ids:
            return {}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            has_cur, has_clusters = self._detect_read_tables(conn)
            cur_cols = (
                "c.project_id, c.published_at AS cur_published_at, "
                "c.published_at_source AS cur_pub_src, c.published_at_estimated AS cur_pub_est, "
                "c.first_observed_at AS cur_first_obs"
                if has_cur
                else "CAST(NULL AS text) AS project_id, CAST(NULL AS timestamptz) AS cur_published_at, "
                "CAST(NULL AS text) AS cur_pub_src, CAST(NULL AS boolean) AS cur_pub_est, "
                "CAST(NULL AS timestamptz) AS cur_first_obs"
            )
            cluster_cols = (
                ", pcm.cluster_id, nck.source_tier, nck.is_content_dup, nck.completeness_score"
                if has_clusters
                else ", CAST(NULL AS text) AS cluster_id, CAST(NULL AS smallint) AS source_tier, "
                "CAST(NULL AS boolean) AS is_content_dup, CAST(NULL AS smallint) AS completeness_score"
            )
            cur_join = (
                "LEFT JOIN dom_proc_notices_current c ON c.fact_id = df.id AND c.current_version = dv.version"
                if has_cur
                else ""
            )
            cluster_join = (
                "LEFT JOIN dom_project_cluster_members pcm ON pcm.fact_id = df.id "
                "LEFT JOIN dom_notice_canonical_keys nck ON nck.fact_id = df.id"
                if has_clusters
                else ""
            )
            rows = conn.execute(
                text(f"""
                    WITH targets AS (
                        SELECT id AS fact_id, ver AS fact_version
                        FROM UNNEST(CAST(:ids AS text[]), CAST(:vers AS bigint[])) AS t(id, ver)
                    )
                    SELECT df.id AS fact_id, df.source_id, dv.version AS fact_version, dv.recorded_at, dv.content,
                           {cur_cols}
                           {cluster_cols}
                    FROM targets t
                    JOIN dom_facts df ON df.id = t.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = t.fact_version
                    {cur_join}
                    {cluster_join}
                    WHERE df.info_domain = 'INF-PROC'
                      AND df.object_type = 'tendering.notice'
                      AND df.source_id = ANY(:sources)
                      AND dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                      AND (CAST(:cutoff AS timestamptz) IS NULL OR dv.recorded_at <= :cutoff)
                      AND (CAST(:cutoff AS timestamptz) IS NOT NULL OR df.current_version = dv.version)
                      AND (CAST(:cutoff AS timestamptz) IS NOT NULL OR NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = df.id AND fr.fact_version >= dv.version
                      ))
                """),
                {"ids": ids, "vers": vers, "sources": sorted(allowed_sources), "cutoff": recorded_cutoff},
            ).mappings().all()

        out: dict[str, dict] = {}
        for row in rows:
            item = _build_full_org_mention_item(row, recorded_cutoff=recorded_cutoff)
            if item is not None:
                out[row["fact_id"]] = item
        return out

    def project_tender_brands_batch(
        self,
        project_ids: list[str],
        *,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict[str, list[str]]:
        """Return deduplicated brands extracted from sibling notices within the same pp_ projects."""
        pids = sorted({pid for pid in project_ids if isinstance(pid, str) and pid.startswith("pp_")})
        if not pids or not allowed_sources:
            return {}
        out: dict[str, list[str]] = {}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if recorded_cutoff is None:
                rows = conn.execute(
                    text("""
                        SELECT cur.project_id, cur.brands
                        FROM dom_proc_notices_current cur
                        WHERE cur.project_id = ANY(:pids)
                          AND cur.source_id = ANY(:sources)
                          AND cur.brands IS NOT NULL
                          AND cardinality(cur.brands) > 0
                    """),
                    {"pids": pids, "sources": sorted(allowed_sources)},
                ).all()
                for pid_val, brands_arr in rows:
                    if not isinstance(pid_val, str) or not brands_arr:
                        continue
                    bucket = out.setdefault(pid_val, [])
                    for b in brands_arr:
                        if isinstance(b, str) and b and b not in bucket and len(bucket) < 32:
                            bucket.append(b)
            if not out:
                dep_rows = conn.execute(
                    text("""
                        SELECT DISTINCT ON (d.project_id, df.id)
                               d.project_id, mv.content AS content
                        FROM dom_project_dependencies d
                        JOIN dom_facts df ON df.id = d.notice_id
                        JOIN dom_fact_versions mv ON mv.fact_id = df.id
                        WHERE d.project_id = ANY(:pids)
                          AND df.source_id = ANY(:sources)
                          AND (CAST(:cutoff AS timestamptz) IS NULL OR mv.recorded_at <= :cutoff)
                          AND (CAST(:cutoff AS timestamptz) IS NOT NULL OR NOT EXISTS (
                              SELECT 1 FROM dom_fact_retractions fr
                              WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                          ))
                        ORDER BY d.project_id, df.id, mv.version DESC
                    """),
                    {"pids": pids, "sources": sorted(allowed_sources), "cutoff": recorded_cutoff},
                ).all()
                for pid_val, content in dep_rows:
                    if not isinstance(pid_val, str) or not isinstance(content, dict):
                        continue
                    meta = extract_search_metadata_fields(content)
                    bucket = out.setdefault(pid_val, [])
                    for b in meta.get("brands") or ():
                        if isinstance(b, str) and b and b not in bucket and len(bucket) < 32:
                            bucket.append(b)
        return out

    def evidence_context(self, source_id: str, source_key: str, *, deadline=None) -> dict | None:
        """Read-only lookup of linked notice/project metadata for an already-admitted evidence ref."""
        context = reqctx.current()
        context.validate()
        if not context.purpose or (
            self.provenance is None
            and self.allowed is None
            and self.authorize is None
            and self._collect_requirements is None
        ):
            raise PermissionError("未装配来源权利判定或缺少用途")
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            row = conn.execute(
                text("""
                    SELECT f.id AS notice_id, c.project_id, c.title, c.region_code
                    FROM dom_facts f
                    LEFT JOIN dom_proc_notices_current c ON c.fact_id = f.id
                    WHERE f.info_domain = 'INF-PROC'
                      AND f.object_type = 'tendering.notice'
                      AND f.source_id = :source_id
                      AND f.source_key = :source_key
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                      )
                    ORDER BY f.ordinal ASC
                    LIMIT 1
                """),
                {"source_id": source_id, "source_key": source_key},
            ).mappings().first()
            if row is None and isinstance(source_key, str) and source_key.startswith("boq:"):
                att_sha = source_key[4:].strip().lower()
                if len(att_sha) == 64:
                    row = conn.execute(
                        text("""
                            SELECT q.fact_id AS notice_id,
                                   COALESCE(q.project_id, c.project_id) AS project_id,
                                   COALESCE(c.title, q.item_name) AS title,
                                   COALESCE(q.region_code, c.region_code) AS region_code
                            FROM dom_award_item_quotes q
                            LEFT JOIN dom_proc_notices_current c ON c.fact_id = q.fact_id
                            WHERE q.source_id = :source_id
                              AND q.attachment_sha256 = :sha
                            ORDER BY q.published_at DESC NULLS LAST, q.quote_id DESC
                            LIMIT 1
                        """),
                        {"source_id": source_id, "sha": att_sha},
                    ).mappings().first()
            if row is None:
                return None
            out: dict = {}
            if isinstance(row["notice_id"], str) and row["notice_id"].startswith("ntc_"):
                out["notice_id"] = row["notice_id"]
            if isinstance(row["project_id"], str) and row["project_id"].startswith("pp_"):
                out["object_id"] = row["project_id"]
            if isinstance(row["region_code"], str) and len(row["region_code"]) == 6 and row["region_code"].isdigit():
                out["region_code"] = row["region_code"]
            if isinstance(row["title"], str) and row["title"].strip():
                out["source_title"] = row["title"].strip()
            return out or None

    def bid_result_units(self, fact_id: str, basis: Basis, *, version: int | None = None, deadline=None) -> Page:
        self._require_access()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            fact = self._select_fact(conn, fact_id, basis, version, deadline=deadline)
            context = self._topic_context(conn, fact, basis, deadline=deadline) if fact else None
            return Page(basis, tuple(bid_result_units(fact, context)) if fact is not None else ())

    def fact_units(self, fact_id: str, basis: Basis, *, version: int | None = None, deadline=None) -> Page:
        self._require_access()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            fact = self._select_fact(conn, fact_id, basis, version, deadline=deadline)
            if fact is None:
                return Page(basis, ())
            notice_type = fact.get("notice_type")
            if notice_type in ("award", "candidate"):
                topic_ctx = self._topic_context(conn, fact, basis, deadline=deadline)
                return Page(basis, tuple(fact_units(fact, topic_context=topic_ctx)))
            if notice_type not in _OPPORTUNITY_NOTICE_MAP and notice_type not in _LIFECYCLE_WATCH_NOTICE_TYPES:
                return Page(basis, ())
            project_ctx = self._opportunity_project_context(conn, fact, basis, deadline=deadline)
            return Page(basis, tuple(fact_units(fact, project_context=project_ctx)))

    def brand_matches_summary(
        self,
        terms: list[str] | tuple[str, ...],
        *,
        limit: int = 5,
        deadline=None,
    ) -> list[dict]:
        """Aggregate public notice counts and sample notice metadata grouped by (brand, source_id)."""
        from miaoqia.sdk.canon import classify_brand, extract_brands_from_text

        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("未装配来源权利判定或缺少用途")
        if type(limit) is not int or not (1 <= limit <= 20):
            raise ValueError("limit must be in [1, 20]")

        matched_brands: list[str] = []
        matched_alias_by_brand: dict[str, str] = {}
        seen_brands: set[str] = set()
        med_scoped_brands: set[str] = set()
        for raw_term in terms:
            if not isinstance(raw_term, str):
                continue
            cleaned = raw_term.strip()
            if not cleaned:
                continue
            has_med_qual = bool(self._MEDICAL_TERM_QUALIFIER_RE.search(cleaned))
            for is_med in (True, False):
                bcls = classify_brand(cleaned, is_medical=is_med)
                if bcls.tier == "A" and bcls.canonical:
                    matched_alias_by_brand.setdefault(bcls.canonical, cleaned[:128])
                    if has_med_qual and _canon.is_conglomerate_shared_brand(bcls.canonical):
                        med_scoped_brands.add(bcls.canonical)
                    if bcls.canonical not in seen_brands:
                        seen_brands.add(bcls.canonical)
                        matched_brands.append(bcls.canonical)
                for b in extract_brands_from_text(cleaned, is_medical=is_med, strong_only=False):
                    if not b:
                        continue
                    matched_alias_by_brand.setdefault(b, cleaned[:128])
                    if has_med_qual and _canon.is_conglomerate_shared_brand(b):
                        med_scoped_brands.add(b)
                    if b not in seen_brands:
                        seen_brands.add(b)
                        matched_brands.append(b)
        if not matched_brands:
            return []
        matched_brands = matched_brands[:limit]
        med_brands = sorted(med_scoped_brands & set(matched_brands))
        abl_med_sql = (
            "AND (NOT (abl.brand = ANY(CAST(:med_brands AS text[]))) OR EXISTS ("
            "SELECT 1 FROM dom_award_lines al_cg WHERE al_cg.fact_id = abl.fact_id "
            "AND al_cg.categories && ARRAY['medical_equipment','medical_consumables']::text[]))"
            if med_brands else ""
        )
        fb_med_sql = (
            "AND (NOT (b.brand = ANY(CAST(:med_brands AS text[]))) "
            "OR c.categories && ARRAY['medical_equipment','medical_consumables']::text[])"
            if med_brands else ""
        )
        q_params: dict = {"brands": matched_brands}
        if med_brands:
            q_params["med_brands"] = med_brands

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    WITH unified AS (
                        SELECT
                            abl.brand AS brand,
                            abl.source_id AS source_id,
                            abl.fact_id AS fact_id,
                            (
                                abl.is_project_active = true
                                AND (abl.stage IN ('award', 'contract') OR abl.notice_type = 'single_source')
                            ) AS is_award,
                            abl.published_at AS published_at,
                            COALESCE(al_cats.cats, '{{}}'::text[]) AS cats
                        FROM dom_award_brand_lines abl
                        LEFT JOIN LATERAL (
                            SELECT al.categories AS cats FROM dom_award_lines al WHERE al.fact_id = abl.fact_id LIMIT 1
                        ) al_cats ON true
                        WHERE abl.brand = ANY(CAST(:brands AS text[]))
                          AND abl.is_stage_active = true
                          {abl_med_sql}
                        UNION
                        SELECT
                            b.brand AS brand,
                            c.source_id AS source_id,
                            c.fact_id AS fact_id,
                            (c.notice_type IN ('award', 'contract', 'single_source')) AS is_award,
                            COALESCE(c.published_at, c.observed_at) AS published_at,
                            COALESCE(c.categories, '{{}}'::text[]) AS cats
                        FROM dom_proc_notices_current c
                        CROSS JOIN LATERAL unnest(c.brands) AS b(brand)
                        WHERE c.brands && CAST(:brands AS text[])
                          AND b.brand = ANY(CAST(:brands AS text[]))
                          {fb_med_sql}
                    )
                    SELECT
                        u.brand AS brand,
                        u.source_id AS source_id,
                        count(DISTINCT u.fact_id)::bigint AS notice_count,
                        count(DISTINCT u.fact_id) FILTER (WHERE u.is_award)::bigint AS award_notice_count,
                        max(u.published_at) AS latest_at,
                        (array_agg(u.fact_id ORDER BY u.published_at DESC, u.fact_id DESC))[1] AS sample_notice_id,
                        jsonb_agg(u.cats) FILTER (WHERE cardinality(u.cats) > 0) AS cat_lists
                    FROM unified u
                    GROUP BY u.brand, u.source_id
                    ORDER BY notice_count DESC, u.brand ASC, u.source_id ASC
                """),
                q_params,
            ).mappings().all()

        out: list[dict] = []
        for row in rows:
            brand = row["brand"]
            if not isinstance(brand, str) or not brand.strip():
                continue
            cat_counts: dict[str, int] = {}
            for cat_arr in row["cat_lists"] or ():
                if isinstance(cat_arr, list):
                    for c_code in cat_arr:
                        if isinstance(c_code, str) and c_code.strip():
                            ck = c_code.strip()
                            cat_counts[ck] = cat_counts.get(ck, 0) + 1
            notice_cnt = int(row["notice_count"] or 0)
            cats = self._rank_and_filter_categories(cat_counts, notice_cnt)
            entry: dict = {
                "brand": brand.strip()[:128],
                "source_id": row["source_id"],
                "notice_count": notice_cnt,
                "award_notice_count": int(row["award_notice_count"] or 0),
                "latest_at": row["latest_at"],
                "sample_notice_id": row["sample_notice_id"],
                "categories": cats,
            }
            if brand in matched_alias_by_brand and matched_alias_by_brand[brand] != entry["brand"]:
                entry["matched_alias"] = matched_alias_by_brand[brand]
            out.append(entry)
        return out

    def brand_channel_summary(
        self,
        brands: list[str] | tuple[str, ...],
        *,
        exclude_fact_ids: list[str] | tuple[str, ...] = (),
        deadline=None,
    ) -> list[dict]:
        """Aggregate channel award/contract/single-source notices for canonical OEM owner brands."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("未装配来源权利判定或缺少用途")

        brand_list: list[str] = []
        seen_brands: set[str] = set()
        for raw_b in brands:
            if isinstance(raw_b, str) and raw_b.strip():
                clean_b = raw_b.strip()
                if clean_b not in seen_brands:
                    seen_brands.add(clean_b)
                    brand_list.append(clean_b)
                    if len(brand_list) >= 16:
                        break
        if not brand_list:
            return []

        excl_ids = [fid for fid in dict.fromkeys(exclude_fact_ids) if isinstance(fid, str) and fid.startswith("ntc_")]
        excl_sql = "AND NOT (c.fact_id = ANY(CAST(:exclude_ids AS text[])))" if excl_ids else ""
        params: dict = {"brands": brand_list}
        if excl_ids:
            params["exclude_ids"] = excl_ids

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"""
                    SELECT
                        b.brand AS brand,
                        c.source_id AS source_id,
                        count(DISTINCT c.fact_id)::bigint AS notice_count,
                        count(DISTINCT c.fact_id) FILTER (WHERE c.notice_type IN ('award', 'contract'))::bigint AS award_notice_count,
                        max(COALESCE(c.published_at, c.observed_at)) AS latest_at,
                        (array_agg(c.fact_id ORDER BY COALESCE(c.published_at, c.observed_at) DESC, c.fact_id DESC))[1] AS sample_notice_id,
                        jsonb_agg(c.categories) FILTER (WHERE cardinality(c.categories) > 0) AS cat_lists
                    FROM dom_proc_notices_current c
                    JOIN dom_facts df ON df.id = c.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    CROSS JOIN LATERAL unnest(c.brands) AS b(brand)
                    WHERE c.brands && CAST(:brands AS text[])
                      AND b.brand = ANY(CAST(:brands AS text[]))
                      AND c.notice_type IN ('award', 'contract', 'single_source')
                      AND df.info_domain = 'INF-PROC'
                      AND df.object_type = 'tendering.notice'
                      AND dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                      {excl_sql}
                    GROUP BY b.brand, c.source_id
                    ORDER BY notice_count DESC, b.brand ASC, c.source_id ASC
                """),
                params,
            ).mappings().all()

            sample_ids = sorted({
                r["sample_notice_id"]
                for r in rows
                if isinstance(r["sample_notice_id"], str) and r["sample_notice_id"].startswith("ntc_")
            })
            fact_contents: dict[str, dict] = {}
            if sample_ids:
                s_rows = conn.execute(
                    text("""
                        SELECT df.id AS fact_id, dv.content AS content
                        FROM dom_facts df
                        JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                        WHERE df.id = ANY(CAST(:ids AS text[]))
                          AND df.info_domain = 'INF-PROC'
                          AND df.object_type = 'tendering.notice'
                          AND dv.content->>'classification' = 'public'
                          AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                    """),
                    {"ids": sample_ids},
                ).mappings().all()
                for sr in s_rows:
                    if isinstance(sr["fact_id"], str) and isinstance(sr["content"], dict):
                        fact_contents[sr["fact_id"]] = sr["content"]

        out: list[dict] = []
        for row in rows:
            brand = row["brand"]
            sample_id = row["sample_notice_id"]
            if not isinstance(brand, str) or not brand.strip() or not isinstance(sample_id, str):
                continue
            sample_ev = _extract_brand_sample_evidence_ref(fact_contents.get(sample_id) or {}, brand.strip())
            if not sample_ev:
                continue
            cats: list[str] = []
            seen_cats: set[str] = set()
            for cat_arr in row["cat_lists"] or ():
                if isinstance(cat_arr, list):
                    for c_code in cat_arr:
                        if isinstance(c_code, str) and c_code.strip() and c_code not in seen_cats:
                            seen_cats.add(c_code)
                            cats.append(c_code.strip())
                            if len(cats) >= 32:
                                break
                if len(cats) >= 32:
                    break
            out.append({
                "brand": brand.strip()[:128],
                "source_id": row["source_id"],
                "notice_count": int(row["notice_count"] or 0),
                "latest_at": row["latest_at"],
                "sample_notice_id": sample_id,
                "sample_evidence_ref": sample_ev,
                "categories": cats,
            })
        return out

    @staticmethod
    def _escape_like_pattern(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @classmethod
    def _build_award_item_where(
        cls,
        *,
        query: str | None = None,
        brand: str | None = None,
        model: str | None = None,
        category: str | None = None,
        region: str | None = None,
        buyer: str | None = None,
        winner: str | None = None,
        unit: str | None = None,
        tax_regime: str | None = None,
        quote_sources: Sequence[str] | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        comparable_only: bool = False,
        include_unpriced: bool = False,
    ) -> tuple[str, dict]:
        clauses = ["q.is_project_active = true", "q.is_stage_active = true", "NOT q.is_content_dup"]
        params: dict = {}
        excluded = sorted(load_default_excluded_sources())
        if excluded:
            params["excluded_sources"] = excluded
            clauses.append("q.source_id <> ALL(CAST(:excluded_sources AS text[]))")

        if isinstance(query, str) and query.strip():
            q_clean = query.strip()
            _sku_syns: dict[str, tuple[str, ...]] = {
                "mri": ("磁共振", "核磁"),
                "磁共振": ("MRI", "核磁"),
                "ct": ("计算机断层", "CT"),
                "彩超": ("彩色多普勒超声", "超声诊断"),
                "笔记本": ("便携式计算机", "笔记本电脑"),
                "笔记本电脑": ("便携式计算机", "笔记本"),
                "台式机": ("台式计算机", "台式电脑"),
                "台式电脑": ("台式计算机", "台式机"),
                "发光免疫": ("化学发光", "免疫分析"),
                "化学发光": ("发光免疫",),
            }
            syn_alts = _sku_syns.get(q_clean.lower(), ())
            if re.fullmatch(r"[A-Za-z0-9]{1,3}", q_clean):
                # Strict non-hyphen boundary on product-name and brand columns only so
                # hyphenated model prefixes like CT-3Y04 (folding cot) never pollute CT.
                params["q_re"] = f"(^|[^A-Za-z0-9_-]){re.escape(q_clean)}([^A-Za-z0-9_-]|$)"
                tok_clause = (
                    "(q.item_name_norm ~* :q_re "
                    "OR q.item_name ~* :q_re "
                    "OR q.brand_canonical ~* :q_re "
                    "OR q.brand_raw ~* :q_re)"
                )
                if syn_alts:
                    syn_clauses = [tok_clause]
                    for s_idx, alt in enumerate(syn_alts):
                        pk = f"q_syn_{s_idx}"
                        params[pk] = f"%{cls._escape_like_pattern(alt)}%"
                        syn_clauses.append(
                            f"(q.item_name_norm ILIKE :{pk} ESCAPE '\\' OR q.item_name ILIKE :{pk} ESCAPE '\\')"
                        )
                    clauses.append("(" + " OR ".join(syn_clauses) + ")")
                else:
                    clauses.append(tok_clause)
            else:
                q_pat = f"%{cls._escape_like_pattern(q_clean)}%"
                params["q_pat"] = q_pat
                base_clause = (
                    "(q.item_name_norm ILIKE :q_pat ESCAPE '\\' "
                    "OR q.item_name ILIKE :q_pat ESCAPE '\\' "
                    "OR q.brand_canonical ILIKE :q_pat ESCAPE '\\' "
                    "OR q.brand_raw ILIKE :q_pat ESCAPE '\\' "
                    "OR q.model_norm ILIKE :q_pat ESCAPE '\\' "
                    "OR q.model_raw ILIKE :q_pat ESCAPE '\\' "
                    "OR q.spec_raw ILIKE :q_pat ESCAPE '\\')"
                )
                if syn_alts:
                    syn_clauses = [base_clause]
                    for s_idx, alt in enumerate(syn_alts):
                        pk = f"q_syn_{s_idx}"
                        params[pk] = f"%{cls._escape_like_pattern(alt)}%"
                        syn_clauses.append(
                            f"(q.item_name_norm ILIKE :{pk} ESCAPE '\\' OR q.item_name ILIKE :{pk} ESCAPE '\\')"
                        )
                    clauses.append("(" + " OR ".join(syn_clauses) + ")")
                else:
                    clauses.append(base_clause)

        if isinstance(brand, str) and brand.strip():
            b_clean = brand.strip()
            brand_terms_set: set[str] = set()
            for is_med in (False, True):
                canon_b = _canon.normalize_brand(b_clean, is_medical=is_med)
                if canon_b:
                    brand_terms_set.add(canon_b)
                for alias in _canon.expand_brand_aliases(b_clean, is_medical=is_med):
                    if alias:
                        brand_terms_set.add(alias)
            params["brand_terms"] = sorted(brand_terms_set) if brand_terms_set else [b_clean]
            params["brand_pat"] = f"%{cls._escape_like_pattern(b_clean)}%"
            clauses.append(
                "(q.brand_canonical = ANY(CAST(:brand_terms AS text[])) "
                "OR q.brand_raw ILIKE :brand_pat ESCAPE '\\')"
            )

        if isinstance(model, str) and model.strip():
            m_clean = model.strip()
            m_norm = normalize_model(m_clean)
            params["model_raw_pat"] = f"%{cls._escape_like_pattern(m_clean)}%"
            if m_norm:
                params["model_norm"] = m_norm
                params["model_norm_pat"] = f"%{cls._escape_like_pattern(m_norm)}%"
                clauses.append(
                    "(q.model_norm = :model_norm "
                    "OR q.model_norm ILIKE :model_norm_pat ESCAPE '\\' "
                    "OR q.model_raw ILIKE :model_raw_pat ESCAPE '\\')"
                )
            else:
                clauses.append("q.model_raw ILIKE :model_raw_pat ESCAPE '\\'")

        if isinstance(category, str) and category.strip():
            cat_clean = category.strip()
            params["cat_exact"] = cat_clean
            params["cat_dot_pat"] = f"{cls._escape_like_pattern(cat_clean)}.%"
            params["cat_us_pat"] = f"{cls._escape_like_pattern(cat_clean)}_%"
            clauses.append(
                "EXISTS (SELECT 1 FROM unnest(q.categories) AS c "
                "WHERE c = :cat_exact OR c LIKE :cat_dot_pat ESCAPE '\\' OR c LIKE :cat_us_pat ESCAPE '\\')"
            )

        if isinstance(region, str) and region.strip():
            reg_clean = region.strip()
            if len(reg_clean) == 6 and reg_clean.isdigit() and reg_clean.endswith("0000"):
                params["reg_prov"] = reg_clean
                clauses.append(
                    "(q.province_code = :reg_prov "
                    "OR ((q.province_code IS NULL OR q.province_code = '') "
                    "AND q.region_code ~ '^[0-9]{6}$' AND LEFT(q.region_code, 2) || '0000' = :reg_prov))"
                )
            elif len(reg_clean) == 6 and reg_clean.isdigit() and reg_clean.endswith("00"):
                params["reg_pref_pat"] = f"{reg_clean[:4]}%"
                clauses.append("q.region_code LIKE :reg_pref_pat")
            else:
                params["reg_exact"] = reg_clean
                clauses.append("(q.region_code = :reg_exact OR q.province_code = :reg_exact)")

        if isinstance(buyer, str) and buyer.strip():
            buyer_clean = buyer.strip()
            if buyer_clean.startswith("org_"):
                params["buyer_org_id"] = buyer_clean
                clauses.append("q.buyer_org_id = :buyer_org_id")
            else:
                params["buyer_pat"] = f"%{cls._escape_like_pattern(buyer_clean)}%"
                clauses.append("q.buyer_name ILIKE :buyer_pat ESCAPE '\\'")

        if isinstance(winner, str) and winner.strip():
            winner_clean = winner.strip()
            if winner_clean.startswith("org_"):
                params["winner_org_id"] = winner_clean
                clauses.append("q.winner_org_id = :winner_org_id")
            else:
                params["winner_pat"] = f"%{cls._escape_like_pattern(winner_clean)}%"
                clauses.append("q.winner_name ILIKE :winner_pat ESCAPE '\\'")

        if isinstance(unit, str) and unit.strip():
            unit_clean = unit.strip()
            u_norm = normalize_unit(unit_clean)
            if u_norm != "unknown":
                params["unit_norm"] = u_norm
                clauses.append("q.unit_price_unit_norm = :unit_norm")
            else:
                params["unit_raw"] = unit_clean
                clauses.append("q.unit_price_unit_raw = :unit_raw")

        if isinstance(tax_regime, str) and tax_regime.strip():
            params["tax_regime"] = tax_regime.strip()
            clauses.append("q.tax_regime = :tax_regime")

        if quote_sources:
            qs = sorted({s for s in quote_sources if isinstance(s, str) and s})
            if qs:
                params["quote_sources"] = qs
                clauses.append("q.quote_source = ANY(CAST(:quote_sources AS text[]))")

        if isinstance(date_from, datetime):
            params["date_from"] = date_from.astimezone(timezone.utc) if date_from.tzinfo else date_from.replace(tzinfo=timezone.utc)
            clauses.append("COALESCE(q.published_at, q.observed_at) >= :date_from")

        if isinstance(date_to, datetime):
            params["date_to"] = date_to.astimezone(timezone.utc) if date_to.tzinfo else date_to.replace(tzinfo=timezone.utc)
            clauses.append("COALESCE(q.published_at, q.observed_at) <= :date_to")

        if comparable_only:
            clauses.append("q.is_comparable_unit_price = true")
        elif not include_unpriced:
            clauses.append("q.price_basis <> 'unpriced'")

        return " AND ".join(clauses), params

    def search_award_items_candidate_sources(
        self,
        *,
        query: str | None = None,
        brand: str | None = None,
        model: str | None = None,
        category: str | None = None,
        region: str | None = None,
        buyer: str | None = None,
        winner: str | None = None,
        unit: str | None = None,
        tax_regime: str | None = None,
        quote_sources: Sequence[str] | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        comparable_only: bool = False,
        include_unpriced: bool = False,
        deadline=None,
    ) -> set[str]:
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("未装配来源权利判定或缺少用途")
        where_sql, params = self._build_award_item_where(
            query=query,
            brand=brand,
            model=model,
            category=category,
            region=region,
            buyer=buyer,
            winner=winner,
            unit=unit,
            tax_regime=tax_regime,
            quote_sources=quote_sources,
            date_from=date_from,
            date_to=date_to,
            comparable_only=comparable_only,
            include_unpriced=include_unpriced,
        )
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text(f"SELECT DISTINCT q.source_id FROM dom_award_item_quotes q WHERE {where_sql}"),
                params,
            ).scalars().all()
        return {str(s) for s in rows if isinstance(s, str) and s}

    def search_award_items(
        self,
        *,
        allowed_sources: frozenset[str],
        query: str | None = None,
        brand: str | None = None,
        model: str | None = None,
        category: str | None = None,
        region: str | None = None,
        buyer: str | None = None,
        winner: str | None = None,
        unit: str | None = None,
        tax_regime: str | None = None,
        quote_sources: Sequence[str] | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        comparable_only: bool = False,
        include_unpriced: bool = False,
        sort: str = "published_desc",
        limit: int = 20,
        offset: int = 0,
        deadline=None,
    ) -> dict:
        """Query dom_award_item_quotes and aggregate strict comparable unit-price percentiles."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("未装配来源权利判定或缺少用途")
        if type(limit) is not int or not (1 <= limit <= 50):
            raise ValueError("limit must be in [1, 50]")
        if type(offset) is not int or not (0 <= offset <= 200):
            raise ValueError("offset must be in [0, 200]")
        order_clauses = {
            "published_desc": "COALESCE(q.published_at, q.observed_at) DESC, q.quote_id DESC",
            "unit_price_asc": "(q.unit_price_cny IS NULL) ASC, q.unit_price_cny ASC NULLS LAST, COALESCE(q.published_at, q.observed_at) DESC, q.quote_id DESC",
            "unit_price_desc": "(q.unit_price_cny IS NULL) ASC, q.unit_price_cny DESC NULLS LAST, COALESCE(q.published_at, q.observed_at) DESC, q.quote_id DESC",
        }
        order_sql = order_clauses.get(sort)
        if order_sql is None:
            raise ValueError(f"unsupported sort: {sort!r}")
        if not allowed_sources:
            return {
                "total_quotes": 0,
                "comparable_quotes": 0,
                "comparable_quote_rows": 0,
                "comparable_projects": 0,
                "distinct_project_count": 0,
                "matched_source_count": 0,
                "quote_source_breakdown": {},
                "unit_distribution": {},
                "date_bounds": {},
                "region_bounds": [],
                "price_groups": [],
                "items": [],
                "has_more": False,
            }

        where_sql, params = self._build_award_item_where(
            query=query,
            brand=brand,
            model=model,
            category=category,
            region=region,
            buyer=buyer,
            winner=winner,
            unit=unit,
            tax_regime=tax_regime,
            quote_sources=quote_sources,
            date_from=date_from,
            date_to=date_to,
            comparable_only=comparable_only,
            include_unpriced=include_unpriced,
        )
        params["sources"] = sorted(allowed_sources)
        params["limit_plus_one"] = limit + 1
        params["offset"] = offset

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            ov = conn.execute(
                text(f"""
                    WITH deduped_items AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), '')
                        )
                            q.*
                        FROM dom_award_item_quotes q
                        WHERE {where_sql}
                          AND q.source_id = ANY(CAST(:sources AS text[]))
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), ''),
                            CASE q.quote_source
                                WHEN 'boq_attachment' THEN 0
                                WHEN 'contract_item' THEN 1
                                ELSE 2
                            END,
                            (q.is_comparable_unit_price IS TRUE) DESC,
                            (q.arithmetic_consistent IS TRUE) DESC,
                            (q.tax_regime <> 'unknown') DESC,
                            COALESCE(q.published_at, q.observed_at) DESC,
                            q.quote_id DESC
                    )
                    SELECT
                        COUNT(*)::bigint AS total_quotes,
                        COUNT(*) FILTER (WHERE q.is_comparable_unit_price = true)::bigint AS comparable_quotes,
                        COUNT(*) FILTER (WHERE q.is_comparable_unit_price = true)::bigint AS comparable_quote_rows,
                        COUNT(DISTINCT COALESCE(q.project_id, q.cluster_id, q.fact_id)) FILTER (WHERE q.is_comparable_unit_price = true)::bigint AS comparable_projects,
                        COUNT(DISTINCT COALESCE(q.project_id, q.cluster_id, q.fact_id))::bigint AS distinct_project_count,
                        COUNT(DISTINCT q.source_id)::bigint AS matched_source_count,
                        MIN(COALESCE(q.published_at, q.observed_at)) AS earliest_published_at,
                        MAX(COALESCE(q.published_at, q.observed_at)) AS latest_published_at,
                        COALESCE(
                            ARRAY_AGG(
                                DISTINCT COALESCE(
                                    NULLIF(q.province_code, ''),
                                    CASE
                                        WHEN q.region_code ~ '^[0-9]{6}$' THEN LEFT(q.region_code, 2) || '0000'
                                    END
                                )
                                ORDER BY COALESCE(
                                    NULLIF(q.province_code, ''),
                                    CASE
                                        WHEN q.region_code ~ '^[0-9]{6}$' THEN LEFT(q.region_code, 2) || '0000'
                                    END
                                )
                            )
                            FILTER (
                                WHERE COALESCE(
                                    NULLIF(q.province_code, ''),
                                    CASE
                                        WHEN q.region_code ~ '^[0-9]{6}$' THEN LEFT(q.region_code, 2) || '0000'
                                    END
                                ) IS NOT NULL
                            ),
                            ARRAY[]::text[]
                        ) AS region_bounds
                    FROM deduped_items q
                """),
                params,
            ).mappings().one()

            qs_rows = conn.execute(
                text(f"""
                    WITH deduped_items AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), '')
                        )
                            q.quote_source
                        FROM dom_award_item_quotes q
                        WHERE {where_sql}
                          AND q.source_id = ANY(CAST(:sources AS text[]))
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), ''),
                            CASE q.quote_source
                                WHEN 'boq_attachment' THEN 0
                                WHEN 'contract_item' THEN 1
                                ELSE 2
                            END,
                            (q.is_comparable_unit_price IS TRUE) DESC,
                            (q.arithmetic_consistent IS TRUE) DESC,
                            (q.tax_regime <> 'unknown') DESC,
                            COALESCE(q.published_at, q.observed_at) DESC,
                            q.quote_id DESC
                    )
                    SELECT q.quote_source AS k, COUNT(*)::bigint AS cnt
                    FROM deduped_items q
                    GROUP BY q.quote_source
                """),
                params,
            ).mappings().all()

            unit_rows = conn.execute(
                text(f"""
                    WITH deduped_items AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), '')
                        )
                            q.unit_price_unit_norm
                        FROM dom_award_item_quotes q
                        WHERE {where_sql}
                          AND q.source_id = ANY(CAST(:sources AS text[]))
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), ''),
                            CASE q.quote_source
                                WHEN 'boq_attachment' THEN 0
                                WHEN 'contract_item' THEN 1
                                ELSE 2
                            END,
                            (q.is_comparable_unit_price IS TRUE) DESC,
                            (q.arithmetic_consistent IS TRUE) DESC,
                            (q.tax_regime <> 'unknown') DESC,
                            COALESCE(q.published_at, q.observed_at) DESC,
                            q.quote_id DESC
                    )
                    SELECT q.unit_price_unit_norm AS k, COUNT(*)::bigint AS cnt
                    FROM deduped_items q
                    GROUP BY q.unit_price_unit_norm
                """),
                params,
            ).mappings().all()

            pg_rows = conn.execute(
                text(f"""
                    WITH deduped AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), '')
                        )
                            q.brand_canonical,
                            q.model_norm,
                            q.unit_price_unit_norm,
                            q.project_id,
                            q.cluster_id,
                            q.fact_id,
                            q.unit_price_cny,
                            q.tax_regime
                        FROM dom_award_item_quotes q
                        WHERE {where_sql}
                          AND q.source_id = ANY(CAST(:sources AS text[]))
                          AND q.is_comparable_unit_price = true
                          AND q.model_norm IS NOT NULL
                          AND q.model_norm <> ''
                          AND (
                              q.brand_canonical IS NOT NULL
                              OR (
                                  q.item_name_norm IS NOT NULL
                                  AND q.item_name_norm NOT IN ('', 'unknown')
                              )
                          )
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), ''),
                            CASE q.quote_source
                                WHEN 'boq_attachment' THEN 0
                                WHEN 'contract_item' THEN 1
                                ELSE 2
                            END,
                            (q.arithmetic_consistent IS TRUE) DESC,
                            (q.tax_regime <> 'unknown') DESC,
                            COALESCE(q.published_at, q.observed_at) DESC,
                            q.quote_id DESC
                    ),
                    per_project_sku AS (
                        SELECT
                            q.brand_canonical,
                            q.model_norm,
                            q.unit_price_unit_norm,
                            COALESCE(q.project_id, q.cluster_id, q.fact_id) AS proj_key,
                            COUNT(*)::bigint AS proj_quote_count,
                            MIN(q.unit_price_cny) AS proj_min_price,
                            percentile_cont(0.50) WITHIN GROUP (ORDER BY q.unit_price_cny) AS proj_median_price,
                            MAX(q.unit_price_cny) AS proj_max_price,
                            COUNT(*) FILTER (WHERE q.tax_regime = 'tax_included')::bigint AS tax_included_cnt,
                            COUNT(*) FILTER (WHERE q.tax_regime = 'tax_excluded')::bigint AS tax_excluded_cnt,
                            COUNT(*) FILTER (WHERE q.tax_regime = 'vat_rate_stated')::bigint AS vat_rate_stated_cnt,
                            COUNT(*) FILTER (WHERE q.tax_regime = 'unknown')::bigint AS tax_unknown_cnt
                        FROM deduped q
                        GROUP BY
                            q.brand_canonical,
                            q.model_norm,
                            q.unit_price_unit_norm,
                            COALESCE(q.project_id, q.cluster_id, q.fact_id)
                    )
                    SELECT
                        p.brand_canonical,
                        p.model_norm,
                        p.unit_price_unit_norm AS unit,
                        SUM(p.proj_quote_count)::bigint AS comparable_count,
                        COUNT(*)::bigint AS distinct_project_count,
                        MIN(p.proj_min_price)::double precision AS min_unit_price_cny,
                        percentile_cont(0.25) WITHIN GROUP (ORDER BY p.proj_median_price)::double precision AS p25_unit_price_cny,
                        percentile_cont(0.50) WITHIN GROUP (ORDER BY p.proj_median_price)::double precision AS p50_unit_price_cny,
                        percentile_cont(0.75) WITHIN GROUP (ORDER BY p.proj_median_price)::double precision AS p75_unit_price_cny,
                        MAX(p.proj_max_price)::double precision AS max_unit_price_cny,
                        SUM(p.tax_included_cnt)::bigint AS tax_included_cnt,
                        SUM(p.tax_excluded_cnt)::bigint AS tax_excluded_cnt,
                        SUM(p.vat_rate_stated_cnt)::bigint AS vat_rate_stated_cnt,
                        SUM(p.tax_unknown_cnt)::bigint AS tax_unknown_cnt
                    FROM per_project_sku p
                    GROUP BY p.brand_canonical, p.model_norm, p.unit_price_unit_norm
                    ORDER BY (p.brand_canonical IS NOT NULL) DESC,
                             distinct_project_count DESC, comparable_count DESC,
                             p.brand_canonical ASC NULLS LAST, p.model_norm ASC NULLS LAST, unit ASC
                    LIMIT 50
                """),
                params,
            ).mappings().all()

            raw_items = conn.execute(
                text(f"""
                    WITH deduped_raw_lot AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), '')
                        )
                            q.*
                        FROM dom_award_item_quotes q
                        WHERE {where_sql}
                          AND q.source_id = ANY(CAST(:sources AS text[]))
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            q.lot_key_norm,
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            q.unit_price_unit_norm,
                            COALESCE(NULLIF(q.winner_org_id, ''), lower(regexp_replace(COALESCE(q.winner_name, ''), '\\s+', '', 'g')), ''),
                            CASE q.quote_source
                                WHEN 'boq_attachment' THEN 0
                                WHEN 'contract_item' THEN 1
                                ELSE 2
                            END ASC,
                            CASE WHEN q.is_comparable_unit_price THEN 0 ELSE 1 END ASC,
                            CASE WHEN q.arithmetic_consistent IS TRUE THEN 0 ELSE 1 END ASC,
                            CASE WHEN q.tax_regime IS DISTINCT FROM 'unknown' THEN 0 ELSE 1 END ASC,
                            q.published_at DESC NULLS LAST,
                            q.quote_id DESC
                    ),
                    deduped_items AS (
                        SELECT DISTINCT ON (
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            COALESCE(q.unit_price_cny, q.total_price_cny, -1),
                            q.unit_price_unit_norm
                        )
                            q.*
                        FROM deduped_raw_lot q
                        ORDER BY
                            COALESCE(q.project_id, q.cluster_id, q.fact_id),
                            CASE WHEN q.model_norm IS NOT NULL AND q.model_norm <> '' THEN COALESCE(lower(q.brand_canonical), '') ELSE q.item_name_norm END,
                            COALESCE(q.model_norm, ''),
                            COALESCE(q.unit_price_cny, q.total_price_cny, -1),
                            q.unit_price_unit_norm,
                            q.published_at DESC NULLS LAST,
                            q.quote_id DESC
                    )
                    SELECT
                        q.quote_id,
                        q.fact_id AS notice_id,
                        q.notice_type,
                        q.project_id,
                        q.lot_key_norm,
                        q.quote_source,
                        q.attachment_name,
                        q.item_name,
                        q.brand_raw,
                        q.brand_canonical,
                        q.model_raw,
                        q.model_norm,
                        q.spec_raw,
                        q.manufacturer_name,
                        q.manufacturer_org_id,
                        q.winner_name,
                        q.winner_org_id,
                        q.buyer_name,
                        q.buyer_org_id,
                        q.region_code,
                        q.province_code,
                        q.categories,
                        q.published_at,
                        q.observed_at,
                        q.quantity_value,
                        q.quantity_unit_raw,
                        q.quantity_unit_norm,
                        q.unit_price_cny,
                        q.unit_price_unit_raw,
                        q.unit_price_unit_norm,
                        q.total_price_cny,
                        q.tax_regime,
                        q.delivery_scope,
                        q.price_basis,
                        q.is_comparable_unit_price,
                        q.comparability_reason,
                        q.arithmetic_checked,
                        q.arithmetic_consistent,
                        q.item_evidence_ref,
                        q.brand_evidence_ref,
                        q.model_evidence_ref,
                        q.unit_price_evidence_ref,
                        q.total_price_evidence_ref,
                        q.winner_evidence_ref
                    FROM deduped_items q
                    ORDER BY {order_sql}
                    LIMIT :limit_plus_one OFFSET :offset
                """),
                params,
            ).mappings().all()

        def _iso(dt: object) -> str | None:
            if not isinstance(dt, datetime):
                return None
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

        date_bounds: dict[str, str] = {}
        if e_iso := _iso(ov["earliest_published_at"]):
            date_bounds["earliest_published_at"] = e_iso
        if l_iso := _iso(ov["latest_published_at"]):
            date_bounds["latest_published_at"] = l_iso

        price_groups: list[dict] = []
        for g in pg_rows:
            entry: dict = {
                "unit": str(g["unit"]),
                "comparable_count": int(g["comparable_count"]),
                "distinct_project_count": int(g["distinct_project_count"]),
                "min_unit_price_cny": float(g["min_unit_price_cny"]),
                "p25_unit_price_cny": float(g["p25_unit_price_cny"]),
                "p50_unit_price_cny": float(g["p50_unit_price_cny"]),
                "p75_unit_price_cny": float(g["p75_unit_price_cny"]),
                "max_unit_price_cny": float(g["max_unit_price_cny"]),
            }
            if isinstance(g["brand_canonical"], str) and g["brand_canonical"]:
                entry["brand_canonical"] = g["brand_canonical"][:128]
            if isinstance(g["model_norm"], str) and g["model_norm"]:
                entry["model_norm"] = g["model_norm"][:128]
            mix = {
                k: int(v)
                for k, v in (
                    ("tax_included", g["tax_included_cnt"]),
                    ("tax_excluded", g["tax_excluded_cnt"]),
                    ("vat_rate_stated", g["vat_rate_stated_cnt"]),
                    ("unknown", g["tax_unknown_cnt"]),
                )
                if v and int(v) > 0
            }
            if mix:
                entry["tax_regime_mix"] = mix
            price_groups.append(entry)

        has_more = len(raw_items) > limit
        items_out: list[dict] = []
        for r in raw_items[:limit]:
            item: dict = {
                "quote_id": r["quote_id"],
                "notice_id": r["notice_id"],
                "notice_type": r["notice_type"],
                "lot_key_norm": r["lot_key_norm"],
                "quote_source": r["quote_source"],
                "item_name": r["item_name"][:256],
                "categories": [str(c) for c in (r["categories"] or ()) if isinstance(c, str) and c][:32],
                "observed_at": _iso(r["observed_at"]),
                "quantity_unit_norm": r["quantity_unit_norm"],
                "unit_price_unit_norm": r["unit_price_unit_norm"],
                "tax_regime": r["tax_regime"],
                "price_basis": r["price_basis"],
                "is_comparable_unit_price": bool(r["is_comparable_unit_price"]),
                "comparability_reason": r["comparability_reason"][:64],
                "arithmetic_checked": bool(r["arithmetic_checked"]),
            }
            for str_k, max_len in (
                ("project_id", 32),
                ("attachment_name", 256),
                ("brand_raw", 128),
                ("brand_canonical", 128),
                ("model_raw", 128),
                ("model_norm", 128),
                ("spec_raw", 512),
                ("manufacturer_name", 256),
                ("manufacturer_org_id", 32),
                ("winner_name", 256),
                ("winner_org_id", 32),
                ("buyer_name", 256),
                ("buyer_org_id", 32),
                ("region_code", 16),
                ("province_code", 16),
                ("quantity_unit_raw", 32),
                ("unit_price_unit_raw", 32),
                ("delivery_scope", 256),
            ):
                val = r[str_k]
                if isinstance(val, str) and val:
                    item[str_k] = val[:max_len]
            if pub_iso := _iso(r["published_at"]):
                item["published_at"] = pub_iso
            for num_k in ("quantity_value", "unit_price_cny", "total_price_cny"):
                if r[num_k] is not None:
                    item[num_k] = float(r[num_k])
            if r["arithmetic_consistent"] is not None:
                item["arithmetic_consistent"] = bool(r["arithmetic_consistent"])
            ev_refs = {
                out_k: r[col_k]
                for out_k, col_k in (
                    ("item", "item_evidence_ref"),
                    ("brand", "brand_evidence_ref"),
                    ("model", "model_evidence_ref"),
                    ("unit_price", "unit_price_evidence_ref"),
                    ("total_price", "total_price_evidence_ref"),
                    ("winner", "winner_evidence_ref"),
                )
                if isinstance(r[col_k], str) and _STRICT_EV_ID_RE.fullmatch(r[col_k])
            }
            if ev_refs:
                item["evidence_refs"] = ev_refs
            items_out.append(item)

        return {
            "total_quotes": int(ov["total_quotes"] or 0),
            "comparable_quotes": int(ov["comparable_quotes"] or 0),
            "comparable_quote_rows": int(ov["comparable_quote_rows"] or 0),
            "comparable_projects": int(ov["comparable_projects"] or 0),
            "distinct_project_count": int(ov["distinct_project_count"] or 0),
            "matched_source_count": int(ov["matched_source_count"] or 0),
            "quote_source_breakdown": {
                str(r["k"]): int(r["cnt"])
                for r in qs_rows
                if isinstance(r["k"], str) and r["k"]
            },
            "unit_distribution": {
                str(r["k"]): int(r["cnt"])
                for r in unit_rows
                if isinstance(r["k"], str) and r["k"]
            },
            "date_bounds": date_bounds,
            "region_bounds": [str(x) for x in (ov["region_bounds"] or ()) if isinstance(x, str) and x][:64],
            "price_groups": price_groups,
            "items": items_out,
            "has_more": has_more,
        }
