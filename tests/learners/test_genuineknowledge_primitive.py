import numpy as np
import pytest
from ontolearner.learner.primitive import GenuineKnowledgePrimitiveLearner

@pytest.fixture
def responses():
    """Fake LLM answers per role, so the tests run offline."""
    return {
        "domain": '{"domain": "FoodAndAgriculture"}',
        "expansion_domain": '{"domain": "EngineeringAndIndustry"}',
        "construction": '[["White Wine", "is-a", "Wine"], ["White Wine", "has part", "Grape"]]',
        "gen1": '[["bus", "is-a", "vehicle"]]',
        "gen2": '[["bus", "is-a", "vehicle"]]',
        "gen3": '[["bus", "is-a", "vehicle"]]',
    }

@pytest.fixture
def construction_train():
    """Labeled ontology construction records."""
    return [
        {"id": "1", "context": "Red wine is a wine. Red wine has part grape.", "primitive-ontology-triples": [["Red Wine", "is-a", "Wine"], ["Red Wine", "has part", "Grape"]]},
        {"id": "2", "context": "Cheddar is a cheese.", "primitive-ontology-triples": [["Cheddar", "is-a", "Cheese"]]},
    ]

@pytest.fixture
def construction_test():
    """Ontology construction records for prediction."""
    return [{"id": "3", "context": "White wine is a wine and has part grape."}]

@pytest.fixture
def expansion_train():
    """Labeled ontology expansion records."""
    return [
        {
            "id": "e1",
            "context": "A car has wheels. A car is a vehicle.",
            "terms": [],
            "types": ["car", "wheel", "vehicle"],
            "initial-primitive-ontology-triples": [],
            "extended-primitive-ontology-triples": [["car", "is-a", "vehicle"], ["car", "has part", "wheel"]],
        }
    ]

@pytest.fixture
def expansion_test():
    """Ontology expansion records for prediction."""
    return [{"id": "e2", "context": "A bus is a vehicle.", "terms": [], "types": ["bus", "vehicle"], "initial-primitive-ontology-triples": []}]

@pytest.fixture
def fake_completion(responses):
    """Completion function that answers each role from the fake responses."""
    return lambda role, model, messages, kwargs: responses.get(role, "[]")

def fake_embedding(texts):
    return [[1.0, float(len(text) % 5)] for text in texts]

@pytest.fixture
def learner(fake_completion):
    """Learner with fake completion and embedding functions."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=fake_completion, embedding_fn=fake_embedding, device="cpu")
    learner.load()
    return learner

def test_call_llm_and_encode_passages_use_custom_functions():
    """Custom completion and embedding functions are used and embeddings are normalized."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: "[]", embedding_fn=lambda texts: [[3, 4]] * len(texts))
    assert learner.call_llm("construction", [{"role": "user", "content": "Extract triples."}]) == "[]"
    assert np.allclose(learner.encode_passages(["A dog is an animal."]), [[0.6, 0.8]])

def test_call_llm_rejects_non_string_completion():
    """A completion function must return text."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: None)
    with pytest.raises(TypeError):
        learner.call_llm("construction", [{"role": "user", "content": "x"}])

def test_parse_triples_and_prompts():
    """Triples are parsed from JSON and prompts are chat messages."""
    learner = GenuineKnowledgePrimitiveLearner()
    assert learner.parse_triples('[ ["dog", "is-a", "animal"] ]') == [["dog", "is-a", "animal"]]
    assert [message["role"] for message in learner.build_construction_prompt("Dogs are animals.", [])] == ["system", "user"]
    item = {"context": "Dogs are animals.", "terms": [], "types": ["dog", "animal"]}
    assert [message["role"] for message in learner.build_expansion_prompt(item, [], "Biomedical")] == ["system", "user"]

def test_classify_domain_uses_provided_label():
    """A known domain label on the sample is used without calling the model."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: pytest.fail("model should not be called"))
    assert learner.classify_domain({"context": "A dog is an animal.", "domain": "Biomedical"}) == "Biomedical"

def test_build_relation_table_and_canonicalize_expansion_taxonomy():
    """Relation inventories are counted and taxonomy triples use the type spelling."""
    learner = GenuineKnowledgePrimitiveLearner()
    records = [{"primitive-ontology-triples": [["car", "has part", "wheel"]]}]
    assert learner.build_relation_table(records, min_relation_count=1)["non_tax"][0]["relation"] == "has part"
    item = {"types": ["Dog", "Animal"], "initial-primitive-ontology-triples": []}
    assert learner.canonicalize_expansion_taxonomy([["dog", "isa", "animal"]], item)[1] == [["Dog", "is-a", "Animal"]]

def test_construction_fit_predict(learner, construction_train, construction_test):
    """Run construction end-to-end and check the training spelling is reused."""
    learner.fit(construction_train, task="ontology_construction")
    examples = learner.retrieve_construction_examples(construction_test[0], "FoodAndAgriculture")
    assert examples and all("context" in example for example in examples)
    assert learner.canonicalize_construction_surfaces([["red wine", "is-a", "wine"]]) == [["Red Wine", "is-a", "Wine"]]
    predictions = learner.predict(construction_test, task="ontology_construction")
    assert predictions[0]["id"] == "3"
    assert ["white wine", "is-a", "Wine"] in predictions[0]["primitive-ontology-triples"]

