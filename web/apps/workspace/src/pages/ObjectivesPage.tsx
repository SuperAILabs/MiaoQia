import { useEffect, useState } from "react";
import { api, type ApiResult, type Objective, type Policy, type PolicyForm, type SimulationRun } from "@miaoqia/api";
import { PageFrame, StateBadge, StatusPanel } from "@miaoqia/ui";
import { AppLink, asRecord, EmptyState, FailurePage, formatDateTime, LoadingPage, StructuredRecordView } from "../shared";

export function ObjectivesPage({ objectiveId }: { objectiveId?: string }) {
  const [list, setList] = useState<ApiResult<{ objectives: Objective[] }> | null>(null);
  const [objective, setObjective] = useState<ApiResult<Objective> | null>(null);
  const [policy, setPolicy] = useState<ApiResult<Policy> | null>(null);

  useEffect(() => {
    setList(null);
    void api.listObjectives().then(setList);
  }, []);

  useEffect(() => {
    setObjective(null);
    setPolicy(null);
    if (objectiveId) {
      void api.getObjective(objectiveId).then(setObjective);
      void api.getPolicy(objectiveId).then(setPolicy);
    }
  }, [objectiveId]);

  if (list === null) return <LoadingPage title="读取目标" />;
  if (!list.ok) return <FailurePage error={list.error} />;

  return (
    <PageFrame title="目标与策略" eyebrow="customer-context">
      <div className="toolbar">
        <AppLink className="secondary-button compact-btn" href="/settings/profile">
          查看客户档案
        </AppLink>
      </div>
      <div className="objectives-layout">
        <div className="objective-list">
          {list.data.objectives.length === 0 ? (
            <EmptyState title="还没有目标" body="管理员配置档案后，可以在这里启用 A02 目标。" />
          ) : (
            list.data.objectives.map((item) => (
              <AppLink
                className={`objective-row ${item.id === objectiveId ? "selected" : ""}`}
                key={item.id}
                href={`/settings/objectives/${encodeURIComponent(item.id)}`}
              >
                <div>
                  <strong>{item.template_id}</strong>
                  <span className="muted">
                    {item.org_unit_id} · {item.owner}
                  </span>
                </div>
                <StateBadge tone={item.state === "active" ? "good" : item.state === "disabled" ? "warn" : "neutral"}>
                  {item.state}
                </StateBadge>
              </AppLink>
            ))
          )}
        </div>
        {objectiveId ? (
          <ObjectiveDetail objective={objective} policy={policy} />
        ) : (
          <EmptyState title="选择一个目标" body="目标详情会显示当前状态、策略版本、仿真报告和信号入口。" />
        )}
      </div>
    </PageFrame>
  );
}

function ObjectiveDetail({
  objective,
  policy,
}: {
  objective: ApiResult<Objective> | null;
  policy: ApiResult<Policy> | null;
}) {
  if (objective === null || policy === null) return <div className="loading">读取目标详情…</div>;
  if (!objective.ok) return <FailurePage error={objective.error} compact />;

  return (
    <section className="detail-panel no-top-margin">
      <div className="card-heading">
        <div>
          <div className="eyebrow">{objective.data.template_id}</div>
          <h2>{objective.data.id}</h2>
        </div>
        <StateBadge tone={objective.data.state === "active" ? "good" : "warn"}>{objective.data.state}</StateBadge>
      </div>
      <p>
        负责人：{objective.data.owner} · 单元：{objective.data.org_unit_id} · 参与人：{objective.data.participants.length} 人
      </p>
      {policy.ok ? (
        <>
          <div className="policy-summary">
            <StateBadge tone={policy.data.active_version > 0 ? "good" : "neutral"}>
              {policy.data.active_version > 0 ? `生效版本 v${policy.data.active_version}` : "尚未激活"}
            </StateBadge>
            <span className="muted">
              草案版本 {policy.data.draft_version} · 代次 {policy.data.generation}
            </span>
          </div>
          <PolicyEditor objectiveId={objective.data.id} policy={policy.data} />
        </>
      ) : (
        <StatusPanel kind="unavailable" detail="策略读取暂不可用，目标基本信息仍可查看。" />
      )}
      <AppLink className="primary-button" href={`/signals/${encodeURIComponent(objective.data.id)}`}>
        打开信号收件箱
      </AppLink>
    </section>
  );
}

const THRESHOLD_LABELS: Record<keyof PolicyForm["thresholds"], string> = {
  base_score: "基础分（base_score）",
  pursue_at: "建议跟进阈值（pursue_at）",
  drop_below: "排除下限（drop_below）",
};

