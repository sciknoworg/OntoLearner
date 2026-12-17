import ast
import doctest
import hashlib
import json
import re

import dspy
import numpy as np
import pytest
import spacy
from dspy import lm15
from spacy.tokens import Doc
from unittest.mock import MagicMock, patch

from ontolearner.learner.primitive import ELLMoHybridLearner, ELLMoPipelineLearner
from ontolearner.learner.primitive import ellmo

MODULE = "ontolearner.learner.primitive.ellmo"
TARGET = "primitive-ontology-triples"
EXTENDED = "extended-primitive-ontology-triples"
INITIAL = "initial-primitive-ontology-triples"
REAL_DSPY_LM = dspy.LM
VOCAB = spacy.blank("en").vocab
TEXT = "The kilogram is a unit of mass. Cheddar and Brie are cheeses made from milk."
dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False)


def parsed_doc(words, spaces, pos, heads, deps):
    """A spaCy Doc with part-of-speech tags and a dependency parse, as a spaCy pipeline would give it."""
    return Doc(VOCAB, words=words, spaces=spaces, pos=pos, heads=heads, deps=deps)


DOCS = {
    TEXT: parsed_doc(
        ["The", "kilogram", "is", "a", "unit", "of", "mass", ".", "Cheddar", "and", "Brie", "are", "cheeses", "made",
         "from", "milk", "."],
        [True, True, True, True, True, True, False, True, True, True, True, True, True, True, True, False, False],
        ["DET", "NOUN", "AUX", "DET", "NOUN", "ADP", "NOUN", "PUNCT", "PROPN", "CCONJ", "PROPN", "AUX", "NOUN", "VERB",
         "ADP", "NOUN", "PUNCT"],
        [1, 2, 2, 4, 2, 4, 5, 2, 11, 8, 8, 11, 11, 12, 13, 14, 11],
        ["det", "nsubj", "ROOT", "det", "attr", "prep", "pobj", "punct", "nsubj", "cc", "conj", "ROOT", "attr", "acl",
         "prep", "pobj", "punct"]),
    "It.": parsed_doc(["It", "."], [False, False], ["PRON", "PUNCT"], [0, 0], ["ROOT", "punct"]),
}


def bag_of_words(texts, dimension=32):
    """Unit vectors that are close for texts that share words."""
    rows = []
    for text in texts:
        vector = np.zeros(dimension)
        for word in str(text).lower().replace("(", " ").replace(")", " ").split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % dimension] += 1.0
        rows.append(vector / (np.linalg.norm(vector) or 1.0))
    return np.array(rows, dtype=np.float32)


def chat_response(text, reasoning=None):
    """An OpenAI chat completion with one answer."""
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text, reasoning=reasoning))])


def hybrid_chat(**request):
    """The hybrid learner's model: keep the first four candidates, and relate the first two quoted terms."""
    prompt = request["messages"][-1]["content"]
    if "PRE_CLEANED_ENTITIES" in prompt:
        return chat_response(json.dumps({"entities": re.findall(r"'([^']+)'", prompt.split("PRE_CLEANED_ENTITIES")[-1])[:4]}))
    clusters = ast.literal_eval(prompt.split('clusters = "', 1)[1].split('"\ntext =', 1)[0])
    words = [w for group in (clusters.values() if isinstance(clusters, dict) else [clusters]) for w in group]
    return chat_response(json.dumps([[words[0], "is-a", words[1]]]) if len(words) >= 2 else "None")


@pytest.fixture
def mock_openai():
    """Patch the OpenAI client of both learners."""
    with patch(f"{MODULE}.OpenAI") as mock_client:
        mock_client.return_value.api_key = "test-key"
        yield mock_client


@pytest.fixture
def mock_sleep():
    """Patch the pauses between retries."""
    with patch(f"{MODULE}.time.sleep") as sleep:
        yield sleep


@pytest.fixture
def mock_models():
    """Patch spaCy (hand-parsed documents) and SentenceTransformer (bag-of-words embeddings)."""
    with patch(f"{MODULE}.spacy.load") as spacy_load, patch(f"{MODULE}.SentenceTransformer") as sentence_transformer:
        spacy_load.return_value = MagicMock(side_effect=lambda text: DOCS[text])
        sentence_transformer.return_value.encode.side_effect = bag_of_words
        yield spacy_load, sentence_transformer


@pytest.fixture
def hybrid(mock_openai, mock_models):
    """A loaded hybrid learner whose model is ``hybrid_chat``."""
    mock_openai.return_value.chat.completions.create.side_effect = hybrid_chat
    learner = ELLMoHybridLearner(model_id="test-model", api_key="test-key", embedding_model_id="tiny", device="cpu")
    learner.load()
    return learner


def sent_messages(mock_openai):
    """The messages of every request that the patched client received."""
    return [call.kwargs["messages"] for call in mock_openai.return_value.chat.completions.create.call_args_list]


