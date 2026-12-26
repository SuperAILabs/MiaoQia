/* 由 tools/contracts（mqc generate）从 contracts/schemas 生成，请勿手改。 */

/**
 * 十进制字符串，避免浮点误差
 */
export type Decimal = string;
/**
 * 集合在取值时点的实际成员。成员不多于 200 个时内联 members；更多时存对象存储并以 members_object 引用，两者都以 members_hash 校验
 */
export type MembershipSnapshot = {
  /**
   * 成员关系的取值时点：持续型推进取本期结束时间，事件触发的求值取逻辑求值时间；集团成员按该时点有效的控制关系，不用之后才生效或撤销的关系
   */
  as_of: string;
  /**
   * 成员来源的版本：租户清单为 context_version，集团为实体图谱关系版本，市场为所用统计版本
   */
  source_version: string;
  member_count: number;
  /**
   * @maxItems 200
   */
  members?: SubjectRef[];
  /**
   * 成员清单的对象存储键（不含签名地址）
   */
  members_object?: string;
  /**
   * 按成员标识排序后的清单哈希
   */
  members_hash: string;
} & MembershipSnapshot1;
/**
 * 目标对象类型（业务架构第 3 节）
 */
export type SubjectType = "project" | "domain_fact" | "organization" | "market" | "relationship" | "program";
/**
 * 类型化 ULID，前缀登记在 contracts/identifiers.yaml
 */
export type UlidId = string;
export type MembershipSnapshot1 = {
  [k: string]: unknown;
};
/**
 * 已判定的资质状态：有效或过期（含双方一致或已确认）。待核对不在此列，单列于 qualifications_pending
 */
export type QualificationStatus = "valid" | "expired";
/**
 * 以组织为主体的司法与信用记录：失信被执行人、限制消费、被执行人、行政处罚、裁判文书、信用评价。主体为自然人的记录不进入本信息领域；记录中出现的自然人进入 persons。
 */
export type CreditRecord = PublicFactMeta & {
  info_domain: "INF-CRED";
  id: string;
  record_type: "dishonest" | "consumption_limit" | "enforcement" | "penalty" | "judgment" | "credit_rating";
  subject: OrgRef;
  case_or_doc_no: Text;
  authority?: OrgRef;
  filed_on?: Instant;
  published_on?: Instant;
  amount?: Money;
  /**
   * 已履行、已结案、已移出名单或已修复
   */
  resolved: boolean;
  status_raw?: Text;
  resolved_on?: Instant;
  enforcement?: {
    performance?: "not_performed" | "partially_performed" | "performed";
    unperformed_amount?: Money;
  };
  penalty?: {
    penalty_types?: ("warning" | "fine" | "confiscation" | "suspension" | "license_revocation" | "other")[];
    violation?: Text;
    legal_basis?: Text;
  };
  judgment?: {
    /**
     * 主体在本案中的地位
     */
    role: "plaintiff" | "defendant" | "third_party" | "applicant" | "respondent";
    cause?: Text;
    procedure?: "first_instance" | "second_instance" | "retrial" | "enforcement" | "other";
    /**
     * 组织当事人；自然人当事人不记录身份
     */
    counterparties?: OrgRef[];
    outcome?: Text;
  };
  rating?: {
    scheme?: Text;
    level: string;
    valid?: DateRange;
  };
  persons?: Person[];
  [k: string]: unknown;
};
export type EvaluationMethod = "lowest_price" | "comprehensive_scoring" | "other";
/**
 * 原始制品稳定对象键/引用，不是短时签名URL
 */
export type EventArtifactRef = string;
/**
 * @minItems 1
 */
export type EventChangedFields = [string, ...string[]];
export type EventEntityId = string;
export type EventFactId = string;
export type EventInfoDomain = string;
export type EventOccurredAt = string;
export type EventQualityStatus = "ok" | "warning" | "suspect";
export type EventRelationshipId = string;
export type EventRevisionRef = string;
/**
 * 有效权利集合；撤回全部权利时允许为空。与事实的溯源rights_tags不同。
 */
export type EventRightsSet = string[];
/**
 * @minItems 1
 */
export type EventRightsTags = [string, ...string[]];
export type EventSha256 = string;
export type EventSnapshotRef = string;
export type EventSourceId = string;
export type EventVersion = number;
/**
 * 投资项目从备案核准到竣工的一条审批或许可记录。跨信息领域的投资项目实体（Project）由 entity-graph 拥有，本记录以 investment_project_id 引用。
 */
export type InvestmentRecord = PublicFactMeta & {
  info_domain: "INF-INVP";
  id: string;
  /**
   * 备案、核准、可研批复、环评批复、用地批复、规划许可、施工许可、竣工验收备案
   */
  record_type:
    | "filing"
    | "approval"
    | "feasibility_approval"
    | "eia_approval"
    | "land_approval"
    | "planning_permit"
    | "construction_permit"
    | "completion_filing";
  project_code?: Text;
  project_name: Text;
  /**
   * entity-graph 的投资项目实体
   */
  investment_project_id?: string;
  /**
   * 关联的采购项目聚合（如施工许可对应的施工招标项目），由聚合规则维护
   */
  procurement_project_id?: string;
  owner?: OrgRef;
  authority?: Text;
  document_no?: Text;
  decided_on: Instant;
  location?: Region;
  total_investment?: Money;
  funding_source?: Text;
  construction_scale?: Text;
  industry?: Category;
  construction_permit?: {
    contractor?: OrgRef;
    designer?: OrgRef;
    supervisor?: OrgRef;
    surveyor?: OrgRef;
    contract_amount?: Money;
    area_sqm?: Decimal;
    planned_period?: DateRange;
  };
  completion?: {
    completed_on?: Instant;
    actual_cost?: Money;
  };
  [k: string]: unknown;
};
export type ProcurementCategory = "goods" | "works" | "services";
/**
 * 一条公告按原文表达的领域事实（随解析修订产生新版本）。跨公告的当前状态见 procurement-project.schema.json。未分包的公告使用公告内兼容容器（lot_key = "1"）；默认容器不证明存在可跨公告关联的标包。
 */
