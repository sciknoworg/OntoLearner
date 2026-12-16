import json
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
import pytest
from ontolearner.learner.primitive import LISTCortAIxFTPrimitiveLearner, LISTCortAIxPrimitiveLearner
from ontolearner.learner.term_typing import LISTCortAIxTermTypingLearner
from ontolearner.learner.text2onto import LISTCortAIxBaseLearner, LISTCortAIxText2OntoLearner

class FakeEmbedder:
    """Deterministic stand-in for the sentence embedding model."""

    def encode(self, texts, **kwargs):
        vectors = np.array([[1.0, float(len(text) % 3), 0.2] for text in texts])
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

class FakeClient:
    """OpenAI-compatible client that records requests and returns fixed JSON answers."""

    def __init__(self):
        self.requests = []
        # Taxonomy prompts get a pair label, every other prompt reads its own key.
        self.answer = {
            "terms": ["brie"],
            "types": ["cheese", "soft cheese"],
            "results": [{"term": "brie", "types": ["soft cheese"]}],
            "triples": [{"subject": "soft cheese", "relation": "made from", "object": "milk"}],
            "domain_description": "Food products such as cheeses.",
        }
        self.taxonomy_answer = {"results": [{"pair_index": 0, "relation_label": "TAXONOMIC_IS_A"}]}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        prompt = " ".join(message["content"] for message in request["messages"])
        answer = self.taxonomy_answer if "TAXONOMIC_IS_A" in prompt else self.answer
        message = SimpleNamespace(content=json.dumps(answer))
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])

class DummyTermTyping:
    def __init__(self, term, types):
        self.term = term
        self.types = types

class DummyData:
    """Dummy ontology-like object exposing term_typings for term typing."""

    def __init__(self, typings):
        self.term_typings = [DummyTermTyping(term, types) for term, types in typings]

@pytest.fixture
def text2onto_train():
    """Text2Onto training bundle with documents, terms and their types."""
    return {
        "documents": [
            {"id": "d1", "title": "Cheeses", "text": "Brie is a soft cheese."},
            {"id": "d2", "text": "Contents and index."},
            {"id": "d3", "text": "Cheddar is a hard cheese."},
        ],
        "terms2docs": {"brie": ["d1"], "cheddar": ["d3"]},
        "terms2types": {"brie": ["soft cheese"], "cheddar": ["hard cheese"]},
    }

@pytest.fixture
def text2onto_test():
    """Text2Onto documents for prediction."""
    return {"documents": [{"id": "t1", "title": "Cheese", "text": "Brie is a cheese from France."}]}

@pytest.fixture
def construction_train():
    """Labeled ontology construction records."""
    return [
        {"id": "d1", "context": "Brie is a soft cheese. Soft cheese is made from milk.", "primitive-ontology-triples": [["brie", "instance-of", "soft cheese"], ["soft cheese", "is-a", "cheese"], ["soft cheese", "made from", "milk"]]},
        {"id": "d2", "context": "Contents and index.", "primitive-ontology-triples": []},
        {"id": "d3", "context": "Cheddar is a hard cheese.", "primitive-ontology-triples": [["cheddar", "instance-of", "hard cheese"], ["hard cheese", "is-a", "cheese"]]},
    ]

@pytest.fixture
def construction_test():
    """Ontology construction records for prediction."""
    return [{"id": "t1", "context": "Brie is a soft cheese made from milk."}]

def build(learner_class, **kwargs):
    """Create a learner with a fake client and embedder, so no model or server is needed."""
    client = kwargs.pop("client", FakeClient())
    learner = learner_class(client=client, llm_profile="openai", workers=2, **kwargs)
    with patch("sentence_transformers.SentenceTransformer", return_value=FakeEmbedder()):
        learner.load()
    return learner

