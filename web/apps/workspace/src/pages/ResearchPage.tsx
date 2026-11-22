import { useEffect, useState } from "react";
import {
  api,
  type A02Citation,
  type ApiResult,
  type Assessment,
  type AssessmentDecision,
  type AssessmentDimension,
  type ResearchCase,
} from "@miaoqia/api";
import {
  assessmentDimensionCopy,
  assessmentStatusCopy,
  decisionActionCopy,
  recommendationCopy,
  researchRecommendationCopy,
  researchUnknownReasonCopy,
  researchUnknownTopicCopy,
  statusCopy,
} from "@miaoqia/copy";
import { KeyValueList, PageFrame, SectionTabs, StateBadge } from "@miaoqia/ui";
import {
  AppLink,
  EmptyState,
  FailurePage,
  formatAmount,
  formatDateTime,
  LoadingPage,
  navigate,
} from "../shared";

function formatLocator(loc: A02Citation["locator"]): string {
  const parts: string[] = [];
  if (loc.block !== undefined) {
    parts.push(loc.block_end !== undefined ? `Block #${loc.block}–#${loc.block_end}` : `Block #${loc.block}`);
  }
  if (loc.row !== undefined && loc.col !== undefined) {
    parts.push(`R${loc.row + 1}C${loc.col + 1}`);
  }
  if (loc.char_start !== undefined && loc.char_end !== undefined) {
    parts.push(`字符 ${loc.char_start}–${loc.char_end}`);
  }
  return parts.join(" · ") || "已定位";
}

