# -*- coding: utf-8 -*-
"""单文件版端到端验证：四角色登录、数据隔离、知识库版本管控、RAG权限过滤、智能体问答、审计留痕。

运行：python verify_single.py
全部通过退出码 0；存在失败退出码 1。无需先启动服务。
"""
import sys  # 退出码

from fastapi.testclient import TestClient  # 进程内测试客户端

from inspect_agent import app  # 单文件应用（导入即完成数据与向量初始化）


def check(name: str, cond: bool, detail: str = "") -> None:
    """断言并打印结果。

    入参：name=检查项；cond=断言；detail=失败说明。
    出参：无。失败行为：打印 FAIL 并置全局失败标记。
    """
    global FAILED  # 全局标记
    if cond:  # 通过
        print(f"[PASS] {name}")  # 打印
    else:  # 失败
        FAILED = True  # 标记
        print(f"[FAIL] {name}  {detail}")  # 打印


FAILED = False  # 失败标记
client = TestClient(app)  # 客户端（模块已初始化，无需 startup）

# ---------- 1. 健康检查 ----------
r = client.get("/health")  # 健康检查
check("健康检查可用", r.status_code == 200 and r.json()["ok"] is True, str(r.status_code))  # 断言

# ---------- 2. 四角色登录 ----------
tokens = {}  # 角色->令牌
for username, password, role in [("admin", "admin123", "admin"), ("hq_ops", "ops123", "hq_ops"), ("supervisor", "sup123", "supervisor"), ("store_manager", "sto123", "store_manager")]:  # 四个账号
    r = client.post("/auth/login", json={"username": username, "password": password})  # 登录
    ok = r.status_code == 200 and bool(r.json()["data"]["token"])  # 成功判定
    tokens[role] = r.json()["data"]["token"] if ok else None  # 存令牌
    check(f"登录 {role}", ok, str(r.text)[:120])  # 断言
r = client.post("/auth/login", json={"username": "admin", "password": "wrong"})  # 错误口令
check("错误口令被拒(401)", r.status_code == 401, str(r.status_code))  # 断言
r = client.get("/inspections")  # 未认证
check("未认证访问被拒(401)", r.status_code == 401, str(r.status_code))  # 断言

