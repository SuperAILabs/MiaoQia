import type { MouseEvent, ReactNode } from "react";
import type { ApiFailure } from "@miaoqia/api";
import { statusCopy } from "@miaoqia/copy";
import { KeyValueList, PageFrame, StateBadge, StatusPanel, type KeyValueItem } from "@miaoqia/ui";

export function navigate(path: string) {
  window.history.pushState({}, "", path);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export function AppLink({
  href,
  className,
  children,
}: {
  href: string;
  className?: string;
  children: ReactNode;
}) {
  const onClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    if (!href.startsWith("/")) return;
    event.preventDefault();
    navigate(href);
  };
  return (
    <a href={href} className={className} onClick={onClick}>
      {children}
    </a>
  );
}

export function formatDateTime(value?: string | null): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleString("zh-CN");
}

export function formatAmount(amount?: { value?: string | number; currency?: string } | null): string | null {
  if (!amount || amount.value === undefined || amount.value === null || amount.value === "") return null;
  const num = Number(amount.value);
  const currency = amount.currency || "CNY";
  if (Number.isFinite(num) && currency === "CNY" && Math.abs(num) >= 10000) {
    const wan = (num / 10000).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
    return `${wan} 万元（${num.toLocaleString("zh-CN")} 元）`;
  }
  return `${Number.isFinite(num) ? num.toLocaleString("zh-CN") : amount.value} ${currency}`;
}

export function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

export function asString(value: unknown): string | undefined {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? trimmed : undefined;
  }
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return undefined;
}

export function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

const FIELD_LABELS: Record<string, string> = {
  id: "标识",
  title: "标题",
  name: "名称",
  name_raw: "原文名称",
  notice_type: "公告类型",
  project_code: "项目编号",
  lot_key: "标包",
  stage: "阶段",
  status: "状态",
  state: "状态",
  disposition: "处置建议",
  score: "评分",
  buyer: "采购人",
  winner: "中标方",
  bidder: "投标/中标人",
  supplier: "供应商",
  amount: "金额",
  price: "报价",
  budget: "预算",
  award_amount: "中标汇总金额",
  location: "区域",
  region: "区域",
  categories: "品类",
  observed_at: "观测时间",
  published_at: "发布时间",
  evaluated_at: "求值时间",
  created_at: "创建时间",
  evidence_ref: "证据引用",
  source_id: "来源",
  source_key: "来源键",
  count: "数量",
  total: "总计",
  succeeded: "成功",
  failed: "失败",
  no_change: "无变化",
  unprocessed: "未处理",
  sample_count: "样本数",
  signal_count: "信号数",
  matched: "命中数",
  excluded: "排除数",
  unknown_count: "未知项",
  reasons: "理由",
  summary: "摘要",
  value: "数值",
  currency: "币种",
  raw: "原文",
  uscc: "统一社会信用代码",
  version: "版本",
};

export function labelForKey(key: string): string {
  return FIELD_LABELS[key] ?? key.replace(/_/g, " ");
}

