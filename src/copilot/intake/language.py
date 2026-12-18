"""Language detection with Lingua: deterministic and instant, so no model tokens are spent."""

from __future__ import annotations

from functools import lru_cache

from lingua import IsoCode639_1, LanguageDetector, LanguageDetectorBuilder

# Detection on the first part of a message is as accurate as on all of it, and faster.
_MAX_CHARS = 2000


@lru_cache(maxsize=4)
def _detector(codes: tuple[str, ...]) -> LanguageDetector:
    iso = [getattr(IsoCode639_1, code.upper()) for code in codes]
    return LanguageDetectorBuilder.from_iso_codes_639_1(*iso).build()


def detect_language(text: str, codes: list[str], min_confidence: float) -> tuple[str | None, float]:
    """Returns (ISO 639-1 code, confidence), or (None, confidence) when unsure."""
    text = text.strip()[:_MAX_CHARS]
    if not text:
        return None, 0.0
    values = _detector(tuple(sorted(codes))).compute_language_confidence_values(text)
    if not values:
        return None, 0.0
    best = values[0]
    confidence = round(float(best.value), 3)
    if confidence < min_confidence:
        return None, confidence
    return best.language.iso_code_639_1.name.lower(), confidence