export type Notice = PublicFactMeta & {
  id: string;
  info_domain: "INF-PROC";
  notice_type: NoticeType;
  trading_system?: TradingSystem;
  method?: ProcurementMethod;
  procurement_category?: ProcurementCategory;
  title: Text;
  notice_code?: Text;
  project_code?: Text;
  approval_code?: Text;
  /**
   * 当前归并到的采购项目。权威记录是 domain-intelligence 的 AggregationLink，本字段为其当前指针
   */
  project_id?: string;
  /**
   * 公告中显式引用的前序公告
   */
  related_notice_ids?: string[];
  buyer?: OrgRef;
  agency?: OrgRef;
  project_owner?: OrgRef;
  single_source_supplier?: OrgRef;
  location?: Region;
  funding_source?: Text;
  budget?: Money;
  max_price?: Money;
  /**
   * @minItems 1
   */
  lots: [LotSection, ...LotSection[]];
  amendment?: AmendmentSection;
  contract?: ContractSection;
  acceptance?: AcceptanceSection;
  ending?: EndingSection;
  contacts?: Contact[];
  award_amount?: Money;
  /**
   * 结果主体/标包只在当前不可得附件中，已记录quality警告时为true；不伪造中标人
   */
  result_details_pending?: boolean;
  /**
   * 公告采购主题；不表示中标人实际供货，不代替真实items或标包品类。固定字段证据及独立范围复核由recipe验证。
   *
   * @minItems 1
   */
  subject_categories?: [
    {
      category: Category;
      prov: Provenance;
      scope: "notice_subject";
      /**
       * 固定源字段JSON Pointer（常用 /title/value 或 /body）
       */
      source_field: string;
    },
    ...{
      category: Category;
      prov: Provenance;
      scope: "notice_subject";
      /**
       * 固定源字段JSON Pointer（常用 /title/value 或 /body）
       */
      source_field: string;
    }[]
  ];
  /**
   * Level 2 宽松核验的灵活业务属性键值对（如维保期、质保期、交付周期、核心参数、行业门槛），由原文逐字定位锚定证据
   *
   * @minItems 1
   * @maxItems 12
   */
  flexible_attributes?:
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ]
    | [
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        },
        {
          key: string;
          value: string;
          prov: Provenance;
        }
      ];
  /**
   * Level 3 LLM提炼的业务语义检索标签（如三甲医院、智慧园区、信创替代、维保服务），须附锚定原文证据
   *
   * @minItems 1
   * @maxItems 10
   */
  semantic_tags?:
    | [
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ]
    | [
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        },
        {
          tag: string;
          prov: Provenance;
        }
      ];
  /**
   * Level 3 LLM提炼的高信噪比业务检索词表（设备/品目/行业别名/品牌中英简称/核心资质与场景），须附锚定原文证据
   *
   * @minItems 1
   * @maxItems 32
   */
  search_keywords?: [
    {
      keyword: string;
      prov: Provenance;
    },
    ...{
      keyword: string;
      prov: Provenance;
    }[]
  ];
  /**
   * Level 3 LLM生成的招采决策摘要，禁止幻觉编造数字，须附锚定原文证据
   */
  decision_brief?: {
    summary: string;
    prov: Provenance;
  };
  [k: string]: unknown;
};
/**
 * 意向、计划、资格预审、招标、谈判、磋商、询价、单一来源公示、框架协议征集、更正、澄清、终止、候选人公示、中标/成交结果、流标/废标、合同、验收、最高限价独立公告、供应商名录征集（不等同框架协议）
 */
export type NoticeType =
  | "intent"
  | "plan"
  | "prequalification"
  | "tender"
  | "negotiation"
  | "consultation"
  | "inquiry"
  | "single_source"
  | "framework"
  | "amendment"
  | "clarification"
  | "termination"
  | "candidate"
  | "award"
  | "failure"
  | "contract"
  | "acceptance"
  | "price_limit"
  | "supplier_enrollment";
/**
 * 政府采购、依法必须招标的工程建设项目、国企自主采购
 */
export type TradingSystem = "government_procurement" | "construction_bidding" | "soe_procurement";
/**
 * 公开招标、邀请招标、竞争性谈判、竞争性磋商、询价、单一来源、框架协议、比选、直接采购、电商采购、其他、公开遴选
 */
export type ProcurementMethod =
  | "open_tender"
  | "invited_tender"
  | "negotiation"
  | "consultation"
  | "inquiry"
  | "single_source"
  | "framework"
  | "comparison"
  | "direct"
  | "e_mall"
  | "other"
  | "selection";
/**
 * 列入或移出经营异常名录（含严重违法失信名单）的记录。移出时在同一事实上产生新版本。
 */
export type OrgAbnormal = PublicFactMeta & {
  info_domain: "INF-ORG";
  id: string;
  subject: OrgRef;
  /**
   * 经营异常名录、严重违法失信名单
   */
  list_type: "abnormal_operation" | "serious_violation";
  reason?: Text;
  reason_code?: "no_annual_report" | "unreachable_address" | "false_disclosure" | "non_disclosure" | "other";
  listed_on: Instant;
  decision_authority?: Text;
  removed_on?: Instant;
  removal_reason?: Text;
  [k: string]: unknown;
};
/**
 * 登记信息的一条变更记录。before / after 保留原文变更前后内容（含法定代表人、高管、自然人股东）；组织股东变化另以结构化方式记录。
 */
export type OrgChange = PublicFactMeta & {
  [k: string]: unknown;
} & {
  info_domain: "INF-ORG";
  id: string;
  subject: OrgRef;
  change_type: OrgChangeType;
  change_item_raw?: Text;
  changed_on?: Instant;
  before?: Text;
  after?: Text;
  status_after?: OrgStatus;
  capital_before?: Money;
  capital_after?: Money;
  org_shareholders_added?: OrgRef[];
  org_shareholders_removed?: OrgRef[];
  status_after_prov?: Provenance;
  [k: string]: unknown;
};
export type OrgChangeType =
  | "name"
  | "address"
  | "legal_representative"
  | "executive"
  | "equity"
  | "capital"
  | "scope"
  | "status"
  | "enterprise_type"
  | "other";
/**
 * 存续（在业）、停业、吊销、注销、迁出
 */
