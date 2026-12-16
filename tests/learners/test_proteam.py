from unittest.mock import MagicMock, patch
import numpy as np
import pytest
import torch
from ontolearner.learner.primitive import ProTeamPrimitiveLearner

class FakeRetriever:
    """Deterministic stand-in for the sentence embedding model."""

    def encode(self, texts, **kwargs):
        vectors = np.array([[1.0, float(len(text) % 7), 0.5] for text in texts])
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

@pytest.fixture
def construction_train():
    """Labeled ontology construction records."""
    return [
        {"id": "c1", "context": "Cheddar cheese is a type of cheese.", "primitive-ontology-triples": [["cheddar cheese", "is-a", "cheese"]]},
        {"id": "c2", "context": "Brie is a kind of soft cheese.", "primitive-ontology-triples": [["brie", "is-a", "soft cheese"]]},
    ]

@pytest.fixture
def expansion_train():
    """Labeled ontology expansion records."""
    return [
        {
            "id": "e1",
            "context": "Gouda is a cheese.",
            "initial-primitive-ontology-triples": [["cheese", "is-a", "food"]],
            "terms": ["gouda"],
            "types": ["cheese"],
            "extended-primitive-ontology-triples": [["gouda", "instance-of", "cheese"]],
        }
    ]

@pytest.fixture
def expansion_test():
    """Ontology expansion records for prediction."""
    return [
        {
            "id": "e2",
            "context": "Feta is a cheese; olive is a fruit.",
            "initial-primitive-ontology-triples": [["cheese", "is-a", "food"]],
            "terms": ["feta", "olive"],
            "types": ["cheese", "fruit"],
            "extended-primitive-ontology-triples": [["feta", "instance-of", "cheese"]],
        }
    ]

@pytest.fixture
def learner(monkeypatch):
    """Learner with fake retriever and fake generation, so no model is loaded."""
    learner = ProTeamPrimitiveLearner(device="cpu", batch_size=2)
    learner.retriever = FakeRetriever()
    monkeypatch.setattr(learner, "generate_batch", lambda messages, max_new_tokens: ['[["Mozzarella", "is-a", "Cheese"], ["cheese", "is-a", "cheese"]]'] * len(messages))
    return learner

def test_parse_triples_handles_json_and_free_text():
    """Ensure JSON, embedded JSON and quoted triples are parsed and cleaned."""
    learner = ProTeamPrimitiveLearner(device="cpu")
    assert learner.parse_triples('[["A", "is-a", "B"]]') == [["a", "is-a", "b"]]
    assert learner.parse_triples('Answer: [["A", "is-a", "B"]] done') == [["a", "is-a", "b"]]
    assert learner.parse_triples('"A", "is-a", "B"\nno triple here') == [["a", "is-a", "b"]]
    # Self-referencing hierarchy triples are dropped.
    assert learner.parse_triples('[["A", "is-a", "A"]]') == []

def test_predict_term_typings_and_filter_expansion_triples(expansion_test):
    """Check contextual term typing and vocabulary-constrained filtering."""
    learner = ProTeamPrimitiveLearner(device="cpu")
    sample = expansion_test[0]
    assert learner.predict_term_typings(sample) == [["feta", "instance-of", "cheese"], ["olive", "instance-of", "fruit"]]
    triples = [["cheese", "is-a", "food"], ["feta", "instance-of", "cheese"], ["feta", "instance-of", "cheese"], ["x", "is-a", "y"]]
    assert learner.filter_expansion_triples(triples, sample) == [["feta", "instance-of", "cheese"]]

def test_build_prompts_include_examples(construction_train, expansion_train, expansion_test):
    """Ensure prompts contain the system prompt, examples and the target document."""
    learner = ProTeamPrimitiveLearner(device="cpu")
    messages = learner.build_construction_prompt({"context": "Target text."}, construction_train[:1])
    assert messages[0] == {"role": "system", "content": learner.construction_prompt}
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert messages[-1]["content"].endswith("Target text.")
    messages = learner.build_expansion_prompt(expansion_test[0], expansion_train)
    assert "NEW TERMS TO TYPE" in messages[-1]["content"]

