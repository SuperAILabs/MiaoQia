"""项目补物化命令的部署单元本地装配。"""
import argparse
import json
import os
import sys

from miaoqia import evidence
from miaoqia.domain_intelligence.api import NAME
from miaoqia.domain_intelligence.application.backfill import backfill, relink_pending_notices
from miaoqia.kernel import db, reqctx
from miaoqia.kernel.runtime import env_key


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mq-project-backfill")
    parser.add_argument("notice_ids", nargs="*", help="显式指定当前固定版本的ntc_标识；单次至多100个")
    parser.add_argument("--relink-pending", action="store_true", help="按当前项目聚合规则重评估所有待归属公告")
    parser.add_argument("--batch-size", type=int, default=250, help="重评估批大小（1..500）")
    parser.add_argument("--limit", type=int, default=0, help="最多扫描公告数（0表示全量扫描）")
    parser.add_argument("--after", default="", help="断点起始公告标识（ntc_...）")
    args = parser.parse_args(argv)
    if args.relink_pending and args.notice_ids:
        parser.error("--relink-pending 不能与显式 notice_ids 同时使用")
    if not args.relink_pending and not args.notice_ids:
        parser.error("必须指定 notice_ids 或 --relink-pending")
    dom_dsn, evd_dsn = os.environ.get(env_key(NAME, "DB_DSN")), os.environ.get(env_key("evidence", "DB_DSN"))
    if not dom_dsn or not evd_dsn:
        print("未配置MIAOQIA_DOMAIN_INTELLIGENCE_DB_DSN或MIAOQIA_EVIDENCE_DB_DSN", file=sys.stderr)
        return 2
    database, reader = db.Database(dom_dsn), evidence.extractions(evd_dsn)
    try:
        with reqctx.use(reqctx.service(NAME)):
            if args.relink_pending:
                results = relink_pending_notices(
                    database, reader, batch_size=args.batch_size, limit=args.limit, after=args.after,
                )
            else:
                results = backfill(database, reader, args.notice_ids)
        print(json.dumps(results, ensure_ascii=False))
        return 0
    finally:
        reader.close()
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
