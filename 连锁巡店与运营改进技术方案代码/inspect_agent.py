# -*- coding: utf-8 -*-
"""连锁巡店与运营改进智能体系统 —— 单文件版（全部逻辑合并为一个 .py）。

运行：python inspect_agent.py          （默认 127.0.0.1:8301）
自测：python verify_single.py          （进程内端到端验证，无需先起服务）
依赖：fastapi / uvicorn / pyyaml / PyJWT / httpx（仅自测用）
说明：配置优先读同目录 config.yaml，缺失时用文件内默认配置；种子数据内嵌，无外部数据文件依赖。
"""
import datetime  # 时间戳与令牌有效期
import hashlib  # 口令散列与嵌入哈希
import json  # 审计日志与外部 LLM 报文
import os  # 路径与环境变量
import re  # 门店编号抽取
import threading  # 知识库与会话的线程安全
import urllib.request  # 外部 LLM/嵌入调用（标准库）
import uuid  # 新知识条目 ID

import jwt  # JWT 签发与校验
import yaml  # 读取 config.yaml
from fastapi import Depends, FastAPI, HTTPException, Request  # Web 框架
from fastapi.responses import JSONResponse  # 统一错误响应
from pydantic import BaseModel  # 请求体模型
from typing import Any, Optional  # 类型标注

