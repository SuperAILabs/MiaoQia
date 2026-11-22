import { useEffect, useState } from "react";
import { api, type ApiResult, type EvidenceView } from "@miaoqia/api";
import { KeyValueList, PageFrame, StateBadge, StatusPanel, type KeyValueItem } from "@miaoqia/ui";
import { AppLink, FailurePage, LoadingPage } from "../shared";

function HighlightedContext({ context, snippet }: { context: string; snippet?: string }) {
  if (!snippet) return <p className="evidence-context-text">{context}</p>;
  const idx = context.indexOf(snippet);
  if (idx < 0) return <p className="evidence-context-text">{context}</p>;
  return (
    <p className="evidence-context-text">
      {context.slice(0, idx)}
      <mark className="evidence-highlight">{context.slice(idx, idx + snippet.length)}</mark>
      {context.slice(idx + snippet.length)}
    </p>
  );
}

function parseLocatorItems(rawLocator?: string): KeyValueItem[] {
  if (!rawLocator) return [];
  try {
    const parsed = JSON.parse(rawLocator) as Record<string, unknown>;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const items: KeyValueItem[] = [];
      if (parsed.block !== undefined) items.push({ label: "文档块", value: `Block #${parsed.block}` });
      if (parsed.block_end !== undefined) items.push({ label: "结束块", value: `Block #${parsed.block_end}` });
      if (parsed.row !== undefined && parsed.col !== undefined) {
        items.push({ label: "表格单元格", value: `第 ${Number(parsed.row) + 1} 行 · 第 ${Number(parsed.col) + 1} 列` });
      }
      if (parsed.char_start !== undefined && parsed.char_end !== undefined) {
        items.push({ label: "字符区间", value: `${parsed.char_start} – ${parsed.char_end}` });
      }
      if (items.length > 0) return items;
    }
  } catch {
    // Non-JSON locator string falls through cleanly
  }
  return [{ label: "原文定位", value: rawLocator }];
}

export function EvidencePage({ evidenceId }: { evidenceId: string }) {
  const [result, setResult] = useState<ApiResult<EvidenceView> | null>(null);
  useEffect(() => {
    setResult(null);
    void api.getEvidence(evidenceId).then(setResult);
  }, [evidenceId]);

  if (result === null) return <LoadingPage title="读取证据" />;
  if (!result.ok) return <FailurePage error={result.error} />;

  const evidence = result.data;
  const displayTone =
    evidence.retracted || evidence.display_level === "none"
      ? "danger"
      : evidence.display_level === "citation_only"
        ? "warn"
        : "good";
  const displayLabel =
    evidence.display_level === "full_text"
      ? "全文开放"
      : evidence.display_level === "excerpt"
        ? "摘录开放"
        : evidence.display_level === "citation_only"
          ? "仅限引用"
          : "不可展示";

  const metaItems: KeyValueItem[] = [
    { label: "证据类型", value: evidence.kind || "—" },
    { label: "来源名称", value: evidence.source.title ?? evidence.source.name ?? "来源未命名" },
    ...(evidence.object_id
      ? [{ label: "关联对象", value: <AppLink href={`/objects/${encodeURIComponent(evidence.object_id)}`}>{evidence.object_id}</AppLink> }]
      : []),
    ...(evidence.record_key ? [{ label: "记录字段", value: evidence.record_key }] : []),
    ...parseLocatorItems(evidence.locator),
    ...(evidence.source.url && evidence.source.reachable && /^https?:\/\//i.test(evidence.source.url)
      ? [{ label: "原始来源", value: <a href={evidence.source.url} target="_blank" rel="noreferrer">{evidence.source.url}</a> }]
      : evidence.source.url
        ? [{ label: "原始来源", value: evidence.source.url }]
        : []),
  ];

  return (
    <PageFrame title="原文证据核验" eyebrow={evidenceId}>
      <div className="evidence-meta">
        <StateBadge tone={displayTone}>{displayLabel}</StateBadge>
        {evidence.metadata_only ? <StateBadge tone="warn">仅元数据</StateBadge> : null}
        {evidence.retracted ? <StateBadge tone="danger">已撤回</StateBadge> : null}
        <span>{evidence.source.title ?? evidence.source.name ?? "来源未命名"}</span>
      </div>

      {evidence.retracted ? (
        <StatusPanel kind="unavailable" detail="这份原文已经撤回，只保留撤回状态与来源信息，不展示正文内容。" />
      ) : evidence.display_level === "none" ? (
        <StatusPanel
          kind="forbidden"
          detail={`当前来源权利不允许展示内容${evidence.reason_code ? `（${evidence.reason_code}）` : ""}。`}
        />
      ) : (
        <article className="evidence-body">
          {evidence.display_level === "citation_only" ? (
            <div className="inline-notice">
              <StateBadge tone="warn">仅引用授权</StateBadge>
              <span className="muted">当前来源权利仅允许展示定位与引用元数据，不返回摘录正文。</span>
            </div>
          ) : (
            <div className="quote-callout">
              <div className="eyebrow">命中原文摘录</div>
              <blockquote className="evidence-quote">
                <mark className="evidence-highlight">
                  {evidence.snippet ?? evidence.record_value ?? "未提供摘录内容"}
                </mark>
              </blockquote>
            </div>
          )}

          {evidence.context && evidence.display_level !== "citation_only" ? (
            <div className="evidence-context-box">
              <div className="eyebrow">上下文片段</div>
              <HighlightedContext context={evidence.context} snippet={evidence.snippet} />
            </div>
          ) : null}

          <div className="evidence-meta-section">
            <div className="eyebrow">溯源与定位</div>
            <KeyValueList items={metaItems} />
          </div>
        </article>
      )}
    </PageFrame>
  );
}
