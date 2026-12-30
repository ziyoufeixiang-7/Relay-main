# 波形故障回放 JSON 通讯契约（六相开发版）

> 当前 117 号机页面见 [连续回放协议](api_waveform_playback.md)。以下为早期契约与兼容测试样本。

## 范围
入口为波形回放 → 回放与结果。实现见 src/views/general-test/store/replay-trial.ts 的 prepare、control 和组件 ReplayTrial.vue。当前支持导出启动 JSON、本地演练与报告下载。下列消息用于前后端对接，尚未在 0.0.182 的设备网关注册。镜像模块 canControlTrial=false，不能作为执行通道。本版不发送 WS 命令，无设备应答、网络分包、实时功放输出或保护动作判定。后端应先确认控制权、空闲状态、帧长及设备额定限值，拒绝未知命令、非法值及越限输出。未确认能力时禁止自动下发。

## 前端到后端 · 启动
单个 UTF-8 JSON 对象。所有列出的字段必填，时间为毫秒，布尔 true 表示启用或闭合。示例为 3 点短片段。
```json
{"module":"waveform_playback","cmd":"start","params":{"hz":100,"first":0,"n":3,"repeats":[{"from":0,"to":2,"count":2}],"trigger":{"mode":0,"waitMs":20,"simulate":false,"logic":0,"inputs":[0,1,2]},"input":{"names":["A","B","C","R","a","b","c","r"],"debounceMs":15,"originMs":0.2},"output":{"mode":"digital_playback","initial":[false,false,false,false,false,false,false,false],"tripMs":20,"closeMs":20,"flipMs":0,"holdMs":0,"channels":[0,null,null,null,null,null,null,null]},"analog":{"Ua":[1,2,3]},"digital":{"0":[0,1,0]}}}
```

| 路径（除根字段外均在 params 下） | 类型 | 定义及约束 |
|---|---|---|
| module / cmd | string | 根固定 waveform_playback / start |
| hz | number | 单一采样率，正数，Hz |
| first / n | integer | 原文件零基首点，非负 / 截取点数，正数。起止毫秒分别乘 hz/1000 向上取整，左闭右开，终点不超过文件时长和 25000 ms |
| repeats | object[] | 0 至 2 段，按起点升序，不重叠 |
| repeats[].from / to / count | integer | 截取后的相对点号，0 ≤ from < to ≤ n，count ≥ 1 含首次。总点数为 n 加各段长度乘 (count−1)，总时长不得超过 2147483647 ms |
| trigger.mode | integer | 0 按键，1 等待指定时间，2 开入翻转 |
| trigger.waitMs / simulate | number / boolean | 模式 1 等待时长 / 请求模拟故障前状态，离线只保存该请求 |
| trigger.logic / inputs | integer / integer[] | 0 或、1 与。零基 DI 列表，模式 2 非空。或取选中接点翻转，与取所选全部闭合。防抖后生效 |
| input.names | string[8] | DI1 至 DI8 名称，默认 A B C R a b c r |
| input.debounceMs / originMs | number | 防抖确认时长 / 原文件中的计时起点 |
| output.mode | string | follow_abc、delay_flip、digital_playback 三选一 |
| output.initial | boolean[8] | DO1 至 DO8 初态 |
| output.tripMs / closeMs | number | follow_abc 时 DI1 至 3 闭合后对应 DO1 至 3 延时断开，DI4 闭合后三路延时闭合。同路后指令替代待执行指令 |
| output.flipMs / holdMs | number | delay_flip 时从触发起延时，全路反相，保持后恢复，保持 0 表示持续至结束 |
| output.channels | (integer 或 null)[8] | digital_playback 模式 DO 顺序映射到零基数字列，null 保持初态。至少选择一列 |
| analog | object | 至少一列，键仅 Ua Ub Uc Ux Uy Uz Ia Ib Ic Ix Iy Iz，值为 n 个有限瞬时值，电压 V、电流 A。未映射通道禁止输出 |
| digital | object | 仅包含所用列，键为十进制零基列号字符串，值为 n 个整数 0 或 1，未用时为空对象 |

各等待、延时及计时参数为 0 到 2147483647 的有限数。只支持单速 ASCII CFG/DAT，连续样本、无通道时偏。同类一对一映射。瞬时量为 (a × raw + b) × 单位因子 × 用户非零倍率，kV/kA 因子为 1000，V/A 为 1。P 侧再乘二次额定值/一次额定值，S 侧直接使用，不乘 √2。侧别未知只演练。后端不得重复换算。示例展开后 Ua 为 [1,2,1,2,3]，DO1 为 [0,1,0,1,0]。

## 运行控制
本地 control 使用下列对象。仅等待按键时允许触发，停止取消待处理事件和定时器，保留最后状态。设备侧停机需另行确认输出安全复位。
```json
{"cmd":"trigger"}
```
```json
{"cmd":"stop"}
```

## 事件与结果
以下为演练生成的事件对象及拟对接的返回数据格式。后端消息封装、确认、错误码、断线策略和协议版本尚待双方确定。不可将浏览器时间当成硬件精度。
```json
{"ms":10,"signal":"DO1","state":true,"elapsedMs":9.8}
```
ms 为触发后相对毫秒，触发前记 0。signal 为 DI1…DI8 或 DO1…DO8。state 为布尔新状态。elapsedMs 为 ms + first × 1000 / hz − originMs，触发前为 null。

报告 JSON 字段如下，均为必填。

| 字段 | 类型 | 含义 |
|---|---|---|
| source / file / preview | string / string / boolean | 固定 offline、CFG 文件名、侧别未知标志 |
| status | string | 下载时为已完成或已停止，运行态为等待触发、回放中 |
| settings | object | 启动 params 去掉 analog、digital 的冻结快照 |
| outputs | object[] | 每项 output、name、unit、side 是输出名、源名、V 或 A、P 或 S 或 ?，scale、min、max 是数值倍率和截取全段极值，非实测值 |
| played / total | integer | 已执行点数 / 展开总点数 |
| inputs / contacts | boolean[8] | 最终开入 / 开出状态 |
| events | object[] | 全部接点事件，结构见上例 |

## 后端实现留空区
待设备端提供执行模块及联调记录。
