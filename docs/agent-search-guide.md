# 妙洽公共检索能力参考指南（Agent 版）

> 状态：现行 · 适用接口：[公共检索契约](../contracts/apis/search/openapi.yaml)

本指南面向自主调用 `POST /v1/search` 与 `POST /v1/search/analytics` 的 AI Agent，完整说明检索系统当前提供的**查询原语、结构化过滤维度、排序与相关性模型、分面聚合、游标分页及市场聚合统计能力**，不预设固定检索流程，供 Agent 依据具体任务目标自主规划检索策略、统计研判与翻页迭代。

---

## 1. 请求与响应契约

- **接口路径**：`POST /v1/search`（`Content-Type: application/json`，严格拒绝未知字段）
- **请求顶层字段**：
  - `query`（必填）：查询条件对象，所有字符串上限 `512` UTF-8 字节，数组上限 `32` 项。
  - `sort`（可选，默认 `relevance`）：排序/意图打分模式（见第 4 节）。
  - `group_by`（可选，默认 `project`，支持 `project` | `none`）：按所属采购项目（`project_id`）折叠去重，同一项目下的采购意向、招标、更正、候选人、中标、合同、验收等多条公告合并返回排序最高（或最符合 `sort`）的一条代表公告；未归属项目的独立公告按单公告保留。传 `group_by: "none"` 可关闭折叠返回原始公告流。设置 `group_by: "project"` 时仅检索 `notice`（未传 `kind` 时自动设为 `notice`），且分页通过 PIT + `from` 在前 `10000` 组内推进。
  - `page_size`（必填）：每页返回条数，范围 `1..50`。
  - `cursor`（可选）：续页不透明游标，与原 `query`、`sort`、`group_by`、`page_size` 及当前索引世代强绑定。
- **响应核心字段**：
  - `indexed_as_of`：当前公开索引的最新生效时间。
  - `coverage_context`：本次检索匹配的运行时覆盖上下文，含 `index_generation`、`indexed_as_of`、`matched_earliest_at`、`matched_latest_at`、`active_source_count`、`matched_source_count` 与短缓存信源健康摘要 `source_health_summary`（统一键名：`configured_active`、`currently_healthy`、`degraded`、`unavailable`、`revoked` / `health_status`，当全量命中被权责过滤全部拦截时自动裁剪匹配时间跨度并清零 `matched_source_count`）。
  - `total_hits` & `total_relation`：`eq` 表示精确总数，`gte` 表示匹配数超过追踪上限；开启 `group_by: "project"` 时返回去重后的项目分组数。
  - `next_cursor`：若存在下一页则返回加密 PIT 游标；末页不返回。
  - `facets`（首页返回）：当前查询条件下各维度命中分布（`regions`、`notice_types`、`procurement_categories`、`categories`、`project_stages`、`semantic_tags`，每项包含 `value`、`label`、`count`）。
  - `hits[]`：经权限与版本一致性实时核验后的结果列表，包含 `ref`、`title`、`excerpt` 及结构化 `summary`（含 `notice_type`、`procurement_category`、`method`（采购方式标准码）、`region`、`region_name`、`published_at`（公告正文/页面明确标注的发布时间，部分源缺失时为 `null`）、`observed_at`（平台采集观察时间戳，始终存在）、`deadline_at`、`doc_obtain_end_at`、`budget_cny`、`max_price_cny`、`award_amount_cny`、`candidate_rank1_amount_cny`、`effective_amount_cny`、`project_effective_amount_cny`（所属采购项目汇总有效金额，供 `group_by: "project"` 下大额排序与展示对齐）、`buyer`、`winners`、`candidates`、`rank1_candidates`、`categories`、`evaluation_method`、`consortium_allowed`、`authorization_required`、`sme_reserved`、`sme_policy`、`brands`、`semantic_tags`、`search_keywords`、`decision_brief`、`flexible_attributes`、`primary_evidence_id`（首选实证溯源 ID `ev_...`，切勿由 `req_*`/`lot_*`/`ntc_*` 改写前缀臆造）、`project_id`、`project_stage`、`project_notice_count`）。

---

## 2. 关键词与文本匹配原语

底层中文文本索引采用 OpenSearch 内置 `cjk` 二元分词器。若将长串自然语言或多个无关词汇直接传入模糊检索，可能受双字切分（如 `"服务器"` 拆为 `"服务"` + `"务器"`）或强制全词共现影响。系统提供**面向 Agent 的词组列表精确/短语原语**，对列表内每个词项以**原子方式**匹配：

