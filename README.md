# 连锁巡店与运营改进智能体系统

> Chain-Store Inspection & Operational Improvement Agent System

面向连锁餐饮巡店业务的业务智能体系统：**业务挖掘 + 评分辅助 + 问题归因 + 整改建议**。以 Hermes 调度业务流程与工具调用，结合 FA4 五层结构化知识库做 RAG 检索，把巡店 SOP、评分细则、整改案例、证据规范统一管理，打通「调研 → 评分 → 复盘」全链路。

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688?logo=fastapi&logoColor=white)
![Hermes](https://img.shields.io/badge/Agent-Hermes-6E56CF)
![FA4](https://img.shields.io/badge/Knowledge-FA4%20%7C%20RAG-FF6B6B)
![License](https://img.shields.io/badge/License-MIT-green)

**仓库导航**：[业务调研与方案文档](#一项目背景) · [角色权限](#三rbac) · [FA4 知识结构](#四fa4-五层知识结构) · [系统架构](#五系统架构) · [快速开始](#七快速开始) · [接口一览](#八接口一览) · [安全设计](#九数据红线与安全设计) · [部署说明](#十四部署说明) · [架构文档](./docs/ARCHITECTURE.md) · [验证记录](./docs/test-output.txt)

---

## 一、项目背景

连锁餐饮的巡店环节普遍存在五类硬伤，本项目直接对齐真实调研结论：

| 业务痛点 | 现场证据 | 系统对应能力 |
|---|---|---|
| 不同督导对同一问题严重度判定不一致 | 后厨温度记录漏填，扣分从 3 分到 12 分不等（f10） | 评分细则结构化 + 严重度口径统一检索 |
| 店长只拿到分，不知道怎么改 | 扣分单无整改动作、无复核标准 | 自动生成「改什么 / 怎么改 / 谁复核」整改方案 |
| 关键说明留在个人便签或群聊，不随单据交接 | 复核时无法还原判断依据（f14） | 证据材料层强制结构化 + 审计留痕 |
| 门店改名后历史问题断链 | 主编号/版本字段不一致（f31） | 版本管控 + 门店主编号贯穿 |
| 整改闭环靠人盯，各节点耗时不透明 | 闭环 10 天，节点未分别计时（f01） | 巡店记录 + 整改状态 + 报告汇总 |

**业务目标**：同类问题复发率 34% → 15%，整改闭环 10 天 → 5 天；试点 10 家门店，验收口径为问题归类一致率 95%、重大问题漏报为零。

---

## 二、核心能力

- **自然语言查规则**：问「后厨温度记录漏填扣多少分」，返回判定标准、扣分档位、版本号与引用出处。
- **自动生成巡店报告**：按门店汇总评分、逐项扣分明细、整改状态，并附知识库中的同类整改案例。
- **扣分根因定位**：把「判定标准」「问题风险」「参考案例」三层知识串起来回答"为什么扣、为什么复发"。
- **整改方案输出**：给出责任人、期限、复核动作，避免"只扣分不给动作"。
- **全链路留痕**：登录、检索、问答、工具调用、知识变更、越权尝试全部写审计日志。
- **多轮业务对话**：Hermes 会话记忆支持追问，如"那 S001 这条怎么改"。

---

## 三、角色与权限（RBAC）

| 角色 | 数据范围 | 关键权限 | 明确禁止 |
|---|---|---|---|
| 管理员 `admin` | 全部门店 | 知识库维护、角色配置、审计日志、评分标准修改 | — |
| 总部运营 `hq_ops` | 全部门店 | 汇总评分、趋势报表、下发任务、修改评分标准 | 查看审计日志、维护知识库条目 |
| 区域督导 `supervisor` | 仅本片区门店 | 巡店打分、上传证据、整改跟踪、生成片区报告 | 跨片区数据、知识库写入 |
| 门店负责人 `store_manager` | 仅本门店 | 查看本店评分/扣分项/整改要求、提交回执 | 其他门店任何数据（连记录是否存在都不暴露） |

权限矩阵集中在 `config.yaml` 的 `rbac.roles`，改权限只改配置，不动代码。

**三层数据隔离**：接口层校验 → 工具层校验 → 检索层按 `store_scope` 过滤。RAG 检索时，无权限门店的资料**不会出现在结果里**，也不会提示"存在但不可见"。

---

## 四、FA4 五层知识结构

知识库不是"一堆文档"，而是按业务语义分五层建模，统一入库、可检索、可版本追溯：

| 层级 | 编码 | 存放内容 | 示例 |
|---|---|---|---|
| 业务目标 | `goal` | 指标、范围、验收口径、预算边界 | 复发率 34%→15%，试点 10 家 |
| 判定标准 | `criteria` | 评分细则、严重度分级、扣分档位 | 温度记录漏填 >2h 扣 10 分 |
| 证据材料 | `evidence` | 证据类型、字段规范、校验规则 | 四类证据 + 主编号/时间/版本校验 |
| 问题风险 | `risk` | 失效模式、红线、处置动作 | 门店改名导致历史断链 |
| 参考案例 | `case` | 真实整改案例（可按门店/片区限定可见） | S001 温度记录整改方案 |

每条知识带 `fa4_id / version / history / store_scope`：更新时旧内容强制进历史、版本号自增，历史只增不删。

---

## 五、系统架构

```mermaid
flowchart TB
    U[业务用户<br/>管理员 / 总部运营 / 督导 / 店长] -->|JWT| API[FastAPI 接口层]
    API --> RBAC[RBAC 权限与数据隔离]
    RBAC --> AG[Hermes 智能体主循环]
    AG --> P[任务拆解 Planner]
    P --> T1[工具: rag_search]
    P --> T2[工具: get_inspections]
    P --> T3[工具: generate_report]
    T1 --> RAG[RAG 检索引擎<br/>权限过滤]
    RAG --> KB[(FA4 知识库<br/>五层结构 + 版本管控)]
    T2 --> DATA[(巡店数据<br/>评分 / 扣分 / 整改)]
    T3 --> DATA
    API --> AUDIT[(审计日志<br/>jsonl 全留痕)]
    AG --> MEM[(会话记忆)]
```

**Hermes 主循环**：接问题 → 写入记忆 → 规则式（或 LLM）拆解为子任务 → 逐个调用工具 → 汇总回答并附引用 → 写回记忆。任一步工具失败不会中断会话，失败原因会如实出现在回答里。

---

## 六、代码实现

核心实现采用**单文件结构**：全部逻辑收敛在 `inspect_agent.py` 一个文件里，按 13 个章节组织（配置 → 统一响应 → 审计 → 安全 → 种子数据 → 运行态 → RBAC → RAG → 工具 → 智能体 → 鉴权依赖 → 请求模型 → 路由），便于逐段阅读与单文件部署。

| 维度 | 说明 |
|---|---|
| 文件规模 | `inspect_agent.py` 约 1100 行，含中文行内注释与函数 docstring |
| 运行依赖 | fastapi、uvicorn、pyyaml、PyJWT（自测另需 httpx） |
| 向量检索 | 纯 Python 稀疏哈希向量（中文单字 + 二元组）余弦召回，无编译依赖 |
| 数据存储 | 种子数据内嵌，运行态在内存；审计日志落 `logs/audit.jsonl` |
| 服务端口 | 8301 |

> 之所以不用 FAISS 作为默认后端：部分 Windows 环境的应用控制策略会拦截其 DLL，纯 Python 实现可保证"拷贝即跑"，且知识库规模在千条量级时性能足够。

---

## 七、快速开始

```bash
# 1. 进入代码目录
cd 连锁巡店与运营改进技术方案代码

# 2. 安装依赖（依赖锁在 requirements.txt）
pip install -r requirements.txt

# 3. 自测（27 项断言，无需先启动服务）
python verify_single.py

# 4. 启动服务
python inspect_agent.py
# → 健康检查 http://127.0.0.1:8301/health
# → 接口文档 http://127.0.0.1:8301/docs
```

运行环境：Python 3.11+（实测 3.13.14）。整套依赖只有 4 个运行包 + 1 个自测包，无编译型组件，Windows / macOS / Linux 均可直接跑。

配置可选：同目录的 `config.yaml` 会覆盖内置默认值，删掉也能跑。密钥支持环境变量注入：

```bash
export INSPECT_JWT_SECRET="your-production-secret"
```

### 演示账号

| 用户名 | 口令 | 角色 | 可见范围 |
|---|---|---|---|
| `admin` | `admin123` | 管理员 | 全部门店 |
| `hq_ops` | `ops123` | 总部运营 | 全部门店 |
| `supervisor` | `sup123` | 区域督导 | S001–S003（华东） |
| `store_manager` | `sto123` | 门店负责人 | S001 |

> 演示口令仅用于本地体验，生产环境必须替换，并改用 bcrypt/argon2 存储。

### 上手三条命令

```bash
# 登录取 token
curl -s -X POST http://127.0.0.1:8301/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"supervisor","password":"sup123"}'

# 问规则（带权限过滤的 RAG 检索）
curl -s -X POST http://127.0.0.1:8301/agent/query \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"session_id":"demo","query":"后厨温度记录漏填扣多少分？怎么整改？"}'

# 生成门店报告
curl -s -X POST http://127.0.0.1:8301/agent/query \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"session_id":"demo","query":"帮我生成门店S001的巡店报告"}'
```

---

## 八、接口一览

所有接口统一返回：

```json
{ "ok": true, "data": {}, "error": { "code": "", "msg": "" } }
```

| 方法 | 路径 | 所需权限 | 说明 |
|---|---|---|---|
| GET | `/health` | 无 | 健康检查 |
| POST | `/auth/login` | 无 | 登录签发 JWT |
| GET | `/inspections` | 登录即可（按角色过滤） | 巡店记录列表，支持 `store_id` |
| GET | `/inspections/{id}` | 登录即可（按角色过滤） | 巡店记录详情 |
| POST | `/kb/entries` | `kb.manage` | 新建 FA4 知识条目（v1） |
| PUT | `/kb/entries/{id}` | `kb.manage` | 更新条目（版本 +1，旧版留痕） |
| GET | `/kb/entries` | 登录即可（按门店过滤） | 知识条目清单 |
| GET | `/kb/entries/{id}/versions` | `kb.manage` | 版本历史 |
| POST | `/rag/search` | `rag.search` | 知识检索（自动权限过滤） |
| POST | `/agent/query` | `agent.chat` | 智能体问答（拆解→工具→汇总） |
| GET | `/audit` | `audit.view` | 审计日志（管理员） |

---

## 九、数据红线与安全设计

1. **知识库版本管控**：更新必须走白名单字段，旧内容进 `history`，版本号自增，历史不可删改；仅管理员可查历史。
2. **权限数据隔离**：门店范围来自 JWT 中的 `store_ids`，不信任前端参数；越权访问统一返回 403/404，不泄露资源存在性。
3. **敏感数据不外泄**：异常对外只返回「服务内部错误」，细节只进服务端日志；明文口令不驻留内存，加载即散列。
4. **全量留痕**：`logs/audit.jsonl` 记录操作人、角色、动作、目标与结果，越权尝试单独记 `PERMISSION_DENIED` / `TOOL_DENIED`。
5. **人工兜底边界**：严重度最终裁定、食品安全合格认定、加盟商处罚**不由系统自动给出**，只做提示与建议（对齐现场约束 f32）。

---

## 十、目录结构

```
.
├── 连锁巡店与运营改进技术方案代码/          # 可运行代码
│   ├── inspect_agent.py                    # 全部逻辑：配置/鉴权/RBAC/RAG/Hermes/路由
│   ├── config.yaml                         # 可选配置（端口、权限矩阵、LLM 地址）
│   ├── requirements.txt                    # 依赖清单（含自测用 httpx）
│   ├── verify_single.py                    # 27 项端到端断言
│   └── logs/audit.jsonl                    # 运行时自动生成（已 gitignore）
│
├── docs/                                    # 架构与验证证据
│   ├── ARCHITECTURE.md                      # 分层图、数据模型、权限矩阵、设计取舍
│   ├── openapi.json                         # 由 app.openapi() 导出的接口契约
│   └── test-output.txt                      # 27 项断言实跑输出（含环境与时间）
│
├── 连锁巡店与运营改进-现场调研报告.md        # 角色访谈与现状流程还原
├── 连锁巡店与运营改进-业务挖掘报告.md        # 业务机会、基线与立项决策链
├── 连锁巡店与运营改进-方案设计报告.md        # 方案设计（另附 .docx）
├── 禾里连锁巡店整改_现状流程图.png           # 现状流程图
├── 连锁巡店与运营改进-方案设计报告.docx
│
├── 练1_成本拆解表.csv                       # 成本与商务测算
├── 练2_人天估算与单价表.csv
├── 练3_Token月成本测算表.csv
├── 练4_部署方案对比表.csv
├── 练5_客户ROI一页纸.csv
├── 练6_正式报价单.csv
├── 项目一页纸（简介）.csv
│
├── LICENSE                                  # MIT
├── .gitignore                               # 排除缓存、日志、虚拟环境
└── README.md
```

---

## 十一、自测覆盖

`verify_single.py` 一条命令跑完，覆盖 27 项：

- 健康检查、四角色登录、错误口令 401、未认证 401
- 店长只见本店、督导错过 S004、总部见全量、越权详情 404
- 督导写知识库 403、条目创建 v1 → 更新 v2、版本历史含 create+update
- 管理员命中 S004 案例 / 督导被过滤、店长可查总部级细则、清单不含越权条目
- 智能体回答含扣分依据与 citations、越权生成报告被工具层拦截、片区内报告成功
- 审计日志含 `LOGIN_OK` / `RAG_API_SEARCH` / `AGENT_QUERY`、非管理员查审计 403

---

## 十二、关于技术选型的说明

- **Hermes**：目前没有可直接 `pip install` 的公开智能体框架包，本项目在代码的 Hermes 章节内实现了框架层能力（主循环、任务拆解、工具注册与调用、会话记忆），接口按可替换方式设计；若你指定的 Hermes 发行版存在，只需替换该层适配。
- **RAG 嵌入**：默认使用离线确定性哈希嵌入（中文单字 + 二元组），保证零外部依赖可跑通；切换真实模型只需改配置：

```yaml
hermes:
  llm:
    provider: openai_compatible
    base_url: "https://your-llm-endpoint/v1"
    api_key_env: LLM_API_KEY   # 密钥走环境变量，不落盘
    model: "your-model"
```

- **FA4**：作为知识建模方法落地在数据层（五层 + 版本 + 门店范围），检索按层级可加权，便于后续接入更强的语义模型。

---

## 十三、后续规划

- [ ] 巡店打分与整改闭环业务流（下发任务 → 打分 → 回执 → 复查 → 关闭）
- [ ] 数据持久化（SQLite/PostgreSQL）与向量索引落盘
- [ ] 跨门店趋势报表与督导间判定一致性分析
- [ ] 知识库批量导入（Excel/Word）与冲突检测
- [ ] 真实嵌入模型 + LLM 规划器接入，替换规则式拆解

---

## 十四、部署说明

代码是标准 ASGI 应用，任何支持 Python 的容器/云主机都能跑。推荐两种：

### 方式 A：Render（GitHub 直连，最省事）

1. New → Web Service → 选择本仓库
2. Root Directory 填 `连锁巡店与运营改进技术方案代码`
3. Build Command：`pip install -r requirements.txt`
4. Start Command：`uvicorn inspect_agent:app --host 0.0.0.0 --port $PORT`
5. 环境变量：`INSPECT_JWT_SECRET=<随机长字符串>`（不要在部署平台沿用演示密钥）

### 方式 B：Railway / 任意 VPS

```bash
pip install -r requirements.txt
uvicorn inspect_agent:app --host 0.0.0.0 --port 8301
```

> 注意：`inspect_agent.py` 直接运行时监听 `127.0.0.1:8301`，云端部署请用上面的 `uvicorn` 命令把 host 绑到 `0.0.0.0` 并读取平台注入的 `$PORT`。

### 部署自检（部署完立刻验证）

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://<你的域名>/health   # 期望 200
curl -s https://<你的域名>/health                                     # 期望 {"ok":true,...}
```

> 课程/评审场景的硬要求：必须是**公网可打开的 https 地址**；`trycloudflare` 临时隧道、`file:///`、`127.0.0.1` 都不算部署，免费实例当天休眠导致超时也会被判为失效。

---

## 十五、已知局限与常见问题

### 已知局限

| 局限 | 影响 | 后续动作 |
|---|---|---|
| 默认嵌入是哈希向量（字面重合），非神经语义 | 换个说法就可能召不回来 | 切 `rag.embedding.provider: api` 或接本地 Ollama 嵌入 |
| 默认 `llm.provider: none`，走规则式拆解 | 只识别关键词意图，不能处理复杂复合问题 | 配 `openai_compatible` 指向 Ollama / 云端模型 |
| 数据在内存，重启回种子 | 演示够用，不能当生产库 | 换 SQLite/PostgreSQL 仓储 |
| 严重度定级只给建议，不做最终裁定 | 符合业务红线，但需要人工在环 | 保留，属设计约束而非缺陷 |
| 单文件约 1100 行 | 功能继续增长会难维护 | 按第 3 节模块拆包 |

### 常见问题

**Q：启动报 `ModuleNotFoundError: fastapi`？**
A：`pip install -r requirements.txt`；确认装依赖的解释器与运行时是同一个。

**Q：端口 8301 被占用？**
A：改 `config.yaml` 的 `server.port`，或临时 `uvicorn inspect_agent:app --port 8311`。

**Q：登录返回 401，账号口令没错？**
A：口令散列包含服务端密钥；若换过 `INSPECT_JWT_SECRET`，已签发的令牌与内存里的散列都会变，重启进程重登即可。

**Q：为什么查不到某家门店的资料？**
A：这是权限过滤生效。督导只见 JWT 中 `store_ids` 内的门店，店长只见本店；越权记录与不存在记录统一返回 404，不暴露存在性。

**Q：换机器后 `git push` 报 `CRYPT_E_NO_REVOCATION_CHECK`？**
A：Windows schannel 无法校验证书吊销链，可临时 `git -c http.schannelCheckRevoke=false push`，或改用 OpenSSL 后端。

---

## 十六、免责声明

仓库内门店、人员、评分与证据编号均为**合成数据**，用于方法演示，不代表任何真实企业授权、业务执行或客户验收结果。涉及食品安全合格认定、加盟商处罚等判定，必须由具备权限的人员完成，系统仅提供辅助建议。

## License

[MIT](./LICENSE) © 2026 Qcycls
