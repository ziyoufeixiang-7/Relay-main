# 功率振荡试验 API（前端联调版）

对应前端 docs/api-spec/power-swing-test.md 联调评审稿。计算见[试验原理](power_swing_method.md)。3phase、3phase-portrait 和 6phase 共用相同消息。

## 可用于离线联调的启动示例

以下沿用前端示例结构，将线路阻抗从 1 Ω 改为 10 Ω。原例在 500 ms 前已超过电流量程，且故障点与零内阻的理想系统电源重合，无法求得有限短路电流。

```json
{
  "module": "power_swing_test",
  "cmd": "start",
  "params": {
    "debounce": 15,
    "payload": {
      "model": {
        "zm": {"value": 0, "angle": 90},
        "zl": {"value": 10, "angle": 90},
        "zn": {"value": 0, "angle": 90},
        "en": 57.735, "ratio": 1
      },
      "swing": {
        "motion": 0, "start": 0, "direction": 1, "preTime": 1000,
        "cycles": 5, "period": 1000, "frequency": 50, "automatic": true
      },
      "fault": {
        "time": 500, "type": 0, "direction": 0,
        "z": {"value": 1, "angle": 90}, "limit": 1000,
        "kl": {"formula": 0, "p1": 0.667, "p2": 0}
      },
      "ctrl": {"pt": 0, "ct": 0, "cb": {"sim": true, "trip": 20, "close": 20}},
      "di": {"A": 2, "B": 2, "C": 2, "R": 3},
      "do": {"init": 5, "mode": 1, "flipAll": {"delay": 20, "hold": 50}}
    }
  }
}
```

## 参数与设备边界

- 时间均为整数毫秒。debounce 接受 0–60000 ms 整数，前端原样传递，后端转换到 8 位寄存器前按 83 ms 封顶。基波频率须为正且不超过 HWConfig.MAX_FREQ。电压、电流按校准后的峰值校验，标称上限为 200 V、60 A，越限拒绝启动。1 ms 步进，周期至少 2 ms，振荡及故障合计最多 100000 点。完整时间预算小于 2147483 ms。
- model 的 zm、zl、zn 及 fault.z 均为二次阻抗极坐标，value 单位 Ω，angle 单位 °。en 为二次侧相电压有效值，Em 的模为 en × ratio。正序 ABC，CT 0 指向线路，1 反向。PT 0 母线，1 线路。
- swing.motion 为 0 时 direction 为 1 逆时针或 −1 顺时针。为 1 时按 start 到 end 余弦往返，前端当前预览按线性往返。period 为整周期，cycles 为次数。automatic 为 false 时 preU、preI 为 A 相有效值和相角，直接按给定方向生成三相。preTime 为 0 时跳过稳态。
- 省略 fault 表示纯振荡。time 从进入振荡计，必须早于 cycles × period。进入故障后功角持续变化，按 limit 独立限时。type 0–9 依次对应 AG、BG、CG、AB、BC、CA、ABG、BCG、CAG、ABC。direction 0 正向、1 反向，故障段不超出相应线路或源侧支路。
- 金属性短路，源侧零、负序阻抗暂按正序取值。kl.formula 为 0 时 p1/p2 表示 KL 极坐标，为 1 时按 KR、KX 分别补偿线路电阻和电抗，为 2 时表示 Z0/Z1 极坐标。奇异网络拒绝启动。

## 状态与开关量

1. 节点 1 稳态，节点 2 振荡，节点 3 故障。每段 N 个采样点编为基准值和 N−1 个增量，单点用静态节点计时。故障时间为零时直接进入故障。更新使用 value_update.static，通道 0/1/2 和 6/7/8，层 0 为 [0, Hz]，层 1 为 [峰值, 角度]。
2. di 的 A、B、C、R 对应低四位，上升沿有效。1 记三跳，2 记对应相，R 固定 3。纯振荡仅记录动作。故障时按 ctrl.cb.trip 延时至首个满足条件的采样点分闸。sim 关闭时 trip、close 均为 0。
3. 节点 4 将动作相电流置零，健全相取起始角负荷电流，母线 PT 输出额定相电压，线路 PT 将断开相电压置零。分闸后等待 1000 ms，有重合信号则经节点 7 延时 close 后进入节点 5，按起始角恢复 100 ms。节点 6 触发终止。
4. do.init 为 8 位初始掩码。mode 0 在分闸时全部翻转，重合时恢复。mode 1 在故障开始后 flipAll.delay 翻转，保持 hold 后恢复。delay 小于 limit，hold 为正，二者之和不得超过 65535 ms。停机时引擎复位开出。

## 结果与停止

发送 `{"cmd":"stop"}` 可人工停止。结束时先发送单条 report，再由引擎发送 stop。启用故障以故障首帧为零点，纯振荡以振荡首帧为零点。仅记录各接点首次有效动作，时间单位 ms，未动作填 null。启动失败通过 error.msg 返回。

```json
{"module":"power_swing_test","type":"report","data":{"id":1,"faultEnabled":false,"timeBase":"swing","timeUnit":"ms","reason":"completed","completedCycles":5,"tripA":23.1,"tripB":null,"tripC":null,"reclose":null,"postAccel":null}}
```

### 功率振荡报告补充字段

保留 id、tripA、tripB、tripC、reclose 和 postAccel。以实际到达的硬件节点为准，未到计时起点不推算动作时间。

| data 字段 | 类型 | 含义 |
|---|---|---|
| timeBase | string 或 null | swing 振荡开始、fault 故障开始、null 尚未到达所选起点 |
| timeUnit | string | 固定 ms。结果视图与报告除以 1000 显示秒，保留六位小数。0 为实际动作，null 显示横线 |
| reason | string | completed 振荡完成、faultTimeout 故障超时、tripped 已跳闸、reclosed 已重合闸、stopped 停止 |
| completedCycles | integer | 已完成的整振荡周期数，故障后不再累计 |

无故障只显示跳 A/B/C，启用故障时另显示重合 R 和第 2 次跳 A/B/C。阻抗图根据启动时的模型和特性绘制，非实测录波。以母线为原点、CT 指向线路时，端点为 −Zm 和 ZL + Zn，CT 反向时坐标整体取反。锚点是用户选点，不作为动作位置。旧报文缺省 timeBase 时沿用启动时的故障使能设置。

### 故障报告字段

| data 字段 | 类型 | 返回条件与含义 |
|---|---|---|
| faultEnabled | boolean | 必填，启动时是否配置故障 |
| secondTrip | object | 仅配置故障时返回。tripA、tripB、tripC 为重合 R 后各相首次有效新上升沿距故障起点的毫秒数，未捕获为 null。与首次跳闸共用时间基准，不使用 postAccel 替代 |
| faultPhasors | array | 仅配置故障时返回。依次为 Uka、Ukb、Ukc、Ika、Ikb、Ikc，每项包含 re、im 两个数，单位为 V、A 有效值。由模型按设定故障时刻计算，非实测量。提前停止也可提供模型值，实际是否进入故障以 timeBase 为准 |

第二次跳闸仅统计试验结束前的开入变化，不延长输出或触发第二次故障。兼容旧设备时缺失的时间显示横线。
