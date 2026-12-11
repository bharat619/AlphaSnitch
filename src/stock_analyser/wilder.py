"""Canonical arithmetic shared by fixed-anchor Wilder indicators."""

from decimal import Decimal
from fractions import Fraction

from stock_analyser.indicators import _decimal


def wilder_seed(values: tuple[Fraction, ...], period: int) -> Decimal:
    """Round the arithmetic mean once for an already validated seed window."""
    return _decimal(sum(values, Fraction()) / period)


def wilder_update(previous: Decimal, value: Fraction, period: int) -> Decimal:
    """Round once after combining the canonical prior state and exact input."""
    return _decimal(((period - 1) * Fraction(previous) + value) / period)