@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Skip retry waits."""
    monkeypatch.setattr("time.sleep", lambda seconds: None)

def test_parse_json_response_and_prepare_documents():
    """JSON is read from fenced or reasoning answers, and records become documents."""
    assert LISTCortAIxBaseLearner.parse_json_response('<think>...</think>```json\n{"terms": []}\n```') == {"terms": []}
    with pytest.raises(ValueError):
        LISTCortAIxBaseLearner.parse_json_response("no json here")
    assert LISTCortAIxBaseLearner.prepare_documents([{"id": 7, "context": "Title: A"}]) == [{"id": "7", "text": "Title: A"}]
    triples = [["brie", "instance-of", "cheese"], ["cheese", "is-a", "food"]]
    documents = LISTCortAIxBaseLearner.build_index_documents([{"id": "d1", "context": "...", "primitive-ontology-triples": triples}])
    assert "cheese" in documents[0]["types"]

def test_build_request_and_call_llm():
    """Requests follow the profile and answers come back from the client."""
    learner = build(LISTCortAIxText2OntoLearner)
    request = learner.build_request([{"role": "user", "content": "Hi"}], enable_thinking=False)
    assert request["model"] == learner.model_id and request["messages"][0]["content"] == "Hi"
    assert learner.call_llm_json([{"role": "user", "content": "Hi"}])["terms"] == ["brie"]

def test_call_llm_raises_after_failed_attempts():
    """A truncated answer on every attempt should raise."""
    client = FakeClient()
    client.chat.completions.create = lambda **request: SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None), finish_reason="length")])
    learner = build(LISTCortAIxText2OntoLearner, client=client, max_request_attempts=2)
    with pytest.raises(RuntimeError):
        learner.call_llm([{"role": "user", "content": "Hi"}])

def test_train_and_apply_gate():
    """The gate keeps documents that score above its threshold."""
    learner = build(LISTCortAIxText2OntoLearner)
    gate = learner.train_gate(["Brie is a cheese.", "Contents.", "Cheddar is a cheese.", "Index."], [1, 0, 1, 0], threshold=0.5)
    assert gate["threshold"] == 0.5
    kept = LISTCortAIxBaseLearner.apply_gate([{"id": "a", "text": "Brie is a cheese."}], gate)
    assert isinstance(kept, list)

def test_text2onto_helpers():
    """Training bundles become index documents and context sentences are found."""
    data = {"documents": [{"id": "d1", "text": "Brie is soft."}], "terms2docs": {"brie": ["d1"]}, "terms2types": {"brie": ["cheese"]}}
    assert LISTCortAIxText2OntoLearner.text2onto_index_documents(data)[0]["types"] == ["cheese"]
    assert LISTCortAIxText2OntoLearner.find_context_sentence("brie", "Cheese is food. Brie is soft.") == "Brie is soft."

def test_text2onto_fit_predict(text2onto_train, text2onto_test):
    """Run text2onto end-to-end and check the prediction format."""
    learner = build(LISTCortAIxText2OntoLearner)
    learner.fit(text2onto_train, task="text2onto")
    with_terms, without_terms = learner.retrieve_term_examples("t1", "Brie is a cheese.")
    assert isinstance(with_terms, list) and isinstance(without_terms, list)
    assert learner.build_term_prompt("Brie is a cheese.", with_terms, without_terms)[-1]["role"] == "user"
    predictions = learner.predict(text2onto_test, task="text2onto")
    assert {"doc_id": "t1", "term": "brie"} in predictions["terms"]
    assert {"doc_id": "t1", "type": "cheese"} in predictions["types"]

def test_term_typing_fit_predict():
    """Run term typing end-to-end on bare terms and check the format."""
    learner = build(LISTCortAIxTermTypingLearner)
    train = DummyData([("brie", ["soft cheese"]), ("cheddar", ["hard cheese"]), ("brie", ["cheese"])])
    assert learner.tasks_data_former(train, task="term-typing") == [{"term": "brie", "types": ["cheese", "soft cheese"]}, {"term": "cheddar", "types": ["hard cheese"]}]
    learner.fit(train, task="term-typing")
    assert learner.most_frequent_types()
    assert learner.retrieve_examples(["camembert"])[0]
    predictions = learner.predict(DummyData([("brie", [])]), task="term-typing")
    assert predictions == [{"term": "brie", "types": ["soft cheese"]}]

def test_term_typing_with_documents_and_vocabulary():
    """Types outside the vocabulary are snapped to the closest vocabulary type."""
    learner = build(LISTCortAIxTermTypingLearner)
    learner.fit_term_typings([{"term": "brie", "types": ["cheese"]}])
    pairs = LISTCortAIxTermTypingLearner.build_term_type_pairs([{"id": "d1", "primitive-ontology-triples": [["brie", "instance-of", "cheese"]]}])
    assert pairs == [{"term": "brie", "types": ["cheese"], "source_doc_ids": ["d1"]}]
    typed = learner.predict_term_typings([{"text": "brie", "source_doc_ids": ["d1"]}], documents=[{"id": "d1", "text": "Brie is a soft cheese."}], type_vocabulary={"cheese"})
    assert typed == [{"term": "brie", "types": ["cheese"], "source_doc_ids": ["d1"]}]

def test_primitive_helpers(construction_train):
    """Pair batching, relation examples and prompts are built from training data."""
    learner = build(LISTCortAIxPrimitiveLearner)
    assert learner.group_pairs_by_child([("a", "b"), ("c", "b"), ("b", "a")]) == [[("a", "b"), ("c", "b"), ("b", "a")]]
    learner.taxonomy_batch_size = 0
    with pytest.raises(ValueError):
        learner.group_pairs_by_child([("a", "b")])
    examples = LISTCortAIxPrimitiveLearner.build_relation_examples(construction_train)
    assert examples["d1"]["triples"]
    messages = learner.build_relation_prompt("Brie is a cheese.", [], doc_types=["cheese"])
    assert messages[-1]["role"] == "user"

def test_primitive_fit_predict(construction_train, construction_test):
    """Run construction end-to-end and check instance-of, is-a and relation triples are assembled."""
    # The relation gate is off, since the tiny training set cannot calibrate it.
    learner = build(LISTCortAIxPrimitiveLearner, relation_gate=False)
    learner.fit(construction_train, task="ontology_construction", ontologizer=False)
    predictions = learner.predict(construction_test, task="ontology_construction", ontologizer=False)
    assert [prediction["id"] for prediction in predictions] == ["t1"]
    triples = predictions[0]["primitive-ontology-triples"]
    assert ["brie", "instance-of", "soft cheese"] in triples
    assert any(triple[1] == "is-a" for triple in triples)
    assert ["soft cheese", "made from", "milk"] in triples

def test_ft_primitive_with_trained_adapter(construction_train, construction_test):
    """With an adapter path, fit skips fine-tuning and relations come from the relation client."""
    relation_client = FakeClient()
    learner = build(LISTCortAIxFTPrimitiveLearner, adapter_path="adapter", relation_model_id="relation-ft", relation_client=relation_client)
    learner.fit(construction_train, task="ontology_construction", ontologizer=False)
    finetune_data = learner.build_relation_finetune_data(construction_train)
    assert len(finetune_data) == len(construction_train)
    predictions = learner.predict(construction_test, task="ontology_construction", ontologizer=False)
    assert ["soft cheese", "made from", "milk"] in predictions[0]["primitive-ontology-triples"]
    assert relation_client.requests and relation_client.requests[0]["model"] == "relation-ft"

def test_ft_primitive_requires_relation_model():
    """Relation extraction without a served adapter name should raise."""
    learner = build(LISTCortAIxFTPrimitiveLearner, adapter_path="adapter")
    with pytest.raises(ValueError):
        learner.call_relation_llm([{"role": "user", "content": "Hi"}])

def test_load_sets_model_and_embedder():
    """Load overrides the model name and loads the configured embedding model."""
    learner = LISTCortAIxText2OntoLearner(client=FakeClient(), embedding_model_id="test-embedder")
    with patch("sentence_transformers.SentenceTransformer") as mock_embedder:
        learner.load(model_id="test-model")
    assert learner.model_id == "test-model"
    mock_embedder.assert_called_once_with("test-embedder")

def test_build_document_index_and_query(construction_train):
    """Indexed training documents are returned by similarity, filtered by a required field."""
    learner = build(LISTCortAIxText2OntoLearner)
    index = learner.build_document_index(LISTCortAIxBaseLearner.build_index_documents(construction_train))
    assert len(index.query("Brie is a cheese.", k=3)) == 3
    assert all(document["taxonomic_pairs"] for document in index.query("Brie is a cheese.", k=3, required_field="taxonomic_pairs"))

def test_fit_documents_and_extract_terms_and_types(construction_train):
    """After fitting, terms come with their context sentence and types with their documents."""
    learner = build(LISTCortAIxText2OntoLearner)
    learner.fit_documents(LISTCortAIxBaseLearner.build_index_documents(construction_train))
    documents = [{"id": "t1", "text": "Brie is a soft cheese."}]
    terms = learner.extract_terms(documents)
    assert terms[0]["text"] == "brie" and terms[0]["source_doc_ids"] == ["t1"]
    assert terms[0]["context_sentence"] == "Brie is a soft cheese."
    assert {"text": "cheese", "source_doc_ids": ["t1"]} in learner.extract_types(documents)

def test_retrieve_type_examples_and_build_type_prompt(text2onto_train):
    """Type prompts end with the target document after the retrieved examples."""
    learner = build(LISTCortAIxText2OntoLearner)
    learner.fit(text2onto_train, task="text2onto")
    examples = learner.retrieve_type_examples("t1", "Brie is a cheese.")
    assert examples and all(example["id"] != "t1" for example in examples)
    messages = learner.build_type_prompt("Brie is a cheese.", examples)
    assert messages[0]["role"] == "system" and "Brie is a cheese." in messages[-1]["content"]

def test_term_typing_build_prompt_and_snap_types():
    """The typing prompt lists the terms and unknown types are snapped to the vocabulary."""
    learner = build(LISTCortAIxTermTypingLearner)
    learner.fit_term_typings([{"term": "brie", "types": ["cheese"]}])
    messages = learner.build_prompt([{"text": "camembert"}], learner.retrieve_examples(["camembert"]))
    assert "camembert" in messages[-1]["content"]
    typed = learner.snap_types([{"term": "brie", "types": ["soft cheese"], "source_doc_ids": []}], {"cheese"})
    assert typed == [{"term": "brie", "types": ["cheese"], "source_doc_ids": []}]

def test_fit_records_and_retrieve_examples(construction_train):
    """Fitting records indexes documents, term types and relation examples."""
    learner = build(LISTCortAIxPrimitiveLearner)
    learner.fit_records(construction_train)
    gold_pairs = {("cheese", "soft cheese"), ("cheese", "hard cheese")}
    examples = learner.retrieve_taxonomy_examples("t1", "Brie is a soft cheese.", gold_pairs)
    assert {"parent": "cheese", "child": "soft cheese", "is_parent": True} in examples
    relation_examples = learner.retrieve_relation_examples({"id": "t1", "text": "Brie is a soft cheese."})
    assert relation_examples and all(set(example) >= {"types", "triples", "text"} for example in relation_examples)
    messages = learner.build_taxonomy_prompt([("cheese", "brie")], examples)
    assert messages[-1]["role"] == "user" and "brie" in messages[-1]["content"]

def test_predict_taxonomy_and_non_taxonomic_relations(construction_train):
    """Is-a pairs and relations are found among a document's types."""
    learner = build(LISTCortAIxPrimitiveLearner, relation_gate=False)
    learner.fit_records(construction_train)
    documents = [{"id": "t1", "text": "Brie is a soft cheese made from milk."}]
    types = [{"text": "cheese", "source_doc_ids": ["t1"]}, {"text": "soft cheese", "source_doc_ids": ["t1"]}]
    taxonomy = learner.predict_taxonomy(types, documents)
    assert len(taxonomy) == 1 and taxonomy[0]["source_doc_ids"] == ["t1"]
    terms = [{"text": "brie", "source_doc_ids": ["t1"]}]
    typings = [{"term": "brie", "types": ["soft cheese"], "source_doc_ids": ["t1"]}]
    relations = learner.predict_non_taxonomic_relations(documents, terms, typings, types)
    assert relations == [{"head": "soft cheese", "relation": "made from", "tail": "milk", "source_doc_id": "t1"}]

