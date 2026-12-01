# 妙洽公共检索能力参考指南（Agent 版）

> 状态：现行 · 适用接口：[公共检索契约](../contracts/apis/search/openapi.yaml)

本指南面向自主调用 `POST /v1/search` 的 AI Agent，完整说明检索系统当前提供的**查询原语、结构化过滤维度、排序与相关性模型、分面聚合及游标分页能力**，不预设固定检索流程，供 Agent 依据具体任务目标自主规划检索策略与翻页迭代。

---

## 1. 请求与响应契约

- **接口路径**：`POST /v1/search`（`Content-Type: application/json`，严格拒绝未知字段）
- **请求顶层字段**：
  - `query`（必填）：查询条件对象，所有字符串上限 `512` UTF-8 字节，数组上限 `32` 项。
  - `sort`（可选，默认 `relevance`）：排序/意图打分模式（见第 4 节）。
  - `page_size`（必填）：每页返回条数，范围 `1..50`。
  - `cursor`（可选）：续页不透明游标，与原 `query`、`sort`、`page_size` 及当前索引世代强绑定。
- **响应核心字段**：
  - `indexed_as_of`：当前公开索引的最新生效时间。
  - `total_hits` & `total_relation`：`eq` 表示精确总数，`gte` 表示匹配数超过追踪上限。
  - `next_cursor`：若存在下一页则返回加密 PIT 游标；末页不返回。
  - `facets`（首页返回）：当前查询条件下各维度命中分布（`regions`、`notice_types`、`procurement_categories`、`categories`、`semantic_tags`，每项包含 `value`、`label`、`count`）。
  - `hits[]`：经权限与版本一致性实时核验后的结果列表，包含 `ref`、`title`、`excerpt` 及结构化 `summary`（含 `notice_type`、`procurement_category`、`region`、`region_name`、`published_at`、`deadline_at`、`doc_obtain_end_at`、`budget_cny`、`max_price_cny`、`award_amount_cny`、`effective_amount_cny`、`buyer`、`winners`、`candidates`、`categories`、`evaluation_method`、`consortium_allowed`、`authorization_required`、`sme_policy`、`brands`、`semantic_tags`、`search_keywords`、`decision_brief`、`flexible_attributes`）。

---

## 2. 关键词与文本匹配原语

底层中文文本索引采用 OpenSearch 内置 `cjk` 二元分词器。若将长串自然语言或多个无关词汇直接传入模糊检索，可能受双字切分（如 `"服务器"` 拆为 `"服务"` + `"务器"`）或强制全词共现影响。系统提供**面向 Agent 的词组列表精确/短语原语**，对列表内每个词项以**原子方式**匹配：

- 对 `search_keywords.raw`、`brands.raw`、`semantic_tags.raw`（及单词项时的 `identifiers`）执行大小写不敏感**整词精确匹配**；
- 同时对 `title`、`item_names`、`brands`、`search_keywords`、`lot_names`、`decision_brief`、`semantic_tags`、`requirements`、`flexible_attributes`、`buyer`、`winners`、`scopes`、`item_specs`、`text` 执行 **`phrase` 顺序短语匹配**（要求二元词元紧邻且有序），规避跨词误召，并在平台 Authority 层对同批结构化字段与标引词作严格对齐复核。

| 参数 | 逻辑语义 | 覆盖字段与典型用途 |
|---|---|---|
| `keywords_any` | 任意命中其一（`OR`） | 传入同义词、上下位词、英文缩写与别称列表（如 `["磁共振", "核磁", "MRI"]`），用于高召回并发扩展 |
| `keywords_all` | 必须全部同时命中（`AND`） | 传入共现约束词列表（如 `["医院", "CT"]`），用于跨实体的精准确认 |
| `title_keywords` | 标题任意命中其一（`title` 短语 `OR`） | 仅在公告 `title` 内做短语匹配，相当于高精准 `intitle:` 约束 |
| `exclude_keywords` | 全部排除（`NOT` / `must_not`） | 排除明确无关的业态或干扰项（如 `["保安", "保洁", "物业", "食堂"]`） |
| `text` | 自由文本全词 `AND` | 兼容简单文本查询；单词项时自动附带 `identifiers` 精确兜底 |
| `identifier` | 标识精确检索 | 大小写不敏感匹配公告号、项目编号、审批文号、事实 ID 或统一社会信用代码（USCC） |

