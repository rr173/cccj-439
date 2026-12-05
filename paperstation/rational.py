"""Exact rational quantities.

All ledger amounts are stored as :class:`fractions.Fraction`.  Decimal
strings are parsed exactly (no binary floating point is ever involved).  A
display decimal is produced only at the API boundary; it is rounded
half-even to the requested number of places and is never fed back into a
calculation.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from fractions import Fraction

DEFAULT_PRECISION = 6


class QuantityError(ValueError):
    """Raised when an amount cannot be interpreted exactly."""


def parse_quantity(value, field: str = "amount") -> Fraction:
    """Parse an exact rational from JSON input.

    Accepted: ``int``, ``Decimal`` (produced by ``json.loads`` with
    ``parse_float=Decimal``), decimal strings such as ``"1.250"`` and
    fraction strings such as ``"5/4"``.  ``float`` is rejected so callers
    cannot accidentally lose precision.
    """
    if isinstance(value, bool) or value is None:
        raise QuantityError(f"{field}: expected a decimal string or integer")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise QuantityError(f"{field}: amount must be finite")
        return Fraction(value)
    if isinstance(value, float):
        raise QuantityError(
            f"{field}: JSON floats are not accepted; send a decimal string"
        )
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise QuantityError(f"{field}: amount is empty")
        try:
            if "/" in raw:
                numerator, _, denominator = raw.partition("/")
                if not denominator.strip():
                    raise ValueError("missing denominator")
                return Fraction(int(numerator.strip()), int(denominator.strip()))
            return Fraction(Decimal(raw))
        except (InvalidOperation, ValueError, ZeroDivisionError) as exc:
            raise QuantityError(f"{field}: invalid amount {value!r}") from exc
    raise QuantityError(f"{field}: unsupported amount type {type(value).__name__}")


def parse_nonnegative(value, field: str) -> Fraction:
    amount = parse_quantity(value, field)
    if amount < 0:
        raise QuantityError(f"{field}: must not be negative")
    return amount


def parse_positive(value, field: str) -> Fraction:
    amount = parse_quantity(value, field)
    if amount <= 0:
        raise QuantityError(f"{field}: must be positive")
    return amount


def exact_str(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def display_str(value: Fraction, precision: int = DEFAULT_PRECISION) -> str:
    """Fixed-point rendering; rounding happens here only."""
    if not 0 <= precision <= 18:
        raise QuantityError("precision must be between 0 and 18")
    with localcontext() as ctx:
        ctx.prec = max(80, precision + 20)
        decimal = Decimal(value.numerator) / Decimal(value.denominator)
        quantum = Decimal(1).scaleb(-precision)
        decimal = decimal.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return f"{decimal:.{precision}f}"


def quantity(value: Fraction, precision: int = DEFAULT_PRECISION) -> dict:
    """Wire representation: exact rational plus a display decimal."""
    return {"exact": exact_str(value), "display": display_str(value, precision)}


def encode(obj, precision: int = DEFAULT_PRECISION):
    """Recursively convert Fractions to quantity objects."""
    if isinstance(obj, Fraction):
        return quantity(obj, precision)
    if isinstance(obj, dict):
        return {key: encode(val, precision) for key, val in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [encode(item, precision) for item in obj]
    return obj
