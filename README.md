# 穹轨雨衡

体育场开合屋盖离线值班演练。每个场景只有一片屋盖、左右双轨各两轮、两片膜区、一条沟槽和成对端锁。所有配置、数据及公式均为合成教学定义，使用范围限于离线培训。

## 运行

需要 Python 3.11 或以上版本。工作目录为仓库根目录，使用标准库和本地 SQLite。

```sh
work=$(mktemp -d)
python3 -B -m rooflab --help
python3 -B -m rooflab --db "$work/roof.sqlite" init
python3 -B -m rooflab --db "$work/roof.sqlite" demo
for case in demo-drive demo-rain demo-heat; do
  python3 -B -m rooflab --db "$work/roof.sqlite" audit "$case"
done
python3 -B -m unittest discover -s tests -v
```

`demo` 办理断驱纠偏、积水清淤和锁载热态三次交班。使用相同库重跑时已接受事实从回执重放。`audit CASE` 逐序重放事实，比较轮压和锁载帧、实际段、沟槽流水、膜面帧、事故、事实身份索引及版本。审计差异中的路径可定位 SQLite 投影记录。

## 请求和回执

`rail`、`membrane`、`storm` 各支持 `setup FILE` 与 `query CASE`。写动作读取 UTF-8 JSON。以下是一次合规的完整行走请求，假定 `rail` 台架已有版本 2 的行程 `travel`。

```json
{
  "case_id": "rail",
  "command_id": "rail-step",
  "expected_version": 2,
  "data": {"order_id":"travel", "segment":1, "delta":{"L":1,"R":1}}
}
```

### 在途改派（查期、确认折返与时隙余量）

屋盖在途时可办理一道联合改派手续，全部生产核算在 `rooflab/rail.py`，经同一 SQLite 提交与查询入口接入。

**查期 `rail plan PLAN.json`（只读，不落事实、不移动）**。`PLAN.json` 是查询文档而非命令信封：

```json
{
  "case_id": "joint-demo",
  "slots": [
    {"amplitudes": ["0", "0.25", "0.5", "1", "1.75", "2"],
     "forecast": {"rain": {"1": "0", "2": "0"}, "wind": 2}},
    {"amplitudes": ["0", "0.25", "0.5", "1", "1.75", "2"]},
    {"amplitudes": ["0", "0.25", "0.5", "1", "1.75", "2"]},
    {"amplitudes": ["0", "0.25", "0.5", "1", "1.75", "2"]},
    {"amplitudes": ["0", "0.25", "0.5", "1", "1.75", "2"]}
  ]
}
```

- `slots` 为 1–6 个连续一秒时隙；每槽 `amplitudes` 为 1–8 个非负位移幅值（JSON 整数或至多六位小数的十进制字符串，零可列入），两侧各从当秒名单选一个幅值，符号随所选端位（0 或轨长）确定。
- 槽内可选 `forecast` 表示该秒之前到一笔正常雨拍，附 `rain` 两区毫米数与 `wind` m/s（可为 `null`）。查期从**已落账的实际位置和水量**起步，按槽顺序先过预报雨拍（复用 `storm`/`membrane` 水量公式更新两区存水），再逐秒用与实走完全相同的慢区闭区间、偏差、牵引（按当秒水账重算两侧反力与有向领先）和移动闸门核算。
- 双方同选零算等待：占一秒、记 `wait`，不产生移动段。搜索是 8×8 联合 BFS，要求双侧同一秒到端；单侧到端不算有解，也不是先各排最快再拼接。
- 回执 `endpoints` 给出每个可达端位的 `earliest_second` 与一条可复走的 `arrangement`（每步含 `second`、`magnitudes`、带符号 `delta`、`position`、`skew`、`traction`、`wait`）。`default_target` 是稳定默认推荐：最早交车秒最小；秒数相同优先原单目的地，再按端位确定。值班员仍可用确认命令显式选择另一条可达路线。

