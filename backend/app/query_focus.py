"""Conservative, local query/evidence hints, never medical inference.

Names are lexical anchors, not diagnoses. Unknown translations, OCR errors and
continuation pages remain unknown; callers must retain them and report gaps.
Only the original question supplies anchors. No corpus IDs or model calls.
"""
from dataclasses import dataclass
import re

from .search_intent import intent_score


def normalize(text):
    return (text or "").casefold().replace("ё", "е")


_WORD = re.compile(r"[^\W\d_]+")
_STOP = frozenset("""a an and are as at be by can do does for from how i in is it
    of on or that the their this to what when which with without should could
    prevention diagnosis treatment clinical signs disease infection measures
    feeding nutrition housing quarantine compare assessment evaluate
    pig pigs swine poultry birds chicken chickens quail quails
    как какие какой что чем при для или это его нее нужно нужны после чтобы
    меры животных птиц свиней вопрос болезнь болезни инфекция инфекции
    профилактика диагностика лечение кормление содержание карантин аппетит визит
    other another different various common uncommon specific possible likely
    additional similar certain several many some any all these those both each
    such new general recent major minor typical unusual important related
    higher lower better worse larger smaller longer shorter
    water farmer farm health prognosis prognoses""".split())
# Ordinary English question/context nouns, including their regular plurals,
# cannot establish a scientific name merely by following a capitalized word.
_EN_COMMON_NOUNS = """disease infection condition measure sign issue problem
    question cause symptom factor risk disorder result response requirement
    procedure control assessment check examination test observation table figure
    section chapter recommendation practice source animal number case count
    amount level dose rate age day week month""".split()
_STOP |= frozenset(word + ending for word in _EN_COMMON_NOUNS for ending in ("", "s"))
# Inflected generic nouns after "подозрение на" are context, not named
# illnesses. Keep this explicit: a broad suffix exclusion would hide real names.
_STOP |= frozenset("""инфекцию инфекцией инфекциям инфекциями инфекциях инфекций
    заболеванием заболевания заболеванию заболеваниями заболеваниях
    болезнью болезням болезнями болезнях болезней
    дефицит паразит""".split())
_STOP |= frozenset(stem + ending
                   for stem in ("дефицит", "паразит", "аппетит", "визит")
                   for ending in ("", "а", "у", "ом", "е", "ы", "ов", "ам", "ами", "ах"))
# Surface verb forms, not a ban on the productive clinical suffix -ит. Prefix
# families cover ordinary motion/transfer verbs without excluding all -ит names.
_RU_VERBS = frozenset(
    prefix + root
    for root, prefixes in (
        ("ходит", "_ в вы вз вос вс за ис на об от пере под по при про проис рас с со у"),
        ("водит", "_ в вы до за на об от пере под по при про раз с у"),
        ("носит", "_ в вы до за из на об от пере под по при про раз с у"),
    )
    for prefix in (p.replace("_", "") for p in prefixes.split())
) | frozenset("""содержит держит поддержит удержит состоит стоит зависит висит
    выглядит глядит смотрит помнит кормит лечит болит служит следит звучит светит
    сидит спит говорит видит позволит снизит повысит увеличит уменьшит улучшит
    ухудшит обеспечит защитит изменит включит исключит прекратит получит проверит
    определит сравнит оценит измерит применит устранит поместит сократит сохранит
    предотвратит разрешит запретит поит горит грозит""".split())
_BINOMIAL = re.compile(
    r"\b([A-Z][a-z]{2,}(?:a|us|um|is|es|on|er|x)|[A-Z]\.)\s+"
    r"([a-z][a-z-]*(?:a|us|um|is|e|i|ae|es|ans|ens|er|or|ax|ox|s))\b"
)
_NAMED_RU = re.compile(
    r"\b(([а-я]{2,}?)(оз|ез|ит))(?:а|у|ом|е|ы|ов|ами|ах)?\b"
)
_NAMED_EN = re.compile(r"\b([a-z]{2,}?)(osis|oses|itis)\b", re.I)
_NAMING = re.compile(
    r"\b(?:подозревают|подозрени[ея]\s+на|болезн[ьи]|заболевани[ея])\s+([а-я]{5,})\b",
    re.I,
)
_QUOTED = re.compile(r'[«“"]([^»”"\n]{3,80})[»”"]')
_REFERENCES = re.compile(
    r"(?ims)^[ \t]*#{1,6}[ \t]*(?:литература|список литературы|references|bibliography)\b"
    r"[^\n]*(?:\n|$).*?(?=^[ \t]*#{1,6}[ \t]+|\Z)"
)

