export type BadgeTone = "neutral" | "good" | "warn" | "danger";

export const navigation = {
  briefings: "今日简报",
  signals: "信号",
  research: "研究与判断",
  inbox: "待我处理",
  settings: "设置",
  unavailable: "暂不可用",
} as const;

export const problemCopy: Record<string, { title: string; next: string }> = {
  unauthenticated: { title: "请先登录", next: "登录后才能查看属于你的信号、对象和证据。" },
  forbidden: { title: "没有访问权限", next: "请确认你仍参与这个目标，或联系管理员。" },
  not_found: { title: "内容不存在或不可见", next: "内容可能已撤回、已失效，或当前成员无权查看。" },
  unavailable: { title: "暂时无法读取", next: "服务恢复后可以重试；当前不会用空结果代替未接入数据。" },
  unknown: { title: "读取失败", next: "请稍后重试；如果问题持续，请把操作时间交给支持人员。" },
};

export const statusCopy: Record<string, string> = {
  ok: "正常",
  not_connected: "未接入",
  unavailable: "暂不可用",
  history_unavailable: "历史视角不可用",
  empty: "暂无记录",
  unknown: "未知",
  completed: "已完成",
  partial: "部分完成",
  open: "待决定",
  decided: "已决定",
  draft: "草案",
  pending_approval: "待审批",
  recorded: "已记录",
};

export const dispositionCopy: Record<string, { label: string; tone: BadgeTone }> = {
  pursue_candidate: { label: "建议跟进", tone: "good" },
  review_candidate: { label: "待人工复核", tone: "warn" },
  watch_signal: { label: "持续观察", tone: "neutral" },
  excluded: { label: "策略排除", tone: "danger" },
  no_signal: { label: "未成信号", tone: "neutral" },
};

export const objectSectionCopy: Record<string, string> = {
  overview: "项目概览",
  lots: "标包与中标结果",
  notices: "公告列表",
  signals: "关联信号",
  timeline: "阶段时间线",
  evidence: "证据索引",
  organizations: "参与组织",
  contracts: "合同记录",
  items: "标的明细",
};

export const researchRecommendationCopy: Record<string, { label: string; detail: string }> = {
  verify_entity_identity: {
    label: "核对主体身份",
    detail: "核实中标名称对应的工商登记与统一社会信用代码，不凭名称直接归并。",
  },
  verify_contract_role: {
    label: "核对合同角色",
    detail: "确认中标方是否为施工总包或实际材料采购方，需要独立合同或施工证据。",
  },
  verify_supply_window: {
    label: "核对供货窗口",
    detail: "跟进合同签订或施工许可进展，确认实际进入材料采购的时间窗口。",
  },
};

export const researchUnknownTopicCopy: Record<string, string> = {
  entity_identity: "主体身份归并",
  prime_contractor: "总包/施工角色",
  supply_window: "材料供货窗口",
  coverage: "数据覆盖范围",
  award_result: "中标结果",
  winner_evidence: "中标证据",
  winner_history: "公开中标历史",
  model_review: "模型辅助复核",
};

export const researchUnknownReasonCopy: Record<string, string> = {
  entity_lookup_out_of_scope: "当前模板不直接执行跨库主体归并",
  contract_role_requires_separate_evidence: "总包与分包角色需要单独的合同或施工证据",
  supply_window_requires_separate_evidence: "材料采购窗口需要合同签订或施工许可证据",
  fixed_notice_only: "当前仅覆盖本条固定版本公告",
  history_unavailable: "公开中标历史服务暂不可用，未虚构历史数据",
  winner_history_budget_exhausted: "超出单次历史查询预算上限",
  model_unavailable: "模型网关未配置",
  model_use_not_authorized: "当前未获准调用模型",
  model_failed: "模型调用失败，保留已核验事实",
  model_output_invalid: "模型输出未通过结构校验，已丢弃",
  deadline_exceeded: "超过本次研究时限",
  read_budget_exhausted: "达到本次研究读取预算上限",
  excerpt_access_required: "当前来源权利仅允许引用，未开放摘录",
  unresolved: "未检索到对应证据或记录",
  owner_read_failed: "权威数据读取失败",
  award_winner_unavailable: "中标人尚未公布或仅在附件中",
};

export const assessmentDimensionCopy: Record<string, { label: string; kindLabel: string }> = {
  winner_identified: { label: "已识别中标方或施工单位", kindLabel: "硬门槛" },
  winner_not_self: { label: "中标方不是我方主体", kindLabel: "硬门槛" },
  winner_not_blocked: { label: "中标方不在禁合作名单", kindLabel: "硬门槛" },
  relevance: { label: "标的品类相关性", kindLabel: "规则特征" },
  region: { label: "服务区域匹配", kindLabel: "规则特征" },
  scale: { label: "项目规模门槛", kindLabel: "规则特征" },
  winner_value: { label: "中标方客户/历史价值", kindLabel: "规则特征" },
  contact_window: { label: "接触与供货窗口", kindLabel: "规则特征" },
  payment_risk: { label: "信用与付款风险", kindLabel: "规则特征" },
  competitor_brand: { label: "竞品品牌使用情况", kindLabel: "规则特征" },
};

export const assessmentStatusCopy: Record<string, { label: string; tone: BadgeTone }> = {
  pass: { label: "通过", tone: "good" },
  fail: { label: "未通过", tone: "danger" },
  unknown: { label: "未知", tone: "warn" },
};

export const recommendationCopy: Record<string, { label: string; tone: BadgeTone }> = {
  pursue: { label: "建议推进", tone: "good" },
  review: { label: "人工复核", tone: "warn" },
  hold: { label: "暂缓（待补信息）", tone: "warn" },
  drop: { label: "建议放弃", tone: "danger" },
};

export const decisionActionCopy: Record<string, string> = {
  pursue: "推进跟进",
  hold: "暂缓观察",
  drop: "放弃机会",
};