**确认改派 `rail reroute REROUTE.json`（提交命令，命令信封同其他写动作）**。`data` 完整字段为 `order_id`（当前活动单）、`target`（显式选择的端位，0 或轨长）、`new_order_id`（继续原端时为 `null`；确认折返时为全库未用的非空新单号）、`slots`（与查期相同的时隙工单）。受理前置：存在状态 `ACTIVE` 的活动单、双侧位置已知、端锁 `RELEASED`、`rail.gates` 为空（风限、事故闸门、膜面、轮压均过）。确认时按当下实账**重新查期**，所选端位已不可达则以业务拒绝 `REROUTE_TARGET_UNREACHABLE` 退回，版本与台账不动。

- `target` 等于原单目标：`mode=CONTINUE`，原单与段号沿用，只把时隙预算（`deadline`=该路线最早交车秒与槽名单）挂到原单。
- `target` 为另一端：`mode=TURNBACK`，在同一笔 SQLite 事务/事实里把原单置为 `HANDED_OVER`（保留原目标、既有段实绩与 `handover.to_order`），以 `new_order_id` 新建 `ACTIVE` 单接管当前位置（`handover.from_order` 回指原单），`state.active` 切到新单。受理本身不改位置、不添段、不记到站。

**后续实走约束**：改派后的段仍从 `rail step` 正常入口按本单 `segment` 连续报。除原有移动规则外，挂了时隙预算的单还要过两道闸：所报两侧幅值（取绝对值）必须属于当前槽名单（否则 `SLOT_AMPLITUDE`）；本段走完（试算端点）后，必须仍能在已确认 `deadline` 扣除已用秒数后的剩余秒内找到双侧共同到端的合法走法，否则 `SLOT_MARGIN`（带 `remaining_seconds`、`candidate`）或 `SLOT_EXHAUSTED` 拒绝。拒绝发生在任何写入之前，位置、段号、`slot_used` 与时隙都不推进；只要仍接得上，可采用与查期建议不同的合法名单内实走段。未办理改派的普通行程行为不变。`rail query CASE` 的 `slot_budgets` 与 `slot_margin` 视图用于核对当前活动单、已用时隙和剩余余量。

联合演练参数（`tests/test_reroute.py` 完整留痕）：`joint_setup(position=3)` 后沟容量改 10 L、右驱限值改 11 kN；原单 `travel` 目标 10，先实走左 +1、右 0 到 `(4, 3)`。五个槽名单均为 `[0, 0.25, 0.5, 1, 1.75, 2]`，第一秒前预报无雨、风 2，其余秒前无雨拍：折返 0 最早第 4 秒、原向 10 最早第 5 秒，默认推荐折返 0。另开一案确认折返后，第一秒前实测雨拍（风 2、一区 0、二区 8 mm）入账，二区拍尾存水 6 L、右反力 10.5 kN、四轮合格；双侧各退 1 m 右驱需 12.5 kN 被 `TRACTION_R` 拒；只退左 0.5 m 单段合格但自 `(3.5,3)` 起余下 3 秒无法双侧到端被 `SLOT_MARGIN` 拒（两次拒绝保留雨拍、折返单与未用第一秒）；改走左 1.75/右 1（右驱恰 11 kN，等值通过），再双侧各退 1 m 两次、最后左退 0.25 m，第 4 秒双侧到 0；新单真实 `ARRIVED`，原单 `HANDED_OVER` 于 `(4,3)` 且从未到达 10，审计零差异，成功段重送只取回原回执。

- `case_id`、`command_id`、`order_id`、`source_id`、`evidence_id` 均为非空字符串。命令身份全库唯一，证据身份在场景内唯一。
- 版本、观测序号、拍号、段号、事故代次及复核引用均为非负 JSON 整数。初始化期望版本为 0，实际提交序号与版本相同且自 1 起。水拍从 1 连续编号，移动段在每张单中从 1 连续编号。温度和库存分别使用严格递增的观测序号，首个有效序号至少为 1。
- 物理输入用 JSON 整数或十进制字符串，最多六位小数且绝对值至多 10⁶。温度与位移允许负值。分担比例为 0 至 1。仅明确列出的气温、风或整对断驱实绩可以显式为 `null`。双侧键固定 `L`、`R`，分区键固定 `1`、`2`。
- 具有观测、故障、定位、抽排及复核语义的动作，必须在 `data` 中加入 `source_id` 和 `evidence_id`。引用使用相关事实的提交号，可在查询中的 `references` 与 `evidence` 确认来源。
- 接受回执带 `version_before`、`version_after`、`commit`、`decision`、`reasons`、`evidence` 与 `quantities`。试算拒绝保持版本。等价有理输入的同身份重放沿用原回执。退出码为 0 成功、2 输入错误、3 业务拒绝或审计差异、4 冲突、5 存储错误。