- 对 `search_keywords.raw`、`brands.raw`、`semantic_tags.raw`（及单词项时的 `identifiers`）执行大小写不敏感**整词精确匹配**；
- 同时对 `title`、`item_names`、`brands`、`search_keywords`、`lot_names`、`decision_brief`、`semantic_tags`、`requirements`、`flexible_attributes`、`buyer`、`winners`、`candidates`、`scopes`、`item_specs`、`text` 执行 **`phrase` 顺序短语匹配**（要求二元词元紧邻且有序），规避跨词误召，并在平台 Authority 层对同批结构化字段与标引词作严格对齐复核。

| 参数 | 逻辑语义 | 覆盖字段与典型用途 |
|---|---|---|
| `keywords_any` | 任意命中其一（`OR`） | 传入同义词、上下位词、英文缩写与别称列表（如 `["磁共振", "核磁", "MRI"]`、`["彩超", "超声", "B超"]`），用于高召回并发扩展 |
| `keywords_all` | 必须全部同时命中（`AND`） | 传入共现约束词列表（如 `["医院", "CT"]`），用于跨实体的精准确认 |
| `title_keywords` | 标题任意命中其一（`title` 短语 `OR`） | 仅在公告 `title` 内做短语匹配，相当于高精准 `intitle:` 约束 |
| `exclude_keywords` | 全部排除（`NOT` / `must_not`） | 排除明确无关的业态或干扰项（如医疗排除 `["维保", "维修", "保养", "全保", "保修", "耗材"]`、安防排除 `["保安", "门卫", "押运", "物业"]`） |
| `text` | 自由文本全词 `AND` | 兼容简单文本查询；单词项时自动附带 `identifiers` 精确兜底 |
| `identifier` | 标识精确检索 | 大小写不敏感匹配公告号、项目编号、审批文号、事实 ID 或统一社会信用代码（USCC） |

以上 4 个关键词列表参数可自由组合（各参数间为 `AND` 关系，各自最多 32 个词项），平台会自动完成空白裁剪与全角 ASCII 转半角归一。

---

## 3. 结构化过滤维度目录

所有单值与多值字段**支持直接传标准枚举码或常见中文别名/区域名称**（如 `"安徽省"`、`"合肥"`、`"长三角"`、`"公开招标"`、`"医疗器械"`），平台层会自动规范化；若参数存在冲突、未知字段或传递了**无法识别的枚举/区划名称**，平台直接返回包含合法枚举/格式提示的 **`HTTP 400`** 便于自愈修正：

