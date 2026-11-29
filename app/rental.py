"""道具租赁：报价、7 天排期、逐日押金额度、逐段签单与分镜定档。

核心规则
--------
* 待租道具在租赁页报价：日租、每次起租费、押金，最多 8 件。
* 选连续 7 天为排期窗口，逐日填押金总额上限。
* 租期首尾两日都计租、都占押金；连续租期中间的空档也照算。
* 每件道具同一日只能被租一次（租期不得重叠）。
* 总租金 = 租期天数 × 日租 + 每次起租费（每段租约收一次）。
* 已签单是固定事实：调期 / 改价 / 重排后仍按原起止日、租金、押金履行；
  重排时先把已签单逐日占用计入额度，再补齐其余拍摄日的需求。
* 排期、报价、额度、分镜清单变动都会推进版本号；拿变动前生成的方案签单
  会被拒并提示重排。签单本身不会让同一方案的其余段失效，可以逐段签完。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from .db import get_db
from .errors import ServiceError

WINDOW_DAYS = 7
MAX_RENTAL_PROPS = 8


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _conn():
    return get_db()


def _clean(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_date(value, label: str = "日期") -> date:
    text = _clean(value)
    if not text:
        raise ServiceError(f"{label}不能为空。")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ServiceError(f"{label}格式应为 YYYY-MM-DD。") from exc


def _money(value, label: str):
    """金额：非负；整数存整数，否则保留两位小数。"""
    text = _clean(value)
    if not text:
        raise ServiceError(f"{label}不能为空。")
    try:
        amount = round(float(text), 2)
    except ValueError as exc:
        raise ServiceError(f"{label}必须是数字。") from exc
    if amount < 0:
        raise ServiceError(f"{label}不能为负数。")
    return int(amount) if amount == int(amount) else amount


def money(value) -> str:
    if value is None:
        return "—"
    number = float(value)
    return str(int(number)) if number == int(number) else f"{number:.2f}"


def _days(start: date, end: date):
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)


def _window_days(start: date) -> list[date]:
    return [start + timedelta(days=i) for i in range(WINDOW_DAYS)]


def _overlap_days(start: date, end: date, window: list[date]) -> list[date]:
    return [d for d in window if start <= d <= end]


# ---------------------------------------------------------------------------
# 版本号：任何影响方案有效性的改动都会推进（签单除外，见 sign_segment）
# ---------------------------------------------------------------------------
def current_version() -> int:
    row = _conn().execute(
        "SELECT version FROM rental_meta WHERE id = 1").fetchone()
    return row["version"] if row else 0


def _bump_version(conn) -> int:
    conn.execute("UPDATE rental_meta SET version = version + 1 WHERE id = 1")
    return conn.execute(
        "SELECT version FROM rental_meta WHERE id = 1").fetchone()["version"]


# ---------------------------------------------------------------------------
# 待租道具与报价
# ---------------------------------------------------------------------------
def list_quotes() -> list:
    return _conn().execute(
        """
        SELECT q.*, p.code AS prop_code, p.name AS prop_name
          FROM rental_quote q JOIN prop p ON p.id = q.prop_id
         ORDER BY p.code
        """
    ).fetchall()


def list_rental_quote_props() -> list:
    """候选道具（全部道具）+ 是否已报价，便于页面下拉。"""
    return _conn().execute(
        """
        SELECT p.*, q.daily_rate, q.service_fee, q.deposit,
               (q.prop_id IS NOT NULL) AS quoted
          FROM prop p LEFT JOIN rental_quote q ON q.prop_id = p.id
         ORDER BY p.code
        """
    ).fetchall()


def get_quote(prop_id: int):
    return _conn().execute(
        "SELECT * FROM rental_quote WHERE prop_id = ?", (prop_id,)).fetchone()


def upsert_quote(prop_id: int, daily_rate, service_fee, deposit) -> None:
    """登记 / 修改一件待租道具的报价；最多 8 件。"""
    conn = _conn()
    prop = conn.execute("SELECT * FROM prop WHERE id = ?", (prop_id,)).fetchone()
    if prop is None:
        raise ServiceError("道具不存在。")
    rate = _money(daily_rate, "日租")
    fee = _money(service_fee, "每次起租费")
    dep = _money(deposit, "押金")
    existing = get_quote(prop_id)
    if existing is None:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM rental_quote").fetchone()["c"]
        if count >= MAX_RENTAL_PROPS:
            raise ServiceError(
                f"待租道具最多 {MAX_RENTAL_PROPS} 件，请先移除再登记。")
    conn.execute(
        """
        INSERT INTO rental_quote (prop_id, daily_rate, service_fee, deposit,
                                  updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT (prop_id) DO UPDATE
          SET daily_rate = excluded.daily_rate,
              service_fee = excluded.service_fee,
              deposit = excluded.deposit,
              updated_at = datetime('now')
        """,
        (prop_id, rate, fee, dep),
    )
    if existing is None:
        # 新增待租道具会改变分镜的待租清单：撤回相关定档
        _clear_locks_using_prop(conn, prop_id)
        _bump_version(conn)
    elif (existing["daily_rate"], existing["service_fee"],
          existing["deposit"]) != (rate, fee, dep):
        # 报价实际变化才推进版本；重复提交同样价目不应让方案失效
        _bump_version(conn)
    conn.commit()


def delete_quote(prop_id: int) -> None:
    conn = _conn()
    if get_quote(prop_id) is None:
        raise ServiceError("该道具尚未登记为待租道具。")
    conn.execute("DELETE FROM rental_quote WHERE prop_id = ?", (prop_id,))
    _clear_locks_using_prop(conn, prop_id)
    _bump_version(conn)
    conn.commit()


def _clear_locks_using_prop(conn, prop_id: int) -> None:
    conn.execute(
        """
        UPDATE shot SET locked_at = NULL, locked_by = ''
         WHERE id IN (SELECT shot_id FROM shot_prop WHERE prop_id = ?)
        """,
        (prop_id,),
    )


# ---------------------------------------------------------------------------
# 排期窗口与每日押金上限
# ---------------------------------------------------------------------------
def get_window():
    conn = _conn()
    meta = conn.execute(
        "SELECT window_start FROM rental_meta WHERE id = 1").fetchone()
    start = None
    if meta and meta["window_start"]:
        start = date.fromisoformat(meta["window_start"])
    if start is None:
        return None, {}
    caps = {}
    for d in _window_days(start):
        row = conn.execute(
            "SELECT cap FROM deposit_cap WHERE day = ?", (d.isoformat(),)
        ).fetchone()
        if row is not None:
            caps[d] = row["cap"]
    return start, caps


def set_window(start, caps) -> None:
    """设定连续 7 天窗口与逐日押金总额上限；caps 按日序共 7 个金额。"""
    start_date = _parse_date(start, "排期起始日")
    if len(caps) != WINDOW_DAYS:
        raise ServiceError(f"押金上限必须填写连续 {WINDOW_DAYS} 天。")
    days = _window_days(start_date)
    parsed = [_money(c, f"{d.isoformat()} 的押金上限")
              for c, d in zip(caps, days)]
    conn = _conn()
    conn.execute(
        "UPDATE rental_meta SET window_start = ? WHERE id = 1",
        (start_date.isoformat(),),
    )
    for d, cap in zip(days, parsed):
        conn.execute(
            """
            INSERT INTO deposit_cap (day, cap) VALUES (?, ?)
            ON CONFLICT (day) DO UPDATE SET cap = excluded.cap
            """,
            (d.isoformat(), cap),
        )
    _bump_version(conn)
    conn.commit()


# ---------------------------------------------------------------------------
# 拟拍日与定档
# ---------------------------------------------------------------------------
def get_shot(shot_id: int):
    row = _conn().execute(
        "SELECT * FROM shot WHERE id = ?", (shot_id,)).fetchone()
    if row is None:
        raise ServiceError("分镜不存在。")
    return row


def set_shoot_date(shot_id: int, shoot_date) -> None:
    """在分镜页填 / 改拟拍日；日期一变，原定档自动撤回。"""
    shot = get_shot(shot_id)
    text = _clean(shoot_date)
    new_value = _parse_date(text, "拟拍日").isoformat() if text else None
    if shot["shoot_date"] == new_value:
        return
    conn = _conn()
    conn.execute(
        "UPDATE shot SET shoot_date = ?, locked_at = NULL, locked_by = '' "
        "WHERE id = ?",
        (new_value, shot_id),
    )
    _bump_version(conn)
    conn.commit()


def on_shot_prop_added(shot_id: int, prop_id: int) -> None:
    """分镜新增一件道具：若是待租道具，清单变化，撤回该镜定档并推进版本。"""
    conn = _conn()
    quoted = conn.execute(
        "SELECT 1 FROM rental_quote WHERE prop_id = ?", (prop_id,)
    ).fetchone()
    if quoted is None:
        return
    conn.execute(
        "UPDATE shot SET locked_at = NULL, locked_by = '' WHERE id = ?",
        (shot_id,),
    )
    _bump_version(conn)
    conn.commit()


def shot_rental_props(shot_id: int) -> list:
    """该镜用到、且已登记为待租道具的道具。"""
    return _conn().execute(
        """
        SELECT p.*, q.daily_rate, q.service_fee, q.deposit
          FROM shot_prop sp
          JOIN prop p ON p.id = sp.prop_id
          JOIN rental_quote q ON q.prop_id = p.id
         WHERE sp.shot_id = ?
         ORDER BY p.code
        """,
        (shot_id,),
    ).fetchall()


def contracts_covering(prop_id: int, day) -> list:
    day_text = day.isoformat() if isinstance(day, date) else str(day)
    return _conn().execute(
        """
        SELECT * FROM rental_contract
         WHERE prop_id = ? AND start_date <= ? AND end_date >= ?
         ORDER BY start_date, id
        """,
        (prop_id, day_text, day_text),
    ).fetchall()


def missing_contracts_for_shot(shot_id: int) -> list:
    """该镜拟拍日当天需要、却还没有已签单覆盖的待租道具。"""
    shot = get_shot(shot_id)
    if not shot["shoot_date"]:
        raise ServiceError("该分镜还没有填写拟拍日，不能定档。")
    day = shot["shoot_date"]
    return [p for p in shot_rental_props(shot_id)
            if not contracts_covering(p["id"], day)]


def lock_shot(shot_id: int, confirmed_by: str = "") -> None:
    """定档：该镜当天的待租道具都有已签单覆盖才可定档。"""
    shot = get_shot(shot_id)
    if not shot["shoot_date"]:
        raise ServiceError("该分镜还没有填写拟拍日，不能定档。")
    missing = missing_contracts_for_shot(shot_id)
    if missing:
        names = "、".join(f"{p['code']} {p['name']}" for p in missing)
        raise ServiceError(
            f"还不能定档：拟拍日当天待租道具尚无已签单覆盖：{names}。")
    conn = _conn()
    conn.execute(
        "UPDATE shot SET locked_at = datetime('now'), locked_by = ? "
        "WHERE id = ?",
        (_clean(confirmed_by), shot_id),
    )
    conn.commit()


def unlock_shot(shot_id: int) -> None:
    """拍摄统筹主动撤回已定档，等待重新确认。"""
    get_shot(shot_id)
    conn = _conn()
    conn.execute(
        "UPDATE shot SET locked_at = NULL, locked_by = '' WHERE id = ?",
        (shot_id,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 排期计算
# ---------------------------------------------------------------------------
def _partitions(items):
    """枚举列表的全部分组方式（用于决定哪些拍摄日并成一段租期）。"""
    if not items:
        yield []
        return
    first, rest = items[0], items[1:]
    for part in _partitions(rest):
        yield [[first]] + part
        for i in range(len(part)):
            yield part[:i] + [[first] + part[i]] + part[i + 1:]


def _segment_options(needed_days, forbidden_days, window, rate, fee):
    """一件道具在窗口内所有合法租法：不重叠、不碰已签单的连续租期。

    返回 [(cost, tuple[(start, end)])]，已按成本升序。
    """
    days = sorted(needed_days)
    if not days:
        return [(0, tuple())]
    options = {}
    for groups in _partitions(days):
        segments = []
        valid = True
        for group in groups:
            seg_start, seg_end = min(group), max(group)
            span = list(_days(seg_start, seg_end))
            if any(d in forbidden_days for d in span):
                valid = False
                break
            if any(d not in window for d in span):
                valid = False
                break
            segments.append((seg_start, seg_end))
        if not valid:
            continue
        segments.sort()
        # 同一件道具同日只租一次：各段跨度不得重叠
        if any(segments[i][1] >= segments[i + 1][0]
               for i in range(len(segments) - 1)):
            continue
        key = tuple(segments)
        cost = sum((seg[1] - seg[0]).days + 1 for seg in segments) * rate
        cost += fee * len(segments)
        if key not in options or cost < options[key]:
            options[key] = cost
    return sorted(((c, k) for k, c in options.items()),
                  key=lambda x: (x[0], len(x[1])))


def _plan_props(conn, window):
    """每件待租道具在窗口内被哪些拍摄日需要。"""
    win_start, win_end = window[0], window[-1]
    rows = conn.execute(
        """
        SELECT s.id AS shot_id, s.shoot_date, sp.prop_id
          FROM shot s
          JOIN shot_prop sp ON sp.shot_id = s.id
          JOIN rental_quote q ON q.prop_id = sp.prop_id
         WHERE s.shoot_date IS NOT NULL
           AND s.shoot_date BETWEEN ? AND ?
        """,
        (win_start.isoformat(), win_end.isoformat()),
    ).fetchall()
    needed_by_prop = defaultdict(set)
    needs_by_day = defaultdict(set)
    for r in rows:
        d = date.fromisoformat(r["shoot_date"])
        needed_by_prop[r["prop_id"]].add(d)
        needs_by_day[d].add(r["prop_id"])
    return needed_by_prop, needs_by_day


def _contract_occupancy(conn, window):
    """已签单在窗口内的逐日押金占用与按道具的已占用日期。"""
    win_start, win_end = window[0], window[-1]
    contracts = conn.execute(
        """
        SELECT c.*, p.code AS prop_code, p.name AS prop_name
          FROM rental_contract c JOIN prop p ON p.id = c.prop_id
         WHERE c.start_date <= ? AND c.end_date >= ?
         ORDER BY c.start_date, c.id
        """,
        (win_end.isoformat(), win_start.isoformat()),
    ).fetchall()
    dep_by_day = defaultdict(int)
    days_by_prop = defaultdict(set)
    props_by_day = defaultdict(set)
    for c in contracts:
        c_start = date.fromisoformat(c["start_date"])
        c_end = date.fromisoformat(c["end_date"])
        for d in _overlap_days(c_start, c_end, window):
            dep_by_day[d] += c["deposit"]
            days_by_prop[c["prop_id"]].add(d)
            props_by_day[d].add(c["prop_id"])
    return contracts, dep_by_day, days_by_prop, props_by_day


def _search_assignment(prop_options, quotes, cap_by_day, base_dep, window,
                       fallback):
    """分支定界：逐日押金上限下选总租金最低的组合。"""
    prop_ids = list(prop_options.keys())
    n = len(prop_ids)
    if n == 0:
        return 0, {}

    suffix_min = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_min[i] = suffix_min[i + 1] + prop_options[prop_ids[i]][0][0]

    best_cost, best_choice = fallback

    def dfs(i, dep, cost, choice):
        nonlocal best_cost, best_choice
        if cost + suffix_min[i] >= best_cost:
            return
        if i == n:
            best_cost = cost
            best_choice = dict(choice)
            return
        prop_id = prop_ids[i]
        dep_amount = quotes[prop_id]["deposit"]
        for opt_cost, segments in prop_options[prop_id]:
            new_dep = list(dep)
            ok = True
            for seg in segments:
                for d in _days(seg[0], seg[1]):
                    idx = window.index(d)
                    new_dep[idx] += dep_amount
                    if new_dep[idx] > cap_by_day[d]:
                        ok = False
                        break
                if not ok:
                    break
            if not ok:
                continue
            choice[prop_id] = segments
            dfs(i + 1, new_dep, cost + opt_cost, choice)
            choice.pop(prop_id, None)

    dfs(0, list(base_dep), 0, {})
    return best_cost, best_choice


def generate_plan(start=None):
    """按 7 天窗口排出总租金最低的租法；排不齐返回逐日超限诊断。"""
    conn = _conn()
    current_start, saved_caps = get_window()
    if start is not None:
        start_date = _parse_date(start, "排期起始日")
        if current_start is not None and start_date != current_start:
            raise ServiceError("请先在排期设置中把连续 7 天窗口改为该起始日。")
    elif current_start is not None:
        start_date = current_start
    else:
        raise ServiceError("请先选择连续 7 天的排期起始日并填写每日押金上限。")
    window = _window_days(start_date)

    cap_by_day = {d: saved_caps[d] for d in window if d in saved_caps}
    missing_caps = [d for d in window if d not in cap_by_day]
    if missing_caps:
        raise ServiceError(
            "押金上限未填全："
            + "、".join(d.isoformat() for d in missing_caps)
            + "。请先填写连续 7 天的上限。")

    quotes = {r["prop_id"]: r for r in conn.execute(
        "SELECT q.*, p.code AS prop_code, p.name AS prop_name "
        "FROM rental_quote q JOIN prop p ON p.id = q.prop_id")}

    needed_by_prop, needs_by_day = _plan_props(conn, window)
    contracts, contract_dep, contract_days_by_prop, contract_props_by_day = (
        _contract_occupancy(conn, window))

    # ---- 逐日最低占用与超限诊断 -------------------------------------------
    issues = []
    for d in window:
        required = contract_dep[d]
        involved = set(contract_props_by_day[d])
        for prop_id in needs_by_day[d]:
            involved.add(prop_id)
            if d not in contract_days_by_prop[prop_id]:
                required += quotes[prop_id]["deposit"]
        if required > cap_by_day[d]:
            issues.append({
                "day": d,
                "cap": cap_by_day[d],
                "required": required,
                "prop_codes": "、".join(
                    f"{quotes[p]['prop_code']} {quotes[p]['prop_name']}"
                    for p in sorted(involved)),
            })

    # 新方案另起一行；旧方案保留，用于识别“旧方案提交”并拒签
    new_version = _bump_version(conn)

    if issues:
        cur = conn.execute(
            """
            INSERT INTO rental_run
                (window_start, window_end, base_version, total_rent,
                 contract_rent, total_cost, feasible)
            VALUES (?, ?, ?, 0, 0, 0, 0)
            """,
            (window[0].isoformat(), window[-1].isoformat(), new_version),
        )
        run_id = cur.lastrowid
        for issue in issues:
            conn.execute(
                """
                INSERT INTO rental_overlimit
                    (run_id, day, cap, required, prop_codes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, issue["day"].isoformat(), issue["cap"],
                 issue["required"], issue["prop_codes"]),
            )
        conn.commit()
        return _plan_view(run_id)

    # ---- 每件道具的候选租法 ------------------------------------------------
    prop_options = {}
    for prop_id, quote in quotes.items():
        needed = needed_by_prop.get(prop_id, set())
        uncovered = needed - contract_days_by_prop[prop_id]
        prop_options[prop_id] = _segment_options(
            uncovered, contract_days_by_prop[prop_id], set(window),
            quote["daily_rate"], quote["service_fee"])

    # 保底方案：每个需要的日子单独租一天（逐日额度必然满足）
    fallback_cost = 0
    fallback_choice = {}
    for prop_id, quote in quotes.items():
        segments = tuple(
            (d, d) for d in sorted(needed_by_prop.get(prop_id, set()))
            if d not in contract_days_by_prop[prop_id])
        fallback_choice[prop_id] = segments
        fallback_cost += sum(
            (seg[1] - seg[0]).days + 1 for seg in segments
        ) * quote["daily_rate"] + quote["service_fee"] * len(segments)

    searchable = {p: opts for p, opts in prop_options.items()
                  if opts and opts[0][0] > 0}
    total_new_rent, choice = _search_assignment(
        searchable, quotes, cap_by_day,
        [contract_dep[d] for d in window], window,
        (fallback_cost, fallback_choice))
    for prop_id in prop_options:
        choice.setdefault(prop_id, tuple())

    # ---- 写方案 ------------------------------------------------------------
    contract_rent = sum(c["rent_total"] for c in contracts)
    cur = conn.execute(
        """
        INSERT INTO rental_run
            (window_start, window_end, base_version, total_rent,
             contract_rent, total_cost, feasible)
        VALUES (?, ?, ?, ?, ?, ?, 1)
        """,
        (window[0].isoformat(), window[-1].isoformat(), new_version,
         total_new_rent, contract_rent, contract_rent + total_new_rent),
    )
    run_id = cur.lastrowid
    for prop_id, segments in choice.items():
        quote = quotes[prop_id]
        for seg_start, seg_end in segments:
            days_count = (seg_end - seg_start).days + 1
            rent_total = days_count * quote["daily_rate"] + quote["service_fee"]
            plan_cur = conn.execute(
                """
                INSERT INTO rental_plan
                    (run_id, prop_id, start_date, end_date, daily_rate,
                     service_fee, deposit, rent_total)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, prop_id, seg_start.isoformat(),
                 seg_end.isoformat(), quote["daily_rate"],
                 quote["service_fee"], quote["deposit"], rent_total),
            )
            for d in _days(seg_start, seg_end):
                conn.execute(
                    """
                    INSERT INTO rental_day (plan_id, prop_id, day, deposit)
                    VALUES (?, ?, ?, ?)
                    """,
                    (plan_cur.lastrowid, prop_id, d.isoformat(),
                     quote["deposit"]),
                )
    conn.commit()
    return _plan_view(run_id)


def _plan_view(run_id: int) -> dict:
    conn = _conn()
    run = conn.execute(
        "SELECT * FROM rental_run WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise ServiceError("排期方案不存在。")
    segments = conn.execute(
        """
        SELECT rp.*, p.code AS prop_code, p.name AS prop_name
          FROM rental_plan rp
          JOIN prop p ON p.id = rp.prop_id
         WHERE rp.run_id = ?
         ORDER BY p.code, rp.start_date
        """,
        (run_id,),
    ).fetchall()
    segments = [dict(r) for r in segments]
    for seg in segments:
        seg["days"] = (date.fromisoformat(seg["end_date"])
                       - date.fromisoformat(seg["start_date"])).days + 1
        seg["signed"] = seg["contract_id"] is not None
    contracts = conn.execute(
        """
        SELECT c.*, p.code AS prop_code, p.name AS prop_name
          FROM rental_contract c JOIN prop p ON p.id = c.prop_id
         ORDER BY c.start_date, c.id
        """
    ).fetchall()
    issues = conn.execute(
        "SELECT * FROM rental_overlimit WHERE run_id = ? ORDER BY day",
        (run_id,),
    ).fetchall()
    signed = sum(1 for seg in segments if seg["signed"])
    latest = conn.execute(
        "SELECT id FROM rental_run ORDER BY id DESC LIMIT 1").fetchone()
    is_current = (
        latest is not None and latest["id"] == run_id
        and run["base_version"] + signed == current_version())

    window = _window_days(date.fromisoformat(run["window_start"]))
    day_totals = []
    for d in window:
        plan_deposit = conn.execute(
            """
            SELECT COALESCE(SUM(rd.deposit), 0) AS total
              FROM rental_day rd
              JOIN rental_plan rp ON rp.id = rd.plan_id
             WHERE rd.day = ? AND rp.run_id = ? AND rp.contract_id IS NULL
            """,
            (d.isoformat(), run_id),
        ).fetchone()["total"]
        contract_deposit = conn.execute(
            """
            SELECT COALESCE(SUM(deposit), 0) AS total
              FROM rental_contract
             WHERE start_date <= ? AND end_date >= ?
            """,
            (d.isoformat(), d.isoformat()),
        ).fetchone()["total"]
        cap = conn.execute(
            "SELECT cap FROM deposit_cap WHERE day = ?", (d.isoformat(),)
        ).fetchone()
        day_totals.append({
            "day": d,
            "plan_deposit": plan_deposit,
            "contract_deposit": contract_deposit,
            "total_deposit": plan_deposit + contract_deposit,
            "cap": cap["cap"] if cap else None,
        })

    return {
        "run": run,
        "segments": segments,
        "contracts": contracts,
        "issues": issues,
        "day_totals": day_totals,
        "feasible": bool(run["feasible"]),
        "current": is_current,
    }


def latest_plan() -> dict | None:
    row = _conn().execute(
        "SELECT id FROM rental_run ORDER BY id DESC LIMIT 1").fetchone()
    return _plan_view(row["id"]) if row else None


# ---------------------------------------------------------------------------
# 逐段签单
# ---------------------------------------------------------------------------
def _latest_run_id(conn):
    row = conn.execute(
        "SELECT id FROM rental_run ORDER BY id DESC LIMIT 1").fetchone()
    return row["id"] if row else None


def _assert_plan_current(conn, plan) -> None:
    latest = _latest_run_id(conn)
    if latest is None or latest != plan["run_id"]:
        raise ServiceError(
            "排期已变动，这是旧方案，不能签；请重新排期后再逐段签单。")
    # 方案生成后，每次签单会同时推进版本号；因此
    # base_version + 本方案已签段数 == 当前版本 才说明只有签单在变。
    signed = conn.execute(
        "SELECT COUNT(*) AS c FROM rental_plan "
        "WHERE run_id = ? AND contract_id IS NOT NULL",
        (plan["run_id"],),
    ).fetchone()["c"]
    if plan["base_version"] + signed != current_version():
        raise ServiceError(
            "排期、报价、额度上限或相关签单已变动，旧方案不能签；"
            "请重新排期后再逐段签单。")


def sign_segment(plan_id: int) -> int:
    """道具组逐段签单：按方案上的起止日、租金、押金固定一段租约。"""
    conn = _conn()
    plan = conn.execute(
        """
        SELECT rp.*, rr.base_version
          FROM rental_plan rp JOIN rental_run rr ON rr.id = rp.run_id
         WHERE rp.id = ?
        """,
        (plan_id,),
    ).fetchone()
    if plan is None:
        raise ServiceError("该段租约不存在。")
    if plan["contract_id"]:
        raise ServiceError("该段已签单，不能重复签。")
    _assert_plan_current(conn, plan)
    # 同一件道具同日只租一次：不得与已签单重叠
    overlap = conn.execute(
        """
        SELECT * FROM rental_contract
         WHERE prop_id = ? AND start_date <= ? AND end_date >= ?
         LIMIT 1
        """,
        (plan["prop_id"], plan["end_date"], plan["start_date"]),
    ).fetchone()
    if overlap is not None:
        raise ServiceError(
            "该段与已签单租期重叠，同一件道具同日只能租一次，请重新排期。")
    cur = conn.execute(
        """
        INSERT INTO rental_contract
            (prop_id, start_date, end_date, rent_total, deposit)
        VALUES (?, ?, ?, ?, ?)
        """,
        (plan["prop_id"], plan["start_date"], plan["end_date"],
         plan["rent_total"], plan["deposit"]),
    )
    contract_id = cur.lastrowid
    conn.execute("UPDATE rental_plan SET contract_id = ? WHERE id = ?",
                 (contract_id, plan_id))
    # 签单也是方案变动：推进版本，使更早的方案与页面失效；
    # 本方案因同时多了一条已签段，仍满足 base_version + signed == version。
    _bump_version(conn)
    conn.commit()
    return contract_id


def sign_prop_segments(prop_id: int) -> int:
    """把某件道具当前最新方案里的全部未签段按起租日依次签完。"""
    conn = _conn()
    run_id = _latest_run_id(conn)
    if run_id is None:
        raise ServiceError("还没有排期方案，请先排期。")
    rows = conn.execute(
        """
        SELECT id FROM rental_plan
         WHERE run_id = ? AND prop_id = ? AND contract_id IS NULL
         ORDER BY start_date
        """,
        (run_id, prop_id),
    ).fetchall()
    if not rows:
        raise ServiceError("该道具在当前方案中已没有可签的段。")
    signed = 0
    for row in rows:
        sign_segment(row["id"])
        signed += 1
    return signed


# ---------------------------------------------------------------------------
# 页面辅助
# ---------------------------------------------------------------------------
def rental_summary() -> dict:
    conn = _conn()
    shots = conn.execute("SELECT * FROM shot ORDER BY seq, id").fetchall()
    shot_rows = []
    for s in shots:
        needs = shot_rental_props(s["id"])
        missing = []
        if s["shoot_date"]:
            missing = [p for p in needs
                       if not contracts_covering(p["id"], s["shoot_date"])]
        shot_rows.append({
            "shot": s,
            "needs": needs,
            "missing": missing,
            "ready": bool(s["shoot_date"]) and not missing,
        })
    start, caps = get_window()
    return {
        "shots": shot_rows,
        "quotes": list_quotes(),
        "quote_props": list_rental_quote_props(),
        "window_start": start,
        "caps": caps,
        "window_days": _window_days(start) if start else [],
        "plan": latest_plan(),
        "version": current_version(),
        "max_props": MAX_RENTAL_PROPS,
        "window_length": WINDOW_DAYS,
    }
