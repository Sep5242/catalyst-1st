"""Price-based replay checks using levels available before the evaluated entry."""

from math import isfinite


def entry_ceiling(stop, target, cost):
    """Return the maximum entry for 2:1 after round-trip cost per share."""
    if not all(isfinite(value) for value in (stop, target, cost)):
        raise ValueError("Stop, target and cost must be finite.")
    if stop <= 0 or target <= stop or cost < 0 or target - stop <= 3 * cost:
        raise ValueError("Enter a positive stop, a higher target and feasible trading costs.")
    return (target + 2 * stop) / 3 - cost


def review_price(price, stop, ceiling):
    if price is None:
        return "No price"
    if price <= stop:
        return "Invalidated"
    if price > ceiling:
        return "Watch for pullback"
    return "Within 2:1 entry ceiling"
