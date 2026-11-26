# USAGE_ALERTS_V1
# USAGE_LEVEL_V1
"""Post-answer token usage warnings and traffic-light level. Must never break delivery."""
import json
from pathlib import Path

DEFAULTS = {
    "request_tokens": 150000,
    "local_request_tokens": 26000,
    "fresh_input_tokens": 150000,
    "cost_usd": 0.10,
    "cache_hit_min": 0.60,
    "cache_check_min_tokens": 50000,
    "yellow_ratio": 0.5,
    "level_reaction": 1,
}
EMOJI = {"green": "🟢", "yellow": "🟡", "red": "🔴"}
CONFIG = Path.home() / ".config/talk-opencode/usage_alerts.json"


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _tokens(obj):
    raw = obj.get("tokens") if isinstance(obj, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    cache = raw.get("cache") if isinstance(raw.get("cache"), dict) else {}
    return {
        "input": _num(raw.get("input")),
        "output": _num(raw.get("output")),
        "reasoning": _num(raw.get("reasoning")),
        "read": _num(cache.get("read")),
        "write": _num(cache.get("write")),
    }


def _thresholds():
    values = dict(DEFAULTS)
    try:
        loaded = json.loads(CONFIG.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for key in DEFAULTS:
                if key in loaded and not isinstance(loaded[key], bool) \
                        and isinstance(loaded[key], (int, float)):
                    values[key] = loaded[key]
    except Exception:
        pass
    return values


def _fmt(number):
    return f"{int(round(number)):,}".replace(",", " ")


def _short(value, limit=110):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_text(error):
    if isinstance(error, dict):
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        name = error.get("name") or error.get("type") or error.get("code") or ""
        message = error.get("message") or data.get("message") or ""
        return _short((str(name) + ": " + str(message)).strip(": "))
    return _short(error)


def assess(fresh, before, after, model):
    """Return (level_emoji_or_None, warning_text_or_None)."""
    limits = _thresholds()
    assistants = [
        m for m in (fresh or [])
        if isinstance(m, dict) and m.get("type") == "assistant"
    ]
    model = model if isinstance(model, dict) else {}
    local = model.get("providerID") == "ollama-pc"
    request_limit = limits["local_request_tokens"] if local else limits["request_tokens"]
    lines = []
    ratios = []

    biggest, biggest_size = None, 0
    for message in assistants:
        t = _tokens(message)
        size = t["input"] + t["read"] + t["write"]
        if size > biggest_size:
            biggest, biggest_size = t, size

    if request_limit > 0:
        ratios.append(biggest_size / request_limit)
    if biggest_size >= request_limit:
        lines.append(
            f"Размер одного запроса к модели дошёл до {_fmt(biggest_size)} токенов "
            f"(порог {_fmt(request_limit)}). Длинная история удорожает и замедляет ответы; "
            "для новой темы лучше начать новую сессию."
        )

    if isinstance(before, dict) and isinstance(after, dict):
        t0, t1 = _tokens(before), _tokens(after)
        fresh_input = max(0, t1["input"] - t0["input"])
        cost = _num(after.get("cost")) - _num(before.get("cost"))
    else:
        fresh_input = sum(_tokens(m)["input"] for m in assistants)
        cost = 0
    if limits["fresh_input_tokens"] > 0:
        ratios.append(fresh_input / limits["fresh_input_tokens"])
    if limits["cost_usd"] > 0:
        ratios.append(cost / limits["cost_usd"])
    if fresh_input >= limits["fresh_input_tokens"]:
        lines.append(
            f"Свежий (некешированный) вход за задание: {_fmt(fresh_input)} токенов "
            f"(порог {_fmt(limits['fresh_input_tokens'])})."
        )
    if cost >= limits["cost_usd"]:
        lines.append(
            f"Стоимость задания по счётчику сессии ≈ ${cost:.2f} "
            f"(порог ${limits['cost_usd']:.2f})."
        )

    if biggest and biggest_size >= limits["cache_check_min_tokens"]:
        hit = biggest["read"] / biggest_size
        if hit < limits["cache_hit_min"]:
            lines.append(
                f"Низкое попадание в кеш: {hit * 100:.0f}% на запросе в "
                f"{_fmt(biggest_size)} токенов (порог {limits['cache_hit_min'] * 100:.0f}%)."
            )

    cut = sum(1 for m in assistants if m.get("finish") == "length")
    if cut:
        lines.append(f"Ответов, оборванных по длине (finish=length): {cut}. Текст мог прийти неполным.")

    errors = [m.get("error") for m in assistants if m.get("error")]
    if errors:
        lines.append(
            f"Ошибок провайдера в ходе задания: {len(errors)}. "
            f"Последняя: {_error_text(errors[-1])}"
        )

    if lines:
        level = "red"
    elif ratios and max(ratios) >= limits["yellow_ratio"]:
        level = "yellow"
    else:
        level = "green"
    emoji = EMOJI[level] if limits["level_reaction"] else None
    text = None
    if lines:
        text = "⚠️ Предупреждение о расходе:\n" + "\n".join("- " + line for line in lines)
    return emoji, text


def build_alert(fresh, before, after, model):
    return assess(fresh, before, after, model)[1]
