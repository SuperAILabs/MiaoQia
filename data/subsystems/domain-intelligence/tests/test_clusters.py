"""Real-PG tests for L1-L3 persistent project clustering, 4-tier stitching, and rep election."""
from __future__ import annotations

import copy
import dataclasses
from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from miaoqia.domain_intelligence import MIGRATIONS as DOM_MIGRATIONS
from miaoqia.domain_intelligence.application import clusters, projects
from miaoqia.domain_intelligence.domain.clustering import elect_cluster_representatives
from miaoqia.kernel import db, ids, reqctx

from test_facts import _events, plane  # noqa: F401
from test_projects import _materialize, _projects, _revisions


def _alembic_cfg(dsn: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(DOM_MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", dsn.replace("postgres://", "postgresql+psycopg://", 1).replace("%", "%%"))
    return cfg


def _clone_rev(
    base_rev,
    *,
    source_id: str,
    source_key: str,
    notice_type: str | None = None,
    title: str | None = None,
    project_code: str | None = "KEEP",
    buyer_name: str | None = "KEEP",
    buyer_uscc: str | None = "KEEP",
    region_code: str | None = None,
    published_at: str | None = None,
    budget_val: str | None = None,
    award_amount_val: str | None = None,
    contract_amount_val: str | None = None,
    amendment_orig_ref: str | None = None,
    lot_scope: str | None = None,
    drop_lots: bool = False,
):
    facts = copy.deepcopy(list(base_rev.facts))
    f = facts[0]
    prov = copy.deepcopy(f["title"]["prov"])
    if notice_type is not None:
        f["notice_type"] = notice_type
    if title is not None:
        f["title"]["value"] = title
    if project_code is None:
        f.pop("project_code", None)
        f.pop("notice_code", None)
    elif project_code != "KEEP":
        f["project_code"] = {"value": project_code, "prov": prov}
        f.pop("notice_code", None)
    if buyer_name is None:
        f.pop("buyer", None)
    else:
        if "buyer" not in f or not isinstance(f["buyer"], dict):
            f["buyer"] = {"name_raw": "", "prov": prov}
        if buyer_name != "KEEP":
            f["buyer"]["name_raw"] = buyer_name
        if buyer_uscc is None:
            f["buyer"].pop("uscc", None)
        elif buyer_uscc != "KEEP":
            f["buyer"]["uscc"] = buyer_uscc
    if region_code is not None:
        f["location"] = {"code": region_code, "name_raw": "测试地区", "prov": prov}
    if published_at is not None:
        f["published_at"] = {"value": published_at, "precision": "second", "prov": prov}
    if budget_val is not None:
        f["budget"] = {"value": budget_val, "currency": "CNY", "prov": prov}
    if award_amount_val is not None:
        f["award_amount"] = {"value": award_amount_val, "currency": "CNY", "prov": prov}
    if contract_amount_val is not None:
        f.pop("award_amount", None)
        f["lots"] = [{"lot_key": "1"}]
        f["contract"] = {
            "id": ids.new("ctr"),
            "supplier": {"name_raw": "常州二建建设有限公司", "prov": prov},
            "amount": {"value": contract_amount_val, "currency": "CNY", "prov": prov},
        }
    elif drop_lots:
        f["lots"] = [{"lot_key": "1"}]
    if lot_scope is not None:
        lots_list = f.get("lots") or [{"lot_key": "1"}]
        lots_list[0]["conditions"] = {"scope": {"value": lot_scope, "prov": prov}}
        f["lots"] = lots_list
    if amendment_orig_ref is not None:
        f["amendment"] = {
            "amends_notice_ids": [],
            "original_reference": {"value": amendment_orig_ref, "prov": prov},
            "changes": [],
        }
    return dataclasses.replace(
        base_rev,
        id=ids.new("exr"),
        source_id=source_id,
        source_key=source_key,
        rights_tags=(f"public:{source_id}",),
        facts=tuple(facts),
    )


def test_migration_0007_upgrade_downgrade_roundtrip(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], DOM_MIGRATIONS)
    cfg = _alembic_cfg(dsns["owner"])
    command.downgrade(cfg, "0006")
    command.upgrade(cfg, "head")

    database = db.Database(dsns["app"])
    try:
        with reqctx.use(reqctx.service("test")), database.tx() as conn:
            tables = conn.execute(
                text("""
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_name IN (
                          'dom_buyer_aliases',
                          'dom_notice_canonical_keys',
                          'dom_project_clusters',
                          'dom_project_cluster_members',
                          'dom_project_cluster_events'
                      )
                    ORDER BY table_name
                """)
            ).scalars().all()
            assert tables == [
                "dom_buyer_aliases",
                "dom_notice_canonical_keys",
                "dom_project_cluster_events",
                "dom_project_cluster_members",
                "dom_project_clusters",
            ]
    finally:
        database.close()


def test_changzhou_same_source_exact_dup_contracts(plane):
    _, award = _revisions(plane)
    notices = []
    for idx in range(1, 4):
        rev = _clone_rev(
            award,
            source_id="changzhou-ggzy",
            source_key=f"cz-contract-{idx}",
            notice_type="contract",
            title="常州高铁新城智慧大道工程施工总承包合同公告",
            project_code="CZ-2026-001",
            buyer_name="常州市新北区政府投资建设中心",
            buyer_uscc=None,
            region_code="320400",
            published_at=f"2026-11-0{idx}T08:00:00Z",
            contract_amount_val="147691737.47",
        )
        notices.append(_materialize(plane, rev)[0])

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        key_rows = conn.execute(
            text("""
                SELECT fact_id, is_content_dup, content_dup_of
                FROM dom_notice_canonical_keys
                ORDER BY effective_pub_at ASC, fact_id ASC
            """)
        ).mappings().all()
        assert len(key_rows) == 3
        prim = key_rows[0]
        assert prim["is_content_dup"] is False and prim["content_dup_of"] is None
        assert all(r["is_content_dup"] is True and r["content_dup_of"] == prim["fact_id"] for r in key_rows[1:])

        member_rows = conn.execute(
            text("SELECT cluster_id, is_content_dup FROM dom_project_cluster_members")
        ).mappings().all()
        assert len({r["cluster_id"] for r in member_rows}) == 1
        assert sum(1 for r in member_rows if r["is_content_dup"]) == 2
        dup_events = conn.execute(
            text("SELECT count(*) FROM dom_project_cluster_events WHERE event_type = 'content_dup_marked'")
        ).scalar_one()
        assert dup_events == 2


def test_transitive_3way_cross_source_mirror_merge(plane):
    tender, award = _revisions(plane)
    # Seed 3 isolated clusters first without shared code? Use code on N1+N2 vs title/buyer bridge,
    # or ensure transitive merge across two previously separate clusters when a bridge notice arrives!
    # N1 (nanjing-ggzy): code=JS-NJ-2026-099 (buyer + title missing/short? No, give different cluster seed by no buyer, only high-entropy code)
    n1 = _clone_rev(
        tender,
        source_id="nanjing-ggzy",
        source_key="nj-1",
        title="南京市江北新区核心区地下综合管廊建设项目",
        project_code="NJ-2026-GY-0099",
        buyer_name=None,
        region_code="320100",
        published_at="2026-10-01T08:00:00Z",
    )
    # N2 (national-public-resources): same buyer + core title (>=10), MISSING code -> starts in its OWN cluster!
    n2 = _clone_rev(
        tender,
        source_id="national-public-resources",
        source_key="nat-1",
        title="南京市江北新区核心区地下综合管廊建设项目招标公告",
        project_code=None,
        buyer_name="南京江北新区公共工程建设中心",
        buyer_uscc=None,
        region_code="320100",
        published_at="2026-10-02T08:00:00Z",
    )
    _materialize(plane, n1)
    _materialize(plane, n2)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM dom_project_clusters")).scalar_one() == 2

    # N3 (jiangsu-ggzy-construction): carries BOTH high-entropy code (matches N1 Tier 1) AND buyer+title (matches N2 Tier 3)
    # -> bridges and transitively merges N1's cluster and N2's cluster into 1 cluster!
    n3 = _clone_rev(
        award,
        source_id="jiangsu-ggzy-construction",
        source_key="js-1",
        title="南京市江北新区核心区地下综合管廊建设项目中标结果公告",
        project_code="NJ-2026-GY-0099",
        buyer_name="南京江北新区公共工程建设中心",
        buyer_uscc=None,
        region_code="320000",
        published_at="2026-10-20T08:00:00Z",
        award_amount_val="98000000",
    )
    f3 = _materialize(plane, n3)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_rows = conn.execute(text("SELECT cluster_id, member_count, rep_fact_id FROM dom_project_clusters")).mappings().all()
        assert len(c_rows) == 1
        assert c_rows[0]["member_count"] == 3
        assert c_rows[0]["rep_fact_id"] == f3["id"]
        merge_events = conn.execute(
            text("SELECT count(*) FROM dom_project_cluster_events WHERE event_type = 'clusters_merged'")
        ).scalar_one()
        assert merge_events >= 1


def test_subproject_xm007_vs_xm008_strict_isolation(plane):
    tender, _ = _revisions(plane)
    xm7_ccgp = _clone_rev(
        tender,
        source_id="beijing-ccgp",
        source_key="bj-ccgp-007",
        title="北京某政务信息平台运维服务采购项目",
        project_code="ZTXY-2026-F12345-XM007",
        buyer_name="北京市大数据中心",
        buyer_uscc=None,
        region_code="110000",
        published_at="2026-10-10T08:00:00Z",
    )
    xm7_ggzy = _clone_rev(
        tender,
        source_id="beijing-ggzy",
        source_key="bj-ggzy-007",
        title="北京某政务信息平台运维服务采购项目招标公告",
        project_code="ZTXY-2026-F12345-XM007",
        buyer_name="北京市大数据中心",
        buyer_uscc=None,
        region_code="110100",
        published_at="2026-10-10T09:00:00Z",
    )
    xm8_ccgp = _clone_rev(
        tender,
        source_id="beijing-ccgp",
        source_key="bj-ccgp-008",
        title="北京某政务信息平台运维服务采购项目",
        project_code="ZTXY-2026-F12345-XM008",
        buyer_name="北京市大数据中心",
        buyer_uscc=None,
        region_code="110000",
        published_at="2026-10-10T10:00:00Z",
    )
    f1 = _materialize(plane, xm7_ccgp)[0]
    f2 = _materialize(plane, xm7_ggzy)[0]
    f3 = _materialize(plane, xm8_ccgp)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert rows[f1["id"]] == rows[f2["id"]]
        assert rows[f3["id"]] != rows[f1["id"]]


def test_scope_isolation_works_vs_epc_supervision(plane):
    tender, award = _revisions(plane)
    w_rev = _clone_rev(
        tender,
        source_id="anhui-ggzy-construction",
        source_key="scope-works",
        title="怀远经开区汽车零部件产业园建设一期施工总承包招标公告",
        project_code="AH-HY-2026-8801",
        buyer_name="怀远县重点工程建设管理中心",
        buyer_uscc=None,
        region_code="340300",
        published_at="2026-10-01T08:00:00Z",
    )
    s_rev = _clone_rev(
        award,
        source_id="anhui-ggzy-construction",
        source_key="scope-sup",
        title="怀远经开区汽车零部件产业园建设一期EPC监理中标结果公告",
        project_code="AH-HY-2026-8801",
        buyer_name="怀远县重点工程建设管理中心",
        buyer_uscc=None,
        region_code="340300",
        published_at="2026-10-15T08:00:00Z",
    )
    fw = _materialize(plane, w_rev)[0]
    fs = _materialize(plane, s_rev)[0]

    assert len(_projects(plane)) == 2
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_rows = conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        by_fid = {r["fact_id"]: r["cluster_id"] for r in c_rows}
        assert by_fid[fw["id"]] != by_fid[fs["id"]]


def test_uscc_vs_name_split_eliminated_via_buyer_aliases(plane):
    tender, award = _revisions(plane)
    uscc_a = "91340100MA2U12345X"
    uscc_b = "91340100MA2U99999Y"

    # Order 1: USCC first, Name second
    r1 = _clone_rev(
        tender,
        source_id="anhui-ggzy-construction",
        source_key="uscc-first-t",
        title="合肥滨湖科学城智慧交通一期招标公告",
        project_code="HF-BH-2026-101",
        buyer_name="合肥滨湖投资控股集团有限公司（本级）",
        buyer_uscc=uscc_a,
        region_code="340100",
        published_at="2026-10-01T08:00:00Z",
    )
    r2 = _clone_rev(
        award,
        source_id="anhui-ggzy-construction",
        source_key="uscc-first-a",
        title="合肥滨湖科学城智慧交通一期中标结果公告",
        project_code="HF-BH-2026-101",
        buyer_name="合肥滨湖投资控股集团有限公司",
        buyer_uscc=None,
        region_code="340100",
        published_at="2026-10-12T08:00:00Z",
    )
    f1 = _materialize(plane, r1)[0]
    f2 = _materialize(plane, r2)[0]

    # Order 2: Name first, USCC second
    r3 = _clone_rev(
        tender,
        source_id="nanjing-ggzy",
        source_key="name-first-t",
        title="南京南部新城排水防涝工程招标公告",
        project_code="NJ-NB-2026-202",
        buyer_name="南京南部新城开发建设集团",
        buyer_uscc=None,
        region_code="320100",
        published_at="2026-10-03T08:00:00Z",
    )
    r4 = _clone_rev(
        award,
        source_id="nanjing-ggzy",
        source_key="name-first-a",
        title="南京南部新城排水防涝工程中标公告",
        project_code="NJ-NB-2026-202",
        buyer_name="南京南部新城开发建设集团",
        buyer_uscc=uscc_a,
        region_code="320100",
        published_at="2026-10-18T08:00:00Z",
    )
    f3 = _materialize(plane, r3)[0]
    f4 = _materialize(plane, r4)[0]

    # Conflict check: same buyer name + code, DIFFERENT explicit USCC must stay separate!
    r5 = _clone_rev(
        award,
        source_id="nanjing-ggzy",
        source_key="conflict-uscc",
        title="南京南部新城排水防涝工程异体采购人中标公告",
        project_code="NJ-NB-2026-202",
        buyer_name="南京南部新城开发建设集团",
        buyer_uscc=uscc_b,
        region_code="320100",
        published_at="2026-10-19T08:00:00Z",
    )
    f5 = _materialize(plane, r5)[0]

    projs = _projects(plane)
    assert len(projs) == 3  # 1 merged for HF-BH, 1 merged for NJ-NB(r3+r4), 1 separate for conflicting USCC(r5)
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_rows = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert c_rows[f1["id"]] == c_rows[f2["id"]]
        assert c_rows[f3["id"]] == c_rows[f4["id"]]
        assert c_rows[f5["id"]] != c_rows[f3["id"]]


def test_tier2_tier3_tier4_single_source_stitching(plane):
    tender, award = _revisions(plane)
    sid = "anhui-ggzy-construction"
    t_base = _clone_rev(
        tender,
        source_id=sid,
        source_key="stitch-base",
        title="安庆市中心医院智慧医疗信息化平台建设项目招标公告",
        project_code="AQ-WS-2026-077",
        buyer_name="安庆市第一人民医院",
        buyer_uscc=None,
        region_code="340800",
        published_at="2026-10-01T08:00:00Z",
    )
    _materialize(plane, t_base)
    (proj0,) = _projects(plane)
    pid = proj0["id"]

    # Tier 2: missing buyer + exact high-entropy project_code
    aw_t2 = _clone_rev(
        award,
        source_id=sid,
        source_key="stitch-t2",
        title="安庆市中心医院智慧医疗中标结果公告",
        project_code="AQ-WS-2026-077",
        buyer_name=None,
        region_code="340800",
        published_at="2026-10-18T08:00:00Z",
    )
    # Tier 3: missing project_code + same buyer + long title (>= 10)
    t3_cand = _clone_rev(
        award,
        source_id=sid,
        source_key="stitch-t3",
        notice_type="candidate",
        title="安庆市中心医院智慧医疗信息化平台建设项目中标候选人公示",
        project_code=None,
        buyer_name="安庆市第一人民医院",
        buyer_uscc=None,
        region_code="340800",
        published_at="2026-10-14T08:00:00Z",
    )
    # Tier 4: amendment missing project_code + original_reference mentioning original code/title
    amd_t4 = _clone_rev(
        tender,
        source_id=sid,
        source_key="stitch-t4",
        notice_type="amendment",
        title="医疗平台采购时间变更通知",
        project_code=None,
        buyer_name=None,
        region_code="340800",
        published_at="2026-10-05T08:00:00Z",
        amendment_orig_ref="原项目编号 AQ-WS-2026-077",
        drop_lots=True,
    )
    n2 = _materialize(plane, aw_t2)[0]
    n3 = _materialize(plane, t3_cand)[0]
    n4 = _materialize(plane, amd_t4)[0]

    (proj_final,) = _projects(plane)
    assert proj_final["id"] == pid
    assert len(proj_final["notice_ids"]) == 4

    linked_methods = {
        e["data"]["notice_id"]: e["data"]["method"]
        for e in _events(plane[1], "tendering.project.linked.v1")
    }
    assert linked_methods[n2["id"]] == "project_code"
    assert linked_methods[n3["id"]] == "attribute_match"
    assert linked_methods[n4["id"]] == "explicit_reference"


def test_short_title_and_circuit_breaker_guards(plane):
    tender, _ = _revisions(plane)
    # 1) Short title (< 10 chars core_title_norm) without project_code must NOT merge via Tier 3
    s1 = _clone_rev(
        tender,
        source_id="anhui-ggzy-construction",
        source_key="short-1",
        title="办公耗材采购招标公告",  # core_title = "办公耗材" -> len 4 < 10
        project_code=None,
        buyer_name="某单位",
        buyer_uscc=None,
        region_code="340100",
        published_at="2026-10-01T08:00:00Z",
    )
    s2 = _clone_rev(
        tender,
        source_id="beijing-ggzy",
        source_key="short-2",
        title="办公耗材采购中标结果公告",
        project_code=None,
        buyer_name="某单位",
        buyer_uscc=None,
        region_code="110000",
        published_at="2026-10-05T08:00:00Z",
    )
    fs1 = _materialize(plane, s1)[0]
    fs2 = _materialize(plane, s2)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        short_cids = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(
                text("SELECT fact_id, cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [fs1["id"], fs2["id"]]},
            ).mappings().all()
        }
        assert short_cids[fs1["id"]] != short_cids[fs2["id"]]

    # 2) Circuit breaker: 21st uncoded same-buyer+long-title notice cannot exceed MAX_NO_CODE_CLUSTER_SIZE=20
    day0 = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)
    scopes = [
        "东区市政道路沥青摊铺与人行道透水砖翻新改造专项任务",
        "西区工业园区雨水泵站机电检修与配电柜更新维护",
        "南区老旧小区二次供水加压泵房防腐保温整治工程",
        "北区高架桥伸缩缝更换及桥面防水涂装养护施工",
        "经开区地下综合管廊通风照明消防巡检维护项目",
        "政务中心办公大楼中央空调冷水机组清洗保养服务",
        "高新区体育场看台钢结构除锈刷漆与膜结构检修",
        "创新大道沿线交通信号灯及电子警察立杆迁移安装",
        "科学城河道生态护坡木桩加固及水生植物补种维护",
        "滨湖片区公共卫生间无障碍坡道及洁具标准化升级",
        "蜀山麓森林防火通道碎石铺装与蓄水池防渗修补",
        "科技园地下车库环氧地坪起砂打磨及标志标线重划",
        "高架桥下公共停车场智能道闸系统立柱基础浇筑",
        "城市驿站环卫工人休息室屋顶防水卷材热熔重铺",
        "自贸试验区口岸联检大楼外墙真石漆空鼓铲除修补",
        "示范区中小学校园周边非机动车道彩色防滑路面施工",
        "铁路沿线绿道夜景亮化LED洗墙灯更换及电缆敷设",
        "重点商圈人行天桥自动扶梯桁架油漆翻新及防滑条更换",
        "储备粮库园区雨污分流管网疏通清淤与检查井修复",
        "消防救援支队训练塔橡胶防撞垫更换及跑道塑胶修补",
        "机场快速路沿线声屏障立柱螺栓紧固及亚克力板更换",
    ]
    fids_cb = []
    for i in range(1, clusters.MAX_NO_CODE_CLUSTER_SIZE + 2):
        pub_s = day0.replace(day=((i - 1) % 28) + 1).isoformat().replace("+00:00", "Z")
        rev = _clone_rev(
            tender,
            source_id="anhui-ggzy-construction",
            source_key=f"cb-{i}",
            notice_type="tender" if i % 2 else "candidate",
            title="合肥高新区年度零星维修改造框架协议定点供应商入围采购公告",
            project_code=None,
            buyer_name="合肥高新区财政国库支付中心",
            buyer_uscc=None,
            region_code="340100",
            published_at=pub_s,
            budget_val=str(100000 + i * 1000),
            lot_scope=scopes[i - 1],
        )
        fids_cb.append(_materialize(plane, rev)[0]["id"])

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        blocks = conn.execute(
            text("SELECT count(*) FROM dom_project_cluster_events WHERE event_type = 'circuit_breaker_blocked'")
        ).scalar_one()
        assert blocks >= 1
        max_sz = conn.execute(text("SELECT max(member_count) FROM dom_project_clusters")).scalar_one()
        assert max_sz <= clusters.MAX_NO_CODE_CLUSTER_SIZE
        # Verify circuit_breaker_blocked did not leave an empty cluster behind
        orphans = conn.execute(
            text("""
                SELECT count(*) FROM dom_project_clusters c
                WHERE NOT EXISTS (SELECT 1 FROM dom_project_cluster_members m WHERE m.cluster_id = c.cluster_id)
            """)
        ).scalar_one()
        assert orphans == 0


