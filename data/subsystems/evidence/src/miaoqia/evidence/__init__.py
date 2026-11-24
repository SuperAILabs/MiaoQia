"""evidence 子系统：证据与内容理解。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。"""
from __future__ import annotations

import os
from importlib import resources

from miaoqia.kernel import scheduler
from miaoqia.kernel.consumer import Consumer
from miaoqia.kernel.runtime import Env, Module

from .api import NAME
from .application import live as live_mod
from .application import probe

MIGRATIONS = str(resources.files(__name__) / "migrations")  # Alembic 迁移随包分发，安装后同样可定位


def extractions(dsn: str):
    """api.Extractions 的本地绑定：数据单元内以 evidence 自己的数据库账号只读解析修订（由部署单元组装注入）。"""
    from .infrastructure.store import SqlExtractions

    return SqlExtractions(dsn)


def live_ingest(object_store_dir: str, packs_dir: str):
    """Live fetch consumer (MIAOQIA_EVIDENCE_OBJECT_STORE_DIR shared with acquisition); None when not configured."""
    if not object_store_dir:
        return None
    from miaoqia.kernel.objectstore import open_object_store

    from .application.pipeline import Pipeline
    from .extensions import packs
    from .infrastructure.llm_proposer import build_proposer_from_env

    store = open_object_store(object_store_dir)
    proposer = build_proposer_from_env()
    fallbacks = packs.load_llm_fallback(packs_dir, proposer) if proposer is not None else ()
    return live_mod.LiveIngest(
        store,
        Pipeline(store, packs.load(packs_dir), fallback_extractors=fallbacks),
        packs.load_documents(packs_dir),
    )


def module() -> Module:
    def consumers(env: Env) -> list[Consumer]:
        # 租户文档业务管线尚未实现；不能复用公共探针主题/发件箱。
        if env.data_scope == "tenant":
            return []
        out = [Consumer(name=f"{NAME}.probe", subsystem=NAME, brokers=env.brokers, topics=["public.acquisition"],
                        handlers={probe.EMITTED: probe.on_emitted}, db=env.db)]
        if env.role != "data-consumer":
            return out
        if live := live_ingest(env.config("OBJECT_STORE_DIR"), os.environ.get("MIAOQIA_PACKS_DIR", "packs")):
            out.append(Consumer(name=f"{NAME}.live", subsystem=NAME, brokers=env.brokers, topics=["public.acquisition"],
                                handlers={kind: live.on_archived for kind in live_mod.ARCHIVED_EVENTS}, db=env.db))
        return out

    def jobs(env: Env) -> list[scheduler.Job]:
        if env.data_scope == "tenant" or env.role != "data-consumer" or env.db is None:
            return []
        live = live_ingest(env.config("OBJECT_STORE_DIR"), os.environ.get("MIAOQIA_PACKS_DIR", "packs"))
        if live is None:
            return []
        database = env.db

        def _drain(deadline: float) -> int:
            counts = live_mod.drain_pending_batch(database, live, batch_size=25, deadline=deadline)
            return sum(counts.values())

        # live.drain_one 内部对每来源持有事务级咨询锁（pg_advisory_xact_lock），
        # 与 PgBouncer 事务池模式完全兼容，不依赖会话级咨询锁。
        return [scheduler.Job(
            name=f"{NAME}.drain-pending",
            every=10.0,
            timeout=9.0,
            run=_drain,
            database=None,
        )]

    return Module(name=NAME, database="evd", migrations=MIGRATIONS, consumers=consumers, jobs=jobs)


def resolver(database, store, *, display=None, enrichments=None, authorize=None):
    """api.EvidenceResolver 的本地绑定；必须注入按当前请求上下文判定展示级别的策略。"""
    from .application.queries import Resolver

    return Resolver(database, store, display, enrichments=enrichments, authorize=authorize)


def enrichments(database, store, *, facts, display=None, enable_test_recipe=False, recipes=(), authorize=None, fact_requirements=None):
    """公开本地派生登记/读取装配，默认无recipe且拒绝访问。"""
    from .application.enrichments import EnrichmentStore
    return EnrichmentStore(database, store, facts=facts, display=display, enable_test_recipe=enable_test_recipe, recipes=recipes, authorize=authorize, fact_requirements=fact_requirements)


def load_recipe(pack_dir, entrypoint, packs_dir):
    """本地显式recipe装配；复用包入口来源检查，不自动启用所有行业包。"""
    from miaoqia.sdk.entrypoints import load_pack_module
    module, name = entrypoint.split(":")
    return getattr(load_pack_module(pack_dir, module), name)(packs_dir)


def source_requirements(database):
    """Owner metadata-only port; no content objects or caller source assertions."""
    from .application.provenance import Provenance
    return Provenance(database)


def notice_chunks(database, store):
    from .application.notice_chunks import NoticeChunkReader

    return NoticeChunkReader(database, store)
