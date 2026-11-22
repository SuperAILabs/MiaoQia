import { useEffect, useState } from "react";
import {
  api,
  type ApiResult,
  type Objective,
  type SignalBatch,
  type SignalPage,
  type SignalRow,
  type TriageResult,
} from "@miaoqia/api";
import { dispositionCopy, statusCopy } from "@miaoqia/copy";
import { PageFrame, StateBadge } from "@miaoqia/ui";
import { AppLink, EmptyState, FailurePage, formatAmount, formatDateTime, labelForKey, LoadingPage } from "../shared";

export function SignalsLandingPage() {
  const [list, setList] = useState<ApiResult<{ objectives: Objective[] }> | null>(null);
  useEffect(() => {
    setList(null);
    void api.listObjectives().then(setList);
  }, []);

  if (list === null) return <LoadingPage title="读取目标列表" />;
  if (!list.ok) return <FailurePage error={list.error} />;

  const objectives = list.data.objectives;
  return (
    <PageFrame title="选择目标查看信号" eyebrow="信号收件箱">
      {objectives.length === 0 ? (
        <EmptyState
          title="还没有可用目标"
          body="请在设置中启用商业目标并激活策略后，再在这里查看信号收件箱。"
          action={<AppLink className="primary-button" href="/settings/objectives">前往目标与策略</AppLink>}
        />
      ) : (
        <div className="objective-list">
          {objectives.map((item) => (
            <AppLink className="objective-row" key={item.id} href={`/signals/${encodeURIComponent(item.id)}`}>
              <div>
                <strong>{item.template_id}</strong>
                <span className="muted">
                  目标 {item.id} · 单元 {item.org_unit_id} · 负责人 {item.owner}
                </span>
              </div>
              <div className="inline-actions">
                <StateBadge tone={item.state === "active" ? "good" : item.state === "disabled" ? "warn" : "neutral"}>
                  {item.state}
                </StateBadge>
                <span className="link-cta">进入信号 →</span>
              </div>
            </AppLink>
          ))}
        </div>
      )}
    </PageFrame>
  );
}

