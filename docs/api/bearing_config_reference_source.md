# ALB 轴承配置字段参考

参考来源：`ALB/api/_config_fields.py`、`ALB/api/config.py`、`ALB/api/building.py` 和 `ALB/config/` 中的原生配置类。

配置可以直接传给 `ALB.BearingConfig(spec)`，也可以放在严格 0.4 JSON5
文档的 `spec` 节点下。字段名采用完整英文，不使用内部求解器的 `e`、`c`、
`ps`、`nx` 等缩写。未写字段时使用下表缺省值；这不是“自动猜测”，而是固定
的原生配置缺省值。

## 顶层字段

| 字段 | 类型/单位 | 是否必填 | 含义 |
| --- | --- | --- | --- |
| `family` | 字符串 | 是 | 轴承族：`liquid_film`、`active_lubricated`、`gas_film`、`multi_pad` 或 `surrogate`。 |
| `unit_system` | 字符串 | 是 | `dimensional` 表示量纲输入输出；`nondimensional` 表示无量纲输入输出。气膜当前只支持量纲制。 |
| `time_step` | s | 是 | 轴承局部时间步，必须为有限正数；热、阀等物理子模型使用同一时间步。PID/模糊 PID 控制器默认每步采样，声明 `control.control_period` 时按其整数倍采样。 |
| `node` | 非负整数或 `null` | 否 | 转子耦合节点。独立轴承计算可以为 `null`；仿真挂载节点由 `BearingMount.node` 明确给出。 |
| `film` | 映射 | 液膜/主动/气膜必填 | 液膜或气膜的几何、物性、网格和求解参数。 |
| `restrictors` | 映射或 `null` | 液膜可选、主动必填 | 液膜节流孔或主动轴承节流器。 |
| `thermal` | 映射或 `null` | 液膜/主动可选 | 热黏耦合参数；`null` 表示关闭热模型。 |
| `pads` | 列表 | 多瓦必填 | 子瓦配置或相对配置文件路径；至少包含一个子瓦。 |
| `model_package` | 映射 | 代理模型必填 | ALBNN 模型包路径、数据增强开关和推理对称性。 |
| `runtime` | 映射 | 代理模型可选 | 代理模型运行参数、固定阀芯或外部阀芯模式。 |

## 量纲液膜 `film`

下列缺省值来自 `HydConfig`。主动润滑轴承的单瓦也使用这些物理量；多瓦角度
由装配拓扑进一步确定。

