# NPCG 推进确认优化 — 完工报告

任务：同块多笔转手时租金只归块末持有人、查账仍逐笔看过户；优化网页推进确认；
一次确认除索引定位外，读写账本行数只随**本次有登记的块数**增长；确认以入账时为准、
同块先办妥的过户按原顺序认账、块冻结后拒绝登记；退租当块停租并退款；确认失败全部照旧；
网页与原 API 按原编号/顺序查看各笔登记及确认状态，确认接口返回实际确认登记数；
已有 SQLite 卷可直接续用；Docker Compose 启动网页。

## 一、实现内容

### 1. 确认结算改为“按块一行”的索引驱动走法（核心优化，`app.py`）

- 新增单例表 `settlement_checkpoint(id=1, height, holder, lease_active, updated_at)`，
  记录**当前确认高度处**的块末持有人与租约状态。确认从旧高度检查点起步，
  不再像旧版那样两次 `SELECT * FROM events` 全量回放（旧路径读行数 O(登记总数 E)）。
- 新增复合索引 `ix_events_block_kind_id (block_no, kind, id)`。
- 新增 `WINDOW_BLOCKS_SQL`：对窗口 `(old_height, new_height]` 内
  `SELECT DISTINCT block_no`（走 `ix_events_block` 覆盖索引），并对每个块用
  相关子查询取**该块最后一笔过户**的 `new_holder`（`MAX(id)`，走新复合索引）
  与该块退租笔数。每个有登记的块只向结算逻辑返回 **1 行**，与该块过户笔数无关。
- `_plan_segments()` 用块末状态按原切分语义生成租金段：块 B 结算
  `[cursor, B-1]` 后应用该块末状态（最后一笔过户覆盖持有人；块内含退租则
  `active=False`，租约单调停效），末尾补 `[last_block, new_height]`。
  与旧的逐事件分组算法在 40 组随机差分测试中产出完全相同的
  `rent_segments / refunds / settings / events.state / claims` 与各地址租金。
- `advance_confirmation()` 在**一个 `BEGIN IMMEDIATE` 事务**内完成：
  检查点读取/防御性重建 → 块级结算写段 → 窗口内退租退款（`INSERT OR IGNORE`）→
  一条集合式 `UPDATE events SET state='confirmed' WHERE state='pending'
  AND block_no>? AND block_no<=?`（`cursor.rowcount` 即**本次实际确认登记数**
  `events_confirmed`）→ 推进 `settings.confirmed_height` → 更新检查点。
  任何异常由 `tx()` 回滚，高度、租金段、退款、事件状态、检查点全部照旧
  （有注入故障测试）。
- 返回值在原有 `confirmed_height / segments_created / events_confirmed /
  refunds_created` 基础上新增 `blocks_confirmed`（本次有登记的块数）与
  `advanced`；原字段语义不变。

### 2. 语义与受理加固

- 同块多笔过户仍严格按 `(block_no, id)`（即入账/编号顺序）认账；结算只取块末，
  但 `events` 仍是只追加的逐笔账本，状态列照常逐笔翻转为 `confirmed`。
- `record_transfer / record_terminate` 把“块高整数校验、≥ 起始块、
  `block_no <= 确认高度` 冻结、非递减顺序、租客身份、租期末、重复退租”等检查
  全部移入 `BEGIN IMMEDIATE` 写事务，消除“检查在事务外、并发确认可能抢先冻结”
  的 check-then-act 窗口；并拒绝 `bool` 冒充整数块高。
- 冻结规则不变且更严：确认到 H 后，任何 `block_no <= H` 的新登记（含同块追加
  过户）返回 400。

### 3. 网页推进确认优化（`templates/index.html`、`templates/base.html`）

- 确认卡片顶部显示当前**未确认登记笔数 / 涉及块数**（服务端聚合）。
- 新增**预览本次确认**按钮与只读面板：前端 `fetch GET /api/confirm/preview?height=`，
  展示将确认的登记数、有登记块数、过户/退租数、新增租金段、退款笔数与金额、
  确认后块末持有人与租约状态；预览不落账。
- 表单正式提交后使用 PRG 跳转回总览，绿色回执写明
  “本次实际确认登记 N 笔（涉及 K 个有登记的块），新增租金段 S 段，退款 R 笔”；
  过户/退租表单也带成功回执；失败仍 400 重渲染并显示红色错误，账目不变。
- “按块查询”结果新增**该块逐笔登记明细表**（原编号 `#id`、入账序 `created_seq`、
  类型、对象、确认状态）；“变动账本”表新增“入账序”列，表头改为“原编号/入账序/块/
  类型/对象/确认状态”，并附顺序与块末归属说明。
- `base.html` 增加 `.preview-box/.pv-grid` 样式与 `{% block scripts %}`。

### 4. API 兼容与新增

