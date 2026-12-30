"""
Period Offset (PO-10): what a formula reads before the first period of the year.
Run from the project folder:  venv\\Scripts\\python -m unittest discover -s tests
"""
import unittest

from app.calculator import calculate_all
from app.opening import OpeningValues, is_actual_version
from tests.test_lag_calculation import CALENDAR, sheet

MOVE = {1: 5200, 2: 300, 3: -100}
CLOSING = {"CLOSING": "CLOSING[t-1] + MOVE"}


def run(drivers, formulas, last_year=None, lines=None, actual=True, order=CALENDAR):
    rows, ids = sheet(drivers, formulas, order)
    opening = OpeningValues(order, last_year or {}, lines or {}, actual)
    updates, _, issues = calculate_all(rows, [], order, opening)
    values = {code: {u["id"] - m * 100: u["amount"] for u in updates if u["metric_id"] == m} for code, m in ids.items()}
    return values, issues


class OpeningBalance(unittest.TestCase):
    def closing(self, **kwargs):
        drivers = {"MOVE": MOVE, "OPEN": kwargs.pop("open", {})}
        values, issues = run(drivers, CLOSING, **kwargs)
        return [values["CLOSING"][t] for t in (1, 2, 3)], issues

    def test_first_period_reads_last_years_last_period(self):
        values, issues = self.closing(last_year={("CLOSING", 12): 1000, ("CLOSING", 11): 7})
        self.assertEqual((values, issues), ([6200, 6500, 6400], []))

    def test_opening_line_is_used_when_there_is_no_last_year(self):
        for last_year in ({}, {("CLOSING", 12): None}):
            values, issues = self.closing(last_year=last_year, lines={"CLOSING": "OPEN"}, open={1: 500, 2: 9})
            self.assertEqual((values, issues), ([5700, 6000, 5900], []))

    def test_nothing_available_gives_zero_and_one_warning(self):
        values, issues = self.closing(lines={"CLOSING": "OPEN"})
        self.assertEqual(values, [5200, 5500, 5400])
        self.assertEqual([(i["level"], i["time_id"]) for i in issues], [("warning", 1)])

    def test_a_saved_zero_last_year_is_a_real_balance(self):
        values, issues = self.closing(last_year={("CLOSING", 12): 0}, lines={"CLOSING": "OPEN"}, open={1: 500})
        self.assertEqual((values[0], issues), (5200, []))

    def test_actual_keeps_last_year_other_versions_prefer_the_opening_line(self):
        both = dict(last_year={("CLOSING", 12): 1000}, lines={"CLOSING": "OPEN"}, open={1: 500})
        self.assertEqual(self.closing(actual=True, **both)[0][0], 6200)
        self.assertEqual(self.closing(actual=False, **both)[0][0], 5700)
        # An opening line nobody filled in is saved as 0 and must not hide last year.
        self.assertEqual(self.closing(actual=False, **{**both, "open": {1: 0}})[0][0], 6200)

    def test_two_periods_back(self):
        values, issues = run({"X": {1: 5, 2: 6, 3: 7}, "OPEN": {1: 50}}, {"LAG2": "X[t-2]"},
                             last_year={("X", 11): 1, ("X", 12): 2})
        self.assertEqual([values["LAG2"][t] for t in (1, 2, 3)], [1, 2, 5])
        self.assertEqual(issues, [])
        # The opening line is the balance right before the year, so only the second period can use it.
        values, issues = run({"X": {1: 5, 2: 6, 3: 7}, "OPEN": {1: 50}}, {"LAG2": "X[t-2]"}, lines={"LAG2": "OPEN"})
        self.assertEqual([values["LAG2"][t] for t in (1, 2, 3)], [0, 50, 5])
        self.assertEqual(len(issues), 1)

    def test_last_period_follows_the_clients_year(self):
        financial = [4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3]
        thirteen = [1, 2, 3, 4, 5, 6, 13, 7, 8, 9, 10, 11, 12]
        march = {("CLOSING", 3): 10, ("CLOSING", 12): 99}
        self.assertEqual(run({"MOVE": {4: 1}}, CLOSING, march, order=financial)[0]["CLOSING"][4], 11)
        last = {("CLOSING", 12): 20, ("CLOSING", 13): 99}
        self.assertEqual(run({"MOVE": {1: 1}}, CLOSING, last, order=thirteen)[0]["CLOSING"][1], 21)

    def test_which_opening_line_is_used(self):
        drivers = {"MOVE": MOVE, "OPEN": {1: 500}, "OTHER": {1: 7}}
        # A balance's own line is used by every formula that reads the balance.
        values, _ = run(drivers, {**CLOSING, "START": "CLOSING[t-1]"}, lines={"CLOSING": "OPEN"})
        self.assertEqual(values["START"][1], 500)
        # A running balance's line is not used for another metric it reads.
        values, _ = run(drivers, {"BAL": "BAL[t-1] + OTHER[t-1]"}, lines={"BAL": "OPEN"})
        self.assertEqual(values["BAL"][1], 500)
        # Opening and closing as two metrics: the line is set on the one with the lag.
        values, _ = run(drivers, {"OP": "CL[t-1]", "CL": "OP + MOVE"}, lines={"OP": "OPEN"})
        self.assertEqual((values["OP"][1], values["CL"][1], values["OP"][2]), (500, 5700, 5700))

    def test_blank_driver_counts_as_zero_without_an_error(self):
        rows, _ = sheet({"A": {1: 5}, "B": {}}, {"SUM": "A + B"})
        for row in rows:
            if row["MetricCode"] == "B":
                row["Amount"] = None
        updates, _, issues = calculate_all(rows, [])
        self.assertEqual((updates[0]["amount"], issues), (5, []))

    def test_actual_is_recognised_by_code_or_name(self):
        self.assertTrue(is_actual_version("ACT", "Actual"))
        self.assertTrue(is_actual_version("ACTUALS_V2", None))
        self.assertFalse(is_actual_version("BUDGET", "Budget"))
        self.assertFalse(is_actual_version())


if __name__ == "__main__":
    unittest.main()