以上 4 个关键词列表参数可自由组合（各参数间为 `AND` 关系，各自最多 32 个词项），平台会自动完成空白裁剪与全角 ASCII 转半角归一。

---

## 3. 结构化过滤维度目录

所有单值与多值字段**支持直接传标准枚举码或常见中文别名/区域名称**（如 `"安徽省"`、`"合肥"`、`"长三角"`、`"公开招标"`、`"医疗器械"`），平台层会自动规范化并在有冲突时返回可定位的 `400` 说明：

1. **主体类型与领域**：`kind`（`notice` | `chunk` | `fact` | `entity`）、`domain`（如 `INF-PROC`、`INF-ORG`）。
2. **行政区划（支持层级向下包含）**：`region`（单值）、`regions`（多值 `OR`）。传入省级或地市代码/中文名时自动匹配其下辖市、区县级数据；支持大区缩写（如 `长三角`、`大湾区`、`京津冀`、`成渝`、`华东`、`华南` 等）。
3. **招采业务分类与阶段**：
   - `notice_type` / `notice_types`：`tender`、`award`、`candidate`、`contract`、`intent`、`amendment`、`clarification`、`inquiry`、`consultation`、`negotiation`、`single_source`、`framework`、`prequalification` 等；
   - `procurement_category` / `procurement_categories`：`goods`（货物）、`works`（工程）、`services`（服务）；
   - `category` / `categories`：19 个行业主题分类（18 个垂直行业分类如 `medical_equipment`、`it_software`、`security_weak_current`、`construction_engineering`、`municipal_infrastructure`、`property_service`、`education_research` 等，以及兜底分类 `other`）；
   - `method` / `methods`：采购方式（`open_tender`、`invited_tender`、`negotiation`、`consultation`、`inquiry`、`single_source`、`framework`、`comparison`、`direct`、`e_mall`、`selection`、`other`）；
   - `trading_system` / `trading_systems`：`government_procurement`（政采）、`construction_bidding`（工程）、`soe_procurement`（国企采购）；
   - `evaluation_method` / `evaluation_methods`：`comprehensive_scoring`（综合评分法）、`lowest_price`（最低评标价法）、`other`。
4. **组织与文本专项过滤**（字段内按分词 `AND` 匹配）：
   `buyer`（采购人）、`agency`（代理机构）、`project_owner`（项目业主）、`winner`（中标人）、`single_source_supplier`（单一来源供应商）、`funding_source`（资金来源）、`brand`（品牌）、`requirement`（资质/业绩/技术要求）、`sme_policy`（中小企业政策）、`tag` / `tags`（精确语义标签）。
5. **准入布尔标记**：
   - `consortium_allowed`（`true` | `false`）：是否允许联合体投标；
   - `authorization_required`（`true` | `false`）：是否明确要求原厂/品牌授权。
6. **金额区间（单位：人民币元 CNY，含上下界）**：
   - `min_budget_cny` / `max_budget_cny`（预算）；
   - `min_max_price_cny` / `max_max_price_cny`（最高限价）；
   - `min_award_cny` / `max_award_cny`（中标/合同金额）；
   - `min_amount_cny` / `max_amount_cny`（有效金额，按 `预算 -> 最高限价 -> 中标/合同额` 优先级归并）。
7. **时间窗口（RFC 3339 时间戳，`*_from` 含边界，`*_before` 排除边界）**：
   - `from` / `before`：发布时间 `published_at`；
   - `deadline_from` / `deadline_before`：投标/响应截止时间 `bid_submission_at`；
   - `doc_obtain_from` / `doc_obtain_before`：采购文件获取截止时间 `doc_obtain_end_at`。

