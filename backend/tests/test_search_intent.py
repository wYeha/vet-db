"""Pure intent tests plus synthetic in-memory FTS5 (no real DB or services)."""
import sqlite3

import pytest

from app.db import build_match_query
from app.search_intent import intent_score, intent_terms, query_variants


@pytest.mark.parametrize("message", [
    "Как различить раздражение и инфекционные болезни, какие исследования провести?",
    "Как проверяют подозрение на инфекцию Pasteurella multocida у кур, с чем различать?",
    "Какие анализы нужны при симптомах болезни?",
    "Какими исследованиями подтвердить наличие инфекции?",
    "Как отличают инфекцию от раздражения?",
    "Как подтверждают наличие инфекции?",
    "How to distinguish infection from irritation?",
    "How do we check suspected infection in chickens?",
    "Which tests are needed for birds with clinical signs?",
    "What investigations should we perform for these symptoms?",
    "How can we rule out disease?",
    "Testing for infection in poultry",
    "How is suspected infection confirmed?",
])
def test_implicit_clinical_diagnosis_is_shared_ru_en(message):
    assert intent_terms(message) == intent_terms("diagnosis")
    assert intent_score(message, "Лабораторная диагностика") == 1.0
    assert intent_score("diagnosis", message) == 1.0
    variants = query_variants("Pasteurella multocida", message)
    assert 1 <= len(variants) <= 4
    assert variants[0].startswith(f'({build_match_query("Pasteurella multocida")}) AND (')
    assert '"diagnos' in variants[0]


@pytest.mark.parametrize("message", [
    "Как различить режимы освещения у перепелов?",
    "Какие исследования провести для сравнения рационов?",
    "Compare diets for chickens with infection",
    "Как различить рационы для птиц с инфекцией?",
    "How to distinguish lighting for birds with clinical signs?",
    "How to distinguish between diets for birds with infection?",
    "How to distinguish feeding methods for animals with disease?",
    "How to distinguish software infection from a programming error?",
    "Какие исследования инфекции опубликованы в журнале?",
    "Scientific research on infection in poultry",
    "Which research design compares infection rates?",
    "How to confirm the software design?",
    "Как подтвердить дизайн исследования?",
    "How to distinguish these two designs? Disease is discussed elsewhere.",
    "How to distinguish " + "neutral " * 40 + "disease?",
])
def test_implicit_diagnosis_does_not_promote_generic_comparison_or_research(message):
    assert "diagnosis" not in intent_terms(message)


def test_implicit_diagnosis_preserves_other_intents_and_topic_aliases():
    question = "Как различить инфекционные болезни и какие исследования провести при смене условий содержания?"
    assert intent_terms(question) == intent_terms("diagnosis housing")
    keywords = "Pasteurella multocida пастереллез"
    variants = query_variants(keywords, question)
    assert len(variants) <= 4
    assert variants[-2] == build_match_query(keywords)
    assert "пастереллез" not in query_variants("Pasteurella multocida", question)[0]
    assert "pasteurella" not in query_variants("пастереллез", question)[0]


def test_nondiagnostic_comparison_does_not_suppress_separate_clinical_action():
    message = "Как различить рационы и какие анализы нужны при симптомах инфекции?"
    assert intent_terms(message) == intent_terms("diagnosis feeding")
    assert "diagnosis" in intent_terms(
        "Distinguish diets and explain which tests are needed for clinical signs"
    )


@pytest.mark.parametrize("message", [
    "How to distinguish commercial feeds for chickens with infection?",
    "How to distinguish different balanced diets for birds with disease?",
    "How to differentiate experimental lighting for animals with clinical signs?",
    "Как различить промышленные корма для кур с инфекцией?",
    "Как отличить сбалансированные рационы для птиц с заболеванием?",
    "Which tests are needed to compare diets for chickens with disease?",
    "What investigations should we perform to compare commercial feeds for birds with infection?",
    "Какие исследования провести для сравнения разных рационов при болезни птиц?",
    "Какие анализы нужны для эксперимента о влиянии света на инфекцию?",
    "How to confirm the hypothesis that lighting reduces infection rates?",
    "How to confirm hypotheses about disease rates?",
    "Which tests are needed for research on infection rates?",
    "What tests are needed for an experiment on disease prevention?",
    "Как подтвердить гипотезу о влиянии кормления на инфекцию?",
])
def test_research_purposes_and_modified_husbandry_objects_are_not_diagnosis(message):
    assert "diagnosis" not in intent_terms(message)
    assert intent_score("diagnosis", message) == 0.0
    assert '"diagnos' not in query_variants("poultry", message)[0]


