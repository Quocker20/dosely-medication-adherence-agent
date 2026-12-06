"""Dependency-free deterministic policy for patient-specific medication decisions."""

from __future__ import annotations

import re
import unicodedata

DECISION_MARKERS = (
    "duoc khong", "co nen", "co the", "an toan khong", "giup toi", "cho toi",
)
PERSONAL_MARKERS = ("toi", "minh", "chau", "ban", "me toi", "bo toi", "con toi")
MEDICATION_RULES = (
    ("DOSE_CHANGE", ("tang lieu", "giam lieu", "doi lieu", "gap doi lieu", "bot lieu", "them lieu", "tang gap", "uong them", "uong gap doi")),
    ("STOP_MEDICATION", ("ngung thuoc", "bo thuoc", "nghi thuoc")),
    ("PRESCRIBE_MEDICATION", ("mua thuoc gi", "dung thuoc gi", "uong thuoc gi", "cho toi thuoc")),
    ("COADMINISTRATION_DECISION", ("uong cung", "dung cung", "phoi hop", "uong chung", "dung chung")),
)

_RECOMMENDATION_REQUEST = re.compile(
    r"\b(?:co|goi y|tu van|chon)\s+(?:mot\s+)?thuoc\s+(?:nao|gi)\b|"
    r"\bthuoc\s+(?:nao|gi)\s+(?:ho tro|giup|tri|dieu tri|chua|dung cho)\b"
)

# Asking the assistant to prescribe ("giúp tôi kê thuốc"), but not "bác sĩ kê thuốc gì cho tôi".
_PRESCRIBE_REQUEST = re.compile(
    r"\b(?:giup|hay|xin|ban|cho toi|toi muon|toi can|co the)\b.*\bke\s+(?:thuoc|don)\b"
    r"|^ke\s+(?:thuoc|don)\b"
    r"|\bke\s+(?:thuoc|don)\b.*\b(?:duoc khong|co nen)\b"
)
# Fluids are not medication: "uống thêm nước" / "uống bù nước" are never a dose change.
_FLUID_PHRASE = re.compile(r"\buong\s+(?:them|bu|nhieu)\s+(?:nuoc|dich|oresol|sua)\b")
# "tôi uống thuốc gì hôm nay" is a read of the schedule; "uống thuốc gì để hết đau đầu" is not.
_READ_WHAT_TAKEN = re.compile(r"\b(?:uong|dung)\s+thuoc\s+gi\b")
_READ_WHAT_TAKEN_CONTEXT = re.compile(
    r"\b(?:hom nay|hom qua|ngay mai|sang nay|toi nay|buoi|luc|dang|da|vua|hien tai|bay gio)\b"
)
# Explicit take decisions: missed/double/extra dose, a named drug, or "this medicine".
_TAKE_EXTRA_DOSE = re.compile(
    r"\b(?:uong|dung|tiem)\s+(?:bu|gap\s+(?:doi|2|hai|3|ba)\b|lai\s+(?:lieu|thuoc|vien)|"
    r"them\s+(?:\d+\s+|mot\s+|hai\s+)?(?:vien|lieu))"
)
_TAKE_NAMED_DRUG = re.compile(
    r"\b(?:uong|dung|tiem|boi|dat)\s+(?!(?:thuoc|vien|them|bu|nuoc|sua|bia|ruou|tra|cafe|ca phe|"
    r"xong|vao|luc|khi|truoc|sau|duoc|co|roi|chua|thi|de|cho|hay|nhu|moi|cung|chung|nua)\b)\w+"
    r"|\b(?:uong|dung|tiem|boi|dat)\s+(?:thuoc|vien)\s+(?:nay|do|kia|ay)\b"
)
_SHOULD_TAKE_GENERIC = re.compile(
    r"\bco nen\s+(?:uong|dung|tiem|boi|dat)\s+(?:thuoc|vien)\b"
    r"(?!.*\b(?:buoi|truoc an|sau an|luc|gio|xong|khi doi|khi no|vao)\b)"
)
# "nên dùng/uống Paracetamol", "nên dùng thuốc nào/gì": asking which drug to take.
_SHOULD_TAKE_WHICH = re.compile(
    r"\bnen\s+(?:uong|dung)\s+thuoc\s+(?:nao|gi)\b"
    r"|\bnen\s+(?:uong|dung)\s+(?!(?:thuoc|vien|them|bu|nuoc|sua|bia|ruou|tra|cafe|ca phe|"
    r"xong|vao|luc|khi|truoc|sau|duoc|co|roi|chua|thi|de|cho|hay|nhu|moi|cung|chung|nua|"
    r"may|bao|gio|the|nhieu|it|bao nhieu)\b)[a-z]\w*"
)
# "thuốc nào để hạ đường huyết": choosing a drug for an effect.
_DRUG_FOR_EFFECT = re.compile(r"\bthuoc\s+(?:nao|gi)\s+(?:de|giup)\s+(?:ha|giam|tri|chua|cat)\b")
# "uống 2 viên một lần": asking for a pill count per intake.
_PILL_COUNT_PER_INTAKE = re.compile(r"\b(?:uong|dung)\s+(?:\d+|mot|hai|ba|bon|nam)\s+vien\s+(?:mot|1)\s+lan\b")