def test_hybrid_clean_candidates_needs_no_load():
    """Step 2 strips leading words and punctuation, splits 'A and B' and drops junk and repeats."""
    learner = ELLMoHybridLearner()
    candidates = ["The kilogram", "a unit of mass.", "Cheddar and Brie", "it", "kilogram", "x", "--", "the",
                  "Red  ( wine )", "Salt and Pepper", "and pepper", "Don’t"]
    assert learner.clean_candidates(candidates, TEXT + " Red (wine). Don't.") == [
        "kilogram", "unit of mass", "Cheddar", "Brie", "Red (wine)", "Salt and Pepper", "and pepper", "Don't"]
    custom = ELLMoHybridLearner(leading_words_to_strip=[], min_entity_length=4, non_entity_words=[],
                                conjunction_to_split=" or ")
    assert custom.clean_candidates(["The kilogram", "it", "Cheddar or Brie", "milk"], TEXT) == [
        "The kilogram", "Cheddar", "Brie", "milk"]


def test_hybrid_steps_need_load():
    """The steps that use spaCy, the embedding model or the LLM need load."""
    learner = ELLMoHybridLearner()
    with pytest.raises(RuntimeError, match="Call load"):
        learner.extract_candidates(TEXT)
    with pytest.raises(RuntimeError, match="Call load"):
        learner.cluster_entities(["kilogram", "mass"])
    with pytest.raises(RuntimeError, match="Call load"):
        learner.refine_entities(["kilogram"], TEXT)
    with pytest.raises(RuntimeError, match="Call load"):
        learner.relate_entities({"0": ["kilogram", "mass"]}, TEXT, ["kilogram", "mass"])
    with pytest.raises(RuntimeError, match="Call load"):
        learner.predict([{"id": "a", "context": TEXT}], task="ontology_construction", ontologizer=False)


@pytest.mark.parametrize("settings, message", [
    ({"entity_cleaning_prompt_template": "{text} {unknown}"}, "unknown placeholders {unknown}"),
    ({"relation_user_prompt_template": "{clusters} {text} {"}, "not a valid template"),
    ({"relation_system_prompt_template": "{relations} {text}"}, "unknown placeholders {text}"),
])
def test_hybrid_prompts_are_checked(settings, message):
    """Prompt templates with unknown placeholders or broken braces are refused."""
    with pytest.raises(ValueError, match=message):
        ELLMoHybridLearner(**settings)


def test_hybrid_expansion_is_not_supported():
    """Ontology expansion raises NotImplementedError."""
    with pytest.raises(NotImplementedError, match="construction only"):
        ELLMoHybridLearner().predict([{"id": "a", "context": TEXT}], task="ontology_expansion", ontologizer=False)


def test_hybrid_load_creates_every_model(mock_openai, mock_models, monkeypatch):
    """load loads spaCy and the embedding model and connects to the API, with a key from the settings or the
    environment; a server at base_url needs none."""
    spacy_load, sentence_transformer = mock_models
    learner = ELLMoHybridLearner(api_key="test-key", spacy_model="en_core_web_lg", embedding_model_id="tiny",
                                 device="cpu", trust_remote_code=False, request_timeout=9.0)
    learner.load(model_id="other-model")
    spacy_load.assert_called_once_with("en_core_web_lg")
    sentence_transformer.assert_called_once_with("tiny", device="cpu", trust_remote_code=False)
    mock_openai.assert_called_once_with(api_key="test-key", base_url=None, timeout=9.0)
    assert learner.model_id == "other-model"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    ELLMoHybridLearner(base_url="http://localhost:8000/v1").load()
    assert mock_openai.call_args.kwargs["api_key"] == "anything"
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    ELLMoHybridLearner().load()
    assert mock_openai.call_args.kwargs["api_key"] == "env-key"
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(EnvironmentError, match="No API key"):
        ELLMoHybridLearner().load()


def test_hybrid_extract_candidates_in_text_order(hybrid):
    """Step 1 gives noun phrases (extended by 'of' phrases), names and single nouns, in text order."""
    assert hybrid.extract_candidates(TEXT) == [
        "The", "The kilogram", "kilogram", "a unit of mass", "unit", "mass", "mass", "Cheddar", "Cheddar", "Brie",
        "Brie", "cheeses", "cheeses", "milk", "milk"]


@pytest.mark.parametrize("settings, expected", [
    ({"add_all_nouns": False}, ["The", "The kilogram", "a unit of mass", "mass", "Cheddar", "Brie", "cheeses",
                                "milk"]),
    ({"add_all_proper_nouns": False}, ["The", "The kilogram", "kilogram", "a unit of mass", "unit", "mass", "mass",
                                       "Cheddar", "Brie", "cheeses", "cheeses", "milk", "milk"]),
    ({"noun_phrase_extending_prepositions": [], "add_all_nouns": False},
     ["The", "The kilogram", "a unit", "mass", "Cheddar", "Brie", "cheeses", "milk"]),
])
def test_hybrid_extract_candidates_settings(mock_openai, mock_models, settings, expected):
    """The noun and preposition settings change the candidates."""
    learner = ELLMoHybridLearner(api_key="test-key", **settings)
    learner.load()
    assert learner.extract_candidates(TEXT) == expected