| 字段 | 单位 | 缺省值 | 含义 |
| --- | --- | --- | --- |
| `eccentricity` | 1 | `0.0` | 初始偏心率 `e/c`，范围 `[0, 1)`。 |
| `attitude_angle_deg` | deg | `0` | 初始偏心方向角。 |
| `rotation_frequency_hz` | Hz | `50` | 轴颈转频，必须为正数。 |
| `start_angle_deg` | deg | `0` | 单个液膜区域的周向起始角。 |
| `arc_angle_deg` | deg | `360` | 液膜区域的周向角跨度，必须为正数。 |
| `axial_length_ratio` | 1 | `2` | 建模轴向长度与轴承长度的比值。 |
| `circumferential_elements` | 个 | `59` | 周向有限元数量，至少为 2。节点数为该值加 1。 |
| `axial_elements` | 个 | `39` | 轴向有限元数量，至少为 2。节点数为该值加 1。 |
| `mesh_type` | 字符串 | 不启用显式网格 | 显式压力-热同网格拓扑：`triangular` 或 `quadrilateral`；必须与 `element_order` 同时提供。 |
| `element_order` | 整数 | 不启用显式网格 | 显式压力-热基函数阶次：`1` 或 `2`；必须与 `mesh_type` 同时提供。 |
| `viscosity` | Pa·s | `0.0195` | 润滑油动力黏度。变量在内部统一命名为 `miu`。 |
| `clearance` | m | `8e-5` | 轴承径向间隙 `c`。 |
| `radius` | m | `0.04` | 轴颈半径。 |
| `length` | m | `0.06` | 轴承实际轴向长度。 |
| `supply_pressure` | Pa | `7e6` | 供油/参考压力，必须为正数。压力结果按此值量纲化。 |
| `density` | kg/m³ | `872` | 润滑油密度。 |
| `reynolds_boundary` | 布尔或字符串 | `true` | `true` 启用 Reynolds 空化边界；也可使用 `"half_reynold"`。 |
| `continuous_boundary` | 布尔 | `true` | 是否连接周向首尾边界。部分瓦通常由其原生配置改为 `false`。 |
| `ambient_pressure` | Pa | `0` | 环境边界压力。 |
| `solver_tolerance` | 1 | `1e-10` | 液膜非线性迭代的相对收敛容差，必须为正数。 |
| `max_iterations` | 次 | `120` | 液膜最大非线性迭代次数。 |
| `relaxation` | 1 | `0.8` | 固定迭代松弛因子。 |
| `vibration_enabled` | 布尔 | `false` | 是否包含挤压膜速度项。 |
| `x_velocity` | m/s | `null` | 初始轴心 x 方向速度；未给出时由输入样本提供。 |
| `y_velocity` | m/s | `null` | 初始轴心 y 方向速度；未给出时由输入样本提供。 |
| `whirl_ratio` | 1 | `1` | 涡动频率与轴颈转频之比。 |
| `solver` | 字符串 | `"newton"` | 求解器：`newton`、`gauss`、`lsq` 或 `skfem_newton`。 |
| `save_pressure` | 布尔 | `false` | 是否在原生持久化输出中保存压力；不影响 `BearingResult.pressure`。 |
| `save_thickness` | 布尔 | `false` | 是否在原生持久化输出中保存膜厚；不影响 `BearingResult.film_thickness`。 |
| `gauss_points` | 次 | `50` | Gauss 方法的迭代/积分点数量。 |
| `gauss_relaxation` | 1 | `1.2` | Gauss 方法松弛因子。 |
| `gauss_tolerance` | 1 | `1e-3` | Gauss 方法允许残差。 |
| `pad_bias_deg` | deg | `0` | 瓦块相对基准位置的角偏置。 |
| `adaptive_damping` | 布尔或映射 | `null` | 自适应松弛配置；`null` 表示使用固定 `relaxation`。 |

显式网格模式当前只用于量纲 `active_lubricated` 稳态热耦合，且要求
`solver: "skfem_newton"`、`continuous_boundary: false`、
`thermal.iter_method: "direct"` 和 `thermal.transient_enabled: false`。压力与温度
共享拓扑、阶次和自由度位置，三角 P1/P2 与四边形 Q1/Q2 均固定使用 8 阶积分；
不满足这些边界的配置在构建前直接拒绝。未填写两个显式字段时仍走原有 Q1
压力和三角 P1 热模型。供油孔如何耦合到这些自由度由
`restrictors.flow_projection` 独立控制，不能根据是否使用显式网格自动推断。

## 无量纲液膜 `film`

无量纲配置中的几何/网格字段与上表含义相同，但压力、膜厚、速度等为比值。
`scale_*` 字段只负责把无量纲结果换算为工程单位，不改变无量纲方程。