export type OrgStatus = "active" | "suspended" | "revoked" | "cancelled" | "moved_out";
/**
 * 有限责任公司、股份有限公司、全民所有制、集体所有制、合伙企业、个人独资企业、外商投资企业、分支机构、个体工商户、事业单位、社会组织、其他
 */
export type OrgEnterpriseType =
  | "limited_liability"
  | "joint_stock"
  | "state_owned"
  | "collective"
  | "partnership"
  | "sole_proprietorship"
  | "foreign_invested"
  | "branch"
  | "individual_business"
  | "public_institution"
  | "social_organization"
  | "other";
/**
 * 来源公示的企业登记信息或明确标记的合成测试登记夹具，随来源变化产生新版本；夹具不得用于生产组织核验。
 */
export type OrgRegistration = PublicFactMeta & {
  info_domain: "INF-ORG";
  id: string;
  subject: OrgRef;
  /**
   * 统一社会信用代码
   */
  uscc?: string;
  name: Text;
  former_names?: Text[];
  enterprise_type?: OrgEnterpriseType;
  enterprise_type_raw?: Text;
  status?: OrgStatus;
  established_on?: Instant;
  business_term?: DateRange;
  registered_capital?: Money;
  paid_in_capital?: Money;
  region?: Region;
  address?: Text;
  industry?: Category;
  business_scope?: Text;
  registration_authority?: Text;
  approved_on?: Instant;
  legal_representative?: Person;
  shareholders?: OrgShareholder[];
  branches?: OrgRef[];
  parent?: OrgRef;
  uscc_prov?: Provenance;
  status_prov?: Provenance;
  legal_representative_prov?: Provenance;
  /**
   * 显式合成登记夹具；不构成真实工商登记或已解析的生产组织身份
   */
  record_scope?: "fixture";
  [k: string]: unknown;
};
/**
 * 采购项目的独立不可变聚合版本。字段prov指向所选公告版本证据，成员固定版本保存在聚合依赖中。当前实现支持有依据的招标/中标归并，其他生命周期不自动应用。
 */
export type ProcurementProject = PublicFactMeta & {
  id: string;
  info_domain: "INF-PROC";
  stage:
    | "intent"
    | "announced"
    | "amended"
    | "evaluating"
    | "candidate_published"
    | "awarded"
    | "failed"
    | "terminated"
    | "contracted"
    | "accepted"
    | "shortlisted"
    | "acceptance_failed"
    | "partially_accepted"
    | "acceptance_pending";
  trading_system?: TradingSystem;
  method?: ProcurementMethod;
  procurement_category?: ProcurementCategory;
  title: Text;
  project_code?: Text;
  approval_code?: Text;
  /**
   * 所属投资项目（entity-graph 的 Project 实体）的便捷字段：仅在整个采购项目归属唯一、已确认的投资项目时出现。归属以 entity-graph 的 part_of 归属边为准（可按标包、可归属多个项目、可修订撤销），时间线与项目链按归属边查询，不以本字段为不变量
   */
  investment_project_id?: string;
  buyer?: OrgRef;
  agency?: OrgRef;
  project_owner?: OrgRef;
  location?: Region;
  budget?: Money;
  award_amount?: Money;
  /**
   * 有发布时间时按发布时间排序，否则按稳定公告标识排序。
   *
   * @minItems 1
   */
  notice_ids: [string, ...string[]];
  first_published_at?: Instant;
  /**
   * 项目下是否仍存在在招/二次重招标包（与单调顶层 stage 正交，多包局部中标+局部在招时为 true）。
   */
  has_open_lots?: boolean;
  /**
   * 已确认标包；空数组表示尚无已确认标包，不能把公告默认容器1推断成跨公告标包。
   *
   * @minItems 0
   */
  lots: ProjectLot[];
  /**
   * 成员固定版本的公开投影，与notice_ids及权威聚合依赖逐值一致；旧版本可缺省。
   *
   * @minItems 1
   */
  notice_refs?: [
    {
      id: string;
      version: number;
    },
    ...{
      id: string;
      version: number;
    }[]
  ];
  [k: string]: unknown;
};
/**
 * 记录取值的无损表示：数字一律保留来源的十进制原文为字符串（不经浮点，避免 2^53 以上整数和小数在各语言中改值），文本为字符串，布尔保留布尔，数组与对象逐层同样表示；来源的 null 在对象中以省略该字段表示（字段缺失即未知），在数组中保留为 null 以保持元素位置（不删除元素）。CSV、XML 的取值本来就是文本。value_hash 按此表示做 RFC 8785 规范化后计算，各语言一致
 */
export type RecordValue =
  | string
  | boolean
  | (RecordValue | null)[]
  | {
      [k: string]: RecordValue;
    };
/**
 * detection 对一个求值单位按租户策略求值得到的结果（草案；语义见 docs/03-architecture/11-policy-dsl.md 第 4 节与 subsystems/detection.md）。同一策略对同一求值单位（subject 的 type、id 与 part_id）只有一条信号；求值单位状态变化导致的处置变化以 SignalUpdate 追加记录，并更新本对象的当前处置。no_signal 不产生信号。
 */
export type Signal = TenantMeta & {
  id: string;
  /**
   * 租户启用的商业目标 TenantObjective
   */
  objective_id: string;
  /**
   * 应用领域包中的目标编号，如 APP-TENDER.A01
   */
  objective_code: string;
  policy: PolicyRef;
  subject: SubjectRef;
  disposition: "pursue_candidate" | "review_candidate" | "watch_signal" | "excluded";
  /**
   * 存在按 missing: review 处理的未知硬条件
   */
  needs_review?: boolean;
  /**
   * 同一策略下的排序分，不代表成交概率
   */
  score: number;
  /**
   * excluded 时的原因代码（应用领域包 reason_codes 登记）
   */
  reason_code?: string;
  trace: RuleTrace[];
  /**
   * 特征快照：特征名 → 值；未知的特征不出现，不含其他租户的信息
   */
  features?: {
    [k: string]: unknown;
  };
  view_snapshot_hash: string;
  context_snapshot_version: number;
  /**
   * 逻辑求值时间，即触发事件的时间（表达式中的 now）
   */
  evaluated_at: string;
  trigger_event_id: string;
  /**
   * open 待处理；triaged 已由用户调整处置；converted 已发起研究或推进；dismissed 用户忽略；closed 求值单位进入终态（如截止、终止）后关闭
   */
  status: "open" | "triaged" | "converted" | "dismissed" | "closed";
  /**
   * 已追加的 SignalUpdate 数
   */
  update_count: number;
  [k: string]: unknown;
};

