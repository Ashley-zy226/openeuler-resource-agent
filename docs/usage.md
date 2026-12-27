# EulerScope V5.2.0 运行手册

所有命令在包含 `verify.py` 的仓库根目录执行。建议使用 Python 3.11，Linux 和 macOS 可将 `python` 替换为 `python3`。

## 首次复现

1. 直接打开 [EulerScope.html](../EulerScope.html) 可断网查看历史记录。
2. 执行 `python3 -EsB verify.py --quick`，对照[源码导读](guide.md)复核预算和调权。若文件校验失败，请先查看报错中的相对路径，在完整、未修改的解压副本中重试。自行覆盖校验清单会失去原始比对依据。
3. 执行 `python3 -EsB verify.py` 复算逐请求数据，检查规划、消融、四组测试和两批历史回放。需允许本机回环连接。低压吞吐未达标的 `throughput_pass False` 与最后的离线核验 `PASS` 可以同时出现。

## V5.2 统一规划与工具调用

双击 EulerScope.html 可看到两份 DeepSeek 实际会话与六份本地规则规划。HTML 直接内嵌已核验的历史结果，既不发起新请求，也不读取凭据。点击 E 编号检查工具返回，在工具列表下展开请求统计。运行 `python3 -EsB -m agent.recordings` 可离线重算两份记录中的工具输出，核对调用顺序、引用和本地判断。

自定义目标需要启动本机服务。macOS 可双击项目根目录的 `启动控制台.command`，保留终端窗口。若端口占用，以新窗口实际打印的网址为准。也可运行以下命令，打开终端显示的地址。默认使用 http://127.0.0.1:8765/ ，若端口已被占用，服务会选择其他空闲端口。服务只绑定本机，按 Ctrl+C 停止。选择历史区组只改变回放样本，同批配对统计始终使用该批所有区组。

~~~sh
python3 -EsB -m agent studio
~~~

命令行也能生成独立的单次交互报告。两个输出文件名必须不同且未被占用，父目录须已存在。默认分析正式批次，可选联调批次。文本损失预算与 --max-loss 同时给出时取更严格值，默认 5%，只接受 0 至 100。文字示例为“后台吞吐损失不超过 5%”。前台降幅等其他百分比会被拒绝，以免误作预算。未知目标只读。目标分类采用关键词，复杂指令请先核对 request 中的场景与预算。

~~~sh
python3 -EsB -m agent copilot "优化前台 P99，后台吞吐损失不超过 5%" --block 2 --out plan.json --html my-plan.html
python3 -EsB -m agent copilot "降低前台延迟" --max-loss 1 --dataset integration --block 2
~~~

可选在线模式需要在本机配置 DEEPSEEK_API_KEY 并指定支持工具调用的可用模型。只有显式选择 --online 才向 DeepSeek 发送目标、目标参数、注册工具说明及被调用的历史指标，包括窗口变化、计算任务记录和分组统计。可能产生 API 费用。请勿输入敏感信息。导出页还包含完整的历史回放，发布前检查目标和回答。

~~~sh
python3 -EsB -m agent copilot "六核 pipe_rpc 的前台延迟改善是否稳定" --online --model YOUR_TOOL_MODEL --html review.html
~~~

source=deepseek 表示本次取得有证据引用的在线回答。source=local 表示规则路径，notice 会说明在线降级。两条路径复用同一份工具注册表，先声明计划，随后查询证据。默认限制为 7 轮、10 次调用、会话预算 60 秒。模型可加查公平性和逐轮记录。校验覆盖证据编号、关键百分数取值、实测加载中位数及结论开头，无法保证模型解释完全正确。最终准入由本地 risk.py 决定。工具集没有内核写入口。浏览器自定义表单仅走本地规则。在线样例使用 deepseek-flash，选择两份经复核的会话发布。没有收录凭据、请求头、内部推理或未采纳的草稿。

## 兼容入口 · V5.1 单次目标解析

