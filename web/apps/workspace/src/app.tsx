import { useEffect, useState } from "react";
import {
  api,
  type ApiResult,
  type ApprovalRequest,
  type BindingConfirmation,
  type BindingPreview,
  type BriefingLinkTarget,
  type Profile,
  type WebSession,
} from "@miaoqia/api";
import { navigation } from "@miaoqia/copy";
import { PageFrame, StateBadge, StatusPanel } from "@miaoqia/ui";
import { BriefingsPage } from "./pages/BriefingsPage";
import { EvidencePage } from "./pages/EvidencePage";
import { ObjectPageView } from "./pages/ObjectPage";
import { ObjectivesPage } from "./pages/ObjectivesPage";
import { AssessmentDetailPage, ResearchWorkbenchPage } from "./pages/ResearchPage";
import { SignalsLandingPage, SignalsPage } from "./pages/SignalsPage";
import {
  AppLink,
  EmptyState,
  FailurePage,
  formatDateTime,
  InfoCard,
  LoadingPage,
  navigate,
} from "./shared";

type Route =
  | { name: "start" }
  | { name: "signals-landing" }
  | { name: "signals"; objectiveId: string; signalId?: string }
  | { name: "briefings"; briefingId?: string }
  | {
      name: "research";
      caseId?: string;
      noticeId?: string;
      noticeVersion?: string;
      signalId?: string;
    }
  | { name: "assessment"; assessmentId: string }
  | { name: "profile" }
  | { name: "objectives"; objectiveId?: string }
  | { name: "object"; objectId: string; signalId?: string }
  | { name: "evidence"; evidenceId: string }
  | { name: "approval"; approvalId: string }
  | { name: "link"; token: string }
  | { name: "channel-confirm"; token: string; oauthCode?: string }
  | { name: "inbox" }
  | { name: "unavailable" };

function routeFromLocation(): Route {
  const parts = window.location.pathname.split("/").filter(Boolean).map((p) => {
    try {
      return decodeURIComponent(p);
    } catch {
      return p;
    }
  });
  const query = new URLSearchParams(window.location.search);

  if (parts[0] === "signals") {
    if (parts[1]) {
      return { name: "signals", objectiveId: parts[1], signalId: parts[2] === "s" ? parts[3] : parts[2] };
    }
    return { name: "signals-landing" };
  }
  if (parts[0] === "briefings") return { name: "briefings", briefingId: parts[1] };
  if (parts[0] === "research") {
    return {
      name: "research",
      caseId: parts[1],
      noticeId: query.get("notice") ?? undefined,
      noticeVersion: query.get("version") ?? undefined,
      signalId: query.get("signal") ?? undefined,
    };
  }
  if (parts[0] === "assessments" && parts[1]) {
    return { name: "assessment", assessmentId: parts[1] };
  }
  if (parts[0] === "settings" && parts[1] === "profile") return { name: "profile" };
  if (parts[0] === "settings" && parts[1] === "objectives") {
    return { name: "objectives", objectiveId: parts[2] };
  }
  if (parts[0] === "objects" && parts[1]) {
    return { name: "object", objectId: parts[1], signalId: query.get("signal") ?? undefined };
  }
  if (parts[0] === "evidence" && parts[1]) return { name: "evidence", evidenceId: parts[1] };
  if (parts[0] === "approvals" && parts[1]) return { name: "approval", approvalId: parts[1] };
  if ((parts[0] === "links" || parts[0] === "h5") && query.get("token")) {
    return { name: "link", token: query.get("token")! };
  }
  if (parts[0] === "channel" && parts[1] === "confirm" && query.get("link_token")) {
    return {
      name: "channel-confirm",
      token: query.get("link_token")!,
      oauthCode: query.get("oauth_code") ?? undefined,
    };
  }
  if (parts[0] === "inbox") return { name: "inbox" };
  if (parts[0] === "unavailable") return { name: "unavailable" };
  return { name: "start" };
}