export interface AcceptanceSection {
  id: string;
  contract_id?: string;
  accepted_at?: Instant;
  result?: "passed" | "partial" | "failed";
  contract_code?: Text;
  contract_name?: Text;
  supplier?: OrgRef;
  opinion?: Text;
  result_prov?: Provenance;
  scope?: Text;
  dispute?: Text;
  /**
   * 裁判结论原文段落分别溯源；技术质量、合同解除及付款结论分别保留，不把当事人主张作为法院结论。
   *
   * @minItems 1
   */
  judicial_outcome?: [Text, ...Text[]];
}
export interface Instant {
  /**
   * UTC；精度为日时取原始时区当日零点换算为 UTC
   */
  value: string;
  precision: "year" | "month" | "day" | "minute" | "second";
  tz_raw?: string;
  prov: Provenance;
}
/**
 * 字段溯源：证据位置、提取方法与置信度
 */
export interface Provenance {
  /**
   * 只能引用 evidence 的 ev_ 标识，不接受其他类型标识
   */
  evidence_ref: string;
  method: "rule" | "model" | "manual";
  confidence: number;
  /**
   * 解析器标识与版本
   */
  extractor?: string;
}
export interface Text {
  value: string;
  prov: Provenance;
}
/**
 * 组织引用：保留原文名称，解析结果引用 entity-graph 的组织
 */
export interface OrgRef {
  name_raw: string;
  org_id?: string;
  /**
   * 统一社会信用代码（原文出现时）
   */
  uscc?: string;
  resolution_confidence?: number;
  prov: Provenance;
  address?: Text;
  uscc_prov?: Provenance;
}
export interface AmendmentSection {
  /**
   * 已解析的前序公告标识；暂未归并时允许为空，保留 original_reference 并进入复核，不伪造标识
   */
  amends_notice_ids: string[];
  changes: {
    id: string;
    /**
     * 被更正公告中的字段 JSON Pointer，如 /lots/0/deadlines/1/at；无法定位时为说明性路径并降为人工复核
     */
    field_path: string;
    before?: unknown;
    after?: unknown;
    prov: Provenance;
  }[];
  original_reference?: Text;
  summary?: Text;
}
export interface Attachment {
  name: string;
  snapshot_ref?: string;
  media_type?: string;
}
/**
 * 结果或合同公告中实际中标/成交的标的明细（中标方投标的产品），与公告要求侧的 item 分开：brand/model 是中标产品，不是 item 的 brand_required/model_required。可能无法与要求标的一一对应
 */
export interface AwardedItem {
  /**
   * 能一一对应时引用要求侧标的；无法对应或原文未列要求标的时省略
   */
  item_id?: string;
  name: Text;
  categories?: Category[];
  spec?: Text;
  brand?: Text;
  model?: Text;
  manufacturer?: OrgRef;
  quantity?: Quantity;
  unit_price?: Money;
  unit_price_unit?: Text;
  total_price?: Money;
  /**
   * 该标的报价的含税/不含税口径
   */
  tax_regime?: "tax_included" | "tax_excluded" | "vat_rate_stated" | "unknown";
  tax_regime_prov?: Provenance;
  delivery_scope?: Text;
}
export interface Category {
  /**
   * 分类体系，如 gov-procurement-catalog、industry:building-materials
   */
  scheme: string;
  scheme_version: string;
  code: string;
  name_raw?: string;
  confidence?: number;
}
export interface Quantity {
  value: Decimal;
  /**
   * 归一单位
   */
  unit?: string;
  unit_raw?: string;
  prov: Provenance;
}
export interface Money {
  value: Decimal;
  currency: string;
  /**
   * 原文写法，如“120.5 万元”
   */
  raw?: string;
  /**
   * 是否含税；原文未说明时不出现
   */
  tax_included?: boolean;
  prov: Provenance;
}
/**
 * 页面坐标（左上角为原点，单位为点），用于界面高亮
 */
export interface Bbox {
  x: number;
  y: number;
  w: number;
  h: number;
}
/**
 * 开标记录、候选人或中标结果中的一名投标人
 */
export interface BidResult {
  id: string;
  stage: "opening" | "candidate" | "award";
  bidder: OrgRef;
  /**
   * @minItems 1
   */
  consortium_members?: [OrgRef, ...OrgRef[]];
  rank?: number;
  is_winner?: boolean;
  price?: Money;
  score?: number;
  price_rate?: Rate;
  /**
   * 普通中标或框架第一阶段入围；入围不代表第二阶段成交/签约
   */
  result_kind?: "contract_award" | "framework_shortlist";
  consortium_lead?: OrgRef;
  /**
   * 报价金额含义；年单价合计、单价和估算额不得当项目总成交额
   */
  price_kind?: "total" | "unit" | "annual_unit_sum" | "estimated_total";
  price_kind_prov?: Provenance;
  /**
   * 该投标人中标或成交的标的明细（原文列出时）；缺失表示原文未列或未标注，不推断为与要求标的相同
   *
   * @minItems 1
   */
  awarded_items?: [AwardedItem, ...AwardedItem[]];
}
/**
 * 百分比报价或限价；100 表示 100%，不得写入 money 或换算为项目总价
 */
export interface Rate {
  value: string;
  raw?: string;
  basis?: Text;
  prov: Provenance;
}
/**
 * 文档中的一个块；index 在文档内从 0 连续编号，是定位的主坐标
 */
export interface Block {
  index: number;
  kind: "heading" | "paragraph" | "list_item" | "table";
  /**
   * 仅 heading
   */
  level?: number;
  /**
   * heading、paragraph、list_item 的纯文本；字符区间以 Unicode 码点计
   */
  text?: string;
  /**
   * 仅 table：完整网格，每行列数相同；合并单元格的覆盖位置以 covered_by 指向起始单元格
   */
  rows?: Cell[][];
  /**
   * 分页文档的页码
   */
  page?: number;
  bbox?: Bbox;
}
export interface Cell {
  text: string;
  row_span?: number;
  col_span?: number;
  header?: boolean;
  /**
   * 被合并单元格覆盖的位置：表格按完整网格存放，覆盖位置的 text 为空并指向起始单元格
   */
  covered_by?: {
    row: number;
    col: number;
  };
}
/**
 * 期间对比的基准。基准期与本期使用同一统计口径与成员取值规则；口径或成员版本不同时须在产物中说明，不直接相减
 */
