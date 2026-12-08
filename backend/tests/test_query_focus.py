import pytest

from app.query_focus import bird_species, extract


@pytest.mark.parametrize("question", [
    "Как различить раздражение и инфекционные болезни, какие исследования провести?",
    "Как проверяют подозрение на инфекцию у кур, с чем различать?",
    "Какие анализы нужны при симптомах болезни?",
    "How do we check suspected infection?",
    "Which tests are needed for clinical signs?",
    "How to distinguish infection from irritation?",
    "Диагностика инфекции",
    "Clinical diagnosis",
])
def test_clinical_diagnosis_focus_has_no_generic_topic_anchor(question):
    focus = extract(question)
    assert "diagnosis" in focus.aspects
    assert not focus.topics
    assert ("aspect", "diagnosis") in focus.features("Diagnostic methods")


@pytest.mark.parametrize("question", [
    "Compare lighting regimes for quail",
    "Как различить рационы для птиц с инфекцией?",
    "Compare diets for chickens with infection",
    "Какие исследования инфекции опубликованы?",
    "How to distinguish software infection from a programming error?",
])
def test_nondiagnostic_comparisons_and_research_do_not_gain_diagnosis_focus(question):
    assert "diagnosis" not in extract(question).aspects


@pytest.mark.parametrize("question", [
    "How to distinguish commercial feeds for chickens with infection?",
    "Как различить промышленные корма для птиц с заболеванием?",
    "Which tests are needed to compare diets for chickens with disease?",
    "Какие исследования провести для сравнения разных рационов при инфекции?",
    "How to confirm the hypothesis that lighting reduces infection rates?",
    "Как подтвердить гипотезу о влиянии кормления на инфекцию?",
    "Which tests are needed for experiments on infection rates?",
])
def test_research_and_modified_feed_comparison_do_not_gain_diagnosis_focus(question):
    assert "diagnosis" not in extract(question).aspects


@pytest.mark.parametrize("question", [
    "How to confirm suspected infection with laboratory tests?",
    "Как подтвердить наличие инфекции лабораторными исследованиями?",
    "Distinguish commercial feeds and confirm suspected infection in chickens",
    "Как подтвердить гипотезу о свете, какие анализы нужны при симптомах инфекции?",
])
def test_clinical_confirmation_focus_survives_research_or_feed_comparison(question):
    assert "diagnosis" in extract(question).aspects


@pytest.mark.parametrize("question", [
    "Как проверить подозрение на инфекцию Pasteurella multocida?",
    "Как проверить подозрение на инфекцией Pasteurella multocida?",
])
def test_generic_inflected_infection_does_not_hide_or_add_latin_anchor(question):
    focus = extract(question)
    assert [topic.name for topic in focus.topics] == ["pasteurella multocida"]
    assert "diagnosis" in focus.aspects
    assert focus.priority("P. multocida diagnosis")[0] == 0
    assert focus.priority("Пастереллез: диагностика")[0] == 2


@pytest.mark.parametrize("question", [
    "Снижение аппетита и дефицита питания у перепелов",
    "Как оценить дефицит и паразитов у птиц?",
    "Подозрение на дефицит питания",
    "Подозрение на дефицита питания",
])
def test_common_inflected_nouns_are_not_named_diseases(question):
    assert not extract(question).topics


def test_supplied_latin_and_russian_names_are_retained_without_inventing_aliases():
    focus = extract("Как подтвердить инфекцию Pasteurella multocida, пастереллез?")
    assert {topic.name for topic in focus.topics} == {"pasteurella multocida", "пастереллез"}
    assert extract("Диагностика пастереллеза").priority("Pasteurella multocida diagnosis")[0] == 2


@pytest.mark.parametrize("question", [
    "How do we prevent disease in birds?",
    "Clinical signs and diagnosis in chickens",
    "Diagnosis and treatment for quail",
    "Как провести диагностику и лечение у перепелов?",
    "Как оценить кормление и содержание птиц?",
    "Light intensity and duration in quail",
    "Water quality in chickens",
])
def test_generic_intents_are_not_named_diseases(question):
    assert not extract(question).topics


