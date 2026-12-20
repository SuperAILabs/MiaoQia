"""ADR-0011 version-table archival & serial single-table compaction CLI (`mq-version-compact`)."""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from compression import zstd
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Protocol
import uuid

import boto3
import psycopg

from miaoqia.evidence.extensions import packs as ext_packs

from .heavy_disk_lock import acquire_heavy_disk_lock

DOM_TABLE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("dom", "dom_version_requirements", "dom_requirements_immutable"),
    ("dom", "dom_notice_links", "dom_notice_links_immutable"),
    ("dom", "dom_notice_link_resolutions", "dom_notice_link_resolutions_immutable"),
    ("dom", "dom_project_dependencies", "dom_project_dependencies_immutable"),
    ("dom", "dom_fact_versions", "dom_fact_versions_immutable"),
)
EVD_TABLE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("evd", "evd_extraction_revisions", "evd_extraction_revisions_immutable"),
)
OPTIONAL_EVD_TABLE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("evd", "evd_evidence_refs", "evd_evidence_refs_immutable"),
)
ALL_TABLE_SPECS: tuple[tuple[str, str, str], ...] = DOM_TABLE_SPECS + EVD_TABLE_SPECS
TABLE_SPEC_BY_NAME: dict[str, tuple[str, str, str]] = {
    t: spec for spec in (ALL_TABLE_SPECS + OPTIONAL_EVD_TABLE_SPECS) for t in (spec[1],)
}

_DEFAULT_ZSTD_LEVEL = 6
_DRY_RUN_SAMPLE_ROWS = 200
_VACUUM_SAFETY_MULTIPLIER = 1.5
_TABLE_PK_EXPR: dict[str, str] = {
    "dom_fact_versions": "t.fact_id || ':' || t.version::text",
    "dom_version_requirements": "t.fact_id || ':' || t.version::text",
    "dom_notice_links": "t.notice_id || ':' || t.notice_version::text",
    "dom_notice_link_resolutions": "t.notice_id || ':' || t.notice_version::text || ':' || t.rule_version",
    "dom_project_dependencies": "t.project_id || ':' || t.project_version::text || ':' || t.notice_id",
    "evd_extraction_revisions": "t.id",
    "evd_evidence_refs": "t.id",
}
_DEFAULT_WRITER_ROLES_BY_DB: dict[str, tuple[str, ...]] = {
    "dom": ("dom_app",),
    "evd": ("evd_app",),
}


_EV_REF_RE = re.compile(r"\bev_[0-9A-HJKMNP-TV-Z]{26}\b")


def _extract_row_pk(table_name: str, row: dict[str, Any]) -> str:
    if table_name in ("dom_fact_versions", "dom_version_requirements"):
        return f"{row['fact_id']}:{row['version']}"
    if table_name == "dom_notice_links":
        return f"{row['notice_id']}:{row['notice_version']}"
    if table_name == "dom_notice_link_resolutions":
        return f"{row['notice_id']}:{row['notice_version']}:{row['rule_version']}"
    if table_name == "dom_project_dependencies":
        return f"{row['project_id']}:{row['project_version']}:{row['notice_id']}"
    if table_name == "evd_extraction_revisions":
        return str(row["id"])
    if table_name == "evd_evidence_refs":
        return str(row["id"])
    raise ValueError(f"Unsupported table: {table_name}")


def _extract_ev_refs(obj: Any) -> list[str]:
    found: set[str] = set()
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            found.update(_EV_REF_RE.findall(cur))
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return sorted(found)


def _python_pk_fingerprint(pks: Iterable[str]) -> dict[str, Any]:
    count = 0
    xor_val = 0
    sum_val = 0
    for pk in pks:
        digest = hashlib.md5(pk.encode("utf-8")).digest()
        h0 = int.from_bytes(digest[:8], "big", signed=True)
        h1 = int.from_bytes(digest[8:16], "big", signed=True)
        xor_val ^= h0
        sum_val += h1
        count += 1
    return {
        "row_count": count,
        "pk_xor_hash": xor_val,
        "pk_sum_hash": str(sum_val),
        "pk_hash_alg": "md5_64x2",
    }


def _compute_prunable_pk_fingerprint(
    cur: psycopg.Cursor,
    *,
    table_name: str,
    predicate_sql: str,
) -> dict[str, Any]:
    """Compute an order-independent PK-set cardinality + md5_64x2 hash fingerprint for archival/delete/cold-readback parity."""
    pk_expr = _TABLE_PK_EXPR[table_name]
    cur.execute(
        f"""
        SELECT
            count(*)::bigint,
            COALESCE(bit_xor(('x' || substr(md5(({pk_expr})::text), 1, 16))::bit(64)::bigint), 0)::bigint,
            COALESCE(sum((('x' || substr(md5(({pk_expr})::text), 17, 16))::bit(64)::bigint)::numeric), 0)::text
        FROM public.{table_name} t
        WHERE {predicate_sql}
        """
    )
    row_cnt, xor_hash, sum_hash = cur.fetchone()
    return {
        "row_count": int(row_cnt or 0),
        "pk_xor_hash": int(xor_hash or 0),
        "pk_sum_hash": str(sum_hash or "0"),
        "pk_hash_alg": "md5_64x2",
    }


def _assert_no_active_writers(
    cur: psycopg.Cursor,
    *,
    db_name: str,
    writer_roles: tuple[str, ...],
) -> None:
    """Fail closed if any writer role holds an active/open session in the target database."""
    if not writer_roles:
        return
    cur.execute(
        """
        SELECT pid, usename, COALESCE(state, ''), COALESCE(application_name, '')
        FROM pg_stat_activity
        WHERE datname = current_database()
          AND pid <> pg_backend_pid()
          AND usename = ANY(%s)
        ORDER BY pid
        LIMIT 10
        """,
        (list(writer_roles),),
    )
    sessions = cur.fetchall()
    if sessions:
        desc = ", ".join(f"{r[1]}(pid={r[0]},state={r[2]})" for r in sessions)
        raise RuntimeError(f"Refusing compaction on {db_name}: active writer session(s) detected: {desc}")


@dataclass(frozen=True)
class ArchivePart:
    key: str
    rows: int
    raw_bytes: int
    compressed_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "rows": self.rows,
            "raw_bytes": self.raw_bytes,
            "compressed_bytes": self.compressed_bytes,
            "sha256": self.sha256,
        }


class ArchiveSink(Protocol):
    def check_access(self) -> None: ...
    def put_bytes(self, relative_key: str, data: bytes) -> None: ...
    def get_bytes(self, relative_key: str) -> bytes: ...
    def stat_size(self, relative_key: str) -> int | None: ...
    def describe(self) -> str: ...


class LocalArchiveSink:
    def __init__(self, root: str | Path, prefix: str) -> None:
        self.root = Path(root)
        self.prefix = prefix.strip("/")

    def _path(self, relative_key: str) -> Path:
        full = f"{self.prefix}/{relative_key}" if self.prefix else relative_key
        return self.root / full

    def check_access(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def put_bytes(self, relative_key: str, data: bytes) -> None:
        target = self._path(relative_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def get_bytes(self, relative_key: str) -> bytes:
        target = self._path(relative_key)
        if not target.is_file():
            raise FileNotFoundError(f"Archive object not found: {relative_key}")
        return target.read_bytes()

    def stat_size(self, relative_key: str) -> int | None:
        target = self._path(relative_key)
        return target.stat().st_size if target.is_file() else None

    def describe(self) -> str:
        return f"file://{self.root / self.prefix}"


class S3ArchiveSink:
    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        prefix: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
    ) -> None:
        self.endpoint = endpoint
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
        )

    def _key(self, relative_key: str) -> str:
        rel = relative_key.lstrip("/")
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def check_access(self) -> None:
        self._client.head_bucket(Bucket=self.bucket)

    def put_bytes(self, relative_key: str, data: bytes) -> None:
        self._client.put_object(Bucket=self.bucket, Key=self._key(relative_key), Body=data)

    def get_bytes(self, relative_key: str) -> bytes:
        resp = self._client.get_object(Bucket=self.bucket, Key=self._key(relative_key))
        return resp["Body"].read()

    def stat_size(self, relative_key: str) -> int | None:
        try:
            resp = self._client.head_object(Bucket=self.bucket, Key=self._key(relative_key))
            return int(resp["ContentLength"])
        except Exception:
            return None

    def describe(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}"


