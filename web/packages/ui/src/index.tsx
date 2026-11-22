import type { ReactNode } from "react";
import { problemCopy, type BadgeTone } from "@miaoqia/copy";

export function PageFrame({ title, eyebrow, children }: { title: string; eyebrow?: string; children: ReactNode }) {
  return (
    <main className="page-frame">
      {eyebrow ? <div className="eyebrow">{eyebrow}</div> : null}
      <h1>{title}</h1>
      {children}
    </main>
  );
}

export function StatusPanel({ kind, detail, action }: { kind: keyof typeof problemCopy; detail?: string; action?: ReactNode }) {
  const copy = problemCopy[kind];
  return (
    <section className={`status-panel status-${kind}`} role="status">
      <div className="status-icon">{kind === "unauthenticated" ? "↪" : kind === "forbidden" ? "⊘" : "…"}</div>
      <div>
        <h2>{copy.title}</h2>
        <p>{detail ?? copy.next}</p>
        {action ? <div className="status-action">{action}</div> : null}
      </div>
    </section>
  );
}

export function StateBadge({ children, tone = "neutral" }: { children: ReactNode; tone?: BadgeTone }) {
  return <span className={`state-badge state-${tone}`}>{children}</span>;
}

export type KeyValueItem = {
  label: string;
  value: ReactNode;
};

export function KeyValueList({ items, compact = false }: { items: KeyValueItem[]; compact?: boolean }) {
  if (items.length === 0) return null;
  return (
    <dl className={`kv-list ${compact ? "kv-compact" : ""}`}>
      {items.map((item) => (
        <div className="kv-row" key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

export type SectionTabItem = {
  id: string;
  label: string;
  count?: number;
};

export function SectionTabs({
  tabs,
  activeId,
  onSelect,
  ariaLabel = "分区切换",
}: {
  tabs: SectionTabItem[];
  activeId: string;
  onSelect: (id: string) => void;
  ariaLabel?: string;
}) {
  return (
    <div className="section-tabs" role="tablist" aria-label={ariaLabel}>
      {tabs.map((tab) => {
        const selected = tab.id === activeId;
        return (
          <button
            key={tab.id}
            type="button"
            role="tab"
            aria-selected={selected}
            className={`section-tab ${selected ? "active" : ""}`}
            onClick={() => onSelect(tab.id)}
          >
            <span>{tab.label}</span>
            {tab.count !== undefined ? <span className="tab-count">{tab.count}</span> : null}
          </button>
        );
      })}
    </div>
  );
}
