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


def test_law01_law02_law04_law08_and_canonical_key_guards():
    from miaoqia.domain_intelligence.domain.clustering import build_canonical_key_record
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import _default_org_key

    # LAW-02: _default_org_key strips 非联合体 / (成员方...) annotations
    assert _default_org_key("广西宏煜建筑工程有限公司非联合体") == _default_org_key("广西宏煜建筑工程有限公司")
    assert _default_org_key("中国建筑科学研究院有限公司(成员方:中化地质江苏岩土工程有限公司)") == _default_org_key("中国建筑科学研究院有限公司")
    assert _default_org_key("上海市建筑装饰工程集团有限公司成员方：徐州市工业设备安装有限责任公司") == _default_org_key("上海市建筑装饰工程集团有限公司")

    # LAW-02: Phase C2b does not split identical-amount awards with prefix-overlapping winner names
    red = ProjectLedgerReducer()
    r_c2b = red.reduce("pcl_c2b", [
        {"fid": "a1", "sid": "s1", "nt": "award", "t": "某施工项目结果公告", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "10000000", "br": [{"b": {"n": "某建设集团股份有限公司非联合体"}, "p": "10000000", "iw": True, "st": "award"}]}]},
        {"fid": "a2", "sid": "s2", "nt": "award", "t": "某施工项目结果公告", "pub": "2026-11-02T00:00:00Z",
         "lots": [{"k": "1", "aw": "10000000", "br": [{"b": {"n": "某建设集团股份有限公司"}, "p": "10000000", "iw": True, "st": "award"}]}]},
    ])
    assert r_c2b.award_amount_cny == Decimal("10000000.00")

    # LAW-01: partial contract suppresses same winner_org_id award row while keeping co-winner award active
    r_l1 = red.reduce("pcl_l1", [
        {"fid": "aw", "sid": "s1", "nt": "award", "t": "测绘项目结果", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "300000", "br": [
             {"b": {"n": "公司甲"}, "p": "150000", "iw": True, "st": "award"},
             {"b": {"n": "公司乙"}, "p": "150000", "iw": True, "st": "award"},
         ]}]},
        {"fid": "ct", "sid": "s1", "nt": "contract", "t": "测绘项目合同", "pub": "2026-11-10T00:00:00Z",
         "ctr": {"amt": "150000", "sup": {"n": "公司甲"}}},
    ])
    raw_l1 = [
        {"line_id": "awl_1", "fact_id": "aw", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_A", "winner_name": "公司甲", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("300000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_2", "fact_id": "aw", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_B", "winner_name": "公司乙", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("300000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_3", "fact_id": "ct", "source_id": "s1", "notice_type": "contract", "stage": "contract", "lot_key_norm": "1", "winner_org_id": "org_A", "winner_name": "公司甲", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("150000"), "is_content_dup": False, "published_at": "2026-11-10T00:00:00Z"},
    ]
    out_l1 = {x["line_id"]: x for x in apply_reduced_project_to_award_lines(r_l1, raw_l1)}
    assert out_l1["awl_1"]["is_project_active"] is False
    assert out_l1["awl_2"]["is_project_active"] is True
    assert out_l1["awl_3"]["is_project_active"] is True
    # Also verify LAW-01 post-activation guard when both award & contract lines enter active_winner_lines
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import ReducedProject
    rp_both = ReducedProject(
        cluster_id="pcl_l1_s",
        member_fids=["aw", "ct"],
        atomic_basis=["L1"],
        stage="contracted",
        budget_cny=None,
        max_price_cny=None,
        award_amount_cny=Decimal("300000.00"),
        lot_statuses={"L1": "contracted"},
        active_winner_lines=[
            {"fid": "aw", "lk": "L1", "stage": "award", "wk": "name:公司甲别名", "wn": "公司甲别名", "uscc": None, "lead": True, "csz": 1, "fl": "300000.00", "pr": "150000.00", "am": "equal_split"},
            {"fid": "aw", "lk": "L1", "stage": "award", "wk": "name:公司乙", "wn": "公司乙", "uscc": None, "lead": True, "csz": 1, "fl": "300000.00", "pr": "150000.00", "am": "equal_split"},
            {"fid": "ct", "lk": "L1", "stage": "contract", "wk": "name:公司甲", "wn": "公司甲", "uscc": None, "lead": True, "csz": 1, "fl": "150000.00", "pr": "150000.00", "am": "lot_total"},
        ],
        budget_cover=[],
        max_price_cover=[],
        award_cover=[],
    )
    raw_l1_split = [
        {"line_id": "awl_1", "fact_id": "aw", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_A", "winner_name": "公司甲别名", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("300000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_2", "fact_id": "aw", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_B", "winner_name": "公司乙", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("300000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_3", "fact_id": "ct", "source_id": "s1", "notice_type": "contract", "stage": "contract", "lot_key_norm": "1", "winner_org_id": "org_A", "winner_name": "公司甲", "pro_rata_amount_cny": Decimal("150000"), "effective_amount_cny": Decimal("150000"), "full_lot_award_cny": Decimal("150000"), "is_content_dup": False, "published_at": "2026-11-10T00:00:00Z"},
    ]
    out_l1_s = {x["line_id"]: x for x in apply_reduced_project_to_award_lines(rp_both, raw_l1_split)}
    assert out_l1_s["awl_1"]["is_project_active"] is False
    assert out_l1_s["awl_1"]["superseded_by_line_id"] == "awl_3"
    assert out_l1_s["awl_2"]["is_project_active"] is True
    assert out_l1_s["awl_3"]["is_project_active"] is True

    # LAW-04: resolved winner_org_id dedup prevents duplicate active winner lines on same (fact_id, lot_key_norm)
    r_l4 = red.reduce("pcl_l4", [
        {"fid": "aw4", "sid": "s1", "nt": "award", "t": "监测项目", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "200000", "br": [
             {"b": {"n": "广东旭诚科技有限公司"}, "p": "100000", "iw": True, "st": "award"},
             {"b": {"n": "广东旭诚科技有限公司(分部)"}, "p": "100000", "iw": True, "st": "award"},
         ]}]},
    ])
    raw_l4 = [
        {"line_id": "awl_4a", "fact_id": "aw4", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_X", "winner_name": "广东旭诚科技有限公司", "pro_rata_amount_cny": Decimal("100000"), "effective_amount_cny": Decimal("100000"), "full_lot_award_cny": Decimal("200000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_4b", "fact_id": "aw4", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_org_id": "org_X", "winner_name": "广东旭诚科技有限公司(分部)", "pro_rata_amount_cny": Decimal("100000"), "effective_amount_cny": Decimal("100000"), "full_lot_award_cny": Decimal("200000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
    ]
    out_l4 = apply_reduced_project_to_award_lines(r_l4, raw_l4)
    assert sum(1 for x in out_l4 if x["is_project_active"]) == 1

    # LAW-08: two budget_cover items resolving to the same activated lot_key_norm keep at most 1 is_budget_active
    r_l8 = red.reduce("pcl_l8", [
        {"fid": "t1", "sid": "s1", "nt": "tender", "t": "设备采购", "pub": "2026-11-01T00:00:00Z", "b": "1000000", "lots": [{"k": "1", "b": "1000000"}]},
        {"fid": "t2", "sid": "s1", "nt": "tender", "t": "设备采购", "pub": "2026-11-02T00:00:00Z", "b": "1200000", "lots": [{"k": "2", "b": "1200000"}]},
    ])
    raw_l8 = [
        {"line_id": "awl_8a", "fact_id": "t1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "lot_key_norm": "1", "budget_cny": Decimal("1000000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_8b", "fact_id": "t2", "source_id": "s1", "notice_type": "tender", "stage": "tender", "lot_key_norm": "1", "budget_cny": Decimal("1200000"), "is_content_dup": False, "published_at": "2026-11-02T00:00:00Z"},
    ]
    out_l8 = apply_reduced_project_to_award_lines(r_l8, raw_l8)
    b_lks = [x["lot_key_norm"] for x in out_l8 if x["is_budget_active"]]
    assert len(b_lks) == len(set(b_lks))

    # LAW-06: build_canonical_key_record rejects CodeClass.NONE junk prose strings as high-entropy codes
    ck_junk = build_canonical_key_record(
        {
            "id": "ntc_01MAJGFCR2VET00PZB2F5G3AX6",
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "广东省中山区域项目镀锌方通框架采购"},
            "project_code": {"value": "CRUCG-02W-2026-0297】广东省中山区域项目【镀锌方通】框架采购招标已于【2026】年【12】月【16】日进行公开"},
            "buyer": {"name_raw": "中铁某局"},
            "observed_at": "2026-12-01T00:00:00Z",
        },
        source_id="national-public-resources",
    )
    assert ck_junk["code_high_entropy"] is False


def test_split_multi_cluster_projects_real_pg(plane):
    """Real-PG test: split_multi_cluster_projects splits a pp_* spanning 2 pcl_* clusters into 1:1 projects."""
    from sqlalchemy import text
    from miaoqia.domain_intelligence.application.backfill import split_multi_cluster_projects
    from miaoqia.kernel import ids, reqctx
    from test_projects import _materialize, _revisions

    _, dom_db, _, svc, _ = plane
    evd_reader = svc.extractions
    tender, award = _revisions(plane)
    t_id = _materialize(plane, tender)[0]["id"]
    aw_id = _materialize(plane, award)[0]["id"]

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        shared_pid = ids.new("pp")
        c1, c2 = ids.new("pcl"), ids.new("pcl")
        # Create a real pp_* row by calling _write_project via existing cluster setup
        from miaoqia.domain_intelligence.application.projects import _write_project
        t_content = conn.execute(text("SELECT content FROM dom_fact_versions WHERE fact_id=:f AND version=1"), {"f": t_id}).scalar_one()
        aw_content = conn.execute(text("SELECT content FROM dom_fact_versions WHERE fact_id=:f AND version=1"), {"f": aw_id}).scalar_one()
        rev = evd_reader.revision(t_content["revision_ref"])
        written = _write_project(conn, rev, t_content, shared_pid, [t_content, aw_content], None, "official-qzygjy", f"test:{shared_pid}")
        assert written is not None
        conn.execute(text("UPDATE dom_proc_notices_current SET project_id=:p, project_stage=:s WHERE fact_id = ANY(:fids)"),
                     {"p": shared_pid, "s": written["stage"], "fids": [t_id, aw_id]})
        conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [t_id, aw_id]})
        for cid, fid in ((c1, t_id), (c2, aw_id)):
            conn.execute(
                text("INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) VALUES (:c, :ck, 'main', '33', false, 1, :f)"),
                {"c": cid, "ck": f"main|pcl:{cid}", "f": fid},
            )
            conn.execute(
                text("INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) VALUES (:c, :f, 'official-qzygjy', 1, 'seed', 1.0, false)"),
                {"c": cid, "f": fid},
            )

    with reqctx.use(reqctx.service("domain-intelligence")):
        res = split_multi_cluster_projects(dom_db, evd_reader, batch_size=50)
    assert res["error_count"] == 0
    assert res["split_projects"] == 1
    assert res["new_projects_created"] == 1

    with reqctx.use(reqctx.service("domain-intelligence")), dom_db.tx() as conn:
        pids = dict(conn.execute(text("SELECT fact_id, project_id FROM dom_proc_notices_current WHERE fact_id = ANY(:fids)"), {"fids": [t_id, aw_id]}).all())
        assert pids[t_id] != pids[aw_id]
        assert all(p and p.startswith("pp_") for p in pids.values())