def test_elect_cluster_representatives_failover_and_roles():
    members = [
        {
            "fact_id": "ntc_01A00000000000000000000001",
            "source_id": "nanjing-ggzy",
            "source_tier": 2,
            "notice_type": "tender",
            "completeness_score": 70,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01A00000000000000000000002",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "candidate",
            "completeness_score": 75,
            "has_amount": True,
            "has_budget": False,
            "has_award": False,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 10, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01A00000000000000000000003",
            "source_id": "nanjing-ggzy",
            "source_tier": 2,
            "notice_type": "award",
            "completeness_score": 85,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 15, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01A00000000000000000000004",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "tender",
            "completeness_score": 60,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 2, tzinfo=timezone.utc),
        },
    ]

    full = elect_cluster_representatives(members, frozenset({"nanjing-ggzy", "national-public-resources"}))
    assert full["rep_fact_id"] == "ntc_01A00000000000000000000003"
    assert full["cluster_stage"] == "awarded"
    assert set(full["by_fact"]["ntc_01A00000000000000000000003"]["dedup_roles"]) == {
        "cluster_rep",
        "stage_rep",
    }
    assert full["by_fact"]["ntc_01A00000000000000000000001"]["dedup_roles"] == ["stage_rep"]
    assert full["by_fact"]["ntc_01A00000000000000000000002"]["dedup_roles"] == ["stage_rep"]

    # Revoke nanjing-ggzy: rep and roles must cleanly fail over to national-public-resources without leaking revoked facts
    failover = elect_cluster_representatives(members, frozenset({"national-public-resources"}))
    assert "ntc_01A00000000000000000000001" not in failover["by_fact"]
    assert "ntc_01A00000000000000000000003" not in failover["by_fact"]
    assert failover["rep_fact_id"] == "ntc_01A00000000000000000000002"
    assert failover["cluster_stage"] == "candidate_published"
    assert failover["by_fact"]["ntc_01A00000000000000000000004"]["dedup_roles"] == ["stage_rep"]

    # Content-dup failover promotion:
    # 1) Single-stage cluster where canonical (src_a) is revoked & two content dups (src_b tier=3 score=60, src_c tier=4 score=80) remain -> best surviving dup promoted to is_content_dup=False, weaker stays True.
    single_stage_dups = [
        {
            "fact_id": "ntc_01B00000000000000000000001",
            "source_id": "src-a",
            "source_tier": 2,
            "notice_type": "tender",
            "completeness_score": 90,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01B00000000000000000000002",
            "source_id": "src-b",
            "source_tier": 3,
            "notice_type": "tender",
            "completeness_score": 60,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": True,
            "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01B00000000000000000000003",
            "source_id": "src-c",
            "source_tier": 4,
            "notice_type": "tender",
            "completeness_score": 80,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": True,
            "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
        },
    ]
    all_single = elect_cluster_representatives(single_stage_dups, frozenset({"src-a", "src-b", "src-c"}))
    assert all_single["by_fact"]["ntc_01B00000000000000000000001"]["is_content_dup"] is False
    assert all_single["by_fact"]["ntc_01B00000000000000000000002"]["is_content_dup"] is True
    assert all_single["by_fact"]["ntc_01B00000000000000000000003"]["is_content_dup"] is True

    promoted_single = elect_cluster_representatives(single_stage_dups, frozenset({"src-b", "src-c"}))
    assert promoted_single["approved_member_count"] == 1
    assert promoted_single["rep_fact_id"] == "ntc_01B00000000000000000000003"
    assert promoted_single["by_fact"]["ntc_01B00000000000000000000003"]["is_content_dup"] is False
    assert promoted_single["by_fact"]["ntc_01B00000000000000000000003"]["is_cluster_rep"] is True
    assert set(promoted_single["by_fact"]["ntc_01B00000000000000000000003"]["dedup_roles"]) == {
        "cluster_rep",
        "stage_rep",
    }
    assert promoted_single["by_fact"]["ntc_01B00000000000000000000002"]["is_content_dup"] is True
    assert promoted_single["by_fact"]["ntc_01B00000000000000000000002"]["dedup_roles"] == []

    # 2) Multi-stage cluster: tender has non-dup + dup, award canonical revoked leaving award dup -> award dup promoted even while tender non-dup exists!
    multi_stage_dups = [
        single_stage_dups[0],
        {
            "fact_id": "ntc_01B00000000000000000000004",
            "source_id": "src-a",
            "source_tier": 2,
            "notice_type": "award",
            "completeness_score": 95,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "effective_pub_at": datetime(2026, 10, 10, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01B00000000000000000000005",
            "source_id": "src-b",
            "source_tier": 3,
            "notice_type": "award",
            "completeness_score": 80,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": True,
            "effective_pub_at": datetime(2026, 10, 10, tzinfo=timezone.utc),
        },
    ]
    # Note: src-a holds award canonical; if src-a revoked, src-b award dup is promoted (is_content_dup=False) even alongside a src-c tender non-dup!
    multi_promoted = elect_cluster_representatives(
        [*multi_stage_dups, {**single_stage_dups[2], "is_content_dup": False}],
        frozenset({"src-b", "src-c"}),
    )
    assert multi_promoted["by_fact"]["ntc_01B00000000000000000000005"]["is_content_dup"] is False
    assert multi_promoted["by_fact"]["ntc_01B00000000000000000000005"]["is_cluster_rep"] is True
    assert set(multi_promoted["by_fact"]["ntc_01B00000000000000000000005"]["dedup_roles"]) == {
        "cluster_rep",
        "stage_rep",
    }


def test_wave18a2_multi_lot_partitioned_election_and_guards():
    """Wave 18A.2: disjoint multi-lot mega-projects preserve all lots while deduping same-lot mirrors & blocking shortlists."""
    approved = frozenset({"national-public-resources", "guangzhou-ggzy"})
    # 1. Tier B mega-project (pp_01M9BWW9D5VA0QRTGTXX0YA8DJ shape): 5 distinct subproject EPCs + 1 duplicate 南侧厂区EPC
    mega_members = [
        {
            "fact_id": "ntc_01MEGA00000000000000000001",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 70,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC",
            "member_title": "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC中标结果公告",
            "effective_amount_cny": 2372233664.26,
            "effective_pub_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01MEGA00000000000000000002",
            "source_id": "guangzhou-ggzy",
            "source_tier": 2,
            "notice_type": "award",
            "completeness_score": 90,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC",
            "member_title": "广州市中心城区东部水环境治理优化布局一期工程——南侧厂区EPC",
            "effective_amount_cny": 2372233664.26,
            "effective_pub_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01MEGA00000000000000000003",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 85,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——北侧厂区EPC",
            "member_title": "广州市中心城区东部水环境治理优化布局一期工程——北侧厂区EPC中标信息",
            "effective_amount_cny": 3157390843.78,
            "effective_pub_at": datetime(2026, 11, 21, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01MEGA00000000000000000004",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 85,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——东圃——化龙区间EPC",
            "member_title": "东圃-化龙区间EPC中标结果",
            "effective_amount_cny": 1507772963.13,
            "effective_pub_at": datetime(2026, 11, 22, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01MEGA00000000000000000005",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 85,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——广州大道——科韵路区间EPC",
            "member_title": "广州大道-科韵路区间EPC中标结果",
            "effective_amount_cny": 1833491346.01,
            "effective_pub_at": datetime(2026, 11, 23, tzinfo=timezone.utc),
        },
        {
            "fact_id": "ntc_01MEGA00000000000000000006",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 85,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程（临时用电）",
            "member_title": "一期工程（临时用电）中标信息",
            "effective_amount_cny": 49474442.07,
            "effective_pub_at": datetime(2026, 11, 24, tzinfo=timezone.utc),
        },
        # Open tender for one lot must NOT receive cluster_rep when winning stage is award
        {
            "fact_id": "ntc_01MEGA00000000000000000007",
            "source_id": "guangzhou-ggzy",
            "source_tier": 2,
            "notice_type": "tender",
            "completeness_score": 80,
            "has_amount": True,
            "has_budget": True,
            "has_award": False,
            "is_content_dup": False,
            "subproject_token": "phase:1",
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": "广州市中心城区东部水环境治理优化布局一期工程——北侧厂区EPC",
            "member_title": "北侧厂区EPC招标公告",
            "effective_amount_cny": 3200000000.0,
            "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
        },
    ]
    res_mega = elect_cluster_representatives(mega_members, approved)
    # Two-Grain Slice B2.2: notice-level election produces strictly 1 cluster_rep and 1 stage_rep per stage
    # (multi-lot resolution moved to dom_award_lines), with zero legacy award_rep/budget_rep roles.
    assert sum(1 for v in res_mega["by_fact"].values() if v["is_cluster_rep"]) == 1
    assert sum(1 for v in res_mega["by_fact"].values() if "cluster_rep" in v["dedup_roles"]) == 1
    assert sum(1 for k, v in res_mega["by_fact"].items() if k != "ntc_01MEGA00000000000000000007" and "stage_rep" in v["dedup_roles"]) == 1
    assert res_mega["by_fact"]["ntc_01MEGA00000000000000000001"]["dedup_roles"] == []
    assert res_mega["by_fact"]["ntc_01MEGA00000000000000000007"]["dedup_roles"] == ["stage_rep"]
    assert all("award_rep" not in v["dedup_roles"] and "budget_rep" not in v["dedup_roles"] for v in res_mega["by_fact"].values())

    # 2. Tier A explicit segments with XM001 shared code -> single notice-level rep + zero legacy roles
    xm_pkgs = [
        {
            "fact_id": f"ntc_01XMPKG000000000000000000{i}",
            "source_id": "national-public-resources",
            "source_tier": 4,
            "notice_type": "award",
            "completeness_score": 80,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "subproject_token": "XM001",
            "member_title": f"临床检验设备采购项目（第{i}包：设备）中标公告",
            "effective_pub_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
        }
        for i in (1, 2, 3, 4)
    ]
    res_xm = elect_cluster_representatives(xm_pkgs, approved)
    assert sum(1 for v in res_xm["by_fact"].values() if "cluster_rep" in v["dedup_roles"]) == 1
    assert sum(1 for v in res_xm["by_fact"].values() if "stage_rep" in v["dedup_roles"]) == 1
    assert all("award_rep" not in v["dedup_roles"] and "budget_rep" not in v["dedup_roles"] for v in res_xm["by_fact"].values())

    # 3. Framework shortlist per-vendor notices still collapse to strictly 1 representative
    shortlist = [
        {
            "fact_id": f"ntc_01SHORT000000000000000000{i}",
            "source_id": "guangzhou-ggzy",
            "source_tier": 2,
            "notice_type": "award",
            "completeness_score": 70 + i,
            "has_amount": True,
            "has_budget": False,
            "has_award": True,
            "is_content_dup": False,
            "lot_count": 1,
            "lot0_key": "1",
            "lot0_name": f"采购包名称供应商{i}入围分标",
            "member_title": f"银行框架协议采购项目入围结果公告--供应商{i}",
            "effective_amount_cny": 1000000.0 + i,
            "effective_pub_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
        }
        for i in (1, 2, 3)
    ]
    res_short = elect_cluster_representatives(shortlist, approved)
    elected_cluster_reps = [fid for fid, v in res_short["by_fact"].items() if "cluster_rep" in v["dedup_roles"]]
    assert len(elected_cluster_reps) == 1


def test_backfill_clusters_dry_run_and_live(plane):
    tender, award = _revisions(plane)
    _materialize(plane, _clone_rev(tender, source_id="nanjing-ggzy", source_key="bf-1", project_code="NJ-BF-01", region_code="320100"))
    _materialize(plane, _clone_rev(award, source_id="jiangsu-ggzy-construction", source_key="bf-2", project_code="NJ-BF-01", region_code="320000"))

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("DELETE FROM dom_project_cluster_events"))
        conn.execute(text("DELETE FROM dom_project_cluster_members"))
        conn.execute(text("DELETE FROM dom_project_clusters"))
        conn.execute(text("DELETE FROM dom_notice_canonical_keys"))

    with reqctx.use(reqctx.service("domain-intelligence")):
        dry = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["scanned"] == 2
    assert dry["total_clusters"] == 1
    assert len(dry["top_clusters"]) == 1
    assert dry["top_clusters"][0]["member_count"] == 2

    # Dry-run MUST roll back completely
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert conn.execute(text("SELECT count(*) FROM dom_project_clusters")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM dom_notice_canonical_keys")).scalar_one() == 0

    with reqctx.use(reqctx.service("domain-intelligence")):
        live1 = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=False)
        live2 = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=False)
    assert live1["dry_run"] is False and live1["total_clusters"] == 1 and live1["multi_member_clusters"] == 1
    assert live2["total_clusters"] == 1 and live2["total_keys"] == 2


def test_bridge_notice_never_merges_conflicting_uscc_clusters(plane):
    """P1-1: USCC-less bridging notice cannot transitively merge two conflicting explicit-USCC clusters."""
    tender, award = _revisions(plane)
    c1 = _clone_rev(
        tender,
        source_id="nanjing-ggzy",
        source_key="uscc-bridge-1",
        title="南京雨花台区市政供水管网改造工程招标公告",
        project_code="CONF-USCC-999",
        buyer_name="单位甲",
        buyer_uscc="91320100000000001A",
        region_code="320100",
        published_at="2026-10-01T08:00:00Z",
    )
    c2 = _clone_rev(
        tender,
        source_id="jiangsu-ggzy-construction",
        source_key="uscc-bridge-2",
        title="南京雨花台区市政供水管网改造工程招标公告",
        project_code="CONF-USCC-999",
        buyer_name="单位乙",
        buyer_uscc="91320100000000002B",
        region_code="320000",
        published_at="2026-10-02T08:00:00Z",
    )
    bridge = _clone_rev(
        award,
        source_id="national-public-resources",
        source_key="uscc-bridge-3",
        title="南京雨花台区市政供水管网改造工程结果公告",
        project_code="CONF-USCC-999",
        buyer_name=None,
        region_code="320100",
        published_at="2026-10-10T08:00:00Z",
    )
    f1 = _materialize(plane, c1)[0]
    f2 = _materialize(plane, c2)[0]
    _materialize(plane, bridge)

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cids = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert cids[f1["id"]] != cids[f2["id"]]
        per_cluster_usccs = conn.execute(
            text("""
                SELECT m.cluster_id, array_agg(DISTINCT k.buyer_equiv_key) AS bks
                FROM dom_project_cluster_members m
                JOIN dom_notice_canonical_keys k ON k.fact_id = m.fact_id
                WHERE k.buyer_equiv_key LIKE 'uscc:%'
                GROUP BY m.cluster_id
            """)
        ).all()
        assert all(len(r.bks) == 1 for r in per_cluster_usccs)


def test_scope_change_v2_cleans_up_orphan_cluster(plane):
    """P1-3: Moving a notice out of a singleton cluster due to scope change removes the stale empty cluster."""
    tender, award = _revisions(plane)
    rev_a1 = _clone_rev(
        tender,
        source_id="anhui-ggzy-construction",
        source_key="scope-move-a",
        title="某园区一期道路施工总承包招标公告",
        project_code="CODE-SCOPE-1",
        buyer_name="园区管委会",
        buyer_uscc=None,
        region_code="340100",
        published_at="2026-10-01T08:00:00Z",
        budget_val="1000000",
    )
    fa = _materialize(plane, rev_a1)[0]
    rev_b = _clone_rev(
        award,
        source_id="anhui-ggzy-construction",
        source_key="scope-move-b",
        title="某园区一期道路EPC监理中标结果公告",
        project_code="CODE-SCOPE-1",
        buyer_name="园区管委会",
        buyer_uscc=None,
        region_code="340100",
        published_at="2026-10-10T08:00:00Z",
        budget_val="2000000",
    )
    fb = _materialize(plane, rev_b)[0]

    # Re-cluster updated v2 of fact A where scope flips to ancillary:supervision -> moves into B's cluster cleanly
    fa_v2 = copy.deepcopy(fa)
    fa_v2["title"]["value"] = "某园区一期道路工程监理招标公告"
    fa_v2["version"] = 2
    with reqctx.use(reqctx.service("domain-intelligence")), plane[1].tx() as conn:
        clusters.cluster_notice(conn, fa_v2, source_id="anhui-ggzy-construction")

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_rows = conn.execute(text("SELECT cluster_id, member_count FROM dom_project_clusters")).mappings().all()
        assert len(c_rows) == 1
        assert c_rows[0]["member_count"] == 2
        members = conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        assert {m["fact_id"] for m in members} == {fa["id"], fb["id"]}


def test_concurrent_tier3_cluster_no_duplicate_split(plane):
    """P1-4: Concurrent Tier-3 notices without project_code serialize cleanly into 1 cluster."""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    tender, award = _revisions(plane)
    r1 = _clone_rev(
        tender,
        source_id="nanjing-ggzy",
        source_key="conc-t3-1",
        title="南京高淳区农业物联网示范园建设工程招标公告",
        project_code=None,
        buyer_name="南京市高淳区农业农村局",
        buyer_uscc=None,
        region_code="320100",
        published_at="2026-10-01T08:00:00Z",
        budget_val="5000000",
    )
    r2 = _clone_rev(
        award,
        source_id="jiangsu-ggzy-construction",
        source_key="conc-t3-2",
        title="南京高淳区农业物联网示范园建设工程中标公告",
        project_code=None,
        buyer_name="南京市高淳区农业农村局",
        buyer_uscc=None,
        region_code="320000",
        published_at="2026-10-15T08:00:00Z",
        award_amount_val="4900000",
    )

    barrier = threading.Barrier(2)

    def _run(rev):
        barrier.wait(timeout=5)
        return _materialize(plane, rev)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1, f2 = list(pool.map(_run, [r1, r2]))

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_rows = conn.execute(text("SELECT cluster_id, member_count FROM dom_project_clusters")).mappings().all()
        assert len(c_rows) == 1
        assert c_rows[0]["member_count"] == 2
        mems = {r["fact_id"] for r in conn.execute(text("SELECT fact_id FROM dom_project_cluster_members")).mappings().all()}
        assert mems == {f1["id"], f2["id"]}


def test_high_entropy_code_merges_across_noisy_text_region(plane):
    """Tier-1 high-entropy code merges identical project despite noisy cross-province/cross-city regions."""
    tender, award = _revisions(plane)
    n1 = _clone_rev(
        tender,
        source_id="national-public-resources",
        source_key="he-cross-prov-1",
        title="收放式受油装置试验台招标公告",
        project_code="0747-2660SCCZE505",
        buyer_name="吉林航空维修有限责任公司",
        buyer_uscc=None,
        region_code="460000",
        published_at="2026-10-01T08:00:00Z",
    )
    n2 = _clone_rev(
        award,
        source_id="national-public-resources",
        source_key="he-cross-prov-2",
        title="收放式受油装置试验台变更公告",
        project_code="0747-2660SCCZE505",
        buyer_name="吉林航空维修有限责任公司",
        buyer_uscc=None,
        region_code="220000",
        published_at="2026-10-05T08:00:00Z",
    )
    f1 = _materialize(plane, n1)[0]
    f2 = _materialize(plane, n2)[0]

    n3 = _clone_rev(
        tender,
        source_id="anhui-ggzy-construction",
        source_key="he-cross-city-1",
        title="铜陵至商城高速公路巢湖（沐集）至肥西（三河）段房建工程施工招标公告",
        project_code="2026BFAGZ51397",
        buyer_name="合肥交投合桐高速公路有限公司",
        buyer_uscc=None,
        region_code="340100",
        published_at="2026-10-01T08:00:00Z",
    )
    n4 = _clone_rev(
        award,
        source_id="anhui-ggzy-construction",
        source_key="he-cross-city-2",
        title="铜陵至商城高速公路巢湖（沐集）至肥西（三河）段房建工程施工中标结果公示",
        project_code="2026BFAGZ51397",
        buyer_name=None,
        buyer_uscc=None,
        region_code="340700",
        published_at="2026-10-15T08:00:00Z",
    )
    f3 = _materialize(plane, n3)[0]
    f4 = _materialize(plane, n4)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        mems = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert mems[f1["id"]] == mems[f2["id"]]
        assert mems[f3["id"]] == mems[f4["id"]]
        assert mems[f1["id"]] != mems[f3["id"]]

    from miaoqia.domain_intelligence.domain.clustering import build_canonical_key_record

    junk_key = build_canonical_key_record(
        {
            "id": "ntc_" + "J" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "光水水务（聊城莘县）有限公司物业服务招标公告"},
            "project_code": {"value": "GDSWGC-GZ-2026-0383"},
            "buyer": {"name_raw": "保证投标人的资格条件满足招标文件的有关要求"},
            "observed_at": "2026-10-01T08:00:00Z",
        },
        source_id="national-public-resources",
    )
    assert junk_key["buyer_equiv_key"] is None

    # Wave 13D: sequence/batch rounds (第22次 vs 第23次, 第81批 vs 第73批) stay separate while same-round tender+termination merge and parenthesized (第二次) re-tender merges.
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match

    seq_22 = build_canonical_key_record(
        {
            "id": "ntc_" + "A" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "煤制油公司2026年第22次洗油竞价采购项目招标公告"},
            "buyer": {"name_raw": "中国神华煤制油化工有限公司"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="chnenergy-bidding",
    )
    seq_23 = build_canonical_key_record(
        {
            "id": "ntc_" + "B" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "煤制油公司2026年第23次洗油竞价采购项目招标公告"},
            "buyer": {"name_raw": "中国神华煤制油化工有限公司"},
            "observed_at": "2026-11-02T08:00:00Z",
        },
        source_id="chnenergy-bidding",
    )
    seq_22_term = build_canonical_key_record(
        {
            "id": "ntc_" + "C" * 26,
            "version": 1,
            "notice_type": "termination",
            "title": {"value": "煤制油公司2026年第22次洗油竞价采购终止公告"},
            "buyer": {"name_raw": "中国神华煤制油化工有限公司"},
            "observed_at": "2026-11-05T08:00:00Z",
        },
        source_id="chnenergy-bidding",
    )
    retender_1 = build_canonical_key_record(
        {
            "id": "ntc_" + "D" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "某市智慧政务云扩容采购项目招标公告"},
            "buyer": {"name_raw": "某市大数据管理局"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="national-public-resources",
    )
    retender_2 = build_canonical_key_record(
        {
            "id": "ntc_" + "E" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "某市智慧政务云扩容采购项目（第二次）招标公告"},
            "buyer": {"name_raw": "某市大数据管理局"},
            "observed_at": "2026-11-10T08:00:00Z",
        },
        source_id="national-public-resources",
    )
    assert evaluate_cluster_match(seq_22, seq_23) is None
    assert evaluate_cluster_match(seq_22, seq_22_term) is not None
    assert evaluate_cluster_match(retender_1, retender_2) is not None

    # Wave 13E: re-publicizing (中标候选人公示第1次 vs 第2次) and same-batch rebid (第88批 ... 第二次招标) merge,
    # while distinct yearly/commodity sequences (2026年第2次洗油竞价 vs 2026年第3次洗油竞价) stay separate.
    repub_1 = build_canonical_key_record(
        {
            "id": "ntc_" + "F" * 26,
            "version": 1,
            "notice_type": "candidate",
            "project_code": {"value": "E3203010380000127013001"},
            "title": {"value": "中国矿业大学运动场工程中标候选人公示第1次"},
            "buyer": {"name_raw": "中国矿业大学"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="jiangsu-ggzy-construction",
    )
    repub_2 = build_canonical_key_record(
        {
            "id": "ntc_" + "G" * 26,
            "version": 1,
            "notice_type": "candidate",
            "project_code": {"value": "E3203010380000127013001"},
            "title": {"value": "中国矿业大学运动场工程中标候选人公示第2次第2次公示"},
            "buyer": {"name_raw": "中国矿业大学"},
            "observed_at": "2026-11-02T08:00:00Z",
        },
        source_id="jiangsu-ggzy-construction",
    )
    assert evaluate_cluster_match(repub_1, repub_2) is not None

    batch88_1 = build_canonical_key_record(
        {
            "id": "ntc_" + "H" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "国家电投集团内蒙古能源有限公司二〇二六年第88批集中招标（总包配送）招标公告（七）"},
            "buyer": {"name_raw": "国家电投集团内蒙古能源有限公司"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="china-tender-soe",
    )
    batch88_2 = build_canonical_key_record(
        {
            "id": "ntc_" + "K" * 26,
            "version": 1,
            "notice_type": "tender",
            "title": {"value": "国家电投集团内蒙古能源有限公司二〇二六年第88批集中招标（总包配送）第二次招标公告（三）（二次）"},
            "buyer": {"name_raw": "国家电投集团内蒙古能源有限公司"},
            "observed_at": "2026-11-05T08:00:00Z",
        },
        source_id="china-tender-soe",
    )
    assert evaluate_cluster_match(batch88_1, batch88_2) is not None


def test_wave13e_split_conflicting_clusters_and_project_id_guard(plane):
    from miaoqia.domain_intelligence.application.clusters import cluster_notice, split_conflicting_clusters

    tender, _ = _revisions(plane)
    n25 = _clone_rev(
        tender,
        source_id="chnenergy-bidding",
        source_key="seq-25-tender",
        title="煤制油公司2026年第25次洗油竞价采购项目招标公告",
        project_code="CSIEZC260300203",
        buyer_name="中国神华煤制油化工有限公司",
        buyer_uscc=None,
        region_code="150600",
        published_at="2026-11-01T08:00:00Z",
    )
    t25 = _clone_rev(
        tender,
        source_id="chnenergy-bidding",
        source_key="seq-25-term",
        notice_type="termination",
        title="煤制油公司2026年第25次洗油竞价采购终止公告",
        project_code="CSIEZC260300203",
        buyer_name="中国神华煤制油化工有限公司",
        buyer_uscc=None,
        region_code="150600",
        published_at="2026-11-03T08:00:00Z",
        drop_lots=True,
    )
    n26 = _clone_rev(
        tender,
        source_id="chnenergy-bidding",
        source_key="seq-26-tender",
        title="煤制油公司2026年第26次洗油竞价采购项目招标公告",
        project_code="CSIEZC260300204",
        buyer_name="中国神华煤制油化工有限公司",
        buyer_uscc=None,
        region_code="150600",
        published_at="2026-11-04T08:00:00Z",
    )
    f25 = _materialize(plane, n25)[0]
    ft25 = _materialize(plane, t25)[0]
    f26 = _materialize(plane, n26)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_map = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert c_map[f25["id"]] == c_map[ft25["id"]]
        assert c_map[f26["id"]] != c_map[f25["id"]]
        c25 = c_map[f25["id"]]
        c26 = c_map[f26["id"]]

        # Seed a legacy mixed cluster (simulating pre-13E historical state + shared project_id)
        shared_pid = "pp_" + "S" * 26
        conn.execute(
            text("UPDATE dom_project_cluster_members SET cluster_id = :c25 WHERE fact_id = :f26"),
            {"c25": c25, "f26": f26["id"]},
        )
        conn.execute(text("DELETE FROM dom_project_clusters WHERE cluster_id = :c26"), {"c26": c26})
        conn.execute(text("UPDATE dom_project_clusters SET member_count = 3 WHERE cluster_id = :c25"), {"c25": c25})
        conn.execute(
            text("UPDATE dom_notice_canonical_keys SET project_id = :pid WHERE fact_id = ANY(:fids)"),
            {"pid": shared_pid, "fids": [f25["id"], ft25["id"], f26["id"]]},
        )

    with reqctx.use(reqctx.service("test")):
        dry = split_conflicting_clusters(plane[1], dry_run=True)
        assert dry["conflicting_clusters_found"] == 1
        assert dry["clusters_split"] == 0
        assert dry["remaining_conflicting_clusters"] == 1

        res = split_conflicting_clusters(plane[1], dry_run=False)
        assert res["conflicting_clusters_found"] == 1
        assert res["clusters_split"] == 1
        assert res["notices_reclustered"] == 3
        assert res["remaining_conflicting_clusters"] == 0

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c_after = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert c_after[f25["id"]] == c_after[ft25["id"]]
        assert c_after[f26["id"]] != c_after[f25["id"]]
        # Re-running cluster_notice with shared project_id still refuses to merge 第26次 back into 第25次
        res_26 = cluster_notice(conn, f26, source_id="chnenergy-bidding", project_id=shared_pid)
        assert res_26["cluster_id"] == c_after[f26["id"]]
        assert res_26["cluster_id"] != c_after[f25["id"]]

        # Wave 13F: whole-project parent tender (subproject_token=None) + lot 1 + lot 2 awards stay together,
        # whereas orphan lot1+lot2 without parent or distinct XM007/XM008 subprojects split.
        multi_parent = _clone_rev(
            tender,
            source_id="anhui-ggzy-construction",
            source_key="multi-parent",
            title="某高标准农田建设项目监理招标公告",
            project_code="E341523001005081",
            buyer_name="舒城县重点工程建设管理处",
            buyer_uscc=None,
            region_code="341500",
            published_at="2026-11-01T08:00:00Z",
        )
        lot1 = _clone_rev(
            tender,
            source_id="anhui-ggzy-construction",
            source_key="multi-lot-1",
            notice_type="award",
            title="某高标准农田建设项目监理一标段中标结果公示",
            project_code="E341523001005081",
            buyer_name="舒城县重点工程建设管理处",
            buyer_uscc=None,
            region_code="341500",
            published_at="2026-11-10T08:00:00Z",
        )
        lot2 = _clone_rev(
            tender,
            source_id="anhui-ggzy-construction",
            source_key="multi-lot-2",
            notice_type="award",
            title="某高标准农田建设项目监理二标段中标结果公示",
            project_code="E341523001005081",
            buyer_name="舒城县重点工程建设管理处",
            buyer_uscc=None,
            region_code="341500",
            published_at="2026-11-10T08:00:00Z",
        )
    fm_p = _materialize(plane, multi_parent)[0]
    fm_1 = _materialize(plane, lot1)[0]
    fm_2 = _materialize(plane, lot2)[0]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        mc_map = {
            r["fact_id"]: r["cluster_id"]
            for r in conn.execute(text("SELECT fact_id, cluster_id FROM dom_project_cluster_members")).mappings().all()
        }
        assert mc_map[fm_p["id"]] == mc_map[fm_1["id"]] == mc_map[fm_2["id"]]
    with reqctx.use(reqctx.service("test")):
        res_keep = split_conflicting_clusters(plane[1], dry_run=True)
        assert res_keep["conflicting_clusters_found"] == 0


def test_wave14b_cross_scope_tier0_junk_title_dual_code_and_repeated_table_dedup(plane):
    import copy
    import dataclasses
    from miaoqia.domain_intelligence.application.clusters import cluster_notice, split_conflicting_clusters
    from miaoqia.domain_intelligence.domain.clustering import build_canonical_key_record, evaluate_cluster_match
    from miaoqia.kernel import ids

    # 1. Pure domain: identical body_sha256 MUST NOT merge across different scope; junk title core is None.
    r_main = build_canonical_key_record(
        {
            "id": "ntc_" + "A" * 26,
            "notice_type": "tender",
            "title": {"value": "某智慧园区一期工程监理招标公告"},
            "buyer": {"name_raw": "合肥市某建投公司"},
            "location": {"code": "340100"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="anhui-ggzy-construction",
    )
    r_sup = dict(r_main)
    r_sup["fact_id"] = "ntc_" + "B" * 26
    r_main_diff = dict(r_sup)
    r_main_diff["scope"] = "main"
    assert r_main["scope"] == "ancillary:supervision"
    assert evaluate_cluster_match(r_main, r_main_diff) is None

    r_junk = build_canonical_key_record(
        {
            "id": "ntc_" + "C" * 26,
            "notice_type": "tender",
            "title": {"value": "一、项目概况与询价范围"},
            "buyer": {"name_raw": "合肥市某建投公司"},
            "observed_at": "2026-11-01T08:00:00Z",
        },
        source_id="anhui-ggzy-construction",
    )
    assert r_junk["core_title_norm"] is None and r_junk["title_stem_len"] == 0

    tender, award = _revisions(plane)
    prov = tender.facts[0]["title"]["prov"]

    # 2. Cross-portal dual-code exact-title mirror (shenzhen-ggzy + national-public-resources)
    sz_rev = _clone_rev(
        award,
        source_id="shenzhen-ggzy",
        source_key="sz-mirror-1",
        title="2026年深圳市社会工作综合管理服务平台软件开发服务项目中标（成交）结果公告",
        project_code="SZDL2026001234",
        buyer_name="深圳市民政局",
        buyer_uscc="11440300007541234X",
        region_code="440300",
        published_at="2026-12-08T03:10:00Z",
    )
    nat_rev = _clone_rev(
        award,
        source_id="national-public-resources",
        source_key="nat-mirror-1",
        title="2026年深圳市社会工作综合管理服务平台软件开发服务项目中标（成交）结果公告",
        project_code="440300202600099881",
        buyer_name="深圳市民政局",
        buyer_uscc="11440300007541234X",
        region_code="440300",
        published_at="2026-12-08T06:00:00Z",
    )
    f_sz = _materialize(plane, sz_rev)[0]
    f_nat = _materialize(plane, nat_rev)[0]

    # Same-source dual-code duplicate (Fengxian Police style)
    fx1 = _clone_rev(
        tender,
        source_id="shanghai-government-procurement",
        source_key="fx-1",
        title="上海市奉贤区政府采购2026-131—上海市公安局移动办案应用奉贤分局配套建设项目 的竞争性磋商公告",
        project_code="310120000261201100001-XM001",
        buyer_name="上海市公安局奉贤分局(本部)",
        buyer_uscc=None,
        region_code="310120",
        published_at="2026-12-08T08:00:00Z",
    )
    fx2 = _clone_rev(
        tender,
        source_id="shanghai-government-procurement",
        source_key="fx-2",
        title="上海市奉贤区政府采购2026-131—上海市公安局移动办案应用奉贤分局配套建设项目 的竞争性磋商公告",
        project_code="ZCY2026-SH-99887766",
        buyer_name="上海市公安局奉贤分局(本部)",
        buyer_uscc=None,
        region_code="310120",
        published_at="2026-12-09T08:00:00Z",
    )
    f_fx1 = _materialize(plane, fx1)[0]
    f_fx2 = _materialize(plane, fx2)[0]

    # 3. Repeated multi-winner table across 3 package notices -> collapses to 1 cluster, 2 content dups
    pkg_facts = []
    shared_winners = [
        {
            "id": "bdr_" + "A" * 26,
            "stage": "award",
            "is_winner": True,
            "bidder": {"name_raw": "神州交通工程集团有限公司", "prov": prov},
            "price": {"value": "5780000", "currency": "CNY", "prov": prov},
            "price_kind": "total",
        },
        {
            "id": "bdr_" + "B" * 26,
            "stage": "award",
            "is_winner": True,
            "bidder": {"name_raw": "扬州远通交通工程有限公司", "prov": prov},
            "price": {"value": "3700000", "currency": "CNY", "prov": prov},
            "price_kind": "total",
        },
    ]
    for idx in (1, 2, 3):
        a_list = copy.deepcopy(list(award.facts))
        a_list[0]["title"] = {**a_list[0]["title"], "value": f"扬州市公安局2026年和2027年交通安全设施建设维护项目中标公告采购包{idx}"}
        a_list[0]["project_code"] = {**a_list[0]["project_code"], "value": "JSZC-321000-ZYCG-G2026-0017"}
        a_list[0]["buyer"] = {"name_raw": "扬州市公安局本级", "prov": prov}
        a_list[0]["location"] = {"code": "321000", "name_raw": "扬州市", "prov": prov}
        a_list[0]["lots"] = [{"lot_key": str(idx), "bid_results": copy.deepcopy(shared_winners)}]
        rev_p = dataclasses.replace(
            award,
            id=ids.new("exr"),
            source_id="jiangsu-ggzy-construction",
            source_key=f"yz-pkg-{idx}",
            rights_tags=("public:jiangsu-ggzy-construction",),
            facts=tuple(a_list),
        )
        pkg_facts.append(_materialize(plane, rev_p)[0])

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows = {
            r["fact_id"]: r
            for r in conn.execute(
                text("SELECT fact_id, cluster_id, match_rule, is_content_dup FROM dom_project_cluster_members")
            ).mappings().all()
        }
        assert rows[f_sz["id"]]["cluster_id"] == rows[f_nat["id"]]["cluster_id"]
        assert rows[f_fx1["id"]]["cluster_id"] == rows[f_fx2["id"]]["cluster_id"]
        pkg_cids = {rows[f["id"]]["cluster_id"] for f in pkg_facts}
        assert len(pkg_cids) == 1
        assert sum(1 for f in pkg_facts if rows[f["id"]]["is_content_dup"]) == 2
        assert sum(1 for f in pkg_facts if rows[f["id"]]["match_rule"] == "same_source_repeated_award_table") == 2

    with reqctx.use(reqctx.service("test")):
        res_split = split_conflicting_clusters(plane[1], dry_run=False)
        assert res_split["conflicting_clusters_found"] == 0
        assert res_split["remaining_conflicting_clusters"] == 0


def test_wave16c_cross_stage_dual_code_matching_and_related_projects(plane):
    """Wave 16C: same_source_stage_dual_code (<=180d + 2.5x budget guard), award<->contract dual-code & winner+1% amount, and related_project_candidates."""
    from datetime import datetime, timezone
    from miaoqia import domain_intelligence, evidence
    from miaoqia.domain_intelligence.api import Basis
    from miaoqia.domain_intelligence.application.clusters import cluster_notice
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match
    from miaoqia.kernel import ids

    # 1. Pure domain evaluate_cluster_match checks
    t_node = {
        "fact_id": "ntc_1", "source_id": "zcy-zhejiang", "source_tier": 2,
        "notice_type": "tender", "stage_bucket": "opportunity", "scope": "main",
        "region_code": "330100", "province_prefix": "33",
        "code_norm": "ZCY20260001", "code_base_norm": "ZCY20260001", "code_high_entropy": True,
        "buyer_equiv_key": "name:浙江省人民医院", "core_title_norm": "医疗影像设备集中采购项目一",
        "title_stem_len": 12, "body_sha256": "a" * 64, "body_simhash": 100,
        "effective_pub_at": datetime(2026, 6, 1, tzinfo=timezone.utc),
    }
    a_node = {
        **t_node, "fact_id": "ntc_2", "notice_type": "award", "stage_bucket": "award",
        "code_norm": "ZFCG20260099", "code_base_norm": "ZFCG20260099", "body_sha256": "b" * 64,
        "effective_pub_at": datetime(2026, 8, 20, tzinfo=timezone.utc),  # 80 days later
    }
    ev_ss = evaluate_cluster_match(t_node, a_node)
    assert ev_ss == (3, "same_source_stage_dual_code", 0.91)

    c_node = {
        **a_node, "fact_id": "ntc_3", "source_id": "anhui-zfcg", "notice_type": "contract",
        "stage_bucket": "contract", "code_norm": "HT20268888", "code_base_norm": "HT20268888",
        "body_sha256": "c" * 64, "effective_pub_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
    }
    ev_ac = evaluate_cluster_match(a_node, c_node)
    assert ev_ac == (3, "award_contract_dual_code", 0.90)
    c_rev = {**c_node, "effective_pub_at": datetime(2026, 7, 1, tzinfo=timezone.utc)}
    assert evaluate_cluster_match(a_node, c_rev) is None

    # 2. cluster_notice: 2.5x budget mismatch rejects same_source_stage_dual_code; winner + <=1% amount stitches award<->contract
    tender, award = _revisions(plane)
    prov = copy.deepcopy(tender.facts[0]["title"]["prov"])
    r_t1 = _clone_rev(
        tender, source_id="zhejiang-zfcg", source_key="w16c-bgt-t",
        title="某省医院中心实验室配套设备更新采购项目公开招标公告",
        project_code="ZJZC-2026-1001", buyer_name="某省立医院",
        region_code="330100", published_at="2026-06-01T08:00:00Z", budget_val="1000000",
    )
    r_a1_bad = _clone_rev(
        award, source_id="zhejiang-zfcg", source_key="w16c-bgt-a-bad",
        title="某省医院中心实验室配套设备更新采购项目中标结果公告",
        project_code="ZFCG-2026-9999", buyer_name="某省立医院",
        region_code="330100", published_at="2026-08-01T08:00:00Z", award_amount_val="5000000",
    )
    f_t1 = _materialize(plane, r_t1)[0]
    f_a1_bad = _materialize(plane, r_a1_bad)[0]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cids = dict(
            conn.execute(
                text("SELECT fact_id, cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [f_t1["id"], f_a1_bad["id"]]},
            ).all()
        )
        assert cids[f_t1["id"]] != cids[f_a1_bad["id"]]

    # Winner + <=1% amount fallback across dual-code award <-> contract
    r_aw_win = _clone_rev(
        award, source_id="zhejiang-government-procurement", source_key="w16c-win-aw",
        title="某市智慧政务云扩容工程项目中标结果公告",
        project_code="ZFCG-W16C-100", buyer_name="某市大数据管理局",
        region_code="330100", published_at="2026-09-01T08:00:00Z", award_amount_val="2000000",
    )
    aw_facts = copy.deepcopy(list(r_aw_win.facts))
    aw_facts[0]["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "id": ids.new("bdr"), "stage": "award", "is_winner": True, "price_kind": "total",
            "bidder": {"name_raw": "杭州数智系统集成有限公司", "prov": prov},
            "price": {"value": "2000000", "currency": "CNY", "prov": prov},
        }],
    }]
    r_aw_win = dataclasses.replace(r_aw_win, facts=tuple(aw_facts))
    r_ctr_win = _clone_rev(
        tender, source_id="zhejiang-ggzy", source_key="w16c-win-ctr", notice_type="contract",
        title="某市智慧政务云扩容工程二阶段采购合同备案公告",
        project_code="HT-W16C-888", buyer_name="某市大数据管理局",
        region_code="330100", published_at="2026-10-10T08:00:00Z", drop_lots=True,
    )
    ctr_f = copy.deepcopy(list(r_ctr_win.facts))
    ctr_f[0]["contract"] = {
        "id": ids.new("ctr"),
        "supplier": {"name_raw": "杭州数智系统集成有限公司", "prov": prov},
        "amount": {"value": "2005000", "currency": "CNY", "prov": prov},
    }
    r_ctr_win = dataclasses.replace(r_ctr_win, facts=tuple(ctr_f))
    f_aw_win = _materialize(plane, r_aw_win)[0]
    f_ctr_win = _materialize(plane, r_ctr_win)[0]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows_wc = conn.execute(
            text("SELECT fact_id, cluster_id, match_rule FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
            {"fids": [f_aw_win["id"], f_ctr_win["id"]]},
        ).mappings().all()
        by_f = {r["fact_id"]: r for r in rows_wc}
        assert by_f[f_aw_win["id"]]["cluster_id"] == by_f[f_ctr_win["id"]]["cluster_id"]

    # 3. Under W1/W3-A INV-02 (<=1 active project per cluster), award<->contract siblings unify onto ONE project_id.
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")), plane[1].tx() as conn:
        pid_a = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": f_aw_win["id"]}).scalar_one()
        pid_b = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": f_ctr_win["id"]}).scalar_one()
        assert pid_a == pid_b
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        import hashlib as _hashlib
        import json as _json
        import types

        class _StubProv:
            def resolve(self, closure, *, deadline=None):
                return [types.SimpleNamespace(dto=lambda: {"source_id": "zhejiang-ggzy", "tags": ["public:zhejiang-ggzy"]})]

        q = domain_intelligence.queries(plane[1], provenance=_StubProv(), allowed=lambda *_: True)
        p_a = q.get_fact(pid_a, Basis("current")).fact
        # Also keep read-path coverage of related_project_candidates(same_cluster) on a legacy pre-converged 2-project cluster.
        legacy_pid_b = ids.new("pp")
        with plane[1].tx() as conn:
            base_v = conn.execute(
                text("SELECT schema_version, snapshot_ref, revision_ref, content, value_hash, changed_fields, rights_tags, observed_at, recorded_at FROM dom_fact_versions WHERE fact_id = :p ORDER BY version DESC LIMIT 1"),
                {"p": pid_a},
            ).mappings().one()
            legacy_cnt = dict(base_v["content"])
            legacy_cnt["id"] = legacy_pid_b
            legacy_cnt["version"] = 1
            conn.execute(
                text("INSERT INTO dom_facts (id, info_domain, object_type, source_id, source_key, ordinal, current_version) VALUES (:p, 'INF-PROC', 'tendering.procurement_project', 'zhejiang-ggzy', :sk, 0, 1)"),
                {"p": legacy_pid_b, "sk": f"legacy:{legacy_pid_b}"},
            )
            conn.execute(
                text("INSERT INTO dom_fact_versions (fact_id, version, schema_version, snapshot_ref, revision_ref, content, value_hash, changed_fields, rights_tags, observed_at, recorded_at) VALUES (:p, 1, :sv, :sr, :rr, CAST(:cnt AS jsonb), :vh, CAST(:cf AS jsonb), CAST(:rt AS jsonb), :oa, :ra)"),
                {
                    "p": legacy_pid_b,
                    "sv": base_v["schema_version"],
                    "sr": base_v["snapshot_ref"],
                    "rr": base_v["revision_ref"],
                    "cnt": _json.dumps(legacy_cnt, ensure_ascii=False),
                    "vh": "sha256:" + _hashlib.sha256(legacy_pid_b.encode()).hexdigest(),
                    "cf": _json.dumps(base_v["changed_fields"], ensure_ascii=False),
                    "rt": _json.dumps(base_v["rights_tags"], ensure_ascii=False),
                    "oa": base_v["observed_at"],
                    "ra": base_v["recorded_at"],
                },
            )
            from miaoqia.domain_intelligence.application import requirements as _reqs
            legacy_cnt["version"] = 1
            _reqs.put(conn, legacy_cnt, _reqs.read(conn, p_a), actor="test", reason="legacy-same-cluster-fixture")
            conn.execute(text("UPDATE dom_proc_notices_current SET project_id = :p WHERE fact_id = :f"), {"p": legacy_pid_b, "f": f_ctr_win["id"]})
            conn.execute(text("UPDATE dom_notice_canonical_keys SET project_id = :p, subproject_token = NULL WHERE fact_id = :f"), {"p": legacy_pid_b, "f": f_ctr_win["id"]})
            conn.execute(text("DELETE FROM dom_project_dependencies WHERE project_id = :p AND notice_id = :f"), {"p": pid_a, "f": f_ctr_win["id"]})
        rels = q.related_project_candidates(p_a, Basis("current"))
        assert any(rp["id"] == legacy_pid_b and rtype == "same_cluster" for rp, rtype, _ in rels)


def test_wave17b2_high_entropy_code_base_cluster_whole_vs_lot_only():
    """Tier 1b high_entropy_code_base merges whole-project with -01 lot suffix across portals while blocking -40 vs -30."""
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match

    base = {
        "fact_id": "ntc_01W17B200000000000000001",
        "source_id": "shanghai-ggzy",
        "source_tier": 1,
        "scope": "main",
        "stage_bucket": "opportunity",
        "region_code": "310105",
        "province_prefix": "31",
        "code_norm": "310105000260812128414-05374517",
        "code_base_norm": "310105000260812128414-05374517",
        "subproject_token": None,
        "code_high_entropy": True,
        "buyer_equiv_key": "name:某区教育局",
        "core_title_norm": "某区校园修缮工程",
        "body_sha256": "a" * 64,
        "body_simhash": 0,
        "effective_pub_at": "2026-10-01T00:00:00Z",
    }
    lot1 = {
        **base,
        "fact_id": "ntc_01W17B200000000000000002",
        "source_id": "national-public-resources",
        "source_tier": 3,
        "stage_bucket": "result",
        "code_norm": "310105000260812128414-05374517-01",
        "body_sha256": "b" * 64,
        "effective_pub_at": "2026-10-20T00:00:00Z",
    }
    ev = evaluate_cluster_match(base, lot1)
    assert ev is not None and ev[0] == 1 and ev[1] == "high_entropy_code_base"

    seq40 = {
        **base,
        "fact_id": "ntc_01W17B200000000000000003",
        "code_norm": "TTGZ-QNCG-2026-40",
        "code_base_norm": "TTGZ-QNCG-2026",
        "core_title_norm": "某省后勤外包采购",
    }
    seq30 = {
        **base,
        "fact_id": "ntc_01W17B200000000000000004",
        "code_norm": "TTGZ-QNCG-2026-30",
        "code_base_norm": "TTGZ-QNCG-2026",
        "buyer_equiv_key": "name:其他采购人",
        "core_title_norm": "某省林火预警服务采购",
        "body_sha256": "c" * 64,
    }
    assert evaluate_cluster_match(seq40, seq30) is None


def test_backfill_clusters_dry_run_merge_samples_and_live_outbox_sync(plane):
    """P0-2: dry_run emits merge pair samples without committing; live mode emits FACT_UPSERTED outbox & syncs award_lines."""
    tender, award = _revisions(plane)
    rev_t = _clone_rev(
        tender,
        source_id="nanjing-ggzy",
        source_key="bf-outbox-1",
        title="某医院医疗设备双源聚类同步测试项目",
        project_code="NJ-SYNC-2026",
        buyer_name="南京某人民医院",
        buyer_uscc=None,
        region_code="320100",
    )
    rev_a = _clone_rev(
        award,
        source_id="jiangsu-ggzy-construction",
        source_key="bf-outbox-2",
        title="某医院医疗设备双源聚类同步测试项目中标公告",
        project_code="NJ-SYNC-2026",
        buyer_name="南京某人民医院",
        buyer_uscc=None,
        region_code="320000",
    )
    ntc_t = _materialize(plane, rev_t)[0]["id"]
    ntc_a = _materialize(plane, rev_a)[0]["id"]

    # Artificially split the two notices into separate clusters with separate dom_award_lines rows
    pcl_1 = ids.new("pcl")
    pcl_2 = ids.new("pcl")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("DELETE FROM dom_project_cluster_events"))
        conn.execute(text("DELETE FROM dom_project_cluster_members"))
        conn.execute(text("DELETE FROM dom_project_clusters"))
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (:c1, :ck1, 'goods', '32', false, 1, :f1), (:c2, :ck2, 'goods', '32', false, 1, :f2)"
            ),
            {"c1": pcl_1, "ck1": f"goods|pcl:{pcl_1}", "f1": ntc_t, "c2": pcl_2, "ck2": f"goods|pcl:{pcl_2}", "f2": ntc_a},
        )
        conn.execute(
            text(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) "
                "VALUES (:c1, :f1, 'nanjing-ggzy', 0, 'seed', 1.0), (:c2, :f2, 'jiangsu-ggzy-construction', 0, 'seed', 1.0)"
            ),
            {"c1": pcl_1, "f1": ntc_t, "c2": pcl_2, "f2": ntc_a},
        )
        conn.execute(text("UPDATE dom_award_lines SET cluster_id = :c WHERE fact_id = :f"), {"c": pcl_1, "f": ntc_t})
        conn.execute(text("UPDATE dom_award_lines SET cluster_id = :c WHERE fact_id = :f"), {"c": pcl_2, "f": ntc_a})
        outbox_before = int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one())

    with reqctx.use(reqctx.service("domain-intelligence")):
        dry = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=True)

    assert dry["dry_run"] is True
    assert dry["clusters_before"] == 2
    assert dry["clusters_after"] == 1
    assert dry["net_clusters_merged"] == 1
    assert dry["affected_notices_count"] == 2
    assert dry["outbox_events_emitted"] == 0
    assert len(dry["merged_pair_samples"]) == 1
    sample = dry["merged_pair_samples"][0]
    assert sample["target_sample"] is not None and sample["target_sample"]["project_code"] == "NJ-SYNC-2026"
    assert sample["merged_from_sample"] is not None and sample["merged_from_sample"]["buyer_name"] == "南京某人民医院"

    # Dry-run MUST roll back completely (2 clusters, 0 new outbox events)
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        assert int(conn.execute(text("SELECT count(*) FROM dom_project_clusters")).scalar_one()) == 2
        assert int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one()) == outbox_before

    # Live backfill commits merge, syncs dom_award_lines, and emits domain.fact.upserted.v1 in-tx
    with reqctx.use(reqctx.service("domain-intelligence")):
        live = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=False)
    assert live["dry_run"] is False
    assert live["clusters_before"] == 2
    assert live["clusters_after"] == 1
    assert live["net_clusters_merged"] == 1
    assert live["affected_notices_count"] == 2
    assert live["outbox_events_emitted"] >= 1

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        surviving_cid = conn.execute(text("SELECT cluster_id FROM dom_project_clusters")).scalar_one()
        al_cids = set(conn.execute(text("SELECT cluster_id FROM dom_award_lines")).scalars().all())
        assert al_cids == {surviving_cid}
        outbox_after = int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one())
        assert outbox_after == outbox_before + live["outbox_events_emitted"]
        new_events = conn.execute(
            text("SELECT envelope->>'type', envelope->>'subject' FROM kernel_outbox WHERE envelope->>'type' = 'domain.fact.upserted.v1'")
        ).all()
        assert len(new_events) >= 1

    # Second idempotent run -> 0 merges, 0 affected notices, 0 outbox events
    with reqctx.use(reqctx.service("domain-intelligence")):
        live2 = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=False)
    assert live2["net_clusters_merged"] == 0
    assert live2["affected_notices_count"] == 0
    assert live2["outbox_events_emitted"] == 0


