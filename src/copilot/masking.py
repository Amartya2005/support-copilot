"""PII masking (milestone 6): Presidio finds card numbers, email addresses, phone numbers,
IBANs and IP addresses, and replaces them with a label before text reaches traces or logs.

Only Presidio's pattern recognizers are used, so no language model is downloaded and nothing
is looked up over the network: masking works the same on an offline machine. (Presidio's own
email recognizer fetches the public suffix list at first use; ours is a plain pattern.)

What is masked is the debugging copy. The ticket, its messages and the audit trail keep the
real text, because people working the case need it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer, RecognizerRegistry
from presidio_analyzer.nlp_engine import NlpArtifacts, NlpEngine
from presidio_analyzer.predefined_recognizers import (
    CreditCardRecognizer,
    IbanRecognizer,
    IpRecognizer,
    PhoneRecognizer,
)
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig

ENTITIES = ("CREDIT_CARD", "EMAIL_ADDRESS", "PHONE_NUMBER", "IBAN_CODE", "IP_ADDRESS")
# Phone numbers carry a low base score in Presidio (digits alone are weak evidence); a masked
# order number is a smaller loss than a leaked phone number, so the bar is low.
SCORE_THRESHOLD = 0.3
MAX_CHARS = 200_000


class _NoNlp(NlpEngine):
    """Pattern recognizers need no tokens or named entities: an engine that returns none."""

    def load(self) -> None:
        return None

    def is_loaded(self) -> bool:
        return True

    def process_text(self, text: str, language: str) -> NlpArtifacts:
        return NlpArtifacts(entities=[], tokens=[], tokens_indices=[], lemmas=[], nlp_engine=self,
                            language=language)

    def process_batch(self, texts: Iterable[str], language: str, batch_size: int = 1,
                      n_process: int = 1, **kwargs):
        for text in texts:
            yield text, self.process_text(text, language)

    def is_stopword(self, word: str, language: str) -> bool:
        return False

    def is_punct(self, word: str, language: str) -> bool:
        return False

    def get_supported_entities(self) -> list[str]:
        return []

    def get_supported_languages(self) -> list[str]:
        return ["en"]


def _email_recognizer() -> PatternRecognizer:
    return PatternRecognizer(
        supported_entity="EMAIL_ADDRESS", name="OfflineEmailRecognizer",
        patterns=[Pattern("email", r"\b[A-Za-z0-9._%+'-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}\b", 0.9)])


class Masker:
    def __init__(self) -> None:
        registry = RecognizerRegistry(supported_languages=["en"])
        for recognizer in (CreditCardRecognizer(), _email_recognizer(), PhoneRecognizer(),
                           IbanRecognizer(), IpRecognizer()):
            registry.add_recognizer(recognizer)
        self._analyzer = AnalyzerEngine(registry=registry, nlp_engine=_NoNlp(), supported_languages=["en"])
        self._anonymizer = AnonymizerEngine()
        self._operators = {e: OperatorConfig("replace", {"new_value": f"<{e}>"}) for e in ENTITIES}

    def text(self, value: str) -> str:
        if not value or not any(c.isdigit() or c == "@" for c in value):
            return value  # nothing a recognizer could match
        value = value[:MAX_CHARS]
        found = self._analyzer.analyze(text=value, language="en", entities=list(ENTITIES),
                                       score_threshold=SCORE_THRESHOLD)
        if not found:
            return value
        return self._anonymizer.anonymize(text=value, analyzer_results=found,
                                          operators=self._operators).text

    def value(self, value: Any) -> Any:
        """Mask every string inside a JSON-like value (dicts, lists, scalars)."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.value(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(v) for v in value]
        return value


@lru_cache(maxsize=1)
def masker() -> Masker:
    return Masker()


_inside = threading.local()
_formatter = logging.Formatter()


class MaskingFilter(logging.Filter):
    """Masks log records before any handler writes them."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Building the masker, and masking itself, log through Presidio's own loggers. Those
        # records come back here; let them through rather than build the masker again.
        if getattr(_inside, "active", False):
            return True
        try:
            message = record.getMessage()
        except Exception:  # a broken format string is the logger's problem, not ours
            return True
        _inside.active = True
        try:
            masked = masker().text(message)
            # Exception messages can carry personal data too. Handlers print record.exc_text
            # when it is set, so format the traceback once here and mask it.
            if record.exc_info and not record.exc_text:
                record.exc_text = _formatter.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = masker().text(record.exc_text)
        finally:
            _inside.active = False
        if masked != message:
            record.msg, record.args = masked, None
        return True


def install_log_masking() -> None:
    """Attach the filter to every handler of the root logger (and to future records that
    propagate there). Idempotent."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO)
    for handler in root.handlers:
        if not any(isinstance(f, MaskingFilter) for f in handler.filters):
            handler.addFilter(MaskingFilter())