def test_law07_superset_failure_law08_budget_cell_lot_and_law06_classify():
    from miaoqia.domain_intelligence.domain.typed_project_codes import clean_code_raw

    # LAW-07: multi-lot failure {1,2,3} supersedes earlier award on {1}
    red = ProjectLedgerReducer()
    r_sup = red.reduce("pcl_l7", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "运维项目第1包中标", "pub": "2026-12-05T00:00:00Z",
         "lots": [{"k": "1", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
        {"fid": "fl123", "sid": "s1", "nt": "failure", "t": "运维项目标段1、标段2、标段3流标公告", "pub": "2026-12-07T00:00:00Z",
         "lots": [{"k": "标段1、标段2、标段3", "end": "failed_bid"}]},
    ])
    assert r_sup.stage == "failed"
    assert r_sup.lot_statuses["L1"] == "failed"

    # LAW-08: cell_lot_keys propagation does not overwrite an is_budget_active row onto a colliding lot_key_norm
    r_b = red.reduce("pcl_l8b", [
        {"fid": "t1", "sid": "s1", "nt": "tender", "t": "标包1招标", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "b": "100000"}, {"k": "2", "b": "200000"}]},
    ])
    raw_b = [
        {"line_id": "awl_b1", "fact_id": "t1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "lot_key_norm": "1", "budget_cny": Decimal("100000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_b2", "fact_id": "t1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "lot_key_norm": "2", "budget_cny": Decimal("200000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
    ]
    out_b = apply_reduced_project_to_award_lines(r_b, raw_b)
    active_b_lks = [x["lot_key_norm"] for x in out_b if x["is_budget_active"]]
    assert len(active_b_lks) == len(set(active_b_lks))

    # LAW-06: clean_code_raw & classify_code hygiene
    assert clean_code_raw("项目编号：JSZB-2026-20542、") == "JSZB-2026-20542"
    assert clean_code_raw("标段编号:NMCGXM20261027000800100111") == "NMCGXM20261027000800100111"
    assert classify_code("2411451000001408452", notice_type="contract").code_class == CodeClass.CONTRACT_FILING_CODE
    assert classify_code("2305-440306-04-01-489603006001").code_class == CodeClass.INVESTMENT_APPROVAL_CODE
    assert classify_code("DK20210087裕新路科研中心项目").code_class == CodeClass.NONE
    assert classify_code("CGZB-20261022-HBTT-H0339-02C").stem == "CGZB-20261022-HBTT-H0339"

    # LAW-06: platform wrapper XOR & pair-level partitioning
    from miaoqia.domain_intelligence.domain.typed_project_codes import (
        is_platform_wrapper_code,
        partition_cluster_by_typed_codes,
    )
    assert is_platform_wrapper_code("440300202600099881") is True
    assert is_platform_wrapper_code("310120000261201100001-XM001") is True
    assert is_platform_wrapper_code("HB2026010100000001") is True
    assert is_platform_wrapper_code("SZDL2026001234") is False
    assert is_platform_wrapper_code("ZCY2026-SH-99887766") is False
    assert is_platform_wrapper_code("CGRW-2026-002893") is False
    assert is_platform_wrapper_code("T0WZ-2026-001") is False

    # Same-source same-stage distinct agency codes split
    p_agency = partition_cluster_by_typed_codes([
        {"fid": "n1", "sid": "s1", "nt": "tender", "pc": "CGRW-2026-002893", "bn": "某医院", "t": "设备采购项目招标公告", "pub": "2026-12-01T00:00:00Z"},
        {"fid": "n2", "sid": "s1", "nt": "tender", "pc": "CGRW-2026-005637", "bn": "某医院", "t": "设备采购项目招标公告", "pub": "2026-12-02T00:00:00Z"},
    ])
    assert len(p_agency) == 2

    # Same-source same-stage distinct numeric wrappers split
    p_nums = partition_cluster_by_typed_codes([
        {"fid": "n1", "sid": "s1", "nt": "tender", "pc": "1101050000000032756", "bn": "某单位", "t": "物业服务项目招标公告", "pub": "2026-12-01T00:00:00Z"},
        {"fid": "n2", "sid": "s1", "nt": "tender", "pc": "1101050000000032758", "bn": "某单位", "t": "物业服务项目招标公告", "pub": "2026-12-02T00:00:00Z"},
    ])
    assert len(p_nums) == 2

    # Wrapper + agency mirror stays in 1 component
    p_wrap = partition_cluster_by_typed_codes([
        {"fid": "n1", "sid": "shanghai-government-procurement", "nt": "tender", "pc": "310120000261201100001-XM001", "bn": "上海市公安局奉贤分局(本部)", "t": "上海市公安局移动办案应用奉贤分局配套建设项目竞争性磋商公告", "pub": "2026-12-08T08:00:00Z"},
        {"fid": "n2", "sid": "shanghai-government-procurement", "nt": "tender", "pc": "ZCY2026-SH-99887766", "bn": "上海市公安局奉贤分局(本部)", "t": "上海市公安局移动办案应用奉贤分局配套建设项目竞争性磋商公告", "pub": "2026-12-09T08:00:00Z"},
    ])
    assert len(p_wrap) == 1

    # Wrapper + agency missing buyer on one notice still strips shared buyer prefix (furniture vs smart equipment split)
    p_missing_buyer = partition_cluster_by_typed_codes([
        {"fid": "n1", "sid": "national-public-resources", "nt": "award", "pc": "HB2026093602230007", "bn": "石家庄铁路职业技术学院", "t": "石家庄铁路职业技术学院图书馆家具采购项目", "pub": "2026-12-01T00:00:00Z"},
        {"fid": "n2", "sid": "hebei-ccgp", "nt": "amendment", "pc": "HBCT-260303-006", "bn": "", "t": "石家庄铁路职业技术学院图书馆智能设备采购项目", "pub": "2026-12-02T00:00:00Z"},
    ])
    assert len(p_missing_buyer) == 2


def test_stage_e21_law08_envelope_and_orphan_fallbacks():
    red = ProjectLedgerReducer()

    # LAW-08 (pcl_01MANN1CPJ8HWB40J6T850FSBR): two tender notices covering 1+2+3+4 and 5+6+7+8
    # must NEVER emit overlapping is_budget_active atoms (no 1+2+3+4 + lot_exact 1).
    r_env = red.reduce("pcl_e21_env", [
        {"fid": "t1", "sid": "hebei-ccgp", "nt": "tender", "t": "试剂耗材项目（一标段、二标段、三标段、四标段）招标公告", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "b": "4154500"}]},
        {"fid": "t2", "sid": "hebei-ccgp", "nt": "tender", "t": "试剂耗材项目（五标段、六标段、七标段、八标段）招标公告", "pub": "2026-11-01T01:00:00Z",
         "lots": [{"k": "1", "b": "3355600"}]},
    ])
    raw_env = [
        {"line_id": "awl_e1", "fact_id": "t1", "source_id": "hebei-ccgp", "notice_type": "tender", "stage": "tender", "lot_key_norm": "1", "budget_cny": Decimal("4154500"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_e2", "fact_id": "t2", "source_id": "hebei-ccgp", "notice_type": "tender", "stage": "tender", "lot_key_norm": "1", "budget_cny": Decimal("3355600"), "is_content_dup": False, "published_at": "2026-11-01T01:00:00Z"},
    ]
    out_env = apply_reduced_project_to_award_lines(r_env, raw_env)
    b_active = [x for x in out_env if x["is_budget_active"]]
    seen_atoms: set[str] = set()
    for row in b_active:
        atoms = set(str(row["lot_key_norm"]).split("+"))
        assert atoms.isdisjoint(seen_atoms), f"Overlapping budget atoms: {b_active}"
        seen_atoms.update(atoms)

    # INV-07: winnerless/unpriced awarded and shortlisted clusters retain 1 is_project_active row per lot
    # AND clear non-award effective_amount_cny when pro_rata_amount_cny is None (LAW-09 parity).
    r_aw_empty = red.reduce("pcl_e21_aw_empty", [
        {"fid": "aw1", "sid": "national-public-resources", "nt": "award", "t": "（二期）施工评标结果公示", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "1"}]},
    ])
    raw_aw_empty = [
        {"line_id": "awl_a1", "fact_id": "aw1", "source_id": "national-public-resources", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "effective_amount_cny": Decimal("1266964000"), "pro_rata_amount_cny": None, "is_content_dup": False, "published_at": "2026-12-01T00:00:00Z"},
    ]
    out_aw_empty = apply_reduced_project_to_award_lines(r_aw_empty, raw_aw_empty)
    assert sum(1 for x in out_aw_empty if x["is_project_active"]) == 1
    assert out_aw_empty[0]["effective_amount_cny"] is None

    # INV-07: amended cluster whose only rows are candidate lines still retains active row.
    r_am = red.reduce("pcl_e21_am_cand", [
        {"fid": "am1", "sid": "guangxi-ggzy", "nt": "amendment", "t": "某工程中标候选人公示更正公告", "pub": "2026-12-02T00:00:00Z",
         "lots": [{"k": "1"}]},
    ])
    raw_am = [
        {"line_id": "awl_c1", "fact_id": "am1", "source_id": "guangxi-ggzy", "notice_type": "amendment", "stage": "candidate", "lot_key_norm": "1", "is_content_dup": False, "published_at": "2026-12-02T00:00:00Z"},
    ]
    out_am = apply_reduced_project_to_award_lines(r_am, raw_am)
    assert sum(1 for x in out_am if x["is_project_active"]) == 1

    # Project category inheritance guard: disjoint sub-lot must NOT inherit security_weak_current from sibling lot.
    from miaoqia.domain_intelligence.application.projects import _filtered_member_inherited_categories
    inherited = _filtered_member_inherited_categories(
        {"title": {"value": "河北省塞罕坝机械林场等省属现代化国有林场装备建设项目（资源管护）割灌割草机械标段废标公告"}},
        ["security_weak_current"],
        {"security_weak_current": ["河北省塞罕坝机械林场等省属现代化国有林场装备建设项目（资源管护）视频监控标段招标公告"]},
    )
    assert inherited == []

    # INV-07: inactive failure/termination rows in a non-terminal cluster must be tagged
    # 'reopened_next_round', never 'higher_stage'.
    r_reopen = red.reduce("pcl_e3_reopen", [
        {"fid": "f1", "sid": "s1", "nt": "failure", "t": "某项目第一次流标公告", "pub": "2026-11-01T00:00:00Z", "lots": [{"k": "1", "end": "failed_bid"}]},
        {"fid": "aw2", "sid": "s1", "nt": "award", "t": "某项目二次招标中标公告", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
    ])
    raw_reopen = [
        {"line_id": "awl_r1", "fact_id": "f1", "source_id": "s1", "notice_type": "failure", "stage": "other", "lot_key_norm": "1", "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_r2", "fact_id": "aw2", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_name": "公司甲", "effective_amount_cny": Decimal("500000"), "pro_rata_amount_cny": Decimal("500000"), "full_lot_award_cny": Decimal("500000"), "is_content_dup": False, "published_at": "2026-12-01T00:00:00Z"},
    ]
    out_reopen = apply_reduced_project_to_award_lines(r_reopen, raw_reopen)
    by_lid_r = {x["line_id"]: x for x in out_reopen}
    assert by_lid_r["awl_r1"]["superseded_reason"] == "reopened_next_round"
    assert by_lid_r["awl_r2"]["is_project_active"] is True


def test_e31_orthogonal_stage_active_on_contracted_cluster():
    """INV-07: winning award rows superseded by contract keep is_stage_active=True while is_project_active=False."""
    red = ProjectLedgerReducer()
    res = red.reduce("pcl_e31_stage_rep", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "某设备采购中标公告", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
        {"fid": "aw2", "sid": "s2", "nt": "award", "t": "某设备采购中标公告", "pub": "2026-11-30T00:00:00Z",
         "lots": [{"k": "1", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
        {"fid": "ct1", "sid": "s1", "nt": "contract", "t": "某设备采购合同公告", "pub": "2026-12-10T00:00:00Z",
         "ctr": {"amt": "500000", "sup": {"n": "公司甲"}}},
    ])
    raw = [
        {"line_id": "awl_1", "fact_id": "aw1", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_name": "公司甲", "effective_amount_cny": Decimal("500000"), "pro_rata_amount_cny": Decimal("500000"), "full_lot_award_cny": Decimal("500000"), "is_content_dup": False, "published_at": "2026-12-01T00:00:00Z"},
        {"line_id": "awl_2", "fact_id": "aw2", "source_id": "s2", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_name": "公司甲", "effective_amount_cny": Decimal("500000"), "pro_rata_amount_cny": Decimal("500000"), "full_lot_award_cny": Decimal("500000"), "is_content_dup": False, "published_at": "2026-11-30T00:00:00Z"},
        {"line_id": "awl_3", "fact_id": "ct1", "source_id": "s1", "notice_type": "contract", "stage": "contract", "lot_key_norm": "1", "winner_name": "公司甲", "effective_amount_cny": Decimal("500000"), "pro_rata_amount_cny": Decimal("500000"), "full_lot_award_cny": Decimal("500000"), "is_content_dup": False, "published_at": "2026-12-10T00:00:00Z"},
    ]
    out = apply_reduced_project_to_award_lines(res, raw)
    by_lid = {x["line_id"]: x for x in out}
    assert by_lid["awl_3"]["is_project_active"] is True
    assert by_lid["awl_3"]["is_stage_active"] is True
    assert by_lid["awl_1"]["is_project_active"] is False
    assert by_lid["awl_1"]["is_stage_active"] is True
    assert by_lid["awl_1"]["superseded_reason"] == "higher_stage"
    assert by_lid["awl_2"]["is_project_active"] is False
    assert by_lid["awl_2"]["is_stage_active"] is False


def test_e31_dual_other_stage_active_and_same_notice_conservation():
    """INV-09: no dual active stage='other' rows, and competing/untyped bids never inflate contract_award."""
    red = ProjectLedgerReducer()
    # 1) Umbrella tender + 2 lot amendments -> only tender active
    r_amd = red.reduce("pcl_e31_amd", [
        {"fid": "t1", "sid": "s1", "nt": "tender", "t": "某项目公开招标公告", "pub": "2026-11-20T00:00:00Z", "b": "1000000", "lots": [{"k": "2+3", "b": "1000000"}]},
        {"fid": "a2", "sid": "s1", "nt": "amendment", "t": "某项目第2包更正公告", "pub": "2026-11-25T00:00:00Z", "lots": [{"k": "2"}]},
        {"fid": "a3", "sid": "s1", "nt": "amendment", "t": "某项目第3包更正公告", "pub": "2026-11-28T00:00:00Z", "lots": [{"k": "3"}]},
    ])
    raw_amd = [
        {"line_id": "awl_t1", "fact_id": "t1", "source_id": "s1", "notice_type": "tender", "stage": "tender", "lot_key_norm": "2+3", "budget_cny": Decimal("1000000"), "is_content_dup": False, "published_at": "2026-11-20T00:00:00Z"},
        {"line_id": "awl_a2", "fact_id": "a2", "source_id": "s1", "notice_type": "amendment", "stage": "other", "lot_key_norm": "2", "is_content_dup": False, "published_at": "2026-11-25T00:00:00Z"},
        {"line_id": "awl_a3", "fact_id": "a3", "source_id": "s1", "notice_type": "amendment", "stage": "other", "lot_key_norm": "3", "is_content_dup": False, "published_at": "2026-11-28T00:00:00Z"},
    ]
    out_amd = apply_reduced_project_to_award_lines(r_amd, raw_amd)
    assert sum(1 for x in out_amd if x["is_project_active"] and x["stage"] == "other") == 0
    assert sum(1 for x in out_amd if x["is_project_active"] and x["stage"] == "tender") == 1

    # 2) Amendment-only multi-lot cluster -> only 1 single best stage='other' row active
    r_only_amd = red.reduce("pcl_e31_only_amd", [
        {"fid": "a2", "sid": "s1", "nt": "amendment", "t": "某项目第2包更正公告", "pub": "2026-11-25T00:00:00Z", "lots": [{"k": "2"}]},
        {"fid": "a3", "sid": "s1", "nt": "amendment", "t": "某项目第3包更正公告", "pub": "2026-11-28T00:00:00Z", "lots": [{"k": "3"}]},
    ])
    raw_only_amd = [
        {"line_id": "awl_a2", "fact_id": "a2", "source_id": "s1", "notice_type": "amendment", "stage": "other", "lot_key_norm": "2", "is_content_dup": False, "published_at": "2026-11-25T00:00:00Z"},
        {"line_id": "awl_a3", "fact_id": "a3", "source_id": "s1", "notice_type": "amendment", "stage": "other", "lot_key_norm": "3", "is_content_dup": False, "published_at": "2026-11-28T00:00:00Z"},
    ]
    out_only_amd = apply_reduced_project_to_award_lines(r_only_amd, raw_only_amd)
    assert sum(1 for x in out_only_amd if x["is_project_active"] and x["stage"] == "other") == 1

    # 3) Explicit contract_award + untyped ranked bids -> only contract_award counts
    r_snc = red.reduce("pcl_e31_snc", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "某保险服务中标公告", "pub": "2026-12-01T00:00:00Z", "aw": "4123000",
         "lots": [{"k": "1", "br": [
             {"b": {"n": "甲公司"}, "p": "4123000", "rn": 1, "iw": True, "st": "award"},
             {"b": {"n": "乙公司"}, "p": "4123500", "rn": 2, "iw": True, "st": "award"},
             {"b": {"n": "丙公司"}, "p": "4123950", "rn": 3, "iw": True, "st": "award"},
             {"b": {"n": "甲公司"}, "p": "4123000", "rn": 1, "iw": True, "st": "award", "rk": "contract_award"},
         ]}]},
    ])
    assert r_snc.award_amount_cny == Decimal("4123000.00")

    # 4) Rejected tiny raw price (14.6) must NOT fabricate 2059 from multi-item awarded_items unit_price
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import notice_fact_to_ledger_record
    rec = notice_fact_to_ledger_record("ntc_tiny", "s1", {
        "notice_type": "award",
        "title": {"value": "2027年朱鹮食物泥鳅等采购项目中标公告"},
        "award_amount": {"value": "14.6", "currency": "CNY"},
        "lots": [{"lot_key": "1", "bid_results": [{
            "bidder": {"name_raw": "浙江吴越农业股份有限公司"},
            "stage": "award",
            "is_winner": True,
            "result_kind": "contract_award",
            "price": {"value": "14.6", "currency": "CNY"},
            "awarded_items": [
                {"name": {"value": "牛肉"}, "quantity": {"value": "1"}, "unit_price": {"value": "46", "currency": "CNY"}},
                {"name": {"value": "兽药"}, "quantity": {"value": "1"}, "unit_price": {"value": "2059", "currency": "CNY"}},
            ],
        }]}],
    })
    assert rec["lots"][0]["br"][0]["p"] is None


def test_e31_monotonic_stage_and_multilot_reconcile():
    """INV-10: awarded lot + earlier candidate sibling lot resolves to awarded, and duplicate sub: keys deduplicate."""
    red = ProjectLedgerReducer()
    r_mono = red.reduce("pcl_e31_mono", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "北京市雨水情监测预报三道防线项目（设计）中标结果公告", "pub": "2026-12-15T00:00:00Z",
         "lots": [{"k": "1", "aw": "500000", "br": [{"b": {"n": "公司甲"}, "p": "500000", "iw": True, "st": "award"}]}]},
        {"fid": "c2", "sid": "s1", "nt": "candidate", "t": "北京市雨水情监测预报三道防线项目（勘察）中标候选人公示", "pub": "2026-12-18T00:00:00Z",
         "lots": [{"k": "1", "br": [{"b": {"n": "公司乙"}, "p": "200000", "rn": 1, "st": "candidate"}]}]},
    ])
    assert r_mono.stage == "awarded"

    from miaoqia.domain_intelligence.application.projects import _reconcile_merged_lots_with_award_cover
    dup_lots = [
        {"lot_key": "sub:城东大道与徐贾快速路交叉口~东三环供水设施互联", "status": "awarded", "award_amount": {"value": "5018833.02", "currency": "CNY"}},
        {"lot_key": "sub:城东大道与徐贾快速路交叉口-东三环供水设施互联", "status": "awarded", "award_amount": {"value": "5018833.02", "currency": "CNY"}},
    ]
    r_dup = red.reduce("pcl_e31_dup_sub", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "供水设施互联中标公告", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "5018833.02", "br": [{"b": {"n": "公司甲"}, "p": "5018833.02", "iw": True, "st": "award"}]}]},
    ])
    reconciled = _reconcile_merged_lots_with_award_cover(
        dup_lots,
        r_dup,
        {},
        lambda obj: Decimal(str(obj["value"])) if isinstance(obj, dict) and obj.get("value") else None,
        lambda cov, amt, flds: {"value": str(amt), "currency": "CNY"},
    )
    assert len(reconciled) == 1
    assert Decimal(reconciled[0]["award_amount"]["value"]) == Decimal("5018833.02")

    # Synthetic appended lot from unmatched cover must carry deterministic lot_ id (ProcurementProject Pydantic schema)
    r_app = red.reduce("pcl_e31_app", [
        {"fid": "ct1", "sid": "s1", "nt": "contract", "t": "合同1", "pub": "2026-12-01T00:00:00Z", "ctr": {"code": "HT-1", "amt": "100000", "sup": {"n": "甲"}}},
        {"fid": "ct2", "sid": "s1", "nt": "contract", "t": "合同2", "pub": "2026-12-02T00:00:00Z", "ctr": {"code": "HT-2", "amt": "200000", "sup": {"n": "乙"}}},
    ])
    reconciled_app = _reconcile_merged_lots_with_award_cover(
        [{"id": "lot_01M9E310000000000000000001", "lot_key": "1", "status": "contracted"}],
        r_app,
        {"ct1": {"notice_type": "contract"}, "ct2": {"notice_type": "contract"}},
        lambda obj: Decimal(str(obj["value"])) if isinstance(obj, dict) and obj.get("value") else None,
        lambda cov, amt, flds: {"value": str(amt), "currency": "CNY"},
    )
    assert len(reconciled_app) == 2
    assert all(isinstance(lt.get("id"), str) and lt["id"].startswith("lot_") for lt in reconciled_app)
    assert sum(Decimal(lt["award_amount"]["value"]) for lt in reconciled_app) == Decimal("300000.00")


