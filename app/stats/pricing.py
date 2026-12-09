"""
Token Pricing & Cost Estimation (Day 41).

Computes estimated USD request costs from per-1M-token rates configured in
config.yaml. Free/local models (e.g. Ollama, Mock) are assigned paid-equivalent
rates so cost dashboards remain meaningful.
"""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel

from app.config import PriceConfig, load_yaml_config


class CostEstimate(BaseModel):
    """Structured cost breakdown distinguishing estimates from measured billing."""

    model: str
    provider: str | None = None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    effective_date: str | None = None
    billing_source: Literal["estimate", "measured"] = "estimate"
    paid_equivalent: bool = False


def _lookup_price(model: str, price_table: Mapping[str, PriceConfig]) -> PriceConfig | None:
    if not model:
        return None
    if model in price_table:
        return price_table[model]
    normalized = model.strip().lower()
    for key, price_cfg in price_table.items():
        if key.strip().lower() == normalized:
            return price_cfg
    return None


def estimate_cost(
    model: str,
    tokens_in: int,
    tokens_out: int,
    prices: Mapping[str, PriceConfig] | None = None,
) -> float:
    """
    Estimate request cost in USD from input/output token counts and config prices.

    Rates are defined per 1,000,000 tokens. Unknown models return 0.0.
    """
    if tokens_in < 0 or tokens_out < 0:
        raise ValueError("Token counts must be non-negative.")

    price_table = prices if prices is not None else load_yaml_config().prices
    price = _lookup_price(model, price_table)
    if price is None:
        return 0.0

    in_cost = (tokens_in / 1_000_000) * price.input_per_1m
    out_cost = (tokens_out / 1_000_000) * price.output_per_1m
    return round(in_cost + out_cost, 10)


def estimate_cost_detail(
    model: str,
    tokens_in: int,
    tokens_out: int,
    prices: Mapping[str, PriceConfig] | None = None,
) -> CostEstimate:
    """Return cost estimate along with effective_date, provider, and billing_source metadata."""
    price_table = prices if prices is not None else load_yaml_config().prices
    price = _lookup_price(model, price_table)
    cost = estimate_cost(model=model, tokens_in=tokens_in, tokens_out=tokens_out, prices=price_table)

    return CostEstimate(
        model=model,
        provider=price.provider if price else None,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost,
        effective_date=price.effective_date if price else None,
        billing_source="estimate",
        paid_equivalent=price.is_estimated_equivalent if price else False,
    )
