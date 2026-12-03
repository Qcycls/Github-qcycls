# 系统架构说明

> 配套代码：`连锁巡店与运营改进技术方案代码/inspect_agent.py`（单文件，13 个章节）
> 接口契约：`docs/openapi.json`（由 `app.openapi()` 导出，10 个路径 / 11 个操作）
> 验证证据：`docs/test-output.txt`（27 项断言）

---

## 一、设计目标与约束

| 目标 | 落地方式 |
|---|---|
| 业务人员用自然语言查评分规则、要整改方案 | 智能体主循环 + FA4 知识库 RAG 检索 |
| 严重度口径可追溯，不再靠督导个人经验 | 判定标准层结构化，答案强制带条目 ID 与版本号 |
| 整改要"能执行"，不只是扣分 | 报告工具输出责任人 / 期限 / 复核动作 + 同类案例 |
| 四类角色权限隔离，督导不越片区、店长不见他店 | RBAC 矩阵 + JWT 门店清单 + 三层过滤 |
| 知识变更与业务操作可审计 | 版本历史（只增不删）+ `logs/audit.jsonl` |
| 拷贝即跑，不依赖编译型组件 | 纯 Python 稀疏哈希向量，零外部服务 |

约束：技术栈固定为 Python 3.11+ / FastAPI / Hermes / FA4 / RAG；不引入课程未要求的中间件。

---

## 二、分层结构

```mermaid
flowchart TB
    subgraph 接入层
        A[FastAPI 路由<br/>11 个操作]
    end
    subgraph 安全层
        B[JWT 鉴权<br/>get_current_user]
        C[权限闸门<br/>require_permission]
        D[数据范围<br/>allowed_store_ids]
    end
    subgraph 智能体层
        E[HermesAgent 主循环]
        F[Planner 任务拆解]
        G[ToolRegistry 工具表]
        H[会话记忆]
    end
    subgraph 能力层
        I[rag_search]
        J[get_inspections]
        K[generate_report]
    end
    subgraph 知识层
        L[FA4 五层条目]
        M[版本历史]
        N[稀疏向量缓存]
    end
    A --> B --> C --> D --> E
    E --> F --> G --> H
    G --> I & J & K
    I --> N --> L
    L --> M
    J --> O[(巡店记录)]
    K --> O
    A --> P[(审计日志)]
    E --> P
```

---

## 三、模块职责（单文件 13 节）

| 节 | 内容 | 关键实现 |
|---|---|---|
| 1 | 配置 | `DEFAULTS` 内嵌 + `config.yaml` 深合并 + `INSPECT_JWT_SECRET` 环境变量覆盖 |
| 2 | 统一响应 | `ok_response` / `error_response`，固定 `{ok, data, error{code,msg}}` |
| 3 | 审计 | `audit_log` 追加 jsonl，写锁保证行完整 |
| 4 | 安全 | SHA256(用户名:口令:服务端密钥)、PyJWT 签发与校验 |
| 5 | 种子数据 | 4 用户 / 4 门店 / 4 巡店记录 / 9 条 FA4 知识 |
| 6 | 运行态 | 用户散列表、门店索引、知识库 `_KB`、向量缓存 `_VECTORS` |
| 7 | RBAC | `has_permission` / `allowed_store_ids` / `entry_visible` |
| 8 | RAG | `rag_search`：向量召回 → 权限过滤 → 截断 |
| 9 | 工具层 | `ToolRegistry`（注册 / 鉴权 / 审计 / 异常转错误响应） |
| 10 | 智能体 | `agent_plan` / `HermesAgent.run` / `_compose` |
| 11 | 鉴权依赖 | `get_current_user` / `require_permission` |
| 12 | 请求模型 | 5 个 Pydantic 模型 |
| 13 | 路由 | 11 个操作 + 统一异常处理 |

---

## 四、数据模型

### 4.1 用户与令牌

```json
// 用户（内存）
{"username": "supervisor", "role": "supervisor", "store_ids": ["S001","S002","S003"], "region": "华东", "password_hash": "<sha256>"}

// JWT 载荷
{"sub": "supervisor", "role": "supervisor", "store_ids": ["S001","S002","S003"], "region": "华东", "iat": "...", "exp": "..."}
```

`store_ids` 是数据隔离的唯一来源，服务端不信任任何请求参数中的门店范围。

### 4.2 FA4 知识条目