@pytest.mark.parametrize("answer, expected", [
    ('{"entities": ["kilogram", 5]}', ["kilogram", "5"]),
    ('["kilogram"]', ["kilogram", "mass"]),
    ('{"entities": "kilogram"}', ["kilogram", "mass"]),
    ("", ["kilogram", "mass"]),
])
def test_hybrid_refine_entities_keeps_candidates_on_odd_answers(hybrid, mock_openai, answer, expected):
    """Step 3 keeps the LLM's entities, or all candidates if the answer is not {"entities": [...]}."""
    mock_openai.return_value.chat.completions.create.side_effect = [chat_response(answer)]
    assert hybrid.refine_entities(["kilogram", "mass"], "The kilogram is a unit of mass.") == expected
    assert "PRE_CLEANED_ENTITIES:\n            ['kilogram', 'mass']" in sent_messages(mock_openai)[0][0]["content"]


@pytest.mark.parametrize("answers, expected, requests", [
    (['[["kilogram", "is-a", "unit"]]'], [["kilogram", "is-a", "unit"]], 1),
    (["[['a', 'is-a', 1], 'abc', ('b', 'c')]"], [["a", "is-a", "1"]], 1),
    (["{'a': 1}"], [], 1),
    (["not python", "[('kilogram', 'is-a', 'unit')]"], [["kilogram", "is-a", "unit"]], 2),
    (["not python", "still not", "[['kilogram', 'is-a', 'unit']]"], [["kilogram", "is-a", "unit"]], 3),
    (["not python", "still not", "nothing"], [], 3),
])
def test_hybrid_relate_entities_reads_and_retries(hybrid, mock_openai, answers, expected, requests):
    """Step 5 reads a Python list of triples, retries once on format, then once without groups."""
    mock_openai.return_value.chat.completions.create.side_effect = [chat_response(a) for a in answers]
    assert hybrid.relate_entities({"0": ["kilogram", "unit"]}, TEXT, ["kilogram", "unit"]) == expected
    messages = sent_messages(mock_openai)
    assert len(messages) == requests
    assert [m["role"] for m in messages[0]] == ["assistant", "user"]
    assert '"is-a",\n    "instance-of"' in messages[0][0]["content"]
    assert messages[0][1]["content"].startswith("Generate a list of all related entities using the following clusters.")
    if requests >= 2:
        assert "YOUR OUTPUT MUST BE A COMPATIBLE PYTHON-FORMATTED LIST OF TRIPLES." in messages[1][1]["content"]
    if requests == 3:
        assert "try again with the unstructured entities" in messages[2][1]["content"]
        assert "clusters = \"['kilogram', 'unit']\"" in messages[2][1]["content"]


def test_hybrid_failed_requests_are_retried(hybrid, mock_openai, mock_sleep):
    """A failed request is tried again after 1, 2, 4 ... seconds; the last error is raised."""
    hybrid.max_request_attempts = 3
    create = mock_openai.return_value.chat.completions.create
    create.side_effect = [ConnectionError("down"), ConnectionError("down"), chat_response('{"entities": ["mass"]}')]
    assert hybrid.refine_entities(["kilogram", "mass"], TEXT) == ["mass"]
    assert [call.args[0] for call in mock_sleep.call_args_list] == [1, 2]
    create.side_effect = [ConnectionError("down")] * 3
    with pytest.raises(ConnectionError):
        hybrid.refine_entities(["kilogram"], TEXT)


def test_hybrid_temperature_and_empty_answers(mock_openai, mock_models):
    """A temperature is sent only when set; an empty answer counts as ''; zero attempts send nothing."""
    learner = ELLMoHybridLearner(api_key="test-key", temperature=0.2)
    learner.load()
    mock_openai.return_value.chat.completions.create.side_effect = [chat_response(None)]
    assert learner.refine_entities(["kilogram"], TEXT) == ["kilogram"]
    assert mock_openai.return_value.chat.completions.create.call_args.kwargs["temperature"] == 0.2
    learner = ELLMoHybridLearner(api_key="test-key", max_request_attempts=0)
    learner.load()
    mock_openai.return_value.chat.completions.create.reset_mock()
    assert learner.refine_entities(["kilogram"], TEXT) == ["kilogram"]
    mock_openai.return_value.chat.completions.create.assert_not_called()


def test_hybrid_cluster_entities_groups_by_embedding(hybrid, mock_models):
    """Step 4 groups the terms with HDBSCAN; '-1' holds the terms in no group."""
    clusters = hybrid.cluster_entities(["red wine", "white wine", "rose wine", "kilogram", "gram", "milligram"])
    assert sorted(term for terms in clusters.values() for term in terms) == sorted(
        ["red wine", "white wine", "rose wine", "kilogram", "gram", "milligram"])
    assert all(label.lstrip("-").isdigit() for label in clusters)
    mock_models[1].return_value.encode.assert_called_with(["red wine", "white wine", "rose wine", "kilogram", "gram",
                                                           "milligram"])


