# 源码导读 · 跟踪一次前台保护

在包含 `verify.py` 的仓库根目录运行 `python3 -EsB verify.py --quick`。下面沿着这条命令的输出，分别核对策略建议、历史调权和六核调度结果。三项检查均在进程内完成，保持当前系统的资源配置。

## 1. 从用户目标到策略建议

同一份正式批数据，为什么 5% 预算建议模拟，1% 却保持原策略？

1. [copilot.session 与 toolbox](../agent/copilot.py) 将目标交给 [risk.intent](../agent/risk.py)。只把明确的后台损失百分比当作预算。命令行另给 `--max-loss` 时取更严的约束。
2. [工具调用循环](../scx/agent/llm/planner.py) 先声明计划，再查询历史回放、V4 配对、CPU 初筛、加载成本、六核 RPC 和本地判定。模型可以选择查询顺序。工具表没有写内核的入口。
3. [compare_v4 与 v4_guards](../agent/risk.py) 对同组 `equal` 和 `v4` 计算百分比。P99 降幅和吞吐损失都用 `100 × (1 − V4 / equal)`，前者越大越好，后者越小越好。阈值集中在文件开头。区组数、改善幅度和胜率、最差退化、吞吐损失、超期五项都通过后，还要核对目标和场景。
4. 在[正式配对表](v402.csv)的八组中，最差高压后台吞吐损失约为 1.94%。5% 允许模拟，1% 会触发预算限制。选择第 2 组只改变回放轨迹，准入仍使用同批八组。独立联调只有低压吞吐，高压超期记为 `None`，不能当成零。
5. [离线核验](../agent/recordings.py) 使用保存的 [5% 会话](../results/deepseek-budget-5.json) 和 [1% 会话](../results/deepseek-budget-1.json)，重新执行工具并核对调用顺序、返回值、引用和关键数字。核验范围不含服务商身份认证或自由文本的全部语义。

## 2. 从一个窗口到一次权重变化

执行 `python3 -EsB -m agent loop --block 2` 应显示 75 个窗口、4 次模拟调权。原始输入在 [observations.json](../data/observations.json) 的 `block → 2` 下，窗口编号从 1 开始。每窗 200 ms，`busy` 是后台使用的 CPU 核数，延迟和等待以纳秒记录。

[closed_loop](../agent/integration.py) 把每窗输入交给 [ForegroundLoop.tick](../live/eulerscope/executor.py)。[ForegroundSkill](../live/eulerscope/v402.py) 用当前读回权重和此前的观测作出提议。原记录中的 `before`、`after` 和 `reason` 在这一步结束后才用于比对。

| 窗口 | 实测输入 | 规则和结果 |
|---|---|---|
| 16 | 后台 1.719 核，40 个请求中 25 个耗时至少 1 ms | 首次满足压力条件，记录 `high`，权重保持 100 |
| 17 | 后台 1.713 核，40 个请求中 36 个耗时至少 1 ms | 连续两窗确认，`protect` 将权重从 100 调至 1000 |
| 31–33 | 各窗中位延迟均低于 0.4 ms，P99 均低于 1 ms，观测完整 | 连续三窗满足释放条件，第 33 窗 `quiet` 恢复到 100 |
| 47、63 | 第二次保护和释放 | 再次从 100 调至 1000，最后恢复到 100 |

当后台占用连续两窗低于 0.9 核，或窗口 P99 连续两窗超过保护前基准的 1.5 倍，策略提前释放并冷却十窗。基准取进入保护前两窗合并 P99 和 1 ms 中较大者。缺测与积压另有处理，详见 [Skill 的判断顺序](../live/eulerscope/v402.py)。

[仲裁器](../live/eulerscope/arbiter.py) 检查状态归属、提议有效期、预算和在途请求。[执行器](../live/eulerscope/executor.py) 提交后核对回执。离线 `loop` 使用内存后端。另可用 `python3 -EsB -m agent audit --journal tests/journal1.jsonl` 检查[独立联调日志](../tests/journal1.jsonl)，预期 4 笔请求、最终权重 100。该日志与上表来自不同批次。

## 3. 为什么消融实验得到 6.47%

[ablation.replay](../agent/ablation.py) 在第 k 组只把前 k−1 组传给 `choose`，随后用第 k 组的配对结果评分。即使保持基线，这一组也按零降幅进入均值。完整规则在 5% 预算下只选最后三组，八组平均降幅为 6.47%。对所有组固定采用 V4 的 27.06% 是配对降幅中位数。

在[六核正式数据](../results/multicore.json)上，基线改为 default，候选改为 LAVD。首组改善不能保证下一组表现，五组只有一组达到 15%。[消融测试](../tests/test_ablation.py) 会改写当前和未来数据，确认它们不影响当前选择。顺序敏感性分析只重排完整配对。

## 4. 同名模块如何区分

| 所在目录 | 用途 |
|---|---|
| 根目录的 `agent/` | V5.2 入口，负责规划、风险判断、回放与运行边界。查看 [CLI](../agent/__main__.py) |
| `live/eulerscope/`、`live/agent/` | 与 Linux 实验包一起保留的控制器和注册表。控制器由根目录的 `loop` 复用。[实验包清单](../live/SHA256SUMS) 单独校验 |
| `skills/`、`tools/`、`ebpf/` | [旧版内存回放](../agent/runtime.py)、[参考控制策略](../skills/controller.py)、[权重接口](../tools/ports.py)与[探针实现](../ebpf/probe.py)。`replay` 用于交叉核对。正式链路以 `loop` 为准 |
| `scx/agent/`、`scx/eulerscope/` | 独立 CPU 调度子工程。V5.2 复用其中的只读规划工具。按[专项说明](../scx/README.md)切换目录，子工程显示自身的 RC3.4 版本号 |
| `scheduler/r2/`、`scx/backend/r2/` | [根目录后端](../scheduler/r2/resourcectl)和[子工程副本](../scx/backend/r2/resourcectl)。两处保留相同的 CLI 与快照模块，便于分别运行 |

根目录的 [verify.py](../verify.py) 会在相应目录启动独立 Python 进程。手动测试时保持相同的工作目录，避免把多套 `agent` 同时加入导入路径。真实 Linux 实验还需要[专用环境](usage.md)，不属于快速核验。