---

## 4. 排序与意图打分模式（`sort`）

系统同时支持**纯字段排序**与基于 OpenSearch `function_score` 的**多因子意图排序**（字段相关性基础分 × 业务信号加权）：

| `sort` 值 | 适用意图 | 排序规则 / 复合打分逻辑 |
|---|---|---|
| `opportunity` | 寻找可参与的最新商机线索 | 基础相关性 × 发布时间指数衰减（2 天内满权重，`scale=10d, decay=0.5`；无发布时间降权 `0.3`）× **仍在截标期内**（`bid_submission_at > anchor` 权重 `1.35`，已过截止期 `0.55`）× **信息完整度**（含 `decision_brief` `1.1`、含 `effective_amount_cny` `1.1`） |
| `research` | 历史行情调研、中标复盘与竞品情报 | 基础相关性 × 极缓时间衰减（30 天内无衰减，`scale=180d, decay=0.85`）× **结果情报完整度**（含 `winners` `1.2`、含 `award_amount_cny` `1.15`、含 `brands` `1.15`、含 `decision_brief` `1.1`） |
| `urgent` | 临近截标的紧急商机排查 | 基础相关性 × **距截标越近越靠前**（未截止标按 `bid_submission_at` 指数衰减 `offset=1d, scale=5d, decay=0.5, weight=2.0`；已过期或无截止日降权至 `0.15`） |
| `high_value` | 高相关性下的大额项目发现 | 基础相关性 × **对数金额加权**（`log2p(effective_amount_cny * 0.0001)`，避免超大单完全压制文本不相关的结果）× 发布时间衰减（3 天内满权重，`scale=14d, decay=0.5`；无发布时间 `0.3`） |
| `relevance` | 默认纯文本相关性排序 | 按加权多字段相关性 `_score` 降序、文档键升序 |
| `published_desc` | 纯最新公告浏览 | 按 `published_at` 降序（缺失置后） |
| `budget_desc` | 纯金额规模排查 | 按 `effective_amount_cny` 降序（缺失置后） |
| `deadline_asc` | 纯截标时间浏览 | 按 `bid_submission_at` 升序（缺失置后） |

> 所有相关性字段基础权重分层为：`title` 最高，`item_names` / `brands` / `search_keywords` 次高，`lot_names` / `decision_brief` / `semantic_tags` 居中，`requirements` / `flexible_attributes` / 机构名 / `scopes` / `item_specs` 补充覆盖；其中 `keywords_any` / `keywords_all` / `exclude_keywords` 还会优先对 `.raw` 精确子字段与 `identifiers` 给予额外精确命中加权。

---

## 5. 分页与分面探索机制

1. **翻页与快照一致性（PIT + 时间锚点冻结）**：
   - 首次请求返回 `next_cursor` 与首页 `facets`；后续翻页仅需保持完全相同的 `query`、`sort`、`page_size` 并传入上一页的 `next_cursor`。
   - 游标内部通过 AES-GCM 加密封装了 OpenSearch Point-in-Time（`keep_alive=60s`，游标有效期 `55s`）、排序断点（`search_after`）、查询指纹以及首页冻结的 `anchored_at` 时间戳，确保基于 `opportunity` 等时间衰减模式翻页时**排序基准不会因时间推移漂移导致重排或漏页**。
   - 若游标过期、索引发生世代切换或修改了任意查询参数，服务端返回 `400 invalid_search_cursor`，此时去掉 `cursor` 重新发起首轮检索即可。
2. **分面（`facets`）与统计值**：
   - 首页响应返回的 `total_hits` 和 `facets` 反映当前条件下的全局分布，Agent 可据此判断是否需要补充同义词、收窄 `regions`/`categories` 或拆分子查询。
   - 当某页所有原始候选因权限或最新事实版本冲突被 Authority 全部拦截且未返回任何结果时，`total_hits` 会安全归零且不返回 `facets`。
