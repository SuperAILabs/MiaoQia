"""Persistent L1-L3 content deduplication & cross-source canonical project cluster engine."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import re

from sqlalchemy import Connection, text

from miaoqia.kernel import ids
from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    dice_3gram,
    is_junk_core_title,
    normalize_buyer_equiv_name,
    normalize_core_title,
    is_ndrc_approval_code,
    normalize_project_code,
    region_compatible,
    simhash_hamming,
)

from ..domain.clustering import (
    _SHORT_LOT_RE,
    _TITLE_CODE_RE,
    _buyers_compatible,
    _extract_sequence_batch_token,
    _has_conflicting_he_codes,
    _pub_days_diff,
    build_canonical_key_record,
    _same_he_project_sibling_lots,
    elect_cluster_representatives,
    evaluate_cluster_match,
    has_hard_cluster_conflict,
)
from ..domain.notice_projection import _cny_decimal, _instant_dt, extract_search_metadata_fields
from ..domain.project_ledger_reducer import (
    extract_ordinals_from_text,
    notice_fact_to_ledger_record,
    parse_lot_ref,
)
from ..domain.typed_project_codes import (
    CodeClass,
    bridge_by_investment_approval_code,
    classify_code,
    extract_notice_code_profile,
    is_platform_wrapper_code,
    partition_cluster_by_typed_codes,
)

log = logging.getLogger("miaoqia.domain_intelligence.clusters")

MAX_NO_CODE_CLUSTER_SIZE = 20
_NT_ID_RE = re.compile(r"^ntc_[0-9A-HJKMNP-TV-Z]{26}$")


def _advisory_lock_keys(conn: Connection, prefix: str, raw_keys: list[str]) -> int | None:
    uniq = [k for k in set(raw_keys) if k]
    if not uniq:
        return None
    return conn.execute(
        text("""
            SELECT max(h) FROM (
                SELECT h FROM (
                    SELECT DISTINCT hashtext(:pref || k) AS h
                    FROM unnest(CAST(:ks AS text[])) AS k
                    ORDER BY h
                ) locks
                WHERE pg_advisory_xact_lock(h) IS NOT NULL
            ) done
        """),
        {"pref": prefix, "ks": uniq},
    ).scalar_one_or_none()


def _recompute_or_delete_cluster(conn: Connection, cluster_id: str, *, emit_stage_sync_outbox: bool = True) -> dict | None:
    members = [
        dict(r)
        for r in conn.execute(
            text("""
                SELECT k.*, m.is_content_dup AS member_is_dup, cur.project_stage,
                       cur.published_at AS cur_published_at,
                       cur.published_at_source AS cur_published_at_source,
                       cur.first_observed_at AS cur_first_observed_at,
                       df.current_version AS fact_version,
                       dv.content AS fact_content,
                       dv.content->'title'->>'value' AS member_title,
                       cur.bid_submission_at AS bid_deadline_at,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' THEN jsonb_array_length(dv.content->'lots') ELSE 0 END AS lot_count,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->>'lot_key' ELSE NULL END AS lot0_key,
                       CASE WHEN jsonb_typeof(dv.content->'lots') = 'array' AND jsonb_array_length(dv.content->'lots') = 1 THEN dv.content->'lots'->0->'name'->>'value' ELSE NULL END AS lot0_name,
                       COALESCE(cur.award_amount_cny, cur.budget_cny) AS effective_amount_cny
                FROM dom_project_cluster_members m
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                LEFT JOIN dom_facts df ON df.id = m.fact_id
                LEFT JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE m.cluster_id = :cid
            """),
            {"cid": cluster_id},
        ).mappings().all()
    ]
    if not members:
        conn.execute(text("DELETE FROM dom_project_clusters WHERE cluster_id = :cid"), {"cid": cluster_id})
        return None
    for m in members:
        cur_pub = m.get("cur_published_at")
        if isinstance(cur_pub, datetime) and (not m.get("has_valid_pub_at") or m.get("cur_published_at_source") == "portal_list"):
            m["effective_pub_at"] = cur_pub
            m["has_valid_pub_at"] = True
    all_sources = frozenset(m["source_id"] for m in members)
    from .source_catalog import load_default_excluded_sources

    excluded = load_default_excluded_sources()
    admitted_sources = frozenset(s for s in all_sources if s not in excluded)
    eff_sources = admitted_sources if admitted_sources else all_sources
    elected = elect_cluster_representatives(members, eff_sources)
    if elected["cluster_stage"] in ("announced", "amended") and any(
        m.get("source_id") in eff_sources and m.get("notice_type") in ("award", "contract")
        for m in members
    ):
        from .projects import _build_project_body

        proj_mems: list[dict] = []
        for m in members:
            if m.get("source_id") not in eff_sources or not isinstance(m.get("fact_content"), dict):
                continue
            fc = dict(m["fact_content"])
            fc["id"] = str(m["fact_id"])
            fc["version"] = int(m.get("fact_version") or 1)
            fc["_source_id"] = str(m.get("source_id") or "")
            fc["_source_tier"] = int(m.get("source_tier") or 3)
            fc["_is_content_dup"] = bool(m.get("member_is_dup") or m.get("is_content_dup"))
            obs_dt = m.get("cur_first_observed_at") or m.get("observed_at")
            if isinstance(obs_dt, datetime):
                obs_utc = obs_dt if obs_dt.tzinfo is not None else obs_dt.replace(tzinfo=timezone.utc)
                fc["_observed_at"] = obs_utc.isoformat()
            cur_pub = m.get("cur_published_at")
            if m.get("cur_published_at_source") == "portal_list" and isinstance(cur_pub, datetime):
                pdt = cur_pub if cur_pub.tzinfo is not None else cur_pub.replace(tzinfo=timezone.utc)
                fc["_portal_published_at"] = pdt.isoformat()
            proj_mems.append(fc)
        if proj_mems:
            canon_stage = _build_project_body(proj_mems, cluster_id).get("stage")
            if canon_stage in ("awarded", "contracted"):
                elected = {**elected, "cluster_stage": canon_stage}
    member_cnt = len(members)
    has_he = any(bool(m["code_high_entropy"]) for m in members)
    scopes = {m["scope"] for m in members if m.get("scope")}
    single_scope = next(iter(scopes)) if len(scopes) == 1 else None
    prev_stage = conn.execute(
        text("SELECT cluster_stage FROM dom_project_clusters WHERE cluster_id = :cid"),
        {"cid": cluster_id},
    ).scalar_one_or_none()
    conn.execute(
        text("""
            UPDATE dom_project_clusters
            SET member_count = :cnt,
                has_high_entropy_code = :he,
                rep_fact_id = :rep,
                cluster_stage = :st,
                scope = COALESCE(:sc, scope),
                updated_at = now()
            WHERE cluster_id = :cid
        """),
        {
            "cnt": member_cnt,
            "he": has_he,
            "rep": elected["rep_fact_id"],
            "st": elected["cluster_stage"],
            "sc": single_scope,
            "cid": cluster_id,
        },
    )
    changed_fids: list[str] = []
    new_stage = elected["cluster_stage"]
    if new_stage and (prev_stage != new_stage or any(m.get("project_stage") != new_stage for m in members)):
        member_fids = [str(m["fact_id"]) for m in members if m.get("fact_id")]
        changed_fids = [
            str(r)
            for r in conn.execute(
                text("""
                    UPDATE dom_proc_notices_current
                    SET project_stage = :st
                    WHERE fact_id = ANY(:fids)
                      AND project_stage IS DISTINCT FROM :st
                    RETURNING fact_id
                """),
                {"fids": member_fids, "st": new_stage},
            ).scalars().all()
        ]
        conn.execute(
            text("""
                UPDATE dom_award_lines
                SET project_stage = :st, updated_at = now()
                WHERE cluster_id = :cid
                  AND project_stage IS DISTINCT FROM :st
            """),
            {"cid": cluster_id, "st": new_stage},
        )
        if changed_fids and emit_stage_sync_outbox:
            _emit_fact_upserted_outbox(conn, changed_fids)
    return {
        "rep_fact_id": elected["rep_fact_id"],
        "cluster_stage": elected["cluster_stage"],
        "member_count": member_cnt,
        "has_high_entropy_code": has_he,
        "stage_synced_fids": changed_fids,
    }


def upsert_buyer_alias(
    conn: Connection,
    *,
    buyer: object,
    province_prefix: str,
    fact_id: str,
) -> None:
    """Persist verified (norm_name, province_prefix) -> uscc mapping observed on a single notice."""
    if not isinstance(buyer, dict):
        return
    uscc = (buyer.get("uscc") or "").strip()
    norm_name = normalize_buyer_equiv_name(buyer.get("name_raw"))
    if not uscc or not norm_name:
        return
    conn.execute(
        text("""
            INSERT INTO dom_buyer_aliases (norm_name, province_prefix, uscc, sample_fact_id)
            VALUES (:n, :p, :u, :f)
            ON CONFLICT (norm_name, province_prefix, uscc) DO NOTHING
        """),
        {"n": norm_name, "p": province_prefix or "", "u": uscc, "f": fact_id},
    )


def resolve_buyer_uscc(
    conn: Connection,
    *,
    norm_name: str | None,
    province_prefix: str = "",
) -> str | None:
    """Return unique USCC for normalized buyer name (province-scoped first, then global if unambiguous)."""
    if not norm_name:
        return None
    if province_prefix:
        rows = conn.execute(
            text("""
                SELECT DISTINCT uscc FROM dom_buyer_aliases
                WHERE norm_name = :n AND province_prefix = :p
                LIMIT 2
            """),
            {"n": norm_name, "p": province_prefix},
        ).scalars().all()
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            return None
    rows = conn.execute(
        text("""
            SELECT DISTINCT uscc FROM dom_buyer_aliases
            WHERE norm_name = :n
            LIMIT 2
        """),
        {"n": norm_name},
    ).scalars().all()
    return rows[0] if len(rows) == 1 else None


def _load_candidates(conn: Connection, rec: dict, *, fact: dict | None = None) -> list[dict]:
    """Run bounded index-backed candidate probes (never full-table scan)."""
    cand_map: dict[str, dict] = {}
    select_cols = """
        SELECT k.fact_id, k.fact_version, k.source_id, k.source_tier, k.notice_type,
               k.stage_bucket, k.scope, k.region_code, k.province_prefix,
               k.code_norm, k.code_base_norm, k.subproject_token, k.code_high_entropy,
               k.buyer_equiv_key, k.buyer_name_norm, k.core_title_norm, k.title_stem_len,
               k.body_sha256, k.body_simhash, k.is_content_dup, k.content_dup_of,
               k.completeness_score, k.effective_pub_at, k.has_amount, k.has_budget, k.has_award,
               k.orig_ref_code, k.orig_ref_title, k.project_id,
               m.cluster_id, m.match_tier, m.match_rule
        FROM dom_notice_canonical_keys k
        LEFT JOIN dom_project_cluster_members m ON m.fact_id = k.fact_id
    """

    def _collect(sql: str, params: dict) -> None:
        for row in conn.execute(text(select_cols + sql), params).mappings().all():
            fid = row["fact_id"]
            if fid != rec["fact_id"] and fid not in cand_map:
                cand_map[fid] = dict(row)

    _collect(" WHERE k.body_sha256 = :bh LIMIT 32", {"bh": rec["body_sha256"]})

    for bcol in ("simhash_b0", "simhash_b1", "simhash_b2", "simhash_b3"):
        _collect(
            f" WHERE k.scope = :scope AND k.stage_bucket = :sb AND k.{bcol} = :bv LIMIT 16",
            {"scope": rec["scope"], "sb": rec["stage_bucket"], "bv": rec[bcol]},
        )

    if rec["code_norm"]:
        _collect(
            " WHERE k.scope = :scope AND k.code_norm = :cn LIMIT 64",
            {"scope": rec["scope"], "cn": rec["code_norm"]},
        )
    if rec["code_base_norm"]:
        _collect(
            " WHERE k.scope = :scope AND k.code_base_norm = :cbn LIMIT 64",
            {"scope": rec["scope"], "cbn": rec["code_base_norm"]},
        )
        _collect(
            " WHERE k.orig_ref_code = :cbn AND k.scope = :scope LIMIT 32",
            {"scope": rec["scope"], "cbn": rec["code_base_norm"]},
        )
    if rec["buyer_equiv_key"]:
        pub_at = rec["effective_pub_at"]
        _collect(
            " WHERE k.buyer_equiv_key = :bq AND k.scope = :scope AND k.effective_pub_at BETWEEN :low AND :high LIMIT 64",
            {
                "bq": rec["buyer_equiv_key"],
                "scope": rec["scope"],
                "low": pub_at - timedelta(days=185),
                "high": pub_at + timedelta(days=185),
            },
        )
    if rec.get("buyer_name_norm"):
        pub_at = rec["effective_pub_at"]
        _collect(
            " WHERE k.buyer_name_norm = :bnn AND k.scope = :scope AND k.effective_pub_at BETWEEN :low AND :high LIMIT 64",
            {
                "bnn": rec["buyer_name_norm"],
                "scope": rec["scope"],
                "low": pub_at - timedelta(days=185),
                "high": pub_at + timedelta(days=185),
            },
        )
    if rec["title_stem_len"] >= 10 and rec["core_title_norm"]:
        _collect(
            " WHERE k.core_title_norm = :ctn AND k.scope = :scope AND k.title_stem_len >= 10 LIMIT 32",
            {"ctn": rec["core_title_norm"], "scope": rec["scope"]},
        )
    if rec["orig_ref_code"]:
        _collect(
            " WHERE (k.code_norm = :orc OR k.code_base_norm = :orc) AND k.scope = :scope LIMIT 32",
            {"orc": rec["orig_ref_code"], "scope": rec["scope"]},
        )
    if rec["orig_ref_title"]:
        _collect(
            " WHERE k.core_title_norm = :ort AND k.scope = :scope LIMIT 32",
            {"ort": rec["orig_ref_title"], "scope": rec["scope"]},
        )
    if rec["project_id"]:
        _collect(" WHERE k.project_id = :pid LIMIT 64", {"pid": rec["project_id"]})
    if not rec.get("code_high_entropy") and rec.get("effective_pub_at"):
        probe_amt: Decimal | None = None
        if isinstance(fact, dict):
            pm = extract_search_metadata_fields(fact)
            raw_pa = (
                pm.get("award_amount_cny")
                if pm.get("award_amount_cny") is not None
                else (pm.get("budget_cny") if pm.get("budget_cny") is not None else pm.get("effective_amount_cny"))
            )
            if isinstance(raw_pa, (int, float)) and raw_pa > 0:
                probe_amt = Decimal(str(raw_pa))
        else:
            prow = conn.execute(
                text("SELECT COALESCE(award_amount_cny, budget_cny) AS amt FROM dom_proc_notices_current WHERE fact_id = :fid"),
                {"fid": rec["fact_id"]},
            ).first()
            if prow and prow.amt is not None and Decimal(str(prow.amt)) > 0:
                probe_amt = Decimal(str(prow.amt))
        pub_at = _instant_dt(rec.get("effective_pub_at"))
        if probe_amt is not None and probe_amt > 0 and pub_at is not None:
            r_real_prov = "" if (rec.get("province_prefix") or "") in ("", "00", "10") else rec["province_prefix"]
            prov_clause = (
                ""
                if (rec.get("source_tier") == 4 or not r_real_prov)
                else "AND (k.source_tier = 4 OR k.province_prefix IN ('', '00', '10') OR k.province_prefix = :prov)"
            )
            _collect(
                f""" JOIN dom_proc_notices_current cur ON cur.fact_id = k.fact_id
                     WHERE cur.published_at BETWEEN :low_dt AND :high_dt
                       AND k.source_id <> :sid
                       AND k.scope = :scope
                       {prov_clause}
                       AND (
                           (cur.budget_cny BETWEEN :low_amt AND :high_amt)
                           OR (cur.award_amount_cny BETWEEN :low_amt AND :high_amt)
                       )
                     LIMIT 32""",
                {
                    "low_dt": pub_at - timedelta(days=14),
                    "high_dt": pub_at + timedelta(days=14),
                    "sid": rec["source_id"],
                    "scope": rec["scope"],
                    "prov": r_real_prov,
                    "low_amt": probe_amt * Decimal("0.99"),
                    "high_amt": probe_amt * Decimal("1.01"),
                },
            )

    return list(cand_map.values())


def _log_cluster_event(
    conn: Connection,
    *,
    event_type: str,
    cluster_id: str,
    merged_from_cluster_id: str | None = None,
    fact_id: str | None = None,
    match_rule: str | None = None,
    details: dict | None = None,
) -> None:
    conn.execute(
        text("""
            INSERT INTO dom_project_cluster_events (
                event_type, cluster_id, merged_from_cluster_id, fact_id, match_rule, details
            ) VALUES (:et, :cid, :mf, :fid, :mr, CAST(:det AS jsonb))
        """),
        {
            "et": event_type,
            "cid": cluster_id,
            "mf": merged_from_cluster_id,
            "fid": fact_id,
            "mr": match_rule,
            "det": json.dumps(details or {}, ensure_ascii=False),
        },
    )


def _extract_multi_winner_table_sig(fact: dict) -> frozenset[tuple[str, str]] | None:
    """Return canonical {(winner_name, cny_price)} set when a notice carries >=2 priced winners (full-project table)."""
    pairs: set[tuple[str, str]] = set()
    for lot in fact.get("lots") or ():
        if not isinstance(lot, dict):
            continue
        for br in lot.get("bid_results") or ():
            if not isinstance(br, dict):
                continue
            if (
                br.get("stage") != "award"
                or br.get("is_winner") is False
                or br.get("result_kind") == "framework_shortlist"
                or br.get("price_kind") != "total"
            ):
                continue
            bidder = br.get("bidder")
            raw_name = (bidder.get("name_raw") or "").strip() if isinstance(bidder, dict) else ""
            if not raw_name:
                continue
            clean_name = _canon.clean_org_name(raw_name) or raw_name
            pdec = _cny_decimal(br.get("price"))
            if pdec is None or pdec <= 0:
                continue
            s = format(pdec.normalize(), "f")
            if "." in s:
                s = s.rstrip("0").rstrip(".") or "0"
            pairs.add((clean_name, s))
    return frozenset(pairs) if len(pairs) >= 2 else None


def _sync_award_lines_cluster_state(
    conn: Connection,
    *,
    fact_id: str,
    target_cid: str,
    is_content_dup: bool,
    old_cids: list[str],
    acquire_locks: bool = True,
) -> None:
    """Keep dom_award_lines / dom_award_brand_lines aligned after cluster assignment, split, or dedup flip."""
    from .award_lines import recompute_cluster_award_lines

    conn.execute(
        text("""
            UPDATE dom_award_lines
            SET cluster_id = :target,
                is_content_dup = :dup,
                updated_at = now()
            WHERE fact_id = :fid
              AND (cluster_id IS DISTINCT FROM :target OR is_content_dup IS DISTINCT FROM :dup)
        """),
        {"target": target_cid, "dup": is_content_dup, "fid": fact_id},
    )
    conn.execute(
        text("""
            UPDATE dom_award_brand_lines
            SET cluster_id = :target,
                is_content_dup = :dup,
                updated_at = now()
            WHERE fact_id = :fid
              AND (cluster_id IS DISTINCT FROM :target OR is_content_dup IS DISTINCT FROM :dup)
        """),
        {"target": target_cid, "dup": is_content_dup, "fid": fact_id},
    )
    conn.execute(
        text("""
            UPDATE dom_award_item_quotes
            SET cluster_id = :target,
                is_content_dup = :dup,
                updated_at = now()
            WHERE fact_id = :fid
              AND (cluster_id IS DISTINCT FROM :target OR is_content_dup IS DISTINCT FROM :dup)
        """),
        {"target": target_cid, "dup": is_content_dup, "fid": fact_id},
    )
    recompute_cluster_award_lines(conn, target_cid, acquire_locks=acquire_locks)
    for ocid in sorted({c for c in old_cids if c and c != target_cid}):
        if conn.execute(text("SELECT 1 FROM dom_project_clusters WHERE cluster_id = :c"), {"c": ocid}).first():
            recompute_cluster_award_lines(conn, ocid, acquire_locks=acquire_locks)


def cluster_notice(
    conn: Connection,
    fact: dict,
    *,
    source_id: str,
    source_key: str | None = None,
    project_id: str | None = None,
    effective_pub_at: datetime | None = None,
    published_at_source: str = "observed_fallback",
    acquire_locks: bool = True,
    emit_stage_sync_outbox: bool = True,
) -> dict:
    """Persistently assign/merge a materialized notice into dom_project_clusters."""
    fact_id = fact["id"]
    is_pure_public = (
        fact.get("classification") == "public"
        and sorted(fact.get("rights_tags") or ()) == [f"public:{source_id}"]
    )
    if not is_pure_public:
        prev_row = conn.execute(
            text("SELECT cluster_id, is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
            {"fid": fact_id},
        ).first()
        prev_cid = prev_row[0] if prev_row is not None else None
        prev_was_dup = bool(prev_row[1]) if prev_row is not None else False
        if prev_cid:
            if acquire_locks:
                _advisory_lock_keys(conn, "pcl:", [prev_cid])
            conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = :fid"), {"fid": fact_id})
            conn.execute(text("DELETE FROM dom_notice_canonical_keys WHERE fact_id = :fid"), {"fid": fact_id})
            _recompute_or_delete_cluster(conn, prev_cid)
            from .award_lines import recompute_cluster_award_lines
            conn.execute(text("DELETE FROM dom_award_lines WHERE fact_id = :fid"), {"fid": fact_id})
            conn.execute(text("DELETE FROM dom_award_brand_lines WHERE fact_id = :fid"), {"fid": fact_id})
            conn.execute(text("DELETE FROM dom_award_item_quotes WHERE fact_id = :fid"), {"fid": fact_id})
            recompute_cluster_award_lines(conn, prev_cid, acquire_locks=acquire_locks)
        return {
            "cluster_id": None,
            "is_content_dup": False,
            "previous_cluster_id": prev_cid,
            "was_content_dup": prev_was_dup,
            "rep_changed": False,
            "merged_from_clusters": [],
        }

    if project_id is None or effective_pub_at is None:
        cur_row = conn.execute(
            text("""
                SELECT project_id, published_at, published_at_source
                FROM dom_proc_notices_current
                WHERE fact_id = :fid
            """),
            {"fid": fact_id},
        ).mappings().one_or_none()
        if cur_row is not None:
            if project_id is None:
                project_id = cur_row["project_id"]
            if effective_pub_at is None and cur_row["published_at"] is not None:
                effective_pub_at = cur_row["published_at"]
            if cur_row["published_at_source"]:
                published_at_source = cur_row["published_at_source"]

    fact_in = {**fact, "source_key": source_key} if (source_key and "source_key" not in fact) else fact
    buyer = fact_in.get("buyer") if isinstance(fact_in.get("buyer"), dict) else {}
    norm_buyer = normalize_buyer_equiv_name(buyer.get("name_raw"))
    rec_probe = build_canonical_key_record(
        fact_in,
        source_id=source_id,
        effective_pub_at=effective_pub_at,
        published_at_source=published_at_source,
        project_id=project_id,
    )
    if buyer.get("uscc"):
        upsert_buyer_alias(conn, buyer=buyer, province_prefix=rec_probe["province_prefix"], fact_id=fact_id)
        rec = rec_probe
    else:
        inferred_uscc = resolve_buyer_uscc(conn, norm_name=norm_buyer, province_prefix=rec_probe["province_prefix"])
        if inferred_uscc:
            rec = build_canonical_key_record(
                fact_in,
                source_id=source_id,
                buyer_uscc_override=inferred_uscc,
                effective_pub_at=effective_pub_at,
                published_at_source=published_at_source,
                project_id=project_id,
            )
        else:
            rec = rec_probe

    match_lock_keys = [f"body:{rec['body_sha256']}"]
    if rec["code_norm"]:
        match_lock_keys.append(f"code:{rec['scope']}:{rec['code_norm']}")
    if rec["code_base_norm"]:
        match_lock_keys.append(f"base:{rec['scope']}:{rec['code_base_norm']}")
    if rec["orig_ref_code"]:
        match_lock_keys.append(f"code:{rec['scope']}:{rec['orig_ref_code']}")
    if rec["title_stem_len"] >= 10 and rec["core_title_norm"]:
        match_lock_keys.append(f"title:{rec['scope']}:{rec['core_title_norm']}")
    if rec["orig_ref_title"]:
        match_lock_keys.append(f"title:{rec['scope']}:{rec['orig_ref_title']}")
    if rec["project_id"]:
        match_lock_keys.append(f"pp:{rec['project_id']}")
    if acquire_locks:
        _advisory_lock_keys(conn, "pcl-key:", match_lock_keys)

    candidates = _load_candidates(conn, rec, fact=fact_in)
    matched: list[tuple[dict, tuple[int, str, float]]] = []
    self_multi_sig: frozenset[tuple[str, str]] | None = None
    self_multi_sig_loaded = False
    meta_cache: dict[str, tuple[set[str], Decimal | None, Decimal | None]] = {}
    raw_title_cache: dict[str, str] = {}

    def _raw_title_for(fid_key: str, *, fact_obj: dict | None = None) -> str:
        cached = raw_title_cache.get(fid_key)
        if cached is not None:
            return cached
        if isinstance(fact_obj, dict):
            val = ((fact_obj.get("title") or {}).get("value") or "").strip()
        else:
            val = conn.execute(
                text("""
                    SELECT COALESCE(
                        (SELECT title FROM dom_proc_notices_current WHERE fact_id = :fid),
                        (
                            SELECT v.content->'title'->>'value'
                            FROM dom_facts f
                            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                            WHERE f.id = :fid
                        )
                    )
                """),
                {"fid": fid_key},
            ).scalar_one_or_none()
            val = (val or "").strip() if isinstance(val, str) else ""
        raw_title_cache[fid_key] = val
        return val

    def _notice_award_meta(fid_key: str, *, fact_obj: dict | None = None) -> tuple[set[str], Decimal | None, Decimal | None]:
        cached = meta_cache.get(fid_key)
        if cached is not None:
            return cached
        wins: set[str] = set()
        amt_d: Decimal | None = None
        bgt_d: Decimal | None = None
        if fact_obj is not None:
            m = extract_search_metadata_fields(fact_obj)
            for wn in m.get("winners") or ():
                cw = _canon.clean_org_name(wn)
                if cw:
                    wins.add(cw)
            raw_amt = m.get("award_amount_cny") if m.get("award_amount_cny") is not None else m.get("effective_amount_cny")
            raw_bgt = m.get("budget_cny")
            amt_d = Decimal(str(raw_amt)) if isinstance(raw_amt, (int, float)) and raw_amt > 0 else None
            bgt_d = Decimal(str(raw_bgt)) if isinstance(raw_bgt, (int, float)) and raw_bgt > 0 else None
        else:
            row = conn.execute(
                text("""
                    SELECT winner_names, award_amount_cny, budget_cny
                    FROM dom_proc_notices_current
                    WHERE fact_id = :fid
                """),
                {"fid": fid_key},
            ).first()
            if row is not None:
                for wn in row.winner_names or ():
                    cw = _canon.clean_org_name(wn)
                    if cw:
                        wins.add(cw)
                raw_amt = row.award_amount_cny if row.award_amount_cny is not None else row.budget_cny
                amt_d = Decimal(str(raw_amt)) if raw_amt is not None and Decimal(str(raw_amt)) > 0 else None
                bgt_d = Decimal(str(row.budget_cny)) if row.budget_cny is not None and Decimal(str(row.budget_cny)) > 0 else None
            else:
                ver_content = conn.execute(
                    text("""
                        SELECT v.content
                        FROM dom_facts f
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        WHERE f.id = :fid
                    """),
                    {"fid": fid_key},
                ).scalar_one_or_none()
                if isinstance(ver_content, dict):
                    return _notice_award_meta(fid_key, fact_obj=ver_content)
        res_meta = (wins, amt_d, bgt_d)
        meta_cache[fid_key] = res_meta
        return res_meta

    for cand in candidates:
        ev = evaluate_cluster_match(rec, cand)
        if ev is not None and ev[1] == "same_source_stage_dual_code":
            _, s_amt, s_bgt = _notice_award_meta(rec["fact_id"], fact_obj=fact)
            _, c_amt, c_bgt = _notice_award_meta(cand["fact_id"])
            if s_bgt is not None and c_bgt is not None and max(s_bgt, c_bgt) / min(s_bgt, c_bgt) > Decimal("2.5"):
                ev = None
            elif s_amt is not None and c_amt is not None and max(s_amt, c_amt) / min(s_amt, c_amt) > Decimal("2.5"):
                ev = None
        if (
            ev is None
            and {rec.get("stage_bucket"), cand.get("stage_bucket")} == {"award", "contract"}
            and rec.get("scope") == cand.get("scope")
            and not has_hard_cluster_conflict(rec, cand)
            and _buyers_compatible(
                rec.get("buyer_equiv_key"),
                cand.get("buyer_equiv_key"),
                rec.get("buyer_name_norm"),
                cand.get("buyer_name_norm"),
            )
            and region_compatible(rec.get("region_code"), cand.get("region_code"))
        ):
            r_dt = _instant_dt(rec.get("effective_pub_at"))
            c_dt = _instant_dt(cand.get("effective_pub_at"))
            aw_dt, ct_dt = (r_dt, c_dt) if rec.get("stage_bucket") == "award" else (c_dt, r_dt)
            ordered_window = (
                aw_dt is not None
                and ct_dt is not None
                and -7.0 <= (ct_dt - aw_dt).total_seconds() / 86400.0 <= 180.0
            )
            dice = dice_3gram(rec.get("core_title_norm") or "", cand.get("core_title_norm") or "")
            if ordered_window and dice >= 0.50:
                s_wins, s_amt, _ = _notice_award_meta(rec["fact_id"], fact_obj=fact)
                c_wins, c_amt, _ = _notice_award_meta(cand["fact_id"])
                if (
                    s_wins
                    and c_wins
                    and (s_wins & c_wins)
                    and s_amt is not None
                    and c_amt is not None
                    and abs(s_amt - c_amt) / max(s_amt, c_amt) <= Decimal("0.01")
                ):
                    ev = (3, "award_contract_winner_amount", 0.90)
        r_real_prov = "" if (rec.get("province_prefix") or "") in ("", "00", "10") else str(rec.get("province_prefix") or "")
        c_real_prov = "" if (cand.get("province_prefix") or "") in ("", "00", "10") else str(cand.get("province_prefix") or "")
        is_t4_pair = rec.get("source_tier") == 4 or cand.get("source_tier") == 4
        if (
            ev is None
            and rec["source_id"] != cand.get("source_id")
            and rec.get("scope") == cand.get("scope")
            and not has_hard_cluster_conflict(rec, cand)
            and not _has_conflicting_he_codes(rec, cand)
            and region_compatible(
                rec.get("region_code"),
                cand.get("region_code"),
                allow_central_cross_province=is_t4_pair,
            )
            and (
                not r_real_prov
                or not c_real_prov
                or r_real_prov == c_real_prov
            )
            and (
                not ((rec.get("buyer_equiv_key") or rec.get("buyer_name_norm")) and (cand.get("buyer_equiv_key") or cand.get("buyer_name_norm")))
                or _buyers_compatible(
                    rec.get("buyer_equiv_key"),
                    cand.get("buyer_equiv_key"),
                    rec.get("buyer_name_norm"),
                    cand.get("buyer_name_norm"),
                )
            )
        ):
            t1 = (rec.get("core_title_norm") or "").strip()
            t2 = (cand.get("core_title_norm") or "").strip()
            pub_days = _pub_days_diff(rec.get("effective_pub_at"), cand.get("effective_pub_at"))
            len_min = min(len(t1), len(t2))
            len_max = max(len(t1), len(t2))
            len_ratio = (len_min / len_max) if len_max > 0 else 0.0
            case_a_title = bool(t1 and t2 and t1 == t2 and len(t1) >= 14 and (pub_days is None or pub_days <= 30.0))
            contained = bool(len_min >= 16 and len_ratio >= 0.78 and (t1 in t2 or t2 in t1))
            near_dice = bool(len_min >= 12 and dice_3gram(t1, t2) >= 0.88)
            same_prov_pair = bool(r_real_prov and r_real_prov == c_real_prov)
            both_have_buyer = bool(
                (rec.get("buyer_equiv_key") or rec.get("buyer_name_norm"))
                and (cand.get("buyer_equiv_key") or cand.get("buyer_name_norm"))
            )
            case_b_title = bool(
                not case_a_title
                and (same_prov_pair or (is_t4_pair and (not r_real_prov or not c_real_prov) and both_have_buyer))
                and (contained or near_dice)
                and (pub_days is None or pub_days <= 14.0)
            )
            if case_a_title or case_b_title:
                s_wins, s_amt, s_bgt = _notice_award_meta(rec["fact_id"], fact_obj=fact)
                c_wins, c_amt, c_bgt = _notice_award_meta(cand["fact_id"])
                winners_disjoint = bool(s_wins and c_wins and not (s_wins & c_wins))
                r_raw = _raw_title_for(rec["fact_id"], fact_obj=fact)
                c_raw = _raw_title_for(cand["fact_id"])
                title_guard_ok = True
                if r_raw and c_raw:
                    r_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(r_raw)}
                    c_tc = {m.group(0).upper() for m in _TITLE_CODE_RE.finditer(c_raw)}
                    if r_tc and c_tc and r_tc.isdisjoint(c_tc):
                        title_guard_ok = False
                    r_lots = {m.group(1).upper() for m in _SHORT_LOT_RE.finditer(r_raw)}
                    c_lots = {m.group(1).upper() for m in _SHORT_LOT_RE.finditer(c_raw)}
                    if len(r_lots) == 1 and len(c_lots) == 1 and r_lots != c_lots:
                        title_guard_ok = False
                if not winners_disjoint and title_guard_ok:
                    both_codeless = not rec.get("code_high_entropy") and not cand.get("code_high_entropy")
                    both_have_buyer = bool(
                        (rec.get("buyer_equiv_key") or rec.get("buyer_name_norm"))
                        and (cand.get("buyer_equiv_key") or cand.get("buyer_name_norm"))
                    )
                    bgt_ok = bool(
                        s_bgt is not None
                        and c_bgt is not None
                        and abs(s_bgt - c_bgt) / max(s_bgt, c_bgt) <= Decimal("0.01")
                    )
                    aw_ok = bool(
                        s_amt is not None
                        and c_amt is not None
                        and abs(s_amt - c_amt) / max(s_amt, c_amt) <= Decimal("0.01")
                    )
                    amt_match_1pct = bgt_ok or aw_ok
                    winners_overlap = bool(s_wins and c_wins and (s_wins & c_wins))
                    if both_codeless or both_have_buyer:
                        if case_a_title:
                            same_stage_anchor = bool(
                                both_codeless
                                and rec.get("stage_bucket") == cand.get("stage_bucket")
                                and pub_days is not None
                                and pub_days <= 7.0
                                and len(t1) >= 18
                                and same_prov_pair
                            )
                            if amt_match_1pct or winners_overlap or same_stage_anchor:
                                ev = (3, "cross_portal_codeless_mirror", 0.91)
                        elif amt_match_1pct:
                            ev = (3, "cross_portal_codeless_mirror", 0.91)
        if (
            (ev is None or ev[1] in ("simhash_near_dup", "high_entropy_code"))
            and rec["notice_type"] == "award"
            and cand.get("notice_type") == "award"
            and cand.get("source_id") == rec["source_id"]
            and cand.get("scope") == rec["scope"]
            and rec.get("code_high_entropy")
            and cand.get("code_high_entropy")
            and rec.get("code_norm")
            and rec["code_norm"] == cand.get("code_norm")
            and rec.get("subproject_token")
            and cand.get("subproject_token")
            and rec["subproject_token"] != cand["subproject_token"]
            and simhash_hamming(int(rec["body_simhash"]), int(cand["body_simhash"])) <= 8
            and _buyers_compatible(
                rec.get("buyer_equiv_key"),
                cand.get("buyer_equiv_key"),
                rec.get("buyer_name_norm"),
                cand.get("buyer_name_norm"),
            )
        ):
            if not self_multi_sig_loaded:
                self_multi_sig = _extract_multi_winner_table_sig(fact)
                self_multi_sig_loaded = True
            if self_multi_sig is not None:
                cand_content = conn.execute(
                    text("SELECT content FROM dom_fact_versions WHERE fact_id = :fid AND version = :ver"),
                    {"fid": cand["fact_id"], "ver": int(cand["fact_version"])},
                ).scalar_one_or_none()
                if isinstance(cand_content, dict):
                    cand_sig = _extract_multi_winner_table_sig(cand_content)
                    if cand_sig == self_multi_sig:
                        ev = (0, "same_source_repeated_award_table", 0.99)
        if (
            project_id
            and cand.get("project_id") == project_id
            and rec["scope"] == cand.get("scope")
            and not has_hard_cluster_conflict(rec, cand)
            and not _has_conflicting_he_codes(rec, cand)
        ):
            same_pid_tier = 2 if (rec.get("code_norm") or cand.get("code_norm")) else 3
            if ev is None or ev[0] > same_pid_tier:
                ev = (same_pid_tier, "same_project_id", 1.0 if same_pid_tier == 2 else 0.96)
        if ev is not None:
            matched.append((cand, ev))

    # Same-source exact/near-dup marking (always preserves earlier persisted primary for stability).
    # Guard against marking Round-2 / re-bid notices (二次/重发/重新采购) as content_dup of Round-1.
    def _rebid_round_sig(raw_title: object) -> tuple[bool, str]:
        from ..domain.lifecycle import REBID_TITLE_RE
        m = REBID_TITLE_RE.search(str(raw_title or ""))
        return (m is not None, m.group(0) if m else "")

    raw_same_src = [
        c
        for c, ev in matched
        if c["source_id"] == rec["source_id"]
        and not c["is_content_dup"]
        and ev[0] == 0
        and c["stage_bucket"] == rec["stage_bucket"]
        and (
            ev[1] == "same_source_repeated_award_table"
            or (
                (c.get("subproject_token") or None) == (rec.get("subproject_token") or None)
                and (
                    c["body_sha256"] == rec["body_sha256"]
                    or (
                        simhash_hamming(int(c["body_simhash"]), int(rec["body_simhash"])) <= 2
                        and c["core_title_norm"]
                        and c["core_title_norm"] == rec["core_title_norm"]
                    )
                )
            )
        )
    ]
    same_src_primaries: list[dict] = []
    if raw_same_src:
        rec_raw_title = (fact.get("title") or {}).get("value") if isinstance(fact.get("title"), dict) else ""
        rec_rebid_sig = _rebid_round_sig(rec_raw_title)
        cand_fids = sorted({str(c["fact_id"]) for c in raw_same_src if c.get("fact_id")})
        cand_titles: dict[str, str] = {}
        if cand_fids:
            for tr in conn.execute(
                text("SELECT fact_id, title FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"),
                {"fids": cand_fids},
            ).mappings().all():
                cand_titles[str(tr["fact_id"])] = str(tr["title"] or "")
        same_src_primaries = [
            c for c in raw_same_src
            if _rebid_round_sig(cand_titles.get(str(c["fact_id"]), "")) == rec_rebid_sig
        ]
    if same_src_primaries:
        primary = min(
            same_src_primaries,
            key=lambda c: (c["effective_pub_at"], c["fact_id"]),
        )
        rec["is_content_dup"] = True
        rec["content_dup_of"] = primary["fact_id"]

    key_upsert_res = conn.execute(
        text("""
            INSERT INTO dom_notice_canonical_keys (
                fact_id, fact_version, source_id, source_tier, notice_type, stage_bucket, scope,
                region_code, province_prefix, code_norm, code_base_norm, subproject_token, code_high_entropy,
                buyer_equiv_key, buyer_name_norm, core_title_norm, title_stem_len,
                body_sha256, body_simhash, simhash_b0, simhash_b1, simhash_b2, simhash_b3,
                is_content_dup, content_dup_of, completeness_score, effective_pub_at,
                has_amount, has_budget, has_award, orig_ref_code, orig_ref_title, project_id, updated_at
            ) VALUES (
                :fact_id, :fact_version, :source_id, :source_tier, :notice_type, :stage_bucket, :scope,
                :region_code, :province_prefix, :code_norm, :code_base_norm, :subproject_token, :code_high_entropy,
                :buyer_equiv_key, :buyer_name_norm, :core_title_norm, :title_stem_len,
                :body_sha256, :body_simhash, :simhash_b0, :simhash_b1, :simhash_b2, :simhash_b3,
                :is_content_dup, :content_dup_of, :completeness_score, :effective_pub_at,
                :has_amount, :has_budget, :has_award, :orig_ref_code, :orig_ref_title, :project_id, now()
            )
            ON CONFLICT (fact_id) DO UPDATE SET
                fact_version = EXCLUDED.fact_version,
                source_tier = EXCLUDED.source_tier,
                notice_type = EXCLUDED.notice_type,
                stage_bucket = EXCLUDED.stage_bucket,
                scope = EXCLUDED.scope,
                region_code = EXCLUDED.region_code,
                province_prefix = EXCLUDED.province_prefix,
                code_norm = EXCLUDED.code_norm,
                code_base_norm = EXCLUDED.code_base_norm,
                subproject_token = EXCLUDED.subproject_token,
                code_high_entropy = EXCLUDED.code_high_entropy,
                buyer_equiv_key = EXCLUDED.buyer_equiv_key,
                buyer_name_norm = EXCLUDED.buyer_name_norm,
                core_title_norm = EXCLUDED.core_title_norm,
                title_stem_len = EXCLUDED.title_stem_len,
                body_sha256 = EXCLUDED.body_sha256,
                body_simhash = EXCLUDED.body_simhash,
                simhash_b0 = EXCLUDED.simhash_b0,
                simhash_b1 = EXCLUDED.simhash_b1,
                simhash_b2 = EXCLUDED.simhash_b2,
                simhash_b3 = EXCLUDED.simhash_b3,
                is_content_dup = EXCLUDED.is_content_dup,
                content_dup_of = EXCLUDED.content_dup_of,
                completeness_score = EXCLUDED.completeness_score,
                effective_pub_at = EXCLUDED.effective_pub_at,
                has_amount = EXCLUDED.has_amount,
                has_budget = EXCLUDED.has_budget,
                has_award = EXCLUDED.has_award,
                orig_ref_code = EXCLUDED.orig_ref_code,
                orig_ref_title = EXCLUDED.orig_ref_title,
                project_id = COALESCE(EXCLUDED.project_id, dom_notice_canonical_keys.project_id),
                updated_at = now()
            WHERE
                dom_notice_canonical_keys.fact_version IS DISTINCT FROM EXCLUDED.fact_version
                OR dom_notice_canonical_keys.source_tier IS DISTINCT FROM EXCLUDED.source_tier
                OR dom_notice_canonical_keys.notice_type IS DISTINCT FROM EXCLUDED.notice_type
                OR dom_notice_canonical_keys.stage_bucket IS DISTINCT FROM EXCLUDED.stage_bucket
                OR dom_notice_canonical_keys.scope IS DISTINCT FROM EXCLUDED.scope
                OR dom_notice_canonical_keys.region_code IS DISTINCT FROM EXCLUDED.region_code
                OR dom_notice_canonical_keys.province_prefix IS DISTINCT FROM EXCLUDED.province_prefix
                OR dom_notice_canonical_keys.code_norm IS DISTINCT FROM EXCLUDED.code_norm
                OR dom_notice_canonical_keys.code_base_norm IS DISTINCT FROM EXCLUDED.code_base_norm
                OR dom_notice_canonical_keys.subproject_token IS DISTINCT FROM EXCLUDED.subproject_token
                OR dom_notice_canonical_keys.code_high_entropy IS DISTINCT FROM EXCLUDED.code_high_entropy
                OR dom_notice_canonical_keys.buyer_equiv_key IS DISTINCT FROM EXCLUDED.buyer_equiv_key
                OR dom_notice_canonical_keys.buyer_name_norm IS DISTINCT FROM EXCLUDED.buyer_name_norm
                OR dom_notice_canonical_keys.core_title_norm IS DISTINCT FROM EXCLUDED.core_title_norm
                OR dom_notice_canonical_keys.title_stem_len IS DISTINCT FROM EXCLUDED.title_stem_len
                OR dom_notice_canonical_keys.body_sha256 IS DISTINCT FROM EXCLUDED.body_sha256
                OR dom_notice_canonical_keys.body_simhash IS DISTINCT FROM EXCLUDED.body_simhash
                OR dom_notice_canonical_keys.is_content_dup IS DISTINCT FROM EXCLUDED.is_content_dup
                OR dom_notice_canonical_keys.content_dup_of IS DISTINCT FROM EXCLUDED.content_dup_of
                OR dom_notice_canonical_keys.completeness_score IS DISTINCT FROM EXCLUDED.completeness_score
                OR dom_notice_canonical_keys.effective_pub_at IS DISTINCT FROM EXCLUDED.effective_pub_at
                OR dom_notice_canonical_keys.has_amount IS DISTINCT FROM EXCLUDED.has_amount
                OR dom_notice_canonical_keys.has_budget IS DISTINCT FROM EXCLUDED.has_budget
                OR dom_notice_canonical_keys.has_award IS DISTINCT FROM EXCLUDED.has_award
                OR dom_notice_canonical_keys.orig_ref_code IS DISTINCT FROM EXCLUDED.orig_ref_code
                OR dom_notice_canonical_keys.orig_ref_title IS DISTINCT FROM EXCLUDED.orig_ref_title
                OR (EXCLUDED.project_id IS NOT NULL AND dom_notice_canonical_keys.project_id IS DISTINCT FROM EXCLUDED.project_id)
        """),
        rec,
    )
    key_changed = bool(key_upsert_res.rowcount)
    persisted_dup = conn.execute(
        text("SELECT is_content_dup FROM dom_notice_canonical_keys WHERE fact_id = :fid"),
        {"fid": fact_id},
    ).scalar_one()
    rec["is_content_dup"] = bool(persisted_dup)

    existing_member = conn.execute(
        text("SELECT cluster_id, is_content_dup FROM dom_project_cluster_members WHERE fact_id = :fid"),
        {"fid": fact_id},
    ).first()
    existing_self = existing_member[0] if existing_member is not None else None
    existing_was_dup = bool(existing_member[1]) if existing_member is not None else False

    # Best match per cluster_id
    by_cluster: dict[str, tuple[int, str, float, dict]] = {}
    for cand, ev in matched:
        cid = cand.get("cluster_id")
        if not cid:
            continue
        prev_best = by_cluster.get(cid)
        if prev_best is None or (ev[0], -ev[2]) < (prev_best[0], -prev_best[2]):
            by_cluster[cid] = (ev[0], ev[1], ev[2], cand)

    locked_cids: set[str] = set()
    max_locked_hash: int | None = None
    probe_fids = list({fact_id, *(c["fact_id"] for c, _ in matched)})

    if acquire_locks:
        for _ in range(4):
            needed_cids = sorted(set(by_cluster) | ({existing_self} if existing_self else set()))
            new_cids = sorted(set(needed_cids) - locked_cids)
            if not new_cids:
                break
            hash_rows = conn.execute(
                text("""
                    SELECT k, hashtext('pcl:' || k) AS h
                    FROM unnest(CAST(:ks AS text[])) AS k
                    ORDER BY h
                """),
                {"ks": new_cids},
            ).all()
            min_new_h = min(r.h for r in hash_rows)
            if max_locked_hash is None or min_new_h > max_locked_hash:
                new_max = _advisory_lock_keys(conn, "pcl:", new_cids)
                locked_cids.update(new_cids)
                if new_max is not None:
                    max_locked_hash = new_max if max_locked_hash is None else max(max_locked_hash, new_max)
            else:
                # Bounded ordered blocking lock acquisition (W1b-2: never silently pop/drop clusters)
                ordered_retry = sorted(set(new_cids))
                for r in hash_rows:
                    if r.k in ordered_retry:
                        conn.execute(text("SELECT pg_advisory_xact_lock(:h)"), {"h": r.h})
                        locked_cids.add(r.k)
                        max_locked_hash = max(max_locked_hash, r.h)

            # Re-query current cluster_ids under held advisory locks to reflect concurrent merges
            fresh_cluster_by_fid = {
                r["fact_id"]: r["cluster_id"]
                for r in conn.execute(
                    text("SELECT fact_id, cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                    {"fids": probe_fids},
                ).mappings().all()
            }
            existing_self = fresh_cluster_by_fid.get(fact_id)
            by_cluster = {}
            for cand, ev in matched:
                cid = fresh_cluster_by_fid.get(cand["fact_id"])
                if not cid:
                    continue
                prev_best = by_cluster.get(cid)
                if prev_best is None or (ev[0], -ev[2]) < (prev_best[0], -prev_best[2]):
                    by_cluster[cid] = (ev[0], ev[1], ev[2], cand)

        if any(cid not in locked_cids for cid in by_cluster):
            for cid in list(by_cluster):
                if cid not in locked_cids:
                    by_cluster.pop(cid, None)

    all_cids_cand = sorted(set(by_cluster) | ({existing_self} if existing_self else set()))
    cluster_scopes: dict[str, set[str]] = {}
    cluster_usccs: dict[str, set[str]] = {}
    cluster_seqs: dict[str, set[str]] = {}
    cluster_he_codes: dict[str, set[str]] = {}
    if all_cids_cand:
        for r in conn.execute(
            text("""
                SELECT m.cluster_id, k.fact_id, k.scope, k.buyer_equiv_key, k.core_title_norm,
                       k.code_norm, k.code_high_entropy
                FROM dom_project_cluster_members m
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                WHERE m.cluster_id = ANY(:cids)
            """),
            {"cids": all_cids_cand},
        ).mappings().all():
            if r["fact_id"] == fact_id:
                continue
            cid = r["cluster_id"]
            if sc_m := r["scope"]:
                cluster_scopes.setdefault(cid, set()).add(sc_m)
            bq_m = r["buyer_equiv_key"]
            if isinstance(bq_m, str) and bq_m.startswith("uscc:"):
                cluster_usccs.setdefault(cid, set()).add(bq_m)
            if seq_m := _extract_sequence_batch_token(r["core_title_norm"]):
                cluster_seqs.setdefault(cid, set()).add(seq_m)
            if r["code_high_entropy"] and r["code_norm"]:
                cluster_he_codes.setdefault(cid, set()).add(r["code_norm"])

    bq = rec.get("buyer_equiv_key")
    rec_scope = rec["scope"]
    rec_uscc = bq if isinstance(bq, str) and bq.startswith("uscc:") else None
    rec_seq = _extract_sequence_batch_token(rec.get("core_title_norm"))
    rec_he_code = rec.get("code_norm") if rec.get("code_high_entropy") and rec.get("code_norm") else None
    if by_cluster:
        for bad_cid in [cid for cid in by_cluster if (scs := cluster_scopes.get(cid)) and any(s != rec_scope for s in scs)]:
            by_cluster.pop(bad_cid, None)
    if by_cluster and rec_uscc is not None:
        for bad_cid in [cid for cid in by_cluster if (us := cluster_usccs.get(cid)) and any(u != rec_uscc for u in us)]:
            by_cluster.pop(bad_cid, None)
    if by_cluster and rec_seq is not None:
        for bad_cid in [
            cid
            for cid in by_cluster
            if (sqs := cluster_seqs.get(cid))
            and any(s != rec_seq for s in sqs)
            and not (rec_he_code and rec_he_code in cluster_he_codes.get(cid, set()))
        ]:
            by_cluster.pop(bad_cid, None)

    detached_from_self: str | None = None
    if existing_self and existing_self not in by_cluster:
        self_scope_bad = bool((scs := cluster_scopes.get(existing_self)) and any(s != rec_scope for s in scs))
        self_uscc_bad = bool(
            rec_uscc is not None
            and (us := cluster_usccs.get(existing_self))
            and any(u != rec_uscc for u in us)
        )
        self_seq_bad = bool(
            rec_seq is not None
            and (sqs := cluster_seqs.get(existing_self))
            and any(s != rec_seq for s in sqs)
            and not (rec_he_code and rec_he_code in cluster_he_codes.get(existing_self, set()))
        )
        if self_scope_bad or self_uscc_bad or self_seq_bad:
            detached_from_self = existing_self
            conn.execute(
                text("DELETE FROM dom_project_cluster_members WHERE fact_id = :fid AND cluster_id = :cid"),
                {"fid": fact_id, "cid": existing_self},
            )
            _recompute_or_delete_cluster(conn, existing_self)
            existing_self = None

    all_cids_cand = sorted(set(by_cluster) | ({existing_self} if existing_self else set()))
    cluster_rows = (
        {
            r["cluster_id"]: dict(r)
            for r in conn.execute(
                text("""
                    SELECT cluster_id, scope, cluster_stage, has_high_entropy_code, member_count, rep_fact_id
                    FROM dom_project_clusters
                    WHERE cluster_id = ANY(:cids)
                """),
                {"cids": all_cids_cand},
            ).mappings().all()
        }
        if all_cids_cand
        else {}
    )

    if not cluster_rows:
        cluster_id = ids.new("pcl")
        elected = elect_cluster_representatives([rec], frozenset({source_id}))
        canon_key = (
            f"{rec['scope']}|he:{rec['code_norm']}"
            if rec["code_high_entropy"] and rec["code_norm"]
            else f"{rec['scope']}|pcl:{cluster_id}"
        )
        # Ensure canonical_key uniqueness in rare race/collision fallback
        if conn.execute(text("SELECT 1 FROM dom_project_clusters WHERE canonical_key = :ck"), {"ck": canon_key}).first():
            canon_key = f"{rec['scope']}|pcl:{cluster_id}"
        conn.execute(
            text("""
                INSERT INTO dom_project_clusters (
                    cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code,
                    member_count, rep_fact_id, cluster_stage
                ) VALUES (:cid, :ck, :sc, :pp, :he, 1, :rep, :st)
            """),
            {
                "cid": cluster_id,
                "ck": canon_key,
                "sc": rec["scope"],
                "pp": rec["province_prefix"],
                "he": rec["code_high_entropy"],
                "rep": elected["rep_fact_id"],
                "st": elected["cluster_stage"],
            },
        )
        conn.execute(
            text("""
                INSERT INTO dom_project_cluster_members (
                    cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                ) VALUES (:cid, :fid, :sid, 0, 'seed', 1.0, :dup)
            """),
            {"cid": cluster_id, "fid": fact_id, "sid": source_id, "dup": rec["is_content_dup"]},
        )
        _log_cluster_event(
            conn,
            event_type="created",
            cluster_id=cluster_id,
            fact_id=fact_id,
            match_rule="seed",
            details={"scope": rec["scope"], "code_norm": rec["code_norm"]},
        )
        _sync_award_lines_cluster_state(
            conn,
            fact_id=fact_id,
            target_cid=cluster_id,
            is_content_dup=rec["is_content_dup"],
            old_cids=[detached_from_self or "", existing_self or ""],
            acquire_locks=acquire_locks,
        )
        return {
            "cluster_id": cluster_id,
            "match_tier": 0,
            "match_rule": "seed",
            "is_content_dup": rec["is_content_dup"],
            "rep_fact_id": elected["rep_fact_id"],
            "member_count": 1,
            "previous_cluster_id": detached_from_self or existing_self,
            "was_content_dup": existing_was_dup,
            "rep_changed": True,
            "merged_from_clusters": [],
        }

    # Choose primary target cluster (lexicographically smallest surviving matched cluster, or existing_self)
    all_cids = sorted(cluster_rows)
    live_matched_cids = sorted(cid for cid in by_cluster if cid in cluster_rows)
    target_cid = live_matched_cids[0] if live_matched_cids else existing_self
    target_row = cluster_rows[target_cid]
    best_ev = by_cluster[target_cid] if target_cid in by_cluster else (1, "existing_member", 1.0, rec)
    target_tier, target_rule, target_conf = best_ev[0], best_ev[1], best_ev[2]

    # Circuit breaker for target addition: block unbounded no-code growth AND colliding batch-serial growth.
    running_count = int(target_row["member_count"])
    target_has_he = bool(target_row["has_high_entropy_code"]) or bool(rec["code_high_entropy"])
    from miaoqia.sdk.fingerprint import is_batch_serial_project_code as _is_batch_serial_code
    from ..domain.clustering import _subject_title_dice as _subj_dice_cb
    matched_peer = best_ev[3] if len(best_ev) >= 4 and isinstance(best_ev[3], dict) else {}
    batch_serial_collision = bool(
        running_count >= 4
        and target_rule in ("high_entropy_code", "buyer_code_exact")
        and _is_batch_serial_code(rec.get("code_norm"))
        and _subj_dice_cb(rec, matched_peer) < 0.35
    )
    if existing_self != target_cid and (
        (target_tier >= 3 and not target_has_he and running_count >= MAX_NO_CODE_CLUSTER_SIZE)
        or batch_serial_collision
    ):
        _log_cluster_event(
            conn,
            event_type="circuit_breaker_blocked",
            cluster_id=target_cid,
            fact_id=fact_id,
            match_rule=target_rule,
            details={"reason": "max_no_code_cluster_size", "member_count": running_count},
        )
        if existing_self is not None and existing_self in cluster_rows:
            conn.execute(
                text("""
                    UPDATE dom_project_cluster_members
                    SET is_content_dup = :dup
                    WHERE fact_id = :fid
                """),
                {"dup": rec["is_content_dup"], "fid": fact_id},
            )
            if existing_was_dup != rec["is_content_dup"]:
                _sync_award_lines_cluster_state(
                    conn,
                    fact_id=fact_id,
                    target_cid=existing_self,
                    is_content_dup=rec["is_content_dup"],
                    old_cids=[detached_from_self or ""],
                    acquire_locks=acquire_locks,
                )
            self_row = cluster_rows[existing_self]
            return {
                "cluster_id": existing_self,
                "match_tier": 0,
                "match_rule": "circuit_breaker_blocked",
                "is_content_dup": rec["is_content_dup"],
                "rep_fact_id": self_row["rep_fact_id"],
                "member_count": int(self_row["member_count"]),
                "previous_cluster_id": existing_self,
                "was_content_dup": existing_was_dup,
                "rep_changed": False,
                "merged_from_clusters": [],
            }
        # Isolate into a fresh cluster instead of creating a mega-cluster
        new_cid = ids.new("pcl")
        elected = elect_cluster_representatives([rec], frozenset({source_id}))
        conn.execute(
            text("""
                INSERT INTO dom_project_clusters (
                    cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code,
                    member_count, rep_fact_id, cluster_stage
                ) VALUES (:cid, :ck, :sc, :pp, false, 1, :rep, :st)
            """),
            {
                "cid": new_cid,
                "ck": f"{rec['scope']}|pcl:{new_cid}",
                "sc": rec["scope"],
                "pp": rec["province_prefix"],
                "rep": elected["rep_fact_id"],
                "st": elected["cluster_stage"],
            },
        )
        conn.execute(
            text("""
                INSERT INTO dom_project_cluster_members (
                    cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                ) VALUES (:cid, :fid, :sid, 0, 'circuit_breaker_isolated', 1.0, :dup)
                ON CONFLICT (fact_id) DO UPDATE SET cluster_id = EXCLUDED.cluster_id
            """),
            {"cid": new_cid, "fid": fact_id, "sid": source_id, "dup": rec["is_content_dup"]},
        )
        _sync_award_lines_cluster_state(
            conn,
            fact_id=fact_id,
            target_cid=new_cid,
            is_content_dup=rec["is_content_dup"],
            old_cids=[detached_from_self or "", existing_self or ""],
            acquire_locks=acquire_locks,
        )
        return {
            "cluster_id": new_cid,
            "match_tier": 0,
            "match_rule": "circuit_breaker_isolated",
            "is_content_dup": rec["is_content_dup"],
            "rep_fact_id": elected["rep_fact_id"],
            "member_count": 1,
            "previous_cluster_id": detached_from_self or existing_self,
            "was_content_dup": existing_was_dup,
            "rep_changed": True,
            "merged_from_clusters": [],
        }

    # Transitive merges of any other matched clusters into target_cid
    target_scopes = set(cluster_scopes.get(target_cid, ())) | {rec_scope}
    target_usccs = set(cluster_usccs.get(target_cid, ()))
    if rec_uscc:
        target_usccs.add(rec_uscc)
    target_seqs = set(cluster_seqs.get(target_cid, ()))
    if rec_seq:
        target_seqs.add(rec_seq)
    target_he_codes = set(cluster_he_codes.get(target_cid, ()))
    if rec_he_code:
        target_he_codes.add(rec_he_code)
    merged_away: set[str] = set()
    merged_details: list[dict] = []
    blocked_existing_self = False

    for other_cid in all_cids:
        if other_cid == target_cid:
            continue
        other_row = cluster_rows.get(other_cid)
        if other_row is None:
            continue
        if other_cid == existing_self and not cluster_scopes.get(existing_self):
            continue
        other_scopes = set(cluster_scopes.get(other_cid, ())) | {other_row["scope"]}
        if len(target_scopes | other_scopes) > 1 or target_row["scope"] != other_row["scope"]:
            if other_cid == existing_self:
                blocked_existing_self = True
            continue
        other_usccs = cluster_usccs.get(other_cid, set())
        if target_usccs and other_usccs and len(target_usccs | other_usccs) > 1:
            if other_cid == existing_self:
                blocked_existing_self = True
            continue
        other_seqs = cluster_seqs.get(other_cid, set())
        other_he_codes = cluster_he_codes.get(other_cid, set())
        if (
            target_seqs
            and other_seqs
            and len(target_seqs | other_seqs) > 1
            and not (target_he_codes & other_he_codes)
        ):
            if other_cid == existing_self:
                blocked_existing_self = True
            continue
        ev_other = by_cluster.get(other_cid)
        tier_other = ev_other[0] if ev_other else target_tier
        rule_other = ev_other[1] if ev_other else target_rule
        bridge_tier, bridge_rule = (target_tier, target_rule) if other_cid == existing_self else (tier_other, rule_other)
        combined_count = running_count + int(other_row["member_count"])
        pair_he = target_has_he or bool(other_row["has_high_entropy_code"])
        if max(target_tier, tier_other) >= 3 and not pair_he and combined_count > MAX_NO_CODE_CLUSTER_SIZE:
            _log_cluster_event(
                conn,
                event_type="circuit_breaker_blocked",
                cluster_id=target_cid,
                merged_from_cluster_id=other_cid,
                fact_id=fact_id,
                match_rule=bridge_rule,
                details={"combined_count": combined_count},
            )
            if other_cid == existing_self:
                blocked_existing_self = True
            continue
        _apply_cluster_merge(
            conn,
            target_cid=target_cid,
            other_cid=other_cid,
            trigger_fact_id=fact_id,
            match_rule=bridge_rule,
            match_tier=int(bridge_tier),
        )
        merged_away.add(other_cid)
        merged_details.append(
            {
                "target_cluster_id": target_cid,
                "merged_from_cluster_id": other_cid,
                "match_rule": bridge_rule,
                "match_tier": int(bridge_tier),
                "trigger_fact_id": fact_id,
                "target_rep_fact_id": target_row["rep_fact_id"],
                "merged_from_rep_fact_id": other_row["rep_fact_id"],
                "target_member_count_before": int(target_row["member_count"]),
                "merged_from_member_count_before": int(other_row["member_count"]),
            }
        )
        running_count = combined_count
        target_has_he = pair_he
        target_scopes |= other_scopes
        target_usccs |= other_usccs
        target_seqs |= other_seqs
        target_he_codes |= other_he_codes

    if blocked_existing_self and existing_self is not None and existing_self in cluster_rows:
        old_self_rep = cluster_rows[existing_self]["rep_fact_id"]
        conn.execute(
            text("""
                UPDATE dom_project_cluster_members
                SET is_content_dup = :dup
                WHERE fact_id = :fid
            """),
            {"dup": rec["is_content_dup"], "fid": fact_id},
        )
        recomputed = _recompute_or_delete_cluster(conn, existing_self, emit_stage_sync_outbox=emit_stage_sync_outbox)
        new_self_rep = recomputed["rep_fact_id"] if recomputed else None
        if existing_was_dup != rec["is_content_dup"] or old_self_rep != new_self_rep:
            _sync_award_lines_cluster_state(
                conn,
                fact_id=fact_id,
                target_cid=existing_self,
                is_content_dup=rec["is_content_dup"],
                old_cids=[detached_from_self or ""],
                acquire_locks=acquire_locks,
            )
        return {
            "cluster_id": existing_self,
            "match_tier": 0,
            "match_rule": "circuit_breaker_blocked",
            "is_content_dup": rec["is_content_dup"],
            "rep_fact_id": new_self_rep,
            "member_count": recomputed["member_count"] if recomputed else 0,
            "previous_cluster_id": existing_self,
            "was_content_dup": existing_was_dup,
            "rep_changed": (old_self_rep != new_self_rep),
            "merged_from_clusters": merged_details,
        }

    if (
        existing_self == target_cid
        and not merged_away
        and not key_changed
        and target_row.get("rep_fact_id") is not None
        and (bool(rec["is_content_dup"]) == existing_was_dup)
    ):
        return {
            "cluster_id": target_cid,
            "match_tier": target_tier,
            "match_rule": target_rule,
            "is_content_dup": existing_was_dup,
            "rep_fact_id": target_row["rep_fact_id"],
            "member_count": int(target_row["member_count"]),
            "previous_cluster_id": existing_self,
            "was_content_dup": existing_was_dup,
            "rep_changed": False,
            "merged_from_clusters": [],
        }

    if existing_self == target_cid and target_cid not in by_cluster:
        conn.execute(
            text("""
                UPDATE dom_project_cluster_members
                SET is_content_dup = :dup
                WHERE fact_id = :fid
            """),
            {"dup": rec["is_content_dup"], "fid": fact_id},
        )
    else:
        conn.execute(
            text("""
                INSERT INTO dom_project_cluster_members (
                    cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup
                ) VALUES (:cid, :fid, :sid, :tier, :rule, :conf, :dup)
                ON CONFLICT (fact_id) DO UPDATE SET
                    cluster_id = EXCLUDED.cluster_id,
                    match_tier = EXCLUDED.match_tier,
                    match_rule = EXCLUDED.match_rule,
                    confidence = EXCLUDED.confidence,
                    is_content_dup = EXCLUDED.is_content_dup
            """),
            {
                "cid": target_cid,
                "fid": fact_id,
                "sid": source_id,
                "tier": target_tier,
                "rule": target_rule,
                "conf": float(target_conf),
                "dup": rec["is_content_dup"],
            },
        )

    if existing_self is not None and existing_self != target_cid and existing_self not in merged_away:
        leftover_recomp = _recompute_or_delete_cluster(conn, existing_self, emit_stage_sync_outbox=emit_stage_sync_outbox)
        if leftover_recomp is None and detached_from_self is None:
            merged_details.append(
                {
                    "target_cluster_id": target_cid,
                    "merged_from_cluster_id": existing_self,
                    "match_rule": target_rule,
                    "match_tier": int(target_tier),
                    "trigger_fact_id": fact_id,
                    "target_rep_fact_id": target_row["rep_fact_id"],
                    "merged_from_rep_fact_id": fact_id,
                    "target_member_count_before": int(target_row["member_count"]),
                    "merged_from_member_count_before": 1,
                }
            )

    old_rep = target_row["rep_fact_id"]
    old_stage = target_row.get("cluster_stage")
    recomputed_target = _recompute_or_delete_cluster(conn, target_cid, emit_stage_sync_outbox=emit_stage_sync_outbox)
    new_rep = recomputed_target["rep_fact_id"] if recomputed_target else None
    new_stage = recomputed_target["cluster_stage"] if recomputed_target else None
    member_cnt = recomputed_target["member_count"] if recomputed_target else 0
    prior_cid = detached_from_self or existing_self
    if merged_away or prior_cid != target_cid or existing_was_dup != rec["is_content_dup"] or old_rep != new_rep or old_stage != new_stage:
        _sync_award_lines_cluster_state(
            conn,
            fact_id=fact_id,
            target_cid=target_cid,
            is_content_dup=rec["is_content_dup"],
            old_cids=[detached_from_self or "", existing_self if existing_self not in merged_away else ""],
            acquire_locks=acquire_locks,
        )
    if existing_self is None:
        _log_cluster_event(
            conn,
            event_type="content_dup_marked" if rec["is_content_dup"] else "member_added",
            cluster_id=target_cid,
            fact_id=fact_id,
            match_rule=target_rule,
            details={"tier": target_tier, "dup_of": rec["content_dup_of"]},
        )
    if old_rep != new_rep and new_rep is not None:
        _log_cluster_event(
            conn,
            event_type="rep_changed",
            cluster_id=target_cid,
            fact_id=new_rep,
            match_rule=target_rule,
            details={"from": old_rep, "to": new_rep},
        )
    return {
        "cluster_id": target_cid,
        "match_tier": target_tier,
        "match_rule": target_rule,
        "is_content_dup": rec["is_content_dup"],
        "rep_fact_id": new_rep,
        "member_count": member_cnt,
        "previous_cluster_id": detached_from_self or existing_self,
        "was_content_dup": existing_was_dup,
        "rep_changed": (old_rep != new_rep),
        "merged_from_clusters": merged_details,
        "stage_synced_fids": list(recomputed_target.get("stage_synced_fids") or ()) if recomputed_target else [],
    }


def _collect_cluster_summary(conn: Connection, *, top_n: int = 20) -> dict:
    totals = conn.execute(
        text("""
            SELECT
                (SELECT count(*)::int FROM dom_notice_canonical_keys) AS total_keys,
                (SELECT count(*)::int FROM dom_notice_canonical_keys WHERE is_content_dup) AS content_dups,
                (SELECT count(*)::int FROM dom_project_clusters) AS total_clusters,
                (SELECT count(*)::int FROM dom_project_clusters WHERE member_count > 1) AS multi_member_clusters,
                (SELECT count(*)::int FROM dom_project_cluster_events WHERE event_type = 'circuit_breaker_blocked') AS circuit_breaker_blocks
        """)
    ).mappings().one()
    top_rows = conn.execute(
        text("""
            SELECT
                c.cluster_id,
                c.scope,
                c.province_prefix,
                c.has_high_entropy_code,
                c.member_count,
                c.cluster_stage,
                (SELECT array_agg(DISTINCT m.source_id ORDER BY m.source_id)
                 FROM dom_project_cluster_members m WHERE m.cluster_id = c.cluster_id) AS distinct_sources,
                (SELECT array_agg(cur.title ORDER BY cur.published_at ASC, cur.fact_id ASC)
                 FROM dom_project_cluster_members m
                 JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                 WHERE m.cluster_id = c.cluster_id) AS sample_titles
            FROM dom_project_clusters c
            ORDER BY c.member_count DESC, c.cluster_id ASC
            LIMIT :top_n
        """),
        {"top_n": top_n},
    ).mappings().all()
    top_clusters = [
        {
            "cluster_id": r["cluster_id"],
            "scope": r["scope"],
            "province_prefix": r["province_prefix"],
            "has_high_entropy_code": r["has_high_entropy_code"],
            "member_count": r["member_count"],
            "cluster_stage": r["cluster_stage"],
            "distinct_sources": list(r["distinct_sources"] or ()),
            "sample_titles": list(r["sample_titles"] or ())[:5],
        }
        for r in top_rows
    ]
    return {
        **dict(totals),
        "top_clusters": top_clusters,
    }


def _pair_is_cluster_split_conflict(a: dict, b: dict, *, has_whole_project_parent: bool) -> bool:
    if a.get("scope") != b.get("scope"):
        return True
    b1 = a.get("buyer_equiv_key")
    b2 = b.get("buyer_equiv_key")
    if isinstance(b1, str) and isinstance(b2, str) and b1.startswith("uscc:") and b2.startswith("uscc:") and b1 != b2:
        return True
    s1 = _extract_sequence_batch_token(a.get("core_title_norm"))
    s2 = _extract_sequence_batch_token(b.get("core_title_norm"))
    same_he = bool(
        a.get("code_high_entropy")
        and b.get("code_high_entropy")
        and a.get("code_norm")
        and a.get("code_norm") == b.get("code_norm")
    )
    if s1 and s2 and s1 != s2 and not same_he:
        return True
    sub1 = a.get("subproject_token")
    sub2 = b.get("subproject_token")
    if (
        sub1
        and sub2
        and sub1 != sub2
        and a.get("match_rule") != "same_source_repeated_award_table"
        and b.get("match_rule") != "same_source_repeated_award_table"
        and not _same_he_project_sibling_lots(a, b)
    ):
        if sub1.startswith("XM") or sub2.startswith("XM") or not has_whole_project_parent:
            return True
    return False


def _find_conflicting_clusters(conn: Connection, *, batch_size: int = 200) -> list[dict]:
    from .source_catalog import load_default_excluded_sources

    excl_set = set(load_default_excluded_sources())
    step = max(1, min(int(batch_size or 200), 500))

    def _uscc_conflict(a: dict, b: dict) -> bool:
        b1, b2 = a.get("buyer_equiv_key"), b.get("buyer_equiv_key")
        return bool(
            isinstance(b1, str)
            and isinstance(b2, str)
            and b1.startswith("uscc:")
            and b2.startswith("uscc:")
            and b1 != b2
        )

    def _members_connected(a: dict, b: dict) -> bool:
        if (a.get("source_id") in excl_set) != (b.get("source_id") in excl_set):
            return False
        if evaluate_cluster_match(a, b) is not None:
            return True
        if a.get("project_id") and a.get("project_id") == b.get("project_id") and not has_hard_cluster_conflict(a, b):
            return True
        if (
            a.get("source_id") == b.get("source_id")
            and (a.get("match_rule") == "same_source_repeated_award_table" or b.get("match_rule") == "same_source_repeated_award_table")
            and a.get("scope") == b.get("scope")
            and not _uscc_conflict(a, b)
        ):
            return True
        return False

    conflicting: list[dict] = []
    cursor = ""
    while True:
        batch_cids = [
            str(r)
            for r in conn.execute(
                text("""
                    SELECT cluster_id
                    FROM dom_project_clusters
                    WHERE member_count > 1
                      AND cluster_id COLLATE "C" > :cursor
                    ORDER BY cluster_id COLLATE "C" ASC
                    LIMIT :lim
                """),
                {"cursor": cursor, "lim": step},
            ).scalars().all()
        ]
        if not batch_cids:
            break
        cursor = batch_cids[-1]

        rows = conn.execute(
            text("""
                SELECT m.cluster_id, m.match_rule, m.is_content_dup,
                       k.fact_id, k.source_id, k.source_tier, k.stage_bucket, k.scope,
                       k.region_code, k.province_prefix, k.code_norm, k.code_base_norm,
                       k.subproject_token, k.code_high_entropy, k.buyer_equiv_key, k.buyer_name_norm,
                       k.core_title_norm, k.title_stem_len, k.body_sha256, k.body_simhash,
                       k.effective_pub_at, k.orig_ref_code, k.orig_ref_title, k.project_id,
                       cur.title AS raw_title,
                       cur.first_observed_at AS observed_at,
                       dv.content AS fact_content
                FROM dom_project_cluster_members m
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                LEFT JOIN dom_facts df ON df.id = m.fact_id
                LEFT JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE m.cluster_id = ANY(:cids)
                ORDER BY m.cluster_id COLLATE "C" ASC, k.fact_id COLLATE "C" ASC
            """),
            {"cids": batch_cids},
        ).mappings().all()
        by_cid: dict[str, list[dict]] = {}
        for raw_r in rows:
            rec = dict(raw_r)
            if rec.get("code_norm"):
                c_norm, c_base, sub_tok, is_he = normalize_project_code(rec["code_norm"])
                if c_norm:
                    c_cls = classify_code(rec["code_norm"], is_contract_field=False)
                    rec["code_norm"] = c_norm
                    rec["code_base_norm"] = c_cls.stem if (c_cls.code_class == CodeClass.STATUTORY_TENDER_CODE and c_cls.stem) else c_base
                    rec["code_high_entropy"] = bool(
                        is_he
                        and c_cls.code_class == CodeClass.STATUTORY_TENDER_CODE
                        and len(str(rec["code_base_norm"] or "")) <= 48
                        and not is_ndrc_approval_code(c_norm)
                    )
                    if rec.get("subproject_token") is None and sub_tok is not None:
                        rec["subproject_token"] = sub_tok
            raw_title = rec.get("raw_title")
            if isinstance(raw_title, str) and raw_title.strip():
                new_core = normalize_core_title(raw_title)
                rec["core_title_norm"] = new_core or None
                rec["title_stem_len"] = len(new_core)
            elif rec.get("core_title_norm") and is_junk_core_title(rec["core_title_norm"]):
                rec["core_title_norm"] = None
                rec["title_stem_len"] = 0
            by_cid.setdefault(rec["cluster_id"], []).append(rec)

        for cid, members in by_cid.items():
            n = len(members)
            if n < 2:
                continue
            has_whole_project_parent = any(m.get("subproject_token") is None for m in members)
            hard_conflict = False
            for i in range(n):
                for j in range(i + 1, n):
                    if _pair_is_cluster_split_conflict(
                        members[i], members[j], has_whole_project_parent=has_whole_project_parent
                    ):
                        hard_conflict = True
                        break
                if hard_conflict:
                    break

            parent = list(range(n))

            def _find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for i in range(n):
                for j in range(i + 1, n):
                    ri, rj = _find(i), _find(j)
                    if ri == rj:
                        continue
                    if _members_connected(members[i], members[j]):
                        parent[rj] = ri

            comp_count = len({_find(i) for i in range(n)})
            if hard_conflict or comp_count > 1:
                reason = "hard_conflict" if hard_conflict else "disconnected_components"
                titles = [str(m.get("raw_title") or m.get("core_title_norm") or "") for m in members if (m.get("raw_title") or m.get("core_title_norm"))]
                codes = [str(m["code_norm"]) for m in members if m.get("code_norm")]
                item: dict = {
                    "cluster_id": cid,
                    "member_count": n,
                    "reason": reason,
                    "component_count": comp_count,
                    "sample_titles": titles[:5],
                    "sample_codes": list(dict.fromkeys(codes))[:5],
                }
                hc_typed_recs = []
                for m in members:
                    content = m.get("fact_content")
                    if isinstance(content, dict):
                        lr = notice_fact_to_ledger_record(
                            str(m["fact_id"]),
                            str(m.get("source_id") or ""),
                            content,
                            source_tier=int(m.get("source_tier") or 3),
                            observed_at=m.get("observed_at"),
                        )
                        if m.get("body_sha256") and not lr["ck"].get("bsha"):
                            lr["ck"]["bsha"] = m.get("body_sha256")
                        hc_typed_recs.append(lr)
                if len(hc_typed_recs) == n:
                    hc_parts = partition_cluster_by_typed_codes(hc_typed_recs)
                    if len(hc_parts) > 1:
                        item["partition_fids"] = [sorted(str(x["fid"]) for x in p) for p in hc_parts]
                        item["component_count"] = len(hc_parts)
                conflicting.append(item)
                continue

            dual_code_mirror_rules = (
                "buyer_title_exact_dual_code",
                "same_source_stage_dual_code",
                "award_contract_dual_code",
                "same_source_repeated_award_table",
            )
            if any(str(m.get("match_rule") or "") in dual_code_mirror_rules for m in members):
                core_titles = [
                    str(m.get("core_title_norm") or "").strip()
                    for m in members
                    if str(m.get("core_title_norm") or "").strip()
                ]
                exact_same_title = bool(core_titles) and len(set(core_titles)) == 1 and len(core_titles[0]) >= 10
                buyers = {
                    str(m.get("buyer_equiv_key") or "").strip()
                    for m in members
                    if str(m.get("buyer_equiv_key") or "").strip()
                }
                all_have_buyer = all(bool(str(m.get("buyer_equiv_key") or "").strip()) for m in members)
                same_buyer_exact = exact_same_title and all_have_buyer and len(buyers) == 1
                same_buyer_or_long_title = exact_same_title and (
                    same_buyer_exact or (len(buyers) <= 1 and len(core_titles[0]) >= 14)
                )
                has_failure_or_term = any(
                    str(m.get("stage_bucket") or "") in ("failure", "termination")
                    or (isinstance(m.get("fact_content"), dict) and str(m["fact_content"].get("notice_type") or "") in ("failure", "termination"))
                    for m in members
                )
                stem_buckets: dict[str, set[str]] = {}
                stem_src_stages: dict[str, set[tuple[str, str]]] = {}
                has_dual_stem_bridge = False
                for m in members:
                    content = m.get("fact_content")
                    if isinstance(content, dict):
                        prof = extract_notice_code_profile(
                            notice_fact_to_ledger_record(
                                str(m["fact_id"]),
                                str(m.get("source_id") or ""),
                                content,
                                source_tier=int(m.get("source_tier") or 3),
                                observed_at=m.get("observed_at"),
                            )
                        )
                        if len(prof.statutory_stems) >= 2:
                            has_dual_stem_bridge = True
                            break
                        sb = str(m.get("stage_bucket") or "")
                        src_id = str(m.get("source_id") or "")
                        for st in prof.statutory_stems:
                            stem_buckets.setdefault(st, set()).add(sb)
                            stem_src_stages.setdefault(st, set()).add((src_id, sb))

                def _pair_exempt_dual_code(s1: str, s2: str) -> bool:
                    lo, hi = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
                    if len(lo) >= 15 and len(hi) <= len(lo) + 8 and hi.startswith(lo):
                        return True
                    if same_buyer_or_long_title and (
                        has_failure_or_term or stem_buckets[s1].isdisjoint(stem_buckets[s2])
                    ):
                        return True
                    if same_buyer_exact:
                        same_stage_pairs = [
                            (src1, src2)
                            for (src1, sb1) in stem_src_stages[s1]
                            for (src2, sb2) in stem_src_stages[s2]
                            if sb1 == sb2
                        ]
                        if same_stage_pairs and all(
                            (src1 != src2) or (is_platform_wrapper_code(s1) != is_platform_wrapper_code(s2))
                            for src1, src2 in same_stage_pairs
                        ):
                            return True
                    return False

                distinct_stems = sorted(stem_buckets.keys())
                all_pairs_exempt = len(distinct_stems) >= 2 and all(
                    _pair_exempt_dual_code(distinct_stems[i], distinct_stems[j])
                    for i in range(len(distinct_stems))
                    for j in range(i + 1, len(distinct_stems))
                )
                if has_dual_stem_bridge or all_pairs_exempt:
                    continue

            typed_recs = []
            for m in members:
                content = m.get("fact_content")
                if isinstance(content, dict):
                    lr = notice_fact_to_ledger_record(
                        str(m["fact_id"]),
                        str(m.get("source_id") or ""),
                        content,
                        source_tier=int(m.get("source_tier") or 3),
                        observed_at=m.get("observed_at"),
                    )
                    if m.get("body_sha256") and not lr["ck"].get("bsha"):
                        lr["ck"]["bsha"] = m.get("body_sha256")
                    typed_recs.append(lr)
            if len(typed_recs) == n:
                parts = partition_cluster_by_typed_codes(typed_recs)
                if len(parts) > 1:
                    titles = [str(m.get("raw_title") or m.get("core_title_norm") or "") for m in members if (m.get("raw_title") or m.get("core_title_norm"))]
                    codes = [str(m["code_norm"]) for m in members if m.get("code_norm")]
                    conflicting.append(
                        {
                            "cluster_id": cid,
                            "member_count": n,
                            "reason": "typed_code_partition",
                            "component_count": len(parts),
                            "partition_fids": [sorted(str(x["fid"]) for x in p) for p in parts],
                            "sample_titles": titles[:5],
                            "sample_codes": list(dict.fromkeys(codes))[:5],
                        }
                    )
    return conflicting


def _find_conflicting_cluster_ids(conn: Connection, *, batch_size: int = 200) -> list[str]:
    return [c["cluster_id"] for c in _find_conflicting_clusters(conn, batch_size=batch_size)]


def split_conflicting_clusters(database, *, dry_run: bool = False, batch_size: int = 200) -> dict:
    """Detect and re-cluster existing multi-member clusters with typed-code/hard conflicts or disconnected components."""
    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conflicting_items = _find_conflicting_clusters(conn, batch_size=batch_size)
    conflicting_cids = [c["cluster_id"] for c in conflicting_items]

    clusters_split = 0
    notices_reclustered = 0
    outbox_events_emitted = 0
    if not dry_run:
        for item in conflicting_items:
            cid = item["cluster_id"]
            part_fids = item.get("partition_fids")
            with database.tx() as conn:
                _advisory_lock_keys(conn, "pcl:", [cid])
                if part_fids and len(part_fids) >= 2:
                    ordered_parts = sorted(
                        (sorted(set(p)) for p in part_fids if p),
                        key=lambda p: (-len(p), p[0]),
                    )
                    if len(ordered_parts) < 2:
                        continue
                    meta_rows = {
                        str(r.fact_id): r
                        for r in conn.execute(
                            text("""
                                SELECT k.fact_id, k.scope, k.province_prefix, k.code_high_entropy
                                FROM dom_project_cluster_members m
                                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                                WHERE m.cluster_id = :cid
                            """),
                            {"cid": cid},
                        ).all()
                    }
                    affected_cids: list[str] = [cid]
                    emit_fids: set[str] = set()
                    moved_any = False
                    for grp_fids in ordered_parts[1:]:
                        g_fids = [f for f in grp_fids if f in meta_rows]
                        if not g_fids:
                            continue
                        new_cid = ids.new("pcl")
                        first_m = meta_rows[g_fids[0]]
                        g_scope = str(first_m.scope or "main")
                        g_prov = str(first_m.province_prefix or "00")
                        g_he = any(bool(meta_rows[f].code_high_entropy) for f in g_fids)
                        conn.execute(
                            text(
                                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                                "VALUES (:cid, :ck, :sc, :pp, :he, :cnt, :rep)"
                            ),
                            {
                                "cid": new_cid,
                                "ck": f"{g_scope}|pcl:{new_cid}",
                                "sc": g_scope,
                                "pp": g_prov,
                                "he": g_he,
                                "cnt": len(g_fids),
                                "rep": g_fids[0],
                            },
                        )
                        conn.execute(
                            text(
                                "UPDATE dom_project_cluster_members "
                                "SET cluster_id = :new_cid, is_content_dup = false "
                                "WHERE cluster_id = :old_cid AND fact_id = ANY(:fids)"
                            ),
                            {"new_cid": new_cid, "old_cid": cid, "fids": g_fids},
                        )
                        conn.execute(
                            text("""
                                UPDATE dom_notice_canonical_keys
                                SET is_content_dup = false, content_dup_of = NULL, updated_at = now()
                                WHERE fact_id = ANY(:fids)
                                  AND is_content_dup
                                  AND (content_dup_of IS NULL OR NOT (content_dup_of = ANY(:fids)))
                            """),
                            {"fids": g_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_lines SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
                            {"new_cid": new_cid, "fids": g_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_brand_lines SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
                            {"new_cid": new_cid, "fids": g_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_item_quotes SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
                            {"new_cid": new_cid, "fids": g_fids},
                        )
                        _log_cluster_event(
                            conn,
                            event_type="created",
                            cluster_id=new_cid,
                            merged_from_cluster_id=cid,
                            fact_id=g_fids[0],
                            match_rule="typed_code_partition",
                            details={"member_count": len(g_fids), "split_from": cid},
                        )
                        affected_cids.append(new_cid)
                        emit_fids.update(g_fids)
                        notices_reclustered += len(g_fids)
                        moved_any = True
                    if moved_any:
                        kept_fids = [f for f in ordered_parts[0] if f in meta_rows]
                        if kept_fids:
                            conn.execute(
                                text("""
                                    UPDATE dom_notice_canonical_keys
                                    SET is_content_dup = false, content_dup_of = NULL, updated_at = now()
                                    WHERE fact_id = ANY(:fids)
                                      AND is_content_dup
                                      AND (content_dup_of IS NULL OR NOT (content_dup_of = ANY(:fids)))
                                """),
                                {"fids": kept_fids},
                            )
                            emit_fids.update(kept_fids)
                        from .award_lines import recompute_cluster_award_lines

                        for ac in sorted(set(affected_cids)):
                            if _recompute_or_delete_cluster(conn, ac) is not None:
                                recompute_cluster_award_lines(conn, ac, acquire_locks=True)
                        notices_reclustered = notices_reclustered + len(kept_fids)
                        outbox_events_emitted += _emit_fact_upserted_outbox(conn, sorted(emit_fids))
                        clusters_split += 1
                    continue

                member_rows = conn.execute(
                    text("""
                        SELECT f.id, f.source_id, f.source_key, v.content,
                               cur.project_id, cur.published_at, cur.published_at_source
                        FROM dom_project_cluster_members m
                        JOIN dom_facts f ON f.id = m.fact_id
                        JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                        WHERE m.cluster_id = :cid
                        ORDER BY cur.published_at ASC NULLS LAST, f.id COLLATE "C" ASC
                    """),
                    {"cid": cid},
                ).all()
                if not member_rows:
                    continue
                member_fids = [r.id for r in member_rows]
                conn.execute(text("DELETE FROM dom_project_cluster_members WHERE cluster_id = :cid"), {"cid": cid})
                conn.execute(text("DELETE FROM dom_project_clusters WHERE cluster_id = :cid"), {"cid": cid})
                conn.execute(text("DELETE FROM dom_notice_canonical_keys WHERE fact_id = ANY(:fids)"), {"fids": member_fids})
                conn.execute(
                    text("""
                        UPDATE dom_award_lines
                        SET is_content_dup = false,
                            superseded_reason = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_reason END,
                            superseded_by_line_id = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_by_line_id END,
                            updated_at = now()
                        WHERE fact_id = ANY(:fids)
                          AND (is_content_dup OR superseded_reason = 'content_dup')
                    """),
                    {"fids": member_fids},
                )
                conn.execute(
                    text("UPDATE dom_award_brand_lines SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids) AND is_content_dup"),
                    {"fids": member_fids},
                )
                conn.execute(
                    text("UPDATE dom_award_item_quotes SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids) AND is_content_dup"),
                    {"fids": member_fids},
                )
                new_cids: set[str] = set()
                direct_fids: set[str] = set()
                for r in member_rows:
                    out = cluster_notice(
                        conn,
                        r.content,
                        source_id=r.source_id,
                        source_key=r.source_key,
                        project_id=r.project_id,
                        effective_pub_at=r.published_at,
                        published_at_source=r.published_at_source or "observed_fallback",
                    )
                    if out.get("cluster_id"):
                        new_cids.add(out["cluster_id"])
                    else:
                        direct_fids.add(r.id)
                    notices_reclustered += 1
                if direct_fids:
                    direct_list = sorted(direct_fids)
                    conn.execute(text("DELETE FROM dom_award_lines WHERE fact_id = ANY(:fids)"), {"fids": direct_list})
                    conn.execute(text("DELETE FROM dom_award_brand_lines WHERE fact_id = ANY(:fids)"), {"fids": direct_list})
                    conn.execute(text("DELETE FROM dom_award_item_quotes WHERE fact_id = ANY(:fids)"), {"fids": direct_list})
                live_cids = conn.execute(
                    text("""
                        SELECT DISTINCT cluster_id
                        FROM dom_project_cluster_members
                        WHERE fact_id = ANY(:fids)
                        ORDER BY cluster_id ASC
                    """),
                    {"fids": member_fids},
                ).scalars().all()
                if live_cids:
                    from .award_lines import recompute_cluster_award_lines
                    for live_cid in live_cids:
                        recompute_cluster_award_lines(conn, str(live_cid), acquire_locks=True)
                emit_fids = set(direct_fids)
                if new_cids:
                    rep_rows = conn.execute(
                        text("""
                            SELECT COALESCE(
                                c.rep_fact_id,
                                (SELECT min(m.fact_id) FROM dom_project_cluster_members m WHERE m.cluster_id = c.cluster_id)
                            ) AS sync_fid
                            FROM dom_project_clusters c
                            WHERE c.cluster_id = ANY(:cids)
                        """),
                        {"cids": sorted(new_cids)},
                    ).scalars().all()
                    emit_fids.update(sf for sf in rep_rows if sf)
                outbox_events_emitted += _emit_fact_upserted_outbox(conn, sorted(emit_fids))
                clusters_split += 1

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        remaining = _find_conflicting_clusters(conn, batch_size=batch_size)
        summary = _collect_cluster_summary(conn, top_n=20)

    return {
        "dry_run": dry_run,
        "conflicting_clusters_found": len(conflicting_cids),
        "conflicting_cluster_ids": conflicting_cids[:20],
        "conflicting_cluster_samples": conflicting_items[:20],
        "clusters_split": clusters_split,
        "notices_reclustered": notices_reclustered,
        "outbox_events_emitted": outbox_events_emitted,
        "remaining_conflicting_clusters": len(remaining),
        **summary,
    }


def _shared_he_buyer_witness(rows_a: list[dict[str, Any]], rows_b: list[dict[str, Any]]) -> bool:
    """Return True iff both project groups share an exact high-entropy (code_norm, buyer_equiv_key) witness."""
    pairs_a = {
        (str(r.get("code_norm")), str(r.get("buyer_equiv_key")))
        for r in rows_a
        if r.get("code_high_entropy")
        and isinstance(r.get("code_norm"), str)
        and len(r["code_norm"]) >= 8
        and isinstance(r.get("buyer_equiv_key"), str)
        and r["buyer_equiv_key"]
    }
    if not pairs_a:
        return False
    return any(
        r.get("code_high_entropy")
        and isinstance(r.get("code_norm"), str)
        and len(r["code_norm"]) >= 8
        and isinstance(r.get("buyer_equiv_key"), str)
        and r["buyer_equiv_key"]
        and (r["code_norm"], r["buyer_equiv_key"]) in pairs_a
        for r in rows_b
    )


def reconcile_cluster_single_project(
    conn: Connection,
    *,
    cluster_id: str | None,
    extractions: Any = None,
) -> dict[str, Any]:
    """Enforce `<= 1` active project_id per cluster inside the active write transaction.

    - Fast path: returns immediately when `<= 1` distinct active `project_id` exists in `cluster_id`.
    - Compatible split (`same scope`, no conflicting USCCs, compatible `subproject_token`): unifies
      all notices onto the canonical `target_pid` inside the SAME `cluster_id` (preserving cross-source
      cluster dedup!).
    - Incompatible split (conflicting USCC / scope / subproject_token): splits minority project(s)
      into their own clean `pcl_*` clusters.
    """
    if not cluster_id:
        return {"action": "none", "cluster_id": cluster_id}
    pid_rows = conn.execute(
        text("""
            SELECT DISTINCT cur.project_id
            FROM dom_project_cluster_members m
            JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
            JOIN dom_facts df ON df.id = m.fact_id
            JOIN dom_facts pf ON pf.id = cur.project_id
            WHERE m.cluster_id = :cid
              AND cur.project_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
              )
              AND NOT EXISTS (
                  SELECT 1 FROM dom_fact_retractions fr
                  WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
              )
            ORDER BY cur.project_id
        """),
        {"cid": cluster_id},
    ).scalars().all()
    pids = [str(p) for p in pid_rows if p]
    if len(pids) <= 1:
        return {"action": "none", "cluster_id": cluster_id, "project_count": len(pids)}

    # Acquire sorted project advisory locks to avoid deadlocks with aggregate_notice.
    for p in sorted(pids):
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"pp-id:{p}"})

    rows = [
        dict(r)
        for r in conn.execute(
            text("""
                SELECT m.fact_id, m.source_id, m.is_content_dup, cur.project_id,
                       k.scope, k.buyer_equiv_key, k.province_prefix, k.code_high_entropy,
                       k.subproject_token, k.effective_pub_at, k.content_dup_of,
                       k.code_norm, k.code_base_norm, k.core_title_norm, k.title_stem_len,
                       k.buyer_name_norm, k.stage_bucket, k.region_code,
                       k.source_tier, k.body_sha256, k.body_simhash,
                       cur.title AS raw_title,
                       df.current_version AS notice_version,
                       mv.revision_ref AS revision_ref,
                       mv.snapshot_ref AS snapshot_ref,
                       mv.observed_at AS observed_at,
                       mv.rights_tags AS rights_tags,
                       df.source_id AS notice_source_id,
                       df.info_domain AS info_domain,
                       mv.content AS notice_content
                FROM dom_project_cluster_members m
                JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                JOIN dom_facts df ON df.id = m.fact_id
                JOIN dom_fact_versions mv ON mv.fact_id = df.id AND mv.version = df.current_version
                JOIN dom_facts pf ON pf.id = cur.project_id
                WHERE m.cluster_id = :cid
                  AND cur.project_id = ANY(:pids)
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = df.id AND fr.fact_version >= df.current_version
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM dom_fact_retractions fr
                      WHERE fr.fact_id = pf.id AND fr.fact_version >= pf.current_version
                  )
                ORDER BY cur.project_id, k.effective_pub_at ASC NULLS LAST, m.fact_id COLLATE "C"
            """),
            {"cid": cluster_id, "pids": pids},
        ).mappings().all()
    ]
    by_pid: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_pid.setdefault(str(r["project_id"]), []).append(r)
    if len(by_pid) <= 1:
        return {"action": "none", "cluster_id": cluster_id, "project_count": len(by_pid)}

    scopes = {str(r["scope"]) for r in rows if r.get("scope")}
    usccs = {str(r["buyer_equiv_key"]) for r in rows if isinstance(r.get("buyer_equiv_key"), str) and r["buyer_equiv_key"].startswith("uscc:")}
    subs = {str(r["subproject_token"]) for r in rows if r.get("subproject_token")}
    all_seg_he_siblings = (
        len(subs) > 1
        and all(s.startswith("seg:") for s in subs)
        and all(
            _same_he_project_sibling_lots(rows[0], r)
            for r in rows[1:]
            if r.get("subproject_token") and r.get("subproject_token") != rows[0].get("subproject_token")
        )
    )
    compatible = len(scopes) <= 1 and len(usccs) <= 1 and (len(subs) <= 1 or all_seg_he_siblings)

    def _pid_rank(p: str) -> tuple[int, str, str]:
        grp = by_pid[p]
        min_dt = min((str(r["effective_pub_at"]) for r in grp if r.get("effective_pub_at") is not None), default="9999")
        return (-len(grp), min_dt, p)

    ordered_pids = sorted(by_pid, key=_pid_rank)
    target_pid = ordered_pids[0]

    if compatible:
        has_whole_project_parent = any(r.get("subproject_token") is None for r in rows)
        shared_ndrc_bridge = any(
            is_ndrc_approval_code(str(r.get("code_norm") or ""))
            or is_ndrc_approval_code(
                str(((r.get("notice_content") or {}).get("approval_code") or {}).get("value") or "")
                if isinstance(r.get("notice_content"), dict)
                else ""
            )
            for r in rows
        )
        for i in range(len(rows)):
            if not compatible:
                break
            a = rows[i]
            pa = str(a["project_id"])
            for j in range(i + 1, len(rows)):
                b = rows[j]
                if pa == str(b["project_id"]):
                    continue
                is_aw_ctr = {a.get("stage_bucket"), b.get("stage_bucket")} == {"award", "contract"}
                exact_he_cross = bool(
                    a.get("code_high_entropy")
                    and b.get("code_high_entropy")
                    and a.get("code_norm")
                    and len(str(a.get("code_norm"))) >= 8
                    and a.get("code_norm") == b.get("code_norm")
                )
                shared_he_witness = _shared_he_buyer_witness(by_pid[pa], by_pid[str(b["project_id"])])
                buyer_ok = _buyers_compatible(
                    a.get("buyer_equiv_key"),
                    b.get("buyer_equiv_key"),
                    a.get("buyer_name_norm"),
                    b.get("buyer_name_norm"),
                ) or (
                    exact_he_cross
                    and (not a.get("buyer_name_norm") or not b.get("buyer_name_norm"))
                ) or shared_he_witness
                same_core_title = bool(
                    a.get("core_title_norm") and a.get("core_title_norm") == b.get("core_title_norm")
                )
                if (
                    has_hard_cluster_conflict(a, b)
                    or _pair_is_cluster_split_conflict(a, b, has_whole_project_parent=has_whole_project_parent)
                    or (
                        not is_aw_ctr
                        and not shared_ndrc_bridge
                        and not (shared_he_witness and same_core_title)
                        and _has_conflicting_he_codes(a, b)
                    )
                    or not buyer_ok
                ):
                    compatible = False
                    break
    if compatible:
        n_rows = len(rows)
        parent = list(range(n_rows))

        def _uf_find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _uf_union(x: int, y: int) -> None:
            rx, ry = _uf_find(x), _uf_find(y)
            if rx != ry:
                parent[ry] = rx

        for i in range(n_rows):
            a = rows[i]
            for j in range(i + 1, n_rows):
                b = rows[j]
                if str(a["project_id"]) == str(b["project_id"]):
                    _uf_union(i, j)
                    continue
                if evaluate_cluster_match(a, b) is not None:
                    _uf_union(i, j)
                    continue
                cn_a = str(a.get("code_norm") or "").strip()
                cn_b = str(b.get("code_norm") or "").strip()
                cb_a = str(a.get("code_base_norm") or "").strip()
                cb_b = str(b.get("code_base_norm") or "").strip()
                if (cn_a and cn_a == cn_b) or (cb_a and cb_a == cb_b):
                    _uf_union(i, j)
                    continue
                bk_a = str(a.get("buyer_equiv_key") or "").strip()
                bk_b = str(b.get("buyer_equiv_key") or "").strip()
                if (
                    {a.get("stage_bucket"), b.get("stage_bucket")} == {"award", "contract"}
                    and bk_a
                    and bk_a == bk_b
                    and _buyers_compatible(bk_a, bk_b, a.get("buyer_name_norm"), b.get("buyer_name_norm"))
                ):
                    _uf_union(i, j)
        roots = {_uf_find(i) for i in range(n_rows)}
        if len(roots) > 1:
            compatible = False

    if compatible:
        from .award_line_sync import AwardLineProjectSyncService
        from .projects import (
            _active_round_members_for,
            _member_order_dt,
            _selected_title_member,
            _sync_notices_current_project,
            _write_project,
            fact_version,
            retract_or_shrink_project,
        )

        target_prev = fact_version(conn, target_pid)
        target_proj_row = conn.execute(
            text("SELECT source_id, source_key FROM dom_facts WHERE id = :p"),
            {"p": target_pid},
        ).first()
        if target_prev is not None and target_proj_row is not None:
            all_members: list[dict[str, Any]] = []
            seen_mids: set[str] = set()
            moved_fids: list[str] = []
            rev_ref_by_fid: dict[str, str] = {}
            row_meta_by_fid: dict[str, dict[str, Any]] = {}
            for r in rows:
                nc = dict(r["notice_content"]) if isinstance(r.get("notice_content"), dict) else {}
                nid = str(r["fact_id"])
                if isinstance(r.get("revision_ref"), str) and r["revision_ref"]:
                    rev_ref_by_fid[nid] = str(r["revision_ref"])
                row_meta_by_fid[nid] = r
                nc.setdefault("id", nid)
                nc.setdefault("version", int(r["notice_version"]))
                if nid not in seen_mids:
                    seen_mids.add(nid)
                    all_members.append(nc)
                if str(r["project_id"]) != target_pid:
                    moved_fids.append(nid)
            ordered = sorted(
                all_members,
                key=lambda m: (_member_order_dt(m) or datetime.max.replace(tzinfo=timezone.utc), m["id"]),
            )
            _, round_members = _active_round_members_for(ordered)
            selected = _selected_title_member(round_members)
            rev = None
            if extractions is not None:
                for cand_m in [selected, *ordered]:
                    if isinstance(cand_m, dict):
                        rref = rev_ref_by_fid.get(str(cand_m.get("id") or ""))
                        if rref:
                            rev = extractions.revision(rref)
                            if rev is not None:
                                break
            if rev is None and selected is not None:
                from types import SimpleNamespace

                sel_id = str(selected.get("id") or "")
                rmeta = row_meta_by_fid.get(sel_id) or rows[0]
                rref = rev_ref_by_fid.get(sel_id) or f"exr_SYNTH_{sel_id}"
                rev = SimpleNamespace(
                    id=rref,
                    pack_id=rmeta.get("info_domain") or "INF-PROC",
                    snapshot_ref=rmeta.get("snapshot_ref"),
                    observed_at=rmeta.get("observed_at"),
                    published_on=None,
                    source_id=rmeta.get("notice_source_id"),
                    rights_tags=tuple(rmeta.get("rights_tags") or ()),
                )
            if rev is None or selected is None:
                # Never repoint notices or retract loser projects without a valid revision/member
                # to reconcile target_pid's pp_* body / notice_refs / lots.
                log.warning(
                    "reconcile_multi_project_cluster: skipping target_pid=%s (cluster=%s) because revision was unavailable",
                    target_pid,
                    cluster_id,
                )
                return {
                    "action": "skipped_missing_revision",
                    "cluster_id": cluster_id,
                    "target_project_id": target_pid,
                    "retracted_project_ids": [],
                    "moved_notices": 0,
                }
            active_project = target_prev
            written = _write_project(
                conn, rev, selected, target_pid, all_members, target_prev,
                target_proj_row.source_id, target_proj_row.source_key,
            )
            if written is not None:
                active_project = written
            _sync_notices_current_project(conn, target_pid, active_project, members=all_members)
            active_nids = set(active_project.get("notice_ids") or ())
            excluded_member_fids = [fid for fid in sorted(seen_mids) if fid not in active_nids]
            if excluded_member_fids:
                conn.execute(
                    text("""
                        UPDATE dom_proc_notices_current
                        SET project_id = :tpid,
                            project_stage = COALESCE(CAST(:stage AS text), project_stage)
                        WHERE fact_id = ANY(:fids)
                          AND (
                              project_id IS DISTINCT FROM :tpid
                              OR (CAST(:stage AS text) IS NOT NULL AND project_stage IS DISTINCT FROM CAST(:stage AS text))
                          )
                    """),
                    {
                        "tpid": target_pid,
                        "stage": active_project.get("stage") if isinstance(active_project, dict) else None,
                        "fids": excluded_member_fids,
                    },
                )
            retracted_pids: list[str] = []
            for loser_pid in ordered_pids[1:]:
                if retract_or_shrink_project(conn, loser_pid, reason_code="project_consolidated") == "retracted":
                    retracted_pids.append(loser_pid)
            if retracted_pids:
                old_keys = conn.execute(
                    text("SELECT namespace, buyer_key, project_code FROM dom_project_keys WHERE project_id = ANY(:spids)"),
                    {"spids": retracted_pids},
                ).all()
                for ok_row in old_keys:
                    conn.execute(
                        text("""
                            INSERT INTO dom_project_key_aliases (namespace, buyer_key, project_code, project_id, rule_version)
                            VALUES (:n, :b, :c, :p, :r)
                            ON CONFLICT (namespace, buyer_key, project_code) DO NOTHING
                        """),
                        {
                            "n": ok_row.namespace,
                            "b": ok_row.buyer_key,
                            "c": ok_row.project_code,
                            "p": target_pid,
                            "r": "w3a-realtime-cluster-unify",
                        },
                    )
            if moved_fids:
                conn.execute(
                    text("UPDATE dom_notice_canonical_keys SET project_id = :tpid, updated_at = now() WHERE fact_id = ANY(:fids)"),
                    {"tpid": target_pid, "fids": moved_fids},
                )
            all_fids = sorted(seen_mids)
            AwardLineProjectSyncService.sync_project_metadata_for_notices(
                conn,
                notice_ids=all_fids,
                project_id=target_pid,
                project_stage=active_project.get("stage") if isinstance(active_project, dict) else None,
            )
            from .award_lines import recompute_cluster_award_lines

            recompute_cluster_award_lines(conn, cluster_id, acquire_locks=False)
            _emit_fact_upserted_outbox(conn, all_fids)
            return {
                "action": "unified",
                "cluster_id": cluster_id,
                "target_project_id": target_pid,
                "retracted_project_ids": retracted_pids,
                "moved_notices": len(moved_fids),
            }

    # Incompatible projects (distinct USCC / scope / subproject_token): split minority project(s) into new pcl_*.
    from .award_lines import recompute_cluster_award_lines

    moved_fids_set: set[str] = set()
    new_cids: list[str] = []
    for minority_pid in ordered_pids[1:]:
        group_rows = by_pid[minority_pid]
        new_cid = ids.new("pcl")
        g_scope = str(group_rows[0].get("scope") or "main")
        g_prov = str(group_rows[0].get("province_prefix") or "00")
        g_he = any(bool(r.get("code_high_entropy")) for r in group_rows)
        g_fids = [str(r["fact_id"]) for r in group_rows]
        moved_fids_set.update(g_fids)
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (:cid, :ck, :sc, :pp, :he, :cnt, :rep)"
            ),
            {
                "cid": new_cid,
                "ck": f"{g_scope}|pcl:{new_cid}",
                "sc": g_scope,
                "pp": g_prov,
                "he": g_he,
                "cnt": len(g_fids),
                "rep": g_fids[0],
            },
        )
        conn.execute(
            text(
                "UPDATE dom_project_cluster_members "
                "SET cluster_id = :new_cid, is_content_dup = false "
                "WHERE cluster_id = :old_cid AND fact_id = ANY(:fids)"
            ),
            {"new_cid": new_cid, "old_cid": cluster_id, "fids": g_fids},
        )
        conn.execute(
            text("""
                UPDATE dom_notice_canonical_keys
                SET is_content_dup = false, content_dup_of = NULL, updated_at = now()
                WHERE fact_id = ANY(:fids)
                  AND is_content_dup
                  AND (content_dup_of IS NULL OR NOT (content_dup_of = ANY(:fids)))
            """),
            {"fids": g_fids},
        )
        conn.execute(
            text("UPDATE dom_award_lines SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
            {"new_cid": new_cid, "fids": g_fids},
        )
        conn.execute(
            text("UPDATE dom_award_brand_lines SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
            {"new_cid": new_cid, "fids": g_fids},
        )
        conn.execute(
            text("UPDATE dom_award_item_quotes SET cluster_id = :new_cid, is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
            {"new_cid": new_cid, "fids": g_fids},
        )
        new_cids.append(new_cid)
    if moved_fids_set:
        kept_reset_fids = [
            str(r["fact_id"])
            for r in rows
            if str(r["fact_id"]) not in moved_fids_set
            and r.get("is_content_dup")
            and str(r.get("content_dup_of") or "") in moved_fids_set
        ]
        if kept_reset_fids:
            conn.execute(
                text("UPDATE dom_notice_canonical_keys SET is_content_dup = false, content_dup_of = NULL, updated_at = now() WHERE fact_id = ANY(:fids)"),
                {"fids": kept_reset_fids},
            )
    _recompute_or_delete_cluster(conn, cluster_id)
    recompute_cluster_award_lines(conn, cluster_id, acquire_locks=False)
    for ncid in new_cids:
        _recompute_or_delete_cluster(conn, ncid)
        recompute_cluster_award_lines(conn, ncid, acquire_locks=False)
    _emit_fact_upserted_outbox(conn, sorted(str(r["fact_id"]) for r in rows))
    return {"action": "split", "cluster_id": cluster_id, "new_cluster_ids": new_cids}


def split_multi_project_clusters(database, *, dry_run: bool = False, include_excluded: bool = False) -> dict:
    """Split any cluster containing >1 active project_id (optionally including excluded/staged sources) so each project owns its own cluster."""
    from .award_lines import recompute_cluster_award_lines
    from .source_catalog import load_default_excluded_sources

    excluded = load_default_excluded_sources()
    excl_arr = [] if include_excluded else sorted(excluded)
    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        cids = list(
            conn.execute(
                text("""
                    SELECT m.cluster_id
                    FROM dom_project_cluster_members m
                    JOIN dom_proc_notices_current c ON c.fact_id = m.fact_id
                    WHERE c.project_id IS NOT NULL
                      AND (:include_excluded OR NOT (c.source_id = ANY(:excl)))
                    GROUP BY m.cluster_id
                    HAVING COUNT(DISTINCT c.project_id) > 1
                    ORDER BY m.cluster_id COLLATE "C" ASC
                """),
                {"excl": excl_arr, "include_excluded": include_excluded},
            ).scalars().all()
        )
    if dry_run:
        return {
            "dry_run": True,
            "multi_project_clusters_found": len(cids),
            "clusters_split": 0,
            "new_clusters_created": 0,
            "outbox_events_emitted": 0,
        }

    clusters_split = 0
    new_clusters_created = 0
    outbox_events_emitted = 0
    for cid in cids:
        with database.tx() as conn:
            # Pre-discover existing pure single-project clusters so all pcl: advisory locks
            # are acquired in deterministic sorted order (zero deadlock risk).
            pre_other_rows = conn.execute(
                text("""
                    SELECT DISTINCT cur.project_id, k.scope
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                    WHERE m.cluster_id = :cid
                      AND cur.project_id IS NOT NULL
                      AND NOT (k.source_id = ANY(:excl))
                """),
                {"cid": cid, "excl": excl_arr},
            ).all()
            pre_existing_by_pid: dict[str, str] = {}
            for opid, oscope in pre_other_rows:
                cand_cid = conn.execute(
                    text("""
                        SELECT pcl.cluster_id
                        FROM dom_project_clusters pcl
                        JOIN dom_project_cluster_members m ON m.cluster_id = pcl.cluster_id
                        JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                        WHERE pcl.cluster_id <> :cid
                          AND pcl.scope = :sc
                          AND cur.project_id = :pid
                          AND NOT (cur.source_id = ANY(:excl))
                          AND NOT EXISTS (
                              SELECT 1
                              FROM dom_project_cluster_members m2
                              JOIN dom_proc_notices_current cur2 ON cur2.fact_id = m2.fact_id
                              WHERE m2.cluster_id = pcl.cluster_id
                                AND cur2.project_id IS NOT NULL
                                AND cur2.project_id <> :pid
                                AND NOT (cur2.source_id = ANY(:excl))
                          )
                        ORDER BY pcl.has_high_entropy_code DESC, pcl.member_count DESC, pcl.cluster_id COLLATE "C" ASC
                        LIMIT 1
                    """),
                    {"cid": cid, "sc": str(oscope or "main"), "pid": str(opid), "excl": excl_arr},
                ).scalar_one_or_none()
                if cand_cid:
                    pre_existing_by_pid[str(opid)] = str(cand_cid)

            _advisory_lock_keys(conn, "pcl:", [cid, *pre_existing_by_pid.values()])
            rows = [
                dict(r)
                for r in conn.execute(
                    text("""
                        SELECT m.fact_id, k.source_id, k.scope, k.province_prefix,
                               k.code_high_entropy, cur.project_id, k.content_dup_of,
                               k.is_content_dup
                        FROM dom_project_cluster_members m
                        JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                        LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                        WHERE m.cluster_id = :cid
                        ORDER BY k.effective_pub_at ASC NULLS LAST, m.fact_id COLLATE "C" ASC
                    """),
                    {"cid": cid},
                ).mappings().all()
            ]
            by_pid: dict[str, list[dict]] = {}
            for r in rows:
                pid = r.get("project_id")
                if pid and r.get("source_id") not in excluded:
                    by_pid.setdefault(str(pid), []).append(r)
            if len(by_pid) < 2:
                continue

            keep_pid = min(
                by_pid.keys(),
                key=lambda p: (-len(by_pid[p]), by_pid[p][0]["fact_id"]),
            )
            target_cids: list[str] = []
            moved_fids: set[str] = set()
            touched_ids: set[str] = set()
            for r in rows:
                touched_ids.add(str(r["fact_id"]))
                if r.get("project_id"):
                    touched_ids.add(str(r["project_id"]))

            for other_pid, group_rows in sorted(by_pid.items()):
                if other_pid == keep_pid:
                    continue
                g_scope = str(group_rows[0].get("scope") or "main")
                g_prov = group_rows[0].get("province_prefix")
                g_he = any(bool(r.get("code_high_entropy")) for r in group_rows)
                g_fids = [str(r["fact_id"]) for r in group_rows]
                g_fid_set = set(g_fids)
                moved_fids.update(g_fid_set)

                reuse_cid: str | None = None
                cand_cid = pre_existing_by_pid.get(other_pid)
                if cand_cid:
                    still_pure = conn.execute(
                        text("""
                            SELECT 1
                            FROM dom_project_clusters pcl
                            WHERE pcl.cluster_id = :cand_cid
                              AND pcl.scope = :sc
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM dom_project_cluster_members m2
                                  JOIN dom_proc_notices_current cur2 ON cur2.fact_id = m2.fact_id
                                  WHERE m2.cluster_id = pcl.cluster_id
                                    AND cur2.project_id IS NOT NULL
                                    AND cur2.project_id <> :pid
                                    AND NOT (cur2.source_id = ANY(:excl))
                              )
                        """),
                        {"cand_cid": cand_cid, "sc": g_scope, "pid": other_pid, "excl": excl_arr},
                    ).scalar_one_or_none()
                    if still_pure is not None:
                        reuse_cid = cand_cid

                if reuse_cid is not None:
                    dest_cid = reuse_cid
                    target_cids.append(dest_cid)
                    existing_members = conn.execute(
                        text("SELECT fact_id FROM dom_project_cluster_members WHERE cluster_id = :cid"),
                        {"cid": dest_cid},
                    ).scalars().all()
                    touched_ids.update(str(f) for f in existing_members if f)
                else:
                    dest_cid = ids.new("pcl")
                    target_cids.append(dest_cid)
                    conn.execute(
                        text(
                            "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                            "VALUES (:cid, :ck, :sc, :pp, :he, :cnt, :rep)"
                        ),
                        {
                            "cid": dest_cid,
                            "ck": f"{g_scope}|pcl:{dest_cid}",
                            "sc": g_scope,
                            "pp": g_prov,
                            "he": g_he,
                            "cnt": len(g_fids),
                            "rep": g_fids[0],
                        },
                    )
                    new_clusters_created += 1

                conn.execute(
                    text(
                        "UPDATE dom_project_cluster_members "
                        "SET cluster_id = :new_cid, is_content_dup = false "
                        "WHERE cluster_id = :old_cid AND fact_id = ANY(:fids)"
                    ),
                    {"new_cid": dest_cid, "old_cid": cid, "fids": g_fids},
                )
                conn.execute(
                    text("""
                        UPDATE dom_notice_canonical_keys
                        SET is_content_dup = false, content_dup_of = NULL, updated_at = now()
                        WHERE fact_id = ANY(:fids)
                          AND is_content_dup
                          AND (content_dup_of IS NULL OR NOT (content_dup_of = ANY(:fids)))
                    """),
                    {"fids": g_fids},
                )
                conn.execute(
                    text("""
                        UPDATE dom_award_lines
                        SET cluster_id = :new_cid,
                            is_content_dup = false,
                            superseded_reason = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_reason END,
                            superseded_by_line_id = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_by_line_id END,
                            updated_at = now()
                        WHERE fact_id = ANY(:fids)
                    """),
                    {"new_cid": dest_cid, "fids": g_fids},
                )
                conn.execute(
                    text("""
                        UPDATE dom_award_brand_lines
                        SET cluster_id = :new_cid, is_content_dup = false, updated_at = now()
                        WHERE fact_id = ANY(:fids)
                    """),
                    {"new_cid": dest_cid, "fids": g_fids},
                )
                conn.execute(
                    text("""
                        UPDATE dom_award_item_quotes
                        SET cluster_id = :new_cid, is_content_dup = false, updated_at = now()
                        WHERE fact_id = ANY(:fids)
                    """),
                    {"new_cid": dest_cid, "fids": g_fids},
                )

            # Reset any member remaining in cid whose content_dup_of moved to a new cluster.
            if moved_fids:
                kept_reset_fids = [
                    str(r["fact_id"])
                    for r in rows
                    if str(r["fact_id"]) not in moved_fids
                    and r.get("is_content_dup")
                    and str(r.get("content_dup_of") or "") in moved_fids
                ]
                if kept_reset_fids:
                    conn.execute(
                        text("""
                            UPDATE dom_notice_canonical_keys
                            SET is_content_dup = false, content_dup_of = NULL, updated_at = now()
                            WHERE fact_id = ANY(:fids)
                        """),
                        {"fids": kept_reset_fids},
                    )
                    conn.execute(
                        text("""
                            UPDATE dom_project_cluster_members
                            SET is_content_dup = false
                            WHERE cluster_id = :cid AND fact_id = ANY(:fids)
                        """),
                        {"cid": cid, "fids": kept_reset_fids},
                    )
                    conn.execute(
                        text("""
                            UPDATE dom_award_lines
                            SET is_content_dup = false,
                                superseded_reason = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_reason END,
                                superseded_by_line_id = CASE WHEN superseded_reason = 'content_dup' THEN NULL ELSE superseded_by_line_id END,
                                updated_at = now()
                            WHERE fact_id = ANY(:fids)
                        """),
                        {"fids": kept_reset_fids},
                    )
                    conn.execute(
                        text("UPDATE dom_award_brand_lines SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
                        {"fids": kept_reset_fids},
                    )
                    conn.execute(
                        text("UPDATE dom_award_item_quotes SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids)"),
                        {"fids": kept_reset_fids},
                    )

            for target_cid in [cid, *target_cids]:
                _recompute_or_delete_cluster(conn, target_cid)
                recompute_cluster_award_lines(conn, target_cid, excluded_sources=excluded, acquire_locks=True)
                conn.execute(
                    text("""
                        UPDATE dom_proc_notices_current c
                        SET project_stage = pcl.cluster_stage
                        FROM dom_project_cluster_members m
                        JOIN dom_project_clusters pcl ON pcl.cluster_id = m.cluster_id
                        WHERE m.cluster_id = :cid
                          AND c.fact_id = m.fact_id
                          AND pcl.cluster_stage IS NOT NULL
                          AND c.project_stage IS DISTINCT FROM pcl.cluster_stage
                    """),
                    {"cid": target_cid},
                )
                conn.execute(
                    text("""
                        UPDATE dom_award_lines al
                        SET project_stage = pcl.cluster_stage, updated_at = now()
                        FROM dom_project_clusters pcl
                        WHERE pcl.cluster_id = :cid
                          AND al.cluster_id = :cid
                          AND pcl.cluster_stage IS NOT NULL
                          AND al.project_stage IS DISTINCT FROM pcl.cluster_stage
                    """),
                    {"cid": target_cid},
                )

            outbox_events_emitted += _emit_fact_upserted_outbox(conn, sorted(touched_ids))
            clusters_split += 1

    return {
        "dry_run": False,
        "multi_project_clusters_found": len(cids),
        "clusters_split": clusters_split,
        "new_clusters_created": new_clusters_created,
        "outbox_events_emitted": outbox_events_emitted,
    }


def _emit_fact_upserted_outbox(conn: Connection, fact_ids: list[str] | tuple[str, ...]) -> int:
    """Append domain.fact.upserted.v1 events inside the active transaction for cluster re-projection."""
    uniq = sorted({fid for fid in fact_ids if isinstance(fid, str) and fid})
    if not uniq:
        return 0
    from miaoqia.kernel import outbox, payloads
    from ..api import FACT_UPSERTED
    from . import facts as _facts_mod

    rows = conn.execute(
        text("""
            SELECT f.id, f.info_domain, f.object_type, f.current_version,
                   v.schema_version, v.snapshot_ref, v.revision_ref, v.changed_fields, v.rights_tags
            FROM dom_facts f
            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
            WHERE f.id = ANY(:fids)
            ORDER BY f.id COLLATE "C"
        """),
        {"fids": uniq},
    ).mappings().all()
    validator = payloads.validator(FACT_UPSERTED, {})
    emitted = 0
    for row in rows:
        fid = row["id"]
        data = {
            "info_domain": row["info_domain"],
            "fact_id": fid,
            "changed_fields": list(row["changed_fields"]),
            "rights_tags": list(row["rights_tags"]),
            "snapshot_ref": row["snapshot_ref"],
            "revision_ref": row["revision_ref"],
            "object_type": row["object_type"],
            "fact_version": int(row["current_version"]),
            "schema_version": row["schema_version"],
        }
        validator.validate(data)
        _facts_mod.writer.append(conn, outbox.Event(type=FACT_UPSERTED, subject=fid, partition_key=fid, data=data))
        emitted += 1
    return emitted


def _enrich_merged_pair_samples(conn: Connection, raw_pairs: list[dict]) -> list[dict]:
    """Attach notice metadata (title, project_code, buyer_name, source_id) to merged cluster samples."""
    if not raw_pairs:
        return []
    fids = sorted({
        fid
        for pair in raw_pairs
        for fid in (
            pair.get("target_rep_fact_id"),
            pair.get("merged_from_rep_fact_id"),
            pair.get("trigger_fact_id"),
        )
        if isinstance(fid, str) and fid
    })
    meta_by_fid: dict[str, dict] = {}
    if fids:
        rows = conn.execute(
            text("""
                SELECT fact_id, source_id, notice_type, title, project_code, buyer_name
                FROM dom_proc_notices_current
                WHERE fact_id = ANY(:fids)
            """),
            {"fids": fids},
        ).mappings().all()
        for r in rows:
            meta_by_fid[r["fact_id"]] = {
                "fact_id": r["fact_id"],
                "source_id": r["source_id"],
                "notice_type": r["notice_type"],
                "title": r["title"],
                "project_code": r["project_code"],
                "buyer_name": r["buyer_name"],
            }
    enriched: list[dict] = []
    for pair in raw_pairs:
        t_fid = pair.get("target_rep_fact_id") or pair.get("trigger_fact_id")
        m_fid = pair.get("merged_from_rep_fact_id")
        enriched.append(
            {
                "target_cluster_id": pair["target_cluster_id"],
                "merged_from_cluster_id": pair["merged_from_cluster_id"],
                "match_rule": pair["match_rule"],
                "match_tier": pair["match_tier"],
                "trigger_fact_id": pair["trigger_fact_id"],
                "target_member_count_before": pair["target_member_count_before"],
                "merged_from_member_count_before": pair["merged_from_member_count_before"],
                "target_sample": meta_by_fid.get(t_fid) if t_fid else None,
                "merged_from_sample": meta_by_fid.get(m_fid) if m_fid else None,
            }
        )
    return enriched


def _apply_cluster_merge(
    conn: Connection,
    *,
    target_cid: str,
    other_cid: str,
    trigger_fact_id: str | None,
    match_rule: str,
    match_tier: int,
    details: dict | None = None,
) -> None:
    """Move all cluster members and denormalized line cluster_ids from other_cid into target_cid."""
    conn.execute(
        text("UPDATE dom_project_cluster_members SET cluster_id = :target WHERE cluster_id = :other"),
        {"target": target_cid, "other": other_cid},
    )
    conn.execute(
        text("UPDATE dom_award_lines SET cluster_id = :target WHERE cluster_id = :other"),
        {"target": target_cid, "other": other_cid},
    )
    conn.execute(
        text("UPDATE dom_award_brand_lines SET cluster_id = :target WHERE cluster_id = :other"),
        {"target": target_cid, "other": other_cid},
    )
    conn.execute(
        text("UPDATE dom_award_item_quotes SET cluster_id = :target WHERE cluster_id = :other"),
        {"target": target_cid, "other": other_cid},
    )
    conn.execute(text("DELETE FROM dom_project_clusters WHERE cluster_id = :other"), {"other": other_cid})
    _log_cluster_event(
        conn,
        event_type="clusters_merged",
        cluster_id=target_cid,
        merged_from_cluster_id=other_cid,
        fact_id=trigger_fact_id,
        match_rule=match_rule,
        details=details if details is not None else {"tier": match_tier},
    )


def unify_project_clusters(
    conn: Connection,
    *,
    emit_outbox: bool = True,
    acquire_locks: bool = True,
    excluded_sources: AbstractSet[str] | None = None,
) -> dict:
    """Unify pure-public single-project clusters whose members already share a canonical pp_* project_id."""
    if excluded_sources is None:
        from .source_catalog import load_default_excluded_sources

        eff_excluded = load_default_excluded_sources()
    else:
        eff_excluded = frozenset(excluded_sources)
    excl_arr = sorted(eff_excluded)
    split_groups = conn.execute(
        text("""
            SELECT COALESCE(cur.project_id, k.project_id) AS project_id,
                   k.scope AS scope,
                   array_agg(DISTINCT m.cluster_id ORDER BY m.cluster_id) AS cids
            FROM dom_project_cluster_members m
            JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
            LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
            WHERE COALESCE(cur.project_id, k.project_id) IS NOT NULL
              AND NOT (k.source_id = ANY(:excl))
            GROUP BY COALESCE(cur.project_id, k.project_id), k.scope
            HAVING count(DISTINCT m.cluster_id) >= 2
            ORDER BY COALESCE(cur.project_id, k.project_id) COLLATE "C", k.scope COLLATE "C"
        """),
        {"excl": excl_arr},
    ).mappings().all()

    unified_projects = 0
    clusters_merged = 0
    merged_pairs: list[dict] = []
    affected_fids: set[str] = set()

    for grp in split_groups:
        pid = grp["project_id"]
        cids = sorted({c for c in (grp["cids"] or []) if isinstance(c, str) and c})
        if len(cids) < 2:
            continue
        if acquire_locks:
            _advisory_lock_keys(conn, "pcl:", cids)

        cluster_rows = {
            r["cluster_id"]: dict(r)
            for r in conn.execute(
                text("""
                    SELECT cluster_id, scope, member_count, has_high_entropy_code, rep_fact_id
                    FROM dom_project_clusters
                    WHERE cluster_id = ANY(:cids)
                """),
                {"cids": cids},
            ).mappings().all()
        }
        if len(cluster_rows) < 2:
            continue

        member_meta = conn.execute(
            text("""
                SELECT m.cluster_id, k.fact_id, k.source_id, k.scope, k.buyer_equiv_key,
                       k.core_title_norm, k.code_norm, k.code_high_entropy,
                       cur.project_id AS cur_project_id,
                       dv.content->>'classification' AS classification,
                       dv.rights_tags AS rights_tags
                FROM dom_project_cluster_members m
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                JOIN dom_facts df ON df.id = m.fact_id
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE m.cluster_id = ANY(:cids)
            """),
            {"cids": sorted(cluster_rows)},
        ).mappings().all()

        members_by_cid: dict[str, list[dict]] = {cid: [] for cid in cluster_rows}
        pure_public = True
        scopes: set[str] = set()
        foreign_cids: set[str] = set()

        for r in member_meta:
            cid = r["cluster_id"]
            if cid not in members_by_cid:
                continue
            members_by_cid[cid].append(dict(r))
            cur_pid = r["cur_project_id"]
            if cur_pid and cur_pid != pid and r["source_id"] not in eff_excluded:
                foreign_cids.add(cid)
            if r["classification"] != "public" or list(r["rights_tags"] or []) != [f"public:{r['source_id']}"]:
                pure_public = False
                break
            if r["scope"]:
                scopes.add(r["scope"])

        if not pure_public or len(scopes) > 1:
            continue

        # Only unify pure single-project clusters of `pid` so active_cluster_multi_project_count stays 0.
        active_cids = [cid for cid, mlist in members_by_cid.items() if mlist and cid not in foreign_cids]
        if len(active_cids) < 2:
            continue

        target_cid = min(
            active_cids,
            key=lambda c: (
                0 if cluster_rows[c]["has_high_entropy_code"] else 1,
                -int(cluster_rows[c]["member_count"] or len(members_by_cid[c])),
                c,
            ),
        )
        running_count = int(cluster_rows[target_cid]["member_count"] or len(members_by_cid[target_cid]))
        merged_any = False

        for other_cid in sorted(active_cids):
            if other_cid == target_cid:
                continue
            other_cnt = int(cluster_rows[other_cid]["member_count"] or len(members_by_cid[other_cid]))
            combined_count = running_count + other_cnt
            trigger_fid = cluster_rows[other_cid]["rep_fact_id"] or members_by_cid[other_cid][0]["fact_id"]
            _apply_cluster_merge(
                conn,
                target_cid=target_cid,
                other_cid=other_cid,
                trigger_fact_id=trigger_fid,
                match_rule="same_project_id_unify",
                match_tier=2,
                details={"project_id": pid, "tier": 2},
            )
            merged_pairs.append(
                {
                    "target_cluster_id": target_cid,
                    "merged_from_cluster_id": other_cid,
                    "match_rule": "same_project_id_unify",
                    "match_tier": 2,
                    "trigger_fact_id": trigger_fid,
                    "target_rep_fact_id": cluster_rows[target_cid]["rep_fact_id"],
                    "merged_from_rep_fact_id": cluster_rows[other_cid]["rep_fact_id"],
                    "target_member_count_before": running_count,
                    "merged_from_member_count_before": other_cnt,
                }
            )
            clusters_merged += 1
            merged_any = True
            running_count = combined_count
            affected_fids.update(m["fact_id"] for m in members_by_cid[other_cid])

        if merged_any:
            unified_projects += 1
            target_fids = sorted(
                {m["fact_id"] for m in members_by_cid[target_cid]}
                | {m["fact_id"] for oc in active_cids if oc != target_cid for m in members_by_cid[oc]}
            )
            affected_fids.update(target_fids)
            conn.execute(
                text("""
                    UPDATE dom_notice_canonical_keys
                    SET project_id = :pid, updated_at = now()
                    WHERE fact_id = ANY(:fids)
                      AND project_id IS DISTINCT FROM :pid
                """),
                {"pid": pid, "fids": target_fids},
            )
            _recompute_or_delete_cluster(conn, target_cid)
            from .award_lines import recompute_cluster_award_lines

            recompute_cluster_award_lines(conn, target_cid, excluded_sources=eff_excluded, acquire_locks=acquire_locks)
            conn.execute(
                text("""
                    UPDATE dom_proc_notices_current c
                    SET project_stage = pcl.cluster_stage
                    FROM dom_project_cluster_members m
                    JOIN dom_project_clusters pcl ON pcl.cluster_id = m.cluster_id
                    WHERE m.cluster_id = :cid
                      AND c.fact_id = m.fact_id
                      AND pcl.cluster_stage IS NOT NULL
                      AND c.project_stage IS DISTINCT FROM pcl.cluster_stage
                """),
                {"cid": target_cid},
            )
            conn.execute(
                text("""
                    UPDATE dom_award_lines al
                    SET project_stage = pcl.cluster_stage, updated_at = now()
                    FROM dom_project_clusters pcl
                    WHERE pcl.cluster_id = :cid
                      AND al.cluster_id = :cid
                      AND pcl.cluster_stage IS NOT NULL
                      AND al.project_stage IS DISTINCT FROM pcl.cluster_stage
                """),
                {"cid": target_cid},
            )

    outbox_emitted = _emit_fact_upserted_outbox(conn, sorted(affected_fids)) if (emit_outbox and affected_fids) else 0
    return {
        "unified_projects": unified_projects,
        "clusters_merged": clusters_merged,
        "merged_pairs": merged_pairs,
        "outbox_emitted": outbox_emitted,
    }


def backfill_clusters(
    database,
    *,
    batch_size: int = 200,
    limit: int = 0,
    after: str = "",
    fact_ids: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Streamingly populate/refresh L1-L3 canonical keys & project clusters using keyset pagination (<80MB RSS)."""
    if not 1 <= batch_size <= 500:
        raise ValueError("batch_size must be in 1..500")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if after and not _NT_ID_RE.fullmatch(after):
        raise ValueError("after must be a valid ntc_ id")
    target_fids: list[str] | None = None
    if fact_ids is not None:
        target_fids = sorted({str(fid).strip() for fid in fact_ids if str(fid).strip()})
        if any(not _NT_ID_RE.fullmatch(fid) for fid in target_fids):
            raise ValueError("fact_ids must contain valid ntc_ ids")
        if not target_fids:
            return {
                "dry_run": dry_run,
                "scanned": 0,
                "clustered": 0,
                "batch_content_dups": 0,
                "clusters_before": 0,
                "clusters_after": 0,
                "net_clusters_merged": 0,
                "merges_recorded": 0,
                "affected_notices_count": 0,
                "outbox_events_emitted": 0,
                "merged_pair_samples": [],
                "last_notice_id": "",
            }

    scanned = 0
    clustered = 0
    content_dups = 0
    merges_recorded = 0
    outbox_events_emitted = 0
    cursor = after
    raw_merge_samples: list[dict] = []
    all_affected_cids: set[str] = set()
    direct_changed_fids: set[str] = set()
    fid_where = "AND f.id = ANY(:target_fids)" if target_fids is not None else ""

    def _run_batch(conn: Connection, lim: int, *, emit_outbox: bool, acquire_locks: bool) -> int:
        nonlocal scanned, clustered, content_dups, merges_recorded, outbox_events_emitted, cursor
        conn.execute(text("SET LOCAL work_mem = '16MB'"))
        query_params: dict[str, object] = {"after": cursor, "lim": lim}
        if target_fids is not None:
            query_params["target_fids"] = target_fids
        rows = conn.execute(
            text(f"""
                SELECT f.id, f.source_id, f.source_key, v.content,
                       cur.project_id, cur.published_at, cur.published_at_source
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                WHERE f.info_domain = 'INF-PROC'
                  AND f.object_type = 'tendering.notice'
                  AND f.id COLLATE "C" > :after
                  {fid_where}
                ORDER BY f.id COLLATE "C"
                LIMIT :lim
            """),
            query_params,
        ).all()
        if not rows:
            return 0
        batch_sync_cids: set[str] = set()
        batch_direct_fids: set[str] = set()
        for r in rows:
            out = cluster_notice(
                conn,
                r.content,
                source_id=r.source_id,
                source_key=r.source_key,
                project_id=r.project_id,
                effective_pub_at=r.published_at,
                published_at_source=r.published_at_source or "observed_fallback",
                acquire_locks=acquire_locks,
            )
            clustered += 1
            if out.get("is_content_dup"):
                content_dups += 1
            merges = out.get("merged_from_clusters") or []
            if merges:
                merges_recorded += len(merges)
                for m in merges:
                    if len(raw_merge_samples) < 20:
                        raw_merge_samples.append(m)
            prev_cid = out.get("previous_cluster_id")
            new_cid = out.get("cluster_id")
            rep_changed = bool(out.get("rep_changed"))
            dup_changed = bool(out.get("was_content_dup")) != bool(out.get("is_content_dup"))
            if prev_cid != new_cid or merges or rep_changed or dup_changed:
                if new_cid:
                    batch_sync_cids.add(new_cid)
                    all_affected_cids.add(new_cid)
                else:
                    batch_direct_fids.add(r.id)
                    direct_changed_fids.add(r.id)
                merged_away_cids = {m["merged_from_cluster_id"] for m in merges}
                if prev_cid and prev_cid != new_cid and prev_cid not in merged_away_cids:
                    batch_sync_cids.add(prev_cid)
                    all_affected_cids.add(prev_cid)
        if emit_outbox and (batch_sync_cids or batch_direct_fids):
            emit_fids = set(batch_direct_fids)
            if batch_sync_cids:
                rep_rows = conn.execute(
                    text("""
                        SELECT COALESCE(
                            c.rep_fact_id,
                            (SELECT min(m.fact_id) FROM dom_project_cluster_members m WHERE m.cluster_id = c.cluster_id)
                        ) AS sync_fid
                        FROM dom_project_clusters c
                        WHERE c.cluster_id = ANY(:cids)
                    """),
                    {"cids": sorted(batch_sync_cids)},
                ).scalars().all()
                for sf in rep_rows:
                    if sf:
                        emit_fids.add(sf)
            outbox_events_emitted += _emit_fact_upserted_outbox(conn, sorted(emit_fids))
        scanned += len(rows)
        cursor = rows[-1].id
        return len(rows)

    def _count_affected_notices(conn: Connection) -> int:
        affected: set[str] = set(direct_changed_fids)
        if all_affected_cids:
            m_fids = conn.execute(
                text("SELECT fact_id FROM dom_project_cluster_members WHERE cluster_id = ANY(:cids)"),
                {"cids": sorted(all_affected_cids)},
            ).scalars().all()
            affected.update(m_fids)
        return len(affected)

    if dry_run:
        class _DryRunRollback(Exception):
            pass

        clusters_before = 0
        clusters_after = 0
        affected_notices_count = 0
        merged_pair_samples: list[dict] = []
        summary: dict = {}
        try:
            with database.tx() as conn:
                clusters_before = int(conn.execute(text("SELECT count(*)::int FROM dom_project_clusters")).scalar_one())
                while limit == 0 or scanned < limit:
                    fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
                    if _run_batch(conn, fetch, emit_outbox=False, acquire_locks=False) == 0:
                        break
                unify_res = unify_project_clusters(conn, emit_outbox=False, acquire_locks=False)
                merges_recorded += unify_res["clusters_merged"]
                if len(raw_merge_samples) < 20 and unify_res["merged_pairs"]:
                    raw_merge_samples.extend(unify_res["merged_pairs"][: 20 - len(raw_merge_samples)])
                clusters_after = int(conn.execute(text("SELECT count(*)::int FROM dom_project_clusters")).scalar_one())
                affected_notices_count = _count_affected_notices(conn)
                merged_pair_samples = _enrich_merged_pair_samples(conn, raw_merge_samples)
                summary = _collect_cluster_summary(conn, top_n=20)
                raise _DryRunRollback()
        except _DryRunRollback:
            pass
        return {
            "dry_run": True,
            "scanned": scanned,
            "clustered": clustered,
            "batch_content_dups": content_dups,
            "clusters_before": clusters_before,
            "clusters_after": clusters_after,
            "net_clusters_merged": clusters_before - clusters_after,
            "merges_recorded": merges_recorded,
            "affected_notices_count": affected_notices_count,
            "outbox_events_emitted": 0,
            "merged_pair_samples": merged_pair_samples,
            "last_notice_id": cursor,
            **summary,
        }

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        clusters_before = int(conn.execute(text("SELECT count(*)::int FROM dom_project_clusters")).scalar_one())

    while limit == 0 or scanned < limit:
        fetch = batch_size if limit == 0 else min(batch_size, limit - scanned)
        with database.tx() as conn:
            got = _run_batch(conn, fetch, emit_outbox=True, acquire_locks=True)
        if got == 0:
            break

    with database.tx() as conn:
        unify_res = unify_project_clusters(conn, emit_outbox=True, acquire_locks=True)
        merges_recorded += unify_res["clusters_merged"]
        outbox_events_emitted += unify_res["outbox_emitted"]
        if len(raw_merge_samples) < 20 and unify_res["merged_pairs"]:
            raw_merge_samples.extend(unify_res["merged_pairs"][: 20 - len(raw_merge_samples)])

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        clusters_after = int(conn.execute(text("SELECT count(*)::int FROM dom_project_clusters")).scalar_one())
        affected_notices_count = _count_affected_notices(conn)
        merged_pair_samples = _enrich_merged_pair_samples(conn, raw_merge_samples)
        summary = _collect_cluster_summary(conn, top_n=20)

    return {
        "dry_run": False,
        "scanned": scanned,
        "clustered": clustered,
        "batch_content_dups": content_dups,
        "clusters_before": clusters_before,
        "clusters_after": clusters_after,
        "net_clusters_merged": clusters_before - clusters_after,
        "merges_recorded": merges_recorded,
        "affected_notices_count": affected_notices_count,
        "outbox_events_emitted": outbox_events_emitted,
        "merged_pair_samples": merged_pair_samples,
        "last_notice_id": cursor,
        **summary,
    }