def _table_exists(cur: psycopg.Cursor, table_name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table_name}",))
    return bool(cur.fetchone()[0])


def _table_size_bytes(cur: psycopg.Cursor, table_name: str) -> int:
    cur.execute("SELECT pg_total_relation_size(%s::regclass)::bigint", (f"public.{table_name}",))
    return int(cur.fetchone()[0])


def _trigger_enabled(cur: psycopg.Cursor, table_name: str, trigger_name: str) -> str | None:
    cur.execute(
        "SELECT tgenabled::text FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = %s",
        (f"public.{table_name}", trigger_name),
    )
    row = cur.fetchone()
    return str(row[0]) if row else None


def _disk_free_bytes(disk_path: str | Path) -> int:
    return int(shutil.disk_usage(disk_path).free)


def _check_res_guard(res_dsn: str | None) -> dict[str, int] | None:
    if not res_dsn:
        return None
    with psycopg.connect(res_dsn, autocommit=True) as conn, conn.cursor() as cur:
        counts: dict[str, int] = {}
        for tbl in ("res_cases", "res_reports"):
            if _table_exists(cur, tbl):
                cur.execute(f"SELECT count(*)::bigint FROM public.{tbl}")
                counts[tbl] = int(cur.fetchone()[0])
            else:
                counts[tbl] = 0
    if any(v > 0 for v in counts.values()):
        raise RuntimeError(f"Refusing historical version compaction while research records exist: {counts}")
    return counts


def _populate_dom_keep_temp_table(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        unions = [
            "SELECT id AS fact_id, current_version AS version FROM dom_facts",
            """
            SELECT DISTINCT d.notice_id AS fact_id, d.notice_version AS version
            FROM dom_project_dependencies d
            JOIN dom_facts p ON p.id = d.project_id AND p.current_version = d.project_version
            """,
            """
            SELECT DISTINCT ON (nl.notice_id) nl.notice_id AS fact_id, nl.notice_version AS version
            FROM dom_notice_links nl
            WHERE nl.status = 'confirmed'
            ORDER BY nl.notice_id, nl.notice_version DESC
            """,
            """
            SELECT DISTINCT ON (nl.notice_id) nl.notice_id AS fact_id, nl.notice_version AS version
            FROM dom_notice_links nl
            ORDER BY nl.notice_id, nl.notice_version DESC
            """,
        ]
        optional_queries = (
            ("dom_search_projection", "SELECT fact_id, public_version AS version FROM dom_search_projection"),
            ("dom_proc_notices_current", "SELECT fact_id, current_version AS version FROM dom_proc_notices_current"),
            ("dom_award_lines", "SELECT DISTINCT fact_id, fact_version AS version FROM dom_award_lines"),
            ("dom_award_brand_lines", "SELECT DISTINCT fact_id, fact_version AS version FROM dom_award_brand_lines"),
            ("dom_award_item_quotes", "SELECT DISTINCT fact_id, fact_version AS version FROM dom_award_item_quotes"),
            ("dom_notice_search_enrichments", "SELECT fact_id, fact_version AS version FROM dom_notice_search_enrichments"),
            ("dom_fact_retractions", "SELECT fact_id, fact_version AS version FROM dom_fact_retractions"),
            (
                "dom_notice_link_resolutions",
                """
                SELECT DISTINCT ON (nlr.notice_id) nlr.notice_id AS fact_id, nlr.notice_version AS version
                FROM dom_notice_link_resolutions nlr
                ORDER BY nlr.notice_id, nlr.notice_version DESC, nlr.recorded_at DESC
                """,
            ),
            (
                "dom_enrichment_receipts",
                "SELECT notice_id AS fact_id, output_version AS version FROM dom_enrichment_receipts",
            ),
            (
                "dom_enrichment_receipts",
                "SELECT notice_id AS fact_id, parent_version AS version FROM dom_enrichment_receipts",
            ),
            (
                "dom_enrichment_receipts",
                "SELECT notice_id AS fact_id, source_base_version AS version FROM dom_enrichment_receipts",
            ),
        )
        seen_tables: dict[str, bool] = {}
        for tbl, sql in optional_queries:
            if tbl not in seen_tables:
                seen_tables[tbl] = _table_exists(cur, tbl)
            if seen_tables[tbl]:
                unions.append(sql)

        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_dom_keep")
        union_sql = "\nUNION\n".join(f"({q.strip()})" for q in unions)
        cur.execute(f"CREATE TEMP TABLE _c1_dom_keep ON COMMIT DROP AS\n{union_sql}")
        cur.execute("CREATE UNIQUE INDEX ON pg_temp._c1_dom_keep (fact_id, version)")


def _dom_prunable_predicate(table_name: str, alias: str = "t") -> str:
    if table_name == "dom_version_requirements":
        return f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_dom_keep k WHERE k.fact_id = {alias}.fact_id AND k.version = {alias}.version)"
    if table_name in ("dom_notice_links", "dom_notice_link_resolutions"):
        return f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_dom_keep k WHERE k.fact_id = {alias}.notice_id AND k.version = {alias}.notice_version)"
    if table_name == "dom_project_dependencies":
        return (
            f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_dom_keep kp WHERE kp.fact_id = {alias}.project_id AND kp.version = {alias}.project_version) "
            f"OR NOT EXISTS (SELECT 1 FROM pg_temp._c1_dom_keep kn WHERE kn.fact_id = {alias}.notice_id AND kn.version = {alias}.notice_version)"
        )
    if table_name == "dom_fact_versions":
        return f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_dom_keep k WHERE k.fact_id = {alias}.fact_id AND k.version = {alias}.version)"
    raise ValueError(f"Unsupported dom table: {table_name}")


