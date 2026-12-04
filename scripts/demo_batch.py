#!/usr/bin/env python3
"""批量发分演示（打已启动的服务，配合 /docs 手动复现）。

流程：健康检查 / /docs / OpenAPI -> 录题 -> 建全班 5 份判定 ->
POST /reports/batch 一次发完 -> 按单号查分数与扣分依据 -> 成绩单列表整批出现 ->
改判后用旧 ID 发批被整批退回并列出过期 ID -> 用最新 ID 重发 -> 单人发分照常。

用法：
    python3 scripts/demo_batch.py                       # 默认 http://127.0.0.1:8000
    python3 scripts/demo_batch.py http://127.0.0.1:8621
"""

import sys
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
c = httpx.Client(base_url=BASE, timeout=15)


def hr(title=""):
    print("=" * 78)
    if title:
        print(title)
        print("-" * 78)


def main():
    # 0) 服务与文档
    hr("[0] 服务与 /docs")
    h = c.get("/health")
    assert h.status_code == 200, h.text
    print(f"  GET /health -> {h.status_code} {h.json()}")
    docs = c.get("/docs")
    print(f"  GET /docs   -> {docs.status_code}（Swagger UI，可在浏览器直接试批量接口）")
    spec = c.get("/openapi.json").json()
    assert "/reports/batch" in spec["paths"], "OpenAPI 缺少 POST /reports/batch"
    assert "/judgments/batch-publish" in spec["paths"], "OpenAPI 缺少别名路由"
    print("  GET /openapi.json -> 含 POST /reports/batch 与别名 /judgments/batch-publish")

    # 1) 录题
    hr("[1] 录入演示题（4 步；refs: 2->[1], 3->[1], 4->[2,3]；规则 X 扣2、Y 扣1）")
    p = c.post(
        "/problems",
        json={
            "name": "班级批量发分演示题（引用汇合）",
            "steps": [
                {"seq": 1, "max_score": 4},
                {"seq": 2, "max_score": 3},
                {"seq": 3, "max_score": 3},
                {"seq": 4, "max_score": 5},
            ],
            "refs": {"2": [1], "3": [1], "4": [2, 3]},
            "rules": {"X": 2, "Y": 1},
        },
    )
    assert p.status_code == 201, p.text
    pid = p.json()["id"]
    print(f"  problem_id = {pid}")

    # 2) 全班 5 位考生各一份判定
    hr("[2] 为全班 5 位考生建立判定（每人一份）")
    class_entries = [
        ("S01", {"1": ["X"]}),
        ("S02", {"1": ["X"], "2": ["X"]}),
        ("S03", {"1": ["X"], "3": ["X", "Y"]}),
        ("S04", {"1": ["X"], "2": ["X"], "3": ["X"], "4": ["X"]}),
        ("S05", {"4": ["Y"]}),
    ]
    jids = []
    for examinee, entries in class_entries:
        j = c.post(
            "/judgments",
            json={"problem_id": pid, "examinee": examinee, "entries": entries, "note": "演示初判"},
        )
        assert j.status_code == 201, j.text
        jd = j.json()
        jids.append(jd["id"])
        pv = jd["preview"]
        print(
            f"  {examinee}: judgment_id={jd['id']} v{jd['version']} "
            f"试算 {pv['total_score']:g}/{pv['total_max']:g}"
        )

    # 3) 批量发分：一次请求发完全班
    hr("[3] POST /reports/batch —— 一次提交 5 个判定 ID（服务端整批 1 个 SQLite 写事务）")
    t0 = time.time()
    r = c.post("/reports/batch", json={"judgment_ids": jids})
    dt = (time.time() - t0) * 1000
    assert r.status_code == 201, r.text
    b = r.json()
    print(f"  HTTP {r.status_code}  往返耗时 {dt:.1f} ms  count={b['count']}")
    for rep in b["reports"]:
        print(
            f"    {rep['examinee']:<4} {rep['report_no']}  v{rep['judgment_version']} "
            f"{rep['total_score']:g}/{rep['total_max']:g}  judgment={rep['judgment_id']}"
        )
    print("  report_nos（与请求 ID 同序）:", b["report_nos"])

    # 4) 按单号查分数与扣分依据（以 S04 汇合场景为例）
    hr("[4] GET /reports/{report_no} —— 凭单号查该版分数与逐步扣分依据（以 S04 为例）")
    s04_no = b["reports"][3]["report_no"]
    rep = c.get(f"/reports/{s04_no}")
    assert rep.status_code == 200, rep.text
    rd = rep.json()
    print(f"  {rd['report_no']} 考生={rd['examinee']} 判定v{rd['judgment_version']} 总分={rd['total_score']:g}/{rd['total_max']:g}")
    for s in rd["steps"]:
        if s["items"]:
            detail = "；".join(
                f"{i['code']} {i['outcome']} 扣{i['points']:g}"
                + (f" 出处={i['sources']}" if i["sources"] else "")
                for i in s["items"]
            )
        else:
            detail = "无错误码"
        print(
            f"    步骤{s['seq']}: 满分{s['max_score']:g} 原始扣{s['raw_deduction']:g} "
            f"封顶后扣{s['deduction']:g} 得{s['score']:g} | {detail}"
        )

    # 5) 成绩单列表：整批新单一起出现
    hr("[5] GET /reports?problem_id=... —— 成绩单列表（本批 5 单按 id 连续一起出现）")
    lst = c.get("/reports", params={"problem_id": pid})
    assert lst.status_code == 200, lst.text
    rows = lst.json()
    for x in rows:
        print(
            f"    {x['report_no']} {x['examinee']:<4} v{x['judgment_version']} "
            f"{x['total_score']:g}/{x['total_max']:g}  {x['published_at']}"
        )
    all_nos = [x["report_no"] for x in rows]
    pos = [all_nos.index(n) for n in b["report_nos"]]
    assert pos == list(range(pos[0], pos[0] + 5)), pos
    print(f"  本批 5 单在列表中的连续下标 = {pos}")

    # 6) 新版先入库 -> 旧 ID 整批退回，列出过期 ID
    hr("[6] 改判 S03 生成 v2 后，仍用全班旧 v1 ID 发批 —— 预期 409 整批退回并列出过期 ID")
    s03_v1 = jids[2]
    rv = c.post(
        f"/judgments/{s03_v1}/revise",
        json={"entries": {"1": ["X"], "3": ["Y"]}, "note": "演示：复核补登步骤3的Y"},
    )
    assert rv.status_code == 201, rv.text
    s03_v2 = rv.json()
    print(f"  S03 改判 -> v2 judgment_id={s03_v2['id']} 试算总分={s03_v2['preview']['total_score']:g}")
    r = c.post("/reports/batch", json={"judgment_ids": jids})
    print(f"  用 5 个旧 ID 发批 -> HTTP {r.status_code}")
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    print(f"  error = {d['error']}")
    print(f"  message = {d['message']}")
    print(f"  过期 ID 列表 stale_judgment_ids = {d['stale_judgment_ids']}")
    for s in d["stale"]:
        print(
            f"    - 考生 {s['examinee']}: 提交 v{s['submitted_version']} "
            f"{s['submitted_judgment_id']} 已被 v{s['latest_version']} "
            f"{s['latest_judgment_id']} 取代"
        )
    rows_after = c.get("/reports", params={"problem_id": pid}).json()
    assert [x["report_no"] for x in rows_after] == all_nos
    print(f"  退回后列表仍为 {len(rows_after)} 单（即步骤[5]的 5 张），没有任何新单产生")

    # 7) 用最新 ID 重发整批
    hr("[7] 改用各考生最后入库的判定 ID 重新发批（S03 用 v2，其余仍为 v1）-> 201")
    latest_ids = [jids[0], jids[1], s03_v2["id"], jids[3], jids[4]]
    b2 = c.post("/reports/batch", json={"judgment_ids": latest_ids})
    assert b2.status_code == 201, b2.text
    b2d = b2.json()
    for rep in b2d["reports"]:
        print(
            f"    {rep['examinee']:<4} {rep['report_no']}  v{rep['judgment_version']} "
            f"{rep['total_score']:g}/{rep['total_max']:g}"
        )
    s03_new = next(x for x in b2d["reports"] if x["examinee"] == "S03")
    s03_old_no = b["reports"][2]["report_no"]
    new_full = c.get(f"/reports/{s03_new['report_no']}").json()
    old_full = c.get(f"/reports/{s03_old_no}").json()
    print(
        f"  S03 新单 {s03_new['report_no']}（v{new_full['judgment_version']}）总分 "
        f"{new_full['total_score']:g}；旧单 {s03_old_no}（v{old_full['judgment_version']}）"
        f"仍可查且总分 {old_full['total_score']:g}，快照互不影响"
    )

    # 8) 单人发分照常
    hr("[8] 单人发分照常：POST /judgments/{judgment_id}/publish（S01 再出一单）")
    one = c.post(f"/judgments/{jids[0]}/publish")
    assert one.status_code == 201, one.text
    od = one.json()
    print(f"  -> {od['report_no']} S01 v{od['judgment_version']} {od['total_score']:g}/{od['total_max']:g}，GET 单号可查")

    hr("演示完成")
    print(f"  服务地址：{BASE}")
    print("  浏览器打开 http://localhost:8000/docs 可按同样顺序点击 Try it out 复现；")
    print("  本脚本与 scripts/batch_selftest.py 分别覆盖演示流程与 116 项专项断言。")


if __name__ == "__main__":
    main()
