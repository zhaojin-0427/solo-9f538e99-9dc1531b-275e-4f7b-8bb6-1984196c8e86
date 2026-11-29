# 道具复位台（Prop Reset Board）

剧组跳着拍时，下一镜常要把道具摆回剧情里的样子。本系统用 Flask + SQLite 管理
**剧本分镜**、**道具初始/镜尾状态**和**现场道具账**，自动推算每一镜每件道具的
“应有状态”，只列现场不符的道具，布置员逐件登记复位；全部就位才能开拍，一次只拍一镜。

## 一、业务规则与实现位置

| 需求 | 实现方式 |
| --- | --- |
| 录入道具初始状态 | `prop` 表；录入即在 `site_state` 按初始状态起账（`services.create_prop`） |
| 按剧情编号的分镜、各镜道具及镜尾变化 | `shot` / `shot_prop` 表（`shot_prop` 一行即一条镜尾状态记录） |
| 现场从初始状态起账 | 建道具时写 `site_state` |
| 选一镜，按“该镜之前最后一次变化”取应有状态，无变化用初始状态 | 关联子查询 `... WHERE sp2.prop_id=p.id AND sp2.shot_id<本镜 ORDER BY sp2.shot_id DESC LIMIT 1`，外层 `COALESCE(..., initial_state)`，见 `services.EXPECTED_SELECT` |
| 网页只列现场不符的道具 | `services.mismatched_props` / 拍次页只对不符项渲染登记表单 |
| 逐件登记复位实况 | `services.register_reset`，写 `reset_report` 并更新 `site_state` |
| 都就位才可开拍 | `services.start_session` 校验全部 `site_state == expected_state`，否则拒绝 |
| 一次只拍一镜 | 全局至多一个 `preparing/shooting` 拍次（`open_session` 拦截） |
| 在拍时暂停复位 | 仅 `preparing` 状态接受复位登记，`shooting/done` 一律拒绝 |
| 拍完按开拍时记下的镜尾变化更新现场 | 开拍瞬间把当时的 `shot_prop` 冻结进 `session_snapshot`，拍完 `finish_session` 只按快照更新 |
| 剧本更正不改现场状态 | 道具/镜尾更正只写 `prop` / `shot_prop`，不触碰 `site_state` |
| 同一拍次报完入账后再报不能覆盖后来的复位 | `reset_report UNIQUE(session_id, prop_id)` + 登记前查重；`done/shooting` 拍次拒绝一切写入 |
| 查一镜时每件道具至多读取一条较早镜尾记录 | 子查询 `LIMIT 1`，并由 `idx_shot_prop_prop_shot(prop_id, shot_id)` 支撑，命中即停 |
| 更正镜尾只访问与改动道具有关的分镜 | `services.shots_touching_prop(prop_id)`，SQL 带 `WHERE sp.prop_id=?`，只返回相关镜 |

## 一（续）、道具租赁排期（`app/rental.py` · `/rental`）

| 需求 | 实现方式 |
| --- | --- |
| 分镜页填拟拍日 | 分镜页 / 租赁页的“拟拍日”表单 → `shot.shoot_date`（`rental.set_shoot_date`） |
| 租赁页登记最多 8 件待租道具的日租、每次起租费、押金 | `rental_quote` 表；`upsert_quote` 超过 8 件拒绝 |
| 选连续 7 天并填每日押金总额上限 | `rental_meta.window_start` + `deposit_cap` 逐日一行（`set_window`） |
| 按分镜用物排出总租金最低的租法 | `generate_plan`：每件道具枚举把哪些拍摄日并成一段租期，分支定界在逐日押金上限下取总租金最小 |
| 租期首尾两日都计租并占押金，空档也照算 | 天数 = `end-start+1`；写 `rental_day` 时逐日铺满整段（含中间空档） |
| 同一件道具同日只租一次 | 计算时按道具排除已占用日；签单前再查已签单是否重叠 |
| 列出租期、租金和每天占用的押金 | 方案表 `rental_plan` + 逐日 `rental_day`，页面“排期结果 / 逐日押金占用” |
| 道具组逐段签单 | `sign_segment(plan_id)`：一段签成一单 `rental_contract`；`sign_prop_segments` 可整件依次签 |
| 排期/报价/额度/相关已签单变动后，旧方案拒签并提示重排 | `rental_meta.version` 随每次变动自增；方案记 `base_version`，签单校验 `base_version + 已签段数 == 当前版本` |
| 调期或改报价后，已签单仍按原起止日、租金、押金履行 | 签单时把条款复制进 `rental_contract`；之后任何计算只读合同、不回写 |
| 重排时计入原单占用，补齐其余拍摄日 | `_contract_occupancy` 把已签单逐日押金与占用日先计入，再只对未覆盖日排新租 |
| 排不齐就标出超限日期和涉及道具 | 逐日“最低必需押金 > 上限”即记入 `rental_overlimit`，页面列出日期/上限/超出/道具 |
| 当天待租道具都有已签单覆盖才可定档 | `lock_shot` 调 `missing_contracts_for_shot`，缺单拒绝 |
| 拟拍日或分镜待租清单变化，撤回原定档 | `set_shoot_date`、`on_shot_prop_added`、`delete_quote` 清空 `locked_at`，待统筹重新确认 |