def _collect_kept_dom_revision_refs(dom_conn: psycopg.Connection) -> list[str]:
    """Return every revision_ref pinned by kept dom_fact_versions rows."""
    _populate_dom_keep_temp_table(dom_conn)
    with dom_conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT rev_ref
            FROM (
                SELECT fv.revision_ref AS rev_ref
                FROM public.dom_fact_versions fv
                JOIN pg_temp._c1_dom_keep k
                  ON k.fact_id = fv.fact_id AND k.version = fv.version
                UNION ALL
                SELECT fv.content->>'revision_ref' AS rev_ref
                FROM public.dom_fact_versions fv
                JOIN pg_temp._c1_dom_keep k
                  ON k.fact_id = fv.fact_id AND k.version = fv.version
                UNION ALL
                SELECT se.revision_ref AS rev_ref
                FROM public.dom_notice_search_enrichments se
                UNION ALL
                SELECT fr.revision_ref AS rev_ref
                FROM public.dom_fact_retractions fr
                UNION ALL
                SELECT q.revision_ref AS rev_ref
                FROM public.dom_award_item_quotes q
            ) refs
            WHERE rev_ref IS NOT NULL AND rev_ref <> ''
        """)
        return [str(r[0]) for r in cur.fetchall()]


def _load_active_extractor_refs(packs_dir: str | Path | None) -> list[str]:
    if not packs_dir:
        return []
    pdir = Path(packs_dir)
    if not pdir.is_dir():
        return []
    return sorted({pe.ref for pe in ext_packs.load(pdir)})


def _populate_evd_keep_temp_table(
    evd_conn: psycopg.Connection,
    dom_kept_rev_refs: list[str],
    active_extractor_refs: list[str],
) -> None:
    with evd_conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_dom_refs")
        cur.execute("CREATE TEMP TABLE _c1_dom_refs (revision_id text PRIMARY KEY) ON COMMIT DROP")
        if dom_kept_rev_refs:
            with cur.copy("COPY pg_temp._c1_dom_refs (revision_id) FROM STDIN") as cp:
                for ref in dom_kept_rev_refs:
                    cp.write_row((ref,))

        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_evd_keep")
        unions = [
            "SELECT revision_id FROM pg_temp._c1_dom_refs",
            """
            SELECT DISTINCT ON (snapshot_id) id AS revision_id
            FROM public.evd_extraction_revisions
            WHERE extractor NOT LIKE 'proc.llm-cleaner@%'
            ORDER BY snapshot_id, created_at DESC, id DESC
            """,
            """
            SELECT DISTINCT ON (snapshot_id) id AS revision_id
            FROM public.evd_extraction_revisions
            WHERE extractor LIKE 'proc.llm-cleaner@%'
            ORDER BY snapshot_id, created_at DESC, id DESC
            """,
        ]
        if _table_exists(cur, "evd_enrichments"):
            unions.append("SELECT revision_ref AS revision_id FROM public.evd_enrichments WHERE revision_ref IS NOT NULL")
        if _table_exists(cur, "evd_boq_parse_runs"):
            unions.append("SELECT revision_id FROM public.evd_boq_parse_runs WHERE revision_id IS NOT NULL")

        if active_extractor_refs:
            cur.execute("DROP TABLE IF EXISTS pg_temp._c1_active_ext")
            cur.execute("CREATE TEMP TABLE _c1_active_ext (extractor text PRIMARY KEY) ON COMMIT DROP")
            with cur.copy("COPY pg_temp._c1_active_ext (extractor) FROM STDIN") as cp:
                for eref in active_extractor_refs:
                    cp.write_row((eref,))
            unions.append("""
                SELECT r.id AS revision_id
                FROM public.evd_extraction_revisions r
                JOIN pg_temp._c1_active_ext ae ON ae.extractor = r.extractor
            """)

        union_sql = "\nUNION\n".join(f"({q.strip()})" for q in unions)
        cur.execute(f"CREATE TEMP TABLE _c1_evd_keep ON COMMIT DROP AS\n{union_sql}")
        cur.execute("CREATE UNIQUE INDEX ON pg_temp._c1_evd_keep (revision_id)")


def _evd_prunable_predicate(alias: str = "t") -> str:
    return f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_evd_keep k WHERE k.revision_id = {alias}.id)"


def _ev_ref_prunable_predicate(alias: str = "t") -> str:
    return f"NOT EXISTS (SELECT 1 FROM pg_temp._c1_ev_ref_keep k WHERE k.ev_id = {alias}.id)"


def _stream_ev_matches_to_copy(
    src_conn: psycopg.Connection,
    sql_query: str,
    params: Sequence[Any],
    cp,
    *,
    chunk_rows: int = 10000,
) -> int:
    written = 0
    with src_conn.cursor(name=f"c1ev_{uuid.uuid4().hex[:8]}") as cur:
        cur.itersize = chunk_rows
        cur.execute(sql_query, params)
        while True:
            batch = cur.fetchmany(chunk_rows)
            if not batch:
                break
            for row in batch:
                val = row[0]
                if val:
                    cp.write_row((str(val),))
                    written += 1
    return written


def _populate_ev_ref_keep_table_streaming(
    evd_conn: psycopg.Connection,
    *,
    dom_owner_dsn: str,
    ent_owner_dsn: str,
    dom_kept_only: bool,
    evd_kept_rev_refs: list[str] | None,
    active_extractor_refs: list[str],
) -> None:
    """Populate pg_temp._c1_ev_ref_keep inside evd_conn using bounded streaming COPY (zero full ev_* Python set)."""
    ev_pat = r"ev_[0-9A-HJKMNP-TV-Z]{26}"
    with evd_conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_ev_ref_keep_stage")
        cur.execute("CREATE TEMP TABLE _c1_ev_ref_keep_stage (ev_id text) ON COMMIT DROP")

        # 1) Insert evd-local references directly inside PostgreSQL (0 bytes transferred through Python)
        if evd_kept_rev_refs is not None:
            _populate_evd_keep_temp_table(evd_conn, evd_kept_rev_refs, active_extractor_refs)
            cur.execute(
                """
                INSERT INTO pg_temp._c1_ev_ref_keep_stage (ev_id)
                SELECT m[1]
                FROM public.evd_extraction_revisions r
                JOIN pg_temp._c1_evd_keep k ON k.revision_id = r.id
                CROSS JOIN LATERAL regexp_matches(r.facts::text, %s, 'g') AS m
                """,
                (ev_pat,),
            )
        else:
            cur.execute(
                """
                INSERT INTO pg_temp._c1_ev_ref_keep_stage (ev_id)
                SELECT m[1]
                FROM public.evd_extraction_revisions r
                CROSS JOIN LATERAL regexp_matches(r.facts::text, %s, 'g') AS m
                """,
                (ev_pat,),
            )
        if _table_exists(cur, "evd_boq_parse_runs"):
            cur.execute(
                """
                INSERT INTO pg_temp._c1_ev_ref_keep_stage (ev_id)
                SELECT m[1]
                FROM public.evd_boq_parse_runs b
                CROSS JOIN LATERAL regexp_matches(COALESCE(b.extracted_rows::text, ''), %s, 'g') AS m
                """,
                (ev_pat,),
            )

        # 2) Stream dom + ent references in bounded chunks via COPY FROM STDIN
        with cur.copy("COPY pg_temp._c1_ev_ref_keep_stage (ev_id) FROM STDIN") as cp:
            with psycopg.connect(dom_owner_dsn, autocommit=False) as dom_conn:
                dom_conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    with dom_conn.cursor() as dcur:
                        has_al = _table_exists(dcur, "dom_award_lines")
                        has_abl = _table_exists(dcur, "dom_award_brand_lines")
                        has_aiq = _table_exists(dcur, "dom_award_item_quotes")
                        has_se = _table_exists(dcur, "dom_notice_search_enrichments")
                        has_er = _table_exists(dcur, "dom_enrichment_receipts")
                    if dom_kept_only:
                        _populate_dom_keep_temp_table(dom_conn)
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT m[1]
                            FROM public.dom_fact_versions fv
                            JOIN pg_temp._c1_dom_keep k ON k.fact_id = fv.fact_id AND k.version = fv.version
                            CROSS JOIN LATERAL regexp_matches(fv.content::text, %s, 'g') AS m
                            """,
                            (ev_pat,),
                            cp,
                        )
                    else:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT m[1]
                            FROM public.dom_fact_versions fv
                            CROSS JOIN LATERAL regexp_matches(fv.content::text, %s, 'g') AS m
                            """,
                            (ev_pat,),
                            cp,
                        )
                    if has_al:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT ev FROM (
                                SELECT winner_evidence_ref AS ev FROM public.dom_award_lines
                                UNION ALL SELECT amount_evidence_ref FROM public.dom_award_lines
                                UNION ALL SELECT brand_evidence_ref FROM public.dom_award_lines
                            ) s WHERE ev IS NOT NULL AND ev <> ''
                            """,
                            (),
                            cp,
                        )
                    if has_abl:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            "SELECT brand_evidence_ref FROM public.dom_award_brand_lines WHERE brand_evidence_ref IS NOT NULL AND brand_evidence_ref <> ''",
                            (),
                            cp,
                        )
                    if has_aiq:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT ev FROM (
                                SELECT item_evidence_ref AS ev FROM public.dom_award_item_quotes
                                UNION ALL SELECT brand_evidence_ref FROM public.dom_award_item_quotes
                                UNION ALL SELECT model_evidence_ref FROM public.dom_award_item_quotes
                                UNION ALL SELECT unit_price_evidence_ref FROM public.dom_award_item_quotes
                                UNION ALL SELECT total_price_evidence_ref FROM public.dom_award_item_quotes
                                UNION ALL SELECT winner_evidence_ref FROM public.dom_award_item_quotes
                            ) s WHERE ev IS NOT NULL AND ev <> ''
                            """,
                            (),
                            cp,
                        )
                    if has_se:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT m[1]
                            FROM public.dom_notice_search_enrichments se
                            CROSS JOIN LATERAL regexp_matches(
                                COALESCE(se.search_keywords::text, '') || ' ' ||
                                COALESCE(se.flexible_attributes::text, '') || ' ' ||
                                COALESCE(se.decision_brief::text, '') || ' ' ||
                                COALESCE(se.semantic_tags::text, ''),
                                %s, 'g'
                            ) AS m
                            """,
                            (ev_pat,),
                            cp,
                        )
                    if has_er:
                        _stream_ev_matches_to_copy(
                            dom_conn,
                            """
                            SELECT m[1]
                            FROM public.dom_enrichment_receipts r
                            CROSS JOIN LATERAL regexp_matches(
                                COALESCE(r.evidence_refs::text, '') || ' ' || COALESCE(r.outputs::text, ''),
                                %s, 'g'
                            ) AS m
                            """,
                            (ev_pat,),
                            cp,
                        )
                finally:
                    dom_conn.rollback()

            with psycopg.connect(ent_owner_dsn, autocommit=False) as ent_conn:
                ent_conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    with ent_conn.cursor() as ncur:
                        has_ov = _table_exists(ncur, "ent_organization_versions")
                        has_om = _table_exists(ncur, "ent_public_org_mentions")
                    if has_ov:
                        _stream_ev_matches_to_copy(
                            ent_conn,
                            """
                            SELECT ev FROM (
                                SELECT name_evidence_ref AS ev FROM public.ent_organization_versions
                                UNION ALL SELECT identifier_evidence_ref FROM public.ent_organization_versions
                            ) s WHERE ev IS NOT NULL AND ev <> ''
                            """,
                            (),
                            cp,
                        )
                    if has_om:
                        _stream_ev_matches_to_copy(
                            ent_conn,
                            "SELECT evidence_ref FROM public.ent_public_org_mentions WHERE evidence_ref IS NOT NULL AND evidence_ref <> ''",
                            (),
                            cp,
                        )
                finally:
                    ent_conn.rollback()

        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_ev_ref_keep")
        cur.execute(
            """
            CREATE TEMP TABLE _c1_ev_ref_keep ON COMMIT DROP AS
            SELECT DISTINCT ev_id FROM pg_temp._c1_ev_ref_keep_stage
            WHERE ev_id IS NOT NULL AND ev_id <> ''
            """
        )
        cur.execute("CREATE UNIQUE INDEX ON pg_temp._c1_ev_ref_keep (ev_id)")
        cur.execute("DROP TABLE IF EXISTS pg_temp._c1_ev_ref_keep_stage")