def test_compound_topic_does_not_match_another_species_of_the_same_genus():
    focus = extract("Prevention of Salmonella enterica in quail")
    assert len(focus.topics) == 1
    assert focus.priority("Salmonella enterica prevention in quail") == (0, 0)
    assert focus.priority("Salmonella pullorum prevention in quail") == (2, 0)
    assert focus.priority("Escherichia coli prevention in quail") == (2, 0)


def test_scientific_name_abbreviations_and_word_boundaries():
    focus = extract("Diagnosis of Escherichia coli")
    assert focus.priority("E. coli diagnosis")[0] == 0
    assert focus.priority("Escherichia coliform diagnosis")[0] == 2
    assert focus.priority("Klebsiella coli diagnosis")[0] == 2
    assert extract("E. coli diagnosis").priority("Escherichia coli diagnosis")[0] == 0


def test_comparison_keeps_partial_topics_and_reports_the_gap():
    focus = extract("Compare Salmonella enterica and Escherichia coli in quail")
    full = "Compare Salmonella enterica with Escherichia coli in quail"
    partial = "Salmonella enterica in quail"
    unknown = "Comparative bacterial diagnostics in birds"
    assert focus.priority(full) < focus.priority(partial) < focus.priority(unknown)
    assert "query_focus_partial" in focus.warnings([partial])
    assert "query_focus_unsupported" in focus.warnings([unknown])
    assert not focus.warnings([full])


def test_russian_topic_uses_lexical_cognates_without_requiring_latin():
    focus = extract("Диагностика сальмонеллёза у перепелов")
    assert len(focus.topics) == 1
    assert not focus.warnings(["Diagnosis of salmonellosis in quail."])
    assert focus.priority("Профилактика сальмонеллеза у перепелов")[0] == 0


def test_russian_intents_accept_english_evidence_without_latin_names():
    focus = extract("Диагностика и лечение у перепелов")
    assert not focus.warnings(["Diagnosis and treatment of quail."])


def test_no_biological_alias_is_invented_for_an_unseen_translation():
    focus = extract("Диагностика колибактериоза у перепелов")
    assert "query_focus_unsupported" in focus.warnings(["Diagnosis of E. coli infection in quail"])


def test_quoted_and_explicit_names_are_lexical_only():
    assert extract('Prevention of "Silver fever"').priority("Silver fever prevention")[0] == 0
    assert extract("Подозревают оспу").priority("оспу")[0] == 0


@pytest.mark.parametrize("name,ru,en", [
    ("quail", "У перепелов", "quails"),
    ("chicken", "цыплят и куриц", "chickens and broilers"),
    ("turkey", "у индюшек", "turkeys"),
    ("duck", "у утят", "ducklings"),
    ("goose", "у гусят", "geese"),
    ("pigeon", "у голубей", "pigeons"),
])
def test_fine_bird_species_ru_en(name, ru, en):
    assert bird_species(ru) == bird_species(en) == {name}


def test_bird_matches_do_not_use_generic_poultry_or_similar_words():
    assert not bird_species("poultry birds avian курс густой утро индекс")
    focus = extract("кормление перепелов")
    assert focus.priority("Feeding quail") < focus.priority("Feeding birds") < focus.priority("Feeding chickens")
    assert not extract("Сравнить кормление перепелов и кур").warnings(["Feeding chickens and quail; compare diets"])


def test_multipart_dimensions_match_cross_language_independently():
    focus = extract("У перепелов оценить продолжительность освещения, интенсивность света и кормление")
    assert {"duration", "lighting", "intensity", "feeding"} <= focus.aspects
    assert not focus.warnings(["Quail: light duration and intensity. Feeding and nutrition."])
    assert "query_intent_partial" in focus.warnings(["Quail nutrition."])


def test_comparison_examination_and_contact_groups_are_separate_parts():
    focus = extract("Как различить сальмонеллез и колибактериоз и обследовать контактных перепелов?")
    assert {"comparison", "examination", "contacts"} <= focus.aspects
    assert "query_intent_partial" in focus.warnings(["Salmonellosis and colibacteriosis in quail; compare signs."])
    assert not focus.warnings(["Compare salmonellosis and colibacteriosis; examination of in-contact quail."])


def test_reference_only_names_do_not_count_as_body_support():
    focus = extract("Salmonella enterica diagnosis")
    text = "Another disease diagnosis.\n## References\nSalmonella enterica study."
    assert focus.priority(text)[0] == 2


