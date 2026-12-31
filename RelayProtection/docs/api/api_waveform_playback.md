# 波形回放 API 与后端联调说明

## DDS 有限回放（2026-12-29 r7）

按键触发由 next_node 启动，时间触发等待 waitMs，开入接点触发使用指定的 inputs 和 logic。默认等待时模拟量为零，勾选自动模拟则输出所选起点首周波的 DDS 拟合值。开出按初始设置执行。触发后按选定区间和有限重复回放一次，最长 15000 ms。回放中开入 A、B、C 相对进入回放时任一变位即停，R 用于合闸。独立保留 GPIO20 下降沿保护和手动结束。

有效一次侧变比取二次额定值除以一次额定值，二次侧取 1。缺少变比的旧文件以 demo 数据反推估算，电压首周波峰值与 69 V 的峰值等效量比较，电流全段峰值与 5 A 的峰值等效量比较，商取最近正整数后取倒数，再按输出限制收紧。此规则未经厂商确认，带电前核对每相幅值。DDS 误差为计算结果，实测待验。

报告的 initialInputs 记录进入回放首点时的八路开入原始电平，顺序为 A、B、C、R、a、b、c、r。未进入回放时为 null。inputs 记录结束时的电平。两者以及 DI 事件的 state 均为低电平闭合、高电平断开。等待触发时的事件 elapsedMs 为 null，单独显示在变位记录中。

## 早期单次回放协议（兼容旧请求，以下为历史资料）

依据测试机 ~/fault-replay-43dcfa7/waveform-playback.md 的[六相前端协议快照](waveform_playback_frontend.md)和[试验原理](waveform_playback_method.md)。前端当前为本地演练版。保留移动镜像 canControlTrial=false。

## 已确认输入

使用 waveform_playback / start，字段直接放在 params。前端解析 COMTRADE，按原采样率 hz 提供 n 点二次侧瞬时值。analog 按电压、电流同类自由一对一映射至 Ua…Uz、Ia…Iz，未映射通道不输出。前端已处理变比、单位和倍率，后端不再缩放或乘 √2。现有前端仅接受单速 ASCII CFG/DAT；不得平均多速率或自动重采样。

## 实机核对（2026-12-28）

192.168.1.50 运行 /opt/RelayProtection/SysEngine.bin。磁盘 /opt/FPGADownload/fpga.bit 的 SHA-256 为 f5d67ddfebc4949ff5ec02794b41e758bb8d97f40a2d5bd5ed3ae0be5123a282，与 deploy/fpga/bac/fpga.bit 一致。文件头为 6slx25ftg256，日期 2026-06-24。未能从文件确认当前芯片配置。协议、编码器及运行程序可见符号中未发现专用样点回放接口。现有 USEEngine.runStep 由主机逐点定时翻转，无法仅凭 interval 证明原速输出精度。

## 停止方式

点击右侧“结束试验”手动停止，或在末点保持完成后自然结束。“开入开出”沿用公共接点翻转组件。前端默认选 A、B、C，逻辑或。params.stopOnDi 为 {"logic":0,"inputs":[0,1,2]}，接点编号 0–7。相对首点生效时的开入状态，0 表示任一所选接点翻转，1 表示全部所选接点同时处于翻转状态。未选或未传时关闭自动结束。开入启动帧不会重复触发结束。命中时立即停止，取消待执行开出。异常与断线保护保留。

## 有限区间重复（9B、10A 已确认）

沿用 params.repeats，允许 0 至 2 个按起点升序且互不重叠的区间。相对截取段的零基点号满足 0 ≤ from < to ≤ n，区间左闭右开。count 为含首次的正整数次数。区间外各点仅播放一次。空数组表示整段一次。总点数 N = n + Σ((to − from) × (count − 1))，总时长 1000N/hz 毫秒，不得超过 2147483647 毫秒。

全局点号 k 从零开始，目标时刻为触发后 k/hz 秒。每轮末点 to−1 保持一个采样间隔后，若仍需重复则直接回到 from，否则继续下一点或结束。不补零、不插值。模拟量和映射数字量使用相同索引。全程仅触发一次，保留开入基线、动作计时和待执行的延时开出。报告 played 和 total=N，手动停止可提前结束。

USEEngine 每次进入步进节点重新建立计时起点。优先按展开顺序连续编排，展开前校验容量。须实测跨区间间隔及末点保持，不能保证时序时拒绝启动。

## 开出控制（12D 已确认）

按 output.mode 三选一，等待期间采用 output.initial。触发后按下列规则执行。

