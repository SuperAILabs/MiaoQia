"""公共事实的本地读取绑定。先选取时间口径下的版本，再校验当前来源权利，不回退到有权的旧版本。

权利判定由部署单元注入，回调通过 reqctx.current() 取得调用主体、租户、单元与用途；缺省拒绝。
全部查询在数据库只读事务内运行；不接收 SQL、任意字段路径或任意查询模板。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import re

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
from ..domain.notice_projection import (
    TERMINAL_PROJECT_STAGES,
    _cny_decimal,
    derive_project_effective_deadlines,
    effective_region_code,
    extract_awarded_item_brands,
    extract_search_metadata_fields,
    has_junk_project_code,
    is_junk_project_code,
    repair_fact_money_fields,
    resolve_effective_published_at,
    sanitize_published_at,
)
from ..domain.views import _LIFECYCLE_WATCH_NOTICE_TYPES, _OPPORTUNITY_NOTICE_MAP, bid_result_units, fact_units, lot_opportunity_units
from .facts import fact_version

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
        isinstance(sc, dict) and isinstance(sc.get("category"), dict) and sc["category"].get("code") == "medical_equipment"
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
    is_medical = "medical_equipment" in (extracted.get("categories") or ())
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


def _build_compact_org_mention_item(row) -> dict:
    fid = row["fact_id"]
    raw_title = row["cur_title"]
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else fid
    notice_type = str(row["cur_notice_type"] or "tender")
    item: dict = {
        "notice_id": fid,
        "notice_version": int(row["fact_version"]),
        "source_id": row["source_id"],
        "title": title,
        "notice_type": notice_type,
        "recorded_at": row["recorded_at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    cn_pub = row["cur_published_at"]
    if isinstance(cn_pub, datetime):
        item["published_at"] = cn_pub.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    proj_id = row["project_id"]
    if isinstance(proj_id, str) and proj_id.startswith("pp_"):
        item["procurement_project_id"] = proj_id
    reg = row["cur_region_code"]
    if isinstance(reg, str) and reg:
        item["region"] = reg
    budget_cny = float(row["cur_budget_cny"]) if row["cur_budget_cny"] is not None else None
    award_cny = float(row["cur_award_amount_cny"]) if row["cur_award_amount_cny"] is not None else None
    cand_cny = float(row["cur_cand_amount_cny"]) if row["cur_cand_amount_cny"] is not None else None
    if budget_cny is not None:
        item["budget_cny"] = budget_cny
    if award_cny is not None:
        item["award_amount_cny"] = award_cny
    if notice_type in ("award", "contract") and award_cny is not None:
        eff_cny = award_cny
    elif budget_cny is not None:
        eff_cny = budget_cny
    elif award_cny is not None:
        eff_cny = award_cny
    else:
        eff_cny = cand_cny
    if eff_cny is not None:
        item["effective_amount_cny"] = eff_cny
    _attach_cluster_row_meta(item, row)

    br_meta, notice_winner_count = _collect_bid_results_meta(row["lots_json"], include_rich=False)
    if br_meta:
        item["_bid_results_meta"] = br_meta
        item["_notice_winner_count"] = notice_winner_count
    if notice_type == "contract":
        ctr_amt = _extract_contract_amount_cny(row["contract_json"], row["raw_award_amount_json"])
        if ctr_amt is not None:
            item["_contract_amount_cny"] = ctr_amt
    item["_buyer_norm"] = normalize_buyer_equiv_name(row["cur_buyer_name"])
    item["_core_title"] = normalize_core_title(title)
    return item


class Queries:
    def __init__(self, database: db.Database, allowed: Callable[[tuple[str, ...], str], bool] | None = None, *, authorize=None, provenance=None):
        if allowed is not None and authorize is not None:
            raise ValueError("choose one authorization mode")
        self.authorize, self.provenance = authorize, provenance
        self.database = database
        self.allowed = allowed
        self._collect_requirements = None
        self._has_cur_table = False
        self._has_cluster_tables = False

    def _detect_read_tables(self, conn) -> tuple[bool, bool]:
        if not self._has_cur_table:
            self._has_cur_table = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
        if not self._has_cluster_tables:
            self._has_cluster_tables = (
                conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None
                and conn.execute(text("SELECT to_regclass('public.dom_notice_canonical_keys')")).scalar_one() is not None
            )
        return self._has_cur_table, self._has_cluster_tables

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
        return fact if fact is not None and self._allowed(conn, fact, deadline=deadline) else None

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
            if conn.execute(text("SELECT to_regclass('public.dom_version_requirements')")).scalar_one() is None:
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

            if member_ids and conn.execute(text("SELECT to_regclass('public.dom_notice_canonical_keys')")).scalar_one() is not None:
                has_cur = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
                cur_join = "LEFT JOIN dom_proc_notices_current cur2 ON cur2.fact_id = k2.fact_id" if has_cur else ""
                proj_expr = "COALESCE(k2.project_id, cur2.project_id)" if has_cur else "k2.project_id"
                ck_rows = conn.execute(
                    text(f"""
                        SELECT DISTINCT
                            {proj_expr} AS cand_pid,
                            k1.scope AS src_scope,
                            k2.scope AS cand_scope
                        FROM dom_notice_canonical_keys k1
                        JOIN dom_notice_canonical_keys k2
                          ON k2.fact_id <> k1.fact_id
                         AND (
                             (
                                 k1.scope <> k2.scope
                                 AND (
                                     (k1.code_high_entropy AND k2.code_high_entropy AND k1.code_norm IS NOT NULL AND (
                                         k1.code_norm = k2.code_norm
                                         OR (k1.code_base_norm IS NOT NULL AND length(k1.code_base_norm) >= 8 AND k1.code_base_norm = k2.code_base_norm)
                                     ))
                                     OR (k1.buyer_equiv_key IS NOT NULL AND k1.buyer_equiv_key = k2.buyer_equiv_key
                                         AND k1.code_norm IS NOT NULL AND k1.code_norm = k2.code_norm)
                                     OR (k1.buyer_equiv_key IS NOT NULL AND k1.buyer_equiv_key = k2.buyer_equiv_key
                                         AND k1.title_stem_len >= 10 AND k1.core_title_norm IS NOT NULL AND k1.core_title_norm = k2.core_title_norm)
                                 )
                             )
                             OR (
                                 k1.scope = k2.scope
                                 AND k1.subproject_token IS DISTINCT FROM k2.subproject_token
                                 AND (
                                     (k1.code_high_entropy AND k2.code_high_entropy
                                      AND k1.code_base_norm IS NOT NULL AND length(k1.code_base_norm) >= 8
                                      AND k1.code_base_norm = k2.code_base_norm)
                                     OR (k1.buyer_equiv_key IS NOT NULL AND k1.buyer_equiv_key = k2.buyer_equiv_key
                                         AND k1.title_stem_len >= 10 AND k1.core_title_norm IS NOT NULL
                                         AND k1.core_title_norm = k2.core_title_norm)
                                 )
                             )
                         )
                        {cur_join}
                        WHERE k1.fact_id = ANY(:mids)
                          AND {proj_expr} IS NOT NULL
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

                # Scope-stripped cross-scope stem matching within same buyer, compatible province, and +-365d window
                stem_rows = conn.execute(
                    text(f"""
                        SELECT DISTINCT
                            {proj_expr} AS cand_pid,
                            k1.scope AS src_scope,
                            k2.scope AS cand_scope,
                            k1.core_title_norm AS src_title,
                            k2.core_title_norm AS cand_title
                        FROM dom_notice_canonical_keys k1
                        JOIN dom_notice_canonical_keys k2
                          ON k2.fact_id <> k1.fact_id
                         AND k1.scope <> k2.scope
                         AND k1.buyer_equiv_key IS NOT NULL
                         AND k1.buyer_equiv_key = k2.buyer_equiv_key
                         AND (k1.province_prefix = '' OR k2.province_prefix = '' OR k1.province_prefix = k2.province_prefix)
                         AND k1.core_title_norm IS NOT NULL
                         AND k2.core_title_norm IS NOT NULL
                         AND abs(extract(epoch FROM (k1.effective_pub_at - k2.effective_pub_at))) <= 365 * 86400
                        {cur_join}
                        WHERE k1.fact_id = ANY(:mids)
                          AND {proj_expr} IS NOT NULL
                          AND {proj_expr} <> :pid
                        LIMIT 64
                    """),
                    {"mids": member_ids, "pid": pid},
                ).mappings().all()
                _scope_stem_re = re.compile(
                    r"(?:监理|工程造价|造价|招标代理|代理|工程咨询|全过程(?:工程)?咨询|检验检测|工程检测|质量检测|第三方检测|监测|测绘|勘察|设计|图审|可研|可行性研究|审计|评估|施工|总承包|epc|采购|服务|工程|项目)+$",
                    re.IGNORECASE,
                )
                for row in stem_rows:
                    cpid = row["cand_pid"]
                    if not isinstance(cpid, str) or not cpid.startswith("pp_") or cpid in candidates:
                        continue
                    s1 = _scope_stem_re.sub("", row["src_title"] or "").strip()
                    s2 = _scope_stem_re.sub("", row["cand_title"] or "").strip()
                    if len(s1) >= 10 and len(s2) >= 10 and (s1 == s2 or dice_3gram(s1, s2) >= 0.85):
                        s_scope = row["src_scope"] or "main"
                        c_scope = row["cand_scope"] or "main"
                        if s_scope != "main" and c_scope == "main":
                            rel = "parent_main"
                        elif s_scope == "main" and c_scope != "main":
                            rel = "child_ancillary"
                        else:
                            rel = "sibling_scope"
                        candidates.setdefault(cpid, (rel, c_scope))

                if conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None:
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

            if len(approval_code) >= 10:
                ac_rows = conn.execute(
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
                        WHERE df.info_domain = 'INF-PROC'
                          AND df.object_type = 'tendering.procurement_project'
                          AND df.id <> :pid
                          AND selected.content->'approval_code'->>'value' = :ac
                        LIMIT 24
                    """),
                    {"pid": pid, "ac": approval_code, "cutoff": cutoff},
                ).mappings().all()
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
                """),
                {"cids": cand_ids, "cutoff": cutoff},
            ).mappings().all()
            for row in fact_rows:
                cpid = row["cand_pid"]
                cfact = row["content"]
                if not isinstance(cfact, dict) or cfact.get("classification") != "public":
                    continue
                if cutoff is not None:
                    rec_str = cfact.get("recorded_at")
                    if not isinstance(rec_str, str) or datetime.fromisoformat(rec_str.replace("Z", "+00:00")) > cutoff:
                        continue
                try:
                    closure = requirements.read(conn, cfact)
                except Unbound:
                    continue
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

    def prepare_read_batch(self, items: list[tuple[str, int]], *, deadline=None) -> list[tuple[dict, list[dict]]]:
        """Load matching current fact versions in one SQL roundtrip and resolve fixed-version source closures."""
        from miaoqia.evidence.api.provenance import Closure, ProvenanceIntegrityError, Unbound

        context = reqctx.current()
        context.validate()
        if not context.purpose or self.provenance is None:
            raise ProvenanceIntegrityError("unbound source requirements reader")
        if not items:
            return []
        wanted: dict[str, int] = {}
        ordered_ids: list[str] = []
        for fact_id, version in items:
            prior = wanted.get(fact_id)
            if prior is None:
                wanted[fact_id] = version
                ordered_ids.append(fact_id)
            elif prior != version:
                raise ValueError("conflicting versions requested in batch")

        matched: list[dict] = []
        req_by_key: dict[tuple[str, int], dict] = {}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""SELECT f.id, v.version, v.content
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.id = ANY(:ids)"""),
                {"ids": ordered_ids},
            ).all()
            by_id = {row[0]: row[2] for row in rows if row[1] == wanted.get(row[0])}
            matched = [by_id[fid] for fid in ordered_ids if fid in by_id]
            if not matched:
                return []
            if conn.execute(text("SELECT to_regclass('public.dom_version_requirements')")).scalar_one() is None:
                raise Unbound("fact closure schema unavailable")
            req_rows = conn.execute(
                text("""SELECT r.fact_id, r.version, r.subject_hash, r.closure, r.proof_hash
                        FROM dom_version_requirements r
                        JOIN dom_facts f ON f.id = r.fact_id AND f.current_version = r.version
                        WHERE f.id = ANY(:ids)"""),
                {"ids": [f["id"] for f in matched]},
            ).mappings().all()
            req_by_key = {(r["fact_id"], r["version"]): dict(r) for r in req_rows}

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

    def _resolve_project_link_rows(self, conn, notices: list[dict]) -> list:
        """Resolve latest confirmed/fallback ProcurementProject content rows for a batch of notice facts."""
        notice_ids = [f["id"] for f in notices]
        notice_versions = [f["version"] for f in notices]
        has_res = conn.execute(text("SELECT to_regclass('public.dom_notice_link_resolutions')")).scalar_one() is not None
        has_curr = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
        has_clusters = conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is not None
        res_expr = (
            "(SELECT r.project_id FROM dom_notice_link_resolutions r "
            "WHERE r.notice_id = t.notice_id AND r.notice_version = t.notice_version "
            "AND r.status = 'confirmed' ORDER BY r.recorded_at DESC LIMIT 1)"
            if has_res else "CAST(NULL AS text)"
        )
        curr_expr = (
            "(SELECT c.project_id FROM dom_proc_notices_current c "
            "WHERE c.fact_id = t.notice_id AND c.project_id IS NOT NULL LIMIT 1)"
            if has_curr else "CAST(NULL AS text)"
        )
        sibling_pp_expr = (
            "(SELECT c2.project_id "
            "FROM dom_project_cluster_members m1 "
            "JOIN dom_project_cluster_members m2 ON m2.cluster_id = m1.cluster_id "
            "JOIN dom_proc_notices_current c1 ON c1.fact_id = m1.fact_id "
            "JOIN dom_proc_notices_current c2 ON c2.fact_id = m2.fact_id "
            "WHERE m1.fact_id = t.notice_id "
            "  AND c2.project_id IS NOT NULL "
            "  AND c2.source_id = c1.source_id "
            "ORDER BY c2.project_id ASC "
            "LIMIT 1)"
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
                               {res_expr},
                               (SELECT l.project_id FROM dom_notice_links l
                                WHERE l.notice_id = t.notice_id AND l.notice_version = t.notice_version
                                  AND l.status = 'confirmed' LIMIT 1),
                               {curr_expr},
                               {sibling_pp_expr}
                           ) AS project_id
                    FROM targets t
                )
                SELECT res.notice_id, res.project_id, pv.content
                FROM resolved res
                JOIN dom_facts pf ON pf.id = res.project_id
                JOIN dom_fact_versions pv ON pv.fact_id = pf.id AND pv.version = pf.current_version
                WHERE res.project_id IS NOT NULL
            """),
            {"ids": notice_ids, "vers": notice_versions},
        ).all()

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
        sources: set[str] = set()
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            for _, _, content in self._resolve_project_link_rows(conn, notices):
                if not isinstance(content, dict) or content.get("classification") != "public":
                    continue
                if has_junk_project_code(content):
                    continue
                proj_rights = content.get("rights_tags") or ()
                if proj_rights and all(isinstance(t, str) and t.startswith("public:") for t in proj_rights):
                    sources.update(t[len("public:"):] for t in proj_rights)
        return sources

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
        notice_rights = {f["id"]: set(f.get("rights_tags") or ()) for f in notices}
        approved_public_tags = (
            {f"public:{s}" for s in approved_sources if isinstance(s, str) and s}
            if approved_sources is not None else None
        )
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = self._resolve_project_link_rows(conn, notices)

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
                if stage not in TERMINAL_PROJECT_STAGES:
                    for ref in content.get("notice_refs") or ():
                        if (
                            isinstance(ref, dict)
                            and isinstance(ref.get("id"), str)
                            and isinstance(ref.get("version"), int)
                        ):
                            member_ref_pairs.add((ref["id"], ref["version"]))

            member_contents: dict[tuple[str, int], dict] = {}
            if member_ref_pairs:
                m_ids = [pair[0] for pair in sorted(member_ref_pairs)]
                m_vers = [pair[1] for pair in sorted(member_ref_pairs)]
                m_rows = conn.execute(
                    text("""
                        SELECT v.fact_id, v.version, v.content
                        FROM unnest(CAST(:mids AS text[]), CAST(:mvers AS integer[])) AS req(fid, ver)
                        JOIN dom_fact_versions v ON v.fact_id = req.fid AND v.version = req.ver
                    """),
                    {"mids": m_ids, "mvers": m_vers},
                ).all()
                for m_fid, m_ver, m_content in m_rows:
                    if isinstance(m_content, dict):
                        member_contents[(m_fid, int(m_ver))] = m_content

        links: dict[str, dict] = {}
        project_deadlines_cache: dict[str, dict[str, str]] = {}
        for notice_id, (project_id, content) in eligible_projects.items():
            stage = content["stage"]
            member_ids = content.get("notice_ids")
            cnt = max(1, len(member_ids) if isinstance(member_ids, list) else 1)
            link_entry: dict = {"project_id": project_id, "stage": stage, "notice_count": cnt}
            if project_id not in project_deadlines_cache:
                members = [
                    member_contents[(ref["id"], ref["version"])]
                    for ref in (content.get("notice_refs") or ())
                    if isinstance(ref, dict)
                    and isinstance(ref.get("id"), str)
                    and isinstance(ref.get("version"), int)
                    and (ref["id"], ref["version"]) in member_contents
                ]
                project_deadlines_cache[project_id] = derive_project_effective_deadlines(stage, members)
            link_entry.update(project_deadlines_cache[project_id])
            links[notice_id] = link_entry
        return links

    def _opportunity_project_context(self, conn, fact, basis, *, deadline=None):
        """Resolve confirmed public ProcurementProject link for opportunity notices without N+1 scans or poisoning rights."""
        from miaoqia.evidence.api.provenance import Unbound
        from . import requirements

        notice_id, notice_ver = fact["id"], fact["version"]
        project_id = None
        has_res = conn.execute(text("SELECT to_regclass('public.dom_notice_link_resolutions')")).scalar_one() is not None
        if has_res:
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
            if conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None:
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

    def notice_temporals_batch(self, items: list[dict], *, deadline=None) -> dict[str, dict]:
        """Load effective Tier 1/2/3 temporal metadata from dom_proc_notices_current for immutable notice facts."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        notices = [
            f for f in items
            if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].startswith("ntc_")
            and isinstance(f.get("version"), int) and f["version"] > 0
        ]
        if not notices:
            return {}
        notice_ids = [f["id"] for f in notices]
        notice_versions = [f["version"] for f in notices]
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is None:
                return {}
            cols = {
                row[0]
                for row in conn.execute(
                    text("""
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'dom_proc_notices_current'
                    """)
                ).all()
            }
            if "published_at_source" not in cols or "published_at_estimated" not in cols:
                return {}
            first_obs_expr = (
                "c.first_observed_at"
                if "first_observed_at" in cols
                else "CAST(NULL AS timestamptz) AS first_observed_at"
            )
            rows = conn.execute(
                text(f"""
                    WITH targets AS (
                        SELECT * FROM unnest(CAST(:ids AS text[]), CAST(:vers AS integer[]))
                            AS t(notice_id, notice_version)
                    )
                    SELECT c.fact_id, c.published_at, c.published_at_source, c.published_at_estimated, {first_obs_expr}
                    FROM targets t
                    JOIN dom_proc_notices_current c
                      ON c.fact_id = t.notice_id AND c.current_version = t.notice_version
                    WHERE c.published_at_source IN ('notice_body', 'portal_list', 'observed_fallback')
                """),
                {"ids": notice_ids, "vers": notice_versions},
            ).all()

        out: dict[str, dict] = {}
        for fact_id, pub_at, pub_src, pub_est, first_obs in rows:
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
            out[fact_id] = entry
        return out

    def cluster_sibling_sources_batch(self, items: list[dict], *, deadline=None) -> set[str]:
        """Return distinct source_ids appearing in clusters of the given public notice facts."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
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
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is None:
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

    def notice_clusters_batch(
        self,
        items: list[dict],
        *,
        approved_sources: frozenset[str],
        deadline=None,
    ) -> dict[str, dict]:
        """Resolve rights-verified persistent cluster summaries for public notice facts."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        notices = [
            f
            for f in items
            if isinstance(f, dict)
            and f.get("classification") == "public"
            and isinstance(f.get("id"), str)
            and f["id"].startswith("ntc_")
        ]
        if not notices:
            return {}
        notice_ids = [f["id"] for f in notices]
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            if conn.execute(text("SELECT to_regclass('public.dom_project_cluster_members')")).scalar_one() is None:
                return {}
            cluster_rows = conn.execute(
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

    def org_mention_counts_batch(
        self,
        pairs: list[tuple[str, int]],
        *,
        allowed_sources: frozenset[str],
        recorded_cutoff: datetime | None = None,
        deadline=None,
    ) -> dict[str, dict]:
        """Lightweight read of dom_proc_notices_current + minimal JSON fields for lookup count reconciliation."""
        context = reqctx.current()
        context.validate()
        if not context.purpose:
            raise PermissionError("缺少用途")
        if not pairs or not allowed_sources:
            return {}
        if recorded_cutoff is not None:
            return self.org_mention_facts_batch(
                pairs, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff, deadline=deadline,
            )
        ids, vers = self._normalize_fact_version_pairs(pairs)
        if not ids:
            return {}
        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            has_cur, has_clusters = self._detect_read_tables(conn)
            if not has_cur:
                return self.org_mention_facts_batch(
                    pairs, allowed_sources=allowed_sources, recorded_cutoff=recorded_cutoff, deadline=deadline,
                )
            cluster_cols = (
                ", pcm.cluster_id, nck.source_tier, nck.is_content_dup, nck.completeness_score"
                if has_clusters
                else ", CAST(NULL AS text) AS cluster_id, CAST(NULL AS smallint) AS source_tier, "
                "CAST(NULL AS boolean) AS is_content_dup, CAST(NULL AS smallint) AS completeness_score"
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
                    SELECT df.id AS fact_id, df.source_id, dv.version AS fact_version, dv.recorded_at,
                           CASE WHEN c.fact_id IS NULL THEN dv.content ELSE NULL END AS content,
                           CASE WHEN c.fact_id IS NOT NULL AND c.notice_type IN ('award', 'candidate', 'contract', 'single_source')
                                THEN dv.content->'lots' ELSE NULL END AS lots_json,
                           CASE WHEN c.fact_id IS NOT NULL AND c.notice_type = 'contract'
                                THEN dv.content->'contract' ELSE NULL END AS contract_json,
                           CASE WHEN c.fact_id IS NOT NULL AND c.notice_type = 'contract'
                                THEN dv.content->'award_amount' ELSE NULL END AS raw_award_amount_json,
                           c.fact_id AS cur_fact_id, c.title AS cur_title, c.notice_type AS cur_notice_type,
                           c.region_code AS cur_region_code, c.buyer_name AS cur_buyer_name,
                           c.budget_cny AS cur_budget_cny, c.award_amount_cny AS cur_award_amount_cny,
                           c.candidate_rank1_amount_cny AS cur_cand_amount_cny,
                           c.project_id, c.published_at AS cur_published_at,
                           c.published_at_source AS cur_pub_src, c.first_observed_at AS cur_first_obs
                           {cluster_cols}
                    FROM targets t
                    JOIN dom_facts df ON df.id = t.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = t.fact_version
                    LEFT JOIN dom_proc_notices_current c ON c.fact_id = df.id AND c.current_version = dv.version
                    {cluster_join}
                    WHERE df.info_domain = 'INF-PROC'
                      AND df.object_type = 'tendering.notice'
                      AND df.source_id = ANY(:sources)
                      AND df.current_version = dv.version
                      AND dv.content->>'classification' = 'public'
                      AND dv.rights_tags = jsonb_build_array('public:' || df.source_id)
                """),
                {"ids": ids, "vers": vers, "sources": sorted(allowed_sources)},
            ).mappings().all()

        out: dict[str, dict] = {}
        for row in rows:
            item = (
                _build_compact_org_mention_item(row)
                if row["cur_fact_id"] is not None
                else _build_full_org_mention_item(row, recorded_cutoff=None)
            )
            if item is not None:
                out[row["fact_id"]] = item
        return out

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
            has_cur = conn.execute(text("SELECT to_regclass('public.dom_proc_notices_current')")).scalar_one() is not None
            if recorded_cutoff is None and has_cur:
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
            if not out and conn.execute(text("SELECT to_regclass('public.dom_project_dependencies')")).scalar_one() is not None:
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
                    ORDER BY f.ordinal ASC
                    LIMIT 1
                """),
                {"source_id": source_id, "source_key": source_key},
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
        for raw_term in terms:
            if not isinstance(raw_term, str):
                continue
            cleaned = raw_term.strip()
            if not cleaned:
                continue
            for is_med in (True, False):
                bcls = classify_brand(cleaned, is_medical=is_med)
                if bcls.tier == "A" and bcls.canonical:
                    matched_alias_by_brand.setdefault(bcls.canonical, cleaned[:128])
                    if bcls.canonical not in seen_brands:
                        seen_brands.add(bcls.canonical)
                        matched_brands.append(bcls.canonical)
                for b in extract_brands_from_text(cleaned, is_medical=is_med, strong_only=False):
                    if not b:
                        continue
                    matched_alias_by_brand.setdefault(b, cleaned[:128])
                    if b not in seen_brands:
                        seen_brands.add(b)
                        matched_brands.append(b)
        if not matched_brands:
            return []
        matched_brands = matched_brands[:limit]

        with self.database.tx(deadline=deadline) as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            has_brands_col = conn.execute(
                text("""
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'dom_proc_notices_current'
                      AND column_name = 'brands'
                """)
            ).scalar_one_or_none()
            if has_brands_col is None:
                return []
            rows = conn.execute(
                text("""
                    SELECT
                        b.brand AS brand,
                        c.source_id AS source_id,
                        count(DISTINCT c.fact_id)::bigint AS notice_count,
                        max(COALESCE(c.published_at, c.observed_at)) AS latest_at,
                        (array_agg(c.fact_id ORDER BY COALESCE(c.published_at, c.observed_at) DESC, c.fact_id DESC))[1] AS sample_notice_id,
                        jsonb_agg(c.categories) AS cat_lists
                    FROM dom_proc_notices_current c
                    CROSS JOIN LATERAL unnest(c.brands) AS b(brand)
                    WHERE c.brands && CAST(:brands AS text[])
                      AND b.brand = ANY(CAST(:brands AS text[]))
                    GROUP BY b.brand, c.source_id
                    ORDER BY notice_count DESC, b.brand ASC, c.source_id ASC
                """),
                {"brands": matched_brands},
            ).mappings().all()

        out: list[dict] = []
        for row in rows:
            brand = row["brand"]
            if not isinstance(brand, str) or not brand.strip():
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
            entry: dict = {
                "brand": brand.strip()[:128],
                "source_id": row["source_id"],
                "notice_count": int(row["notice_count"] or 0),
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
            has_brands_col = conn.execute(
                text("""
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'dom_proc_notices_current'
                      AND column_name = 'brands'
                """)
            ).scalar_one_or_none()
            if has_brands_col is None:
                return []
            rows = conn.execute(
                text(f"""
                    SELECT
                        b.brand AS brand,
                        c.source_id AS source_id,
                        count(DISTINCT c.fact_id)::bigint AS notice_count,
                        max(COALESCE(c.published_at, c.observed_at)) AS latest_at,
                        (array_agg(c.fact_id ORDER BY COALESCE(c.published_at, c.observed_at) DESC, c.fact_id DESC))[1] AS sample_notice_id,
                        jsonb_agg(c.categories) AS cat_lists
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
