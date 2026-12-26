"""Real-PG tests for W3-A INV-02 write-path guards in clusters.py."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from sqlalchemy import text

from miaoqia.domain_intelligence.application.clusters import (
    _recompute_or_delete_cluster,
    cluster_notice,
    reconcile_cluster_single_project,
)
from miaoqia.kernel import db, reqctx

DOM_MIGRATIONS = str(
    Path(__file__).resolve().parents[1] / "src/miaoqia/domain_intelligence/migrations"
)


def _insert_project_fixture(conn, *, project_id: str, title: str, ts: datetime) -> None:
    proj_content = {
        "id": project_id,
        "version": 1,
        "stage": "announced",
        "title": {"value": title},
        "observed_at": ts.isoformat().replace("+00:00", "Z"),
        "recorded_at": ts.isoformat().replace("+00:00", "Z"),
    }
    conn.execute(
        text("""
            INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
            VALUES (:pid, 'INF-PROC', 'tendering.procurement_project', 'zhejiang-government-procurement', :sk, 0, 1)
        """),
        {"pid": project_id, "sk": f"proj:{project_id}"},
    )
    conn.execute(
        text("""
            INSERT INTO dom_fact_versions
                (fact_id, version, schema_version, snapshot_ref, revision_ref, content, value_hash, changed_fields, rights_tags, observed_at, recorded_at)
            VALUES
                (:pid, 1, '0.1.0', :snp, :rev, CAST(:cnt AS jsonb), :vh, '["/title"]'::jsonb, '["public"]'::jsonb, :ts, :ts)
        """),
        {
            "pid": project_id,
            "snp": f"snp_{project_id[3:]}",
            "rev": f"exr_{project_id[3:]}",
            "cnt": json.dumps(proj_content, ensure_ascii=False),
            "vh": "sha256:" + hashlib.sha256(project_id.encode()).hexdigest(),
            "ts": ts,
        },
    )


def _insert_notice_fixture(
    conn,
    *,
    fact_id: str,
    source_id: str,
    source_key: str,
    project_id: str,
    project_code: str,
    title: str,
    buyer_name: str,
    buyer_uscc: str,
    notice_type: str,
    project_stage: str,
    pub_at: datetime,
    extra: dict | None = None,
) -> dict:
    prov = {
        "method": "rule",
        "extractor": "proc.tender-notice@0.1.0",
        "confidence": 0.95,
        "evidence_ref": "ev_01W3A000000000000000000001",
    }
    pub_iso = pub_at.isoformat().replace("+00:00", "Z")
    fact = {
        "id": fact_id,
        "version": 1,
        "info_domain": "INF-PROC",
        "classification": "public",
        "rights_tags": [f"public:{source_id}"],
        "notice_type": notice_type,
        "project_code": {"value": project_code, "prov": prov},
        "title": {"value": title, "prov": prov},
        "buyer": {"name_raw": buyer_name, "uscc": buyer_uscc, "prov": prov},
        "location": {"code": "330100", "name_raw": "杭州市", "prov": prov},
        "published_at": {"value": pub_iso, "precision": "second", "prov": prov},
        "observed_at": pub_iso,
        "recorded_at": pub_iso,
        "lots": [],
    }
    if extra:
        fact.update(extra)
        for _lt in fact.get("lots") or ():
            if isinstance(_lt, dict):
                for _br in _lt.get("bid_results") or ():
                    if isinstance(_br, dict):
                        for _subk in ("bidder", "price", "amount"):
                            if isinstance(_br.get(_subk), dict) and "prov" not in _br[_subk]:
                                _br[_subk] = {**_br[_subk], "prov": prov}
        if isinstance(fact.get("contract"), dict):
            _ctr = fact["contract"]
            for _subk in ("supplier", "amount"):
                if isinstance(_ctr.get(_subk), dict) and "prov" not in _ctr[_subk]:
                    _ctr[_subk] = {**_ctr[_subk], "prov": prov}
        for _mk in ("award_amount", "budget", "max_price"):
            if isinstance(fact.get(_mk), dict) and "prov" not in fact[_mk]:
                fact[_mk] = {**fact[_mk], "prov": prov}
    conn.execute(
        text("""
            INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version)
            VALUES (:fid, 'INF-PROC', 'tendering.notice', :sid, :sk, 0, 1)
        """),
        {"fid": fact_id, "sid": source_id, "sk": source_key},
    )
    conn.execute(
        text("""
            INSERT INTO dom_fact_versions
                (fact_id, version, schema_version, snapshot_ref, revision_ref, content, value_hash, changed_fields, rights_tags, observed_at, recorded_at)
            VALUES
                (:fid, 1, '0.1.0', :snp, :rev, CAST(:cnt AS jsonb), :vh, '["/title"]'::jsonb, '["public"]'::jsonb, :ts, :ts)
        """),
        {
            "fid": fact_id,
            "snp": f"snp_{fact_id[4:]}",
            "rev": f"exr_{fact_id[4:]}",
            "cnt": json.dumps(fact, ensure_ascii=False),
            "vh": "sha256:" + hashlib.sha256(fact_id.encode()).hexdigest(),
            "ts": pub_at,
        },
    )
    conn.execute(
        text("""
            INSERT INTO dom_proc_notices_current (
                fact_id, current_version, source_id, notice_type, title,
                project_code, project_id, project_stage, buyer_name, buyer_uscc,
                region_code, published_at, published_at_source, published_at_estimated, first_observed_at, observed_at, recorded_at
            ) VALUES (
                :fid, 1, :sid, :nt, :title,
                :pc, :pid, :pst, :bn, :uscc,
                '330100', :ts, 'notice_body', false, :ts, :ts, :ts
            )
        """),
        {
            "fid": fact_id,
            "sid": source_id,
            "nt": notice_type,
            "title": title,
            "pc": project_code,
            "pid": project_id,
            "pst": project_stage,
            "bn": buyer_name,
            "uscc": buyer_uscc,
            "ts": pub_at,
        },
    )
    return fact


def test_w3a_reconcile_cluster_single_project_and_atomic_sibling_stage_sync(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])

    t1 = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)

    fid_a1 = "ntc_01W3A0000000000000000000A1"
    fid_a2 = "ntc_01W3A0000000000000000000A2"
    fid_b1 = "ntc_01W3A0000000000000000000B1"
    fid_c1 = "ntc_01W3A0000000000000000000C1"
    fid_d1 = "ntc_01W3A0000000000000000000D1"
    pp_a = "pp_01W3A0000000000000000000AA"
    pp_b = "pp_01W3A0000000000000000000BB"
    pp_c = "pp_01W3A0000000000000000000CC"
    pp_d = "pp_01W3A0000000000000000000DD"

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        # 1. Compatible cross-source notices in the same cluster unify onto ONE canonical project_id.
        _insert_project_fixture(conn, project_id=pp_a, title="数字胃肠机采购项目", ts=t1)
        _insert_project_fixture(conn, project_id=pp_b, title="数字胃肠机采购项目", ts=t2)
        f_a1 = _insert_notice_fixture(
            conn,
            fact_id=fid_a1,
            source_id="zhejiang-government-procurement",
            source_key="k-a1",
            project_id=pp_a,
            project_code="ZJ-2026-W3A99881",
            title="某市第一人民医院数字胃肠机采购项目公开招标公告",
            buyer_name="某市第一人民医院",
            buyer_uscc="91330100MA28TE5T01",
            notice_type="tender",
            project_stage="announced",
            pub_at=t1,
        )
        res_a1 = cluster_notice(conn, f_a1, source_id="zhejiang-government-procurement", source_key="k-a1", project_id=pp_a)
        cid_a = res_a1["cluster_id"]

        f_b1 = _insert_notice_fixture(
            conn,
            fact_id=fid_b1,
            source_id="national-public-resources",
            source_key="k-b1",
            project_id=pp_b,
            project_code="ZJ-2026-W3A99881",
            title="某市第一人民医院数字胃肠机采购项目公开招标公告",
            buyer_name="某市第一人民医院",
            buyer_uscc="91330100MA28TE5T01",
            notice_type="tender",
            project_stage="announced",
            pub_at=t2,
        )
        res_b1 = cluster_notice(conn, f_b1, source_id="national-public-resources", source_key="k-b1", project_id=pp_b)
        assert res_b1["cluster_id"] == cid_a

        unify_out = reconcile_cluster_single_project(conn, cluster_id=cid_a)
        assert unify_out["action"] == "unified"
        assert unify_out["target_project_id"] == pp_a
        assert pp_b in unify_out["retracted_project_ids"]
        distinct_pids = conn.execute(
            text("""
                SELECT count(DISTINCT cur.project_id)
                FROM dom_project_cluster_members m
                JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                WHERE m.cluster_id = :cid
            """),
            {"cid": cid_a},
        ).scalar()
        assert distinct_pids == 1

        # 2. Atomic sibling project_stage + dom_award_lines.project_stage + outbox sync on cluster_stage advance.
        conn.execute(
            text("""
                INSERT INTO dom_award_lines (
                    line_id, cluster_id, fact_id, fact_version, source_id, notice_type,
                    lot_key_norm, stage, stage_rank, project_id, project_stage, allocation_method,
                    is_stage_active, is_project_active, is_budget_active, is_content_dup, published_at, observed_at
                ) VALUES (
                    'awl_01W3A0000000000000000000A1', :cid, :fid, 1, 'zhejiang-government-procurement', 'tender',
                    '1', 'tender', 0, :pid, 'announced', 'unallocated',
                    true, true, true, false, :ts, :ts
                )
            """),
            {"cid": cid_a, "fid": fid_a1, "pid": pp_a, "ts": t1},
        )
        f_a2 = _insert_notice_fixture(
            conn,
            fact_id=fid_a2,
            source_id="zhejiang-government-procurement",
            source_key="k-a2",
            project_id=pp_a,
            project_code="ZJ-2026-W3A99881",
            title="某市第一人民医院数字胃肠机采购项目中标结果公告",
            buyer_name="某市第一人民医院",
            buyer_uscc="91330100MA28TE5T01",
            notice_type="award",
            project_stage="awarded",
            pub_at=t3,
        )
        cluster_notice(conn, f_a2, source_id="zhejiang-government-procurement", source_key="k-a2", project_id=pp_a)
        conn.execute(text("UPDATE dom_proc_notices_current SET project_stage = 'announced' WHERE fact_id = :fid"), {"fid": fid_a1})
        conn.execute(text("UPDATE dom_award_lines SET project_stage = 'announced' WHERE fact_id = :fid"), {"fid": fid_a1})
        outbox_before = conn.execute(text("SELECT count(*) FROM kernel_outbox WHERE envelope->>'subject' = :fid"), {"fid": fid_a1}).scalar()
        recomp = _recompute_or_delete_cluster(conn, cid_a)
        assert recomp is not None and recomp["cluster_stage"] == "awarded"
        assert conn.execute(text("SELECT project_stage FROM dom_proc_notices_current WHERE fact_id = :fid"), {"fid": fid_a1}).scalar() == "awarded"
        assert conn.execute(text("SELECT project_stage FROM dom_award_lines WHERE fact_id = :fid"), {"fid": fid_a1}).scalar() == "awarded"
        assert conn.execute(text("SELECT count(*) FROM kernel_outbox WHERE envelope->>'subject' = :fid"), {"fid": fid_a1}).scalar() > outbox_before

        # 3. Incompatible buyer USCCs forced into same cluster get split into separate clusters.
        _insert_project_fixture(conn, project_id=pp_c, title="设备采购项目", ts=t1)
        _insert_project_fixture(conn, project_id=pp_d, title="设备采购项目", ts=t2)
        f_c1 = _insert_notice_fixture(
            conn,
            fact_id=fid_c1,
            source_id="zhejiang-government-procurement",
            source_key="k-c1",
            project_id=pp_c,
            project_code="ZJ-2026-W3A99882",
            title="某机构设备采购项目公开招标公告",
            buyer_name="甲方机构",
            buyer_uscc="91330100MA28CONF01",
            notice_type="tender",
            project_stage="announced",
            pub_at=t1,
        )
        res_c1 = cluster_notice(conn, f_c1, source_id="zhejiang-government-procurement", source_key="k-c1", project_id=pp_c)
        cid_c = res_c1["cluster_id"]
        f_d1 = _insert_notice_fixture(
            conn,
            fact_id=fid_d1,
            source_id="zhejiang-government-procurement",
            source_key="k-d1",
            project_id=pp_d,
            project_code="ZJ-2026-W3A99883",
            title="另一机构设备采购项目公开招标公告",
            buyer_name="乙方机构",
            buyer_uscc="91330100MA28CONF02",
            notice_type="tender",
            project_stage="announced",
            pub_at=t2,
        )
        res_d1 = cluster_notice(conn, f_d1, source_id="zhejiang-government-procurement", source_key="k-d1", project_id=pp_d)
        # Force into cid_c to verify reconcile_cluster_single_project isolates conflicting USCCs
        conn.execute(
            text("UPDATE dom_project_cluster_members SET cluster_id = :cid WHERE fact_id = :fid"),
            {"cid": cid_c, "fid": fid_d1},
        )
        split_out = reconcile_cluster_single_project(conn, cluster_id=cid_c)
        assert split_out["action"] == "split"
        assert len(split_out["new_cluster_ids"]) == 1
        assert split_out["new_cluster_ids"][0] != cid_c
        assert res_d1["cluster_id"] != cid_c

        # 4. USCC-less projects with different buyer names MUST split (never unify via missing USCC).
        pp_e = "pp_01W3A0000000000000000000EE"
        pp_f = "pp_01W3A0000000000000000000FF"
        fid_e1 = "ntc_01W3A0000000000000000000E1"
        fid_f1 = "ntc_01W3A0000000000000000000F1"
        _insert_project_fixture(conn, project_id=pp_e, title="核磁共振采购项目", ts=t1)
        _insert_project_fixture(conn, project_id=pp_f, title="核磁共振采购项目", ts=t2)
        f_e1 = _insert_notice_fixture(
            conn,
            fact_id=fid_e1,
            source_id="zhejiang-government-procurement",
            source_key="k-e1",
            project_id=pp_e,
            project_code="NOUSCC-2026-001",
            title="广州市第一人民医院核磁共振采购项目公开招标公告",
            buyer_name="广州市第一人民医院",
            buyer_uscc="",
            notice_type="tender",
            project_stage="announced",
            pub_at=t1,
        )
        f_e1["buyer"] = {"name_raw": "广州市第一人民医院"}
        res_e1 = cluster_notice(conn, f_e1, source_id="zhejiang-government-procurement", source_key="k-e1", project_id=pp_e)
        cid_e = res_e1["cluster_id"]
        f_f1 = _insert_notice_fixture(
            conn,
            fact_id=fid_f1,
            source_id="zhejiang-government-procurement",
            source_key="k-f1",
            project_id=pp_f,
            project_code="NOUSCC-2026-001",
            title="深圳市人民医院核磁共振采购项目公开招标公告",
            buyer_name="深圳市人民医院",
            buyer_uscc="",
            notice_type="tender",
            project_stage="announced",
            pub_at=t2,
        )
        f_f1["buyer"] = {"name_raw": "深圳市人民医院"}
        cluster_notice(conn, f_f1, source_id="zhejiang-government-procurement", source_key="k-f1", project_id=pp_f)
        conn.execute(
            text("UPDATE dom_project_cluster_members SET cluster_id = :cid WHERE fact_id = :fid"),
            {"cid": cid_e, "fid": fid_f1},
        )
        split_no_uscc = reconcile_cluster_single_project(conn, cluster_id=cid_e)
        assert split_no_uscc["action"] == "split"
        assert len(split_no_uscc["new_cluster_ids"]) == 1
        assert split_no_uscc["new_cluster_ids"][0] != cid_e

        # 5. Compatible award + contract in same cluster unify AND recompute_cluster_award_lines deduplicates active rows.
        pp_g = "pp_01W3A0000000000000000000GG"
        pp_h = "pp_01W3A0000000000000000000HH"
        fid_g1 = "ntc_01W3A0000000000000000000G1"
        fid_h1 = "ntc_01W3A0000000000000000000H1"
        _insert_project_fixture(conn, project_id=pp_g, title="检验科设备采购项目", ts=t1)
        _insert_project_fixture(conn, project_id=pp_h, title="检验科设备采购项目", ts=t2)
        f_g1 = _insert_notice_fixture(
            conn,
            fact_id=fid_g1,
            source_id="zhejiang-government-procurement",
            source_key="k-g1",
            project_id=pp_g,
            project_code="ZJ-2026-W3A77701",
            title="某市第二人民医院检验科设备采购项目中标公告",
            buyer_name="某市第二人民医院",
            buyer_uscc="91330100MA28AWDC01",
            notice_type="award",
            project_stage="awarded",
            pub_at=t1,
            extra={
                "lots": [{
                    "lot_key": "1",
                    "bid_results": [{
                        "id": "bdr_01W3A0000000000000000000G1",
                        "stage": "award",
                        "is_winner": True,
                        "bidder": {"name_raw": "甲医疗有限公司"},
                        "price": {"value": "1000000", "currency": "CNY"},
                    }],
                }]
            },
        )
        res_g1 = cluster_notice(conn, f_g1, source_id="zhejiang-government-procurement", source_key="k-g1", project_id=pp_g)
        cid_g = res_g1["cluster_id"]
        f_h1 = _insert_notice_fixture(
            conn,
            fact_id=fid_h1,
            source_id="national-public-resources",
            source_key="k-h1",
            project_id=pp_h,
            project_code="ZJ-2026-W3A77701",
            title="某市第二人民医院检验科设备采购项目合同公告",
            buyer_name="某市第二人民医院",
            buyer_uscc="91330100MA28AWDC01",
            notice_type="contract",
            project_stage="contracted",
            pub_at=t2,
            extra={
                "contract": {
                    "id": "ctr_01W3A0000000000000000000H1",
                    "supplier": {"name_raw": "甲医疗有限公司"},
                    "amount": {"value": "1000000", "currency": "CNY"},
                }
            },
        )
        res_h1 = cluster_notice(conn, f_h1, source_id="national-public-resources", source_key="k-h1", project_id=pp_h)
        assert res_h1["cluster_id"] == cid_g
        conn.execute(
            text("""
                INSERT INTO dom_award_lines (
                    line_id, cluster_id, fact_id, fact_version, source_id, notice_type,
                    lot_key_norm, stage, stage_rank, winner_name, effective_amount_cny, project_id, project_stage,
                    allocation_method, is_stage_active, is_project_active, is_budget_active, is_content_dup, published_at, observed_at
                ) VALUES
                ('awl_01W3A0000000000000000000G1', :cid, :fg, 1, 'zhejiang-government-procurement', 'award', '1', 'award', 1, '甲医疗有限公司', 1000000, :pg, 'awarded', 'explicit_line_price', true, true, false, false, :t1, :t1),
                ('awl_01W3A0000000000000000000H1', :cid, :fh, 1, 'national-public-resources', 'contract', '1', 'contract', 2, '甲医疗有限公司', 1000000, :ph, 'contracted', 'explicit_line_price', true, true, false, false, :t2, :t2)
            """),
            {"cid": cid_g, "fg": fid_g1, "fh": fid_h1, "pg": pp_g, "ph": pp_h, "t1": t1, "t2": t2},
        )
        unify_gh = reconcile_cluster_single_project(conn, cluster_id=cid_g)
        assert unify_gh["action"] == "unified"
        active_rows = conn.execute(
            text("SELECT fact_id FROM dom_award_lines WHERE cluster_id = :cid AND is_project_active = true"),
            {"cid": cid_g},
        ).scalars().all()
        assert active_rows == [fid_h1]
    dom_db.close()


def test_w3a_reconcile_mixed_active_and_staged_cluster_idempotent_target_write(pg_factory, monkeypatch):
    from types import SimpleNamespace
    from miaoqia.domain_intelligence.application import projects as pr

    monkeypatch.setattr(pr, "load_default_excluded_sources", lambda: frozenset({"shanxi-prec"}))
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    dom_db = db.Database(dsns["owner"])

    t0 = datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 9, 1, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)
    fid_staged_existing = "ntc_01W3A0000000000000000000M0"
    fid_active = "ntc_01W3A0000000000000000000M1"
    fid_staged = "ntc_01W3A0000000000000000000M2"
    pp_target = "pp_01W3A0000000000000000000MT"
    pp_loser = "pp_01W3A0000000000000000000M9"

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        f_staged_existing = _insert_notice_fixture(
            conn,
            fact_id=fid_staged_existing,
            source_id="shanxi-prec",
            source_key="k-m0",
            project_id=pp_target,
            project_code="SX-2026-W3A99001",
            title="某市学校消防设施专项整治项目施工延期公告",
            buyer_name="某市教育体育局",
            buyer_uscc="91141000MA0M9XED01",
            notice_type="amendment",
            project_stage="candidate_published",
            pub_at=t0,
        )
        f_active = _insert_notice_fixture(
            conn,
            fact_id=fid_active,
            source_id="national-public-resources",
            source_key="k-m1",
            project_id=pp_target,
            project_code="SX-2026-W3A99001",
            title="某市学校消防设施专项整治项目施工中标候选人公示",
            buyer_name="某市教育体育局",
            buyer_uscc="91141000MA0M9XED01",
            notice_type="candidate",
            project_stage="candidate_published",
            pub_at=t2,
        )
        # Ensure pp_target starts in the exact synthesized state produced by _write_project([active]).
        rev_active = SimpleNamespace(
            id=f"exr_{fid_active[4:]}",
            pack_id="INF-PROC",
            snapshot_ref=f"snp_{fid_active[4:]}",
            observed_at=t2,
            published_on=None,
            source_id="national-public-resources",
            rights_tags=("public:national-public-resources",),
        )
        written_target = pr._write_project(
            conn,
            rev_active,
            f_active,
            pp_target,
            [f_active],
            None,
            "national-public-resources",
            f"proj:{pp_target}",
        )
        assert written_target is not None
        assert written_target["stage"] == "candidate_published"
        target_v_before = int(
            conn.execute(text("SELECT current_version FROM dom_facts WHERE id = :p"), {"p": pp_target}).scalar_one()
        )
        res_active = cluster_notice(
            conn, f_active, source_id="national-public-resources", source_key="k-m1", project_id=pp_target
        )
        cid = res_active["cluster_id"]
        res_staged_existing = cluster_notice(
            conn, f_staged_existing, source_id="shanxi-prec", source_key="k-m0", project_id=pp_target
        )
        assert res_staged_existing["cluster_id"] == cid

        _insert_project_fixture(conn, project_id=pp_loser, title="某市学校消防设施专项整治项目施工", ts=t1)
        f_staged = _insert_notice_fixture(
            conn,
            fact_id=fid_staged,
            source_id="shanxi-prec",
            source_key="k-m2",
            project_id=pp_loser,
            project_code="SX-2026-W3A99001",
            title="某市学校消防设施专项整治项目施工招标控制价公示",
            buyer_name="某市教育体育局",
            buyer_uscc="91141000MA0M9XED01",
            notice_type="price_limit",
            project_stage="announced",
            pub_at=t1,
        )
        res_staged = cluster_notice(
            conn, f_staged, source_id="shanxi-prec", source_key="k-m2", project_id=pp_loser
        )
        assert res_staged["cluster_id"] == cid

        unify_out = reconcile_cluster_single_project(conn, cluster_id=cid)
        assert unify_out["action"] == "unified"
        assert unify_out["target_project_id"] == pp_target
        assert pp_loser in unify_out["retracted_project_ids"]

        retr_reason = conn.execute(
            text("SELECT reason_code FROM dom_fact_retractions WHERE fact_id = :p"),
            {"p": pp_loser},
        ).scalar_one_or_none()
        assert retr_reason == "project_consolidated"

        target_row = conn.execute(
            text("""
                SELECT df.current_version, dv.rights_tags
                FROM dom_facts df
                JOIN dom_fact_versions dv ON dv.fact_id = df.id AND dv.version = df.current_version
                WHERE df.id = :p
            """),
            {"p": pp_target},
        ).mappings().one()
        assert int(target_row["current_version"]) == target_v_before
        assert list(target_row["rights_tags"]) == ["public:national-public-resources"]

        cur_rows = conn.execute(
            text("""
                SELECT fact_id, project_id, project_stage
                FROM dom_proc_notices_current
                WHERE fact_id = ANY(:fids)
                ORDER BY fact_id
            """),
            {"fids": [fid_staged_existing, fid_active, fid_staged]},
        ).mappings().all()
        assert [dict(r) for r in cur_rows] == [
            {"fact_id": fid_staged_existing, "project_id": pp_target, "project_stage": "candidate_published"},
            {"fact_id": fid_active, "project_id": pp_target, "project_stage": "candidate_published"},
            {"fact_id": fid_staged, "project_id": pp_target, "project_stage": "candidate_published"},
        ]
    dom_db.close()
