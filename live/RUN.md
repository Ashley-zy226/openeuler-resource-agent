# EulerScope × A 面 V4.0.2 联调

这是独立联调包。B 面已接好实验驱动，A 面无需复制文件、改代码或覆盖 V4 原目录。只测 2 vCPU 下的前台动态权重与 equal 等权基线。R2 只查询状态，不切换 scx，不调用大模型。每轮 8 个后台 worker 和 1 个前台进程，15 秒，3000 个周期任务，75 窗。原 controller.py 只供独立复算。

## 1　准备

使用原比赛专用 openEuler 虚拟机，接电、最佳性能，保持清醒。保留旧实验，暂停其他 Agent、调权工具和压测。按原有流程完成批前时钟健康检查并保存原件。发生挂起、重启、跳时、主机身份变化或健康检查失败就停止。本包不会调整时钟。

将压缩包放在来宾新建的空目录，核对 B 面提供的摘要。使用来宾 root 终端。依赖原机 /usr/bin/python3 3.11、clang、BPF 开发头文件、libbpf.so.1、systemd、cgroup v2 和原 R2。不要在 Windows 上解压后再复制。

~~~bash
sha256sum EulerScope-A-V402.tar.gz
tar -xzf EulerScope-A-V402.tar.gz
cd EulerScope-A-V402
bash run.sh ready
~~~

ready 只创建本地检查文件、锁及编译探针，运行离线测试和回放，查询系统状态。不会加载探针、启动压测或调权。它固定当前启动周期、enable_seq 与最近请求快照，核验原 R2 双文件指纹。需看到 15 项测试 OK、600 窗回放、checks=PASS、start_authorized=false 和 exit_code=0。核对本次机器基线及宿主状态，填写 HOST.txt。预检通过不会自动启动后续实验。

## 2　仅在机器负责人明确同意本次真机联调后执行

~~~bash
bash run.sh pair --apply
~~~

这一步实际加载 eBPF 探针，在临时委派组内运行 equal → EulerScope V4。只有动态轮可调整 fg/cpu.weight，允许 100 ↔ 1000。终端需显示 PASS、exit_code=0。查看 result-1.json 中 cycles_ok 为 true，确认两次保护与两次正常恢复，low_entries 为空。核对 after-1.json 为 default / disabled，无托管 PID 和在途请求。若只做联调，到这里直接转第 4 步。

## 3　可选的反序对照

仅在首组通过、环境连续无变化且已同意完整四组测试时执行一次。任一异常立即停止，不补跑。

~~~bash
bash run.sh continue --apply
~~~

第 2、3 组均为 V4 → equal，第 4 组为 equal → V4。共 4 组 8 轮，24000 个任务。summary.json 为四个配对百分比的中位数。high_p99_drop_pct 正值表示高压延迟降低，low_bg_change_pct 正值表示低压后台吞吐提高，两者均以 equal 为对照。保留所有负收益。PASS 只代表控制与完整性验收，不代表性能达标。不能合并到旧版 32 轮或替代 fixed 对照。

## 4　结束、异常与回传

任何非零退出、STOP、时钟漂移、挂起、归属冲突或异常中断都不得重试或进入下一阶段。等待 systemd 实验结束，核对 /root/three-cli-r2/resourcectl sched status 和内核状态。若 /run/eulerscope-v402.jsonl 有未关闭会话，保留原件，停止并联系 B，禁止删锁、改日志或盲目写回。旧工具不共享新执行器的锁。

完成批后健康检查，补全 HOST.txt。成功和失败均执行以下命令。

~~~bash
bash run.sh pack
~~~

回传上一级目录中的 A-EulerScope-*.tar.gz、终端输出的 SHA-256、批前后健康检查原件和异常说明。打包不重新启动实验。若未能打包，保留现场并回传终端输出。材料含实验进程和机器标识，请私下传给 B，不公开提交。

## 证据与边界

- 采集、负载、探针和复算来自 A 面冻结 B-V402-formal.tar.gz，摘要 9f3fb4cf498c85ae7c8ce298ac93fd7295e68cc00ce2d5ac00271f4d9c4d981a。联调驱动替换了旧策略及 WeightTool，独立复算保留 A 的原始判据。
- 真实执行入口只使用内置 live_foreground，保留资源身份、权重回读和请求审计。journal-N.jsonl 为本组新增记录。每窗核对失败或保护周期不完整均停止。当前环境只完成离线联测，首次真机结果由 A 面回传确认。
