# 逐车余风 · 列车气动制动教学台

使用 Python 3.11+ 标准库和 SQLite。全部量值属于封闭的虚构课堂模型。程序只读写本地 JSON 与 SQLite，这些参数只适用于本模型。

## 从空库运行

在仓库根目录执行。示例中的临时目录保存数据库、输入和输出。

```sh
work=$(mktemp -d)
python3 -B -m rail_air_brake --help
python3 -B -m rail_air_brake --db "$work/brake.sqlite" init
python3 -B -m rail_air_brake --db "$work/brake.sqlite" demo
python3 -B -m rail_air_brake --db "$work/brake.sqlite" demo
python3 -B -m rail_air_brake --db "$work/brake.sqlite" show --scene demo-joint-short
python3 -B -m rail_air_brake --db "$work/brake.sqlite" audit --scene demo-joint-short
python3 -B -m rail_air_brake.recheck
python3 -B -m unittest discover -s tests -v
```

`demo` 使用 `rail_air_brake/fixtures.json` 的固定场景和事件，报告各场景的已验证事件数、分录数和拒绝数。复算入口把每一格气表示为单独的来源标记，从公开种子与事件逐拍推导。`audit` 从原库的读取快照取证，在临时库调用正式服务重放，对比分录、回执与最终实体。出现差异时返回 `INVARIANT` 及 `divergence.version`、`divergence.field`。

## 自建场景

```sh
cat > "$work/seed.json" <<'JSON'
{"scene":"classroom","mode":"cylinder","rule_version":1,"seed":{"cyl":0,"gap":1}}
JSON
cat > "$work/feed.json" <<'JSON'
{"scene":"classroom","key":"feed1","expected_version":0,"expected_tick":0,"feed":2,"release":false}
JSON
python3 -B -m rail_air_brake --db "$work/brake.sqlite" init --seed "$work/seed.json"
python3 -B -m rail_air_brake --db "$work/brake.sqlite" cylinder step --input "$work/feed.json"
```

正常回执包含 `ok=true, scene=classroom, version=1, tick=1`。其中 `result.cylinders[0]` 的 `C=2, X=2, G=1, F=2, mode=CLAMP`，来源为 `{"B1":2}`。原样重投返回该回执。将同键的 `feed` 改为 1 后重投，会返回如下对象及退出码 1。

```json
{"ok":false,"error":"EVENT_CONFLICT","scene":"classroom","version":1}
```

写入事件以 `--input FILE` 接受，公共字段为 `scene,key,expected_version,expected_tick`。每个 ID 为 1 到 64 个 ASCII 字母、数字、下划线或连字符。种子使用 `scene,mode,rule_version,seed`。规则版本为整数 1。JSON 采用 UTF-8 且字段集合固定，数值为整数，开关为布尔值。车辆索引从 0 开始，独立单车索引为 0。初始版本及拍号为 0。每场景最多 512 笔成功事件，每笔增加版本，只有步进增加一拍。每拍是一教学秒。

| 模式 | 种子内容 | 独立业务命令与附加输入字段 |
| --- | --- | --- |
| `joint` | `supply,cars`，各车 `pipe,aux,cyl,gap`；可选 `recovery:{capacity:1..8}` 登记初始为空的回收箱 | `step` 接受 `target`，也接受可选 `intake` 取气指令，以及三类适用设定及复位 |
| `pipe` | `supply,cars`，各车 `pipe` | `pipe step` 接受 `target`，`pipe set` 设置接头或漏口 |
| `valve` | `pipe,aux,cyl` | `valve step` 接受 `pipe`，`valve reset` 接受 `index`，也接受排气口设定 |
| `cylinder` | `cyl,gap` | `cylinder step` 接受 `feed,release`，也接受排气口设定 |

`pipe set` 使用 `kind=edge,index,open` 或 `kind=leak,index,rate`，接头索引 i 连车 i 与 i+1，`rate` 范围 0–8 U/拍。`cylinder set` 使用 `index,blocked`。设定在下一拍参与气路裁定。`supply` 为 0–64 U，`pipe`、`aux` 为 0–8 U，`cyl` 为 0–6 U，`gap` 为 0–4 行程格。编组为 1–12 辆且冻结。`target` 为 0–8 或 `null`，空目标跳过首端交换。`feed` 为 0–3，`release=true` 要求 `feed=0`。

### 回收箱课目（仅 `joint`，实现见 `rail_air_brake/recovery.py`）

建场时在种子里登记回收箱，容量为 1–8 U，初始为空：