1. **主体类型与领域**：`kind`（`notice` | `chunk` | `fact` | `entity`）、`domain`（如 `INF-PROC`、`INF-ORG`）。
2. **行政区划（支持层级向下包含）**：`region`（单值）、`regions`（多值 `OR`）。传入省级或地市代码/中文名时自动匹配其下辖市、区县级数据；支持大区缩写（如 `长三角`、`大湾区`、`京津冀`、`成渝`、`华东`、`华南` 等）。
3. **招采业务分类与阶段**：
   - `notice_type` / `notice_types`：`intent`、`plan`、`prequalification`、`tender`、`negotiation`、`consultation`、`inquiry`、`single_source`、`framework`、`amendment`、`clarification`、`termination`、`candidate`、`award`、`failure`、`contract`、`acceptance`、`price_limit`、`supplier_enrollment`；
   - `procurement_category` / `procurement_categories`：`goods`（货物）、`works`（工程）、`services`（服务）；
   - `category` / `categories`：全部 **20 个行业主题分类完整枚举**：
     - `construction_engineering`（房屋建筑工程）、`municipal_infrastructure`（市政基础设施）、`water_conservancy_agriculture`（水利农林）、`electrical_power`（电力电气）、`consulting_design`（勘察设计监理）、`property_service`（物业管理服务）、`environmental_protection`（环保环卫水务）、`transport_logistics`（交通运输物流）、`financial_legal_admin`（金融法律审计）、`it_software`（信息化软件）、`security_weak_current`（安防弱电集成）、`medical_equipment`（医疗器械设备）、`medical_consumables`（医用耗材试剂）、`industrial_equipment`（工业机电设备）、`education_research`（教育科研仪器）、`building_materials`（建筑材料）、`office_supplies`（办公设备家具）、`food_catering`（食堂食材餐饮）、`vehicles_fuel`（车辆燃油）、`other`（其他）；
   - `exclude_categories`：按行业主题分类反向排除多标签交叉噪声（数组，支持上述 20 个标准枚举及中文别名），在 `POST /v1/search` 与 `POST /v1/search/analytics` 均生效；典型多标签消歧组合如纯医疗整机排除试剂耗材 `categories: ["medical_equipment"], exclude_categories: ["medical_consumables"]`、信息化排除医疗/物业交叉 `categories: ["it_software"], exclude_categories: ["medical_equipment", "property_service"]` 或工程大标排除物业/维修混贴 `procurement_categories: ["works"], exclude_categories: ["property_service"]`；
   - `method` / `methods`：采购方式（`open_tender`、`invited_tender`、`negotiation`、`consultation`、`inquiry`、`single_source`、`framework`、`comparison`、`direct`、`e_mall`、`selection`、`other`）；
   - `trading_system` / `trading_systems`：`government_procurement`（政采）、`construction_bidding`（工程）、`soe_procurement`（国企采购）；
   - `evaluation_method` / `evaluation_methods`：`comprehensive_scoring`（综合评分法）、`lowest_price`（最低评标价法）、`other`；
   - **项目生命周期追踪与钻取**：
     - `project_id`：传入命中摘要中的 `summary.project_id`（`pp_...`），下钻拉取该采购项目全生命周期下的全部关联公告；
     - `project_stage` / `project_stages`：按项目当前进度阶段过滤，支持标准枚举及中文别名：`intent`（采购意向）、`announced`（已公告/招标中）、`amended`（已更正/澄清）、`evaluating`（评标中）、`candidate_published`（候选人公示中）、`awarded`（已中标/成交）、`failed`（流标/废标）、`terminated`（已终止）、`contracted`（已签合同）、`accepted`（已验收）、`shortlisted`（框架入围）、`acceptance_failed`（验收未通过）、`partially_accepted`（部分验收）、`acceptance_pending`（待验收）。线上 `>99.9%` 的活跃公开公告均已确定性归属 `pp_*` 采购项目（含单公告项目实时铸造与无编号跨门户镜像聚类），在 `POST /v1/search` 与 `POST /v1/search/analytics` 中均支持按 `project_stages` / `exclude_project_stages` 过滤；
     - `exclude_project_stages`：排除指定项目阶段（数组，同样支持标准枚举与中文别名），例如传 `["awarded", "contracted", "terminated", "failed"]` 或 `["已中标", "已签合同", "已终止", "流标"]`，可稳定保留全量仍在招商/公告/更正/公示中的潜在商机线索。
4. **组织、联合体角色与文本专项过滤**（字段内按分词 `AND` 匹配）：
   `buyer`（采购人）、`agency`（代理机构）、`project_owner`（项目业主）、`winner`（同时检索 `award` 中标人与 `candidate` 候选人）、`candidate`（仅检索 `candidate` 候选人公示）、`consortium_role`（`lead` 联合体牵头人/独立中标 | `member` 联合体成员，配合 `winner` 精确区分牵头与参建角色）、`single_source_supplier`（单一来源供应商）、`funding_source`（资金来源）、`brand`（品牌，建议做全量监控时与 `keywords_any` 配合）、`requirement`（资质/业绩/技术要求）、`sme_policy`（中小企业政策）、`tag` / `tags`（精确语义标签）。
5. **准入布尔标记**：
   - `consortium_allowed`（`true` | `false`）：是否允许联合体投标；
   - `authorization_required`（`true` | `false`）：是否明确要求原厂/品牌授权；
   - `sme_reserved`（`true` | `false`）：是否专门面向中小企业预留（传 `true` 仅保留明确专门面向/预留中小微企业项目；传 `false` 排除明确专门面向中小企业的项目，保留非专门面向与未单独声明的公开招标项目）。
6. **金额区间（单位：人民币元 CNY，含上下界）**：
   - `min_budget_cny` / `max_budget_cny`（预算）；
   - `min_max_price_cny` / `max_max_price_cny`（最高限价）；
   - `min_award_cny` / `max_award_cny`（中标/合同金额）；
   - `min_amount_cny` / `max_amount_cny`（有效金额，按 `预算 -> 最高限价 -> 中标/合同额` 优先级归并）。
7. **时间窗口（RFC 3339 时间戳，`*_from` 含边界，`*_before` 排除边界）**：
   - `from` / `before`：有效发布时间（优先 `published_at`，缺失时自动回退至采集观察时间 `observed_at`）；
   - `deadline_from` / `deadline_before`：投标/响应截止时间 `bid_submission_at`；
   - `doc_obtain_from` / `doc_obtain_before`：采购文件获取截止时间 `doc_obtain_end_at`。

---

## 4. 排序与意图打分模式（`sort`）

