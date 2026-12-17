import hashlib
import importlib

import networkx as nx
import numpy as np
import pytest

from ontolearner.evaluation import evaluation_report, metrics
from ontolearner.evaluation.metrics import (
    SYMMETRIC_RELATIONS,
    align_triples,
    align_triples_fuzzy,
    align_triples_semantic,
    build_embeddings,
    build_taxonomy_graph,
    edge_f1,
    get_neighborhood,
    graph_scores,
    load_embedding_model,
    neighborhood_similarity,
    non_taxonomic_re_metrics,
    normalize_term,
    normalize_triples,
    primitive_ontology_metrics,
    taxonomy_discovery_metrics,
    taxonomy_similarity,
    term_typing_metrics,
    text2onto_metrics,
    triple_similarity_fuzzy,
    triple_similarity_semantic,
)

EVALUATE = importlib.import_module("ontolearner.evaluation.evaluate")
CHEDDAR = ("cheddar", "is-a", "cheese")
BRIE = ("brie", "is-a", "cheese")
CHEESE = ("cheese", "is-a", "food")
MILK = ("cheddar", "made from", "milk")
GOLD = [["Cheddar", "is-a", "cheese"], ["cheese", "is-a", "dairy product"], ["cheddar", "made from", "milk"]]
MATCH_TYPES = ("exact_match", "semantic_match", "fuzzy_match")
SCORES = ("edge_f1", "neighborhood_similarity", "taxonomy_similarity", "graph_similarity")
COUNTS = ("f1_score", "precision", "recall", "total_correct", "total_predicted", "total_ground_truth")
UNIT_VECTORS = {"a": np.array([1.0, 0.0]), "b": np.array([0.0, 1.0]), "c": np.array([0.6, 0.8]),
                "d": np.array([-1.0, 0.0])}


class FakeEmbedder:
    """Stands in for a sentence-transformers model: bag-of-words vectors, so texts that share words are close."""

    dimension = 64

    def encode(self, texts, normalize_embeddings=True, convert_to_numpy=True, **kwargs):
        single = isinstance(texts, str)
        rows = []
        for text in [texts] if single else texts:
            vector = np.zeros(self.dimension)
            for word in str(text).lower().split():
                vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dimension] += 1.0
            norm = np.linalg.norm(vector)
            rows.append(vector / norm if normalize_embeddings and norm else vector)
        array = np.array(rows, dtype=np.float32)
        return array[0] if single else array


@pytest.fixture
def fake_embedder():
    """A sentence-transformers stand-in with bag-of-words vectors."""
    return FakeEmbedder()


class RecordingEmbedder:
    """Embeds each term as ``[len(term), 1]`` and remembers every ``encode`` call."""

    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        return np.array([[float(len(text)), 1.0] for text in texts])


def no_default_model():
    raise AssertionError("the default embedding model should not be loaded here")


def records(key, *triple_lists):
    return [{"id": index, key: triples} for index, triples in enumerate(triple_lists)]


@pytest.mark.parametrize("text, expected", [
    ("  Blood   Vessel ", "blood vessel"),
    ("CHEESE", "cheese"),
    ("dairy\tproduct\n", "dairy product"),
    (42, "42"),
    ("", ""),
])
def test_normalize_term(text, expected):
    assert normalize_term(text) == expected


def test_normalize_triples_returns_tuples_in_the_same_order():
    assert normalize_triples([["Cheese", "IS-A", " Food "], ["cheddar", "is-a", "cheese"]]) == [CHEESE, CHEDDAR]
    assert normalize_triples([]) == []


@pytest.mark.parametrize("gold, pred, expected", [
    ([], [], 1.0),
    ([CHEDDAR], [], 0.0),
    ([], [CHEDDAR], 0.0),
    ([CHEDDAR], [BRIE], 0.0),
    ([CHEDDAR, BRIE], [CHEDDAR], 2 / 3),
    ([CHEDDAR], [CHEDDAR, BRIE, CHEESE], 0.5),
    ([CHEDDAR, CHEDDAR], [CHEDDAR, CHEDDAR, CHEDDAR], 1.0),
])
def test_edge_f1(gold, pred, expected):
    assert edge_f1(gold, pred) == pytest.approx(expected)


