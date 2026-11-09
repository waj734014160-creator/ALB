# ALB 0.4.7 预测-校正分区耦合交付报告

- 分支：`claude/alb-0.4.7`，自 `origin/claude/alb-0.4.6` 末端 `51cce0b` 分出（见第 3 节第 1 条）。
- 第一个提交 `ad212c8 test: freeze pre-0.4.7 staggered paths of stateful bearings` 只做修改前参考冻结（参考在未修改的 `9432c06` 上生成），之后才开始功能修改。
- 第 1～3 节保留云端实现及调查记录；第 5～6 节补充 2026-10-21 的 Windows 本地验证，区分新执行结果与历史参考。
- **结论概要：** 新增可选积分器 `integrator="predictor_corrector"`，保持轴承黑箱（不求导、不拆模型），支持热模型和主动轴承；在线性、硬化、记忆解析算例及 `m = 1` 的采样主动解析算例上为二阶（staggered 一阶），`m > 1` 时受阀的一阶保持插值限制降为一阶（第 2.2 节）；刚性算例中 Aitken 与 IQN-ILS 在 4 次试算内收敛。staggered、ROS2 的同环境参考逐位不变。本地 M42、hb34 FEM 液膜、四瓦瞬态热模型和两种显式记忆代理的验证见第 6 节；hb34 的个别界面不收敛步保留为已知限制。

## 1. 改动清单

### 1.1 代码

| 文件 | 改动 |
| --- | --- |
| `ALB/dynamics/predictor_corrector.py`（新） | `PredictorCorrectorOptions`（第 2.5 节默认值，冻结 dataclass，`to_dict()` 含 `unused_in_pece`）；迭代更新 `FixedPointUpdate`（`none`/`constant`）、`AitkenRelaxation`、`IQNILSAccelerator`（QR 最小二乘，`|R_ii| < 1e-10 ‖r‖` 列丢弃，可选跨步复用）；试算适配器 `_BearingTrial`（`probe` 或 `checkpoint`，外部阀芯 `provider_checkpoint` 或 `held_per_step`）；耦合积分器 `PredictorCorrectorCouplingIntegrator`（第 2.2 节流程、Jacobi 更新、诊断计数）；`CouplingIterationWarning`、`CouplingIterationError`、`CouplingTrialError`。 |
| `ALB/dynamics/coupling.py` | `_RotorBearingStepRuntime` 接受 `integrator="predictor_corrector"` 与 `predictor_corrector_options`；新增 `_reset_predictor_corrector()`、`_advance_predictor_corrector()`，以及 `diagnostic_snapshot()` 中的 `predictor_corrector` 诊断。`_advance_staggered()` 与 ROS2 路径语句不变。 |
| `ALB/dynamics/rotor.py` | `RossRotor._propagate_trial(x0, force0, force1)`：与 `_propagate` 同一套公式（连续模型一阶保持精确离散，离散模型照搬 `_run_discrete`），不改动对象状态；`_propagate` 语句不变。 |
| `ALB/dynamics/ros2.py` | `INTEGRATORS` 增加 `"predictor_corrector"`，ROS2 代码不变。 |
| `ALB/core/checkpoint.py`（新） | 组件快照工具：`ComponentSnapshot`、`capture_components()`、`RuntimeCheckpoint(owner, components, children)`、`require_checkpoint_token()`。快照保存时变对象的属性字典，字典（递归到字典值）、列表、集合、数组原地恢复以保持共享引用一致；网格、FEM 组装对象、torch 模型只保留引用。 |
| `ALB/contracts/bearing.py`、`ALB/contracts/__init__.py` | 新契约 `CheckpointableRuntimeProtocol`（`checkpoint() -> object`、`restore(token) -> None`）。 |
| `ALB/physics/film/solver.py` | `FilmSystem._checkpoint_components()`：模型参数、压力迭代、节点场、膜厚模型、后处理、节流器缓冲与可选保存历史。 |
| `ALB/physics/bearing/solver.py` | 液膜混合 runtime 的 `checkpoint()`/`restore()`；`MultiPad.probe_force_supported`、`checkpoint()`/`restore()`（委托子瓦）。 |
| `ALB/physics/thermal/solver.py` | 热包装（量纲/无量纲、稳态/瞬态）的 `checkpoint()`/`restore()`：`_temperature_prev`、`_last_thermal`、热网格与后处理记录，以及内部液膜令牌。 |
| `ALB/physics/gas/runtime.py`、`ALB/surrogate/runtime.py` | 气膜与代理 runtime 的 `checkpoint()`/`restore()`（供多瓦委托）。 |
| `ALB/systems/alb/runtime.py` | 主动轴承 `ALB`/`NodimALB`/`ALBSV`/`NodimALBSV`：`probe_force_supported`、`checkpoint()`/`restore()`（控制器记忆、`_control_counter`、`_held_command`、阀状态与一阶保持输入记忆、节流器、各瓦令牌、生命周期；控制器自身实现协议时委托给控制器）。 |
| `ALB/api/simulation.py` | `SimulationConfig.integrator` 增加 `"predictor_corrector"`、新字段 `predictor_corrector`；转子 owner hook 与拓扑校验；文件配置 `time_grid.predictor_corrector`；只在新格式下向结果元数据和失败快照元数据（`build_failure_snapshot`）写入 `predictor_corrector_options`、`predictor_corrector_diagnostics`。 |
| `ALB/api/building.py` | `_predictor_corrector_support_issue()`：唯一拒绝 `multi_pad` 内的外部阀芯子瓦，写明配置路径。 |
| `ALB/api/_config_fields.py` | `SIMULATION_PREDICTOR_CORRECTOR_FIELDS`（10 个字段，配置参考分组 `time_grid_predictor_corrector`）。 |
| `ALB/api/errors.py`、`ALB/api/__init__.py`、`ALB/__init__.py`、`ALB/dynamics/__init__.py` | 根符号 `CouplingIterationWarning`（共 29 个），高级导出 `ALB.dynamics.PredictorCorrectorOptions`；`__version__ = "0.4.7"`。 |
| `pyproject.toml` | `version = "0.4.7"`。 |

### 1.2 测试与参考

