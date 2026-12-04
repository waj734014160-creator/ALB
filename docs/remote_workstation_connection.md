# 远程工作站连接与操作手册

相关文件：
  `docs/daily_maintenance/daily_doc_update_index.md`,
  `../SURROGATE_TRAIN/docs/current_runtime_status.md`,
  `../SURROGATE_TRAIN/docs/albnn_training_brief.md`。

本文介绍远程连接和可复用工作流。当前任务名、PID、进度和日志路径可从 `../SURROGATE_TRAIN/docs/current_runtime_status.md` 查找。

## 远程端点

主远程工作站：

- Hostname: `desktop-1pvi7rp`
- LAN IP: `192.168.3.90`
- ZeroTier IP: `10.182.216.22`
- Username: `desktop-1pvi7rp\workstationg`
- Local SSH key: `C:/Users/73401/.ssh/re_alb_desktop_1pvi7rp_ed25519`
- Remote work directory: `F:/GWJ/20260507-train`
- Remote output directory: `F:/GWJ/20260507-train/outputs`
- PowerShell 7: `C:/Program Files/PowerShell/7/pwsh.exe`，2026-05-21 已通过 SSH 与 Task Scheduler smoke test 验证，版本 `7.6.1`。
- 已验证 ZeroTier 端口：`SSH 22`, `SMB 445`, `RPC 135`
- 最近一次检查未开放：`WinRM 5985`, `RDP 3389`

16-core 工作站（2026-11-08 实机验证）：

- Hostname: `WorkStation16`
- ZeroTier IP: `10.182.216.31`；这不是上面的 `10.182.216.22`。
- Username: `workstation16\works`
- Local SSH key: `C:/Users/73401/.ssh/re_alb_desktop_1pvi7rp_ed25519`
- 本机 SSH 别名：`alb16`，连接命令为 `ssh alb16`。
- 硬件：AMD Ryzen 9 5950X，16 cores / 32 logical processors，约 128 GB RAM。
- ALB Python environment: `E:/Anaconda2023/envs/ALB/python.exe`
- ALB 源码：`D:/GWJ/ALB_PROJECTS/ALB_MAIN`；工作台源码：`D:/GWJ/ALB_PROJECTS/TOOL/ALB_GUI_WORKBENCH`。
- PowerShell 7: `C:/Program Files/PowerShell/7/pwsh.exe`，版本 `7.6.9`；SSH 默认 PATH 中没有 `pwsh`，远程命令应使用完整路径。
- PowerShell 会话可执行 `. D:/GWJ/ALB_PROJECTS/activate_alb.ps1`，载入 Python 路径并将数值库线程数设为 1；也可以直接使用上述 Python 完整路径。
- 部署前的 97,763 个非缓存环境文件与本地逐一 SHA-256 校验一致，232 个已安装软件包版本相同。已将 ALB 和工作台的可编辑安装绑定到远程 D 盘源码；ALB 安装元数据随当前源码修正为 `0.4.7`，第三方依赖保持本地版本。
- 已通过依赖导入、稀疏求解、Numba 编译、PyTorch CPU 运算、液体/气体轴承小算例与 2 进程检查。当前显卡驱动不支持复制环境中的 CUDA 12.8 构建，GPU 加速不可用，CPU 检查通过。
- 本地环境原有的 `ipywidgets/comm` 与 `pandas-stubs/numpy` 版本约束提示仍保留；没有为消除提示更改计算依赖版本。
- 部署证据与安装绑定备份：远程 `D:/GWJ/ALB_PROJECTS/deployment/workstation16_20261108`，本地 `ALB_MAIN/outputs/environment_deploy/workstation16_20261108`。

本机 Clash Verge 已保存规则模式：`10.182.216.0/24` 通过指定 ZeroTier 网卡直连，ZeroTier 进程走 DIRECT，其余流量由“默认代理”组使用原节点。规则保存在全局扩展脚本 `profiles/Script.js`，重新激活订阅后已验证保留；原配置备份位于 Clash 配置目录下 `clash-verge-rev-backup/alb16_direct_20261108`。2026-11-08 的 64 MiB SCP 传输耗时 3.641 秒，含连接开销约 17.58 MiB/s，接收端 SHA-256 一致。