def test_serial_conflict_guards_bridge_rule_and_component_split_real_pg(plane):
    """Tightened fingerprint/clustering guards block serial/boilerplate over-merges, fix bridge_rule, and split disconnected clusters."""
    from miaoqia.domain_intelligence.application import clusters
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match
    from miaoqia.kernel import ids, reqctx

    # 1. Pure-domain guard checks for real CN VPS false-merge families
    def _rec(fid, code, title, buyer, *, sim=123456, sha=None, base=None):
        from miaoqia.sdk.fingerprint import normalize_core_title, normalize_project_code
        cn, cb, sub, he = normalize_project_code(code)
        core = normalize_core_title(title)
        return {
            "fact_id": fid,
            "source_id": "national-public-resources",
            "source_tier": 4,
            "stage_bucket": "opportunity",
            "scope": "main",
            "region_code": "320000",
            "province_prefix": "32",
            "code_norm": cn,
            "code_base_norm": base or cb,
            "subproject_token": sub,
            "code_high_entropy": he,
            "buyer_equiv_key": f"name:{buyer}",
            "buyer_name_norm": buyer,
            "core_title_norm": core,
            "title_stem_len": len(core),
            "body_sha256": sha or ("f" * 63 + fid[-1]),
            "body_simhash": sim,
            "effective_pub_at": "2026-12-01T00:00:00Z",
        }

    # CSSC-01-261022-018 vs -016, TTGZ-QNCG-2026-27 vs -36, EJSCGXQ near-dup, 7272-PS generic amendment title
    assert evaluate_cluster_match(
        _rec("ntc_01A000000000000000000001", "CSSC-01-261022-018", "山西江淮重工有限责任公司安全防范系统（改造）中标候选人公示", "山西江淮重工有限责任公司"),
        _rec("ntc_01A000000000000000000002", "CSSC-01-261022-016", "山西江淮重工有限责任公司出料和流转装置采购中标候选人公示", "山西江淮重工有限责任公司"),
    ) is None
    assert evaluate_cluster_match(
        _rec("ntc_01A000000000000000000003", "TTGZ-QNCG-2026-27", "中国铁塔股份有限公司贵州省分公司2026年（黔南州分公司）综合后勤服务外包项目", "中国铁塔股份有限公司贵州省分公司"),
        _rec("ntc_01A000000000000000000004", "TTGZ-QNCG-2026-36", "中国铁塔股份有限公司贵州省分公司2026年（黔南州分公司）基站防雷整治服务项目", "中国铁塔股份有限公司贵州省分公司"),
    ) is None
    assert evaluate_cluster_match(
        _rec("ntc_01A000000000000000000005", "EJSCGXQ202610260054", "中国电信股份有限公司徐州分公司（EJSCGXQ202610260054）项目（ICT）询比公告", "中国电信股份有限公司徐州分公司", sim=9999999),
        _rec("ntc_01A000000000000000000006", "EJSCGXQ202610260055", "中国电信股份有限公司徐州分公司（EJSCGXQ202610260055）项目（ICT）询比公告", "中国电信股份有限公司徐州分公司", sim=9999999),
    ) is None
    assert evaluate_cluster_match(
        _rec("ntc_01A000000000000000000007", "7272-PS202610081317", "（询比采购）【河南骏化雾化喷头两套/7272-PS202610081317】采购变更公告（第5号）", "河南骏化发展股份有限公司", sim=8888888),
        _rec("ntc_01A000000000000000000008", "7272-PS202610081544", "（询比采购）【河南骏化摆线减速机一批/7272-PS202610081544】采购变更公告（第6号）", "河南骏化发展股份有限公司", sim=8888888),
    ) is None

    # 2. Real-PG: split_conflicting_clusters splits historical stale-key / simhash over-merged cluster & keeps valid cluster
    tender, award = _revisions(plane)
    rev_t1 = _clone_rev(
        tender,
        source_id="national-public-resources",
        source_key="tt-split-1",
        title="某省通信分公司2026年综合后勤服务外包项目询比公告",
        project_code="TTGZ-QNCG-2026-27",
        buyer_name="某省通信分公司",
        buyer_uscc=None,
        region_code="520000",
    )
    rev_t2 = _clone_rev(
        award,
        source_id="national-public-resources",
        source_key="tt-split-2",
        title="某省通信分公司2026年基站防雷接入施工服务项目结果公告",
        project_code="TTGZ-QNCG-2026-36",
        buyer_name="某省通信分公司",
        buyer_uscc=None,
        region_code="520000",
    )
    rev_valid_1 = _clone_rev(
        tender,
        source_id="beijing-ggzy",
        source_key="valid-stay-1",
        title="某医院麻醉工作站采购项目招标公告",
        project_code="VALID-KEEP-2026-001",
        buyer_name="北京某医院",
        buyer_uscc=None,
        region_code="110000",
    )
    rev_valid_2 = _clone_rev(
        award,
        source_id="beijing-ccgp",
        source_key="valid-stay-2",
        title="某医院麻醉工作站采购项目中标结果公告",
        project_code="VALID-KEEP-2026-001",
        buyer_name="北京某医院",
        buyer_uscc=None,
        region_code="110000",
    )
    fid_1 = _materialize(plane, rev_t1)[0]["id"]
    fid_2 = _materialize(plane, rev_t2)[0]["id"]
    fid_v1 = _materialize(plane, rev_valid_1)[0]["id"]
    fid_v2 = _materialize(plane, rev_valid_2)[0]["id"]

    # Force historical over-merge + stale code_base_norm in PG
    bad_pcl = ids.new("pcl")
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        valid_cids = set(
            conn.execute(
                text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [fid_v1, fid_v2]},
            ).scalars().all()
        )
        assert len(valid_cids) == 1
        valid_pcl = next(iter(valid_cids))

        old_bad_cids = list(
            set(
                conn.execute(
                    text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                    {"fids": [fid_1, fid_2]},
                ).scalars().all()
            )
        )
        conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [fid_1, fid_2]})
        conn.execute(text("DELETE FROM dom_project_clusters WHERE cluster_id = ANY(:cids)"), {"cids": old_bad_cids})
        conn.execute(
            text("UPDATE dom_notice_canonical_keys SET code_base_norm = 'TTGZ-QNCG-2026' WHERE fact_id = ANY(:fids)"),
            {"fids": [fid_1, fid_2]},
        )
        conn.execute(
            text("UPDATE dom_notice_canonical_keys SET is_content_dup = true WHERE fact_id = :f2"),
            {"f2": fid_2},
        )
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES (:cid, :ck, 'main', '52', true, 2, :rep)"
            ),
            {"cid": bad_pcl, "ck": f"main|pcl:{bad_pcl}", "rep": fid_1},
        )
        conn.execute(
            text(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence, is_content_dup) "
                "VALUES (:cid, :f1, 'national-public-resources', 2, 'buyer_code_base', 0.94, false), "
                "(:cid, :f2, 'national-public-resources', 2, 'buyer_code_base', 0.94, true)"
            ),
            {"cid": bad_pcl, "f1": fid_1, "f2": fid_2},
        )
        conn.execute(text("UPDATE dom_award_lines SET cluster_id = :cid WHERE fact_id = ANY(:fids)"), {"cid": bad_pcl, "fids": [fid_1, fid_2]})
        conn.execute(text("UPDATE dom_award_lines SET is_content_dup = true, is_stage_active = false WHERE fact_id = :f2"), {"f2": fid_2})
        if conn.execute(text("SELECT to_regclass('public.dom_award_brand_lines')")).scalar_one() is not None:
            conn.execute(text("UPDATE dom_award_brand_lines SET cluster_id = :cid WHERE fact_id = ANY(:fids)"), {"cid": bad_pcl, "fids": [fid_1, fid_2]})
            conn.execute(text("UPDATE dom_award_brand_lines SET is_content_dup = true WHERE fact_id = :f2"), {"f2": fid_2})
        outbox_before = int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one())

    with reqctx.use(reqctx.service("domain-intelligence")):
        dry_split = clusters.split_conflicting_clusters(plane[1], dry_run=True)
        assert dry_split["conflicting_clusters_found"] == 1
        assert dry_split["conflicting_cluster_ids"] == [bad_pcl]
        assert dry_split["conflicting_cluster_samples"][0]["reason"] == "disconnected_components"
        assert dry_split["clusters_split"] == 0

        live_split = clusters.split_conflicting_clusters(plane[1], dry_run=False)
        assert live_split["conflicting_clusters_found"] == 1
        assert live_split["clusters_split"] == 1
        assert live_split["remaining_conflicting_clusters"] == 0
        assert live_split["outbox_events_emitted"] >= 2

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        c1 = conn.execute(text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :f"), {"f": fid_1}).scalar_one()
        c2 = conn.execute(text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = :f"), {"f": fid_2}).scalar_one()
        assert c1 != c2
        al_map = dict(
            conn.execute(
                text("SELECT fact_id, cluster_id FROM dom_award_lines WHERE fact_id = ANY(:fids)"),
                {"fids": [fid_1, fid_2]},
            ).all()
        )
        assert al_map[fid_1] == c1 and al_map[fid_2] == c2
        assert bool(conn.execute(text("SELECT is_content_dup FROM dom_project_cluster_members WHERE fact_id = :f"), {"f": fid_2}).scalar_one()) is False
        assert bool(conn.execute(text("SELECT is_content_dup FROM dom_notice_canonical_keys WHERE fact_id = :f"), {"f": fid_2}).scalar_one()) is False
        assert bool(conn.execute(text("SELECT bool_or(is_content_dup) FROM dom_award_lines WHERE fact_id = :f"), {"f": fid_2}).scalar_one()) is False
        assert bool(conn.execute(text("SELECT bool_or(is_stage_active) FROM dom_award_lines WHERE fact_id = :f"), {"f": fid_2}).scalar_one()) is True
        if conn.execute(text("SELECT to_regclass('public.dom_award_brand_lines')")).scalar_one() is not None:
            brand_dups = conn.execute(text("SELECT bool_or(is_content_dup) FROM dom_award_brand_lines WHERE fact_id = :f"), {"f": fid_2}).scalar_one()
            if brand_dups is not None:
                assert bool(brand_dups) is False
        valid_after = set(
            conn.execute(
                text("SELECT cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [fid_v1, fid_v2]},
            ).scalars().all()
        )
        assert valid_after == {valid_pcl}
        assert int(conn.execute(text("SELECT count(*) FROM kernel_outbox")).scalar_one()) == outbox_before + live_split["outbox_events_emitted"]

    # 3. Verify bridge_rule attribution when target_cid < existing_self (same_project_id in own cluster vs buyer_code_base cross-bridge)
    rev_b1 = _clone_rev(
        tender,
        source_id="shanghai-ggzy",
        source_key="br-attr-1",
        title="某医院检验科实验室改造工程招标公告",
        project_code="310105000260812128414-05374517",
        buyer_name="上海某区卫生健康委员会",
        buyer_uscc=None,
        region_code="310105",
    )
    rev_b2 = _clone_rev(
        award,
        source_id="shanghai-ggzy",
        source_key="br-attr-2",
        title="某医院检验科实验室改造工程结果公告",
        project_code="310105000260812128414-05374517",
        buyer_name="上海某区卫生健康委员会",
        buyer_uscc=None,
        region_code="310105",
    )
    rev_b3 = _clone_rev(
        award,
        source_id="national-public-resources",
        source_key="br-attr-3",
        title="某医院检验科实验室改造工程结果公告",
        project_code="310105000260812128414-05374517-01",
        buyer_name="上海某区卫生健康委员会",
        buyer_uscc=None,
        region_code="310105",
    )
    fb1 = _materialize(plane, rev_b1)[0]["id"]
    fb2 = _materialize(plane, rev_b2)[0]["id"]
    fb3 = _materialize(plane, rev_b3)[0]["id"]
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [fb1, fb2, fb3]})
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES ('pcl_000000000000000000000001AA', 'main|pcl:br-t', 'main', '31', true, 1, :f1), "
                "('pcl_7ZZZZZZZZZZZZZZZZZZZZZZZZZ', 'main|pcl:br-s', 'main', '31', true, 2, :f2)"
            ),
            {"f1": fb1, "f2": fb2},
        )
        conn.execute(
            text(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) VALUES "
                "('pcl_000000000000000000000001AA', :f1, 'shanghai-ggzy', 0, 'seed', 1.0), "
                "('pcl_7ZZZZZZZZZZZZZZZZZZZZZZZZZ', :f2, 'shanghai-ggzy', 0, 'seed', 1.0), "
                "('pcl_7ZZZZZZZZZZZZZZZZZZZZZZZZZ', :f3, 'national-public-resources', 1, 'high_entropy_code_base', 0.96)"
            ),
            {"f1": fb1, "f2": fb2, "f3": fb3},
        )
        cur_b3 = conn.execute(
            text("SELECT f.source_id, v.content, cur.project_id, cur.published_at, cur.published_at_source FROM dom_facts f JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id WHERE f.id = :fid"),
            {"fid": fb3},
        ).one()
        res_b3 = clusters.cluster_notice(
            conn,
            cur_b3.content,
            source_id=cur_b3.source_id,
            project_id=cur_b3.project_id,
            effective_pub_at=cur_b3.published_at,
            published_at_source=cur_b3.published_at_source or "observed_fallback",
        )
        assert res_b3["cluster_id"] == "pcl_000000000000000000000001AA"
        assert len(res_b3["merged_from_clusters"]) == 1
        assert res_b3["merged_from_clusters"][0]["merged_from_cluster_id"] == "pcl_7ZZZZZZZZZZZZZZZZZZZZZZZZZ"
        assert res_b3["merged_from_clusters"][0]["match_rule"] == "high_entropy_code_base"


