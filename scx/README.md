# sched_ext 调度与多目标诊断子工程

## 1　运行位置

从仓库根目录进入 `scx/`。此目录保留 RC3.4 的学习型 CPU 路由、规则切换、工具调用和 IPC 多目标策略。这里的 agent 包和父目录的 V5 入口独立运行。请勿合并 PYTHONPATH 或同时启动两个控制器。

## 2　离线演示

~~~sh
python3 -EsB -m eulerscope doctor
python3 -EsB -m eulerscope demo
python3 -EsB -m eulerscope learned-demo --out runs/loop
python3 -EsB -m eulerscope ext-demo --out runs/ext
~~~

doctor 核对历史记录，demo 演示不同场景，后两项使用隔离环境和模拟输入。输出目录应不存在。真实规则往返记录见 [trip.json](eulerscope/data/trip.json)，会话标识及进程编号已替换，耗时和事件顺序保留。

## 3　策略与工具

使用 `python3 -EsB -m eulerscope console` 打开本地诊断页。用 `python3 -EsB -m eulerscope strategy --ipc-demo --profile timer1 --horizon 15` 查看合成输入下的策略建议。运行命令前确认所在目录，演示不需要外部模型。下一节中的真机写入操作会改变系统状态，不属于离线验证。

`replay` 接受单个原始 v1.1 样本流，或每行一个含 `sample`、`application`、`activity` 的 JSON 对象（以及 `events.jsonl` 中的指定 `--track`）。使用 `replay -` 从标准输入读取有限 JSONL 流。遇到重复或乱序样本停止；回放忽略输入中已有的建议与回执，不会发起任何调度动作。

## 4　openEuler 系统验证

历史主机为 openEuler 24.03-LTS-SP3、Linux 6.12 x86_64、2 vCPU、8780 MB。实际运行内核需支持 `CONFIG_SCHED_CLASS_EXT`、BPF 和 BTF。R2 模式仅用于已有审核版本的专用实验机。

| 依赖 | A 面已验证路径 |
|---|---|
| v1.1 CLI 和快照模块 | `/root/three-cli-r2/resourcectl` 和同目录 `request_snapshot.py` |
| rusty 1.1.4 | `/root/scx/target/release/scx_rusty` |
| LAVD 1.0.19 | `/root/pilot.0koPyPhg/lavd18/target/release/scx_lavd` |

随包 `backend/r2` 包含已验收的两个 Python 后端文件。保持原机版本不变，所需二进制 SHA-256 与内核 `ops` 见 `baseline/r2.py`。离线演示、沙箱闭环演练、本机短测和日志复算不依赖这些绝对路径。

### 4.1　只读预检

在已授权的实验机上，先确保没有并行试验或在途请求。以下命令不运行负载、不执行切换：

~~~sh
uname -r
cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/enable_seq
/root/three-cli-r2/resourcectl sched status
python3 -E -s -B -m eulerscope doctor --r2
~~~

检查默认状态、无托管进程和无在途请求。`two_cpu_profile` 和 `has_snapshot` 应为 `true`（`/run/resourcectl/state.json` 须由真实后端产生，禁止手工伪造）。现场确认后可先运行固定 `default` 影子采集或无切换的学习闭环预演：

~~~sh
python3 -E -s -B -m eulerscope r2 --windows 5
python3 -E -s -B -m eulerscope learned --seconds 20
~~~

### 4.2　学习型调度执行闭环（RC2 新增）

**携带 `--apply` 的命令允许改变系统调度策略。** 仅在固定策略计量全部归档、确认专用机器空闲且取得现场授权后运行，预留独立终端核对状态。

1. **默认冻结模型验证负收益抑制**：

~~~sh
python3 -E -s -B -m eulerscope learned --apply --seconds 20
~~~

由于冻结 CPU v1 模型预测双核纯计算净收益为负且缺少持续时间放行证据，控制器虽已注册真实切换通道，仍会如实保持 `default`（`real_requests: 0`、`outcome: "hold"`），验证学习闭环不会退化为盲目规则切出。

2. **同启动周期配对校准与闭环执行**：若要在当前启动周期用最新实测校准模型、切换耗时和持续时间门控，按区组 `b = 1..5`（支持 5～60 组）依次采集完整三策略 15 秒样本与恢复回执：

~~~sh
for b in 1 2 3 4 5; do
  python3 -E -s -B -m eulerscope.calibration collect runs/train --block "$b" --policy default
  /root/three-cli-r2/resourcectl sched switch --request-id "cal-${b}-rusty-on" --target scx_rusty
  python3 -E -s -B -m eulerscope.calibration collect runs/train --block "$b" --policy scx_rusty
  /root/three-cli-r2/resourcectl sched switch --request-id "cal-${b}-rusty-off" --target default
  python3 -E -s -B -m eulerscope.calibration restore-status runs/train --block "$b" --policy scx_rusty
  /root/three-cli-r2/resourcectl sched switch --request-id "cal-${b}-lavd-on" --target scx_lavd
  python3 -E -s -B -m eulerscope.calibration collect runs/train --block "$b" --policy scx_lavd
  /root/three-cli-r2/resourcectl sched switch --request-id "cal-${b}-lavd-off" --target default
  python3 -E -s -B -m eulerscope.calibration restore-status runs/train --block "$b" --policy scx_lavd
done
python3 -E -s -B -m eulerscope.calibration check runs/train
~~~

`check` 会校验全部原始字节、切换回执、`boot_id` 与严格递增时间线，并输出该批训练数据的 `sha256`。随后先做无切换预演，再显式开启闭环执行：

