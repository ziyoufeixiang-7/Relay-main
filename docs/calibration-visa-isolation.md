# Calibration VISA crash isolation

Pi50 runtime journal on 2026-11-30 13:55:21 shows VISA discovery warnings followed by SIGSEGV and systemd restart. This loses the socket and the in-memory calibration authorization. The exact native driver fault is not established by these logs.

All calibration VISA discovery, sessions and SCPI I/O now execute through logic/VisaWorker.py in a child process. Native SysEngine.bin dispatches --visa-worker before any FPGA/serial/GPIO initialization. Worker crashes/timeouts become calibration errors and existing calibration cleanup disables output; they cannot terminate the WebSocket engine. There is no automatic replay of failed instrument I/O. A subsequent explicit connection starts a fresh worker. Existing hardware protection and calibration math remain unchanged.

The frontend propagates actual command submission failures, resets calibration auth on disconnect, times out unanswered authorization, ignores auth replies when no authorization is pending, and destroys old calibration error dialogs when reauthorizing. The calibration password is no longer written into browser logs.

Unit validation must mock logic.VisaWorker.ResourceManager for in-process calibration mathematics; child protocol tests supply a fake pyvisa module through an isolated PYTHONPATH. Never let mocked FPGA calibration tests discover real instruments. Worker protocol tests do not energize hardware. Physical calibration accuracy/real DMM acceptance still requires a properly connected reference instrument.

This change requires a complete native backend build; updating external network scripts alone does not apply it.
