import unittest
from itertools import product

from test_line_protection import make_api
from api.ApiLineTest import FAULT1, FAULT2, RECLOSE


class TransitionDirectionTest(unittest.TestCase):
    def test_direction_matrix(self):
        for first, second, after, ct, ft in product(range(2), range(2), range(2), range(2), range(10)):
            with self.subTest(first=first, second=second, after=after, ct=ct, ft=ft):
                test = dict(type=6, dir=first, nature=1)
                point = dict(ft=0, z=1, ang=60, i=3, ft2=ft, z2=2, ang2=75, i2=5, after=after)
                api, _ = make_api({"ctrl": {"ct": ct}})
                legacy = api._build_nodes(test, point)
                nodes = api._build_nodes(test, dict(point, dir2=second))
                for key in legacy:
                    if key != FAULT2:
                        self.assertEqual(nodes[key].base, legacy[key].base)
                self.assertEqual(nodes[FAULT1].base, api._state_fault(point, first))
                if after:
                    self.assertEqual(nodes[RECLOSE].base, nodes[FAULT1].base)
                else:
                    self.assertEqual(nodes[FAULT2].base["6"]["1"][0], 0)
                target = dict(ft=ft, z=2, ang=75, i=5)
                for graph, direction in ((legacy, first), (nodes, second)):
                    expected = api._state_fault(target, direction, None if after else 0)
                    self.assertEqual(graph[FAULT2].base, expected)

    def test_other_line_modes_ignore_dir2(self):
        api, _ = make_api()
        p = dict(ft=0, z=1, ang=60, i=3, ft2=4, z2=2, ang2=75, i2=5, after=0)
        test = dict(type=5, dir=1)
        self.assertEqual(api._build_nodes(test, p)[FAULT2].base,
                         api._build_nodes(test, dict(p, dir2=0))[FAULT2].base)

    def test_invalid_direction_rejected_before_scheduling(self):
        for value in (-1, 2, 0.5, None, True):
            with self.assertRaises(ValueError):
                make_api(tests_overrides=[dict(type=6, dir=0, points=[dict(ft2=9, dir2=value)])])


if __name__ == "__main__":
    unittest.main()