@pytest.mark.parametrize("message", [
    "How to confirm suspected infection with laboratory tests?",
    "Как подтвердить наличие инфекции лабораторными исследованиями?",
    "How to distinguish infection from dietary irritation?",
    "Distinguish commercial feeds and confirm suspected infection in chickens",
    "Какие исследования провести для сравнения рационов и как подтвердить инфекцию?",
    "How to confirm the hypothesis about lighting and which tests are needed for suspected infection?",
    "Как подтвердить гипотезу о свете, какие анализы нужны при симптомах инфекции?",
])
def test_clinical_confirmation_and_independent_diagnostic_actions_survive(message):
    assert "diagnosis" in intent_terms(message)
    assert intent_score("diagnosis", message) == 1.0


@pytest.mark.parametrize("message", [
    "ПРОФИЛАКТИЧЕСКИЕ меры", "профилактикой", "предупреждение заболеваний",
    "предупредить болезнь", "предотвращение инфекции", "предотвратить инфекцию",
    "вакцинацией", "preventing disease", "prophylactic measures", "vaccination",
])
def test_prevention_morphology_and_synonyms(message):
    assert intent_terms(message) == intent_terms("prevention")
    assert "профилактика" in intent_terms(message)
    assert "prevention" in intent_terms(message)


@pytest.mark.parametrize("message", [
    "Какие меры для стада и помещений при Ascaris suum?",
    "Какие меры для стада при сальмонеллезе?",
    "Мерами для помещений при кокцидиозе",
    "Для помещений какие нужны меры?",
    "Какие меры нужны в стадах?",
    "Which measures for the herd with influenza?",
    "Premises: which measures should we take?",
])
def test_implicit_prevention_is_general_herd_or_premises_context(message):
    assert intent_terms(message) == intent_terms("prevention")
    assert intent_score(message, "профилактические мероприятия") == 1.0
    assert intent_score("prevention", message) == 1.0
    assert '"prevent' in query_variants("infection", message)[0]


@pytest.mark.parametrize("message", [
    "Какие меры при Ascaris suum?", "стадо и помещения", "герметизация помещений",
    "меры измерения на стадии роста", "меры_стадо", "меры123 для стада",
    "Меры измерения. Описание стада", "меры; помещения", "меры\nстадо",
    "меры " + "нейтральный " * 20 + "для стада",
    "measurement for the herd", "measures in the herdbook",
])
def test_implicit_prevention_requires_both_bounded_context_cues(message):
    assert intent_terms(message) == ()


@pytest.mark.parametrize("ru,en", [
    ("диагностические методы выявления", "diagnosis"),
    ("распознавание инфекции", "diagnostic"),
    ("кормлением и рационами", "feeding"),
    ("питание поросят", "nutrition"),
    ("содержания птицы", "housing"),
    ("размещение животных", "husbandry"),
    ("карантинные меры", "quarantine"),
    ("изоляцией животных", "isolation"),
    ("лечением и терапией", "treatment"),
])
def test_cross_language_groups(ru, en):
    assert intent_terms(ru) == intent_terms(en)
    assert intent_score(ru, en) == 1.0
    assert intent_score(en, ru) == 1.0


@pytest.mark.parametrize("message", [
    "", None, "---", "pigs poultry свиньи куры", "preventionist",
    "undiagnosed", "retreatment", "treatise", "dietrich", "feedstock",
    "кормушка", "содержание_таблицы", "диагноз123", "профилактика123",
])
def test_boundaries_and_unrelated_words(message):
    assert intent_terms(message) == ()
    assert intent_score(message, "prevention diagnosis treatment") == 0.0


def test_canonical_terms_are_bounded_unique_and_stable():
    message = "treatment quarantine housing feeding diagnosis prevention " * 100
    terms = intent_terms(message)
    assert terms == intent_terms("prevention diagnosis feeding housing quarantine treatment")
    assert isinstance(terms, tuple)
    assert len(terms) == len(set(terms)) <= 32


def test_score_counts_groups_not_word_occurrences():
    message = "профилактика и диагностика"
    assert intent_score(message, "prevention " * 100) == 0.5
    assert intent_score(message, "prevention diagnosis") == 1.0
    assert intent_score("диагностика", "prevention") == 0.0
    assert intent_score("профилактика", "diagnosis") == 0.0
    assert intent_score("treatment", None) == 0.0