def test_wave20_cluster_retender_reopen_and_unify_project_clusters_real_pg(plane):
    """Wave 20 B1: elect_cluster_representatives chronological reopen + backfill_clusters unify_project_clusters."""
    from datetime import datetime, timezone
    from miaoqia.domain_intelligence.domain.clustering import elect_cluster_representatives

    elected = elect_cluster_representatives(
        [
            {"fact_id": "ntc_1", "source_id": "zhejiang-zfcg", "notice_type": "award", "effective_pub_at": "2026-10-01T08:00:00Z", "member_title": "某设备采购中标公告"},
            {"fact_id": "ntc_2", "source_id": "zhejiang-zfcg", "notice_type": "tender", "effective_pub_at": "2026-10-20T08:00:00Z", "member_title": "某设备采购二次招标公告"},
        ],
        frozenset({"zhejiang-zfcg"}),
        now=datetime(2026, 10, 21, tzinfo=timezone.utc),
    )
    assert elected["cluster_stage"] == "announced"

    elected_term = elect_cluster_representatives(
        [
            {"fact_id": "ntc_3", "source_id": "zhejiang-zfcg", "notice_type": "termination", "effective_pub_at": "2026-10-01T08:00:00Z", "member_title": "某项目废标公告"},
            {"fact_id": "ntc_4", "source_id": "zhejiang-zfcg", "notice_type": "tender", "effective_pub_at": "2026-10-15T08:00:00Z", "member_title": "某项目重新招标公告"},
        ],
        frozenset({"zhejiang-zfcg"}),
        now=datetime(2026, 10, 21, tzinfo=timezone.utc),
    )
    assert elected_term["cluster_stage"] == "announced"

    tender, award = _revisions(plane)
    rev1 = _clone_rev(tender, source_id="zhejiang-zfcg", source_key="w20-upc-1", title="统一项目ClusterA", project_code="W20-UPC-1", buyer_name="杭州医院", buyer_uscc=None, region_code="330100")
    rev2 = _clone_rev(award, source_id="national-public-resources", source_key="w20-upc-2", title="统一项目ClusterB", project_code="W20-UPC-2", buyer_name="杭州医院", buyer_uscc=None, region_code="330100")
    f1 = _materialize(plane, rev1)[0]["id"]
    f2 = _materialize(plane, rev2)[0]["id"]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        shared_pid = conn.execute(text("SELECT project_id FROM dom_proc_notices_current WHERE fact_id = :f"), {"f": f1}).scalar_one()
        conn.execute(text("UPDATE dom_proc_notices_current SET project_id = :p WHERE fact_id = :f"), {"p": shared_pid, "f": f2})
        conn.execute(text("UPDATE dom_notice_canonical_keys SET project_id = :p WHERE fact_id = ANY(:fids)"), {"p": shared_pid, "fids": [f1, f2]})
        conn.execute(text("DELETE FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"), {"fids": [f1, f2]})
        conn.execute(
            text(
                "INSERT INTO dom_project_clusters(cluster_id, canonical_key, scope, province_prefix, has_high_entropy_code, member_count, rep_fact_id) "
                "VALUES ('pcl_000000000000000000000002AA', 'main|w20u1', 'main', '33', false, 1, :f1), "
                "('pcl_000000000000000000000002BB', 'main|w20u2', 'main', '33', false, 1, :f2)"
            ),
            {"f1": f1, "f2": f2},
        )
        conn.execute(
            text(
                "INSERT INTO dom_project_cluster_members(cluster_id, fact_id, source_id, match_tier, match_rule, confidence) VALUES "
                "('pcl_000000000000000000000002AA', :f1, 'zhejiang-zfcg', 0, 'seed', 1.0), "
                "('pcl_000000000000000000000002BB', :f2, 'national-public-resources', 0, 'seed', 1.0)"
            ),
            {"f1": f1, "f2": f2},
        )
    with reqctx.use(reqctx.service("domain-intelligence")):
        dry_res = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=True)
        assert dry_res["merges_recorded"] >= 1
        live_res = clusters.backfill_clusters(plane[1], batch_size=50, dry_run=False)
        assert live_res["merges_recorded"] >= 1
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        cids = conn.execute(
            text("SELECT DISTINCT cluster_id FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
            {"fids": [f1, f2]},
        ).scalars().all()
    assert len(cids) == 1


def test_e_parity_cluster_dup_reset_and_subproject_guard_real_pg(plane):
    """E-parity: different subproject_tokens never mark content_dup, and re-clustering can reset True -> False."""
    _, award = _revisions(plane)
    rev_lot1 = _clone_rev(
        award,
        source_id="js-zfcg",
        source_key="suqian-lot1",
        title="宿迁某医院医疗设备采购项目中标公告采购包1",
        project_code="JSZC-321300-2026-001",
        buyer_name="宿迁市第一人民医院",
        buyer_uscc=None,
        region_code="321300",
        award_amount_val="6770000",
    )
    rev_lot3 = _clone_rev(
        award,
        source_id="js-zfcg",
        source_key="suqian-lot3",
        title="宿迁某医院医疗设备采购项目中标公告采购包3",
        project_code="JSZC-321300-2026-001",
        buyer_name="宿迁市第一人民医院",
        buyer_uscc=None,
        region_code="321300",
        award_amount_val="16870000",
    )
    # Force identical body/simhash payload on both revisions (mirroring same full-table announcement page)
    f3 = _materialize(plane, rev_lot3)[0]["id"]
    f1 = _materialize(plane, rev_lot1)[0]["id"]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        # Must NOT mark lot 1 as content_dup of lot 3 because subproject_token differs (seg:1 vs seg:3).
        dups = dict(
            conn.execute(
                text("SELECT fact_id, is_content_dup FROM dom_project_cluster_members WHERE fact_id = ANY(:fids)"),
                {"fids": [f1, f3]},
            ).all()
        )
        assert dups[f1] is False and dups[f3] is False

        # Simulate stale True in all 4 tables, then verify re-running cluster_notice resets True -> False.
        conn.execute(text("UPDATE dom_notice_canonical_keys SET is_content_dup = true, content_dup_of = :f3 WHERE fact_id = :f1"), {"f1": f1, "f3": f3})
        conn.execute(text("UPDATE dom_project_cluster_members SET is_content_dup = true WHERE fact_id = :f1"), {"f1": f1})
        conn.execute(text("UPDATE dom_award_lines SET is_content_dup = true, is_stage_active = false, is_project_active = false WHERE fact_id = :f1"), {"f1": f1})
        if conn.execute(text("SELECT to_regclass('public.dom_award_brand_lines')")).scalar_one() is not None:
            conn.execute(text("UPDATE dom_award_brand_lines SET is_content_dup = true, is_stage_active = false, is_project_active = false WHERE fact_id = :f1"), {"f1": f1})

        row_f1 = conn.execute(
            text("""
                SELECT f.source_id, f.source_key, v.content, cur.project_id, cur.published_at, cur.published_at_source
                FROM dom_facts f
                JOIN dom_fact_versions v ON v.fact_id = f.id AND v.version = f.current_version
                LEFT JOIN dom_proc_notices_current cur ON cur.fact_id = f.id
                WHERE f.id = :fid
            """),
            {"fid": f1},
        ).mappings().one()
        res = clusters.cluster_notice(
            conn,
            row_f1["content"],
            source_id=row_f1["source_id"],
            source_key=row_f1["source_key"],
            project_id=row_f1["project_id"],
            effective_pub_at=row_f1["published_at"],
            published_at_source=row_f1["published_at_source"] or "observed_fallback",
        )
        assert res["is_content_dup"] is False
        assert bool(conn.execute(text("SELECT is_content_dup FROM dom_notice_canonical_keys WHERE fact_id = :f"), {"f": f1}).scalar_one()) is False
        assert bool(conn.execute(text("SELECT is_content_dup FROM dom_project_cluster_members WHERE fact_id = :f"), {"f": f1}).scalar_one()) is False
        assert bool(conn.execute(text("SELECT bool_or(is_content_dup) FROM dom_award_lines WHERE fact_id = :f"), {"f": f1}).scalar_one()) is False


def test_batch_f4_retender_then_award_cluster_stage_and_procured_history(plane):
    """Batch F4: termination -> re-tender -> newer zero-amount award advances cluster_stage & org_procured_history to 'awarded'."""
    from miaoqia.domain_intelligence.application import award_lines
    from miaoqia.domain_intelligence.application.queries import Queries
    from miaoqia.domain_intelligence.domain.clustering import elect_cluster_representatives
    from miaoqia.kernel import ids

    res = elect_cluster_representatives(
        [
            {
                "fact_id": "ntc_01F4GD000000000000000001",
                "source_id": "csg-ecp",
                "source_tier": 1,
                "notice_type": "termination",
                "completeness_score": 50,
                "has_amount": False,
                "effective_pub_at": datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc),
            },
            {
                "fact_id": "ntc_01F4GD000000000000000002",
                "source_id": "csg-ecp",
                "source_tier": 1,
                "notice_type": "tender",
                "completeness_score": 80,
                "has_amount": True,
                "member_title": "广东电网框架招标(二次招标)招标公告",
                "effective_pub_at": datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc),
            },
            {
                "fact_id": "ntc_01F4GD000000000000000003",
                "source_id": "csg-ecp",
                "source_tier": 1,
                "notice_type": "award",
                "completeness_score": 70,
                "has_amount": False,
                "member_title": "广东电网框架招标中标公告",
                "effective_pub_at": datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc),
            },
        ],
        frozenset({"csg-ecp"}),
    )
    assert res["cluster_stage"] == "awarded"

    _, award = _revisions(plane)
    rev = _clone_rev(
        award,
        source_id="anhui-ggzy-construction",
        source_key="f4-gd-procured",
        title="某电网公司海上风电设备运维框架招标中标公告",
        project_code="GD-F4-2026-001",
        buyer_name="广东电网测试有限责任公司",
        buyer_uscc="91440000MA4W00011X",
        region_code="440100",
        award_amount_val=None,
    )
    aw_fact = _materialize(plane, rev)[0]
    with reqctx.use(reqctx.service("domain-intelligence")):
        clusters.backfill_clusters(plane[1], batch_size=50)
        award_lines.backfill_award_lines(plane[1], batch_size=50)
    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        org_id = ids.new("org")
        conn.execute(
            text("UPDATE dom_award_lines SET buyer_org_id = :oid, buyer_org_ids = ARRAY[:oid]::text[], project_stage = 'announced' WHERE fact_id = :fid"),
            {"oid": org_id, "fid": aw_fact["id"]},
        )
    import dataclasses
    q = Queries(plane[1], plane[3].extractions)
    with reqctx.use(dataclasses.replace(reqctx.service("test"), purpose="object_page")):
        items = q.org_procured_history_lines([org_id], allowed_sources=frozenset({"anhui-ggzy-construction"}))
    assert len(items) == 1
    assert items[0]["notice_type"] == "award"
    assert items[0]["project_stage"] == "awarded"