def test_get_neighborhood_lists_the_links_out_of_and_into_each_term():
    assert dict(get_neighborhood([CHEDDAR, CHEESE])) == {
        "cheddar": {("OUT", "is-a", "cheese")},
        "cheese": {("IN", "is-a", "cheddar"), ("OUT", "is-a", "food")},
        "food": {("IN", "is-a", "cheese")},
    }
    assert dict(get_neighborhood([])) == {}


@pytest.mark.parametrize("gold, pred, expected", [
    ([CHEDDAR, CHEESE], [CHEDDAR, CHEESE], 1.0),
    ([CHEDDAR, BRIE], [CHEDDAR], 0.5),
    ([CHEDDAR], [CHEDDAR, ("cheddar", "is-a", "food")], 0.5),
    ([CHEDDAR], [CHEESE], 0.0),
    ([], [], 0.0),
])
def test_neighborhood_similarity(gold, pred, expected):
    assert neighborhood_similarity(gold, pred) == pytest.approx(expected)


def test_neighborhood_similarity_skips_a_term_without_neighbours(monkeypatch):
    neighborhoods = iter([{"cheddar": {("OUT", "is-a", "cheese")}, "lonely": set()},
                          {"cheddar": {("OUT", "is-a", "cheese")}}])
    monkeypatch.setattr(metrics, "get_neighborhood", lambda triples: next(neighborhoods))
    assert neighborhood_similarity([CHEDDAR], [CHEDDAR]) == 1.0


def test_build_taxonomy_graph_links_child_to_parent_and_keeps_only_taxonomy_relations():
    graph = build_taxonomy_graph([CHEDDAR, CHEESE, MILK, ("brie", "IS-A", "cheese")])
    assert isinstance(graph, nx.DiGraph)
    assert sorted(graph.edges()) == [("cheddar", "cheese"), ("cheese", "food")]
    custom = build_taxonomy_graph([("cheddar", "is-a", "food"), ("cheddar", "subclass of", "cheese")],
                                  taxonomy_relations=("subclass of",))
    assert list(custom.edges()) == [("cheddar", "cheese")]
    assert build_taxonomy_graph([]).number_of_nodes() == 0


@pytest.mark.parametrize("gold, pred, expected", [
    ([CHEDDAR, CHEESE], [CHEDDAR, CHEESE], 1.0),
    ([CHEDDAR, CHEESE], [CHEDDAR], 1 / 3),
    ([CHEDDAR], [CHEDDAR, CHEESE], 1 / 3),
    ([CHEDDAR, BRIE], [CHEDDAR], 0.5),
    ([MILK], [MILK], 0.0),
    ([], [], 0.0),
    ([("food", "is-a", "food"), CHEDDAR], [("food", "is-a", "food"), CHEDDAR], 1.0),
])
def test_taxonomy_similarity(gold, pred, expected):
    assert taxonomy_similarity(gold, pred) == pytest.approx(expected)


def test_taxonomy_similarity_uses_the_given_taxonomy_relations():
    gold = [("cheddar", "subclass of", "cheese"), ("cheese", "subclass of", "food")]
    assert taxonomy_similarity(gold, gold) == 0.0
    assert taxonomy_similarity(gold, gold, taxonomy_relations=("subclass of",)) == 1.0


def test_graph_scores_gives_the_three_scores_and_their_average():
    assert graph_scores([CHEDDAR, BRIE], [CHEDDAR]) == pytest.approx({
        "edge_f1": 2 / 3,
        "neighborhood_similarity": 0.5,
        "taxonomy_similarity": 0.5,
        "graph_similarity": 5 / 9,
    })
    gold = [("cheddar", "subclass of", "cheese")]
    assert graph_scores(gold, gold)["taxonomy_similarity"] == 0.0
    assert graph_scores(gold, gold, taxonomy_relations=("subclass of",))["graph_similarity"] == 1.0