| 字段 | 类型 | 说明 |
|---|---|---|
| `fa4_id` | str | 主键，种子固定 `FA4-SEED-00x`，新增为 `FA4-<uuid10>` |
| `layer` | enum | `goal` / `criteria` / `evidence` / `risk` / `case` |
| `title` / `content` | str | 必填，空则拒绝入库 |
| `tags` | list[str] | 业务标签，参与向量化 |
| `store_scope` | list[str] | 空=总部级全局；非空=仅这些门店可见 |
| `version` | int | 初始 1，每次更新 +1 |
| `history` | list | `{version, action, editor, ts, title, content}`，只增不删 |
| `status` | str | `active` / `deprecated` |

### 4.3 巡店记录

```json
{"inspection_id": "IN-20261101-001", "store_id": "S001", "region": "华东", "date": "2026-11-01",
 "inspector": "林亦舟", "total_score": 82,
 "items": [{"name": "后厨温度记录", "deduction": 10, "severity": "高", "note": "..."}],
 "rectification": {"status": "open", "owner": "叶书", "deadline": "2026-11-05", "receipt": null}}
```

---

## 五、权限矩阵

| 权限编码 | admin | hq_ops | supervisor | store_manager |
|---|:--:|:--:|:--:|:--:|
| `inspection.view_all` | ✓ | ✓ | | |
| `inspection.view_region` | | | ✓ | |
| `inspection.view_own` | | | | ✓ |
| `kb.manage` | ✓ | | | |
| `standard.modify` | ✓ | ✓ | | |
| `report.generate` | ✓ | ✓ | ✓ | |
| `audit.view` | ✓ | | | |
| `rag.search` / `agent.chat` | ✓ | ✓ | ✓ | ✓ |

判定规则：权限列表包含即通过（`has_permission`）；`view_all` 是"跨门店"的唯一通行证，其余角色只按 JWT 中的 `store_ids` 收敛。

---

## 六、三层鉴权与数据隔离

```mermaid
sequenceDiagram
    participant U as 用户
    participant R as 路由层
    participant D as 数据范围
    participant T as 工具层
    participant G as RAG 引擎
    U->>R: POST /agent/query (Bearer token)
    R->>R: ① 验签 + 验期 + 用户存在性 → 否则 401
    R->>R: ② require_permission("agent.chat") → 否则 403 并留痕
    R->>T: HermesAgent.run()
    T->>T: ③ 工具权限（任一满足）+ 门店参数二次校验
    T->>G: rag_search(query, scope)
    G->>G: ④ 条目 store_scope ∩ 用户 scope 才返回
    G-->>U: 命中结果（越权资料不出现在结果中）
```

四道闸门的意义：路由层挡未登录、权限层挡无角色、工具层挡伪造参数、检索层挡知识越权。任何一层单独被绕过，仍有后一道兜底。

---

## 七、关键设计决策

| 决策 | 理由 | 代价 |
|---|---|---|
| 默认规则式 Planner（`llm.provider: none`） | 无网络/无模型也能完整跑通，保证可复现 | 语义泛化弱，只识别关键词意图 |
| 单文件 13 节结构 | 课程交付强调"可运行 + 可读"，单文件降低部署与审阅成本 | 超过 1500 行需再拆分 |
| 稀疏哈希向量（单字 + 二元组） | 零编译依赖；FAISS 在部分 Windows 环境被应用控制策略拦截 DLL | 语义召回弱于神经嵌入 |
| 内存存储 | 演示与测试无需数据库，`verify_single.py` 可进程内直接跑 | 重启回到种子状态 |
| 越权返回 404 而非 403 | 不暴露"资源存在但你看不到" | 排障时需查审计日志 |
| 版本历史只增不删 | 知识口径变更可追溯，对应业务红线 | 存储随更新线性增长 |

---

## 八、错误码约定

| HTTP | `error.code` | 触发场景 |
|---|---|---|
| 400 | `BAD_REQUEST` / `INVALID_PARAMS` | 参数缺失、查询词为空 |
| 401 | `UNAUTHORIZED` | 缺令牌、令牌过期、用户不存在 |
| 403 | `PERMISSION_DENIED` | 角色无权限、跨门店访问 |
| 404 | `NOT_FOUND` | 条目/记录不存在或不可见 |
| 500 | `INTERNAL_ERROR` / `AGENT_ERROR` | 未捕获异常、主循环失败 |

---

## 九、扩展点

1. **接真实 LLM**：改 `config.yaml` 的 `hermes.llm.provider: openai_compatible` 即可，规划与汇总自动切换，规则式作为降级保留。
2. **换神经嵌入**：`rag.embedding` 增加 provider 分支，`_build_vector` 替换为 API 调用，检索接口不变。
3. **持久化**：把 `_KB` / `_INSPECTIONS` 换成 SQLite 仓储，接口层无需改动。
4. **多智能体**：`ToolRegistry` 已按工具维度隔离权限，可再拆出"评分助手 / 整改助手"两个 Agent 共用工具表。
