import { useEffect, useState } from "react";
import { api, type ApiResult, type ObjectPage, type ObjectSection } from "@miaoqia/api";
import { dispositionCopy, objectSectionCopy, statusCopy } from "@miaoqia/copy";
import { KeyValueList, PageFrame, SectionTabs, StateBadge, StatusPanel } from "@miaoqia/ui";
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

export function ObjectPageView({ objectId, signalId }: { objectId: string; signalId?: string }) {
  const [page, setPage] = useState<ApiResult<ObjectPage> | null>(null);
  const [activeSection, setActiveSection] = useState<string>("overview");
  const [view, setView] = useState<"current" | "signal_time">("current");
  const [section, setSection] = useState<ApiResult<ObjectSection> | null>(null);

  useEffect(() => {
    setPage(null);
    setActiveSection("overview");
    setView("current");
    void api.getObject(objectId, signalId, "current").then((res) => {
      setPage(res);
      if (res.ok && res.data.sections.length > 0 && !res.data.sections.includes("overview")) {
        setActiveSection(res.data.sections[0]);
      }
    });
  }, [objectId, signalId]);

  useEffect(() => {
    setSection(null);
    void api.getObjectSection(objectId, activeSection, signalId, view).then(setSection);
  }, [objectId, activeSection, signalId, view]);

  if (page === null) return <LoadingPage title="读取对象页" />;
  if (!page.ok) return <FailurePage error={page.error} />;

  const objectName = String(page.data.object.name ?? page.data.object.id ?? objectId);
  const sections = page.data.sections.length > 0 ? page.data.sections : ["overview"];
  const tabs = sections.map((id) => ({ id, label: objectSectionCopy[id] ?? id }));
  const hasSignalContext = Boolean(page.data.signal_context);

  return (
    <PageFrame title={objectName} eyebrow={`对象 ${objectId}`}>
      <div className="object-header">
        <div className="inline-actions">
          <StateBadge tone={view === "current" ? "good" : "warn"}>
            {view === "current" ? "当前视角" : "信号判断时视角"}
          </StateBadge>
          {page.data.object.type ? <StateBadge>{String(page.data.object.type)}</StateBadge> : null}
          <span className="muted">
            {hasSignalContext ? "来自信号 · 支持切换视角对比" : "公共事实"}
          </span>
        </div>
        {hasSignalContext ? (
          <div className="view-toggle" role="group" aria-label="视角切换">
            <button
              type="button"
              className={`secondary-button compact-btn ${view === "current" ? "toggle-active" : ""}`}
              onClick={() => setView("current")}
            >
              当前视角
            </button>
            <button
              type="button"
              className={`secondary-button compact-btn ${view === "signal_time" ? "toggle-active" : ""}`}
              onClick={() => setView("signal_time")}
            >
              信号判断时
            </button>
          </div>
        ) : null}
      </div>

      {page.data.signal_context_unavailable ? (
        <StatusPanel kind="unavailable" detail="信号上下文暂时不可用，公共对象内容仍可查看。" />
      ) : null}

      <SectionTabs
        tabs={tabs}
        activeId={activeSection}
        onSelect={setActiveSection}
        ariaLabel="对象分区"
      />

      <section className="detail-panel section-panel">
        <ObjectSectionView section={section} signalId={signalId} />
      </section>

      <p className="muted section-footnote">
        每个字段按来源权利与数据状态展示；未接入、历史视角不可用或未知状态均如实保留，不会被渲染为空事实。
      </p>
    </PageFrame>
  );
}

function ObjectSectionView({ section, signalId }: { section: ApiResult<ObjectSection> | null; signalId?: string }) {
  if (section === null) return <LoadingPage title="读取对象分区" compact />;
  if (!section.ok) return <FailurePage error={section.error} compact />;
  if (section.data.status === "empty") {
    return <EmptyState title="暂无对象记录" body="当前分区没有可显示的记录。" />;
  }
  if (section.data.status !== "ok") {
    const label = statusCopy[section.data.status] ?? section.data.status;
    return (
      <StatusPanel
        kind="unavailable"
        detail={`该分区状态：${label}${section.data.reason_code ? `（${section.data.reason_code}）` : ""}`}
      />
    );
  }
  if (section.data.items.length === 0) {
    return <EmptyState title="暂无对象记录" body="当前分区没有可显示的记录。" />;
  }

  return (
    <div className="section-list">
      <div className="section-meta-bar">
        <StateBadge tone="good">{objectSectionCopy[section.data.section] ?? section.data.section}</StateBadge>
        <span className="muted">
          {section.data.items.length} 条记录
          {section.data.as_of ? ` · 数据截至 ${formatDateTime(section.data.as_of)}` : ""}
        </span>
      </div>
      {section.data.section === "lots" ? (
        <LotsSection items={section.data.items} />
      ) : section.data.section === "notices" ? (
        <NoticesSection items={section.data.items} signalId={signalId} />
      ) : section.data.section === "signals" ? (
        <LinkedSignalsSection items={section.data.items} />
      ) : (
        section.data.items.map((item, index) => (
          <article className="record-card" key={asString(item.id) ?? index}>
            {asString(item.title ?? item.name) ? <h3>{asString(item.title ?? item.name)}</h3> : null}
            <StructuredRecordView record={item} omitKeys={["title", "name"]} />
          </article>
        ))
      )}
    </div>
  );
}