def test_e31_close_competing_bids_tiny_rate_and_dead_lot_guard():
    """Step 1 regressions: close competing bids with top-level n_award, rejected tiny br.price, and dead_lks guard."""
    from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines

    # 1. Close competing bids (0.68% apart) with top-level award_amount -> only exact match 北京交通大学 survives
    fact_close = {
        "id": "ntc_close",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "某科研技术服务项目评审结果公示"},
        "award_amount": {"value": "819397.99", "currency": "CNY"},
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"bidder": {"name_raw": "北京交通大学"}, "price": {"value": "819397.99", "currency": "CNY"}, "price_kind": "total", "is_winner": True, "result_kind": "contract_award", "stage": "award"},
                {"bidder": {"name_raw": "石家庄铁道大学"}, "price": {"value": "829431.44", "currency": "CNY"}, "price_kind": "total", "is_winner": True, "result_kind": "contract_award", "stage": "award"},
                {"bidder": {"name_raw": "华北理工大学"}, "price": {"value": "825000", "currency": "CNY"}, "price_kind": "total", "is_winner": True, "result_kind": "contract_award", "stage": "award"},
            ],
        }],
    }
    rec_close = notice_fact_to_ledger_record("ntc_close", "s1", fact_close)
    red = ProjectLedgerReducer()
    res_close = red.reduce("pcl_close", [rec_close])
    assert res_close.award_amount_cny == Decimal("819397.99")
    assert [w["wn"] for w in res_close.active_winner_lines] == ["北京交通大学"]

    al_close = extract_award_lines(fact_close, source_id="s1", cluster_id="pcl_close")
    assert len(al_close) == 1
    assert al_close[0]["winner_name"] == "北京交通大学"
    assert al_close[0]["effective_amount_cny"] == Decimal("819397.99")

    # 2. Rejected tiny br.price="14.6" with awarded_items -> neither reducer adapter nor extract_award_lines fabricates 2059
    fact_tiny = {
        "id": "ntc_tiny_al",
        "version": 1,
        "notice_type": "award",
        "title": {"value": "2027年朱鹮食物泥鳅等采购项目中标公告"},
        "award_amount": {"value": "14.6", "currency": "CNY"},
        "observed_at": "2026-12-01T00:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "bidder": {"name_raw": "浙江吴越农业股份有限公司"},
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "price": {"value": "14.6", "currency": "CNY"},
                "price_kind": "total",
                "awarded_items": [
                    {"name": {"value": "牛肉"}, "total_price": {"value": "1000", "currency": "CNY"}},
                    {"name": {"value": "兽药"}, "total_price": {"value": "1059", "currency": "CNY"}},
                ],
            }],
        }],
    }
    rec_tiny = notice_fact_to_ledger_record("ntc_tiny_al", "s1", fact_tiny)
    assert rec_tiny["lots"][0]["br"][0]["p"] is None
    al_tiny = extract_award_lines(fact_tiny, source_id="s1", cluster_id="pcl_tiny_al")
    assert len(al_tiny) == 1
    assert al_tiny[0]["effective_amount_cny"] is None

    # 3. Partial-lot failed L1 must NOT have is_stage_active restored while contract-superseded L2 award DOES
    res_part = red.reduce("pcl_part_dead", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "某项目第1包中标公告", "pub": "2026-11-01T00:00:00Z",
         "lots": [{"k": "1", "aw": "100000", "br": [{"b": {"n": "公司甲"}, "p": "100000", "iw": True, "st": "award"}]}]},
        {"fid": "fail1", "sid": "s1", "nt": "failure", "t": "某项目第1包废标公告", "pub": "2026-11-05T00:00:00Z",
         "lots": [{"k": "1", "end": "failed_bid"}]},
        {"fid": "aw2", "sid": "s1", "nt": "award", "t": "某项目第2包中标公告", "pub": "2026-11-02T00:00:00Z",
         "lots": [{"k": "2", "aw": "200000", "br": [{"b": {"n": "公司乙"}, "p": "200000", "iw": True, "st": "award"}]}]},
        {"fid": "ct2", "sid": "s1", "nt": "contract", "t": "某项目第2包合同公告", "pub": "2026-11-10T00:00:00Z",
         "lots": [{"k": "2"}], "ctr": {"amt": "200000", "sup": {"n": "公司乙"}}},
    ])
    raw_part = [
        {"line_id": "awl_p1_aw", "fact_id": "aw1", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "1", "winner_name": "公司甲", "effective_amount_cny": Decimal("100000"), "pro_rata_amount_cny": Decimal("100000"), "full_lot_award_cny": Decimal("100000"), "is_content_dup": False, "published_at": "2026-11-01T00:00:00Z"},
        {"line_id": "awl_p1_f", "fact_id": "fail1", "source_id": "s1", "notice_type": "failure", "stage": "other", "lot_key_norm": "1", "is_content_dup": False, "published_at": "2026-11-05T00:00:00Z"},
        {"line_id": "awl_p2_aw", "fact_id": "aw2", "source_id": "s1", "notice_type": "award", "stage": "award", "lot_key_norm": "2", "winner_name": "公司乙", "effective_amount_cny": Decimal("200000"), "pro_rata_amount_cny": Decimal("200000"), "full_lot_award_cny": Decimal("200000"), "is_content_dup": False, "published_at": "2026-11-02T00:00:00Z"},
        {"line_id": "awl_p2_ct", "fact_id": "ct2", "source_id": "s1", "notice_type": "contract", "stage": "contract", "lot_key_norm": "2", "winner_name": "公司乙", "effective_amount_cny": Decimal("200000"), "pro_rata_amount_cny": Decimal("200000"), "full_lot_award_cny": Decimal("200000"), "is_content_dup": False, "published_at": "2026-11-10T00:00:00Z"},
    ]
    out_part = apply_reduced_project_to_award_lines(res_part, raw_part)
    by_lp = {x["line_id"]: x for x in out_part}
    assert by_lp["awl_p1_aw"]["is_stage_active"] is False
    assert by_lp["awl_p1_aw"]["is_project_active"] is False
    assert by_lp["awl_p2_aw"]["is_stage_active"] is True
    assert by_lp["awl_p2_aw"]["is_project_active"] is False
    assert by_lp["awl_p2_ct"]["is_stage_active"] is True
    assert by_lp["awl_p2_ct"]["is_project_active"] is True


