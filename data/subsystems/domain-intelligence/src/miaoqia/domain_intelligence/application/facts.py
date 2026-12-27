"""领域事实物化：消费 evidence.extraction.revised.v1，把解析修订中的领域字段写成领域事实的新版本，并经发件箱发布
domain.fact.upserted.v1；冻结来源的项目聚合及首批 tendering 事件也在同一事务中。

- 只物化公共来源、已登记信息领域与对象类型的修订；质量为 suspect（证据或领域语义校验不通过）的修订进入复核，不物化；
- 取值（去掉溯源与部分标识）与当前版本相同时不产生新版本、不发布事件；同一修订重复投递幂等；
- 新版本补齐公共字段（public_fact_meta）后按契约模型完整校验，校验不通过时事务失败（消费框架重试并转入死信），
  不写入不合契约的事实；
- 同一来源对象的事实按来源对象加锁，版本号连续递增，不会因并发产生同号版本。
"""
from __future__ import annotations

import copy
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import Connection, text

from miaoqia.contracts import models
from miaoqia.kernel import ids, outbox, payloads, reqctx

from ..api import FACT_RETRACTED, FACT_UPSERTED, NAME
from ..domain.versions import changed_fields, stabilize_result_ids, value_hash
from .search_enrichments import (
    enrichment_revision_applied,
    overlay_notice_enrichments,
    split_search_enrichments,
    strip_search_enrichments,
    upsert_notice_search_enrichments,
)

log = logging.getLogger("miaoqia.domain_intelligence.facts")

EXTRACTION_REVISED = "evidence.extraction.revised.v1"
EXTRACTION_RETRACTED = "evidence.extraction.retracted.v1"

# 信息领域 → (对象类型, 标识前缀, 契约模型, Schema 版本)。Schema 版本与 contracts/schemas 的 x-version 一致（测试核对）。
OBJECT_TYPES = {
    "INF-PROC": ("tendering.notice", "ntc", models.Notice, "1.3.0"),
    "INF-ORG": ("organization.registration", "ogr", models.OrgRegistration, "1.2.0"),
}