### 初始化字段

| 入口 | `data` 的完整字段 |
|---|---|
| `rail setup` | `rail_config`、`position` 双侧坐标 m、`engaged` 布尔实扣、`fixed_loads` 两区固定载荷 kN、已知 `wind` m/s |
| `membrane setup` | `membrane_config` 两区配置、`temperatures` 两区 °C 或逐区 `null`、`water` 两区库存 L |
| `storm setup` 台架 | `mode` 为 `storm`、`gutter_config`、`gutter` 初始 L、`wind` m/s 或 `null` |
| `storm setup` 联合 | `mode` 为 `joint`、`gutter_config`、`gutter`、`wind`、`rail_config`、`position`、`engaged`、`membrane_config`、`temperatures`、`water` |

`rail_config` 的字段如下。

| 字段 | 单位和范围 |
|---|---|
| `length`、`slow_zone`、`skew_limit` | m，均为正，慢区宽严格小于半轨长 |
| `fast_speed`、`slow_speed` | m/s，均为正，慢速不超过快速度 |
| `mu`、`skew_force` | 无量纲摩擦系数与 kN/m 偏差增阻，非负 |
| `left_share`、`front_share` | 两区左侧反力比例、双侧前轮比例 |
| `wheel_limit` | 双侧各自的 `front`、`rear` 正额定，kN |
| `drive_limit`、`lock_limit` | 双侧正额定，kN |
| `wind_limit` | 正移动风限，m/s |
| `lock_coefficient` | 双侧风载系数，kN/(m/s)² |

`membrane_config` 每个区内含 `length` 标长 m、`alpha` 热系数 /°C、`reference` 参考温度 °C、`tension` 与 `minimum` 初始及最低张力 kN/m、`stiffness` kN/m²、`dry` 干载与 `base` 垂向基载 kN、`q` 等效水载 kN/L、`max_sag` 挠度限值 m、`area` m²、`drain` L/min、`beta` L/(min·m)。标长、最低张力、等效水载、限值和面积为正。`gutter_config` 内含正 `capacity` L 和非负 `outflow` L/min。

### 操作字段

下表中的“证据”指必填的 `source_id`、`evidence_id`。在 `fixtures/` 中有完整台架初始化和成功、受阻操作的 JSON 文件。

| 命令 | `data` 的完整字段 |
|---|---|
| `rail start` | `order_id`、`target` 位置 m，取 0 或轨长 |
| `rail step` | `order_id`、`segment`、`delta` 双侧有向 m |
| `rail interrupt` | 同 `rail step`，另有 `actual` 双侧有向 m 或整对 `null`、证据 |
| `rail locate` | `generation`、`position` 双侧位置 m、`repaired` 修复布尔值、证据 |
| `rail align` | 同 `rail step`，另有 `generation` |
| `rail resume` | `order_id` |
| `rail reroute` | `order_id`、`target`（0 或轨长）、`new_order_id`（继续原端为 `null`，折返为新单号）、`slots`（1–6 时隙，每槽 `amplitudes` 至多 8 个幅值与可选 `forecast`，见“在途改派”） |
| `rail plan`（查询入口，文件为 `{case_id, slots}` 查期文档而非命令信封） | 同 `rail reroute` 的 `slots`；只读返回两端最早交车秒与逐秒安排 |
| `rail lock`、`rail unlock` | 空对象 `{}` |
| `membrane temperature` | `observation`、`temperatures` 两区 °C 或逐区 `null`、证据 |
| `membrane observe-water` | 仅膜面台架。`observation`、`water` 两区库存 L、证据 |
| `storm tick` | `beat`、`wind` m/s 或 `null`、证据。联合案另填 `rain` 两区 mm，排水台架另填 `inflow` L |
| `storm service` | `gutter` 抽出 L、`incidents` 原因到当前代次的映射（无相关事故时 `{}`）、证据。联合案另填 `zones` 两区抽出 L |
| `rail clear`、`membrane clear`、`storm clear` | `incidents` 原因到 `{ "generation": 1, "reference": 5 }` 的非空映射、证据。`reference` 为查询给出的最新相关提交号 |