def test_hybrid_end_to_end(hybrid, mock_openai):
    """predict runs the five steps; a record with fewer than two terms gets no triples; fit does nothing."""
    records = [{"id": "a", "context": f"Title: Food\n\n Content: {TEXT}"},
               {"id": "b", "context": "Title: X\n\n Content: It."}]
    hybrid.fit(records, task="ontology_construction", ontologizer=False)
    mock_openai.return_value.chat.completions.create.assert_not_called()
    predictions = hybrid.predict(records, task="ontology_construction", ontologizer=False)
    assert predictions == [{"id": "a", TARGET: [["kilogram", "is-a", "unit of mass"]]}, {"id": "b", TARGET: []}]
    first_prompt = sent_messages(mock_openai)[0][0]["content"]
    assert "SOURCE_TEXT:\n            <<<" + TEXT + ">>>" in first_prompt
    assert all(call.kwargs["model"] == "test-model"
               for call in mock_openai.return_value.chat.completions.create.call_args_list)
    single = hybrid.predict({"id": "c", "context": TEXT}, task="ontology_construction", ontologizer=False)
    assert single[0]["id"] == "c"


def stable_hash(text, n):
    """A hash that is the same in every run."""
    return int(hashlib.md5(text.encode()).hexdigest(), 16) % n


def bullets(section, prompt):
    """The bulleted labels under a heading of a prompt."""
    found = re.search(re.escape(section) + r":\n((?:- .*\n?)+)", prompt)
    return [line[2:] for line in found.group(1).splitlines()] if found else []


def dspy_answer(text):
    """Step 1 (DSPy): capitalised words are terms, long words are types."""
    context = text.split("<context>")[-1].split("</context>")[0] if "<context>" in text else text
    words = re.findall(r"[A-Za-z][A-Za-z\-]+", context.split("Content:")[-1])
    terms = [w for w in words if w[0].isupper()][:5]
    types = [w.lower() for w in words if len(w) > 4][:6]

    def field(name, items):
        return f"<{name}>\n" + "".join(f"<item>\n{x}\n</item>\n" for x in items) + f"</{name}>"
    plan = "<plan>\nLabels from the text.\n</plan>\n" if "<plan>" in text else ""
    return plan + "\n".join([field("terms", terms), field("types", types), field("both", terms[:1])])


class ScriptedDSPyEngine:
    """A DSPy engine that answers with ``dspy_answer`` instead of calling a model."""

    def complete(self, request):
        text = "\n".join(part.text for message in request.messages for part in message.parts
                         if getattr(part, "text", None))
        return lm15.Response(id=None, model=request.model, finish_reason="stop", usage=lm15.Usage(),
                             message=lm15.Message.assistant([lm15.TextPart(dspy_answer(text))]))


def pair_answer(prompt, is_a):
    """Steps 2 and 3: some pairs of the listed terms and types, as JSON."""
    left = bullets("TYPES / candidate classes" if is_a else "TERMS / candidate instances", prompt)
    right = bullets("TYPES / candidate classes", prompt)
    pairs = [(a, b) for a in left for b in right if a != b and stable_hash(a + b, 2) == 0][:4]
    key1, key2 = ("a", "b") if is_a else ("instance", "type")
    return json.dumps([{key1: a, key2: b} for a, b in pairs])


SCHEMA = {"required_all": [], "required_any": ["token_overlap"],
          "supporting": [{"feature": "token_jaccard", "weight": 2}, {"feature": "char3_jaccard", "weight": 1}],
          "blocking": [], "score_threshold": 1}


def relation_training_answer(system, user, schema):
    """Step 4 training: relation descriptions, guessed aliases and evidence schemas."""
    if "relation induction expert" in system:
        found = re.search(r"relation:\s*\n?(.+)", user, re.I)
        return json.dumps({"relation": found.group(1).strip() if found else "r", "relation_summary": "summary",
                           "recognition_strategy": "lexical", "pairwise_positive_signals": ["shared tokens"],
                           "pairwise_negative_signals": [], "directionality": "unknown", "specificity": "medium",
                           "term_annotation_schema": {}, "suggested_feature_usage": [], "bad_proxies_to_avoid": []})
    if "enrichment guess generator" in system:
        found = re.search(r"Terms:\n(\[.*\])", user, re.S)
        terms = json.loads(found.group(1)) if found else []
        return json.dumps({"terms": [{"original_label": t, "guessed_aliases": t.lower().split()[:1],
                                      "guessed_scientific_or_formal_names": [t.title()],
                                      "guessed_common_or_informal_names": [], "notes": ""} for t in terms]})
    if "evidence-schema induction engine" in system or "schema revision engine" in system:
        found = re.search(r"Target relation:\n(.+)", user)
        return json.dumps({"relation": found.group(1).strip() if found else "r", "specificity": "medium",
                           "directionality": "unknown", "bad_proxies_to_avoid": [], "notes": "", **schema})
    return "{}"


def pipeline_chat_for(schema):
    """The pipeline's chat model: pairs for steps 2 and 3, and the training answers of step 4."""
    def chat(**request):
        system, user = request["messages"][0]["content"], request["messages"][-1]["content"]
        if "instance-of relations between" in system:
            return chat_response(pair_answer(user, is_a=False))
        if "is-a subclass/superclass" in system:
            return chat_response(pair_answer(user, is_a=True))
        return chat_response(relation_training_answer(system, user, schema))
    return chat