新 64-core 工作站（用户称“新 64”）：

- Hostname: `AMD64`
- ZeroTier IP: `10.182.216.30`
- Username: `amd64\amd64-0`
- Local SSH key: `C:/Users/73401/.ssh/alb_64core_zt_10_182_216_30_ed25519`
- Candidate remote work directory: `G:/GWJ/20260512-train-thermal`
- ALB Python environment: `E:/Anaconda2023/envs/ALB/python.exe`
- System Python also available: `E:/Program Files/Python312/python.exe`
- PowerShell 7: `C:/Program Files/PowerShell/7/pwsh.exe`，2026-05-21 已通过 SSH 与 Task Scheduler smoke test 验证，版本 `7.6.1`。
- 硬件：AMD Ryzen Threadripper 7980X，64 cores / 128 logical processors，约 256GB RAM。
- 2026-05-12 已验证：ZeroTier `SSH 22`。
- 2026-07-07 已验证 ALB 环境依赖：
  Python 3.10.17，`numpy==1.24.3`、`scipy==1.10.1`、`python-control==0.10.2`、`numba==0.58.1`、`scikit-fem==12.0.1`、`pandas==2.1.1`、`sklearn==1.6.1` 和 `torch==2.11.0+cu128` 可用。旧重建环境 `G:/GWJ/envs/ALB` 使用 `python-control==0.9.4`，已在 2026-07-07 确认无进程占用后删除。

旧 64-core 工作站（用户称“旧 64”，2026-11-25 实机验证）：

- Hostname: `DESKTOP-LA39MUL`
- ZeroTier IP: `10.182.216.213`；与上面的新 64-core 工作站 `AMD64`（`10.182.216.30`）不是同一台机器。
- Username: `desktop-la39mul\open`，本地管理员账户，也是控制台常驻会话的账户。
- Local SSH key: `C:/Users/73401/.ssh/alb_64core_zt_10_182_216_213_ed25519`。公钥写在远程 `C:/ProgramData/ssh/administrators_authorized_keys`，权限只给 SYSTEM 和 Administrators，对该机所有管理员账户都有效。
- 连接命令：`ssh -i C:/Users/73401/.ssh/alb_64core_zt_10_182_216_213_ed25519 open@10.182.216.213 hostname`
- 远程 sshd：`OpenSSH_for_Windows_9.5`，SSH 默认 shell 为 `cmd`。
- 硬件与系统：2 × Intel Xeon Platinum 8358，64 cores / 128 logical processors，约 256 GB RAM；Windows 10 专业版 19045；无 NVIDIA GPU。
- 磁盘剩余（2026-11-25）：C 423 GB、D 236 GB、E 325 GB、F 391 GB、G 541 GB。D 盘总容量约 3.7 TB，已接近满载。
- 未安装 PowerShell 7，远程命令只能用 Windows PowerShell 5.1（`powershell`）。写 runner 时注意下文“PowerShell runner 注意事项”中 5.1 的 `stderr` 问题。
- Python：原只有 `F:/E/Python/python.exe`（3.9.12）；`python` 命令指向 WindowsApps 占位程序。2026-11-25 已把本机 ALB conda 环境原样拷到同一路径 `E:/Anaconda2023/envs/ALB/python.exe`（tar 包 SHA-256 两端一致；Python 3.10.17、numpy 1.24.3、scipy 1.10.1、torch 2.11.0+cu128（走 CPU）、numba 0.58.1、scikit-fem 12.0.1 导入通过）。未装 Anaconda 本体，也未装 ALB 可编辑包；计算任务用作业目录内的 ALB 源码快照并置于 PYTHONPATH 首位。
- 该机与他人共用，2026-11-25 检查时有 Adams 进程在运行。安排计算前先采样他人占用。
- 2026-11-25 已验证：ZeroTier `SSH 22`（密钥登录）。