系统同时支持**纯字段排序**与基于 OpenSearch `function_score` 的**多因子意图排序**（字段相关性基础分 × 业务信号加权）：

| `sort` 值 | 适用意图 | 排序规则 / 复合打分逻辑 |
|---|---|---|
| `opportunity` | 寻找可参与的最新商机线索 | 基础相关性 × 有效发布时间指数衰减（优先 `published_at`，缺省自动回退 `observed_at`；2 天内满权重，`scale=10d, decay=0.5`）× **仍在截标期内**（`bid_submission_at > anchor` 权重 `1.35`，已过截止期 `0.55`，已过标书获取截止期 `doc_obtain_end_at <= anchor` 再降权 `0.45`）× **信息完整度**（`decision_brief` `1.1`、`effective_amount_cny` `1.1`） |
| `research` | 历史行情调研、中标复盘与竞品情报 | 基础相关性 × 极缓时间衰减（30 天内无衰减，`scale=180d, decay=0.85`）× **结果阶段强加权**（`award`/`candidate`/`contract` `2.5`、`tender`/`amendment`/`intent` `0.4`；做纯中标统计仍可显式限 `notice_types`）× **结果情报完整度**（`winners` 或 `candidates` `1.2`、`award_amount_cny` `1.15`、`brands` `1.15`、`decision_brief` `1.1`） |
| `urgent` | 临近截标的紧急商机排查 | 基础相关性 × **距截标越近越靠前**（未截止标按 `bid_submission_at` 指数衰减 `offset=0s, scale=5d, decay=0.5, weight=2.0`；已过期或无截止日降权至 `0.15`） |
| `high_value` | 高价值大额项目排序发现 | 在满足 `query` 相关性/过滤条件的结果集内执行**严格单调金额降序**：单公告模式下按 `effective_amount_cny DESC`（缺失置后）；`group_by: "project"` 模式下按项目级汇总金额 `project_effective_amount_cny DESC`（缺失置后），不叠加时间衰减，确保跨页浏览零金额倒挂 |
| `relevance` | 默认纯文本相关性排序 | 按加权多字段相关性 `_score` 降序、文档键升序 |
| `published_desc` | 纯最新公告浏览 | 按有效发布时间 `effective_published_at` 降序（缺失置后） |
| `budget_desc` | 纯金额规模排查 | 按 `effective_amount_cny` 降序（缺失置后） |
| `deadline_asc` | 纯截标时间浏览 | 按 `bid_submission_at` 升序（缺失置后） |

> 所有相关性字段基础权重分层为：`title` 最高，`item_names` / `brands` / `search_keywords` 次高，`lot_names` / `decision_brief` / `semantic_tags` 居中，`requirements` / `flexible_attributes` / 机构名 / `scopes` / `item_specs` 补充覆盖；其中 `keywords_any` / `keywords_all` / `exclude_keywords` 还会优先对 `.raw` 精确子字段与 `identifiers` 给予额外精确命中加权。

---

## 5. 分页与分面探索机制

1. **翻页与快照一致性（PIT + 时间锚点冻结）**：
   - 首次请求返回 `next_cursor` 与首页 `facets`；后续翻页仅需保持完全相同的 `query`、`sort`、`page_size` 并传入上一页的 `next_cursor`。
   - 游标内部通过 AES-GCM 加密封装了 OpenSearch Point-in-Time（`keep_alive=60s` 按页刷新，游标有效期 `15m`）、排序断点（`search_after`）、查询指纹以及首页冻结的 `anchored_at` 时间戳，确保基于 `opportunity` 等时间衰减模式翻页时**排序基准不会因时间推移漂移导致重排或漏页**。
   - 若游标过期、索引发生世代切换或修改了任意查询参数，服务端返回 `400 invalid_search_cursor`，此时去掉 `cursor` 重新发起首轮检索即可。
2. **分面（`facets`）与统计值**：
   - 首页响应返回的 `total_hits` 和 `facets` 反映当前条件下的全局分布，Agent 可据此判断是否需要补充同义词、收窄 `regions`/`categories` 或拆分子查询。
   - 当某页所有原始候选因权限或最新事实版本冲突被 Authority 全部拦截且未返回任何结果时，`total_hits` 会安全归零且不返回 `facets`。

---

## 6. 市场聚合分析入口（`POST /v1/search/analytics`）

除逐条拉取公告外，Agent 可直接调用 `POST /v1/search/analytics` 对全量匹配的公开招采公告执行实时聚合统计（`size` 仅采样核验，不返还明细，免除手动翻页累加），用于一次请求掌握细分市场规模、价格中位数/分位数、头部采购人/中标人/代理/品牌格局及时间趋势。