def test_m41_cross_portal_codeless_mirror_and_buyer_alias(plane):
    """M4.1: cross_portal_codeless_mirror merges codeless cross-portal mirrors with amount/alias match while isolating different lots."""
    from miaoqia.domain_intelligence.application import backfill

    tender, _ = _revisions(plane)
    n1 = _clone_rev(
        tender,
        source_id="shenzhen-ggzy",
        source_key="m41-codeless-a",
        title="深圳市盐田区人民医院智慧医疗信息系统升级建设项目采购公告",
        project_code=None,
        buyer_name="四川大学华西医院",
        buyer_uscc=None,
        region_code="440308",
        budget_val="3250000",
        published_at="2026-11-10T08:00:00Z",
    )
    n2 = _clone_rev(
        tender,
        source_id="national-public-resources",
        source_key="m41-codeless-b",
        title="深圳市盐田区人民医院智慧医疗信息系统升级建设招标公告",
        project_code=None,
        buyer_name="华西医院",
        buyer_uscc=None,
        region_code="100000",
        budget_val="3250000",
        published_at="2026-11-11T08:00:00Z",
    )
    # Explicit 1标段 vs 2标段 codeless notices on same budget & buyer -> MUST stay isolated!
    n_lot1 = _clone_rev(
        tender,
        source_id="shenzhen-ggzy",
        source_key="m41-codeless-lot1",
        title="广州市海珠区智慧水务监测平台采购1标段招标公告",
        project_code=None,
        buyer_name="广州市水务局",
        buyer_uscc=None,
        region_code="440105",
        budget_val="3250000",
        published_at="2026-11-11T08:00:00Z",
    )
    n_diff_lot = _clone_rev(
        tender,
        source_id="guangzhou-ggzy",
        source_key="m41-codeless-lot2",
        title="广州市海珠区智慧水务监测平台采购2标段招标公告",
        project_code=None,
        buyer_name="广州市水务局",
        buyer_uscc=None,
        region_code="440105",
        budget_val="3250000",
        published_at="2026-11-11T08:00:00Z",
    )
    # National mirror with aliased buyer + buyerless provincial codeless mirror with matching amount -> BOTH link & join cluster!
    n3_codeless = _clone_rev(
        tender,
        source_id="national-public-resources",
        source_key="m41-codeless-c",
        title="深圳市盐田区人民医院智慧医疗信息系统升级建设公开招标公告",
        project_code=None,
        buyer_name=None,
        buyer_uscc=None,
        region_code="440300",
        budget_val="3250000",
        published_at="2026-11-12T08:00:00Z",
    )
    f1 = _materialize(plane, n1)[0]
    f2 = _materialize(plane, n2)[0]
    f3 = _materialize(plane, n3_codeless)[0]
    f_lot1 = _materialize(plane, n_lot1)[0]
    f_lot = _materialize(plane, n_diff_lot)[0]

    with reqctx.use(reqctx.service("test")), plane[1].tx() as conn:
        rows = conn.execute(
            text("""
                SELECT m.fact_id, m.cluster_id, m.match_rule, cur.project_id
                FROM dom_project_cluster_members m
                JOIN dom_proc_notices_current cur ON cur.fact_id = m.fact_id
                WHERE m.fact_id = ANY(:fids)
            """),
            {"fids": [f1["id"], f2["id"], f3["id"], f_lot1["id"], f_lot["id"]]},
        ).mappings().all()
    by_fid = {r["fact_id"]: r for r in rows}
    assert by_fid[f1["id"]]["cluster_id"] == by_fid[f2["id"]]["cluster_id"] == by_fid[f3["id"]]["cluster_id"]
    assert by_fid[f1["id"]]["project_id"] == by_fid[f2["id"]]["project_id"] == by_fid[f3["id"]]["project_id"]
    assert by_fid[f3["id"]]["match_rule"] == "cross_portal_codeless_mirror"
    assert by_fid[f_lot["id"]]["cluster_id"] != by_fid[f_lot1["id"]]["cluster_id"]
    assert by_fid[f_lot["id"]]["project_id"] != by_fid[f_lot1["id"]]["project_id"]


