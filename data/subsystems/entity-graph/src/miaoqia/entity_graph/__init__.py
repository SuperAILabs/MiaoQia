"""entity-graph 子系统：实体与关系图谱。接口、事件与数据随所属里程碑实现（docs/05-delivery/01-roadmap.md）。"""
from __future__ import annotations

from importlib import resources
from typing import Callable

from miaoqia.domain_intelligence import api as domain_api
from miaoqia.kernel.consumer import Consumer
from miaoqia.kernel.runtime import Env, Module

from .api import NAME

MIGRATIONS = str(resources.files(__name__) / "migrations")  # Alembic 迁移随包分发，安装后同样可定位


def module(facts: Callable[[], domain_api.Facts] | None = None) -> Module:
    """facts 由部署单元注入（数据单元内为 domain-intelligence 的本地只读绑定）；未注入时不启动采集消费者。"""

    def consumers(env: Env) -> list[Consumer]:
        if env.role != "data-consumer" or facts is None:
            return []
        from .application.procurement_mentions import ProcurementMentionHarvester

        harvester = ProcurementMentionHarvester(facts())
        return [
            Consumer(
                name=f"{NAME}.procurement-mentions",
                subsystem=NAME,
                brokers=env.brokers,
                topics=[domain_api.TOPIC],
                handlers={
                    domain_api.FACT_UPSERTED: harvester.on_fact_upserted,
                    domain_api.FACT_RETRACTED: harvester.on_fact_retracted,
                },
                db=env.db,
            )
        ]

    return Module(name=NAME, database="ent", migrations=MIGRATIONS, consumers=consumers)


def fixture_resolver(registry):
    """本地装配入口；registry 须由证据所有者端口验证并先授权全部输入。"""
    from .domain.fixtures import FixtureResolver
    return FixtureResolver(registry)


def trusted_fixture_resolver(*, manifest_path, handles, facts, extractions, evidence, provenance, references):
    """Local fixed registry binding; every call proves and authorizes all owner inputs."""
    from .application.fixtures import TrustedFixtureResolver
    return TrustedFixtureResolver(manifest_path=manifest_path, handles=handles, facts=facts, extractions=extractions,
                                  evidence=evidence, provenance=provenance, references=references)


def public_organizations(database, *, registrations, evidence, admit):
    """Bind the public organization authority to the ent database and authorized owner ports."""
    from .application.organizations import PublicOrganizations
    return PublicOrganizations(database, registrations=registrations, evidence=evidence, admit=admit)