~~~sh
python3 -E -s -B -m eulerscope learned --training runs/train --sha256 <校准SHA256> --seconds 25
python3 -E -s -B -m eulerscope learned --training runs/train --sha256 <校准SHA256> --seconds 25 --apply
~~~

`learned` 强制要求训练区组与当前会话处于同一 `boot_id` 且会话起始时间严格晚于训练结束时刻。只有当实测校准后的候选净收益、置信下界、往返成本和持续时间全部通过门控时，Agent 才会真正切入候选调度器，并在吞吐退化、负载结束或会话收尾时自动恢复 `default`。

### 4.3　受控规则往返

~~~sh
python3 -E -s -B -m eulerscope roundtrip --apply --timeout 90
~~~

本命令本身不制造负载。先保持空闲约 10 秒，再在另一终端启动 `stress-ng --cpu 2 --timeout 20s`，结束后保持空闲等待恢复后 3 个确认窗口。

若 `learned --apply` 或 `roundtrip --apply` 出现 `STOP`、进程异常或终端中断，保存现场，在独立终端检查 `sched status`、`request_id`、内核 `state`/`enable_seq` 及进程归属。仅当已核实由本会话加载、尚未发出恢复请求且归属未变时，程序才会在收尾时尝试一次自动恢复；外部接管、状态未知或恢复请求已发出时绝不重复切换。

## 5　结果与复现边界

- 每次运行创建新目录。`events.jsonl` 按 `seq` 逐条记录，`track` 标明轨迹（`sandbox`、`preview`、`learned`、`apply` 等），`kind` 区分采样窗口、监督状态、历史/沙箱回执与真实控制。`result.json` 保存版本、模型来源、完成标志、最终策略、已确认请求 ID、软超时次数和本次 `real_requests`。只有成功完成的运行才生成 `index.html`。
- `eulerscope/data/cpu.json` 保存 301～312 的 12 个训练区组、36 次固定计量必要摘要和冻结模型；`evaluation.json` 另存 401～406 的独立 6 组特征及 18 轮计数，评估与训练 ID 不重叠。
- 使用量为每块 64 KiB，15 秒固定轮吞吐量为两进程块数和 ÷ 16 ÷ 15。按组计算 `100 × [(候选吞吐 ÷ default 吞吐) × (1 − 加载毫秒 ÷ 15000) − 1]`，固定加载成本 rusty 323 ms、LAVD 754 ms。401～406 六组平均估计净收益分别为 −8.11%、−7.09%，模型六组均选择 `default`，估计相对收益 0%（校时前数据，仅保留来宾内部比较）。
- `trip.json` 记录历史真机规则往返（加载 323 ms、恢复 102 ms）；`five.json` 保存独立五窗观测和预期决策。`learned-demo` 证明学习型决策与执行控制器的完整工程闭环和软超时恢复逻辑，但不代替真机实测端到端提速结论。

## 6　校时后固定策略对照

openEuler 24.03 SP3，Linux 6.12，2 vCPU。两进程、四进程各 3 个区组，每组对三种调度器分别计量 15 秒。各候选相对同组 default 的估算净吞吐变化采用第 5 节公式，只扣预设加载成本。下表列出三组中位数。

| 进程数 | rusty | LAVD |
|---|---:|---:|
| 2 | −10.62% | −5.27% |
| 4 | −1.92% | −5.23% |

12 对均未达标。第 16 轮 rusty 的最慢进程完成量仅为组内平均的约 71%，触发公平性保护。没有证据支持用这轮数据启用正收益切换。固定策略对照不计入学习型 Agent 实测提速。

查看 [18 轮测量](reports/workload-search-v1/clocked/screen/trials.csv)、[12 对计算](reports/workload-search-v1/clocked/screen/pairs.csv) 和 [筛选结果](reports/workload-search-v1/clocked/screen/decisions.csv)。执行 `python3 -EsB -m unittest discover -s tests -p test_screen_pairs.py` 从逐轮吞吐复算。该测试只复核汇总表的内部一致性。

## 7　eBPF 与 cgroup 真机预演

离线 ext-demo 使用预设事件、真实 CLI 子进程和临时文件。演示中 P99 的下降来自预设数据。独立真机入口 ext 禁止文件输入。需要 Linux cgroup v2、bpftrace、可访问的 sched_wakeup 和 sched_switch 跟踪点及相应权限。当前尚待 openEuler 挂载验收。

在独立实验窗口准备专用组 /sys/fs/cgroup/eulerscope.slice/eulerscope-bg，启用 CPU 控制器，初始 weight=100、max=max 100000。由机器负责人放入 1～64 个稳定的实验线程，采集器在组外运行。不要使用系统服务或用户业务进程。以下命令不写配额。

~~~sh
bpftrace --version
python3 -EsB -m eulerscope ext --group eulerscope-bg --windows 5 --out runs/ext-preview
~~~

Agent 从 cgroup.threads 取得线程集合，按被唤醒线程和切入线程匹配，首个时钟边界仅用于对齐。每秒按配对成功的唤醒到运行延迟计算最近秩 P99。检查 events.jsonl 中 source=bpftrace_live、attached=true、样本量及 P99。没有有效唤醒时 P99 留空。线程集合只在边界复查，不能识别窗口内短暂迁移。逐事件输出适合小规模验收，超过每窗 5 万条、丢事件告警、读超时或组成员改变均停止。双文件控制为顺序写入与失败补偿，无法保证跨文件原子性。

只有经专用实验机授权并完成只读核验后才考虑追加 --apply。写入前后核验组和请求归属，退出时尝试恢复本会话持有的配额。如发现外部接管，停止自动写入并人工复核。不要和调度器评测并行。