Python 3.11，标准库。解压后在项目根目录运行。默认离线，明确传入 --online 才向 DeepSeek 发送目标和指定组的变更统计。不要输入密钥、敏感信息或私有业务数据。在线请求可能产生 API 费用。

```powershell
python -EsB -m agent plan "兼顾前台延迟和后台吞吐" --block 1
python -EsB -m agent plan "优先降低前台延迟" --dataset integration --block 2 --online --out plan.json
python -EsB -m unittest discover -s tests -q
```

通过本机环境变量 DEEPSEEK_API_KEY 配置凭据，勿写入工程或聊天。source 为 local 时表示本地规则，deepseek-flash 表示模型输出通过结构校验。接口异常、缺少密钥、输出不合规均降级。输出文件必须不存在。规划仅给出目标类别、候选 Skill 和解释，不支持 --apply，不修改权重或调度器。模型注释为非可信文本，不能当作执行命令。未识别目标保守观测。

historical_evidence 来自原 V4 决策回放，显示触发窗口、读入时刻、CPU 核数、慢请求数和唤醒等待数。该历史数据独立于新目标，不是新策略实测。默认 block 为正式批次 1–8，integration 为联调批次 1–4。在线接口按 https://api-docs.deepseek.com/ 配置。未使用真实密钥验收。该兼容命令不经过 V5.2 多工具规划。

## 只读监控控制台

直接双击 EulerScope.html，选择 8 组正式记录或 4 组联调记录，拖动时间轴或切换回放速度。仅收录各组 V4 动态策略。页面内嵌数据，不需要网络。两批样本分开呈现，不能将联调结果当作稳定正收益。results/dashboard.html 为正式批配对对照。

## 离线消融

在根目录执行 `python3 -EsB -m agent ablation`。默认重算并核对 results/ablation.json，失败时以非零退出码终止。仅在维护结果文件时使用 `--export`。界面直接嵌入由相同算法生成的结果，修改代码后运行 `python3 -EsB -m agent dashboard` 重建页面。所有命令均无需密钥或 root。

| 选择方式 | 判定 |
|---|---|
| 固定基线 / 固定候选 | 每组均选同一侧，提供上下文 |
| 上一组改善 / 历史平均改善 | 分别看前一组或此前全部组的 P99 降幅是否大于零 |
| 仅保留样本门槛 | 有五组历史配对就采用候选 |
| 完整风险选择 | 同时检查样本、收益、最差退化、吞吐预算、超期五项 |
| 五项单独移除 | 每次只删除其中一项，其他条件保持一致 |

自适应方案空历史均保持基线。V4 正式批要求至少五组、改善占比至少 75%、降幅中位数至少 10%、最差退化不超过 5%、最差高压后台损失不超过预算、高压超期为零。联调批仅有低压后台吞吐，高压超期缺失，完整规则拒绝缺测。六核 RPC 使用全程指标，要求至少五组且每组降幅至少 15%，此外检查退化、吞吐预算与超过 5 ms 的应答数不增加。六核收益要求已覆盖退化限制，移除后者可能无影响。

输出中 trace 的 history 是决策时已知的组数，blocked 是阻断原因，take 指采用候选。原始 pairs 的 misses 在 V4 是高压超期数，在六核是相对 default 的超期数增量。六核 cost_ms 累加采用候选组的实测往返耗时，未计入 P99。V4 没有同口径切换耗时，标为 null。sensitivity 对完整策略和去掉样本门槛两种方案枚举组间排列，unsafe_orders 统计出现过退化超过 5% 或吞吐超预算的排列数。

## 只读日志服务

在运行 V5.0.1 联调程序的同一工程目录，使用 python3 -EsB -m agent watch --trial 2。可选联调轮次 2、3、5、8。服务只绑定 127.0.0.1:8765，浏览器打开 http://127.0.0.1:8765 。若来宾无浏览器，可通过已核验的 SSH 连接转发同名本地端口。Ctrl+C 结束服务。仅供专用实验机演示，未获准并行观测时不要启动。正式测量默认关闭监控，避免额外开销。