# Lexical cognates only. This does NOT translate diseases to pathogens or infer
# species/host relationships. Non-cognate translations need source evidence.
_TRANSLIT = str.maketrans(dict(zip(
    "абвгдезийклмнопрстуфыэ", "abvgdezijklmnoprstufye"
)) | {"ж": "zh", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh",
      "щ": "shch", "ю": "yu", "я": "ya", "ь": "", "ъ": ""})


def _cognate(stem):
    # A shared orthographic key makes matching symmetric; no reverse
    # transliteration, pathogen lookup, or translation/alias table is involved.
    return stem.translate(_TRANSLIT).replace("ph", "f").replace("th", "t").replace("k", "c")


def _disease_names(text):
    """Yield lexical roots with their suffix family, retaining the source name."""
    for match in _NAMED_RU.finditer(text):
        name, root, suffix = match[1], match[2], match[3]
        if name not in _STOP and name not in _RU_VERBS and not intent_score("diagnosis", name):
            yield name, root, "itis" if suffix == "ит" else "osis", "ru"
    for match in _NAMED_EN.finditer(text):
        name, root, suffix = match[0], match[1], match[2]
        if name not in _STOP and not intent_score("diagnosis", name):
            yield name, root, "itis" if suffix == "itis" else "osis", "en"


_BIRDS = {
    "quail": r"перепел[а-я]*|quails?",
    "chicken": r"кур(?:а|ы|е|у|ой|ам|ами|ах|иц[а-я]*|ин[а-я]*|ят[а-я]*)?|цыпл[а-я]*|петух[а-я]*|бройлер[а-я]*|chickens?|chicks?|hens?|roosters?|broilers?",
    "turkey": r"индейк[а-я]*|индюш[а-я]*|индюк[а-я]*|turkeys?",
    "duck": r"утк(?:а|и|е|у|ой|ам|ами|ах)|уток|утят[а-я]*|утин[а-я]*|ducks?|ducklings?",
    "goose": r"гус(?:ь|я|ей|и|ям|ями|ях|ин[а-я]*|ят[а-я]*)|geese|goose|goslings?",
    "pigeon": r"голуб[а-я]*|pigeons?|doves?",
}
_BIRDS = {name: re.compile(rf"\b(?:{pattern})\b") for name, pattern in _BIRDS.items()}
_INTENTS = ("prevention", "diagnosis", "feeding", "housing", "quarantine", "treatment")
# Non-medical dimensions and comparison/examination language. Intent synonyms
# stay in search_intent; these add independent parts of compound questions.
_ASPECTS = {
    "duration": r"продолжительн[а-я]*|длительн[а-я]*|срок[а-я]*|duration|timing|hours?|длин[а-я]*\s+(?:светов[а-я]*\s+)?дня|day\s+length",
    "intensity": r"интенсивност[а-я]*|яркост[а-я]*|люкс[а-я]*|intensit(?:y|ies)|brightness|lux",
    "lighting": r"освещ[а-я]*|свет(?:а|овой|ового|овым|овой|овые|овых)?|lighting|light|photoperiod[а-яa-z]*",
    "comparison": r"различ[а-я]*|дифференц[а-я]*|отлич[а-я]*|compar[а-яa-z]*|differentiat[а-яa-z]*|distinguish[а-яa-z]*|versus",
    "examination": r"обслед[а-я]*|исслед[а-я]*|exam(?:ine|ination|inations|ining)|tests?|testing|sampling",
    "contacts": r"контактн[а-я]*|contacts?|in[ -]contact",
}
_ASPECTS = {name: re.compile(rf"\b(?:{pattern})\b") for name, pattern in _ASPECTS.items()}


def bird_species(text):
    text = normalize(text)
    return frozenset(name for name, pattern in _BIRDS.items() if pattern.search(text))


def _aspects(text):
    return frozenset(
        [name for name in _INTENTS if intent_score(name, text)]
        + [name for name, pattern in _ASPECTS.items() if pattern.search(normalize(text))]
    )


def body_evidence(text):
    """References may name a topic without discussing it in the page body."""
    return _REFERENCES.sub("\n", text or "")


