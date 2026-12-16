import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from test_migrated_engine_e2e import RealCtrl
from api.ApiPowerSwingTest import ApiPowerSwingTest, elapsed
from calc.power_swing import FAULTS, SwingModel
from calc.power_swing_protocol import compensation


def frontend_request():
    impedance = dict(value=10, angle=90)
    return dict(debounce=15, payload=dict(
        model=dict(en=57.735, ratio=1, zm=impedance, zl=impedance, zn=impedance),
        swing=dict(motion=0, start=0, direction=1, preTime=10, cycles=5,
                   period=1000, frequency=50, automatic=True),
        fault=dict(time=500, type=0, direction=0, z=dict(value=1, angle=90),
                   limit=100, kl=dict(formula=0, p1=0.667, p2=0)),
        ctrl=dict(pt=0, ct=0, cb=dict(sim=True, trip=20, close=20)),
        di=dict(A=2, B=2, C=2, R=3),
        do=dict(init=5, mode=1, flipAll=dict(delay=20, hold=50))))


def payload():
    return dict(model=dict(en=10, rho=1, zm=[1, 90], zl=[2, 90], zn=[1, 90],
                           zm0=[2, 90], zn0=[2, 90], kl=[0.5, 0], ct="line", pt="bus"),
                pre=dict(mode="auto", durationMs=5),
                swing=dict(mode="rotate", direction="ccw", startDeg=0, periodMs=40, cycles=2),
                inputs=[dict(bit=0, role="tripABC", activeLevel=1),
                        dict(bit=1, role="reclose", activeLevel=1)])


