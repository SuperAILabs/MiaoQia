"""Tests for mq-category-precision-eval (Responses API gpt-6.1-terra, deterministic sampling, metrics)."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from miaoqia.runtime_data import category_precision_eval as cpe


def test_load_explicit_env_file_and_effort_validation(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_CLEANER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_CLEANER_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_CLEANER_MODEL", raising=False)

    env_file = tmp_path / "llm.env"
    env_file.write_text(
        '# comment\nLLM_CLEANER_API_KEY="sk-test-123"\nexport LLM_CLEANER_BASE_URL=https://orbit.paiart.com/v1/\n',
        encoding="utf-8",
    )
    key, url, model, effort = cpe.resolve_llm_config(llm_env_file=env_file)
    assert key == "sk-test-123"
    assert url == "https://orbit.paiart.com/v1"
    assert model == "gpt-6.1-terra"
    assert effort == "medium"

    with pytest.raises(ValueError, match="minimal"):
        cpe.resolve_llm_config(llm_env_file=env_file, reasoning_effort="minimal")
    with pytest.raises(FileNotFoundError):
        cpe.resolve_llm_config(llm_env_file=tmp_path / "missing.env")

    prod_env = tmp_path / "llm-cleaning.env"
    prod_env.write_text(
        "MIAOQIA_LLM_CLEAN_API_KEY=sk-prod-test\n"
        "MIAOQIA_LLM_CLEAN_BASE_URL=https://orbit.paiart.com/v1/\n"
        "MIAOQIA_LLM_CLEAN_MODEL=gpt-6.1-terra\n",
        encoding="utf-8",
    )
    k2, u2, m2, e2 = cpe.resolve_llm_config(llm_env_file=prod_env)
    assert (k2, u2, m2, e2) == ("sk-prod-test", "https://orbit.paiart.com/v1", "gpt-6.1-terra", "medium")


def test_evaluate_single_notice_retries_transient_sse_overloaded(monkeypatch):
    monkeypatch.setattr(cpe.time, "sleep", lambda _s: None)
    calls: list[dict] = []

    class _FakeStream:
        def __init__(self, attempt: int):
            self._attempt = attempt

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            if self._attempt == 0:
                yield SimpleNamespace(type="error", error=SimpleNamespace(code="server_is_overloaded", message="busy"))
            else:
                yield SimpleNamespace(type="response.completed")

        def get_final_response(self):
            return SimpleNamespace(
                output_parsed=cpe.CategoryEvalJudgement(
                    verdict="FP",
                    suggested_category="property_service",
                    rationale="保洁与安保外包服务，不属于安防弱电工程",
                ),
                usage=SimpleNamespace(
                    input_tokens=120,
                    output_tokens=30,
                    output_tokens_details=SimpleNamespace(reasoning_tokens=12),
                ),
            )

    class _FakeClient:
        def __init__(self):
            self.responses = self

        def stream(self, **kwargs):
            calls.append(kwargs)
            return _FakeStream(len(calls) - 1)

    sample = cpe.SampleNotice(
        fact_id="ntc_01TEST00000000000000000001",
        category="security_weak_current",
        title="某园区保洁及保安服务采购项目",
        notice_type="tender",
        procurement_category="services",
        buyer_name="某机关事务管理局",
        source_id="src-test",
        subject_categories=("security_weak_current",),
        budget_cny="500000",
        award_amount_cny=None,
    )
    out = cpe.evaluate_single_notice(
        _FakeClient(),
        sample,
        model="gpt-6.1-terra",
        reasoning_effort="medium",
        max_retries=3,
    )
    assert len(calls) == 2
    assert calls[0]["model"] == "gpt-6.1-terra"
    assert calls[0]["reasoning"] == {"effort": "medium"}
    assert calls[0]["store"] is False
    assert calls[0]["text_format"] is cpe.CategoryEvalJudgement
    assert out["status"] == "ok"
    assert out["verdict"] == "FP"
    assert out["usage"] == {"input_tokens": 120, "output_tokens": 30, "reasoning_tokens": 12}


def test_evaluate_single_notice_retries_incomplete_sse_runtime_error(monkeypatch):
    monkeypatch.setattr(cpe.time, "sleep", lambda _s: None)
    calls: list[int] = []

    class _Stream:
        def __init__(self, idx: int):
            self._idx = idx

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            return iter(())

        def get_final_response(self):
            if self._idx == 0:
                raise RuntimeError("Didn't receive a `response.completed` event.")
            return SimpleNamespace(
                output_parsed=cpe.CategoryEvalJudgement(
                    verdict="TP",
                    suggested_category="medical_equipment",
                    rationale="医用CT设备采购",
                ),
                usage=SimpleNamespace(
                    input_tokens=50,
                    output_tokens=15,
                    output_tokens_details=SimpleNamespace(reasoning_tokens=5),
                ),
            )

    class _Client:
        def __init__(self):
            self.responses = self

        def stream(self, **_kwargs):
            idx = len(calls)
            calls.append(idx)
            return _Stream(idx)

    sample = cpe.SampleNotice(
        fact_id="ntc_01TEST00000000000000000002",
        category="medical_equipment",
        title="某医院64排CT设备采购项目",
        notice_type="tender",
        procurement_category="goods",
        buyer_name="某市医院",
        source_id="src-test",
        subject_categories=("medical_equipment",),
        budget_cny="2000000",
        award_amount_cny=None,
    )
    out = cpe.evaluate_single_notice(
        _Client(),
        sample,
        model="gpt-6.1-terra",
        reasoning_effort="medium",
        max_retries=2,
    )
    assert len(calls) == 2
    assert out["status"] == "ok"
    assert out["verdict"] == "TP"


def test_run_category_precision_eval_sampling_metrics_and_audit_subset(monkeypatch, tmp_path):
    env_file = tmp_path / "llm.env"
    env_file.write_text("LLM_CLEANER_API_KEY=sk-test\nLLM_CLEANER_BASE_URL=https://orbit.paiart.com/v1\n", encoding="utf-8")

    fake_rows_by_cat = {
        "medical_equipment": [
            (
                f"ntc_MED{i:023d}",
                "某医院全自动生化分析仪采购项目" if i < 4 else "某医院空调维修保养服务项目",
                "tender",
                "goods" if i < 4 else "services",
                "某市人民医院",
                "src-a",
                ["medical_equipment"],
                "1200000",
                None,
                {
                    "decision_brief": {"value": "医院采购全自动生化分析仪及临床检验设备"},
                    "lots": [{"scope": {"value": "检验科设备采购"}, "items": [{"name": {"value": "全自动生化分析仪"}}]}],
                },
            )
            for i in range(6)
        ],
        "it_software": [
            (
                f"ntc_ITS{i:023d}",
                "某市政务云平台软件开发项目" if i < 5 else "某高校电子期刊数据库采购项目",
                "tender",
                "services",
                "某政务服务局",
                "src-b",
                ["it_software"],
                "800000",
                None,
                {
                    "decision_brief": {"value": "政务云平台及数据库软件定制开发服务"},
                    "lots": [{"scope": {"value": "云平台软件系统开发"}, "items": [{"name": {"value": "应用软件系统"}}]}],
                },
            )
            for i in range(6)
        ],
    }

    class _FakeConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            if "SET TRANSACTION READ ONLY" in sql:
                return SimpleNamespace(all=lambda: [])
            assert "c.categories" in sql and "c.subject_categories" not in sql
            assert "dom_fact_versions" in sql and "c.current_version" in sql
            cat = (params or {})["cat"]
            lim = (params or {})["lim"]
            return SimpleNamespace(all=lambda: fake_rows_by_cat.get(cat, [])[:lim])

    class _FakeDB:
        def __init__(self):
            self.closed = False

        @contextmanager
        def tx(self):
            assert not self.closed
            yield _FakeConn()

        def close(self):
            self.closed = True

    dbs: list[_FakeDB] = []

    def _open_fake(_dsn):
        d = _FakeDB()
        dbs.append(d)
        return d

    monkeypatch.setattr(cpe, "open_pg_database", _open_fake)

    class _FakeStreamClient:
        def __init__(self):
            self.responses = self

        def stream(self, **kwargs):
            assert dbs[-1].closed  # LLM call must happen strictly outside open DB tx/connection
            txt = kwargs["input"]
            assert "decision_brief" in txt and "item_names" in txt and "lot_scopes" in txt
            is_fp = ("空调维修保养服务项目" in txt) or ("电子期刊数据库采购项目" in txt)
            judgement = cpe.CategoryEvalJudgement(
                verdict="FP" if is_fp else "TP",
                suggested_category="other_service" if is_fp else "medical_equipment",
                rationale="测试判定",
            )

            class _Ctx:
                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def __iter__(self):
                    return iter((SimpleNamespace(type="response.completed"),))

                def get_final_response(self):
                    return SimpleNamespace(
                        output_parsed=judgement,
                        usage=SimpleNamespace(
                            input_tokens=10,
                            output_tokens=5,
                            output_tokens_details=SimpleNamespace(reasoning_tokens=2),
                        ),
                    )

            return _Ctx()

    rep = cpe.run_category_precision_eval(
        dom_dsn="postgresql://readonly@127.0.0.1:5432/dom",
        llm_env_file=env_file,
        categories=("medical_equipment", "it_software"),
        per_category=6,
        audit_per_category=3,
        seed=20261214,
        packs_dir=tmp_path / "no-packs",
        workers=2,
        client_factory=_FakeStreamClient,
    )
    assert rep["overall"]["sampled"] == 12
    assert rep["overall"]["tp"] == 9
    assert rep["overall"]["fp"] == 3
    assert rep["overall"]["errors"] == 0
    assert rep["overall"]["precision"] == 0.75
    assert rep["usage"] == {"input_tokens": 120, "output_tokens": 60, "reasoning_tokens": 24}
    assert len(rep["categories"]["medical_equipment"]["audit_subset"]) == 3
    assert len(rep["categories"]["medical_equipment"]["fp_samples"]) == 2
    assert len(rep["categories"]["it_software"]["fp_samples"]) == 1

    # Audit subset selection must be deterministic for the same seed
    rep2 = cpe.run_category_precision_eval(
        dom_dsn="postgresql://readonly@127.0.0.1:5432/dom",
        llm_env_file=env_file,
        categories=("medical_equipment", "it_software"),
        per_category=6,
        audit_per_category=3,
        seed=20261214,
        packs_dir=tmp_path / "no-packs",
        workers=2,
        client_factory=_FakeStreamClient,
    )
    assert [x["fact_id"] for x in rep["categories"]["medical_equipment"]["audit_subset"]] == [
        x["fact_id"] for x in rep2["categories"]["medical_equipment"]["audit_subset"]
    ]


def test_sample_notices_real_pg_schema():
    """Real PG: verify sample_notices_for_categories matches migrated dom_proc_notices_current schema."""
    import os
    import random
    import time
    from urllib.parse import urlsplit, urlunsplit
    import psycopg
    from miaoqia import domain_intelligence
    from miaoqia.kernel import db, ids

    admin = os.environ.get("MIAOQIA_TEST_PG")
    if not admin:
        pytest.skip("未设置 MIAOQIA_TEST_PG")
    name = f"cpe{int(time.time()) % 100000}_{random.randint(0, 99999):05d}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE ROLE {name}_owner LOGIN PASSWORD 'pw'")
        c.execute(f"CREATE DATABASE {name} OWNER {name}_owner")
    u = urlsplit(admin)
    dom_dsn = urlunsplit((u.scheme, f"{name}_owner:pw@{u.hostname}:{u.port or 5432}", f"/{name}", u.query, ""))
    ntc_id = ids.new("ntc")
    snp_id = ids.new("snp")
    exr_id = ids.new("exr")
    try:
        db.migrate(dom_dsn, domain_intelligence.MIGRATIONS)
        dom_db = db.Database(dom_dsn)
        try:
            with psycopg.connect(dom_dsn) as c:
                c.execute(
                    "INSERT INTO dom_facts(id, info_domain, object_type, source_id, source_key, ordinal, current_version) "
                    "VALUES (%s, 'INF-PROC', 'tendering.notice', 'src-real', 'k-real', 0, 2)",
                    (ntc_id,),
                )
                c.execute(
                    "INSERT INTO dom_fact_versions(fact_id, version, content, value_hash, schema_version, snapshot_ref, revision_ref, changed_fields, rights_tags, observed_at, recorded_at) "
                    "VALUES (%s, 2, %s::jsonb, %s, '1.3.0', %s, %s, '[\"/title\"]'::jsonb, '[\"public:src-real\"]'::jsonb, now(), now())",
                    (
                        ntc_id,
                        '{"decision_brief":{"value":"实时监控系统建设集成"},'
                        '"lots":[{"scope":{"value":"安装调试视频监控及门禁系统"},'
                        '"items":[{"name":{"value":"高清监控摄像机"}}]}]}',
                        "sha256:" + "a" * 64,
                        snp_id,
                        exr_id,
                    ),
                )
                c.execute(
                    "INSERT INTO dom_proc_notices_current("
                    "fact_id, current_version, source_id, notice_type, procurement_category, title, "
                    "buyer_name, categories, published_at, observed_at, recorded_at, first_observed_at, published_at_source, published_at_estimated"
                    ") VALUES (%s, 2, 'src-real', 'tender', 'services', '某园区智能化项目', '某单位', ARRAY['security_weak_current'], now(), now(), now(), now(), 'notice_body', false)",
                    (ntc_id,),
                )
                c.commit()
            sampled = cpe.sample_notices_for_categories(
                dom_db,
                categories=("security_weak_current", "it_software"),
                per_category=5,
                seed=20261214,
            )
            assert sampled["it_software"] == []
            assert len(sampled["security_weak_current"]) == 1
            got = sampled["security_weak_current"][0]
            assert got.decision_brief == "实时监控系统建设集成"
            assert got.item_names == ("高清监控摄像机",)
            assert got.lot_scopes == ("安装调试视频监控及门禁系统",)
        finally:
            dom_db.close()
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            c.execute(f"DROP ROLE IF EXISTS {name}_owner")