export function ResearchWorkbenchPage({
  caseId,
  initialNoticeId,
  initialNoticeVersion,
  initialSignalId,
}: {
  caseId?: string;
  initialNoticeId?: string;
  initialNoticeVersion?: string;
  initialSignalId?: string;
}) {
  const [tab, setTab] = useState<"cases" | "assessments">("cases");
  const [casesList, setCasesList] = useState<ApiResult<{ items: ResearchCase[] }> | null>(null);
  const [selectedCase, setSelectedCase] = useState<ApiResult<ResearchCase> | null>(null);
  const [assessmentsList, setAssessmentsList] = useState<ApiResult<{ items: Assessment[] }> | null>(null);

  // Trigger A02 case form state
  const [orgUnitId, setOrgUnitId] = useState("root");
  const [noticeId, setNoticeId] = useState(initialNoticeId ?? "");
  const [noticeVersion, setNoticeVersion] = useState(initialNoticeVersion ?? "1");
  const [signalId, setSignalId] = useState(initialSignalId ?? "");
  const [useModel, setUseModel] = useState(false);
  const [forceRefresh, setForceRefresh] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createResult, setCreateResult] = useState<ApiResult<ResearchCase> | null>(null);

  useEffect(() => {
    if (initialNoticeId) setNoticeId(initialNoticeId);
    if (initialNoticeVersion) setNoticeVersion(initialNoticeVersion);
    if (initialSignalId) setSignalId(initialSignalId);
  }, [initialNoticeId, initialNoticeVersion, initialSignalId]);

  useEffect(() => {
    setCasesList(null);
    void api.listResearchCases(50).then(setCasesList);
  }, []);

  useEffect(() => {
    setSelectedCase(null);
    if (caseId) {
      setTab("cases");
      void api.getResearchCase(caseId).then(setSelectedCase);
    }
  }, [caseId]);

  useEffect(() => {
    if (tab === "assessments" && assessmentsList === null) {
      void api.listAssessments(50).then(setAssessmentsList);
    }
  }, [tab, assessmentsList]);

  const submitCreateCase = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmedNotice = noticeId.trim();
    const parsedVersion = Number(noticeVersion);
    if (!trimmedNotice || !Number.isInteger(parsedVersion) || parsedVersion < 1 || creating) return;
    setCreating(true);
    setCreateResult(null);
    void api
      .createResearchCase({
        org_unit_id: orgUnitId.trim() || "root",
        notice: { id: trimmedNotice, version: parsedVersion },
        ...(signalId.trim() ? { signal_id: signalId.trim() } : {}),
        ...(useModel ? { use_model: true } : {}),
        ...(forceRefresh ? { force_refresh: true } : {}),
      })
      .then((res) => {
        setCreateResult(res);
        setCreating(false);
        if (res.ok) {
          void api.listResearchCases(50).then(setCasesList);
          setSelectedCase(res);
          navigate(`/research/${encodeURIComponent(res.data.id)}`);
        }
      });
  };

  return (
    <PageFrame title="A02 研究与供货判断" eyebrow="research · assessment">
      <SectionTabs
        tabs={[
          { id: "cases", label: "A02 研究案例", count: casesList?.ok ? casesList.data.items.length : undefined },
          { id: "assessments", label: "AF-TENDER-SUPPLY 判断", count: assessmentsList?.ok ? assessmentsList.data.items.length : undefined },
        ]}
        activeId={tab}
        onSelect={(next) => setTab(next as "cases" | "assessments")}
        ariaLabel="研究与判断视图切换"
      />

      {tab === "cases" ? (
        <div className="workbench-layout">
          <aside className="workbench-sidebar" aria-label="研究案例与发起面板">
            <form className="panel-card form-card" onSubmit={submitCreateCase}>
              <div className="eyebrow">A02 中标公告研究</div>
              <h2>发起或复用研究</h2>
              <label className="form-field">
                <span>组织单元（org_unit_id）</span>
                <input type="text" value={orgUnitId} onChange={(e) => setOrgUnitId(e.target.value)} placeholder="root 或 unt_..." required />
              </label>
              <label className="form-field">
                <span>公告标识（ntc_...）</span>
                <input type="text" value={noticeId} onChange={(e) => setNoticeId(e.target.value)} placeholder="ntc_01..." required />
              </label>
              <label className="form-field">
                <span>固定版本（version）</span>
                <input type="number" min={1} value={noticeVersion} onChange={(e) => setNoticeVersion(e.target.value)} required />
              </label>
              <label className="form-field">
                <span>关联信号（可选 sig_...）</span>
                <input type="text" value={signalId} onChange={(e) => setSignalId(e.target.value)} placeholder="sig_01..." />
              </label>
              <label className="checkbox-row">
                <input type="checkbox" checked={useModel} onChange={(e) => setUseModel(e.target.checked)} />
                <span>请求受治理模型生成跟进核验建议（仅发送已核验名称）</span>
              </label>
              <label className="checkbox-row">
                <input type="checkbox" checked={forceRefresh} onChange={(e) => setForceRefresh(e.target.checked)} />
                <span>强制刷新（忽略同租户同版本复用）</span>
              </label>
              <button type="submit" className="primary-button" disabled={creating}>
                {creating ? "正在核验与归档…" : "发起 / 复用 A02 研究"}
              </button>
              {createResult && !createResult.ok ? <FailurePage error={createResult.error} compact /> : null}
            </form>

            <section className="panel-card">
              <div className="eyebrow">租户案例列表</div>
              {casesList === null ? (
                <LoadingPage title="读取研究案例" compact />
              ) : !casesList.ok ? (
                <FailurePage error={casesList.error} compact />
              ) : casesList.data.items.length === 0 ? (
                <p className="muted">当前租户还没有已持久化的 A02 研究案例。</p>
              ) : (
                <div className="objective-list">
                  {casesList.data.items.map((item) => (
                    <AppLink
                      key={item.id}
                      className={`objective-row ${item.id === caseId ? "selected" : ""}`}
                      href={`/research/${encodeURIComponent(item.id)}`}
                    >
                      <div>
                        <strong>{item.notice.id} · v{item.notice.version}</strong>
                        <span className="muted">
                          {item.id} · {formatDateTime(item.created_at)}
                        </span>
                      </div>
                      <StateBadge tone={item.status === "completed" ? "good" : "warn"}>
                        {statusCopy[item.status] ?? item.status}
                      </StateBadge>
                    </AppLink>
                  ))}
                </div>
              )}
            </section>
          </aside>

          <div className="workbench-main">
            {caseId ? (
              selectedCase === null ? (
                <LoadingPage title="读取研究报告" compact />
              ) : !selectedCase.ok ? (
                <FailurePage error={selectedCase.error} compact />
              ) : (
                <ResearchCaseDetail key={selectedCase.data.id} researchCase={selectedCase.data} />
              )
            ) : (
              <EmptyState
                title="选择或发起一条 A02 研究案例"
                body="每条研究均绑定到固定公告版本，严格区分已核验事实、公开中标历史、AI 建议与未知项，不虚构总包角色或供货窗口。"
              />
            )}
          </div>
        </div>
      ) : (
        <section className="detail-panel section-panel">
          <div className="eyebrow">AF-TENDER-SUPPLY 判断记录</div>
          {assessmentsList === null ? (
            <LoadingPage title="读取判断列表" compact />
          ) : !assessmentsList.ok ? (
            <FailurePage error={assessmentsList.error} compact />
          ) : assessmentsList.data.items.length === 0 ? (
            <EmptyState
              title="还没有供货判断记录"
              body="可先在左侧打开任意 A02 研究案例，直接基于已核验事实创建 AF-TENDER-SUPPLY 判断。"
            />
          ) : (
            <div className="objective-list">
              {assessmentsList.data.items.map((item) => {
                const rec = recommendationCopy[item.recommendation] ?? { label: item.recommendation, tone: "neutral" as const };
                const gate = assessmentStatusCopy[item.hard_gate_status] ?? { label: item.hard_gate_status, tone: "neutral" as const };
                return (
                  <AppLink
                    key={item.id}
                    className="objective-row"
                    href={`/assessments/${encodeURIComponent(item.id)}`}
                  >
                    <div>
                      <strong>{item.subject_id}</strong>
                      <span className="muted">
                        {item.id} · {item.framework_id} · 未知维度 {item.unknown_dimensions.length} 项 · {formatDateTime(item.created_at)}
                      </span>
                    </div>
                    <div className="inline-actions">
                      <StateBadge tone={gate.tone}>硬门槛：{gate.label}</StateBadge>
                      <StateBadge tone={rec.tone}>{rec.label}</StateBadge>
                      <StateBadge>{statusCopy[item.status] ?? item.status}</StateBadge>
                    </div>
                  </AppLink>
                );
              })}
            </div>
          )}
        </section>
      )}
    </PageFrame>
  );
}