class PowerSwingTest(unittest.TestCase):
    def test_frontend_report_and_outputs(self):
        ctrl = RealCtrl()
        ctrl.running = True
        api = ApiPowerSwingTest()
        api.setup(ctrl, frontend_request())
        self.assertEqual(ctrl.nodes[1].doActions, [5])
        self.assertEqual(ctrl.nodes[3].doActions, [20 << 8 | 250, 70 << 8 | 5])
        api.onUpdate(2, 0, 100)
        api.onDi(1, 200)
        api.onDi(0, 300)
        api.onUpdate(3, 0, 500100)
        api.onDi(1, 500100)
        api.onUpdate(3, 20, 520100)
        api.onUpdate(4, 0, 520200)
        api.onDi(9, 534600)
        api.onDi(8, 535600)
        api.onDi(9, 540600)
        api.onStop()
        api.onStop()
        report, = ctrl.reports
        self.assertTrue(report.pop("faultEnabled"))
        self.assertEqual(len(report.pop("faultPhasors")), 6)
        self.assertEqual(report.pop("secondTrip"), dict(tripA=40.5, tripB=None, tripC=None))
        self.assertEqual(ctrl.reports, [dict(id=1, tripA=0, tripB=None, tripC=None,
                                             reclose=34.5, postAccel=None, timeBase="fault",
                                             timeUnit="ms", reason="stopped", completedCycles=0)])

    def test_stop_before_fault_has_no_measurement_origin(self):
        ctrl = RealCtrl()
        ctrl.running = True
        api = ApiPowerSwingTest()
        api.setup(ctrl, frontend_request())
        api.onUpdate(2, 0, 100)
        api.onDi(1, 200)
        api.onStop()
        report, = ctrl.reports
        self.assertIsNone(report["timeBase"])
        self.assertIsNone(report["tripA"])
        self.assertEqual(report["completedCycles"], 0)

    def test_frontend_manual_swing(self):
        params = frontend_request()
        p = params["payload"]
        del p["fault"]
        p["do"] = dict(init=0, mode=0)
        p["di"]["A"] = 1
        p["swing"].update(motion=1, end=60, automatic=False, cycles=1, period=41,
                          preU=dict(value=20, angle=0), preI=dict(value=1, angle=30))
        ctrl = RealCtrl()
        ctrl.running = True
        api = ApiPowerSwingTest()
        api.setup(ctrl, params)
        self.assertEqual(set(ctrl.nodes[1].base), set(range(6)))
        api.onUpdate(2, 0, 300)
        api.onDi(1, 1300)
        api.onStop()
        self.assertNotIn("secondTrip", ctrl.reports[0])
        self.assertFalse(ctrl.reports[0]["faultEnabled"])
        self.assertEqual(ctrl.reports[0]["timeBase"], "swing")
        self.assertEqual(ctrl.reports[0]["timeUnit"], "ms")
        self.assertEqual([ctrl.reports[0]["trip" + ph] for ph in "ABC"], [1, 1, 1])

    def test_frontend_limits_and_kl(self):
        for args in [(0, .5, 0), (1, .5, .5), (2, 2.5, 0)]:
            formula, p1, p2 = args
            self.assertEqual(compensation(dict(formula=formula, p1=p1, p2=p2), 1+1j), [.5, 0])
        params = frontend_request()
        ctrl = RealCtrl()
        ctrl.running = True
        for requested in (0, 15, 83, 84, 60000):
            self.assertEqual(ApiPowerSwingTest.hardware_debounce_ms(requested), min(requested, 83))
        params["debounce"] = 60001
        with self.assertRaises(ValueError):
            ApiPowerSwingTest().setup(ctrl, params)
        params["debounce"] = 15
        params["payload"]["fault"]["time"] = 5000
        with self.assertRaises(ValueError):
            ApiPowerSwingTest().setup(ctrl, params)
        self.assertFalse(ctrl.nodes)

    def test_phasors(self):
        p = payload()
        for mode in ("rotate", "rock"):
            p["swing"].update(mode=mode, endDeg=180)
            model = SwingModel(p["model"], p["swing"], None)
            self.assertEqual(model.sample(0), model.sample(40))
            voltage, current = model.sample(20)
            self.assertAlmostEqual(voltage[0], -5)
            self.assertAlmostEqual(current[0], 5j)
        self.assertEqual(elapsed(500, 0xFFFFFFFF - 499), 1)

    def test_fault_boundary_at_relay(self):
        p = payload()
        for kind in FAULTS:
            for direction in ("forward", "reverse"):
                fault = dict(type=kind, direction=direction, zf=[0, 0])
                model = SwingModel(p["model"], p["swing"], fault)
                voltage, _ = model.sample(7, True)
                affected = [voltage["ABC".index(ch)] for ch in kind.rstrip("G")]
                for value in affected:
                    self.assertAlmostEqual(value, affected[0] if kind in ("AB", "BC", "CA") else 0j)

    def test_engine(self):
        async def run():
            for fault, expected in [(False, "completed"), (True, "reclosed")]:
                p = payload()
                ctrl = RealCtrl()
                if fault:
                    p["fault"] = dict(type="AG", direction="forward", zf=[1, 90],
                                      atMs=20, timeoutMs=100)
                    p["breaker"] = dict(tripMs=3, closeMs=4, holdMs=5)
                await ctrl.start("power_swing_test", ApiPowerSwingTest(), {"payload": p},
                                 {2: (0.004, [1, 256]), 3: (0.005, [1]), 4: (0.005, [3])})
                await asyncio.sleep(0.2)
                self.assertTrue(ctrl.stopped, ctrl.visited)
                self.assertEqual(len(ctrl.reports), 1)
                self.assertEqual(ctrl.reports[0]["reason"], expected)
                self.assertEqual(len(ctrl.nodes[2].steps), 19 if fault else 79)
                self.assertEqual(ctrl.visited, [0, 1, 2, 3, 4, 7, 5, 6] if fault else [0, 1, 2, 6])
        asyncio.run(run())

    def test_cycle_registers(self):
        ctrl = RealCtrl()
        ctrl.running = True
        p = payload()
        ApiPowerSwingTest().setup(ctrl, {"payload": p})
        node = ctrl.nodes[2]
        for channel in node.steps[0]:
            for field in (0, 1):
                total = sum(step[channel][1][field] for step in node.steps[:40])
                if field == 0 or node.base[channel][1][0]:
                    self.assertEqual(total & 0xFFFFFFFF, 0)

    def test_immediate_fault_timeout(self):
        async def run():
            p = payload()
            p["pre"]["durationMs"] = 0
            p["fault"] = dict(type="ABC", direction="reverse", zf=[0.5, 90],
                              atMs=0, timeoutMs=1)
            ctrl = RealCtrl()
            await ctrl.start("power_swing_test", ApiPowerSwingTest(), {"payload": p})
            await asyncio.sleep(0.1)
            self.assertEqual(ctrl.visited, [0, 3, 6])
            report, = ctrl.reports
            self.assertEqual(report["reason"], "faultTimeout")
            self.assertEqual(report["swingTs"], report["faultTs"])
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