@pytest.mark.parametrize("t1, t2, expected", [
    (CHEDDAR, CHEDDAR, 1.0),
    (("abc", "def", "ghi"), ("xyz", "uvw", "rst"), 0.0),
    (("abc", "is-a", "cheese"), ("xyz", "is-a", "cheese"), 2 / 3),
    (CHEDDAR, ("cheddar", "is-a", "cheeses"), (2 + 12 / 13) / 3),
])
def test_triple_similarity_fuzzy(t1, t2, expected):
    assert triple_similarity_fuzzy(t1, t2) == pytest.approx(expected)


def test_align_triples_returns_the_predictions_unchanged_when_a_side_is_empty():
    pred = [CHEDDAR]
    assert align_triples([], pred, triple_similarity_fuzzy, threshold=0.0) is pred
    empty = []
    assert align_triples([CHEDDAR], empty, triple_similarity_fuzzy, threshold=0.0) is empty


def test_align_triples_replaces_only_pairs_at_or_above_the_threshold():
    table = {("p1", "g1"): 0.75, ("p2", "g2"): 0.25}
    calls = []

    def similarity(predicted, gold):
        calls.append((predicted[0], gold[0]))
        return table.get((predicted[0], gold[0]), 0.0)

    gold, pred = [("g1",), ("g2",)], [("p1",), ("p2",)]
    assert align_triples(gold, pred, similarity, threshold=0.75) == [("g1",), ("p2",)]
    assert sorted(calls) == [("p1", "g1"), ("p1", "g2"), ("p2", "g1"), ("p2", "g2")]
    assert align_triples(gold, pred, similarity, threshold=0.25) == [("g1",), ("g2",)]
    assert align_triples(gold, pred, similarity, threshold=0.8) == pred


def test_align_triples_finds_the_best_pairing_overall_not_the_first_good_one():
    table = {("p1", "g1"): 1.0, ("p1", "g2"): 0.75, ("p2", "g1"): 0.75, ("p2", "g2"): 0.0}
    aligned = align_triples([("g1",), ("g2",)], [("p1",), ("p2",)],
                            lambda p, g: table[(p[0], g[0])], threshold=0.5)
    assert aligned == [("g2",), ("g1",)]


def test_align_triples_pairs_each_reference_triple_at_most_once():
    aligned = align_triples([CHEDDAR], [CHEDDAR, CHEDDAR, BRIE], triple_similarity_fuzzy, threshold=0.5)
    assert aligned == [CHEDDAR, CHEDDAR, BRIE]
    assert align_triples([BRIE], [CHEDDAR, CHEDDAR], triple_similarity_fuzzy, threshold=0.5).count(BRIE) == 1


def test_align_triples_fuzzy_replaces_triples_spelled_alike():
    gold, pred = [CHEDDAR], [("chedar", "is-a", "cheese")]
    assert align_triples_fuzzy(gold, pred, threshold=0.9) == [CHEDDAR]
    assert align_triples_fuzzy(gold, pred, threshold=0.98) == pred


def test_load_embedding_model_trusts_the_model_code(monkeypatch):
    created = []
    monkeypatch.setattr(metrics, "SentenceTransformer",
                        lambda model_id, **kwargs: created.append((model_id, kwargs)) or f"model {model_id}")
    assert load_embedding_model() == "model nomic-ai/nomic-embed-text-v1.5"
    assert load_embedding_model("my/model") == "model my/model"
    assert created == [("nomic-ai/nomic-embed-text-v1.5", {"trust_remote_code": True}),
                       ("my/model", {"trust_remote_code": True})]


def test_build_embeddings_embeds_each_term_once_in_one_call():
    model = RecordingEmbedder()
    embeddings = build_embeddings([CHEDDAR, CHEESE], [CHEDDAR], model)
    assert model.calls == [(["cheddar", "cheese", "food", "is-a"],
                            {"normalize_embeddings": True, "convert_to_numpy": True})]
    assert sorted(embeddings) == ["cheddar", "cheese", "food", "is-a"]
    assert list(embeddings["food"]) == [4.0, 1.0]


