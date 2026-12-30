"""
Period Offset (lag) support: formulas that read an earlier period, e.g. X[t-1].

Same syntax as the API's Helpers/FormulaLagParser.cs, which validates it when a
formula is saved:
  X, X[t], X[t-0]   this period
  X[t-1] … X[t-n]   n periods back in the year's own period order

"Back" means the period's POSITION in the time-period template, never TimeId - n:
a financial year runs 4, 5 … 12, 1, 2, 3 and a 13-period year can have its extra
period (TimeId 13) in the middle.
"""
import re

TEMPLATE_FINANCIAL = 2
TEMPLATE_PERIODS_13 = 4

# CODE[t-n]. Codes can be all digits (e.g. 200), like everywhere else.
_REFERENCE = re.compile(r'([A-Za-z0-9_]+)\s*\[\s*[tT]\s*(?:-\s*(\d{1,3})\s*)?\]')


def has_lag_syntax(formula: str | None) -> bool:
    return bool(formula) and ('[' in formula or ']' in formula)


def replace_references(formula: str, on_lag) -> str:
    """Rewrites every CODE[t…]: this-period forms become CODE, and each lagged one
    becomes on_lag(code, n). Raises ValueError for any bracket it can't read."""
    def rewrite(match: re.Match) -> str:
        periods_back = int(match.group(2) or 0)
        return match.group(1) if periods_back == 0 else on_lag(match.group(1), periods_back)

    result = _REFERENCE.sub(rewrite, formula)
    if has_lag_syntax(result):
        raise ValueError(f"Period reference not understood in formula: {formula}")
    return result


def reads_earlier_period(formula: str | None) -> bool:
    """True when the formula has at least one lagged reference (X[t-1] or further)."""
    return bool(formula) and any(int(n or 0) > 0 for _, n in _REFERENCE.findall(formula))


def reads_own_earlier_period(code: str, formula: str | None) -> bool:
    """True for a running balance: the formula reads its own metric in an earlier period."""
    return bool(formula) and any(int(n or 0) > 0 and read.upper() == code.upper()
                                 for read, n in _REFERENCE.findall(formula))


def current_period_part(formula: str) -> str:
    """The formula with lagged references replaced by 0, so only codes read for THIS
    period remain. Those alone decide the calculation order within a period."""
    return _REFERENCE.sub(lambda m: '0' if int(m.group(2) or 0) else m.group(1), formula)


def build_period_order(time_ids: list[int], template: int | None,
                       start_time_id: int | None, extra_period_quarter: int | None) -> list[int]:
    """TimeIds in the order they run through the year. Mirrors the API's
    SpreadSheetRepository.BuildPeriodSequence; `time_ids` = Times.Id ordered by Id."""
    order = list(time_ids[:12])
    if template == TEMPLATE_FINANCIAL and start_time_id in order:
        start = order.index(start_time_id)
        return order[start:] + order[:start]
    if template == TEMPLATE_PERIODS_13 and extra_period_quarter in (1, 2, 3, 4):
        order.insert(extra_period_quarter * 3, 13)
    return order
