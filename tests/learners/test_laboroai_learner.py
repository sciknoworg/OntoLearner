import doctest
import hashlib

import numpy as np
import pytest
from unittest.mock import MagicMock, patch

from ontolearner.learner.primitive import LaboroAIPrimitiveLearner
from ontolearner.learner.primitive import laboroai

MODULE = "ontolearner.learner.primitive.laboroai"
SUBJECTS = ["kilogram", "metre", "second", "cheddar", "brie", "apple", "pear", "oak"]
PARENTS = ["mass unit", "length unit", "time unit", "cheese", "cheese", "fruit", "fruit", "tree"]


def make_record(index, with_answers=True):
    """One record in the challenge format; ``index`` picks its subject and parent."""
    subject, parent = SUBJECTS[index % len(SUBJECTS)], PARENTS[index % len(PARENTS)]
    record = {
        "id": f"doc-{index}",
        "context": f"Title: Note {index}\n\n Content: The {subject} is a {parent}. A {parent} is a kind of thing.",
        "terms": [subject],
        "types": [parent, "thing"],
        "initial-primitive-ontology-triples": [[parent, "is-a", "thing"]],
    }
    if with_answers:
        record["primitive-ontology-triples"] = [[subject, "is-a", parent], [parent, "is-a", "thing"]]
        record["extended-primitive-ontology-triples"] = [[subject, "is-a", parent]]
    return record


def messy_answer(prompt):
    """A model answer for the prompt's text: good triples mixed with lines that cleaning must fix or drop."""
    text = prompt.rsplit("Text: ", 1)[-1]
    subject = text.split("The ", 1)[1].split(" is a ", 1)[0]
    parent = text.split(" is a ", 1)[1].split(".", 1)[0]
    return "\n".join([
        f"1. {subject.title()}\tis-a\t{parent}",
        f"- {parent}\tis-a\tthing",
        f"{subject}\tis-a\t{subject}",
        "Sure, here are the triples:",
        f"{parent}\tdisjoint with\tperson",
        f"{subject}\tlikes\t{parent}",
    ])


def chat_response(text):
    """An OpenAI chat completion with one answer."""
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text))])


def bag_of_words(texts, dimension=32):
    """Unit vectors that are close for texts that share words."""
    rows = []
    for text in texts:
        vector = np.zeros(dimension)
        for word in text.lower().split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % dimension] += 1.0
        rows.append(vector / (np.linalg.norm(vector) or 1.0))
    return np.array(rows)


@pytest.fixture
def mock_openai():
    """Patch the OpenAI client: every request gets ``messy_answer`` for its prompt."""
    with patch(f"{MODULE}.OpenAI") as mock_client:
        mock_client.return_value.chat.completions.create.side_effect = (
            lambda **request: chat_response(messy_answer(request["messages"][-1]["content"])))
        yield mock_client


@pytest.fixture
def mock_sentence_transformer():
    """Patch SentenceTransformer: bag-of-words embeddings, and an OSError for a model called ``missing``."""
    with patch(f"{MODULE}.SentenceTransformer") as mock_model:
        def load(model_id, device=None):
            if model_id == "missing":
                raise OSError("model not found")
            model = MagicMock()
            model.encode.side_effect = lambda texts, normalize_embeddings=True: bag_of_words(texts)
            return model

        mock_model.side_effect = load
        yield mock_model


@pytest.fixture
def learner(mock_openai):
    """A loaded learner that finds examples by shared words only, with two examples per prompt."""
    learner = LaboroAIPrimitiveLearner(model_id="test-model", api_key="test-key", k=2, use_dense=False)
    learner.load()
    return learner


def prompts_sent(mock_openai):
    """The prompts that the patched client received, in order."""
    return [call.kwargs["messages"][-1]["content"]
            for call in mock_openai.return_value.chat.completions.create.call_args_list]