- **请求参数**：
  - `query`（必填）：与 `POST /v1/search` 完全一致的结构化过滤与关键词条件，同样支持全量 20 个行业分类及中文别名、`exclude_categories`、`project_stages` / `exclude_project_stages`、`consortium_role` 等过滤；仅支持 `kind: "notice"`（未传时自动设为 `notice`）。
  - `dedup_mode`（可选，默认 `auto`）：去重统计作用域：`auto`（按查询条件与 `amount_field` 自动选择最优去重代表角色）、`project`（按项目簇代表统计；当指定了 `notice_type(s)` 或 `project_stage` 时自动切至对应阶段代表避免漏计）、`stage`（按项目×阶段去重代表统计）、`raw`（不去重原始公告口径）。所有模式下保证单作用域恒等：`total_notices == Σ(notice_type_breakdown) == Σ(stage_breakdown) == Σ(trend.notice_count)`。
  - `amount_field`（可选，默认 `effective`）：指定统计金额与分布分位数所用的金额口径：`effective`（有效金额，按预算→最高限价→中标额优先级）、`budget`（预算）、`max_price`（最高限价）、`award`（中标/合同额）。
  - `interval`（可选，默认 `month`）：时间趋势 `trend` 的时间桶粒度，支持 `day` | `week` | `month`（按东八区 `+08:00` 对齐，优先使用 `effective_published_at`）。
  - `rank_by`（可选，默认 `count`）：各排行维度分桶排序依据：`count`（按公告数降序）、`projects`（按去重项目数降序）、`amount`（按指定 `amount_field` 总金额降序）。
  - `top_n`（可选，默认 `10`，范围 `1..30`）：每个头部排行维度的返回条数上限。
- **响应核心字段**：
  - **规模概览**：`indexed_as_of`、`dedup_mode`、`total_notices`（当前去重口径下的精确命中公告数）、`total_projects`（去重项目总数）、`coverage_context`（含 `index_generation`、`indexed_as_of`、`matched_earliest_at`、`matched_latest_at`、`active_source_count`、`matched_source_count`、`source_health_summary`、`allocation_method_mix` 与 `allocation_amount_cny_mix`，直接揭示本次聚合中独立中标、联合体均摊、预算兜底与未分配行占比）。
  - **金额统计（`amount_stats`）**：`priced_count`（有报价记录数）、`sum_cny`、`avg_cny`、`min_cny`、`max_cny` 及 `p25_cny` / `p50_cny`（中位数）/ `p75_cny` / `p90_cny`（分位数；注意：当前公告/标包级聚合分位数反映项目或标包成交规模分布，不等同于单台设备 SKU 单价；**查询单台设备/耗材的可比 SKU 中标或合同单价与 p25/p50/p75 分位区间，请直接调用 `POST /v1/award-items/search`**）。
  - **多维排行榜**：`top_buyers`（采购人）、`top_winners`（中标人）、`top_candidates`（候选人）、`top_agencies`（代理机构）、`top_brands`（品牌）、`top_methods`（采购方式分布）、`top_provinces`（省级区域，已自动规避省市区重复计数与虚拟直辖市汇总码并附中文 `label`）、`top_cities`（地市级区域）、`top_categories`（行业主题分类）、`top_semantic_tags`（语义标签）；以及完整分布 `stage_breakdown`（项目阶段）、`notice_type_breakdown`（公告类型）。每个分桶包含 `value`、`label`、`notice_count`、`project_count`、`amount_sum_cny`。其中 `top_winners` 的 `amount_sum_cny` 是归属到该中标人的中标额（独立中标计整标段额，联合体只计成员 `1/K` 份额，与组织档案 `statistics` 中"独立中标额 + `consortium_award_pro_rata_cny`"同口径），`amount_field` 为 `effective`/`award` 时绝不用预算顶替未披露的中标额；`top_buyers` 对联合采购人按参与方数 `1/K` 均分归因，`top_brands` 对单标包多品牌无行级价格时按 `equal_split` 均摊或标为未分配（杜绝整单总额被多品牌重复放大），而全局 `amount_stats.sum_cny` 及 `top_provinces` 严格保持激活口径精确总和。
  - **时间趋势（`trend`）**：按时间升序返回非空时间桶序列（`bucket_start`、`notice_count`、`project_count`、`amount_sum_cny`）。
