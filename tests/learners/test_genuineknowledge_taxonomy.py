import json
from types import SimpleNamespace
import pytest
from ontolearner.learner.taxonomy_discovery import GenuineKnowledgeBaseTaxonomyLearner, GenuineKnowledgeHybridLearner, GenuineKnowledgeSingleShotLearner

class DummyData:
    """Dummy ontology-like object exposing type_taxonomies for taxonomy discovery."""

    class TaxPair:
        def __init__(self, parent, child):
            self.parent = parent
            self.child = child

    class TaxonomyContainer:
        def __init__(self, types, pairs):
            self.types = types
            self.taxonomies = pairs

    def __init__(self, pairs):
        types = list(dict.fromkeys(label for pair in pairs for label in pair))
        self.type_taxonomies = self.TaxonomyContainer(types, [self.TaxPair(p, c) for p, c in pairs])

@pytest.fixture
def data():
    """Taxonomy data with two parent/child pairs."""
    return DummyData([("Process", "Metabolic Process"), ("Process", "Cell Growth")])

@pytest.fixture
def responses():
    """Fake LLM answers per role, so the tests run offline."""
    return {
        "induction": '[{"parent": "process", "child": "cell growth"}, {"parent": "unknown", "child": "process"}]',
        "pattern": '{"family_heads": ["process"]}',
        "qualifier": "[]",
        "substitution": "[]",
        "extraction": '[{"parent": "process", "child": "cell growth"}]',
        "verification": "Yes.",
    }

@pytest.fixture
def fake_completion(responses):
    """Completion function that answers each role from the fake responses."""
    return lambda role, model, messages, kwargs: responses[role]

def fake_embedding(texts):
    return [[1.0, 0.0]] * len(texts)

def test_single_shot_fit_predict_format_and_casing(data, fake_completion):
    """Run the single-shot learner end-to-end and check format and original casing."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    learner.load()
    # Training-free: fit returns nothing and keeps no state.
    assert learner.fit(data, task="taxonomy-discovery") is None
    predictions = learner.predict(data, task="taxonomy-discovery")
    # Out-of-vocabulary parents are dropped and original casing is restored.
    assert predictions == [{"parent": "Process", "child": "Cell Growth"}]

def test_hybrid_fit_predict_format_and_casing(data, fake_completion):
    """Run the hybrid learner end-to-end and check format and original casing."""
    learner = GenuineKnowledgeHybridLearner(
        domain_hint="Biology.", completion_fn=fake_completion, embedding_fn=fake_embedding,
    )
    learner.fit(data, task="taxonomy-discovery")
    predictions = learner.predict(data, task="taxonomy-discovery")
    assert predictions == [
        {"parent": "Process", "child": "Cell Growth"},
        {"parent": "Process", "child": "Metabolic Process"},
    ]
    assert all(set(row) == {"parent", "child"} for row in predictions)

@pytest.mark.parametrize("ontologizer", [True, False])
def test_predict_accepts_ontology_data_with_and_without_ontologizer(ontologizer, data, fake_completion):
    """Prediction works on ontology data with and without the ontologizer."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    predictions = learner.predict(data, task="taxonomy-discovery", ontologizer=ontologizer)
    assert predictions == [{"parent": "Process", "child": "Cell Growth"}]

def test_predict_accepts_plain_type_list(fake_completion):
    """Prediction works on a plain list of type labels."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    predictions = learner.predict(["Process", "Cell Growth"], task="taxonomy-discovery", ontologizer=False)
    assert predictions == [{"parent": "Process", "child": "Cell Growth"}]

def test_ground_truth_matches_prediction_format(data, fake_completion):
    """Ground truth and predictions share the parent/child format."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    ground_truth = learner.tasks_ground_truth_former(data=data, task="taxonomy-discovery")
    assert {"parent": "Process", "child": "Cell Growth"} in ground_truth

@pytest.mark.parametrize("learner_class", [GenuineKnowledgeSingleShotLearner, GenuineKnowledgeHybridLearner])
def test_unknown_task_is_rejected(learner_class, data, fake_completion):
    """Unknown task names should raise a ValueError."""
    learner = learner_class(domain_hint="Biology.", completion_fn=fake_completion)
    with pytest.raises(ValueError):
        learner.fit(data, task="unknown-task")
    with pytest.raises(ValueError):
        learner.predict(data, task="unknown-task")

def test_client_is_used_for_chat_completions(data, responses):
    """An OpenAI-compatible client is used when no completion function is given."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        message = SimpleNamespace(content=responses["induction"])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    learner = GenuineKnowledgeSingleShotLearner(model_id="local-model", domain_hint="Biology.", client=client)
    predictions = learner.predict(data, task="taxonomy-discovery")
    assert predictions == [{"parent": "Process", "child": "Cell Growth"}]
    assert calls[0]["model"] == "local-model"
    assert calls[0]["max_tokens"] == 16000

def test_single_shot_invalid_response_raises(data):
    """A response without edges should raise."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=lambda *args: "no edges")
    with pytest.raises(ValueError):
        learner.predict(data, task="taxonomy-discovery")

def test_hybrid_verification_rejects_edges(data, responses):
    """Edges rejected by verification are dropped."""
    responses["verification"] = "No."
    learner = GenuineKnowledgeHybridLearner(
        domain_hint="Biology.", embedding_fn=fake_embedding,
        completion_fn=lambda role, *args: responses[role],
    )
    assert learner.predict(data, task="taxonomy-discovery") == []

