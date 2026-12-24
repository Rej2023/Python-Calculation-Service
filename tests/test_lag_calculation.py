"""
Period Offset (PO-09): formulas that read an earlier period, e.g. X[t-1].
Run from the project folder:  venv\\Scripts\\python -m unittest discover -s tests
"""
import unittest

from app.calculator import calculate_all, uses_lags
from app.lag import build_period_order, current_period_part, reads_earlier_period

CALENDAR = list(range(1, 13))
FLOW, CLOSING = 1, 2


def sheet(drivers: dict, formulas: dict, time_ids=CALENDAR, closing=()):
    """drivers = {code: {time_id: amount}}, formulas = {code: text}."""
    rows, metric_ids = [], {code: i for i, code in enumerate([*drivers, *formulas], start=1)}
    for time_id in time_ids:
        for code, metric_id in metric_ids.items():
            is_driver = code in drivers
            rows.append({
                "Id": metric_id * 100 + time_id, "MetricId": metric_id, "TimeId": time_id,
                "MetricCode": code, "MetricName": code, "TotalMethod": 1,
                "Type": 1 if is_driver else 2,
                "Amount": drivers[code].get(time_id, 0) if is_driver else 0,
                "Formula": None if is_driver else formulas[code],
                "TimeBehavior": CLOSING if code in closing else FLOW,
            })
    return rows, metric_ids


def run(drivers, formulas, order=None, edges=(), time_ids=CALENDAR, closing=()):
    rows, metric_ids = sheet(drivers, formulas, time_ids, closing)
    updates, totals, issues = calculate_all(rows, list(edges), order)
    values = {code: {u["id"] - m * 100: u["amount"] for u in updates if u["metric_id"] == m}
              for code, m in metric_ids.items()}
    totals = {code: next(t["total_amount"] for t in totals if t["metric_id"] == m)
              for code, m in metric_ids.items()}
    return values, totals, issues


class LagCalculation(unittest.TestCase):
    def test_reads_last_period(self):
        values, _, issues = run({"REV": {1: 10, 2: 20, 3: 30}}, {"LAST": "REV[t-1]"}, CALENDAR)
        self.assertEqual([values["LAST"][t] for t in (1, 2, 3, 4)], [0, 10, 20, 30])
        self.assertEqual([(i["level"], i["time_id"]) for i in issues], [("warning", 1)])

    def test_closing_balance_rolls_forward(self):
        values, totals, _ = run({"MOVE": {1: 5200, 2: 300, 3: -100}},
                                {"CLOSING": "CLOSING[t-1] + MOVE"}, CALENDAR, closing=("CLOSING",))
        self.assertEqual([values["CLOSING"][t] for t in (1, 2, 3, 12)], [5200, 5500, 5400, 5400])
        self.assertEqual(totals["CLOSING"], 5400)

    def test_self_lag_edge_is_not_circular(self):
        edges = [("CLOSING", "CLOSING", -1), ("MOVE", "CLOSING", 0)]
        values, _, _ = run({"MOVE": {1: 5}}, {"CLOSING": "CLOSING[t-1]+MOVE"}, CALENDAR, edges)
        self.assertEqual(values["CLOSING"][12], 5)

    def test_loop_through_a_lag(self):
        values, _, _ = run({"MOVE": {1: 100, 2: 50}},
                           {"CLOSING": "OPENING + MOVE", "OPENING": "CLOSING[t-1]"}, CALENDAR,
                           [("OPENING", "CLOSING", 0), ("CLOSING", "OPENING", -1)])
        self.assertEqual([values["OPENING"][t] for t in (1, 2, 3)], [0, 100, 150])
        self.assertEqual([values["CLOSING"][t] for t in (1, 2, 3)], [100, 150, 150])

    def test_loop_in_the_same_period_is_still_circular(self):
        with self.assertRaisesRegex(Exception, "Circular"):
            run({}, {"A": "B", "B": "A"}, CALENDAR)

    def test_this_and_last_period_together(self):
        values, _, _ = run({"CRED": {1: 100, 2: 130, 3: 90}}, {"MOVE": "CRED - cred [ T - 1 ]"}, CALENDAR)
        self.assertEqual([values["MOVE"][t] for t in (1, 2, 3)], [100, 30, -40])

    def test_brackets_for_this_period(self):
        values, _, issues = run({"REV": {1: 7}}, {"A": "REV[t]", "B": "REV[t-0]"}, CALENDAR)
        self.assertEqual((values["A"][1], values["B"][1], issues), (7, 7, []))

    def test_twelve_back_is_outside_a_twelve_period_year(self):
        values, _, issues = run({"REV": {1: 7}}, {"A": "REV[t-11]", "B": "REV[t-12]"}, CALENDAR)
        self.assertEqual((values["A"][12], values["B"][12]), (7, 0))
        self.assertTrue(all(i["level"] == "warning" for i in issues))

    def test_numeric_code_and_value_that_looks_like_a_code(self):
        # 201 is a metric code AND the amount of metric 200 last period.
        values, _, _ = run({"200": {1: 201}, "201": {1: 5, 2: 5}}, {"300": "200[t-1] + 201"}, CALENDAR)
        self.assertEqual(values["300"][2], 206)

    def test_very_small_and_negative_values(self):
        values, _, _ = run({"X": {1: 1e-7, 2: -5}}, {"Y": "10 - X[t-1]"}, CALENDAR)
        self.assertAlmostEqual(values["Y"][2], 10 - 1e-7)
        self.assertEqual(values["Y"][3], 15)

    def test_blank_last_period_is_a_warning_not_an_error(self):
        values, _, issues = run({"REV": {1: None, 2: 4, **{t: 1 for t in range(3, 13)}}},
                                {"LAST": "REV[t-1]"}, CALENDAR)
        self.assertEqual(values["LAST"][2], 0)
        self.assertEqual({i["level"] for i in issues}, {"warning"})

    def test_missing_period_is_not_skipped_over(self):
        # No rows for February: March must read 0, not January.
        values, _, _ = run({"REV": {1: 10, 3: 30}}, {"LAST": "REV[t-1]"}, CALENDAR, time_ids=[1, 3, 4])
        self.assertEqual((values["LAST"][3], values["LAST"][4]), (0, 30))

    def test_divide_by_zero_keeps_both_warnings(self):
        _, _, issues = run({"REV": {1: 10}}, {"G": "REV / REV[t-1]"}, CALENDAR)
        first = next(i for i in issues if i["time_id"] == 1)
        self.assertIn("before the first period", first["message"])
        self.assertIn("Arithmetic error", first["message"])

    def test_bad_references_are_errors(self):
        for text in ("REV[t+1]", "REV[last]", "[t-1]", "NOPE[t-1]"):
            with self.subTest(text):
                _, _, issues = run({"REV": {1: 1}}, {"A": text}, CALENDAR)
                self.assertEqual({i["level"] for i in issues}, {"error"})