```json
{"scene":"recovery-demo","mode":"joint","rule_version":1,
 "seed":{"supply":16,"cars":[{"pipe":0,"aux":0,"cyl":1,"gap":0}],
         "recovery":{"capacity":2}}}
```

未登记 `recovery` 的场景与旧库完全照原报文办理；旧 SQLite 库缺少 `recovery` 表时 `show`/`audit`/步进仍可直接打开（新表由 `init`/`demo` 的建表语句补齐）。

每拍顺序固定为：**首端先补气 → 边传播与漏口 → 阀充供气 → 缸裁定并在拍末排出**。拍末进入回收箱的气从下一拍起才可用。`cylinder.py` 仍只裁定本拍实际离缸量（缓解且通畅时 `min(1,max(0,C−1))`；受阻记 `EXHAUST_BLOCKED`，残压下限记 `RESIDUAL_FLOOR`，零排量没有回收收入）；只有这笔缸排气按实际气格顺序交给回收路由：从未回供过且箱有余量 → 入箱（`RECOVERED`，容器 `R`）；已经回供过的气 → 直接进 `V`（`ALREADY_RESUPPLIED`）；箱满 → 进 `V`（`BOX_FULL`）。箱满或改道都不改变实际离缸总量，缸量、行程与夹紧力仍按真实离缸结算。首端放气（`REGULATE_OUT`）与主管漏口（`LEAK`）始终直接进 `V`。

回收箱的气只有在首端补入主管 `P0` 时才用掉唯一一次回供机会，该格随即带上 `used` 状态，并随边、副风、制动缸继续流动；同一来源标签内 `used` 格先于 `fresh` 格被取，跨标签仍沿用原标签编排顺序（S→P→A→C，按车索引）。标签账（`balances`/分录里的 `{标签: 量}`）口径不变，`recovery` 实体表与每笔回执的 `result.recovery.marks` 额外按 `容器 → 标签 → {fresh,used}` 分开核对两种经历；`result.recovery` 还给出箱量、本拍首端取气计划和每车分流路由。

`joint step` 的可选 `intake` 指令控制首端补气的两箱来源（受目标差与每拍 4 U 上限约束）：

- 缺省或 `{"mode":"auto"}`：普通报拍允许程序从原存气箱 `S` 与回收箱 `R` 取气，必须补到当拍目标差、速率与两箱库存允许的量。确定取法为 **`RECOVERY_FIRST`：先取回收箱，不足再取原箱**；回执 `pipe.head.intake` 写明 `basis`、`from_supply`、`from_recovery` 与原因（原箱/两箱合计不足记 `SOURCE_SHORT`，目标差超过 4 记 `RATE_LIMIT`）。
- `{"mode":"original"}`：原存气对照拍，只许从 `S` 取气；原箱见底照常记 `SOURCE_SHORT`，回收箱不动，阀按真实漏后采样判 `HOLD`/`CHARGE`，不会暗用回收气凑读数。
- `{"mode":"split","supply":a,"recovery":b}`：教员明确指定本拍实际补入量在两箱间的拆分。`a+b` 必须恰好等于该拍允许补气量 `min(4, 目标差)`（即满足目标差与总速率），且 `a≤S` 库存、`b≤R` 库存；否则整笔事件回滚（`INVALID_INPUT`，细节含 `reason`），版本与拍号不变、键可重用。拆分只用于补气拍；`target=null` 或目标低于现压（放气拍）携带拆分同样拒绝。

`show` 的分录可按 `domain/phase/source/destination/recovery.outcome` 分清实际缸排（`cylinder/exhaust` 的 `amount`）、回收（到 `R` 的 `RECOVERED` 与 `recovery/capture`  trace）、回供（`R→P0` 的 `REGULATE_IN` 且 `recovery.role=resupply`，及 `recovery/resupply`）和最终弃排（到 `V` 的缸排 `ALREADY_RESUPPLIED`/`BOX_FULL`、首端放气、漏口）。`audit` 用原种子与已提交报拍在临时库重放，逐笔比对分录、回执与全部实体（含 `recovery` 状态）。



## 数值与业务分录