def test_build_embeddings_skips_the_model_when_there_are_no_terms():
    model = RecordingEmbedder()
    assert build_embeddings([], [], model) == {}
    assert model.calls == []


def test_build_embeddings_asks_for_unit_length_vectors(fake_embedder):
    embeddings = build_embeddings([CHEDDAR], [("hard cheese", "is-a", "food")], fake_embedder)
    assert all(np.linalg.norm(vector) == pytest.approx(1.0) for vector in embeddings.values())


@pytest.mark.parametrize("t1, t2, expected", [
    (("a", "b", "c"), ("a", "b", "c"), 1.0),
    (("a", "a", "a"), ("b", "b", "b"), 0.0),
    (("a", "b", "c"), ("c", "b", "a"), (0.6 + 1.0 + 0.6) / 3),
    (("a", "a", "a"), ("d", "d", "d"), -1.0),
])
def test_triple_similarity_semantic(t1, t2, expected):
    score = triple_similarity_semantic(t1, t2, UNIT_VECTORS)
    assert type(score) is float
    assert score == pytest.approx(expected)


def test_triple_similarity_semantic_needs_every_term_embedded():
    with pytest.raises(KeyError):
        triple_similarity_semantic(("a", "b", "c"), ("a", "b", "unknown"), UNIT_VECTORS)


def test_align_triples_semantic_replaces_triples_with_close_embeddings():
    gold, pred = [("a", "b", "a")], [("c", "b", "c")]
    assert align_triples_semantic(gold, pred, UNIT_VECTORS, threshold=0.7) == gold
    assert align_triples_semantic(gold, pred, UNIT_VECTORS, threshold=0.8) == pred
    with pytest.raises(KeyError):
        align_triples_semantic(gold, [("x", "b", "c")], UNIT_VECTORS, threshold=0.7)


def test_primitive_ontology_metrics_gives_one_for_a_perfect_prediction(fake_embedder):
    predicted = [[" CHEDDAR ", "is-a", "Cheese"], ["cheese", "is-a", "dairy  product"],
                 ["cheddar", "made from", "milk"]]
    scores = primitive_ontology_metrics(GOLD, predicted, embedding_model=fake_embedder)
    assert set(scores) == set(MATCH_TYPES)
    for match_type in MATCH_TYPES:
        assert scores[match_type] == {name: 1.0 for name in SCORES}


def test_primitive_ontology_metrics_gives_zero_for_an_unrelated_prediction(fake_embedder):
    scores = primitive_ontology_metrics(GOLD, [["car", "part of", "road"]], embedding_model=fake_embedder)
    for match_type in MATCH_TYPES:
        assert scores[match_type] == {name: 0.0 for name in SCORES}


def test_primitive_ontology_metrics_docstring_example(fake_embedder):
    scores = primitive_ontology_metrics([["Cheddar", "is-a", "cheese"], ["cheese", "is-a", "food"]],
                                        [["cheddar", "is-a", "cheeses"]], embedding_model=fake_embedder)
    assert scores["exact_match"]["edge_f1"] == 0.0
    assert scores["fuzzy_match"]["edge_f1"] == pytest.approx(2 / 3)


def test_primitive_ontology_metrics_fuzzy_threshold(fake_embedder):
    predicted = [["chedar", "is-a", "cheese"], ["cheese", "is-a", "dairy product"]]
    scores = primitive_ontology_metrics(GOLD, predicted, embedding_model=fake_embedder)
    assert scores["exact_match"]["edge_f1"] == pytest.approx(0.4)
    assert scores["fuzzy_match"]["edge_f1"] == pytest.approx(0.8)
    strict = primitive_ontology_metrics(GOLD, predicted, fuzzy_threshold=1.0, embedding_model=fake_embedder)
    assert strict["fuzzy_match"] == scores["exact_match"]