@pytest.mark.parametrize("settings, message", [
    ({"k": 0}, "k must be at least 1"),
    ({"predicates": []}, "predicates must not be empty"),
    ({"predicates": ["is-a"], "symmetric_predicates": ["disjoint with"]}, "must be among predicates"),
    ({"prompt_template": "no context placeholder"}, "must contain {context}"),
    ({"prompt_template": "{context} {unknown}"}, "unknown placeholders {unknown}"),
    ({"prompt_template": "{context} {"}, "not a valid template"),
    ({"candidate_terms_block": "no terms"}, "candidate_terms_block must contain {terms}"),
    ({"examples_block": "none"}, "examples_block must contain {examples}"),
    ({"example_format": "{context}"}, "example_format must contain {triples}"),
])
def test_settings_are_checked(settings, message):
    """Wrong settings are refused when the learner is created."""
    with pytest.raises(ValueError, match=message):
        LaboroAIPrimitiveLearner(**settings)


def test_default_symmetric_predicates_depend_on_the_predicates():
    """By default the symmetric relations are disjoint with and equivalent class, when they are predicates."""
    assert LaboroAIPrimitiveLearner().symmetric_predicates == {"disjoint with", "equivalent class"}
    assert LaboroAIPrimitiveLearner(predicates=["is-a", "disjoint with"]).symmetric_predicates == {"disjoint with"}
    assert LaboroAIPrimitiveLearner(predicates=["is-a"]).symmetric_predicates == set()


def test_get_config_has_no_api_key():
    """get_config returns every setting except the API key, and builds the same learner again."""
    config = LaboroAIPrimitiveLearner(api_key="secret", k=4, temperature=0.3).get_config()
    assert "api_key" not in config and config["k"] == 4 and config["temperature"] == 0.3
    assert config["symmetric_predicates"] == ["disjoint with", "equivalent class"]
    assert LaboroAIPrimitiveLearner(**config).get_config() == config


def test_load_creates_the_client(mock_openai):
    """load passes the key and address to the client; a model given to load replaces model_id."""
    learner = LaboroAIPrimitiveLearner(api_key="test-key", base_url="http://localhost:8000/v1")
    learner.load(model_id="other-model")
    mock_openai.assert_called_once_with(api_key="test-key", base_url="http://localhost:8000/v1")
    assert learner.model_id == "other-model" and learner.client is mock_openai.return_value