def test_ws3_batch_serial_code_coherence_prevents_overmerge():
    """WS3: pp_01M9F0ZCFPXCFQS2X4MDEQ1CZH pattern — daily batch serial QJCSZ20261209012 must not merge unrelated MRO tenders."""
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match
    from miaoqia.sdk.fingerprint import ProjectCodeEntropyAndCoherencePolicy, normalize_project_code

    code_norm, _, _, is_he = normalize_project_code("QJCSZ20261209012")
    assert code_norm == "QJCSZ20261209012"
    assert is_he is False
    assert ProjectCodeEntropyAndCoherencePolicy.is_batch_serial_code(code_norm) is True

    base = {
        "source_id": "chnenergy-ecp",
        "source_tier": 1,
        "scope": "main",
        "region_code": "110100",
        "province_prefix": "11",
        "code_norm": code_norm,
        "code_base_norm": code_norm,
        "subproject_token": None,
        "code_high_entropy": is_he,
        "buyer_equiv_key": "name:某能源集团物资采购中心",
        "buyer_name_norm": "某能源集团物资采购中心",
        "body_simhash": 0,
        "effective_pub_at": "2026-12-09T00:00:00Z",
    }
    hoist_tender = {
        **base,
        "fact_id": "ntc_01WS30000000000000000001",
        "stage_bucket": "opportunity",
        "core_title_norm": "手拉葫芦一批物资采购",
        "procurement_category": "goods",
        "body_sha256": "1" * 64,
        "body_simhash": 0x1111111111111111,
    }
    poe_switch = {
        **base,
        "fact_id": "ntc_01WS30000000000000000002",
        "stage_bucket": "opportunity",
        "core_title_norm": "工业PoE交换机网络设备采购",
        "procurement_category": "it_software",
        "body_sha256": "2" * 64,
        "body_simhash": 0x2222222222222222,
    }
    coal_ref = {
        **base,
        "fact_id": "ntc_01WS30000000000000000003",
        "stage_bucket": "opportunity",
        "core_title_norm": "煤质标准物质检定样品采购",
        "procurement_category": "goods",
        "body_sha256": "3" * 64,
        "body_simhash": 0x4444444444444444,
    }
    hoist_award = {
        **base,
        "fact_id": "ntc_01WS30000000000000000004",
        "stage_bucket": "award",
        "core_title_norm": "手拉葫芦一批物资采购结果",
        "procurement_category": "goods",
        "body_sha256": "4" * 64,
        "body_simhash": 0x8888888888888888,
        "effective_pub_at": "2026-12-12T00:00:00Z",
    }
    # Unrelated MRO tenders sharing QJCSZ20261209012 MUST NOT merge.
    assert evaluate_cluster_match(hoist_tender, poe_switch) is None
    assert evaluate_cluster_match(hoist_tender, coal_ref) is None
    # Same-subject tender + award sharing QJCSZ20261209012 MUST still merge.
    assert evaluate_cluster_match(hoist_tender, hoist_award) == (2, "buyer_code_exact", 0.96)


