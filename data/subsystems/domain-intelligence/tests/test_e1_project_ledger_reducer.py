"""Stage E1 unit tests: typed project codes, ProjectLedgerReducer, adapter, and GBP-01..07 parity."""
from __future__ import annotations

from decimal import Decimal

from miaoqia.domain_intelligence.domain.notice_projection import (
    collapsed_project_notice_count,
    extract_notice_current,
    extract_search_metadata_fields,
)
from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
    PROJECTION_RULE_VER,
    ProjectLedgerReducer,
    apply_reduced_project_to_award_lines,
    canonical_db_lot_key,
    extract_ordinals_from_text,
    notice_fact_to_ledger_record,
    parse_lot_ref,
)
from miaoqia.domain_intelligence.domain.typed_project_codes import (
    CodeClass,
    bridge_by_investment_approval_code,
    classify_code,
    compute_lcp_lcs_residuals,
    partition_cluster_by_typed_codes,
)
from miaoqia.sdk.canon.amount_policy import is_specialty_subpackage_title
from miaoqia.sdk.canon.taxonomy import is_epc_material_goods_title
from test_facts import plane  # noqa: F401


def test_typed_code_4_classes_and_pass8_refinements():
    # 1. Four-class taxonomy
    assert classify_code("2611-440100-04-01-123456").code_class == CodeClass.INVESTMENT_APPROVAL_CODE
    assert classify_code("发改投资〔2026〕123号").code_class == CodeClass.INVESTMENT_APPROVAL_CODE
    assert classify_code("QJCSZ20261209012").code_class == CodeClass.BATCH_OR_SERIAL_CODE
    assert classify_code("HT-2026-0091", is_contract_field=True).code_class == CodeClass.CONTRACT_FILING_CODE
    st = classify_code("2026BFFGZ51515-1")
    assert st.code_class == CodeClass.STATUTORY_TENDER_CODE
    assert st.stem == "2026BFFGZ51515"
    assert st.lot_suffix == "1"

    # 2. P7_06 subproject cue backup (项目一 vs 项目二 on shared 3标段)
    res_p7 = compute_lcp_lcs_residuals({
        "a": "某高速公路机电工程项目一3标段",
        "b": "某高速公路机电工程项目二3标段",
    })
    assert res_p7 == {"a": "项目一", "b": "项目二"}

    # 3. Distinct statutory stems stay split (诸暨)
    zhuji = [
        {"fid": "z1", "nt": "tender", "t": "诸暨市人民医院医疗设备采购项目招标公告", "pc": "ZFCG-ZJ-2026-1001", "bn": "诸暨市人民医院", "pub": "2026-11-01T00:00:00Z", "ck": {}},
        {"fid": "z2", "nt": "tender", "t": "诸暨市人民医院医疗设备采购项目招标公告", "pc": "ZFCG-ZJ-2026-2002", "bn": "诸暨市人民医院", "pub": "2026-11-02T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(zhuji)) == 2

    # 4. P5_37 GGZY 20-char project stem <-> 23-char section stem union (same buyer, <=30d, dice>=0.92)
    ggzy_pair = [
        {"fid": "g1", "nt": "tender", "t": "某城市排水管网更新改造工程施工招标公告", "pc": "E3301000001002026001", "bn": "杭州市城建中心", "pub": "2026-11-01T00:00:00Z", "ck": {}},
        {"fid": "g2", "nt": "award", "t": "某城市排水管网更新改造工程施工中标公告", "pc": "E3301000001002026001001", "bn": "杭州市城建中心", "pub": "2026-11-10T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(ggzy_pair)) == 1

    # 5. BATCH_OR_SERIAL_CODE pileup splits unrelated subjects (青海发投碱业 shape)
    qinghai = [
        {"fid": "q1", "nt": "tender", "t": "青海发投碱业锅炉脱硝催化剂采购公告", "pc": "QJCSZ20261209012", "bn": "青海发投碱业有限公司", "pub": "2026-12-09T00:00:00Z", "ck": {}},
        {"fid": "q2", "nt": "tender", "t": "青海发投碱业食堂食材配送服务采购公告", "pc": "QJCSZ20261209012", "bn": "青海发投碱业有限公司", "pub": "2026-12-09T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(qinghai)) == 2

    # 6. #32 amendment sharing exact batch code attaches to its tender
    qinghai_amd = [
        {"fid": "q1", "nt": "tender", "t": "青海发投碱业锅炉脱硝催化剂采购公告", "pc": "QJCSZ20261209012", "bn": "青海发投碱业有限公司", "pub": "2026-12-09T00:00:00Z", "ck": {}},
        {"fid": "q1a", "nt": "amendment", "t": "青海发投碱业更正公告", "pc": "QJCSZ20261209012", "bn": "青海发投碱业有限公司", "pub": "2026-12-10T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(qinghai_amd)) == 1

    # 7. #36 rebid suffix pair merges
    rebid_pair = [
        {"fid": "r1", "nt": "failure", "t": "某县信息化平台采购流标公告", "pc": "SDGP370100000202602000111", "bn": "某县大数据局", "pub": "2026-11-01T00:00:00Z", "ck": {}},
        {"fid": "r2", "nt": "tender", "t": "某县信息化平台采购（二次）招标公告", "pc": "SDGP370100000202602000111-1", "bn": "某县大数据局", "pub": "2026-11-05T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(rebid_pair)) == 1

    # 8. Unkeyed dice>=0.92 stays strict (dissimilar unkeyed notice does not attach)
    strict_dice = [
        {"fid": "s1", "nt": "tender", "t": "甲医院CT机及配套工作站采购项目招标公告", "pc": "ZFCG-2026-AAA111", "bn": "甲医院", "pub": "2026-11-01T00:00:00Z", "ck": {}},
        {"fid": "s2", "nt": "tender", "t": "甲医院超声内镜系统采购项目招标公告", "pc": "ZFCG-2026-BBB222", "bn": "甲医院", "pub": "2026-11-02T00:00:00Z", "ck": {}},
        {"fid": "u1", "nt": "contract", "t": "甲医院核磁共振维保服务合同公告", "pc": None, "bn": "甲医院", "pub": "2026-11-05T00:00:00Z", "ck": {}},
    ]
    assert len(partition_cluster_by_typed_codes(strict_dice)) == 3

    # 9. Mode 2 approval-code bridge merges sibling lots sharing NDRC approval code (<= 5.0x scale)
    clusters = {
        "pcl_a": [{"fid": "m1", "nt": "tender", "t": "广州国际商业港基础设施建设工程1标段招标公告", "pc": "JG2026-0001", "ac": "2611-440100-04-01-999999", "reg": "440100", "bn": "广州城投", "b": "100000000", "lots": [{"k": "1", "n": "1标段"}]}],
        "pcl_b": [{"fid": "m2", "nt": "tender", "t": "广州国际商业港基础设施建设工程2标段招标公告", "pc": "JG2026-0002", "ac": "2611-440100-04-01-999999", "reg": "440100", "bn": "广州城投", "b": "155000000", "lots": [{"k": "2", "n": "2标段"}]}],
    }
    merged, merges = bridge_by_investment_approval_code(
        clusters,
        extract_ordinals_fn=extract_ordinals_from_text,
        parse_lot_ref_fn=parse_lot_ref,
    )
    assert len(merges) == 1
    assert len(merged) == 1


def test_reducer_award_contract_dedup_partial_fail_and_adapter_invariants():
    red = ProjectLedgerReducer()

    # 1. Cross-lot award + contract mutual exclusion (莱州 / 沭阳 shape: contract supersedes award, NO 2x!)
    f_aw = {
        "fid": "ntc_aw", "sid": "s1", "nt": "award", "t": "莱州市某道路工程施工标中标公告",
        "pub": "2026-11-01T00:00:00Z",
        "lots": [{"k": "施工标", "n": "施工标", "aw": "28450000", "br": [{"b": {"n": "山东路桥有限公司"}, "p": "28450000", "iw": True, "st": "award"}]}],
    }
    f_ct = {
        "fid": "ntc_ct", "sid": "s1", "nt": "contract", "t": "莱州市某道路工程合同公告",
        "pub": "2026-11-10T00:00:00Z",
        "ctr": {"amt": "28450000", "sup": {"n": "山东路桥有限公司"}},
        "lots": [{"k": "1", "n": "整包"}],
    }
    r1 = red.reduce("pcl_lz", [f_aw, f_ct])
    assert r1.stage == "contracted"
    assert r1.award_amount_cny == Decimal("28450000.00")
    assert len(r1.active_winner_lines) == 1
    assert r1.active_winner_lines[0]["stage"] == "contract"

    # 2. Umbrella {1,2,3} suppressed by atomic {1},{2},{3} (NO 2x!)
    f_t_all = {
        "fid": "ntc_t1", "sid": "s1", "nt": "tender", "t": "平鲁区某工程采购包1、2、3招标公告",
        "pub": "2026-10-01T00:00:00Z",
        "b": "334720000",
        "lots": [{"k": "采购包1、2、3", "n": "总包", "b": "334720000"}],
    }
    f_t_split = {
        "fid": "ntc_t2", "sid": "s1", "nt": "tender", "t": "平鲁区某工程分包招标公告",
        "pub": "2026-10-02T00:00:00Z",
        "lots": [
            {"k": "1", "n": "包1", "b": "100000000"},
            {"k": "2", "n": "包2", "b": "120000000"},
            {"k": "3", "n": "包3", "b": "114720000"},
        ],
    }
    r2 = red.reduce("pcl_pl", [f_t_all, f_t_split])
    assert r2.budget_cny == Decimal("334720000.00")

    # 3. Partial lot failure does not poison awarded sibling lots (丰台区 L1 failed + L2/L3 awarded)
    r3 = red.reduce("pcl_ft", [
        {"fid": "f1", "sid": "s1", "nt": "failure", "t": "丰台区某项目第1包流标公告", "pub": "2026-11-05T00:00:00Z", "lots": [{"k": "1", "end": "failed_bid"}]},
        {"fid": "a2", "sid": "s1", "nt": "award", "t": "丰台区某项目第2包中标公告", "pub": "2026-11-06T00:00:00Z", "lots": [{"k": "2", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
        {"fid": "a3", "sid": "s1", "nt": "award", "t": "丰台区某项目第3包中标公告", "pub": "2026-11-06T00:00:00Z", "lots": [{"k": "3", "aw": "800000", "br": [{"b": {"n": "公司乙"}, "p": "800000", "iw": True, "st": "award"}]}]},
    ])
    assert r3.stage == "awarded"
    assert r3.award_amount_cny == Decimal("1300000.00")
    assert r3.lot_statuses["L1"] == "failed"
    assert r3.lot_statuses["L2"] == "awarded"
    assert r3.lot_statuses["L3"] == "awarded"

    # 4. canonical_db_lot_key NEVER emits '::w:'
    assert "::w:" not in canonical_db_lot_key("L1:D:w:foo")
    assert canonical_db_lot_key("L1") == "1"
    assert canonical_db_lot_key("L1+L2") == "1+2"
    assert canonical_db_lot_key("L1:D:南侧") == "1::南侧"

    # 5. apply_reduced_project_to_award_lines stamps projection_rule_ver & prevents LAW-01/03/04/07
    raw_lines = [
        {"line_id": "awl_1", "fact_id": "ntc_aw", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1::w:legacy", "winner_name": "山东路桥有限公司", "pro_rata_amount_cny": Decimal("28450000"), "effective_amount_cny": Decimal("28450000"), "full_lot_award_cny": Decimal("28450000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_2", "fact_id": "ntc_ct", "source_id": "s1", "notice_type": "contract", "stage": "contract", "lot_key_norm": "1", "winner_name": "山东路桥有限公司", "pro_rata_amount_cny": Decimal("28450000"), "effective_amount_cny": Decimal("28450000"), "full_lot_award_cny": Decimal("28450000"), "is_content_dup": False, "published_at": "2026-11-10T00:00:00Z"},
    ]
    out = apply_reduced_project_to_award_lines(r1, raw_lines)
    by_id = {x["line_id"]: x for x in out}
    assert by_id["awl_2"]["is_project_active"] is True
    assert by_id["awl_1"]["is_project_active"] is False
    assert all("::w:" not in x["lot_key_norm"] for x in out)
    assert all(x["projection_rule_ver"] == PROJECTION_RULE_VER for x in out)

    # 6. Un-extracted award notice resolves to awarded (江西技师 shape)
    r_jx = red.reduce("pcl_jx", [
        {"fid": "jx_t", "sid": "s1", "nt": "tender", "t": "江西技师学院实训楼工程招标公告", "pub": "2026-10-01T00:00:00Z", "b": "603290000"},
        {"fid": "jx_a", "sid": "s1", "nt": "award", "t": "江西技师学院实训楼工程中标结果公告", "pub": "2026-10-20T00:00:00Z"},
    ])
    assert r_jx.stage == "awarded"


def test_gbp01_to_gbp07_parity_fixes():
    # GBP-01: collapsed_project_notice_count separates conflicting award notices even when cluster_id set
    m1 = {"id": "n1", "notice_type": "award", "title": {"value": "某医院设备采购中标公告"}, "cluster_id": "pcl_1", "is_content_dup": True, "winner_names": ["公司A"], "award_amount_cny": 100000}
    m2 = {"id": "n2", "notice_type": "award", "title": {"value": "某医院设备采购中标公告"}, "cluster_id": "pcl_2", "is_content_dup": False, "winner_names": ["公司B"], "award_amount_cny": 200000}
    assert collapsed_project_notice_count([m1, m2]) == 2

    # GBP-02: two-pass sme_reserved (conditions.sme_policy False locks out requirement True)
    f_sme = {
        "id": "ntc_sme", "version": 1, "notice_type": "tender",
        "title": {"value": "某设备采购招标公告"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{
            "lot_key": "1",
            "conditions": {"sme_policy": {"value": "本项目不专门面向中小企业预留采购份额"}},
            "requirements": [{"text": {"value": "专门面向中小企业"}}],
        }],
    }
    assert extract_search_metadata_fields(f_sme, source_id="zhejiang-ggzy").get("sme_reserved") is False

    # GBP-04: evaluation_methods includes semantic_tags even when explicit lot.evaluation_method='other'
    f_eval = {
        "id": "ntc_eval", "version": 1, "notice_type": "tender",
        "title": {"value": "某软件开发采购招标公告"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        "semantic_tags": [{"tag": "综合评分法"}, {"tag": "最低评标价法"}],
        "lots": [{"lot_key": "1", "evaluation_method": "other"}],
    }
    em = extract_search_metadata_fields(f_eval, source_id="zhejiang-ggzy")["evaluation_methods"]
    assert em[0] == "other" and "comprehensive_scoring" in em and "lowest_price" in em

    # GBP-05: unbounded raw_item_names brand scan catches item past 32-item truncation (e.g. #33 '迈瑞')
    items = [{"name": {"value": f"常规医用耗材第{i}项"}} for i in range(35)]
    items.append({"name": {"value": "迈瑞监护仪"}})
    f_br = {
        "id": "ntc_br", "version": 1, "notice_type": "tender",
        "title": {"value": "某医院医疗设备采购招标公告"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{"lot_key": "1", "items": items}],
    }
    meta_br = extract_search_metadata_fields(f_br, source_id="zhejiang-ggzy")
    assert len(meta_br.get("item_names") or ()) == 32
    assert "迈瑞监护仪" not in (meta_br.get("item_names") or ())
    assert "迈瑞" in (meta_br.get("brands") or ())

    # GBP-06: e_mall method promoted before derive_trading_system + extract_notice_current categories parity
    f_emall = {
        "id": "ntc_em", "version": 1, "notice_type": "award",
        "title": {"value": "某学院电子卖场反拍结果公告"},
        "observed_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{"lot_key": "1", "items": [{"name": {"value": "彩色激光打印机"}}]}],
    }
    sm_em = extract_search_metadata_fields(f_emall, source_id="zhejiang-ggzy")
    cur_em = extract_notice_current(f_emall, source_id="zhejiang-ggzy")
    assert sm_em.get("method") == "e_mall"
    assert cur_em.get("method") == "e_mall"
    assert cur_em.get("categories") == sm_em.get("categories")
    assert cur_em.get("trading_system") == sm_em.get("trading_system")

    # GBP-06: IsEPCMaterialGoodsTitle paren guard rejects work-word tail
    assert is_epc_material_goods_title("某工程材料(含安装施工)招标公告") is False

    # GBP-07: whole-project EPC exempted from _SPECIALTY_SUBPACKAGE_RE unless explicit 分包
    assert is_specialty_subpackage_title("某医院智能化工程EPC总承包招标公告") is False
    assert is_specialty_subpackage_title("某医院智能化工程专业分包招标公告") is True


def test_recompute_cluster_award_lines_fetches_jsonb_once_per_fact_real_pg(plane):
    """Regression test: 60 award-line rows on 1 fact must recompute cleanly without N×JSONB join amplification."""
    import copy
    import dataclasses
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application.award_lines import recompute_cluster_award_lines
    from miaoqia.kernel import ids, reqctx
    from test_projects import _materialize, _revisions

    _, dom_db, _, _, _ = plane
    _tender, award = _revisions(plane)
    f = copy.deepcopy(award.facts[0])
    f["notice_type"] = "candidate"
    prov = f["title"]["prov"]
    lot0 = f["lots"][0]
    lot0["bid_results"] = [
        {
            "id": ids.new("bdr"),
            "bidder": {"name_raw": f"候选供应商第{i}有限公司", "prov": prov},
            "rank": i + 1,
            "stage": "candidate",
            "is_winner": False,
        }
        for i in range(60)
    ]
    cand_rev = dataclasses.replace(award, facts=(f,))
    aw_id = _materialize(plane, cand_rev)[0]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        cid = conn.execute(
            text("SELECT cluster_id FROM dom_award_lines WHERE fact_id = :fid LIMIT 1"),
            {"fid": aw_id},
        ).scalar_one()
        row_cnt = conn.execute(
            text("SELECT count(*) FROM dom_award_lines WHERE cluster_id = :cid"),
            {"cid": cid},
        ).scalar_one()
        assert row_cnt == 60
        conn.execute(
            text("UPDATE dom_award_lines SET projection_rule_ver = NULL WHERE cluster_id = :cid"),
            {"cid": cid},
        )
        n_chg = recompute_cluster_award_lines(conn, str(cid), excluded_sources=frozenset())
        assert n_chg == 60
        vers = conn.execute(
            text("SELECT DISTINCT projection_rule_ver FROM dom_award_lines WHERE cluster_id = :cid"),
            {"cid": cid},
        ).scalars().all()
        assert vers == [PROJECTION_RULE_VER]