def _find_unindexed_incoming_fks(cur: psycopg.Cursor, table_name: str) -> list[dict[str, Any]]:
    """Return incoming foreign keys referencing `table_name` that lack a supporting leading index."""
    cur.execute(
        """
        WITH target_fks AS (
            SELECT
                c.oid AS conoid,
                c.conname,
                c.conrelid,
                rel.relname AS referencing_table,
                c.conkey,
                (
                    SELECT array_agg(a.attname ORDER BY u.ord)
                    FROM unnest(c.conkey) WITH ORDINALITY AS u(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = u.attnum
                ) AS fk_columns
            FROM pg_constraint c
            JOIN pg_class rel ON rel.oid = c.conrelid
            WHERE c.contype = 'f'
              AND c.confrelid = ('public.' || %s)::regclass
        ),
        child_indexes AS (
            SELECT
                i.indrelid,
                ic.relname AS index_name,
                am.amname,
                i.indisvalid,
                i.indisready,
                string_to_array(i.indkey::text, ' ')::smallint[] AS key_attnums,
                i.indpred,
                pg_get_expr(i.indpred, i.indrelid) AS pred_expr
            FROM pg_index i
            JOIN pg_class ic ON ic.oid = i.indexrelid
            JOIN pg_am am ON am.oid = ic.relam
            WHERE i.indrelid IN (SELECT conrelid FROM target_fks)
              AND i.indisvalid
              AND i.indisready
              AND am.amname = 'btree'
        )
        SELECT
            fk.referencing_table,
            fk.conname,
            fk.fk_columns
        FROM target_fks fk
        WHERE NOT EXISTS (
            SELECT 1
            FROM child_indexes idx
            WHERE idx.indrelid = fk.conrelid
              AND cardinality(idx.key_attnums) >= 1
              AND idx.key_attnums[1] = ANY(fk.conkey)
              AND (
                    idx.indpred IS NULL
                    OR (
                        cardinality(fk.fk_columns) = 1
                        AND lower(regexp_replace(idx.pred_expr, '[()\\s]+', ' ', 'g'))
                            LIKE ('%%' || lower(fk.fk_columns[1]) || ' is not null%%')
                    )
                  )
        )
        ORDER BY fk.referencing_table, fk.conname
        """,
        (table_name,),
    )
    return [
        {
            "referencing_table": str(r[0]),
            "constraint": str(r[1]),
            "columns": list(r[2] or ()),
        }
        for r in cur.fetchall()
    ]


def _estimate_zstd_archive_bytes(
    cur: psycopg.Cursor,
    table_name: str,
    predicate_sql: str,
    prunable_rows: int,
) -> int:
    if prunable_rows <= 0:
        return 0
    cur.execute(
        f"SELECT row_to_json(t)::text FROM public.{table_name} t WHERE {predicate_sql} LIMIT %s",
        (_DRY_RUN_SAMPLE_ROWS,),
    )
    sample_lines = [r[0].encode("utf-8") for r in cur.fetchall() if r[0]]
    if not sample_lines:
        return 0
    raw = b"\n".join(sample_lines) + b"\n"
    comp_len = len(zstd.compress(raw, level=_DEFAULT_ZSTD_LEVEL))
    return int(round(comp_len * (prunable_rows / len(sample_lines))))


