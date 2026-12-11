"""50-sample New-Source Admission Gate CLI (`mq-source-admit`).

Evaluates a candidate/staged procurement source across >= 50 real samples
(from local sample directory, archived evidence DB/object store, or bounded live
anonymous HTTP collection) using the production DocumentAdapter + Pipeline +
Phase 5B attachment merger + Pack extractors + NoticeProjection stack.

Exits:
  0 -> ADMIT
  1 -> REJECT (extraction / yield / junk-header / invalid_list/invalid_content failure)
  2 -> DEFER_ACCESS_REVIEW (auth/CAPTCHA/WAF gated; never bypass — classify per AGENTS.md §4)
  3 -> Configuration / runtime error
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from sqlalchemy import text
import yaml

from miaoqia.acquisition.api.handlers import SourceBlocked, Window, checked_detail_ref, resolve_detail_request
from miaoqia.acquisition.application import sources as acq_sources
from miaoqia.acquisition.application.fetch import SystemClock, china_today
from miaoqia.acquisition.infrastructure.transport import MAX_BODY, UrllibTransport
from miaoqia.domain_intelligence.domain.notice_projection import extract_notice_current
from miaoqia.evidence.application.pipeline import Artifact, Attachment, Pipeline
from miaoqia.evidence.domain.snapshot import raw_hash
from miaoqia.evidence.extensions import packs as evd_packs
from miaoqia.kernel import ids, reqctx
from miaoqia.kernel.objectstore import open_object_store
from miaoqia.sdk import Document
from miaoqia.sdk.canon import normalize_procurement_category

from .quality_common import (
    HEADER_OR_EXPERT_NOISE_RE,
    NAV_TITLE_RE,
    collect_ev_refs,
    is_junk_procurement_org,
    open_pg_database,
    peak_rss_mb,
)

DEFAULT_MIN_SAMPLES = 50
_LOGIN_WALL_RE = re.compile(
    r"(?:请先登录|用户登录|会员登录|扫码登录|账号登录|统一身份认证|验证码|滑块验证|滑动验证|安全验证|访问受限|请求被拦截|403 Forbidden|Please log in)",
    re.IGNORECASE,
)


@dataclass
class SampleInput:
    sample_id: str
    source_id: str
    source_key: str
    media_type: str
    raw: bytes
    observed_at: datetime
    source_url: str | None = None
    published_on: date | None = None
    attachments: tuple[Attachment, ...] = ()
    attachment_bytes: dict[str, bytes] | None = None


class _NullObjectStore:
    def get(self, key: str, *, max_bytes: int | None = None, deadline: float | None = None) -> bytes:  # noqa: ARG002
        raise KeyError(key)

    def put(self, key: str, data: bytes) -> None:  # noqa: ARG002
        return None


def _adapt_html(adapter: evd_packs.DocumentAdapter | None, raw: bytes) -> tuple[str | None, str | None]:
    """Return (adapted_html, error_code) using production DocumentAdapter."""
    if adapter is None:
        return None, None
    try:
        if adapter.to_html is not None:
            return adapter.to_html(raw), None
        if adapter.media_type == "text/html":
            return None, None
    except Exception:  # noqa: BLE001
        return None, "invalid_content"
    return None, None


def _is_login_wall_stub(doc_text: str, raw: bytes) -> bool:
    hay = doc_text.strip()
    if not hay:
        hay = raw.decode("utf-8", errors="ignore")[:2000]
    if _LOGIN_WALL_RE.search(hay) and len(doc_text.strip()) < 600:
        return True
    return False


def _load_samples_from_dir(source_id: str, sample_dir: Path, limit: int) -> list[SampleInput]:
    if not sample_dir.is_dir():
        raise ValueError(f"--from-dir not found: {sample_dir}")
    samples: list[SampleInput] = []
    entries = sorted(p for p in sample_dir.iterdir() if not p.name.startswith("."))
    for p in entries:
        if len(samples) >= limit:
            break
        if p.is_dir():
            meta = yaml.safe_load((p / "meta.yaml").read_text(encoding="utf-8")) if (p / "meta.yaml").is_file() else {}
            if (p / "raw.json").is_file():
                raw_path, mtype = p / "raw.json", "application/json"
            elif (p / "raw.pdf").is_file():
                raw_path, mtype = p / "raw.pdf", "application/pdf"
            elif (p / "raw.html").is_file():
                raw_path, mtype = p / "raw.html", "text/html"
            else:
                continue
            raw_bytes = raw_path.read_bytes()
            obs_raw = meta.get("observed_at") or meta.get("fetched_at") or "2026-12-08T00:00:00Z"
            obs_dt = datetime.fromisoformat(str(obs_raw).replace("Z", "+00:00"))
            if obs_dt.tzinfo is None:
                obs_dt = obs_dt.replace(tzinfo=timezone.utc)
            pub_on = None
            if meta.get("published_on"):
                pub_on = date.fromisoformat(str(meta["published_on"])[:10])
            atts: list[Attachment] = []
            att_bytes: dict[str, bytes] = {}
            att_dir = p / "attachments"
            if att_dir.is_dir():
                for idx, af in enumerate(sorted(att_dir.iterdir())):
                    if not af.is_file():
                        continue
                    ab = af.read_bytes()
                    pk = f"att-{idx}-{af.name}"
                    digest = raw_hash(ab)
                    atts.append(Attachment(
                        part_key=pk,
                        required=False,
                        status="available",
                        name=af.name,
                        artifact_ref=f"local:{pk}",
                        content_hash=digest,
                        size_bytes=len(ab),
                    ))
                    att_bytes[pk] = ab
            samples.append(SampleInput(
                sample_id=p.name,
                source_id=str(meta.get("source_id") or source_id),
                source_key=str(meta.get("source_key") or f"dir:{p.name}"),
                media_type=str(meta.get("media_type") or mtype),
                raw=raw_bytes,
                observed_at=obs_dt,
                source_url=meta.get("source_url") or f"https://example.invalid/{source_id}/{p.name}",
                published_on=pub_on,
                attachments=tuple(atts),
                attachment_bytes=att_bytes or None,
            ))
        elif p.is_file() and p.suffix.lower() in (".html", ".htm", ".json", ".pdf"):
            mtype = {
                ".json": "application/json",
                ".pdf": "application/pdf",
            }.get(p.suffix.lower(), "text/html")
            samples.append(SampleInput(
                sample_id=p.name,
                source_id=source_id,
                source_key=f"file:{p.name}",
                media_type=mtype,
                raw=p.read_bytes(),
                observed_at=datetime.now(timezone.utc),
                source_url=f"https://example.invalid/{source_id}/{p.name}",
            ))
    return samples


def _load_samples_from_db(
    source_id: str,
    evd_db,
    object_store_dir: str,
    limit: int,
    *,
    acq_db=None,
) -> tuple[list[SampleInput], int, int]:
    store = open_object_store(object_store_dir, read_only=True)
    invalid_list = 0
    invalid_content = 0
    samples: list[SampleInput] = []
    with reqctx.use(reqctx.service("mq-source-admit")):
        if acq_db is not None:
            with acq_db.tx() as aconn:
                aconn.execute(text("SET TRANSACTION READ ONLY"))
                for err_txt, in aconn.execute(
                    text("""
                        SELECT error FROM acq_fetch_attempts
                        WHERE source_id = :sid AND outcome = 'invalid'
                        ORDER BY attempted_at DESC
                        LIMIT 100
                    """),
                    {"sid": source_id},
                ).all():
                    etxt = str(err_txt or "").lower()
                    if "list" in etxt:
                        invalid_list += 1
                    else:
                        invalid_content += 1

        with evd_db.tx() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = conn.execute(
                text("""
                    SELECT DISTINCT ON (s.source_key)
                        s.id, s.source_key, s.artifact_ref, s.media_type, s.observed_at, s.published_on,
                        lo.source_url, sa.receipts
                    FROM evd_snapshots s
                    LEFT JOIN evd_live_observations lo
                      ON lo.source_id = s.source_id AND lo.stream_key = s.source_key
                    LEFT JOIN evd_snapshot_attachments sa
                      ON sa.snapshot_id = s.id
                    WHERE s.source_id = :sid
                    ORDER BY s.source_key, s.seq DESC, lo.source_url NULLS LAST
                    LIMIT :limit
                """),
                {"sid": source_id, "limit": limit},
            ).all()
            pending_rows = []
            if len(rows) < limit:
                pending_rows = conn.execute(
                    text("""
                        SELECT event_id, envelope
                        FROM evd_pending_live_events
                        WHERE source_id = :sid
                        ORDER BY receipt_seq DESC
                        LIMIT :rem
                    """),
                    {"sid": source_id, "rem": limit - len(rows)},
                ).all()

    seen_keys: set[str] = set()
    for snp_id, skey, art_ref, mtype, obs_at, pub_on, src_url, receipts in rows:
        seen_keys.add(str(skey))
        try:
            raw_bytes = store.get(art_ref)
        except Exception:  # noqa: BLE001
            invalid_content += 1
            continue
        atts: list[Attachment] = []
        att_bytes: dict[str, bytes] = {}
        for r in receipts or ():
            if not isinstance(r, dict):
                continue
            part = Attachment(
                part_key=str(r.get("part_key") or ""),
                required=bool(r.get("required", False)),
                status=str(r.get("status") or ""),
                name=r.get("name"),
                artifact_ref=r.get("artifact_ref"),
                content_hash=r.get("content_hash"),
                media_type=r.get("media_type"),
                size_bytes=r.get("size_bytes"),
            )
            atts.append(part)
            if part.status == "available" and part.artifact_ref:
                try:
                    att_bytes[part.part_key] = store.get(part.artifact_ref)
                except Exception:  # noqa: BLE001
                    pass
        obs_dt = obs_at if isinstance(obs_at, datetime) else datetime.now(timezone.utc)
        if obs_dt.tzinfo is None:
            obs_dt = obs_dt.replace(tzinfo=timezone.utc)
        samples.append(SampleInput(
            sample_id=str(snp_id),
            source_id=source_id,
            source_key=str(skey),
            media_type=str(mtype),
            raw=raw_bytes,
            observed_at=obs_dt,
            source_url=src_url,
            published_on=pub_on,
            attachments=tuple(atts),
            attachment_bytes=att_bytes or None,
        ))
    for ev_id, env in pending_rows:
        data = (env or {}).get("data") if isinstance(env, dict) else None
        if not isinstance(data, dict) or not data.get("artifact_ref"):
            continue
        skey = f"notice:{data.get('notice_key', ev_id)}"
        if skey in seen_keys:
            continue
        seen_keys.add(skey)
        try:
            raw_bytes = store.get(data["artifact_ref"])
        except Exception:  # noqa: BLE001
            invalid_content += 1
            continue
        atts: list[Attachment] = []
        att_bytes: dict[str, bytes] = {}
        for r in data.get("attachments") or ():
            if not isinstance(r, dict):
                continue
            part = Attachment(
                part_key=str(r.get("part_key") or ""),
                required=bool(r.get("required", False)),
                status=str(r.get("status") or ""),
                name=r.get("name"),
                artifact_ref=r.get("artifact_ref"),
                content_hash=r.get("content_hash"),
                media_type=r.get("media_type"),
                size_bytes=r.get("size_bytes"),
            )
            atts.append(part)
            if part.status == "available" and part.artifact_ref:
                try:
                    att_bytes[part.part_key] = store.get(part.artifact_ref)
                except Exception:  # noqa: BLE001
                    pass
        fetched = str(data.get("fetched_at") or "2026-12-08T00:00:00Z").replace("Z", "+00:00")
        try:
            obs_dt = datetime.fromisoformat(fetched)
        except ValueError:
            obs_dt = datetime.now(timezone.utc)
        if obs_dt.tzinfo is None:
            obs_dt = obs_dt.replace(tzinfo=timezone.utc)
        pub_raw = data.get("published_on")
        pub_on = date.fromisoformat(str(pub_raw)[:10]) if pub_raw else None
        samples.append(SampleInput(
            sample_id=str(ev_id),
            source_id=source_id,
            source_key=skey,
            media_type=str(data.get("media_type") or "text/html"),
            raw=raw_bytes,
            observed_at=obs_dt,
            source_url=data.get("source_url"),
            published_on=pub_on,
            attachments=tuple(atts),
            attachment_bytes=att_bytes or None,
        ))
    return samples, invalid_list, invalid_content


def _load_samples_from_live(
    source_id: str,
    packs_dir: str | Path,
    *,
    channel: str | None,
    since: date | None,
    until: date | None,
    max_pages: int,
    limit: int,
) -> tuple[list[SampleInput], int, int, str | None]:
    """Bounded anonymous HTTP sample collection; never bypasses auth/CAPTCHA/WAF."""
    entry, declared = acq_sources.for_validation(packs_dir, source_id)
    del entry
    handler = declared.handler
    channels = [channel] if channel else list(handler.channels)
    if channel and channel not in handler.channels:
        raise ValueError(f"unknown channel {channel!r}; declared: {', '.join(handler.channels)}")
    transport = UrllibTransport()
    clock = SystemClock()
    end_d = until or china_today()
    start_d = since or end_d
    window = Window(start_d, end_d)
    min_interval = max(0.5, float(declared.access.min_interval_seconds))
    timeout = float(declared.access.timeout_seconds)
    allow_legacy = bool(declared.access.tls_legacy_renegotiation)
    next_send = 0.0

    def send(req):
        nonlocal next_send
        now_m = clock.monotonic()
        if now_m < next_send:
            time.sleep(next_send - now_m)
        resp = transport.send(
            req,
            timeout,
            allow_legacy_renegotiation=allow_legacy,
        )
        next_send = clock.monotonic() + min_interval
        return resp

    samples: list[SampleInput] = []
    invalid_list = 0
    invalid_content = 0
    seen_keys: set[str] = set()
    ch_next_page: dict[str, int] = {ch: 1 for ch in channels}
    ch_exhausted: set[str] = set()

    def _collect_channel(ch: str, target_total: int) -> str | None:
        nonlocal invalid_list, invalid_content
        cur_win = window
        start_page = ch_next_page[ch]
        for page in range(start_page, max_pages + 1):
            if len(samples) >= target_total or len(samples) >= limit:
                ch_next_page[ch] = page
                return None
            try:
                req = handler.list_request(ch, cur_win, page)
                resp = send(req)
                listing = handler.parse_list(ch, resp).for_request(page, window=cur_win if handler.windowed else None)
            except SourceBlocked as exc:
                return exc.code
            except Exception:  # noqa: BLE001
                invalid_list += 1
                ch_exhausted.add(ch)
                return None

            for ref in listing.refs:
                if len(samples) >= target_total or len(samples) >= limit:
                    ch_next_page[ch] = page
                    return None
                skey = ref.source_key or ref.source_url
                if skey in seen_keys:
                    continue
                seen_keys.add(skey)
                try:
                    parts = handler.detail_fetches(ch, ref)
                    body_part = next((p for p in parts if p.kind == "body"), None)
                    if body_part is None:
                        continue
                    dreq = body_part.request
                    if body_part.locator is not None:
                        loc_resp = send(body_part.locator)
                        dreq = resolve_detail_request(handler, ch, ref, loc_resp)
                    assert dreq is not None
                    dresp = send(dreq)
                    checked_ref = checked_detail_ref(handler, ref, dresp)
                    att_parts = [p for p in parts if p.kind == "attachment" and p.request is not None]
                    seen_att_keys = {p.artifact_key for p in att_parts}
                    if hasattr(handler, "attachment_fetches"):
                        for ap in handler.attachment_fetches(ch, checked_ref, dresp):
                            if ap.kind == "attachment" and ap.request is not None and ap.artifact_key not in seen_att_keys:
                                att_parts.append(ap)
                                seen_att_keys.add(ap.artifact_key)
                    handler_cap = getattr(handler, "max_attachment_bytes", None)
                    max_att_bytes = (
                        min(MAX_BODY, handler_cap)
                        if isinstance(handler_cap, int) and handler_cap > 0
                        else MAX_BODY
                    )
                    atts: list[Attachment] = []
                    att_bytes: dict[str, bytes] = {}
                    for ap in att_parts:
                        assert ap.request is not None
                        try:
                            aresp = send(ap.request)
                            if (
                                aresp.status != 200
                                or not 1 <= len(aresp.body) <= max_att_bytes
                                or aresp.media_type in ("text/html", "application/xhtml+xml", "application/json")
                            ):
                                continue
                            atts.append(Attachment(
                                part_key=ap.artifact_key,
                                required=ap.required,
                                status="available",
                                name=ap.name or ap.artifact_key,
                                media_type=aresp.media_type,
                                size_bytes=len(aresp.body),
                            ))
                            att_bytes[ap.artifact_key] = aresp.body
                        except Exception:  # noqa: BLE001
                            continue
                    samples.append(SampleInput(
                        sample_id=skey,
                        source_id=source_id,
                        source_key=skey,
                        media_type=dresp.media_type,
                        raw=dresp.body,
                        observed_at=clock.now().astimezone(timezone.utc),
                        source_url=checked_ref.source_url,
                        published_on=checked_ref.published,
                        attachments=tuple(atts),
                        attachment_bytes=att_bytes or None,
                    ))
                except SourceBlocked as exc:
                    return exc.code
                except Exception:  # noqa: BLE001
                    invalid_content += 1
            ch_next_page[ch] = page + 1
            if not listing.has_next:
                ch_exhausted.add(ch)
                return None
        ch_exhausted.add(ch)
        return None

    if len(channels) > 1 and channel is None:
        for ch_idx, ch in enumerate(channels):
            if len(samples) >= limit:
                break
            rem_total = limit - len(samples)
            rem_channels = len(channels) - ch_idx
            quota = (rem_total + rem_channels - 1) // rem_channels
            blocked = _collect_channel(ch, len(samples) + quota)
            if blocked is not None:
                return samples, invalid_list, invalid_content, blocked
        while len(samples) < limit:
            progressed = False
            for ch in channels:
                if ch in ch_exhausted or len(samples) >= limit:
                    continue
                before = len(samples)
                blocked = _collect_channel(ch, limit)
                if blocked is not None:
                    return samples, invalid_list, invalid_content, blocked
                if len(samples) > before:
                    progressed = True
            if not progressed:
                break
    else:
        blocked = _collect_channel(channels[0], limit)
        if blocked is not None:
            return samples, invalid_list, invalid_content, blocked

    return samples, invalid_list, invalid_content, None


def evaluate_admission(
    source_id: str,
    samples: list[SampleInput],
    *,
    packs_dir: str | Path = "packs",
    min_samples: int = DEFAULT_MIN_SAMPLES,
    invalid_list_errors: int = 0,
    invalid_content_errors: int = 0,
    blocked_reason: str | None = None,
) -> dict[str, Any]:
    """Evaluate samples through production adapters + Pipeline + extractors and return admission verdict."""
    adapters = evd_packs.load_documents(packs_dir)
    extractors = evd_packs.load(packs_dir)
    pipeline = Pipeline(_NullObjectStore(), extractors)
    adapter = adapters.get(source_id)

    total = len(samples)
    login_wall_stubs = 0
    nav_titles = 0
    header_orgs = 0
    validation_errors = 0
    orphan_ev = 0
    null_pub = 0
    future_pub = 0
    with_pcat = 0
    with_buyer = 0
    tender_cnt = 0
    tender_budget_cnt = 0
    award_cnt = 0
    award_winner_cnt = 0
    award_priced_cnt = 0
    contract_cnt = 0
    contract_valued_cnt = 0
    diagnostics: list[dict[str, Any]] = []

    for smp in samples:
        adapted_html, err_code = _adapt_html(adapter, smp.raw)
        if err_code == "invalid_content":
            invalid_content_errors += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": "adapter_invalid_content"})
            continue

        art = Artifact(
            source_id=smp.source_id,
            source_key=smp.source_key,
            media_type=smp.media_type,
            raw=smp.raw,
            rights_tags=(f"public:{smp.source_id}",),
            observed_at=smp.observed_at,
            source_url=smp.source_url,
            published_on=smp.published_on,
            html=adapted_html,
            attachments=smp.attachments,
            attachment_bytes=smp.attachment_bytes,
        )
        try:
            document, _, parse_warnings = pipeline._document(art)
            doc = Document(document)
        except Exception as exc:  # noqa: BLE001
            invalid_content_errors += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": f"normalize_failed:{exc}"})
            continue

        doc_text = "\n".join(u.text for u in doc.units())
        if _is_login_wall_stub(doc_text, smp.raw):
            login_wall_stubs += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": "login_wall_stub"})
            continue

        if doc.blocks:
            first_txt = str(doc.blocks[0].get("text") or "").strip()
            if NAV_TITLE_RE.match(first_txt):
                nav_titles += 1
                if len(diagnostics) < 20:
                    diagnostics.append({"sample_id": smp.sample_id, "issue": f"nav_title:{first_txt!r}"})

        applicable = list(pipeline._applicable(doc, art))
        if not applicable:
            validation_errors += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": "no_applicable_extractor"})
            continue

        chosen_fact: dict[str, Any] | None = None
        chosen_evs: dict[str, dict[str, Any]] = {}
        sample_errs: list[str] = []
        for ex in applicable:
            res, evs, errs, status = pipeline._evaluate(doc, art, ex, parse_warnings=parse_warnings)
            if res.facts and not errs and status != "suspect":
                chosen_fact = res.facts[0]
                chosen_evs = evs
                break
            sample_errs.extend(errs or [f"extractor_status={status}"])

        if chosen_fact is None:
            validation_errors += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": f"extraction_failed:{sample_errs[:2]}"})
            continue

        used_evs = collect_ev_refs(chosen_fact)
        missing_evs = used_evs - set(chosen_evs)
        if missing_evs:
            orphan_ev += len(missing_evs)

        full_fact = {
            **chosen_fact,
            "id": ids.new("ntc"),
            "version": 1,
            "info_domain": "INF-PROC",
            "object_type": "tendering.notice",
            "classification": "public",
            "snapshot_ref": doc.snapshot_ref,
            "revision_ref": ids.new("exr"),
            "observed_at": smp.observed_at.isoformat(),
            "recorded_at": smp.observed_at.isoformat(),
        }
        proj = extract_notice_current(
            full_fact,
            source_id=smp.source_id,
            portal_published_on=smp.published_on,
            first_observed_at=smp.observed_at,
        )

        title = str(proj.get("title") or "").strip()
        if not title or NAV_TITLE_RE.match(title):
            nav_titles += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": f"nav_title:{title!r}"})

        # Org & table-header checks (buyers, winners, raw bidders including candidates)
        if proj.get("buyer_name") and is_junk_procurement_org(proj["buyer_name"]):
            header_orgs += 1
            if len(diagnostics) < 20:
                diagnostics.append({"sample_id": smp.sample_id, "issue": f"junk_buyer:{proj['buyer_name']!r}"})
        for wname in proj.get("winner_names") or ():
            if is_junk_procurement_org(wname):
                header_orgs += 1
                if len(diagnostics) < 20:
                    diagnostics.append({"sample_id": smp.sample_id, "issue": f"header_winner:{wname!r}"})
        for lot in chosen_fact.get("lots") or ():
            for br in lot.get("bid_results") or ():
                bname = (br.get("bidder") or {}).get("name_raw")
                if bname and (is_junk_procurement_org(bname) or HEADER_OR_EXPERT_NOISE_RE.match(bname.strip())):
                    header_orgs += 1
                    if len(diagnostics) < 20:
                        diagnostics.append({"sample_id": smp.sample_id, "issue": f"header_bidder:{bname!r}"})

        pub_at = proj.get("published_at")
        if pub_at is None:
            null_pub += 1
        elif pub_at > smp.observed_at + timedelta(hours=24):
            future_pub += 1

        pcat = proj.get("procurement_category") or normalize_procurement_category(
            chosen_fact.get("procurement_category"), title, proj.get("categories") or ()
        )
        if pcat in ("goods", "works", "services"):
            with_pcat += 1
        if proj.get("buyer_name"):
            with_buyer += 1

        ntype = proj.get("notice_type")
        if ntype == "tender":
            tender_cnt += 1
            if (proj.get("budget_cny") or 0) > 0 or (
                isinstance(chosen_fact.get("max_price"), dict) and float(chosen_fact["max_price"].get("value") or 0) > 0
            ):
                tender_budget_cnt += 1
        elif ntype == "award":
            award_cnt += 1
            if proj.get("winner_names"):
                award_winner_cnt += 1
            if (proj.get("award_amount_cny") or 0) > 0:
                award_priced_cnt += 1
        elif ntype == "contract":
            contract_cnt += 1
            if (proj.get("award_amount_cny") or 0) > 0 or (
                isinstance((chosen_fact.get("contract") or {}).get("amount"), dict)
            ):
                contract_valued_cnt += 1

    pcat_yield = round(with_pcat / total, 4) if total else 0.0
    buyer_yield = round(with_buyer / total, 4) if total else 0.0
    tender_budget_yield = round(tender_budget_cnt / tender_cnt, 4) if tender_cnt else 1.0
    award_winner_yield = round(award_winner_cnt / award_cnt, 4) if award_cnt else 1.0
    award_priced_yield = round(award_priced_cnt / award_cnt, 4) if award_cnt else 1.0
    contract_valued_yield = round(contract_valued_cnt / contract_cnt, 4) if contract_cnt else 1.0

    failed_gates: list[str] = []
    if blocked_reason or login_wall_stubs > 0:
        decision = "DEFER_ACCESS_REVIEW"
        if blocked_reason:
            failed_gates.append(f"access_blocked:{blocked_reason}")
        if login_wall_stubs > 0:
            failed_gates.append(f"login_wall_stub_count={login_wall_stubs}")
    else:
        if total < min_samples:
            failed_gates.append(f"sample_count {total} < min_samples {min_samples}")
        if invalid_list_errors > 0:
            failed_gates.append(f"invalid_list_errors={invalid_list_errors}")
        if invalid_content_errors > 0:
            failed_gates.append(f"invalid_content_errors={invalid_content_errors}")
        if nav_titles > 0:
            failed_gates.append(f"nav_title_count={nav_titles}")
        if header_orgs > 0:
            failed_gates.append(f"header_winner_or_candidate_count={header_orgs}")
        if validation_errors > 0:
            failed_gates.append(f"validation_error_count={validation_errors}")
        if orphan_ev > 0:
            failed_gates.append(f"orphan_evidence_count={orphan_ev}")
        if null_pub > 0:
            failed_gates.append(f"null_published_at_count={null_pub}")
        if future_pub > 0:
            failed_gates.append(f"future_published_at_count={future_pub}")
        if pcat_yield < 0.80:
            failed_gates.append(f"procurement_category_yield {pcat_yield:.1%} < 80.0%")
        if buyer_yield < 0.75:
            failed_gates.append(f"buyer_yield {buyer_yield:.1%} < 75.0%")
        if tender_cnt > 0 and (tender_cnt >= 5 or award_cnt == 0):
            if tender_budget_yield < 0.60:
                failed_gates.append(f"tender_budget_yield {tender_budget_yield:.1%} < 60.0%")
        if award_cnt > 0 and (award_cnt >= 5 or tender_cnt == 0):
            if award_winner_yield < 0.75:
                failed_gates.append(f"award_winner_yield {award_winner_yield:.1%} < 75.0%")
            if award_priced_yield < 0.65:
                failed_gates.append(f"award_priced_yield {award_priced_yield:.1%} < 65.0%")
        if tender_cnt == 0 and award_cnt == 0 and contract_cnt > 0 and contract_valued_yield < 0.75:
            failed_gates.append(f"contract_valued_yield {contract_valued_yield:.1%} < 75.0%")
        decision = "ADMIT" if not failed_gates else "REJECT"

    report: dict[str, Any] = {
        "source_id": source_id,
        "decision": decision,
        "peak_rss_mb": peak_rss_mb(),
        "failed_gates": failed_gates,
        "metrics": {
            "sample_count": total,
            "min_samples": min_samples,
            "invalid_list_errors": invalid_list_errors,
            "invalid_content_errors": invalid_content_errors,
            "login_wall_stub_count": login_wall_stubs,
            "nav_title_count": nav_titles,
            "header_winner_or_candidate_count": header_orgs,
            "validation_error_count": validation_errors,
            "orphan_evidence_count": orphan_ev,
            "null_published_at_count": null_pub,
            "future_published_at_count": future_pub,
            "procurement_category_yield": pcat_yield,
            "buyer_yield": buyer_yield,
            "tender_count": tender_cnt,
            "tender_budget_yield": tender_budget_yield,
            "award_count": award_cnt,
            "award_winner_yield": award_winner_yield,
            "award_priced_yield": award_priced_yield,
            "contract_count": contract_cnt,
            "contract_valued_yield": contract_valued_yield,
        },
        "diagnostics": diagnostics,
    }
    if decision == "DEFER_ACCESS_REVIEW":
        report["governance_action"] = (
            "AGENTS.md §4: classify portal as status: deferred_access_review "
            "(tech.access_mode: auth_or_challenge_gated) with blocker_reason and recheck_after; never bypass."
        )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mq-source-admit", description=__doc__)
    ap.add_argument("--source", required=True, help="Candidate source_id")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--from-dir", type=Path, help="Evaluate raw sample directories/files in DIR")
    mode.add_argument("--from-db", action="store_true", help="Evaluate archived snapshots from evidence DB + object store")
    mode.add_argument("--from-live", action="store_true", help="Bounded anonymous HTTP collection + evaluation")
    ap.add_argument("--packs", default=os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
    ap.add_argument("--evd-dsn", default=os.environ.get("MIAOQIA_EVIDENCE_DB_DSN"))
    ap.add_argument("--acq-dsn", default=os.environ.get("MIAOQIA_ACQUISITION_DB_DSN"))
    ap.add_argument("--object-store-dir", default=os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR"))
    ap.add_argument("--channel", help="Channel for --from-live")
    ap.add_argument("--since", type=date.fromisoformat)
    ap.add_argument("--until", type=date.fromisoformat)
    ap.add_argument("--max-pages", type=int, default=5)
    ap.add_argument("--sample-limit", type=int, default=DEFAULT_MIN_SAMPLES)
    ap.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES)
    ap.add_argument("--out", type=Path, help="Optional JSON report path")
    args = ap.parse_args(argv)

    invalid_list = 0
    invalid_content = 0
    blocked_reason = None
    try:
        if args.from_dir is not None:
            samples = _load_samples_from_dir(args.source, args.from_dir, args.sample_limit)
        elif args.from_db:
            if not args.evd_dsn or not args.object_store_dir:
                print("--from-db requires --evd-dsn and --object-store-dir", file=sys.stderr)
                return 3
            evd_db = open_pg_database(args.evd_dsn)
            acq_db = open_pg_database(args.acq_dsn) if args.acq_dsn else None
            try:
                samples, invalid_list, invalid_content = _load_samples_from_db(
                    args.source, evd_db, args.object_store_dir, args.sample_limit, acq_db=acq_db
                )
            finally:
                evd_db.close()
                if acq_db is not None:
                    acq_db.close()
        else:
            samples, invalid_list, invalid_content, blocked_reason = _load_samples_from_live(
                args.source,
                args.packs,
                channel=args.channel,
                since=args.since,
                until=args.until,
                max_pages=args.max_pages,
                limit=args.sample_limit,
            )
        report = evaluate_admission(
            args.source,
            samples,
            packs_dir=args.packs,
            min_samples=args.min_samples,
            invalid_list_errors=invalid_list,
            invalid_content_errors=invalid_content,
            blocked_reason=blocked_reason,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"mq-source-admit failed: {exc}", file=sys.stderr)
        return 3

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return {"ADMIT": 0, "REJECT": 1, "DEFER_ACCESS_REVIEW": 2}[report["decision"]]


if __name__ == "__main__":
    raise SystemExit(main())