| 字段 | 单位 | 缺省值 | 含义 |
| --- | --- | --- | --- |
| `bearing_number` | 1 | `1.0` | 当前工况无量纲轴承数。 |
| `reference_bearing_number` | 1 | `null` | 参考轴承数；未给出时由原生模型按当前值处理。 |
| `length_ratio` | 1 | `1.0` | 轴承长度与轴颈半径之比。 |
| `arc_angle_deg` | deg | `360` | 液膜周向角跨度。 |
| `axial_length_ratio` | 1 | `2.0` | 建模轴向长度比。 |
| `circumferential_elements` | 个 | `59` | 周向有限元数量，至少为 2。 |
| `axial_elements` | 个 | `39` | 轴向有限元数量，至少为 2。 |
| `pad_bias_deg` | deg | `0.0` | 瓦块角偏置。 |
| `eccentricity` | 1 | `0.0` | 初始偏心率，范围 `[0, 1)`。 |
| `attitude_angle_deg` | deg | `0.0` | 初始偏心方向角。 |
| `reynolds_boundary` | 布尔或字符串 | `true` | Reynolds 空化边界开关。 |
| `continuous_boundary` | 布尔 | `true` | 周向首尾连续边界开关。 |
| `ambient_pressure` | `p/ps` | `0.0` | 无量纲环境压力。 |
| `solver_tolerance` | 1 | `1e-10` | 非线性迭代相对容差。 |
| `max_iterations` | 次 | `120` | 最大非线性迭代次数。 |
| `relaxation` | 1 | `0.8` | 固定迭代松弛因子。 |
| `x_velocity` | 1 | `0.0` | 无量纲轴心 x 速度。 |
| `y_velocity` | 1 | `0.0` | 无量纲轴心 y 速度。 |
| `whirl_ratio` | 1 | `1.0` | 涡动频率比。 |
| `x_center_velocity` | 1 | `0.0` | 无量纲移动坐标系 x 速度。 |
| `y_center_velocity` | 1 | `0.0` | 无量纲移动坐标系 y 速度。 |
| `scale_viscosity` | Pa·s | `1.0` | 结果量纲化使用的黏度。 |
| `scale_clearance` | m | `1.0` | 位移和膜厚量纲化使用的间隙。 |
| `scale_radius` | m | `1.0` | 结果量纲化使用的轴颈半径。 |
| `scale_length` | m | `null` | 结果量纲化使用的轴承长度。 |
| `scale_pressure` | Pa | `1.0` | 压力和承载力量纲化使用的压力尺度。 |
| `scale_density` | kg/m³ | `1.0` | 结果量纲化使用的密度。 |
| `scale_speed_rpm` | rpm | `null` | 结果量纲化使用的转速。 |
| `save_pressure` | 布尔 | `false` | 原生持久化压力开关。 |
| `save_thickness` | 布尔 | `false` | 原生持久化膜厚开关。 |
| `adaptive_damping` | 布尔或映射 | `null` | 自适应松弛配置。 |

## 气膜附加字段

气膜使用量纲液膜公共字段，并增加下列字段。气膜缺省 `solver` 为
`"skfem_newton"`，`ambient_pressure` 为 `1.0`。

| 字段 | 单位 | 缺省值 | 含义 |
| --- | --- | --- | --- |
| `ambient_pressure_pa` | Pa | `101325` | 绝对环境气压。 |
| `gas_frequency_ratio` | 1 | `1.0` | 气膜频率比系数。 |
| `foil_enabled` | 布尔 | `false` | 是否计算柔性箔片变形。 |
| `texture_enabled` | 布尔 | `false` | 是否启用表面织构。 |
| `texture_type` | 整数/名称 | `1` | 织构几何类型。 |
| `texture_depth` | m | `null` | 织构绝对深度。 |
| `texture_depth_ratio` | 1 | `null` | 织构深度与间隙之比；与绝对深度按模型规则选用。 |
| `texture_circumferential_fraction` | 1 | `0.0` | 周向织构覆盖比例。 |
| `texture_axial_fraction` | 1 | `0.0` | 轴向织构覆盖比例。 |
| `texture_start_theta_index` | 网格索引 | `1` | 织构开始的周向网格索引。 |
| `texture_start_axial_index` | 网格索引 | `1` | 织构开始的轴向网格索引。 |
| `foil_relaxation` | 1 | `0.5` | 箔片变形迭代松弛因子。 |
| `foil_tolerance` | 1 | `1e-6` | 箔片变形收敛容差。 |
| `foil_stiffness` | N/m³ | `null` | 箔片分布支撑刚度；未给出时由几何和材料推导。 |
| `foil_pitch` | m | `0.004572` | 箔片支撑周向节距。 |
| `foil_half_length` | m | `0.001717` | 箔片模型半长。 |
| `foil_thickness` | m | `0.00013` | 箔片厚度。 |
| `foil_young_modulus` | Pa | `2.1e11` | 箔片杨氏模量。 |
| `foil_poisson_ratio` | 1 | `0.3` | 箔片泊松比。 |

## 液膜节流孔 `restrictors`

`liquid_film` 可以把该节点设为 `null`，表示纯动压/静压膜而不附加节流孔。
存在节流孔时，`radius` 与 `flow_coefficient` 必须且只能提供一个。
该轴承族不接受主动轴承专用的 `flow_projection` 字段。