## 连接检查

不在同一 LAN 时优先使用 ZeroTier IP：

```powershell
Test-Connection -ComputerName 10.182.216.22 -Count 2 -Quiet
Test-NetConnection -ComputerName 10.182.216.22 -Port 22
ssh-keyscan -T 8 -p 22 10.182.216.22
```

确认主机身份：

```powershell
ssh -i C:/Users/73401/.ssh/re_alb_desktop_1pvi7rp_ed25519 desktop-1pvi7rp\workstationg@10.182.216.22 hostname
ssh -i C:/Users/73401/.ssh/re_alb_desktop_1pvi7rp_ed25519 desktop-1pvi7rp\workstationg@10.182.216.22 whoami
```

预期结果：

```text
DESKTOP-1PVI7RP
desktop-1pvi7rp\workstationg
```

## 远程 PowerShell

两台远程计算工作站默认使用 PowerShell 7，且 `C:/Program Files/PowerShell/7` 已加入 Machine/User PATH。SSH 中的短命令可以显式调用 `pwsh`；Task Scheduler runner 默认优先使用标准绝对路径 `C:/Program Files/PowerShell/7/pwsh.exe`，以避免服务环境或 WindowsApps alias 差异。

远程 SSH 默认 shell 表现更接近 `cmd`，直接发送 PowerShell pipeline 可能被拆分。多步骤 PowerShell 检查应在本地编码后发送：

```powershell
$remoteScript = @'
Get-ChildItem F:/GWJ/20260507-train/outputs
'@
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($remoteScript))
ssh -i C:/Users/73401/.ssh/re_alb_desktop_1pvi7rp_ed25519 desktop-1pvi7rp\workstationg@10.182.216.22 "pwsh -NoLogo -NoProfile -EncodedCommand $encoded"
```

## 长任务规则

不要依赖 SSH 会话内的 `Start-Process` 来启动长时间训练任务。测试中，SSH 断开后子进程不能稳定存活。

持久化训练工作流：

1. 在 `F:/GWJ/20260507-train` 写入 `.ps1` runner。
2. 使用 Windows Task Scheduler 启动。
3. 用 `schtasks /Query` 检查任务状态。
4. 查看 `F:/GWJ/20260507-train/outputs/.../reports/logs` 下的日志。

优先使用本地 wrapper：

```powershell
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py launch --config ../SURROGATE_TRAIN/run/remote/configs/<job>.json
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py monitor --config ../SURROGATE_TRAIN/run/remote/configs/<job>.json
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py queue --config ../SURROGATE_TRAIN/run/remote/configs/<job>.json
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_queue_albnn_activation_sweep.py --config ../SURROGATE_TRAIN/run/remote/configs/<queue>.json
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_start_albnn_train.py
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_query_albnn_status.py
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_monitor_job.py --task-name <task> --process-match <needle>
```

通用稳定实现维护在 `ALB.infrastructure.remote`：`job`、`monitor` 和 `transport`；ALBNN 专用 `queue`、`start` 和 `status` 维护在 `ALB.surrogate.training.remote`。`SURROGATE_TRAIN/run/remote` 下的脚本归训练项目所有，默认只读检查；用户明确授权修改 wrapper 时，按训练项目规则在其目录内实施。`docs/migrations/0.2.0_external_consumer_audit.json` 只记录历史迁移快照，不限制后续已授权工作。

论文远程计算的本地入口已迁移到外部论文工作区：

```powershell
E:/Anaconda2023/envs/ALB/python.exe F:/BaiduSyncdisk/博士论文/PAPER_WORK/run/remote/remote_job.py monitor --config F:/BaiduSyncdisk/博士论文/PAPER_WORK/run/remote/configs/<paper-job>.json --json
E:/Anaconda2023/envs/ALB/python.exe F:/BaiduSyncdisk/博士论文/PAPER_WORK/run/remote/remote_job.py launch --config F:/BaiduSyncdisk/博士论文/PAPER_WORK/run/remote/configs/<paper-job>.json
```

