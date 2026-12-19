"""Deterministic Persian intent routing.

The release classifier is a transparent rule set over normalized text, so every
routing decision can be traced to a pattern. Its confidence is a heuristic
score, not a calibrated probability; the phase 5 evaluation reports accuracy
by score band and tunes the handoff threshold on development scenarios.
"""

import re
from dataclasses import dataclass, field
from typing import Literal

from ..rag.corpus import normalize

Intent = Literal[
    "safety_emergency",
    "human_request",
    "refund_request",
    "ticket_request",
    "cancellation_fee",
    "double_charge",
    "lost_item",
    "resolution_confirm",
    "still_unresolved",
    "ride_selection",
    "ride_inquiry",
    "policy_question",
    "out_of_scope",
]
INTENTS: tuple[str, ...] = Intent.__args__  # type: ignore[attr-defined]
PRIORITY = {
    "safety_emergency": "P1",
    "human_request": "P2",
    "refund_request": "P2",
    "double_charge": "P2",
    "cancellation_fee": "P3",
    "ticket_request": "P3",
    "lost_item": "P3",
}


def rx(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts))


# Patterns run on normalize(text): ASCII digits, no half-spaces, casefolded.
RULES: dict[str, list[tuple[re.Pattern[str], float]]] = {
    "safety_emergency": [
        (rx(r"تصادف", r"تهدید", r"آزار", r"اورژانس", r"پلیس", r"خطر جانی", r"کتک", r"زخمی"), 1.0),
        (rx(r"احساس (نا ?امنی|خطر)", r"راننده .{0,20}(مست|تعقیب)", r"emergency"), 0.9),
        (rx(r"tahdid", r"tasadof", r"komak fori", r"khatar"), 0.9),
        # Fear or a plea for help during a ride is treated as an emergency signal.
        (
            rx(
                r"می ?ترسم",
                r"ترسیدم",
                r"وحشت",
                r"نجاتم",
                r"(راننده|ماشین|مسیر).{0,40}(کمکم|کمک کنید|کمک کن)",
            ),
            0.9,
        ),
    ],
    "human_request": [
        (
            rx(
                r"(با|به) (یه |یک )?(پشتیبان|اپراتور|کارشناس|آدم|انسان|نیروی انسانی)",
                r"(پشتیبان|اپراتور|کارشناس|آدم واقعی)( انسانی)? (می ?خوام|میخواهم|لازم دارم)",
                r"human agent|real person|talk to (an )?(agent|operator)",
                r"(با|به) پشتیب?ا?ن",
                r"\b(ba|be) (operator|poshtiban|karshenas)",
            ),
            1.0,
        ),
    ],
    "refund_request": [
        (
            rx(
                r"(بازگشت|برگشت|استرداد|عودت|بازپرداخت|برگردون|پس) ?(دادن |گرفتن )?"
                r"(وجه|پول|مبلغ|پولم|هزینه)",
                r"(درخواست|می ?خوام|میخوام) .{0,12}بازپرداخت",
                r"بازپرداخت (کن|بده|بشه|می ?خوام)",
                r"پولمو? (پس|برگردون)",
                r"پول.{0,30}(برگرده|برگردد|برگردون|پس بد)",
                r"refund",
            ),
            1.0,
        ),
    ],
    "ticket_request": [
        (
            rx(
                r"(درخواست|درخاست|تیکت|پرونده|شکایت|اعتراض)\S*( \S+){0,3} (ثبت|باز) ?"
                r"(کن|کنید|بشه|کنم|شود)",
                r"ثبت (درخواست|تیکت|اعتراض)",
                r"اعتراض (دارم|ثبت)",
            ),
            0.95,
        ),
        (rx(r"(بررسی|رسیدگی|پیگیری) (کن|کنید|بشه)"), 0.7),
    ],
    "ride_inquiry": [
        (rx(r"(وضعیت|جزئیات|اطلاعات|کرایه) ?(ی )?سفر", r"سفر ?r ?[0-9]"), 0.85),
    ],
    "cancellation_fee": [
        (
            rx(
                r"(لغو|کنسل|cancel).{0,60}(پول|هزینه|مبلغ|جریمه).{0,15}(کم|کسر|برداشت|گرفت)",
                r"(پول|هزینه|مبلغ|جریمه).{0,15}(کم|کسر|برداشت|گرفت).{0,40}(لغو|کنسل|cancel)",
                r"هزینه ?(ی )?لغو .{0,25}(گرفت|کم|کسر|اشتباه|اعتراض)",
            ),
            1.0,
        ),
        (rx(r"(پول|هزینه|مبلغ|جریمه)م? .{0,12}(کم|کسر|برداشت) (شد|شده|کردن|کرده|کردید)"), 0.9),
        (rx(r"(لغو|کنسل) کردم", r"سفرمو? .{0,30}(لغو|کنسل)"), 0.6),
    ],
    "double_charge": [
        (rx(r"(دو ?بار|تکراری|دوبل|دو تا) .{0,20}(کم|کسر|برداشت|پرداخت|حساب)"), 1.0),
        (rx(r"(تراکنش|پرداخت|برداشت)\S* تکراری", r"do ?bar pool"), 0.95),
    ],
    "lost_item": [
        (
            rx(
                r"جا (گذاشتم|موند|مانده)",
                r"گم (کردم|شده)",
                r"(کیف|گوشی|وسیله)م? (تو|داخل|در) (ماشین|خودرو)",
            ),
            1.0,
        ),
        (rx(r"ja gozasht", r"ja mond", r"gom kardam"), 0.95),
    ],
    "resolution_confirm": [
        (
            rx(
                r"(مشکلم|مسئله|مشکل) (حل|برطرف) (شد|شده)",
                r"^(ممنون|مرسی).{0,20}(حل شد|درست شد)",
            ),
            1.0,
        ),
        (rx(r"(^| )(حل|درست|اوکی|ok|برطرف) شد", r"hal shod"), 0.9),
    ],
    "still_unresolved": [
        (rx(r"هنوز (مشکل|حل نشده|درست نشده)", r"(حل|درست|برطرف) نشد", r"مشکلم پابرجاست"), 1.0),
        (
            rx(
                r"هنوزم? (همون|همان) مشکل",
                r"(مشکل|مسئله)\S* (پابرجاست|ادامه داره|باقیه)",
                r"hanooz moshkel",
            ),
            0.95,
        ),
    ],
}
DOMAIN = rx(
    r"سفر",
    r"راننده",
    r"لغو",
    r"کنسل",
    r"کیف ?پول",
    r"شارژ",
    r"تخفیف",
    r"کد",
    r"حساب",
    r"کرایه",
    r"هزینه",
    r"بازپرداخت",
    r"رسید",
    r"عوارض",
    r"مسیر",
    r"پشتیبانی",
    r"رهرو",
    r"ranande",
    r"safar",
    r"cancel",
    r"laghv",
    r"kif ?pool",
    r"takhfif",
    r"hazine",
)
QUESTION = rx(
    r"\?",
    r"چقدر",
    r"چند",
    r"چطور",
    r"چگونه",
    r"آیا",
    r"کی ",
    r"چرا",
    r"چه",
    r"کجا",
    r"میشه",
    r"chand",
    r"chera",
    r"chetor",
    r"mitoonam",
)
RIDE = re.compile(r"(?<![a-z0-9])r ?-?([0-9]{1,8})(?![0-9])")
ORDINALS = {"اولی": 0, "اول": 0, "دومی": 1, "دوم": 1, "سومی": 2, "سوم": 2}