- **典型用法与跨阶段口径提示**：
  - **避免跨阶段重复累加金额**：同一项目往往同时存在预算阶段（`tender`/`consultation`/`negotiation`）与结果阶段（`award`/`contract`）公告。计算市场份额、中标规模或竞品排名时，建议显式过滤 `notice_types: ["award"]`（或配合 `amount_field: "award"`）；测算在招预算盘子时，建议过滤 `notice_types: ["tender", "consultation", "negotiation", "inquiry"]`（配合 `amount_field: "budget"`）。
  - Agent 可先调用 `POST /v1/search/analytics` 获取某品目/区域的市场规模、价格分位区间（`p50_cny`/`p90_cny`）及头部甲方/竞品名单，再针对关键 `buyer`、`winner`、`brand` 或项目阶段调用 `POST /v1/search` 下钻具体标讯与 `project_id` 生命周期。

---

## 7. 统一网关入口与场景预设（`:8090`）

平台网关（`:8090`）现已统一托管公开检索、市场统计与对象钻取的对外接口（使用同一用户 Bearer Token 鉴权）：
- **`POST /v1/search`**：公共招采与机构检索主入口（由网关验签并按配置的 HTTPS CA 转发至公共检索服务）。
- **`POST /v1/search/analytics`**：全量条件实时市场统计与分位分析入口（项目/标包级宏观盘子与排行）。
- **`POST /v1/award-items/search`**：可比 SKU 中标/合同单价检索与分位基准入口（基于独立物化的 `dom_award_item_quotes` 行表，覆盖正文中标明细 `body_item`、合同标的 `contract_item` 与异步解析附件 `boq_attachment`）：
  - **严格零捏造原则**：`price_groups`（按 `(brand_canonical, model_norm, unit)` 分组输出 `min`/`p25`/`p50`/`p75`/`max` 与 `tax_regime_mix`）仅统计经确认的纯可比单价行（`is_comparable_unit_price = true`），绝不拿捆绑多配置标包总价或预算均摊金额除以数量充当单价；
  - **过滤与排序**：支持 `query`、`brand`（自动扩展品牌别名）、`model`（型号归一化匹配）、`category`、`region`、`buyer`、`winner`、`unit`、`tax_regime`、`quote_sources`、`date_from` / `date_to`、`comparable_only`、`include_unpriced`（可选，默认 `false`，仅返回带有效报价的记录）、`sort`（`published_desc` / `unit_price_asc` / `unit_price_desc`）、`limit`（`1..50` 默认 `20`）与 HMAC 游标 `cursor`（翻页上限 `200` 条）；
  - **证据与覆盖**：返回动态 `coverage_context`（含 `matched_source_count`、`distinct_project_count`、`region_bounds` 及运行态 `active_source_count` / 统一键名 `source_health_summary`：`configured_active`、`currently_healthy`、`degraded`、`unavailable`、`revoked`）；明细行仅返回 `ev_*` 原文证据 ID（`evidence_refs`），不内联原文片段，需核对报价原文时通过 `POST /v1/evidence/resolve` 或 `GET /v1/evidence/{evidenceID}` 受控解析。
- **`GET /v1/objects/{objectID}`（含复合直取 `?sections=...`）**：深度聚合对象页头入口，亦支持单次请求内联预取多个分区降低串行往返：
  - **支持对象范围**：现已全面支持 **`pp_*` 采购项目 ID**（取自检索命中 `summary.project_id`，线上 `>99.9%` 活跃公告均已关联 `pp_*`）与 **`org_*` 组织/采购人/中标商 ID**（取自 `GET /v1/organizations/lookup` 或详情引用）。
  - **查询参数**：`sections`（逗号分隔分区名如 `summary,lots,notice_timeline`）、`section_limit`（`1..20`，默认 `20`）、`mine`（布尔值，过滤我方品类）；整页共享同一次 `Basis` 与单次 `object_view` 配额计量。
  - **返回内容**：对象页头（`object.id`、`object.name`、`object.type`）、可用分区列表 `sections`（`pp_*` 包含全部 **6 个分区** `["summary", "lots", "bid_schedule", "eligibility", "parent_projects", "notice_timeline"]`；`org_*` 包含 **8 个分区** `["summary", "registration", "people", "won_history", "supplied_brands", "procured_history", "statistics", "credit"]`）、视角口径 `basis`、查看计量 `meter`，以及当传入 `?sections=...` 时同步返回 `section_results`（含每分区 `items`、`truncated`、`next_cursor` 与 `v2:` 锚点续页游标）。