def test_ws3b_simhash_and_buyer_title_dice_block_inline_batch_code_collisions():
    from miaoqia.domain_intelligence.domain.clustering import evaluate_cluster_match

    base = {
        "source_id": "china-tender-soe",
        "source_tier": 3,
        "scope": "public",
        "region_code": "630000",
        "province_prefix": "63",
        "code_norm": "CGXM-SD10070250-2026120132",
        "code_base_norm": "CGXM-SD10070250-2026120132",
        "code_high_entropy": True,
        "buyer_equiv_key": "name:青海发投碱业有限公司",
        "buyer_name_norm": "青海发投碱业有限公司",
        "stage_bucket": "opportunity",
        "effective_pub_at": "2026-12-10T00:00:00Z",
    }
    hoist = {
        **base,
        "fact_id": "ntc_01WS3B000000000000000001",
        "core_title_norm": "青海发投碱业有限公司关于中盐青碱qjcsz20261209012手板葫芦采购项目",
        "title_stem_len": 38,
        "body_sha256": "a" * 64,
        "body_simhash": 0x1111111111111111,
    }
    rubber = {
        **base,
        "fact_id": "ntc_01WS3B000000000000000002",
        "core_title_norm": "青海发投碱业有限公司关于中盐青碱qjcsz20261209012胶皮采购项目",
        "title_stem_len": 36,
        "body_sha256": "b" * 64,
        "body_simhash": 0x1111111111111113,  # hamming == 1 (near dup!)
    }
    # Even with Hamming=1 and exact same hyphenated requisition code, unrelated subjects MUST NOT merge.
    assert evaluate_cluster_match(hoist, rubber) is None

    # Tier 3 buyer_title_dice (no code) must also reject when inline batch prefix is stripped.
    no_code_a = {**hoist, "code_norm": None, "code_base_norm": None, "code_high_entropy": False, "body_simhash": 0x1111111111111111}
    no_code_b = {**rubber, "code_norm": None, "code_base_norm": None, "code_high_entropy": False, "body_simhash": 0xF0F0F0F0F0F0F0F0}
    assert evaluate_cluster_match(no_code_a, no_code_b) is None




