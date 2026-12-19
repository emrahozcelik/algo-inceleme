from __future__ import annotations

from typing import Any, Dict


LEGACY_FTS_COMPAT_FIELDS = frozenset(
    {
        "fts_entry_fib_level",
        "fts_bars_waited",
    }
)


def build_legacy_fts_compat_payload(signal: Any) -> Dict[str, Any]:
    """
    Eski FTS tüketicileri için taşınan alanları tek yerde üretir.

    Yeni SMC akışının veri sözleşmesi `entry_fib_level` ve `bars_waited`
    alanlarını üretir; eski CSV/Telegram tüketicileri hâlâ `fts_*`
    isimlerini okuyabildiği için adaptasyon burada tutulur.
    """
    return {
        "fts_entry_fib_level": getattr(signal, "entry_fib_level", None),
        "fts_bars_waited": getattr(signal, "bars_waited", None),
    }