export function App() {
  const [route, setRoute] = useState<Route>(() => routeFromLocation());
  const [session, setSession] = useState<ApiResult<WebSession> | null>(null);

  useEffect(() => {
    void api.getSession().then(setSession);
  }, []);

  useEffect(() => {
    const onPop = () => setRoute(routeFromLocation());
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  return (
    <div className="app-shell">
      <header className="topbar">
        <button className="brand" onClick={() => navigate("/start")} aria-label="回到开始页">
          <span className="brand-mark">妙</span>
          <span>妙洽</span>
        </button>
        <nav className="topnav" aria-label="主导航">
          <NavLink active={route.name === "briefings"} onClick={() => navigate("/briefings")}>
            {navigation.briefings}
          </NavLink>
          <NavLink
            active={route.name === "signals" || route.name === "signals-landing"}
            onClick={() => navigate("/signals")}
          >
            {navigation.signals}
          </NavLink>
          <NavLink
            active={route.name === "research" || route.name === "assessment"}
            onClick={() => navigate("/research")}
          >
            {navigation.research}
          </NavLink>
          <NavLink active={route.name === "inbox"} onClick={() => navigate("/inbox")}>
            {navigation.inbox}
          </NavLink>
          <NavLink
            active={route.name === "objectives" || route.name === "profile"}
            onClick={() => navigate("/settings/objectives")}
          >
            {navigation.settings}
          </NavLink>
        </nav>
        {session?.ok ? (
          <div className="session-menu">
            <span className="session-subject">{session.data.subject}</span>
            <button
              className="login-link"
              onClick={() => {
                void api.logout(session.data.csrf_token).then((result) => {
                  if (result.ok) {
                    setSession({
                      ok: false,
                      error: { kind: "unauthenticated", problem: { code: "unauthenticated" } },
                    });
                  }
                });
              }}
            >
              退出
            </button>
          </div>
        ) : (
          <a
            className="login-link"
            href={`/auth/login?return_to=${encodeURIComponent(window.location.pathname + window.location.search)}`}
          >
            登录
          </a>
        )}
      </header>

      <div className="route-content">
        {route.name === "start" ? <StartPage authenticated={Boolean(session?.ok)} /> : null}
        {route.name === "signals-landing" ? <SignalsLandingPage /> : null}
        {route.name === "signals" ? (
          <SignalsPage objectiveId={route.objectiveId} signalId={route.signalId} />
        ) : null}
        {route.name === "briefings" ? <BriefingsPage briefingId={route.briefingId} /> : null}
        {route.name === "research" ? (
          <ResearchWorkbenchPage
            caseId={route.caseId}
            initialNoticeId={route.noticeId}
            initialNoticeVersion={route.noticeVersion}
            initialSignalId={route.signalId}
          />
        ) : null}
        {route.name === "assessment" ? (
          <AssessmentDetailPage assessmentId={route.assessmentId} />
        ) : null}
        {route.name === "profile" ? <ProfilePage /> : null}
        {route.name === "objectives" ? <ObjectivesPage objectiveId={route.objectiveId} /> : null}
        {route.name === "object" ? (
          <ObjectPageView objectId={route.objectId} signalId={route.signalId} />
        ) : null}
        {route.name === "evidence" ? <EvidencePage evidenceId={route.evidenceId} /> : null}
        {route.name === "approval" ? <ApprovalPage approvalId={route.approvalId} /> : null}
        {route.name === "link" ? <LinkLandingPage token={route.token} /> : null}
        {route.name === "channel-confirm" ? (
          <ChannelBindingPage token={route.token} oauthCode={route.oauthCode} />
        ) : null}
        {route.name === "inbox" ? <InboxPage /> : null}
        {route.name === "unavailable" ? <UnavailablePage /> : null}
      </div>
    </div>
  );
}

function NavLink({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      className={`nav-link ${active ? "active" : ""}`}
      aria-current={active ? "page" : undefined}
      onClick={onClick}
    >
      {children}
    </button>
  );
}

function StartPage({ authenticated }: { authenticated: boolean }) {
  return (
    <PageFrame title="从一条信号开始" eyebrow="工作台">
      <section className="hero-card">
        <div>
          <StateBadge tone="good">A02 · 建材供应商</StateBadge>
          <h2>配置目标、收到信号，再回到证据与研究判断。</h2>
          <p>
            Web 工作台与企业微信内置浏览器共用同一套页面。当前登录会话由 gateway
            管理，浏览器不会保存访问令牌。
          </p>
          <div className="inline-actions">
            {authenticated ? (
              <>
                <AppLink className="primary-button" href="/signals">
                  进入信号收件箱
                </AppLink>
                <AppLink className="secondary-button" href="/research">
                  打开研究与判断
                </AppLink>
              </>
            ) : (
              <a className="primary-button" href="/auth/login?return_to=/briefings">
                登录工作台
              </a>
            )}
          </div>
        </div>
        <div className="hero-flow" aria-label="A02 首条旅程">
          <span>目标配置</span>
          <i>→</i>
          <span>信号收件箱</span>
          <i>→</i>
          <span>对象与证据</span>
          <i>→</i>
          <span>研究与判断</span>
          <i>→</i>
          <span>简报</span>
        </div>
      </section>
      <section className="info-grid">
        <InfoCard
          title="数据状态透明"
          body="未登录时不读取业务数据；未接入、未知和暂不可用会分别标注，不会伪装成空事实。"
        />
        <InfoCard
          title="证据与边界"
          body="A02 研究报告区分已验证事实、公开中标历史、需核验的 AI 建议与未知项，每条事实绑定原文证据。"
        />
        <InfoCard
          title="人工判断留痕"
          body="AF-TENDER-SUPPLY 硬门槛与规则维度逐项展示，不折叠为黑盒总分；破门槛跟进需说明并走审批。"
        />
      </section>
    </PageFrame>
  );
}

function ProfilePage() {
  const [result, setResult] = useState<ApiResult<Profile> | null>(null);
  useEffect(() => {
    setResult(null);
    void api.getProfile().then(setResult);
  }, []);
  if (result === null) return <LoadingPage title="读取客户档案" />;
  if (!result.ok) return <FailurePage error={result.error} />;
  const content = result.data.content;
  return (
    <PageFrame title="客户档案" eyebrow={`版本 ${result.data.version}`}>
      <div className="toolbar">
        <AppLink className="secondary-button compact-btn" href="/settings/objectives">
          ← 返回目标与策略
        </AppLink>
      </div>
      <div className="profile-grid">
        <ProfileCard title="价值链角色" values={content.value_chain_roles} />
        <ProfileCard title="行业包" values={content.industry_packs} />
        <ProfileCard title="品类" values={content.offering_categories} />
        <ProfileCard title="服务区域" values={content.service_regions} />
        <ProfileCard title="品牌" values={content.brands} />
      </div>
      <p className="muted">档案读取为只读视图；保存、并发版本检查与批量导入按配置权限开放。</p>
    </PageFrame>
  );
}

function ProfileCard({ title, values }: { title: string; values?: string[] }) {
  return (
    <article className="info-card">
      <h3>{title}</h3>
      {values?.length ? (
        <div className="tag-list">
          {values.map((value) => (
            <StateBadge key={value}>{value}</StateBadge>
          ))}
        </div>
      ) : (
        <span className="muted">暂无记录</span>
      )}
    </article>
  );
}

function ApprovalPage({ approvalId }: { approvalId: string }) {
  const [result, setResult] = useState<ApiResult<ApprovalRequest> | null>(null);
  const [decision, setDecision] = useState<ApiResult<ApprovalRequest> | null>(null);
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    setResult(null);
    void api.getApproval(approvalId).then(setResult);
  }, [approvalId]);

  if (result === null) return <LoadingPage title="读取审批" />;
  if (!result.ok) return <FailurePage error={result.error} />;

  const approval = decision?.ok ? decision.data : result.data;
  const decide = (choice: "approve" | "reject") => {
    if (submitting || approval.state !== "pending" || (choice === "reject" && !reason.trim())) return;
    setSubmitting(true);
    setDecision(null);
    void api
      .decideApproval(approval.id, {
        expected_version: approval.version,
        decision: choice,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      })
      .then((next) => {
        setDecision(next);
        setSubmitting(false);
        if (!next.ok && next.error.problem.code === "mfa_required") {
          window.location.assign(
            `/auth/login?return_to=${encodeURIComponent(window.location.pathname)}&mfa=1`,
          );
        }
      });
  };

  return (
    <PageFrame title="审批详情" eyebrow={approval.id}>
      <section className="detail-panel">
        <div className="card-heading">
          <div>
            <div className="eyebrow">{approval.type}</div>
            <h2>{approval.resource}</h2>
          </div>
          <StateBadge
            tone={
              approval.state === "pending"
                ? "warn"
                : approval.state === "approved"
                  ? "good"
                  : approval.state === "rejected"
                    ? "danger"
                    : "neutral"
            }
          >
            {approval.state}
          </StateBadge>
        </div>
        <p>{approval.note}</p>
        <div className="metadata">
          申请人：{approval.applicant} · 提交：{formatDateTime(approval.submitted_at)} · 到期：
          {formatDateTime(approval.expires_at)}
        </div>
        {approval.state === "pending" ? (
          <div className="approval-actions">
            <label>
              <span>驳回原因（驳回必填）</span>
              <textarea
                value={reason}
                onChange={(event) => setReason(event.target.value)}
                maxLength={500}
              />
            </label>
            <div className="editor-actions">
              <button
                type="button"
                className="primary-button"
                disabled={submitting}
                onClick={() => decide("approve")}
              >
                {submitting ? "处理中…" : "批准"}
              </button>
              <button
                type="button"
                className="secondary-button"
                disabled={submitting || !reason.trim()}
                onClick={() => decide("reject")}
              >
                驳回
              </button>
            </div>
            <p className="muted">
              决定会实时重核批准关系、版本和申请人状态；需要 15 分钟内强认证。
            </p>
          </div>
        ) : approval.decision_reason ? (
          <p className="muted">决定理由：{approval.decision_reason}</p>
        ) : null}
        {decision && !decision.ok ? <FailurePage error={decision.error} compact /> : null}
      </section>
    </PageFrame>
  );
}

