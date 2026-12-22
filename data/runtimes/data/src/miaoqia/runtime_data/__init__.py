"""data 部署单元入口及 data-api 的最小可达内部 listener。"""
import os
import signal
import sys
import threading

from miaoqia.kernel import runtime
from miaoqia.kernel.internal_http import Client, Identity, Server, TLS
from miaoqia.kernel.internal_http import delegations as parse_delegations


def modules() -> list[runtime.Module]:
    from miaoqia import evidence
    from miaoqia.evidence import module as evidence_module
    from miaoqia.domain_intelligence import module as domain_intelligence_module
    from miaoqia.entity_graph import module as entity_graph_module

    def extractions():
        # 数据单元内的本地绑定：domain-intelligence 以 evidence 的数据库账号只读解析修订。
        key = runtime.env_key("evidence", "DB_DSN")
        if not os.environ.get(key):
            raise SystemExit(f"未配置 {key}（domain-intelligence 读取解析修订）")
        return evidence.extractions(os.environ[key])

    def facts():
        # 数据单元内的本地绑定：entity-graph 以 domain-intelligence 的数据库账号只读已发布公共事实。
        from miaoqia import domain_intelligence
        from miaoqia.kernel import db, reqctx

        key = runtime.env_key("domain-intelligence", "DB_DSN")
        dsn = os.environ.get(key)
        if not dsn:
            raise SystemExit(f"未配置 {key}（entity-graph 读取公共采购事实）")
        pool_size, max_overflow = db.pool_size_for(
            "domain-intelligence",
            os.environ.get(runtime.env_key("domain-intelligence", "DB_MAX_CONNS"), ""),
        )
        dom_db = db.Database(dsn, pool_size=pool_size, max_overflow=max_overflow)

        def allowed(rights_tags: tuple[str, ...], purpose: str) -> bool:
            ctx = reqctx.current()
            return (
                ctx.principal.kind == "service"
                and ctx.principal.id == "svc:entity-graph"
                and not ctx.tenant
                and not ctx.cell
                and purpose == "event"
                and bool(rights_tags)
            )

        return domain_intelligence.queries(dom_db, allowed=allowed)

    return [evidence_module(), domain_intelligence_module(extractions), entity_graph_module(facts)]


# Seconds; well below the listener's per-request budget (internal_http.Server timeout, at most 5).
POOL_TIMEOUT = 0.5


def _tls():
    return TLS(*(os.environ.get("MIAOQIA_INTERNAL_TLS_" + k, "") for k in ("CERT", "KEY", "CA")))


def read_routes(dom, evd, store, rights, identity, *, bind_public_organizations=None, org_profiles=None, packs_dir=None, capabilities_reader=None):
    from miaoqia import evidence
    from miaoqia.domain_intelligence import queries
    from miaoqia.domain_intelligence.application.capabilities import DomainCapabilitiesReader
    from miaoqia.domain_intelligence.application.read_transport import ReadAuthorization, admitted_display, routes

    provenance = evidence.source_requirements(evd)
    facts = queries(dom, provenance=provenance)
    resolver = evidence.resolver(evd, store, authorize=admitted_display)
    capabilities = capabilities_reader if capabilities_reader is not None else DomainCapabilitiesReader(
        dom,
        rights=rights,
        packs_dir=packs_dir or os.environ.get("MIAOQIA_PACKS_DIR") or "packs",
    )

    def evidence_groups(ref, deadline):
        closure = provenance.evidence(ref, deadline=deadline)
        return [source.dto() for source in provenance.resolve(closure, deadline=deadline)]

    return routes(facts, resolver, admit=ReadAuthorization(rights, identity).prepare,
                  evidence_groups=evidence_groups, notice_chunks=evidence.notice_chunks(evd, store),
                  bind_public_organizations=bind_public_organizations, org_profiles=org_profiles,
                  capabilities=capabilities)


def serve():
    """Run the data-api listener; missing remote dependencies fail closed."""
    from miaoqia.acquisition.api.remote import RightsClient
    from miaoqia.kernel.objectstore import open_object_store
    from .organization_read import configured_entity_graph

    dom_dsn = os.environ.get(runtime.env_key("domain-intelligence", "DB_DSN"))
    evd_dsn = os.environ.get(runtime.env_key("evidence", "DB_DSN"))
    root = os.environ.get("MIAOQIA_EVIDENCE_OBJECT_STORE_DIR")
    rights_url = os.environ.get("MIAOQIA_ACQUISITION_RIGHTS_URL") or os.environ.get("MIAOQIA_ACQUISITION_URL")
    listen = os.environ.get("MIAOQIA_DATA_LISTEN")
    if not dom_dsn or not evd_dsn or not root or not rights_url or not listen:
        raise SystemExit("data-api listener configuration unavailable")
    from miaoqia.kernel import db
    # Pool checkout must fit inside one request budget: db.tx refuses a request
    # whose remaining deadline is shorter than the checkout bound.
    dom_pool, dom_overflow = db.pool_size_for(
        "domain-intelligence", os.environ.get(runtime.env_key("domain-intelligence", "DB_MAX_CONNS"), ""),
    )
    evd_pool, evd_overflow = db.pool_size_for(
        "evidence", os.environ.get(runtime.env_key("evidence", "DB_MAX_CONNS"), ""),
    )
    dom = db.Database(dom_dsn, pool_size=dom_pool, max_overflow=dom_overflow, pool_timeout=POOL_TIMEOUT)
    evd = db.Database(evd_dsn, pool_size=evd_pool, max_overflow=evd_overflow, pool_timeout=POOL_TIMEOUT)
    try:
        identity = Identity(Client(os.environ["MIAOQIA_IDENTITY_URL"], _tls(), os.environ["MIAOQIA_IDENTITY_PEER"]))
        rights = RightsClient(Client(rights_url, _tls(), os.environ["MIAOQIA_ACQUISITION_PEER"]))
        delegations = _delegations(os.environ.get("MIAOQIA_DATA_DELEGATIONS", ""))
        host, port = listen.rsplit(":", 1)
        store = open_object_store(root)
        with configured_entity_graph(os.environ, dom, evd, store, evd_dsn, pool_timeout=POOL_TIMEOUT) as (bind, org_profiles):
            from miaoqia.domain_intelligence.application.capabilities import DomainCapabilitiesReader

            capabilities = DomainCapabilitiesReader(
                dom,
                rights=rights,
                packs_dir=os.environ.get("MIAOQIA_PACKS_DIR") or "packs",
            )
            server = Server((host, int(port)), _tls(), delegations, identity,
                            read_routes(dom, evd, store, rights, identity,
                                        bind_public_organizations=bind, org_profiles=org_profiles,
                                        capabilities_reader=capabilities),
                            max_response_body=8 << 20)
            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            signal.signal(signal.SIGINT, lambda *_: stop.set())
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            refresher = capabilities.start_background_refresh(stop, interval_seconds=35.0)
            try:
                stop.wait()
            finally:
                server.shutdown(); server.server_close(); worker.join(5); refresher.join(2)
    finally:
        dom.close(); evd.close()


def _delegations(raw):
    import json
    from miaoqia.domain_intelligence.application.read_transport import RIGHTS_OPERATIONS

    return parse_delegations(json.loads(raw), RIGHTS_OPERATIONS)


def main() -> None:
    if os.environ.get("MIAOQIA_DATA_API_LISTENER") == "1" and sys.argv[1:] in (["--role", "data-api"], ["--role=data-api"]):
        serve()
    else:
        runtime.main("data", modules())