writer = outbox.Writer(subsystem=NAME, namespace="domain", zone=reqctx.PUBLIC)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Materializer:
    def __init__(self, extractions):
        self.extractions = extractions          # evidence api.Extractions

    def on_extraction_revised(self, conn: Connection, env: dict) -> None:
        if env.get("miaoqiazone") != reqctx.PUBLIC or env.get("source") != "miaoqia/evidence":
            raise ValueError("解析修订事件必须来自公共 evidence 实例")
        data = env["data"]
        if data["pack_id"] not in OBJECT_TYPES:
            return
        if data["quality_status"] == "suspect":
            log.info("解析修订待复核，不物化 revision=%s", data["revision_ref"])
            return
        revision = self.extractions.revision(data["revision_ref"])
        if revision is None:
            raise LookupError(f"解析修订不存在：{data['revision_ref']}")       # 重试：读取方可能落后于事件
        if (revision.snapshot_ref != data["snapshot_ref"] or revision.pack_id != data["pack_id"]
                or revision.quality_status != data["quality_status"] or list(revision.rights_tags) != data["rights_tags"]):
            raise ValueError("事件与解析修订不一致")
        self.materialize(conn, revision)

    def on_extraction_retracted(self, conn: Connection, env: dict) -> None:
        if env.get("miaoqiazone") != reqctx.PUBLIC or env.get("source") != "miaoqia/evidence":
            raise ValueError("解析撤回事件必须来自公共 evidence 实例")
        data = env["data"]
        if data["pack_id"] not in OBJECT_TYPES:
            return
        self.retract(
            conn,
            pack_id=data["pack_id"],
            source_id=data["source_id"],
            source_key=data["source_key"],
            snapshot_ref=data["snapshot_ref"],
            revision_ref=data["revision_ref"],
            reason_code=data["reason_code"],
        )

    def retract(
        self,
        conn: Connection,
        *,
        pack_id: str,
        source_id: str,
        source_key: str,
        snapshot_ref: str,
        revision_ref: str,
        reason_code: str,
    ) -> list[str]:
        if pack_id not in OBJECT_TYPES:
            return []
        object_type, _, _, _ = OBJECT_TYPES[pack_id]
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
            {"k": f"{pack_id}|{source_id}|{source_key}"},
        )
        rows = conn.execute(
            text("""
                SELECT id, current_version
                FROM dom_facts
                WHERE info_domain = :d AND object_type = :t AND source_id = :s AND source_key = :k
                ORDER BY ordinal ASC
            """),
            {"d": pack_id, "t": object_type, "s": source_id, "k": source_key},
        ).all()
        retracted: list[str] = []
        for row in rows:
            fact_id, fact_version = str(row[0]), int(row[1])
            existing_rev = conn.execute(
                text("SELECT revision_ref FROM dom_fact_retractions WHERE fact_id = :f"),
                {"f": fact_id},
            ).scalar_one_or_none()
            if existing_rev == revision_ref:
                continue
            fixed_snp = (
                conn.execute(
                    text("SELECT snapshot_ref FROM dom_fact_versions WHERE fact_id = :f AND version = :v"),
                    {"f": fact_id, "v": fact_version},
                ).scalar_one_or_none()
                or snapshot_ref
            )
            conn.execute(
                text("""
                    INSERT INTO dom_fact_retractions (
                        fact_id, fact_version, snapshot_ref, revision_ref, reason_code, retracted_at
                    )
                    VALUES (:f, :v, :snp, :rev, :rc, now())
                    ON CONFLICT (fact_id) DO UPDATE SET
                        fact_version = EXCLUDED.fact_version,
                        snapshot_ref = EXCLUDED.snapshot_ref,
                        revision_ref = EXCLUDED.revision_ref,
                        reason_code  = EXCLUDED.reason_code,
                        retracted_at = now()
                """),
                {
                    "f": fact_id,
                    "v": fact_version,
                    "snp": fixed_snp,
                    "rev": revision_ref,
                    "rc": reason_code,
                },
            )
            old_cids: list[str] = []
            promoted_dup_fids: list[str] = []
            if pack_id == "INF-PROC" and object_type == "tendering.notice":
                old_cids = sorted(
                    {
                        str(r[0])
                        for r in conn.execute(
                            text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :f"),
                            {"f": fact_id},
                        ).all()
                        if r[0]
                    }
                )
                dup_rows = [
                    dict(r)
                    for r in conn.execute(
                        text("""
                            SELECT k.fact_id, k.fact_version, k.source_id, k.stage_bucket, k.subproject_token,
                                   k.body_sha256, k.body_simhash, k.core_title_norm, k.effective_pub_at
                            FROM dom_notice_canonical_keys k
                            WHERE k.content_dup_of = :f
                            ORDER BY k.effective_pub_at ASC NULLS LAST, k.fact_id ASC
                        """),
                        {"f": fact_id},
                    ).mappings().all()
                    if r.get("fact_id")
                ]
                if dup_rows:
                    from ..domain.clustering import simhash_hamming
                    from .clusters import _extract_multi_winner_table_sig

                    sig_cache: dict[str, object] = {}

                    def _multi_sig(row_d: dict):
                        fid_k = str(row_d["fact_id"])
                        if fid_k not in sig_cache:
                            cnt = conn.execute(
                                text("SELECT content FROM dom_fact_versions WHERE fact_id = :f AND version = :v"),
                                {"f": fid_k, "v": int(row_d["fact_version"])},
                            ).scalar_one_or_none()
                            sig_cache[fid_k] = _extract_multi_winner_table_sig(cnt) if isinstance(cnt, dict) else None
                        return sig_cache[fid_k]

                    promoted_primaries: list[dict] = []
                    repointed_dups: list[tuple[str, str]] = []
                    for drow in dup_rows:
                        matched_primary: str | None = None
                        for prim in promoted_primaries:
                            if prim["source_id"] != drow["source_id"] or prim["stage_bucket"] != drow["stage_bucket"]:
                                continue
                            same_sub = (prim.get("subproject_token") or None) == (drow.get("subproject_token") or None)
                            is_body_dup = same_sub and (
                                prim["body_sha256"] == drow["body_sha256"]
                                or (
                                    bool(prim["core_title_norm"])
                                    and prim["core_title_norm"] == drow["core_title_norm"]
                                    and simhash_hamming(int(prim["body_simhash"]), int(drow["body_simhash"])) <= 2
                                )
                            )
                            if not is_body_dup:
                                p_sig = _multi_sig(prim)
                                is_body_dup = p_sig is not None and p_sig == _multi_sig(drow)
                            if is_body_dup:
                                matched_primary = str(prim["fact_id"])
                                break
                        if matched_primary is None:
                            promoted_primaries.append(drow)
                        else:
                            repointed_dups.append((str(drow["fact_id"]), matched_primary))

                    promoted_dup_fids = [str(p["fact_id"]) for p in promoted_primaries]
                    if promoted_dup_fids:
                        conn.execute(
                            text("""
                                UPDATE dom_notice_canonical_keys
                                SET is_content_dup = false,
                                    content_dup_of = NULL,
                                    updated_at = now()
                                WHERE fact_id = ANY(:fids)
                            """),
                            {"fids": promoted_dup_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_project_cluster_members SET is_content_dup = false WHERE fact_id = ANY(:fids) AND is_content_dup"),
                            {"fids": promoted_dup_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_lines SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids) AND is_content_dup"),
                            {"fids": promoted_dup_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_brand_lines SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids) AND is_content_dup"),
                            {"fids": promoted_dup_fids},
                        )
                        conn.execute(
                            text("UPDATE dom_award_item_quotes SET is_content_dup = false, updated_at = now() WHERE fact_id = ANY(:fids) AND is_content_dup"),
                            {"fids": promoted_dup_fids},
                        )
                    for child_fid, new_prim_fid in repointed_dups:
                        conn.execute(
                            text("""
                                UPDATE dom_notice_canonical_keys
                                SET content_dup_of = :prim,
                                    updated_at = now()
                                WHERE fact_id = :fid
                            """),
                            {"fid": child_fid, "prim": new_prim_fid},
                        )
                for stmt in (
                    "DELETE FROM dom_proc_notices_current WHERE fact_id = :f",
                    "DELETE FROM dom_award_lines WHERE fact_id = :f",
                    "DELETE FROM dom_award_brand_lines WHERE fact_id = :f",
                    "DELETE FROM dom_award_item_quotes WHERE fact_id = :f",
                    "DELETE FROM dom_notice_search_enrichments WHERE fact_id = :f",
                    "DELETE FROM dom_project_cluster_members WHERE fact_id = :f",
                    "DELETE FROM dom_notice_canonical_keys WHERE fact_id = :f",
                ):
                    conn.execute(text(stmt), {"f": fact_id})
            data = {
                "info_domain": pack_id,
                "fact_id": fact_id,
                "fact_version": fact_version,
                "object_type": object_type,
                "snapshot_ref": fixed_snp,
                "revision_ref": revision_ref,
                "reason_code": reason_code,
            }
            payloads.validator(FACT_RETRACTED, {}).validate(data)
            writer.append(conn, outbox.Event(type=FACT_RETRACTED, subject=fact_id, partition_key=fact_id, data=data))
            if pack_id == "INF-PROC" and object_type == "tendering.notice":
                from .projects import converge_projects_on_notice_retraction

                converge_projects_on_notice_retraction(
                    conn,
                    notice_fact_id=fact_id,
                    revision_ref=revision_ref,
                    reason_code=reason_code,
                )
                refresh_notice_fids: set[str] = set(promoted_dup_fids)
                if old_cids:
                    from .award_lines import recompute_cluster_award_lines
                    from .clusters import _advisory_lock_keys, _recompute_or_delete_cluster

                    _advisory_lock_keys(conn, "pcl:", old_cids)
                    for cid in old_cids:
                        recomputed = _recompute_or_delete_cluster(conn, cid)
                        if recomputed is not None:
                            recompute_cluster_award_lines(conn, cid)
                            rep_fid = recomputed.get("rep_fact_id")
                            if isinstance(rep_fid, str) and rep_fid:
                                refresh_notice_fids.add(rep_fid)
                refresh_notice_fids.discard(fact_id)
                if refresh_notice_fids:
                    surv_rows = conn.execute(
                        text("""
                            SELECT f.id, v.version, v.schema_version, v.snapshot_ref, v.revision_ref, v.changed_fields, v.rights_tags
                            FROM dom_facts f
                            JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                            WHERE f.id = ANY(:fids)
                              AND f.info_domain = :d
                              AND f.object_type = 'tendering.notice'
                              AND NOT EXISTS (
                                  SELECT 1 FROM dom_fact_retractions fr
                                  WHERE fr.fact_id = f.id AND fr.fact_version >= f.current_version
                              )
                            ORDER BY f.id
                        """),
                        {"fids": sorted(refresh_notice_fids), "d": pack_id},
                    ).all()
                    for srow in surv_rows:
                        refresh_data = {
                            "info_domain": pack_id,
                            "fact_id": str(srow[0]),
                            "fact_version": int(srow[1]),
                            "schema_version": srow[2],
                            "snapshot_ref": srow[3],
                            "revision_ref": srow[4],
                            "changed_fields": list(srow[5] or ()),
                            "rights_tags": list(srow[6] or ()),
                            "object_type": "tendering.notice",
                        }
                        payloads.validator(FACT_UPSERTED, {}).validate(refresh_data)
                        writer.append(conn, outbox.Event(type=FACT_UPSERTED, subject=str(srow[0]), partition_key=str(srow[0]), data=refresh_data))
            retracted.append(fact_id)
        return retracted

    def materialize(self, conn: Connection, revision) -> list[dict]:
        object_type, prefix, model, schema_version = OBJECT_TYPES[revision.pack_id]
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                     {"k": f"{revision.pack_id}|{revision.source_id}|{revision.source_key}"})
        if revision.snapshot_seq and not self._accept_snapshot(conn, revision):
            return []
        # 多事实修订先按稳定顺序锁住全部身份；避免来源A/B以相反顺序竞争两个项目。
        if revision.pack_id == "INF-PROC":
            from .projects import lock_identities
            lock_identities(conn, revision)
        published = []
        for ordinal, extracted in enumerate(revision.facts):
            row = conn.execute(text("""SELECT f.id, f.current_version, v.content FROM dom_facts f
                                       JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                                       WHERE f.info_domain = :d AND f.object_type = :t AND f.source_id = :s AND f.source_key = :k
                                         AND f.ordinal = :o"""),
                               {"d": revision.pack_id, "t": object_type, "s": revision.source_id, "k": revision.source_key,
                                "o": ordinal}).first()
            fact_id, version, prev = (row[0], row[1], row[2]) if row else (ids.new(prefix), 0, None)
            if prev is not None and prev["revision_ref"] == revision.id:
                continue                                   # 同一修订已物化
            derivation_key = "base"
            if not revision.is_effective_head:
                if conn.execute(text("SELECT 1 FROM dom_fact_versions WHERE fact_id = :f AND revision_ref = :r"),
                                {"f": fact_id, "r": revision.id}).first():
                    continue
                if object_type == "tendering.notice" and enrichment_revision_applied(conn, fact_id, revision.id):
                    continue
            elif conn.execute(text("SELECT 1 FROM dom_fact_versions WHERE fact_id = :f AND revision_ref = :r AND derivation_key = 'base'"),
                              {"f": fact_id, "r": revision.id}).first():
                derivation_key = f"base:restore:v{version + 1}"
            fact = stabilize_result_ids(prev, copy.deepcopy(extracted))
            if object_type == "tendering.notice":
                core_fact, enrichments, e_hash = split_search_enrichments(fact)
                prev_cmp = strip_search_enrichments(prev)
            else:
                core_fact, enrichments, e_hash, prev_cmp = fact, {}, "", prev
            was_retracted = bool(
                prev is not None
                and conn.execute(
                    text("SELECT 1 FROM dom_fact_retractions WHERE fact_id = :f AND fact_version >= :v"),
                    {"f": fact_id, "v": version},
                ).first()
            )
            full = write_version(conn, revision, core_fact, fact_id=fact_id, version=version, prev=prev_cmp,
                                 object_type=object_type, model=model, schema_version=schema_version,
                                 source_id=revision.source_id, source_key=revision.source_key, ordinal=ordinal,
                                 derivation_key=derivation_key, force_write=was_retracted)
            if full is not None:
                conn.execute(text("DELETE FROM dom_fact_retractions WHERE fact_id = :f"), {"f": fact_id})
                if object_type == "tendering.notice":
                    upsert_notice_search_enrichments(conn, fact_id, int(full["version"]), enrichments, e_hash, revision.id)
                    published_fact = (
                        overlay_notice_enrichments(full, {"fact_version": int(full["version"]), **enrichments})
                        if enrichments else full
                    )
                else:
                    published_fact = full
                if revision.pack_id == "INF-PROC":
                    from .award_lines import sync_award_lines_for_notice
                    from .clusters import _emit_fact_upserted_outbox, cluster_notice, reconcile_cluster_single_project
                    from .projects import aggregate_notice

                    fact_with_sk = (
                        {**full, "source_key": revision.source_key}
                        if getattr(revision, "source_key", None)
                        else full
                    )
                    cl_res = cluster_notice(
                        conn,
                        fact_with_sk,
                        source_id=revision.source_id,
                        source_key=revision.source_key,
                        emit_stage_sync_outbox=False,
                    )
                    deferred_stage_fids: set[str] = set(
                        (cl_res.get("stage_synced_fids") or ()) if isinstance(cl_res, dict) else ()
                    )
                    aggregate_notice(conn, revision, full, allow_singleton_optional_buyer=True)
                    pid = conn.execute(
                        text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :fid"),
                        {"fid": full["id"]},
                    ).scalar_one_or_none()
                    if pid:
                        cl_res = cluster_notice(
                            conn,
                            fact_with_sk,
                            source_id=revision.source_id,
                            source_key=revision.source_key,
                            project_id=pid,
                            emit_stage_sync_outbox=False,
                        )
                        deferred_stage_fids.update(
                            (cl_res.get("stage_synced_fids") or ()) if isinstance(cl_res, dict) else ()
                        )
                    deferred_stage_fids.discard(full["id"])
                    if deferred_stage_fids:
                        remaining = [
                            str(r)
                            for r in conn.execute(
                                text("""
                                    SELECT fact_id
                                    FROM dom_proc_notices_current
                                    WHERE fact_id = ANY(:fids)
                                      AND (CAST(:pid AS text) IS NULL OR project_id IS DISTINCT FROM CAST(:pid AS text))
                                """),
                                {"fids": sorted(deferred_stage_fids), "pid": pid},
                            ).scalars().all()
                        ]
                        if remaining:
                            _emit_fact_upserted_outbox(conn, remaining)
                    reconcile_cluster_single_project(
                        conn,
                        cluster_id=cl_res.get("cluster_id") if isinstance(cl_res, dict) else None,
                        extractions=self.extractions,
                    )
                    sync_award_lines_for_notice(
                        conn,
                        fact_with_sk,
                        source_id=revision.source_id,
                        source_key=revision.source_key,
                        portal_published_on=getattr(revision, "published_on", None),
                    )
                published.append(published_fact)
            elif object_type == "tendering.notice" and prev is not None:
                if upsert_notice_search_enrichments(conn, fact_id, int(version), enrichments, e_hash, revision.id):
                    ver_meta = conn.execute(
                        text("""
                            SELECT version, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags
                            FROM dom_fact_versions
                            WHERE fact_id = :f AND version = :v
                        """),
                        {"f": fact_id, "v": version},
                    ).first()
                    if ver_meta is not None:
                        refresh_data = {
                            "info_domain": revision.pack_id,
                            "fact_id": fact_id,
                            "changed_fields": list(ver_meta[4] or ()),
                            "rights_tags": list(ver_meta[5] or ()),
                            "snapshot_ref": ver_meta[2],
                            "revision_ref": ver_meta[3],
                            "object_type": object_type,
                            "fact_version": int(ver_meta[0]),
                            "schema_version": ver_meta[1],
                        }
                        payloads.validator(FACT_UPSERTED, {}).validate(refresh_data)
                        writer.append(conn, outbox.Event(type=FACT_UPSERTED, subject=fact_id, partition_key=fact_id, data=refresh_data))
                    published.append(
                        overlay_notice_enrichments(prev, {"fact_version": int(version), **enrichments})
                        if enrichments else prev
                    )
        return published

    def _accept_snapshot(self, conn: Connection, revision) -> bool:
        key = {"d": revision.pack_id, "s": revision.source_id, "k": revision.source_key}
        current = conn.execute(text("""
            SELECT snapshot_seq FROM dom_snapshot_progress
            WHERE info_domain = :d AND source_id = :s AND source_key = :k
        """), key).scalar_one_or_none()
        if current is None:
            # Initialize a pre-migration stream from its published facts through evidence's read port.
            refs = conn.execute(text("""
                SELECT DISTINCT v.content->>'revision_ref' FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.info_domain = :d AND f.source_id = :s AND f.source_key = :k
            """), key).scalars()
            current = 0
            for ref in refs:
                prior = self.extractions.revision(ref)
                if prior is None:
                    raise LookupError(f"当前事实的解析修订不存在：{ref}")
                current = max(current, prior.snapshot_seq)
        conn.execute(text("""
            INSERT INTO dom_snapshot_progress (info_domain, source_id, source_key, snapshot_seq)
            VALUES (:d, :s, :k, :seq)
            ON CONFLICT (info_domain, source_id, source_key) DO UPDATE SET snapshot_seq = EXCLUDED.snapshot_seq
        """), {**key, "seq": max(current, revision.snapshot_seq)})
        if revision.snapshot_seq >= current:
            return True
        cur_snap = conn.execute(
            text("""
                SELECT v.snapshot_ref
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                WHERE f.info_domain = :d AND f.source_id = :s AND f.source_key = :k
                LIMIT 1
            """),
            key,
        ).scalar_one_or_none()
        return cur_snap == revision.snapshot_ref