### 拍次状态机

```
选镜立账 ──► preparing（布置中，可逐件复位/撤销）
              │ 全部就位，start
              ▼
           shooting（在拍，复位暂停；开拍时已冻结镜尾快照）
              │ finish
              ▼
             done（已拍入账，按快照更新现场，登记永久不可改）
```

## 二、目录结构

```
app/
  __init__.py      Flask 应用工厂、路由、CLI（init-db / seed-demo）
  db.py            SQLite 连接（惰性建连）与建表脚本
  services.py      道具/分镜/应有状态/拍次/复位规则
  rental.py        道具租赁：报价、7 天排期、额度、签单、定档
  routes_rental.py 租赁相关路由（/rental 等）
  seed.py          演示数据（3 道具 4 分镜，含跨镜变化）
  templates/       Jinja2 中文界面
tests/
  conftest.py
  test_jump_shoot.py      试跳拍 + 开拍门槛 + 不可覆盖 + 单拍次
  test_script_change.py   开拍后改稿 / 初始状态更正不碰现场 / 更正只看相关镜
  test_old_session.py     旧拍次重报被拒、不覆盖后来的复位
  test_access_pattern.py  LIMIT 1 与复合索引的 EXPLAIN QUERY PLAN 核对
  test_rental.py          租赁规则：最低总租金、首尾/空档计租、额度、签单与失效、定档
  test_rental_web.py      租赁网页端到端流程
  e2e_smoke.py            对运行中服务的端到端冒烟（27 项）
Dockerfile / docker-compose.yml / docker-entrypoint.sh / wsgi.py
```

## 三、本地运行（无 Docker）

```bash
pip install -r requirements.txt
export FLASK_APP=wsgi:app
flask init-db          # 幂等建表
flask seed-demo        # 可选：写入演示数据
flask run --port 8000
# 浏览器打开 http://127.0.0.1:8000
```

数据库路径由环境变量 `DATABASE_PATH` 控制，默认 `instance/props.sqlite`。

## 四、Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 容器入口先 `init-db`，再按 `SEED_DEMO`（默认 `1`）写演示数据，均为幂等。
- SQLite 文件放在命名卷 `prop_data`（容器内 `/data/props.sqlite`），重启不丢数据。
- 不想要演示数据：`SEED_DEMO=0 docker compose up --build`。

## 五、核对与实测

### 自动化测试

```bash
pytest                  # 原复位规则 12 个 + 租赁规则/网页 30 个（共 42）
python tests/e2e_smoke.py         # 复位流程端到端（需先起服务）
python tests/e2e_rental_smoke.py  # 租赁排期端到端（需先起服务）
```

### 道具租赁的实测结论

1. **最低总租金**：P01 日租 100 / 起租费 10，在 12-01、12-02 两天需要；
   连租一段（2×100+10=210）比逐日各租（2×110=220）省，系统自动合并。
   需要日不连续时，仍会比较“连租含空档”与“分段各付起租费”取更省者。
2. **首尾计租与空档**：租期 12-01～12-03 按 3 天计租，12-02 空档日也占押金；
   逐日押金表逐天列出方案占用、已签单占用与上限余量。
3. **同日只租一次**：同一道具在窗口内的租期互不重叠；签单前还会再查已签单。
4. **额度与超限**：逐日“已签单 + 当天未覆盖道具的最低押金”超过上限即判排不齐，
   页面逐条列出超限日期、上限、至少需要多少、涉及哪些道具。
5. **签单固定**：签单把起止日 / 租金 / 押金复制进 `rental_contract`；之后改报价、
   改拟拍日、重新排期，已签单条款不变，新方案也不再为已覆盖日重复下单。
6. **旧方案拒签**：方案生成后任何排期、报价、额度、分镜清单或签单变化都会推进
   版本号；拿旧方案签单返回“请重新排期”。同一新方案可逐段依次签完。
7. **定档门槛**：拟拍日当天待租道具都有已签单覆盖才可定档；改拟拍日、增删分镜
   道具或把某道具移出待租清单，都会自动撤回原定档，等待拍摄统筹重新确认。

实测：`pytest` 42/42 通过；`e2e_smoke.py` 27/27、`e2e_rental_smoke.py` 26/26 通过。

## 六、待补项 / 已知边界

- 本环境未安装 Docker 守护进程，`docker compose up` 仅做了 compose/entrypoint
  静态校验，未做容器内实跑；需在有 Docker 的机器上执行一次确认。
- 为贴合 SQLite 单文件语义，容器用 Flask 内建服务器单进程运行；生产多 worker
  部署应换 gunicorn/uwsgi 并评估 SQLite 写锁，或迁移到 Postgres。
- 状态用自由文本精确匹配（区分措辞/空格）；如需“同义状态”需另加状态字典。
- 未做用户登录与权限、操作审计导出、数据删除/分镜重排等功能，按需再扩。