function LinkLandingPage({ token }: { token: string }) {
  const [result, setResult] = useState<ApiResult<BriefingLinkTarget> | null>(null);
  useEffect(() => {
    setResult(null);
    void api.openBriefingLink(token).then(setResult);
  }, [token]);
  useEffect(() => {
    if (!result?.ok) return;
    const target = result.data;
    if (target.kind === "signal") {
      void api.getSignal(target.id).then((signal) => {
        if (signal.ok) {
          navigate(
            `/signals/${encodeURIComponent(signal.data.objective_id)}/s/${encodeURIComponent(target.id)}`,
          );
        }
      });
      return;
    }
    if (target.kind === "briefing") navigate(`/briefings/${encodeURIComponent(target.id)}`);
    if (target.kind === "approval") navigate(`/approvals/${encodeURIComponent(target.id)}`);
  }, [result]);

  if (result === null) return <LoadingPage title="打开卡片链接" />;
  if (!result.ok) {
    const code = result.error.problem.code;
    if (code === "account_mismatch") {
      return (
        <PageFrame title="账号不匹配">
          <StatusPanel
            kind="forbidden"
            detail="这条链接发给了其他成员。请切换到对应账号后重新打开，当前不会替你切换账号。"
          />
        </PageFrame>
      );
    }
    if (code === "card_link_expired") {
      return (
        <PageFrame title="链接已过期">
          <StatusPanel kind="unavailable" detail="卡片链接已过期，请从最新简报重新打开。" />
        </PageFrame>
      );
    }
    return <FailurePage error={result.error} />;
  }
  return <LoadingPage title="正在跳转" />;
}