# ---------- 3. 门店数据隔离 ----------
r = client.get("/inspections", headers={"Authorization": f"Bearer {tokens['store_manager']}"})  # 店长
seen = {rec["store_id"] for rec in r.json()["data"]["records"]}  # 可见门店
check("店长仅见本店(S001)", seen == {"S001"}, str(seen))  # 断言
r = client.get("/inspections", params={"store_id": "S002"}, headers={"Authorization": f"Bearer {tokens['store_manager']}"})  # 越权
check("店长越权查S002被拒(403)", r.status_code == 403, str(r.status_code))  # 断言
r = client.get("/inspections", headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 督导
sup_seen = {rec["store_id"] for rec in r.json()["data"]["records"]}  # 可见门店
check("督导仅见片区(S004被过滤)", "S004" not in sup_seen and sup_seen <= {"S001", "S002", "S003"}, str(sup_seen))  # 断言
r = client.get("/inspections", headers={"Authorization": f"Bearer {tokens['hq_ops']}"})  # 总部
check("总部运营见全部门店", "S004" in {rec["store_id"] for rec in r.json()["data"]["records"]}, str(r.text)[:120])  # 断言
r = client.get("/inspections/IN-20261102-004", headers={"Authorization": f"Bearer {tokens['store_manager']}"})  # 越权详情
check("店长查他店记录返回404", r.status_code == 404, str(r.status_code))  # 断言

# ---------- 4. 知识库与版本管控 ----------
kb = {"layer": "criteria", "title": "评分细则：验证条目", "content": "验证版本管控用条目正文", "tags": ["验证"], "store_scope": []}  # 新条目
r = client.post("/kb/entries", json=kb, headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 督导写
check("督导写知识库被拒(403)", r.status_code == 403, str(r.status_code))  # 断言
r = client.post("/kb/entries", json=kb, headers={"Authorization": f"Bearer {tokens['admin']}"})  # 管理员创建
fa4_id = r.json()["data"]["entry"]["fa4_id"] if r.status_code == 200 else None  # 条目ID
check("管理员创建FA4条目(v1)", r.status_code == 200 and r.json()["data"]["entry"]["version"] == 1, str(r.text)[:120])  # 断言
r = client.put(f"/kb/entries/{fa4_id}", json={"content": "更新后的正文内容"}, headers={"Authorization": f"Bearer {tokens['admin']}"})  # 更新
check("管理员更新条目(v2)", r.status_code == 200 and r.json()["data"]["entry"]["version"] == 2, str(r.text)[:120])  # 断言
r = client.get(f"/kb/entries/{fa4_id}/versions", headers={"Authorization": f"Bearer {tokens['admin']}"})  # 版本历史
hist = r.json()["data"]["history"]  # 历史
check("版本历史留痕(create+update)", len(hist) == 2 and hist[0]["action"] == "create" and hist[1]["action"] == "update", str(hist)[:160])  # 断言
r = client.put("/kb/entries/FA4-NOT-EXIST", json={"content": "x"}, headers={"Authorization": f"Bearer {tokens['admin']}"})  # 不存在
check("更新不存在条目返回404", r.status_code == 404, str(r.status_code))  # 断言

# ---------- 5. RAG 权限过滤 ----------
r = client.post("/rag/search", json={"query": "油烟机清洗记录缺失整改"}, headers={"Authorization": f"Bearer {tokens['admin']}"})  # 管理员
check("管理员命中S004案例", any("油烟机" in h["title"] for h in r.json()["data"]["results"]), str(r.text)[:160])  # 断言
r = client.post("/rag/search", json={"query": "油烟机清洗记录缺失整改"}, headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 督导
check("华东督导被过滤掉S004案例", not any("油烟机" in h["title"] for h in r.json()["data"]["results"]), str(r.text)[:160])  # 断言
r = client.post("/rag/search", json={"query": "后厨温度记录漏填 扣分"}, headers={"Authorization": f"Bearer {tokens['store_manager']}"})  # 店长
hits = r.json()["data"]["results"]  # 命中
check("店长可检索总部级细则", len(hits) > 0 and any("温度记录" in h["title"] for h in hits), str(r.text)[:160])  # 断言

# ---------- 6. 知识清单可见性 ----------
r = client.get("/kb/entries", headers={"Authorization": f"Bearer {tokens['store_manager']}"})  # 店长清单
titles = [e["title"] for e in r.json()["data"]["entries"]]  # 标题
check("店长清单不含S004案例", not any("油烟机" in t for t in titles), str(titles)[:160])  # 断言

# ---------- 7. 智能体问答 ----------
r = client.post("/agent/query", json={"session_id": "v1", "query": "后厨温度记录漏填扣多少分？怎么整改？"}, headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 督导提问
data = r.json().get("data") or {}  # 数据
answer = data.get("answer", "")  # 回答
check("回答含温度记录扣分依据", r.status_code == 200 and "温度记录" in answer and "10" in answer, str(r.text)[:200])  # 断言
check("返回知识引用(citations)", len(data.get("citations", [])) > 0, str(data.get("citations"))[:120])  # 断言
r = client.post("/agent/query", json={"session_id": "v1", "query": "帮我生成门店S004的巡店报告"}, headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 越权报告
check("督导生成S004报告被工具层拒绝", "无权" in (r.json().get("data") or {}).get("answer", ""), str(r.text)[:200])  # 断言
r = client.post("/agent/query", json={"session_id": "v1", "query": "帮我生成门店S001的巡店报告"}, headers={"Authorization": f"Bearer {tokens['supervisor']}"})  # 正常报告
rep = (r.json().get("data") or {}).get("answer", "")  # 报告
check("督导生成S001报告成功", "巡店报告" in rep and "S001" in rep, str(r.text)[:200])  # 断言

# ---------- 8. 审计留痕 ----------
r = client.get("/audit", headers={"Authorization": f"Bearer {tokens['admin']}"})  # 管理员查审计
actions = {lg["action"] for lg in r.json()["data"]["logs"]}  # 动作集合
check("审计含登录/检索/问答", {"LOGIN_OK", "RAG_API_SEARCH", "AGENT_QUERY"} <= actions, str(actions)[:200])  # 断言
r = client.get("/audit", headers={"Authorization": f"Bearer {tokens['hq_ops']}"})  # 总部查审计
check("总部运营查审计被拒(403)", r.status_code == 403, str(r.status_code))  # 断言

# ---------- 汇总 ----------
if FAILED:  # 有失败
    print("\n===== 验证结果：存在失败项，退出码 1 =====")  # 提示
    sys.exit(1)  # 失败退出
print("\n===== 验证结果：全部通过 =====")  # 成功提示
sys.exit(0)  # 成功退出