def test_retrieve_examples_requires_fit(construction_train):
    """Retrieval before fit should raise."""
    learner = ProTeamPrimitiveLearner(device="cpu")
    with pytest.raises(RuntimeError):
        learner.retrieve_examples(construction_train, "ontology_construction")

def test_generate_batch_requires_load():
    """Generation before load should raise."""
    with pytest.raises(RuntimeError):
        ProTeamPrimitiveLearner(device="cpu").generate_batch([[{"role": "user", "content": "x"}]], 10)

def test_construction_fit_predict(learner, construction_train):
    """Run construction end-to-end and check the prediction format."""
    learner.fit(construction_train, task="ontology_construction")
    assert len(learner.retrieve_examples(construction_train[:1], "ontology_construction")[0]) == 2
    predictions = learner.predict(construction_train, task="ontology_construction")
    assert [prediction["id"] for prediction in predictions] == ["c1", "c2"]
    assert predictions[0]["primitive-ontology-triples"] == [["mozzarella", "is-a", "cheese"]]

def test_expansion_fit_predict(learner, expansion_train, expansion_test):
    """Run expansion end-to-end and check that model and typing triples are merged and filtered."""
    learner.fit(expansion_train, task="ontology_expansion")
    predictions = learner.predict(expansion_test, task="ontology_expansion")
    assert predictions[0]["id"] == "e2"
    triples = predictions[0]["extended-primitive-ontology-triples"]
    assert ["feta", "instance-of", "cheese"] in triples
    assert ["cheese", "is-a", "food"] not in triples

def test_invalid_task_raises(learner, construction_train):
    """Unknown task names should raise a ValueError."""
    with pytest.raises(ValueError):
        learner.fit(construction_train, task="term-typing")

def test_load_with_mocked_models():
    """Load sets the tokenizer, model and retriever without downloading weights."""
    module_path = "ontolearner.learner.primitive.proteam"
    with patch(f"{module_path}.AutoTokenizer") as mock_tokenizer, patch(f"{module_path}.AutoModelForCausalLM") as mock_model, patch(f"{module_path}.SentenceTransformer") as mock_retriever:
        mock_tokenizer.from_pretrained.return_value = MagicMock(pad_token=None, eos_token="</s>")
        learner = ProTeamPrimitiveLearner(device="cpu")
        learner.load(model_id="test-model", retriever_id="test-retriever")
    assert learner.model_id == "test-model" and learner.retriever_model_id == "test-retriever"
    assert learner.tokenizer.pad_token == "</s>"
    assert learner.model is mock_model.from_pretrained.return_value
    assert learner.retriever is mock_retriever.return_value

def test_generate_batch_with_mocked_model():
    """Generation decodes only the new tokens, in input order."""
    learner = ProTeamPrimitiveLearner(device="cpu", batch_size=1)
    learner.tokenizer = MagicMock()
    learner.tokenizer.return_value.to.return_value = {"input_ids": torch.zeros((1, 3), dtype=torch.long)}
    learner.tokenizer.decode.return_value = ' [["a", "is-a", "b"]] '
    learner.model = MagicMock()
    learner.model.generate.return_value = torch.zeros((1, 5), dtype=torch.long)
    responses = learner.generate_batch([[{"role": "user", "content": "x"}], [{"role": "user", "content": "y"}]], 10)
    assert responses == ['[["a", "is-a", "b"]]', '[["a", "is-a", "b"]]']
    assert learner.model.generate.call_count == 2

def test_tasks_data_former_drops_gold_triples_for_prediction(expansion_test):
    """Prediction inputs keep only the fields the learner may read."""
    learner = ProTeamPrimitiveLearner(device="cpu")
    formatted = learner.tasks_data_former(expansion_test, task="ontology_expansion", test=True)
    assert "extended-primitive-ontology-triples" not in formatted[0]
    assert formatted[0]["terms"] == ["feta", "olive"]
    assert learner.tasks_ground_truth_former(expansion_test, task="ontology_expansion")[0]["id"] == "e2"
