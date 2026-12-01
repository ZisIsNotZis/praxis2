"""DeepSeek's published onshore RMB rates. Amounts are integer nano-yuan."""

from datetime import datetime

from .deepseek_tariff import BEIJING, STATUTORY_DAYS, next_off_peak


FLASH = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}
TOKEN_RATES = {"flash": (40, 2_000, 8_000), "pro": (300, 9_000, 27_000)}
TOKEN_PARTS = ("input_hit", "input_miss", "output")
WEB_CALL_NANO = 5_000_000
TARIFF_START = datetime(2026, 8, 17, tzinfo=BEIJING)


def tariff_band(ms):
    timestamp = ms / 1000
    local = datetime.fromtimestamp(timestamp, BEIJING)
    if local < TARIFF_START or local.year not in STATUTORY_DAYS:
        return None
    return "peak" if next_off_peak(timestamp) > timestamp else "off_peak"


def token_cost(usage, start, end):
    """Read recorded RMB charges or reconstruct them from official token usage."""
    if "billing_nano" in usage:
        return usage["billing_nano"]
    model = usage.get("pricing_model") or ("flash" if usage.get("cost_usd") else None)
    quantities = [usage.get(key) for key in ("cache_hit_tokens", "cache_miss_tokens", "completion_tokens")]
    if model not in TOKEN_RATES or not all(type(value) is int and value >= 0 for value in quantities):
        return None
    provider_time = usage.get("provider_created_ms")
    band = tariff_band(provider_time if provider_time is not None else start)
    if band is None or (provider_time is None and band != tariff_band(end)):
        return None
    divisor = 1 if band == "peak" else 2
    return {part: units * rate // divisor for part, units, rate in zip(TOKEN_PARTS, quantities, TOKEN_RATES[model])}