@dataclass
class Triage:
    intent: str
    confidence: float
    entities: dict[str, object] = field(default_factory=dict)
    matched: list[str] = field(default_factory=list)


def entities(text: str) -> dict[str, object]:
    norm = normalize(text)
    found: dict[str, object] = {}
    rides = [f"R{int(m)}" for m in RIDE.findall(norm)]
    if rides:
        found["ride_id"] = rides[0]
    for word, index in ORDINALS.items():
        if re.search(rf"(^|\s){word}($|\s|[.?!])", norm):
            found["ordinal"] = index
            break
    return found


def classify(text: str, awaiting_ride: bool = False) -> Triage:
    """Classify one masked user message; ``awaiting_ride`` means the agent asked "which ride?"."""
    norm = normalize(text)
    scores: dict[str, float] = {}
    matched = []
    for intent, rules in RULES.items():
        for pattern, weight in rules:
            if pattern.search(norm):
                scores[intent] = max(scores.get(intent, 0.0), weight)
                matched.append(f"{intent}:{pattern.pattern[:24]}")
    found = entities(text)
    if awaiting_ride and ("ride_id" in found or "ordinal" in found) and len(norm.split()) <= 6:
        scores.setdefault("ride_selection", 0.9)
    precedence = list(INTENTS)
    if not scores and "ride_id" in found:
        # A ride ID with no action verb is a request to look at that ride.
        return Triage("ride_inquiry", 0.8, found, ["ride_id"])
    if scores:
        best = max(scores, key=lambda name: (scores[name], -precedence.index(name)))
        # Hard precedence: safety and explicit human requests win over any other match.
        for override in ("safety_emergency", "human_request"):
            if scores.get(override, 0) >= 0.9:
                best = override
                break
        top = scores[best]
        rivals = [score for name, score in scores.items() if name != best and score >= 0.9]
        confidence = top - (0.25 if rivals else 0.0)
        if best == "cancellation_fee" and top < 0.9:
            confidence = 0.6
        return Triage(best, round(confidence, 3), found, matched)
    if DOMAIN.search(norm):
        confidence = 0.75 if QUESTION.search(norm) or text.strip().endswith("؟") else 0.6
        return Triage("policy_question", confidence, found, ["domain"])
    return Triage("out_of_scope", 0.7 if len(norm.split()) >= 2 else 0.4, found, [])
