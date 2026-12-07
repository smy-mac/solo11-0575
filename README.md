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
| `joint` | `supply,cars`，各车 `pipe,aux,cyl,gap` | `step` 接受 `target`，也接受三类适用设定及复位 |
| `pipe` | `supply,cars`，各车 `pipe` | `pipe step` 接受 `target`，`pipe set` 设置接头或漏口 |
| `valve` | `pipe,aux,cyl` | `valve step` 接受 `pipe`，`valve reset` 接受 `index`，也接受排气口设定 |
| `cylinder` | `cyl,gap` | `cylinder step` 接受 `feed,release`，也接受排气口设定 |

`pipe set` 使用 `kind=edge,index,open` 或 `kind=leak,index,rate`，接头索引 i 连车 i 与 i+1，`rate` 范围 0–8 U/拍。`cylinder set` 使用 `index,blocked`。设定在下一拍参与气路裁定。`supply` 为 0–64 U，`pipe`、`aux` 为 0–8 U，`cyl` 为 0–6 U，`gap` 为 0–4 行程格。编组为 1–12 辆且冻结。`target` 为 0–8 或 `null`，空目标跳过首端交换。`feed` 为 0–3，`release=true` 要求 `feed=0`。

## 数值与业务分录

- 教学气格为 U。主管单位容积，压力读数与库存数值相等，单位为教学压格。首端每拍向目标方向最多交换 4 U，补气也受首端实际库存限制。`SOURCE_SHORT` 和 `RATE_LIMIT` 记录首端差额原因。
- 首端相位冻结后，开路边按 `符号(左压−右压) × min(2, |压差| // 2)` 结算。隔离边实流为零。`HALF_TRUNCATED`、`BALANCED`、`ISOLATED` 区分零流原因。按边索引先分配冻结出流，再集中入账。漏口在传播后排 `min(现有库存,rate)`，漏后读数供阀使用。
- `p≤1` 锁存。`p≥5` 时，未锁存进入 `CHARGE`，补 `min(2,8−A,p−4)` 并发缓解请求，锁存进入 `PURGE` 并发缓解请求。`AUX_FULL`、`PRESSURE_RESERVE` 和 `AWAIT_RESET` 为对应原因。`p<5` 时锁存进入 `EMERGENCY`，名义供气 3 U。未锁存且 `p≤3` 进入 `SERVICE`，名义供气 2 U。未锁存且 `p=4` 进入 `HOLD`。实供还受副风库存 `AUX_SHORT` 和缸余容 `CYL_CAPACITY` 限制。
- 缓解且通畅时排 `min(1,max(0,C−1))` U。`EXHAUST_BLOCKED` 和 `RESIDUAL_FLOOR` 解释缓解请求下的零排量。缸末行程 `X=min(4,C)`，夹紧力 `F=2×max(0,X−G)`。`X=0` 为 `IDLE`，`0<X≤G` 为 `TAKEUP`，`X>G` 为 `CLAMP`。`X=4` 标记限程。
- 显式复位要求锁存、持久现压 `P≥5`、当前缸量 `C≤1` 同时成立。`RESET_BLOCKED` 列出全部未满足条件 `NOT_LATCHED`、`PRESSURE_LOW`、`CYL_PRESSURIZED`。复位只清锁存。
- 标签按初始 S、所有 P、所有 A、所有 C 编排，各类按车索引。移动按此顺序取气并记录标签余额、相位与容器。阀台撤回旧 P 到 `RETURN` 后给新样本，缸台按实际接受量从 `SYNTHETIC` 注入。合成来源标签按事件版本追加。每拍核对逐相位容器差额及各标签总量。排气汇 `V` 只入，独立阀台的 `RETURN` 也参与对账。

`show` 展示种子、适用实体和按提交版本与拍内序号排列的分录。`feed_entry` 和 `exhaust_entry` 引用同事件的分录序号。故障拍照常提交，`diagnostics` 解释已发生的限制。无效输入、时钟冲突和事务失败返回非零。错误码还包括 `INVALID_INPUT`、`NOT_FOUND`、`SEED_CONFLICT`、`UNSUPPORTED_VERSION`、`MODE_MISMATCH`、`STALE_VERSION`、`STALE_TICK`、`LIMIT`、`BUSY`、`INVARIANT`、`TRANSACTION_FAILED`。已有当前版本时拒绝回执附 `version`。

## 包内职责

`pipe.py` 计算首端、边和漏口。`valve.py` 计算充供气、锁存和复位。`cylinder.py` 计算排气与杆力。`scene.py` 编排三段及独立边界，`ledger.py` 负责标签和差额。`store.py` 将业务状态、分录和回执放在同一事务，开启 WAL、外键和有界忙等待。事件比较以操作和规范 JSON 为准。`audit.py` 负责重放核验，`recheck.py` 单独复算公开数据。

## 范围边界

1. 异容主管，允许不同节点有不同容积及压力换算。
2. 双端供排，首尾具有独立的有限气箱与边界命令。
3. 移动编组重接，保留摘挂车辆库存及气路连接代次。
4. 阀迟滞时间窗，以连续多拍测压决定换档。
5. 双储风隔室，常用与紧急供气可用不同气室。
6. 可变缸容反馈，活塞位移改变后续缸压和受气条件。
7. 杆系磨耗与调隙，追踪重复受力、间隙变化和维护。
8. 排气汇背压，共用的排气汇会限制多车同时缓解。