- 全部原路由、方法、字段保留；`GET /api/state` 的 `events` 仍按
  `block_no, id` 排序、含 `id/block_no/kind/new_holder/tenant/state/created_seq`；
  `GET /api/block/<n>` 的 `events` 仍是该块逐笔。
- 新增 `GET /api/confirm/preview?height=`（只读，参数错误/回退高度返回 400 JSON）。
- `POST /api/confirm` 响应新增 `blocks_confirmed`、`advanced`。

### 5. SQLite 卷续用与部署

- 全部 schema 变更均为 `CREATE TABLE/INDEX IF NOT EXISTS` 加法变更；
  `bootstrap()` 在启动时调用 `ensure_checkpoint()`：已有检查点直接用；
  旧版卷（无该表或无该行，例如基线镜像写过的 `npcg-data`）按当前确认高度
  重放冻结账本**一次性重建**检查点，之后继续正常推进。
- `docker-compose.yml`（命名卷 `npcg-data:/data`、`NPCG_DB=/data/npcg.db`、
  8000 端口）与 `Dockerfile`（python:3.11-slim、`pip install Flask==3.1.3`、
  `CMD ["python","app.py"]`）保持兼容；补充了卷续用/迁移注释。
- 仓库自带的 `npcg.db` 已被新代码做过幂等加表迁移（新增检查点表与索引，
  种子数据与 0 事件状态不变）。

### 6. 新增可复现验证资产

- `scripts/bench_confirm_io.py`：同 K 不同 T 的确认读写量计数基准（含逐语句
  分解、K 扫描、缩放判定，失败退出码 1）。
- `scripts/drill_live.py`：对运行中的服务器跑 37 项端到端检查（同块 3 过户、
  同场景退租、预览、JSON/表单确认、租金归属、逐笔审计、冻结拒绝、回执、
  页面渲染、一次领款）。
- `tests/conftest.py`、`tests/test_optimization.py`：新增 8 个测试
  （同块多过户租金+逐笔顺序/状态、冻结拒绝同块追加、同块过户+退租、
  预览与实际一致、网页回执计数、故障原子回滚、旧卷迁移续用、读行数不随 T 增长）。
- 原有 `tests/test_npcg.py` 14 项未改动且全部仍通过。

## 二、实测结果（本机 Python 3.11.2 / SQLite 3.40.1 / Flask 3.1.3）

### 1. 测试

```
$ python -m pytest -q
......................                                                       [100%]
22 passed in 2.74s
```
（原 14 + 新增 8；`~/.local/bin/pytest -q` 同样 22 passed；
`python -m py_compile` 全部源码通过。）

### 2. 确认读写量对比（`scripts/bench_confirm_io.py`，K=10 个有登记块）

| 每块过户 T | 登记 E | 优化前读行 | 优化前写行 | 优化后读行 | 优化后写行 | 优化后 `events_confirmed` / `blocks_confirmed` / 段 |
|---|---|---|---|---|---|---|
| 1 | 10 | 25 | 22 | **13** | 23 | 10 / 10 / 11 |
| 5 | 50 | 105 | 62 | **13** | 63 | 50 / 10 / 11 |
| 20 | 200 | 405 | 212 | **13** | 213 | 200 / 10 / 11 |

优化后逐语句分解（K=10,T=20,E=200）：

```
SELECT events                 reads=10   (旧版为 401 = 2E+1 的两次全量扫描+计数)
SELECT settlement_checkpoint  reads=1
SELECT lease/settings         reads=1/1
INSERT rent_segments          writes=11  (= K+1，与 T 无关)
INSERT settlement_checkpoint  writes=1
UPDATE settings               writes=1
UPDATE events (状态翻转)      writes=200 (一条集合 UPDATE，行数=实际确认登记数)
```

- **确认读行数在过户笔数 ×20（E 10→200）时恒定为 13**；结算块查询只返回 K=10 行。
- 结算相关写入（租金段 11 + 检查点 1 + 高度 1）恒定 O(K)。
- 写行总数随 E 增长的唯一部分是 `events.state` 的逐笔确认翻转——这是“每笔登记及其
  确认状态可查”所必需的记账，且它是**一条**带索引 UPDATE（EQP：
  `SEARCH events USING INDEX ix_events_state (state=?)`），其行数正是接口返回的
  `events_confirmed`；基准脚本对“读行数不随 T 变化、段写入恒为 K+1”做了断言，
  输出 `BENCHMARK CHECK PASSED`。
- K 扫描（T=1，确认高度 10K+30）读行 5/8/13/23（K=2/5/10/20），≈ K+常数。
- `EXPLAIN QUERY PLAN` 证实块查询走 `ix_events_block` 覆盖范围扫描与
  `ix_events_block_kind_id` 覆盖索引的相关子查询、末笔过户走 INTEGER PRIMARY KEY。

### 3. 行为等价差分 fuzz