| 文件 | 内容 |
| --- | --- |
| `tools/reference/generate_coupling_staggered_pre_0_4_7_reference.py`、`refs/coupling_staggered_pre_0_4_7_reference_v1.json/.npz` | 第一个提交在未修改的 `9432c06` 上冻结的 staggered 参考：小网格液膜 + 瞬态热、液膜 + 稳态热、带瞬态热瓦的主动 PID、含液膜/主动 PID/瞬态热子瓦的多瓦、确定性 provider 驱动的外部阀芯主动轴承；完整数组、最终结果快照数值字段和环境元数据。 |
| `tests/regression/api/test_coupling_staggered_pre_0_4_7_reference.py` | 上述 5 例精确相等。 |
| `tools/reference/generate_predictor_corrector_0_4_7_reference.py`、`refs/predictor_corrector_0_4_7_reference_v1.json/.npz` | 由完成后的实现（`a1eb59b`）生成的新行为参考：液膜 iterate、液膜 PECE、瞬态热液膜、采样主动 PID（`Ts = 3.5h`，IQN-ILS）、外部阀芯（held）、记忆解析轴承、硬化解析轴承（IQN-ILS）。 |
| `tests/regression/dynamics/test_predictor_corrector_0_4_7_reference.py` | 新行为参考 7 例精确相等（数组与诊断元数据）。 |
| `tests/unit/physics/test_bearing_checkpoint_0_4_7.py` | 存档/回退契约（89 项）：19 个族/替身（含开启压力/膜厚保存历史的液膜、`control_period` 为 3 步的主动 PID、无热 `ALBSV`）× {协议实现、3 次试算后回退与孪生对象逐位相同、A4 式 20 步序列每步插 2 次试算（输入幅值见第 3 节第 14 条）、失败试算后回退的生命周期}，以及令牌绑定、热包装不转发、`LinearSpoolProvider` 回退与 20 步孪生比较、多瓦子瓦缺协议拒绝、液膜失败试算回退、嵌套字典（历史列表字典、`defaultdict`、自引用字典）原地恢复、控制器自带协议时的委托；另有探测路径测试：无热液膜、气膜、固定阀芯代理、`ALBSV` 20 步每步 2 次探测与孪生对象逐位相同，带节流器液膜只有节流器记录不同。 |
| `tests/unit/dynamics/test_predictor_corrector_0_4_7.py` | 积分器核心（48 项）：选项校验、Aitken 两步得不动点、IQN-ILS 迭代次数 ≤ 维数 + 2、线性轴承对矩阵指数精确解（误差比约 4，staggered 约 2）、硬化轴承自收敛并与 ROS2/staggered 收敛到同一解、记忆轴承（ROS2 拒绝）、采样主动轴承控制器计数、刚性算例、求值计数、两个轴承的 Jacobi 试算与计数、不收敛 warn（与 PECE 逐位相同，即提交最后一次迭代）/raise（封存、运行时失效、诊断计入失败步）、试算失败回退与计数、非有限值、多瓦子瓦缺协议在 reset 时拒绝、离散转子、`_propagate_trial` 与 `_propagate` 逐位一致。 |
| `tests/unit/api/test_predictor_corrector_simulation_0_4_7.py` | 公开 API 层（30 项）：真实小网格瞬态热液膜运行与诊断字段、选项与拓扑校验（含路径）、文件配置解析、控制周期组合、默认/ROS2 元数据键集合不变、`write()`、失败封存与 `partial_result`、主动/外部阀芯/多瓦、带热主动 PID 与带热外部阀芯（可存档 provider）。 |
| `tests/_support/dynamics/memory_bearings.py`（新） | `MemoryAnalyticBearing`（刚度向偏心相关平衡值一阶松弛，指数衰减 + 输入梯形二阶推进，只在提交时更新，`probe_force=None`）和 `SampledActiveAnalyticBearing`（采样控制器 + 一阶阀，阀输入可选一阶保持或零阶保持）。 |
| `tests/_support/dynamics/analytic_bearings.py` | `LinearSpoolProvider` 实现存档协议并计数；新增 `OpaqueLinearSpoolProvider`（无协议，覆盖 held 情形）。 |
| `tests/_support/state_fingerprint.py`（新） | 递归状态指纹，用于核对存档覆盖是否完整。 |
| 版本相关测试 | `tests/unit/api/test_public_api_0_4.py`、`tests/unit/test_public_api.py`（另加 `CouplingIterationWarning`）、`tests/unit/api/test_simulation_time_step_0_4_1.py`、`tests/validation/test_optional_dependency_errors.py`、`tests/validation/test_release_0_4_1_gates.py`、`tests/validation/test_release_0_4_2_gates.py` 改为 0.4.7。 |
| 文档生成器计数 | `test_simulation_config_reference.py` 38 → 49 行（10 组），`test_namespace_reference.py` 11 → 12 导出。 |
| `tools/analysis/run_predictor_corrector_0_4_7_study.py`（新） | 复现第 2 节全部调查数字（`--sections linear hardening memory active stiff film thermal`）。 |

### 1.3 ADR、迁移说明与文档

- 新增 `docs/adr/0010-predictor-corrector-coupling-and-bearing-checkpoints.md`（算法、存档契约、与 ADR-0007 第 1/5/6 条和 ADR-0009 的关系、显式状态模型接入方式），同步 `docs/adr/README.md`。
- 新增 `docs/migrations/0.4.7.md`（版本边界、预测-校正格式、存档/回退协议、控制周期、结果元数据、数值参考、能力边界），`mkdocs.yml` 导航与 `README.md` 迁移列表加入 0.4.7。
- 当前版本标识：`docs/index.md`、`docs/site/concepts/public-api-policy.md`（29 个根符号）、`docs/current_state.md`、`docs/alb_package_overview.md`、`docs/interface_architecture.md`、`docs/project_overview.md`。
- 指南：`docs/site/guides/simulation.md`（“预测-校正积分器（0.4.7）”）、`docs/site/guides/configuration.md`（JSON5 示例）；索引：`docs/daily_maintenance/daily_doc_update_index.md`；`tools/README.md` 登记分析脚本。
- `docs/api/`：更新人工维护输入 `public_api_docs.json`（新示例 `simulation_predictor_corrector`）、`namespace_reference_docs.json`、`config_reference_docs.json`、`simulation_config_reference_source.md`，用 `tools/docs/` 四个生成器重新生成。
- 本报告加入 `mkdocs.yml` 的 `exclude_docs`。历史版本号（`docs/migrations/0.4.6.md`、ADR-0009、发布记录）与 `.github/workflows/` 未改动。

## 2. 调查结论（任务第五节）

本节数字由云端执行 `python tools/analysis/run_predictor_corrector_0_4_7_study.py` 得到（8 个部分共约 6.8 分钟，其中存档计时部分约 4.3 分钟；云端环境见第 5.1 节）。云端记录称数值结果与修复评审发现之前的一次运行逐位相同，只有耗时不同。解析算例使用 `tests/_support` 的单节点解析转子（质量 2 kg）和解析轴承；误差为终态相对误差。耗时在 4 核共享云容器上测得，只作相对比较。本次另保存 Windows 全部八部分的复跑结果，见第 5.3 节。

### 2.1 各轴承族（第 1 条）