def _plan_table_compaction(
    conn: psycopg.Connection,
    *,
    db_name: str,
    table_name: str,
    predicate_sql: str,
    disk_path: str | Path,
    min_headroom_bytes: int,
    include_archive_estimate: bool = True,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        if not _table_exists(cur, table_name):
            return {
                "database": db_name,
                "table": table_name,
                "exists": False,
                "total_rows": 0,
                "keep_rows": 0,
                "prunable_rows": 0,
                "current_bytes": 0,
                "estimated_live_bytes": 0,
                "estimated_reclaim_bytes": 0,
                "estimated_archive_bytes": 0,
                "missing_fk_indexes": [],
                "free_disk_bytes": _disk_free_bytes(disk_path),
                "headroom_ok": True,
            }
        cur.execute(
            f"SELECT count(*)::bigint, count(*) FILTER (WHERE {predicate_sql})::bigint FROM public.{table_name} t"
        )
        total_rows, prunable_rows = (int(x) for x in cur.fetchone())
        keep_rows = total_rows - prunable_rows
        current_bytes = _table_size_bytes(cur, table_name)
        est_live = int(round(current_bytes * (keep_rows / total_rows))) if total_rows > 0 else 0
        est_reclaim = max(0, current_bytes - est_live)
        est_archive = (
            _estimate_zstd_archive_bytes(cur, table_name, predicate_sql, prunable_rows)
            if include_archive_estimate
            else 0
        )
        missing_fk_indexes = _find_unindexed_incoming_fks(cur, table_name)
    free_bytes = _disk_free_bytes(disk_path)
    required_for_vacuum = int(round(est_live * _VACUUM_SAFETY_MULTIPLIER)) + min_headroom_bytes + est_archive
    return {
        "database": db_name,
        "table": table_name,
        "exists": True,
        "total_rows": total_rows,
        "keep_rows": keep_rows,
        "prunable_rows": prunable_rows,
        "current_bytes": current_bytes,
        "estimated_live_bytes": est_live,
        "estimated_reclaim_bytes": est_reclaim,
        "estimated_archive_bytes": est_archive,
        "missing_fk_indexes": missing_fk_indexes,
        "free_disk_bytes": free_bytes,
        "required_bytes_for_vacuum": required_for_vacuum,
        "headroom_ok": free_bytes >= required_for_vacuum,
    }


def _archive_table_prunable_rows(
    conn: psycopg.Connection,
    *,
    run_id: str,
    db_name: str,
    table_name: str,
    predicate_sql: str,
    expected_rows: int,
    sink: ArchiveSink,
    chunk_rows: int,
) -> dict[str, Any]:
    with conn.cursor() as fcur:
        pk_fingerprint = _compute_prunable_pk_fingerprint(fcur, table_name=table_name, predicate_sql=predicate_sql)
    if pk_fingerprint["row_count"] != expected_rows:
        raise RuntimeError(
            f"Prunable row count mismatch during fingerprint on {table_name}: "
            f"fp={pk_fingerprint['row_count']} expected={expected_rows}"
        )

    parts: list[ArchivePart] = []
    total_rows = 0
    total_raw = 0
    total_comp = 0
    part_idx = 0

    with conn.cursor(name=f"c1_{table_name}_{uuid.uuid4().hex[:8]}") as cur:
        cur.itersize = chunk_rows
        cur.execute(f"SELECT row_to_json(t)::text FROM public.{table_name} t WHERE {predicate_sql}")
        while True:
            batch = cur.fetchmany(chunk_rows)
            if not batch:
                break
            lines = [row[0].encode("utf-8") for row in batch]
            raw_bytes = b"\n".join(lines) + b"\n"
            comp_bytes = zstd.compress(raw_bytes, level=_DEFAULT_ZSTD_LEVEL)
            sha256_hex = hashlib.sha256(comp_bytes).hexdigest()
            rel_key = f"{run_id}/{table_name}/part-{part_idx:05d}.jsonl.zst"
            sink.put_bytes(rel_key, comp_bytes)
            part = ArchivePart(
                key=rel_key,
                rows=len(lines),
                raw_bytes=len(raw_bytes),
                compressed_bytes=len(comp_bytes),
                sha256=sha256_hex,
            )
            parts.append(part)
            total_rows += part.rows
            total_raw += part.raw_bytes
            total_comp += part.compressed_bytes
            part_idx += 1

    if total_rows != expected_rows:
        raise RuntimeError(
            f"Archive row mismatch on {table_name}: archived={total_rows} expected={expected_rows}"
        )

    manifest = {
        "schema": "miaoqia.c1.version_archive/v1",
        "run_id": run_id,
        "database": db_name,
        "table": table_name,
        "total_rows": total_rows,
        "pk_fingerprint": pk_fingerprint,
        "total_raw_bytes": total_raw,
        "total_compressed_bytes": total_comp,
        "zstd_level": _DEFAULT_ZSTD_LEVEL,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "parts": [p.to_dict() for p in parts],
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_key = f"{run_id}/{table_name}/manifest.json"
    sink.put_bytes(manifest_key, manifest_bytes)

    # Mandatory post-upload verification BEFORE any delete
    m_size = sink.stat_size(manifest_key)
    if m_size != len(manifest_bytes):
        raise RuntimeError(f"Archive manifest verification failed for {manifest_key}: got size={m_size}, expected={len(manifest_bytes)}")
    for p in parts:
        p_size = sink.stat_size(p.key)
        if p_size != p.compressed_bytes:
            raise RuntimeError(f"Archive part verification failed for {p.key}: got size={p_size}, expected={p.compressed_bytes}")

    manifest["manifest_key"] = manifest_key
    return manifest


def _require_headroom_before_step(
    *,
    stage_label: str,
    table_name: str,
    est_live_bytes: int,
    disk_path: str | Path,
    min_headroom_bytes: int,
) -> int:
    free_bytes = _disk_free_bytes(disk_path)
    required = int(round(est_live_bytes * _VACUUM_SAFETY_MULTIPLIER)) + min_headroom_bytes
    if free_bytes < required:
        raise RuntimeError(
            f"Insufficient free disk before {stage_label} on {table_name}: free={free_bytes} required={required}"
        )
    return free_bytes


def _delete_and_vacuum_single_table(
    owner_dsn: str,
    *,
    db_name: str,
    table_name: str,
    trigger_name: str,
    predicate_sql: str,
    setup_keep_fn,
    expected_delete_rows: int,
    expected_pk_fingerprint: dict[str, Any],
    writer_roles: tuple[str, ...],
    est_live_bytes: int,
    disk_path: str | Path,
    min_headroom_bytes: int,
) -> dict[str, Any]:
    _require_headroom_before_step(
        stage_label="DELETE",
        table_name=table_name,
        est_live_bytes=est_live_bytes,
        disk_path=disk_path,
        min_headroom_bytes=min_headroom_bytes,
    )

    with psycopg.connect(owner_dsn, autocommit=False) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtext('miaoqia:version_compact'), hashtext(%s))",
                    (f"{db_name}:{table_name}",),
                )
                if not bool(cur.fetchone()[0]):
                    raise RuntimeError(f"Refusing compaction on {table_name}: concurrent version_compact lock held")
                _assert_no_active_writers(cur, db_name=db_name, writer_roles=writer_roles)
            setup_keep_fn(conn)
            with conn.cursor() as cur:
                current_fp = _compute_prunable_pk_fingerprint(cur, table_name=table_name, predicate_sql=predicate_sql)
                if current_fp != expected_pk_fingerprint or current_fp["row_count"] != expected_delete_rows:
                    raise RuntimeError(
                        f"Prunable PK-set fingerprint drifted between archive and delete on {table_name}: "
                        f"archived={expected_pk_fingerprint} current={current_fp}"
                    )
                cur.execute(f"ALTER TABLE public.{table_name} DISABLE TRIGGER {trigger_name}")
                cleared_cleaning_runs = 0
                if db_name == "evd" and table_name == "evd_extraction_revisions" and _table_exists(cur, "evd_cleaning_runs"):
                    cur.execute("""
                        UPDATE public.evd_cleaning_runs cr
                        SET revision_id = NULL
                        WHERE cr.revision_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM pg_temp._c1_evd_keep k WHERE k.revision_id = cr.revision_id
                          )
                    """)
                    cleared_cleaning_runs = int(cur.rowcount or 0)
                cur.execute(f"DELETE FROM public.{table_name} t WHERE {predicate_sql}")
                deleted_rows = int(cur.rowcount or 0)
                if deleted_rows != expected_delete_rows:
                    raise RuntimeError(
                        f"Deleted row count mismatch on {table_name}: deleted={deleted_rows} archived={expected_delete_rows}"
                    )
                cur.execute(f"ALTER TABLE public.{table_name} ENABLE TRIGGER {trigger_name}")

        with conn.cursor() as cur:
            trig_state = _trigger_enabled(cur, table_name, trigger_name)
            if trig_state != "O":
                raise RuntimeError(f"Trigger {trigger_name} on {table_name} is not enabled ('O'): got {trig_state!r}")
            post_delete_bytes = _table_size_bytes(cur, table_name)

    _require_headroom_before_step(
        stage_label="VACUUM FULL",
        table_name=table_name,
        est_live_bytes=est_live_bytes,
        disk_path=disk_path,
        min_headroom_bytes=min_headroom_bytes,
    )
    with psycopg.connect(owner_dsn, autocommit=True) as vconn:
        with vconn.cursor() as cur:
            cur.execute(f"VACUUM (FULL, ANALYZE) public.{table_name}")
            post_vacuum_bytes = _table_size_bytes(cur, table_name)

    return {
        "deleted_rows": deleted_rows,
        "cleared_cleaning_run_refs": cleared_cleaning_runs,
        "trigger_state_after": "O",
        "post_delete_bytes": post_delete_bytes,
        "post_vacuum_bytes": post_vacuum_bytes,
        "free_disk_bytes_after": _disk_free_bytes(disk_path),
    }


