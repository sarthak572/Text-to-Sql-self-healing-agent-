"""Execution accuracy: does a predicted query return the same rows as the gold query?

Rules (decided for this eval, not Spider's official ones):
- Column names are ignored: COUNT(*) AS n and count(*) both match.
- Column order is ignored: (name, total) matches (total, name).
- Extra or missing columns are wrong: the question says what to return.
- Numbers are compared as floats rounded to 2 decimals, so Decimal('3.98') == 3.98.
- Row order matters only when the question asks for an order (ordered=True).
- Duplicate rows count: [(1,), (1,)] does not match [(1,)].
"""

from collections import Counter
from datetime import date, datetime
from decimal import Decimal


def _normalize(value):
    if isinstance(value, bool):  # bool is a subclass of int; keep it as-is
        return value
    if isinstance(value, (int, float, Decimal)):
        return round(float(value), 2)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _row_key(row: dict) -> tuple:
    """A row's values, normalized and sorted, so names and column order don't matter."""
    values = [_normalize(v) for v in row.values()]
    # sort by type name first so a str is never compared with a float
    return tuple(sorted(values, key=lambda v: (type(v).__name__, str(v))))


def compare_rows(gold: list[dict], pred: list[dict], ordered: bool) -> bool:
    """True if pred returns the same rows as gold."""
    if gold and pred and len(gold[0]) != len(pred[0]):
        return False
    gold_keys = [_row_key(r) for r in gold]
    pred_keys = [_row_key(r) for r in pred]
    if ordered:
        return gold_keys == pred_keys
    return Counter(gold_keys) == Counter(pred_keys)


if __name__ == "__main__":
    # names ignored, numbers normalized
    assert compare_rows([{"count": 3503}], [{"track_count": Decimal("3503")}], ordered=False)
    assert compare_rows([{"avg": Decimal("393.5992")}], [{"x": 393.599}], ordered=False)
    # column order ignored
    assert compare_rows([{"name": "Rock", "n": 1297}], [{"n": 1297, "name": "Rock"}], ordered=False)
    # extra column is wrong
    assert not compare_rows([{"name": "Rock"}], [{"id": 1, "name": "Rock"}], ordered=False)
    # row order: ignored unless ordered
    a, b = [{"y": 2021}, {"y": 2022}], [{"y": 2022}, {"y": 2021}]
    assert compare_rows(a, b, ordered=False)
    assert not compare_rows(a, b, ordered=True)
    # duplicates count
    assert not compare_rows([{"x": 1}, {"x": 1}], [{"x": 1}], ordered=False)
    # wrong values, empty results
    assert not compare_rows([{"x": 1}], [{"x": 2}], ordered=False)
    assert not compare_rows([{"x": 1}], [], ordered=False)
    assert compare_rows([], [], ordered=False)
    # dates
    assert compare_rows([{"d": date(2023, 1, 1)}], [{"d": date(2023, 1, 1)}], ordered=False)
    print("scorer self-check passed")