def bridge_approval_code_clusters(
    database,
    *,
    batch_size: int = 200,
    dry_run: bool = False,
) -> dict:
    """Keyset-chunked pass bridging split clusters that share an INVESTMENT_APPROVAL_CODE."""
    from .source_catalog import load_default_excluded_sources

    eff_excluded = load_default_excluded_sources()
    step = max(1, min(int(batch_size or 200), 500))
    ac_to_cids: dict[str, set[str]] = {}
    scanned_cids: set[str] = set()

    with database.tx() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        cursor = ""
        while True:
            rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.fact_id, k.source_id,
                           dv.content->>'notice_type' AS nt,
                           dv.content->'project_code'->>'value' AS pc,
                           dv.content->'notice_code'->>'value' AS nc,
                           dv.content->'approval_code'->>'value' AS ac
                    FROM (
                        SELECT df.id AS fact_id, df.current_version
                        FROM dom_facts df
                        JOIN dom_fact_versions dv0
                          ON dv0.fact_id = df.id AND dv0.version = df.current_version
                        WHERE df.id COLLATE "C" > :cursor
                          AND df.object_type = 'tendering.notice'
                          AND (
                              dv0.content->'approval_code'->>'value' IS NOT NULL
                              OR dv0.content->'project_code'->>'value' ~ '[0-9]{4}-[0-9]{6}-[0-9]{2}-[0-9]{2}-[0-9]{6}'
                              OR dv0.content->'notice_code'->>'value' ~ '[0-9]{4}-[0-9]{6}-[0-9]{2}-[0-9]{2}-[0-9]{6}'
                          )
                        ORDER BY df.id COLLATE "C" ASC
                        LIMIT :lim
                    ) cand
                    JOIN dom_fact_versions dv
                      ON dv.fact_id = cand.fact_id AND dv.version = cand.current_version
                    JOIN dom_notice_canonical_keys k ON k.fact_id = cand.fact_id
                    JOIN dom_project_cluster_members m ON m.fact_id = cand.fact_id
                    WHERE NOT (k.source_id = ANY(:excl))
                    ORDER BY cand.fact_id COLLATE "C" ASC
                """),
                {"cursor": cursor, "lim": step, "excl": sorted(eff_excluded)},
            ).mappings().all()
            if not rows:
                c_last = conn.execute(
                    text("""
                        SELECT max(fact_id COLLATE "C") FROM (
                            SELECT df.id AS fact_id
                            FROM dom_facts df
                            JOIN dom_fact_versions dv0
                              ON dv0.fact_id = df.id AND dv0.version = df.current_version
                            WHERE df.id COLLATE "C" > :cursor
                              AND df.object_type = 'tendering.notice'
                              AND (
                                  dv0.content->'approval_code'->>'value' IS NOT NULL
                                  OR dv0.content->'project_code'->>'value' ~ '[0-9]{4}-[0-9]{6}-[0-9]{2}-[0-9]{2}-[0-9]{6}'
                                  OR dv0.content->'notice_code'->>'value' ~ '[0-9]{4}-[0-9]{6}-[0-9]{2}-[0-9]{2}-[0-9]{6}'
                              )
                            ORDER BY df.id COLLATE "C" ASC
                            LIMIT :lim
                        ) s
                    """),
                    {"cursor": cursor, "lim": step},
                ).scalar_one_or_none()
                if not c_last:
                    break
                cursor = str(c_last)
                continue
            cursor = str(rows[-1]["fact_id"])
            for r in rows:
                scanned_cids.add(str(r["cluster_id"]))
                if not (r["ac"] or r["pc"] or r["nc"]):
                    continue
                prof = extract_notice_code_profile(
                    {"nt": r["nt"], "pc": r["pc"], "nc": r["nc"], "ac": r["ac"]}
                )
                for ac_val in prof.approval_codes:
                    ac_to_cids.setdefault(ac_val, set()).add(str(r["cluster_id"]))
    scanned_clusters = len(scanned_cids)

    multi_cids_by_ac = {ac: sorted(cs) for ac, cs in ac_to_cids.items() if len(cs) >= 2}
    if not multi_cids_by_ac:
        return {
            "dry_run": dry_run,
            "clusters_scanned": scanned_clusters,
            "candidate_approval_codes": 0,
            "merges_applied": 0,
            "outbox_events_emitted": 0,
            "merge_samples": [],
        }

    # Build connected components of candidate clusters across shared approval codes.
    comp_parent: dict[str, str] = {}

    def _cfind(x: str) -> str:
        comp_parent.setdefault(x, x)
        while comp_parent[x] != x:
            comp_parent[x] = comp_parent[comp_parent[x]]
            x = comp_parent[x]
        return x

    def _cunion(a: str, b: str) -> None:
        ra, rb = sorted((_cfind(a), _cfind(b)))
        if ra != rb:
            comp_parent[rb] = ra

    for cs in multi_cids_by_ac.values():
        for i in range(1, len(cs)):
            _cunion(cs[0], cs[i])

    comps: dict[str, list[str]] = {}
    for cid in comp_parent:
        comps.setdefault(_cfind(cid), []).append(cid)

    merges_applied = 0
    outbox_events_emitted = 0
    merge_samples: list[dict] = []

    for comp_cids in comps.values():
        if len(comp_cids) < 2:
            continue
        sorted_cids = sorted(comp_cids)
        cand_clusters: dict[str, list[dict]] = {}
        with database.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    SELECT m.cluster_id, k.fact_id, k.source_id, k.source_tier,
                           cur.first_observed_at AS observed_at,
                           dv.content AS fact_content
                    FROM dom_project_cluster_members m
                    JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                    LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                    JOIN dom_facts df ON df.id = m.fact_id
                    JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                    WHERE m.cluster_id = ANY(:cids)
                      AND NOT (k.source_id = ANY(:excl))
                    ORDER BY m.cluster_id COLLATE "C" ASC, k.fact_id COLLATE "C" ASC
                """),
                {"cids": sorted_cids, "excl": sorted(eff_excluded)},
            ).mappings().all()
            for r in rows:
                content = r["fact_content"]
                if not isinstance(content, dict):
                    continue
                lr = notice_fact_to_ledger_record(
                    str(r["fact_id"]),
                    str(r["source_id"] or ""),
                    content,
                    source_tier=int(r["source_tier"] or 3),
                    observed_at=r["observed_at"],
                )
                cand_clusters.setdefault(str(r["cluster_id"]), []).append(lr)

        if len(cand_clusters) < 2:
            continue
        merged_map, merge_list = bridge_by_investment_approval_code(
            cand_clusters,
            extract_ordinals_fn=extract_ordinals_from_text,
            parse_lot_ref_fn=parse_lot_ref,
        )
        if not merge_list:
            continue
        if dry_run:
            merges_applied += len(merge_list)
            if len(merge_samples) < 20:
                merge_samples.extend(merge_list[: 20 - len(merge_samples)])
            continue

        # Map original cluster -> target cluster using merged_map membership.
        fid_to_orig = {
            str(n["fid"]): oc for oc, nlist in cand_clusters.items() for n in nlist
        }
        groups_to_merge: list[list[str]] = []
        for _root_cid, nlist in merged_map.items():
            orig_cids = sorted({fid_to_orig[str(n["fid"])] for n in nlist if str(n["fid"]) in fid_to_orig})
            if len(orig_cids) >= 2:
                groups_to_merge.append(orig_cids)

        for grp_cids in groups_to_merge:
            with database.tx() as conn:
                _advisory_lock_keys(conn, "pcl:", grp_cids)
                live_rows = conn.execute(
                    text("""
                        SELECT cluster_id, rep_fact_id, member_count
                        FROM dom_project_clusters
                        WHERE cluster_id = ANY(:cids)
                        ORDER BY member_count DESC, cluster_id COLLATE "C" ASC
                    """),
                    {"cids": grp_cids},
                ).mappings().all()
                if len(live_rows) < 2:
                    continue
                target_cid = str(live_rows[0]["cluster_id"])
                for other_r in live_rows[1:]:
                    other_cid = str(other_r["cluster_id"])
                    _apply_cluster_merge(
                        conn,
                        target_cid=target_cid,
                        other_cid=other_cid,
                        trigger_fact_id=other_r["rep_fact_id"],
                        match_rule="approval_code_bridge",
                        match_tier=2,
                        details={"tier": 2, "source": "investment_approval_code"},
                    )
                    merges_applied += 1
                _recompute_or_delete_cluster(conn, target_cid)
                from .award_lines import recompute_cluster_award_lines

                recompute_cluster_award_lines(conn, target_cid, excluded_sources=eff_excluded, acquire_locks=True)
                conn.execute(
                    text("""
                        UPDATE dom_proc_notices_current c
                        SET project_stage = pcl.cluster_stage
                        FROM dom_project_cluster_members m
                        JOIN dom_project_clusters pcl ON pcl.cluster_id = m.cluster_id
                        WHERE m.cluster_id = :cid
                          AND c.fact_id = m.fact_id
                          AND pcl.cluster_stage IS NOT NULL
                          AND c.project_stage IS DISTINCT FROM pcl.cluster_stage
                    """),
                    {"cid": target_cid},
                )
                conn.execute(
                    text("""
                        UPDATE dom_award_lines al
                        SET project_stage = pcl.cluster_stage, updated_at = now()
                        FROM dom_project_clusters pcl
                        WHERE pcl.cluster_id = :cid
                          AND al.cluster_id = :cid
                          AND pcl.cluster_stage IS NOT NULL
                          AND al.project_stage IS DISTINCT FROM pcl.cluster_stage
                    """),
                    {"cid": target_cid},
                )
                target_fids = [
                    str(f)
                    for f in conn.execute(
                        text("SELECT fact_id FROM dom_project_cluster_members WHERE cluster_id = :cid ORDER BY fact_id"),
                        {"cid": target_cid},
                    ).scalars().all()
                ]
                outbox_events_emitted += _emit_fact_upserted_outbox(conn, target_fids)
        if len(merge_samples) < 20:
            merge_samples.extend(merge_list[: 20 - len(merge_samples)])

    return {
        "dry_run": dry_run,
        "clusters_scanned": scanned_clusters,
        "candidate_approval_codes": len(multi_cids_by_ac),
        "merges_applied": merges_applied,
        "outbox_events_emitted": outbox_events_emitted,
        "merge_samples": merge_samples[:20],
    }


__all__ = [
    "MAX_NO_CODE_CLUSTER_SIZE",
    "backfill_clusters",
    "bridge_approval_code_clusters",
    "cluster_notice",
    "resolve_buyer_uscc",
    "split_conflicting_clusters",
    "unify_project_clusters",
    "upsert_buyer_alias",
]