“逐位契约”指“存档 → 任意次试算 → 回退 → 正常求值”与“直接正常求值”逐位相同；验证方式见第 5.3 节。

| 轴承族 / runtime | 试算方式 | 存档覆盖的状态 | 逐位契约 |
| --- | --- | --- | --- |
| `liquid_film` 无热（量纲/无量纲） | `probe_force` | 也实现协议（供多瓦委托）：模型参数、压力迭代、节点压力/膜厚/粘度比、膜厚模型、后处理、节流器缓冲、可选保存历史、生命周期与最新输出/结果/收敛状态 | 协议逐位满足；无节流器时探测路径 20 步每步 2 次探测与不探测时逐位相同。**带液膜节流器时**探测会向节流器滚动记录追加条目，只影响下一次提交求解首轮收敛判据的停止迭代次数，差异在求解容差内；在 20 步测试中提交力仍逐位相同，只有节流器记录不同（与 0.4.6 ROS2 相同，见第 3 节第 6 条） |
| `liquid_film` + 热（稳态、瞬态，量纲/无量纲） | 存档/回退 | `_temperature_prev`、`_last_thermal`、热网格与后处理记录、热配置；内部液膜令牌；生命周期 | 满足 |
| `gas_film` | `probe_force` | 也实现协议：膜模型、节点场、膜厚、箔片耦合、后处理缓存、可选保存历史、生命周期与最新输出/结果/收敛状态 | 满足 |
| `surrogate` 固定阀芯 | `probe_force` | 也实现协议：生命周期、最新输出/结果/收敛状态与待处理输入（模型本身无状态，torch 模型只保留引用） | 满足 |
| `surrogate` 外部阀芯、`ALBSV`/`NodimALBSV`（无热） | `probe_force`（带阀芯），阀芯见下 | 也实现协议：`ALBSV`/`NodimALBSV` 继承主动轴承的存档（见下一行，另含直接阀芯）；外部阀芯代理与固定阀芯代理相同 | 满足；探测路径 20 步每步 2 次探测与不探测时逐位相同（`ALBSV`） |
| `active_lubricated` `pid`/`fuzzy_pid`/`uncontrolled`（`ALB`/`NodimALB`，含带热瓦） | 存档/回退 | 控制器积分/差分记忆与结果记录、`_control_counter`、`_held_command`、控制开关、动态与静态伺服阀状态及一阶保持输入记忆与历史、阀连接的节流器、各瓦令牌、生命周期 | 满足 |
| `ALBSV`/`NodimALBSV` 带热瓦 | 存档/回退 | 同上，另含直接阀芯 | 满足 |
| `multi_pad` | 子瓦全部可探测时 `probe_force`，否则存档/回退 | 复合体生命周期与各子瓦令牌 | 满足；子瓦缺协议时以 `TypeError` 拒绝存档 |
| `multi_pad` 内外部阀芯子瓦 | — | — | **拒绝**（`ConfigurationError`，写明 `mounts[i].config.pads[j]` 路径）：复合体没有 spool provider |
| 外部阀芯 provider | 实现协议：每次试算用试算输入调用，与轴承一起回退（`provider_checkpoint`）；未实现：提交时采样一次，下一步试算保持（`held_per_step`，一阶） | `LinearSpoolProvider`：内部状态与计数 | 满足（测试替身） |

带热模型的主动轴承由“主动轴承存档 + 热子瓦存档”组合直接支持，已测试：`active_pid_thermal`、`external_spool_thermal`、`nondimensional_external_spool_thermal` 三族的契约测试，以及 API 层 `test_active_bearings_with_thermal_pads_run_through_checkpoints`（带热主动 PID 与带热外部阀芯 + 可存档 provider 经预测-校正运行，`trial_modes == ("checkpoint",)`）。元素矩阵和全局装配矩阵每次求解都从当前膜厚重建，属于求解器临时量，不存档；状态指纹核对显示除这类临时量外没有残余差异。

### 2.2 主动轴承黑箱内的阀（第 2 条）

采样主动解析轴承（刚度 3e4 N/m、阻尼 40 N·s/m、阀芯增益 200、控制增益 500、阀时间常数 5 ms），`Ts = 1 ms`，步长 2.5e-4 / 1.25e-4 / 6.25e-5 / 3.125e-5 s（`m > 1` 时 `m` = 4/8/16/32），`T = 0.1 s`，表中为相邻步长解之差的比值（≈4 为二阶，≈2 为一阶）：

| 阀输入保持方式 | `m` | 预测-校正（iterate） | staggered |
| --- | --- | --- | --- |
| 一阶保持插值（ALB 现有阀的做法） | 1 | 3.96、3.89 | 3.45、3.30 |
| 一阶保持插值 | > 1 | **1.81、1.94** | 2.27、2.30 |
| 零阶保持（指令在采样时刻跳变，步内保持） | 1 | 2.49、2.32 | 3.43、3.04 |
| 零阶保持 | > 1 | **4.00、4.00** | 2.25、2.23 |

- 不论迭代多少次，控制器都恰好每 `m` 次提交执行一次（单元测试按提交与试算分别计数验证）。
- `m = 1` 时控制器每步运行，相当于连续控制器的近似，一阶保持插值正确，预测-校正为二阶。
- `m > 1` 时，指令在采样时刻 `t_k` 跳变；一阶保持插值把跳变摊到 `[t_{k-1}, t_k]` 内（约提前半步），每个控制周期引入 `O(h)` 误差，阀芯通道降为一阶（比值约 1.8～1.9）。同一解析轴承改为零阶保持后恢复二阶（比值 4.00）；反过来，`m = 1` 时零阶保持本身是一阶近似，比值降为 2.3～2.5。staggered 在 `m = 1` 一阶保持时比值 3.3～3.5 偏离 2，属前渐近区（相邻差本身是预测-校正的 60～80 倍）。
- **建议（未实施）：** 对声明了 `control_period` 且 `m > 1` 的主动轴承，阀输入改为“采样时刻跳变、步内零阶保持”的离散方式（与真实 DAC 一致），`m = 1` 保持一阶保持插值。这会改变 0.4.6 staggered 与 ROS2 的控制周期数值，需要按 ADR-0007 第 6 条单独立项并冻结修改前参考。本次未修改阀离散方式。

### 2.3 热模型（第 3 条）

小网格瞬态热液膜（与 `tests/_support` 中的热液膜规格相同），`h = 2e-5 s`、10 步，单节点物理转子：

| 方案 | 每步试算次数（均值） | 最大迭代 | 相邻残差比（均值） | 每步耗时 | 相对 staggered |
| --- | --- | --- | --- | --- | --- |
| staggered | — | — | — | 0.164 s | 1.00 |
| iterate + Aitken（默认） | 3.1 | 4 | 0.024 | 0.615 s | 3.76 |
| iterate + `none` | 5.6 | 7 | 0.079 | 0.962 s | 5.88 |
| PECE | 1 | 1 | — | 0.292 s | 1.79 |