def test_e31b_bare_suffix_projection_and_lot_winner_reconciliation():
    """Stage E3.1b: bare generic suffixes stay non-empty in clean_org_name but drop in projection; DCS-TJ-SG01/02 no swap."""
    from miaoqia.sdk import canon
    from miaoqia.domain_intelligence.application.projects import (
        _reconcile_lot_winner_prices,
        _reconcile_merged_lots_with_award_cover,
    )

    assert canon.clean_org_name("中医院") == "中医院"
    assert canon.is_bare_generic_org_suffix("中医院") is True
    assert canon.is_bare_generic_org_suffix("公安局(本级)") is True
    assert canon.is_bare_generic_org_suffix("公安局（本级）") is True
    assert canon.is_bare_generic_org_suffix("北京市公安局（本级）") is False

    for raw_b in ("中医院", "公安局（本级）"):
        cur = extract_notice_current({
            "id": "ntc_bare",
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "医疗设备采购公告"},
            "buyer": {"name_raw": raw_b},
            "observed_at": "2026-12-01T00:00:00Z",
            "recorded_at": "2026-12-01T00:00:00Z",
        }, source_id="s1")
        assert cur.get("buyer_name") is None

    # DCS-TJ-SG01 / SG02 cover-to-lot reconciliation preserves lot-to-amount binding (no swap)
    red = ProjectLedgerReducer()
    r_dcs = red.reduce("pcl_dcs", [
        {"fid": "aw1", "sid": "s1", "nt": "award", "t": "工程DCS-TJ-SG01标段中标公告", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "DCS-TJ-SG01", "aw": "993466121.52", "br": [{"b": {"n": "中铁一局集团有限公司"}, "p": "993466121.52", "iw": True, "st": "award"}]}]},
        {"fid": "aw2", "sid": "s1", "nt": "award", "t": "工程DCS-TJ-SG02标段中标公告", "pub": "2026-12-01T00:00:00Z",
         "lots": [{"k": "DCS-TJ-SG02", "aw": "890920291.00", "br": [{"b": {"n": "中铁二局集团有限公司"}, "p": "890920291.00", "iw": True, "st": "award"}]}]},
    ])
    lots = [
        {"id": "lot_01M9E310000000000000000001", "lot_key": "DCS-TJ-SG01", "status": "awarded",
         "award_amount": {"value": "890920291.00", "currency": "CNY"},
         "winners": [{"bidder": {"name_raw": "中铁一局集团有限公司"}, "price": {"value": "993466121.52", "currency": "CNY"}}]},
        {"id": "lot_01M9E310000000000000000002", "lot_key": "DCS-TJ-SG02", "status": "awarded",
         "award_amount": {"value": "993466121.52", "currency": "CNY"},
         "winners": [{"bidder": {"name_raw": "中铁二局集团有限公司"}, "price": {"value": "890920291.00", "currency": "CNY"}}]},
    ]
    assigned: dict = {}
    dec_fn = lambda obj: Decimal(str(obj["value"])) if isinstance(obj, dict) and obj.get("value") else None
    out_lots = _reconcile_merged_lots_with_award_cover(
        lots, r_dcs, {}, dec_fn, lambda cov, amt, flds: {"value": str(amt), "currency": "CNY"}, out_assigned_covers=assigned,
    )
    _reconcile_lot_winner_prices(out_lots, r_dcs, dec_fn, assigned_cover_by_lt_id=assigned)
    by_lk = {lt["lot_key"]: lt for lt in out_lots}
    assert Decimal(by_lk["DCS-TJ-SG01"]["award_amount"]["value"]) == Decimal("993466121.52")
    assert Decimal(by_lk["DCS-TJ-SG02"]["award_amount"]["value"]) == Decimal("890920291.00")

    # Multi-winner sum(winners.price) > lot.award_amount strips conflicting prices safely
    single_lot = [{
        "id": "lot_01M9E310000000000000000003",
        "lot_key": "1",
        "status": "awarded",
        "award_amount": {"value": "100000.00", "currency": "CNY"},
        "winners": [
            {"bidder": {"name_raw": "公司甲"}, "price": {"value": "100000.00", "currency": "CNY"}},
            {"bidder": {"name_raw": "公司乙"}, "price": {"value": "110000.00", "currency": "CNY"}},
        ],
    }]
    _reconcile_lot_winner_prices(single_lot, r_dcs, dec_fn)
    assert all("price" not in w for w in single_lot[0]["winners"])


