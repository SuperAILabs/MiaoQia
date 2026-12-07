# 妙洽（MiaoQia）公共采招资源探索库

> 用途：建立“国家—央企—省—市”四分区标准化候选与实测台账，避免重复探测已知阻断或已迁并门户，并支持一键 `查漏补缺` 与按技术栈批量排期接入。运行态准入配置仍以 [sources.yaml](../sources.yaml) 为准；历史立项 40 源盘点见 [source-inventory.yaml](../source-inventory.yaml)。

---

## 一、目录结构与专业四层分区

本目录所有数据文件严格校验自 [schema.json](schema.json)，并由 [source_discovery.py](../../../../tools/dev/source_discovery.py) 强制保持与 [sources.yaml](../sources.yaml) 账实一致：

| 文件 | 覆盖范围 | 分区划分依据 |
|---|---|---|
| [01-national-ministries.yaml](01-national-ministries.yaml) | 国家部委 / 监管专业网 / 军队 / 医用集采 / 头部科研高校 | 按主管部门、垂直领域与高校医药仪器高价值实体独立建档 |
| [02-national-soes.yaml](02-national-soes.yaml) | 中央企业电子采购与垂直行业交易平台 | 按能源电力、油气矿业、通信邮政金融、基建医药及贸易聚合平台划分 |
| [03-provincial.yaml](03-provincial.yaml) | 中国内地全部 31 个省级行政区 | 每省至少设 `ggzy`（公共资源交易）+ `ccgp`（政府采购）双轨标准槽位，形成 31×2 全国热力矩阵 |
| [04-municipal.yaml](04-municipal.yaml) | 一线 / 新一线 / 省会及高 GDP 重点地市平台 | 按城市能级与区域缺口（如四川补成/绵、苏南、广深、华中/华北省会）维护，含关停迁并记录 |

---

## 二、六维分类体系与状态生命周期

1. **六维定位字段**：`tier`（行政/机构层级）、`track`（`ggzy` / `ccgp` / `soe_ecp` / `pharma_med` / `university` / `ministry_sector` / `aggregator`）、`region`（6 位国标省码 + 城市 + 经济区 `economic_zone`）、`verticals`（医疗/IT/工程/能源等受控词表）、`tech.engine_family`（如 `zcy_json` / `epoint_es` / `jeecms_jhtml` / `gpcms_vue`）、`probes`（本地与国内腾讯云 VPS 双出口探针证据）。
2. **状态流转**：
   - `active` / `staged` / `retiring`：已在 [sources.yaml](../sources.yaml) 注册，通过 `linked_source_id` 双向绑定。
   - `ready_cn_verified`：国内 VPS 实测列表与详情正文均返回 HTTP 200 且无登录墙，可按 `engine_family` 直接批量开发。
   - `ready_local_needs_vps_ipv4`：本地直通但 VPS 默认出现路由差异（如 `Errno 101` 疑似 IPv6 AAAA），需在 VPS 验证纯 IPv4 可达性。
   - `partial_needs_1step`：无 WAF/登录墙拦截，列表或详情已通，仅差 1 步 JS 接口/参数或频道枚举补齐。
   - `spa_js_only`：需浏览器渲染或加密接口还原，留待独立浏览器采集线评估。
   - `deferred_access_review`：因登录墙、验证码（CAPTCHA/滑块）、WAF 或反爬挑战暂缓自动采集；不永久淘汰，而是统一转入待后续审查队列（记录 `blocker_reason` 与 `recheck_after`），留待日后以官方 API、机构授权账号、授权数据采买或站点策略变化等方式合规评估接入。已入库的历史空壳源（如 `scbid-zbxx`）在运行态退回 `staged` 并官方撤权后，同样保留在此队列中供后续审查。
   - `blocked`：实测触发纯网络/基础设施故障（如 DNS 解析失败、连接超时、TLS 校验异常或上游 5xx）导致的暂时不可达；记录 `recheck_after`。
   - `decommissioned`：官网彻底关停或永久迁并至上级/省级平台，记录 `migrated_to`。
   - `unprobed`：预设高价值空位（`last_probed_at: null`），供后续有序补采。

---

## 三、常用查重与查漏补缺命令

```bash
# 1. 校验全部 YAML、枚举、域名唯一性、31×2 省级矩阵及 sources.yaml 对账
data/.venv/bin/python tools/dev/source_discovery.py validate

# 2. 查重：探新站前先检查是否已入库 / 已阻断 / 已迁并
data/.venv/bin/python tools/dev/source_discovery.py check cdggzy
data/.venv/bin/python tools/dev/source_discovery.py check 佛山

# 3. 查漏补缺：输出 31 省双轨覆盖矩阵、可复用引擎家族批次队列及待探测积压清单
data/.venv/bin/python tools/dev/source_discovery.py gaps

# 4. 全局统计（按层级 / 状态 / 引擎家族 / 经济区）
data/.venv/bin/python tools/dev/source_discovery.py stats
```

> 合规与治理红线：本台账只记录公开匿名探针与已核实官网入口；遇登录墙、验证码、滑块或 WAF 挑战必须立即停止匿名探针，并将站点标为 `deferred_access_review`（`access_mode: auth_or_challenge_gated`）放入后续审查队列，绝不尝试绕过，也不作永久淘汰（`decommissioned` 仅用于真关停/迁并站点）。
