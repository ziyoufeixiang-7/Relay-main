"""Two-source secondary RMS phasors. Positive current flows from M to N."""
import cmath
import math

ROT = cmath.rect(1, 2 * math.pi / 3)
PHASES = (1, ROT.conjugate(), ROT)
FAULTS = {"AG", "BG", "CG", "AB", "BC", "CA", "ABG", "BCG", "CAG", "ABC"}


def number(value):
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return value


def polar(pair):
    magnitude, angle = pair
    if number(magnitude) < 0:
        raise ValueError("Negative impedance magnitude")
    return cmath.rect(magnitude, math.radians(number(angle)))


def divide(value, impedance):
    if abs(impedance) < 1e-12:
        raise ValueError("Singular power swing network")
    return value / impedance


class SwingModel:
    def __init__(self, model, swing, fault):
        self.en = number(model["en"])
        self.em = self.en * number(model["rho"])
        if min(self.en, self.em) <= 0:
            raise ValueError("en and rho must be positive")
        self.left = polar(model["zm"])
        self.line = polar(model["zl"])
        self.right = self.line + polar(model["zn"])
        self.total = self.left + self.right
        self.ct = {"line": 1, "bus": -1}[model["ct"]]
        self.bus_pt = {"line": False, "bus": True}[model["pt"]]
        self.start = number(swing["startDeg"])
        self.period = swing["periodMs"]
        self.rock = {"rotate": False, "rock": True}[swing["mode"]]
        if self.rock:
            self.span = number(swing["endDeg"]) - self.start
        else:
            self.span = {"ccw": 360, "cw": -360}[swing["direction"]]
        if fault is not None:
            self._network(model, fault)

    def _network(self, model, fault):
        self.kind = fault["type"]
        if self.kind not in FAULTS:
            raise ValueError("Unknown fault type")
        self.forward = {"forward": True, "reverse": False}[fault["direction"]]
        offset = polar(fault["zf"]) * (1 if self.forward else -1)
        if abs(offset) > abs(self.line if self.forward else self.left) + 1e-10:
            raise ValueError("Fault outside modeled branch")
        left = self.left + offset
        right = self.right - offset
        self.to_fault = left
        self.z1 = divide(left * right, self.total)
        self.share = divide(right if self.forward else -left, self.total)
        if self.kind.endswith("G"):
            ratio = 1 + 3 * polar(model["kl"])
            self.left0 = polar(model["zm0"])
            self.right0 = self.line * ratio + polar(model["zn0"])
            offset0 = offset * (ratio if self.forward else divide(self.left0, self.left))
            left0 = self.left0 + offset0
            right0 = self.right0 - offset0
            self.z0 = divide(left0 * right0, left0 + right0)
            self.share0 = divide(right0 if self.forward else -left0, left0 + right0)

    def _fault_currents(self, voltage):
        # Solve in a cyclic reference with fault A-G, B-C or B-C-G.
        if self.kind == "ABC":
            return 0, divide(voltage, self.z1), 0
        phases = self.kind.rstrip("G")
        single = len(phases) == 1
        reference = phases if single else next(p for p in "ABC" if p not in phases)
        rotation = PHASES["ABC".index(reference)]
        if single:
            positive = divide(voltage, 2 * self.z1 + self.z0)
            zero = negative = positive
        elif self.kind.endswith("G"):
            parallel = divide(self.z1 * self.z0, self.z1 + self.z0)
            positive = divide(voltage, self.z1 + parallel)
            zero = -positive * self.z1 / (self.z1 + self.z0)
            negative = -positive - zero
        else:
            positive = divide(voltage, 2 * self.z1)
            zero, negative = 0, -positive
        return zero * rotation, positive, negative * rotation**2

    def sample(self, ms, faulted=False):
        fraction = (ms % self.period) / self.period
        if self.rock:
            fraction = (1 - math.cos(math.tau * fraction)) / 2
        source = cmath.rect(self.em, math.radians(self.start + self.span * fraction))
        current = divide(source - self.en, self.total)
        voltage = source - self.left * current
        currents = [current * phase for phase in PHASES]
        voltages = [voltage * phase for phase in PHASES]
        if faulted:
            zero, pos, neg = self._fault_currents(source - self.to_fault * current)
            grounded = self.kind.endswith("G")
            i0 = zero * self.share0 if grounded else 0
            z = -self.left if self.forward else self.right
            u0 = 0
            if grounded:
                u0 = i0 * (-self.left0 if self.forward else self.right0)
            for index, phase in enumerate(PHASES):
                change = self.share * (pos * phase + neg * phase.conjugate())
                currents[index] += change + i0
                voltages[index] += change * z + u0
        return voltages, [self.ct * value for value in currents]
