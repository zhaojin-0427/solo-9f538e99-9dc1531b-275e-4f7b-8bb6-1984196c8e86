"""道具租赁排期：报价、7 天排期、额度、签单、定档与失效规则。"""
from datetime import date, timedelta

import pytest

from conftest import prop_id_by_code, shot_id_by_code
from app import rental


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def shots(app):
    with app.app_context():
        from app.db import get_db
        return {r["code"]: r["id"] for r in
                get_db().execute("SELECT id, code FROM shot")}


@pytest.fixture()
def props(app):
    with app.app_context():
        from app.db import get_db
        return {r["code"]: r["id"] for r in
                get_db().execute("SELECT id, code FROM prop")}


def _setup(app):
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        shots = {r["code"]: r["id"] for r in conn.execute(
            "SELECT id, code FROM shot")}
        props = {r["code"]: r["id"] for r in conn.execute(
            "SELECT id, code FROM prop")}
    return shots, props


def _quote_all(app, shots, props):
    with app.app_context():
        rental.upsert_quote(props["P01"], 100, 10, 500)
        rental.upsert_quote(props["P02"], 50, 5, 300)
        rental.upsert_quote(props["P03"], 20, 2, 100)


def _dates(app, shots, mapping):
    with app.app_context():
        for code, day in mapping.items():
            rental.set_shoot_date(shots[code], day)


def _window(app, caps, start="2026-12-01"):
    with app.app_context():
        rental.set_window(start, caps)


def _plan(app, start=None):
    with app.app_context():
        return rental.generate_plan(start)


# ---------------------------------------------------------------------------
# 报价与上限
# ---------------------------------------------------------------------------
def test_quote_limited_to_eight_props(app):
    with app.app_context():
        from app.db import get_db
        conn = get_db()
        for i in range(9):
            conn.execute("INSERT INTO prop (code, name, initial_state) "
                         "VALUES (?, ?, 'x')", (f"R{i}", f"租{i}"))
            conn.execute("INSERT INTO site_state (prop_id, state) "
                         "SELECT id, 'x' FROM prop WHERE code = ?", (f"R{i}",))
        conn.commit()
        ids = [r["id"] for r in conn.execute("SELECT id FROM prop")]
        for pid in ids[:8]:
            rental.upsert_quote(pid, 10, 1, 5)
        with pytest.raises(rental.ServiceError) as exc:
            rental.upsert_quote(ids[8], 10, 1, 5)
        assert "最多 8 件" in str(exc.value)


def test_window_requires_seven_caps(app):
    with app.app_context():
        with pytest.raises(rental.ServiceError) as exc:
            rental.set_window("2026-12-01", [1, 2, 3])
        assert "7 天" in str(exc.value)


# ---------------------------------------------------------------------------
# 排期：最低总租金、首尾计租、空档照算、同日只租一次
# ---------------------------------------------------------------------------
def test_plan_merges_contiguous_days_to_save_start_fee(app, shots, props):
    """P01 在 12-01、12-02 连拍：连租一段比各租一天省一次起租费。"""
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S03": "2026-12-02"})
    _window(app, [5000] * 7)
    plan = _plan(app)
    assert plan["feasible"]
    p01 = [s for s in plan["segments"] if s["prop_code"] == "P01"]
    assert len(p01) == 1
    assert (p01[0]["start_date"], p01[0]["end_date"]) == (
        "2026-12-01", "2026-12-02")
    # 2 天 * 100 + 起租费 10
    assert p01[0]["rent_total"] == 210
    assert p01[0]["days"] == 2


def test_gap_between_rentals_counts_both_endpoints(app, shots, props):
    """P01 在 12-01 与 12-03 需要：连租要算 3 天且中间空档照算。"""
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S03": "2026-12-03"})
    _window(app, [5000] * 7)
    plan = _plan(app)
    p01 = [s for s in plan["segments"] if s["prop_code"] == "P01"]
    # 连租 3 天 * 100 + 10 = 310；分两段 2*110=220 更省，故应分两段
    assert sorted((s["start_date"], s["end_date"]) for s in p01) == [
        ("2026-12-01", "2026-12-01"), ("2026-12-03", "2026-12-03")]
    assert sum(s["days"] for s in p01) == 2
    assert sum(s["rent_total"] for s in p01) == 220


