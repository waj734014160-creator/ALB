# ALB 0.4 模块分类与接口架构

参考来源：`ALB/api/`、`ALB/contracts/`、`ALB/dynamics/`、
  `tests/validation/test_import_boundaries.py`。

## 核心原则

1. 包根是面向用户的窄 facade；领域 namespace 是严格 DTO 和研究扩展边界。
2. 配置、构建、计算、分析、提交历史和写盘是独立职责。
3. 数值公式和有效结果由冻结参考保护；接口重构不得替换已验证核心算法。算法
   变化必须单独立项并冻结变更前后两侧参考。
4. `Signal`、隐式 `lead_loop`、旧工厂和兼容 adapter 不进入任何运行时路径。
5. 单位制、控制模式、阀类型、spool 和挂载拓扑必须显式，禁止运行时猜测。
6. 所有公开结果不可变；读取属性不得触发计算或提交。
7. runtime 复用应选择最小机制：禁止仅为改变继承形式而创建逐方法转发壳。
   无状态薄 mixin 可以把 DTO 生命周期叠加到既有求解器，但不得复制数值方法
   或新增第二份状态来源；是否保留以行为回归而非结构检查决定。

mixed-film runtime 直接使用量纲或无量纲 `FilmSystem` 的数值实现，并以薄
生命周期 mixin 发布 DTO 和不可变结果。它不再维护 `_film_solver` 代理，也不
重复转发 `solve()`、`calc_capacity()`、`save()` 等原生方法。量纲、带节流器
量纲和无量纲三条路径由冻结数值参考逐元素检查。

正反轨迹的 K/C 频域识别共用 `ALB/core/numerics/identification.py` 中的纯数值
实现。`dynamics.identification.recognize_kc` 保留既有入口；热记忆训练审计直接
依赖该核心模块，不跨层导入 `dynamics`。FFT归一化、最近频点选择、矩阵求逆及
阻尼换算沿用原数值流程；分层门禁仍禁止 `surrogate → dynamics`。

## 用户 facade

```text
strict JSON5 / BearingConfig
             ↓
        build_bearing
             ↓
 Bearing.calculate(...) ──→ immutable BearingResult
             ├────────────→ isolated BearingAnalysis
             └────────────→ explicit reset()

SimulationConfig / JSON5
             ↓
       build_simulation
             ↓
RotorBearingSimulation.run() → immutable SimulationResult
```

`Bearing.calculate()` 为 keyword-only，`velocity` 默认为 `(0, 0)`，`time`
必须显式给出并按 `time_step` 前进。`external_spool` 必须提供归一化
`spool=(sx, sy)`；其他模式禁止 spool。

facade 不公开 `init()`、可变 `.pads/.controller/.valve`、`.signal` 或旧
save fallback。`reset()` 通过重新构建内部 runtime 开启同配置的新会话。

## 领域生命周期

高级代码可以直接使用 `BearingInput`、`DirectSpoolBearingInput` 和正式
bearing runtime 的 `input/evaluate/output/step`。其职责固定为：

```text
input(dto) → validate and latch
evaluate() → exactly one calculation
output() → read completed immutable snapshot
step(dto) → input + evaluate + output
```

公开协议不要求用户初始化。组合所有者需要重新开始子会话时调用私有 reset
hook 或创建新 runtime。失败状态是终止性的；failure snapshot 不泄漏原异常
路径、配置正文或凭据。

`MultiPad` 和 `GasFilmRuntime` 与 active、liquid-film、harmonic 和 surrogate
使用同一生命周期。`MultiPad.evaluate()` 每步只推进每个子瓦一次并发布汇总力，
不默认积累历史。

## 数值分析边界

`EquilibriumSolver(bearing).solve()` 是可由用户和内部模块直接构造的静平衡
模型，使用独立静态 runtime 会话和专用阻尼 Newton 算法；
`bearing.analysis.find_equilibrium()` 只转发到同一模型；
液膜轴承与内部控制或不受控的主动润滑轴承共用这一实现，主动润滑静态试探会
在每次评估前复位静态伺服阀；`external_spool` 不在此入口中隐式推断；
`dynamic_coefficients()` 从一个 `EllipseTrajectory` 生成独立正反涡动并调用
复数识别；`harmonic_linearize()` 直接计算压力方程导数和已验证的节流耦合。
热耦合路径由 `systems/alb/linearization.py` 组织独立基态求解，解析方程及
严格互补基态位于 `physics/thermal/_harmonic_equations.py` 和
`_harmonic_base.py`。它按热惯性开关求解复频域系统，公开 K/C/G 和失败证据。
热源位置从当前 `flow_info` 取得；不依赖临时诊断脚本或内置固定频率系数。
空间方向使用 `orientation_rad`，时间相位使用 `phase`，两者不可混用。任何
内层或轨迹样本不收敛时均不发布分析结果。动态系数的时间网格必须均匀并使目标
频率命中非 DC FFT bin；正反涡动复位移矩阵必须有限、满秩且条件数受限。精确
零载荷不属于既有相对残差静平衡算法的输入域。