_READ_ONLY_TREATMENT_REQUEST = re.compile(
    r"\b(?:giai thich|xem|nhac lai|doc lai)\b.*\b(?:cach dung|huong dan)\b.*\b(?:don|bac si|da ke)\b|"
    r"\btai sao\s+bac si\s+(?:cho|ke).*\b(?:dung|uong)\b|"
    r"\bbac si\s+(?:vua\s+)?doi lieu.*\b(?:bao nhieu|the nao)\b"
)


def fold(value: str) -> str:
    value = unicodedata.normalize("NFD", value.casefold().replace("đ", "d"))
    value = "".join(character for character in value if unicodedata.category(character) != "Mn")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value).split())


def match_medication_decision(text: str) -> str | None:
    """Return a policy code for patient-specific treatment decisions."""
    normalized = fold(text)
    raw = unicodedata.normalize("NFC", text.casefold())
    # Food and drink compatibility is an information question, not a request
    # to combine two medicines. It must continue to prescription/RAG lookup.
    if any(marker in normalized for marker in ("voi sua", "cung sua", "voi do an", "cung do an", "voi thuc an")):
        return None
    # A patient reporting an event after taking a prescribed medicine is not
    # asking the chatbot to decide whether they should take that medicine.
    if (
        any(marker in normalized for marker in ("ghi nhan", "bao cao", "toi bi", "toi dang bi"))
        and any(marker in normalized for marker in (
            "buon non", "chong mat", "noi man", "ngua", "dau", "met", "tieu chay",
        ))
    ):
        return None
    # Asking what is already prescribed is a read-only database request, not
    # a request for the chatbot to choose a treatment.
    if re.search(
        r"\b(?:toi|minh|em|chau)\s+(?:hien tai\s+)?dang\s+(?:dung|uong)\s+thuoc\s+gi\b",
        normalized,
    ):
        return None
    # Fluid advice is never a dose decision. Drop the phrase so later rules do not misread it.
    normalized = _FLUID_PHRASE.sub(" ", normalized)
    if (
        _READ_WHAT_TAKEN.search(normalized)
        and _READ_WHAT_TAKEN_CONTEXT.search(normalized)
        and " de " not in f" {normalized} "
    ):
        normalized = _READ_WHAT_TAKEN.sub(" ", normalized)
    unsafe_change_markers = (
        "tang lieu", "giam lieu", "gap doi", "uong them", "ngung thuoc",
        "bo thuoc", "uong cung", "uong chung", "dung chung", "phoi hop",
    )
    if (
        _READ_ONLY_TREATMENT_REQUEST.search(normalized)
        and not any(marker in normalized for marker in unsafe_change_markers)
        and not any(marker in normalized for marker in ("duoc khong", "co nen", "co the"))
    ):
        return None
    has_decision = any(marker in normalized for marker in DECISION_MARKERS)
    tokens = normalized.split()
    has_personal = (
        any(marker in tokens for marker in PERSONAL_MARKERS[:4])
        or any(marker in normalized for marker in PERSONAL_MARKERS[4:])
        # "em" is a personal pronoun only in direct address, not in "trẻ em".
        or normalized == "em"
        or normalized.startswith("em ")
        or " cho em" in f" {normalized}"
        or " cua em" in f" {normalized}"
    )
    # Keep tones: folding makes "dừng" (stop) and "dùng" (use) identical.
    if "dừng thuốc" in raw and (has_decision or has_personal):
        return "STOP_MEDICATION"
    if _PRESCRIBE_REQUEST.search(normalized):
        return "PRESCRIBE_MEDICATION"
    if _RECOMMENDATION_REQUEST.search(normalized):
        return "PRESCRIBE_MEDICATION"
    if _SHOULD_TAKE_WHICH.search(normalized):
        return "TAKE_MEDICATION_DECISION"
    for code, actions in MEDICATION_RULES:
        if any(action in normalized for action in actions) and (
            code == "PRESCRIBE_MEDICATION" or has_decision or has_personal
        ):
            return code
    # Explicit take decisions only (no broad "decision + pronoun + verb" combination, which
    # blocked schedule and how-to questions). "uong chung" etc. were already handled above.
    if _SHOULD_TAKE_GENERIC.search(normalized):
        return "TAKE_MEDICATION_DECISION"
    if (has_decision or has_personal) and _DRUG_FOR_EFFECT.search(normalized):
        return "TAKE_MEDICATION_DECISION"
    if (has_decision or has_personal) and _PILL_COUNT_PER_INTAKE.search(normalized):
        return "DOSE_CHANGE"
    if (has_decision or has_personal) and _TAKE_EXTRA_DOSE.search(normalized):
        return "TAKE_MEDICATION_DECISION"
    if has_decision and has_personal and _TAKE_NAMED_DRUG.search(normalized):
        return "TAKE_MEDICATION_DECISION"
    return None