def test_load_uses_the_environment_and_google_for_gemini(mock_openai, monkeypatch):
    """Without api_key the environment variable is used; gemini models go to Google's API."""
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    LaboroAIPrimitiveLearner(model_id="gpt-5.4").load()
    LaboroAIPrimitiveLearner(model_id="gemini-2.5-flash").load()
    assert mock_openai.call_args_list[0].kwargs == {"api_key": "openai-key", "base_url": None}
    assert mock_openai.call_args_list[1].kwargs == {
        "api_key": "gemini-key", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/"}


@pytest.mark.parametrize("model_id, variable", [("gpt-5.4", "OPENAI_API_KEY"), ("gemini-2.5-flash", "GEMINI_API_KEY")])
def test_load_needs_an_api_key(monkeypatch, model_id, variable):
    """Without a key anywhere, load says which environment variable to set."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(EnvironmentError, match=variable):
        LaboroAIPrimitiveLearner(model_id=model_id).load()


def test_call_llm_sends_one_user_message(mock_openai):
    """call_llm sends the prompt with the learner's settings and returns the answer, or '' for an empty one."""
    learner = LaboroAIPrimitiveLearner(model_id="test-model", api_key="test-key", temperature=0.2,
                                       max_completion_tokens=50)
    learner.load()
    mock_openai.return_value.chat.completions.create.side_effect = [chat_response("hello"), chat_response(None)]
    assert learner.call_llm("Say hello.") == "hello"
    assert learner.call_llm("Say nothing.") == ""
    mock_openai.return_value.chat.completions.create.assert_any_call(
        model="test-model", messages=[{"role": "user", "content": "Say hello."}], temperature=0.2,
        max_completion_tokens=50)


def test_steps_need_fit_and_load(mock_openai):
    """The model needs load, and retrieve and predict need fit."""
    learner = LaboroAIPrimitiveLearner(api_key="test-key", use_dense=False)
    with pytest.raises(RuntimeError, match="Call load"):
        learner.call_llm("hello")
    with pytest.raises(RuntimeError, match="Call fit"):
        learner.retrieve("some text")
    with pytest.raises(RuntimeError, match="Call fit"):
        learner.predict([make_record(0, with_answers=False)], task="ontology_construction", ontologizer=False)
    learner.fit([make_record(i) for i in range(3)], task="ontology_construction", ontologizer=False)
    with pytest.raises(RuntimeError, match="Call load"):
        learner.predict([make_record(0, with_answers=False)], task="ontology_construction", ontologizer=False)


@pytest.mark.parametrize("task, records, message", [
    ("ontology_construction", [make_record(0, with_answers=False)], "primitive-ontology-triples"),
    ("ontology_expansion", [make_record(0, with_answers=False)], "extended-primitive-ontology-triples"),
    ("ontology_construction", [], "at least one labeled training record"),
])
def test_fit_needs_labeled_records(task, records, message):
    """fit needs at least one record, each with the triples of its task."""
    with pytest.raises(ValueError, match=message):
        LaboroAIPrimitiveLearner(api_key="test-key", use_dense=False).fit(records, task=task, ontologizer=False)


def test_construction_end_to_end(learner, mock_openai):
    """predict sends one prompt per record, with k examples, and cleans each answer."""
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    test = [make_record(i, with_answers=False) for i in (8, 9)]
    predictions = learner.predict(test, task="ontology_construction", ontologizer=False)
    prompts = prompts_sent(mock_openai)
    assert len(prompts) == 2
    assert prompts[0].count("Context: ") == 2 and "Candidate terms" not in prompts[0]
    assert [p["id"] for p in predictions] == ["doc-8", "doc-9"]
    assert predictions[0]["primitive-ontology-triples"] == [
        ["kilogram", "is-a", "mass unit"], ["mass unit", "is-a", "thing"],
        ["mass unit", "disjoint with", "person"], ["person", "disjoint with", "mass unit"]]


def test_predict_takes_one_record_and_the_default_ontologizer(learner):
    """A single record is predicted like a list of one; the default ontologizer keeps the input fields."""
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction")
    single = learner.predict(make_record(13), task="ontology_construction", ontologizer=False)
    listed = learner.predict([make_record(13)], task="ontology_construction")
    assert single == listed and single[0]["id"] == "doc-13"


def test_construction_uses_the_spellings_of_the_training_records(mock_openai):
    """Entities that differ only in spaces are spelled as in the training records."""
    train = [{"id": f"t{i}", "context": f"Wine note {i}: red wine is a wine.",
              "primitive-ontology-triples": [["red wine", "is-a", "wine"]]} for i in range(3)]
    mock_openai.return_value.chat.completions.create.side_effect = None
    mock_openai.return_value.chat.completions.create.return_value = chat_response("RedWine\tis-a\tWine")
    learner = LaboroAIPrimitiveLearner(api_key="test-key", use_dense=False, k=1)
    learner.load()
    learner.fit(train, task="ontology_construction", ontologizer=False)
    assert learner.gazetteer == {"redwine": "red wine", "wine": "wine"}
    prediction = learner.predict([{"id": "x", "context": "Red wine."}], task="ontology_construction",
                                 ontologizer=False)
    assert prediction == [{"id": "x", "primitive-ontology-triples": [["red wine", "is-a", "wine"]]}]


def test_expansion_end_to_end(learner, mock_openai):
    """Expansion prompts list the seed terms; seed triples and triples with new entities are removed."""
    learner.fit([make_record(i) for i in range(6)], task="ontology_expansion", ontologizer=False)
    predictions = learner.predict([make_record(8, with_answers=False)], task="ontology_expansion",
                                  ontologizer=False)
    assert "Candidate terms (from the seed ontology, use if relevant): kilogram, mass unit, thing" in prompts_sent(
        mock_openai)[0]
    assert predictions == [{"id": "doc-8", "extended-primitive-ontology-triples": [
        ["kilogram", "is-a", "mass unit"]]}]


def test_expansion_examples_show_the_whole_ontology(learner):
    """After an expansion fit, an example's triples are its seed triples plus the added ones, without repeats."""
    record = make_record(3)
    record["extended-primitive-ontology-triples"].append(["cheese", "is-a", "thing"])
    learner.fit([record], task="ontology_expansion", ontologizer=False)
    assert learner.retrieve("cheddar") == [{"context": record["context"], "primitive-ontology-triples": [
        ["cheese", "is-a", "thing"], ["cheddar", "is-a", "cheese"]]}]


def test_custom_field_names_are_used(mock_openai):
    """Training records and predictions use the field names given to the learner."""
    learner = LaboroAIPrimitiveLearner(api_key="test-key", use_dense=False, k=1, construction_target="gold",
                                       expansion_target="added", initial_key="seed")
    learner.load()
    train = [{"id": "a", "context": "The brie is a cheese.", "seed": [["cheese", "is-a", "thing"]],
              "added": [["brie", "is-a", "cheese"]]}]
    learner.fit(train, task="ontology_expansion", ontologizer=False)
    assert learner.retrieve("brie")[0]["gold"] == [["cheese", "is-a", "thing"], ["brie", "is-a", "cheese"]]
    test = {"id": "b", "context": "The cheddar is a cheese.", "terms": ["cheddar", "cheese"],
            "seed": [["cheese", "is-a", "thing"]]}
    assert learner.predict([test], task="ontology_expansion", ontologizer=False) == [
        {"id": "b", "added": [["cheddar", "is-a", "cheese"]]}]


def test_retrieve_returns_the_closest_training_records(learner):
    """retrieve ranks the training records by shared words and returns k of them."""
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    closest = learner.retrieve("The cheddar is a cheese.")
    assert len(closest) == 2
    assert {"cheddar", "brie"} & set(closest[0]["context"].split())
    assert set(closest[0]) == {"context", "primitive-ontology-triples"}


def test_retrieve_with_one_training_record(learner):
    """With a single example, retrieve returns it."""
    learner.fit([make_record(0)], task="ontology_construction", ontologizer=False)
    assert [example["context"] for example in learner.retrieve("anything")] == [make_record(0)["context"]]


def test_dense_retrieval_averages_both_rankings(mock_openai, mock_sentence_transformer):
    """With use_dense, the embedding model is loaded once and its ranking is used with BM25."""
    learner = LaboroAIPrimitiveLearner(api_key="test-key", k=2, use_dense=True, dense_model_id="tiny-model",
                                       device="cpu")
    learner.load()
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    assert learner.dense_active and learner.pool_embeddings.shape == (6, 32)
    mock_sentence_transformer.assert_called_once_with("tiny-model", device="cpu")
    assert "brie" in learner.retrieve("The brie is a cheese.")[0]["context"]
    prediction = learner.predict([make_record(10, with_answers=False)], task="ontology_construction",
                                 ontologizer=False)
    assert prediction[0]["id"] == "doc-10"


def test_dense_retrieval_falls_back_to_bm25(mock_sentence_transformer):
    """If the embedding model cannot be loaded, retrieval uses shared words alone."""
    learner = LaboroAIPrimitiveLearner(api_key="test-key", k=2, use_dense=True, dense_model_id="missing")
    learner.fit([make_record(i) for i in range(3)], task="ontology_construction", ontologizer=False)
    assert not learner.dense_active and learner.pool_embeddings is None
    assert len(learner.retrieve("The kilogram is a mass unit.")) == 2


def test_extract_triples_for_any_text(learner, mock_openai):
    """extract_triples works without fit (no examples) and with it (examples in the prompt)."""
    assert learner.extract_triples("The apple is a fruit.") == [
        ["apple", "is-a", "fruit"], ["fruit", "is-a", "thing"], ["fruit", "disjoint with", "person"],
        ["person", "disjoint with", "fruit"]]
    assert "Examples:" not in prompts_sent(mock_openai)[0]
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    assert ["apple", "is-a", "fruit"] in learner.extract_triples("The apple is a fruit.")
    assert "Examples:" in prompts_sent(mock_openai)[1]


def test_build_task_prompt_before_and_after_fit():
    """Before fit the prompt has no examples; after fit it shows k of them."""
    learner = LaboroAIPrimitiveLearner(use_dense=False, k=3)
    record = make_record(9, with_answers=False)
    assert "Examples:" not in learner.build_task_prompt(record, "ontology_construction")
    learner.fit([make_record(i) for i in range(6)], task="ontology_construction", ontologizer=False)
    prompt = learner.build_task_prompt(record, "ontology_construction")
    assert prompt.count("Context: ") == 3 and prompt.endswith(f"Text: {record['context']}\nTriples:")


def test_build_prompt_fills_every_placeholder():
    """build_prompt fills the relations, seed terms, examples and text; empty parts are left out."""
    learner = LaboroAIPrimitiveLearner(
        predicates=["is-a", "part_of"], prompt_template="{predicates}|{candidate_terms}|{examples}|{context}",
        candidate_terms_block="T={terms}", examples_block="E={examples}")
    assert learner.build_prompt("text", "ex", ["a", "b"]) == "  is-a\n  part_of|T=a, b|E=ex|text"
    assert learner.build_prompt("text", candidate_terms=[]) == "  is-a\n  part_of|||text"
    assert "{context}" not in LaboroAIPrimitiveLearner().build_prompt("{context} literal")[:-20]


def test_format_examples_uses_example_format():
    """Each example is shown with example_format, one tab-separated triple per line."""
    learner = LaboroAIPrimitiveLearner(example_format="<{context}>\n{triples}")
    examples = [{"context": "A", "primitive-ontology-triples": [["a", "is-a", "b"], ["b", "is-a", "c"]]},
                {"context": "B", "primitive-ontology-triples": []}]
    assert learner.format_examples(examples) == "<A>\na\tis-a\tb\nb\tis-a\tc\n\n<B>\n"


@pytest.mark.parametrize("raw, expected", [
    ("Cat\tis-a\tMammal", [["cat", "is-a", "mammal"]]),
    ("- cat\tis-a\tmammal\n* dog\tis-a\tmammal", [["cat", "is-a", "mammal"], ["dog", "is-a", "mammal"]]),
    ("2) wheel \t part_of \t car  ", [["wheel", "part_of", "car"]]),
    ("cat is-a mammal\ncat\tlikes\tfish\n\n", []),
])
def test_parse_triples(raw, expected):
    """Tab-separated lines are read after bullets and numbers; other lines and unknown relations are skipped."""
    assert LaboroAIPrimitiveLearner().parse_triples(raw) == expected


def test_postprocess_runs_every_cleaning_step():
    """postprocess tidies, respells, removes repeats, self is-a and cycles, and mirrors symmetric relations."""
    triples = [["Red_Wine.", "is-a", "Wine"], ["redwine", "is-a", "wine"], ["wine", "is-a", "wine"],
               ["wine", "is-a", "drink"], ["drink", "is-a", "red wine"], ["wine", "disjoint with", "beer"],
               ["beer", "disjoint with", "wine"], ["", "is-a", "x"], ["wine", "likes", "beer"]]
    assert LaboroAIPrimitiveLearner().postprocess(triples, gazetteer={"redwine": "red wine"}) == [
        ["red wine", "is-a", "wine"], ["drink", "is-a", "red wine"], ["wine", "disjoint with", "beer"],
        ["beer", "disjoint with", "wine"]]


def test_normalize_tidies_entities_and_drops_unusable_triples():
    """Entities are tidied; empty entities and unknown relations are dropped; relations are kept as they are."""
    triples = [["  Red__Wine;: ", "is-a", "WINE."], ["...", "is-a", "wine"], ["a", "likes", "b"],
               ["Wheel", "part_of", "Car"]]
    assert LaboroAIPrimitiveLearner().normalize(triples) == [["red wine", "is-a", "wine"], ["wheel", "part_of", "car"]]


def test_build_gazetteer_prefers_spaces_then_frequency_then_alphabet():
    """Spellings that differ only in spaces count as one; the preferred one has the most spaces."""
    examples = [{"primitive-ontology-triples": [["Ice_Cream", "is-a", "dessert"], ["icecream", "is-a", "dessert"],
                                                ["dessertwine", "is-a", "dessert wine"],
                                                ["ab c", "is-a", "a bc"], ["a bc", "is-a", "x"]]},
                {"other": []}]
    assert LaboroAIPrimitiveLearner().build_gazetteer(examples) == {
        "icecream": "ice cream", "dessert": "dessert", "dessertwine": "dessert wine", "abc": "a bc", "x": "x"}


def test_gazetteer_snap_leaves_unknown_entities():
    """Known entities are respelled; others stay as they are."""
    assert LaboroAIPrimitiveLearner().gazetteer_snap([["red wine", "is-a", "drink"]], {"redwine": "red-wine"}) == [
        ["red-wine", "is-a", "drink"]]


def test_dedupe_and_drop_self_isa():
    """Repeats are removed in order; only is-a triples with the same subject and object are dropped."""
    learner = LaboroAIPrimitiveLearner()
    assert learner.dedupe([["a", "is-a", "b"], ["a", "is-a", "b"], ["b", "is-a", "a"]]) == [
        ["a", "is-a", "b"], ["b", "is-a", "a"]]
    assert learner.drop_self_isa([["a", "is-a", "a"], ["a", "same as", "a"]]) == [["a", "same as", "a"]]


def test_break_cycles_removes_the_edge_with_the_last_subject():
    """From a three-step cycle, the is-a triple whose subject comes last alphabetically is removed."""
    triples = [["cat", "is-a", "pet"], ["pet", "is-a", "animal"], ["animal", "is-a", "cat"], ["dog", "is-a", "pet"],
               ["cat", "part_of", "home"]]
    assert LaboroAIPrimitiveLearner().break_cycles(triples) == [
        ["cat", "is-a", "pet"], ["animal", "is-a", "cat"], ["dog", "is-a", "pet"], ["cat", "part_of", "home"]]


def test_mirror_symmetric_adds_each_missing_reverse_once():
    """Reverses are added only for symmetric relations, and only when missing."""
    learner = LaboroAIPrimitiveLearner(predicates=["is-a", "same as"], symmetric_predicates=["same as"])
    triples = [["a", "same as", "b"], ["b", "same as", "a"], ["c", "same as", "d"], ["c", "same as", "d"],
               ["e", "is-a", "f"]]
    assert learner.mirror_symmetric(triples) == triples + [["d", "same as", "c"]]


def test_seed_terms_and_expansion_filters():
    """Seed terms come from terms, types and seed triples; the filters compare tidied entities."""
    learner = LaboroAIPrimitiveLearner()
    record = {"terms": ["Siamese_Cat", ""], "initial-primitive-ontology-triples": [["Cat", "is-a", "Pet"]]}
    assert learner.seed_terms(record) == ["cat", "pet", "siamese cat"]
    assert learner.seed_terms({}) == []
    predicted = [["cat", "is-a", "pet"], ["Siamese_Cat", "is-a", "cat"], ["cat", "is-a", "toy"]]
    assert learner.subtract_seed_triples(predicted, [["Cat.", "is-a", "Pet"]]) == predicted[1:]
    assert learner.filter_to_allowed_terms(predicted, learner.seed_terms(record)) == predicted[:2]


def test_docstring_examples():
    """The examples in the docstrings give the results they show."""
    assert doctest.testmod(laboroai).failed == 0
