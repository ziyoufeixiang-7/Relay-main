"""Validation and finite sample ordering for the six-phase COMTRADE client."""
from math import ceil, isfinite

from logic.FPGACodec import HWConfig

CHANNELS = "Ua Ub Uc Ux Uy Uz Ia Ib Ic Ix Iy Iz".split()
MAX_POINTS = 100_000
MAX_VALUES = 800_000


def require(ok, field):
    if not ok:
        raise ValueError(f"waveform_playback: {field}")


def number(value, field, low=0, high=2147483647, integer=False):
    require(type(value) in ((int,) if integer else (int, float))
            and low <= value <= high and isfinite(value), field)
    return value


def mask(bits):
    return sum(1 << bit for bit in bits)


def selection(spec, required=True):
    number(spec["logic"], "logic", 0, 1, True)
    inputs = spec["inputs"]
    require(isinstance(inputs, list) and (inputs or not required), "inputs")
    for bit in inputs:
        number(bit, "DI", 0, 7, True)
    require(len(set(inputs)) == len(inputs), "duplicate DI")
    return mask(inputs)


def matches(before, after, selected, logic):
    if logic:
        return before & selected != selected and after & selected == selected
    return bool((before ^ after) & selected)


def sample_order(p):
    n = number(p["n"], "n", 1, MAX_POINTS, True)
    first = number(p["first"], "first", integer=True)
    hz = number(p["hz"], "hz")
    file_size = number(p.get("fileSamples",first+n), "fileSamples", 1, integer=True)
    require(hz > 0 and first+n <= min(file_size,ceil(15*hz)), "截取区间超出文件长度或 15000 ms")
    spans = p["repeats"]
    require(isinstance(spans, list) and len(spans) <= 2, "repeats")
    total, cursor = n, 0
    for span in spans:
        start = number(span["from"], "from", cursor, n - 1, True)
        cursor = number(span["to"], "to", start + 1, n, True)
        count = number(span["count"], "count", 1, 3000, True)
        total += (cursor - start) * (count - 1)
    require(total <= ceil(15*hz), "含重复区间的单轮回放超过 15000 ms")
    require(total <= MAX_POINTS and total * len(p["analog"]) <= MAX_VALUES
            and total * 1000 / hz < 2147483, "expanded sequence exceeds engine budget")
    order, cursor = [], 0
    for span in spans:
        order.extend(range(cursor, span["from"]))
        cursor = span["to"]
        order.extend(list(range(span["from"], cursor)) * span["count"])
    order.extend(range(cursor, n))
    return order


def validate(p, snapshot):
    require(isinstance(p, dict) and isinstance(p["analog"], dict) and p["analog"], "analog")
    order = sample_order(p)
    if "file" in p:
        require(isinstance(p["file"], str) and p["file"], "file")
    if "outputs" in p:
        rows = p["outputs"]
        require(isinstance(rows, list) and len(rows) == len(p["analog"]), "outputs")
        names = set()
        for row in rows:
            name = row["output"]
            require(name in p["analog"] and name not in names and row["side"] in ("P", "S")
                    and isinstance(row["name"], str) and row["name"], "outputs mapping")
            require(row["unit"] in (("V", "kV") if name.startswith("U") else ("A", "kA")),
                    "outputs unit")
            require(number(row["scale"], "scale", -1e30, 1e30) != 0, "zero scale")
            names.add(name)
    for name, values in p["analog"].items():
        require(name in CHANNELS and isinstance(values, list) and len(values) == p["n"], name)
        ch = HWConfig.MapChannel(CHANNELS.index(name))
        limit = HWConfig.MAX_VOLTAGE if name.startswith("U") else HWConfig.MAX_CURRENT
        for value in values:
            number(value, name, -limit, limit)
            require(abs(value * snapshot.factorsDc[ch] + snapshot.biases[ch]) <= limit,
                    f"{name} calibrated peak exceeds {limit}")
    t, i, o = p["trigger"], p["input"], p["output"]
    number(t["mode"], "trigger.mode", 0, 2, True)
    number(t["waitMs"], "waitMs")
    require(not p.get("continuous"), "请刷新页面，当前版本仅支持单次回放")
    if "fileSamples" in p:
        limit = min(15000,1000*p["fileSamples"]/p["hz"])
        number(i["originMs"], "计时起点", 0,limit)
        if t["mode"] == 1:
            number(t["waitMs"], "故障前时间", 0,15000)
    require(type(t["simulate"]) is bool, "trigger.simulate")
    require(not t["simulate"] or p.get("playbackMode") == "dds",
            "自动模拟故障前状态需要 DDS 模式")
    selection(t, t["mode"] == 2)
    require(isinstance(i["names"], list) and len(i["names"]) == 8
            and all(isinstance(v, str) for v in i["names"]), "input.names")
    number(i["originMs"], "originMs")
    number(i["debounceMs"], "debounceMs", 0, HWConfig.MAX_DBNC)
    require(o["mode"] in ("follow_abc", "delay_flip", "digital_playback"), "output.mode")
    for key in ("tripMs", "closeMs", "flipMs", "holdMs"):
        number(o[key], key)
    require(isinstance(o["initial"], list) and len(o["initial"]) == 8
            and all(type(v) is bool for v in o["initial"]), "initial")
    require(isinstance(o["channels"], list) and len(o["channels"]) == 8, "channels")
    used = set()
    for col in o["channels"]:
        if col is not None:
            used.add(str(number(col, "digital column", integer=True)))
    if o["mode"] == "digital_playback":
        require(used, "no digital mapping")
    else:
        used.clear()
    require(isinstance(p["digital"], dict) and set(p["digital"]) == used, "digital mapping")
    for values in p["digital"].values():
        require(isinstance(values, list) and len(values) == p["n"]
                and all(type(v) is int and v in (0, 1) for v in values), "digital samples")
    return order


def output_actions(p, order, initial):
    """Absolute offsets in milliseconds. Keep fractional offsets until scheduling."""
    o = p["output"]
    actions = []
    if o["mode"] == "delay_flip":
        actions.append((o["flipMs"], initial ^ 255))
        if o["holdMs"]:
            actions.append((o["flipMs"] + o["holdMs"], initial))
    elif o["mode"] == "digital_playback":
        last = initial
        for tick, index in enumerate(order):
            value = initial
            for bit, col in enumerate(o["channels"]):
                if col is not None:
                    value = (value & ~(1 << bit)) | (p["digital"][str(col)][index] << bit)
            if value != last:
                actions.append((tick * 1000 / p["hz"], value))
                last = value
    return [item for item in actions if item[0] < len(order) * 1000 / p["hz"]]