export interface Comparison {
  kind: "previous_period" | "same_period_last_year" | "custom";
  baseline: Period;
  baseline_members?: MembershipSnapshot;
  baseline_ref?: UlidId;
}
/**
 * 统计或研究的实际期间，左闭右开。滚动窗口（如近 12 个月）在使用时换算为实际起止并记录在此，不只记窗口长度
 */
export interface Period {
  start: string;
  end: string;
  granularity?: "day" | "week" | "month" | "quarter" | "year" | "custom";
  /**
   * 归入期间所依据的事实时间字段（例如结果公告的 published_at、合同的 signed_on），由统计口径声明；不用记录或采集时间代替
   */
  time_basis: string;
  time_zone?: string;
}
/**
 * 目标对象引用 {type, id, version}。id 前缀须与 type 匹配：project 为实体图谱 prj_（跨公告、跨信息领域的业务项目）；domain_fact 为领域事实标识（如 pp_ 采购项目、ntc_ 公告、crd_ 信用记录）；organization 为 org_；market 为 mkt_；relationship 为 rel_；program 为 prg_。version 为被引用对象在求值或判断时的版本，domain_fact 必填；实体图谱对象的版本语义尚未定义，暂为可选。part_id 指向对象内部的求值单位（如采购项目的标包 lot_）。
 */
export interface SubjectRef {
  type: SubjectType;
  id: UlidId;
  version?: number;
  part_id?: UlidId;
}
/**
 * 公开业务联系人，可明文检索与进入模型；姓名、电话、邮箱分别带证据定位，未知字段省略
 */
export interface Contact {
  role: "buyer" | "agency" | "other" | "project_owner" | "technical_support" | "supervisor";
  name?: string;
  phone?: string;
  email?: string;
  organization?: OrgRef;
  name_prov?: Provenance;
  phone_prov?: Provenance;
  email_prov?: Provenance;
}
/**
 * 策略表达式的 profile 变量。规模上界与 contracts/policy/cel-environment.yaml 的 size_bounds 一致。超出上界时不截断（截断会丢掉我方主体或可满足的主体而误判）：我方主体超过 10 个时省略 org_ids 与 entities，依赖它们的条件为未知；某主体待核对超过 20 项时省略 entities，资质条件为未知；两种情况都告警
 */
export interface ContextPolicyView {
  /**
   * 我方主体（集团客户的多个法人）。尚未关联本企业时不出现（不用空列表）：依赖它的条件读取不存在的字段为未知，例如“拟定供应商不是我方”不能成立
   *
   * @minItems 1
   * @maxItems 10
   */
  org_ids?:
    | [string]
    | [string, string]
    | [string, string, string]
    | [string, string, string, string]
    | [string, string, string, string, string]
    | [string, string, string, string, string, string]
    | [string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string];
  /**
   * 行业包分类体系的品类代码
   */
  offering_categories: string[];
  /**
   * GB/T 2260 行政区划代码；上级包含全部下级
   */
  service_regions: string[];
  /**
   * 自有或授权的品牌
   */
  brands: string[];
  /**
   * 我方主体 org_id → 资质状态表。键是 org_ids 的子集；GetContextSnapshot 为 org_ids 中每个主体都给出状态表（没有任何资质记录的主体给空表，未声明录全）。资质条件遍历全部 org_ids，缺状态表的主体按未知参与，不按不具备处理；未关联本企业时不出现
   */
  entities?: {
    [k: string]: EntityQualifications;
  };
}
/**
 * 一个我方主体的资质状态表（以 org_id 为键放在 entities 中）。某项资质要求对本主体的判定：在 qualifications 中有效为满足、过期为不具备；在 qualifications_pending 中为未知；都不在时，qualifications_complete 为真则不具备，否则未知。同一代码不同时出现在 qualifications 与 qualifications_pending 中
 */
export interface EntityQualifications {
  /**
   * 资质代码 → 状态；代码属于平台登记资质体系（行业包资质模板映射），与事实视图中换算后的要求代码同一体系
   */
  qualifications: {
    [k: string]: QualificationStatus;
  };
  /**
   * 待核对的资质代码（来源观察冲突，等待 can_edit_profile 成员确认）
   *
   * @maxItems 20
   */
  qualifications_pending:
    | []
    | [string]
    | [string, string]
    | [string, string, string]
    | [string, string, string, string]
    | [string, string, string, string, string]
    | [string, string, string, string, string, string]
    | [string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string, string, string]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ];
  /**
   * 该主体已声明“资质已录全”（写入档案版本与审计）
   */
  qualifications_complete: boolean;
}
/**
 * customer-context.GetContextSnapshot 按（租户、组织单元、上下文版本）返回的合成结果中供策略求值读取的部分（草案；规则见 docs/01-product/prd/02-profile-and-objectives.md F3 与 docs/03-architecture/subsystems/customer-context.md）。policy_view 即策略表达式中的 profile 变量。字段缺失表示未知，不使用 null。
 */
export interface ContextSnapshot {
  tenant_id: string;
  /**
   * 目标所在的组织单元（identity 的 OrgUnit；标识前缀随 identity 契约登记）
   */
  org_unit_id: string;
  /**
   * 租户上下文版本；档案、清单与单元覆盖的每次提交在同一事务中递增
   */
  context_version: number;
  /**
   * 合成所用的单元链，从目标所在单元到根单元；逐项取值时未覆盖继承上级，显式空集合不继承
   *
   * @minItems 1
   */
  unit_chain: [string, ...string[]];
  policy_view: ContextPolicyView;
}
export interface ContractSection {
  id: string;
  lot_id?: string;
  supplier: OrgRef;
  amount: Money;
  signed_at?: Instant;
  term_start?: Instant;
  term_end?: Instant;
  code?: Text;
  name?: Text;
  /**
   * 原文明确金额语义时填写；最高合同金额不得当作实际成交额
   */
  amount_kind?: "total" | "ceiling" | "estimated";
  conditions?: ProcurementConditions;
  amount_kind_prov?: Provenance;
  /**
   * 合同标的明细（原文列出时）
   *
   * @minItems 1
   */
  items?: [AwardedItem, ...AwardedItem[]];
}
/**
 * 公告与项目标包共用的带证据采购条件；只记录已确认的原文，不把模板未选项当成事实
 */