def test_primitive_ontology_metrics_semantic_matching_and_threshold(fake_embedder):
    gold, predicted = [["hard cheese", "is-a", "dairy product"]], [["cheese hard", "is-a", "product dairy"]]
    scores = primitive_ontology_metrics(gold, predicted, embedding_model=fake_embedder)
    assert scores["exact_match"]["edge_f1"] == 0.0
    assert scores["fuzzy_match"]["edge_f1"] == 0.0
    assert scores["semantic_match"]["edge_f1"] == 1.0
    strict = primitive_ontology_metrics(gold, predicted, semantic_threshold=1.5, embedding_model=fake_embedder)
    assert strict["semantic_match"]["edge_f1"] == 0.0


@pytest.mark.parametrize("gold, predicted, edge", [
    (GOLD, [], 0.0),
    ([], GOLD, 0.0),
    ([], [], 1.0),
])
def test_primitive_ontology_metrics_with_an_empty_side_needs_no_model(monkeypatch, gold, predicted, edge):
    monkeypatch.setattr(metrics, "load_embedding_model", no_default_model)
    scores = primitive_ontology_metrics(gold, predicted)
    for match_type in MATCH_TYPES:
        assert scores[match_type] == pytest.approx({"edge_f1": edge, "neighborhood_similarity": 0.0,
                                                    "taxonomy_similarity": 0.0, "graph_similarity": edge / 3})


def test_primitive_ontology_metrics_loads_the_default_model_for_triples(monkeypatch, fake_embedder):
    loads = []
    monkeypatch.setattr(metrics, "load_embedding_model", lambda: loads.append(1) or fake_embedder)
    assert primitive_ontology_metrics(GOLD, GOLD)["semantic_match"]["edge_f1"] == 1.0
    assert loads == [1]


def test_primitive_ontology_metrics_scores_records_one_by_one_and_averages(fake_embedder):
    gold = [{"id": "a", "primitive-ontology-triples": GOLD},
            {"id": "b", "primitive-ontology-triples": [["x", "is-a", "y"]]},
            {"id": "c", "primitive-ontology-triples": [CHEDDAR]}]
    predicted = [{"id": "b", "primitive-ontology-triples": [["q", "is-a", "r"]]},
                 {"id": "c", "primitive-ontology-triples": [CHEDDAR]},
                 {"id": "a", "primitive-ontology-triples": GOLD}]
    scores = primitive_ontology_metrics(gold, predicted, embedding_model=fake_embedder)
    for match_type in MATCH_TYPES:
        assert scores[match_type] == pytest.approx({name: 2 / 3 for name in SCORES})


def test_primitive_ontology_metrics_reads_expansion_records(fake_embedder):
    gold = records("extended-primitive-ontology-triples", GOLD, [["x", "is-a", "y"]])
    predicted = records("extended-primitive-ontology-triples", GOLD, [])
    scores = primitive_ontology_metrics(gold, predicted, embedding_model=fake_embedder)
    assert scores["exact_match"]["edge_f1"] == 0.5


def test_primitive_ontology_metrics_passes_the_thresholds_to_each_record(fake_embedder):
    gold = records("primitive-ontology-triples", GOLD, [["hard cheese", "is-a", "dairy product"]])
    predicted = records("primitive-ontology-triples", [["chedar", "is-a", "cheese"]],
                        [["cheese hard", "is-a", "product dairy"]])
    loose = primitive_ontology_metrics(gold, predicted, embedding_model=fake_embedder)
    strict = primitive_ontology_metrics(gold, predicted, fuzzy_threshold=1.0, semantic_threshold=1.5,
                                        embedding_model=fake_embedder)
    assert loose["fuzzy_match"]["edge_f1"] == 0.25
    assert loose["semantic_match"]["edge_f1"] == 0.5
    assert strict["fuzzy_match"]["edge_f1"] == 0.0
    assert strict["semantic_match"]["edge_f1"] == 0.0


def test_primitive_ontology_metrics_loads_the_default_model_once_and_only_when_needed(monkeypatch, fake_embedder):
    loads = []
    monkeypatch.setattr(metrics, "load_embedding_model", lambda: loads.append(1) or fake_embedder)
    primitive_ontology_metrics(records("primitive-ontology-triples", GOLD, []),
                               records("primitive-ontology-triples", [], GOLD))
    assert loads == []
    many = records("primitive-ontology-triples", GOLD, GOLD, GOLD)
    primitive_ontology_metrics(many, many)
    assert loads == [1]
    monkeypatch.setattr(metrics, "load_embedding_model", no_default_model)
    primitive_ontology_metrics(many, many, embedding_model=fake_embedder)