def write_version(conn, revision, fact, *, fact_id, version, prev, object_type, model, schema_version,
                  source_id, source_key, ordinal=0, derivation_key="base", rights_tags=None, compare_evidence=False, source_closure=None, defer_closure=False, force_write: bool = False):
    """共用事实版本写入；调用者先持有来源/聚合事务锁。"""
    rights_tags = list(revision.rights_tags) if rights_tags is None else rights_tags
    digest = value_hash(fact)
    if compare_evidence:
        from miaoqia.sdk.derivation import fingerprint
        from ..domain.versions import META
        body = {k: v for k, v in fact.items() if k not in META}
        old_body = {k: v for k, v in (prev or {}).items() if k not in META}
        fields = ["/" + k.replace("~", "~0").replace("/", "~1") for k in sorted(set(body) | set(old_body))
                  if body.get(k) != old_body.get(k)]
        if prev and prev.get("rights_tags") != rights_tags:
            fields.append("/rights_tags")
        if prev is not None and not fields:
            if not force_write:
                return None
            fields = ["/revived"]
        digest = fingerprint({"body": body, "rights_tags": rights_tags})
    else:
        if prev is not None and value_hash(prev) == digest and not force_write:
            return None
        fields = changed_fields(prev, fact) or (["/revived"] if force_write else [])
    info_domain = revision.pack_id
    now = datetime.now(timezone.utc)
    full = {**fact, "id": fact_id, "schema_version": schema_version, "version": version + 1,
            "info_domain": info_domain, "snapshot_ref": revision.snapshot_ref, "revision_ref": revision.id,
            "rights_tags": rights_tags, "classification": "public",
            "observed_at": _iso(revision.observed_at), "recorded_at": _iso(now)}
    model.model_validate(full)                      # 契约校验；失败即事务失败
    if prev is None:
        conn.execute(text("""INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
                             VALUES (:id, :d, :t, :s, :k, :o, 1)"""),
                     {"id": fact_id, "d": info_domain, "t": object_type, "s": source_id,
                      "k": source_key, "o": ordinal})
    else:
        conn.execute(text("UPDATE dom_facts SET current_version = :v, updated_at = now() WHERE id = :id"),
                     {"v": version + 1, "id": fact_id})
    conn.execute(text("DELETE FROM dom_fact_retractions WHERE fact_id = :f"), {"f": fact_id})
    conn.execute(text("""INSERT INTO dom_fact_versions (fact_id, version, content, value_hash, schema_version, snapshot_ref,
                                                        revision_ref, derivation_key, changed_fields, rights_tags, observed_at, recorded_at)
                         VALUES (:f, :v, CAST(:c AS jsonb), :h, :sv, :snp, :exr, :dk, CAST(:cf AS jsonb), CAST(:r AS jsonb), :o, :rec)"""),
                 {"f": fact_id, "v": version + 1, "c": json.dumps(full, ensure_ascii=False), "h": digest,
                  "sv": schema_version, "dk": derivation_key, "snp": revision.snapshot_ref, "exr": revision.id, "cf": json.dumps(fields),
                  "r": json.dumps(rights_tags), "o": revision.observed_at, "rec": now})
    if object_type == "tendering.notice":
        from .current_notices import upsert_proc_notice_current
        upsert_proc_notice_current(
            conn,
            full,
            source_id=source_id,
            source_key=source_key,
            portal_published_on=getattr(revision, "published_on", None),
        )
    if not defer_closure:
        from . import requirements
        requirements.put(conn, full, source_closure if source_closure is not None else requirements.base(revision))
    data = {
        "info_domain": info_domain, "fact_id": fact_id, "changed_fields": fields,
        "rights_tags": rights_tags, "snapshot_ref": revision.snapshot_ref, "revision_ref": revision.id,
        "object_type": object_type, "fact_version": version + 1, "schema_version": schema_version}
    payloads.validator(FACT_UPSERTED, {}).validate(data)
    writer.append(conn, outbox.Event(type=FACT_UPSERTED, subject=fact_id, partition_key=fact_id, data=data))
    return full


def fact_version(conn: Connection, fact_id: str, version: int | None = None) -> dict | None:
    """内部读取事实的当前记录版本或固定版本；known_at选择与当前权利检查由application queries负责。"""
    if version is None:
        row = conn.execute(text("""SELECT v.content FROM dom_facts f JOIN dom_fact_versions v
                                   ON v.fact_id = f.id AND v.version = f.current_version WHERE f.id = :f"""), {"f": fact_id}).first()
    else:
        row = conn.execute(text("SELECT content FROM dom_fact_versions WHERE fact_id = :f AND version = :v"),
                           {"f": fact_id, "v": version}).first()
    return row[0] if row else None