论文任务文件归属规则由 `F:/BaiduSyncdisk/博士论文/PAPER_WORK/AGENTS.md` 维护；通用远程实现由 `ALB.infrastructure.remote` 提供，ALBNN 队列实现由 `ALB.surrogate.training.remote` 提供。论文 wrapper 以 PAPER_WORK 的当前入口为准；旧 paper 副本不自动纳入 ALB_MAIN 修改范围，跨项目变更按用户授权和所属项目规则执行。

新建非训练远程任务时，优先使用配置驱动的通用 wrapper：

```powershell
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py launch --config <json>
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py monitor --config <json>
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_job.py queue --config <json>
```

JSON schema 的职责边界：

- `profile`：连接设置。
- `uploads`：需要复制的文件。
- `job`：计划任务 runner 命令和日志。
- `monitor`：状态检查输入。
- `queue.jobs[*].wait_for`：顺序任务的等待条件。

生成的 runner 使用共享日志字段：`START_TIME`、`TASK`、`WORK`、`COMMAND`、`STDOUT`、`STDERR`、`END_TIME`、`EXIT_CODE`。同一 monitor API 可检查 Task Scheduler 状态、PID/process 状态、metadata、CSV 输出和日志尾部。

默认启动策略：远程 ALBNN training 启动后也要启动本地 monitoring。优先使用 JSON queue wrapper，因为它能恢复活跃任务、轮询状态，并把 `status.json`、`status.jsonl` 和日志尾部同步到配置的 queue output path。若直接用 start wrapper 启动，应立即启动对应 queue monitor。

训练启动前置检查：远程 start wrapper 会确认配置的 train/validation CSV 存在且非空，然后才创建 Task Scheduler run。对于 generation-to-training watcher，还必须用 split 成功、train/validation CSV 存在、split summary 存在、行数非零、train/validation 输入无重叠来 gate queue launch。不要只因为 generation metadata 达到 attempted row count 就启动训练队列。

非训练长任务如样本生成，应使用 `remote_job.py` 或通用 monitor wrapper，避免临时 SSH 状态片段。它通过短 PowerShell 命令检查 Task Scheduler、PID 或匹配进程、metadata 进度、CSV/log 时间戳和 ETA。

AMD64 上的非训练 solver 任务，如 ALB 样本生成或 finite-difference label evaluation，应通过 `remote_job.py` 和 Task Scheduler 使用 `E:/Anaconda2023/envs/ALB/python.exe`。数值库保持单线程，Python 进程使用进程并行，例如 `pooln=60`：

```text
OMP_NUM_THREADS=1
MKL_NUM_THREADS=1
OPENBLAS_NUM_THREADS=1
NUMEXPR_NUM_THREADS=1
```

此模式用于 solver/sampling 工作。AMD64 ALB 环境已验证 solver 依赖，例如 `scikit-fem`，但未单独检查前不要假设它是 torch training 环境。

通用一次性 monitor 示例：

```powershell
E:/Anaconda2023/envs/ALB/python.exe ../SURROGATE_TRAIN/run/remote/remote_monitor_job.py `
  --task-name <task-name> `
  --process-match <stable-commandline-needle> `
  --metadata <remote-metadata-json> `
  --csv <remote-output-csv> `
  --log stdout=<remote-stdout-log> `
  --log stderr=<remote-stderr-log>
```

## ALBNN 任务指针

当前 ALBNN 数据、模型、任务和采样经验属于 `../SURROGATE_TRAIN/docs/albnn_training_brief.md`；详细日期历史属于 `../SURROGATE_TRAIN/docs/albnn_training_log.md`。本文只记录稳定远程操作机制和帮助操作者找到活跃任务的短指针。

活跃远程 ALBNN 工作流指针：