def verify_cold_archive(
    *,
    sink: ArchiveSink,
    manifest_key: str,
    lookup_keys: Sequence[str] = (),
    out_records_path: Path | None = None,
) -> dict[str, Any]:
    """Read back an archived C.1 manifest and all .jsonl.zst parts to verify SHA-256, PK fingerprint, and optional record lookup."""
    sink.check_access()
    manifest_raw = sink.get_bytes(manifest_key)
    manifest = json.loads(manifest_raw.decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != "miaoqia.c1.version_archive/v1":
        raise RuntimeError(f"Invalid archive manifest schema for {manifest_key}")
    table_name = str(manifest.get("table") or "")
    if table_name not in TABLE_SPEC_BY_NAME:
        raise RuntimeError(f"Unsupported archive manifest table: {table_name!r}")
    parts = manifest.get("parts")
    if not isinstance(parts, list):
        raise RuntimeError(f"Archive manifest missing parts list: {manifest_key}")

    wanted = {str(k).strip() for k in lookup_keys if str(k).strip()}
    seen_pks: set[str] = set()
    xor_val = 0
    sum_val = 0
    total_rows = 0
    total_raw = 0
    total_comp = 0
    ev_refs_found: set[str] = set()
    restored_records: list[dict[str, Any]] = []

    for part in parts:
        pkey = str(part["key"])
        comp_bytes = sink.get_bytes(pkey)
        if len(comp_bytes) != int(part["compressed_bytes"]):
            raise RuntimeError(
                f"Compressed size mismatch on {pkey}: got={len(comp_bytes)} expected={part['compressed_bytes']}"
            )
        actual_sha = hashlib.sha256(comp_bytes).hexdigest()
        if actual_sha != str(part["sha256"]):
            raise RuntimeError(f"SHA-256 mismatch on {pkey}: got={actual_sha} expected={part['sha256']}")

        raw_bytes = zstd.decompress(comp_bytes)
        if len(raw_bytes) != int(part["raw_bytes"]):
            raise RuntimeError(f"Raw size mismatch on {pkey}: got={len(raw_bytes)} expected={part['raw_bytes']}")

        lines = [ln for ln in raw_bytes.splitlines() if ln.strip()]
        if len(lines) != int(part["rows"]):
            raise RuntimeError(f"Row count mismatch on {pkey}: got={len(lines)} expected={part['rows']}")

        for ln in lines:
            row = json.loads(ln.decode("utf-8"))
            pk = _extract_row_pk(table_name, row)
            if pk in seen_pks:
                raise RuntimeError(f"Duplicate primary key in archive {manifest_key}: {pk}")
            seen_pks.add(pk)
            digest = hashlib.md5(pk.encode("utf-8")).digest()
            xor_val ^= int.from_bytes(digest[:8], "big", signed=True)
            sum_val += int.from_bytes(digest[8:16], "big", signed=True)
            row_ev_refs = _extract_ev_refs(row)
            ev_refs_found.update(row_ev_refs)
            if pk in wanted:
                restored_records.append({
                    "pk": pk,
                    "ev_refs": row_ev_refs,
                    "record": row,
                })

        total_rows += len(lines)
        total_raw += len(raw_bytes)
        total_comp += len(comp_bytes)

    if total_rows != int(manifest["total_rows"]):
        raise RuntimeError(f"Total rows mismatch: got={total_rows} expected={manifest['total_rows']}")
    if total_raw != int(manifest["total_raw_bytes"]):
        raise RuntimeError(f"Total raw bytes mismatch: got={total_raw} expected={manifest['total_raw_bytes']}")
    if total_comp != int(manifest["total_compressed_bytes"]):
        raise RuntimeError(
            f"Total compressed bytes mismatch: got={total_comp} expected={manifest['total_compressed_bytes']}"
        )

    decl_fp = manifest.get("pk_fingerprint")
    if decl_fp is not None:
        if not isinstance(decl_fp, dict):
            raise RuntimeError(f"Invalid pk_fingerprint block in {manifest_key}")
        if int(decl_fp.get("row_count", -1)) != total_rows:
            raise RuntimeError(f"Fingerprint row_count mismatch: got={total_rows} expected={decl_fp.get('row_count')}")
        if decl_fp.get("pk_hash_alg") == "md5_64x2":
            if int(decl_fp.get("pk_xor_hash", 0)) != xor_val or str(decl_fp.get("pk_sum_hash", "")) != str(sum_val):
                raise RuntimeError(
                    f"PK md5_64x2 fingerprint mismatch on {manifest_key}: "
                    f"computed=({xor_val}, {sum_val}) manifest=({decl_fp.get('pk_xor_hash')}, {decl_fp.get('pk_sum_hash')})"
                )

    missing_keys = sorted(wanted - {r["pk"] for r in restored_records})
    if missing_keys:
        raise RuntimeError(f"Requested lookup key(s) missing from archive {manifest_key}: {missing_keys}")

    if out_records_path is not None:
        out_records_path.parent.mkdir(parents=True, exist_ok=True)
        out_lines = [json.dumps(r, ensure_ascii=False) for r in restored_records]
        out_records_path.write_text(("\n".join(out_lines) + "\n") if out_lines else "", encoding="utf-8")

    return {
        "mode": "verify_archive",
        "verdict": "PASS",
        "archive_source": sink.describe(),
        "manifest_key": manifest_key,
        "run_id": manifest.get("run_id"),
        "database": manifest.get("database"),
        "table": table_name,
        "parts_verified": len(parts),
        "total_rows": total_rows,
        "total_raw_bytes": total_raw,
        "total_compressed_bytes": total_comp,
        "pk_fingerprint_verified": {
            "row_count": total_rows,
            "pk_xor_hash": xor_val,
            "pk_sum_hash": str(sum_val),
            "pk_hash_alg": "md5_64x2",
            "manifest_hash_alg": decl_fp.get("pk_hash_alg") if isinstance(decl_fp, dict) else None,
        },
        "unique_ev_refs_count": len(ev_refs_found),
        "lookup_keys_requested": sorted(wanted),
        "restored_records": restored_records,
    }


def run_version_compaction(
    *,
    dom_owner_dsn: str,
    evd_owner_dsn: str,
    ent_owner_dsn: str | None = None,
    packs_dir: str | Path | None = None,
    res_dsn: str | None = None,
    sink: ArchiveSink | None = None,
    tables: list[str] | tuple[str, ...] | None = None,
    include_evidence_refs: bool = False,
    execute: bool = False,
    no_archive: bool = False,
    disk_path: str | Path = "/",
    min_free_headroom_bytes: int = int(1.5 * 1024**3),
    chunk_rows: int = 5000,
    run_id: str | None = None,
    writer_roles_by_db: dict[str, tuple[str, ...]] | None = None,
    heavy_disk_lock_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run ADR-0011 dry-run or serial single-table archival (or direct-delete) compaction on dom/evd version tables."""
    if chunk_rows < 1 or chunk_rows > 50000:
        raise ValueError("chunk_rows must be in 1..50000")
    selected_specs: list[tuple[str, str, str]] = []
    if tables:
        for t in tables:
            if t not in TABLE_SPEC_BY_NAME:
                raise ValueError(f"Unsupported table {t!r}; expected one of {list(TABLE_SPEC_BY_NAME)}")
            spec = TABLE_SPEC_BY_NAME[t]
            if spec not in selected_specs:
                selected_specs.append(spec)
        if include_evidence_refs:
            for spec in OPTIONAL_EVD_TABLE_SPECS:
                if spec not in selected_specs:
                    selected_specs.append(spec)
    else:
        selected_specs = list(ALL_TABLE_SPECS) + (list(OPTIONAL_EVD_TABLE_SPECS) if include_evidence_refs else [])

    # Ensure evd_extraction_revisions always executes before evd_evidence_refs.
    ev_ref_spec = OPTIONAL_EVD_TABLE_SPECS[0]
    if ev_ref_spec in selected_specs:
        selected_specs = [s for s in selected_specs if s != ev_ref_spec] + [ev_ref_spec]
        if not ent_owner_dsn:
            raise ValueError(
                "Compacting evd_evidence_refs requires --ent-owner-dsn / MIAOQIA_ENT_OWNER_DB_DSN "
                "to protect entity-graph evidence references"
            )

    if execute and not no_archive and sink is None:
        raise ValueError("Archive sink (--s3-bucket or --archive-dir) is required in --execute mode unless --no-archive is set")

    if execute:
        with acquire_heavy_disk_lock("mq-version-compact", lock_path=heavy_disk_lock_path):
            return _run_version_compaction_body(
                dom_owner_dsn=dom_owner_dsn,
                evd_owner_dsn=evd_owner_dsn,
                ent_owner_dsn=ent_owner_dsn,
                packs_dir=packs_dir,
                res_dsn=res_dsn,
                sink=None if no_archive else sink,
                selected_specs=selected_specs,
                execute=True,
                no_archive=no_archive,
                disk_path=disk_path,
                min_free_headroom_bytes=min_free_headroom_bytes,
                chunk_rows=chunk_rows,
                run_id=run_id,
                writer_roles_by_db=writer_roles_by_db,
            )
    return _run_version_compaction_body(
        dom_owner_dsn=dom_owner_dsn,
        evd_owner_dsn=evd_owner_dsn,
        ent_owner_dsn=ent_owner_dsn,
        packs_dir=packs_dir,
        res_dsn=res_dsn,
        sink=None if no_archive else sink,
        selected_specs=selected_specs,
        execute=False,
        no_archive=no_archive,
        disk_path=disk_path,
        min_free_headroom_bytes=min_free_headroom_bytes,
        chunk_rows=chunk_rows,
        run_id=run_id,
        writer_roles_by_db=writer_roles_by_db,
    )


def _run_version_compaction_body(
    *,
    dom_owner_dsn: str,
    evd_owner_dsn: str,
    ent_owner_dsn: str | None,
    packs_dir: str | Path | None,
    res_dsn: str | None,
    sink: ArchiveSink | None,
    selected_specs: list[tuple[str, str, str]],
    execute: bool,
    no_archive: bool,
    disk_path: str | Path,
    min_free_headroom_bytes: int,
    chunk_rows: int,
    run_id: str | None,
    writer_roles_by_db: dict[str, tuple[str, ...]] | None,
) -> dict[str, Any]:
    if sink is not None:
        sink.check_access()

    res_counts = _check_res_guard(res_dsn)
    active_extractor_refs = _load_active_extractor_refs(packs_dir)
    effective_run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]

    table_reports: list[dict[str, Any]] = []
    dom_specs = [s for s in selected_specs if s[0] == "dom"]
    evd_specs = [s for s in selected_specs if s[0] == "evd" and s[1] != "evd_evidence_refs"]
    ev_ref_specs = [s for s in selected_specs if s[1] == "evd_evidence_refs"]
    eff_writer_roles = writer_roles_by_db if writer_roles_by_db is not None else _DEFAULT_WRITER_ROLES_BY_DB

    if execute:
        for dsn, check_db in ((dom_owner_dsn, "dom"), (evd_owner_dsn, "evd")):
            if (check_db == "dom" and dom_specs) or (check_db == "evd" and (evd_specs or ev_ref_specs)):
                with psycopg.connect(dsn, autocommit=True) as wconn, wconn.cursor() as wcur:
                    _assert_no_active_writers(wcur, db_name=check_db, writer_roles=eff_writer_roles.get(check_db, ()))

    def _run_table_execute(
        owner_dsn: str,
        *,
        db_name: str,
        tbl: str,
        trg: str,
        pred: str,
        setup_keep_fn,
    ) -> dict[str, Any]:
        with psycopg.connect(owner_dsn, autocommit=False) as rconn:
            rconn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            try:
                setup_keep_fn(rconn)
                plan = _plan_table_compaction(
                    rconn,
                    db_name=db_name,
                    table_name=tbl,
                    predicate_sql=pred,
                    disk_path=disk_path,
                    min_headroom_bytes=min_free_headroom_bytes,
                    include_archive_estimate=not no_archive,
                )
                if not plan["exists"] or plan["prunable_rows"] == 0:
                    return {**plan, "action": "skipped_empty"}
                if plan.get("missing_fk_indexes"):
                    raise RuntimeError(
                        f"Missing supporting index(es) for incoming FK(s) referencing {tbl}: {plan['missing_fk_indexes']}"
                    )
                if not plan["headroom_ok"]:
                    raise RuntimeError(f"Headroom check failed for {tbl}: {plan}")
                if no_archive:
                    with rconn.cursor() as fcur:
                        expected_fp = _compute_prunable_pk_fingerprint(fcur, table_name=tbl, predicate_sql=pred)
                    expected_rows = int(plan["prunable_rows"])
                    manifest = None
                else:
                    assert sink is not None
                    manifest = _archive_table_prunable_rows(
                        rconn,
                        run_id=effective_run_id,
                        db_name=db_name,
                        table_name=tbl,
                        predicate_sql=pred,
                        expected_rows=plan["prunable_rows"],
                        sink=sink,
                        chunk_rows=chunk_rows,
                    )
                    expected_fp = manifest["pk_fingerprint"]
                    expected_rows = int(manifest["total_rows"])
            finally:
                rconn.rollback()

        exec_res = _delete_and_vacuum_single_table(
            owner_dsn,
            db_name=db_name,
            table_name=tbl,
            trigger_name=trg,
            predicate_sql=pred,
            setup_keep_fn=setup_keep_fn,
            expected_delete_rows=expected_rows,
            expected_pk_fingerprint=expected_fp,
            writer_roles=eff_writer_roles.get(db_name, ()),
            est_live_bytes=int(plan["estimated_live_bytes"]),
            disk_path=disk_path,
            min_headroom_bytes=min_free_headroom_bytes,
        )
        return {
            **plan,
            **exec_res,
            "action": "compacted_direct" if no_archive else "compacted",
            "archive_manifest_key": None if manifest is None else manifest["manifest_key"],
            "archived_compressed_bytes": 0 if manifest is None else manifest["total_compressed_bytes"],
            "actual_reclaim_bytes": max(0, plan["current_bytes"] - exec_res["post_vacuum_bytes"]),
        }

    if not execute:
        dom_kept_refs: list[str] = []
        with psycopg.connect(dom_owner_dsn, autocommit=False) as dom_conn:
            with dom_conn.transaction():
                dom_kept_refs = _collect_kept_dom_revision_refs(dom_conn)
                for _db_n, tbl, _trg in dom_specs:
                    rep = _plan_table_compaction(
                        dom_conn,
                        db_name="dom",
                        table_name=tbl,
                        predicate_sql=_dom_prunable_predicate(tbl),
                        disk_path=disk_path,
                        min_headroom_bytes=min_free_headroom_bytes,
                        include_archive_estimate=not no_archive,
                    )
                    table_reports.append(rep)

        if evd_specs:
            with psycopg.connect(evd_owner_dsn, autocommit=False) as evd_conn:
                with evd_conn.transaction():
                    _populate_evd_keep_temp_table(evd_conn, dom_kept_refs, active_extractor_refs)
                    for _db_n, tbl, _trg in evd_specs:
                        rep = _plan_table_compaction(
                            evd_conn,
                            db_name="evd",
                            table_name=tbl,
                            predicate_sql=_evd_prunable_predicate(),
                            disk_path=disk_path,
                            min_headroom_bytes=min_free_headroom_bytes,
                            include_archive_estimate=not no_archive,
                        )
                        table_reports.append(rep)

        if ev_ref_specs:
            assert ent_owner_dsn is not None
            with psycopg.connect(evd_owner_dsn, autocommit=False) as evd_conn:
                with evd_conn.transaction():
                    _populate_ev_ref_keep_table_streaming(
                        evd_conn,
                        dom_owner_dsn=dom_owner_dsn,
                        ent_owner_dsn=ent_owner_dsn,
                        dom_kept_only=any(s[1] == "dom_fact_versions" for s in dom_specs),
                        evd_kept_rev_refs=dom_kept_refs if evd_specs else None,
                        active_extractor_refs=active_extractor_refs,
                    )
                    for _db_n, tbl, _trg in ev_ref_specs:
                        rep = _plan_table_compaction(
                            evd_conn,
                            db_name="evd",
                            table_name=tbl,
                            predicate_sql=_ev_ref_prunable_predicate(),
                            disk_path=disk_path,
                            min_headroom_bytes=min_free_headroom_bytes,
                            include_archive_estimate=not no_archive,
                        )
                        table_reports.append(rep)
    else:
        for _db_n, tbl, trg in dom_specs:
            table_reports.append(
                _run_table_execute(
                    dom_owner_dsn,
                    db_name="dom",
                    tbl=tbl,
                    trg=trg,
                    pred=_dom_prunable_predicate(tbl),
                    setup_keep_fn=_populate_dom_keep_temp_table,
                )
            )

        if evd_specs:
            with psycopg.connect(dom_owner_dsn, autocommit=False) as dom_conn:
                dom_conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    dom_kept_refs = _collect_kept_dom_revision_refs(dom_conn)
                finally:
                    dom_conn.rollback()

            def _setup_evd_keep(econn: psycopg.Connection) -> None:
                _populate_evd_keep_temp_table(econn, dom_kept_refs, active_extractor_refs)

            for _db_n, tbl, trg in evd_specs:
                table_reports.append(
                    _run_table_execute(
                        evd_owner_dsn,
                        db_name="evd",
                        tbl=tbl,
                        trg=trg,
                        pred=_evd_prunable_predicate(),
                        setup_keep_fn=_setup_evd_keep,
                    )
                )

        if ev_ref_specs:
            assert ent_owner_dsn is not None

            def _setup_ev_ref_keep(econn: psycopg.Connection) -> None:
                _populate_ev_ref_keep_table_streaming(
                    econn,
                    dom_owner_dsn=dom_owner_dsn,
                    ent_owner_dsn=ent_owner_dsn,
                    dom_kept_only=False,
                    evd_kept_rev_refs=None,
                    active_extractor_refs=active_extractor_refs,
                )

            for _db_n, tbl, trg in ev_ref_specs:
                table_reports.append(
                    _run_table_execute(
                        evd_owner_dsn,
                        db_name="evd",
                        tbl=tbl,
                        trg=trg,
                        pred=_ev_ref_prunable_predicate(),
                        setup_keep_fn=_setup_ev_ref_keep,
                    )
                )

    total_est_reclaim = sum(int(r.get("estimated_reclaim_bytes") or 0) for r in table_reports)
    total_est_archive = sum(int(r.get("estimated_archive_bytes") or 0) for r in table_reports)
    total_actual_reclaim = sum(int(r.get("actual_reclaim_bytes") or 0) for r in table_reports)
    total_archived_bytes = sum(int(r.get("archived_compressed_bytes") or 0) for r in table_reports)
    final_free_bytes = _disk_free_bytes(disk_path)
    return {
        "mode": "execute" if execute else "dry_run",
        "no_archive": no_archive,
        "run_id": effective_run_id,
        "archive_destination": sink.describe() if sink is not None else None,
        "res_guard": res_counts,
        "active_extractor_refs_count": len(active_extractor_refs),
        "tables": table_reports,
        "summary": {
            "total_prunable_rows": sum(int(r.get("prunable_rows") or 0) for r in table_reports),
            "total_estimated_reclaim_bytes": total_est_reclaim,
            "total_estimated_archive_bytes": total_est_archive,
            "estimated_net_gain_bytes": total_est_reclaim - total_est_archive,
            "total_actual_reclaim_bytes": total_actual_reclaim if execute else None,
            "total_archived_compressed_bytes": total_archived_bytes if execute else None,
            "free_disk_bytes": final_free_bytes,
            "estimated_final_free_bytes": final_free_bytes + (total_est_reclaim - total_est_archive) if not execute else final_free_bytes,
            "all_headroom_ok": all(bool(r.get("headroom_ok", True)) for r in table_reports),
        },
    }


def _build_sink_from_args(args) -> ArchiveSink | None:
    if args.archive_dir:
        return LocalArchiveSink(args.archive_dir, args.s3_prefix)
    if args.s3_bucket:
        ak = args.s3_access_key or os.environ.get("S3_ADMIN_KEY") or os.environ.get("AWS_ACCESS_KEY_ID") or ""
        sk = args.s3_secret_key or os.environ.get("S3_ADMIN_SECRET") or os.environ.get("AWS_SECRET_ACCESS_KEY") or ""
        endpoint = args.s3_endpoint or os.environ.get("S3_ENDPOINT") or ""
        if not endpoint or not ak or not sk:
            raise ValueError("S3 archival requires --s3-endpoint and S3 credentials in args or S3_ADMIN_KEY/S3_ADMIN_SECRET")
        return S3ArchiveSink(
            endpoint=endpoint,
            bucket=args.s3_bucket,
            prefix=args.s3_prefix,
            access_key=ak,
            secret_key=sk,
            region=args.s3_region or os.environ.get("S3_REGION", "us-east-1"),
        )
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-version-compact", description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect KEEP vs prunable counts and disk headroom without modifying DB or S3 (default)")
    mode.add_argument("--execute", action="store_true", help="Archive pruned rows (zstd) to SeaweedFS/dir, delete with transactional trigger handling, and VACUUM FULL")
    mode.add_argument("--verify-archive", action="store_true", help="Cold-readback and integrity verification of an existing C.1 archive manifest & parts")
    tgt = ap.add_mutually_exclusive_group()
    tgt.add_argument("--table", choices=list(TABLE_SPEC_BY_NAME), help="Compact a single version table")
    tgt.add_argument("--all-tables", action="store_true", help="Process all core version tables serially in safe FK order")
    ap.add_argument("--include-evidence-refs", action="store_true", help="Also GC orphan evd_evidence_refs after evd_extraction_revisions (requires --ent-owner-dsn)")
    ap.add_argument("--no-archive", "--direct-delete", dest="no_archive", action="store_true", help="Directly delete prunable superseded rows without writing zstd archive files")
    ap.add_argument("--dom-owner-dsn", default=os.environ.get("MIAOQIA_DOM_OWNER_DB_DSN"))
    ap.add_argument("--evd-owner-dsn", default=os.environ.get("MIAOQIA_EVD_OWNER_DB_DSN"))
    ap.add_argument("--ent-owner-dsn", default=os.environ.get("MIAOQIA_ENT_OWNER_DB_DSN"))
    ap.add_argument("--res-dsn", default=os.environ.get("MIAOQIA_RES_OWNER_DB_DSN"))
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    ap.add_argument("--s3-endpoint", default=os.environ.get("S3_ENDPOINT"))
    ap.add_argument("--s3-bucket", default=os.environ.get("S3_BUCKET"))
    ap.add_argument("--s3-prefix", default="archives/c1-version-compaction")
    ap.add_argument("--s3-region", default=os.environ.get("S3_REGION", "us-east-1"))
    ap.add_argument("--s3-access-key")
    ap.add_argument("--s3-secret-key")
    ap.add_argument("--archive-dir", type=Path, help="Local directory archival backend (testing)")
    ap.add_argument("--manifest-key", default="", help="Relative manifest key for --verify-archive (e.g. <run_id>/<table>/manifest.json)")
    ap.add_argument("--lookup-keys", default="", help="Optional comma-separated PK keys to restore & inspect in --verify-archive")
    ap.add_argument("--out-records", type=Path, help="Optional JSONL output path for restored records in --verify-archive")
    ap.add_argument("--heavy-disk-lock-path", default=None, help="Override single-disk heavy job flock path")
    ap.add_argument("--disk-check-path", default="/", help="Filesystem path checked before DELETE and VACUUM FULL")
    ap.add_argument("--min-free-headroom-gb", type=float, default=1.5)
    ap.add_argument("--chunk-rows", type=int, default=5000)
    ap.add_argument("--json-out", type=Path)
    args = ap.parse_args(argv)

    sink = _build_sink_from_args(args)
    if args.verify_archive:
        if sink is None or not args.manifest_key:
            print("--verify-archive requires --manifest-key and (--s3-bucket or --archive-dir)", file=sys.stderr)
            return 2
        lookup = [tok.strip() for tok in (args.lookup_keys or "").split(",") if tok.strip()]
        try:
            report = verify_cold_archive(
                sink=sink,
                manifest_key=args.manifest_key,
                lookup_keys=lookup,
                out_records_path=args.out_records,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"mq-version-compact --verify-archive failed: {exc}", file=sys.stderr)
            return 1
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    if not args.dom_owner_dsn or not args.evd_owner_dsn:
        print("--dom-owner-dsn and --evd-owner-dsn (or env vars) are required", file=sys.stderr)
        return 2
    if not args.table and not args.all_tables:
        args.all_tables = True

    execute = bool(args.execute)
    no_archive = bool(args.no_archive)
    if execute and not no_archive and sink is None:
        print("--execute requires SeaweedFS S3 (--s3-bucket) or --archive-dir (or pass --no-archive)", file=sys.stderr)
        return 2

    try:
        report = run_version_compaction(
            dom_owner_dsn=args.dom_owner_dsn,
            evd_owner_dsn=args.evd_owner_dsn,
            ent_owner_dsn=args.ent_owner_dsn,
            packs_dir=args.packs,
            res_dsn=args.res_dsn,
            sink=None if no_archive else sink,
            tables=[args.table] if args.table else None,
            include_evidence_refs=bool(args.include_evidence_refs),
            execute=execute,
            no_archive=no_archive,
            disk_path=args.disk_check_path,
            min_free_headroom_bytes=int(args.min_free_headroom_gb * (1024**3)),
            chunk_rows=args.chunk_rows,
            heavy_disk_lock_path=args.heavy_disk_lock_path,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-version-compact failed: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["summary"]["all_headroom_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