export interface ProcurementConditions {
  scope?: Text;
  delivery_period?: Text;
  delivery_location?: Text;
  payment_terms?: Text;
  document_access?: Text;
  submission_place?: Text;
  opening_place?: Text;
  consortium_terms?: Text;
  sme_policy?: Text;
  imported_products?: Text;
  agent_participation?: Text;
  contract_pricing?: Text;
  planned_publication?: Text;
  delivery_region?: Region;
}
export interface Region {
  /**
   * GB/T 2260 行政区划代码
   */
  code: string;
  name_raw?: string;
  prov: Provenance;
  /**
   * GB/T 2260 代码表版本（如民政部发布年份 2024）；缺失表示按观察时有效的代码表、版本未知。历史统计保留原代码与版本，跨版本换算是派生数据，另记换算表版本与依据，不改写原值
   */
  scheme_version?: string;
}
/**
 * 公共域领域事实的通用字段（数据架构第 5、7 节）
 */
export interface PublicFactMeta {
  id: UlidId;
  schema_version: string;
  /**
   * 领域事实版本号
   */
  version: number;
  info_domain: string;
  snapshot_ref: string;
  revision_ref: string;
  /**
   * @minItems 1
   */
  rights_tags: [string, ...string[]];
  classification: "public" | "internal" | "sensitive" | "personal";
  published_at?: Instant;
  observed_at: string;
  recorded_at: string;
  quality?: Quality;
  [k: string]: unknown;
}
export interface Quality {
  status: "ok" | "warning" | "suspect";
  warnings?: {
    code: string;
    /**
     * JSON Pointer
     */
    field_path?: string;
    message?: string;
  }[];
}
export interface DateRange {
  from?: Instant;
  to?: Instant;
}
/**
 * 自然人（法定代表人、自然人股东、高管、联系人等）。公开来源的个人业务信息按公开数据处理
 */
export interface Person {
  name: string;
  /**
   * 原文职务，如 董事长、执行董事、经理
   */
  role?: string;
}
export interface Deadline {
  id: string;
  type:
    | "registration_end"
    | "doc_obtain_end"
    | "clarification_end"
    | "bid_submission"
    | "bid_opening"
    | "publicity_end"
    | "registration_start"
    | "doc_obtain_start"
    | "bid_bond_end"
    | "site_visit"
    | "clarification_meeting";
  at: Instant;
}
/**
 * 派生证据：一个由确定性转换计算出的取值（例如按“自公告发布之日起 20 日”推算的截止时间、按区划新旧版本对照转换的代码、单位换算后的金额），记录全部输入的版本与证据、转换的标识与版本及所用参考数据的版本，使取值可按版本重放。与文档证据、记录证据共用 ev_ 标识空间，由 evidence 分配（草案）。模型推断不属于派生，走解析或增强并带各自的证据。
 */
export interface DerivationEvidenceRef {
  id: string;
  kind: "derivation";
  /**
   * 转换标识与版本，由信息领域包或平台登记；同一版本对同样输入必须给出同样结果。版本固定全部影响结果的依赖：转换参数、时区、舍入与精度规则等，任一变化都发布新版本
   */
  transform: string;
  /**
   * 按转换参数顺序排列。上界是单条派生证据的资源上限，不决定语义：字段派生与统计按计算目的区分，不按输入个数区分。超出上界时登记被拒绝，不截断；字段派生拆成多级，中间结果各自登记派生证据
   *
   * @minItems 1
   * @maxItems 64
   */
  inputs: [DerivationInput, ...DerivationInput[]];
  /**
   * 转换所用参考数据的版本（区划代码表、节假日表、计量单位表等）
   */
  reference_data?: ReferenceDataVersion[];
  /**
   * 派生取值按 RFC 8785 规范化后的哈希
   */
  value_hash: string;
}
export interface DerivationInput {
  /**
   * 该输入取值的证据；输入来自领域事实字段时为该版本中该字段的 provenance.evidence_ref。证据链沿派生证据向下必须无环，末端都是文档证据或记录证据
   */
  evidence_ref: string;
  fact_ref?: FactVersionRef;
  /**
   * fact_ref 所指事实内的 JSON Pointer
   */
  field_path?: string;
}
export interface FactVersionRef {
  id: UlidId;
  /**
   * 领域事实版本号（public_fact_meta.version），固定引用，不随当前版本指针变化
   */
  version: number;
}
export interface ReferenceDataVersion {
  /**
   * 参考数据标识，例如 gb2260、cn-holidays
   */
  name: string;
  /**
   * 必须对应不可变且可取得的内容；同一版本不得重新发布为不同内容
   */
  version: string;
}
/**
 * 终止、流标或废标
 */
export interface EndingSection {
  ending_type: "terminated" | "failed_bid" | "voided";
  /**
   * 涉及的标包；为空表示全部
   */
  lot_keys?: string[];
  reason?: Text;
}
/**
 * 妙洽CloudEvents 1.0结构化JSON配置；时间和对象载荷为本平台必填；未知信封字段拒绝，空域字段省略。
 */
export interface EventEnvelope {
  specversion: "1.0";
  id: string;
  source: string;
  type: string;
  time: string;
  subject?: string;
  datacontenttype: "application/json";
  dataschema?: string;
  miaoqiazone: "public" | "tenant" | "platform";
  /**
   * 已验证的租户标识；新分配使用登记的tnt_ULID，不能从业务参数派生。
   */
  miaoqiatenant?: string;
  miaoqiacell?: string;
  traceparent?: string;
  /**
   * 由对应AsyncAPI消息Schema校验；信封Schema仅要求对象。
   */
  data: {
    [k: string]: unknown;
  };
}
/**
 * 可被引用的证据片段：指向某个快照在某个处理管线版本下的规范化文档中的一个位置。由 evidence 分配 ev_ 标识；字段溯源（provenance.evidence_ref）与研究报告引用都指向它。
 */
