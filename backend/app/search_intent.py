"""Bounded, deterministic RU/EN intent hints for local/global FTS retrieval.

No species inference, model calls, database access, or reranking here. Scores are
soft ordering hints only; callers retain candidates and control the bonus weight.
"""
import re

from .db import build_match_query, build_or_match_query


# Canonical expansion terms and deliberately limited word families. Unicode
# letters are allowed in Russian suffixes, never digits or underscores.
_SUFFIX = r"[^\W\d_]{0,16}"
_GROUPS = (
    (("профилактика", "предупреждение", "вакцинация", "prevention", "prophylaxis", "vaccination"),
     rf"профилакт{_SUFFIX}|предупре[дж]{_SUFFIX}|предотвра[тщ]{_SUFFIX}|вакцин{_SUFFIX}"
     r"|prevent(?:ion|ive|ing|ed|s|able)?|prophyla(?:xis|ctic)|vaccin(?:e|es|ation|ations|ate|ated|ating)"),
    (("диагностика", "выявление", "diagnosis", "diagnostic", "detection"),
     rf"диагно[зс]{_SUFFIX}|выяв{_SUFFIX}|распозна{_SUFFIX}"
     r"|diagnos(?:is|es|e|ed|ing|tic|tics)|detect(?:ion|ing|ed|s)?"),
    (("кормление", "рацион", "feeding", "nutrition", "diet"),
     rf"корм(?:лен{_SUFFIX}|ить|ят|им|лю|и|а|ов|ами|у|ом|ах)?|рацион{_SUFFIX}|питан{_SUFFIX}"
     r"|feed(?:ing|s)?|nutrition(?:al)?|diets?|dietary"),
    (("содержание", "размещение", "housing", "husbandry"),
     rf"содержан{_SUFFIX}|размещен{_SUFFIX}|микроклимат{_SUFFIX}"
     r"|housing|husbandry"),
    (("карантин", "изоляция", "quarantine", "isolation"),
     rf"карантин{_SUFFIX}|изоляц{_SUFFIX}|изолир{_SUFFIX}"
     r"|quarantin(?:e|es|ed|ing)|isolat(?:ion|e|es|ed|ing)"),
    (("лечение", "терапия", "treatment", "therapy"),
     rf"лечен{_SUFFIX}|леч(?:ить|ат|им|у|и)|терап{_SUFFIX}"
     r"|treat(?:ment|ments|ing|ed|s)?|therap(?:y|ies|eutic|eutics)"),
)
_PATTERNS = tuple(re.compile(rf"\b(?:{family})\b", re.UNICODE) for _, family in _GROUPS)
# Implicit prevention: measures concerning a herd or its premises. Keep both
# cues in the same sentence and within 120 characters; neither cue alone is an
# intent. This is general husbandry context, independent of pathogen/species.
_MEASURES = r"\b(?:мер(?:а|ы|е|у|ой|ам|ами|ах)|measures?)\b"
_HERD_PREMISES = (
    r"\b(?:стад(?:о|а|у|е|ом|ам|ами|ах)?"
    r"|помещени(?:е|я|ю|и|й|ем|ям|ями|ях)|herds?|premises)\b"
)
_CONTEXT_PREVENTION = re.compile(
    rf"(?:{_MEASURES}[^.!?;\n]{{0,120}}{_HERD_PREMISES}"
    rf"|{_HERD_PREMISES}[^.!?;\n]{{0,120}}{_MEASURES})", re.UNICODE
)
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_MAX_TOPIC_TOKENS = 8
_MAX_VARIANTS = 4
_MAX_INTENT_TERMS = sum(len(terms) for terms, _ in _GROUPS)


def _norm(text: str) -> str:
    return (text or "").casefold().replace("ё", "е")


def _groups(text: str) -> tuple[int, ...]:
    normalized = _norm(text)
    return tuple(
        i for i, pattern in enumerate(_PATTERNS)
        if pattern.search(normalized) or (i == 0 and _CONTEXT_PREVENTION.search(normalized))
    )


def intent_terms(message: str) -> tuple[str, ...]:
    """Canonical RU/EN synonyms for intents in the ORIGINAL user message.

    Return a flat, deduplicated tuple in fixed group order: prevention, diagnosis,
    feeding, housing, quarantine, treatment. No match returns (). Translations are
    alternatives, not requirements; callers must not AND every returned term.
    Nearby measures + herd/premises cues also imply prevention (RU/EN).
    """
    return tuple(dict.fromkeys(term for i in _groups(message) for term in _GROUPS[i][0]))


def intent_score(message: str, text: str) -> float:
    """Fraction of requested intent groups present in text, in [0, 1].

    Cross-language synonyms count once per group. No requested intent, empty text,
    and no matching group all return 0.0. Use only as a bounded soft ordering bonus,
    never as a filter or a replacement for the stage-3 model reranker.
    """
    requested = _groups(message)
    if not requested:
        return 0.0
    present = set(_groups(text))
    return sum(i in present for i in requested) / len(requested)


def query_variants(keywords: str, message: str) -> list[str]:
    """Return <=4 unique, safe FTS5 MATCH strings, ordered by intent preference.

    `keywords` supplies the topic; ONLY the original `message` chooses intents.
    Strip all recognized intent words from keywords, including model-added ones,
    and retain at most eight unique topic tokens. First try (topic AND) AND
    (intent alternatives), preserving compound topics such as Latin binomials.
    Then try (topic OR) AND (intent alternatives), followed by topic AND/OR
    fallbacks. Intent translations are always alternatives; topic translations
    need not coexist in the later OR variants. Empty/intent-only keywords
    return []; never search for an unanchored intent. Species stay with species.py.
    Values are MATCH parameter strings, not SQL; bind them as parameters.
    """
    topic = _norm(keywords)
    for pattern in _PATTERNS:
        topic = pattern.sub(" ", topic)
    tokens = tuple(dict.fromkeys(_TOKEN.findall(topic)))[:_MAX_TOPIC_TOKENS]
    if not tokens:
        return []
    topic = " ".join(tokens)
    topic_or = build_or_match_query(topic, max_tokens=_MAX_TOPIC_TOKENS)
    topic_and = build_match_query(topic)
    variants = []
    terms = intent_terms(message)
    if terms:
        intent_or = build_or_match_query(" ".join(terms), max_tokens=_MAX_INTENT_TERMS)
        variants.extend((
            f"({topic_and}) AND ({intent_or})",
            f"({topic_or}) AND ({intent_or})",
        ))
    variants.extend((topic_and, topic_or))
    return list(dict.fromkeys(variants))[:_MAX_VARIANTS]