class PeriodOrder(unittest.TestCase):
    def test_orders(self):
        self.assertEqual(build_period_order(CALENDAR, 1, None, None), CALENDAR)
        self.assertEqual(build_period_order(CALENDAR, 3, None, None), CALENDAR)
        self.assertEqual(build_period_order(CALENDAR, 2, 4, None), [4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3])
        self.assertEqual(build_period_order(CALENDAR, 4, None, 2), [1, 2, 3, 4, 5, 6, 13, 7, 8, 9, 10, 11, 12])
        self.assertEqual(build_period_order(CALENDAR, 4, None, 4), CALENDAR + [13])

    def test_financial_year(self):
        order = build_period_order(CALENDAR, 2, 4, None)
        values, totals, _ = run({"MOVE": {4: 100, 1: 10, 3: 1}}, {"C": "C[t-1]+MOVE"}, order, closing=("C",))
        self.assertEqual([values["C"][t] for t in (4, 12, 1, 3)], [100, 100, 110, 111])
        self.assertEqual(totals["C"], 111)  # March, the last period of the year

    def test_extra_period_in_the_middle(self):
        order = build_period_order(CALENDAR, 4, None, 2)
        values, totals, _ = run({"MOVE": {6: 60, 13: 13, 7: 7, 12: 1}}, {"C": "C[t-1]+MOVE", "L": "MOVE[t-1]"},
                                order, time_ids=order, closing=("C",))
        self.assertEqual((values["L"][13], values["L"][7]), (60, 13))
        self.assertEqual((values["C"][7], totals["C"]), (80, 81))


class Helpers(unittest.TestCase):
    def test_detection(self):
        self.assertTrue(reads_earlier_period("A + B[t-2]"))
        self.assertFalse(reads_earlier_period("A[t] + B[t-0]"))
        self.assertFalse(reads_earlier_period(None))
        self.assertEqual(current_period_part("A[t-1]+B[t]"), "0+B")
        self.assertFalse(uses_lags(sheet({"A": {}}, {"B": "A"})[0]))


if __name__ == "__main__":
    unittest.main()