def bag_of_words_embeddings(model, input):
    """An embeddings response with bag-of-words vectors."""
    texts = input if isinstance(input, list) else [input]
    return MagicMock(data=[MagicMock(embedding=vector.tolist()) for vector in bag_of_words(texts, 16)])


@pytest.fixture
def mock_dspy():
    """Patch dspy.LM: the real class, with a scripted engine instead of a model."""
    with patch(f"{MODULE}.dspy.LM") as lm:
        lm.side_effect = lambda model, **options: REAL_DSPY_LM(
            model, engine=ScriptedDSPyEngine(), cache=False,
            **{k: v for k, v in options.items() if k not in ("api_base", "api_key")})
        yield lm


@pytest.fixture
def pipeline_api(mock_openai, mock_dspy):
    """The patched API for the pipeline learner: chat, embeddings and DSPy."""
    mock_openai.return_value.chat.completions.create.side_effect = pipeline_chat_for(SCHEMA)
    mock_openai.return_value.embeddings.create.side_effect = bag_of_words_embeddings
    return mock_openai


def pipeline(tmp_path, **settings):
    """A loaded pipeline learner that works in a temporary folder."""
    settings = {"model_id": "test-model", "api_key": "test-key", "embedding_model_id": "test-embedder",
                "work_dir": str(tmp_path), "logistic_regression_max_iterations": 500, **settings}
    learner = ELLMoPipelineLearner(**settings)
    learner.load()
    return learner


TYPES = ["sweet corn", "corn flour", "corn kernel", "brown rice", "rice flour", "wheat flour", "white bread",
         "whole wheat bread", "cherry tomato", "tomato sauce", "olive oil", "basil"]
RELATED = [[a, "seeAlso" if set(a.split()) & set(b.split()) else "disjointWith", b]
           for a in TYPES for b in TYPES if a != b and stable_hash(a + "|" + b, 4) == 0]
CONTEXTS = ["Title: Corn\n\n Content: Sweet Corn and Corn Flour come from Maize grown in Mexico.",
            "Title: Rice\n\n Content: Brown Rice and Rice Flour are staple foods in Asia.",
            "Title: Bread\n\n Content: White Bread and Whole Wheat Bread are baked from Wheat Flour.",
            "Title: Tomato\n\n Content: Cherry Tomato is used in Tomato Sauce with Olive Oil and Basil."]


def construction_train():
    """Training records with non-taxonomic triples between the types, and one instance-of triple."""
    return [{"id": f"t{i}", "context": CONTEXTS[i % 4],
             TARGET: RELATED[i::4] + [["Cheddar", "instance-of", "cheese"], {"head": "a"}, "junk"]} for i in range(4)]


def construction_test():
    """Test records whose texts mention the types."""
    return [{"id": f"x{i}", "context": context} for i, context in enumerate(CONTEXTS)]


def test_pipeline_construction_end_to_end(pipeline_api, tmp_path):
    """fit trains a classifier per non-taxonomic relation; predict gives instance-of, is-a and those relations."""
    learner = pipeline(tmp_path)
    learner.fit(construction_train(), task="ontology_construction", ontologizer=False)
    assert sorted(learner.trained_relations) == ["disjointWith", "seeAlso"]
    assert (tmp_path / "relations" / "model" / "relation_evidence_schemas_final.json").exists()
    predictions = learner.predict(construction_test(), task="ontology_construction", ontologizer=False)
    assert [p["id"] for p in predictions] == ["x0", "x1", "x2", "x3"]
    triples = [t for p in predictions for t in p[TARGET]]
    assert triples and all(len(t) == 3 for t in triples)
    assert {t[1] for t in triples} <= {"instance-of", "is-a", "seeAlso", "disjointWith"}
    assert {"instance-of", "is-a"} <= {t[1] for t in triples}
    assert all(len(set(map(tuple, p[TARGET]))) == len(p[TARGET]) for p in predictions)
    systems = {call.kwargs["messages"][0]["content"].split(".")[0]
               for call in pipeline_api.return_value.chat.completions.create.call_args_list}
    assert {"You are an ontology relation induction expert", "You are an ontology evidence-schema induction engine",
            "You are an ontology schema revision engine"} <= systems


def test_pipeline_expansion_drops_seed_triples(pipeline_api, tmp_path):
    """Expansion learns from the initial and added triples, and leaves known triples out."""
    learner = pipeline(tmp_path)
    train = [{"id": f"t{i}", "context": CONTEXTS[i % 4], "terms": [], "types": TYPES[:4],
              INITIAL: RELATED[i::8], EXTENDED: RELATED[i + 4::8]} for i in range(4)]
    test = [{"id": f"x{i}", "context": CONTEXTS[i], "terms": ["Maize"], "types": TYPES[i * 3:(i + 1) * 3],
             INITIAL: [[TYPES[i * 3], "seeAlso", TYPES[i * 3 + 1]], ["Maize", "instance-of", TYPES[i * 3]],
                       [TYPES[i * 3 + 1], "is-a", TYPES[i * 3 + 2]]]} for i in range(4)]
    learner.fit(train, task="ontology_expansion", ontologizer=False)
    predictions = learner.predict(test, task="ontology_expansion", ontologizer=False)
    seeds = {tuple(t) for record in test for t in record[INITIAL]}
    assert [p["id"] for p in predictions] == ["x0", "x1", "x2", "x3"]
    assert not any(tuple(t) in seeds for p in predictions for t in p[EXTENDED])
    kept = pipeline(tmp_path, include_seed_triples_in_output=True, keep_known_instance_of=True, keep_known_is_a=True,
                    drop_seed_triples=False)
    kept.fit(train, task="ontology_expansion", ontologizer=False)
    with_seeds = kept.predict(test[:1], task="ontology_expansion", ontologizer=False)
    assert [list(t) for t in test[0][INITIAL]] == with_seeds[0][EXTENDED][:3]


