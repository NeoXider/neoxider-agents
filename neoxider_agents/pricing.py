"""OpenAI API list prices, for an API-equivalent estimate of usage paid by subscription (Codex) or free (Junie Lite).

The estimate is the price the same requests would cost on the OpenAI API at Standard list prices; it is not a bill.
Prices change: set ``AGENT_API_PRICES`` to a JSON file ``{"model": {"short": [in, cached, write, out],
"long": [in, cached, write, out]}}`` (dollars per 1M tokens) to add models or replace these.
"""
import json
import os

AS_OF = "2026-12-03"
SOURCE = "https://developers.openai.com/api/docs/pricing"
LONG_CONTEXT = 272000  # input tokens of one request above which the long-context column applies
# $ per 1M tokens, Standard tier: (input, cached input, 30-minute cache write, output) for <=272K and >272K input.
PRICES = {
    "gpt-6.2-astra": ((8.00, 0.40, 10.00, 40.00), (16.00, 0.80, 20.00, 60.00)),
    "gpt-6.2-sol": ((2.00, 0.10, 2.50, 10.00), (4.00, 0.20, 5.00, 15.00)),
    "gpt-6.1-sol": ((2.00, 0.10, 2.50, 10.00), (4.00, 0.20, 5.00, 15.00)),
    "gpt-6-luna": ((0.10, 0.01, 0.125, 0.50), (0.20, 0.02, 0.25, 0.75)),
    "gpt-5.6-luna": ((0.20, 0.02, 0.25, 1.20), (0.40, 0.04, 0.50, 1.80)),
}


def label():
    extra = " + AGENT_API_PRICES" if os.environ.get("AGENT_API_PRICES") else ""
    return "OpenAI API Standard list prices as of %s (%s)%s; an estimate, not a bill" % (AS_OF, SOURCE, extra)


def _overrides():
    path = os.environ.get("AGENT_API_PRICES")
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as source:
            data = json.load(source)
        table = {}
        for model, row in data.items():
            short, long_ = row.get("short"), row.get("long") or row.get("short")
            if all(isinstance(part, list) and len(part) == 4 for part in (short, long_)):
                table[str(model)] = (tuple(float(x) for x in short), tuple(float(x) for x in long_))
        return table
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def rates(model):
    """Prices for MODEL; ``junie-lite/gpt-6-luna`` and ``gpt-6.2-sol-medium`` resolve to their OpenAI model."""
    if not model:
        return None
    table = dict(PRICES, **_overrides())
    name = str(model).rsplit("/", 1)[-1].lower()
    while name:
        if name in table:
            return table[name]
        name = name.rpartition("-")[0]
    return None


def request_cost(model, uncached, cached=0, write=0, output=0):
    """Dollars for one request, or None for an unpriced model. Input tokens here exclude the cached ones."""
    table = rates(model)
    if not table:
        return None
    price = table[1] if uncached + cached + write > LONG_CONTEXT else table[0]
    return (uncached * price[0] + cached * price[1] + write * price[2] + output * price[3]) / 1e6