function ChannelBindingPage({ token, oauthCode }: { token: string; oauthCode?: string }) {
  const [preview, setPreview] = useState<ApiResult<BindingPreview> | null>(null);
  const [confirmation, setConfirmation] = useState<ApiResult<BindingConfirmation> | null>(null);
  const [confirming, setConfirming] = useState(false);

  useEffect(() => {
    setPreview(null);
    void api.prepareBinding(token, oauthCode).then(setPreview);
  }, [token, oauthCode]);

  const confirm = () => {
    if (!preview?.ok || confirming) return;
    setConfirming(true);
    void api.confirmBinding(token, preview.data.confirmation, oauthCode).then((next) => {
      setConfirmation(next);
      setConfirming(false);
    });
  };

  if (preview === null) return <LoadingPage title="读取绑定确认" />;
  if (!preview.ok) {
    if (preview.error.problem.code === "channel_browser_required") {
      return (
        <PageFrame title="请在企业微信中打开">
          <StatusPanel
            kind="unavailable"
            detail="绑定链接必须在企业微信内置浏览器中打开，当前页面不会伪造渠道身份。"
          />
        </PageFrame>
      );
    }
    return <FailurePage error={preview.error} />;
  }
  if (confirmation?.ok) {
    return (
      <PageFrame title="绑定完成">
        <section className="detail-panel">
          <StateBadge tone="good">
            {confirmation.data.outcome === "already_bound" ? "已完成" : "绑定成功"}
          </StateBadge>
          <p>
            {confirmation.data.outcome === "already_bound"
              ? "这条绑定请求已经完成。"
              : "企业微信账号已绑定到当前成员。"}
          </p>
        </section>
      </PageFrame>
    );
  }

  return (
    <PageFrame title="确认企业微信绑定" eyebrow={preview.data.channel}>
      <section className="detail-panel">
        <h2>{preview.data.corp_name ?? preview.data.corp_id}</h2>
        <p>{preview.data.display_name ?? preview.data.channel_user_id}</p>
        <p className="muted">
          将绑定到成员 {preview.data.subject}，确认页有效至 {formatDateTime(preview.data.expires_at)}。
        </p>
        <button type="button" className="primary-button" disabled={confirming} onClick={confirm}>
          {confirming ? "绑定中…" : "确认绑定"}
        </button>
        {confirmation && !confirmation.ok ? <FailurePage error={confirmation.error} compact /> : null}
      </section>
    </PageFrame>
  );
}

function InboxPage() {
  return (
    <PageFrame title="待我处理" eyebrow="全局入口">
      <EmptyState
        title="待办聚合接口尚未接入"
        body="当前可直接前往「信号」「研究与判断」或具体审批链接完成日常处理；统一待办聚合将在下一批接入。"
        action={
          <div className="inline-actions">
            <AppLink className="primary-button" href="/signals">
              查看信号收件箱
            </AppLink>
            <AppLink className="secondary-button" href="/research">
              打开研究与判断
            </AppLink>
          </div>
        }
      />
    </PageFrame>
  );
}

function UnavailablePage() {
  return (
    <PageFrame title="此模块尚未开放" eyebrow="开放批次">
      <StatusPanel
        kind="unavailable"
        detail="该模块将在后续批次开放，当前页面不会伪装成已接入。"
      />
    </PageFrame>
  );
}