复核对象有 `DRIVE`、`SLACK`、`SAG_CURRENT`、`SAG_PEAK`、`OVERFLOW`、`WHEEL_LOAD`、`LOCK_LOAD`。联合案可用 `storm clear`，驱动也可用 `rail clear`。台架使用本域复核，涉及峰值或溢流时必须等到更新的合格水拍。`rail loads CASE` 查看反力、轮压、锁载、证据及位移历史。`membrane inspect CASE` 查看当前膜面与最近水拍峰值。`storm balance CASE` 查看天气、沟槽、水量分录与守恒。

### 台架操作示例

以下命令可在前面初始化的同一个临时库中运行。低牵引额定案中，开单通过，第一段左驱以 6 kN 超过 5 kN 额定而拒绝。高温和溢流属于已经发生的事实，受理后在查询中显示事故。

```sh
python3 -B -m rooflab --db "$work/roof.sqlite" rail setup fixtures/rail.json
python3 -B -m rooflab --db "$work/roof.sqlite" rail start fixtures/rail-start.json
python3 -B -m rooflab --db "$work/roof.sqlite" rail step fixtures/rail-step.json
python3 -B -m rooflab --db "$work/roof.sqlite" rail setup fixtures/rail-low-drive.json
python3 -B -m rooflab --db "$work/roof.sqlite" rail start fixtures/rail-low-drive-start.json
python3 -B -m rooflab --db "$work/roof.sqlite" rail step fixtures/rail-low-drive-step.json
python3 -B -m rooflab --db "$work/roof.sqlite" membrane setup fixtures/membrane.json
python3 -B -m rooflab --db "$work/roof.sqlite" membrane temperature fixtures/membrane-warm.json
python3 -B -m rooflab --db "$work/roof.sqlite" membrane temperature fixtures/membrane-hot.json
python3 -B -m rooflab --db "$work/roof.sqlite" storm setup fixtures/storm.json
python3 -B -m rooflab --db "$work/roof.sqlite" storm tick fixtures/storm-tick.json
python3 -B -m rooflab --db "$work/roof.sqlite" storm setup fixtures/storm-spill.json
python3 -B -m rooflab --db "$work/roof.sqlite" storm tick fixtures/storm-spill-tick.json
python3 -B -m rooflab --db "$work/roof.sqlite" storm service fixtures/storm-excess-pump.json
```

## 精确计算和校核

单位时长为移动段 1 s、水拍 1 min。轨道慢区按闭区间相交判定，端点和额定等值可通过。各区湿重 `D + qV` 依分担比例形成左右反力，各侧再分到前后轮。移动驱动的需求为 `μR + k max(0, 有向领先量)`，停车侧需求为零。锁座按侧计算 `R + cu²`，移动使用独立的风限。

热伸长为 `ℓα(θ − θ₀)`，张力为 `max(0, T₀ − KΔℓ)`；已知正张力时挠度为 `(B + qV)/T`。水拍先加 `雨量 × 面积`，以峰值挠度限制排入沟槽的水量，取 `min(积水, max(0, C − βd峰))`；峰值未知时本区出流为零。沟槽先按正常出流能力排出，再对剩余水量削减超容量部分并记溢流。期初量加累计外部来水等于当前库存加正常出流、溢流及抽排。

示范首雨一区入水 8 L，峰值 1 m，区出流 2 L，区尾存 6 L，沟槽出 1 L 留 1 L。第二雨后累计 24 L，分配为 `66/5 + 6 + 1 + 2 + 9/5` L。干态 45 °C 时伸长 `1/4` m，张力 `15/2` kN/m，挠度 `4/15` m。40 °C 时张力恰为最低值 `8` kN/m。两区干态各 6 kN，3 m/s 时两锁各需 15 kN，4 m/s 时各需 22 kN。

首版范围边界包括多跨共享轨道、轮缘磨耗与寿命、方向性阵风、膜材长期蠕变、分区水路改道、冻融堵沟、锁座疲劳和含误差的位置观测融合。