- **`POST /v1/objects/batch`**：单次最多批量读取 **20 个**受控对象摘要及指定 `sections`（每分区 `section_limit` `1..20` 默认 `5`）。支持父请求体指纹 + `Idempotency-Key` 幂等重放（载荷不一致返回 `HTTP 409`），内部逐对象生成确定性子键（`s1-<sha256_prefix>`）校验覆盖并计量；中途配额耗尽时已授权项照常返回、超限项逐项标记 `quota.exhausted`（起始已满返回 `HTTP 429`）。
- **`POST /v1/evidence/resolve`**：单次最多批量解析 **20 条** `ev_*` 原文证据，完整复用 4 级 `strictest` 展示降级（`full_text -> excerpt -> citation_only -> none`）与 `metadata_only` 片段剥离，支持父请求体幂等重放与逐项 `evidence_view` 配额计量及 `quota` 快照返回。
- **`GET /v1/capabilities`**：无需逐探即可掌握平台实时数据覆盖清单（短缓存 `45s` TTL，鉴权严格在读缓存之前）：
  - **四口径数据源漏斗（`sources`）**：`configured_active` / `staged` / `deferred_access_review`（含 `deferred_blocker_reasons`） / `decommissioned` / `fetch_succeeded_7d` / `notices_produced_7d` / `currently_healthy` / `degraded` / `unavailable` / `revoked`；
  - **覆蓋与填充率（`coverage`）**：全库有效 `total_notices` / `total_projects`、最早/最晚发布时间与 `dense_window_start`、按采购赛道 `by_track`、省级行政区 `by_province` 与品目 `by_category`（含 `result_notice_count` 与结果公告 `dense_window_start` 窗口）分布、关键结构化字段 `fill_rates` 以及 `allocation_method_mix`；
  - **检索索引与外部边界**：`search_index` 当前生效代际、`as_of` 与 `last_replayed_at`（活跃索引最新事件回放时间）、各外部域状态 `external_domains`（`INF-PROC` `connected`；`INF-ENTREG`/`INF-CRED`/`INF-INVP`/`INF-DRUG` 显式标为 `not_connected`）及接口硬上限 `limits`。
- **`GET /v1/objects/{objectID}/sections/{section}`**：按分区按需读取采购项目（`pp_*`）详情：
  - `summary`：采购项目摘要与核心结构化字段（含 `project_stage`、`notice_count`、`budget`、`max_price`、`location`、`procurement_category`、`first_published_at`、`trading_system`、`method`、`agency`、`project_owner`，以及由项目标包与关联公告自动归并、联合体拆分去重后的 `winners` / `candidates` 与精确求和的 `award_amount`）；
  - `lots`：标包与中标明细（完整物化单包、多包与合同阶段标包、`winners` / `candidates` 独立报价与 `awarded_items`；支持 `?mine=true` 按当前租户档案品类前缀匹配过滤）；
  - `bid_schedule`：关键时间节点日程（文件获取起止、答疑澄清截止、投标递交截止 `bid_submission_at`、开标时间及地点，跨公告按 `(kind, timestamp)` 自动去重）；
  - `eligibility`：投标人资格、资质、业绩、信用、联合体与是否接受进口产品（`imported_products`）等准入条件条款及逐条 `ev_*` 引用；
  - `notice_timeline`：该项目关联的全生命周期公告时间线（自动折叠跨门户重复镜像并标注 `duplicate_count`，支持 `limit` `1..20` 与 `cursor` 翻页，透传 `procurement_category`、`location`、`budget`、`max_price`、`award_amount`、`decision_brief`、`amendment` 等关键元字段）；
  - `parent_projects`：上级投资项目（当公告自身提取出批复/立项文号时返回实时 `status: "ok"`，外部审批全库 `INF-INVP` 仍为 `not_connected`）。