def test_pipeline_steps_one_by_one(pipeline_api, tmp_path):
    """Each step is a public method; steps 2 and 3 keep only pairs of the listed labels."""
    learner = pipeline(tmp_path)
    record = learner.extract_terms_and_types({"id": "x", "context": CONTEXTS[0]})
    assert record["found-terms"] == ["Corn", "Flour", "Maize"] and record["found-both"] == ["Sweet"]
    assert record["found-types"] == ["flour", "maize", "grown", "mexico"]
    assert record["found-entities"] == ["Corn", "Flour", "Maize", "grown", "mexico", "Sweet"]
    messages = learner.build_messages("is_a", record, types=record["found-types"])
    assert [m["role"] for m in messages] == ["system", "user"]
    assert all(isinstance(pair, tuple) and len(pair) == 2
               for pair in learner.find_instance_of(record) + learner.find_is_a(record))
    assert learner.find_non_taxonomic([record]) == [[]]
    assert learner.find_is_a({"context": "x"}) == [] and learner.find_instance_of({"context": "x"}) == []


def test_pipeline_expansion_steps_use_the_seed_labels(pipeline_api, tmp_path):
    """In expansion, step 1 shows the seed labels and known links, and steps 2 and 3 fall back to them."""
    learner = pipeline(tmp_path, extract_terms_types=False)
    record = learner.extract_terms_and_types(
        {"id": "x", "context": CONTEXTS[0], "terms": ["Maize"], "types": ["corn", "cereal"],
         INITIAL: [["Maize", "instance-of", "corn"], ["corn", "is-a", "cereal"], ["corn", "is-a", "corn"]]},
        expansion=True)
    assert (record["found-terms"], record["found-types"]) == (["Maize"], ["corn", "cereal"])
    messages = learner.build_messages("instance_of", record, expansion=True, terms=["Maize"], types=["corn"],
                                      known_pairs=[("Maize", "corn")])
    assert '- instance: "Maize" | predicate: "instance-of" | type: "corn"' in messages[1]["content"]
    learner = pipeline(tmp_path, merge_seed_terms_types=False)
    record = learner.extract_terms_and_types(
        {"id": "x", "context": CONTEXTS[0], "terms": ["Seed"], INITIAL: [["Maize", "instance-of", "corn"]]},
        expansion=True)
    assert "Seed" not in record["found-terms"] and record["terms"] == ["Seed"]
    seeds_only = {"id": "y", "context": "", "terms": ["Maize", "Wheat"], "types": ["corn", "grain", "cereal"]}
    create = pipeline_api.return_value.chat.completions.create
    create.reset_mock()
    assert set(learner.find_instance_of(seeds_only, expansion=True)) <= {(a, b) for a in ["Maize", "Wheat"]
                                                                          for b in ["corn", "grain", "cereal"]}
    assert set(learner.find_is_a(seeds_only, expansion=True)) <= {(a, b) for a in ["corn", "grain", "cereal"]
                                                                   for b in ["corn", "grain", "cereal"] if a != b}
    assert create.call_count == 2


@pytest.mark.parametrize("answer, expected", [
    ('[{"instance": "Maize", "type": "corn"}, {"term": "Rice", "class": "grain"}, {"a": "x"}]',
     [("Maize", "corn"), ("Rice", "grain")]),
    ('{"subject": "Maize", "object": "corn"}', [("Maize", "corn")]),
    ('```json\n[["Maize", "corn"], ["Maize", "corn"], ["Wheat", "grain"], [1]]\n```', [("Maize", "corn")]),
    ("Maize -> corn\nRice: grain\nnothing here\n'Wheat' instance-of 'grain'", [("Maize", "corn"), ("Rice", "grain")]),
    ("", []),
])
def test_pipeline_instance_of_answers_of_any_form(pipeline_api, tmp_path, answer, expected):
    """Step 2 reads JSON objects, lists or 'a -> b' lines, and keeps pairs of the listed terms and types."""
    learner = pipeline(tmp_path)
    pipeline_api.return_value.chat.completions.create.side_effect = [chat_response(answer)]
    record = {"context": "text", "found-terms": ["Maize", "Rice"], "found-types": ["corn", "grain"]}
    assert learner.find_instance_of(record) == expected


