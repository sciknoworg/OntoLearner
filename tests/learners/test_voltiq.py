from collections import Counter
import pytest
from ontolearner.learner.primitive import VoltIQPrimitiveLearner

class FakeGenerator:
    """Stand-in for the Ollama backend that returns a fixed JSON answer."""

    def generate(self, system, user):
        return '{"triples": [["Cat", "subclass of", "Animal"], ["Unicorn", "is-a", "Animal"]]}'

class FailingGenerator:
    """Backend that always fails, to test the retry limit."""

    def generate(self, system, user):
        raise ConnectionError("backend down")

@pytest.fixture
def construction_test():
    """Ontology construction records for prediction."""
    return [{"id": "c1", "context": "A cat is an animal."}, {"id": "c2", "context": "Cat and animal are related."}]

@pytest.fixture
def expansion_train():
    """Labeled ontology expansion records."""
    return [
        {
            "id": "e1",
            "context": "Cat is a subclass of animal.",
            "terms": ["tom"],
            "types": ["cat", "animal"],
            "initial-primitive-ontology-triples": [],
            "extended-primitive-ontology-triples": [["cat", "is-a", "animal"], ["tom", "instance-of", "cat"]],
        }
    ]

@pytest.fixture
def expansion_test():
    """Ontology expansion records for prediction."""
    return [
        {
            "id": "e2",
            "context": "Red apple is a kind of apple.",
            "terms": ["red apple"],
            "types": ["apple", "fruit"],
            "initial-primitive-ontology-triples": [["apple", "is-a", "fruit"]],
        }
    ]

@pytest.fixture
def cl_obo():
    """Minimal cell ontology OBO file, so ontology lookup runs without downloads."""
    return """format-version: 1.2

[Term]
id: CL:0000540
name: neuron
is_a: CL:0000000

[Term]
id: CL:0000000
name: cell
"""

@pytest.fixture
def fake_index():
    """Ontology index with one parent link, so lookup runs without downloads."""
    return {"name_to_ids": {"apple": ["FOODON:1"]}, "id_to_labels": {"FOODON:2": ["fruit"]}, "id_to_parents": {"FOODON:1": ["FOODON:2"]}}

def test_unknown_expansion_method_raises():
    """The constructor rejects strategies that do not exist."""
    with pytest.raises(ValueError):
        VoltIQPrimitiveLearner(expansion_method="does_not_exist")

def test_load_sets_model_and_generator():
    """Load overrides the model name and backend."""
    learner = VoltIQPrimitiveLearner()
    generator = FakeGenerator()
    learner.load(model_id="qwen2.5:1.5b", generator=generator)
    assert learner.model_id == "qwen2.5:1.5b"
    assert learner.generator is generator

def test_parse_and_filter_construction_triples():
    """Triples are parsed from JSON, relations normalized and unsupported entities dropped."""
    learner = VoltIQPrimitiveLearner()
    assert learner.parse_triples('{"triples": [["Cat", "is-a", "Animal"]]}') == [["Cat", "is-a", "Animal"]]
    assert learner.filter_construction_triples([["Cat", "subclass of", "Animal"]], "Cat is an Animal.") == [["Cat", "is-a", "Animal"]]
    assert learner.filter_construction_triples([["Unicorn", "is-a", "Animal"]], "Cat is an Animal.") == []

def test_build_construction_prompt():
    """A custom prompt template is filled with the document."""
    learner = VoltIQPrimitiveLearner(construction_prompt="Text: {context}")
    assert learner.build_construction_prompt("Cats are animals.") == "Text: Cats are animals."

def test_extract_triples_retries_then_raises(monkeypatch):
    """Extraction raises after all attempts fail."""
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    learner = VoltIQPrimitiveLearner(generator=FailingGenerator())
    with pytest.raises(RuntimeError):
        learner.extract_triples("A cat is an animal.", max_retries=2)

def test_construction_fit_predict(construction_test):
    """Run construction end-to-end with a fake backend and check the format and order."""
    learner = VoltIQPrimitiveLearner(generator=FakeGenerator(), workers=2)
    assert learner.fit(construction_test, task="ontology_construction") is None
    predictions = learner.predict(construction_test, task="ontology_construction")
    assert [prediction["id"] for prediction in predictions] == ["c1", "c2"]
    assert predictions[0]["primitive-ontology-triples"] == [["Cat", "is-a", "Animal"]]

