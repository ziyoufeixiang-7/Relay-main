# Mobile network integration audit — 2026-11-30

Production baseline: backend 0d74250; frontend b18222b; compared with frontend origin/develop 9b1d513.

| Frontend development service | Backend owner | Result |
| --- | --- | --- |
| control_gateway/service.py | comms/mobile_control/service.py and integrated.py | Already integrated on engine port 8080; no independent gateway required |
| network_manager.py / hotspot setup | services/mobile_network | Already packaged; socket, installer, init, Updater and first-start bootstrap present |
| wired_network.py / deploy_wired_direct_test.py preparation | services/mobile_network | Fixed: production startup prepares inactive profiles; test-only gate removed |
| test_device_config.py | mobile_control and mobile_network | Explicit test enrollment retained; normal production does not require enrollment |
| GNSS, system clock, railway and automatic tests | Separate features | Excluded from mobile networking migration |

The standard installer revision changes the generated service environment so --ensure does not incorrectly reuse the old test-gated service. Every service startup prepares wired profiles, including preserve-once install handovers, without activating them. Existing managed profiles are verified and reused. Missing hardware/conflicts are reported as wired errors without disabling Wi-Fi/hotspot control. Direct mode remains an explicit local idle operation. Defaults remain eth0, tester 192.168.60.1/24, computer 192.168.60.2, mask 255.255.255.0, no gateway or DNS.

A complete deploy/build.sh compilation packages all five network runtime files. deploy/init.sh, Updater and native bootstrap all install the same backend-owned helper; no frontend directory is needed. Source-only synchronization does not activate these fixes in /opt/RelayProtection. Physical cable acceptance is pending; isolated tests are not hardware acceptance.