| 字段 | 单位 | 缺省值 | 含义 |
| --- | --- | --- | --- |
| `positions` | 无量纲坐标列表 | 必填 | 每个节流孔的 `(周向比例, 轴向比例)`。 |
| `radius` | m | 与 `flow_coefficient` 二选一 | 节流孔半径。 |
| `flow_coefficient` | 1 | 与 `radius` 二选一 | 已无量纲化的节流流量系数。 |
| `pressure` | Pa 或 `p/ps` | 使用液膜供压 | 节流孔供压。 |
| `discharge_coefficient` | 1 | `0.6` | 孔口流量系数。 |

## 主动润滑字段

主动轴承除 `film` 外还需要 `restrictors`、`tank`、`valve` 和 `control`。

- `restrictors.positions`：节流器位置列表。
- `restrictors.supply_pressure` / `tank_pressure`：Pa；量纲主动轴承缺省分别继承
  液膜供压和 `0`。
- `restrictors.flow_coefficient`：无量纲流量系数。
- `restrictors.orifice_diameter` / `orifice_length` / `valve_area`：m、m、m²，
  都必须为正数。
- `restrictors.discharge_coefficient`：孔口流量系数，缺省 `0.6`。
- `restrictors.flow_projection`：供油孔点流量到压力和温度自由度的投影方式，
  缺省为 `"nearest_node"`，把每个孔的全部流量装配到最近节点并保持历史结果；
  `"element_shape"` 在孔所在单元使用原生形函数。Q1、P1、P2、Q2 分别作用于
  4、3、6、9 个局部自由度。两种方式都守恒孔口总流量，且都仍是集中点源，
  不是有限孔径面源。
- 无量纲主动轴承还可使用 `base_flow_coefficient`、
  `spool_flow_coefficient` 和 `pressure_flow_coefficient`。
- `tank.x_range`、`z_range`：油腔在局部坐标中的范围；
  `depth_ratio`：油腔深度与间隙之比。
- `valve.model: second_order`：必须输入 `natural_frequency_hz`（Hz）和
  `damping_ratio`（1），可选 `delay`（s，缺省 `0`）。运行时使用
  `tw = 1 / (2*pi*natural_frequency_hz)` 保持既有二阶传递函数。
- `valve.model: static`：无记忆、单位增益阀，只允许 `model` 字段。
- `valve.model: transfer_function`：必须输入 `numerator` 和 `denominator`；
  两者都是按连续时间变量 `s` 降幂排列的有限实数多项式系数。分子包含完整
  增益及任何有理延迟近似，不再接受独立 `delay`。传递函数必须因果且 proper，
  即分子阶数不得高于分母阶数。
- `control.mode`：`pid`、`fuzzy_pid`、`uncontrolled` 或 `external_spool`。
  `pid` 模式的 `gains` 包含 `kp`、`ki`、`kd` 和 `feedforward`；
  `frequency_hz` 是增益归一化参考频率：微分增益除以 `2πf`，积分增益乘以
  `2πf`；实际采样周期由 `control_period` 或 `time_step` 决定。
  `sensor_angles_deg` 是两个传感器角度。
- `control.reference_position`：仅用于 `pid`，默认 `[0, 0]`。在传感器投影前，
  从两轴控制器输入中减去此固定参考位置。单位为控制器输入坐标；位移变换为单位阵、
  速度变换为零时，填入轴颈参考位移除以径向间隙，例如 `[x_ref/c, y_ref/c]`。
  指定被动静平衡位置为参考时，静止在该位置的零初始状态 PID 输出为零。
- `control.control_period`：可选控制器采样周期 `Ts`，单位与 `time_step` 相同
  （量纲轴承为 s），只用于 `pid` 和 `fuzzy_pid`，其他模式拒绝。缺省 `null`
  表示 `Ts = time_step`，与 0.4.5 逐步更新完全一致。设置后控制器只在每
  `m = Ts / time_step` 次求值时运行一次并保持指令，阀和液膜仍按 `time_step`
  推进；PID/模糊 PID 内部离散化也改用 `Ts`。独立轴承要求 `Ts / time_step`
  为整数（相对容差 `1e-9`），否则报 `ConfigurationError`；仿真中的自动步长
  调整见[仿真配置参考](simulation_config_reference.md)。采样按求值次数计数：
  独立调用 `Bearing.calculate()`、轨迹或动态系数网格时，只有相邻求值间隔为
  `time_step` 时 `Ts` 才有物理意义；静平衡和谐波分析的静态求值会重置控制器
  并重新开始采样相位。