def test_expansion_helpers(expansion_train):
    """Rule-based and memory-based expansion helpers return the expected triples."""
    learner = VoltIQPrimitiveLearner()
    assert learner.extract_context_triples("Cat is a subclass of animal.", terms=["cat"], types=["animal"], initial_triples=[]) == [["cat", "is-a", "animal"]]
    assert learner.predict_type_extensions("", ["red apple", "apple"], []) == [["red apple", "is-a", "apple"]]
    assert learner.predict_term_typings(["red apple"], ["apple"], "") == [["red apple", "instance-of", "apple"]]
    counts, parents = learner.build_parent_statistics(expansion_train)
    assert counts["animal"] == 1 and parents["cat"] == "animal"
    memory = learner.build_relation_memory(expansion_train)
    assert memory[("cat", "is-a")]["animal"] == 1
    assert learner.predict_memorized_type_extensions(types=["apple", "red apple"], relation_memory={}, parent_counts=Counter(), score_threshold=5.0) == [["red apple", "is-a", "apple"]]
    assert learner.predict_memorized_term_typings(terms=["red apple"], types=["apple"], relation_memory={}) == [["red apple", "instance-of", "apple"]]
    triples = [["Cat", "is-a", "Animal"], ["Dog", "is-a", "Animal"]]
    assert learner.filter_expansion_triples(triples, [["cat", "is-a", "animal"]]) == [["dog", "is-a", "animal"]]

def test_predict_ontology_edges_with_index(fake_index):
    """Subclass edges are read from an external ontology index."""
    learner = VoltIQPrimitiveLearner()
    assert learner.predict_ontology_edges({"terms": [], "types": ["apple", "fruit"]}, fake_index) == [["apple", "is-a", "fruit"]]

@pytest.mark.parametrize("method", ["constrained_lex", "context_rules", "type_link", "hybrid_expansion", "memorized_lexical", "memorized_lexical_strict"])
def test_predict_expansion_offline_methods(method, expansion_train, expansion_test):
    """Every offline strategy returns one well-formed prediction per record."""
    learner = VoltIQPrimitiveLearner()
    predictions = learner.predict_expansion(expansion_test, train_records=expansion_train, method=method)
    assert [prediction["id"] for prediction in predictions] == ["e2"]
    for triple in predictions[0]["extended-primitive-ontology-triples"]:
        assert len(triple) == 3
        assert triple != ["apple", "is-a", "fruit"]

def test_expansion_fit_predict_default_method(monkeypatch, expansion_train, expansion_test, fake_index):
    """Run the default ontology lookup strategy end-to-end with a fake index instead of downloads."""
    learner = VoltIQPrimitiveLearner()
    monkeypatch.setattr(learner, "build_ontology_index", lambda records, source_keys=None, include_foodon_owl=False: fake_index)
    learner.fit(expansion_train, task="ontology_expansion")
    predictions = learner.predict(expansion_test, task="ontology_expansion")
    triples = predictions[0]["extended-primitive-ontology-triples"]
    # The seed triple already exists, so only the new term typing remains.
    assert ["apple", "is-a", "fruit"] not in triples
    assert ["red apple", "instance-of", "apple"] in triples

def test_expansion_predict_requires_fit(expansion_test):
    """Prediction before fit should raise."""
    with pytest.raises(RuntimeError):
        VoltIQPrimitiveLearner(expansion_method="type_link").predict(expansion_test, task="ontology_expansion")

def test_expansion_fit_requires_gold_triples(expansion_test):
    """Training records without gold triples should raise."""
    with pytest.raises(KeyError):
        VoltIQPrimitiveLearner().fit(expansion_test, task="ontology_expansion")

def test_build_ontology_index_from_local_obo(tmp_path, cl_obo):
    """Labels and direct parents are indexed from a cached OBO file."""
    obo_dir = tmp_path / "obo_probe"
    obo_dir.mkdir()
    # The cache is only reused above 1000 bytes, so the file is padded with comments.
    (obo_dir / "cl.obo").write_text(cl_obo + "!" * 1100 + "\n", encoding="utf-8")
    learner = VoltIQPrimitiveLearner(cache_dir=tmp_path, obo_source_urls={"cl": "http://unused"})
    index = learner.build_ontology_index([{"terms": [], "types": ["cell", "neuron"]}], source_keys=("cl",))
    assert index["matched_label_count"] == 2
    assert learner.predict_ontology_edges({"terms": [], "types": ["cell", "neuron"]}, index) == [["neuron", "is-a", "cell"]]

def test_build_ontology_index_unknown_source():
    """Unknown ontology sources should raise."""
    with pytest.raises(ValueError):
        VoltIQPrimitiveLearner().build_ontology_index([], source_keys=("unknown",))

def test_tasks_data_former_drops_gold_triples_for_prediction(expansion_train):
    """Prediction inputs keep only the fields the learner may read."""
    formatted = VoltIQPrimitiveLearner().tasks_data_former(expansion_train, task="ontology_expansion", test=True)
    assert "extended-primitive-ontology-triples" not in formatted[0]
    assert formatted[0]["types"] == ["cat", "animal"]