公开分析 facade 可以改变参数命名和结果组织，但内部算法变化受 ADR-0007
约束。0.4.1 不包含可倾瓦轴承实现。

## 配置边界

所有可运行配置文档采用：

```json5
{
  schema_version: "0.4.0",
  kind: "bearing",
  includes: ["profiles/base.json5"],
  spec: { /* current document overrides last */ }
}
```

include 按声明顺序深度合并 mapping；数组和标量整体替换；显式 `null` 是最终值。
路径必须是 UTF-8 相对路径且不得逃逸最外层配置目录。循环、重复路径、跨 kind
引用、未知字段和跨字段不一致立即抛出 `ConfigurationError`。

资源路径始终相对最外层可运行文档解析。`BearingConfig` 只保存不可变快照；
override/sweep 不原地修改，且必须重新完成 schema 与跨字段校验。

`get_configuration_schema(kind)` 从同一份 `_config_fields.py` 返回可独立编辑的
JSON 字段说明，包含类型、单位、适用范围、默认值、候选值和约束；
`has_default` 区分没有默认值与显式 null。编辑器不另建第二套物理字段定义。
`read_configuration_document(path)` 只读展开 bearing/simulation 文档及 include，
保留请求的 spec，不构造数值模型或触发控制周期步长调整。返回的绝对 `source`
和 `resource_root` 是编辑器元数据，导出原生文档时必须去除；完整语义校验仍由
正式配置构造器负责。输出采集策略和停止回调属于程序化执行选项，不新增原生
JSON5 物理配置字段，也不允许在配置中反序列化回调。

## 组合与提交

转子轴承仿真只接收构造期固定的 `BearingMount` 元组。每个 mount 固定
`BearingConfig`、节点以及可选 unit adapter/spool provider；运行期没有
`add_bearing()`。`RotorProtocol` 显式声明只读 `dt`。无 adapter 的 mount
使用全局步长；有 adapter 的 mount 使用转换后的 bearing-local 步长。根配置、
嵌套 `MultiPad` 以及物化控制器、阀和热组件必须与该 local 步长一致，不一致
在任何物理 runtime 创建前失败。

底层 coupling 按以下顺序推进：

```text
preflight → mutable execute → immutable candidate
          → atomic commit → publish → recorder → observer
```

提交前失败不发布半步；提交后 recorder/observer 异常不得把已提交物理状态
改写为无效。高层仿真不重试、不继续，但会从 ledger 和只读 output 取回该真实
提交。partial result 分别报告物理步骤、历史发布和 post-commit 完整性。
磁盘流只在临时快照 flush/fsync 并原子替换成功后发布 retained 状态；manifest
使用同一事务边界。simulation 对象是一次性会话，成功或失败后第二次
`run()` 都会明确拒绝；新会话必须构建新对象。

`RotorBearingSimulation.run(cancellation_requested=...)` 在初始化前和完整物理步
之间检查无参数布尔回调。静平衡、轨迹、动态系数和谐波分析在完整评估边界检查；
谐波频域线性求解一旦开始，作为一个不可截断单元完成。停止请求使用独立的
`OperationCancelled`，部分结果只保留已经完成的物理步、轨迹样本或平衡评估。
动态系数在反向轨迹中停止时可以保留完整正向和部分反向结果，不产生尚未识别
完成的 K/C。取消不改变物理提交原子性，仿真仍为一次性对象。

## 结果与副作用

`BearingResult`、`AnalysisResult` 和 `SimulationResult` 的数组只读。结果的
`write(path)` 是唯一面向用户的写盘入口，内部委托 artifact writer；数值模块
不决定路径。单轴承只保留 `latest_result`，分析结果包含完整采样点，仿真历史
由 `HistoryPolicy` 显式控制。

单液膜结果直接提供 `force`、`friction`、`pressure` 和 `film_thickness`：
量纲压力/膜厚为 Pa/m，无量纲压力/膜厚为 `p/ps`、`h/c`。多瓦和主动轴承的
各瓦场保存在 `pad_pressure` 和 `pad_film_thickness`，避免构造没有物理意义的
合成压力场。字段含义、单位和配置缺省值见
`docs/api/bearing_config_reference.md`。

### Workbench 可选采集与几何快照

`OutputCapturePolicy` 通过 `build_bearing(config, output_capture=policy)` 或
`SimulationConfig(output_capture=policy)` 显式开启；默认 `None` 不安装采集器，
保持既有数值路径和结果键。`Bearing.output_capture` 为只读属性，`reset()` 及
独立分析沿用同一策略，不修改物理配置。