function ResearchCaseDetail({ researchCase }: { researchCase: ResearchCase }) {
  const { report } = researchCase;
  const [showAssessForm, setShowAssessForm] = useState(false);

  return (
    <div className="case-detail-stack">
      <section className="detail-panel no-top-margin">
        <div className="card-heading">
          <div>
            <div className="eyebrow">
              {researchCase.template} · 固定公告 {researchCase.notice.id} @ v{researchCase.notice.version}
            </div>
            <h2>研究案例 {researchCase.id}</h2>
          </div>
          <div className="inline-actions">
            {researchCase.reused ? <StateBadge tone="good">复用同租户固定版本案例</StateBadge> : null}
            <StateBadge tone={researchCase.status === "completed" ? "good" : "warn"}>
              {statusCopy[researchCase.status] ?? researchCase.status}
            </StateBadge>
          </div>
        </div>
        <KeyValueList
          compact
          items={[
            { label: "组织单元", value: researchCase.org_unit_id },
            { label: "数据截至", value: formatDateTime(researchCase.data_as_of) },
            { label: "读取/模型调用", value: `权威读取 ${report.reads_used} 次 · 模型调用 ${report.model_calls_used} 次` },
            ...(researchCase.signal_id ? [{ label: "关联信号", value: researchCase.signal_id }] : []),
          ]}
        />
        <div className="card-actions">
          <button type="button" className="primary-button" onClick={() => setShowAssessForm((v) => !v)}>
            {showAssessForm ? "收起供货判断表单" : "基于本案例创建 AF-TENDER-SUPPLY 判断"}
          </button>
        </div>
        {showAssessForm ? <QuickAssessmentForm researchCase={researchCase} /> : null}
      </section>

      {/* Panel 1: Verified Facts with clickable evidence citations */}
      <section className="detail-panel no-top-margin">
        <div className="card-heading">
          <div>
            <div className="eyebrow">1 · Verified Facts</div>
            <h3>已核验事实（带原文证据跳转）</h3>
          </div>
          <StateBadge tone={report.facts.length > 0 ? "good" : "warn"}>{report.facts.length} 条</StateBadge>
        </div>
        {report.facts.length === 0 ? (
          <p className="muted">本次研究未核验到满足摘录权限的事实条目，详情见下方未知项列表。</p>
        ) : (
          <div className="section-list">
            {report.facts.map((fact, idx) => (
              <article className="record-card" key={`${fact.citation.evidence_ref}-${idx}`}>
                <div className="card-heading">
                  <strong>{fact.winner_name}</strong>
                  <AppLink className="secondary-button compact-btn" href={`/evidence/${encodeURIComponent(fact.citation.evidence_ref)}`}>
                    核验原文证据
                  </AppLink>
                </div>
                <blockquote className="evidence-quote compact-quote">
                  <mark className="evidence-highlight">{fact.citation.quote}</mark>
                </blockquote>
                <div className="metadata">
                  字段 {fact.field} · 定位 {formatLocator(fact.citation.locator)} · 来源 {fact.citation.source_id} · 观测 {formatDateTime(fact.citation.observed_at)}
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      {/* Panel 2: Public Winner History */}
      <section className="detail-panel no-top-margin">
        <div className="card-heading">
          <div>
            <div className="eyebrow">2 · Public Procurement History</div>
            <h3>公开中标历史</h3>
          </div>
          <StateBadge tone="neutral">覆盖范围：公开采购公告（非全量商业成交）</StateBadge>
        </div>
        {!researchCase.winner_history || researchCase.winner_history.length === 0 ? (
          <p className="muted">本次研究未附带公开中标历史汇总，或历史服务暂不可用。</p>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>中标主体</th>
                  <th>统一社会信用代码</th>
                  <th>累计中标</th>
                  <th>近 90 天</th>
                  <th>披露总额（CNY）</th>
                  <th>覆盖声明</th>
                </tr>
              </thead>
              <tbody>
                {researchCase.winner_history.map((h) => (
                  <tr key={`${h.winner_name}-${h.uscc ?? ""}`}>
                    <td>
                      <strong>{h.winner_name}</strong>
                      {h.recent_notice_ids?.length ? (
                        <div className="muted">近期公告：{h.recent_notice_ids.slice(0, 3).join(", ")}</div>
                      ) : null}
                    </td>
                    <td>{h.uscc ?? <span className="muted">未披露</span>}</td>
                    <td><strong>{h.award_count}</strong> 次</td>
                    <td>{h.recent_award_count_90d} 次</td>
                    <td>{h.total_award_amount_cny ? formatAmount({ value: h.total_award_amount_cny, currency: "CNY" }) : <span className="muted">未汇总</span>}</td>
                    <td><StateBadge>公开采购公告</StateBadge></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Panel 3: AI Recommendations (Explicitly badged!) */}
      <section className="detail-panel no-top-margin ai-panel">
        <div className="card-heading">
          <div>
            <div className="eyebrow">3 · Governed AI Review</div>
            <h3>核验与跟进建议</h3>
          </div>
          <StateBadge tone="warn">AI 建议 · 需人工核验</StateBadge>
        </div>
        {report.recommendations.length === 0 ? (
          <p className="muted">本次研究未产出模型建议（未请求模型或模型未授权/不可用）。</p>
        ) : (
          <div className="section-list">
            {report.recommendations.map((rec, idx) => {
              const info = researchRecommendationCopy[rec] ?? { label: rec, detail: "由受治理模型输出的跟进核验动作，请结合原文证据人工复核。" };
              return (
                <article className="record-card" key={`${rec}-${idx}`}>
                  <div className="inline-actions">
                    <StateBadge tone="warn">AI 建议 · 需人工核验</StateBadge>
                    <strong>{info.label}</strong>
                    <span className="muted">({rec})</span>
                  </div>
                  <p className="muted">{info.detail}</p>
                </article>
              );
            })}
          </div>
        )}
        {report.model || report.invocation_id ? (
          <div className="metadata">
            模型元数据：{report.model ? `${report.model.provider} / ${report.model.model} (${report.model.version})` : "—"}
            {report.invocation_id ? ` · 调用计量 ID：${report.invocation_id}` : ""}
          </div>
        ) : null}
      </section>

      {/* Panel 4: Inferences & Unknowns (Never hidden!) */}
      <section className="detail-panel no-top-margin unknown-panel">
        <div className="card-heading">
          <div>
            <div className="eyebrow">4 · Inferences &amp; Unknowns</div>
            <h3>推断与明确未知项</h3>
          </div>
          <StateBadge tone="warn">未知项 {report.unknowns.length} 条</StateBadge>
        </div>

        {report.inferences.length > 0 ? (
          <div className="inference-block">
            <h4>推断（非直接原文事实）</h4>
            <ul>
              {report.inferences.map((inf, idx) => (
                <li key={idx}>{inf}</li>
              ))}
            </ul>
          </div>
        ) : null}

        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>未知主题</th>
                <th>原因说明</th>
                <th>原因码</th>
              </tr>
            </thead>
            <tbody>
              {report.unknowns.map((u, idx) => (
                <tr key={`${u.topic}-${u.reason}-${idx}`}>
                  <td>
                    <StateBadge tone="warn">{researchUnknownTopicCopy[u.topic] ?? u.topic}</StateBadge>
                  </td>
                  <td>{researchUnknownReasonCopy[u.reason] ?? u.reason}</td>
                  <td><span className="muted">{u.reason}</span></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

function QuickAssessmentForm({ researchCase }: { researchCase: ResearchCase }) {
  const firstWinner = researchCase.report.facts[0];
  const firstHistory = researchCase.winner_history?.[0];
  const [subjectId, setSubjectId] = useState(researchCase.notice.id);
  const [winnerOrgId, setWinnerOrgId] = useState("");
  const [categories, setCategories] = useState("");
  const [targetCategories, setTargetCategories] = useState("");
  const [factRegion, setFactRegion] = useState("");
  const [targetRegions, setTargetRegions] = useState("");
  const [amountCny, setAmountCny] = useState("");
  const [largeAmountCny, setLargeAmountCny] = useState("");
  const [selfOrgIds, setSelfOrgIds] = useState("");
  const [blockedOrgIds, setBlockedOrgIds] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<ApiResult<Assessment> | null>(null);

  const splitList = (raw: string): string[] =>
    raw
      .split(/[,，\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (submitting || !subjectId.trim()) return;
    setSubmitting(true);
    setResult(null);
    const parsedAmount = amountCny.trim() ? Number(amountCny.trim()) : undefined;
    const parsedThreshold = largeAmountCny.trim() ? Number(largeAmountCny.trim()) : 0;
    const selfIds = splitList(selfOrgIds);
    const blockedIds = splitList(blockedOrgIds);
    const factCats = splitList(categories);
    const targetCats = splitList(targetCategories);
    const targetRegs = splitList(targetRegions);
    void api
      .createAssessment({
        org_unit_id: researchCase.org_unit_id,
        subject_id: subjectId.trim(),
        research_case_id: researchCase.id,
        ...(researchCase.signal_id ? { signal_id: researchCase.signal_id } : {}),
        framework_id: "AF-TENDER-SUPPLY",
        inputs: {
          winner_name: firstWinner?.winner_name,
          winner_evidence_ref: firstWinner?.citation.evidence_ref,
          ...(winnerOrgId.trim() ? { winner_org_id: winnerOrgId.trim() } : {}),
          ...(selfIds.length > 0 ? { self_org_ids: selfIds } : {}),
          ...(blockedIds.length > 0 ? { blocked_org_ids: blockedIds } : {}),
          ...(factCats.length > 0 ? { fact_categories: factCats } : {}),
          ...(targetCats.length > 0 ? { target_categories: targetCats } : {}),
          ...(factRegion.trim() ? { fact_region: factRegion.trim() } : {}),
          ...(targetRegs.length > 0 ? { target_regions: targetRegs } : {}),
          ...(parsedAmount !== undefined && Number.isFinite(parsedAmount)
            ? { amount_cny: Math.trunc(parsedAmount), amount_currency: "CNY" }
            : {}),
          ...(Number.isFinite(parsedThreshold) && parsedThreshold > 0
            ? { large_amount_cny: Math.trunc(parsedThreshold) }
            : {}),
          ...(firstHistory ? { winner_award_count: firstHistory.award_count } : {}),
        },
      })
      .then((res) => {
        setResult(res);
        setSubmitting(false);
        if (res.ok) navigate(`/assessments/${encodeURIComponent(res.data.id)}`);
      });
  };

  return (
    <form className="inline-form" onSubmit={submit}>
      <div className="eyebrow">创建 AF-TENDER-SUPPLY 供货判断</div>
      <div className="form-grid-2">
        <label className="form-field">
          <span>判断标的（subject_id）</span>
          <input type="text" value={subjectId} onChange={(e) => setSubjectId(e.target.value)} required />
        </label>
        <label className="form-field">
          <span>已核实中标方 org_id（可选，未核实时留空）</span>
          <input type="text" value={winnerOrgId} onChange={(e) => setWinnerOrgId(e.target.value)} placeholder="org_01..." />
        </label>
        <label className="form-field">
          <span>项目品类（逗号分隔）</span>
          <input type="text" value={categories} onChange={(e) => setCategories(e.target.value)} placeholder="pipes, valves" />
        </label>
        <label className="form-field">
          <span>我方目标品类（逗号分隔）</span>
          <input type="text" value={targetCategories} onChange={(e) => setTargetCategories(e.target.value)} placeholder="pipes" />
        </label>
        <label className="form-field">
          <span>项目区域码</span>
          <input type="text" value={factRegion} onChange={(e) => setFactRegion(e.target.value)} placeholder="330881" />
        </label>
        <label className="form-field">
          <span>服务区域码（逗号分隔）</span>
          <input type="text" value={targetRegions} onChange={(e) => setTargetRegions(e.target.value)} placeholder="330000" />
        </label>
        <label className="form-field">
          <span>项目金额（人民币整数元，未知留空）</span>
          <input type="number" min={0} step={1} value={amountCny} onChange={(e) => setAmountCny(e.target.value)} />
        </label>
        <label className="form-field">
          <span>规模门槛（人民币整数元，未知留空）</span>
          <input type="number" min={0} step={1} value={largeAmountCny} onChange={(e) => setLargeAmountCny(e.target.value)} placeholder="1000000" />
        </label>
        <label className="form-field">
          <span>我方主体清单（逗号分隔，留空则记为未知）</span>
          <input type="text" value={selfOrgIds} onChange={(e) => setSelfOrgIds(e.target.value)} placeholder="org_01..." />
        </label>
        <label className="form-field">
          <span>禁合作名单（逗号分隔，留空则记为未知）</span>
          <input type="text" value={blockedOrgIds} onChange={(e) => setBlockedOrgIds(e.target.value)} placeholder="org_01..." />
        </label>
      </div>
      <div className="editor-actions">
        <button type="submit" className="primary-button" disabled={submitting}>
          {submitting ? "求值中…" : "生成 AF-TENDER-SUPPLY 判断"}
        </button>
      </div>
      {result && !result.ok ? <FailurePage error={result.error} compact /> : null}
    </form>
  );
}

export function AssessmentDetailPage({ assessmentId }: { assessmentId: string }) {
  const [result, setResult] = useState<ApiResult<Assessment> | null>(null);
  const [action, setAction] = useState<"pursue" | "hold" | "drop">("pursue");
  const [rationale, setRationale] = useState("");
  const [requestApproval, setRequestApproval] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [decisionResult, setDecisionResult] = useState<ApiResult<AssessmentDecision> | null>(null);

  const load = () => {
    setResult(null);
    void api.getAssessment(assessmentId).then(setResult);
  };

  useEffect(() => {
    setAction("pursue");
    setRationale("");
    setRequestApproval(false);
    setDecisionResult(null);
    load();
  }, [assessmentId]);

  if (result === null) return <LoadingPage title="读取判断详情" />;
  if (!result.ok) return <FailurePage error={result.error} />;

  const item = result.data;
  const gateSummary = assessmentStatusCopy[item.hard_gate_status] ?? { label: item.hard_gate_status, tone: "neutral" as const };
  const recSummary = recommendationCopy[item.recommendation] ?? { label: item.recommendation, tone: "neutral" as const };
  const isFailedGateOverride = item.hard_gate_status === "fail" && action === "pursue";

  const submitDecision = (event: React.FormEvent) => {
    event.preventDefault();
    if (submitting || !rationale.trim()) return;
    setSubmitting(true);
    setDecisionResult(null);
    void api
      .recordAssessmentDecision(item.id, {
        action,
        rationale: rationale.trim(),
        ...(isFailedGateOverride ? { request_approval: requestApproval } : {}),
      })
      .then((res) => {
        setDecisionResult(res);
        setSubmitting(false);
        if (res.ok) {
          setRationale("");
          void api.getAssessment(assessmentId).then(setResult);
        }
      });
  };

  return (
    <PageFrame title={`供货判断 ${item.subject_id}`} eyebrow={`${item.framework_id} · ${item.id}`}>
      <div className="toolbar">
        <AppLink className="secondary-button compact-btn" href="/research">
          ← 返回研究与判断
        </AppLink>
        {item.research_case_id ? (
          <AppLink className="secondary-button compact-btn" href={`/research/${encodeURIComponent(item.research_case_id)}`}>
            查看关联研究 {item.research_case_id}
          </AppLink>
        ) : null}
      </div>

      <section className="detail-panel no-top-margin">
        <div className="card-heading">
          <div>
            <div className="eyebrow">框架结论（非黑盒综合分）</div>
            <h2>{item.framework_id} v{item.framework_version}</h2>
          </div>
          <div className="inline-actions">
            <StateBadge tone={gateSummary.tone}>硬门槛：{gateSummary.label}</StateBadge>
            <StateBadge tone={recSummary.tone}>建议：{recSummary.label}</StateBadge>
            <StateBadge>{statusCopy[item.status] ?? item.status}</StateBadge>
          </div>
        </div>
        <KeyValueList
          compact
          items={[
            { label: "组织单元", value: item.org_unit_id },
            { label: "判断标的", value: item.subject_id },
            { label: "创建人 / 时间", value: `${item.created_by} · ${formatDateTime(item.created_at)}` },
            {
              label: "未知维度",
              value:
                item.unknown_dimensions.length > 0 ? (
                  <div className="tag-list">
                    {item.unknown_dimensions.map((dim) => (
                      <StateBadge key={dim} tone="warn">
                        {assessmentDimensionCopy[dim]?.label ?? dim}
                      </StateBadge>
                    ))}
                  </div>
                ) : (
                  <StateBadge tone="good">无未知维度</StateBadge>
                ),
            },
          ]}
        />
      </section>

      <DimensionTable title="硬门槛（Hard Gates）" eyebrow="任一未通过不得直接推进" dimensions={item.hard_gates} />
      <DimensionTable title="规则特征（Rule Features）" eyebrow="逐维独立求值" dimensions={item.rule_features} />

      <section className="detail-panel">
        <div className="eyebrow">追加决策记录</div>
        <h3>记录人工判断结论</h3>
        <form className="decision-form" onSubmit={submitDecision}>
          <div className="action-radio-row" role="radiogroup" aria-label="决策动作">
            {(["pursue", "hold", "drop"] as const).map((choice) => (
              <label key={choice} className={`choice-pill ${action === choice ? "choice-selected" : ""}`}>
                <input
                  type="radio"
                  name="decision-action"
                  value={choice}
                  checked={action === choice}
                  onChange={() => setAction(choice)}
                />
                <span>{decisionActionCopy[choice]}</span>
              </label>
            ))}
          </div>

          {isFailedGateOverride ? (
            <div className="override-warning" role="alert">
              <StateBadge tone="danger">硬门槛未通过 · 例外推进保护</StateBadge>
              <p>
                当前存在未通过的硬门槛。选择“推进跟进”将标记为 <strong>overrides_failed_gate</strong>，
                只能保存为 <strong>草案（draft）</strong> 或提交 <strong>待审批（pending_approval）</strong>，不可直接生效为已记录决策。
              </p>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={requestApproval}
                  onChange={(e) => setRequestApproval(e.target.checked)}
                />
                <span>同时提交硬门槛覆盖审批（若未接入审批端口将明确返回暂不可用）</span>
              </label>
            </div>
          ) : null}

          <label className="form-field">
            <span>决策理由（必填，追加写入不可篡改）</span>
            <textarea
              value={rationale}
              onChange={(e) => setRationale(e.target.value)}
              placeholder="请说明判断依据、未验证维度的核对计划或例外理由…"
              rows={3}
              required
            />
          </label>

          <div className="editor-actions">
            <button type="submit" className="primary-button" disabled={submitting || !rationale.trim()}>
              {submitting ? "提交中…" : isFailedGateOverride ? (requestApproval ? "提交例外审批" : "保存例外草案") : "记录决策"}
            </button>
          </div>

          {decisionResult?.ok ? (
            <div className="save-result">
              <StateBadge tone={decisionResult.data.state === "recorded" ? "good" : "warn"}>
                已写入 {decisionResult.data.id} · 状态：{statusCopy[decisionResult.data.state] ?? decisionResult.data.state}
              </StateBadge>
              {decisionResult.data.approval_id ? (
                <span className="muted">审批单：{decisionResult.data.approval_id}</span>
              ) : null}
            </div>
          ) : decisionResult && !decisionResult.ok ? (
            <FailurePage error={decisionResult.error} compact />
          ) : null}
        </form>

        {item.decisions && item.decisions.length > 0 ? (
          <div className="decision-history">
            <h4>历史决策记录（追加式）</h4>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>动作</th>
                    <th>状态</th>
                    <th>硬门槛覆盖</th>
                    <th>理由</th>
                    <th>决策人 / 时间</th>
                  </tr>
                </thead>
                <tbody>
                  {item.decisions.map((d) => (
                    <tr key={d.id}>
                      <td><strong>{decisionActionCopy[d.action] ?? d.action}</strong></td>
                      <td>
                        <StateBadge tone={d.state === "recorded" ? "good" : "warn"}>
                          {statusCopy[d.state] ?? d.state}
                        </StateBadge>
                        {d.approval_id ? <div className="muted">{d.approval_id}</div> : null}
                      </td>
                      <td>{d.overrides_failed_gate ? <StateBadge tone="danger">覆盖硬门槛</StateBadge> : <span className="muted">否</span>}</td>
                      <td>{d.rationale}</td>
                      <td>
                        <div>{d.decided_by}</div>
                        <div className="muted">{formatDateTime(d.created_at)}</div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}
      </section>
    </PageFrame>
  );
}

function DimensionTable({
  title,
  eyebrow,
  dimensions,
}: {
  title: string;
  eyebrow: string;
  dimensions: AssessmentDimension[];
}) {
  return (
    <section className="detail-panel">
      <div className="eyebrow">{eyebrow}</div>
      <h3>{title}</h3>
      <div className="table-wrap">
        <table className="data-table">
          <thead>
            <tr>
              <th>维度</th>
              <th>结论</th>
              <th>依据说明</th>
              <th>证据</th>
            </tr>
          </thead>
          <tbody>
            {dimensions.map((d) => {
              const copy = assessmentDimensionCopy[d.id];
              const st = assessmentStatusCopy[d.status] ?? { label: d.status, tone: "neutral" as const };
              return (
                <tr key={d.id}>
                  <td>
                    <strong>{copy?.label ?? d.id}</strong>
                    <div className="muted">{d.id}</div>
                  </td>
                  <td><StateBadge tone={st.tone}>{st.label}</StateBadge></td>
                  <td>{d.reason}</td>
                  <td>
                    {d.evidence_ref ? (
                      <AppLink href={`/evidence/${encodeURIComponent(d.evidence_ref)}`}>查看原文</AppLink>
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
    </section>
  );
}
