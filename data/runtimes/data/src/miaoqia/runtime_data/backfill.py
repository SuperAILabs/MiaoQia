"""项目补物化命令的部署单元本地装配。"""
import argparse
import json
import os
import sys

from miaoqia import evidence
from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.backfill import (
    backfill,
    consolidate_split_projects,
    refresh_current_notices,
    refresh_projects,
    relink_pending_notices,
    retract_orphan_projects,
    split_multi_cluster_projects,
)
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mq-project-backfill")
    parser.add_argument("notice_ids", nargs="*", help="显式指定当前固定版本的ntc_标识；单次至多100个")
    parser.add_argument("--relink-pending", action="store_true", help="按当前项目聚合规则重评估所有待归属公告")
    parser.add_argument("--force-recheck", action="store_true", help="仅用于--relink-pending：忽略当前规则版本历史pending记录并强制重评估")
    parser.add_argument("--mint-singleton-optional-buyer", action="store_true", help="仅用于--relink-pending：为残余单条有效公告补建无采购人兜底pp_项目（两段式第二轮使用）")
    parser.add_argument("--refresh-projects", action="store_true", help="按当前规则无Token重评估已有pp_项目阶段、主标题和成员版本")
    parser.add_argument("--refresh-current-notices", action="store_true", help="按当前dom_fact_versions零Token刷新dom_proc_notices_current")
    parser.add_argument("--consolidate-splits", action="store_true", help="按簇内同源同范围同项目规则无Token合并分裂pp_项目")
    parser.add_argument("--split-multi-cluster-projects", action="store_true", help="将跨多个pcl_簇的存量pp_项目按簇无Token拆分为独立pp_项目")
    parser.add_argument("--retract-orphan-projects", action="store_true", help="按只增撤回规则清理零成员孤儿pp_项目")
    parser.add_argument("--dry-run", action="store_true", help="仅预演统计，不落库（用于--consolidate-splits / --retract-orphan-projects）")
    parser.add_argument("--batch-size", type=int, default=250, help="批大小")
    parser.add_argument("--limit", type=int, default=0, help="最多扫描条数（0表示全量扫描）")
    parser.add_argument("--after", default="", help="断点起始标识")
    parser.add_argument("--categories", default="", help="仅用于--refresh-current-notices：逗号分隔品类过滤")
    parser.add_argument("--emit-search-refresh", action="store_true", help="仅用于--refresh-current-notices：仅为字段发生变化的公告补发OpenSearch投影刷新事件")
    args = parser.parse_args(argv)
    if (args.categories or args.emit_search_refresh) and not args.refresh_current_notices:
        parser.error("--categories / --emit-search-refresh 仅能与 --refresh-current-notices 联合使用")
    if (args.force_recheck or args.mint_singleton_optional_buyer) and not args.relink_pending:
        parser.error("--force-recheck / --mint-singleton-optional-buyer 仅能与 --relink-pending 联合使用")
    mode_count = sum(
        bool(x) for x in (
            args.relink_pending,
            args.refresh_projects,
            args.refresh_current_notices,
            args.consolidate_splits,
            args.split_multi_cluster_projects,
            args.retract_orphan_projects,
            args.notice_ids,
        )
    )
    if mode_count != 1:
        parser.error("必须且只能指定一种模式：notice_ids、--relink-pending、--refresh-projects、--refresh-current-notices、--consolidate-splits 或 --retract-orphan-projects")
    dom_dsn = os.environ.get(env_key(NAME, "DB_DSN"))
    evd_dsn = os.environ.get(env_key("evidence", "DB_DSN"))
    needs_evd = not (args.refresh_current_notices or args.retract_orphan_projects)
    if not dom_dsn or (needs_evd and not evd_dsn):
        print("未配置MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN或MIAOQIA_EVIDENCE_DB_DSN", file=sys.stderr)
        return 2
    database = db.Database(dom_dsn)
    reader = evidence.extractions(evd_dsn) if needs_evd else None
    try:
        with reqctx.use(reqctx.service(NAME)):
            if args.relink_pending:
                results = relink_pending_notices(
                    database,
                    reader,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    force_recheck=args.force_recheck,
                    mint_singleton_optional_buyer=args.mint_singleton_optional_buyer,
                )
            elif args.refresh_projects:
                results = refresh_projects(
                    database, reader, batch_size=args.batch_size, limit=args.limit, after=args.after,
                )
            elif args.refresh_current_notices:
                cats = [c.strip() for c in args.categories.split(",") if c.strip()] if args.categories else None
                results = refresh_current_notices(
                    database,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    categories=cats,
                    emit_search_refresh=args.emit_search_refresh,
                )
            elif args.consolidate_splits:
                results = consolidate_split_projects(
                    database,
                    reader,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    dry_run=args.dry_run,
                )
            elif args.split_multi_cluster_projects:
                results = split_multi_cluster_projects(
                    database,
                    reader,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    dry_run=args.dry_run,
                )
            elif args.retract_orphan_projects:
                results = retract_orphan_projects(
                    database,
                    batch_size=args.batch_size,
                    limit=args.limit,
                    after=args.after,
                    dry_run=args.dry_run,
                )
            else:
                results = backfill(database, reader, args.notice_ids)
        print(json.dumps(results, ensure_ascii=False))
        return 0
    finally:
        if reader is not None:
            reader.close()
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