@pytest.mark.parametrize("gold, predicted, message", [
    (records("primitive-ontology-triples", []), [["a", "is-a", "b"]], "same format"),
    ([["a", "is-a", "b"]], records("primitive-ontology-triples", []), "same format"),
    (records("primitive-ontology-triples", []), [], "same format"),
    (records("primitive-ontology-triples", [])[:1] * 2, records("primitive-ontology-triples", []), "Duplicate"),
    (records("primitive-ontology-triples", []), records("primitive-ontology-triples", [])[:1] * 2, "Duplicate"),
    (records("primitive-ontology-triples", []), records("primitive-ontology-triples", [], []), "do not match"),
])
def test_primitive_ontology_metrics_rejects_records_that_do_not_fit(gold, predicted, message):
    with pytest.raises(ValueError, match=message):
        primitive_ontology_metrics(gold, predicted)


def test_text2onto_metrics_matches_terms_per_document_ignoring_case():
    y_true = {"terms": [{"doc_id": "d1", "term": "cheddar"}, {"doc_id": "d1", "term": "brie"}],
              "types": [{"doc_id": "d1", "type": "cheese"}]}
    y_pred = {"terms": [{"doc_id": "d1", "term": " Cheddar "}, {"doc_id": "d2", "term": "brie"}],
              "types": [{"doc_id": "d1", "type": "Cheese"}]}
    scores = text2onto_metrics(y_true, y_pred)
    assert set(scores) == {"terms", "types"}
    assert scores["terms"] == pytest.approx({"f1_score": 0.5, "precision": 0.5, "recall": 0.5, "total_correct": 1,
                                             "total_predicted": 2, "total_ground_truth": 2})
    assert scores["types"] == {"f1_score": 1.0, "precision": 1.0, "recall": 1.0, "total_correct": 1,
                               "total_predicted": 1, "total_ground_truth": 1}


def test_text2onto_metrics_matches_each_reference_term_once():
    y_true = {"terms": [{"doc_id": "d1", "term": "cheddar"}]}
    y_pred = {"terms": [{"doc_id": "d1", "term": "cheddar"}, {"doc_id": "d1", "term": "cheddar"}]}
    scores = text2onto_metrics(y_true, y_pred)["terms"]
    assert scores == pytest.approx({"f1_score": 2 / 3, "precision": 0.5, "recall": 1.0, "total_correct": 1,
                                    "total_predicted": 2, "total_ground_truth": 1})


def test_text2onto_metrics_similarity_threshold():
    y_true = {"terms": [{"doc_id": "d1", "term": "blue cheese"}]}
    y_pred = {"terms": [{"doc_id": "d1", "term": "cheese"}]}
    assert text2onto_metrics(y_true, y_pred)["terms"]["total_correct"] == 0
    assert text2onto_metrics(y_true, y_pred, similarity_threshold=0.6)["terms"]["total_correct"] == 1


def test_text2onto_metrics_skips_rows_without_a_document_or_value():
    y_true = {"terms": [{"doc_id": "d1", "term": "cheddar"}], "types": None}
    y_pred = {"terms": [{"doc_id": "", "term": "cheddar"}, {"doc_id": "d1", "term": "  "}, {"doc_id": None},
                        {"term": "cheddar"}]}
    scores = text2onto_metrics(y_true, y_pred)
    assert scores["terms"] == {"f1_score": 0.0, "precision": 0.0, "recall": 0.0, "total_correct": 0,
                               "total_predicted": 0, "total_ground_truth": 1}
    assert scores["types"] == {name: 0 for name in COUNTS}
    assert text2onto_metrics({}, {}) == {"terms": {name: 0 for name in COUNTS}, "types": {name: 0 for name in COUNTS}}