export interface EvidenceRef {
  id: string;
  snapshot_ref: string;
  pipeline_version: string;
  locator: Locator;
  /**
   * 被引用原文片段的哈希，用于校验定位未漂移
   */
  quote_hash: string;
}
/**
 * 证据定位：块序号 + 可选的表格单元 + 字符区间 [char_start, char_end)；跨多个连续块时用 block_end，原文为各块文本直接拼接后的区间（如分两行排版的标题）
 */
export interface Locator {
  block: number;
  row?: number;
  col?: number;
  char_start?: number;
  char_end?: number;
  /**
   * 跨块定位的最后一个块；char_end 相对该块
   */
  block_end?: number;
}
/**
 * 采购标的
 */
export interface Item {
  id: string;
  name: Text;
  categories?: Category[];
  spec?: Text;
  quantity?: Quantity;
  brand_required?: Text;
  model_required?: Text;
  unit_price?: Money;
  unit_price_unit?: Text;
}
/**
 * 本公告中出现的一个标包
 */
export interface LotSection {
  /**
   * 原文标包号；未分包为 "1"
   */
  lot_key: string;
  /**
   * 归并到的项目标包
   */
  lot_id?: string;
  name?: Text;
  procurement_category?: ProcurementCategory;
  items?: Item[];
  requirements?: Requirement[];
  deadlines?: Deadline[];
  budget?: Money;
  max_price?: Money;
  consortium_allowed?: boolean;
  /**
   * 是否要求原厂授权
   */
  authorization_required?: boolean;
  bid_bond?: Money;
  document_fee?: Money;
  /**
   * 是否接受保函
   */
  bond_guarantee_accepted?: boolean;
  evaluation_method?: EvaluationMethod;
  bid_results?: BidResult[];
  conditions?: ProcurementConditions;
  max_price_rate?: Rate;
  project_name?: Text;
  project_code?: Text;
  project_owner?: OrgRef;
  estimated_contract_amount?: Money;
  ending?: EndingSection;
}
/**
 * 资格与技术要求
 */
export interface Requirement {
  id: string;
  kind:
    | "qualification"
    | "performance"
    | "personnel"
    | "financial"
    | "quality"
    | "credit"
    | "authorization"
    | "consortium"
    | "technical"
    | "other";
  /**
   * 归一的资质或要求代码；无法归一时省略，不使用 null。体系与版本见 code_scheme；缺 code_scheme 的代码按行业包默认资质体系解释，不能跨体系比较
   */
  code?: string;
  text: Text;
  /**
   * 代码所属体系（平台登记，如 qual:mohurd-construction；平台登记体系与映射，不自称拥有外部标准）；只与 code 一起出现
   */
  code_scheme?: string;
  /**
   * 体系版本；只与 code_scheme 一起出现
   */
  code_scheme_version?: string;
  grade_required?: Text;
}
/**
 * evidence 把原始制品（HTML、PDF、Office、扫描件）转换后的统一文档表示，存放于对象存储（数据分层 L1，按 快照 × 处理管线版本 存放）。它是证据定位的坐标系：解析器只读取规范化文档，字段溯源以块序号与字符区间定位。
 */
export interface NormalizedDocument {
  snapshot_ref: string;
  /**
   * 文档处理管线标识与版本
   */
  pipeline_version: string;
  media_type: "text_html" | "application_pdf" | "office_document" | "image_scan" | "plain_text";
  source_url?: string;
  /**
   * 来源页面标题（未经解析器确认）
   */
  title?: string;
  language?: string;
  blocks: Block[];
  /**
   * 附件：各自是独立快照与独立规范化文档
   */
  attachments?: Attachment[];
}
/**
 * 股东：组织股东以组织引用表达，自然人股东以 person 表达
 */
export interface OrgShareholder {
  kind: "organization" | "natural_person";
  org?: OrgRef;
  person?: Person;
  /**
   * 0—1持股比例，原文百分数除以100
   */
  share_ratio?: string;
  subscribed_capital?: Money;
  share_ratio_prov?: Provenance;
}
/**
 * 产生结果的策略版本：租户策略及其所基于的应用领域包模板
 */
export interface PolicyRef {
  policy_id: string;
  policy_version: number;
  template_id: string;
  template_version: string;
}
export interface ProjectLot {
  id: string;
  lot_key: string;
  name?: Text;
  procurement_category?: ProcurementCategory;
  items?: Item[];
  requirements?: Requirement[];
  /**
   * 应用全部更正后的当前时间节点
   */
  deadlines?: Deadline[];
  budget?: Money;
  max_price?: Money;
  consortium_allowed?: boolean;
  authorization_required?: boolean;
  status?:
    | "open"
    | "evaluating"
    | "candidate_published"
    | "awarded"
    | "failed"
    | "terminated"
    | "contracted"
    | "accepted"
    | "shortlisted"
    | "acceptance_failed"
    | "partially_accepted"
    | "acceptance_pending";
  candidates?: BidResult[];
  /**
   * 实际中标/成交供应商，可多家；框架第一阶段入围另存shortlisted_suppliers
   */
  winners?: BidResult[];
  award_amount?: Money;
  contract_ids?: string[];
  conditions?: ProcurementConditions;
  max_price_rate?: Rate;
  project_name?: Text;
  project_code?: Text;
  project_owner?: OrgRef;
  estimated_contract_amount?: Money;
  ending?: EndingSection;
  shortlisted_suppliers?: BidResult[];
}
/**
 * 结构化证据：指向某个快照在某个处理管线版本下的结构化记录集中一条记录的一个字段。与文档证据（evidence-ref）共用 ev_ 标识空间，由 evidence 分配，字段溯源（provenance.evidence_ref）可直接引用（草案）。
 */