- 模糊 PID 的 `error_range`、`delta_error_range`、`kp_range`、`ki_range`、
  `kd_range` 和 `rule_path` 分别定义输入/输出范围及规则文件。
- `transforms.displacement_to_control` 与 `velocity_to_control` 是从物理输入到
  控制器输入的显式比例；不提供时使用装配层固定缺省值。

## 热模型 `thermal`

| 字段 | 单位/类型 | 缺省值 | 含义 |
| --- | --- | --- | --- |
| `t_in` | °C | `40` | 入口油温。 |
| `t_ref` | °C | `null` | 黏温关系参考温度；未给出时使用模型参考值。 |
| `miu0` | Pa·s | `null` | 参考温度下黏度；未给出时继承液膜黏度。 |
| `beta` | 1/°C | `0.03` | 量纲黏温系数。 |
| `k_lub` | W/(m·K) | `0.0` | 润滑油导热系数。 |
| `cp_lub` | J/(kg·K) | `2000` | 润滑油比热。 |
| `max_delta_t` | °C | `80` | 允许的最大温升。 |
| `heat_partition` | 1 | `0.9` | 摩擦热进入润滑油的比例。 |
| `relax` | 1 | `0.5` | 热-流体外迭代松弛因子。 |
| `tol` | 1 | `1e-6` | 热迭代收敛容差。 |
| `max_iter` | 次 | `60` | 热迭代最大次数。 |
| `adaptive_damp` | 布尔或映射 | `null` | 热迭代自适应松弛配置。 |
| `miu_min` / `miu_max` | Pa·s | `1e-4` / `1.0` | 黏度截断下限和上限。 |
| `coupling` | 字符串 | `"full"` | 热-流体耦合模式。 |
| `t_supply` | °C | `null` | 供油温度；未给出时使用入口温度。 |
| `axial_side_bc` | 字符串 | `"inflow_fixed"` | 轴向侧边界条件。 |
| `axial_side_t` | °C | `null` | 轴向侧边界固定温度。 |
| `supg` | 布尔 | `true` | 是否使用 SUPG 稳定化。 |
| `delta_t_scale` | °C | `null` | 无量纲温升尺度。 |
| `beta_nondim` | 1 | `null` | 无量纲黏温系数。 |
| `t_ref_nondim` | 1 | `null` | 无量纲参考温度。 |
| `transient_enabled` | 布尔 | `false` | 是否启用热瞬态项；仅允许配合 `direct`。 |
| `iter_method` | 字符串 | `"direct"` | 热方程迭代方法；新配置应使用 `direct`。`newton` 和 `direct_then_newton` 仅为兼容保留，并计划在后续版本移除。 |
| `thermal_newton_max_iter` | 次 | `30` | 计划移除的准 Newton 路径最大次数。 |
| `thermal_newton_tol` | 1 | `null` | 计划移除的准 Newton 路径残差容差；未给出时使用 `tol`。 |
| `thermal_newton_damp` | 1 | `1.0` | 计划移除的准 Newton 路径初始阻尼。 |
| `thermal_newton_min_damp` | 1 | `0.001` | 计划移除的准 Newton 线搜索最小阻尼。 |
| `thermal_newton_line_search` | 布尔 | `false` | 是否为计划移除的准 Newton 路径启用残差递减线搜索。 |
| `miu_update` | 字符串 | `"linear"` | 黏度更新方式。 |
| `miu_update_max_ratio` | 1 | `null` | 单次黏度更新的最大比例。 |
| `heat_partition_steps` | 元组 | `null` | 分阶段热分配比例。 |

!!! warning "热 Newton 路径计划废弃"
    实际求解中，分离式准 Newton 路径的稳定性不及默认 `direct`。因此
    `newton` 与可能进入同一 fallback 的 `direct_then_newton` 只为现有配置保留，
    当前版本不发运行时弃用警告，但计划在后续版本通过明确迁移后移除。不要在新配置
    中使用这两个值；瞬态热求解继续只使用 `direct`。