def test_expansion_fit_predict(learner, expansion_train, expansion_test):
    """Run expansion end-to-end with the three-model ensemble."""
    learner.fit(expansion_train, task="ontology_expansion")
    assert learner.retrieve_expansion_examples(expansion_test[0], "EngineeringAndIndustry")
    predictions = learner.predict(expansion_test, task="ontology_expansion")
    assert predictions == [{"id": "e2", "extended-primitive-ontology-triples": [["bus", "is-a", "vehicle"]]}]

def test_resolve_expansion_debate_and_scoring():
    """Debate picks a candidate and relation scoring returns an integer score."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: "mammal")
    sample = {"context": "Dogs are mammals.", "types": ["dog", "mammal", "animal"]}
    assert learner.resolve_expansion_debate(sample, "dog", "is-a", ["mammal", "animal"], [], "Biomedical") == "mammal"
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '{"score": 9}')
    candidate = {"head": "car", "relation": "has part", "tail": "wheel"}
    assert learner.score_expansion_non_taxonomic_relation({"initial-primitive-ontology-triples": []}, candidate) == 9

def test_predict_requires_fit(learner, construction_test, expansion_test):
    """Prediction before fit should raise."""
    with pytest.raises(RuntimeError):
        learner.predict(construction_test, task="ontology_construction")
    with pytest.raises(RuntimeError):
        learner.predict(expansion_test, task="ontology_expansion")

def test_fit_validates_records(learner, construction_train, construction_test):
    """Unlabeled or duplicated training records should raise."""
    with pytest.raises(KeyError):
        learner.fit(construction_test, task="ontology_construction")
    with pytest.raises(ValueError):
        learner.fit(construction_train + construction_train[:1], task="ontology_construction")

def test_load_sets_model_and_reads_domain_cache(tmp_path):
    """Load overrides the model and accepts an existing domain cache."""
    (tmp_path / "domains.json").write_text('{"key": "Biomedical"}', encoding="utf-8")
    learner = GenuineKnowledgePrimitiveLearner(cache_dir=str(tmp_path))
    learner.load(model_id="claude-opus-4-7")
    assert learner.model_id == "claude-opus-4-7"

def test_tasks_data_former_drops_gold_triples_for_prediction(expansion_train):
    """Prediction inputs keep only the fields the learner may read."""
    formatted = GenuineKnowledgePrimitiveLearner().tasks_data_former(expansion_train, task="ontology_expansion", test=True)
    assert "extended-primitive-ontology-triples" not in formatted[0]

def test_refine_construction_non_taxonomic_relations(learner, construction_train, construction_test):
    """Refinement keeps the prediction format and taxonomic triples."""
    learner.fit(construction_train, task="ontology_construction")
    predictions = [{"id": "3", "primitive-ontology-triples": [["White Wine", "is-a", "Wine"]]}]
    refined = learner.refine_construction_non_taxonomic_relations(construction_test, predictions)
    assert refined[0]["id"] == "3"
    assert ["White Wine", "is-a", "Wine"] in refined[0]["primitive-ontology-triples"]

def test_refine_construction_requires_fit(learner, construction_test):
    """Refinement before fit should raise."""
    with pytest.raises(RuntimeError):
        learner.refine_construction_non_taxonomic_relations(construction_test, [{"id": "3", "primitive-ontology-triples": []}])

def test_predict_expansion_term_typing_and_taxonomy():
    """The three-model ensemble returns triples within the record vocabulary."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '[["dog", "is-a", "mammal"]]')
    sample = {"context": "Dogs are mammals.", "terms": [], "types": ["dog", "mammal", "animal"], "initial-primitive-ontology-triples": []}
    assert learner.predict_expansion_term_typing_and_taxonomy(sample, "Biomedical", []) == [["dog", "is-a", "mammal"]]

def test_predict_expansion_non_taxonomic_relations_requires_fit(expansion_test):
    """Relation prediction before fit should raise."""
    with pytest.raises(RuntimeError):
        GenuineKnowledgePrimitiveLearner().predict_expansion_non_taxonomic_relations(expansion_test[0])

def test_predict_expansion_non_taxonomic_relations(responses, expansion_train):
    """Relations seen in training are proposed between the record's types."""
    responses["non_tax"] = '{"score": 9}'
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda role, *args: responses.get(role, "[]"), embedding_fn=fake_embedding)
    learner.fit(expansion_train, task="ontology_expansion")
    sample = {"context": "A car has wheels.", "terms": [], "types": ["car", "wheel"], "initial-primitive-ontology-triples": []}
    assert learner.predict_expansion_non_taxonomic_relations(sample) == [["car", "has part", "wheel"]]

def test_score_expansion_class_abstractness():
    """Abstractness scoring returns the model's integer score."""
    learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '{"score": 9}')
    candidate = {"key": "agent", "surface": "agent", "relation": "is defined by"}
    assert learner.score_expansion_class_abstractness({"initial-primitive-ontology-triples": []}, candidate) == 9