独立进程读取 live/formal/02-v4/events.jsonl 等文件，从首条完整记录开始，等待后续换行。/events 为只读 SSE 接口。每次连接均从头显示，已有文件可能全为历史数据。中止、序号异常或断线时停止更新。页面不下发调度请求，记录齐全不代表独立状态核验通过。已有 Linux 实验机只读 SSE 联动记录，读取历史文件和实时控制实验应分别解释。

## 统一执行器联调

在项目根目录使用 Python 3.11。下列离线命令不写内核、不连接虚拟机。

```bash
python -EsB -m unittest discover -s tests -q
python -EsB -m agent loop
python -EsB -m agent loop --dataset integration --events integration.jsonl
python -EsB -m agent audit --journal tests/journal1.jsonl
```

## 数据流与边界

- loop 使用实测的 200 ms 观测输入，按原始试验起点对齐单调时间。依次经过 Stream、ForegroundSkill、Arbiter、ResourceExecutor、模拟读回。仅事后比对原决策。block 为 8 轮 V4 动态策略共 600 窗，integration 为另批 4 轮共 300 窗。replay 保留旧适配器用于对照。
- --events 写入新文件，禁止覆盖。每行包含 schema、mode、dataset、block、window、busy、pending、action、intent 和 receipt。busy 单位为核，pending 为未完成任务数。模拟请求 ID 不等于真机请求 ID。此导出仅适用于离线回放。
- live/ 是与联调证据清单一致的原始执行包，保留独立导入环境。V5 的 live 命令校验清单后以子进程调用它。执行器写意图后刷新磁盘，核验身份、读回权重并记录回执。请求超时沿原 ID 查询。正常退出及异常展开时尝试恢复。强杀留下未闭合会话时阻止再执行，不删除日志，不自动接管未知进程。/run 日志不保证跨重启保留。
- audit 检查日志会话、请求 ID、权重变化、时间及闭合状态。未闭合时保留现场，核对原 PID、cgroup 及权重归属，禁止直接重试。tests/journal*.jsonl 为脱敏联调日志。
- scheduler/r2 为原后端。python -EsB -m agent status 仅在原 Linux 实验机查询。CPU 调度器及后台配额路径未开放真实自动执行。results/dashboard.html 是历史静态看板，实时日志见上述 watch，模型规划走独立命令行入口。

## 专用 Linux 环境

仅在重新安排真机联调后使用。先看 live/RUN.md，遵守原机、时钟和环境检查。HOST.txt 位于 live/。先在干净副本中运行 python3 -EsB -m agent live --stage ready。pair 和 continue 阶段需要显式 --apply，并遵守原先的分段确认。pack 阶段无需 --apply。不得重跑已启动阶段。原生 fcntl、eBPF、systemd 及 cgroup 未在 Windows 实测。调度器二进制由专用实验机提供。控制台模板见 dashboard/index.html。


### 运行前检查

在 openEuler 上使用带 BPF、BTF、sched_ext 和 cgroup v2 CPU 控制器的 Linux 6.12，准备 systemd、clang、BPF 开发头文件、libbpf.so.1 和 Python 3.11。原实验机绑定了 R2 后端文件摘要、路径和双核配置。[原始实验步骤](../live/RUN.md)中的独立交接包名称只适用于当时的实验。当前仓库已包含解压后的 live 目录，使用根目录的 agent live 命令，勿在当前目录再次解包或与 scx 专项并行运行。离线检查不依赖真机配置。

### 提交版差异

保留 V5.1.0 策略、阈值和调度后端。修正 live/run.sh 退出钩子读取阶段名的方式，失败时保留检查结果，增加 bash live/test_stop.sh 离线测试并更新清单和入口固定摘要。监控测试先解析 macOS 临时目录真实路径，运行时仍拒绝意外符号链接。历史回执与 scx 往返数据经脱敏，固定校验值随附。上述包装修订已离线检查，未重新运行真机性能测试。