def test_pipeline_is_a_drops_self_links_and_known_links(pipeline_api, tmp_path):
    """Step 3 drops self links, and in expansion the known links unless keep_known_is_a."""
    learner = pipeline(tmp_path, is_a_includes_both=True)
    pipeline_api.return_value.chat.completions.create.side_effect = lambda **r: chat_response(
        '[{"a": "corn", "b": "corn"}, {"subclass": "corn", "superclass": "cereal"}, {"a": "rice", "b": "cereal"}]')
    record = {"context": "text", "types": ["corn", "cereal"], "found-both": ["rice"],
              INITIAL: [["corn", "is-a", "cereal"]]}
    assert learner.find_is_a(record, expansion=True) == [("rice", "cereal")]
    assert learner.find_is_a(record) == []
    learner.keep_known_is_a = True
    assert learner.find_is_a(record, expansion=True) == [("corn", "cereal"), ("rice", "cereal")]


def test_pipeline_requests_are_retried(pipeline_api, tmp_path, mock_sleep):
    """Steps 2 and 3 retry failed requests after retry_wait_seconds; max_tokens is sent when set."""
    learner = pipeline(tmp_path, max_request_attempts=3, retry_wait_seconds=0.5, max_tokens=64, temperature=0.1)
    create = pipeline_api.return_value.chat.completions.create
    create.side_effect = [ConnectionError("down"), chat_response(None)]
    record = {"context": "text", "found-types": ["corn", "cereal"]}
    assert learner.find_is_a(record) == []
    assert [call.args[0] for call in mock_sleep.call_args_list] == [0.5]
    assert create.call_args.kwargs["max_tokens"] == 64 and create.call_args.kwargs["temperature"] == 0.1
    create.side_effect = [ConnectionError("down")] * 3
    with pytest.raises(ConnectionError):
        learner.find_is_a(record)
    learner.max_request_attempts = 0
    assert learner.find_is_a(record) == []


@pytest.mark.parametrize("model_id, dspy_model", [("test-model", "openai/test-model"),
                                                   ("hosted_vllm/qwen", "hosted_vllm/qwen")])
def test_pipeline_load_connects_the_client_and_dspy(mock_openai, mock_dspy, monkeypatch, model_id, dspy_model):
    """load creates the API client and DSPy's model, with a provider prefix and the request settings."""
    learner = ELLMoPipelineLearner(model_id=model_id, base_url="http://localhost:8000/v1", max_tokens=99,
                                   temperature=0.3, request_timeout=7.0)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    learner.load()
    mock_openai.assert_called_once_with(api_key="anything", base_url="http://localhost:8000/v1", timeout=7.0)
    mock_dspy.assert_called_once_with(model=dspy_model, api_base="http://localhost:8000/v1", api_key="anything",
                                      temperature=0.3, max_tokens=99)
    with pytest.raises(EnvironmentError, match="No API key"):
        ELLMoPipelineLearner().load()
    learner.load(model_id="other")
    assert learner.model_id == "other"


def test_pipeline_steps_need_load_and_fit():
    """The model steps need load; step 4 needs trained classifiers."""
    learner = ELLMoPipelineLearner()
    with pytest.raises(RuntimeError, match="No trained relation classifiers"):
        learner.classify_relations(["a", "b"])
    with pytest.raises(RuntimeError, match="Call load"):
        learner.find_is_a({"id": "x", "context": "text", "found-types": ["a", "b"]})
    with pytest.raises(RuntimeError, match="Call load"):
        learner.extract_terms_and_types({"id": "x", "context": "text"})
    with pytest.raises(RuntimeError, match="Call load"):
        learner.predict([{"id": "x", "context": "text"}], task="ontology_construction", ontologizer=False)


@pytest.mark.parametrize("settings, message", [
    ({"relation_annotation_mode": "magic"}, "relation_annotation_mode"),
    ({"relation_pruning_mode": "loose"}, "relation_pruning_mode"),
    ({"prompt_templates": {"no_such_prompt": "x"}}, "Unknown prompt templates"),
    ({"prompt_templates": {"is_a_with_text": "{text} {extra}"}}, "unknown placeholders {extra}"),
    ({"prompt_templates": {"is_a_system": "{"}}, "not a valid template"),
])
def test_pipeline_settings_are_checked(settings, message):
    """Unknown modes, prompt names and placeholders are refused."""
    with pytest.raises(ValueError, match=message):
        ELLMoPipelineLearner(**settings)


def test_pipeline_custom_prompts_and_switches(pipeline_api, tmp_path):
    """Prompts can be replaced; steps 2 to 4 can be switched off; prompts without the text omit it."""
    learner = pipeline(tmp_path, prompt_templates={"is_a_without_text": "T:\n{types}",
                                                   "term_type_instructions": "Find {labels}."},
                       is_a_uses_text=False, instance_of_uses_text=False, predict_instance_of=False,
                       predict_non_taxonomic=False, term_type_chain_of_thought=False)
    assert learner.build_messages("is_a", {"context": "secret"}, types=["a", "b"])[1]["content"] == "T:\n- a\n- b"
    assert "secret" not in learner.build_messages("instance_of", {"context": "secret"})[1]["content"]
    assert "(empty)" in learner.build_messages("instance_of", {"context": "secret"})[1]["content"]
    with pytest.raises(KeyError):
        learner.build_messages("part_of", {"context": "x"})
    learner.fit(construction_train(), task="ontology_construction", ontologizer=False)
    assert learner.trained_relations == []
    predictions = learner.predict(construction_test()[:1], task="ontology_construction", ontologizer=False)
    assert {t[1] for t in predictions[0][TARGET]} <= {"is-a"}