def test_term_typing_metrics_compares_term_and_type_pairs():
    y_true = [{"term": "Cheddar", "types": ["Cheese", "food"]}, {"term": "brie", "types": ["cheese"]}]
    y_pred = [{"term": " cheddar ", "types": ["cheese "]}, {"term": "cheddar", "types": ["cheese"]},
              {"term": "brie", "types": ["fruit"]}]
    assert term_typing_metrics(y_true, y_pred) == pytest.approx({
        "f1_score": 0.4, "precision": 0.5, "recall": 1 / 3, "total_correct": 1, "total_predicted": 2,
        "total_ground_truth": 3})
    assert term_typing_metrics([], []) == {name: 0 for name in COUNTS}


def test_taxonomy_discovery_metrics_compares_parent_child_pairs():
    y_true = [{"parent": "Cheese", "child": "Cheddar"}, {"parent": "cheese", "child": "brie"}]
    y_pred = [{"parent": "cheese", "child": "cheddar"}, {"parent": "CHEESE", "child": "CHEDDAR"},
              {"parent": "food", "child": "brie"}]
    assert taxonomy_discovery_metrics(y_true, y_pred) == pytest.approx({
        "f1_score": 0.4, "precision": 1 / 3, "recall": 0.5, "total_correct": 1, "total_predicted": 3,
        "total_ground_truth": 2})
    assert taxonomy_discovery_metrics(y_true, [{"parent": "cheddar", "child": "cheese"}])["total_correct"] == 0
    assert taxonomy_discovery_metrics([], []) == {name: 0 for name in COUNTS}


def test_non_taxonomic_re_metrics_counts_symmetric_relations_both_ways():
    y_true = [{"head": "Paris", "relation": "sameAs", "tail": "City of Light"},
              {"head": "cheddar", "relation": "made from", "tail": "milk"}]
    y_pred = [{"head": " city of light", "relation": "SameAs", "tail": "paris "},
              {"head": "milk", "relation": "made from", "tail": "cheddar"}]
    assert non_taxonomic_re_metrics(y_true, y_pred) == pytest.approx({
        "f1_score": 2 / 3, "precision": 2 / 3, "recall": 2 / 3, "total_correct": 2, "total_predicted": 3,
        "total_ground_truth": 3})
    assert non_taxonomic_re_metrics([], []) == {name: 0 for name in COUNTS}


@pytest.mark.parametrize("relation", ["equivalentClass", "sameAs", "disjointWith"])
def test_non_taxonomic_re_metrics_symmetric_relations(relation):
    assert relation.lower() in SYMMETRIC_RELATIONS
    y_true = [{"head": "a", "relation": relation, "tail": "b"}]
    y_pred = [{"head": "b", "relation": relation, "tail": "a"}]
    assert non_taxonomic_re_metrics(y_true, y_pred)["f1_score"] == 1.0


@pytest.mark.parametrize("task, function_name", [
    ("text2onto", "text2onto_metrics"),
    ("ontology_construction", "primitive_ontology_metrics"),
    ("ontology_expansion", "primitive_ontology_metrics"),
    ("term-typing", "term_typing_metrics"),
    ("taxonomy-discovery", "taxonomy_discovery_metrics"),
    ("non-taxonomic-re", "non_taxonomic_re_metrics"),
])
def test_evaluation_report_picks_the_metric_for_each_task(monkeypatch, task, function_name):
    monkeypatch.setattr(EVALUATE, function_name, lambda y_true, y_pred: (function_name, y_true, y_pred))
    assert evaluation_report("gold", "predicted", task=task) == (function_name, "gold", "predicted")


@pytest.mark.parametrize("task", ["ontology_construction", "ontology_expansion"])
def test_evaluation_report_scores_the_primitive_ontology_tasks(monkeypatch, fake_embedder, task):
    monkeypatch.setattr(metrics, "load_embedding_model", lambda: fake_embedder)
    report = evaluation_report(GOLD, GOLD, task=task)
    assert report == {match_type: {name: 1.0 for name in SCORES} for match_type in MATCH_TYPES}


def test_evaluation_report_rejects_an_unknown_task():
    with pytest.raises(ValueError, match="unknown task"):
        evaluation_report([], [], task="term_typing")