# =====================================================================
# 第 1 节：配置（默认值内嵌 + config.yaml 覆盖 + 环境变量覆盖密钥）
# =====================================================================
DEFAULTS = {  # 代码内默认配置（config.yaml 缺失时兜底，保证单文件可直接跑）
    "app": {"name": "inspection-agent-single", "env": "dev"},  # 应用标识
    "server": {"host": "127.0.0.1", "port": 8301},  # 服务地址
    "security": {"jwt_secret": "CHANGE_ME_DEMO_SECRET_REPLACE_IN_PROD", "jwt_algorithm": "HS256", "token_expire_minutes": 480},  # 安全参数
    "rbac": {  # RBAC 权限矩阵（唯一权限依据）
        "roles": {
            "admin": ["kb.manage", "role.assign", "audit.view", "inspection.view_all", "standard.modify", "rag.search", "agent.chat", "report.generate"],  # 管理员
            "hq_ops": ["inspection.view_all", "standard.modify", "task.assign", "report.generate", "rag.search", "agent.chat"],  # 总部运营
            "supervisor": ["inspection.view_region", "inspection.score", "evidence.upload", "rectification.track", "rag.search", "agent.chat", "report.generate"],  # 区域督导
            "store_manager": ["inspection.view_own", "rectification.submit", "rag.search", "agent.chat"],  # 门店负责人
        }
    },
    "rag": {"embedding": {"dim": 256}, "retrieval": {"top_k": 5, "min_score": 0.0}},  # RAG 参数
    "hermes": {"llm": {"provider": "none", "base_url": "", "api_key_env": "LLM_API_KEY", "model": ""}, "memory": {"max_turns": 20}},  # 智能体参数
}
_CONFIG = None  # 配置单例缓存
_CONFIG_LOCK = threading.Lock()  # 配置加载锁


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并配置字典（override 覆盖 base，未提供的键保留默认值）。

    入参：base=默认配置；override=用户配置。
    出参：合并后的新字典。
    失败行为：无（非法类型直接按覆盖值写入）。
    """
    result = dict(base)  # 拷贝默认配置
    for key, value in (override or {}).items():  # 遍历用户配置
        if isinstance(value, dict) and isinstance(result.get(key), dict):  # 两边都是字典则递归
            result[key] = _deep_merge(result[key], value)  # 递归合并
        else:  # 其他类型直接覆盖
            result[key] = value  # 覆盖
    return result  # 返回合并结果


def get_config() -> dict:
    """读取全局配置（config.yaml 覆盖默认值，密钥支持环境变量覆盖）。

    入参：无（配置文件路径取本文件同目录 config.yaml）。
    出参：dict 完整配置。
    失败行为：YAML 非法时抛 RuntimeError（不允许带病启动）。
    """
    global _CONFIG  # 使用模块级缓存
    if _CONFIG is not None:  # 已加载
        return _CONFIG  # 直接返回
    with _CONFIG_LOCK:  # 加锁避免并发重复加载
        if _CONFIG is not None:  # 双重检查
            return _CONFIG  # 返回缓存
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")  # 同目录配置文件
        file_cfg = {}  # 文件配置容器
        if os.path.exists(path):  # 文件存在才读
            with open(path, "r", encoding="utf-8") as f:  # UTF-8 读取
                file_cfg = yaml.safe_load(f) or {}  # safe_load 防注入
            if not isinstance(file_cfg, dict):  # 顶层必须是映射
                raise RuntimeError("config.yaml 顶层必须是键值映射")  # 结构错误即失败
        _CONFIG = _deep_merge(DEFAULTS, file_cfg)  # 合并默认与文件配置
        env_secret = os.environ.get("INSPECT_JWT_SECRET", "")  # 环境变量优先级最高
        if env_secret:  # 生产环境用环境变量注入密钥
            _CONFIG["security"]["jwt_secret"] = env_secret  # 覆盖文件密钥
        return _CONFIG  # 返回配置


def cfg(path: str, default=None):
    """按 "a.b.c" 路径读取配置项。

    入参：path=点分路径；default=缺失时默认值。
    出参：配置值或默认值。
    失败行为：路径不存在返回 default（不抛异常，便于可选配置）。
    """
    node = get_config()  # 取根配置
    for part in path.split("."):  # 逐层下钻
        if not isinstance(node, dict) or part not in node:  # 路径中断
            return default  # 返回默认值
        node = node[part]  # 下钻一层
    return node  # 返回命中值


# =====================================================================
# 第 2 节：统一响应结构（所有对外接口的返回契约）
# =====================================================================
def ok_response(data: Any = None) -> dict:
    """构造成功响应。

    入参：data=业务数据。
    出参：{"ok": True, "data": data, "error": {"code": "", "msg": ""}}。
    失败行为：无。
    """
    return {"ok": True, "data": data, "error": {"code": "", "msg": ""}}  # 成功时 error 置空


def error_response(code: str, msg: str) -> dict:
    """构造失败响应。

    入参：code=业务错误码；msg=中文错误说明。
    出参：{"ok": False, "data": None, "error": {"code": code, "msg": msg}}。
    失败行为：无。
    """
    return {"ok": False, "data": None, "error": {"code": code, "msg": msg}}  # 失败时 data 置空


# =====================================================================
# 第 3 节：审计日志（所有操作/检索/问答留痕，满足业务追溯）
# =====================================================================
_AUDIT_LOCK = threading.Lock()  # 审计写锁


def _audit_path() -> str:
    """获取审计日志路径。

    入参：无。出参：str 绝对路径（本文件同目录 logs/audit.jsonl）。
    失败行为：目录创建失败抛 OSError（审计不可静默失败）。
    """
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")  # 日志目录
    os.makedirs(log_dir, exist_ok=True)  # 不存在则创建
    return os.path.join(log_dir, "audit.jsonl")  # 返回文件路径


def audit_log(user: str, role: str, action: str, detail: dict) -> None:
    """写入一条审计日志（jsonl 一行一条）。

    入参：user=操作人；role=角色；action=动作编码；detail=明细。
    出参：无。
    失败行为：写盘异常向上抛出——审计是数据红线，禁止吞异常。
    """
    record = {  # 组装审计记录
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),  # 时间
        "user": user,  # 操作人
        "role": role,  # 角色
        "action": action,  # 动作
        "detail": detail,  # 明细
    }
    line = json.dumps(record, ensure_ascii=False)  # 中文不转义，便于排查
    with _AUDIT_LOCK:  # 加锁保证行完整
        with open(_audit_path(), "a", encoding="utf-8") as f:  # 追加模式
            f.write(line + "\n")  # 写入并换行


def read_audit_logs(limit: int = 200) -> list:
    """读取审计日志（调用方负责权限校验）。

    入参：limit=最大条数。
    出参：list[dict]，最新在前。
    失败行为：文件不存在返回空列表；损坏行跳过。
    """
    path = _audit_path()  # 路径
    if not os.path.exists(path):  # 尚未产生日志
        return []  # 空列表
    with open(path, "r", encoding="utf-8") as f:  # 读取
        lines = [ln for ln in f.read().splitlines() if ln.strip()]  # 过滤空行
    out = []  # 结果容器
    for ln in lines[-limit:]:  # 最近 limit 条
        try:  # 单行容错
            out.append(json.loads(ln))  # 解析
        except json.JSONDecodeError:  # 损坏行
            continue  # 跳过
    out.reverse()  # 倒序：最新在前
    return out  # 返回


# =====================================================================
# 第 4 节：安全（口令散列 + JWT）
# =====================================================================
def _jwt_secret() -> str:
    """取 JWT 密钥。

    入参：无。出参：str 密钥。失败行为：密钥为空时抛 RuntimeError（禁止空密钥运行）。
    """
    secret = str(cfg("security.jwt_secret", ""))  # 读配置
    if not secret:  # 空密钥极其危险
        raise RuntimeError("JWT 密钥未配置")  # 拒绝启动
    return secret  # 返回


def hash_password(username: str, password: str) -> str:
    """口令散列：SHA256(用户名:口令:服务端密钥)。

    入参：username=用户名（盐的一部分）；password=明文口令。
    出参：str 十六进制散列。
    失败行为：无。注意：演示用 SHA256+服务端盐，生产应换 bcrypt/argon2。
    """
    material = f"{username}:{password}:{_jwt_secret()}"  # 待散列材料
    return hashlib.sha256(material.encode("utf-8")).hexdigest()  # 返回散列


def verify_password(username: str, password: str, password_hash: str) -> bool:
    """校验口令。

    入参：username；password；password_hash=存储散列。
    出参：bool。
    失败行为：散列为空或非法返回 False（统一按口令错误处理，防账号枚举）。
    """
    if not password_hash:  # 无散列
        return False  # 失败
    return hash_password(username, password) == password_hash  # 比对


def create_token(payload: dict) -> str:
    """签发 JWT。

    入参：payload={"username","role","store_ids","region"}。
    出参：str 令牌。
    失败行为：payload 缺 username 时抛 KeyError（由登录层保证必有）。
    """
    now = datetime.datetime.now(datetime.timezone.utc)  # 当前 UTC
    body = {  # 标准声明 + 业务声明
        "sub": payload["username"],  # 主体
        "role": payload["role"],  # 角色
        "store_ids": payload.get("store_ids", []),  # 可见门店（数据隔离依据）
        "region": payload.get("region", ""),  # 区域
        "iat": now,  # 签发时间
        "exp": now + datetime.timedelta(minutes=int(cfg("security.token_expire_minutes", 480))),  # 过期时间
    }
    return jwt.encode(body, _jwt_secret(), algorithm=str(cfg("security.jwt_algorithm", "HS256")))  # 签名返回


def verify_token(token: str) -> dict:
    """校验 JWT。

    入参：token=令牌。
    出参：dict 载荷。
    失败行为：过期/伪造/格式错抛 jwt.InvalidTokenError（调用方转 401）。
    """
    return jwt.decode(token, _jwt_secret(), algorithms=[str(cfg("security.jwt_algorithm", "HS256"))])  # 验签+验期


# =====================================================================
# 第 5 节：种子数据（内嵌，单文件无外部数据依赖）
# =====================================================================
USERS_SEED = [  # 演示账号（明文口令仅存在于种子，加载时立即散列并丢弃明文）
    {"username": "admin", "password": "admin123", "role": "admin", "display_name": "系统管理员", "store_ids": []},  # 管理员
    {"username": "hq_ops", "password": "ops123", "role": "hq_ops", "display_name": "总部运营-王敏", "store_ids": []},  # 总部运营
    {"username": "supervisor", "password": "sup123", "role": "supervisor", "display_name": "区域督导-林亦舟", "region": "华东", "store_ids": ["S001", "S002", "S003"]},  # 华东督导
    {"username": "store_manager", "password": "sto123", "role": "store_manager", "display_name": "店长-叶书", "store_ids": ["S001"]},  # S001 店长
]
STORES_SEED = [  # 门店清单
    {"store_id": "S001", "name": "禾里·静安店", "region": "华东"},  # 华东店
    {"store_id": "S002", "name": "禾里·浦东店", "region": "华东"},  # 华东店
    {"store_id": "S003", "name": "禾里·徐汇店", "region": "华东"},  # 华东店
    {"store_id": "S004", "name": "禾里·朝阳店", "region": "华北"},  # 华北店
]
INSPECTIONS_SEED = [  # 巡店记录（含扣分明细与整改状态）
    {"inspection_id": "IN-20261101-001", "store_id": "S001", "region": "华东", "date": "2026-11-01", "inspector": "林亦舟", "total_score": 82, "items": [  # S001 记录
        {"name": "后厨温度记录", "score": 5, "deduction": 10, "severity": "高", "note": "温度记录漏填2小时，证据编号 food-franchise-f10"},  # 扣分项
        {"name": "出品区卫生", "score": 8, "deduction": 5, "severity": "中", "note": "操作台边缘有残渣"},  # 扣分项
    ], "rectification": {"status": "open", "owner": "叶书", "deadline": "2026-11-05", "receipt": None}},  # 整改信息
    {"inspection_id": "IN-20261103-001", "store_id": "S001", "region": "华东", "date": "2026-11-03", "inspector": "林亦舟", "total_score": 88, "items": [  # S001 记录
        {"name": "新员工培训签到", "score": 7, "deduction": 5, "severity": "中", "note": "签到齐全但温度记录仍不会操作，签到不等于学会(f11)"},  # 扣分项
    ], "rectification": {"status": "open", "owner": "叶书", "deadline": "2026-11-08", "receipt": None}},  # 整改信息
    {"inspection_id": "IN-20261102-002", "store_id": "S002", "region": "华东", "date": "2026-11-02", "inspector": "林亦舟", "total_score": 91, "items": [  # S002 记录
        {"name": "库存先进先出", "score": 9, "deduction": 3, "severity": "低", "note": "两批原料标签朝内"},  # 扣分项
    ], "rectification": {"status": "closed", "owner": "浦东店长", "deadline": "2026-11-06", "receipt": "已更换标签并复核"}},  # 已闭环
    {"inspection_id": "IN-20261102-004", "store_id": "S004", "region": "华北", "date": "2026-11-02", "inspector": "华北督导", "total_score": 76, "items": [  # S004 记录（华北，用于隔离验证）
        {"name": "油烟机清洗记录", "score": 4, "deduction": 12, "severity": "高", "note": "清洗记录缺失15天"},  # 扣分项
    ], "rectification": {"status": "open", "owner": "朝阳店长", "deadline": "2026-11-09", "receipt": None}},  # 整改信息
]
FA4_SEED = [  # FA4 五层知识种子（goal=业务目标 criteria=判定标准 evidence=证据 risk=问题风险 case=参考案例）
    {"layer": "goal", "title": "业务目标：同类问题复发率34%降至15%", "content": "禾里连锁巡店改进项目核心业务目标：同类问题复发率从34%降至15%，整改闭环时长从10天缩至5天（证据编号 food-franchise-f00）。试点10家门店，验收口径为同类问题归类一致率95%、重大问题漏报为零（f02）。", "tags": ["目标", "复发率"], "store_scope": []},  # 业务目标层
    {"layer": "goal", "title": "试点门店选择标准（待核实）", "content": "试点10家门店的选取口径（按品类还是按复发率）尚未核实，需督导提供现场可行性、平台工程师提供数据可得性后确定。", "tags": ["试点", "选店口径"], "store_scope": []},  # 业务目标层
    {"layer": "criteria", "title": "评分细则：后厨温度记录漏填", "content": "后厨温度记录漏填判定标准：关键时段（备餐/出餐）温度记录连续漏填超过2小时记为高风险，单次扣10分；漏填1小时以内扣3分。严重度分级与最终裁定权归属运营与质量部门，督导仅可标注待确认（f10/f15）。", "tags": ["判定标准", "温度记录", "扣分"], "store_scope": []},  # 判定标准层
    {"layer": "criteria", "title": "评分细则：培训签到与实际掌握", "content": "培训签到齐全但新员工实际不会操作（如温度记录）时，不得视为培训合格：签到不等于学会（f11）。该项记中风险扣5分，并须暂停系统建议、交培训协调员核对，错误结果不得覆盖原记录（f15）。", "tags": ["判定标准", "培训"], "store_scope": []},  # 判定标准层
    {"layer": "evidence", "title": "证据材料规范：巡店四类证据", "content": "巡店须上传四类证据材料：巡店照片、温度记录、培训演练记录、复查证据。入库前先校验主编号、事件时间、版本字段；字段有歧义的记录进入人工修复队列，不进入自动推荐样本（f33）。", "tags": ["证据", "字段校验"], "store_scope": []},  # 证据材料层
    {"layer": "risk", "title": "问题风险：门店改名导致历史问题断链", "content": "门店改名后历史问题被断开，严重度版本不一致（f31），导致同类问题复发无法追踪。处置：整改回执必须带门店主编号与严重度版本字段，歧义记录进人工修复队列（f33）。", "tags": ["风险", "主编号"], "store_scope": []},  # 问题风险层
    {"layer": "risk", "title": "问题风险：关键说明不随单据交接", "content": "督导习惯把关键说明留在个人便签或群聊、事后才补进正式记录，未随单据交接（f14），导致复核难以还原判断依据。要求关键说明随单据流转，建议须显示对应原记录与待确认字段。", "tags": ["风险", "交接"], "store_scope": []},  # 问题风险层
    {"layer": "case", "title": "参考案例：S001店温度记录漏填整改", "content": "S001店2026-11-01巡店发现后厨温度记录漏填2小时，扣10分。整改方案：指定责任人叶书，3日内补录并安装温度自动提醒，5日内督导复查。适用于华东片区温度记录类问题。", "tags": ["案例", "整改", "温度记录"], "store_scope": ["S001", "S002", "S003"]},  # 参考案例层（华东限定）
    {"layer": "case", "title": "参考案例：华北片区油烟机清洗记录缺失整改", "content": "S004店巡店发现油烟机清洗记录缺失15天，扣12分。整改方案：48小时内联系第三方清洗并留档，区域督导7日内复查，未按时整改上报总部运营。仅限华北片区门店查阅。", "tags": ["案例", "整改", "油烟机"], "store_scope": ["S004"]},  # 参考案例层（华北限定）
]
LAYER_NAMES = {"goal": "业务目标", "criteria": "判定标准", "evidence": "证据材料", "risk": "问题风险", "case": "参考案例"}  # 五层中文名


# =====================================================================
# 第 6 节：运行态数据（用户/门店/巡店/知识库/向量缓存）
# =====================================================================
_USERS = []  # 用户列表（只存散列）
_STORES = {}  # store_id -> 门店
_INSPECTIONS = []  # 巡店记录
_KB = {}  # fa4_id -> 知识条目
_VECTORS = {}  # fa4_id -> 稀疏向量 dict
_STATE_LOCK = threading.RLock()  # 运行态读写锁
_SESSIONS = {}  # session_id -> 会话记忆


def _build_vector(text: str) -> dict:
    """哈希嵌入：文本 -> L2 归一化稀疏向量。

    入参：text=待嵌入文本。
    出参：dict{维度下标: 权重}（归一化后）。
    失败行为：空文本返回空 dict（相似度为 0，不产生误命中）。
    """
    dim = int(cfg("rag.embedding.dim", 256))  # 向量维度
    tokens = []  # token 容器
    buf = []  # 英文缓冲
    for ch in text or "":  # 逐字符扫描
        if "\u4e00" <= ch <= "\u9fff":  # 中文字符
            if buf:  # 英文缓冲落地
                tokens.append("".join(buf).lower())  # 小写英文词
                buf = []  # 清空
            tokens.append(ch)  # 中文单字
        elif ch.isalnum():  # 英文/数字
            buf.append(ch)  # 累积
        else:  # 分隔符
            if buf:  # 落地
                tokens.append("".join(buf).lower())  # 小写词
                buf = []  # 清空
    if buf:  # 收尾
        tokens.append("".join(buf).lower())  # 落地最后词
    chinese = [t for t in tokens if len(t) == 1 and "\u4e00" <= t <= "\u9fff"]  # 中文单字
    tokens += ["".join(pair) for pair in zip(chinese, chinese[1:])]  # 补充中文二元组（提升短语命中）
    vec = {}  # 稀疏向量
    for tok in tokens:  # 逐 token 投影
        h = hashlib.md5(tok.encode("utf-8")).hexdigest()  # 确定性哈希
        idx = int(h[:8], 16) % dim  # 映射维度
        sign = 1.0 if int(h[8:10], 16) % 2 == 0 else -1.0  # 随机符号减少碰撞相关
        vec[idx] = vec.get(idx, 0.0) + sign  # 累加
    norm = sum(v * v for v in vec.values()) ** 0.5  # 模长
    if norm > 0:  # 归一化
        vec = {k: v / norm for k, v in vec.items()}  # 单位化
    return vec  # 返回稀疏向量


def _cosine(a: dict, b: dict) -> float:
    """稀疏向量余弦相似度（向量已归一化，等价内积）。

    入参：a/b=稀疏向量。
    出参：float 相似度。
    失败行为：空向量返回 0.0。
    """
    if not a or not b:  # 任一为空
        return 0.0  # 相似度为 0
    if len(a) > len(b):  # 遍历较短的一侧
        a, b = b, a  # 交换
    return sum(v * b.get(k, 0.0) for k, v in a.items())  # 内积


def _entry_text(entry: dict) -> str:
    """把知识条目拼成用于向量化的文本。

    入参：entry=知识条目。出参：str 文本。失败行为：无。
    """
    tags = " ".join(entry.get("tags") or [])  # 标签拼接
    return f"{entry.get('layer_name', '')} {entry.get('title', '')} {tags} {entry.get('content', '')}"  # 层级+标题+标签+正文


def _reindex_entry(entry: dict) -> None:
    """重建单条知识的向量缓存（知识新增/更新后调用）。

    入参：entry=最新条目。出参：无。失败行为：无（纯内存计算）。
    """
    _VECTORS[entry["fa4_id"]] = _build_vector(_entry_text(entry))  # 覆盖向量


def _normalize_entry(raw: dict, editor: str = "system") -> dict:
    """规范化 FA4 条目（五层结构校验 + 版本字段初始化）。

    入参：raw=原始条目；editor=创建人。
    出参：dict 标准条目。
    失败行为：层级非法/标题或正文为空时抛 ValueError（脏数据不允许入库）。
    """
    layer = str(raw.get("layer", "")).strip()  # 层级
    if layer not in LAYER_NAMES:  # 层级必须合法
        raise ValueError(f"layer 必须是 {list(LAYER_NAMES)} 之一")  # 拒绝
    title = str(raw.get("title", "")).strip()  # 标题
    content = str(raw.get("content", "")).strip()  # 正文
    if not title or not content:  # 必填校验
        raise ValueError("title 与 content 不能为空")  # 拒绝
    now = datetime.datetime.now().isoformat(timespec="seconds")  # 时间戳
    fa4_id = str(raw.get("fa4_id") or f"FA4-{uuid.uuid4().hex[:10]}")  # 条目ID（可外部指定）
    return {  # 返回标准结构
        "fa4_id": fa4_id,  # 主键
        "layer": layer,  # 层级编码
        "layer_name": LAYER_NAMES[layer],  # 层级中文名
        "title": title,  # 标题
        "content": content,  # 正文
        "tags": list(raw.get("tags") or []),  # 标签
        "store_scope": list(raw.get("store_scope") or []),  # 门店可见范围（空=总部级全局）
        "version": 1,  # 初始版本
        "status": str(raw.get("status") or "active"),  # 状态
        "created_at": now,  # 创建时间
        "updated_at": now,  # 更新时间
        "history": [{"version": 1, "action": "create", "editor": editor, "ts": now, "title": title, "content": content}],  # 版本历史（只增不删）
    }


def init_state() -> None:
    """初始化运行态数据：用户散列、门店索引、巡店记录、知识库与向量。

    入参：无。
    出参：无。
    失败行为：种子数据非法时抛 ValueError/RuntimeError（启动即失败）。
    """
    global _USERS, _STORES, _INSPECTIONS  # 修改模块级状态
    with _STATE_LOCK:  # 加锁
        _USERS = []  # 重置用户
        for u in USERS_SEED:  # 逐条转换
            safe = {k: v for k, v in u.items() if k != "password"}  # 剥离明文口令（数据红线）
            safe["password_hash"] = hash_password(u["username"], u["password"])  # 只保留加盐散列
            _USERS.append(safe)  # 写入
        _STORES = {s["store_id"]: s for s in STORES_SEED}  # 门店索引
        _INSPECTIONS = list(INSPECTIONS_SEED)  # 巡店记录
        _KB.clear()  # 清空知识库
        _VECTORS.clear()  # 清空向量
        for i, raw in enumerate(FA4_SEED, start=1):  # 装载知识种子
            entry = _normalize_entry({**raw, "fa4_id": f"FA4-SEED-{i:03d}"})  # 规范化（固定ID便于追溯）
            _KB[entry["fa4_id"]] = entry  # 入库
            _reindex_entry(entry)  # 建向量


def get_user(username: str):
    """按用户名查用户。

    入参：username=用户名。出参：dict 或 None。失败行为：无。
    """
    for u in _USERS:  # 线性查找（用户量小）
        if u["username"] == username:  # 命中
            return u  # 返回
    return None  # 未找到


def get_store(store_id: str):
    """按门店编号查门店。

    入参：store_id=门店编号。出参：dict 或 None。失败行为：无。
    """
    return _STORES.get(store_id)  # 字典查找


def get_inspections_scoped(scope) -> list:
    """按门店范围取巡店记录。

    入参：scope=None 表示全量；否则为门店编号 list。
    出参：list[dict] 巡店记录。
    失败行为：无（scope 为空列表时返回空结果）。
    """
    if scope is None:  # 全量
        return list(_INSPECTIONS)  # 拷贝返回
    allowed = set(scope)  # 集合加速
    return [r for r in _INSPECTIONS if r["store_id"] in allowed]  # 过滤


def create_kb_entry(raw: dict, editor: str) -> dict:
    """创建 FA4 知识条目（v1）。

    入参：raw=条目；editor=创建人。
    出参：dict 条目。
    失败行为：ID 冲突或字段非法抛 ValueError。
    """
    with _STATE_LOCK:  # 加锁
        entry = _normalize_entry(raw, editor)  # 规范化
        if entry["fa4_id"] in _KB:  # 主键冲突
            raise ValueError(f"FA4条目ID已存在: {entry['fa4_id']}")  # 拒绝
        _KB[entry["fa4_id"]] = entry  # 入库
        _reindex_entry(entry)  # 建向量
        return entry  # 返回


def update_kb_entry(fa4_id: str, patch: dict, editor: str) -> dict:
    """更新 FA4 条目：旧内容强制进历史、版本号+1（版本管控红线）。

    入参：fa4_id=条目ID；patch=变更字段；editor=修改人。
    出参：dict 新版本条目。
    失败行为：条目不存在抛 KeyError；无可更新字段抛 ValueError。
    """
    allowed_fields = {"title", "content", "tags", "store_scope", "status"}  # 白名单字段
    changed = {k: v for k, v in (patch or {}).items() if k in allowed_fields and v is not None}  # 过滤
    if not changed:  # 空更新
        raise ValueError("更新内容为空或不包含可更新字段")  # 拒绝
    with _STATE_LOCK:  # 加锁
        if fa4_id not in _KB:  # 条目必须存在
            raise KeyError(f"FA4条目不存在: {fa4_id}")  # 抛错转 404
        entry = _KB[fa4_id]  # 当前条目
        now = datetime.datetime.now().isoformat(timespec="seconds")  # 时间
        entry["history"].append({  # 版本管控：旧版本留痕
            "version": entry["version"],  # 旧版本号
            "action": "update",  # 动作
            "editor": editor,  # 修改人
            "ts": now,  # 时间
            "title": entry["title"],  # 旧标题
            "content": entry["content"],  # 旧正文
        })
        entry["version"] += 1  # 版本递增
        for k, v in changed.items():  # 应用变更
            entry[k] = list(v) if k in {"tags", "store_scope"} else str(v)  # 列表/字符串分别处理
        entry["updated_at"] = now  # 刷新时间
        _reindex_entry(entry)  # 更新向量（知识库与索引保持一致）
        return entry  # 返回新版本


def list_kb_entries() -> list:
    """列出全部知识条目（不做权限过滤）。

    入参：无。出参：list[dict]。失败行为：无。
    """
    return list(_KB.values())  # 拷贝返回


# =====================================================================
# 第 7 节：RBAC 与数据范围
# =====================================================================
def has_permission(role: str, permission: str) -> bool:
    """判定角色是否拥有权限编码。

    入参：role=角色；permission=权限编码。
    出参：bool。
    失败行为：角色或权限不存在返回 False（默认拒绝原则）。
    """
    roles = cfg("rbac.roles", {}) or {}  # 权限矩阵
    return permission in (roles.get(role) or [])  # 列表包含才放行


def allowed_store_ids(user: dict):
    """计算用户可见门店范围（RAG 与业务数据共用的隔离依据）。

    入参：user=用户载荷（含 role/store_ids）。
    出参：None=全量；否则为门店编号 list。
    失败行为：未知角色返回空 list（默认不可见）。
    """
    role = user.get("role", "")  # 角色
    # 权限校验说明：view_all 是"跨门店看数据"的唯一通行证，逐层收窄；
    # 显式判定不依赖隐式回退，防止新增角色误配后意外看到全量数据。
    if has_permission(role, "inspection.view_all"):  # 管理员/总部运营
        return None  # 全量
    return list(user.get("store_ids") or [])  # 督导/店长仅令牌声明的门店


def entry_visible(entry: dict, scope) -> bool:
    """判定知识条目对某门店范围是否可见（RAG 权限过滤唯一判定点）。

    入参：entry=知识条目；scope=None 全量，否则门店 list。
    出参：bool。
    失败行为：无（scope 非空且无交集即不可见，默认拒绝）。
    """
    if scope is None:  # 全量可见
        return True  # 放行
    entry_scope = entry.get("store_scope") or []  # 条目门店范围
    if not entry_scope:  # 总部级制度/标准
        return True  # 所有角色可查
    return bool(set(entry_scope) & set(scope))  # 有交集才放行


# =====================================================================
# 第 8 节：RAG 检索
# =====================================================================
def rag_search(query: str, scope, top_k: Optional[int] = None) -> list:
    """RAG 检索主入口：向量召回 + 权限过滤。

    入参：query=查询文本；scope=可见门店范围；top_k=条数（默认取配置）。
    出参：list[dict]，含 fa4_id/score/layer/title/content/version。
    失败行为：无（空知识库返回空列表）。
    """
    top_k = int(top_k or cfg("rag.retrieval.top_k", 5))  # 召回条数
    min_score = float(cfg("rag.retrieval.min_score", 0.0))  # 最低相似度
    query_vec = _build_vector(query)  # 查询向量化
    scored = []  # 候选
    for fa4_id, vec in list(_VECTORS.items()):  # 遍历向量缓存
        entry = _KB.get(fa4_id)  # 取条目（可能已删除）
        if entry is None:  # 条目不存在
            continue  # 跳过
        if not entry_visible(entry, scope):  # 权限过滤（数据红线：无权限资料不返回）
            continue  # 静默丢弃，不暴露存在性
        score = _cosine(query_vec, vec)  # 相似度
        if score > min_score:  # 阈值过滤
            scored.append((score, entry))  # 记录
    scored.sort(key=lambda x: -x[0])  # 降序
    return [{  # 组装返回
        "fa4_id": e["fa4_id"],  # 条目ID
        "score": round(s, 4),  # 相似度
        "layer": e["layer"],  # 层级编码
        "layer_name": e["layer_name"],  # 层级名
        "title": e["title"],  # 标题
        "content": e["content"],  # 正文
        "tags": e.get("tags", []),  # 标签
        "version": e["version"],  # 版本（追溯用）
    } for s, e in scored[:top_k]]  # 截断 top_k


# =====================================================================
# 第 9 节：Hermes 工具层（工具注册 + 权限闸门 + 审计）
# =====================================================================
class ToolRegistry:
    """工具注册表：统一登记工具、权限要求与说明，调用时统一鉴权与留痕。"""

    def __init__(self):
        """初始化注册表。

        入参：无。出参：无。失败行为：无。
        """
        self._tools = {}  # name -> {"fn","perms","desc"}

    def register(self, name: str, fn, perms, desc: str) -> None:
        """注册工具。

        入参：name=工具名；fn=可调用对象；perms=允许调用该工具所需权限（str 或 list，任一满足即可）；desc=说明。
        出参：无。失败行为：name 重复时抛 ValueError（防止工具被静默覆盖）。
        """
        if name in self._tools:  # 重复注册
            raise ValueError(f"工具已注册: {name}")  # 拒绝覆盖
        self._tools[name] = {"fn": fn, "perms": [perms] if isinstance(perms, str) else list(perms), "desc": desc}  # 保存

    def call(self, name: str, args: dict, user: dict) -> dict:
        """调用工具（鉴权 -> 执行 -> 审计）。

        入参：name=工具名；args=参数；user=调用者载荷。
        出参：统一响应 dict。
        失败行为：工具不存在/无权限/执行异常均返回 error_response（不向上抛，避免打断主循环）。
        """
        tool = self._tools.get(name)  # 取工具
        if tool is None:  # 不存在
            return error_response("TOOL_NOT_FOUND", f"工具不存在: {name}")  # 返回错误
        role = user.get("role", "")  # 调用者角色
        # 权限校验说明：工具是智能体能触达数据的唯一通道，必须在执行前卡权限；
        # 权限"任一满足"即放行（如巡店数据对 view_all/view_region/view_own 都开放），
        # 真正的门店级收窄由工具内部再卡一次，形成双层防护。
        if not any(has_permission(role, p) for p in tool["perms"]):  # 权限不满足
            audit_log(user.get("sub", "?"), role, "TOOL_DENIED", {"tool": name})  # 越权留痕
            return error_response("PERMISSION_DENIED", f"当前角色无权调用工具 {name}")  # 拒绝
        try:  # 执行工具
            result = tool["fn"](args, user)  # 调用
        except Exception as exc:  # 工具异常
            audit_log(user.get("sub", "?"), role, "TOOL_ERROR", {"tool": name, "error": str(exc)})  # 异常留痕
            return error_response("TOOL_ERROR", f"工具执行失败: {exc}")  # 转为错误响应
        audit_log(user.get("sub", "?"), role, "TOOL_CALL", {"tool": name, "ok": bool(result.get("ok"))})  # 调用留痕
        return result  # 返回结果


def tool_rag_search(args: dict, user: dict) -> dict:
    """工具：检索 FA4 知识库（SOP/评分细则/案例）。

    入参：args={"query","top_k"?}；user=调用者。
    出参：ok_response({"query","results"})。
    失败行为：查询为空返回 error_response。
    """
    query = str(args.get("query", "")).strip()  # 查询词
    if not query:  # 必填
        return error_response("INVALID_PARAMS", "query 不能为空")  # 拒绝
    results = rag_search(query, allowed_store_ids(user), args.get("top_k"))  # 带权限过滤检索
    audit_log(user.get("sub", "?"), user.get("role", "?"), "RAG_SEARCH", {"query": query, "hits": len(results)})  # 检索留痕
    return ok_response({"query": query, "results": results})  # 返回


def tool_get_inspections(args: dict, user: dict) -> dict:
    """工具：查询权限范围内巡店记录。

    入参：args={"store_id"?}；user=调用者。
    出参：ok_response({"records","scope"})。
    失败行为：指定门店越权时返回 error_response。
    """
    scope = allowed_store_ids(user)  # 可见范围
    store_id = str(args.get("store_id") or "").strip()  # 指定门店
    if store_id:  # 指定了门店
        # 权限校验说明：显式参数必须二次校验，防止伪造 store_id 拉取他店数据；
        # 这是门店级隔离的第二道闸门（第一道在接口层）。
        if scope is not None and store_id not in scope:  # 越权
            audit_log(user.get("sub", "?"), user.get("role", "?"), "DATA_DENIED", {"store_id": store_id})  # 留痕
            return error_response("PERMISSION_DENIED", f"无权查看门店 {store_id} 的巡店数据")  # 拒绝
        records = get_inspections_scoped([store_id])  # 只查该店
    else:  # 未指定
        records = get_inspections_scoped(scope)  # 按范围查
    return ok_response({"records": records, "scope": scope if scope is not None else "ALL"})  # 返回


def tool_generate_report(args: dict, user: dict) -> dict:
    """工具：生成门店巡店报告（评分汇总 + 扣分明细 + 整改建议）。

    入参：args={"store_id"}；user=调用者。
    出参：ok_response({"store_id","report"})。
    失败行为：无权限/门店不存在/缺参返回 error_response。
    """
    if not has_permission(user.get("role", ""), "report.generate"):  # 报告权限
        return error_response("PERMISSION_DENIED", "当前角色无权生成巡店报告")  # 拒绝
    store_id = str(args.get("store_id") or "").strip()  # 门店
    if not store_id:  # 必填
        return error_response("INVALID_PARAMS", "store_id 不能为空")  # 拒绝
    scope = allowed_store_ids(user)  # 可见范围
    # 权限校验说明：报告会带出门店明细，生成前必须卡门店范围——督导只能生成片区内报告。
    if scope is not None and store_id not in scope:  # 越权
        return error_response("PERMISSION_DENIED", f"无权为门店 {store_id} 生成报告")  # 拒绝
    store = get_store(store_id)  # 门店
    if store is None:  # 不存在
        return error_response("NOT_FOUND", f"门店不存在: {store_id}")  # 拒绝
    records = get_inspections_scoped([store_id])  # 记录
    lines = [f"【巡店报告】门店 {store_id}（{store['name']}）"]  # 报告头
    if not records:  # 无记录
        lines.append("该门店暂无巡店记录。")  # 提示
    for rec in records:  # 逐次巡店
        lines.append(f"- {rec['date']} 巡店（评分 {rec['total_score']}，督导 {rec['inspector']}）：")  # 概要
        for item in rec.get("items", []):  # 逐扣分项
            lines.append(f"    · {item['name']}：扣{item['deduction']}分（{item['severity']}风险）— {item['note']}")  # 明细
        rect = rec.get("rectification", {})  # 整改
        lines.append(f"    整改状态：{rect.get('status', '未知')}，责任人 {rect.get('owner', '未指派')}，期限 {rect.get('deadline', '未定')}")  # 状态
    hits = rag_search(f"{store_id} 扣分 整改 建议 案例", allowed_store_ids(user), 3)  # 相关案例
    if hits:  # 有案例
        lines.append("【整改建议（来自知识库案例）】")  # 建议标题
        for h in hits:  # 逐条
            lines.append(f"- 《{h['title']}》：{h['content'][:80]}…")  # 摘要
    report = "\n".join(lines)  # 合成
    audit_log(user.get("sub", "?"), user.get("role", "?"), "REPORT_GENERATED", {"store_id": store_id})  # 留痕
    return ok_response({"store_id": store_id, "report": report})  # 返回


def build_registry() -> ToolRegistry:
    """构建默认工具表。

    入参：无。出参：ToolRegistry。失败行为：无。
    """
    reg = ToolRegistry()  # 注册表
    reg.register("rag_search", tool_rag_search, "rag.search", "检索巡店SOP、评分细则与整改案例")  # 检索工具
    reg.register("get_inspections", tool_get_inspections, ["inspection.view_all", "inspection.view_region", "inspection.view_own"], "查询权限范围内巡店记录")  # 数据工具（三种查看权限任一即可）
    reg.register("generate_report", tool_generate_report, "report.generate", "生成门店巡店报告")  # 报告工具
    return reg  # 返回


# =====================================================================
# 第 10 节：Hermes 智能体（记忆 + 任务拆解 + 工具调用 + 汇总）
# =====================================================================
def mem_append(session_id: str, role: str, content: str) -> None:
    """追加会话记忆并按上限截断。

    入参：session_id=会话；role=说话方；content=内容。
    出参：无。失败行为：session_id 为空则忽略。
    """
    if not session_id:  # 无会话
        return  # 忽略
    hist = _SESSIONS.setdefault(session_id, [])  # 取或建
    hist.append({"role": role, "content": content, "ts": datetime.datetime.now().isoformat(timespec="seconds")})  # 追加
    limit = int(cfg("hermes.memory.max_turns", 20)) * 3  # 按条数上限（每轮约3条）
    if len(hist) > limit:  # 超限
        _SESSIONS[session_id] = hist[-limit:]  # 保留最近


def mem_history(session_id: str) -> list:
    """读取会话记忆。

    入参：session_id=会话。出参：list[dict]。失败行为：无（空会话返回空列表）。
    """
    return list(_SESSIONS.get(session_id, []))  # 拷贝返回


def llm_chat(prompt: str):
    """调用外部 LLM（OpenAI 兼容）；未启用或失败返回 None。

    入参：prompt=提示词。
    出参：str 或 None。
    失败行为：任何异常均返回 None——LLM 是增强能力，失败必须降级为规则式回答。
    """
    llm_cfg = cfg("hermes.llm", {}) or {}  # 读配置
    if str(llm_cfg.get("provider", "none")) == "none":  # 未启用
        return None  # 降级
    try:  # 网络调用兜底
        key = os.environ.get(str(llm_cfg.get("api_key_env", "LLM_API_KEY")), "")  # 密钥只走环境变量
        req = urllib.request.Request(  # 构造请求
            str(llm_cfg.get("base_url", "")).rstrip("/") + "/chat/completions",  # 端点
            data=json.dumps({"model": llm_cfg.get("model", ""), "messages": [{"role": "user", "content": prompt}]}).encode("utf-8"),  # 报文
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},  # 头
        )
        with urllib.request.urlopen(req, timeout=30) as resp:  # 发送
            data = json.loads(resp.read().decode("utf-8"))  # 解析
        return data["choices"][0]["message"]["content"]  # 回答
    except Exception:  # 任何失败
        return None  # 降级


def extract_store_id(text: str):
    """从文本抽取门店编号（S + 三位数字）。

    入参：text=文本。出参：str 或 None。失败行为：无。
    """
    match = re.search(r"(?<![A-Za-z0-9])S\d{3}(?![0-9])", text or "")  # 匹配 S+三位数字（不用 \b：中文与S相邻时 \b 不成立）
    return match.group(0) if match else None  # 返回


def agent_plan(query: str) -> list:
    """任务拆解：自然语言问题 -> 工具调用序列（规则式，可被 LLM 规划器替换）。

    入参：query=用户问题。
    出参：list[dict] 子任务（按序执行）。
    失败行为：无法识别意图时默认走知识库检索（最安全兜底）。
    """
    tasks = []  # 子任务
    is_report = ("报告" in query or "汇总" in query) and ("生成" in query or "出" in query)  # 报告意图
    is_rectify = any(k in query for k in ("整改", "怎么改", "根因", "为什么扣", "复现"))  # 整改/根因意图
    store_id = extract_store_id(query)  # 门店
    if is_report:  # 报告
        if store_id:  # 有门店
            tasks.append({"tool": "generate_report", "args": {"store_id": store_id}})  # 直接生成
        else:  # 无门店
            tasks.append({"tool": "get_inspections", "args": {}})  # 先查数据
            tasks.append({"tool": "rag_search", "args": {"query": query}})  # 再查规则
    elif is_rectify:  # 整改/根因
        tasks.append({"tool": "rag_search", "args": {"query": query}})  # 查标准与案例
        if store_id:  # 有门店
            tasks.append({"tool": "get_inspections", "args": {"store_id": store_id}})  # 查扣分记录
    else:  # 默认
        tasks.append({"tool": "rag_search", "args": {"query": query}})  # 检索兜底
        if store_id:  # 有门店
            tasks.append({"tool": "get_inspections", "args": {"store_id": store_id}})  # 附数据
    return tasks or [{"tool": "rag_search", "args": {"query": query}}]  # 保证非空


class HermesAgent:
    """Hermes 智能体：主循环 = 记忆 -> 拆解 -> 工具 -> 汇总 -> 记忆。"""

    def __init__(self, registry: ToolRegistry):
        """初始化。

        入参：registry=工具注册表。出参：无。失败行为：registry 为空抛 ValueError。
        """
        if registry is None:  # 必须绑定工具
            raise ValueError("HermesAgent 必须绑定工具注册表")  # 拒绝
        self.registry = registry  # 保存

    def run(self, session_id: str, user: dict, query: str) -> dict:
        """执行主循环。

        入参：session_id；user=调用者；query=问题。
        出参：统一响应 {"ok","data":{"answer","subtasks","citations","session_id"},"error"}。
        失败行为：单个工具失败不中断循环，失败原因进入回答。
        """
        mem_append(session_id, "user", query)  # 记忆用户提问
        tasks = agent_plan(query)  # 拆解
        results = []  # 工具结果
        for task in tasks:  # 顺序执行
            results.append({"task": task, "result": self.registry.call(task["tool"], task["args"], user)})  # 调用
        answer, citations = self._compose(query, results)  # 汇总
        mem_append(session_id, "assistant", answer)  # 记忆回答
        return {"ok": True, "data": {"answer": answer, "subtasks": tasks, "citations": citations, "session_id": session_id}, "error": {"code": "", "msg": ""}}  # 统一结构

    def _compose(self, query: str, results: list):
        """汇总：优先 LLM，失败降级规则式。

        入参：query；results=工具结果。出参：(answer, citations)。失败行为：无。
        """
        hits, facts, failures = [], [], []  # 分类容器
        for item in results:  # 遍历
            res = item["result"]  # 结果
            tool = item["task"]["tool"]  # 工具名
            if not res.get("ok"):  # 失败
                failures.append(f"{tool}: {res['error']['msg']}")  # 记录失败
            elif tool == "rag_search":  # 检索
                hits.extend(res["data"]["results"])  # 收集
            elif tool == "generate_report":  # 报告
                facts.append(res["data"]["report"])  # 收集
            elif tool == "get_inspections":  # 数据
                for rec in res["data"]["records"][:3]:  # 最近3次
                    detail = "；".join(f"{i['name']}(扣{i['deduction']})" for i in rec.get("items", []))  # 扣分摘要
                    facts.append(f"{rec['store_id']} {rec['date']} 评分{rec['total_score']}：{detail}")  # 单行
        citations = [{"fa4_id": h["fa4_id"], "title": h["title"], "version": h["version"]} for h in hits]  # 引用清单
        prompt = self._build_prompt(query, hits, facts)  # 提示词
        answer = llm_chat(prompt)  # 尝试 LLM
        if answer:  # LLM 成功
            return answer, citations  # 返回
        return self._rule_compose(query, hits, facts, failures), citations  # 规则式兜底

    def _build_prompt(self, query: str, hits: list, facts: list) -> str:
        """构造 LLM 提示词。

        入参：query；hits=知识命中；facts=数据摘要。出参：str。失败行为：无。
        """
        knowledge = "\n".join(f"- [{h['layer_name']}|v{h['version']}] {h['title']}：{h['content']}" for h in hits[:5]) or "（无检索结果）"  # 知识段
        fact_text = "\n".join(facts[:5]) or "（无门店数据）"  # 数据段
        return f"你是连锁餐饮巡店业务助手。请依据以下知识与数据回答，引用时注明知识标题与版本。\n\n【问题】{query}\n\n【知识库】\n{knowledge}\n\n【门店数据】\n{fact_text}"  # 提示词

    def _rule_compose(self, query: str, hits: list, facts: list, failures: list) -> str:
        """规则式回答合成（离线兜底）。

        入参：query；hits；facts；failures。出参：str 回答。失败行为：无。
        """
        parts = [f"【问题】{query}"]  # 复述问题
        if hits:  # 有知识
            parts.append("【依据知识库（FA4）】")  # 标题
            for h in hits[:3]:  # 前三条
                snippet = h["content"][:120] + ("…" if len(h["content"]) > 120 else "")  # 摘要
                parts.append(f"- [{h['layer_name']}|v{h['version']}] {h['title']}：{snippet}")  # 条目
        else:  # 无知识
            parts.append("【知识库】未检索到相关知识（可能超出权限范围或知识库未收录）。")  # 如实告知
        if facts:  # 有数据
            parts.append("【门店数据】")  # 标题
            parts.extend(f"- {f}" for f in facts[:5])  # 逐条
        if failures:  # 有失败
            parts.append("【注意】部分操作未能完成：")  # 提示
            parts.extend(f"- {f}" for f in failures)  # 如实列出
        return "\n".join(parts)  # 拼接


# =====================================================================
# 第 11 节：鉴权依赖
# =====================================================================
def get_current_user(request: Request) -> dict:
    """从 Authorization 头解析当前用户。

    入参：request=请求。出参：dict 载荷。
    失败行为：缺令牌/令牌非法/用户不存在统一 401（不暴露具体原因）。
    """
    header = request.headers.get("Authorization", "")  # 鉴权头
    if not header.startswith("Bearer "):  # 必须 Bearer
        raise HTTPException(status_code=401, detail="缺少访问令牌")  # 401
    token = header[len("Bearer "):].strip()  # 令牌
    try:  # 校验
        payload = verify_token(token)  # 验签+验期
    except Exception:  # 任何失败
        raise HTTPException(status_code=401, detail="令牌无效或已过期")  # 401
    if get_user(payload.get("sub", "")) is None:  # 用户必须存在
        raise HTTPException(status_code=401, detail="用户不存在")  # 401
    return payload  # 返回载荷


def require_permission(permission: str):
    """生成"必须拥有某权限"的依赖。

    入参：permission=权限编码。
    出参：依赖函数。
    失败行为：无权限 403 并留痕。
    """

    def _checker(user: dict = Depends(get_current_user)) -> dict:  # 校验函数
        # 权限校验说明：所有受保护接口先过这道闸门再进业务逻辑，默认拒绝（矩阵没有=没有），
        # 并把越权尝试写入审计，满足业务追溯要求。
        if not has_permission(user.get("role", ""), permission):  # 判定
            audit_log(user.get("sub", "?"), user.get("role", "?"), "PERMISSION_DENIED", {"permission": permission})  # 留痕
            raise HTTPException(status_code=403, detail=f"无权限: {permission}")  # 403
        return user  # 放行

    return _checker  # 返回依赖


# =====================================================================
# 第 12 节：请求体模型
# =====================================================================
class LoginRequest(BaseModel):
    """登录请求。"""
    username: str  # 用户名
    password: str  # 明文口令


class KbCreateRequest(BaseModel):
    """知识条目创建请求。"""
    layer: str  # 五层编码
    title: str  # 标题
    content: str  # 正文
    tags: Optional[list] = None  # 标签
    store_scope: Optional[list] = None  # 门店范围


class KbUpdateRequest(BaseModel):
    """知识条目更新请求。"""
    title: Optional[str] = None  # 新标题
    content: Optional[str] = None  # 新正文
    tags: Optional[list] = None  # 新标签
    store_scope: Optional[list] = None  # 新范围
    status: Optional[str] = None  # 新状态


class RagSearchRequest(BaseModel):
    """RAG 检索请求。"""
    query: str  # 查询词
    top_k: Optional[int] = None  # 条数


class AgentQueryRequest(BaseModel):
    """智能体对话请求。"""
    session_id: Optional[str] = None  # 会话ID
    query: str  # 问题


# =====================================================================
# 第 13 节：FastAPI 应用与路由
# =====================================================================
def create_app() -> FastAPI:
    """创建应用并装配全部路由。

    入参：无。出参：FastAPI 实例。
    失败行为：配置非法时抛 RuntimeError（启动即失败）。
    """
    app = FastAPI(title="连锁巡店与运营改进智能体系统（单文件版）", version="1.0.0")  # 应用

    @app.exception_handler(HTTPException)  # HTTP 异常统一结构
    async def _http_error(request: Request, exc: HTTPException):  # 处理器
        code_map = {400: "BAD_REQUEST", 401: "UNAUTHORIZED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND"}  # 状态码映射
        return JSONResponse(status_code=exc.status_code, content=error_response(code_map.get(exc.status_code, "ERROR"), str(exc.detail)))  # 统一错误体

    @app.exception_handler(Exception)  # 兜底异常
    async def _internal_error(request: Request, exc: Exception):  # 处理器
        # 安全审查说明：对外只给通用错误，细节仅写服务端日志，防止泄露内部路径与实现。
        print(f"[ERROR] {request.method} {request.url.path}: {exc}")  # 服务端记录
        return JSONResponse(status_code=500, content=error_response("INTERNAL_ERROR", "服务内部错误"))  # 统一 500

    @app.get("/health")  # 健康检查
    def health():  # 处理函数
        return ok_response({"status": "up"})  # 统一结构

    @app.post("/auth/login")  # 登录
    def login(body: LoginRequest):  # 处理函数
        user = get_user(body.username.strip())  # 查用户
        # 安全审查说明：用户不存在与口令错误返回同一提示，避免账号枚举；
        # 失败也留痕，便于识别撞库尝试。
        if user is None or not verify_password(body.username.strip(), body.password, user.get("password_hash", "")):  # 校验
            audit_log(body.username, "-", "LOGIN_FAIL", {"reason": "bad_credentials"})  # 失败留痕
            raise HTTPException(status_code=401, detail="用户名或密码错误")  # 401
        token = create_token({"username": user["username"], "role": user["role"], "store_ids": user.get("store_ids", []), "region": user.get("region", "")})  # 签发
        audit_log(user["username"], user["role"], "LOGIN_OK", {"display_name": user.get("display_name", "")})  # 成功留痕
        return ok_response({"token": token, "role": user["role"], "display_name": user.get("display_name", ""), "store_ids": user.get("store_ids", [])})  # 返回

    @app.get("/inspections")  # 巡店列表
    def list_inspections(store_id: str = "", user: dict = Depends(get_current_user)):  # 处理函数
        scope = allowed_store_ids(user)  # 可见范围
        if store_id:  # 指定门店
            # 权限校验说明：参数必须与角色范围比对，防止伪造 store_id 越权拉取他店数据。
            if scope is not None and store_id not in scope:  # 越权
                raise HTTPException(status_code=403, detail=f"无权查看门店 {store_id}")  # 403
            records = get_inspections_scoped([store_id])  # 单店
        else:  # 全部
            records = get_inspections_scoped(scope)  # 按范围
        return ok_response({"records": records, "scope": scope if scope is not None else "ALL"})  # 返回

    @app.get("/inspections/{inspection_id}")  # 巡店详情
    def get_inspection(inspection_id: str, user: dict = Depends(get_current_user)):  # 处理函数
        scope = allowed_store_ids(user)  # 范围
        for rec in get_inspections_scoped(scope):  # 仅在可见范围查找
            if rec["inspection_id"] == inspection_id:  # 命中
                return ok_response({"record": rec})  # 返回
        # 说明：越权记录与不存在记录统一 404，不暴露"存在但不可见"的信息。
        raise HTTPException(status_code=404, detail="巡店记录不存在或不可见")  # 404

    @app.post("/kb/entries")  # 知识创建
    def kb_create(body: KbCreateRequest, user: dict = Depends(require_permission("kb.manage"))):  # 处理函数
        try:  # 校验可能失败
            entry = create_kb_entry(body.model_dump(exclude_none=True), editor=user.get("sub", "?"))  # 创建
        except ValueError as exc:  # 字段非法
            raise HTTPException(status_code=400, detail=str(exc))  # 400
        audit_log(user["sub"], user["role"], "KB_CREATE", {"fa4_id": entry["fa4_id"], "layer": entry["layer"]})  # 留痕
        return ok_response({"entry": entry})  # 返回

    @app.put("/kb/entries/{fa4_id}")  # 知识更新
    def kb_update(fa4_id: str, body: KbUpdateRequest, user: dict = Depends(require_permission("kb.manage"))):  # 处理函数
        try:  # 校验可能失败
            entry = update_kb_entry(fa4_id, body.model_dump(exclude_none=True), editor=user.get("sub", "?"))  # 更新
        except KeyError:  # 不存在
            raise HTTPException(status_code=404, detail=f"条目不存在: {fa4_id}")  # 404
        except ValueError as exc:  # 空更新
            raise HTTPException(status_code=400, detail=str(exc))  # 400
        audit_log(user["sub"], user["role"], "KB_UPDATE", {"fa4_id": fa4_id, "version": entry["version"]})  # 留痕
        return ok_response({"entry": entry})  # 返回

    @app.get("/kb/entries")  # 知识清单
    def kb_list(user: dict = Depends(get_current_user)):  # 处理函数
        scope = allowed_store_ids(user)  # 范围
        visible = [e for e in list_kb_entries() if entry_visible(e, scope)]  # 权限过滤
        audit_log(user["sub"], user["role"], "KB_LIST", {"visible": len(visible)})  # 留痕
        return ok_response({"entries": visible})  # 返回

    @app.get("/kb/entries/{fa4_id}/versions")  # 版本历史
    def kb_versions(fa4_id: str, user: dict = Depends(require_permission("kb.manage"))):  # 处理函数
        entry = _KB.get(fa4_id)  # 取条目
        if entry is None:  # 不存在
            raise HTTPException(status_code=404, detail=f"条目不存在: {fa4_id}")  # 404
        # 版本管控说明：历史只增不删，仅管理员可查，保证知识变更可追溯。
        return ok_response({"fa4_id": fa4_id, "current_version": entry["version"], "history": entry["history"]})  # 返回

    @app.post("/rag/search")  # RAG 检索
    def rag_api(body: RagSearchRequest, user: dict = Depends(require_permission("rag.search"))):  # 处理函数
        query = body.query.strip()  # 查询词
        if not query:  # 必填
            raise HTTPException(status_code=400, detail="query 不能为空")  # 400
        results = rag_search(query, allowed_store_ids(user), body.top_k)  # 带权限过滤检索
        audit_log(user["sub"], user["role"], "RAG_API_SEARCH", {"query": query, "hits": len(results)})  # 留痕
        return ok_response({"results": results})  # 返回

    @app.post("/agent/query")  # 智能体问答
    def agent_api(body: AgentQueryRequest, user: dict = Depends(require_permission("agent.chat"))):  # 处理函数
        query = body.query.strip()  # 问题
        if not query:  # 必填
            raise HTTPException(status_code=400, detail="query 不能为空")  # 400
        session_id = body.session_id or f"sess-{user.get('sub', 'anon')}-{uuid.uuid4().hex[:8]}"  # 会话ID
        agent = HermesAgent(build_registry())  # 构建智能体（工具权限随调用者）
        try:  # 主循环可能异常
            result = agent.run(session_id, user, query)  # 执行
        except Exception as exc:  # 异常
            audit_log(user["sub"], user["role"], "AGENT_ERROR", {"query": query, "error": str(exc)})  # 留痕
            raise HTTPException(status_code=500, detail=f"智能体执行失败: {exc}")  # 500
        audit_log(user["sub"], user["role"], "AGENT_QUERY", {"query": query, "session_id": session_id})  # 问答留痕
        return result  # 返回

    @app.get("/audit")  # 审计查询
    def audit_api(limit: int = 200, user: dict = Depends(require_permission("audit.view"))):  # 处理函数
        return ok_response({"logs": read_audit_logs(max(1, min(limit, 2000)))})  # 返回最近日志

    return app  # 返回应用


init_state()  # 模块导入即初始化数据与向量（不依赖 startup 事件，TestClient/uvicorn 行为一致）
app = create_app()  # 模块级应用实例


if __name__ == "__main__":  # 直接运行时启动服务
    import uvicorn  # 延迟导入，避免测试环境无 uvicorn 时导入失败
    uvicorn.run(app, host=str(cfg("server.host", "127.0.0.1")), port=int(cfg("server.port", 8301)))  # 启动