def test_missing_one_requested_bird_species_is_reported():
    focus = extract("Compare feeding quail and chickens")
    assert focus.warnings(["Compare feeding chickens."]) == ["query_species_partial"]


def test_reference_section_does_not_hide_the_following_topic():
    focus = extract("Salmonella enterica diagnosis in quail")
    text = "## References\nAnother study.\n## Salmonella enterica\nDiagnosis in quail."
    assert not focus.warnings([text])


def test_warnings_do_not_claim_missing_translations_are_absent_from_corpus():
    focus = extract("Salmonella enterica diagnosis in quail")
    assert focus.warnings(["Diagnosis in poultry."]) == ["query_focus_unsupported", "query_species_unsupported"]


@pytest.mark.parametrize("question", [
    "Что входит в рацион перепелов?",
    "Что происходит после изменения рациона перепелов?",
    "От чего зависит питание перепелов?",
    "Что содержит корм для перепелов?",
    "Как выглядит корм и подходит ли он перепелам?",
    "Корм приносит пользу перепелам?",
    "Что повысит аппетит перепелов?",
    "Нужен ли визит для осмотра перепелов?",
    "Что предотвратит снижение аппетита перепелов?",
    "Фермер поит перепелов и следит за питанием",
])
def test_common_russian_verbs_and_generic_nouns_are_not_illnesses(question):
    focus = extract(question)
    assert not focus.topics
    assert "query_focus_unsupported" not in focus.warnings(["Diet and nutrition of quail."])


@pytest.mark.parametrize("question", [
    "Other diseases in quail",
    "Another disease in quail",
    "Other conditions in quail",
    "Common infections in quail",
    "Various causes in quail",
    "Water sources for quail",
    "Farmer practices for quail",
    "Higher doses for quail",
    "Number cases in quail",
])
def test_ordinary_english_phrases_are_not_latin_binomials(question):
    assert not extract(question).topics


@pytest.mark.parametrize("ru,en", [
    ("сальмонеллеза", "Salmonellosis"),
    ("сальмонеллёза", "salmonelloses"),
    ("колибактериоза", "colibacteriosis"),
    ("энтерита", "enteritis"),
    ("дерматита", "dermatitis"),
    ("артрита", "arthritis"),
    ("флебита", "phlebitis"),
    ("колита", "colitis"),
    ("отита", "otitis"),
])
def test_lexical_disease_cognates_work_symmetrically(ru, en):
    russian = f"Диагностика {ru} у перепелов"
    english = f"{en} diagnosis in quail"
    ru_focus, en_focus = extract(russian), extract(english)
    assert len(ru_focus.topics) == len(en_focus.topics) == 1
    assert not ru_focus.warnings([english])
    assert not en_focus.warnings([russian])


@pytest.mark.parametrize("question", [
    "Лечение бронхита у перепелов",
    "Лечение мастита",
    "Лечение эндометрита",
    "Diagnosis of bronchitis",
])
def test_itis_names_survive_verb_exclusion(question):
    focus = extract(question)
    assert len(focus.topics) == 1
    assert focus.priority(question)[0] == 0


def test_cognates_do_not_infer_pathogens_or_change_disease_suffixes():
    assert extract("Salmonellosis diagnosis in quail").priority("Salmonella enterica diagnosis in quail")[0] == 2
    assert extract("Диагностика сальмонеллеза у перепелов").priority("Salmonella enterica diagnosis in quail")[0] == 2
    assert extract("Diagnosis of dermatitis").priority("Diagnosis of dermatosis")[0] == 2
    assert extract("Diagnosis of dermatosis").priority("Диагностика дерматита")[0] == 2
    assert extract("Colibacteriosis diagnosis").priority("Диагностика инфекции E. coli")[0] == 2


def test_multiple_binomials_survive_ordinary_english_phrase_rejection():
    question = "Other diseases: Salmonella enterica, Escherichia coli and Campylobacter jejuni in quail"
    focus = extract(question)
    assert {t.name for t in focus.topics} == {
        "salmonella enterica", "escherichia coli", "campylobacter jejuni",
    }
    assert not focus.warnings(["Salmonella enterica; E. coli; Campylobacter jejuni in quail."])