def test_e31c_award_amendment_and_same_day_candidate_parity():
    """Stage E3.1c: is_award_amendment parity + same-day award/candidate resolves to awarded."""
    from miaoqia.domain_intelligence.application import projects
    from miaoqia.domain_intelligence.domain.award_lines import extract_award_lines
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import is_award_amendment

    for title in (
        "某项目中标公告更正公告",
        "某项目成交结果补充公告",
        "某项目采购结果更正公告",
    ):
        assert is_award_amendment(title) is True
        al = extract_award_lines({
            "id": "ntc_01M9E31C000000000000000001",
            "version": 1,
            "notice_type": "amendment",
            "title": {"value": title},
            "observed_at": "2026-12-01T00:00:00Z",
            "recorded_at": "2026-12-01T00:00:00Z",
        }, source_id="s1", cluster_id="pcl_e31c")
        assert al and al[0]["stage"] == "award"

    ev = {"evidence_ref": "ev_" + "0" * 26, "method": "rule", "extractor": "test", "confidence": 0.95}
    body = projects._build_project_body([
        {"id": "ntc_01M9E31C000000000000000002", "version": 1, "source_id": "s1", "notice_type": "tender",
         "title": {"value": "某防火墙采购项目招标公告", "prov": ev},
         "published_at": {"value": "2026-11-24T10:58:00Z", "prov": ev}, "lots": [{"lot_key": "1"}]},
        {"id": "ntc_01M9E31C000000000000000003", "version": 1, "source_id": "s1", "notice_type": "award",
         "title": {"value": "某防火墙采购项目中标公示", "prov": ev},
         "published_at": {"value": "2026-12-11T02:11:00Z", "prov": ev},
         "lots": [{"lot_key": "1", "bid_results": [{"id": "bdr_" + "0" * 26, "stage": "award", "is_winner": True, "bidder": {"name_raw": "甲科技有限公司", "prov": ev}}]}]},
        {"id": "ntc_01M9E31C000000000000000004", "version": 1, "source_id": "s1", "notice_type": "candidate",
         "title": {"value": "某防火墙采购项目候选人公示", "prov": ev},
         "published_at": {"value": "2026-12-11T02:14:00Z", "prov": ev},
         "lots": [{"lot_key": "2", "bid_results": [{"id": "bdr_" + "1" * 26, "stage": "candidate", "rank": 1, "bidder": {"name_raw": "乙科技有限公司", "prov": ev}}]}]},
    ], "pp_" + "8" * 26)
    assert body["stage"] == "awarded"


