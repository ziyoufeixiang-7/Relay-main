"""Fit absolute-time sine coefficients. No hardware access or sample-rate changes."""
from math import atan2, degrees, hypot, sqrt, ceil

from calc.waveform_playback import CHANNELS, number, require
from logic.FPGACodec import HWConfig


def fit(p, order, preview=None):
    import numpy as np
    hz = number(p["hz"], "DDS sampling", 1000, 50000)
    freq = number(p["fundamental"], "DDS fundamental", 45, 65)
    names = list(p["analog"])
    require(len(names) <= 8, "DDS 最多支持 8 路")
    limits = {k: number(p["limits"][k], k, .0001, {"limitU":130,"limitA":40,"limitDcU":175,"limitDcA":20}[k])
              for k in ("limitU", "limitA", "limitDcU", "limitDcA")}
    n = len(order)
    # 24 parameter frames plus UPDATE and SYNC take 14.94 ms at 230400.
    # Reserve at least a second wire-time for ACKs, DO, and OS jitter.
    minimum = ceil(hz * .032)
    require(minimum <= n <= hz * 15, "DDS 回放长度须为 32 ms 至 15 s")
    x = np.array([p["analog"][k] for k in names], dtype=float).T[order]
    # A step in any channel may mark a fault. Never mix samples across a
    # repeat discontinuity; reject spans too short to preload the next state.
    cuts = [0, *(np.flatnonzero(np.diff(order) != 1) + 1).tolist(), n]
    scale = np.max(abs(x), axis=0)
    jump = np.max(abs(np.diff(x, axis=0)) / np.maximum(scale, 1e-9), axis=1)
    edges = [0]
    for start, end in zip(cuts, cuts[1:]):
        require(end - start >= minimum, "DDS 重复区间过短")
        # Reserve the strongest discontinuities first so a preceding ordinary
        # cycle cannot crowd a fault out of the upload window.
        spans = [(start, end)]
        while spans:
            left, right = spans.pop()
            lo, hi = left + minimum, right - minimum
            if lo <= hi:
                i = lo + int(np.argmax(jump[lo-1:hi]))
                if jump[i-1] > .4:
                    spans.extend([(i, right), (left, i)])
                    continue
            count = min((right-left)//minimum, max(1, round((right-left)/(.035*hz))))
            edges.extend(left + k*(right-left)//count for k in range(1, count+1))
    states = []
    error = np.zeros_like(x)
    spans = list(zip(edges, edges[1:]))
    if p["trigger"]["simulate"]:
        # Fit the first selected cycle separately, before any repeat expansion.
        spans.insert(0, (0, round(hz / freq)))
    for start, end in spans:
        phase = np.arange(start, end) * (2 * np.pi * freq / hz)
        basis = np.column_stack((np.ones_like(phase), np.sin(phase), np.cos(phase),
                                 np.sin(2*phase), np.cos(2*phase)))
        coeff = np.linalg.lstsq(basis, x[start:end], rcond=None)[0]
        error[start:end] = basis @ coeff - x[start:end]
        state = {}
        for name, (dc, a, b, c, d) in zip(names, coeff.T):
            unit = "U" if name.startswith("U") else "A"
            ac = hypot(a, b) + hypot(c, d)
            cap = HWConfig.MAX_VOLTAGE if unit == "U" else HWConfig.MAX_CURRENT
            require(abs(dc) <= limits["limitDc"+unit] and ac <= sqrt(2)*limits["limit"+unit]
                    and abs(dc)+ac <= cap, f"{name} DDS 合成量超限，请降低倍率")
            state[CHANNELS.index(name)] = {
                0: [float(dc), freq], 1: [hypot(a,b), degrees(atan2(b,a))],
                2: [hypot(c,d), degrees(atan2(d,c))]}
        states.append(state)
    if preview is not None:
        # Return a bounded overview only on the read-only preflight path.
        # Keep full resolution for error metrics and for the playback plan.
        take = np.linspace(0, n-1, min(n, 1600), dtype=int)
        for j, name in enumerate(names):
            preview[name] = np.round((x[take,j] + error[take,j]), 6).tolist()
    pre = states.pop(0) if p["trigger"]["simulate"] else None
    return states, edges[1:], pre, dict(segments=len(states), fundamental=freq,
        rmsError=dict(zip(names, np.sqrt(np.mean(error**2, axis=0)).tolist())),
        peakError=dict(zip(names, np.max(abs(error), axis=0).tolist())))
