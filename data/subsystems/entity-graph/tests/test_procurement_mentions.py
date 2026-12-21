"""Public procurement organization mention harvesting tests with real PostgreSQL."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from miaoqia.domain_intelligence import api as domain_api
from miaoqia.entity_graph import MIGRATIONS, module as entity_graph_module
from miaoqia.entity_graph.api.procurement_mentions import (
    MAX_ORG_NAME_BYTES,
    ORG_ID_RE,
    OrganizationProfileReader,
    SOURCE_COVERAGE,
    get_public_org_profile,
    harvest_procurement_notice,
    list_public_org_mentions,
    normalize_org_name,
    profile_key_for,
    public_org_id_for,
)
from miaoqia.entity_graph.application.procurement_mentions import ProcurementMentionHarvester
from miaoqia.entity_graph.domain.procurement_mentions import (
    clean_org_name,
    extract_procurement_org_mentions,
    split_consortium_orgs,
)
from miaoqia.kernel import db, ids, reqctx
from miaoqia.kernel.runtime import Env

WRITER = reqctx.service("procurement-mentions-test")

USCC_A = "91330881MA28F1234X"
USCC_B = "91130000104365226A"
USCC_LINKED = "91000000000000000K"


def _org(name: str, *, uscc: str | None = None, ev: str | None = None) -> dict:
    ref = ev or ids.new("ev")
    out: dict = {
        "name_raw": name,
        "prov": {"evidence_ref": ref, "method": "rule", "confidence": 0.95},
    }
    if uscc is not None:
        out["uscc"] = uscc
        out["uscc_prov"] = {"evidence_ref": ids.new("ev"), "method": "rule", "confidence": 0.95}
    return out


def _notice_base(*, notice_type: str, fact_id: str | None = None, version: int = 1,
                 observed_at: str = "2026-11-20T01:00:00Z",
                 recorded_at: str = "2026-11-20T01:05:00Z") -> dict:
    return {
        "id": fact_id or ids.new("ntc"),
        "version": version,
        "notice_type": notice_type,
        "observed_at": observed_at,
        "recorded_at": recorded_at,
        "lots": [{"lot_key": "1"}],
    }


def test_domain_normalization_and_profile_keys():
    assert normalize_org_name("  联硕电脑（重庆）　有限公司 ") == "联硕电脑(重庆)有限公司"
    assert normalize_org_name("联硕电脑（重庆）有限公司") == "联硕电脑(重庆)有限公司"
    assert profile_key_for("联硕电脑（重庆）有限公司", USCC_A) == (f"uscc:{USCC_A}", "uscc")
    assert profile_key_for("联硕电脑（重庆）有限公司", None) == ("name:联硕电脑(重庆)有限公司", "name_only")
    with pytest.raises(ValueError):
        profile_key_for("某公司", "BAD_USCC")


def test_domain_extraction_skips_missing_evidence_and_invalid_uscc():
    fact = _notice_base(notice_type="award")
    fact["buyer"] = {"name_raw": "无证据采购人", "prov": {}}  # missing evidence_ref -> skip
    fact["agency"] = _org("合规代理机构", uscc="INVALID")   # invalid USCC -> keep mention with uscc=None
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            {"stage": "opening", "bidder": _org("开标记录方")},  # opening not in mention roles -> skip
            {"stage": "award", "is_winner": True, "bidder": _org("中标公司甲", uscc=USCC_A)},
        ],
    }]
    mentions = extract_procurement_org_mentions(fact, source_id="official-ccgp")
    assert [(m.role, m.name_raw, m.uscc, m.field_path) for m in mentions] == [
        ("agency", "合规代理机构", None, "/agency"),
        ("winner", "中标公司甲", USCC_A, "/lots/0/bid_results/1/bidder"),
    ]


def test_domain_extraction_never_misclassifies_shortlist_non_winner_or_candidate_winner():
    fact = _notice_base(notice_type="award")
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            # Framework shortlist must NEVER become role="winner"
            {
                "stage": "award",
                "result_kind": "framework_shortlist",
                "is_winner": False,
                "bidder": _org("框架入围单位A", uscc=USCC_A),
                "consortium_members": [_org("入围联合体成员")],
            },
            # Unsuccessful award bidder (is_winner=False) must NEVER become role="winner"
            {
                "stage": "award",
                "is_winner": False,
                "bidder": _org("未中标单位B"),
            },
            # Malformed candidate marked is_winner=True must NEVER become role="winner" or "candidate"
            {
                "stage": "candidate",
                "is_winner": True,
                "bidder": _org("畸形候选单位C"),
            },
            # Valid candidate (is_winner omitted or False)
            {
                "stage": "candidate",
                "rank": 1,
                "bidder": _org("合规候选单位D"),
            },
            # Valid contract award winner
            {
                "stage": "award",
                "result_kind": "contract_award",
                "is_winner": True,
                "bidder": _org("真实中标单位E", uscc=USCC_B),
            },
        ],
    }]
    mentions = extract_procurement_org_mentions(fact, source_id="official-ccgp")
    assert [(m.role, m.name_raw, m.uscc) for m in mentions] == [
        ("candidate", "合规候选单位D", None),
        ("winner", "真实中标单位E", USCC_B),
    ]


@pytest.fixture
def ent_db(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    try:
        yield database, dsns
    finally:
        database.close()


def test_migration_upgrade_and_harvest_roles(ent_db):
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert int(head) >= 2

        buyer_ev = ids.new("ev")
        winner_ev = ids.new("ev")
        member_ev = ids.new("ev")
        award_fact = _notice_base(notice_type="award", observed_at="2026-11-20T02:00:00Z")
        award_fact["buyer"] = _org("江山市水务有限公司", ev=buyer_ev)
        award_fact["agency"] = _org("浙江招标代理有限公司")
        award_fact["project_owner"] = _org("江山市建设业主单位")
        award_fact["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": _org("新兴铸管股份有限公司", uscc=USCC_B, ev=winner_ev),
                "consortium_members": [_org("江苏移动信息系统集成有限公司", ev=member_ev)],
            }],
        }]

        cand_fact = _notice_base(notice_type="candidate", observed_at="2026-11-21T02:00:00Z")
        cand_fact["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "candidate",
                "rank": 1,
                "bidder": _org("候选供应商有限公司"),
            }],
        }]

        contract_fact = _notice_base(notice_type="contract", observed_at="2026-11-22T02:00:00Z")
        contract_fact["buyer"] = _org("江山市水务有限公司")
        contract_fact["contract"] = {
            "id": ids.new("ctr"),
            "supplier": _org("新兴铸管股份有限公司", uscc=USCC_B),
            "amount": {"value": "3186000", "currency": "CNY", "prov": {"evidence_ref": ids.new("ev"), "method": "rule", "confidence": 0.95}},
        }

        m_award = harvest_procurement_notice(conn, award_fact, source_id="official-qzygjy")
        m_cand = harvest_procurement_notice(conn, cand_fact, source_id="official-qzygjy")
        m_contract = harvest_procurement_notice(conn, contract_fact, source_id="official-qzygjy")

        assert len(m_award) == 5
        assert len(m_cand) == 1 and m_cand[0].role == "candidate"
        assert len(m_contract) == 2 and {m.role for m in m_contract} == {"buyer", "supplier"}

        # Check profiles
        winner_profile = get_public_org_profile(conn, uscc=USCC_B)
        assert winner_profile is not None
        assert winner_profile.profile_key == f"uscc:{USCC_B}"
        assert winner_profile.identity_basis == "uscc"
        assert winner_profile.source_coverage == SOURCE_COVERAGE
        assert winner_profile.mention_count == 2  # 1 winner + 1 contract supplier
        assert winner_profile.award_count == 2
        assert winner_profile.buyer_count == 0
        assert winner_profile.first_seen_at == datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)
        assert winner_profile.last_seen_at == datetime(2026, 11, 22, 2, 0, tzinfo=timezone.utc)
        assert winner_profile.linked_org_id is None

        buyer_profile = get_public_org_profile(conn, name="江山市水务有限公司")
        assert buyer_profile is not None
        assert buyer_profile.profile_key == "name:江山市水务有限公司"
        assert buyer_profile.identity_basis == "name_only"
        assert buyer_profile.mention_count == 2
        assert buyer_profile.buyer_count == 2
        assert buyer_profile.award_count == 0

        # Check mention listing and exact evidence/field_path preservation
        winner_mentions = list_public_org_mentions(conn, uscc=USCC_B, role="winner")
        assert len(winner_mentions) == 1
        assert winner_mentions[0].evidence_ref == winner_ev
        assert winner_mentions[0].field_path == "/lots/0/bid_results/0/bidder"

        member_mentions = list_public_org_mentions(conn, name="江苏移动信息系统集成有限公司", role="consortium_member")
        assert len(member_mentions) == 1
        assert member_mentions[0].evidence_ref == member_ev
        assert member_mentions[0].field_path == "/lots/0/bid_results/0/consortium_members/0"

        cand_mentions = list_public_org_mentions(conn, role="candidate")
        assert len(cand_mentions) == 1 and cand_mentions[0].name_raw == "候选供应商有限公司"

        # Multi-lot single notice: winning 3 lots in 1 fact still counts 1 distinct fact award!
        lot3_fact = _notice_base(notice_type="award", observed_at="2026-11-23T02:00:00Z")
        lot3_fact["lots"] = [
            {
                "lot_key": str(idx + 1),
                "bid_results": [{
                    "stage": "award",
                    "is_winner": True,
                    "bidder": _org("新兴铸管股份有限公司", uscc=USCC_B),
                }],
            }
            for idx in range(3)
        ]
        harvest_procurement_notice(conn, lot3_fact, source_id="official-qzygjy")
        refreshed = get_public_org_profile(conn, uscc=USCC_B)
        assert refreshed.mention_count == 5
        assert refreshed.award_count == 3  # 1 award + 1 supplier + 1 multi-lot award fact


def test_replay_is_strictly_idempotent_and_never_double_counts(ent_db):
    database, _ = ent_db
    fact = _notice_base(notice_type="award", observed_at="2026-11-20T05:00:00Z")
    fact["buyer"] = _org("回放采购人有限公司")
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("回放中标人有限公司", uscc=USCC_A),
        }],
    }]

    with reqctx.use(WRITER), database.tx() as conn:
        harvest_procurement_notice(conn, fact, source_id="official-ccgp")
        harvest_procurement_notice(conn, fact, source_id="official-ccgp")
        harvest_procurement_notice(conn, fact, source_id="official-ccgp")

        p_winner = get_public_org_profile(conn, uscc=USCC_A)
        p_buyer = get_public_org_profile(conn, name="回放采购人有限公司")
        assert p_winner is not None and p_winner.mention_count == 1 and p_winner.award_count == 1
        assert p_buyer is not None and p_buyer.mention_count == 1 and p_buyer.buyer_count == 1


def test_uscc_and_name_only_profiles_never_silently_merge(ent_db):
    database, _ = ent_db
    shared_name = "同名科技（杭州）有限公司"

    fact_with_uscc_a = _notice_base(notice_type="award", observed_at="2026-11-20T01:00:00Z")
    fact_with_uscc_a["lots"] = [{
        "lot_key": "1",
        "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org(shared_name, uscc=USCC_A)}],
    }]

    fact_without_uscc = _notice_base(notice_type="award", observed_at="2026-11-21T01:00:00Z")
    fact_without_uscc["lots"] = [{
        "lot_key": "1",
        "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org("同名科技(杭州)有限公司")}],
    }]

    fact_with_uscc_b = _notice_base(notice_type="award", observed_at="2026-11-22T01:00:00Z")
    fact_with_uscc_b["lots"] = [{
        "lot_key": "1",
        "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org(shared_name, uscc=USCC_B)}],
    }]

    with reqctx.use(WRITER), database.tx() as conn:
        harvest_procurement_notice(conn, fact_with_uscc_a, source_id="official-ccgp")
        harvest_procurement_notice(conn, fact_without_uscc, source_id="official-ccgp")
        harvest_procurement_notice(conn, fact_with_uscc_b, source_id="official-ccgp")

        p_a = get_public_org_profile(conn, uscc=USCC_A)
        p_b = get_public_org_profile(conn, uscc=USCC_B)
        p_name = get_public_org_profile(conn, name=shared_name)

        assert p_a is not None and p_a.identity_basis == "uscc" and p_a.mention_count == 1
        assert p_b is not None and p_b.identity_basis == "uscc" and p_b.mention_count == 1
        assert p_name is not None and p_name.identity_basis == "name_only" and p_name.mention_count == 1
        assert len({p_a.profile_key, p_b.profile_key, p_name.profile_key}) == 3


def test_linked_org_id_links_only_on_exact_cn_uscc_and_never_mutates_ent_organizations(ent_db):
    database, _ = ent_db
    org_id = ids.new("org")
    ogr_id = ids.new("ogr")
    org_name = "权威登记企业有限公司"

    with reqctx.use(WRITER), database.tx() as conn:
        # Seed one confirmed registration in ent_organizations.
        conn.execute(text("""
            INSERT INTO ent_organizations (org_id, identifier_namespace, identifier_value, fact_id, source_id, source_key)
            VALUES (:org_id, 'cn-uscc', :uscc, :fact_id, 'official-reg', 'reg-1')
        """), {"org_id": org_id, "uscc": USCC_LINKED, "fact_id": ogr_id})
        conn.execute(text("""
            INSERT INTO ent_organization_versions (
                org_id, version, fact_version, recorded_at, name, revision_ref, snapshot_ref,
                raw_sha256, name_evidence_ref, identifier_path, identifier_evidence_ref
            ) VALUES (
                :org_id, 1, 1, now(), :name, :exr, :snp,
                :sha, :name_ev, '/uscc', :id_ev
            )
        """), {
            "org_id": org_id,
            "name": org_name,
            "exr": ids.new("exr"),
            "snp": ids.new("snp"),
            "sha": "sha256:" + "a" * 64,
            "name_ev": ids.new("ev"),
            "id_ev": ids.new("ev"),
        })

        # Harvest notice with exact matching cn-uscc -> MUST link to org_id.
        f_uscc = _notice_base(notice_type="award", observed_at="2026-11-22T01:00:00Z")
        f_uscc["lots"] = [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org(org_name, uscc=USCC_LINKED)}],
        }]
        harvest_procurement_notice(conn, f_uscc, source_id="official-ccgp")

        # Harvest notice with identical name but NO USCC -> MUST NOT link by name alone!
        f_name_only = _notice_base(notice_type="award", observed_at="2026-11-22T02:00:00Z")
        f_name_only["buyer"] = _org(org_name)
        harvest_procurement_notice(conn, f_name_only, source_id="official-ccgp")

        p_uscc = get_public_org_profile(conn, uscc=USCC_LINKED)
        p_name = get_public_org_profile(conn, name=org_name)
        assert p_uscc is not None and p_uscc.linked_org_id == org_id
        assert p_name is not None and p_name.linked_org_id is None

        # Confirm ent_organizations was neither added to nor altered.
        rows = conn.execute(text("SELECT org_id, fact_id, identifier_value FROM ent_organizations")).all()
        assert rows == [(org_id, ogr_id, USCC_LINKED)]


def test_multiversion_harvest_never_double_counts_and_cleans_removed_profiles(ent_db):
    database, _ = ent_db
    shared_fact_id = ids.new("ntc")

    # Notice 1 (v1): buyer = 持续采购人, winner_1 = 持续中标人(USCC_A), winner_2 = 旧中标人(USCC_B), agency = 旧代理
    v1 = _notice_base(
        notice_type="award",
        fact_id=shared_fact_id,
        version=1,
        observed_at="2026-11-20T01:00:00Z",
        recorded_at="2026-11-20T01:05:00Z",
    )
    v1["buyer"] = _org("持续采购人有限公司")
    v1["agency"] = _org("旧代理机构有限公司")
    v1["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("持续中标人有限公司", uscc=USCC_A)},
            {"stage": "award", "is_winner": True, "bidder": _org("旧中标人有限公司", uscc=USCC_B)},
        ],
    }]

    # Notice 1 (v2): keeps 持续采购人 & 持续中标人(USCC_A), removes 旧中标人(USCC_B) & 旧代理, adds 新代理
    v2 = _notice_base(
        notice_type="award",
        fact_id=shared_fact_id,
        version=2,
        observed_at="2026-11-20T01:00:00Z",
        recorded_at="2026-11-21T02:00:00Z",
    )
    v2["buyer"] = _org("持续采购人有限公司")
    v2["agency"] = _org("新代理机构有限公司")
    v2["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("持续中标人有限公司", uscc=USCC_A)},
        ],
    }]

    with reqctx.use(WRITER), database.tx() as conn:
        harvest_procurement_notice(conn, v1, source_id="official-ccgp")
        assert get_public_org_profile(conn, uscc=USCC_A).award_count == 1
        assert get_public_org_profile(conn, uscc=USCC_B).award_count == 1
        assert get_public_org_profile(conn, name="旧代理机构有限公司").mention_count == 1

        # Harvest v2 -> surviving orgs must stay at count 1 (NO double counting), removed orgs deleted!
        harvest_procurement_notice(conn, v2, source_id="official-ccgp")

        p_kept_winner = get_public_org_profile(conn, uscc=USCC_A)
        p_kept_buyer = get_public_org_profile(conn, name="持续采购人有限公司")
        p_new_agency = get_public_org_profile(conn, name="新代理机构有限公司")
        assert p_kept_winner is not None and p_kept_winner.mention_count == 1 and p_kept_winner.award_count == 1
        assert p_kept_buyer is not None and p_kept_buyer.mention_count == 1 and p_kept_buyer.buyer_count == 1
        assert p_new_agency is not None and p_new_agency.mention_count == 1
        assert get_public_org_profile(conn, uscc=USCC_B) is None
        assert get_public_org_profile(conn, name="旧代理机构有限公司") is None

        # Out-of-order replay of v1 after v2 must NOT rewind or double-count!
        harvest_procurement_notice(conn, v1, source_id="official-ccgp")
        assert get_public_org_profile(conn, uscc=USCC_A).award_count == 1
        assert get_public_org_profile(conn, uscc=USCC_B) is None
        assert get_public_org_profile(conn, name="旧代理机构有限公司") is None


def test_disputed_org_in_conflicts_is_not_linked(ent_db):
    database, _ = ent_db
    org_id = ids.new("org")
    ogr_id = ids.new("ogr")
    contender_id = ids.new("ogr")

    with reqctx.use(WRITER), database.tx() as conn:
        conn.execute(text("""
            INSERT INTO ent_organizations (org_id, identifier_namespace, identifier_value, fact_id, source_id, source_key)
            VALUES (:org_id, 'cn-uscc', :uscc, :fact_id, 'official-reg', 'reg-disputed')
        """), {"org_id": org_id, "uscc": USCC_LINKED, "fact_id": ogr_id})
        conn.execute(text("""
            INSERT INTO ent_organization_conflicts (org_id, contender_fact_id, contender_fact_version)
            VALUES (:org_id, :contender_id, 1)
        """), {"org_id": org_id, "contender_id": contender_id})

        fact = _notice_base(notice_type="award", observed_at="2026-11-22T01:00:00Z")
        fact["lots"] = [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org("争议企业有限公司", uscc=USCC_LINKED)}],
        }]
        harvest_procurement_notice(conn, fact, source_id="official-ccgp")

        profile = get_public_org_profile(conn, uscc=USCC_LINKED)
        assert profile is not None
        assert profile.linked_org_id is None


class _FakeFacts:
    def __init__(self, facts_by_key: dict[tuple[str, int], dict]):
        self._facts = facts_by_key
        self.calls: list[tuple[str, domain_api.Basis, int | None]] = []

    def get_fact(self, fact_id: str, basis: domain_api.Basis, *, version: int | None = None):
        self.calls.append((fact_id, basis, version))
        if version is None:
            return None
        fact = self._facts.get((fact_id, version))
        return domain_api.FactRead(basis=basis, fact=fact) if fact is not None else None


def _fact_upserted_envelope(
    *,
    fact_id: str,
    fact_version: int = 1,
    info_domain: str = "INF-PROC",
    object_type: str = "tendering.notice",
    rights_tags: list[str] | None = None,
    source: str = "miaoqia/domain-intelligence",
    zone: str = reqctx.PUBLIC,
) -> dict:
    return {
        "specversion": "1.0",
        "id": ids.new("evt"),
        "source": source,
        "type": domain_api.FACT_UPSERTED,
        "subject": fact_id,
        "time": "2026-11-23T00:00:00Z",
        "datacontenttype": "application/json",
        "miaoqiazone": zone,
        "data": {
            "info_domain": info_domain,
            "fact_id": fact_id,
            "fact_version": fact_version,
            "object_type": object_type,
            "schema_version": "1.2.0",
            "snapshot_ref": ids.new("snp"),
            "revision_ref": ids.new("exr"),
            "changed_fields": ["/title"],
            "rights_tags": rights_tags if rights_tags is not None else ["public:official-qzygjy"],
        },
    }


def test_harvester_processes_fact_upserted_and_is_idempotent_on_replay(ent_db):
    database, _ = ent_db
    fact_id = ids.new("ntc")
    fact = _notice_base(notice_type="award", fact_id=fact_id, version=2, observed_at="2026-11-23T01:00:00Z")
    fact["buyer"] = _org("衢州采购人有限公司")
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("消费链路中标有限公司", uscc=USCC_A),
        }],
    }]
    fake_facts = _FakeFacts({(fact_id, 2): fact})
    harvester = ProcurementMentionHarvester(fake_facts)
    env = _fact_upserted_envelope(fact_id=fact_id, fact_version=2, rights_tags=["public:official-qzygjy"])

    with reqctx.use(WRITER), database.tx() as conn:
        harvester.on_fact_upserted(conn, env)
        harvester.on_fact_upserted(conn, env)  # replay must stay strictly idempotent

        assert fake_facts.calls == [
            (fact_id, domain_api.Basis("current"), 2),
            (fact_id, domain_api.Basis("current"), 2),
        ]
        winner = get_public_org_profile(conn, uscc=USCC_A)
        buyer = get_public_org_profile(conn, name="衢州采购人有限公司")
        assert winner is not None and winner.mention_count == 1 and winner.award_count == 1
        assert buyer is not None and buyer.mention_count == 1 and buyer.buyer_count == 1
        mentions = list_public_org_mentions(conn, uscc=USCC_A, role="winner")
        assert len(mentions) == 1 and mentions[0].source_id == "official-qzygjy"

        # Fallback source_id="unknown" when no public:<source_id> tag is present.
        fact2_id = ids.new("ntc")
        fact2 = _notice_base(notice_type="award", fact_id=fact2_id, version=1)
        fact2["buyer"] = _org("无前缀标签采购人")
        fake_facts._facts[(fact2_id, 1)] = fact2
        harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=fact2_id, fact_version=1, rights_tags=["corpus:sample"]))
        m2 = list_public_org_mentions(conn, name="无前缀标签采购人", role="buyer")
        assert len(m2) == 1 and m2[0].source_id == "unknown"

        # Missing fact must raise LookupError so the consumer retries.
        missing_env = _fact_upserted_envelope(fact_id=ids.new("ntc"), fact_version=1)
        with pytest.raises(LookupError):
            harvester.on_fact_upserted(conn, missing_env)


def test_harvester_ignores_non_procurement_events_and_rejects_bad_source(ent_db):
    database, _ = ent_db
    fake_facts = _FakeFacts({})
    harvester = ProcurementMentionHarvester(fake_facts)

    with reqctx.use(WRITER), database.tx() as conn:
        # INF-ORG registration -> clean no-op
        harvester.on_fact_upserted(
            conn,
            _fact_upserted_envelope(fact_id=ids.new("ogr"), info_domain="INF-ORG", object_type="organization.registration"),
        )
        # INF-PROC procurement_project -> clean no-op
        harvester.on_fact_upserted(
            conn,
            _fact_upserted_envelope(fact_id=ids.new("pp"), info_domain="INF-PROC", object_type="tendering.procurement_project"),
        )
        assert fake_facts.calls == []
        assert conn.execute(text("SELECT count(*) FROM ent_public_org_mentions")).scalar_one() == 0

        # Non-public zone or wrong source must fail closed.
        with pytest.raises(ValueError):
            harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=ids.new("ntc"), zone="tenant"))
        with pytest.raises(ValueError):
            harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=ids.new("ntc"), source="miaoqia/evidence"))


def test_module_registers_procurement_mentions_consumer_only_on_data_consumer(ent_db):
    database, _ = ent_db
    factory_calls = 0

    def facts_factory():
        nonlocal factory_calls
        factory_calls += 1
        return _FakeFacts({})

    mod = entity_graph_module(facts_factory)
    assert mod.consumers is not None

    # Non-consumer roles must NOT invoke facts_factory or return consumers.
    for role in ("data-api", "data-workflow-worker"):
        env = Env(role=role, brokers="127.0.0.1:9092", db=database, subsystem="entity-graph")
        assert mod.consumers(env) == []
    assert factory_calls == 0

    # data-consumer role registers the procurement-mentions consumer on public.domain.
    consumer_env = Env(role="data-consumer", brokers="127.0.0.1:9092", db=database, subsystem="entity-graph")
    consumers = mod.consumers(consumer_env)
    assert factory_calls == 1
    assert len(consumers) == 1
    assert consumers[0].name == "entity-graph.procurement-mentions"
    assert consumers[0].subsystem == "entity-graph"
    assert consumers[0].topics == [domain_api.TOPIC]
    assert set(consumers[0].handlers) == {domain_api.FACT_UPSERTED, domain_api.FACT_RETRACTED}

    # Default module() without facts factory keeps backward compatibility.
    default_mod = entity_graph_module()
    assert default_mod.consumers is not None
    assert default_mod.consumers(consumer_env) == []


def test_oversized_org_names_are_skipped_without_hitting_pg_btree_limit(ent_db):
    """Org names exceeding MAX_ORG_NAME_BYTES (1024B) must never trigger PG B-tree 2704B errors."""
    database, _ = ent_db
    # ~3,450 UTF-8 bytes — exceeds PostgreSQL's 2704-byte B-tree v4 maximum row size.
    oversized_buyer = "超长采购人段落" * 165
    oversized_agency = "超长代理机构段落" * 150
    assert len(oversized_buyer.encode("utf-8")) > 3400
    assert len(oversized_agency.encode("utf-8")) > 3400

    # Pure domain guard: profile_key_for rejects oversized name_only keys.
    with pytest.raises(ValueError, match=str(MAX_ORG_NAME_BYTES)):
        profile_key_for(oversized_buyer, None)

    fact = _notice_base(notice_type="award", version=1)
    fact["buyer"] = _org(oversized_buyer)
    fact["agency"] = _org(oversized_agency, uscc=USCC_B)
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [
            {"stage": "award", "result_kind": "contract_award", "is_winner": True, "bidder": _org("正常中标有限公司", uscc=USCC_A)},
        ],
    }]

    extracted = extract_procurement_org_mentions(fact, source_id="national-public-resources")
    assert [(m.role, m.name_raw) for m in extracted] == [("winner", "正常中标有限公司")]

    with reqctx.use(WRITER), database.tx() as conn:
        persisted = harvest_procurement_notice(conn, fact, source_id="national-public-resources")
        assert len(persisted) == 1
        assert persisted[0].role == "winner"

        # Valid winner is stored; oversized buyer/agency were skipped cleanly.
        winner = get_public_org_profile(conn, uscc=USCC_A)
        assert winner is not None and winner.display_name == "正常中标有限公司" and winner.award_count == 1
        assert get_public_org_profile(conn, uscc=USCC_B) is None

        # Read-side queries with oversized name must return empty without hitting PG index limits.
        assert get_public_org_profile(conn, name=oversized_buyer) is None
        assert list_public_org_mentions(conn, name=oversized_buyer) == []

        # Notice containing ONLY oversized org names must be a clean no-op (no PG error).
        only_oversized = _notice_base(notice_type="tender", version=1)
        only_oversized["buyer"] = _org(oversized_buyer)
        assert harvest_procurement_notice(conn, only_oversized, source_id="national-public-resources") == []


def test_migration_0004_backfills_public_org_id_bit_for_bit_with_python(pg_factory):
    """PostgreSQL 0004 sha256->Crockford32 backfill must match Python public_org_id_for() bit-for-bit."""
    from alembic import command
    from alembic.config import Config

    dsns = pg_factory()
    cfg = Config()
    cfg.set_main_option("script_location", MIGRATIONS)
    cfg.set_main_option("sqlalchemy.url", dsns["owner"].replace("postgresql://", "postgresql+psycopg://", 1))
    command.upgrade(cfg, "0003")

    db_owner = db.Database(dsns["owner"])
    try:
        with reqctx.use(WRITER), db_owner.tx() as conn:
            now = datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)
            conn.execute(
                text("""
                    INSERT INTO ent_public_org_profiles(
                        profile_key, identity_basis, display_name, name_norm, uscc,
                        source_coverage, mention_count, award_count, buyer_count,
                        first_seen_at, last_seen_at, linked_org_id
                    ) VALUES
                        (:pk1, 'uscc', '华为技术有限公司', '华为技术有限公司', :uscc1, 'public_procurement_notice', 3, 2, 0, :ts, :ts, NULL),
                        (:pk2, 'name_only', '杭州市财政局', '杭州市财政局', NULL, 'public_procurement_notice', 5, 0, 5, :ts, :ts, NULL)
                """),
                {"pk1": f"uscc:{USCC_A}", "uscc1": USCC_A, "pk2": "name:杭州市财政局", "ts": now},
            )
    finally:
        db_owner.close()

    # Now upgrade 0003 -> 0004 via db.migrate.
    db.migrate(dsns["owner"], MIGRATIONS)
    database = db.Database(dsns["app"])
    try:
        with reqctx.use(WRITER), database.tx() as conn:
            rows = conn.execute(
                text("SELECT profile_key, public_org_id FROM ent_public_org_profiles ORDER BY profile_key ASC")
            ).all()
            assert len(rows) == 2
            for pkey, db_org_id in rows:
                assert ORG_ID_RE.fullmatch(db_org_id)
                assert db_org_id == public_org_id_for(pkey)
    finally:
        database.close()


def test_organization_profile_reader_lookup_sources_mentions_and_aliases(ent_db):
    database, _ = ent_db
    reader = OrganizationProfileReader(database)

    with reqctx.use(WRITER), database.tx() as conn:
        # Insert an active canonical org alias row to test DB alias expansion as well.
        conn.execute(
            text("""
                INSERT INTO ent_canonical_aliases(entity_kind, canonical_key, canonical_name, alias_raw, alias_norm, origin, status)
                VALUES ('org', '杭州市第一人民医院', '杭州市第一人民医院', '市一医院', '市一医院', 'curated_yaml', 'active')
            """)
        )

        linked_id = ids.new("org")
        conn.execute(text("""
            INSERT INTO ent_organizations (org_id, identifier_namespace, identifier_value, fact_id, source_id, source_key)
            VALUES (:org_id, 'cn-uscc', :uscc, :fact_id, 'official-reg', 'reg-reader-1')
        """), {"org_id": linked_id, "uscc": USCC_A, "fact_id": ids.new("ogr")})

        f1_id = ids.new("ntc")
        f1 = _notice_base(notice_type="award", fact_id=f1_id, version=1, observed_at="2026-11-10T01:00:00Z", recorded_at="2026-11-10T01:05:00Z")
        f1["buyer"] = _org("杭州市第一人民医院")
        f1["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": _org("华为技术有限公司", uscc=USCC_A),
            }],
        }]
        harvest_procurement_notice(conn, f1, source_id="zhejiang-zfcg")

        f2_id = ids.new("ntc")
        f2 = _notice_base(notice_type="award", fact_id=f2_id, version=1, observed_at="2026-11-20T01:00:00Z", recorded_at="2026-11-20T01:05:00Z")
        f2["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": _org("华为技术有限公司", uscc=USCC_A),
            }],
        }]
        harvest_procurement_notice(conn, f2, source_id="ccgp-national")

        # Confirmed registry table must remain untouched by procurement mentions (only the 1 seeded row).
        assert conn.execute(text("SELECT count(*) FROM ent_organizations")).scalar_one() == 1

    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        # Lookup by public_org_id and linked_org_id
        by_pub = reader.get_profile_by_id(public_org_id_for(f"uscc:{USCC_A}"))
        by_linked = reader.get_profile_by_id(linked_id)
        assert by_pub is not None and by_linked is not None
        assert by_pub.profile_key == by_linked.profile_key == f"uscc:{USCC_A}"
        assert by_pub.canonical_org_id == linked_id

        # profile_sources + filtering + cutoff + later_count
        srcs = reader.profile_sources(by_pub)
        assert srcs == {"zhejiang-zfcg", "ccgp-national"}

        filtered, later = reader.profile_mentions(
            by_pub,
            allowed_sources=frozenset({"zhejiang-zfcg", "ccgp-national"}),
            roles=("winner",),
            recorded_cutoff=datetime(2026, 11, 15, 0, 0, tzinfo=timezone.utc),
        )
        assert [m.fact_id for m in filtered] == [f1_id]
        assert later == 1

        src_restricted, _ = reader.profile_mentions(
            by_pub,
            allowed_sources=frozenset({"zhejiang-zfcg"}),
        )
        assert [m.source_id for m in src_restricted] == ["zhejiang-zfcg"]

        # Alias-expanded lookup: query "市一医院" finds "杭州市第一人民医院" via ent_canonical_aliases,
        # and query "华为" finds "华为技术有限公司" via substring + canon aliases.
        alias_hits = reader.lookup_profiles(query="市一医院", limit=10)
        assert any(p.display_name == "杭州市第一人民医院" and s == {"zhejiang-zfcg"} for p, s in alias_hits)

        uscc_hits = reader.lookup_profiles(uscc=USCC_A, limit=10)
        assert len(uscc_hits) == 1
        assert uscc_hits[0][0].canonical_org_id == linked_id
        assert uscc_hits[0][1] == {"zhejiang-zfcg", "ccgp-national"}

        buyer_prof = reader.get_profile_by_id(public_org_id_for("name:杭州市第一人民医院"))
        assert buyer_prof is not None
        aliases = reader.org_aliases(buyer_prof)
        assert "市一医院" in aliases


def test_superseded_notice_version_later_count_and_like_escaping(ent_db):
    """P1+P2-1+P2-5: Superseded mentions never leak; later_count scopes to org+role; LIKE wildcards escape literally."""
    database, _ = ent_db
    reader = OrganizationProfileReader(database)

    f_sup_id = ids.new("ntc")
    f_add_id = ids.new("ntc")
    with reqctx.use(WRITER), database.tx() as conn:
        # F1@v1 mentions Org A as winner in src-a, plus Org B in src-b.
        f_v1 = _notice_base(
            notice_type="award", fact_id=f_sup_id, version=1,
            observed_at="2026-11-01T01:00:00Z", recorded_at="2026-11-01T01:05:00Z",
        )
        f_v1["buyer"] = _org("100%_真实机构\\名称")
        f_v1["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("纠偏前中标公司", uscc=USCC_A)},
            {"stage": "award", "is_winner": True, "bidder": _org("保留中标公司", uscc=USCC_B)},
        ]}]
        harvest_procurement_notice(conn, f_v1, source_id="src-sup")

        # F1@v2 supersedes F1@v1 and removes USCC_A (while keeping USCC_B).
        f_v2 = _notice_base(
            notice_type="award", fact_id=f_sup_id, version=2,
            observed_at="2026-11-02T01:00:00Z", recorded_at="2026-11-02T01:05:00Z",
        )
        f_v2["buyer"] = _org("100%_真实机构\\名称")
        f_v2["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("保留中标公司", uscc=USCC_B)},
        ]}]
        harvest_procurement_notice(conn, f_v2, source_id="src-sup")

        # Give USCC_A another active notice in src-keep so its profile stays alive,
        # and make f_add@v1 (<= cutoff) mention USCC_B while f_add@v2 (> cutoff) adds USCC_A.
        f_add_v1 = _notice_base(
            notice_type="award", fact_id=f_add_id, version=1,
            observed_at="2026-11-05T01:00:00Z", recorded_at="2026-11-05T01:05:00Z",
        )
        f_add_v1["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("保留中标公司", uscc=USCC_B)},
        ]}]
        harvest_procurement_notice(conn, f_add_v1, source_id="src-keep")

        f_add_v2 = _notice_base(
            notice_type="award", fact_id=f_add_id, version=2,
            observed_at="2026-11-20T01:00:00Z", recorded_at="2026-11-20T01:05:00Z",
        )
        f_add_v2["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("纠偏前中标公司", uscc=USCC_A)},
            {"stage": "award", "is_winner": True, "bidder": _org("保留中标公司", uscc=USCC_B)},
        ]}]
        harvest_procurement_notice(conn, f_add_v2, source_id="src-keep")

    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        prof_a = reader.get_profile_by_id(public_org_id_for(f"uscc:{USCC_A}"))
        assert prof_a is not None
        # P1: superseded src-sup must NOT appear in profile_sources or profile_mentions for USCC_A!
        assert reader.profile_sources(prof_a) == {"src-keep"}
        all_mentions_a, _ = reader.profile_mentions(prof_a, allowed_sources=frozenset({"src-sup", "src-keep"}))
        assert [(m.fact_id, m.fact_version) for m in all_mentions_a] == [(f_add_id, 2)]

        lookup_a = reader.lookup_profiles(uscc=USCC_A, limit=10)
        assert lookup_a[0][1] == {"src-keep"}

        # P2-1: at cutoff=2026-11-10, f_add_v1 belonged ONLY to USCC_B, so USCC_A had 0 mentions <= cutoff and later_count == 1!
        cut_mentions_a, later_a = reader.profile_mentions(
            prof_a,
            allowed_sources=frozenset({"src-keep"}),
            roles=("winner",),
            recorded_cutoff=datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc),
        )
        assert cut_mentions_a == []
        assert later_a == 1

        # P2-5: wildcard characters %, _, \ in query must NOT match "保留中标公司" or "纠偏前中标公司".
        assert [p.display_name for p, _ in reader.lookup_profiles(query="100%_", limit=10)] == ["100%_真实机构\\名称"]
        assert reader.lookup_profiles(query="____", limit=10) == []


def test_extract_procurement_org_mentions_filters_junk_strings():
    fact = _notice_base(notice_type="award", version=1)
    fact["buyer"] = _org("名称")
    fact["agency"] = _org("杭州真实采购代理有限公司")
    fact["lots"] = [{
        "lot_key": "1",
        "candidates": [
            {"rank": 1, "bidder": _org("第一中标候选人")},
            {"rank": 2, "bidder": _org("第二中标候选人")},
        ],
        "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org("职务")},
            {"stage": "award", "is_winner": True, "bidder": _org("联合体成员单位")},
            {"stage": "award", "is_winner": True, "bidder": _org("迈瑞医疗国际有限公司")},
        ],
    }]
    mentions = extract_procurement_org_mentions(fact, source_id="official-ccgp")
    assert {m.name_raw for m in mentions} == {"杭州真实采购代理有限公司", "迈瑞医疗国际有限公司"}


def test_consortium_splitting_and_unambiguous_sibling_reader(ent_db):
    database, _ = ent_db
    shared_name = "中通服咨询设计研究院有限公司"
    homonym_name = "同名多企科技股份有限公司"

    with reqctx.use(WRITER), database.tx() as conn:
        # 1. Consortium winner splits into clean org profiles without assigning single USCC to all members.
        f_cons = _notice_base(notice_type="award", observed_at="2026-12-01T01:00:00Z")
        f_cons["buyer"] = _org("合同签订时间")  # table header junk must be ignored
        f_cons["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": _org("牵头人：润建股份有限公司（成员：河南华兴勘测设计有限公司）", uscc=USCC_A),
            }],
        }]
        m_cons = harvest_procurement_notice(conn, f_cons, source_id="src-1")
        assert [(m.name_raw, m.uscc) for m in m_cons] == [
            ("润建股份有限公司", None),
            ("河南华兴勘测设计有限公司", None),
        ]

        # 2. Unambiguous name_norm (1 USCC + 1 name_only) surfaces as sibling pair.
        f_u = _notice_base(notice_type="award", observed_at="2026-12-02T01:00:00Z")
        f_u["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org(shared_name, uscc=USCC_A)},
        ]}]
        harvest_procurement_notice(conn, f_u, source_id="src-u")

        f_n = _notice_base(notice_type="award", observed_at="2026-12-03T01:00:00Z")
        f_n["lots"] = [{"lot_key": "1", "bid_results": [
            {"stage": "award", "is_winner": True, "bidder": _org(shared_name)},
        ]}]
        harvest_procurement_notice(conn, f_n, source_id="src-n")

        # 3. Ambiguous homonym (2 distinct USCCs sharing homonym_name) must NOT unify with name_only!
        uscc_c = "91440300MA5D99999K"
        for uid, src in ((uscc_c, "src-h1"), (USCC_B, "src-h2"), (None, "src-h3")):
            fh = _notice_base(notice_type="award", observed_at="2026-12-04T01:00:00Z")
            fh["lots"] = [{"lot_key": "1", "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": _org(homonym_name, uscc=uid)},
            ]}]
            harvest_procurement_notice(conn, fh, source_id=src)

        # 4. replace_version=True on v2 removes legacy stale v1 mention rows & orphaned profiles.
        f_ver = _notice_base(notice_type="tender", observed_at="2026-12-04T02:00:00Z")
        f_ver["version"] = 2
        f_ver["buyer"] = {"name_raw": "新采购人有限公司", "prov": {"evidence_ref": ids.new("ev")}}
        conn.execute(
            text("""
                INSERT INTO ent_public_org_mentions (
                    fact_id, fact_version, source_id, role, name_raw, name_norm, uscc,
                    evidence_ref, field_path, observed_at, recorded_at, source_coverage
                ) VALUES (
                    :fid, 1, 'src-1', 'buyer', '旧版本僵尸单位', '旧版本僵尸单位', NULL,
                    :ev, '/buyer', now(), now(), 'public_procurement_notice'
                )
            """),
            {"fid": f_ver["id"], "ev": ids.new("ev")},
        )
        harvest_procurement_notice(conn, f_ver, source_id="src-1", replace_version=True)
        leftovers = conn.execute(
            text("SELECT name_raw FROM ent_public_org_mentions WHERE fact_id = :fid"),
            {"fid": f_ver["id"]},
        ).scalars().all()
        assert leftovers == ["新采购人有限公司"]
        assert "旧版本僵尸单位" not in leftovers
        assert conn.execute(
            text("SELECT count(*) FROM ent_public_org_profiles WHERE name_norm = '旧版本僵尸单位'")
        ).scalar_one() == 0

        harvest_procurement_notice(conn, f_cons, source_id="src-1", replace_version=True)

    reader = OrganizationProfileReader(database)
    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        cands, sibs = reader.lookup_profiles_with_siblings(query="中通服", limit=10)
        u_key = f"uscc:{USCC_A}"
        n_key = f"name:{shared_name}"
        assert u_key in sibs and sibs[u_key][0].profile_key == n_key and sibs[u_key][1] == {"src-n"}
        assert n_key in sibs and sibs[n_key][0].profile_key == u_key and sibs[n_key][1] == {"src-u"}

        u_prof = next(p for p, _ in cands if p.profile_key == u_key)
        assert reader.profile_sources(u_prof, include_name_only=True) == {"src-u", "src-n"}
        merged_m, _ = reader.profile_mentions(u_prof, allowed_sources=frozenset({"src-u", "src-n"}), include_name_only=True)
        assert len(merged_m) == 2

        # Homonym name_only must have NO unambiguous sibling!
        h_cands, h_sibs = reader.lookup_profiles_with_siblings(query=homonym_name, limit=10)
        assert f"name:{homonym_name}" not in h_sibs
        assert len(h_cands) >= 3


def test_wave14a_manufacturer_role_realtime_replace_and_out_of_order_guard(ent_db):
    """Wave 14A: role='manufacturer' harvests cleanly, live harvester replaces prior versions, and stale v1 replay is no-op."""
    database, _ = ent_db
    mfr_name = "深圳迈瑞生物医疗电子股份有限公司"
    f_live_id = ids.new("ntc")

    f_v1 = _notice_base(notice_type="award", fact_id=f_live_id, version=1, observed_at="2026-12-08T01:00:00Z")
    f_v1["buyer"] = _org("合肥市第一人民医院")
    f_v1["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("安徽旧中标医疗有限公司"),
            "awarded_items": [{
                "name": {"value": "便携式彩超", "prov": {"evidence_ref": ids.new("ev")}},
                "manufacturer": _org(mfr_name, uscc=USCC_A),
            }],
        }],
    }]

    f_v2 = _notice_base(notice_type="award", fact_id=f_live_id, version=2, observed_at="2026-12-08T02:00:00Z")
    f_v2["buyer"] = _org("合肥市第一人民医院")
    f_v2["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("安徽新中标医疗有限公司"),
            "awarded_items": [{
                "name": {"value": "便携式彩超", "prov": {"evidence_ref": ids.new("ev")}},
                "manufacturer": _org(mfr_name, uscc=USCC_A),
            }],
        }],
    }]

    with reqctx.use(WRITER), database.tx() as conn:
        facts_stub = _FakeFacts({(f_live_id, 1): f_v1, (f_live_id, 2): f_v2})
        harvester = ProcurementMentionHarvester(facts_stub)
        harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=f_live_id, fact_version=1, rights_tags=["public:official-ccgp"]))
        harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=f_live_id, fact_version=2, rights_tags=["public:official-ccgp"]))

        # Live replace_version=True leaves zero stale v1 mentions or orphaned profiles
        versions_left = conn.execute(
            text("SELECT DISTINCT fact_version FROM ent_public_org_mentions WHERE fact_id = :fid"),
            {"fid": f_live_id},
        ).scalars().all()
        assert versions_left == [2]
        assert get_public_org_profile(conn, name="安徽旧中标医疗有限公司") is None

        # Verbatim manufacturer harvested cleanly under role='manufacturer'
        mfr_mentions = list_public_org_mentions(conn, uscc=USCC_A, role="manufacturer")
        assert len(mfr_mentions) == 1
        assert mfr_mentions[0].field_path == "/lots/0/bid_results/0/awarded_items/0/manufacturer"
        mfr_profile = get_public_org_profile(conn, uscc=USCC_A)
        assert mfr_profile is not None and mfr_profile.display_name == mfr_name and mfr_profile.award_count == 0

        # Out-of-order stale v1 replay after v2 must be strictly ignored (no-op)
        harvester.on_fact_upserted(conn, _fact_upserted_envelope(fact_id=f_live_id, fact_version=1, rights_tags=["public:official-ccgp"]))
        versions_after = conn.execute(
            text("SELECT DISTINCT fact_version FROM ent_public_org_mentions WHERE fact_id = :fid"),
            {"fid": f_live_id},
        ).scalars().all()
        assert versions_after == [2]
        assert get_public_org_profile(conn, name="安徽旧中标医疗有限公司") is None


def test_wave14c_multi_alias_brand_lookup_and_short_ascii_skip(ent_db):
    """Wave 14C Step 4: lookup_profiles expands OEM/brand aliases via canon & DB, while skipping <=2 ASCII contains."""
    database, _ = ent_db
    ge_name = "通用电气医疗系统贸易发展(上海)有限公司"
    mindray_name = "深圳迈瑞生物医疗电子股份有限公司"
    uih_name = "上海联影医疗科技股份有限公司"
    noise_ascii = "中科GEOM测试有限公司"

    for idx, org_name in enumerate((ge_name, mindray_name, uih_name, noise_ascii), start=1):
        fid = ids.new("ntc")
        f = _notice_base(notice_type="award", fact_id=fid, version=1, observed_at=f"2026-12-08T0{idx}:00:00Z")
        f["buyer"] = _org("成都市第三人民医院")
        f["lots"] = [{
            "lot_key": "1",
            "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org(org_name)}],
        }]
        with reqctx.use(WRITER), database.tx() as conn:
            harvest_procurement_notice(conn, f, source_id="sichuan-ggzy-construction", replace_version=True)

    reader = OrganizationProfileReader(database)
    assert reader._usable_contains_term("ge") is False
    assert reader._usable_contains_term("ge医疗") is True
    assert reader._usable_contains_term("迈瑞") is True

    with reqctx.use(reqctx.Context(reqctx.Principal("u1", "user"), "tnt_1", "cell-01", "interactive")):
        ge_cands, _ = reader.lookup_profiles_with_siblings(query="GE医疗", limit=10)
        assert any(p.display_name == ge_name for p, _ in ge_cands)

        mr_cands = reader.lookup_profiles(query="迈瑞", limit=10)
        assert any(p.display_name == mindray_name for p, _ in mr_cands)

        ui_cands = reader.lookup_profiles(query="联影", limit=10)
        assert any(p.display_name == uih_name for p, _ in ui_cands)

        # Pure 2-char ASCII "GE" must NOT use slow %ge% substring wildcard to pull "中科GEOM测试有限公司"
        short_cands = reader.lookup_profiles(query="GE", limit=10)
        assert not any(p.display_name == noise_ascii for p, _ in short_cands)


def test_wave15b_candidate_consortium_member_role():
    """Wave 15B: candidate-stage consortium members harvest as role='candidate', award-stage as 'consortium_member'."""
    from miaoqia.entity_graph.domain.procurement_mentions import extract_procurement_org_mentions

    prov = {"evidence_ref": "ev_" + "1" * 26, "confidence": 0.95, "method": "rule"}
    fact = {
        "id": "ntc_" + "1" * 26,
        "version": 1,
        "notice_type": "candidate",
        "observed_at": "2026-11-01T08:00:00Z",
        "recorded_at": "2026-11-01T08:00:00Z",
        "title": {"value": "测试候选人联合体项目", "prov": prov},
        "lots": [
            {
                "lot_key": "1",
                "bid_results": [
                    {
                        "stage": "candidate",
                        "rank": 3,
                        "is_winner": False,
                        "bidder": {"name_raw": "牵头方测试公司A", "prov": prov},
                        "consortium_members": [{"name_raw": "中移建设有限公司", "prov": prov}],
                    },
                    {
                        "stage": "award",
                        "rank": 1,
                        "is_winner": True,
                        "bidder": {"name_raw": "牵头中标公司B", "prov": prov},
                        "consortium_members": [{"name_raw": "联合中标成员公司C", "prov": prov}],
                    },
                ],
            }
        ],
    }
    mentions = extract_procurement_org_mentions(fact, source_id="anhui-ggzy-construction")
    role_by_name = {m.name_raw: m.role for m in mentions}
    assert role_by_name["中移建设有限公司"] == "candidate"
    assert role_by_name["联合中标成员公司C"] == "consortium_member"


def test_wave16c_multi_org_winner_splits_lead_vs_consortium_member():
    """Wave 16C: multi-org winner bidder string assigns role='winner' to lead and role='consortium_member' to members."""
    from miaoqia.entity_graph.domain.procurement_mentions import extract_procurement_org_mentions

    prov = {"evidence_ref": "ev_" + "2" * 26, "confidence": 0.95, "method": "rule"}
    fact = {
        "id": "ntc_" + "2" * 26,
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-11-05T08:00:00Z",
        "recorded_at": "2026-11-05T08:00:00Z",
        "title": {"value": "某EPC总承包项目中标结果公告", "prov": prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "牵头人：润建股份有限公司（成员：河南华兴勘测设计有限公司）", "prov": prov},
            }],
        }],
    }
    mentions = extract_procurement_org_mentions(fact, source_id="anhui-ggzy-construction")
    role_by_name = {m.name_raw: m.role for m in mentions}
    assert role_by_name["润建股份有限公司"] == "winner"
    assert role_by_name["河南华兴勘测设计有限公司"] == "consortium_member"


def test_wave17b1_non_consortium_multi_winner_assigns_independent_winner_roles():
    """Wave 17B-1: semicolon/comma separated winners without consortium cues stay role='winner', never 'consortium_member'."""
    from miaoqia.entity_graph.domain.procurement_mentions import extract_procurement_org_mentions

    prov = {"evidence_ref": "ev_" + "3" * 26, "confidence": 0.95, "method": "rule"}
    fact = {
        "id": "ntc_" + "3" * 26,
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-12-01T08:00:00Z",
        "recorded_at": "2026-12-01T08:00:00Z",
        "title": {"value": "中国南方电网有限责任公司框架招标结果公告", "prov": prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "bidder": {"name_raw": "华为技术有限公司；联想（北京）有限公司", "prov": prov},
            }],
        }],
    }
    mentions = extract_procurement_org_mentions(fact, source_id="csg-bidding")
    roles = {m.name_raw: m.role for m in mentions}
    assert roles == {"华为技术有限公司": "winner", "联想(北京)有限公司": "winner"}


def test_wave17c1_lookup_profiles_ranking_aliases_and_case_insensitive_real_pg(ent_db):
    """Wave 17C-1: match-specificity tiers rank exact/prefix OEMs & aliases ahead of unrelated USCC substrings, and ASCII lookup is case-insensitive."""
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, (org_name, uscc, role, count) in enumerate([
            ("湖北迈瑞格科技发展有限公司", USCC_A, "winner", 3),
            ("深圳迈瑞生物医疗电子股份有限公司", None, "winner", 2),
            ("深圳迈瑞生物医疗电子股份有限公司华东分公司", None, "winner", 1),
            ("浙江大学医学院附属第二医院", None, "buyer", 2),
            ("Mindray Medical Technology Co Ltd", None, "winner", 1),
        ]):
            for n in range(count):
                fact = _notice_base(notice_type="award", observed_at=f"2026-12-0{idx + 1}T0{n + 1}:00:00Z")
                if role == "buyer":
                    fact["buyer"] = _org(org_name, uscc=uscc)
                else:
                    fact["lots"] = [{
                        "lot_key": "1",
                        "bid_results": [{"stage": "award", "is_winner": True, "bidder": _org(org_name, uscc=uscc)}],
                    }]
                harvest_procurement_notice(conn, fact, source_id="zhejiang-zcy")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_mr = [p.display_name for p, _ in reader.lookup_profiles(query="迈瑞", limit=10)]
        assert hits_mr[0] == "深圳迈瑞生物医疗电子股份有限公司", hits_mr
        assert "湖北迈瑞格科技发展有限公司" not in hits_mr
        assert "深圳迈瑞生物医疗电子股份有限公司华东分公司" in hits_mr
        assert "Mindray Medical Technology Co Ltd" in hits_mr

        hits_szmr = [p.display_name for p, _ in reader.lookup_profiles(query="深圳迈瑞", limit=10)]
        assert hits_szmr[0] == "深圳迈瑞生物医疗电子股份有限公司", hits_szmr
        assert "湖北迈瑞格科技发展有限公司" not in hits_szmr

        hits_zdey = [p.display_name for p, _ in reader.lookup_profiles(query="浙大二院", limit=10)]
        assert hits_zdey == ["浙江大学医学院附属第二医院"], hits_zdey

        hits_ascii = [p.display_name for p, _ in reader.lookup_profiles(query="mindray", limit=10)]
        assert "Mindray Medical Technology Co Ltd" in hits_ascii, hits_ascii
        assert "深圳迈瑞生物医疗电子股份有限公司" in hits_ascii, hits_ascii


def test_wave17e_sanitize_dirty_org_mentions_preserves_corp_commas():
    """Wave 17E: strip score/quote/qual/person tails & prose, split comma-glued CJK orgs, preserve Co.,Ltd. / ,Inc."""
    from miaoqia.entity_graph.domain.procurement_mentions import extract_procurement_org_mentions

    prov = {"evidence_ref": "ev_" + "5" * 26, "confidence": 0.95, "method": "rule"}
    raw_names = [
        "imcAccessCo.,Ltd.",
        "EBSCO International,Inc.",
        "HK KUNYI INTERNATIONAL TRADE CO.,LIMITED",
        "Vibronix, Inc.",
        "青海嘉洋建设工程有限公司(评审总得分:93.16分,综合排序第一)",
        "北京中图智维数字科技有限公司,最终",
        "新疆新易线缆有限公司,拟中标价:10489380.46元",
        "河北隽勤工程项目管理有限公司,郜磊、田周",
        "宁波市北仑区新碶街道社区卫生服务中心(1),宁波市北仑区中医院(宁波市北仑区中医院医疗健康服务集团总院)(2)",
        "中衡设计集团股份有限公司,VALODE ET PISTRE ARCHITECTES,北京市勘察设计研究院有限公司",
        "投标报价:人民币叁佰肆拾壹万元整(小写:￥3,410,000.00)",
        "广州市越秀区白云路27号,省交通大厦2512室",
        "曲梁镇下辖草岗村、黄台村等18个行政村,约7.2万口人的垃圾清运服务",
        "中化商务有限公司中化商务有限公司(章)中化项目经理签名",
        "投标人名称:广东佳堡建筑工程有限公司",
        "北京花情缘花卉有限公司:评标综合得分: 92分",
        "国网浙江省电力有限公司温州供电公司第二名称:温州电力局",
        "墨竹工卡县住房和城乡建设局115401277419328176",
        "新宁县一渡水镇敬老院、湖南省邵阳市新宁县一渡水镇敬老院、肖鹏、13975940543",
        "隆回县第二中学、湖南省 ·邵阳市 · 隆回县 · 隆回县花门街道澄水路 438 号、肖佐凡、13349699888",
        "辽宁能源煤电产业股份有限公司隔绝式化学氧自救器联系人:杨晓莹电话:13591672818招标代理机构:辽宁省能源产业控股集团集采中心有限公司",
        "中建三局集团有限公司联系人:杨晓莹电话:13591672818",
        "中国建筑第五工程局有限公司辽宁分公司联系人:张三电话:13800138000",
        "某集团医院管理有限公司联系人:李四13912345678",
        "综合得分:98.39分",
        "中标金额(%",
        "某部队,某部",
        "(盖章)代理机构(盖章)监督部门",
        "姚先生、阚小姐",
    ]
    fact = {
        "id": "ntc_" + "5" * 26,
        "version": 1,
        "notice_type": "award",
        "observed_at": "2026-12-10T08:00:00Z",
        "recorded_at": "2026-12-10T08:00:00Z",
        "title": {"value": "测试项目结果公告", "prov": prov},
        "lots": [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "is_winner": True, "bidder": {"name_raw": nm, "prov": prov}}
                for nm in raw_names
            ],
        }],
    }
    mentions = extract_procurement_org_mentions(fact, source_id="zhejiang-ggzy")
    names = {m.name_raw for m in mentions}
    assert "imcAccessCo.,Ltd." in names
    assert "EBSCO International,Inc." in names
    assert "HK KUNYI INTERNATIONAL TRADE CO.,LIMITED" in names
    assert "Vibronix, Inc." in names
    assert "青海嘉洋建设工程有限公司" in names
    assert "北京中图智维数字科技有限公司" in names
    assert "新疆新易线缆有限公司" in names
    assert "河北隽勤工程项目管理有限公司" in names
    assert "宁波市北仑区新碶街道社区卫生服务中心" in names
    assert {"宁波市北仑区中医院", "宁波市北仑区中医院医疗健康服务集团总院"} <= names
    assert {"中衡设计集团股份有限公司", "VALODE ET PISTRE ARCHITECTES", "北京市勘察设计研究院有限公司"} <= names
    assert "中化商务有限公司" in names
    assert "广东佳堡建筑工程有限公司" in names
    assert "北京花情缘花卉有限公司" in names
    assert "国网浙江省电力有限公司温州供电公司" in names
    assert "墨竹工卡县住房和城乡建设局" in names
    assert {"新宁县一渡水镇敬老院", "湖南省邵阳市新宁县一渡水镇敬老院"} <= names
    assert "隆回县第二中学" in names
    assert "辽宁能源煤电产业股份有限公司" in names
    assert "中建三局集团有限公司" in names
    assert "中国建筑第五工程局有限公司辽宁分公司" in names
    assert "某集团医院管理有限公司" in names
    assert not any(
        bad in n
        for n in names
        for bad in ("投标报价", "2512室", "垃圾清运服务", "拟中标价", "签名", "投标人名称", "综合得分", "中标金额", "13975940543", "13349699888", "某部队", "盖章", "姚先生", "第二名称", "77419328176")
    ), names
    for n in names:
        assert clean_org_name(n) == n, n
        assert split_consortium_orgs(n) == [n], n


def test_wave18c_hospital_lookup_and_leading_colon_org_hygiene(ent_db):
    assert clean_org_name(":瑞金市陆空口岸管理有限公司") == "瑞金市陆空口岸管理有限公司"
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "中国医学科学院北京协和医院",
            "四川大学华西医院",
            "四川华西集团有限公司",
            "中建协和建设有限公司",
            "上海交通大学医学院附属瑞金医院",
            ":瑞金市陆空口岸管理有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T01:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zcy")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_xiehe = [p.display_name for p, _ in reader.lookup_profiles(query="北京协和医院", limit=10)]
        assert "中国医学科学院北京协和医院" in hits_xiehe
        assert "中建协和建设有限公司" not in hits_xiehe

        hits_hx = [p.display_name for p, _ in reader.lookup_profiles(query="华西医院", limit=10)]
        assert "四川大学华西医院" in hits_hx
        assert "四川华西集团有限公司" not in hits_hx

        hits_rj = [p.display_name for p, _ in reader.lookup_profiles(query="瑞金医院", limit=10)]
        assert "上海交通大学医学院附属瑞金医院" in hits_rj
        assert "瑞金市陆空口岸管理有限公司" not in hits_rj

        hits_rj_port = [p.display_name for p, _ in reader.lookup_profiles(query="瑞金市陆空口岸管理有限公司", limit=10)]
        assert hits_rj_port == ["瑞金市陆空口岸管理有限公司"], hits_rj_port


def test_wave18c1_lookup_profiles_cjk_strpos_and_ascii_ilike_parity(ent_db):
    """Wave 18C.1: CJK strpos/starts_with fast path and mixed-case ASCII ILIKE lookup both match accurately."""
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "HuaweiTech云计算有限公司",
            "华为技术有限公司",
            "中建三局集团有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T02:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_ascii_lower = [p.display_name for p, _ in reader.lookup_profiles(query="huaweitech", limit=10)]
        assert hits_ascii_lower == ["HuaweiTech云计算有限公司"], hits_ascii_lower

        hits_cjk = [p.display_name for p, _ in reader.lookup_profiles(query="华为", limit=10)]
        assert "华为技术有限公司" in hits_cjk, hits_cjk

        hits_cscec3 = [p.display_name for p, _ in reader.lookup_profiles(query="中建三局", limit=10)]
        assert hits_cscec3 == ["中建三局集团有限公司"], hits_cscec3


def test_wave18c4_brand_manufacturer_harvest_and_hospital_geo_guard(ent_db):
    """Wave 18C.4: harvest curated OEM full corporate names from awarded_items[].brand and guard hospital city qualifiers."""
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        fact_mindray = _notice_base(notice_type="award", observed_at="2026-12-12T03:00:00Z")
        fact_mindray["buyer"] = _org("浙江大学医学院附属邵逸夫医院")
        fact_mindray["lots"] = [{
            "lot_key": "1",
            "bid_results": [{
                "stage": "award",
                "is_winner": True,
                "result_kind": "contract_award",
                "bidder": _org("杭州义远贸易有限公司"),
                "awarded_items": [
                    {
                        "name": {"value": "呼吸机等设备一批", "prov": {"evidence_ref": "ev_01W18C40000000000000000001"}},
                        "brand": {"value": "深圳迈瑞生物医疗电子股份有限公司/中国", "prov": {"evidence_ref": "ev_01W18C40000000000000000002"}},
                    },
                    {
                        "name": {"value": "不锈钢推车", "prov": {"evidence_ref": "ev_01W18C40000000000000000003"}},
                        "brand": {"value": "义乌市鑫颖不锈钢制品有限公司", "prov": {"evidence_ref": "ev_01W18C40000000000000000004"}},
                    },
                ],
            }],
        }]
        harvest_procurement_notice(conn, fact_mindray, source_id="zhejiang-zfcg")

        fact_xiehe_fj = _notice_base(notice_type="award", observed_at="2026-12-12T04:00:00Z")
        fact_xiehe_fj["buyer"] = _org("福建医科大学附属协和医院")
        harvest_procurement_notice(conn, fact_xiehe_fj, source_id="fujian-zfcg")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_mr = [p for p, _ in reader.lookup_profiles(query="深圳迈瑞", limit=10)]
        assert [p.display_name for p in hits_mr] == ["深圳迈瑞生物医疗电子股份有限公司"]
        assert hits_mr[0].award_count == 0
        assert hits_mr[0].buyer_count == 0
        assert [p.display_name for p, _ in reader.lookup_profiles(query="义乌市鑫颖不锈钢制品有限公司", limit=10)] == []

        hits_bj_xh = [p.display_name for p, _ in reader.lookup_profiles(query="北京协和医院", limit=10)]
        assert "福建医科大学附属协和医院" not in hits_bj_xh
        hits_any_xh = [p.display_name for p, _ in reader.lookup_profiles(query="协和医院", limit=10)]
        assert "福建医科大学附属协和医院" in hits_any_xh


def test_e1_profile_materialized_source_ids_track_multi_source_and_supersession(ent_db):
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        f1 = _notice_base(notice_type="award", observed_at="2026-12-12T05:00:00Z")
        f1["buyer"] = _org("广州市净水有限公司", uscc="91440101791009998A")
        harvest_procurement_notice(conn, f1, source_id="guangzhou-ggzy")

        f2 = _notice_base(notice_type="award", observed_at="2026-12-12T06:00:00Z")
        f2["buyer"] = _org("广州市净水有限公司", uscc="91440101791009998A")
        harvest_procurement_notice(conn, f2, source_id="national-public-resources")

        prof = get_public_org_profile(conn, uscc="91440101791009998A")
        assert prof is not None
        assert prof.source_ids == ("guangzhou-ggzy", "national-public-resources")

        # Supersede f2 with v2 pointing to a different buyer -> national-public-resources removed from source_ids
        f2_v2 = dict(f2, version=2)
        f2_v2["buyer"] = _org("另一水务建设集团股份有限公司")
        harvest_procurement_notice(conn, f2_v2, source_id="national-public-resources", replace_version=True)

        prof_after = get_public_org_profile(conn, uscc="91440101791009998A")
        assert prof_after is not None
        assert prof_after.source_ids == ("guangzhou-ggzy",)

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        found, sibs = reader.lookup_profiles_with_siblings(query="广州市净水有限公司", limit=5)
        assert len(found) == 1
        assert found[0][1] == {"guangzhou-ggzy"}
        assert sibs == {}


def test_lookup_profiles_split_indexed_like_and_short_cjk_union(ent_db):
    """Verify >=3-char CJK LIKE (trgm-indexable) and 2-char CJK ent_text_bigrams GIN dedup & escape cleanly."""
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "华为技术有限公司",
            "华为数字能源技术有限公司",
            "Huawei Cloud Computing Co",
            "100%_医学设备有限公司",
            "普通贸易有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T02:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        # 2-char CJK ('华为') expands into >=3-char indexed LIKE ('华为技术有限公司', 'Huawei...') + 2-char bigram GIN ('华为').
        hits_hw = [p.display_name for p, _ in reader.lookup_profiles(query="华为", limit=10)]
        assert "华为技术有限公司" in hits_hw
        assert "华为数字能源技术有限公司" in hits_hw
        assert "Huawei Cloud Computing Co" in hits_hw
        # Result list must deduplicate profiles matched by multiple indexed predicates.
        assert len(hits_hw) == len(set(hits_hw))

        # >=3-char CJK LIKE path alone matches and escapes wildcard characters literally.
        hits_esc = [p.display_name for p, _ in reader.lookup_profiles(query="100%_医学", limit=10)]
        assert hits_esc == ["100%_医学设备有限公司"]
        assert reader.lookup_profiles(query="100__医学", limit=10) == []


def test_ent_0007_text_bigrams_gin_edge_cases_and_explain(ent_db):
    """Verify public.ent_text_bigrams(text) edge cases, 2-char CJK lookup parity, and GIN planner usability."""
    database, dsns = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "华为技术有限公司",
            "深圳迈瑞生物医疗电子股份有限公司",
            "迈瑞医疗国际有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T03:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

        # Edge cases for public.ent_text_bigrams(text)
        assert conn.execute(text("SELECT public.ent_text_bigrams('')")).scalar_one() == []
        assert conn.execute(text("SELECT public.ent_text_bigrams('华')")).scalar_one() == []
        assert conn.execute(text("SELECT public.ent_text_bigrams('华为')")).scalar_one() == ["华为"]
        assert conn.execute(text("SELECT public.ent_text_bigrams(NULL)")).scalar_one() is None
        multi = set(conn.execute(text("SELECT public.ent_text_bigrams('华为为华')")).scalar_one())
        assert multi == {"华为", "为为", "为华"}

        # Force index scan check on small test table inside read-only tx to prove planner uses expression GIN index.
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan_lines = conn.execute(
            text(
                "EXPLAIN SELECT profile_key FROM ent_public_org_profiles "
                "WHERE public.ent_text_bigrams(name_norm) && CAST(:terms AS text[])"
            ),
            {"terms": ["迈瑞"]},
        ).scalars().all()
        plan_text = "\n".join(plan_lines)
        assert "ent_public_org_profiles_name_bigrams_gin" in plan_text, plan_text

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        mr_hits = [p.display_name for p, _ in reader.lookup_profiles(query="迈瑞", limit=10)]
        assert "深圳迈瑞生物医疗电子股份有限公司" in mr_hits
        assert "迈瑞医疗国际有限公司" in mr_hits


def test_w19_soe_holding_lookup_expands_bureau_subsidiaries_real_pg(ent_db):
    """Wave 19 WS-4: querying 中国中铁 finds 中铁四局集团有限公司 / 中铁建工集团有限公司 via 2-char SOE stem expansion without noise."""
    database, _ = ent_db
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "中铁四局集团有限公司",
            "中铁建工集团有限公司",
            "苏州中铁超市管理有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T04:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits = [p.display_name for p, _ in reader.lookup_profiles(query="中国中铁", limit=10)]
    assert "中铁四局集团有限公司" in hits
    assert "中铁建工集团有限公司" in hits
    assert "苏州中铁超市管理有限公司" not in hits


def test_p2_8_zhongtie_umbrella_and_crec_crcc_isolation_real_pg(ent_db):
    """Real PG (P2 #8): '中铁' hits CREC+CRCC, '中国中铁' & '中国铁建/中铁建' remain strictly isolated."""
    database, _ = ent_db
    crec_orgs = ["中国中铁股份有限公司", "中铁四局集团有限公司", "中铁建工集团有限公司"]
    crcc_orgs = ["中国铁建股份有限公司", "中铁十一局集团有限公司", "中铁建设集团有限公司", "中铁第一勘察设计院集团有限公司"]
    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([*crec_orgs, *crcc_orgs]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx % 9}T04:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_all = {p.display_name for p, _ in reader.lookup_profiles(query="中铁", limit=20)}
        hits_crec = {p.display_name for p, _ in reader.lookup_profiles(query="中国中铁", limit=20)}
        hits_crcc = {p.display_name for p, _ in reader.lookup_profiles(query="中国铁建", limit=20)}
        hits_crcc_short = {p.display_name for p, _ in reader.lookup_profiles(query="中铁建", limit=20)}

    assert set(crec_orgs + crcc_orgs) <= hits_all
    assert set(crec_orgs) <= hits_crec
    assert not (set(crcc_orgs) & hits_crec), hits_crec
    assert set(crcc_orgs) <= hits_crcc
    assert not (set(crec_orgs) & hits_crcc), hits_crcc
    assert set(crcc_orgs) <= hits_crcc_short
    assert "中铁建工集团有限公司" not in hits_crcc_short
    assert not (set(crec_orgs) & hits_crcc_short), hits_crcc_short


def test_wave20_5tier_direct_vs_umbrella_ranking_and_trgm_gin_explain_real_pg(ent_db):
    """Wave 20 B2: 5-tier lookup ranking (direct > umbrella > contains) + OR-joined CJK LIKE uses gin_trgm_ops index."""
    import os
    from urllib.parse import urlsplit, urlunsplit
    import psycopg

    database, dsns = ent_db
    # Ephemeral test DBs do not pre-install pg_trgm; create extension + GIN trigram index via superuser DSN.
    base_parts = urlsplit(os.environ["MIAOQIA_TEST_PG"])
    ent_db_name = urlsplit(dsns["owner"]).path
    su_dsn = urlunsplit((base_parts.scheme, base_parts.netloc, ent_db_name, base_parts.query, base_parts.fragment))
    with psycopg.connect(su_dsn, autocommit=True) as su_conn:
        su_conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        su_conn.execute(
            "CREATE INDEX IF NOT EXISTS ent_public_org_profiles_name_norm_trgm "
            "ON ent_public_org_profiles USING gin (name_norm gin_trgm_ops)"
        )

    with reqctx.use(WRITER), database.tx() as conn:
        for idx, org_name in enumerate([
            "中铁",
            "中铁工程装备集团有限公司",
            "中国中铁股份有限公司",
            "安徽中铁物资有限公司",
        ]):
            fact = _notice_base(notice_type="award", observed_at=f"2026-12-1{idx}T04:00:00Z")
            fact["buyer"] = _org(org_name)
            harvest_procurement_notice(conn, fact, source_id="zhejiang-zfcg")

        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan_lines = conn.execute(
            text("""
                EXPLAIN (FORMAT TEXT)
                SELECT profile_key
                FROM ent_public_org_profiles
                WHERE (name_norm LIKE :p0 ESCAPE '\\' OR name_norm LIKE :p1 ESCAPE '\\')
                LIMIT 24
            """),
            {"p0": "%中国中铁%", "p1": "%中铁工程%"},
        ).scalars().all()
        plan_text = "\n".join(plan_lines)
        assert "ent_public_org_profiles_name_norm_trgm" in plan_text, plan_text
        assert ("Bitmap Index Scan" in plan_text or "Index Scan" in plan_text), plan_text

    reader = OrganizationProfileReader(database)
    with reqctx.use(WRITER):
        hits_direct = [p.display_name for p, _ in reader.lookup_profiles(query="中铁", limit=10)]
        sib_hits, _ = reader.lookup_profiles_with_siblings(query="中铁", limit=10)
        hits_sib = [p.display_name for p, _ in sib_hits]

    for lst in (hits_direct, hits_sib):
        assert lst.index("中铁") < lst.index("中国中铁股份有限公司"), lst
        assert lst.index("中铁工程装备集团有限公司") < lst.index("中国中铁股份有限公司"), lst
        assert lst.index("中国中铁股份有限公司") < lst.index("安徽中铁物资有限公司"), lst


def _fact_retracted_envelope(
    *,
    fact_id: str,
    fact_version: int = 1,
    info_domain: str = "INF-PROC",
    object_type: str = "tendering.notice",
    zone: str = reqctx.PUBLIC,
    source: str = f"miaoqia/{domain_api.NAME}",
) -> dict:
    return {
        "miaoqiazone": zone,
        "source": source,
        "type": domain_api.FACT_RETRACTED,
        "data": {
            "info_domain": info_domain,
            "fact_id": fact_id,
            "fact_version": fact_version,
            "object_type": object_type,
            "snapshot_ref": ids.new("snp"),
            "revision_ref": ids.new("exr"),
            "reason_code": "non_procurement_directory",
        },
    }


def test_harvester_retract_prunes_recomputes_handles_non_notice_and_out_of_order(ent_db):
    database, _ = ent_db
    harvester = ProcurementMentionHarvester(_FakeFacts({}))

    ntc_sole = ids.new("ntc")
    ntc_keep = ids.new("ntc")
    ntc_drop = ids.new("ntc")
    ntc_ooo = ids.new("ntc")

    with reqctx.use(WRITER), database.tx() as conn:
        f_sole = _notice_base(notice_type="award", fact_id=ntc_sole, version=1)
        f_sole["buyer"] = _org("独苗采购单位", uscc=USCC_A)
        harvest_procurement_notice(conn, f_sole, source_id="zhejiang-zfcg")

        f_keep = _notice_base(notice_type="award", fact_id=ntc_keep, version=1, observed_at="2026-11-20T01:00:00Z")
        f_keep["buyer"] = _org("共享采购医院", uscc=USCC_B)
        harvest_procurement_notice(conn, f_keep, source_id="zhejiang-zfcg")

        f_drop = _notice_base(notice_type="award", fact_id=ntc_drop, version=1, observed_at="2026-11-21T01:00:00Z")
        f_drop["buyer"] = _org("共享采购医院", uscc=USCC_B)
        f_drop["lots"] = [{
            "lot_key": "1",
            "bid_results": [
                {"stage": "award", "result_kind": "contract_award", "is_winner": True, "bidder": _org("被撤回中标商")},
            ],
        }]
        harvest_procurement_notice(conn, f_drop, source_id="zhejiang-zfcg")

        f_ooo = _notice_base(notice_type="tender", fact_id=ntc_ooo, version=2)
        f_ooo["buyer"] = _org("乱序保留医院")
        harvest_procurement_notice(conn, f_ooo, source_id="zhejiang-zfcg", replace_version=True)

        assert get_public_org_profile(conn, uscc=USCC_A) is not None
        assert get_public_org_profile(conn, uscc=USCC_B).buyer_count == 2
        assert get_public_org_profile(conn, name="被撤回中标商") is not None

        # Non-notice retractions must be clean no-ops.
        harvester.on_fact_retracted(
            conn,
            _fact_retracted_envelope(fact_id=ids.new("pp"), info_domain="INF-PROC", object_type="tendering.procurement_project"),
        )
        harvester.on_fact_retracted(
            conn,
            _fact_retracted_envelope(fact_id=ids.new("ogr"), info_domain="INF-ORG", object_type="organization.registration"),
        )
        assert get_public_org_profile(conn, uscc=USCC_A) is not None

        # Retract sole notice -> mentions and profile are deleted cleanly.
        harvester.on_fact_retracted(conn, _fact_retracted_envelope(fact_id=ntc_sole, fact_version=1))
        assert list_public_org_mentions(conn, uscc=USCC_A) == []
        assert get_public_org_profile(conn, uscc=USCC_A) is None

        # Retract shared notice -> drop winner profile, decrement buyer_count from 2 to 1.
        harvester.on_fact_retracted(conn, _fact_retracted_envelope(fact_id=ntc_drop, fact_version=1))
        shared = get_public_org_profile(conn, uscc=USCC_B)
        assert shared is not None and shared.buyer_count == 1 and shared.mention_count == 1
        assert get_public_org_profile(conn, name="被撤回中标商") is None

        # Out-of-order v1 retraction must not wipe newer v2 mentions/profile.
        harvester.on_fact_retracted(conn, _fact_retracted_envelope(fact_id=ntc_ooo, fact_version=1))
        ooo_prof = get_public_org_profile(conn, name="乱序保留医院")
        assert ooo_prof is not None and ooo_prof.buyer_count == 1


def test_r30_single_owner_brand_manufacturer_fallback_grounded():
    """R30 E9: Tier-A single-owner brands (奥林巴斯, 大疆) emit grounded manufacturer mentions."""
    from miaoqia.entity_graph.domain.procurement_mentions import extract_procurement_org_mentions

    ev_oly = ids.new("ev")
    ev_dji = ids.new("ev")
    ev_ge = ids.new("ev")
    fact = _notice_base(notice_type="award", observed_at="2026-12-10T02:00:00Z")
    fact["categories"] = ["medical_equipment"]
    fact["title"] = {"value": "医院内窥镜及无人机采购中标公告", "prov": {"evidence_ref": ev_oly}}
    fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("某医疗器械经销有限公司"),
            "awarded_items": [
                {"brand": {"value": "奥林巴斯", "prov": {"evidence_ref": ev_oly}}},
                {"brand": {"value": "大疆", "prov": {"evidence_ref": ev_dji}}},
                {"brand": {"value": "GE", "prov": {"evidence_ref": ev_ge}}},
            ],
        }],
    }]
    mentions = extract_procurement_org_mentions(fact, source_id="zhejiang-government-procurement")
    mfrs = {(m.name_norm, m.evidence_ref) for m in mentions if m.role == "manufacturer"}
    assert ("奥林巴斯(北京)销售服务有限公司", ev_oly) in mfrs
    assert ("深圳市大疆创新科技有限公司", ev_dji) in mfrs
    # Multi-owner / conglomerate shared brands (GE, 西门子, 飞利浦, 富士) must NOT auto-attribute without explicit legal manufacturer name.
    assert not any(ev == ev_ge for _, ev in mfrs)

    # Batch F: non-medical notices with single-owner conglomerate brands (飞利浦, 富士, 西门子, GE) must also block Tier-A fallback.
    ev_ph = ids.new("ev")
    ev_fj = ids.new("ev")
    ev_si = ids.new("ev")
    ev_ge2 = ids.new("ev")
    non_med_fact = _notice_base(notice_type="award", observed_at="2026-12-10T03:00:00Z")
    non_med_fact["categories"] = ["office_supplies"]
    non_med_fact["title"] = {"value": "办公照明及打印设备采购中标公告", "prov": {"evidence_ref": ev_ph}}
    non_med_fact["lots"] = [{
        "lot_key": "1",
        "bid_results": [{
            "stage": "award",
            "is_winner": True,
            "bidder": _org("某综合贸易有限公司"),
            "awarded_items": [
                {"brand": {"value": "飞利浦", "prov": {"evidence_ref": ev_ph}}},
                {"brand": {"value": "富士", "prov": {"evidence_ref": ev_fj}}},
                {"brand": {"value": "西门子", "prov": {"evidence_ref": ev_si}}},
                {"brand": {"value": "GE", "prov": {"evidence_ref": ev_ge2}}},
            ],
        }],
    }]
    non_med_mentions = extract_procurement_org_mentions(non_med_fact, source_id="zhejiang-government-procurement")
    non_med_mfrs = [m for m in non_med_mentions if m.role == "manufacturer"]
    assert non_med_mfrs == []


def test_snibe_lookup_does_not_expand_generic_brand_stem():
    """Specific brand query '新产业生物' expands owner org, NOT generic '新产业' LIKE stem."""
    from miaoqia.entity_graph.application.procurement_mentions import OrganizationProfileReader

    class _NoAliasStore:
        @staticmethod
        def list_org_aliases(_conn, *, name_norm: str):
            return []

    import miaoqia.entity_graph.application.procurement_mentions as pm
    orig_store = pm.store
    pm.store = _NoAliasStore
    try:
        exact, prefix, contains, _ = OrganizationProfileReader._expand_lookup_terms(None, "新产业生物")
    finally:
        pm.store = orig_store

    assert "深圳市新产业生物医学工程股份有限公司" in exact
    assert "新产业" not in contains
    assert "新产业" not in prefix