`thermal.dt` 和内部 `args_nodim` 不属于公开字段：装配器分别从顶层
`time_step` 和 `unit_system` 唯一推导，用户不应重复填写。

### THD 收敛策略组 `convergence`

`null`（默认）保留原求解路径。字符串按以下顺序查找：环境变量
`ALB_CONVERGENCE_PROFILES` 指定的 JSON5 文件、仓库根目录
`paper_config/convergence.json5`。文件结构为 `{profiles: {名称: 策略组}}`；
文件或名称缺失时继续查下一来源，全部未找到则报错，格式错误直接报错。
安装包环境可通过该环境变量指定外部策略文件。

完整 mapping 包含下表五组字段，所有层级的未知键均报错。启用策略时，
`heat_partition_steps` 必须为 `null`，`iter_method` 必须为 `direct`。
每个阶段临时覆盖 `relax`、`tol`、`max_iter`、`miu_update_max_ratio`；
物理参数仍来自热配置。

| 组 | 字段与约束 |
| --- | --- |
| `pressure` | `null`，或 `{solver_tolerance: 正数, max_iterations: 正整数}`。只临时改变热耦合中的压力求解，异常时也恢复；等温求解不受影响。 |
| `outer` | 必填 `method: "picard" 或 "anderson"`、`relax > 0`、`tol > 0`、`max_iter >= 1`。可选 `depth >= 1`（默认 5）、`step_cap_ratio > 1`（默认 null）、`restart_on_cap`（默认 false）、`restart_growth > 1`（默认 null）。数值必须有限，整数和布尔严格区分。 |
| `init` | `{warm_start: 布尔值}`。仅复用同一瓦最近一次已收敛场，参与 checkpoint/restore，owner reset 清除。 |
| `fallback` | 列表，每项必须指定 `method`，其余只允许覆盖 outer 字段；未给出的字段继承主阶段。 |
| `diagnostics` | `{record_force: 布尔值, eccentricity_warning: 正数或null}`；警告阈值缺省 null。同一运行时对象超限仅警告一次，回退/重置不会重复警告。阈值提供诊断，不裁剪用户轨迹。 |

Picard 调用原外循环；Anderson 始终在对数黏度上调用共享 IQN-ILS，
按列数限制历史，并在残差增长或步长限幅时重启，再施加步长限幅和黏度上下限。
收敛仍要求未松弛黏度残差、压力和能量条件同时通过，力变化只作诊断。

回退从已访问的最小残差场开始，策略链失败后在该场重新求值并保留未收敛标记。
无回退的纯 Picard 保留原循环末场，以支持历史结果逐位复现。

`_last_thermal` 和结果的 `thermal_diagnostics` 包含
`strategy_profile`、`strategy_profile_sha256`、`strategy_stage`、
`strategy_stages`、`strategy_total_iterations`、`force_change_last`、
`eccentricity`、`eccentricity_over_limit`。SHA-256 对规范化的有效 mapping
进行 JSON 排序序列化，忽略注释和空白；内嵌 mapping 的名称记为 `inline`。
`force_change_last` 是本阶段最后两次力向量差的相对范数，
未启用记录或不足两次求值时为 null。总迭代数累加所有阶段；最优场重新求值记为零次更新。

```json5
thermal: {
    convergence: "thd_robust_v1",
    heat_partition_steps: null,
    iter_method: "direct",
    miu_update: "log",
    k_lub: 0.13,
    miu_max: 2.0,
}
```

```json5
convergence: {
    pressure: { solver_tolerance: 1e-10, max_iterations: 200 },
    outer: { method: "anderson", depth: 5, relax: 0.9, tol: 1e-4,
             max_iter: 100, step_cap_ratio: 1.2,
             restart_on_cap: true, restart_growth: 10.0 },
    init: { warm_start: true },
    fallback: [{ method: "picard", relax: 0.3, max_iter: 150 }],
    diagnostics: { record_force: true, eccentricity_warning: 0.9 },
}
```

## 代理模型 `model_package`

`use_augment` 只控制 sqrt(|x|) 特征增强，不处理坐标对称性。四瓦主动润滑
ALBNN（如 M35、M42）只在 `ex >= 0, ey >= 0` 象限采样训练，必须借助 C4
对称覆盖全平面；`symmetry` 决定是否这样做：