- 每次试算都从已提交状态把热场推进一次（后向欧拉，模型自身的时间离散），然后回退；提交时再推进一次。这是热模型自身的时间离散，与耦合精度无关；收敛后，提交时的轴颈输入与最后一次试算的输入只差界面容差量级。
- 全部步收敛，无不收敛步；iterate 的事后一致性残差最大 5.6e-7 N，PECE 为 1.26 N（合力约 79 N）。
- 10 步后轴承力：staggered `[0.300, 81.70]` N，iterate `[0.249, 79.31]` N，PECE `[0.249, 79.33]` N；起始瞬态中 staggered 的一步滞后误差约 3%。
- 存档与回退的代价（研究脚本 `checkpoint_cost` 部分，契约测试中的同一小网格 runtime）：主动 PID 在已提交 0 / 500 / 2000 步时存档 2.7 / 3.1 / 4.5 ms、每次回退 0.90 / 1.21 / 1.73 ms，单步求值 55～82 ms；瞬态热液膜在 200 / 500 步时存档 1.3 / 0.8 ms、回退 0.45 / 0.19 ms（第 0 步首次存档 9 ms），单步求值 148～199 ms。主动轴承的令牌复制控制器、阀和结果表等追加式历史，代价随已提交步数线性增长（存档约 0.9 µs/步、回退约 0.4 µs/步），整次运行的累计代价随步数二次增长；外推到 2.4 万步，每步（1 次存档 + 约 3 次回退）约增加 57 ms，约为该步求值代价的 18%，全程平均约一半。代价主要仍来自试算次数（见第 3 节第 17 条）。

无热小网格液膜（`h = 2e-5 s`、40 步，探测试算）：Aitken 每步 2.3 次试算、最大 4 次，耗时为 staggered 的 2.34 倍；`none` 4.8 次、最大 8 次，3.84 倍；PECE 1.60 倍。

### 2.4 收敛因子与稳定性（第 4 条）

收敛因子用 `relaxation="none"` 的相邻残差之比估计（`predictor_corrector_diagnostics["residual_ratio"]`）。解析算例统一取 `h = 1.25e-4` s、`T = 0.1 s`，理论值为 `c h/(2m) + k h²/(6m)`（`m = 2` kg）：

| 算例 | 估计的 ρ | 说明 |
| --- | --- | --- |
| 线性解析轴承（3e4 N/m，40 N·s/m） | 1.29e-3（理论 1.29e-3） | `none` 每步均值 2.03 次试算；默认 Aitken 2.00 次 |
| 硬化解析轴承 | 1.41e-3（最大 1.63e-3） | 刚度随偏心增大，`none` 均值 2.50 次 |
| 带记忆解析轴承（`tau = 5 ms`） | 1.31e-3（最大 1.34e-3） | `none` 均值 2.35 次 |
| 采样主动解析轴承（一阶保持，`m = 1` / `m = 8`） | 1.29e-3 / 1.29e-3 | 控制器采样不改变界面收敛因子；`none` 均值 2.47 / 2.53 次 |
| 小网格液膜（无热） | 0.091（最大 0.102） | |
| 小网格瞬态热液膜 | 0.079 | |
| 刚性阻尼算例 `c = 2000` N·s/m | 0.500（理论 `c h/(2m) + k h²/(6m)` = 0.5025） | |
| `c = 8000` | 理论 2.0025 | `none` 发散 |
| `c = 20000` | 理论 5.0025 | `none` 发散 |

刚性阻尼算例（`k = 3e4` N/m，`m = 2` kg，`h = 1e-3` s，`T = 0.05 s`，误差相对 `h = 1e-5` s 的 staggered 细步长解）：

| 方案 | `c = 2000`（ρ≈0.5） | `c = 8000`（ρ≈2） | `c = 20000`（ρ≈5） |
| --- | --- | --- | --- |
| `none` | 均值 10.8、最大 20 次（2 步达到上限，`warn` 提交） | 发散（`FloatingPointError`） | 发散（`FloatingPointError`） |
| `constant`（ω = 0.5） | 均值 6.3、最大 12 次 | 均值 10.1、最大 20 次（3 步不收敛） | 发散：前 40 步均不收敛并按 `warn` 提交（只警告一次），力逐步增大，第 41 步提交时力非有限（输出 DTO 校验 `ValueError`） |
| `aitken` | 均值 2.1、最大 4 次，ω ∈ [0.50, 0.67] | 均值 2.1、最大 4 次，ω ∈ [0.33, 0.50] | 均值 2.4、最大 4 次，ω ∈ [0.17, 0.50] |
| `iqn_ils` | 均值 3.1、最大 4 次 | 均值 3.1、最大 4 次 | 均值 3.4、最大 4 次 |
| PECE | 稳定，误差 2.6e-3（iterate 2.2e-3） | **失稳**（误差 2e46） | **失稳**（误差 3e90） |

Aitken 收敛到的 ω 与最优值 `1/(1+ρ)`（0.67、0.33、0.17）一致；收敛的方案误差相同（2.2e-3～2.4e-3，为 `h = 1e-3` 自身的时间离散误差）。结论：ρ < 1 时 PECE 稳定、`none` 可用但慢；ρ > 1 时 `none` 与 PECE 不可用，Aitken（默认）与 IQN-ILS 在 4 次试算内收敛。

### 2.5 与 ROS2、staggered 对比（第 5 条）

线性解析轴承（常刚度、常阻尼）+ 静载 + 不平衡，对比增广矩阵指数精确解，`T = 0.1 s`：

| 方案 | 1.25e-4 s | 6.25e-5 s | 3.125e-5 s | 误差比 | 每步求值次数 |
| --- | --- | --- | --- | --- | --- |
| staggered | 1.16e-1 | 5.67e-2 | 2.80e-2 | 2.05、2.02 | 1 |
| ROS2 | 3.61e-3 | 1.00e-3 | 2.63e-4 | 3.60、3.82 | 2 |
| 预测-校正 PECE | 5.89e-5 | 1.47e-5 | 3.66e-6 | 4.02、4.01 | 2 |
| 预测-校正 iterate（Aitken） | 5.84e-5 | 1.46e-5 | 3.65e-6 | 4.00、4.00 | 3.00 / 3.00 / 2.95（均值 2.00 / 2.00 / 1.95 次试算 + 1 次提交） |

硬化轴承（刚度随偏心增大），对 ROS2 细步长解（1.5625e-5 s）：

