"""Deterministic FX rate resolution with exact Decimal precision and provenance."""

from __future__ import annotations

from decimal import Decimal

from src.models import FXRate


class FXResolver:
    """Resolve direct and triangulated exchange rates without rate-type fallback."""

    def __init__(self, fx_rates: list[FXRate], *, presentation_currency: str = "GBP") -> None:
        self.presentation_currency = presentation_currency
        self._rates: dict[tuple[str, str, str], FXRate] = {}
        self._by_type: dict[str, list[FXRate]] = {}
        for rate in fx_rates:
            key = (rate.base_currency, rate.quote_currency, rate.rate_type)
            self._rates[key] = rate
            self._by_type.setdefault(rate.rate_type, []).append(rate)

    def get_rate_object_with_sources(
        self,
        base: str,
        quote: str,
        rate_type: str,
    ) -> tuple[Decimal | None, list[str], list[FXRate]]:
        """Return (rate, source_refs, rate_objects) for base/quote at the exact rate_type.

        Convention: base/quote is units of quote per 1 unit of base.
        Never falls back to another rate_type when a rate is missing.
        """
        if base == quote:
            return Decimal("1"), [], []

        direct = self._rates.get((base, quote, rate_type))
        if direct is not None:
            return direct.rate, [direct.source_ref], [direct]

        # Cross-rate lookup: A/C = A/B * B/C using the exact same rate_type.
        same_type_rates = self._by_type.get(rate_type, [])
        first_legs = [r for r in same_type_rates if r.base_currency == base]
        for first in first_legs:
            second = self._rates.get((first.quote_currency, quote, rate_type))
            if second is not None:
                return (
                    first.rate * second.rate,
                    [first.source_ref, second.source_ref],
                    [first, second],
                )

        return None, [], []

    def get_rate_with_sources(
        self,
        base: str,
        quote: str,
        rate_type: str,
    ) -> tuple[Decimal | None, list[str]]:
        """Return (rate, source_refs) for base/quote at the exact rate_type."""
        rate, sources, _ = self.get_rate_object_with_sources(base, quote, rate_type)
        return rate, sources

    def get_rate(self, base: str, quote: str, rate_type: str) -> Decimal | None:
        """Return exchange rate (quote per 1 base) for the exact rate_type, or None."""
        rate, _ = self.get_rate_with_sources(base, quote, rate_type)
        return rate

    def to_presentation_with_sources(
        self,
        amount: Decimal,
        currency: str,
        rate_type: str,
        presentation_currency: str | None = None,
    ) -> tuple[Decimal | None, list[str]]:
        """Convert amount in currency to presentation currency at full Decimal precision with provenance."""
        if isinstance(amount, float):
            raise TypeError("float is not allowed for monetary amounts; use Decimal")

        target_ccy = presentation_currency or self.presentation_currency
        if currency == target_ccy:
            return amount, []

        rate, sources = self.get_rate_with_sources(target_ccy, currency, rate_type)
        if rate is None:
            return None, []
        if rate == Decimal("0"):
            raise ValueError(f"Zero FX rate encountered for {target_ccy}/{currency} ({rate_type})")

        return amount / rate, sources

    def to_gbp_with_sources(
        self,
        amount: Decimal,
        currency: str,
        rate_type: str,
    ) -> tuple[Decimal | None, list[str]]:
        """Convert amount in currency to presentation currency (default GBP) with provenance."""
        return self.to_presentation_with_sources(amount, currency, rate_type)

    def to_gbp(self, amount: Decimal, currency: str, rate_type: str) -> Decimal | None:
        """Convert amount in currency to presentation currency (default GBP), or None if rate missing."""
        converted, _ = self.to_presentation_with_sources(amount, currency, rate_type)
        return converted
