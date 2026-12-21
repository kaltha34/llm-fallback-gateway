from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class ModelPricing:
    """USD cost per 1,000,000 tokens."""

    input_per_1m_usd: Decimal
    output_per_1m_usd: Decimal


# Pricing catalog (USD per 1M tokens)
PRICING_TABLE: dict[str, ModelPricing] = {
    # OpenAI
    "openai:gpt-4o": ModelPricing(Decimal("2.50"), Decimal("10.00")),
    "openai:gpt-4o-mini": ModelPricing(Decimal("0.15"), Decimal("0.60")),
    "openai:gpt-4.1": ModelPricing(Decimal("2.00"), Decimal("8.00")),
    "openai:gpt-4.1-mini": ModelPricing(Decimal("0.40"), Decimal("1.60")),
    "openai:gpt-4.1-nano": ModelPricing(Decimal("0.10"), Decimal("0.40")),
    "openai:gpt-4-turbo": ModelPricing(Decimal("10.00"), Decimal("30.00")),
    "openai:gpt-3.5-turbo": ModelPricing(Decimal("0.50"), Decimal("1.50")),
    "openai:o3-mini": ModelPricing(Decimal("1.10"), Decimal("4.40")),
    # Anthropic
    "anthropic:claude-3-5-sonnet": ModelPricing(Decimal("3.00"), Decimal("15.00")),
    "anthropic:claude-3-5-haiku": ModelPricing(Decimal("0.80"), Decimal("4.00")),
    "anthropic:claude-3-7-sonnet": ModelPricing(Decimal("3.00"), Decimal("15.00")),
    "anthropic:claude-3-opus": ModelPricing(Decimal("15.00"), Decimal("75.00")),
    "anthropic:claude-3-haiku": ModelPricing(Decimal("0.25"), Decimal("1.25")),
    # Google Gemini
    "gemini:gemini-2.5-flash": ModelPricing(Decimal("0.15"), Decimal("0.60")),
    "gemini:gemini-2.5-pro": ModelPricing(Decimal("1.25"), Decimal("10.00")),
    "gemini:gemini-2.0-flash": ModelPricing(Decimal("0.10"), Decimal("0.40")),
    "gemini:gemini-1.5-flash": ModelPricing(Decimal("0.075"), Decimal("0.30")),
    "gemini:gemini-1.5-pro": ModelPricing(Decimal("1.25"), Decimal("5.00")),
    # Local Ollama (self-hosted -> $0 marginal API cost)
    "ollama:*": ModelPricing(Decimal("0.00"), Decimal("0.00")),
}

DEFAULT_PRICING = ModelPricing(Decimal("1.00"), Decimal("3.00"))
ONE_MILLION = Decimal("1000000")


def get_model_pricing(provider: str, model: str) -> ModelPricing:
    """Resolve pricing for a (provider, model) pair with prefix matching."""
    prov = provider.lower()
    mod = model.lower()

    exact_key = f"{prov}:{mod}"
    if exact_key in PRICING_TABLE:
        return PRICING_TABLE[exact_key]

    # Longest prefix match (e.g., claude-3-5-haiku-latest -> claude-3-5-haiku)
    best_match: ModelPricing | None = None
    best_len = 0
    for key, pricing in PRICING_TABLE.items():
        if key.startswith(f"{prov}:"):
            key_model = key.split(":", 1)[1]
            if key_model != "*" and mod.startswith(key_model) and len(key_model) > best_len:
                best_match = pricing
                best_len = len(key_model)

    if best_match is not None:
        return best_match

    wildcard_key = f"{prov}:*"
    if wildcard_key in PRICING_TABLE:
        return PRICING_TABLE[wildcard_key]

    return DEFAULT_PRICING


def calculate_cost_usd(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> Decimal:
    """Calculate exact USD cost for a request rounded to 8 decimal places."""
    pricing = get_model_pricing(provider, model)
    input_cost = (Decimal(max(prompt_tokens, 0)) / ONE_MILLION) * pricing.input_per_1m_usd
    output_cost = (
        Decimal(max(completion_tokens, 0)) / ONE_MILLION
    ) * pricing.output_per_1m_usd
    total = (input_cost + output_cost).quantize(Decimal("0.00000001"))
    return total