export interface RecordEvidenceRef {
  id: string;
  /**
   * 证据形态；文档证据（evidence-ref 1.0）不带本字段
   */
  kind: "record";
  snapshot_ref: string;
  pipeline_version: string;
  /**
   * structured-record 中记录的 key
   */
  record_key: string;
  /**
   * 记录 data 内的 JSON Pointer（RFC 6901）；空串表示整条记录
   */
  field_path: string;
  /**
   * 被引用取值按 RFC 8785 规范化后的哈希，用于校验定位未漂移
   */
  value_hash: string;
}
/**
 * 内部可信边界的请求上下文；Base64URL无填充编码JSON；不接受外部请求提供的此头。
 */
export interface RequestContext {
  principal: {
    id: string;
    kind: "user" | "service" | "service_account";
  };
  /**
   * 已验证的租户标识；新分配使用登记的tnt_ULID，不能从业务参数派生。
   */
  tenant?: string;
  cell?: string;
  purpose?: string;
}
export interface RuleTrace {
  id: string;
  clause: "require" | "exclude" | "watch" | "boost" | "penalize";
  result: "true" | "false" | "unknown";
  /**
   * 导致未知的字段（缺失或证据不达标）
   */
  unknown_fields?: string[];
  /**
   * 渲染后的业务说明
   */
  say?: string;
}
/**
 * 租户域对象的通用字段
 */
export interface TenantMeta {
  id: UlidId;
  tenant_id: string;
  schema_version: string;
  created_at: string;
  updated_at: string;
  [k: string]: unknown;
}
export interface SourceRightsConfirmRequest {
  operation: "fact_read" | "evidence_resolve";
  /**
   * @minItems 1
   * @maxItems 64
   */
  inputs: [SourceRightsInput, ...SourceRightsInput[]];
  receipt: SourceRightsReceipt;
}
export interface SourceRightsInput {
  source_id: string;
  /**
   * @minItems 1
   * @maxItems 16
   */
  tags:
    | [string]
    | [string, string]
    | [string, string, string]
    | [string, string, string, string]
    | [string, string, string, string, string]
    | [string, string, string, string, string, string]
    | [string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string, string]
    | [string, string, string, string, string, string, string, string, string, string, string, string, string, string]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ]
    | [
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string,
        string
      ];
}
export interface SourceRightsReceipt {
  epoch: number;
  expires: number;
  nonce: string;
  mac: string;
}
export interface SourceRightsDecision {
  allowed: boolean;
  display: "none" | "citation_only" | "excerpt" | "full_text";
  redistribution: boolean;
  epoch: number;
  receipt?: SourceRightsReceipt;
}
/**
 * Frozen-corpus read permission only. Immutable original restrictions intersect current restrictions; registration is not source activation. Effective time must precede expiry.
 */
export interface SourceRightsPolicy {
  schema_version: 1;
  entry_id: string;
  version: number;
  source_id: string;
  /**
   * @minItems 1
   * @maxItems 64
   */
  scopes: [
    {
      tenant: string;
      cell: string;
    },
    ...{
      tenant: string;
      cell: string;
    }[]
  ];
  /**
   * @minItems 1
   * @maxItems 3
   */
  purposes:
    | ["interactive" | "monitoring" | "simulation"]
    | ["interactive" | "monitoring" | "simulation", "interactive" | "monitoring" | "simulation"]
    | [
        "interactive" | "monitoring" | "simulation",
        "interactive" | "monitoring" | "simulation",
        "interactive" | "monitoring" | "simulation"
      ];
  display: "none" | "citation_only" | "excerpt" | "full_text";
  effective_at: string;
  expires_at: string;
  redistribution: boolean;
}
export interface SourceRightsResolveRequest {
  operation: "fact_read" | "evidence_resolve";
  /**
   * @minItems 1
   * @maxItems 64
   */
  inputs: [SourceRightsInput, ...SourceRightsInput[]];
}
export interface SourceRightsStatus {
  domain_service: "not_live";
  capability: "frozen_and_public_source_rights";
}
export interface StructuredRecord {
  /**
   * 记录键：优先取来源自身的主键；来源没有主键时由处理管线按 key_rule 生成，不用行号（行号随排序变化）
   */
  key: string;
  /**
   * 记录内容，保留来源字段名，只做字符集与格式解码，不做语义归一（归一属于解析器）。取值无损表示见 record_value
   */
  data: {
    [k: string]: RecordValue;
  };
}
/**
 * evidence 把结构化来源制品（接口响应、数据下载的 JSON/CSV/XML 文件）转换后的统一记录表示，与规范化文档并列存放于对象存储（数据分层 L1，按 快照 × 处理管线版本 存放）。它是结构化证据的坐标系：解析器读取记录集，字段溯源以记录键加字段路径定位（record-evidence-ref）。网页、PDF、Office 文档及其中的表格仍走规范化文档，不转成记录集（草案，规则见 docs/03-architecture/subsystems/evidence.md 第 4 节与 ADR-0011）。
 */
export interface StructuredRecordSet {
  snapshot_ref: string;
  /**
   * 结构化处理管线标识与版本（字符集解码、格式转换、记录键规则）
   */
  pipeline_version: string;
  /**
   * 原始制品格式；表格文件以 CSV 形式导出时记为 text_csv
   */
  media_type: "application_json" | "text_csv" | "application_xml";
  source_url?: string;
  /**
   * 记录键的生成规则说明（例如“统一社会信用代码+处罚决定书文号”）；同一来源对象在不同快照中按同一规则生成，使字段可跨快照对比
   */
  key_rule?: string;
  /**
   * 记录键在一个记录集内唯一（由 SDK 校验）
   */
  records: StructuredRecord[];
}
/**
 * 多对象目标的对象集合（一组跟踪企业、集团的全部成员、一个市场内的组织等）。kind 说明集合如何定义；resolved 记录本次求值、研究或简报实际使用的成员，动态集合据此恢复当次成员，不按当前成员重算
 */
export interface SubjectSet {
  /**
   * tenant_list 为 customer-context 的租户实体清单；group 为以 ref 所指组织为根、按实体图谱控制关系展开的集团成员；market 为租户市场 mkt_ 范围内的对象；explicit 为用户逐个指定
   */
  kind: "tenant_list" | "group" | "market" | "explicit";
  /**
   * kind=tenant_list 时的清单种类
   */
  list_kind?: "customers" | "partners" | "competitors" | "blocked" | "tracked" | "counterparties";
  ref?: SubjectRef;
  resolved: MembershipSnapshot;
}