function LotsSection({ items }: { items: Array<Record<string, unknown>> }) {
  return (
    <div className="section-list">
      {items.map((lot, idx) => {
        const lotKey = asString(lot.lot_key) ?? String(idx + 1);
        const bidResults = asArray(lot.bid_results).map(asRecord).filter((x): x is Record<string, unknown> => x !== null);
        const budget = asRecord(lot.budget);
        return (
          <article className="record-card" key={`${lotKey}-${idx}`}>
            <div className="card-heading">
              <h3>标包 {lotKey}</h3>
              {budget ? <StateBadge>{formatAmount(budget) ?? "预算未公布"}</StateBadge> : null}
            </div>
            {bidResults.length > 0 ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>阶段</th>
                      <th>主体</th>
                      <th>角色/名次</th>
                      <th>报价</th>
                      <th>证据</th>
                    </tr>
                  </thead>
                  <tbody>
                    {bidResults.map((br, bIdx) => {
                      const bidder = asRecord(br.bidder);
                      const bidderName = asString(bidder?.name_raw ?? bidder?.name ?? br.winner_name) ?? "未识别";
                      const prov = asRecord(bidder?.prov);
                      const evRef = asString(prov?.evidence_ref ?? br.evidence_ref);
                      const price = asRecord(br.price);
                      const stage = asString(br.stage) ?? "—";
                      return (
                        <tr key={asString(br.id) ?? bIdx}>
                          <td><StateBadge>{stage}</StateBadge></td>
                          <td>
                            <strong>{bidderName}</strong>
                            {asString(bidder?.uscc) ? <div className="muted">{asString(bidder?.uscc)}</div> : null}
                          </td>
                          <td>
                            {br.is_winner === true ? (
                              <StateBadge tone="good">中标</StateBadge>
                            ) : asString(br.result_kind) === "framework_shortlist" ? (
                              <StateBadge tone="neutral">框架入围</StateBadge>
                            ) : br.rank !== undefined ? (
                              <StateBadge>第 {String(br.rank)} 名</StateBadge>
                            ) : (
                              <span className="muted">—</span>
                            )}
                          </td>
                          <td>{formatAmount(price) ?? <span className="muted">未公布</span>}</td>
                          <td>
                            {evRef ? (
                              <AppLink href={`/evidence/${encodeURIComponent(evRef)}`}>查看原文</AppLink>
                            ) : (
                              <span className="muted">—</span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <StructuredRecordView record={lot} omitKeys={["lot_key", "bid_results", "budget"]} />
            )}
          </article>
        );
      })}
    </div>
  );
}

function NoticesSection({ items, signalId }: { items: Array<Record<string, unknown>>; signalId?: string }) {
  return (
    <div className="section-list">
      {items.map((notice, idx) => {
        const noticeId = asString(notice.id ?? notice.notice_id);
        const version = asString(notice.version) ?? "1";
        const titleRec = asRecord(notice.title);
        const title = asString(titleRec?.value ?? notice.title) ?? noticeId ?? `公告 #${idx + 1}`;
        const noticeType = asString(notice.notice_type);
        const researchQuery = noticeId
          ? `/research?notice=${encodeURIComponent(noticeId)}&version=${encodeURIComponent(version)}${signalId ? `&signal=${encodeURIComponent(signalId)}` : ""}`
          : null;
        return (
          <article className="record-card" key={noticeId ?? idx}>
            <div className="card-heading">
              <div className="inline-actions">
                {noticeType ? <StateBadge tone={noticeType === "award" ? "good" : "neutral"}>{noticeType}</StateBadge> : null}
                {noticeId ? <span className="muted">{noticeId} · v{version}</span> : null}
              </div>
              {researchQuery && noticeType === "award" ? (
                <AppLink className="secondary-button compact-btn" href={researchQuery}>
                  发起 A02 研究
                </AppLink>
              ) : null}
            </div>
            <h3>{title}</h3>
            <KeyValueList
              compact
              items={[
                ...(asString(notice.observed_at) ? [{ label: "观测时间", value: formatDateTime(asString(notice.observed_at)) }] : []),
                ...(asString(asRecord(notice.buyer)?.name_raw ?? notice.buyer)
                  ? [{ label: "采购人", value: asString(asRecord(notice.buyer)?.name_raw ?? notice.buyer) }]
                  : []),
              ]}
            />
          </article>
        );
      })}
    </div>
  );
}

function LinkedSignalsSection({ items }: { items: Array<Record<string, unknown>> }) {
  return (
    <div className="section-list">
      {items.map((sig, idx) => {
        const id = asString(sig.id ?? sig.signal_id);
        const objectiveId = asString(sig.objective_id);
        const dispKey = asString(sig.disposition) ?? "";
        const disp = dispositionCopy[dispKey] ?? { label: dispKey || "信号", tone: "neutral" as const };
        return (
          <article className="record-card" key={id ?? idx}>
            <div className="card-heading">
              <StateBadge tone={disp.tone}>{disp.label}</StateBadge>
              {id && objectiveId ? (
                <AppLink href={`/signals/${encodeURIComponent(objectiveId)}/s/${encodeURIComponent(id)}`}>查看信号</AppLink>
              ) : null}
            </div>
            <h3>{asString(sig.title) ?? id ?? "关联信号"}</h3>
            <StructuredRecordView record={sig} omitKeys={["title", "disposition"]} compact />
          </article>
        );
      })}
    </div>
  );
}