- 教学气格为 U。主管单位容积，压力读数与库存数值相等，单位为教学压格。首端每拍向目标方向最多交换 4 U，补气也受首端实际库存限制。`SOURCE_SHORT` 和 `RATE_LIMIT` 记录首端差额原因。
- 首端相位冻结后，开路边按 `符号(左压−右压) × min(2, |压差| // 2)` 结算。隔离边实流为零。`HALF_TRUNCATED`、`BALANCED`、`ISOLATED` 区分零流原因。按边索引先分配冻结出流，再集中入账。漏口在传播后排 `min(现有库存,rate)`，漏后读数供阀使用。
- `p≤1` 锁存。`p≥5` 时，未锁存进入 `CHARGE`，补 `min(2,8−A,p−4)` 并发缓解请求，锁存进入 `PURGE` 并发缓解请求。`AUX_FULL`、`PRESSURE_RESERVE` 和 `AWAIT_RESET` 为对应原因。`p<5` 时锁存进入 `EMERGENCY`，名义供气 3 U。未锁存且 `p≤3` 进入 `SERVICE`，名义供气 2 U。未锁存且 `p=4` 进入 `HOLD`。实供还受副风库存 `AUX_SHORT` 和缸余容 `CYL_CAPACITY` 限制。
- 缓解且通畅时排 `min(1,max(0,C−1))` U。`EXHAUST_BLOCKED` 和 `RESIDUAL_FLOOR` 解释缓解请求下的零排量。缸末行程 `X=min(4,C)`，夹紧力 `F=2×max(0,X−G)`。`X=0` 为 `IDLE`，`0<X≤G` 为 `TAKEUP`，`X>G` 为 `CLAMP`。`X=4` 标记限程。
- 显式复位要求锁存、持久现压 `P≥5`、当前缸量 `C≤1` 同时成立。`RESET_BLOCKED` 列出全部未满足条件 `NOT_LATCHED`、`PRESSURE_LOW`、`CYL_PRESSURIZED`。复位只清锁存。
- 标签按初始 S、所有 P、所有 A、所有 C 编排，各类按车索引。移动按此顺序取气并记录标签余额、相位与容器。阀台撤回旧 P 到 `RETURN` 后给新样本，缸台按实际接受量从 `SYNTHETIC` 注入。合成来源标签按事件版本追加。每拍核对逐相位容器差额及各标签总量。排气汇 `V` 只入，独立阀台的 `RETURN` 也参与对账。
- 回收箱场景在标签账之外维护 `fresh/used` 回供经历层（`recovery.py`）：缸排气按格路由到 `R` 或 `V`，`R→P0` 回供时把所出气格记为 `used` 并永久携带；同标签内 `used` 先取。该层持久化在 `recovery` 实体表，回执 `result.recovery.marks` 与 `show` 实体均可按标签分开核对两种气；标签总量与总气量仍由原口径不变式兜底。

`show` 展示种子、适用实体和按提交版本与拍内序号排列的分录。`feed_entry` 和 `exhaust_entry` 引用同事件的分录序号。故障拍照常提交，`diagnostics` 解释已发生的限制。无效输入、时钟冲突和事务失败返回非零。错误码还包括 `INVALID_INPUT`、`NOT_FOUND`、`SEED_CONFLICT`、`UNSUPPORTED_VERSION`、`MODE_MISMATCH`、`STALE_VERSION`、`STALE_TICK`、`LIMIT`、`BUSY`、`INVARIANT`、`TRANSACTION_FAILED`。已有当前版本时拒绝回执附 `version`。

## 包内职责

`pipe.py` 计算首端、边和漏口。`valve.py` 计算充供气、锁存和复位。`cylinder.py` 计算排气与杆力，并把实际缸排交给回收路由。`recovery.py` 实现回收箱容量、`fresh/used` 气格经历、确定性两箱取气（自动/原箱对照/指定拆分）与缸排分流。`scene.py` 编排三段及独立边界，`ledger.py` 负责标签和差额。`store.py` 将业务状态、分录和回执放在同一事务，开启 WAL、外键和有界忙等待。事件比较以操作和规范 JSON 为准。`audit.py` 负责重放核验，`recheck.py` 单独复算公开数据。`tests/test_recovery.py` 用临时目录本地 SQLite 覆盖两种课本时序、中断重开、回执幂等、`show` 分流与 `audit` 重放。

## 范围边界

1. 异容主管，允许不同节点有不同容积及压力换算。
2. 双端供排，首尾具有独立的有限气箱与边界命令。
3. 移动编组重接，保留摘挂车辆库存及气路连接代次。
4. 阀迟滞时间窗，以连续多拍测压决定换档。
5. 双储风隔室，常用与紧急供气可用不同气室。
6. 可变缸容反馈，活塞位移改变后续缸压和受气条件。
7. 杆系磨耗与调隙，追踪重复受力、间隙变化和维护。
8. 排气汇背压，共用的排气汇会限制多车同时缓解。
