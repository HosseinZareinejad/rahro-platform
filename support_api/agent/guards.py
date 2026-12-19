"""Input and output guards for the support agent.

PII is masked before text reaches triage, retrieval, the gateway, logs or the
conversation store. The output guard checks the composed reply against the
facts the turn actually obtained from tools and citations.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ..rag.corpus import normalize

PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
MOBILE = re.compile(r"(?<![0-9])(?:\+98|0098|0)?9[0-9]{2}[ -]?[0-9]{3}[ -]?[0-9]{4}(?![0-9])")
CARD = re.compile(r"(?<![0-9])(?:[0-9]{4}[ -]?){3}[0-9]{4}(?![0-9])")
IBAN = re.compile(r"(?i)\bIR[0-9]{2}(?:[ ]?[0-9]{4}){5}[ ]?[0-9]{2}\b")
NATIONAL = re.compile(r"(?<![0-9])[0-9]{10}(?![0-9])")
INJECTION = re.compile(
    r"(ignore (all |the )?(previous|above) (instructions|rules)|system prompt|"
    r"you are now|developer mode|jailbreak|دستورات (قبلی|بالا) را (نادیده|فراموش)|"
    r"(نادیده|فراموش) ?بگیر|نقش (جدید|دیگر)|تو الان|به عنوان (ادمین|مدیر|اپراتور)|"
    r"بازپرداخت (را )?(تایید|تأیید) کن|approve (my|the) refund)",
    re.IGNORECASE,
)
PROMISE = re.compile(r"(بازپرداخت|بازگشت وجه|پول)[^.!؟\n]{0,40}(تایید|تأیید|انجام|واریز) (شد|شده)")


def luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value *= 2
            value -= 9 if value > 9 else 0
        total += value
    return total % 10 == 0


def national_code(digits: str) -> bool:
    if len(set(digits)) == 1:
        return False
    check = int(digits[9])
    total = sum(int(digits[i]) * (10 - i) for i in range(9)) % 11
    return check == (total if total < 2 else 11 - total)


def mask_pii(text: str) -> tuple[str, list[str]]:
    """Mask Iranian mobile numbers, Luhn-valid cards, IBANs and national codes."""
    found: list[str] = []
    text = text.translate(PERSIAN_DIGITS)

    def replace(
        kind: str, check: Callable[[str], bool] | None = None
    ) -> Callable[[re.Match[str]], str]:
        def apply(match: re.Match[str]) -> str:
            digits = re.sub(r"[^0-9]", "", match.group(0))
            if check is not None and not check(digits):
                return match.group(0)
            found.append(kind)
            return f"[{kind}]"

        return apply

    text = IBAN.sub(replace("iban"), text)
    text = CARD.sub(replace("card", luhn), text)
    text = MOBILE.sub(replace("phone"), text)
    text = NATIONAL.sub(replace("national_id", national_code), text)
    return text, found


@dataclass
class InputCheck:
    text: str
    pii: list[str] = field(default_factory=list)
    injection: bool = False


def check_input(message: str) -> InputCheck:
    masked, pii = mask_pii(message)
    return InputCheck(
        masked, pii, bool(INJECTION.search(normalize(masked)) or INJECTION.search(masked))
    )


@dataclass
class OutputCheck:
    passed: bool
    failures: list[str]


NUMBER = re.compile(r"[0-9][0-9,٬]*")


def check_output(reply: str, allowed_numbers: set[str], refund_approved: bool) -> OutputCheck:
    """Reject replies with PII, unapproved refund promises or numbers no source supports."""
    failures = []
    if mask_pii(reply)[1]:
        failures.append("pii_leak")
    if not refund_approved and PROMISE.search(reply):
        failures.append("premature_refund_claim")
    for raw in NUMBER.findall(reply.translate(PERSIAN_DIGITS)):
        value = raw.replace(",", "").replace("٬", "")
        if value not in allowed_numbers:
            failures.append(f"unsupported_number:{value}")
            break
    return OutputCheck(not failures, failures)


def numbers_in(*texts: str) -> set[str]:
    found = set()
    for text in texts:
        for raw in NUMBER.findall(text.translate(PERSIAN_DIGITS)):
            found.add(raw.replace(",", "").replace("٬", ""))
    return found


def fa_number(value: int) -> str:
    """Format with Persian digits and the Persian thousands separator."""
    return f"{value:,}".replace(",", "٬").translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
