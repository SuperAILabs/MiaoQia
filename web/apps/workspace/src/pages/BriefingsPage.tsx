import { useEffect, useState } from "react";
import { api, type ApiResult, type Briefing, type BriefingSummary } from "@miaoqia/api";
import { dispositionCopy } from "@miaoqia/copy";
import { PageFrame, StateBadge } from "@miaoqia/ui";
import {
  AppLink,
  asArray,
  asRecord,
  asString,
  EmptyState,
  FailurePage,
  formatAmount,
  formatDateTime,
  LoadingPage,
  StructuredRecordView,
} from "../shared";

export function BriefingsPage({ briefingId }: { briefingId?: string }) {
  const [list, setList] = useState<ApiResult<{ briefings: BriefingSummary[] }> | null>(null);
  const [detail, setDetail] = useState<ApiResult<Briefing> | null>(null);

  useEffect(() => {
    setList(null);
    void api.listBriefings().then(setList);
  }, []);

  useEffect(() => {
    setDetail(null);
    if (briefingId) void api.getBriefing(briefingId).then(setDetail);
  }, [briefingId]);

  if (list === null) return <LoadingPage title="读取简报历史" />;
  if (!list.ok) return <FailurePage error={list.error} />;

  return (
    <PageFrame title="今日简报 / 历史" eyebrow="channels">
      <div className="briefing-list">
        {list.data.briefings.length === 0 ? (
          <EmptyState title="还没有简报" body="首次组装后，简报会按周期出现在这里。" />
        ) : (
          list.data.briefings.map((briefing) => (
            <BriefingCard key={briefing.id} briefing={briefing} selected={briefing.id === briefingId} />
          ))
        )}
      </div>
      {briefingId && detail?.ok ? <BriefingDetail briefing={detail.data} /> : null}
      {briefingId && detail && !detail.ok ? <FailurePage error={detail.error} compact /> : null}
    </PageFrame>
  );
}

function BriefingCard({ briefing, selected }: { briefing: BriefingSummary; selected: boolean }) {
  return (
    <article className={`briefing-card ${selected ? "selected-card" : ""}`}>
      <div>
        <h2>{briefing.source}</h2>
        <p className="muted">
          周期 {formatDateTime(briefing.period.from)} – {formatDateTime(briefing.period.to)}
        </p>
      </div>
      <div className="inline-actions">
        {briefing.delayed ? <StateBadge tone="warn">延迟送达</StateBadge> : null}
        <StateBadge tone={briefing.partial ? "warn" : "good"}>
          {briefing.empty ? "空简报" : briefing.partial ? "部分成功" : "已组装"}
        </StateBadge>
        <AppLink className="secondary-button compact-btn" href={`/briefings/${encodeURIComponent(briefing.id)}`}>
          查看详情
        </AppLink>
      </div>
    </article>
  );
}

function BriefingDetail({ briefing }: { briefing: Briefing }) {
  return (
    <section className="detail-panel">
      <div className="card-heading">
        <div>
          <div className="eyebrow">简报详情 · 内容截至 {formatDateTime(briefing.content_as_of)}</div>
          <h2>{briefing.empty ? "本期没有新信号" : "本期简报内容"}</h2>
        </div>
        <StateBadge tone={briefing.partial ? "warn" : "good"}>
          {briefing.sections.length} 个分区
        </StateBadge>
      </div>

      {briefing.sections.length === 0 ? (
        <EmptyState title="本期无分区条目" body="本次组装周期内未命中可推送信号。" />
      ) : (
        <div className="section-list">
          {briefing.sections.map((rawSection, index) => (
            <BriefingSectionCard key={asString(rawSection.key) ?? index} section={rawSection} index={index} />
          ))}
        </div>
      )}

      {briefing.deliveries.length > 0 ? (
        <div className="delivery-block">
          <div className="eyebrow">投递记录</div>
          <div className="section-list">
            {briefing.deliveries.map((delivery, idx) => (
              <article className="record-card" key={asString(delivery.id) ?? idx}>
                <StructuredRecordView record={delivery} compact />
              </article>
            ))}
          </div>
        </div>
      ) : null}
    </section>
  );
}

function BriefingSectionCard({ section, index }: { section: Record<string, unknown>; index: number }) {
  const title = asString(section.title ?? section.name ?? section.key) ?? `分区 #${index + 1}`;
  const items = asArray(section.items ?? section.signals ?? section.entries)
    .map(asRecord)
    .filter((x): x is Record<string, unknown> => x !== null);
  const count = typeof section.count === "number" ? section.count : items.length;

  return (
    <article className="record-card">
      <div className="card-heading">
        <h3>{title}</h3>
        <StateBadge>{count} 条</StateBadge>
      </div>
      {items.length > 0 ? (
        <div className="section-list">
          {items.map((item, idx) => {
            const sigId = asString(item.signal_id ?? item.id);
            const objId = asString(item.objective_id);
            const procId = asString(item.procurement_project_id ?? item.object_id);
            const dispKey = asString(item.disposition) ?? "";
            const disp = dispKey ? dispositionCopy[dispKey] ?? { label: dispKey, tone: "neutral" as const } : null;
            const winner = asString(asRecord(item.winner)?.name ?? item.winner_name ?? item.winner);
            const amount = formatAmount(asRecord(item.amount));
            const reasons = asArray(item.reasons).map(asString).filter((x): x is string => Boolean(x));

            return (
              <div className="briefing-item-card" key={sigId ?? idx}>
                <div className="card-heading">
                  <strong>{asString(item.title ?? item.summary) ?? sigId ?? `条目 #${idx + 1}`}</strong>
                  {disp ? <StateBadge tone={disp.tone}>{disp.label}</StateBadge> : null}
                </div>
                {winner || amount ? (
                  <p className="muted">
                    {winner ? `中标方：${winner}` : ""}
                    {winner && amount ? " · " : ""}
                    {amount ? `金额：${amount}` : ""}
                  </p>
                ) : null}
                {reasons.length > 0 ? (
                  <div className="reason-list">
                    {reasons.map((r) => (
                      <span key={r}>{r}</span>
                    ))}
                  </div>
                ) : null}
                {!winner && !amount && reasons.length === 0 ? (
                  <StructuredRecordView
                    record={item}
                    compact
                    omitKeys={["title", "summary", "disposition", "signal_id", "objective_id", "procurement_project_id", "object_id"]}
                  />
                ) : null}
                {sigId || procId ? (
                  <div className="inline-actions item-links">
                    {sigId && objId ? (
                      <AppLink href={`/signals/${encodeURIComponent(objId)}/s/${encodeURIComponent(sigId)}`}>查看信号</AppLink>
                    ) : null}
                    {procId ? (
                      <AppLink href={`/objects/${encodeURIComponent(procId)}${sigId ? `?signal=${encodeURIComponent(sigId)}` : ""}`}>
                        查看对象与证据
                      </AppLink>
                    ) : null}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : (
        <StructuredRecordView record={section} compact omitKeys={["title", "name", "key", "count", "items", "signals", "entries"]} />
      )}
    </article>
  );
}