def test_cycles_are_removed():
    """Cycles are broken when cleaning edges."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.")
    edges = learner.clean_taxonomy_edges([("a", "b"), ("b", "a"), ("b", "c")])
    assert edges == [{"parent": "b", "child": "a"}, {"parent": "b", "child": "c"}]

def test_cache_dir_reuses_responses(tmp_path, data, responses):
    """Responses are cached on disk and reused."""
    calls = []

    def counting_completion(role, model, messages, kwargs):
        calls.append(role)
        return responses[role]

    for _ in range(2):
        learner = GenuineKnowledgeSingleShotLearner(
            domain_hint="Biology.", completion_fn=counting_completion, cache_dir=tmp_path,
        )
        learner.predict(data, task="taxonomy-discovery")
    # The second run is served from the cache.
    assert calls == ["induction"]
    assert any(json.loads(path.read_text())["edges"] for path in tmp_path.iterdir())

def test_target_domain_presets_and_invalid_settings():
    """Domain presets are applied and invalid settings raise."""
    assert GenuineKnowledgeSingleShotLearner(target_domain="Hylex").edge_count_range == (200, 350)
    assert GenuineKnowledgeHybridLearner(target_domain="Phyra").include_seed_edges is True
    assert GenuineKnowledgeHybridLearner(target_domain="Biora").include_seed_edges is False
    with pytest.raises(ValueError):
        GenuineKnowledgeSingleShotLearner(target_domain="Unknown")
    custom = GenuineKnowledgeSingleShotLearner(
        target_domain="Food", domain_hints={"Food": "Food taxonomy."}, edge_count_ranges={"Food": (5, 10)},
    )
    assert custom.domain_hint == "Food taxonomy." and custom.edge_count_range == (5, 10)
    with pytest.raises(ValueError):
        GenuineKnowledgeSingleShotLearner(system_prompt="{unknown}")

def test_normalize_and_parse_taxonomy_edges():
    """Labels are normalized and edges outside the vocabulary are ignored."""
    assert GenuineKnowledgeBaseTaxonomyLearner.normalize_type_labels(["Model ", "model", "Process"]) == (["model", "process"], {"model": "Model ", "process": "Process"})
    text = '[{"parent": "Fruit", "child": "apple"}, {"parent": "Fruit", "child": "pear"}]'
    assert GenuineKnowledgeBaseTaxonomyLearner.parse_taxonomy_edges(text, {"fruit", "apple"}) == {("fruit", "apple")}

def test_build_induction_prompt():
    """The induction prompt is a system and user message pair."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Food taxonomy.")
    assert [message["role"] for message in learner.build_induction_prompt(["apple", "fruit"])] == ["system", "user"]

def test_hybrid_surface_rules():
    """Surface rules propose a parent by dropping a known modifier."""
    learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.")
    rules = dict(learner.build_surface_rules({"modifiers": ["positive regulation of "]}))
    assert rules["F2_modifier_drop"]("growth", "positive regulation of growth")

def test_load_sets_model(fake_completion):
    """Load overrides the model name."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    learner.load(model_id="claude-opus-4-7")
    assert learner.model_id == "claude-opus-4-7"

def test_call_llm_uses_completion_function(fake_completion):
    """The completion function answers for the given role."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    assert learner.call_llm("verification", [{"role": "user", "content": "Is it?"}], max_tokens=16) == "Yes."

def test_predict_taxonomy_and_induce_taxonomy_edges(fake_completion):
    """Type labels are linked into parent/child edges with their original casing."""
    learner = GenuineKnowledgeSingleShotLearner(domain_hint="Biology.", completion_fn=fake_completion)
    assert learner.induce_taxonomy_edges(["process", "cell growth"]) == {("process", "cell growth")}
    assert learner.predict_taxonomy(["Process", "Cell Growth"]) == [{"parent": "Process", "child": "Cell Growth"}]

def test_hybrid_surface_patterns_and_rule_candidates(fake_completion):
    """Surface patterns and rules propose parents from the label wording."""
    learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.", completion_fn=fake_completion, embedding_fn=fake_embedding)
    assert learner.induce_surface_patterns(["metabolic process", "process"])["family_heads"] == ["process"]
    assert learner.generate_rule_candidates(["Metabolic Process", "process"], {}) == {("process", "metabolic process"): ["F1_head_noun"]}

def test_hybrid_encode_and_cluster_terms():
    """Terms are embedded and grouped into clusters of at most batch_size terms."""
    # Distinct vectors, so the terms can form more than one cluster.
    learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.", batch_size=2, embedding_fn=lambda texts: [[1.0, float(index)] for index in range(len(texts))])
    assert len(learner.encode_terms(["process", "growth"])) == 2

def test_hybrid_extract_cluster_edges_and_verification(fake_completion):
    """Cluster extraction and verification keep edges the model confirms."""
    learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.", completion_fn=fake_completion, embedding_fn=fake_embedding)
    assert learner.extract_cluster_edges(["process", "cell growth"]) == {("process", "cell growth")}
    assert learner.verify_taxonomy_edge("process", "cell growth") is True
    assert learner.verify_taxonomy_edges([("process", "cell growth")]) == {("process", "cell growth")}
    assert learner.induce_taxonomy_edges(["process", "cell growth"]) == {("process", "cell growth")}