export function SignalsPage({ objectiveId, signalId }: { objectiveId: string; signalId?: string }) {
  const [result, setResult] = useState<ApiResult<SignalPage> | null>(null);
  const [detail, setDetail] = useState<ApiResult<SignalRow> | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [batch, setBatch] = useState<ApiResult<SignalBatch> | null>(null);
  const [batching, setBatching] = useState(false);

  useEffect(() => {
    setResult(null);
    setSelected(new Set());
    void api.listSignals(objectiveId).then(setResult);
  }, [objectiveId]);

  useEffect(() => {
    setDetail(null);
    if (signalId) void api.getSignal(signalId).then(setDetail);
  }, [signalId]);

  const toggle = (id: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const runBatch = (action: "relevant" | "irrelevant" | "dismiss") => {
    if (!result?.ok || selected.size === 0 || batching) return;
    const items = result.data.signals
      .filter((signal) => selected.has(signal.id))
      .map((signal) => ({
        signal_id: signal.id,
        seen_content_version: signal.content_version,
        state_version: signal.state_version,
        feedback_version: signal.feedback_version,
      }));
    setBatching(true);
    setBatch(null);
    void api
      .triageSignals(objectiveId, {
        action,
        items,
        ...(action === "irrelevant" ? { reasons: ["OTHER"], note: "工作台批量反馈", dismiss: true } : {}),
      })
      .then((next) => {
        setBatch(next);
        setBatching(false);
        setSelected(new Set());
        if (next.ok) void api.listSignals(objectiveId).then(setResult);
      });
  };

  if (result === null) return <LoadingPage title="读取信号收件箱" />;
  if (!result.ok) return <FailurePage error={result.error} />;

  return (
    <PageFrame title="信号收件箱" eyebrow={`目标 ${objectiveId}`}>
      <div className="toolbar">
        <StateBadge>{result.data.signals.length} 条</StateBadge>
        <span className="muted">按相关性排序 · 只显示当前成员可见目标</span>
        <AppLink className="secondary-button compact-btn" href="/signals">
          切换目标
        </AppLink>
        {result.data.viewer_can_feedback && selected.size > 0 ? (
          <div className="inline-actions">
            <button type="button" className="secondary-button compact-btn" disabled={batching} onClick={() => runBatch("relevant")}>
              批量标记相关 ({selected.size})
            </button>
            <button type="button" className="secondary-button compact-btn" disabled={batching} onClick={() => runBatch("irrelevant")}>
              批量不相关
            </button>
            <button type="button" className="secondary-button compact-btn" disabled={batching} onClick={() => runBatch("dismiss")}>
              批量忽略
            </button>
          </div>
        ) : null}
      </div>

      {batch?.ok ? <BatchSummaryBanner batch={batch.data} /> : batch && !batch.ok ? <FailurePage error={batch.error} compact /> : null}

      {result.data.signals.length === 0 ? (
        <EmptyState
          title="当前没有待处理信号"
          body="本期没有可展示的 A02 信号；如果数据来源尚未接入，会在这里明确标注状态。"
        />
      ) : (
        <div className="signal-list">
          {result.data.signals.map((signal) => (
            <SignalCard
              key={signal.id}
              signal={signal}
              canFeedback={result.data.viewer_can_feedback}
              selected={selected.has(signal.id)}
              onToggle={() => toggle(signal.id)}
            />
          ))}
        </div>
      )}

      {signalId && detail?.ok ? <SignalDetail signal={detail.data} /> : null}
      {signalId && detail && !detail.ok ? <FailurePage error={detail.error} compact /> : null}
    </PageFrame>
  );
}

function BatchSummaryBanner({ batch }: { batch: SignalBatch }) {
  const entries = Object.entries(batch.summary ?? {});
  return (
    <section className="batch-summary" role="status" aria-label="批量处理摘要">
      <div className="inline-actions">
        <StateBadge tone="good">批量作业已提交</StateBadge>
        <span className="muted">状态：{statusCopy[batch.state] ?? batch.state}</span>
      </div>
      {entries.length > 0 ? (
        <div className="counter-strip">
          {entries.map(([key, val]) => (
            <div className="counter-chip" key={key}>
              <span className="muted">{labelForKey(key)}</span>
              <strong>{typeof val === "number" ? val : String(val ?? "0")}</strong>
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}

function SignalCard({
  signal,
  canFeedback,
  selected,
  onToggle,
}: {
  signal: SignalRow;
  canFeedback: boolean;
  selected: boolean;
  onToggle: () => void;
}) {
  const objectId = signal.procurement_project_id;
  const [triage, setTriage] = useState<ApiResult<TriageResult> | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const disp = dispositionCopy[signal.disposition] ?? { label: signal.disposition, tone: "neutral" as const };
  const amountLabel = formatAmount(signal.amount);

  const submit = (feedbackResult: "relevant" | "irrelevant") => {
    if (!canFeedback || submitting) return;
    setSubmitting(true);
    setTriage(null);
    void api
      .triageSignal(signal.id, {
        operation_id: `web-${crypto.randomUUID()}`,
        action: "feedback",
        seen_content_version: signal.content_version,
        state_version: signal.state_version,
        feedback_version: signal.feedback_version,
        feedback: feedbackResult === "relevant" ? { result: feedbackResult } : { result: feedbackResult, reasons: ["OTHER"], note: "工作台反馈" },
        dismiss: feedbackResult === "irrelevant",
        channel: "web",
      })
      .then((next) => {
        setTriage(next);
        setSubmitting(false);
      });
  };

  return (
    <article className="signal-card">
      <div className="card-heading">
        <div className="inline-actions">
          <StateBadge tone={disp.tone}>{disp.label}</StateBadge>
          <StateBadge tone={signal.score >= 70 ? "good" : signal.score >= 40 ? "warn" : "neutral"}>
            分值 {signal.score}
          </StateBadge>
          {signal.needs_review ? <StateBadge tone="warn">需人工复核</StateBadge> : null}
          {signal.updated_recently ? <StateBadge tone="warn">近期更新</StateBadge> : null}
          {canFeedback ? (
            <label className="select-signal">
              <input type="checkbox" checked={selected} onChange={onToggle} /> 选择
            </label>
          ) : null}
        </div>
        <span className="muted">{formatDateTime(signal.created_at)}</span>
      </div>

      <h2>{signal.title}</h2>

      <div className="signal-facts-row">
        <span>
          <strong className="fact-label">采购人</strong> {signal.buyer?.name ?? "未公布"}
        </span>
        <span>
          <strong className="fact-label">中标方</strong> {signal.winner?.name ?? "未能识别"}
        </span>
        <span>
          <strong className="fact-label">金额</strong> {amountLabel ?? "未公布"}
        </span>
      </div>

      {signal.categories.length > 0 ? (
        <div className="tag-list category-pills">
          {signal.categories.map((cat) => (
            <StateBadge key={cat}>{cat}</StateBadge>
          ))}
        </div>
      ) : null}

      <div className="reason-list">
        {signal.reasons.map((reason) => (
          <span key={reason}>{reason}</span>
        ))}
        {signal.unknown_count > 0 ? <span className="unknown">未知项 {signal.unknown_count}</span> : null}
      </div>

      <div className="card-actions">
        <div className="inline-actions">
          {objectId ? (
            <AppLink className="secondary-button compact-btn" href={`/objects/${encodeURIComponent(objectId)}?signal=${encodeURIComponent(signal.id)}`}>
              查看对象与证据
            </AppLink>
          ) : (
            <span className="muted">对象尚未解析</span>
          )}
          <AppLink className="secondary-button compact-btn" href={`/research?signal=${encodeURIComponent(signal.id)}`}>
            发起 A02 研究
          </AppLink>
        </div>
        <span className="muted">按策略 v{signal.policy?.version ?? "?"} 判断</span>
      </div>

      {canFeedback ? (
        <div className="feedback-actions" aria-label="信号反馈">
          <button type="button" className="secondary-button compact-btn" disabled={submitting} onClick={() => submit("relevant")}>
            相关
          </button>
          <button type="button" className="secondary-button compact-btn" disabled={submitting} onClick={() => submit("irrelevant")}>
            不相关并忽略
          </button>
        </div>
      ) : (
        <span className="muted">当前成员没有反馈权限</span>
      )}

      {triage?.ok ? (
        <div className="save-result">
          <StateBadge tone="good">{triage.data.result === "succeeded" ? "反馈已保存" : "反馈无需变化"}</StateBadge>
        </div>
      ) : triage && !triage.ok ? (
        <FailurePage error={triage.error} compact />
      ) : null}
    </article>
  );
}

function SignalDetail({ signal }: { signal: SignalRow }) {
  return (
    <section className="detail-panel">
      <div className="eyebrow">信号详情</div>
      <h2>{signal.title}</h2>
      <p>{signal.reasons.join("；") || "暂无可显示的命中理由"}</p>
      <div className="metadata">
        求值时间 {formatDateTime(signal.evaluated_at)} · 发现 {formatDateTime(signal.created_at)}
      </div>
    </section>
  );
}
