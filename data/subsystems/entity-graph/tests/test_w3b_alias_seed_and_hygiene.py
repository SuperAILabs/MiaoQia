"""Real-PG & unit tests for Wave W3-B (ent 0008 alias seed, parenthetical junk org, conglomerate/park hygiene)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text

from miaoqia.entity_graph.application.procurement_mentions import OrganizationProfileReader
from miaoqia.entity_graph.domain.procurement_mentions import PublicOrgProfile
from miaoqia.kernel import db, reqctx
from miaoqia.sdk.canon import classify_brand, expand_org_query, is_junk_org

ENT_MIGRATIONS = str(
    Path(__file__).resolve().parents[1] / "src/miaoqia/entity_graph/migrations"
)


def test_w3b_parenthetical_legal_suffix_rejected():
    assert is_junk_org("有限公司(湖北)") is True
    assert is_junk_org("有限公司（北京）") is True
    assert is_junk_org("有限责任公司(广东)") is True
    assert is_junk_org("深圳市迈瑞生物医疗电子股份有限公司") is False
    assert is_junk_org("广州市净水有限公司") is False


def test_w3b_new_industry_park_excludes_and_siemens_medical_scoping():
    expanded, excludes = expand_org_query("新产业")
    assert "深圳市新产业生物医学工程股份有限公司" in expanded
    for park in ("新产业园", "高新产业园", "创新产业园", "新兴产业园", "新产业基地", "新产业开发"):
        assert park in excludes
    # Brand classifier rejects industrial park noise
    assert classify_brand("高新产业园", is_medical=False).tier != "A"
    assert classify_brand("创新产业园", is_medical=False).tier != "A"
    assert classify_brand("新产业生物", is_medical=True).canonical == "新产业"

    # Lookup filtering drops park noise for 新产业 and wind/energy subs for 西门子医疗
    now = datetime.now(timezone.utc)
    park_prof = PublicOrgProfile(
        profile_key="name:高新产业园", identity_basis="name_only", display_name="涡阳高新产业园投资有限公司",
        name_norm="涡阳高新产业园投资有限公司", uscc=None, source_coverage="public_procurement_notice",
        mention_count=8, award_count=0, buyer_count=8, first_seen_at=now, last_seen_at=now, linked_org_id=None,
    )
    snibe_prof = PublicOrgProfile(
        profile_key="name:snibe", identity_basis="name_only", display_name="深圳市新产业生物医学工程股份有限公司",
        name_norm="深圳市新产业生物医学工程股份有限公司", uscc=None, source_coverage="public_procurement_notice",
        mention_count=12, award_count=12, buyer_count=0, first_seen_at=now, last_seen_at=now, linked_org_id=None,
    )
    filtered_ni = OrganizationProfileReader._filter_lookup_candidates(
        "新产业", tuple(expanded), tuple(expanded), ("新产业",), [park_prof, snibe_prof], query_excludes=tuple(excludes),
    )
    assert [p.display_name for p in filtered_ni] == ["深圳市新产业生物医学工程股份有限公司"]

    wind_prof = PublicOrgProfile(
        profile_key="name:siemens-wind", identity_basis="name_only", display_name="西门子风电有限公司",
        name_norm="西门子风电有限公司", uscc=None, source_coverage="public_procurement_notice",
        mention_count=5, award_count=5, buyer_count=0, first_seen_at=now, last_seen_at=now, linked_org_id=None,
    )
    med_prof = PublicOrgProfile(
        profile_key="name:siemens-med", identity_basis="name_only", display_name="西门子医疗系统有限公司",
        name_norm="西门子医疗系统有限公司", uscc=None, source_coverage="public_procurement_notice",
        mention_count=15, award_count=15, buyer_count=0, first_seen_at=now, last_seen_at=now, linked_org_id=None,
    )
    filtered_sm = OrganizationProfileReader._filter_lookup_candidates(
        "西门子医疗", ("西门子医疗系统有限公司",), ("西门子医疗系统有限公司",), ("西门子医疗",), [wind_prof, med_prof],
    )
    assert [p.display_name for p in filtered_sm] == ["西门子医疗系统有限公司"]


def test_w3b_ent_0008_migration_seed_and_direct_alias_tier(pg_factory):
    dsns = pg_factory()
    db.migrate(dsns["owner"], ENT_MIGRATIONS)
    ent_db = db.Database(dsns["owner"])
    with reqctx.use(reqctx.Context(reqctx.Principal("entity-graph", "service"), "system", "cell", "batch")), ent_db.tx() as conn:
        rows = conn.execute(
            text("""
                SELECT alias_norm, canonical_name, match_kind
                FROM ent_canonical_aliases
                WHERE entity_kind = 'org' AND status = 'active'
            """)
        ).mappings().all()
        by_alias = {r["alias_norm"]: (r["canonical_name"], r["match_kind"]) for r in rows}
        assert by_alias["中国联通"] == ("中国联合网络通信有限公司", "prefix")
        assert by_alias["广州净水"] == ("广州市净水有限公司", "exact")
        assert by_alias["浙建"] == ("浙江省建设投资集团股份有限公司", "prefix")
        assert by_alias["新产业生物"] == ("深圳市新产业生物医学工程股份有限公司", "exact")
        assert by_alias["迪瑞"] == ("迪瑞医疗科技股份有限公司", "exact")
        assert by_alias["迈克生物"] == ("迈克生物股份有限公司", "exact")
        assert by_alias["西门子医疗"] == ("西门子医疗系统有限公司", "prefix")

        # Verify DB aliases are promoted into Direct Tier (not demoted to Tier 3 umbrella)
        d_exact, d_pref, _u_exact, _u_pref = OrganizationProfileReader._split_direct_vs_umbrella(
            "未知简称",
            ("未知简称", "某种目标医院"),
            ("未知简称", "某种目标医院"),
            db_aliases=("某种目标医院",),
        )
        assert "某种目标医院" in d_exact and "某种目标医院" in d_pref
    ent_db.close()
