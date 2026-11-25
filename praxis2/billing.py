"""DeepSeek's published onshore RMB rates. Amounts are integer nano-yuan."""

from datetime import datetime, timedelta, timezone


FLASH = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}
TOKEN_RATES = {"flash": (40, 2_000, 8_000), "pro": (300, 9_000, 27_000)}
TOKEN_PARTS = ("input_hit", "input_miss", "output")
WEB_CALL_NANO = 5_000_000


def tariff_band(ms):
    utc = datetime.fromtimestamp(ms / 1000, timezone.utc)
    if utc.year != 2026 or utc < datetime(2026, 8, 16, 16, tzinfo=timezone.utc):
        return None
    day = (utc + timedelta(hours=8)).date()
    # Remaining holidays after the August tariff change, in Beijing time.
    holiday = (day.month == 9 and 25 <= day.day <= 27) or (day.month == 10 and day.day <= 7)
    return "peak" if utc.weekday() < 5 and not holiday and (1 <= utc.hour < 4 or 6 <= utc.hour < 10) else "off_peak"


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