@dataclass(frozen=True)
class Topic:
    name: str
    pattern: re.Pattern
    cognate: tuple[str, str] | None = None

    def supported(self, text):
        text = normalize(text)
        return bool(self.pattern.search(text)) or (
            self.cognate is not None and any(
                (_cognate(root), family) == self.cognate
                for _, root, family, _ in _disease_names(text)
            )
        )


@dataclass(frozen=True)
class QueryFocus:
    topics: tuple[Topic, ...]
    birds: frozenset[str]
    aspects: frozenset[str]
    lexemes: frozenset[str]

    def features(self, text):
        text = body_evidence(text)
        features = {("topic", t.name) for t in self.topics if t.supported(text)}
        features.update(("bird", b) for b in self.birds & bird_species(text))
        features.update(("aspect", a) for a in self.aspects & _aspects(text))
        return frozenset(features)

    def priority(self, text):
        """Soft tiers only: complete, partial, unknown topic; same/unknown/other bird."""
        features = self.features(text)
        count = sum(kind == "topic" for kind, _ in features)
        topic_tier = 0 if count == len(self.topics) else (1 if count else 2)
        birds = bird_species(body_evidence(text))
        bird_tier = (0 if birds & self.birds else (2 if birds else 1)) if self.birds else 0
        return topic_tier, bird_tier

    def window_score(self, text):
        weights = {"topic": 5, "bird": 3, "aspect": 2}
        features = self.features(text)
        words = {w[:6] for w in _WORD.findall(normalize(text)) if len(w) >= 5}
        return (sum(weights[kind] for kind, _ in features)
                + len(words & self.lexemes) / max(1, len(self.lexemes)))

    def warnings(self, texts):
        """Top-result coverage notices, not claims about corpus-wide availability."""
        features = set().union(*(self.features(t) for t in texts))
        warnings = []
        topics = sum(kind == "topic" for kind, _ in features)
        if self.topics and topics < len(self.topics):
            warnings.append("query_focus_unsupported" if not topics else "query_focus_partial")
        birds = {value for kind, value in features if kind == "bird"}
        if self.birds - birds:
            warnings.append("query_species_unsupported" if not birds else "query_species_partial")
        if self.aspects - {value for kind, value in features if kind == "aspect"}:
            warnings.append("query_intent_partial")
        return warnings


def extract(question):
    """Extract explicit names, never turn generic question words into requirements.

    Latin binomials use conventional capitalization (also abbreviated genera).
    RU/EN disease-name morphology and quoted names are lexical soft hints; no
    requirement to include a Latin name is invented for a Russian question.
    """
    topics = {}
    for match in _BINOMIAL.finditer(question or ""):
        genus, species = match.groups()
        if normalize(genus) in _STOP or species in _STOP or _aspects(genus) or bird_species(genus):
            continue
        # A full genus may be abbreviated in the source; an abbreviated query
        # only supports the same initial, never an unrelated genus by species alone.
        initial = re.escape(genus[0].lower())
        g = rf"{initial}[a-z]+|{initial}\." if genus.endswith(".") else rf"{re.escape(genus.lower())}|{initial}\."
        name = normalize(match.group())
        topics[name] = Topic(name, re.compile(rf"\b(?:{g})\s+{re.escape(species)}\b"))
    normalized = normalize(question)
    for name, root, family, language in _disease_names(normalized):
        # Match an actual suffixed disease word across languages, never a bare
        # cognate genus (e.g. -osis does not establish a pathogen or an -itis).
        pattern = (rf"\b{re.escape(name)}[а-я]*\b" if language == "ru" else
                   rf"\b{re.escape(root)}(?:{'itis' if family == 'itis' else 'osis|oses'})\b")
        topics[name] = Topic(name, re.compile(pattern), (_cognate(root), family))
    for match in _NAMING.finditer(normalized):
        name = match[1]
        if name not in _STOP and not any(t.supported(name) for t in topics.values()):
            topics[name] = Topic(name, re.compile(rf"\b{re.escape(name)}\b"))
    for match in _QUOTED.finditer(normalized):
        name = match[1].strip()
        if name and not all(w in _STOP for w in _WORD.findall(name)):
            topics[name] = Topic(name, re.compile(rf"(?<!\w){re.escape(name)}(?!\w)"))
    lexemes = frozenset(w[:6] for w in _WORD.findall(normalized) if len(w) >= 5 and w not in _STOP)
    return QueryFocus(tuple(topics.values()), bird_species(question), _aspects(question), lexemes)
