# 波形回放测试机源码验证（2026-12-28）

主机 192.168.1.50，Python 3.13.5。独立目录 /tmp/relay-playback.wPKbZagV，使用 ~/Relay-main/.venv/bin/python 和运行目录的校准文件副本。上传包 SHA-256 为 2793a4f3ffca684a5d603c3ee338a602934e9b00d20f157c0d5ab9171f16b65d。源码包在本地和远端校验一致。

| 检查 | 结果 |
|---|---|
| SysEngine.py --self-check | SELF_CHECK_OK |
| 回放、功率振荡、终止时标、自动准同期 | 26 项通过，含跨线程 EngineBridge 跟随开出与动作停机 |
| 校准安全、兼容性 | 36 项通过 |
| 本机回环 WebSocket | 未验证组合在使能功放前拒绝。替换为模拟硬件并模拟已验证组合后，100 Hz 样例展开为 5 点，4 次开出变位，首点至终止确认 50.401 ms |

终止时标测试中的 expected test failure 为主动注入的回调异常，断言通过。原服务 relay-protection 保持 active，前后 PID 均为 129911。未切换发布版本，未改动设备校准或实机能力配置。临时目录中的 test.log、cal-tests.log、ws.log 和 loopback.py 可能在重启后清除。

所有硬件响应均由模拟网关提供。上表不证明物理输出、原速精度、实际接点时延或保护动作。实测前仍需确认接线隔离、允许输出范围、采集设备和服务切换窗口。