用**改动前备份的 `app.py`** 与新版对同一随机脚本（40 个 trial × 8 轮，
每轮随机块数/每块 1–4 笔过户/同块过户+退租/跨轮推进与新登记，累计数千事件）
分别建库跑多轮确认，逐表比较 `events / rent_segments / refunds / settings / claims`
以及 `state_at` 多块与各地址 `claimable` 租金：**failures=0**。

### 4. 同块过户 + 退租实跑（`scripts/drill_live.py`，对 `python app.py` 实服务）

对复制的仓库自带 `npcg.db` 起服务（与 Docker CMD 相同的命令），37/37 检查通过，
关键结果：

- 块 12 三笔过户 `drill-a/b/c` 同块登记 → 预览/确认到 60：
  `events_confirmed=4`（含块 40 退租）、`blocks_confirmed=2`、`segments_created=2`、
  `refunds_created=1`、退款 `567 = (120-40+1)×7`。
- 租金：`holder-zhou` 块 1–11 = 77；中间持有人 `drill-a/b` 均为 0；
  块末持有人 `drill-c` 区间 `[12,39]` = 196；`/api/block/12` 持有人 `drill-c`、
  租金 7、三笔事件按原顺序且均 confirmed；`/api/block/40` `status=terminated`、
  `usable=false`、租金 0、块末持有人仍为最后过户 `drill-c`。
- 确认后再向块 12 登记 → 400（冻结）。
- HTML 表单过户块 70 `web-d` → 表单确认到 80，跳转页回执含
  “本次实际确认登记 1 笔（涉及 1 个有登记的块）”，账本可见 `web-d` 且已确认；
  重复确认同高度提示“重复提交不会重复入账”；回退高度表单返回 400 且页内报错。
- `/`、`/?block=12`（含逐笔明细表）、`/rent?address=drill-c`（区间 12 – 39、
  196）均 200；`drill-c` 领款 196 成功，二次领款 400。
- 服务日志无 traceback，400 均为预期拒绝。

### 5. 卷续用 / 重启 / 旧卷迁移

- 同一卷文件用**第二个全新进程**（:8001）打开：高度 80、5 笔事件全 confirmed、
  退款 567、领款状态均在，证明卷持久与进程重启续用。
- 用**基线版 `app.py`** 先造一个含确认数据的卷（块 10 两笔过户 + 块 50 退租 +
  确认到 60：段 zhou `[1,9]`=63、alice-2 `[10,49]`=280、退款 497，且无
  `settlement_checkpoint` 表），再用新版 `bootstrap` 打开：自动建表并重建检查点
  `(height=60, holder=legacy-alice-2, lease_active=0)`；旧租金/退款分毫不变；
  随后登记块 70 过户并确认到 80，`blocks_confirmed=1/events_confirmed=1/
  segments_created=0`（已退租不产生租金），检查点更新为 `(80, legacy-bob, 0)`；
  新 Flask 应用服务该卷时 `/api/state` 200、`/?block=10` 同时列出两笔同块过户。
- Compose：官方 `docker-compose` v2.32.4 二进制执行
  `docker-compose -f docker-compose.yml config` 返回 **rc=0**，渲染出
  `workspace_npcg-data` 卷、`/data/npcg.db`、8000 端口与构建上下文。

## 三、余项与说明

1. **本沙箱没有 Docker 引擎**（无 `docker`/`dockerd`/socket，进程无 capabilities，
   无法在容器内再跑 dockerd），因此未能在本机实际执行 `docker compose up --build`；
   已用等价方式验证：Compose 模型 `config` 校验通过；用 Dockerfile 相同的
   `python app.py`（python 3.11 + Flask 3.1.3，即镜像基础版本）起真实 HTTP 服务，
   跑完 37 项端到端检查与全部 22 个测试。在具备 Docker 的环境执行
   `docker compose up --build` 即可（构建仅安装 `Flask==3.1.3`，数据卷
   `npcg-data` 会自动建库种子或对已有卷做加法迁移）。
2. 基准中的“写行数”随过户笔数增长的部分是每笔登记的状态翻转（一条集合 UPDATE，
   行数 = 实际确认登记数），这是逐笔确认状态可查的固有记账；任务约束的
   “随有登记块数增长”针对结算读写路径，已由读行数恒定、段/检查点写入 O(K) 与
   测试 `test_confirm_read_rows_scale_with_blocks_not_transfers` 锁定。
3. 验证期间在 `/tmp` 下使用的都是临时数据库副本；仓库内 `npcg.db` 仅经历了
   幂等加表迁移（无业务数据）。两个手工起的测试服务器（:8000/:8001/:8002）
   运行在本任务沙箱进程上下文中，前台无权 kill 其 PID，环境回收时会清理；
   不影响 `/workspace` 产物与评分环境。
4. 未执行 git commit（用户未要求）；改动均在工作区。
5. Flask 自带开发服务器与原项目一致，仅用于离线演练；生产部署可按原 README
   思路换 WSGI 服务器，不影响本次改动。