function renderValue(value: unknown, depth = 0): ReactNode {
  if (value === null || value === undefined || value === "") return <span className="muted">未知</span>;
  if (typeof value === "boolean") return <StateBadge tone={value ? "good" : "neutral"}>{value ? "是" : "否"}</StateBadge>;
  if (typeof value === "number") return value.toLocaleString("zh-CN");
  if (typeof value === "string") {
    if (/^ev_[0-9A-HJKMNP-TV-Z]{26}$/.test(value)) {
      return <AppLink href={`/evidence/${encodeURIComponent(value)}`}>{value}</AppLink>;
    }
    if (/^(pp|org)_[0-9A-HJKMNP-TV-Z]{26}$/.test(value)) {
      return <AppLink href={`/objects/${encodeURIComponent(value)}`}>{value}</AppLink>;
    }
    if (/^rsc_[0-9A-HJKMNP-TV-Z]{26}$/.test(value)) {
      return <AppLink href={`/research/${encodeURIComponent(value)}`}>{value}</AppLink>;
    }
    if (/^asm_[0-9A-HJKMNP-TV-Z]{26}$/.test(value)) {
      return <AppLink href={`/assessments/${encodeURIComponent(value)}`}>{value}</AppLink>;
    }
    if (value in statusCopy) {
      return statusCopy[value];
    }
    return value;
  }
  if (Array.isArray(value)) {
    if (value.length === 0) return <span className="muted">暂无</span>;
    if (value.every((entry) => typeof entry === "string" || typeof entry === "number")) {
      return (
        <div className="tag-list">
          {value.map((entry, idx) => (
            <StateBadge key={`${entry}-${idx}`}>{String(entry)}</StateBadge>
          ))}
        </div>
      );
    }
    if (depth >= 2) return <span className="muted">{value.length} 项记录</span>;
    return (
      <div className="nested-list">
        {value.map((entry, idx) => (
          <div className="nested-card" key={idx}>
            {renderValue(entry, depth + 1)}
          </div>
        ))}
      </div>
    );
  }
  const rec = asRecord(value);
  if (rec) {
    // Common typed field shapes: {value, currency}, {name_raw}, {value, prov}
    if (typeof rec.value === "string" && typeof rec.currency === "string") {
      return formatAmount({ value: rec.value, currency: rec.currency }) ?? rec.value;
    }
    if (typeof rec.name_raw === "string") {
      const prov = asRecord(rec.prov);
      const ev = asString(prov?.evidence_ref);
      return (
        <span className="inline-fact">
          <span>{rec.name_raw}</span>
          {typeof rec.uscc === "string" ? <StateBadge>{rec.uscc}</StateBadge> : null}
          {ev ? <AppLink className="evidence-chip" href={`/evidence/${encodeURIComponent(ev)}`}>证据</AppLink> : null}
        </span>
      );
    }
    if (typeof rec.value === "string" && asRecord(rec.prov)) {
      const ev = asString(asRecord(rec.prov)?.evidence_ref);
      return (
        <span className="inline-fact">
          <span>{rec.value}</span>
          {ev ? <AppLink className="evidence-chip" href={`/evidence/${encodeURIComponent(ev)}`}>证据</AppLink> : null}
        </span>
      );
    }
    if (depth >= 2) {
      const pairs = Object.entries(rec)
        .filter(([k]) => k !== "prov")
        .slice(0, 4)
        .map(([k, v]) => `${labelForKey(k)}：${asString(v) ?? "…"}`);
      return pairs.join(" · ") || "—";
    }
    return <StructuredRecordView record={rec} depth={depth + 1} compact />;
  }
  return String(value);
}

export function StructuredRecordView({
  record,
  depth = 0,
  compact = false,
  omitKeys = [],
}: {
  record: Record<string, unknown>;
  depth?: number;
  compact?: boolean;
  omitKeys?: string[];
}) {
  const hidden = new Set(["prov", ...omitKeys]);
  const items: KeyValueItem[] = Object.entries(record)
    .filter(([key, val]) => !hidden.has(key) && val !== undefined)
    .map(([key, val]) => ({
      label: labelForKey(key),
      value: renderValue(val, depth),
    }));
  if (items.length === 0) return <span className="muted">暂无可展示字段</span>;
  return <KeyValueList items={items} compact={compact} />;
}

export function LoadingPage({ title, compact = false }: { title: string; compact?: boolean }) {
  return compact ? <div className="loading">{title}…</div> : <PageFrame title={title}><div className="loading">正在读取…</div></PageFrame>;
}

export function EmptyState({ title, body, action }: { title: string; body: string; action?: ReactNode }) {
  return (
    <section className="empty-state">
      <h2>{title}</h2>
      <p>{body}</p>
      {action ? <div className="status-action">{action}</div> : null}
    </section>
  );
}

export function InfoCard({ title, body }: { title: string; body: string }) {
  return (
    <article className="info-card">
      <h3>{title}</h3>
      <p>{body}</p>
    </article>
  );
}

export function FailurePage({ error, compact = false }: { error: ApiFailure; compact?: boolean }) {
  const action =
    error.kind === "unauthenticated" ? (
      <a href={`/auth/login?return_to=${encodeURIComponent(window.location.pathname + window.location.search)}`}>登录</a>
    ) : (
      <button type="button" onClick={() => window.location.reload()}>
        重试
      </button>
    );
  const detail = error.problem.detail || error.problem.title;
  return compact ? (
    <StatusPanel kind={error.kind} detail={detail} action={action} />
  ) : (
    <PageFrame title="无法读取">
      <StatusPanel kind={error.kind} detail={detail} action={action} />
    </PageFrame>
  );
}
