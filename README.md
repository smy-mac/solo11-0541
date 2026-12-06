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

联合案可在 `rail_config` 内选填正的 `shared_power`（等效牵引 kN）启用共供电时序。旧台架和未填该字段的联合案继续按整秒 `rail step` 办理，线层不接受任何时序字段。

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
| `rail schedule` | 仅共供电联合案。`order_id`、`delta` 双侧有向 m。只读查询，不写事实、不占段号、不改版本 |
| `rail step` | 共供电联合案须另填 `schedule` 时序串；其余台架为 `order_id`、`segment`、`delta` 双侧有向 m |
| `rail interrupt` | 同 `rail step`，共供电案另填 `cut_time` 断电时刻 s（0 至 1，可落在时隙内部）、`actual` 双侧有向 m 或整对 `null`、证据 |
| `rail locate` | `generation`、`position` 双侧位置 m、`repaired` 修复布尔值、证据 |
| `rail align` | 同 `rail step`，另有 `generation` |
| `rail resume` | `order_id` |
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

### 共供电一秒时序

仅当选填了 `shared_power` 的联合案启用。把一秒划成四个 0.25 s 等长时隙，时序串 `L:abcd;R:efgh` 的每位取 0、1、2，表示该侧在该时隙停住或以 1、2 m/s 沿行程方向匀速走；四段位移之和必须正好等于请求的双侧 `delta`（故 `delta` 须为 0.25 m 的整数倍且单侧不超过 2 m）。`rail schedule` 枚举全部可办时序并逐时隙复核轨界、闭区间慢区、双侧偏差、单驱额定与共供电上限，回执给出每条时序的逐隙牵引、合计峰值 `peak_power` 和 `correction_window`（两侧位置不一致的时隙总长，即随机断电后需要落后侧纠偏的时间窗）。

排序依据是先最小化 `correction_window`、再最小化 `peak_power`，因此默认推荐断电后最不容易留下偏斜的时序；班组若要优先压低供电峰值，可改报同一回执里另一条合格时序。每个时隙把通电侧牵引需求相加，任一隙超过 `shared_power` 即不可办；停车侧不计牵引。反力和湿重按本段起步时刻冻结，水拍后的新分区存水会改变下一段的牵引底数。若起步已偏斜，途中任一时隙的偏差不得超过起步值，同时仍受 `skew_limit` 约束。

共供电案的普通整秒 `rail step` 必须带具名 `schedule`，否则以 `SCHEDULE_REQUIRED` 拒绝，不能绕过共供电限制；报送时按提交时工况重新核定该时序，旧时序不会被暗中替换。`rail interrupt` 必带 `cut_time`，实际位置取所选时序截至该时刻走过的前缀路程；若同时申报了与该前缀不相容的 `actual`，整笔以 `ACTUAL_PREFIX_CONFLICT` 拒绝，位置、段号和事故都不变。成功断电回执按具名证据和时序身份幂等重放，不会多走一段或另开一代事故。


热伸长为 `ℓα(θ − θ₀)`，张力为 `max(0, T₀ − KΔℓ)`；已知正张力时挠度为 `(B + qV)/T`。水拍先加 `雨量 × 面积`，以峰值挠度限制排入沟槽的水量，取 `min(积水, max(0, C − βd峰))`；峰值未知时本区出流为零。沟槽先按正常出流能力排出，再对剩余水量削减超容量部分并记溢流。期初量加累计外部来水等于当前库存加正常出流、溢流及抽排。

示范首雨一区入水 8 L，峰值 1 m，区出流 2 L，区尾存 6 L，沟槽出 1 L 留 1 L。第二雨后累计 24 L，分配为 `66/5 + 6 + 1 + 2 + 9/5` L。干态 45 °C 时伸长 `1/4` m，张力 `15/2` kN/m，挠度 `4/15` m。40 °C 时张力恰为最低值 `8` kN/m。两区干态各 6 kN，3 m/s 时两锁各需 15 kN，4 m/s 时各需 22 kN。

首版范围边界包括多跨共享轨道、轮缘磨耗与寿命、方向性阵风、膜材长期蠕变、分区水路改道、冻融堵沟、锁座疲劳和含误差的位置观测融合。
