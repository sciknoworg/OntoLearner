import json
from unittest.mock import patch
import pytest
from ontolearner.learner.primitive import BigDipperAIPrimitiveLearner

class FakeGenerator:
    """Stand-in for the model wrapper that returns a fixed JSON answer."""

    def __init__(self, response):
        self.response = response
        self.calls = 0

    def generate(self, item, max_new_tokens=None):
        self.calls += 1
        return self.response

@pytest.fixture
def train():
    """Labeled training records."""
    return [
        {"id": "c1", "context": "A dog is an animal. A cat is an animal.", "primitive-ontology-triples": [["dog", "is-a", "animal"], ["cat", "is-a", "animal"]]},
        {"id": "c2", "context": "A rose is a flower.", "primitive-ontology-triples": [["rose", "is-a", "flower"]]},
    ]

@pytest.fixture
def test():
    """Unlabeled records for prediction."""
    return [{"id": "t1", "context": "A wolf is an animal."}, {"id": "t2", "context": "A tulip is a flower."}]

@pytest.fixture
def learner():
    """Learner prepared on CPU without adapter training or model loading."""
    learner = BigDipperAIPrimitiveLearner(device="cpu", train_adapter=False)
    learner.generator = FakeGenerator('{"primitive-ontology-triples": [["wolf", "is-a", "animal"]]}')
    return learner

def test_build_construction_prompt_contains_context():
    """The prompt is a JSON payload with the document and allowed relations."""
    learner = BigDipperAIPrimitiveLearner()
    payload = json.loads(learner.build_construction_prompt({"id": "1", "context": "A dog is an animal."}))
    assert payload["context"] == "A dog is an animal."
    assert payload["allowed_relations"] == learner.allowed_relations

def test_parse_model_output_valid_and_truncated():
    """Valid JSON is parsed and truncated JSON is salvaged or reported."""
    learner = BigDipperAIPrimitiveLearner()
    result = learner.parse_model_output('[["Dog", "is-a", "Animal"]]')
    assert [row.triple for row in result.rows] == [("Dog", "is-a", "Animal")]
    assert result.hard_error == ""
    truncated = learner.parse_model_output('{"primitive-ontology-triples": [["dog", "is-a", "animal"], ["cat", "is-')
    assert ("dog", "is-a", "animal") in [row.triple for row in truncated.rows]
    assert learner.parse_model_output("no json here").rows == []

def test_validate_predictions():
    """Well-formed predictions pass and malformed ones are reported."""
    learner = BigDipperAIPrimitiveLearner()
    good = [{"id": "1", "primitive-ontology-triples": [["dog", "is-a", "animal"]]}]
    assert learner.validate_predictions(good, expected_ids=["1"]) == []
    assert learner.validate_predictions("not a list") == ["payload is not a list"]
    bad = [{"id": "1", "primitive-ontology-triples": [["dog", "unknown-relation", "animal"]]}]
    assert learner.validate_predictions(bad, expected_ids=["1", "2"])

def test_build_graph_index_and_expansion_supervision():
    """Training triples are indexed and expansion records become training rows."""
    learner = BigDipperAIPrimitiveLearner()
    index = learner.build_graph_index([{"primitive-ontology-triples": [["dog", "is-a", "animal"]]}])
    assert index["triple_counts"] == [{"subject": "dog", "relation": "is-a", "object": "animal", "count": 1}]
    sample = {"id": "1", "context": "A dog is an animal.", "initial-primitive-ontology-triples": [], "extended-primitive-ontology-triples": [["dog", "is-a", "animal"]]}
    rows, metadata = learner.prepare_expansion_supervision([sample])
    assert json.loads(rows[0]["target_json"]) == {"primitive-ontology-triples": [["dog", "is-a", "animal"]]}
    assert isinstance(metadata, dict)

def test_fuse_candidates_keeps_model_triples():
    """Model triples supported by the text survive fusion."""
    learner = BigDipperAIPrimitiveLearner()
    rows = learner.parse_model_output('[["dog", "is-a", "animal"]]').rows
    triples, diagnostics = learner.fuse_candidates({"id": "1", "context": "A dog is an animal."}, rows)
    assert ("dog", "is-a", "animal") in [tuple(triple) for triple in triples]
    assert isinstance(diagnostics, list)

def test_fit_predict_construction(learner, train, test):
    """Run construction end-to-end with a fake generator and check the format."""
    learner.fit(train, task="ontology_construction")
    assert learner.graph_index["indexed_items"] == 2
    predictions = learner.predict(test, task="ontology_construction")
    assert [prediction["id"] for prediction in predictions] == ["t1", "t2"]
    assert ["wolf", "is-a", "animal"] in predictions[0]["primitive-ontology-triples"]
    assert learner.validate_predictions(predictions, expected_ids=["t1", "t2"]) == []

def test_predict_requires_fit_and_load(test):
    """Prediction without a model or without training should raise."""
    learner = BigDipperAIPrimitiveLearner(device="cpu", train_adapter=False)
    with pytest.raises(RuntimeError):
        learner.predict(test, task="ontology_construction")
    learner.generator = FakeGenerator("[]")
    with pytest.raises(RuntimeError):
        learner.predict(test, task="ontology_construction")

def test_fit_rejects_unlabeled_records_and_cpu_adapter_training(train, test):
    """Training needs gold triples, and adapter training needs CUDA."""
    with pytest.raises(ValueError):
        BigDipperAIPrimitiveLearner(device="cpu", train_adapter=False).fit(test, task="ontology_construction")
    with pytest.raises(RuntimeError):
        BigDipperAIPrimitiveLearner(device="cpu", train_adapter=True).fit(train, task="ontology_construction")

def test_expansion_is_not_supported(learner, train):
    """Expansion is not implemented by this learner."""
    with pytest.raises(NotImplementedError):
        learner.fit(train, task="ontology_expansion")

def test_load_with_mocked_generator():
    """Load builds the base model wrapper when adapter training is off."""
    with patch.object(BigDipperAIPrimitiveLearner, "_BaseGenerator") as mock_generator:
        learner = BigDipperAIPrimitiveLearner(device="cpu", train_adapter=False)
        learner.load(model_id="test-model")
    assert learner.model_id == "test-model"
    assert learner.generator is mock_generator.return_value

def test_build_graph_completion_candidates():
    """Self-edges seen in training are recovered for entities in the text."""
    learner = BigDipperAIPrimitiveLearner()
    index = learner.build_graph_index([{"primitive-ontology-triples": [["water", "instance-of", "water"]]}])
    rows = learner.build_graph_completion_candidates({"context": "water"}, index, [])
    assert [row.triple for row in rows] == [("water", "instance-of", "water")]

def test_tasks_data_former_drops_gold_triples_for_prediction(train):
    """Prediction inputs keep only the fields the learner may read."""
    learner = BigDipperAIPrimitiveLearner()
    formatted = learner.tasks_data_former(train, task="ontology_construction", test=True)
    assert formatted == [{"id": "c1", "context": train[0]["context"]}, {"id": "c2", "context": train[1]["context"]}]
