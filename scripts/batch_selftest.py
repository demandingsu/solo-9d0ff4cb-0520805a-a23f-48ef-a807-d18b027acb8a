#!/usr/bin/env python3
"""批量发分专项自测。

覆盖（对应交付要求）：
1. 批量成功：同题 N 位考生一批出单；写事务次数对比（逐人 N 次 COMMIT vs 批量 1 次）；
   新单号按请求顺序返回、凭单号可查该版分数与扣分依据；整批新单在列表中连续一起出现；
   别名路由 /judgments/batch-publish 可用；单人发分不受影响。
2. 并发改判 / 新版先入库：用旧 ID 发批 -> 409 整批退回并列出全部过期 ID（含最新
   版本/最新判定 ID）；多轮"批量 vs 同时改判"真实线程竞态，校验两种交错下的不变量
   （201 则批核对先于改判、按提交 v1 出单且恰好 N+旧单；409 则零新单且只列被改
   考生）；竞态期间旧单号始终 200 且分数不变。
3. 批内数据有误：跨题 / 同考生多份 / ID 重复 / ID 不存在 / 空列表 -> 422/404，零新单。
4. 批内写入失败（仅进程内模式）：代理连接在第 2 条报告 INSERT 时注入
   sqlite3.OperationalError，断言 500、ROLLBACK、该题零报告，且回滚后单人/批量发分恢复。

用法：
    python3 scripts/batch_selftest.py                      # 进程内 TestClient + 临时库（含计数/故障注入）
    python3 scripts/batch_selftest.py http://127.0.0.1:8621  # 打已启动的服务（黑盒 + 线程竞态）
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else None
MODE = "url" if BASE_URL is not None else "proc"

if MODE == "proc":
    # 进程内模式：先指定临时库再加载 app
    os.environ["DB_PATH"] = str(
        Path(tempfile.mkdtemp(prefix="batch-selftest-")) / "batch.db"
    )
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
    import sqlite3

    from fastapi.testclient import TestClient

    import db as dbmod
    from main import app

    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()

    # 通过 SQLite trace 回调统计真实事务边界（隐式 BEGIN / 显式 COMMIT / ROLLBACK）
    tx = {"begin": 0, "commit": 0, "rollback": 0}

    def _trace(sql):
        s = sql.lstrip().upper()
        if s.startswith("BEGIN"):
            tx["begin"] += 1
        elif s.startswith("COMMIT"):
            tx["commit"] += 1
        elif s.startswith("ROLLBACK"):
            tx["rollback"] += 1

    dbmod.get_conn().set_trace_callback(_trace)
else:
    import httpx

    client = httpx.Client(base_url=BASE_URL, timeout=15)
    dbmod = None

PASS = 0


def check(name, cond, extra=""):
    global PASS
    assert cond, f"FAILED: {name} {extra}"
    PASS += 1
    print(f"  PASS {name}")


def post(path, body=None, expect=201):
    r = client.post(path, json=body) if body is not None else client.post(path)
    assert r.status_code == expect, f"POST {path} -> {r.status_code}: {r.text}"
    return r.json()


def raw_post(path, body=None):
    return client.post(path, json=body) if body is not None else client.post(path)


def get(path, expect=200):
    r = client.get(path)
    assert r.status_code == expect, f"GET {path} -> {r.status_code}: {r.text}"
    return r.json()


PROBLEM = {
    "name": "批量自测题",
    "steps": [
        {"seq": 1, "max_score": 4},
        {"seq": 2, "max_score": 3},
        {"seq": 3, "max_score": 3},
        {"seq": 4, "max_score": 5},
    ],
    "refs": {"2": [1], "3": [1], "4": [2, 3]},
    "rules": {"X": 2, "Y": 1},
}


def create_problem(name):
    return post("/problems", {**PROBLEM, "name": name}, expect=201)


def make_judgment(pid, examinee, entries=None):
    return post(
        "/judgments",
        {"problem_id": pid, "examinee": examinee, "entries": entries or {"1": ["X"]}},
        expect=201,
    )


def step(result, seq):
    return next(s for s in result["steps"] if s["seq"] == seq)


def item(result, seq, code):
    return next(i for i in step(result, seq)["items"] if i["code"] == code)


def thread_client():
    """竞态线程用的客户端：进程内共享 TestClient（已验证多线程可用）；URL 模式每线程一个。"""
    if MODE == "proc":
        return client, False
    return httpx.Client(base_url=BASE_URL, timeout=15), True


# ============ 【1】批量成功 + 写事务计数 + 查单依据 + 列表连续 ============
print("【1】批量成功：4 人一批、写事务对比、单号可查、列表整批相邻、别名可用")
p1 = create_problem("批量-事务题")
pid1 = p1["id"]
single_js = [make_judgment(pid1, f"TX-S{i:02d}") for i in range(1, 5)]
batch_js = [make_judgment(pid1, f"TX-B{i:02d}") for i in range(1, 5)]

c0 = tx["commit"] if MODE == "proc" else 0
single_nos = []
for j in single_js:
    r = post(f"/judgments/{j['id']}/publish", expect=201)
    check(f"单人发分 {j['examinee']} 总分 13、v1", r["total_score"] == 13 and r["judgment_version"] == 1)
    single_nos.append(r["report_no"])
single_commits = (tx["commit"] - c0) if MODE == "proc" else None
if MODE == "proc":
    check("逐人发分 4 次 -> 4 个 SQLite 写事务(COMMIT)", single_commits == 4, f"实测 {single_commits}")
    check("逐人单号 RPT-000001..000004", single_nos == [f"RPT-{i:06d}" for i in range(1, 5)], str(single_nos))

c0 = tx["commit"] if MODE == "proc" else 0
rb = post("/reports/batch", {"judgment_ids": [j["id"] for j in batch_js]}, expect=201)
batch_commits = (tx["commit"] - c0) if MODE == "proc" else None
if MODE == "proc":
    check("批量 4 人 -> 仅 1 个 SQLite 写事务(COMMIT)", batch_commits == 1, f"实测 {batch_commits}")
    check(
        "批量单号紧接 RPT-000005..000008 且与请求同序",
        rb["report_nos"] == [f"RPT-{i:06d}" for i in range(5, 9)],
        str(rb["report_nos"]),
    )
    print(f"    写事务实测：逐人 4 单 = {single_commits} 次 COMMIT；批量 4 单 = {batch_commits} 次 COMMIT")

check("批量响应 count=4 且 report_nos 长度 4", rb["count"] == 4 and len(rb["report_nos"]) == 4)
check(
    "响应中考生顺序与请求判定顺序一一对应",
    [r["examinee"] for r in rb["reports"]] == [j["examinee"] for j in batch_js],
)
check(
    "批量摘要分数均为 13/15",
    all(r["total_score"] == 13 and r["total_max"] == 15 for r in rb["reports"]),
    str(rb["reports"]),
)
check(
    "批量摘要 judgment_id 与提交 ID 一一对应",
    [r["judgment_id"] for r in rb["reports"]] == [j["id"] for j in batch_js],
)

for j, no in zip(batch_js, rb["report_nos"]):
    full = get(f"/reports/{no}")
    trial = post(f"/judgments/{j['id']}/trial", expect=200)
    check(
        f"查单 {no}({j['examinee']}) 为该版分数 13 且快照含 entries/rules",
        full["report_no"] == no
        and full["total_score"] == 13
        and full["entries"] == {"1": ["X"]}
        and full["rules"] == {"X": 2, "Y": 1},
    )
    check(f"查单 {no} 逐步结果与该版试算一致", full["steps"] == trial["steps"] and full["total_score"] == trial["total_score"])
    check(
        f"查单 {no} 扣分依据完整（步骤1 X 本步扣 2）",
        item(full, 1, "X")["outcome"] == "deducted" and item(full, 1, "X")["points"] == 2,
    )

lst = get(f"/reports?problem_id={pid1}")
nos_in_list = [r["report_no"] for r in lst]
check("列表包含单人 4 单 + 批量 4 单", all(no in nos_in_list for no in single_nos + rb["report_nos"]))
bp = [nos_in_list.index(no) for no in rb["report_nos"]]
check(
    "整批 4 个新单在成绩单列表中连续一起出现",
    bp == list(range(bp[0], bp[0] + 4)),
    str(bp),
)

jal = make_judgment(pid1, "TX-ALIAS")
ra = post("/judgments/batch-publish", {"judgment_ids": [jal["id"]]}, expect=201)
check("别名路由 POST /judgments/batch-publish 同样出单", ra["count"] == 1 and ra["report_nos"] == [ra["reports"][0]["report_no"]])
get(f"/reports/{ra['report_nos'][0]}", expect=200)

# ============ 【2】过期整批退回 + 列出过期 ID；换新后成功 ============
print("【2】新版先入库 -> 整批 409 并列出过期 ID；改用最新 ID 后成批成功")
p2 = create_problem("批量-过期题")
pid2 = p2["id"]
h1 = make_judgment(pid2, "H1")
h2v1 = make_judgment(pid2, "H2")
h3 = make_judgment(pid2, "H3")
h2v2 = post(
    f"/judgments/{h2v1['id']}/revise",
    {"entries": {"1": ["X"], "3": ["Y"]}, "note": "复核补登步骤3 Y"},
    expect=201,
)
check("H2 改判生成 v2", h2v2["version"] == 2)

r = raw_post("/reports/batch", {"judgment_ids": [h1["id"], h2v1["id"], h3["id"]]})
check("含过期 ID 的批次 -> 409", r.status_code == 409, r.text)
d = r.json()["detail"]
check("409 错误码为 stale_judgments", d["error"] == "stale_judgments", str(d))
check("stale_judgment_ids 恰为 H2 的旧 ID", d["stale_judgment_ids"] == [h2v1["id"]], str(d.get("stale_judgment_ids")))
st = d["stale"][0]
check(
    "过期明细列出考生/提交版本/最新版本/最新判定 ID",
    st["examinee"] == "H2"
    and st["submitted_version"] == 1
    and st["latest_version"] == 2
    and st["submitted_judgment_id"] == h2v1["id"]
    and st["latest_judgment_id"] == h2v2["id"],
    str(st),
)
lst2 = get(f"/reports?problem_id={pid2}")
check("整批退回后该题列表为空（一张新单都不出）", lst2 == [], str([x["report_no"] for x in lst2]))
if MODE == "proc":
    check("DB 直查 P2 报告数 = 0", dbmod.count_reports(pid2) == 0)

ok2 = post("/reports/batch", {"judgment_ids": [h1["id"], h2v2["id"], h3["id"]]}, expect=201)
check("全部改用最新 ID 后批次成功 count=3", ok2["count"] == 3)
h2row = next(x for x in ok2["reports"] if x["examinee"] == "H2")
check("H2 新单按 v2 出单（version=2，总分 12）", h2row["judgment_version"] == 2 and h2row["total_score"] == 12, str(h2row))
h2full = get(f"/reports/{h2row['report_no']}")
check("H2 新单依据含步骤3 Y 本步扣 1", item(h2full, 3, "Y")["outcome"] == "deducted" and step(h2full, 3)["deduction"] == 1)
for rr in ok2["reports"]:
    if rr["examinee"] in ("H1", "H3"):
        check(f"{rr['examinee']} 仍按各自 v1 出单、分数 13", rr["total_score"] == 13 and rr["judgment_version"] == 1)

k1 = make_judgment(pid2, "K1")
k2 = make_judgment(pid2, "K2")
k3 = make_judgment(pid2, "K3")
k1v2 = post(f"/judgments/{k1['id']}/revise", {"entries": {"1": ["X"], "2": ["X"]}}, expect=201)
k3v2 = post(f"/judgments/{k3['id']}/revise", {"entries": {"1": ["X"], "4": ["X"]}}, expect=201)
r = raw_post("/reports/batch", {"judgment_ids": [k1["id"], k2["id"], k3["id"]]})
check(
    "两个过期 -> 409 且按请求顺序列出两个过期 ID",
    r.status_code == 409 and r.json()["detail"]["stale_judgment_ids"] == [k1["id"], k3["id"]],
    r.text,
)
check("退回后 P2 仍是此前成功的 3 单", len(get(f"/reports?problem_id={pid2}")) == 3)
ok2b = post("/reports/batch", {"judgment_ids": [k1v2["id"], k2["id"], k3v2["id"]]}, expect=201)
check("两个过期都换成最新版后批次成功", ok2b["count"] == 3)
check(
    "P2 列表共 6 单，两批各自按提交顺序连续",
    [x["report_no"] for x in get(f"/reports?problem_id={pid2}")] == ok2["report_nos"] + ok2b["report_nos"],
)

# ============ 【3】批内数据有误：全部拒绝且零写入 ============
print("【3】批内数据有误：跨题/同考生多份/重复 ID/缺失/空批 -> 422/404，零新单")
p3 = create_problem("批量-校验题")
pid3 = p3["id"]
m1 = make_judgment(pid3, "M1")

r = raw_post("/reports/batch", {"judgment_ids": [h1["id"], m1["id"]]})
check("跨题混批 -> 422 mixed_problems", r.status_code == 422 and r.json()["detail"]["error"] == "mixed_problems", r.text)
check("跨题失败后 P3 无单", get(f"/reports?problem_id={pid3}") == [])

r = raw_post("/reports/batch", {"judgment_ids": [h2v1["id"], h2v2["id"]]})
check("同一考生两份判定 -> 422 duplicate_examinee", r.status_code == 422 and r.json()["detail"]["error"] == "duplicate_examinee", r.text)

r = raw_post("/reports/batch", {"judgment_ids": [h1["id"], h1["id"]]})
check("批次内 ID 重复 -> 422 duplicate_judgment_ids", r.status_code == 422 and r.json()["detail"]["error"] == "duplicate_judgment_ids", r.text)

r = raw_post("/reports/batch", {"judgment_ids": ["jid-missing-0001", h1["id"]]})
check(
    "未知判定 ID -> 404 且列出缺失 ID",
    r.status_code == 404 and r.json()["detail"]["missing_judgment_ids"] == ["jid-missing-0001"],
    r.text,
)

r = raw_post("/reports/batch", {"judgment_ids": []})
check("空列表 -> 422（min_length）", r.status_code == 422, r.text)
r = raw_post("/reports/batch", {})
check("缺少 judgment_ids 字段 -> 422", r.status_code == 422, r.text)
check(
    "所有校验失败均未写单（P2 仍 6 单、P3 仍 0 单）",
    len(get(f"/reports?problem_id={pid2}")) == 6 and get(f"/reports?problem_id={pid3}") == [],
)

# ============ 【4】批内写入失败 -> 整批回滚（仅进程内可注入） ============
if MODE == "proc":
    print("【4】批内写入失败：注入第 2 条报告 INSERT 故障，断言回滚且服务恢复")
    p4 = create_problem("批量-故障题")
    pid4 = p4["id"]
    f1 = make_judgment(pid4, "F1")
    f2 = make_judgment(pid4, "F2")
    f3 = make_judgment(pid4, "F3")

    real_conn = dbmod.get_conn()

    class FaultyConn:
        """连接代理：第 2 条 reports INSERT 抛 OperationalError，其余委托真实连接。"""

        def __init__(self, real):
            self._real = real
            self.report_insert_hits = 0

        def execute(self, sql, params=()):
            if sql.lstrip().upper().startswith("INSERT INTO REPORTS"):
                self.report_insert_hits += 1
                if self.report_insert_hits == 2:
                    raise sqlite3.OperationalError("injected failure: disk I/O error")
            return self._real.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

    faulty = FaultyConn(real_conn)
    dbmod._conn = faulty
    rb_before = tx["rollback"]
    r = raw_post("/reports/batch", {"judgment_ids": [f1["id"], f2["id"], f3["id"]]})
    dbmod._conn = real_conn  # 请求已同步结束，恢复真实连接
    check("写入失败 -> 500 batch_write_failed", r.status_code == 500 and r.json()["detail"]["error"] == "batch_write_failed", r.text)
    check("失败事务执行了 ROLLBACK", tx["rollback"] - rb_before >= 1, f"rollback count={tx['rollback']}")
    check("回滚后 P4 列表为空", get(f"/reports?problem_id={pid4}") == [])
    check("DB 直查 P4 报告数 = 0（第一张单都没留下）", dbmod.count_reports(pid4) == 0)

    s1 = post(f"/judgments/{f1['id']}/publish", expect=201)
    check("回滚后单人发分照常（F1=13）", s1["total_score"] == 13)
    rb4 = post("/reports/batch", {"judgment_ids": [f2["id"], f3["id"]]}, expect=201)
    check("故障解除后批量发分恢复（F2/F3 共 2 单）", rb4["count"] == 2)
    lst4 = get(f"/reports?problem_id={pid4}")
    check(
        "P4 最终恰 3 单且考生顺序为 F1/F2/F3，无残留/重复",
        [x["examinee"] for x in lst4] == ["F1", "F2", "F3"],
        str([(x["examinee"], x["report_no"]) for x in lst4]),
    )
    check("P4 单号唯一", len({x["report_no"] for x in lst4}) == 3)

# ============ 【5】并发改判：真实线程竞态 + 旧单照查 ============
# 奇数轮 bias="batch"（批量先发、改判延后）稳定覆盖"批量先持锁 -> 201"；
# 偶数轮 bias="revise"（改判先发、批量延后）稳定覆盖"改判先入库 -> 409"。
# 两个请求仍是真实并发线程（同一栅栏释放，输家 sleep 制造确定先后），
# reader 线程在竞态期间反复查旧单。
print("【5】并发改判：批量与同时改判 8 轮真实线程竞态（两种锁顺序各 4 轮），竞态期间旧单照查")
N_ROUNDS = 8
HEAD_START_SEC = 0.1
tally = {"201": 0, "409": 0}
for rd in range(1, N_ROUNDS + 1):
    bias = "batch" if rd % 2 == 1 else "revise"
    p = create_problem(f"批量-并发题{rd}")
    pid = p["id"]
    old = make_judgment(pid, f"OLD{rd}")
    old_rep = post(f"/judgments/{old['id']}/publish", expect=201)
    old_no, old_score = old_rep["report_no"], old_rep["total_score"]

    es = [make_judgment(pid, f"C{rd}-{i}") for i in range(1, 5)]
    e1_v1 = es[0]["id"]
    batch_ids = [e["id"] for e in es]

    outcome = {"batch": None, "revise": None, "reader_bad": [], "reader_scores": set()}
    stop = threading.Event()
    barrier = threading.Barrier(2)

    def reader():
        c, close = thread_client()
        try:
            while not stop.is_set():
                try:
                    rr = c.get(f"/reports/{old_no}")
                    if rr.status_code != 200:
                        outcome["reader_bad"].append(rr.status_code)
                    else:
                        outcome["reader_scores"].add(rr.json()["total_score"])
                except Exception as exc:  # 线程内异常记录，不吞
                    outcome["reader_bad"].append(repr(exc))
                time.sleep(0.001)
        finally:
            if close:
                c.close()

    def batch_worker():
        c, close = thread_client()
        try:
            barrier.wait(timeout=10)
            if bias == "revise":
                time.sleep(HEAD_START_SEC)  # 让改判先入库
            rr = c.post("/reports/batch", json={"judgment_ids": batch_ids})
            outcome["batch"] = (rr.status_code, rr.json() if rr.content else None)
        except Exception as exc:
            outcome["batch"] = ("EXC", repr(exc))
        finally:
            if close:
                c.close()

    def revise_worker():
        c, close = thread_client()
        try:
            barrier.wait(timeout=10)
            if bias == "batch":
                time.sleep(HEAD_START_SEC)  # 让批量先完成核对+写入
            rr = c.post(
                f"/judgments/{e1_v1}/revise",
                json={"entries": {"1": ["X"], "3": ["Y"]}, "note": f"race-{rd}"},
            )
            outcome["revise"] = (rr.status_code, rr.json() if rr.content else None)
        except Exception as exc:
            outcome["revise"] = ("EXC", repr(exc))
        finally:
            if close:
                c.close()

    rt = threading.Thread(target=reader, daemon=True)
    bt = threading.Thread(target=batch_worker)
    rv = threading.Thread(target=revise_worker)
    rt.start()
    bt.start()
    rv.start()
    bt.join(15)
    rv.join(15)
    stop.set()
    rt.join(5)

    check(f"R{rd}[{bias}] 并发改判请求成功（201，v2）", outcome["revise"][0] == 201 and outcome["revise"][1]["version"] == 2, str(outcome["revise"])[:300])
    check(
        f"R{rd}[{bias}] 发分期间旧单 {old_no} 始终 200 且分数保持 {old_score}",
        not outcome["reader_bad"] and outcome["reader_scores"] == {old_score},
        f"bad={outcome['reader_bad'][:3]} scores={outcome['reader_scores']}",
    )

    bs, bj = outcome["batch"]
    check(f"R{rd}[{bias}] 批量结果为 201 或 409（无异常/无 500）", bs in (201, 409), str(outcome["batch"])[:300])
    lst = get(f"/reports?problem_id={pid}")

    if bs == 201:
        tally["201"] += 1
        check(f"R{rd}[{bias}] 批量成功 count=4", bj["count"] == 4)
        by_ex = {r["examinee"]: r for r in bj["reports"]}
        check(
            f"R{rd}[{bias}] 成功交错：E1 按提交的 v1 出单（批内核对+写入原子先于改判）",
            by_ex[f"C{rd}-1"]["judgment_id"] == e1_v1,
            str(by_ex.get(f"C{rd}-1")),
        )
        check(
            f"R{rd}[{bias}] 列表恰为旧单 + 本批 4 单（一起出现、无多余）",
            [x["report_no"] for x in lst] == [old_no] + bj["report_nos"],
            str([x["report_no"] for x in lst]),
        )
        for no in bj["report_nos"]:
            get(f"/reports/{no}", expect=200)
        if MODE == "proc":
            check(f"R{rd}[{bias}] DB 直查报告数 = 5", dbmod.count_reports(pid) == 5)
    else:
        tally["409"] += 1
        d = bj["detail"]
        check(
            f"R{rd}[{bias}] 退回交错：409 stale_judgments 且只列被改的 E1 旧 ID",
            d["error"] == "stale_judgments" and d["stale_judgment_ids"] == [e1_v1],
            str(d)[:400],
        )
        check(
            f"R{rd}[{bias}] 过期明细指向并发写入的 v2",
            d["stale"][0]["latest_version"] == 2
            and d["stale"][0]["latest_judgment_id"] == outcome["revise"][1]["id"],
        )
        check(
            f"R{rd}[{bias}] 退回后列表只有旧单（无半成品/无部分批）",
            [x["report_no"] for x in lst] == [old_no],
            str([x["report_no"] for x in lst]),
        )
        if MODE == "proc":
            check(f"R{rd}[{bias}] DB 直查报告数 = 1", dbmod.count_reports(pid) == 1)

check("两种锁顺序交错都被真实线程竞态覆盖（201/409 各至少 2 轮）", tally["201"] >= 2 and tally["409"] >= 2, str(tally))
print(f"\n并发竞态分布：批量先持锁完成 -> 201 共 {tally['201']} 轮；改判先入库 -> 409 整批退回共 {tally['409']} 轮")
if MODE == "proc":
    print(f"事务边界 trace 统计：BEGIN={tx['begin']} COMMIT={tx['commit']} ROLLBACK={tx['rollback']}")

print(f"\n批量自测全部通过：{PASS} 项断言（模式：{MODE}）")
