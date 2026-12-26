"""Read-only runtime capabilities, 4-metric source funnel, time spans, and fill rates."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

from sqlalchemy import text
import yaml

from miaoqia.kernel import reqctx

log = logging.getLogger(__name__)


def _isoformat_utc(value: Any) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            value = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _load_pack_catalog_counts(packs_dir: Path) -> dict[str, Any]:
    proc_dir = packs_dir / "information_domains" / "procurement"
    sources_path = proc_dir / "sources.yaml"
    active_ids: list[str] = []
    staged_count = 0
    if sources_path.is_file():
        doc = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
        for entry in doc.get("sources") or ():
            if not isinstance(entry, dict) or not entry.get("source_id"):
                continue
            adm = str(entry.get("admission") or "active").strip()
            if adm == "active":
                active_ids.append(str(entry["source_id"]))
            elif adm == "staged":
                staged_count += 1

    deferred_count = 0
    decommissioned_count = 0
    blocker_reasons: Counter[str] = Counter()
    disc_dir = proc_dir / "discovery"
    if disc_dir.is_dir():
        for fp in sorted(disc_dir.glob("*.yaml")):
            doc = yaml.safe_load(fp.read_text(encoding="utf-8")) or {}
            for portal in doc.get("portals") or ():
                if not isinstance(portal, dict):
                    continue
                status = str(portal.get("status") or "").strip()
                if status == "deferred_access_review":
                    deferred_count += 1
                    probes = portal.get("probes") or {}
                    reason = str(probes.get("blocker_reason") or "unspecified").strip()[:64] or "unspecified"
                    blocker_reasons[reason] += 1
                elif status == "decommissioned":
                    decommissioned_count += 1

    return {
        "active_source_ids": sorted(set(active_ids)),
        "configured_active": len(set(active_ids)),
        "staged": staged_count,
        "deferred_access_review": deferred_count,
        "decommissioned": decommissioned_count,
        "deferred_blocker_reasons": dict(sorted(blocker_reasons.items())),
    }


class DomainCapabilitiesReader:
    """Short-cached read-only aggregator for /internal/v1/data/capabilities."""

    def __init__(
        self,
        dom_db,
        *,
        rights=None,
        packs_dir: str | Path | None = None,
        ttl_seconds: float = 45.0,
        coverage_ttl_seconds: float | None = None,
    ):
        self.dom_db = dom_db
        self.rights = rights
        self.packs_dir = Path(packs_dir) if packs_dir else Path("packs")
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.coverage_ttl_seconds = max(
            self.ttl_seconds,
            float(coverage_ttl_seconds) if coverage_ttl_seconds is not None else max(self.ttl_seconds, 300.0),
        )
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._health_cache: tuple[dict[str, Any], tuple[str, ...]] | None = None
        self._health_expires = 0.0
        self._coverage_cache: tuple[dict[str, Any], int] | None = None
        self._coverage_approved_ids: tuple[str, ...] | None = None
        self._coverage_expires = 0.0
        self._cache_expires = 0.0
        self._cache_payload: dict[str, Any] | None = None
        self._catalog_lock = threading.Lock()
        self._catalog_cache: dict[str, Any] | None = None

    def _catalog(self) -> dict[str, Any]:
        with self._catalog_lock:
            if self._catalog_cache is None:
                self._catalog_cache = _load_pack_catalog_counts(self.packs_dir)
            return self._catalog_cache

    def read(self, *, deadline=None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._cache_payload is not None and now < self._cache_expires:
                return json.loads(json.dumps(self._cache_payload, ensure_ascii=False))

        with self._refresh_lock:
            now = time.monotonic()
            with self._lock:
                if self._cache_payload is not None and now < self._cache_expires:
                    return json.loads(json.dumps(self._cache_payload, ensure_ascii=False))
            return self._read_uncached(deadline=deadline)

    def _read_health(self, active_ids: list[str], *, deadline=None) -> tuple[dict[str, Any], tuple[str, ...]]:
        health = {
            "fetch_succeeded_7d": 0,
            "currently_healthy": 0,
            "degraded": 0,
            "unavailable": 0,
            "revoked": 0,
            "health_status": "unavailable",
        }
        active_set = set(active_ids)
        if self.rights is None:
            return health, tuple(sorted(active_set))
        approved: tuple[str, ...] = ()
        try:
            res = self.rights.health(active_ids, deadline=deadline)
            if isinstance(res, dict):
                healthy = int(res.get("currently_healthy") or 0)
                degraded = int(res.get("degraded") or 0)
                unavailable = int(res.get("unavailable") or 0)
                raw_status = str(res.get("health_status") or "ok")
                fleet_total = healthy + degraded + unavailable
                if raw_status != "ok":
                    derived_status = raw_status
                elif fleet_total == 0:
                    derived_status = "ok"
                elif healthy == 0:
                    derived_status = "unavailable"
                elif unavailable * 2 >= fleet_total or (degraded + unavailable) * 3 >= fleet_total:
                    derived_status = "degraded"
                else:
                    derived_status = "ok"
                health = {
                    "fetch_succeeded_7d": int(res.get("fetch_succeeded_7d") or 0),
                    "currently_healthy": healthy,
                    "degraded": degraded,
                    "unavailable": unavailable,
                    "revoked": int(res.get("revoked") or 0),
                    "health_status": derived_status,
                }
                raw_reasons = res.get("degraded_reasons")
                if isinstance(raw_reasons, dict):
                    health["degraded_reasons"] = {
                        str(k): int(v) for k, v in raw_reasons.items() if k and int(v or 0) > 0
                    }
                elif isinstance(raw_reasons, list):
                    health["degraded_reasons"] = [str(r) for r in raw_reasons if r]
                raw_approved = res.get("approved_source_ids")
                if isinstance(raw_approved, list):
                    approved = tuple(
                        sorted({str(s) for s in raw_approved if isinstance(s, str) and s in active_set})
                    )
        except Exception:
            approved = ()
        return health, approved

    def _read_coverage(self, approved_ids: tuple[str, ...], *, deadline=None) -> tuple[dict[str, Any], int]:
        if not approved_ids:
            return {
                "total_notices": 0,
                "total_projects": 0,
                "by_track": [],
                "by_province": [],
                "by_category": [],
                "fill_rates": {
                    "buyer_name": 0.0,
                    "project_code": 0.0,
                    "budget_cny": 0.0,
                    "award_amount_cny": 0.0,
                    "winner_names": 0.0,
                    "region_code": 0.0,
                    "bid_submission_at": 0.0,
                    "brands": 0.0,
                    "categories": 0.0,
                },
                "allocation_method_mix": {},
            }, 0

        params = {"approved_ids": list(approved_ids)}
        with self.dom_db.tx(deadline=deadline) as conn:
            if deadline is None:
                conn.execute(text("SET LOCAL statement_timeout = '10000ms'"))
            overall = conn.execute(
                text("""
                    SELECT
                        COUNT(*)::bigint AS total_notices,
                        COUNT(DISTINCT COALESCE(cm.cluster_id, c.project_id, c.fact_id)) FILTER (WHERE NOT COALESCE(cm.is_content_dup, false))::bigint AS total_projects,
                        COUNT(DISTINCT c.source_id) FILTER (WHERE c.observed_at >= now() - interval '7 days')::bigint AS notices_produced_7d,
                        MIN(c.published_at) AS earliest_published_at,
                        MAX(c.published_at) AS latest_published_at,
                        COUNT(*) FILTER (WHERE NULLIF(BTRIM(c.buyer_name), '') IS NOT NULL)::bigint AS fill_buyer,
                        COUNT(*) FILTER (WHERE NULLIF(BTRIM(c.project_code), '') IS NOT NULL)::bigint AS fill_project_code,
                        COUNT(*) FILTER (WHERE c.budget_cny IS NOT NULL)::bigint AS fill_budget,
                        COUNT(*) FILTER (WHERE c.award_amount_cny IS NOT NULL)::bigint AS fill_award_amount,
                        COUNT(*) FILTER (WHERE COALESCE(cardinality(c.winner_names), 0) > 0)::bigint AS fill_winners,
                        COUNT(*) FILTER (WHERE NULLIF(BTRIM(c.region_code), '') IS NOT NULL)::bigint AS fill_region,
                        COUNT(*) FILTER (WHERE c.bid_submission_at IS NOT NULL)::bigint AS fill_bid_submission,
                        COUNT(*) FILTER (WHERE COALESCE(cardinality(c.brands), 0) > 0)::bigint AS fill_brands,
                        COUNT(*) FILTER (WHERE COALESCE(cardinality(c.categories), 0) > 0)::bigint AS fill_categories
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members cm ON cm.fact_id = c.fact_id
                    WHERE c.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = c.fact_id
                            AND fr.fact_version >= c.current_version
                      )
                """),
                params,
            ).mappings().one()

            dense_window_start = conn.execute(
                text("""
                    SELECT percentile_disc(0.05) WITHIN GROUP (ORDER BY c.published_at)
                    FROM dom_proc_notices_current c
                    WHERE c.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = c.fact_id
                            AND fr.fact_version >= c.current_version
                      )
                """),
                params,
            ).scalar_one_or_none()

            track_rows = conn.execute(
                text("""
                    SELECT
                        COALESCE(NULLIF(BTRIM(c.trading_system), ''), 'other') AS track,
                        COUNT(*)::bigint AS notice_count,
                        MIN(c.published_at) AS earliest_published_at,
                        MAX(c.published_at) AS latest_published_at,
                        percentile_disc(0.05) WITHIN GROUP (ORDER BY c.published_at) AS dense_window_start
                    FROM dom_proc_notices_current c
                    WHERE c.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = c.fact_id
                            AND fr.fact_version >= c.current_version
                      )
                    GROUP BY 1
                    ORDER BY notice_count DESC, track ASC
                """),
                params,
            ).mappings().all()

            province_rows = conn.execute(
                text("""
                    SELECT
                        LEFT(c.region_code, 2) || '0000' AS province_code,
                        COUNT(*)::bigint AS notice_count,
                        MIN(c.published_at) AS earliest_published_at,
                        MAX(c.published_at) AS latest_published_at
                    FROM dom_proc_notices_current c
                    WHERE c.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND c.region_code ~ '^[0-9]{6}$'
                      AND c.region_code NOT IN ('000000', '100000')
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = c.fact_id
                            AND fr.fact_version >= c.current_version
                      )
                    GROUP BY 1
                    ORDER BY notice_count DESC, province_code ASC
                    LIMIT 34
                """),
                params,
            ).mappings().all()

            category_rows = conn.execute(
                text("""
                    SELECT
                        cat AS category,
                        COUNT(DISTINCT c.fact_id)::bigint AS notice_count,
                        COUNT(DISTINCT c.fact_id) FILTER (WHERE c.notice_type IN ('award', 'contract'))::bigint AS result_notice_count,
                        MIN(c.published_at) AS earliest_published_at,
                        MAX(c.published_at) AS latest_published_at,
                        percentile_disc(0.05) WITHIN GROUP (ORDER BY c.published_at)
                            FILTER (WHERE c.notice_type IN ('award', 'contract')) AS dense_window_start
                    FROM dom_proc_notices_current c
                    LEFT JOIN dom_project_cluster_members cm ON cm.fact_id = c.fact_id
                    CROSS JOIN LATERAL unnest(c.categories) AS cat
                    WHERE c.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND NOT COALESCE(cm.is_content_dup, false)
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = c.fact_id
                            AND fr.fact_version >= c.current_version
                      )
                    GROUP BY 1
                    ORDER BY notice_count DESC, category ASC
                    LIMIT 32
                """),
                params,
            ).mappings().all()

            alloc_rows = conn.execute(
                text("""
                    SELECT al.allocation_method, COUNT(*)::bigint AS row_count
                    FROM dom_award_lines al
                    WHERE al.source_id = ANY(CAST(:approved_ids AS text[]))
                      AND al.is_project_active = true
                      AND NOT al.is_content_dup
                      AND NOT EXISTS (
                          SELECT 1 FROM dom_fact_retractions fr
                          WHERE fr.fact_id = al.fact_id
                            AND fr.fact_version >= al.fact_version
                      )
                    GROUP BY al.allocation_method
                    ORDER BY row_count DESC, al.allocation_method ASC
                """),
                params,
            ).mappings().all()

        total_n = int(overall["total_notices"] or 0)
        denom = float(total_n) if total_n > 0 else 1.0
        fill_rates = {
            "buyer_name": round(int(overall["fill_buyer"] or 0) / denom, 4) if total_n else 0.0,
            "project_code": round(int(overall["fill_project_code"] or 0) / denom, 4) if total_n else 0.0,
            "budget_cny": round(int(overall["fill_budget"] or 0) / denom, 4) if total_n else 0.0,
            "award_amount_cny": round(int(overall["fill_award_amount"] or 0) / denom, 4) if total_n else 0.0,
            "winner_names": round(int(overall["fill_winners"] or 0) / denom, 4) if total_n else 0.0,
            "region_code": round(int(overall["fill_region"] or 0) / denom, 4) if total_n else 0.0,
            "bid_submission_at": round(int(overall["fill_bid_submission"] or 0) / denom, 4) if total_n else 0.0,
            "brands": round(int(overall["fill_brands"] or 0) / denom, 4) if total_n else 0.0,
            "categories": round(int(overall["fill_categories"] or 0) / denom, 4) if total_n else 0.0,
        }

        by_track: list[dict[str, Any]] = []
        for tr in track_rows:
            entry: dict[str, Any] = {
                "track": str(tr["track"]),
                "notice_count": int(tr["notice_count"] or 0),
            }
            if ts := _isoformat_utc(tr["earliest_published_at"]):
                entry["earliest_published_at"] = ts
            if ts := _isoformat_utc(tr["latest_published_at"]):
                entry["latest_published_at"] = ts
            if ts := _isoformat_utc(tr["dense_window_start"]):
                entry["dense_window_start"] = ts
            by_track.append(entry)

        by_province: list[dict[str, Any]] = []
        for pr in province_rows:
            entry = {
                "province_code": str(pr["province_code"]),
                "notice_count": int(pr["notice_count"] or 0),
            }
            if ts := _isoformat_utc(pr["earliest_published_at"]):
                entry["earliest_published_at"] = ts
            if ts := _isoformat_utc(pr["latest_published_at"]):
                entry["latest_published_at"] = ts
            by_province.append(entry)

        by_category: list[dict[str, Any]] = []
        for cr in category_rows:
            entry = {
                "category": str(cr["category"]),
                "notice_count": int(cr["notice_count"] or 0),
                "result_notice_count": int(cr["result_notice_count"] or 0),
            }
            if ts := _isoformat_utc(cr["earliest_published_at"]):
                entry["earliest_published_at"] = ts
            if ts := _isoformat_utc(cr["latest_published_at"]):
                entry["latest_published_at"] = ts
            if ts := _isoformat_utc(cr["dense_window_start"]):
                entry["dense_window_start"] = ts
            by_category.append(entry)

        alloc_mix = {str(r["allocation_method"]): int(r["row_count"] or 0) for r in alloc_rows}

        coverage: dict[str, Any] = {
            "total_notices": total_n,
            "total_projects": int(overall["total_projects"] or 0),
            "by_track": by_track,
            "by_province": by_province,
            "by_category": by_category,
            "fill_rates": fill_rates,
            "allocation_method_mix": alloc_mix,
        }
        if ts := _isoformat_utc(overall["earliest_published_at"]):
            coverage["earliest_published_at"] = ts
        if ts := _isoformat_utc(overall["latest_published_at"]):
            coverage["latest_published_at"] = ts
        if ts := _isoformat_utc(dense_window_start):
            coverage["dense_window_start"] = ts
        return coverage, int(overall["notices_produced_7d"] or 0)

    def _read_uncached(self, *, deadline=None) -> dict[str, Any]:
        catalog = self._catalog()
        active_ids: list[str] = list(catalog["active_source_ids"])
        now = time.monotonic()

        if self._health_cache is None or now >= self._health_expires:
            health, approved_ids = self._read_health(active_ids, deadline=deadline)
            self._health_cache = (health, approved_ids)
            health_ttl = (
                min(self.ttl_seconds, 5.0)
                if health["health_status"] == "unavailable" or not approved_ids
                else self.ttl_seconds
            )
            self._health_expires = time.monotonic() + health_ttl
        else:
            health, approved_ids = self._health_cache

        if (
            self._coverage_cache is None
            or now >= self._coverage_expires
            or approved_ids != self._coverage_approved_ids
        ):
            self._coverage_cache = self._read_coverage(approved_ids, deadline=deadline)
            self._coverage_approved_ids = approved_ids
            cov_ttl = (
                min(self.ttl_seconds, 5.0)
                if health["health_status"] == "unavailable" or not approved_ids
                else self.coverage_ttl_seconds
            )
            self._coverage_expires = time.monotonic() + cov_ttl
        coverage, notices_produced_7d = self._coverage_cache

        sources: dict[str, Any] = {
            "configured_active": catalog["configured_active"],
            "staged": catalog["staged"],
            "deferred_access_review": catalog["deferred_access_review"],
            "decommissioned": catalog["decommissioned"],
            "fetch_succeeded_7d": health["fetch_succeeded_7d"],
            "notices_produced_7d": notices_produced_7d,
            "currently_healthy": health["currently_healthy"],
            "degraded": health["degraded"],
            "unavailable": health["unavailable"],
            "revoked": health["revoked"],
            "health_status": health["health_status"],
        }
        if catalog["deferred_blocker_reasons"]:
            sources["deferred_blocker_reasons"] = catalog["deferred_blocker_reasons"]
        if isinstance(health.get("degraded_reasons"), dict) and health["degraded_reasons"]:
            sources["degraded_reasons"] = dict(sorted(health["degraded_reasons"].items()))

        payload = {
            "generated_at": _isoformat_utc(datetime.now(timezone.utc)),
            "sources": sources,
            "coverage": json.loads(json.dumps(coverage, ensure_ascii=False)),
        }

        with self._lock:
            self._cache_payload = json.loads(json.dumps(payload, ensure_ascii=False))
            self._cache_expires = min(self._health_expires, self._coverage_expires)
        return payload

    def start_background_refresh(
        self,
        stop_event: threading.Event,
        *,
        interval_seconds: float = 35.0,
    ) -> threading.Thread:
        """Warm capabilities on startup and proactively refresh before TTL expiry."""
        wait_s = max(1.0, float(interval_seconds))

        def _loop() -> None:
            ctx = reqctx.service("domain-intelligence")
            while not stop_event.is_set():
                try:
                    with reqctx.use(ctx):
                        self.read(deadline=None)
                except Exception as exc:  # noqa: BLE001
                    log.warning("capabilities background refresh failed: %s", exc)
                if stop_event.wait(wait_s):
                    break

        t = threading.Thread(target=_loop, name="mq-capabilities-refresh", daemon=True)
        t.start()
        return t
