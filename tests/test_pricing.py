"""
Day 41 — Price Table & Cost Estimation Unit Tests

Verifies:
1. config.yaml loads per-model input/output prices per 1M tokens with effective dates.
2. estimate_cost(model, tokens_in, tokens_out) matches hand-calculated USD values.
3. Free models (ollama, mock) have non-zero paid-equivalent rates flagged as estimated equivalents.
4. Zero tokens, unknown models, case-insensitive model names, and negative token guards work cleanly.
"""

import pytest

from app.config import PriceConfig, load_yaml_config
from app.stats import estimate_cost, estimate_cost_detail


def test_config_loads_price_table_with_effective_dates():
    """All configured models in config.yaml have valid price entries."""
    cfg = load_yaml_config("config.yaml")

    for model_name in (
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "gemini-3.5-flash-lite",
        "qwen2.5:3b",
        "mock-1",
    ):
        price = cfg.get_model_price(model_name)
        assert price is not None
        assert price.input_per_1m > 0
        assert price.output_per_1m > 0
        assert price.effective_date is not None


def test_estimate_cost_with_simple_hand_calculated_numbers():
    """Verify exact per-1M token arithmetic against hand-calculated values."""
    table = {
        "test-model": PriceConfig(
            input_per_1m=2.00,
            output_per_1m=6.00,
            provider="test",
            effective_date="2026-01-01",
        )
    }

    # 1M in ($2.00) + 1M out ($6.00) = $8.00
    assert estimate_cost("test-model", 1_000_000, 1_000_000, prices=table) == 8.0

    # 500k in ($1.00) + 250k out ($1.50) = $2.50
    assert estimate_cost("test-model", 500_000, 250_000, prices=table) == 2.5

    # 1,000 in ($0.002) + 500 out ($0.003) = $0.005
    assert estimate_cost("test-model", 1_000, 500, prices=table) == 0.005

    # Zero tokens -> $0.0
    assert estimate_cost("test-model", 0, 0, prices=table) == 0.0


def test_estimate_cost_uses_yaml_config_for_paid_and_free_models():
    """Verify real config.yaml pricing for hosted and free (paid-equivalent) models."""
    # mock-1: $0.50 / 1M in, $1.50 / 1M out -> 1,000 in + 2,000 out = $0.0005 + $0.0030 = $0.0035
    assert estimate_cost("mock-1", 1_000, 2_000) == 0.0035

    # qwen2.5:3b (Ollama): $0.05 / 1M in, $0.15 / 1M out -> 1M in + 1M out = $0.20
    assert estimate_cost("qwen2.5:3b", 1_000_000, 1_000_000) == 0.2

    # gemini-3.5-flash-lite: $0.10 / 1M in, $0.40 / 1M out -> 100k in + 50k out = $0.01 + $0.02 = $0.03
    assert estimate_cost("gemini-3.5-flash-lite", 100_000, 50_000) == 0.03

    # Case-insensitive lookup
    assert estimate_cost("MOCK-1", 1_000, 2_000) == 0.0035


def test_estimate_cost_detail_metadata_and_billing_distinction():
    """CostEstimate tracks effective_date, provider, paid_equivalent, and billing_source='estimate'."""
    mock_detail = estimate_cost_detail("mock-1", 1_000, 2_000)
    assert mock_detail.cost_usd == 0.0035
    assert mock_detail.provider == "mock"
    assert mock_detail.effective_date == "2026-01-01"
    assert mock_detail.billing_source == "estimate"
    assert mock_detail.paid_equivalent is True

    groq_detail = estimate_cost_detail("openai/gpt-oss-120b", 1_000_000, 1_000_000)
    assert groq_detail.cost_usd == 0.75
    assert groq_detail.provider == "groq"
    assert groq_detail.paid_equivalent is False


def test_unknown_model_and_negative_tokens():
    """Unknown models return 0.0; negative token counts raise ValueError."""
    assert estimate_cost("nonexistent-model", 1000, 1000) == 0.0

    with pytest.raises(ValueError):
        estimate_cost("mock-1", -1, 10)
    with pytest.raises(ValueError):
        estimate_cost("mock-1", 10, -1)