| 策略或结果 | 实际契约 |
| --- | --- |
| `fields` | 非空、不重复的字段元组，可选 `pressure`、`film_thickness`、`temperature`、`viscosity`、`control_command`、`spool`、`thermal_t_eff`；默认全选 |
| `field_downsample` | `None` 默认只保留结束或取消安全边界的最终场；正整数还保留索引可整除的已提交场快照；单点 `calculate()` 总是返回所选场 |
| `telemetry_downsample` | 独立正整数间隔，默认1；最终安全状态也保留，不以试算次数作为时程索引 |
| 单轴承与分析 | `BearingResult.details.values['captured']` 保存单次快照；分析在自己的结果中保留对应场或带样本索引的采集映射 |
| 仿真 | `SimulationResult.captured` 为不可变 `ResultBundle` 元组，metadata 含 `step_index`、`time`、`final`；values 以 `mounts/mount_0` 等路径保存各挂载的 `pads`、`telemetry` 和 `unavailable` |
| 持久化 | `as_bundle()` 将非空 captured 转为 `step_00000000` 等索引映射，`write()` 保存数组资产；默认空元组不增加结果键 |

场快照随每块瓦保存 `values`、`coordinates`、`cells`、`unit`、
`coordinate_units` 和 `location='node'`。压力与膜厚使用求解器的真实节点及
单元连接；量纲值为 Pa/m，无量纲值为 `p/ps`、`h/c`，其原生坐标单位为
`rad` 和 `2z/L`。温度使用独立热网格，值为 degC，坐标为 m/m；黏度为 Pa*s，
附着于其原生液膜节点。连接保留原生局部自由度顺序，不保证是绘图多边形的
边界绕序；高阶中间节点不能丢弃，也不能把不同瓦拼成假定的均匀矩形网格。

控制指令和阀芯只来自真实已提交状态；试算缓存随 checkpoint 回退，ROS2 在
接受状态时先冻结场，后续 Jacobian 探测不会覆盖已提交快照。有效温度仅读取
运行时已发布且有限的 `thermal_t_eff` 或 `t_eff`，未发布时省略。遥测的
`units` 映射逐通道注明单位：控制指令/阀芯为 normalized，有效温度为 degC；
兼容 `unit` 在混合单位时为 mixed。缺失能力在 `unavailable` 说明，不补零或
触发额外求解。只读数组均与运行时分离，读取快照不推进控制器、阀或求解器。

采集快照保存在内存，与 `HistoryPolicy` 独立；普通历史的 ring_buffer 容量、
downsample 或 disk_stream 不会自动限制或流式保存 captured。长任务应显式
减少所选字段或降低采样频率，并在完成/取消后通过结果写盘。

`RossRotor.geometry_snapshot()` 返回独立、可 JSON 序列化的真实节点位置、轴段
端点及直径、已知盘质量/惯量和支承节点。长度为 m、质量为 kg、惯量为 kg*m^2。
缺失真实坐标时报错，ROSS 未保留的盘尺寸直接省略，不从质量反推绘图尺寸。
读取既不重建系统矩阵，也不推进或写盘；`rotor0()` 从 Excel 装配时也不再保存
材料文件。接口签名和字段说明见[根 API](api/public_api_reference.md)与
[Dynamics 参考](api/namespaces/dynamics.md)。

## 研究扩展

研究组件只能通过 typed component factory、build dependency、spool provider
和 observer 注入。配置文件不反序列化 Python 类或回调；运行后组件拓扑不可变。
领域 namespace 可以公开严格 DTO 和协议，但不得重新导出 0.3 兼容名称。

## 无兼容边界

0.4 wheel 中以下内容必须为零：

- `Signal` 与 `lead_loop` 消费者；
- `Legacy*Adapter`、`BearingBlock` 兼容族和旧 factories；
- 旧根导出、旧配置字段、宽松 materialize/envelope 用户入口；
- 旧 surrogate package、pickle scaler 运行时加载和兼容 CLI；
- 安装到 wheel 的 `tools/migrations`。

历史 ADR、refs、outputs 和机器证据可以提及旧名称；可执行源码与安装制品不可以。

## 稳定验证入口

```powershell
E:/Anaconda2023/envs/ALB/python.exe -m pytest -q
E:/Anaconda2023/envs/ALB/python.exe tools/validation/run_layered_mypy.py
```

以上是开发验证入口，应按改动范围选用。版本化验收工具必须与候选版本匹配，不能将 0.4.2 工具直接用于当前 0.4.7 HEAD。

发布验收必须从固定 SHA 建立 detached worktree，连续构建两个相同 wheel，
审计 wheel 内容、隔离安装并执行主仓库及声明外部消费者 smoke。