def test_construct_ontologies_and_assemble_triples(construction_train, construction_test):
    """Construction returns one triple list per record, built from the step outputs."""
    taxonomy = [{"parent": "food", "child": "cheese", "source_doc_ids": ["d1"]}]
    assert LISTCortAIxPrimitiveLearner.assemble_triples([{"id": "d1"}], [], [], taxonomy, []) == [{"id": "d1", "primitive-ontology-triples": [["cheese", "is-a", "food"]]}]
    learner = build(LISTCortAIxPrimitiveLearner, relation_gate=False)
    learner.fit_records(construction_train)
    predictions = learner.construct_ontologies(construction_test)
    assert [prediction["id"] for prediction in predictions] == ["t1"]

def test_describe_domain():
    """The prompted learner infers a domain description; the fine-tuned learner uses none."""
    learner = build(LISTCortAIxPrimitiveLearner)
    assert learner.infer_domain_description(["cheese", "wine"], ["Brie is a soft cheese."]) == "Food products such as cheeses."
    assert learner.describe_domain(["cheese", "wine"], [{"id": "d1", "text": "Brie is a soft cheese."}]) == "Food products such as cheeses."
    ft_learner = build(LISTCortAIxFTPrimitiveLearner, adapter_path="adapter", relation_model_id="relation-ft")
    assert ft_learner.describe_domain(["cheese", "wine"], [{"id": "d1", "text": "Brie is a soft cheese."}]) is None
