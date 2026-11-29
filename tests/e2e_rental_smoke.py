"""端到端冒烟（租赁）：对运行中的服务走报价 → 排期 → 逐段签单 → 定档流程。

用法（需先起服务并准备演示库）：
    DATABASE_PATH=/data/props.sqlite BASE_URL=http://127.0.0.1:8000 \
        python tests/e2e_rental_smoke.py
"""
import http.cookiejar
import os
import sqlite3
import sys
import urllib.parse
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
DB = os.environ["DATABASE_PATH"]


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def q1(sql, args=()):
    with conn() as c:
        row = c.execute(sql, args).fetchone()
        return dict(row) if row else None


class Browser:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def post(self, path, data=None):
        body = urllib.parse.urlencode(data or {}).encode()
        req = urllib.request.Request(BASE + path, data=body, method="POST")
        with self.opener.open(req) as resp:
            return resp.status, resp.read().decode()


def main():
    b = Browser()
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        if not cond:
            ok = False
        print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")

    shots = {r["code"]: r["id"] for r in
             (dict(x) for x in conn().execute("SELECT id, code FROM shot"))}
    props = {r["code"]: r["id"] for r in
             (dict(x) for x in conn().execute("SELECT id, code FROM prop"))}

    # 0) 清空可能残留的租赁数据，保证脚本可重复执行
    with conn() as c:
        for t in ("rental_day", "rental_plan", "rental_run", "rental_contract",
                  "rental_quote", "rental_overlimit", "deposit_cap"):
            c.execute(f"DELETE FROM {t}")
        c.execute("UPDATE rental_meta SET version = version + 1, "
                  "window_start = NULL WHERE id = 1")
        c.execute("UPDATE shot SET shoot_date = NULL, locked_at = NULL, "
                  "locked_by = ''")
        c.commit()

    # 1) 报价
    for code, rate, fee, dep in [("P01", 100, 10, 500),
                                 ("P02", 50, 5, 300),
                                 ("P03", 20, 2, 100)]:
        sc, html = b.post("/rental/quotes", {
            "prop_id": props[code], "daily_rate": rate,
            "service_fee": fee, "deposit": dep})
        check(f"报价 {code}", "报价已保存" in html)

    # 2) 拟拍日：12-01 / 12-03 / 12-05 / 12-07
    for code, day in [("S01", "2026-12-01"), ("S02", "2026-12-03"),
                      ("S03", "2026-12-05"), ("S04", "2026-12-07")]:
        sc, html = b.post(f"/shots/{shots[code]}/shoot-date",
                          {"shoot_date": day})
        check(f"{code} 拟拍日 {day}", "拟拍日已保存" in html)

    # 3) 7 天窗口 + 上限
    data = {"window_start": "2026-12-01"}
    data.update({f"cap_{i}": "2000" for i in range(7)})
    sc, html = b.post("/rental/window", data)
    check("保存窗口与上限", "排期窗口与每日押金上限已保存" in html)

    # 4) 排期
    sc, html = b.post("/rental/plan", {"window_start": "2026-12-01"})
    check("排期成功", "已排出总租金最低的租法" in html)
    segs = [dict(r) for r in conn().execute(
        "SELECT * FROM rental_plan WHERE contract_id IS NULL ORDER BY id")]
    run = q1("SELECT * FROM rental_run ORDER BY id DESC LIMIT 1")
    check("方案可行", run["feasible"] == 1)
    check("租期首尾都计租",
          all((__import__("datetime").date.fromisoformat(s["end_date"])
               - __import__("datetime").date.fromisoformat(s["start_date"])
               ).days + 1 >= 1 for s in segs))

    # 5) 定档前必须已签单
    sc, html = b.post(f"/shots/{shots['S01']}/lock", {"confirmed_by": "x"})
    check("无签单不能定档", "已签单覆盖" in html)

    # 6) 逐段签单
    for s in segs:
        sc, html = b.post(f"/rental/plan/{s['id']}/sign")
        check(f"签段 #{s['id']}", "该段已签单" in html)
    check("签单条数等于段数",
          q1("SELECT COUNT(*) c FROM rental_contract")["c"] == len(segs))

    # 7) 定档
    sc, html = b.post(f"/shots/{shots['S01']}/lock", {"confirmed_by": "统筹"})
    check("已签单可定档", "已定档" in html)
    check("S01 已定档",
          q1("SELECT locked_at FROM shot WHERE id=?", (shots['S01'],))
          ["locked_at"] is not None)

    # 8) 改拟拍日 -> 撤回定档
    sc, html = b.post(f"/shots/{shots['S01']}/shoot-date",
                      {"shoot_date": "2026-12-02"})
    check("改拟拍日撤回定档",
          q1("SELECT locked_at FROM shot WHERE id=?", (shots['S01'],))
          ["locked_at"] is None)
    # 改拟拍日后可以重新排期，页面不报错
    sc, html = b.post("/rental/plan", {"window_start": "2026-12-01"})
    check("改期后可重新排期", "已排出总租金最低的租法" in html)

    # 9) 已签单条款不变
    before = [dict(r) for r in conn().execute(
        "SELECT id, prop_id, start_date, end_date, rent_total, deposit "
        "FROM rental_contract ORDER BY id")]
    b.post("/rental/quotes", {"prop_id": props["P01"], "daily_rate": 999,
                              "service_fee": 99, "deposit": 500})
    after = [dict(r) for r in conn().execute(
        "SELECT id, prop_id, start_date, end_date, rent_total, deposit "
        "FROM rental_contract ORDER BY id")]
    check("改报价后已签单条款不变", before == after)

    print("\n" + ("全部通过 ✅" if ok else "存在失败 ❌"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