- follow_abc：DI1 至 DI3 闭合后对应 DO1 至 DO3 延时 tripMs 断开，DI4 闭合后三路延时 closeMs 闭合。同路新指令替代尚未执行的旧指令。
- delay_flip：自触发起等待 flipMs 后全部开出反相，保持 holdMs 后恢复初态。holdMs 为 0 时保持至结束。重复区间不重新计时。
- digital_playback：按 output.channels 将数字列映射到 DO1 至 DO8，null 保持初态。至少映射一列，按模拟量相同点号和重复顺序更新。

手动结束时取消未到期的开出任务并复位。

## 试验报告（13C 已确认）

通过 sendReport 汇总一次，不自动判定合格与否。包含文件名、采样率、截取范围、重复配置、触发方式、停止原因（正常完成、手动停止或异常）、实际回放时长、已输出点数 played 和总点数 total。时间从正式触发算起，不含等待时间。

- 记录全部可观测 DI/DO 变位及最终状态。事件沿用 ms、signal、state、elapsedMs。触发前 ms=0、elapsedMs=null，触发后 elapsedMs=ms+first×1000/hz−input.originMs。跨重复区间累计计时。区分实测开入、已执行开出命令和硬件反馈，未执行的计划不计作变位。
- 通道表包括录波源名、目标、单位、一次/二次侧、用户倍率和数字量映射。当前启动包缺少文件名及模拟量源信息，前端可在 params 中附带 file、outputs，后端原样回传，缺失时为 null，由前端合并冻结的源信息。不得从样点反推倍率或再次缩放。前端离线预览与设备报告分开标识。

## 节点与回调

1. 检查控制权、空闲状态、帧长、列长、有限值、量程、时基、重复参数和展开容量。优先由 EngineCtrl 封装经验证的专用接口。未确认能力或不支持原速时在启动前拒绝，不下发。
2. 节点 1 等待触发（11A）。等待期间所有模拟量通道的直流及交流幅度均为零，不提前输出首点。按键经 onWebCommand 接收 trigger，定时经 timeoutId，开入由 onDi 按消抖后或/与条件判断，经 self.ctrl.trigNode 进入节点 2。前端应固定 trigger.simulate=false，后端对 true 明确报错。开出初态按 output.initial 单独处理。
3. 节点 2 按 repeats 顺序执行有限回放，模拟量与映射数字量同步。当前采用 ApiNodeData mode=2，层 0 为瞬时值，交流清零，base 为首点，每点经 physDictToReg 校准量化后再取相邻寄存器差值生成 steps，避免直流偏置重复累加，interval 为 1000/hz 毫秒。验证量化累积误差、首末点保持、跨段同步和 DO 分辨率。专用接口若可用，改由硬件计时。开出三种模式按前端协议执行。
4. onUpdate 记录实际进度及硬件时标，onDi 记录变位，按前端公式计算 elapsedMs。末点保持完成后经 countOverId 进入终止节点并停止输出，手动停机立即中断，手动停止取消待处理事件，异常 sendError 并停机。sendReport 仅提交一次，区分设备事件和离线预览。
5. ApiWaveformPlaybackTest.py 已注册。模拟测试覆盖越限、缺列、重复边界、自然结束、三种触发前模拟量归零、触发后首点、同步、动作和中止、报告字段与去重；前端样例应得 Ua=[1,2,1,2,3]、DO1=[0,1,0,1,0]，共 5 点、50 ms。原速精度需单独实测。

## 联调边界

- 本地控制端沿用前端协议示例。手动模式收到等待节点后发送 {"cmd":"trigger"}，停止发送 {"cmd":"stop"}。可选 outputs 每行提供 output、name、unit、side、scale，与 analog 一一对应，仅用于报告。未知侧别禁止实机输出。
- 现有 WebSocket 单帧上限 1 MiB。此版本一次性编译，展开后至多 100000 点、300000 个模拟量值，时长小于 2147483 ms。输入消抖不超过 HWConfig.MAX_DBNC。超限拒绝，不截断。
- 运行目录 config/waveform-playback-verified.json 是由设备调试人员维护的 JSON 数组，缺失或空数组时禁止回放。每项包括实测采样率 hz、开出模式 mode、该组合验证通过的最大模拟通道数 maxChannels。不得从启动包导入。当前未放行任何实机组合。更换固件或硬件后需重新验证。
- 验收需独立采集模拟输出和开出，检查负值、跨零、首末保持、重复边界、最密集数字量翻转至复位延迟。主机调度模拟量与开出，模拟测试不能证明物理同步。禁止仅依据模拟测试填写实机配置。
- report.data 中 reason 为 completed、stopped、tripped（开入动作）或 error。trip 在开入动作时包含 changed 位图、当前状态和时标，否则为 null。durationMs 从首点确认至终止确认，含复位通信时间。开出事件表示命令确认，未独立测量接点。运行前校验失败仅返回 error 和 stop。

在 RelayProtection 目录运行 python -m pytest tests/test_waveform_playback.py -q。测试使用模拟硬件和临时模拟能力，不修改实机配置。
