"""道具租赁网页流程：报价 → 窗口/上限 → 排期 → 逐段签单 → 定档。"""
from conftest import flash_texts

from app import rental


def _ids(app):
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        shots = {r["code"]: r["id"] for r in
                 conn.execute("SELECT id, code FROM shot")}
        props = {r["code"]: r["id"] for r in
                 conn.execute("SELECT id, code FROM prop")}
    return shots, props


def test_web_rental_flow_end_to_end(client, app):
    shots, props = _ids(app)
    # 报价三件
    for code, rate, fee, dep in [("P01", "100", "10", "500"),
                                 ("P02", "50", "5", "300"),
                                 ("P03", "20", "2", "100")]:
        resp = client.post("/rental/quotes", data={
            "prop_id": props[code], "daily_rate": rate,
            "service_fee": fee, "deposit": dep}, follow_redirects=True)
        assert "报价已保存" in flash_texts(resp)

    # 分镜页填拟拍日
    for code, day in [("S01", "2026-12-01"), ("S02", "2026-12-03")]:
        resp = client.post(f"/shots/{shots[code]}/shoot-date",
                           data={"shoot_date": day}, follow_redirects=True)
        assert "拟拍日已保存" in flash_texts(resp)

    # 窗口 + 7 天上限
    data = {"window_start": "2026-12-01"}
    data.update({f"cap_{i}": "99999" for i in range(7)})
    resp = client.post("/rental/window", data=data, follow_redirects=True)
    assert "排期窗口" in flash_texts(resp)

    # 排期
    resp = client.post("/rental/plan",
                       data={"window_start": "2026-12-01"},
                       follow_redirects=True)
    text = flash_texts(resp)
    assert "已排出总租金最低的租法" in text

    with app.app_context():
        plan = rental.latest_plan()
    assert plan["feasible"] and plan["segments"]
    first_seg = plan["segments"][0]
    resp = client.post(f"/rental/plan/{first_seg['id']}/sign",
                       follow_redirects=True)
    assert "该段已签单" in flash_texts(resp)

    # 剩余段逐段签完
    for seg in plan["segments"]:
        client.post(f"/rental/plan/{seg['id']}/sign", follow_redirects=True)
    with app.app_context():
        count = rental._conn().execute(
            "SELECT COUNT(*) c FROM rental_contract").fetchone()["c"]
    assert count == len(plan["segments"])

    # 定档
    resp = client.post(f"/shots/{shots['S01']}/lock",
                       data={"confirmed_by": "统筹"},
                       follow_redirects=True)
    assert "已定档" in flash_texts(resp)
    with app.app_context():
        assert rental.get_shot(shots["S01"])["locked_at"]

    # 改拟拍日 -> 撤回定档
    client.post(f"/shots/{shots['S01']}/shoot-date",
                data={"shoot_date": "2026-12-02"}, follow_redirects=True)
    with app.app_context():
        assert rental.get_shot(shots["S01"])["locked_at"] is None


def test_web_lock_blocked_without_contracts(client, app):
    shots, props = _ids(app)
    client.post("/rental/quotes", data={
        "prop_id": props["P01"], "daily_rate": "100",
        "service_fee": "10", "deposit": "500"}, follow_redirects=True)
    client.post(f"/shots/{shots['S01']}/shoot-date",
                data={"shoot_date": "2026-12-01"}, follow_redirects=True)
    resp = client.post(f"/shots/{shots['S01']}/lock", follow_redirects=True)
    assert "已签单覆盖" in flash_texts(resp)


def test_web_over_cap_shows_days_and_props(client, app):
    shots, props = _ids(app)
    client.post("/rental/quotes", data={
        "prop_id": props["P03"], "daily_rate": "20",
        "service_fee": "2", "deposit": "100"}, follow_redirects=True)
    client.post(f"/shots/{shots['S01']}/shoot-date",
                data={"shoot_date": "2026-12-01"}, follow_redirects=True)
    data = {"window_start": "2026-12-01"}
    data.update({f"cap_{i}": "50" for i in range(7)})
    client.post("/rental/window", data=data, follow_redirects=True)
    resp = client.post("/rental/plan",
                       data={"window_start": "2026-12-01"},
                       follow_redirects=True)
    text = flash_texts(resp)
    assert "排不齐" in text
    assert "2026-12-01" in text
    assert "P03" in text


def test_web_stale_plan_rejected_after_price_change(client, app):
    shots, props = _ids(app)
    client.post("/rental/quotes", data={
        "prop_id": props["P03"], "daily_rate": "20",
        "service_fee": "2", "deposit": "100"}, follow_redirects=True)
    client.post(f"/shots/{shots['S01']}/shoot-date",
                data={"shoot_date": "2026-12-01"}, follow_redirects=True)
    data = {"window_start": "2026-12-01"}
    data.update({f"cap_{i}": "99999" for i in range(7)})
    client.post("/rental/window", data=data, follow_redirects=True)
    client.post("/rental/plan", data={"window_start": "2026-12-01"},
                follow_redirects=True)
    with app.app_context():
        plan = rental.latest_plan()
        seg_id = plan["segments"][0]["id"]
    # 改价让旧方案失效
    client.post("/rental/quotes", data={
        "prop_id": props["P03"], "daily_rate": "25",
        "service_fee": "2", "deposit": "100"}, follow_redirects=True)
    resp = client.post(f"/rental/plan/{seg_id}/sign", follow_redirects=True)
    assert "请重新排期" in flash_texts(resp)
