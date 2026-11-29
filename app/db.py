"""SQLite 连接管理与建表脚本。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
PRAGMA foreign_keys = ON;

-- 道具及其剧情初始状态（录入后即为现场起账依据之一）
CREATE TABLE IF NOT EXISTS prop (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    initial_state TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 按剧情编号排列的分镜；shoot_date=拟拍日，locked_at=已定档时间
CREATE TABLE IF NOT EXISTS shot (
    id         INTEGER PRIMARY KEY,
    seq        INTEGER NOT NULL UNIQUE,
    code       TEXT NOT NULL UNIQUE,
    title      TEXT NOT NULL DEFAULT '',
    synopsis   TEXT NOT NULL DEFAULT '',
    shoot_date TEXT,
    locked_at  TEXT,
    locked_by  TEXT NOT NULL DEFAULT ''
);

-- 分镜用到的道具，以及该镜的镜尾变化（end_state）。
-- 一行即一条“镜尾状态记录”；无此行代表该镜未用到此道具。
CREATE TABLE IF NOT EXISTS shot_prop (
    shot_id   INTEGER NOT NULL REFERENCES shot(id) ON DELETE CASCADE,
    prop_id   INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    end_state TEXT NOT NULL,
    note      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (shot_id, prop_id)
);

-- 现场道具状态（现场账），随复位登记与拍次入账而变动
CREATE TABLE IF NOT EXISTS site_state (
    prop_id    INTEGER PRIMARY KEY REFERENCES prop(id) ON DELETE CASCADE,
    state      TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 拍次：一次只拍一镜；preparing=布置中, shooting=在拍, done=已拍入账
CREATE TABLE IF NOT EXISTS session (
    id          INTEGER PRIMARY KEY,
    shot_id     INTEGER NOT NULL REFERENCES shot(id),
    status      TEXT NOT NULL CHECK (status IN ('preparing', 'shooting', 'done')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_session_status ON session(status);

-- 开拍瞬间冻结的镜尾变化，拍完按此入账，与之后的剧本更正隔离
CREATE TABLE IF NOT EXISTS session_snapshot (
    session_id INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    prop_id    INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    end_state  TEXT NOT NULL,
    PRIMARY KEY (session_id, prop_id)
);

-- 逐件复位登记；同一拍次同道具仅一条，入账后不可覆盖
CREATE TABLE IF NOT EXISTS reset_report (
    id             INTEGER PRIMARY KEY,
    session_id     INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    prop_id        INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    expected_state TEXT NOT NULL,
    reported_state TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (session_id, prop_id)
);

-- 支撑“该镜之前最后一次变化”的按道具反查（LIMIT 1 即停）
CREATE INDEX IF NOT EXISTS idx_shot_prop_prop_shot
    ON shot_prop(prop_id, shot_id);

-- ---------------------------------------------------------------------------
-- 道具租赁排期
-- ---------------------------------------------------------------------------
-- 一次排期方案（按连续 7 天窗口重算时整体替换，旧方案随即不可签）
CREATE TABLE IF NOT EXISTS rental_run (
    id              INTEGER PRIMARY KEY,
    window_start    TEXT NOT NULL,
    window_end      TEXT NOT NULL,
    base_version    INTEGER NOT NULL,
    contracts_at_gen INTEGER NOT NULL DEFAULT 0,
    total_rent      INTEGER NOT NULL DEFAULT 0,
    contract_rent   INTEGER NOT NULL DEFAULT 0,
    total_cost      INTEGER NOT NULL DEFAULT 0,
    feasible        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 方案里的一段租约：start_date/end_date 首尾两日都计租、都占押金；
-- 租金 = 天数 × 日租 + 每次起租费（每段收一次）。contract_id 非空即已签单。
CREATE TABLE IF NOT EXISTS rental_plan (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER NOT NULL REFERENCES rental_run(id) ON DELETE CASCADE,
    prop_id     INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    daily_rate  INTEGER NOT NULL,
    service_fee INTEGER NOT NULL,
    deposit     INTEGER NOT NULL,
    rent_total  INTEGER NOT NULL,
    contract_id INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_rental_plan_run ON rental_plan(run_id);
CREATE INDEX IF NOT EXISTS idx_rental_plan_prop ON rental_plan(prop_id);

-- 待租道具价目（日租 / 每次起租费 / 押金），最多 8 件
CREATE TABLE IF NOT EXISTS rental_quote (
    prop_id     INTEGER PRIMARY KEY REFERENCES prop(id) ON DELETE CASCADE,
    daily_rate  INTEGER NOT NULL,
    service_fee INTEGER NOT NULL,
    deposit     INTEGER NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 方案逐日占用（租约首尾两日都占）：用于押金逐日合计
CREATE TABLE IF NOT EXISTS rental_day (
    plan_id  INTEGER NOT NULL REFERENCES rental_plan(id) ON DELETE CASCADE,
    prop_id  INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    day      TEXT NOT NULL,
    deposit  INTEGER NOT NULL,
    PRIMARY KEY (plan_id, day)
);
CREATE INDEX IF NOT EXISTS idx_rental_day_day ON rental_day(day);

-- 排期窗口内逐日押金总额上限
CREATE TABLE IF NOT EXISTS deposit_cap (
    day   TEXT PRIMARY KEY,
    cap   INTEGER NOT NULL
);

-- 排期/报价/额度/已签单/分镜清单任一变动后自增的版本号；
-- 签单时按方案记录的版本核对，不一致即拒签并要求重排。
CREATE TABLE IF NOT EXISTS rental_meta (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    version      INTEGER NOT NULL DEFAULT 0,
    window_start TEXT
);
INSERT OR IGNORE INTO rental_meta (id, version) VALUES (1, 0);

-- 已签单：一件道具的一段租期，起止日与租金押金在此固定，
-- 之后调期/改价/重排都仍按这里履行。
CREATE TABLE IF NOT EXISTS rental_contract (
    id          INTEGER PRIMARY KEY,
    prop_id     INTEGER NOT NULL REFERENCES prop(id) ON DELETE CASCADE,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    rent_total  INTEGER NOT NULL,
    deposit     INTEGER NOT NULL,
    signed_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_rental_contract_prop
    ON rental_contract(prop_id, start_date, end_date);

-- 排不齐时逐日记录：超出上限的日期、超出的额度、涉及的道具
CREATE TABLE IF NOT EXISTS rental_overlimit (
    run_id      INTEGER NOT NULL REFERENCES rental_run(id) ON DELETE CASCADE,
    day         TEXT NOT NULL,
    cap         INTEGER NOT NULL,
    required    INTEGER NOT NULL,
    prop_codes  TEXT NOT NULL,
    PRIMARY KEY (run_id, day)
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """在旧库上补齐后加的列（CREATE TABLE IF NOT EXISTS 不会改动已有表）。"""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(shot)")}
    for name, ddl in (
        ("shoot_date", "ALTER TABLE shot ADD COLUMN shoot_date TEXT"),
        ("locked_at", "ALTER TABLE shot ADD COLUMN locked_at TEXT"),
        ("locked_by", "ALTER TABLE shot ADD COLUMN locked_by TEXT NOT NULL "
                      "DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(ddl)
