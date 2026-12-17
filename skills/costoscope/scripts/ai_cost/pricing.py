from __future__ import annotations

import json
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_PRICE_FILE = Path(__file__).resolve().parent.parent.parent / "assets" / "prices.json"

REQUIRED_KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")


class PriceBook:
    """Dated API list prices and exchange rates kept outside the ledger."""

    def __init__(self, payload: dict):
        self.as_of = payload.get("as_of", "")
        self.fx = {key: float(value) for key, value in payload.get("fx", {}).items()}
        self.sources = payload.get("sources", {})
        self.models = payload.get("models", [])

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PriceBook":
        with open(path or DEFAULT_PRICE_FILE, encoding="utf-8") as handle:
            return cls(json.load(handle))

    def _model_candidates(self, provider: str | None, model: str):
        model = (model or "").lower()
        short = model.split("/")[-1]
        names = [model]
        if short not in names:
            names.append(short)
        for entry in self.models:
            if provider and entry.get("provider", "").lower() != provider.lower():
                continue
            names_for_entry = {entry.get("model", "").lower()}
            names_for_entry.update(alias.lower() for alias in entry.get("aliases", []))
            if any(name in names_for_entry for name in names):
                return entry
        return None

    def find(self, provider: str | None, model: str) -> dict | None:
        entry = self._model_candidates(provider, model)
        if entry is None and provider:
            entry = self._model_candidates(None, model)
        return entry

    def rate_for(
        self, entry: dict, speed: str | None, prompt_tokens: int, occurred_at: str | None = None
    ) -> dict | None:
        speeds = speed or "standard"
        if speeds.lower() != "standard":
            fast = entry.get("fast")
            if speeds.lower() == "fast" and fast:
                return self._choose_tier(fast, prompt_tokens)
            return None
        rate = self._choose_tier(entry, prompt_tokens)
        if rate is not None and entry.get("time_tiers"):
            return self._time_tier_rate(entry["time_tiers"], occurred_at)
        return rate

    @staticmethod
    def _time_tier_rate(config: dict, occurred_at: str | None) -> dict | None:
        if not occurred_at:
            return None
        try:
            when = dt.datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            local = when.astimezone(ZoneInfo(config["timezone"]))
        except (ValueError, KeyError):
            return None
        if local.date().isoformat() in set(config.get("holidays") or []):
            peak = False
        else:
            minute = local.hour * 60 + local.minute
            peak = False
            for window in config.get("windows", []):
                if local.weekday() not in window.get("days", []):
                    continue
                start_hour, start_minute = (int(part) for part in window["start"].split(":"))
                end_hour, end_minute = (int(part) for part in window["end"].split(":"))
                if start_hour * 60 + start_minute <= minute < end_hour * 60 + end_minute:
                    peak = True
                    break
        candidate = dict(config["peak"] if peak else config["off_peak"])
        candidate["time_tier"] = "peak" if peak else "off_peak"
        return candidate if all(key in candidate for key in REQUIRED_KEYS) else None

    @staticmethod
    def _choose_tier(entry: dict, prompt_tokens: int) -> dict | None:
        tiers = entry.get("tiers")
        if not tiers:
            candidate = entry
        else:
            candidate = None
            for tier in tiers:
                limit = tier.get("prompt_tokens_up_to")
                if limit is None or prompt_tokens <= limit:
                    candidate = tier
                    break
            if candidate is None:
                return None
        if not all(key in candidate for key in REQUIRED_KEYS):
            return None
        return candidate

    def convert(self, amount: float, currency: str) -> float | None:
        if currency.upper() == "CNY":
            return amount
        rate = self.fx.get(currency.upper())
        if rate is None:
            return None
        return amount * rate


def price_event(event: dict, book: PriceBook) -> dict:
    """Price one usage event in CNY with a breakdown by token category.

    The actual provider tier is chosen per request because prompt thresholds
    (for example Haiku's 100k boundary) cannot be recovered from monthly sums.
    """
    provider = event.get("provider")
    model = event.get("model") or ""
    entry = book.find(provider, model)
    if entry is None:
        return {"priced": False, "reason": f"no rate card for {provider or '?'} / {model or '?'}"}

    input_tokens = int(event.get("input_tokens") or 0)
    output_tokens = int(event.get("output_tokens") or 0)
    cache_read = int(event.get("cache_read_tokens") or 0)
    cache_write = int(event.get("cache_write_tokens") or 0)
    write_5m = int(event.get("cache_write_5m_tokens") or 0)
    write_1h = int(event.get("cache_write_1h_tokens") or 0)
    prompt_tokens = input_tokens + cache_read + cache_write

    rate = book.rate_for(entry, event.get("speed"), prompt_tokens, event.get("occurred_at"))
    if rate is None:
        return {
            "priced": False,
            "reason": f"no applicable rate (speed={event.get('speed') or 'standard'}, prompt={prompt_tokens})",
        }

    currency = entry.get("currency", "USD")
    parts = {
        "input": input_tokens * rate["input"] / 1_000_000,
        "output": output_tokens * rate["output"] / 1_000_000,
        "cache_read": cache_read * rate["cache_read"] / 1_000_000,
    }

    if write_5m or write_1h:
        parts["cache_write"] = (
            write_5m * rate["cache_write_5m"] + write_1h * rate["cache_write_1h"]
        ) / 1_000_000
    elif cache_write:
        # Some logs report a single cache-write bucket. Use the five-minute
        # rate if the provider's card has one; a missing bucket is unpriced.
        parts["cache_write"] = cache_write * rate["cache_write_5m"] / 1_000_000
    else:
        parts["cache_write"] = 0.0

    if currency.upper() != "CNY" and currency.upper() not in book.fx:
        return {"priced": False, "reason": f"no CNY exchange rate for {currency}"}

    factor = 1.0 if currency.upper() == "CNY" else book.fx[currency.upper()]
    parts_cny = {key: value * factor for key, value in parts.items()}
    return {
        "priced": True,
        "amount_cny": sum(parts_cny.values()),
        "parts_cny": parts_cny,
        "currency": currency,
        "amount_original": sum(parts.values()),
        "price_model": entry.get("model"),
        "price_as_of": book.as_of,
        "price_source": entry.get("source") or book.sources.get(entry.get("provider", ""), {}).get("url"),
        "alias": bool(entry.get("assumed")),
        "time_tier": rate.get("time_tier"),
    }