- **`GET /v1/notices/{noticeID}`**：按 `ntc_*` ID 直接读取单篇公告权威结构化详情与关联 `procurement_project_id`。
- **`GET /v1/evidence/{evidenceID}`**：原文证据溯源详情入口（传入任意由检索 `summary.primary_evidence_id` 或字段 `prov.evidence_ref` 提供的 `ev_...` ID 返回 `200`，含 `evidence_id`、`display_level`、`snippet`、`context`、`locator`、`source` 与当证据归属项目时的 `object_id`；关联项目与独立公告均受来源权利与租户覆盖校验保护。注意：`req_*`/`lot_*`/`ntc_*`/`bdr_*` 不是证据 ID，切勿篡改前缀调用此接口）。
- **`GET /v1/search/presets?role=ROLE-BIDDER&apply_profile=true`**：岗位化预制模板入口（`0.3.0`，支持 `role` 传 `ROLE-MFR`、`ROLE-BIDDER`、`ROLE-DEALER`、`ROLE-PRIME`，也可按 `objective` 或 `tier=primary|enriched` 过滤；在投商机类预设默认启用 `group_by: "project"` 与 `exclude_project_stages: ["awarded", "contracted", "terminated", "failed", "candidate_published"]` 自动剔除已结束/终止项目；竞品情报分析可用 `SP-TENDER-COMPETITOR-INTEL`；`SP-TENDER-WORKS-CANDIDATE` 聚焦工程总包与渠道分包切入（已从 `ROLE-MFR` 移除），其中 `ROLE-PRIME` 仍提供包含 `SP-TENDER-WORKS-EPC-LARGE`、`SP-TENDER-WORKS-CANDIDATE`、`SP-TENDER-DOC-DEADLINE`、`SP-TENDER-INTENT-EARLY` 在内的 9 个专属预设，租户画像经多级缓存与请求合并加速）。当当前租户尚未配置 `CustomerContext` 企业画像时，接口正常降级返回 `profile_applied: false` 及通用可执行 `request` 模板；Agent 可在此基础上叠加 `keywords_any`、`exclude_keywords` 或切换 `sort` 发起细粒度探查。
- **`GET /v1/organizations/lookup`**：按名称、常见简称别名或统一社会信用代码（`?q=...`、`?name=...` 或 `?uscc=...`，`limit` `1..50` 默认 `10`）检索公开组织档案与 `org_*` 对象标识，便于随后下钻组织页详情；仅返回调用方当前有权查看的公共来源提及，不暴露内部来源标签。
- **`GET /v1/objects/org_*` 与 `GET /v1/objects/org_*/sections/{section}`**：组织/企业/采购人对象页详情（已接入 `entity-graph` 公共招采提及画像 `ent_public_org_profiles`，覆盖历史 `won_history` / `procured_history`、`supplied_brands`、`statistics`（其中联合体中标统计标明 `consortium_attribution_mode: "full_contract_value"`，采购人若存在已中标/签约项目则可选返回 `total_procured_award_cny`，原厂通过渠道中标时可选返回 `oem_channel_notice_count`）、以及登记核验 `registration`（仅已接入可信工商登记来源时为 `ok`，否则返回 `not_connected`）；`people` / `credit` 当前返回 `status: "not_connected"`；若该组织不存在或全部来源已撤权则规范返回 `404`）。
- **当前未接入边界（非检索异常）**：`GET /v1/objects/prj_*`（投资项目）依赖尚未接入的 `entity-graph` 投资项目读模型，调用时固定返回 **`HTTP 503`**（`ErrNotWired`），以及 `/v1/research/*` 暂未开放，均属预期未接入边界而非系统故障。**替代方案**：查看多公告全生命周期或区域统计分析，可继续结合 `POST /v1/search`（`group_by: "project"`）与 `POST /v1/search/analytics`。

## 8. 持久检索订阅（SavedSearchWatch）与新增命中流

当需要将高价值搜索条件固化为长期自动监控（无需 Agent 每次全量轮询 `POST /v1/search`）时，可使用 `:8090` 网关上的租户级检索订阅接口：

- **`POST /v1/search/watches`**：创建订阅（传入 `name`、`description` 及结构化过滤条件 `query`，支持 `fact_types`、`regions`、`categories`、`exclude_categories`、`procurement_categories`、`notice_types`、`methods`、`project_stages`、`exclude_project_stages`、`keywords_any`、`keywords_all`、`exclude_keywords`、`brands`、`buyers`、`winners`、`consortium_role`、`min_amount_cny`、`max_amount_cny`、`consortium_allowed`、`authorization_required`，除 `fact_types`、`exclude_categories`、`exclude_keywords` 与 `exclude_project_stages` 外至少须指定一个正向过滤维度；单租户上限 100 条）。
- **`GET /v1/search/watches`**：列出当前租户的检索订阅（可选 `?status=active|paused`）。
- **`GET /v1/search/watches/{watchID}` / `PATCH /v1/search/watches/{watchID}` / `DELETE /v1/search/watches/{watchID}`**：查看详情、暂停/恢复监控（`status: "paused" | "active"`）、更新过滤条件或传入 `null` 清空可选字段、删除订阅（同时级联清理命中流）。
- **`GET /v1/search/watches/{watchID}/hits`**：按 `matched_at DESC` 倒序分页拉取新入库公告命中结果（`limit` 默认 20/最大 50、支持 `next_cursor` 游标翻页以及 `since` RFC3339 时间戳增量拉取），返回公告标题、类型、区域、采购人、中标人、金额、决策简报与所属项目 `procurement_project_id`。