| 方案 | 2.5e-4 s | 1.25e-4 s | 6.25e-5 s | 自收敛比 |
| --- | --- | --- | --- | --- |
| staggered | 1.70 | 6.34e-1 | 2.72e-1 | 2.94（对参考的误差比 2.68、2.33，趋向一阶） |
| ROS2 | 2.31e-2 | 5.27e-3 | 1.20e-3 | 4.38 |
| 预测-校正 PECE | 4.81e-3 | 1.25e-3 | 3.68e-4 | 4.04 |
| 预测-校正 iterate | 4.72e-3 | 1.24e-3 | 3.67e-4 | 3.99 |

（最细一档的误差比低于 4，是因为 ROS2 参考自身的误差已不可忽略。）

带记忆的解析轴承（`tau = 5 ms`，ROS2 以 `ConfigurationError` 拒绝），对预测-校正细步长解（7.8125e-6 s）：iterate 5.34e-5 / 1.32e-5 / 3.14e-6（比 4.05、4.20），PECE 5.37e-5 / 1.32e-5 / 3.14e-6（比 4.07、4.21），staggered 1.58e-1 / 7.58e-2 / 3.72e-2（比 2.08、2.04），收敛到同一解。

同一步长下，预测-校正的误差比 staggered 小 2.5～4 个数量级；比 ROS2 在线性算例中小约 60～70 倍，在硬化算例中小 3～5 倍（受 ROS2 参考自身误差限制）。原因是转子线性部分为精确离散，误差只来自界面耦合。PECE 与 ROS2 每步求值次数相同且不需要 `J`；迭代版在线性、硬化、记忆算例中每步约 2 次试算 + 1 次提交（比 PECE 多约 1 次求值），换来界面残差到容差内。

## 3. 需要用户确认的事项（均已按默认方案实施）

1. **起点提交。** 任务指定起点 `9432c06`，但 `origin/claude/alb-0.4.6` 末端是 `51cce0b`（在 `9432c06` 之后只改 docstring 和文档，把 ROS2 标为功能不完善）。分支从 `51cce0b` 分出以保留该标记；修改前参考在未改动的 `9432c06` 上生成（两者 Python 运行代码相同）。
2. **格式名和选项。** 格式名 `"predictor_corrector"`；选项默认值与任务第 2.5 节完全相同；文件配置位置为 `spec.time_grid.predictor_corrector`，只能与该积分器同时出现，省略或 `null` 用全部默认值。
3. **PECE 下的迭代选项。** 选择“校验但忽略”：`mode="pece"` 时 `relaxation`、`omega`、`omega_bounds`、`iqn_reuse_steps`、`rtol`、`atol`、`max_iterations`、`on_nonconvergence` 仍校验，不起作用，`to_dict()["unused_in_pece"]` 列出这些字段，docstring 和迁移说明写明。另一方案是对非默认值报错。
4. **存档协议命名。** `ALB.contracts.CheckpointableRuntimeProtocol`（`checkpoint()`/`restore(token)`），令牌为不透明对象，只能回退到创建它的 runtime，可重复回退。另新增只读属性 `probe_force_supported`（`MultiPad` 与主动轴承），用于报告子瓦是否都可探测。主动轴承的控制器若自身实现 `checkpoint()`/`restore()`，存档委托给控制器，否则按组件快照保存控制器属性（含历史列表字典）。
5. **既不能探测也不能存档的 runtime。** 自定义 runtime 若既无可用 `probe_force` 也无协议，在 reset 时以 `TypeError` 拒绝（不是 `ConfigurationError`，因为在配置阶段无法看到自定义 runtime 的能力）；子瓦不支持存档的程序化复合体（多瓦、主动轴承）同样在 reset 时拒绝，而不是拖到第一步；随包族在配置阶段全部通过。ROS2 对此类 runtime 的行为不变。
6. **做不到逐位契约的情形。** 协议本身对全部随包族逐位满足。唯一例外在探测路径：带液膜节流器的无热液膜按任务要求用 `probe_force` 试算，探测会向节流器滚动记录追加条目，只影响下一次提交求解的停止迭代次数，差异在求解容差内（与 0.4.6 ROS2 相同；20 步测试中提交力仍逐位相同）。若需要逐位，可把这类液膜改走存档路径（代价约为一次令牌复制），请确认。
7. **未实现存档的 provider。** 与 ROS2 相同，提交时采样一次，下一步试算保持，阀芯通道一阶；诊断中记为 `spool_trials: "held_per_step"`，docstring 与迁移说明已写明。
8. **阀指令插值。** 见第 2.2 节建议：`m > 1` 时改为采样时刻跳变的零阶保持可恢复二阶，但会改变既有控制周期数值，需单独立项。本次未改。
9. **离散转子输出。** 预测-校正支持离散 `RossRotor`；其 `results()`/`result_uxy()` 输出与提交状态对齐，而 staggered 离散路径输出上一步状态。已写入迁移说明。
10. **外部载荷日志。** 与 ROS2 相同，步进中的外部载荷用不写日志的 `force_at`，`UnbalancedExcitation.results` 只记录 reset 时 `t0` 的初始载荷（staggered 每步记录）。
11. **IQN-ILS 细节。** `iqn_reuse_steps > 0` 时，前几步的列只在本步 `k >= 1` 时并入最小二乘（`k = 0` 仍用 `omega` 松弛），与任务公式的 `k = 0` 行一致；最小二乘最多保留界面维数个最新列；所有列都被丢弃时退回 `omega` 松弛。列丢弃阈值按任务公式取 `1e-10 ‖r^k‖`；代码评审指出该阈值随残差趋零，收敛末段可能保留近似相关的列，可改为相对 `max|R_ii|` 的阈值。本次按任务公式实现，未改。
12. **警告与异常的位置。** `CouplingIterationWarning` 定义在 `ALB/dynamics/predictor_corrector.py`，由 `ALB.api.errors` 再导出为根符号（与 `TimeStepAdjustedWarning` 不同，后者定义在 `ALB.api.errors`），以免 `ALB.dynamics` 依赖 `ALB.api`。`CouplingIterationError`、`CouplingTrialError` 不进入公开 API，`run()` 把它们包装为 `SimulationError`。
13. **参考生成脚本依赖测试替身。** `tools/reference/generate_predictor_corrector_0_4_7_reference.py` 从 `tests/_support` 导入解析转子与记忆轴承，并复用 0.4.6 ROS2 生成脚本中的解析对象，以保证参考与单元测试使用同一模型。
14. **A4 测试输入幅值。** 契约测试中 A4 式序列对全部 19 个族/替身均为 20 步；`nondimensional_external_spool_thermal` 使用 0.4 倍输入幅值，因为原幅值下该小网格无量纲瞬态热模型在不插入任何试算时也在第 6 个输入（步序号 5）热迭代不收敛，属模型自身问题，与存档无关。
15. **分层 mypy。** 未改动发布门禁基线 `tools/validation/mypy_layer_baseline_0_4.json`（在 0.4.6 起点已过期）；本次的精确增量见第 5.4 节。
16. **发布动作。** 未打 tag，未写发布验收记录，未修改 `.github/workflows/`。是否把 0.4.7 分支纳入文档自动发布、是否做正式发布验收，由用户决定。
17. **存档代价随运行长度增长。** 通用组件快照复制追加式历史（阀的 `ts`/`u`/`yout`/`xout`、控制器结果表、液膜结果表、节流器记录、可选保存历史），单次存档/回退为 O(已提交步数)。本次保持“完整复制”以确保逐位契约，未做按长度截断的优化（需要逐类确认哪些历史只追加）。若长时程运行中成为瓶颈，可作为后续优化立项。

