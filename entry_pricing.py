"""Entry fiyat projeksiyonu için saf yardımcılar."""


def entry_cap_price(
    *,
    broken_level: float,
    direction: str,
    entry_buffer_pct: float,
    touch_tolerance_pct: float,
) -> float:
    broken = float(broken_level)
    buffer_ratio = max(0.0, float(entry_buffer_pct)) / 100.0
    touch_ratio = max(0.0, float(touch_tolerance_pct)) / 100.0
    if direction == "long":
        return max(0.0, broken * (1.0 - buffer_ratio) * (1.0 + touch_ratio))
    return max(0.0, broken * (1.0 + buffer_ratio) * (1.0 - touch_ratio))