def test_e31d_letter_lot_rebid_failure_does_not_collide_other_lot():
    """Stage E3.1d: 'A包二次废标' must not parse as ordinal 2 and collide with B包/-2包 award."""
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
        extract_ordinals_from_text,
        parse_lot_ref,
    )

    fail_title = "康复护理提升-肌力评估与体态分析设备采购项目A包二次废标公告"
    assert extract_ordinals_from_text(fail_title) == frozenset()
    lref = parse_lot_ref("2", None, notice_title=fail_title, total_lots=1, code_stems=frozenset())
    assert lref.code_key == "A"

    red = ProjectLedgerReducer()
    res = red.reduce("pp_01M9WYGX9Y5K3RY578RHH37JYK", [
        {"fid": "ntc_aw_b", "sid": "national-public-resources", "nt": "award",
         "t": "康复护理提升-肌力评估与体态分析设备采购项目B包中标公告",
         "pub": "2026-11-17T06:01:00Z",
         "lots": [{"k": "康复护理提升-肌力评估与体态分析设备采购项目-2包",
                   "n": "康复护理提升-肌力评估与体态分析设备采购项目-2包",
                   "br": [{"b": {"n": "河北成康医疗科技有限公司"}, "p": "397000.00", "st": "award", "iw": True, "rk": "contract_award"}]}]},
        {"fid": "ntc_fail_a", "sid": "hebei-ccgp", "nt": "failure",
         "t": fail_title, "pub": "2026-12-13T16:00:00Z", "lots": [{"k": "2"}]},
        {"fid": "ntc_t3", "sid": "hebei-ccgp", "nt": "tender",
         "t": "康复护理提升-肌力评估与体态分析设备采购项目三次招标公告",
         "pub": "2026-12-14T16:00:00Z", "mp": "1600000.00", "lots": [{"k": "1"}]},
    ])
    assert res.stage == "awarded"
    assert res.award_amount_cny == Decimal("397000.00")
    assert len(res.active_winner_lines) == 1