def test_span_including_gap_counts_gap_day(app, shots, props):
    """若为省起租费而连租，中间空档日也计租、也占押金。"""
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S03": "2026-12-03"})
    # 起租费很高：连租 3 天(300+500=800) 比两段(200+1000=1200)更省
    with app.app_context():
        rental.upsert_quote(props["P01"], 100, 500, 500)
        rental.set_window("2026-12-01", [99999] * 7)
        plan = rental.generate_plan()
    seg = [s for s in plan["segments"] if s["prop_code"] == "P01"]
    assert len(seg) == 1
    assert (seg[0]["start_date"], seg[0]["end_date"]) == (
        "2026-12-01", "2026-12-03")
    assert seg[0]["days"] == 3
    assert seg[0]["rent_total"] == 3 * 100 + 500
    # 空档日 12-02 也占 500 押金
    day2 = plan["day_totals"][1]
    assert day2["day"].isoformat() == "2026-12-02"
    assert day2["plan_deposit"] == 500


def test_same_prop_never_overlaps_on_a_day(app, shots, props):
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S02": "2026-12-01",
                        "S03": "2026-12-03"})
    _window(app, [5000] * 7)
    plan = _plan(app)
    for pid in {s["prop_id"] for s in plan["segments"]}:
        spans = sorted(
            (s["start_date"], s["end_date"])
            for s in plan["segments"] if s["prop_id"] == pid)
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            assert s2 > e1  # 后一段起租日必须晚于前一段结束日


def test_partition_spans_never_overlap(app, shots, props):
    """需要日为 01/02/04 时，不能租 01-04 一段又另租 02，造成同日重复。"""
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S02": "2026-12-02",
                        "S03": "2026-12-04"})
    _window(app, [99999] * 7)
    plan = _plan(app)
    for pid in {s["prop_id"] for s in plan["segments"]}:
        covered = []
        for s in plan["segments"]:
            if s["prop_id"] != pid:
                continue
            d = date.fromisoformat(s["start_date"])
            end = date.fromisoformat(s["end_date"])
            while d <= end:
                covered.append(d)
                d += timedelta(days=1)
        assert len(covered) == len(set(covered))  # 同一道具每天至多出现一次


def test_plan_picks_global_minimum_rent(app, shots, props):
    """在额度允许时，跨连续拍摄日合并成一段能降低总租金。"""
    _quote_all(app, shots, props)
    # P03 出现在 S01(12-01) 与 S02(12-03)
    _dates(app, shots, {"S01": "2026-12-01", "S02": "2026-12-02"})
    _window(app, [99999] * 7)
    plan = _plan(app)
    p03 = [s for s in plan["segments"] if s["prop_code"] == "P03"]
    # 连续两天并一段：2*20 + 2 = 42；分两段 2*22 = 44
    assert len(p03) == 1 and p03[0]["rent_total"] == 42


# ---------------------------------------------------------------------------
# 逐日押金额度
# ---------------------------------------------------------------------------
def test_daily_deposit_cap_respected_and_edge_days_counted(app, shots, props):
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01"})
    # 12-01 需要 P01(500)+P03(100)=600；上限 600 恰好
    _window(app, [600] + [99999] * 6)
    plan = _plan(app)
    assert plan["feasible"]
    day1 = plan["day_totals"][0]
    assert day1["plan_deposit"] == 600
    assert day1["cap"] == 600


def test_over_cap_reports_day_and_props(app, shots, props):
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01"})
    _window(app, [550] + [99999] * 6)
    plan = _plan(app)
    assert not plan["feasible"]
    issues = plan["issues"]
    assert len(issues) == 1
    assert issues[0]["day"] == "2026-12-01"
    assert issues[0]["cap"] == 550
    assert issues[0]["required"] == 600
    assert "P01" in issues[0]["prop_codes"]
    assert "P03" in issues[0]["prop_codes"]