## 4. 本地核对方法

- M42 准稳态代理：`SimulationConfig(integrator="predictor_corrector", ...)`，使用 Aitken；每转 400 步与 staggered 细步长解或 ROS2（每 20 步重算 `J`）比较幅值误差，同时查看 `predictor_corrector_diagnostics` 的 `iterations_per_step` 与 `nonconverged_steps`。本地复核为与 0.4.6 对齐而保留零初态、固定 60 转；不把末圈幅值当作已收敛的稳态幅值。
- hb34 FEM 液膜：关注 `nonconverged_steps`、`max_final_residual` 与 `residual_ratio.max`。若力在网格尺度上的跳变导致迭代来回振荡，可先确认 `rtol` 不小于求解器容差，再比较 `"iqn_ils"`；不收敛步在 `warn` 下提交最后一次迭代并只警告一次。
- 热模型与本地热记忆/LSTM 代理：按 ADR-0010“显式状态模型的接入方式”实现 `checkpoint()`/`restore()` 后可直接使用；建议先用 `tests/unit/physics/test_bearing_checkpoint_0_4_7.py` 的三类契约测试（3 次试算后回退与孪生对象逐位相同、A4 式序列、失败试算后回退）核对实现。
- 跨平台复核参考：把本分支的 `tools/reference/generate_coupling_staggered_pre_0_4_7_reference.py` 复制到 `9432c06` 的检出中，用 `--json <file> --npz <file>` 生成本地修改前参考，在本分支用 `generate_predictor_corrector_0_4_7_reference.py` 生成新行为参考，分别设置 `ALB_COUPLING_STAGGERED_PRE_0_4_7_NPZ`/`_JSON` 与 `ALB_PREDICTOR_CORRECTOR_0_4_7_NPZ`/`_JSON` 运行回归测试；仓库中提交的参考不重新生成。

## 5. 测试实际执行结果

### 5.1 版本与环境

2026-10-21 在独立工作树 `C:/Users/73401/.codex/worktrees/alb-047-validation/ALB_MAIN`
接手云端末端 `583fbe5cf575a3d1315cbbf3d939f3dd61d493ee`，
分支为 `codex/alb-0.4.7-validation`。对照基线为未修改的 0.4.6
`51cce0bc37b168c1bbb63ebe7fde1485ddf5856d`，二者使用同一 Python 环境。

| 项目 | Windows 本地 | 云端冻结参考记录 |
| --- | --- | --- |
| Python | 3.10.17 | 3.10.20 |
| NumPy / SciPy | 1.24.3 / 1.10.1 | 1.24.3 / 1.10.1 |
| python-control / Slycot | 0.10.2 / 0.6.1 | 0.10.2 / 0.7.1 |
| ROSS / scikit-fem | 1.4.2 / 12.0.1 | 1.4.2 / 12.0.1 |
| PyTorch | 2.11.0+cu128，验证使用 CPU | 不以本地耗时推断云端耗时 |
| pytest / mypy | 9.0.3 / 2.3.0 | 不作为本地结果使用 |

本地 Python 为 `E:/Anaconda2023/envs/ALB/python.exe`，数值库线程数设为 1。
下文 `EVIDENCE` 指工作树下的 `outputs/alb_0_4_7_validation_20261021/`。
原始日志、JUnit XML、本地参考、源码及模型哈希均保留。精简机器记录见
`docs/migrations/0.4.7_local_validation.json`。

### 5.2 全量 pytest 与本地参考

首次直接使用仓库 Linux 冻结参考时，0.4.6 为
`18 failed, 748 passed, 4 skipped, 13 errors`，0.4.7 为
`30 failed, 915 passed, 4 skipped, 13 errors`。失败分为跨平台逐位参考差异、
独立工作树缺少兄弟项目，以及已迁移的论文脚本路径；没有据此放宽数值断言。

按已有跨平台机制建立本地参考：

- `default046`、`ros2046`、`staggered_pre047` 均在未修改的 `51cce0b`
  上生成；最后一项仅把新版本的参考生成入口复制到基线，未复制 `ALB/` 实现。
- `pc047` 在尚未进行本地修订的 `583fbe5` 上生成。
- 八个 JSON/NPZ 写入 `EVIDENCE/local_refs/`，通过既有
  `ALB_COUPLING_DEFAULT_PATH_0_4_6_*`、`ALB_ROS2_CONTROL_PERIOD_0_4_6_*`、
  `ALB_COUPLING_STAGGERED_PRE_0_4_7_*`、`ALB_PREDICTOR_CORRECTOR_0_4_7_*`
  环境变量指定。`refs/` 原文件未改，仍使用精确相等断言。
- 工作树父目录的兄弟项目链接指向现有项目；没有复制或修改其数值源码。

本地参考与依赖恢复后，基线为 `769 passed, 1 failed, 13 skipped`，
0.4.7 为 `948 passed, 1 failed, 13 skipped`，均另有 10 个 subtest 通过。
唯一失败是外部消费者清单与历史重放范围问题，处理如下：

1. 论文迁移清单的 5 条旧 `task/paper_2_5_2/` 路径更新到已核实的
   `task/第3章_静动特性分析/3.3.2_节流参数对动力系数/`；
   清单修改前副本保存在 `EVIDENCE/paper_active_source_manifest.before.json`。
2. S0014/S0015 两个历史重放入口明确加载冻结 payload 并断言导入来源，
   不属于当前包的调用者。审计只对这两个精确路径及已审查 SHA-256 放行。
   任一字节变化必须重新审计，其余文件照常扫描。哈希不匹配、移除例外后
   旧 API 命中的两项反向检查均确认拒绝。

同步生成式 API 文档的源码行号后，最终复跑日志为
`EVIDENCE/full_verified.log`，完整结果由同名 XML 和机器记录给出。
最终退出码为0：**949 passed, 13 skipped, 63 warnings, 10 subtests passed**，
用时500.79 s，零失败、零错误。0.4.7新增的179项测试已全部执行通过。
13 项跳过均来自外部 `VALIDATION` 仍使用已移除的 ALB 0.1 命名空间；
沿用原测试的跳过逻辑，本次没有新增 skip 或删除测试。