def test_original_user_message_controls_intent_not_model_keywords():
    prevention = query_variants("salmonellosis diagnosis", "профилактика сальмонеллеза")
    diagnosis = query_variants("salmonellosis prevention", "диагностика сальмонеллеза")
    assert prevention != diagnosis
    assert '"prevent' in prevention[0]
    assert '"diagnos' not in prevention[0]
    assert '"diagnos' in diagnosis[0]
    assert '"prevent' not in diagnosis[0]
    assert query_variants("salmonellosis diagnosis prevention", "salmonellosis") == [
        build_match_query("salmonellosis")
    ]


@pytest.mark.parametrize("keywords", ["", None, "--- * : ()", "prevention диагностика treatment"])
def test_no_unanchored_intent_search(keywords):
    assert query_variants(keywords, "профилактика") == []


def test_variants_are_lists_bounded_and_keep_topic_fallback():
    keywords = " ".join(f"topic{i}" for i in range(1000))
    message = "prevention diagnosis feeding housing quarantine treatment"
    variants = []
    variants += query_variants(keywords, message)
    assert isinstance(variants, list)
    assert 1 <= len(variants) == len(set(variants)) <= 4
    assert all("topic8" not in variant for variant in variants)
    assert variants[-2] == build_match_query(" ".join(f"topic{i}" for i in range(8)))
    assert max(map(len, variants)) < 1000


@pytest.fixture
def fts():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE pages USING fts5(text)")
    db.executemany("INSERT INTO pages(text) VALUES (?)", [
        ("сальмонеллез профилактические мероприятия",),
        ("salmonellosis prevention",),
        ("сальмонеллез вакцинация",),
        ("salmonellosis diagnosis",),
        ("influenza prevention",),
    ])
    yield db
    db.close()


def test_topic_and_intent_accept_either_language_or_synonym(fts):
    variants = query_variants("сальмонеллез salmonellosis", "профилактика инфекции")
    rows = fts.execute("SELECT rowid FROM pages WHERE pages MATCH ?", (variants[0],)).fetchall()
    assert rows == []  # Strict topic first; translated alternatives come later.
    rows = fts.execute("SELECT rowid FROM pages WHERE pages MATCH ?", (variants[1],)).fetchall()
    assert rows == [(1,), (2,), (3,)]
    # Topic-only fallback retains the diagnosis page for the parent's soft ordering.
    rows = fts.execute("SELECT rowid FROM pages WHERE pages MATCH ?", (variants[-1],)).fetchall()
    assert rows == [(1,), (2,), (3,), (4,)]


@pytest.mark.parametrize("topic,competitor", [
    ("Ascaris suum", "Ascaris lumbricoides"),
    ("Mycoplasma hyopneumoniae", "Mycoplasma gallisepticum"),
])
def test_compound_pathogen_topic_survives_first_intent_query_limit(fts, topic, competitor):
    # Competing pages come first and would fill a bounded OR-topic pool.
    fts.executemany("INSERT INTO pages(text) VALUES (?)", [
        (f"{competitor} prevention",) for _ in range(20)
    ])
    wanted = f"{topic} prevention"
    fts.execute("INSERT INTO pages(text) VALUES (?)", (wanted,))
    variants = query_variants(topic, "Which prevention measures are needed?")
    assert variants[0].startswith(f"({build_match_query(topic)}) AND (")
    rows = fts.execute(
        "SELECT text FROM pages WHERE pages MATCH ? ORDER BY rowid LIMIT 1", (variants[0],)
    ).fetchall()
    assert rows == [(wanted,)]
    # The broader multilingual alternative is retained, but only after strict topic.
    rows = fts.execute(
        "SELECT text FROM pages WHERE pages MATCH ? ORDER BY rowid LIMIT 1", (variants[1],)
    ).fetchall()
    assert rows == [(f"{competitor} prevention",)]


@pytest.mark.parametrize("keywords", [
    'salmonellosis" OR * NOT (text:prevention) --',
    'salmonellosis\'); DROP TABLE pages; --',
    'NEAR(foo bar, 999) ^ {text}: "*"',
    'сальмонеллез Ελληνικά 日本語',
])
def test_queries_are_safe_match_parameters(fts, keywords):
    variants = query_variants(keywords, "профилактика OR diagnosis")
    assert 1 <= len(variants) <= 4
    for variant in variants:
        fts.execute("SELECT rowid FROM pages WHERE pages MATCH ?", (variant,)).fetchall()
        assert ":" not in variant
        assert ";" not in variant
        assert "'" not in variant
    assert fts.execute("SELECT count(*) FROM pages").fetchone()[0] == 5
