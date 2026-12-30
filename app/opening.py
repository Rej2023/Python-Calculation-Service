"""
Period Offset (PO-10): what X[t-n] reads when it goes back past the first period.

  1. The same version's previous year (P1 with t-1 reads last year's last period).
     A stored 0 is a real balance; only a missing or NULL value counts as empty.
  2. The "Opening balance from" line, as entered in this year's first period. It is the
     balance just before the year starts, so only the step directly before the first
     period can use it (t-1 in P1, t-2 in P2 …).
  3. Nothing: the caller uses 0 and reports a warning.

Actual versions follow that order. In every other version (Budget, Forecast, Scenario)
an amount entered on the opening line wins over the previous year. The grid saves 0 in
driver cells nobody filled in, so a 0 on the opening line counts as "not entered".

Same rules as the API's Repository/SpreadSheet/OpeningValues.cs (grid and consolidation).
"""
from app.lag import reads_own_earlier_period


def is_actual_version(*code_and_name: str | None) -> bool:
    """There is no version type in the database, so "Actual" is recognised by its code or name."""
    return any((text or "").strip().lower().startswith("actual") for text in code_and_name)


class OpeningValues:
    def __init__(self, period_order: list[int], last_year: dict[tuple[str, int], float],
                 opening_lines: dict[str, str], actual: bool):
        """last_year = {(METRIC CODE, time_id): amount}, opening_lines = {METRIC CODE: DRIVER CODE}."""
        self._order = period_order
        self._last_year = {(code.upper(), time_id): amount for (code, time_id), amount in last_year.items()}
        self._lines = {metric.upper(): line.upper() for metric, line in opening_lines.items()}
        self._actual = actual

    def value(self, metric: str, read: str, before_start: int, formulas: dict[str, str | None],
              first_period: dict[str, float | None]):
        """The value `metric`'s formula gets for `read`, `before_start` periods before the
        first one (1 = the period just before it), or None when there is nothing to use."""
        read = read.upper()
        position = len(self._order) - before_start
        last_year = self._last_year.get((read, self._order[position])) if position >= 0 else None

        entered = None
        if before_start == 1:
            line = self._opening_line(metric.upper(), read, formulas)
            entered = first_period.get(line) or None  # 0 = nobody filled it in

        choices = (last_year, entered) if self._actual else (entered, last_year)
        return next((value for value in choices if value is not None), None)

    def _opening_line(self, metric: str, read: str, formulas: dict[str, str | None]) -> str | None:
        """A running balance (CLOSING = CLOSING[t-1] + MOVE) owns its opening line, whoever
        reads it. Otherwise the line set on the formula doing the reading is used."""
        if reads_own_earlier_period(read, formulas.get(read)) and read in self._lines:
            return self._lines[read]
        if metric != read and reads_own_earlier_period(metric, formulas.get(metric)):
            return None  # the formula's line is for its own balance, not for this other metric
        return self._lines.get(metric)