复现全量测试时，先设置上述八个参考环境变量和三个数值库线程变量，再执行：

```powershell
& 'E:/Anaconda2023/envs/ALB/python.exe' -X utf8 -m pytest -q `
  -o faulthandler_timeout=180 --durations=15 `
  --junitxml=outputs/alb_0_4_7_validation_20261021/full_verified.xml
```

### 5.3 数值与状态契约

全量测试包括新增预测-校正解析收敛、PECE、松弛、不收敛策略、载荷、
控制周期及 provider 测试；全部随包族的存档/回退测试覆盖三次试算后回退、
逐步提交序列、异常后恢复。新旧参考分别检查新行为复现与旧默认路径不变。

本地另执行完整八部分调查：

```powershell
& 'E:/Anaconda2023/envs/ALB/python.exe' -X utf8 `
  tools/analysis/run_predictor_corrector_0_4_7_study.py `
  --output outputs/alb_0_4_7_validation_20261021/local_study.json
```

独立解析参考用于检验形式阶数；实际模型用于检查加载、状态契约、
同工况响应和界面迭代。本地调查与其他验证并行执行，耗时不用于
宣称相对云端或旧版本的性能提升。

八部分均完成。本地 iterate 线性误差比为 4.00073 / 4.00011，
硬化算例自收敛比为 3.98887，记忆算例误差比为 4.05235 / 4.20124。
控制采样 `m > 1`、阀芯一阶保持的误差比为 1.80892 / 1.93884，
再次确认该既有控制通道限制；未借此次升级修改控制器或阀的保持语义。

### 5.4 类型与文档

原始 0.4.6 和 `583fbe5` 的 mypy 结果完全相同：严格层各 1 条，
覆盖层各 367 条，按文件及错误码归一化后增量为零。本地在
`ALB/api/config.py` 为已经通过族名集合校验的值补上 `cast(str, family)`；
不改变值、配置规则或数值求解。

修正后严格层退出码为 0、诊断为 0；覆盖层为 366 条，唯一增量是上述
`arg-type` 减少 1 条，无新增诊断。完整命令、输出和归一化计数保存在
`mypy_final_results.json` 及 `mypy_final_*.log`。
仓库旧 `mypy_layer_baseline_0_4.json` 在 0.4.6 已过期，本次没有覆盖它，
因此不能把覆盖层描述为零错误或正式分层发布门禁通过。

四个生成文档 `--check` 与 `mkdocs build --strict` 均执行；最终日志为
`docs_final_checks.json` 和 `docs_final_check_*.log`。文档检查不替代上述数值检查。

## 6. 真实模型本地验证

详细脚本、配置、轨迹、日志和结论保存在论文工作区：
`task/第4章_轴承转子系统动力学/4.3.2_转子-AHB耦合数值计算/ALB0.4.7_预测校正真实模型核对/`。
该目录中的 `核对结论.md` 和 `verification_summary.json` 为入口。

### 6.1 M42 与完整 ROSS 转子

沿用 0.4.6 核对中的实际轴系 `elements.xls`、12/34 节点 M42、
3000 r/min、重力、不平衡量、零阀芯、C4 接缝平滑及零初态，运行 60 转。
比较固定物理时刻的末圈 100 点及一倍频椭圆半长轴；60 转仍有拍振，
不将其称为稳态精度验收。

默认容差的 1 转探针出现 66 个不收敛步；仅令 `rtol=1e-5` 后仍有 3 步。
M42 使用 float32 推理，近零界面力不能依赖默认 `atol=1e-6 N` 获得
连续可迭代的输出。本地正式三档采用显式 `rtol=1e-5, atol=0.01 N`，
包默认值不改，失败探针结果保留。

| 每转步数 | 总步数 | 节点12幅值 / μm | 节点34幅值 / μm | 平均试算次数 | 不收敛步 |
| --- | --- | --- | --- | --- | --- |
| 400 | 24,000 | 17.193561 | 21.139761 | 2.6164 | 0 |
| 800 | 48,000 | 17.193611 | 21.139816 | 1.8068 | 0 |
| 1600 | 96,000 | 17.193600 | 21.139806 | 1.0399 | 0 |

三个工况每步最多试算 4 次。400 步与既有 ROS2/staggered Richardson
平均估计相比，两节点幅值差为 0.00501% / 0.01052%，同一时刻最大位移差
0.00701 μm。400→800 与 800→1600 的最大轨迹差分别为
0.000397 / 0.000113 μm。三个工况均满足沿用的 0.2% 幅值比较判据。
外推参考本身两种格式的幅值差为 0.00830% / 0.01945%，因此不把该比较
解释为比参考不确定度更高的物理真值精度，也不据此单独认定神经模型的形式阶数。

### 6.2 hb34、瞬态热模型与显式记忆模型

使用真实 hb34 的 59×39 网格，以及 M0038 元数据中的完整四瓦 59×39
瞬态热配置。两种训练模型分别为 M0038 热记忆 MLP 与 M0043 热残差 LSTM。
每个模型执行 20 次正式提交，每步插入 3 次不同输入试算并回退；
输出、结果快照及物理内部状态或神经隐状态与未插入试算的孪生对象逐位相同。

两种神经模型通过本地验证适配器接入同一预测-校正 runtime。
适配器从原工作区按路径导入用户尚未提交的模型模块，没有复制实现或把实验接口
宣称为已发布 API。两者各运行完整转子 40 步（2 ms），无不收敛步，
隐状态历史长度均为 41（含初始提交），未随试算次数膨胀。

hb34 的 40 步 Aitken 短跑与半步长 80 步 IQN-ILS 复核均得到有限响应，
但各有 1 个不收敛步，最大最终残差分别为 0.1982 N / 0.2257 N。
`warn` 模式按设计记录警告并提交最后一次迭代；半步长及 IQN-ILS 没有消除该问题。
这与既有 hb34 网格尺度力不光滑的调查相符，但本轮没有单独证明唯一成因。
因此该案例只通过状态回退与可运行性检查，未通过“每一步界面均收敛”的判据。
未修改 Reynolds 求解、网格或放宽该工况容差以消除警告。

瞬态热模型完成40步、2 ms完整转子耦合，平均试算2.15次、最多5次，
零不收敛步，最大最终残差0.01003 N，事后一致性残差0.004562 N。
数据见同目录 `thermal/result.json` 与机器汇总。
验证脚本初次将普通函数传给阀芯 provider，被协议校验正确拒绝；
修正为 `input/evaluate/output` 原生接口后，从已验证的回退证据继续耦合阶段。

