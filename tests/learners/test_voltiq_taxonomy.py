import pytest
from ontolearner.learner.taxonomy_discovery import VoltIQTaxonomyLearner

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

    def __init__(self, pairs, types=None):
        types = types or list(dict.fromkeys(label for pair in pairs for label in pair))
        self.type_taxonomies = self.TaxonomyContainer(types, [self.TaxPair(p, c) for p, c in pairs])

@pytest.fixture
def train():
    """Labeled training records."""
    return DummyData([("Fruit", "Apple"), ("Fruit", "Pear"), ("Apple", "Red Apple"), ("Model", "Climate Model")])

@pytest.fixture
def test():
    """Unlabeled records for prediction."""
    return DummyData([], types=["Apple", "Green Apple", "Model", "Ocean Model", "Model Parameter"])

@pytest.fixture
def cl_obo():
    """Minimal cell ontology OBO file, so ontology lookup runs without downloads."""
    return """format-version: 1.2

[Term]
id: CL:0000540
name: neuron
is_a: CL:0002319

[Term]
id: CL:0002319
name: neural cell
"""

@pytest.fixture
def go_obo():
    """Minimal Gene Ontology OBO file, so GO lookup runs without downloads."""
    return """format-version: 1.2

[Term]
id: GO:0005739
name: mitochondrion
is_a: GO:0043226

[Term]
id: GO:0043226
name: organelle
"""

@pytest.fixture
def cache_dir(tmp_path, cl_obo):
    """Cache directory holding a local copy of the cell ontology."""
    obo_dir = tmp_path / "taxonomy_discovery" / "obo_probe"
    obo_dir.mkdir(parents=True)
    (obo_dir / "cl.obo").write_text(cl_obo, encoding="utf-8")
    return tmp_path

def test_invalid_settings_raise():
    """Unknown methods and missing target domains should raise."""
    with pytest.raises(ValueError):
        VoltIQTaxonomyLearner(method="does_not_exist")
    with pytest.raises(ValueError):
        VoltIQTaxonomyLearner(method="domain_calibrated_primary")

def test_tasks_data_former_keeps_taxonomy_data(train):
    """Taxonomy data is passed through unchanged."""
    assert VoltIQTaxonomyLearner().tasks_data_former(train, task="taxonomy-discovery") is train

def test_edge_helpers():
    """Edge cleaning, selection and parent prior return the expected values."""
    learner = VoltIQTaxonomyLearner()
    assert learner.clean_taxonomy_edges([("Apple", "Fruit"), ("fruit", "apple")]) == [("apple", "fruit")]
    assert learner.select_predicted_edges(scored_edges=[("apple", "fruit", 3.0), ("fruit", "apple", 2.0)], expected_edge_count=2) == [("apple", "fruit")]
    assert learner.build_parent_prior([("apple", "fruit"), ("pear", "fruit")]) == {"fruit": 1.0}
    assert learner.predict_substring_edges(["red apple", "apple"], []) == [("red apple", "apple")]

def test_candidate_pools_and_training_examples():
    """Candidate pools, rewrite scoring and training pairs are built from labels."""
    learner = VoltIQTaxonomyLearner()
    assert learner.build_sparse_candidate_pool([], ["apple", "red apple"])[0] == [("red apple", "apple")]
    pairs, features = learner.build_rewrite_candidate_pool([], ["apple", "red apple"])
    assert pairs == [("red apple", "apple")]
    candidates = [(child, parent, features[(child, parent)]["_base_score"]) for child, parent in pairs]
    assert len(learner.score_rewrite_edges(candidates, features)) == len(pairs)
    assert learner.build_training_examples([("apple", "fruit")], ["apple", "fruit", "plant"], negative_ratio=1)[1] == [1, 0]

@pytest.mark.parametrize("method", ["lexical_subsumption", "parent_prior", "tfidf_pair_linear", "hybrid_cascade", "rewrite_cascade", "substring_heuristic"])
def test_fit_predict_lexical_methods(method, train, test):
    """Every lexical method returns parent/child edges over the target labels."""
    learner = VoltIQTaxonomyLearner(method=method)
    learner.fit(train, task="taxonomy-discovery")
    predictions = learner.predict(test, task="taxonomy-discovery")
    assert isinstance(predictions, list)
    for edge in predictions:
        assert set(edge) == {"parent", "child"}
        assert edge["parent"] in test.type_taxonomies.types and edge["child"] in test.type_taxonomies.types

def test_substring_heuristic_keeps_original_casing(train, test):
    """Substring edges are returned with the original label spelling."""
    learner = VoltIQTaxonomyLearner(method="substring_heuristic")
    learner.fit(train, task="taxonomy-discovery")
    assert {"parent": "Apple", "child": "Green Apple"} in learner.predict(test, task="taxonomy-discovery")

def test_predict_ontology_edges_from_local_obo(cache_dir):
    """Ontology-backed prediction reads direct parents from a cached OBO file."""
    learner = VoltIQTaxonomyLearner(cache_dir=cache_dir, obo_source_urls={"cl": "http://unused"})
    assert learner.predict_ontology_edges(train_edges=[], test_types=["neuron", "neural cell"], source_keys=["cl"]) == [("neuron", "neural cell")]

def test_fit_predict_ontology_method(cache_dir, train):
    """Run an ontology-backed method end-to-end without downloads."""
    learner = VoltIQTaxonomyLearner(method="obo_rewrite_strict", cache_dir=cache_dir, obo_source_urls={"cl": "http://unused"})
    learner.fit(train, task="taxonomy-discovery")
    predictions = learner.predict(DummyData([], types=["Neuron", "Neural Cell"]), task="taxonomy-discovery")
    assert predictions == [{"parent": "Neural Cell", "child": "Neuron"}]

def test_predict_requires_fit_and_valid_task(train, test):
    """Prediction before fit and unknown tasks should raise."""
    learner = VoltIQTaxonomyLearner()
    with pytest.raises(RuntimeError):
        learner.predict(test, task="taxonomy-discovery")
    with pytest.raises(ValueError):
        learner.fit(train, task="term-typing")
    with pytest.raises(ValueError):
        learner.fit(DummyData([], types=["Apple"]), task="taxonomy-discovery")

def test_predict_lexical_edges():
    """The lexical strategy links a label to the label it extends."""
    learner = VoltIQTaxonomyLearner()
    assert learner.predict_lexical_edges(train_edges=[], train_types=[], test_types=["red apple", "apple"], method="substring_heuristic") == [("red apple", "apple")]

def test_predict_go_edges_from_local_obo(cache_dir, go_obo):
    """Gene Ontology parents are read from a cached GO file."""
    (cache_dir / "taxonomy_discovery" / "go-basic.obo").write_text(go_obo, encoding="utf-8")
    learner = VoltIQTaxonomyLearner(cache_dir=cache_dir)
    edges = learner.predict_go_edges(train_edges=[], test_types=["mitochondrion", "organelle"], include_rewrite_fallback=False)
    assert edges == [("mitochondrion", "organelle")]