- 实时状态缓冲区：`../SURROGATE_TRAIN/docs/current_runtime_status.md`
- ALBNN 训练说明：`../SURROGATE_TRAIN/docs/albnn_training_brief.md`

不要在本文保存活跃任务名、PID、ETA、queue root 或当前模型名。实时状态写入 `current_runtime_status.md`，日期历史写入 `albnn_training_log.md`。

## PowerShell runner 注意事项

当前默认使用 PowerShell 7。SSH encoded command 使用 `pwsh`；Task Scheduler runner 默认优先使用标准绝对路径 `C:/Program Files/PowerShell/7/pwsh.exe`。旧 PowerShell 5.1 在 `$ErrorActionPreference = 'Stop'` 与 `2>&1 | Tee-Object` 组合时，可能把 native program 的 `stderr` 转成 terminating error。这会导致 Task Scheduler 报告 `LAST_RESULT=1`，即使 Python 进程只是打印了 solver warning。长 ALB sampling/training runner 应避免该模式。

推荐规则：

- 让 Task Scheduler 承担长时间顶层 runner。
- 不要从 SSH 会话中直接用 `Start-Process` 启动长任务。
- 不要在定时 watcher 中使用 `codex exec` 或其他 Codex CLI agent 做远程状态检查；这会周期性消耗 Codex 配额，只应保留给用户显式要求的一次性分析。
- 远程 launcher 日志默认保持结构化和英文。`schtasks.exe` 等 Windows native 工具可能通过 SSH 输出本地化文本；混合 PowerShell CLIXML、UTF-8 和 CP936/GBK 时可能产生替换字符，并曾触发本地 Python `UnicodeEncodeError`。正常日志中只暴露结构化信息，原始 native 输出只放在显式 verbose/debug 模式。
- 可能打印远程输出的 Python wrapper，应把 `stdout` 和 `stderr` 配置为 UTF-8 并使用 replacement handling；一个 wrapper 启动另一个 wrapper 时设置 `PYTHONIOENCODING=utf-8`。
- 计划任务控制器需要子进程时，将 stdout 和 stderr 分别重定向到文件，并显式检查子进程 exit code。
- 长 watcher/controller 的 Task Scheduler `ExecutionTimeLimit` 应显式设为至少覆盖 runner deadline。默认可能是 `PT72H`，会在多日依赖链完成前停止健康 watcher。
- 不依赖 `Tee-Object` 维护 native 长时间 Python 日志。
- 统计 CSV 行数时使用 `switch -File` 这类行迭代方式，不使用 `Get-Content -ReadCount ... | Measure-Object -Line`，因为 chunked reads 可能少计行。

事故记录：

- 2026-05-08 targeted residual sampling shards 曾使用 15 个并发计划任务和 `2>&1 | Tee-Object`。许多 shard task 在 `iter of filmsystem is max` 等 solver 消息后报告 `LAST_RESULT=1`。替代 runner 使用计划任务 wave controller、较低并发和显式日志文件。
- 2026-05-08 旧 `codex_cli_boundary_watch_20260508.ps1` monitor 周期性运行 `codex exec` 来检查 `RE_ALB_boundary_sample_20260508`，会快速消耗 Codex 配额。未来远程监控必须使用直接 PowerShell/Python 状态脚本，除非用户明确要求一次性 Codex CLI review。

## 路径查找

本文档本地路径：

```text
G:/ALB_PROJECTS/ALB_MAIN/docs/remote_workstation_connection.md
```

从 `G:/ALB_PROJECTS` 查找本文：

```powershell
rg --files | rg "remote_workstation_connection.md"
```

查找远程训练日志：

```powershell
$remoteScript = @'
Get-ChildItem F:/GWJ/20260507-train/outputs -Recurse -File -Filter *.log |
  Sort-Object LastWriteTime -Descending |
  Select-Object -First 30 FullName,LastWriteTime,Length
'@
```

不要把密码、私钥、恢复码、API key 或一次性 token 写入本文。