function PolicyEditor({ objectiveId, policy }: { objectiveId: string; policy: Policy }) {
  const initial = policy.draft?.form;
  const [form, setForm] = useState<PolicyForm | null>(initial ?? null);
  const [saving, setSaving] = useState(false);
  const [result, setResult] = useState<ApiResult<Policy> | null>(null);
  const [activation, setActivation] = useState<ApiResult<{ approval_id: string; state: string }> | null>(null);
  const [requesting, setRequesting] = useState(false);
  const [simulationRun, setSimulationRun] = useState<ApiResult<SimulationRun> | null>(null);

  useEffect(() => setForm(policy.draft?.form ?? null), [policy.draft?.revision]);

  const embeddedSimulation = policy.draft?.simulation as
    | { simulation_id?: string; status?: string; stale?: boolean; failure_reason?: string; report?: Record<string, unknown> }
    | undefined;

  useEffect(() => {
    const id = embeddedSimulation?.simulation_id;
    if (!id) {
      setSimulationRun(null);
      return;
    }
    let cancelled = false;
    let timer: number | undefined;
    const refresh = () => {
      void api.getSimulation(id).then((next) => {
        if (cancelled) return;
        setSimulationRun(next);
        if (next.ok && next.data.status !== "completed" && next.data.status !== "failed") {
          timer = window.setTimeout(refresh, 5000);
        }
      });
    };
    refresh();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [embeddedSimulation?.simulation_id]);

  if (!form) {
    return (
      <div className="empty-state compact-empty">
        <h3>当前没有可编辑草案</h3>
        <p>首次策略草案由目标模板初始化；正式激活仍需仿真、强认证和审批。</p>
      </div>
    );
  }

  const updateThreshold = (key: keyof PolicyForm["thresholds"], value: string) =>
    setForm({ ...form, thresholds: { ...form.thresholds, [key]: Number(value) } });

  const effectivePolicy = result?.ok ? result.data : policy;
  const simulation = simulationRun?.ok
    ? { ...embeddedSimulation, ...simulationRun.data, simulation_id: simulationRun.data.id }
    : embeddedSimulation;
  const simReport = asRecord(simulation?.report);

  const save = () => {
    setSaving(true);
    setResult(null);
    setActivation(null);
    void api.draftPolicy(objectiveId, effectivePolicy.draft_version, form).then((next) => {
      setResult(next);
      setSaving(false);
    });
  };

  const requestActivation = () => {
    if (!effectivePolicy.draft?.revision || !simulation?.simulation_id) return;
    setRequesting(true);
    setActivation(null);
    void api
      .requestPolicyActivation(objectiveId, {
        expected_version: effectivePolicy.draft_version,
        revision: effectivePolicy.draft.revision,
        simulation_id: simulation.simulation_id,
        note: "通过 Web 工作台提交 A02 策略激活申请",
        ...(effectivePolicy.active_version === 0 ? { backfill_days: 30 } : {}),
      })
      .then((next) => {
        setActivation(next as ApiResult<{ approval_id: string; state: string }>);
        setRequesting(false);
      });
  };

  return (
    <div className="policy-editor">
      <div className="eyebrow">策略草案</div>
      <div className="threshold-grid">
        {(["base_score", "pursue_at", "drop_below"] as const).map((key) => (
          <label key={key}>
            <span>{THRESHOLD_LABELS[key]}</span>
            <input
              type="number"
              min={0}
              max={1000}
              value={form.thresholds[key]}
              onChange={(event) => updateThreshold(key, event.target.value)}
            />
          </label>
        ))}
      </div>
      <div className="editor-actions">
        <button type="button" className="primary-button" disabled={saving} onClick={save}>
          {saving ? "保存中…" : "保存草案"}
        </button>
        {simulation?.status === "completed" && !simulation.stale && effectivePolicy.draft?.valid ? (
          <button type="button" className="secondary-button" disabled={requesting} onClick={requestActivation}>
            {requesting ? "提交中…" : "申请激活"}
          </button>
        ) : null}
      </div>

      {simulation ? (
        <article className="record-card simulation-card">
          <div className="card-heading">
            <div className="inline-actions">
              <StateBadge
                tone={
                  simulation.status === "completed" && !simulation.stale
                    ? "good"
                    : simulation.status === "failed"
                      ? "danger"
                      : "warn"
                }
              >
                {simulation.status === "completed"
                  ? simulation.stale
                    ? "仿真已过期"
                    : "仿真已完成"
                  : simulation.status === "failed"
                    ? "仿真失败"
                    : "仿真进行中"}
              </StateBadge>
              {simulation.simulation_id ? <span className="muted">{simulation.simulation_id}</span> : null}
            </div>
            {"completed_at" in simulation && typeof simulation.completed_at === "string" ? (
              <span className="muted">完成于 {formatDateTime(simulation.completed_at)}</span>
            ) : null}
          </div>
          {simulation.status === "failed" ? (
            <p className="muted">失败原因：{simulation.failure_reason ?? "数据或领域状态暂不可用"}</p>
          ) : null}
          {simReport ? <StructuredRecordView record={simReport} compact /> : null}
        </article>
      ) : (
        <div className="muted simulation-status">保存草案后将自动运行仿真。</div>
      )}

      {result?.ok ? (
        <div className="save-result">
          <StateBadge tone="good">已保存修订 r{result.data.draft?.revision ?? "?"}</StateBadge>
          <span className="muted">保存后会重新仿真，旧报告不再直接用于申请。</span>
        </div>
      ) : result && !result.ok ? (
        <FailurePage error={result.error} compact />
      ) : null}

      {activation?.ok ? (
        <div className="save-result">
          <StateBadge tone="warn">已提交，待审批</StateBadge>
          <AppLink href={`/approvals/${encodeURIComponent(activation.data.approval_id)}`}>
            查看审批 {activation.data.approval_id}
          </AppLink>
        </div>
      ) : activation && !activation.ok ? (
        activation.error.problem.code === "mfa_required" ? (
          <StatusPanel
            kind="forbidden"
            detail="提交激活申请需要 15 分钟内的强认证。开发环境可重新登录并附加 mfa=1。"
            action={<a href={`/auth/login?return_to=${encodeURIComponent(window.location.pathname)}&mfa=1`}>重新强认证</a>}
          />
        ) : (
          <FailurePage error={activation.error} compact />
        )
      ) : null}
    </div>
  );
}