# ---------------------------------------------------------------------------
# 签单与失效
# ---------------------------------------------------------------------------
def _basic_plan(app, shots, props, caps=None):
    _quote_all(app, shots, props)
    _dates(app, shots, {"S01": "2026-12-01", "S02": "2026-12-03"})
    _window(app, caps or [99999] * 7)
    return _plan(app)


def test_sign_segment_freezes_terms(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.sign_segment(seg["id"])
    with app.app_context():
        contracts = rental._conn().execute(
            "SELECT * FROM rental_contract").fetchall()
    assert len(contracts) == 1
    c = contracts[0]
    assert (c["start_date"], c["end_date"], c["rent_total"], c["deposit"]) == (
        seg["start_date"], seg["end_date"], seg["rent_total"], seg["deposit"])


def test_signing_segments_sequentially_does_not_invalidate_own_plan(
        app, shots, props):
    """同一方案可逐段签完；每签一段不会把本方案其余段变成“旧方案”。"""
    plan = _basic_plan(app, shots, props)
    assert len(plan["segments"]) >= 2
    with app.app_context():
        for seg in plan["segments"]:
            rental.sign_segment(seg["id"])
        count = rental._conn().execute(
            "SELECT COUNT(*) c FROM rental_contract").fetchone()["c"]
    assert count == len(plan["segments"])


def test_stale_plan_rejected_after_quote_change(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.upsert_quote(props["P02"], 999, 5, 300)  # 改报价
        with pytest.raises(rental.ServiceError) as exc:
            rental.sign_segment(seg["id"])
        assert "请重新排期" in str(exc.value)


def test_stale_plan_rejected_after_cap_change(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.set_window("2026-12-01", [99999, 1] + [99999] * 5)
        with pytest.raises(rental.ServiceError) as exc:
            rental.sign_segment(seg["id"])
        assert "请重新排期" in str(exc.value)


def test_stale_plan_rejected_after_shoot_date_change(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.set_shoot_date(shots["S01"], "2026-12-02")
        with pytest.raises(rental.ServiceError) as exc:
            rental.sign_segment(seg["id"])
        assert "请重新排期" in str(exc.value)


def test_stale_plan_rejected_after_new_plan(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.generate_plan()
        with pytest.raises(rental.ServiceError) as exc:
            rental.sign_segment(seg["id"])
        assert "旧方案" in str(exc.value) or "请重新排期" in str(exc.value)


def test_new_plan_is_current_and_old_is_stale(app, shots, props):
    old = _basic_plan(app, shots, props)
    with app.app_context():
        new = rental.generate_plan()
        assert new["current"]
        stale = rental._plan_view(old["run"]["id"])
        assert not stale["current"]


def test_plan_stale_after_related_signing(app, shots, props):
    """同一方案：签掉一部分后，之前生成的另一份方案（旧版本）再签被拒。"""
    plan_a = _basic_plan(app, shots, props)
    # 设定不变，再排一次得到 plan_b；plan_a 变为旧方案
    with app.app_context():
        plan_b = rental.generate_plan()
        rental.sign_segment(plan_b["segments"][0]["id"])
        with pytest.raises(rental.ServiceError) as exc:
            rental.sign_segment(plan_a["segments"][0]["id"])
        assert "请重新排期" in str(exc.value)


def test_signed_terms_survive_reprice_and_replan(app, shots, props):
    plan = _basic_plan(app, shots, props)
    seg = plan["segments"][0]
    with app.app_context():
        rental.sign_segment(seg["id"])
        before = dict(rental._conn().execute(
            "SELECT * FROM rental_contract WHERE id = 1").fetchone())
        # 改报价 + 改拟拍日 + 重新排期
        rental.upsert_quote(seg["prop_id"], 777, 7, 500)
        rental.set_shoot_date(shots["S02"], "2026-12-04")
        new_plan = rental.generate_plan()
        after = dict(rental._conn().execute(
            "SELECT * FROM rental_contract WHERE id = 1").fetchone())
    assert before == after  # 原单条款原封不动
    assert new_plan["feasible"]
    # 新方案不再为已签单覆盖的日子重复下单
    assert new_plan["run"]["contract_rent"] == before["rent_total"]


def test_replan_counts_signed_occupancy(app, shots, props):
    """已签单占用的日子不重复租；押金按原单计入额度。"""
    plan = _basic_plan(app, shots, props)
    p01_seg = next(s for s in plan["segments"] if s["prop_code"] == "P01")
    with app.app_context():
        rental.sign_segment(p01_seg["id"])
        # 收紧 12-01 上限到只够已签 P01 押金 500
        rental.set_window("2026-12-01", [500] + [99999] * 6)
        new_plan = rental.generate_plan()
    # 12-01 还要 P03(100)，仅已签 P01 就 500，超限
    assert not new_plan["feasible"]
    assert new_plan["issues"][0]["day"] == "2026-12-01"


# ---------------------------------------------------------------------------
# 定档与撤回
# ---------------------------------------------------------------------------
def _sign_all(app, plan):
    with app.app_context():
        for seg in plan["segments"]:
            rental.sign_segment(seg["id"])


def test_lock_requires_contract_coverage(app, shots, props):
    plan = _basic_plan(app, shots, props)
    with app.app_context():
        with pytest.raises(rental.ServiceError) as exc:
            rental.lock_shot(shots["S01"])
        assert "已签单覆盖" in str(exc.value)
        _sign_all(app, plan)
        rental.lock_shot(shots["S01"])
        shot = rental.get_shot(shots["S01"])
    assert shot["locked_at"]


def test_lock_requires_shoot_date(app, shots, props):
    _quote_all(app, shots, props)
    with app.app_context():
        with pytest.raises(rental.ServiceError) as exc:
            rental.lock_shot(shots["S01"])
        assert "拟拍日" in str(exc.value)


def test_shoot_date_change_withdraws_lock(app, shots, props):
    plan = _basic_plan(app, shots, props)
    _sign_all(app, plan)
    with app.app_context():
        rental.lock_shot(shots["S01"])
        assert rental.get_shot(shots["S01"])["locked_at"]
        rental.set_shoot_date(shots["S01"], "2026-12-02")
        assert rental.get_shot(shots["S01"])["locked_at"] is None


def test_shot_prop_list_change_withdraws_lock(app, shots, props):
    plan = _basic_plan(app, shots, props)
    _sign_all(app, plan)
    with app.app_context():
        rental.lock_shot(shots["S01"])
        from app import services as svc
        version = rental.current_version()
        # S01 新增一件待租道具，清单变化
        svc.upsert_shot_prop(shots["S01"], props["P02"], "摊开")
        assert rental.get_shot(shots["S01"])["locked_at"] is None
        assert rental.current_version() > version


def test_adding_non_rental_prop_keeps_lock(app, shots, props):
    """新增并非待租道具的镜尾变化不影响租赁定档。"""
    plan = _basic_plan(app, shots, props)
    _sign_all(app, plan)
    with app.app_context():
        from app.db import get_db
        from app import services as svc
        conn = get_db()
        conn.execute("INSERT INTO prop (code, name, initial_state) "
                     "VALUES ('PX', '非待租', 'x')")
        pid = conn.execute("SELECT id FROM prop WHERE code='PX'").fetchone()["id"]
        conn.execute("INSERT INTO site_state (prop_id, state) VALUES (?, 'x')",
                     (pid,))
        conn.commit()
        rental.lock_shot(shots["S01"])
        svc.upsert_shot_prop(shots["S01"], pid, "y")
        assert rental.get_shot(shots["S01"])["locked_at"] is not None


def test_removing_quote_withdraws_lock(app, shots, props):
    plan = _basic_plan(app, shots, props)
    _sign_all(app, plan)
    with app.app_context():
        rental.lock_shot(shots["S01"])
        rental.delete_quote(props["P01"])
        assert rental.get_shot(shots["S01"])["locked_at"] is None
