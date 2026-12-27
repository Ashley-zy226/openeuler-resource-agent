# EulerScope · 面向 openEuler 的自适应资源管控 Agent

**V5.2.0**　·　**project3328599**　·　openEuler 24.03-LTS-SP3　·　Linux 6.12　·　x86_64

**[下载完整演示视频（百度网盘）](https://pan.baidu.com/s/1Idq327Mjy7vFr6Po4j8x0g?pwd=h48j)**　·　提取码 `h48j`　·　文件名 `完整视频展示 EulerScope.zip`

[技术报告](docs/report.md)　·　[源码导读](docs/guide.md)　·　[离线控制台](EulerScope.html)　·　[实验数据与复算](docs/data.md)　·　[运行手册](docs/usage.md)　·　[赛题说明](docs/任务说明.md)

**后台持续满载时，前台服务什么时候需要更多 CPU，又该何时归还？** EulerScope 在用户态结合应用延迟、eBPF 唤醒等待和后台 CPU 用量，每 200 ms 检查一次压力。控制器可以临时提高前台 cgroup 权重，压力解除后恢复等权。独立的 sched_ext 路径支持切换调度器并核验恢复状态。

**首次查看请下载并完整解压仓库，双击根目录的 `EulerScope.html`。** GitLab 文件页可能只显示 HTML 源码。离线回放无需 Python、API Key 或 root 权限。

**想直接核对结果？** 在包含 `verify.py` 的目录使用 Python 3.11 运行下方命令。仅用标准库，离线复算两份规划、第 2 组的四次调权和六核对照。对应的函数、输入与判据见[源码导读](docs/guide.md)。

```sh
python3 -EsB verify.py --quick
```

预期看到 5% 预算下的 `simulate`、1% 预算下的 `hold`，第 17、33、47、63 窗的权重变化，以及六核 LAVD 的 `1/5` 达标。快速核验不包含完整测试或真机操作。

[![EulerScope 控制台回放。第 2 组的两段蓝色区域显示前台权重由 100 提至 1000，随后恢复。](docs/figures/console-replay.png)](EulerScope.html)

*V4.0.2 正式实验第 2 组，15 秒、75 个窗口。前台在 3.4 秒和 9.4 秒进入保护，在 6.6 秒和 12.6 秒恢复等权。曲线显示各窗口 P99，整段高压 P99 单独复算。*

## 三分钟体验

| 在控制台中操作 | 可以核对什么 |
|---|---|
| **1 · 改变目标**　对比「DeepSeek · 5%」和「DeepSeek · 1%」 | 同一批历史数据中，后台吞吐最差损失为 1.94%。预算收紧后，建议从模拟保护变为保持原策略。点击答复中的 E 编号可查看工具返回。 |
| **2 · 检查执行**　回到「DeepSeek · 5%」，点击「定位历史回放」并重新播放 | 对照上图检查两次保护与释放。历史动作来自原实验，切换规划目标不会改写它们。 |
| **3 · 拆开策略**　点击「查看离线消融」，选择「六核 RPC」和 5% 预算 | 比较「去掉样本门槛」与「完整风险选择」的第 2 组。再切回「双核正式」，查看等待更多证据错过了哪些改善。 |

两份 DeepSeek 答复来自真实在线调用，控制台展示保存的会话。模型只调用只读工具，准入由本地规则判断。另有六个本地预设，浏览器回放不会修改内核。

## 实验结果与边界

**双核正式批中，动态保护相对等权分组的高压前台 P99 配对降幅中位数为 27.06%。** 这项收益来自默认调度器下的 cgroup v2 调权。独立联调复现了保护与释放动作，未复现延迟优势。

| 验证对象 | 对照与观察 | 复核材料 |
|---|---|---|
| V3.0.2 · 25 轮 | 相对共享组，过载 P99 配对降幅中位数 81.68%，后台吞吐损失中位数 1.73%。包含分组效果 | [逐轮数据](docs/v302.csv) |
| V4.0.2 · 32 轮 | 相对等权分组，高压 P99 在 8 组中有 7 组改善。8 组均完成两次保护与释放。相对固定高权重，低压后台吞吐变化中位数 −0.74%，未达目标 | [逐轮数据](docs/v402.csv) · [复核结论](results/验收结论.md) |
| 独立联调 · 8 轮 | 相对等权分组，高压 P99 配对降幅中位数 −7.38% | [配对数据](results/integration.csv) |
| sched_ext 自动往返 | 双核压力触发 default → Rusty → default，加载 323 ms，恢复 102 ms。验证切换与恢复能力 | [往返记录](scx/eulerscope/data/trip.json) |
| 六核 RPC · 5 组复测 | LAVD 首组 P99 降低 50.76%，其余四组升至秒级。未观察到稳定的调度器收益 | [对比图](docs/figures/multicore.png) · [配对数据](results/multicore.json) |

V3 和 V4 的基线不同，降幅分开报告。V4.1 两轮中止，未计入正式结果。完整实验条件及限制见[技术报告第 6 章](docs/report.md)。

## 等待更多证据，值得吗？

在双核正式批的离线复盘中，每次只读此前的配对结果，再决定下一组是否采用 V4。等待五组证据后，完整规则仅在最后三组采用 V4。保持等权的五组按零改善计入，八组平均降幅为 **6.47%**。这一指标衡量逐组选择的结果，与固定采用 V4 的配对中位数回答不同问题。

[![双核离线消融。去掉样本门槛后，第 5 组提前采用 V4，八组平均降幅从 6.47% 提高至 11.86%。](docs/figures/ablation-choices.png)](docs/report.md)

在六核 RPC 的相同预算下，若仅凭首组改善选择 LAVD，第 2 组会遇到 **6,162.992 ms** 的 P99，同组默认值为 **7.600 ms**。完整规则因样本不足全程等待，既避开了退化，也错过了首组收益。这里使用历史配对进行事后分析，没有新增真机测量。

[预算超限过程](docs/figures/ablation-budget.png)　·　[顺序敏感性](docs/figures/ablation-order.png)　·　[11 种方案逐组结果](results/ablation.json)　·　[选择器源码](agent/ablation.py)

## 本地运行与核验

在解压目录打开终端，确认 `python3 --version` 为 Python 3.11。若有多个版本，可将命令中的 `python3` 换成 `python3.11`。以下命令只用标准库，均可断网运行。完整测试建议使用 Linux 或 macOS，并允许本机回环连接。

```sh
# 复算两份 DeepSeek 会话中的工具返回、证据引用和准入结果
python3 -EsB -m agent.recordings

# 复算三批数据、两档预算和 11 种选择方案
python3 -EsB -m agent ablation

# 检查文件清单、171,000 条任务记录、199 项测试及 900 个历史窗口
python3 -EsB verify.py
```

`throughput_pass False` 表示低压吞吐目标未达到。最后的 `PASS` 表示数据、计算与程序验证通过。

**输入自己的目标。** 运行 `python3 -EsB -m agent studio` 后打开终端打印的网址。默认地址为 [本机控制台](http://127.0.0.1:8765/)，端口占用时自动换用空闲端口。保持终端打开，按 Ctrl+C 停止。macOS 也可双击 [启动控制台.command](启动控制台.command)。自定义表单只在本地复算。可选的 DeepSeek 在线调用、授权要求和数据范围见[运行手册](docs/usage.md)。

```sh
# 保存单次离线规划，输出文件名须未被占用
python3 -EsB -m agent copilot "优化前台 P99，后台吞吐损失不超过 5%" --block 2 --html my-plan.html --out plan.json

# 单独检查和演示 CPU 调度路径
(cd scx && python3 -EsB -m eulerscope doctor && python3 -EsB -m eulerscope demo)
```

`scx` 子工程的 `doctor` 显示 `1.0.0-rc3.4` 和 `"offline": "PASS"`，版本号属于独立 CPU 调度模块。重复导出时请更换两个文件名。遇到 `No module named agent`，请先回到同时含有 `verify.py`、`agent/` 和 `scx/` 的目录。

## 仓库导航

| 想核对的内容 | 目录与入口 |
|---|---|
| 同一目标如何得到不同建议 | `agent/` 负责规划和风险判断，`dashboard/` 提供页面模板。[从第 2 组跟踪一次决策](docs/guide.md) |
| 动态调权和 CPU 调度 | `live/` 保留 Linux 控制器，`scx/` 是独立调度子工程，`scheduler/r2/` 保存后端。[运行环境及执行边界](docs/usage.md) |
| 数据能否复算 | `data/` 保存窗口输入，`results/` 保存逐请求数据和会话，`docs/` 保存报告、配对表和图。[数据字典](docs/data.md) |
| 如何防止回归 | `tests/` 覆盖主程序，各子工程另有测试。[提交版入口测试](tests/test_submission.py) · [统一核验脚本](verify.py) |

### 从源码追踪一次决策

| 环节 | 入口 |
|---|---|
| 观测与反馈 | [eBPF 唤醒探针](live/wait.bpf.c) · [统一观测接口](live/eulerscope/observation.py) |
| 规划与工具调用 | [统一规划器](agent/copilot.py) · [只读工具注册](scx/agent/llm/tools.py) · [风险评估](agent/risk.py) |
| 前台动态保护 | [策略 Skill](live/eulerscope/v402.py) · [仲裁器](live/eulerscope/arbiter.py) · [执行与读回](live/eulerscope/executor.py) |
| CPU 调度 | [scx 专项](scx/README.md) · [学习型控制器](scx/eulerscope/learned.py) · [R2 调度后端](scheduler/r2/resourcectl) |
| 复现与审计 | [系统架构图](docs/figures/architecture.png) · [执行日志审计](agent/integration.py) · [离线验收](verify.py) |

---

2026 年全国大学生计算机系统能力大赛 · 操作系统设计赛 · 中西部与华南区域赛 · 功能挑战赛道