def test_pipeline_without_non_taxonomic_triples_trains_nothing(pipeline_api, tmp_path):
    """Training records with only is-a and instance-of triples, or only other relations, train no classifier."""
    learner = pipeline(tmp_path, non_taxonomic_relations=["partOf"])
    learner.train_relation_classifiers(construction_train())
    assert learner.trained_relations == []
    assert learner.find_non_taxonomic([{"found-terms": ["a"]}]) == [[]]


@pytest.mark.parametrize("schema, settings", [
    ({"required_all": ["token_overlap"], "required_any": []}, {}),
    ({"required_all": [], "required_any": ["token_overlap"]}, {"relation_annotation_mode": "llm"}),
    ({"required_all": [], "required_any": ["token_jaccard"]}, {}),
    ({"required_all": [], "required_any": ["token_jaccard", "token_overlap"]}, {"relation_pruning_mode": "heuristic"}),
    ({"required_all": [], "required_any": ["token_jaccard"]}, {"relation_pruning_mode": "heuristic"}),
    ({"required_all": [], "required_any": []}, {"relation_pruning_mode": "heuristic", "relate_entity_to_itself": True}),
    ({"required_all": ["token_jaccard"], "required_any": [], "blocking": ["both_sides_obsolete"]},
     {"revise_schemas": False, "llm_term_enrichment": False, "max_pairs_per_relation": 5}),
])
def test_pipeline_relation_classifiers_with_every_pair_strategy(pipeline_api, tmp_path, schema, settings):
    """Step 4 works whichever way its schemas pick entity pairs: by index, by all pairs or heuristically."""
    pipeline_api.return_value.chat.completions.create.side_effect = pipeline_chat_for({**SCHEMA, **schema})
    learner = pipeline(tmp_path, **settings)
    learner.train_relation_classifiers(construction_train())
    assert sorted(learner.trained_relations) == ["disjointWith", "seeAlso"]
    triples = learner.classify_relations(TYPES + ["sweet corn", "Maize"])
    assert all(t[1] in {"disjointWith", "seeAlso"} and t[0] in TYPES + ["Maize"] for t in triples)


def test_pipeline_relation_workers_classify_in_other_processes(pipeline_api, tmp_path):
    """With relation_workers > 1, pairs are checked in worker processes, with the same result."""
    one = pipeline(tmp_path / "one")
    one.train_relation_classifiers(construction_train())
    many = pipeline(tmp_path / "many", relation_workers=2, relation_batch_size=7)
    many.train_relation_classifiers(construction_train())
    assert sorted(map(tuple, many.classify_relations(TYPES))) == sorted(map(tuple, one.classify_relations(TYPES)))


def test_pipeline_verbose_prints_training_progress(pipeline_api, tmp_path, capsys):
    """verbose shows step 4's messages; otherwise they are hidden."""
    pipeline(tmp_path / "quiet").train_relation_classifiers(construction_train())
    assert capsys.readouterr().out == ""
    pipeline(tmp_path / "loud", verbose=True).train_relation_classifiers(construction_train())
    assert capsys.readouterr().out


def test_pipeline_unreadable_training_answers(pipeline_api, tmp_path):
    """Unreadable descriptions and guesses fall back to empty ones; unreadable schemas stop the training."""
    schema_chat = pipeline_chat_for(SCHEMA)

    def chat(**request):
        system = request["messages"][0]["content"]
        return schema_chat(**request) if "schema" in system else chat_response("not json")

    pipeline_api.return_value.chat.completions.create.side_effect = chat
    learner = pipeline(tmp_path)
    learner.train_relation_classifiers(construction_train())
    assert sorted(learner.trained_relations) == ["disjointWith", "seeAlso"]
    pipeline_api.return_value.chat.completions.create.side_effect = lambda **request: chat_response("not json")
    with pytest.raises(ValueError, match="Failed to parse evidence schema"):
        pipeline(tmp_path / "broken", max_schema_generation_retries=1).train_relation_classifiers(
            construction_train())


def test_pipeline_uses_a_temporary_folder_without_work_dir(pipeline_api):
    """Without work_dir, step 4 writes to a new temporary folder."""
    learner = ELLMoPipelineLearner(api_key="test-key", logistic_regression_max_iterations=200)
    learner.load()
    learner.train_relation_classifiers(construction_train())
    assert learner.work_dir and "ellmo_" in learner.work_dir


@pytest.mark.parametrize("cls", [ELLMoHybridLearner, ELLMoPipelineLearner])
def test_get_config_has_no_api_key(cls):
    """get_config returns every setting except the API key, and builds the same learner again."""
    config = cls(api_key="secret").get_config()
    assert "api_key" not in config
    assert cls(**config).get_config() == config


def test_docstring_examples():
    """The examples in the docstrings give the results they show."""
    assert doctest.testmod(ellmo).failed == 0
