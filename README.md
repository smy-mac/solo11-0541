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
| `rail lock`、`rail unlock` | 空对象 `{}` |
| `membrane temperature` | `observation`、`temperatures` 两区 °C 或逐区 `null`、证据 |
| `membrane observe-water` | 仅膜面台架。`observation`、`water` 两区库存 L、证据 |
| `membrane permit` | `permit_id`、`options` 两区各自的可选预张力增量列表、`total` 合计增量上限、`records` 两条等长分雨记录（每条为逐拍两区 mm 的序列）、`winds` 逐拍风速、`travel` 行程单 `{"target": 端点}` 或 `null` |
| `membrane install` | `permit_id`、`selection` 选定的两区增量（必须在签单可装档位内） |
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

## 试雨前张拉选档

联合案在试雨前可办理 `membrane permit` 张拉选档签单，签单与装档分开。签单只做离线试算，不装档、不把试算雨量记进水账；`membrane install` 凭有效签单装档并产生新的实际膜面帧，安装前的历史帧与水量分录全部保留。

签单面向一个未知分雨比例 `r ∈ [0, 1]`（含两个端点）：两条等长分雨记录按 `(1−r)·记录A + r·记录B` 逐拍混合，整轮每区每拍共用同一比例。班组一次给出两区各自的可选预张力增量和合计增量上限，档位在整轮试雨中不再切换。受理前提是联合案没有活动行程、端锁已释放、现有事故已处理完且两区膜温均已知。

每个候选档位都从同一期初对全部分雨比例给出结论。演算复用 `membrane` 的温度、张力与区出水公式、`storm` 的逐拍沟槽结算和 `rail` 的拍尾轮压与首段牵引公式：验算一拍后带着该拍留下的两区存水和沟存继续算下一拍。由于各量在相邻公式分支之间是比例 `r` 的有理线性函数，演算会把每个分支转折（区出水达到或脱离库存上限、沟槽开始溢流）和每条限值交点（最低张力、峰值与拍尾挠度、沟槽容量、拍尾轮压、首段驱动）精确求根并加入比例网格，再逐网格点校核；限值交点取等号可通过，违规一侧另补严格内点见证。只查两端、只补查中点，或把各拍最坏值拼成另一场雨，都不能作为签单依据。

- 有可装档位时签单回执列出每个档位在全区间保住的最低余量（张力、峰值、拍尾挠度、沟槽、轮压、双侧首段驱动），并按稳定默认依据给出推荐：先取可行侧中最低驱动余量最大者，并列时两侧皆可先行优先，再比沟槽余量与较小总增量。其他可装档位同样保留，班组希望先动另一侧时可直接选用。
- 没有可装档位时回执给出淘汰见证：首个失败比例、拍号、限值原因以及该拍可由台架公式复算的区出水与沟槽结算明细。
- 给了 `travel` 行程单时，雨后须至少有一侧的第一段（按慢速度单走 1 m）在全区间可行；试算在同一落账状态的独立副本上分别试两侧，先试的一段不会改变另一次的初态。
- 签单记录所依据的膜面帧版本和拍号。签单后若先报送一笔新的膜温或水拍，旧单依据失效，`membrane install` 以 `PERMIT_BASIS_STALE` 拒绝，旧单的预张力不可再改动，需重新签单。装档后重送同一安装请求只能取回原回执，不会重置膜面或水账；同一签单选别的档位按事实冲突拒绝。
- 装档后用已有的 `storm tick` 实报真实雨量，再从 `storm balance` 与实际 `rail step` 核对沟存和先行资格，不能从签单试算表代取实绩。实测雨量偏离试雨单时仍按真实雨量入账并照常触发原有闸门。提交的安装事实可由 `audit` 逐序重放。

## 精确计算和校核

单位时长为移动段 1 s、水拍 1 min。轨道慢区按闭区间相交判定，端点和额定等值可通过。各区湿重 `D + qV` 依分担比例形成左右反力，各侧再分到前后轮。移动驱动的需求为 `μR + k max(0, 有向领先量)`，停车侧需求为零。锁座按侧计算 `R + cu²`，移动使用独立的风限。

热伸长为 `ℓα(θ − θ₀)`，张力为 `max(0, T₀ − KΔℓ)`；已知正张力时挠度为 `(B + qV)/T`。水拍先加 `雨量 × 面积`，以峰值挠度限制排入沟槽的水量，取 `min(积水, max(0, C − βd峰))`；峰值未知时本区出流为零。沟槽先按正常出流能力排出，再对剩余水量削减超容量部分并记溢流。期初量加累计外部来水等于当前库存加正常出流、溢流及抽排。

示范首雨一区入水 8 L，峰值 1 m，区出流 2 L，区尾存 6 L，沟槽出 1 L 留 1 L。第二雨后累计 24 L，分配为 `66/5 + 6 + 1 + 2 + 9/5` L。干态 45 °C 时伸长 `1/4` m，张力 `15/2` kN/m，挠度 `4/15` m。40 °C 时张力恰为最低值 `8` kN/m。两区干态各 6 kN，3 m/s 时两锁各需 15 kN，4 m/s 时各需 22 kN。

首版范围边界包括多跨共享轨道、轮缘磨耗与寿命、方向性阵风、膜材长期蠕变、分区水路改道、冻融堵沟、锁座疲劳和含误差的位置观测融合。
