"""Translate the power_swing_test WebSocket payload into physical model inputs."""
import cmath
import math

from calc.power_swing import PHASES, number, polar

FAULT_TYPES = ("AG", "BG", "CG", "AB", "BC", "CA", "ABG", "BCG", "CAG", "ABC")


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"Expected integer >= {minimum}, got {value!r}")
    return value


def choice(value, mapping):
    if type(value) is not int or value not in mapping:
        raise ValueError(f"Invalid power swing selection: {value!r}")
    return mapping[value]


def pair(item):
    values = [number(item["value"]), number(item["angle"])]
    if values[0] < 0:
        raise ValueError("幅值不能为负")
    return values


def compensation(kl, line):
    formula = choice(kl["formula"], {0: 0, 1: 1, 2: 2})
    p1, p2 = number(kl["p1"]), number(kl["p2"])
    if formula == 1:
        if abs(line) < 1e-12:
            raise ValueError("KR/KX 需要非零线路阻抗")
        factor = complex(line.real * p1, line.imag * p2) / line
    else:
        factor = polar((p1, p2))
        if formula == 2:
            factor = (factor - 1) / 3
    return [abs(factor), math.degrees(cmath.phase(factor))]


def parse_payload(payload):
    source, motion, control = payload["model"], payload["swing"], payload["ctrl"]
    model = {key: pair(source[key]) for key in ("zm", "zl", "zn")}
    model.update(en=source["en"], rho=source["ratio"],
                 pt=choice(control["pt"], {0: "bus", 1: "line"}),
                 ct=choice(control["ct"], {0: "line", 1: "bus"}))
    swing = dict(mode=choice(motion["motion"], {0: "rotate", 1: "rock"}),
                 startDeg=motion["start"], cycles=motion["cycles"], periodMs=motion["period"])
    if swing["mode"] == "rotate":
        swing["direction"] = choice(motion["direction"], {1: "ccw", -1: "cw"})
    else:
        swing["endDeg"] = motion["end"]
    cb = control["cb"]
    if type(cb["sim"]) is not bool or type(motion["automatic"]) is not bool:
        raise ValueError("automatic 和 sim 必须为布尔值")
    breaker = dict(tripMs=integer(cb["trip"]), closeMs=integer(cb["close"]))
    if not cb["sim"] and any(breaker.values()):
        raise ValueError("关闭断路器延时时 trip 和 close 应为 0")
    manual = None
    if not motion["automatic"]:
        voltage = polar(pair(motion["preU"]))
        current = polar(pair(motion["preI"]))
        manual = ([voltage * phase for phase in PHASES], [current * phase for phase in PHASES])
    inputs = []
    for bit, name in enumerate("ABCR"):
        roles = {3: "reclose"} if name == "R" else {1: "tripABC", 2: "trip" + name}
        inputs.append(dict(bit=bit, role=choice(payload["di"][name], roles), activeLevel=1))
    result = dict(model=model, swing=swing, frequencyHz=number(motion["frequency"]),
                  pre=dict(mode="auto" if manual is None else "manual", durationMs=motion["preTime"]),
                  breaker=breaker, inputs=inputs)
    if "fault" in payload:
        fault = payload["fault"]
        model["kl"] = compensation(fault["kl"], polar(model["zl"]))
        # No separate source zero-sequence impedances in the frontend contract.
        model["zm0"], model["zn0"] = model["zm"], model["zn"]
        result["fault"] = dict(type=choice(fault["type"], dict(enumerate(FAULT_TYPES))),
                               direction=choice(fault["direction"], {0: "forward", 1: "reverse"}),
                               zf=pair(fault["z"]), atMs=fault["time"], timeoutMs=fault["limit"])
    return result, manual


def output_actions(config, fault):
    initial = integer(config["init"])
    if initial > 255:
        raise ValueError("开出初值必须为 0–255")
    mode = choice(config["mode"], {0: 0, 1: 1})
    if mode == 0:
        return initial, None
    if fault is None:
        raise ValueError("延时翻转需要启用故障")
    flip = config["flipAll"]
    delay = integer(flip["delay"])
    end = delay + integer(flip["hold"], 1)
    if delay >= fault["timeoutMs"] or end > 65535:
        raise ValueError("开出延时须小于故障限时，恢复时刻不得超过 65535 ms")
    return initial, [(delay << 8) | (initial ^ 255), (end << 8) | initial]