- `"c4"`：用 `ALBNNC4Canonical` 把偏心、速度和阀芯三组向量按同一个 90° 整数倍
  旋入第一象限，标量特征不变，推理后把 `fx, fy` 旋回调用坐标系。C4 只适用于
  四瓦、阀芯指令轴随瓦旋转的对称轴承；输入契约含 `sin_theta` 等随旋转变化的
  派生列时拒绝构建。
- `"none"`：直接使用原网络，与引入该字段前的构建器逐位一致；第一象限训练包
  在其他象限属于外推。
- 省略或 `null`：按 package `metadata.json` 的 `inference_symmetry` 声明解析，
  可写 `"none"`、`"c4"` 或历史映射 `{"name": "c4_canonical_quadrant", ...}`。
  未声明时，若输入 scaler 记录的 `ex`、`ey` 拟合最小值都不小于 0（第一象限
  训练），构建以 `BuildError` 失败并要求显式选择；其他未声明包保持原网络行为。

`c4_blend_ratio` 指定混合半宽占 90° 象限的比例，单位为 1；省略或 `null` 在解析为
C4 时使用 `0.15`，即象限角的 15%，对应 13.5° 半宽。带内按 C2 五次平滑阶跃
混合两侧旋转的力，带外保持原预测。`0` 逐位复现历史 C4 映射；非空值必须满足
`0 <= value < 0.5`，且仅可用于 C4。

显式 `symmetry` 覆盖 package 声明，与 `use_augment` 覆盖 metadata 的规则一致。
当前 M35/M42 package 没有声明且 manifest 锁定 metadata 摘要，因此配置中应写
`symmetry: "c4"`。

## 结果单位

- `BearingResult.force`：量纲轴承为 N；无量纲轴承为对应无量纲承载力。
- `BearingResult.friction`：有摩擦输出时为量纲/无量纲总摩擦力。
- `BearingResult.pressure`：量纲液膜为 Pa，无量纲液膜为 `p/ps`。
- `BearingResult.film_thickness`：量纲液膜为 m，无量纲液膜为 `h/c`。
- 多瓦和主动轴承不存在唯一的“总压力场”，因此各瓦压力和膜厚分别位于
  `result.details.values["pad_pressure"]` 和
  `result.details.values["pad_film_thickness"]`。
- 网格字段的二维形状和单位也记录在 `result.diagnostics` 中。
- 显式网格结果还记录 `mesh_type`、`element_order`、`integration_order`、
  `actual_element_count`、`pressure_dofs` 和 `temperature_dofs`。

## `SimulationConfig.loads`

每个载荷都是一个带 `type` 的普通映射。构造 `SimulationConfig` 时只校验一次
字段和值域并生成深度只读副本；`run()` 不再重复解释未知字段。

| `type` | 字段 | 单位/缺省值 | 含义 |
| --- | --- | --- | --- |
| `static` | `node` | 非负整数，必填 | 施加载荷的转子节点。 |
| `static` | `force` | N，长度 2，必填 | 固定 `[Fx, Fy]`，两个分量必须有限。 |
| `gravity` | `acceleration` | m/s²，缺省 `9.80665` | y 方向重力加速度；有限负值可显式反转方向。 |
| `unbalance` | `node` | 非负整数或非空整数序列，必填 | 不平衡激励节点。 |
| `unbalance` | `phase` | rad，缺省 `0` | 初始相位。 |
| `unbalance` | `t_max` | s，缺省 `1` | 斜坡/门控使用的正时间尺度。 |
| `unbalance` | `m` | kg，缺省 `0` | 等效不平衡质量。 |
| `unbalance` | `freq` | Hz，缺省 `0` | 激励频率。 |
| `unbalance` | `e` | m，缺省 `0` | 不平衡质量偏心半径。 |
| `unbalance` | `no_step` | 布尔，缺省 `false` | `true` 时用 `[0, t_max]` 线性斜坡代替阶跃启用。 |

程序化仿真的 `rotor` 必须满足 `ALB.contracts.RotorProtocol`。高级记录器和
observer 通过 `ALB.dynamics.CouplingRuntimeDependencies` 提供；该类型显式列出
`run_id`、`recorder`、`observers`、记录失败策略和 observer 失败策略，不使用
任意 `object` 容器。