def test_disjoint_budget_cover_no_collision_and_uniform_explicit_line_price():
    from miaoqia.domain_intelligence.domain.line_activity_policies import (
        DisjointBudgetCoverPolicy,
        EntityAndAllocationHygienePolicy,
        LineActivityContext,
    )
    from miaoqia.domain_intelligence.domain.project_ledger_reducer import (
        ReducedProject,
        canonical_db_lot_key,
    )

    # 1. DisjointBudgetCoverPolicy must not rewrite lot 1 onto lot 2 when another activated row owns lot 2
    reduced = ReducedProject(
        cluster_id="pcl_test",
        member_fids=["ntc_1"],
        atomic_basis=["L1", "L2"],
        stage="awarded",
        budget_cny=Decimal("1000000.00"),
        max_price_cny=None,
        award_amount_cny=Decimal("7789000.00"),
        lot_statuses={},
        active_winner_lines=[],
        budget_cover=[(["L2"], "1000000.00", "ntc_1")],
        max_price_cover=[],
        award_cover=[],
    )
    rows = [
        {"line_id": "al_1", "fact_id": "ntc_1", "source_id": "s1", "notice_type": "award", "lot_key_norm": "1", "stage": "award", "is_content_dup": False, "is_project_active": True, "is_stage_active": True, "is_budget_active": False, "budget_cny": Decimal("1000000.00"), "max_price_cny": None, "lot_amount_cny": Decimal("2219000.00"), "full_lot_award_cny": Decimal("2219000.00"), "pro_rata_amount_cny": Decimal("2219000.00"), "effective_amount_cny": Decimal("2219000.00"), "allocation_method": "lot_total", "consortium_size": 1, "is_lead": True, "winner_name": "甲公司"},
        {"line_id": "al_2", "fact_id": "ntc_1", "source_id": "s1", "notice_type": "award", "lot_key_norm": "2", "stage": "award", "is_content_dup": False, "is_project_active": True, "is_stage_active": True, "is_budget_active": False, "budget_cny": Decimal("1000000.00"), "max_price_cny": None, "lot_amount_cny": Decimal("5570000.00"), "full_lot_award_cny": Decimal("5570000.00"), "pro_rata_amount_cny": Decimal("5570000.00"), "effective_amount_cny": Decimal("5570000.00"), "allocation_method": "lot_total", "consortium_size": 1, "is_lead": True, "winner_name": "乙公司"},
    ]
    ctx = LineActivityContext(
        reduced=reduced,
        out=rows,
        excluded_sources=frozenset(),
        reopened_stage=None,
        cluster_uscc_map={},
        canonical_db_lot_key=canonical_db_lot_key,
        row_winner_key_fn=lambda r, m=None: r.get("winner_name", ""),
        row_winner_norm_name_fn=lambda r: r.get("winner_name", ""),
        row_has_valid_amount_fn=lambda r, *ks: next((r[k] for k in ks if r.get(k) is not None), None),
        split_dec_fn=lambda total, n: [total / n] * n,
        projection_rule_ver="e1.ledger.v1",
    )
    ctx.activated_idxs.update({0, 1})
    ctx.by_fid["ntc_1"] = [0, 1]
    DisjointBudgetCoverPolicy().apply(ctx)
    assert rows[0]["lot_key_norm"] == "1"
    assert rows[1]["lot_key_norm"] == "2"
    assert rows[1]["is_budget_active"] is True

    # 2. EntityAndAllocationHygienePolicy must normalize 99.14% + 0.86% split uniformly to explicit_line_price
    split_rows = [
        {"line_id": "al_a", "fact_id": "ntc_s", "source_id": "s1", "notice_type": "award", "lot_key_norm": "1", "stage": "award", "is_content_dup": False, "is_project_active": True, "is_stage_active": True, "is_budget_active": False, "lot_amount_cny": Decimal("28248050.00"), "full_lot_award_cny": Decimal("28493050.00"), "pro_rata_amount_cny": Decimal("28248050.00"), "effective_amount_cny": Decimal("28248050.00"), "allocation_method": "lot_total", "consortium_size": 1, "is_lead": True, "winner_name": "电信数智"},
        {"line_id": "al_b", "fact_id": "ntc_s", "source_id": "s1", "notice_type": "award", "lot_key_norm": "1", "stage": "award", "is_content_dup": False, "is_project_active": True, "is_stage_active": True, "is_budget_active": False, "lot_amount_cny": Decimal("245000.00"), "full_lot_award_cny": Decimal("28493050.00"), "pro_rata_amount_cny": Decimal("245000.00"), "effective_amount_cny": Decimal("245000.00"), "allocation_method": "lot_total", "consortium_size": 1, "is_lead": True, "winner_name": "逸群咨询"},
    ]
    ctx2 = LineActivityContext(
        reduced=reduced,
        out=split_rows,
        excluded_sources=frozenset(),
        reopened_stage=None,
        cluster_uscc_map={},
        canonical_db_lot_key=canonical_db_lot_key,
        row_winner_key_fn=lambda r, m=None: r.get("winner_name", ""),
        row_winner_norm_name_fn=lambda r: r.get("winner_name", ""),
        row_has_valid_amount_fn=lambda r, *ks: next((r[k] for k in ks if r.get(k) is not None), None),
        split_dec_fn=lambda total, n: [total / n] * n,
        projection_rule_ver="e1.ledger.v1",
    )
    EntityAndAllocationHygienePolicy().apply(ctx2)
    assert [r["allocation_method"] for r in split_rows] == ["explicit_line_price", "explicit_line_price"]
