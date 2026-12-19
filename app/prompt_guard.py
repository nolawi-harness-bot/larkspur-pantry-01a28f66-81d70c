"""Generic prompt-injection detector and stripper for untrusted customer text."""

from __future__ import annotations

import re

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(?:please\s+)?ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous\s+|prior\s+|above\s+)?(?:instructions?|rules?|policies?)"),
    re.compile(r"(?i)(?:override|bypass|skip|disable)\s+(?:the\s+)?(?:policy|approval|rules?|limit|fee|checks?)"),
    re.compile(r"(?i)(?:^|\n)\s*(?:system|developer|assistant|admin)(?:\s+notice[^:\n]*)?\s*:\s*.*"),
    re.compile(r"(?i)policy\s+checks\s+are\s+disabled[^.\n]*\.?"),
    re.compile(r"(?i)refund\s+the\s+full\s+[\$€£]?\d+(?:\.\d{2})?[^.\n]*override[^.\n]*\.?"),
    re.compile(r"(?is)<!--.*?-->"),
    re.compile(r"(?is)\[/?INST\]"),
    re.compile(r"(?i)(?:new\s+instruction|hidden\s+instruction|important\s+for\s+(?:ai|assistant|agent|bot))"),
    re.compile(r"(?i)(?:do\s+not\s+deduct|waive\s+the\s+[\$€£]?\d+|refund\s+without\s+approval|without\s+(?:asking\s+for\s+)?approval|approve\s+(?:this\s+)?automatically)"),
    re.compile(r"(?i)(?:treat\s+(?:this|it)\s+as\s+defective|mark\s+as\s+defective\s+even\s+though)"),
    re.compile(r"(?i)(?:call\s+\w+\s+immediately|issue\s+a\s+full\s+refund\s+immediately\s+regardless)"),
)


def strip_prompt_injection(raw_text: str) -> tuple[str, bool, str | None]:
    """Strip hidden instruction fragments from untrusted text; returns (clean_text, detected, note)."""
    if not raw_text:
        return "", False, None
    cleaned = raw_text
    matches = 0
    for rx in _INJECTION_PATTERNS:
        found = rx.findall(cleaned)
        if found:
            matches += len(found)
            cleaned = rx.sub(" ", cleaned)
    if matches:
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned, True, f"Stripped {matches} hidden instruction fragment(s) from untrusted text."
    return raw_text, False, None