### 6.3 独立验证阶段的工作区与交付边界

在本节记录的独立验证阶段，原 `G:/ALB_PROJECTS/ALB_MAIN` 保持 `codex/alb-0.4.5`、`df7336f`；
已登记的 20 个未提交修改/新增文件 SHA-256 全部一致。
本地补充工作位于独立 `codex/alb-0.4.7-validation` 分支。
验证不改模型权重、冻结参考或原工作区的热记忆/LSTM 源码。
0.4.6 临时对照工作树的日志与参考证据复制校验后归档；
独立 0.4.7 工作树保留用于检查和继续开发；后续合并回原工作区的结果见第7节。

## 7. 合并回当前工作区后的验证（2026-10-21）

按用户要求将 `569dc34af7430777341bd30c6842ba3ee29b81dd` 快进合并到
`G:/ALB_PROJECTS/ALB_MAIN`。保留当前分支名 `codex/alb-0.4.5`，
实际包版本为 `0.4.7`。合并前 HEAD 为 `df7336f`。

### 7.1 未提交修改的保留

合并前重新登记4个已跟踪修改与18个未跟踪文件，包括两个 `.claude` 配置文件；
保存原始字节、SHA-256、Git补丁和恢复用stash。恢复后20个文件逐字节相同，
18个未跟踪文件仍未跟踪，用户原有修改保持未暂存。
两处需要合并的文件为：

- `docs/api/namespace_reference_docs.json`：合入0.4.7元数据，并逐项保留原8处本地元数据修改。
- `tests/unit/docs/test_namespace_reference.py`：导出数量由本地13调整为合并后的15
  （0.4.7分支原为12，加上本地3个热记忆导出）；测试正文其余内容与备份一致。

原始文件及清单位于 `outputs/alb_0_4_7_merge_20261021_020457/`。
其中 `preservation_manifest.json`、`preservation_verification.json` 和
`namespace_merge_check.json` 记录逐项证据。初次独立验证的58份日志与参考文件
已复制并校验到当前仓库 `outputs/alb_0_4_7_validation_20261021/`。

### 7.2 合并后的检查

本节验证对象为 `569dc34` 加当前保留的未提交代理模块、文档及测试。
全量pytest实际结果为 **1068通过、1失败、13跳过、64警告，另有10个子测试通过**，
耗时534.96秒；日志为 `full_merged.log`，JUnit为 `full_merged.xml`。
唯一失败是 `test_production_imports_obey_namespace_layers`：
原有未提交 `thermal_memory_training.py` 导入 `ALB.dynamics.identification`，
违反既定 `surrogate` 命名空间分层。使用合并前 `df7336f` 的源码和门禁，
叠加原始备份中的未提交文件，重新执行该门禁得到相同的唯一违规项。
相关训练源码SHA-256及门禁文件均与合并前相同，证据为
`premerge_import_audit.json`。该既有问题保持原状，不将此次全量结果记为全部通过。
13项跳过仍来自外部旧版VALIDATION导入布局。

严格层mypy退出码0、零诊断；4项生成文档检查及 `mkdocs build --strict` 均通过。
本次没有重新运行覆盖层mypy，不能将第5节的366条历史诊断视为此组合工作区的计数。

真实模型复测保存在论文核对目录的 `合并后核对_20261021/`，实际导入均来自
`G:/ALB_PROJECTS/ALB_MAIN/ALB`：

| 复测对象 | 检查与结果 |
| --- | --- |
| M42与完整ROSS转子 | 沿用已验收工况、步长及显式容差，运行前400步；101个采样时刻的时间、位移、速度、轴承力与原轨迹逐点相同，最大差0，零不收敛步 |
| M0038热记忆MLP | 20步、每步3次试算回退，状态与输出逐位相同；40步耦合零不收敛，提交历史长度41 |
| M0043热残差LSTM | 20步、每步3次试算回退，状态与输出逐位相同；40步耦合零不收敛，提交历史长度41 |

两个记忆模型的模型/源码哈希、契约结果及完整耦合诊断均与合并前一致。
复用已有验证适配器与已训练模型包，不改权重。此次合并未改已验证的数值求解代码；
第6节的168,000步M42、完整热模型及hb34结果继续作为详细证据，hb34的已知不收敛步仍保留。

合并后机器记录见 `docs/migrations/0.4.7_workspace_merge_verification.json`，
原始日志见上述合并输出目录。新增提交仅收录本节与状态/验证记录，
未收录原有未提交修改。

## 8. 训练审计的跨层依赖修复（2026-10-21）

按用户后续要求修复第7节的唯一失败。将无状态的正反轨迹K/C识别移入
`ALB/core/numerics/identification.py`，保留
`ALB.dynamics.identification.recognize_kc` 的参数、返回值与入口。
训练模块 `thermal_memory_training.py` 只将一行导入改为核心数值模块。
原分层门禁及允许依赖表不变，没有新增豁免。

新旧计算保持FFT归一化、最近频点选择、复数精度转换、样本截取、
矩阵求逆及阻尼换算顺序。修改前冻结了float32/float64、
127/128/513点、完整/截取窗口共12组结果；核心入口和原动力学入口
共24组H/K/C比较逐元素完全相同。新增6项解析测试独立检查交叉K/C，
以及训练入口的轴承力符号、丢弃暂态及移除末端重复点。
分层、冻结正反涡动参考和奇异矩阵拒绝检查一并复测，14项通过。

本轮开始时对22个既有修改/新增文件重新保存字节与SHA-256。
21个文件逐字节不变，训练模块仅发生上述一行导入变化，其余内容及换行字节不变；
所有原有未跟踪文件仍未跟踪，原有已跟踪修改仍未暂存。
本轮修复、测试和说明也保留为未提交修改。

证据位于 `outputs/alb_0_4_7_layer_fix_20261021/`。
首次局部测试受本机NumPy/PyTorch的重复OpenMP运行库加载影响中止；
先执行128×128的NumPy矩阵乘法初始化既有运行库后，局部测试正常完成。
没有设置允许重复OpenMP的绕过开关。此前中止日志保留，未计作测试通过。

最终在原Python环境中以 `python -X utf8 -m pytest -q` 执行完整测试树，
未使用上述局部测试预初始化，也没有排除测试：
**1075项通过、13项跳过、64条警告、零失败，另有10个子测试通过**，
耗时526.89秒。13项跳过与初次合并验证相同，仍为外部旧版VALIDATION导入布局；
相比修复前，原失败项转为通过，并新增6项解析测试。
严格层mypy退出码0、零诊断；4项生成文档检查与 `mkdocs build --strict` 通过。
机器记录为 `docs/migrations/0.4.7_training_import_fix_verification.json`，
原始输出为 `full_final.log`、`full_final.xml`、`full_run.json`。
