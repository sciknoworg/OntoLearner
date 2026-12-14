# Copyright (c) 2025 SciKnowOrg
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      https://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from typing import List, Dict, Tuple, Set, Any, Union, Callable
import networkx as nx
import numpy as np
from collections import defaultdict
from rapidfuzz import fuzz
from scipy.optimize import linear_sum_assignment
from sentence_transformers import SentenceTransformer

SYMMETRIC_RELATIONS = {"equivalentclass", "sameas", "disjointwith"}

def normalize_term(text: str) -> str:
    """
    Lowercase a term, remove the spaces at both ends and turn runs of spaces into one.

    Args:
        text: The term. Anything else is turned into text first.

    Returns:
        The normalized term.

    Example:
        >>> normalize_term("  Blood   Vessel ")
        'blood vessel'
    """
    return " ".join(str(text).lower().strip().split())

def normalize_triples(triples: List[List[str]]) -> List[Tuple[str, str, str]]:
    """
    Normalize every term of every triple with ``normalize_term``.

    Args:
        triples: ``[subject, relation, object]`` triples.

    Returns:
        The triples as tuples of normalized terms, in the same order.

    Example:
        >>> normalize_triples([["Cheddar", "is-a", " Cheese"]])
        [('cheddar', 'is-a', 'cheese')]
    """
    return [tuple(normalize_term(x) for x in triple) for triple in triples]

def edge_f1(gold_edges: List[Tuple[str, str, str]], pred_edges: List[Tuple[str, str, str]]) -> float:
    """
    Compare predicted triples with reference triples exactly and return the F1 score.

    A triple that appears more than once counts once. Two empty lists score 1.0; if only one is empty, the score
    is 0.0.

    Args:
        gold_edges: The reference triples.
        pred_edges: The predicted triples.

    Returns:
        The F1 score, from 0.0 to 1.0.

    Example:
        >>> edge_f1([("cheddar", "is-a", "cheese"), ("brie", "is-a", "cheese")], [("cheddar", "is-a", "cheese")])
        0.6666666666666666
    """
    gold_set, pred_set = set(gold_edges), set(pred_edges)
    intersection = gold_set & pred_set
    if not gold_set and not pred_set:
        return 1.0
    if not gold_set or not pred_set:
        return 0.0
    precision = len(intersection) / len(pred_set)
    recall = len(intersection) / len(gold_set)
    return 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0

def get_neighborhood(triples: List[Tuple[str, str, str]]) -> Dict[str, Set]:
    """
    List the neighbours of each term: the triples that start at it and the triples that end at it.

    Args:
        triples: ``(subject, relation, object)`` triples.

    Returns:
        A dict from each term to a set of ``("OUT", relation, object)`` and ``("IN", relation, subject)`` entries.

    Example:
        >>> dict(get_neighborhood([("cheddar", "is-a", "cheese")]))
        {'cheddar': {('OUT', 'is-a', 'cheese')}, 'cheese': {('IN', 'is-a', 'cheddar')}}
    """
    neighborhood = defaultdict(set)
    for subject, predicate, obj in triples:
        neighborhood[subject].add(("OUT", predicate, obj))
        neighborhood[obj].add(("IN", predicate, subject))
    return neighborhood

def neighborhood_similarity(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]]) -> float:
    """
    Compare the neighbours of each term in reference and predicted triples.

    For each term that appears in either list, the score is the share of its neighbours (``get_neighborhood``) that
    it has in both lists, out of those it has in either. The result is the average over all terms.

    Args:
        gold: The reference triples.
        pred: The predicted triples.

    Returns:
        The average score, from 0.0 to 1.0; 0.0 when there are no terms.

    Example:
        >>> gold = [("cheddar", "is-a", "cheese"), ("brie", "is-a", "cheese")]
        >>> neighborhood_similarity(gold, [("cheddar", "is-a", "cheese")])
        0.5
    """
    gold_neighborhood, pred_neighborhood = get_neighborhood(gold), get_neighborhood(pred)
    scores = []
    for node in set(gold_neighborhood.keys()) | set(pred_neighborhood.keys()):
        gold_neighbors = gold_neighborhood.get(node, set())
        pred_neighbors = pred_neighborhood.get(node, set())
        union = gold_neighbors | pred_neighbors
        if not union:
            continue
        scores.append(len(gold_neighbors & pred_neighbors) / len(union))
    return sum(scores) / len(scores) if scores else 0.0

def build_taxonomy_graph(triples: List[Tuple[str, str, str]],
                         taxonomy_relations: Tuple[str, ...] = ("is-a",)) -> nx.DiGraph:
    """
    Build the taxonomy of the triples as a directed graph, with an edge from child to parent.

    Args:
        triples: ``(subject, relation, object)`` triples. Relations are compared exactly, so normalize them first.
        taxonomy_relations: The relations that make up the taxonomy. Triples with other relations are left out.

    Returns:
        A ``networkx.DiGraph``.

    Example:
        >>> graph = build_taxonomy_graph([("cheddar", "is-a", "cheese"), ("cheddar", "made from", "milk")])
        >>> list(graph.edges())
        [('cheddar', 'cheese')]
    """
    graph = nx.DiGraph()
    for subject, predicate, obj in triples:
        if predicate in taxonomy_relations:
            graph.add_edge(subject, obj)
    return graph

def taxonomy_similarity(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                        taxonomy_relations: Tuple[str, ...] = ("is-a",)) -> float:
    """
    Compare the taxonomies of reference and predicted triples (see ``build_taxonomy_graph``).

    For each term in either taxonomy, the score is the share of the terms above and below it (its ancestors and
    descendants) that are the same in both taxonomies, out of those in either. The result is the average over the
    terms that have any.

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        taxonomy_relations: The relations that make up the taxonomy.

    Returns:
        The average score, from 0.0 to 1.0; 0.0 when there are no taxonomy triples.

    Example:
        >>> gold = [("cheddar", "is-a", "cheese"), ("cheese", "is-a", "food")]
        >>> taxonomy_similarity(gold, [("cheddar", "is-a", "cheese")])
        0.3333333333333333
    """
    gold_graph = build_taxonomy_graph(gold, taxonomy_relations)
    pred_graph = build_taxonomy_graph(pred, taxonomy_relations)
    scores = []
    for node in set(gold_graph.nodes()) | set(pred_graph.nodes()):
        gold_relations = (
            nx.ancestors(gold_graph, node) | nx.descendants(gold_graph, node)
        ) if node in gold_graph else set()
        pred_relations = (
            nx.ancestors(pred_graph, node) | nx.descendants(pred_graph, node)
        ) if node in pred_graph else set()
        union = gold_relations | pred_relations
        if not union:
            continue
        scores.append(len(gold_relations & pred_relations) / len(union))
    return sum(scores) / len(scores) if scores else 0.0

def graph_scores(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                 taxonomy_relations: Tuple[str, ...] = ("is-a",)) -> Dict[str, float]:
    """
    Score predicted triples against reference triples as graphs.

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        taxonomy_relations: The relations that make up the taxonomy, for ``taxonomy_similarity``.

    Returns:
        ``edge_f1``, ``neighborhood_similarity`` and ``taxonomy_similarity`` (see these functions), and
        ``graph_similarity``, the average of the three. Each is from 0.0 to 1.0.

    Example:
        >>> scores = graph_scores([("cheddar", "is-a", "cheese")], [("cheddar", "is-a", "cheese")])
        >>> scores["graph_similarity"]
        1.0
    """
    edge_score = edge_f1(gold, pred)
    neighborhood_score = neighborhood_similarity(gold, pred)
    taxonomy_score = taxonomy_similarity(gold, pred, taxonomy_relations)
    return {
        "edge_f1": edge_score,
        "neighborhood_similarity": neighborhood_score,
        "taxonomy_similarity": taxonomy_score,
        "graph_similarity": (edge_score + neighborhood_score + taxonomy_score) / 3,
    }

def triple_similarity_fuzzy(t1: Tuple[str, str, str], t2: Tuple[str, str, str]) -> float:
    """
    Compare the spelling of two triples: the average of how alike their subjects, relations and objects are.

    How alike two terms are is ``rapidfuzz``'s ``fuzz.ratio``, scaled from 0 to 1.

    Args:
        t1: A triple.
        t2: Another triple.

    Returns:
        From 0.0 (nothing in common) to 1.0 (the same).

    Example:
        >>> round(triple_similarity_fuzzy(("cheddar", "is-a", "cheese"), ("cheddar", "is-a", "cheeses")), 3)
        0.974
    """
    subject_score = fuzz.ratio(t1[0], t2[0]) / 100
    predicate_score = fuzz.ratio(t1[1], t2[1]) / 100
    object_score = fuzz.ratio(t1[2], t2[2]) / 100
    return (subject_score + predicate_score + object_score) / 3

def align_triples(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                  similarity: Callable[[Tuple[str, str, str], Tuple[str, str, str]], float],
                  threshold: float) -> List[Tuple[str, str, str]]:
    """
    Pair each predicted triple with at most one reference triple, and replace it with that triple if they are
    similar enough.

    The pairing with the highest total similarity is found with ``scipy.optimize.linear_sum_assignment``. A paired
    predicted triple whose similarity is at least ``threshold`` is replaced by its reference triple; the others stay
    as they are. Scoring the result with ``graph_scores`` then counts near matches as matches.

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        similarity: A function that takes a predicted triple and a reference triple and returns how similar they
            are, at most 1.0, such as ``triple_similarity_fuzzy``.
        threshold: The lowest similarity at which a predicted triple is replaced.

    Returns:
        The predicted triples in the same order, with the replaced ones. If either list is empty, ``pred`` is
        returned as it is.

    Example:
        >>> gold, pred = [("cheddar", "is-a", "cheese")], [("chedar", "is-a", "cheese")]
        >>> align_triples(gold, pred, triple_similarity_fuzzy, threshold=0.9)
        [('cheddar', 'is-a', 'cheese')]
    """
    if not gold or not pred:
        return pred
    cost_matrix = np.zeros((len(pred), len(gold)))
    for i, predicted_triple in enumerate(pred):
        for j, gold_triple in enumerate(gold):
            cost_matrix[i, j] = 1.0 - similarity(predicted_triple, gold_triple)
    row_indices, col_indices = linear_sum_assignment(cost_matrix)
    aligned = list(pred)
    for row, col in zip(row_indices, col_indices):
        if 1.0 - cost_matrix[row, col] >= threshold:
            aligned[row] = gold[col]
    return aligned

def align_triples_fuzzy(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                        threshold: float) -> List[Tuple[str, str, str]]:
    """
    Replace predicted triples with the reference triples they are spelled like (``align_triples`` with
    ``triple_similarity_fuzzy``).

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        threshold: The lowest similarity, from 0 to 1, at which a predicted triple is replaced.

    Returns:
        The predicted triples in the same order, with the replaced ones.

    Example:
        >>> align_triples_fuzzy([("cheddar", "is-a", "cheese")], [("chedar", "is-a", "cheese")], threshold=0.9)
        [('cheddar', 'is-a', 'cheese')]
    """
    return align_triples(gold, pred, triple_similarity_fuzzy, threshold)

def load_embedding_model(model_id: str = "nomic-ai/nomic-embed-text-v1.5") -> SentenceTransformer:
    """
    Load the sentence embedding model for semantic matching.

    The model is downloaded the first time. It is loaded with ``trust_remote_code=True``, which the default model
    needs: this runs code from the model's Hugging Face page.

    Args:
        model_id: The Hugging Face model.

    Returns:
        The model.
    """
    return SentenceTransformer(model_id, trust_remote_code=True)

def build_embeddings(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                     model: Any) -> Dict[str, np.ndarray]:
    """
    Embed every term of the reference and predicted triples, once each.

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        model: A sentence-transformers model, such as the one from ``load_embedding_model``.

    Returns:
        A dict from each term to its embedding, of length 1; empty when there are no terms.
    """
    terms = set()
    for triple in gold + pred:
        terms.update(triple)
    terms = sorted(terms)
    if not terms:
        return {}
    vectors = model.encode(
        terms, normalize_embeddings=True, convert_to_numpy=True
    )
    return dict(zip(terms, vectors))

def triple_similarity_semantic(t1: Tuple[str, str, str], t2: Tuple[str, str, str],
                               embeddings: Dict[str, np.ndarray]) -> float:
    """
    Compare the meaning of two triples: the average cosine similarity of their subjects, relations and objects.

    Args:
        t1: A triple.
        t2: Another triple.
        embeddings: The embeddings of their terms, from ``build_embeddings``.

    Returns:
        From -1.0 to 1.0; 1.0 when the terms are the same.

    Raises:
        KeyError: If a term has no embedding.
    """
    subject_score = np.dot(embeddings[t1[0]], embeddings[t2[0]])
    predicate_score = np.dot(embeddings[t1[1]], embeddings[t2[1]])
    object_score = np.dot(embeddings[t1[2]], embeddings[t2[2]])
    return float((subject_score + predicate_score + object_score) / 3)

def align_triples_semantic(gold: List[Tuple[str, str, str]], pred: List[Tuple[str, str, str]],
                           embeddings: Dict[str, np.ndarray], threshold: float) -> List[Tuple[str, str, str]]:
    """
    Replace predicted triples with the reference triples they mean the same as (``align_triples`` with
    ``triple_similarity_semantic``).

    Args:
        gold: The reference triples.
        pred: The predicted triples.
        embeddings: The embeddings of all their terms, from ``build_embeddings``.
        threshold: The lowest cosine similarity, at most 1, at which a predicted triple is replaced.

    Returns:
        The predicted triples in the same order, with the replaced ones.

    Raises:
        KeyError: If a term has no embedding.
    """
    return align_triples(gold, pred, lambda p, g: triple_similarity_semantic(p, g, embeddings), threshold)

def primitive_ontology_metrics(
        y_true: List[List[str]] | List[Dict[str, Any]],
        y_pred: List[List[str]] | List[Dict[str, Any]],
        fuzzy_threshold: float = 0.90,
        semantic_threshold: float = 0.90,
        embedding_model: Any = None
) -> Dict[str, Dict[str, float]]:
    """
    Score predicted triples against reference triples as graphs, with exact, fuzzy and semantic matching.

    Both inputs are lists of ``[subject, relation, object]`` triples, or both are lists of records: dicts with an
    ``"id"`` and the triples under ``"primitive-ontology-triples"`` (or ``"extended-primitive-ontology-triples"`` if
    the first reference record has no ``"primitive-ontology-triples"``). Records are paired by ``"id"`` and scored one
    by one, and the scores are averaged.

    All terms are lowercased and their spaces tidied first (``normalize_triples``). Then the triples are compared in
    three ways:

    * ``exact_match``: as they are.
    * ``fuzzy_match``: a predicted triple spelled like a reference triple counts as that triple
      (``align_triples_fuzzy``).
    * ``semantic_match``: a predicted triple that means the same as a reference triple counts as that triple
      (``align_triples_semantic``).

    Each way gives the four scores of ``graph_scores``.

    Args:
        y_true: The reference triples or records.
        y_pred: The predicted triples or records, in the same form as ``y_true``.
        fuzzy_threshold: The lowest spelling similarity (``triple_similarity_fuzzy``, from 0 to 1) at which a
            predicted triple counts as a reference triple.
        semantic_threshold: The lowest meaning similarity (``triple_similarity_semantic``, at most 1) at which a
            predicted triple counts as a reference triple.
        embedding_model: A sentence-transformers model for semantic matching. ``None`` loads the default model with
            ``load_embedding_model``, only if there are triples to compare, and once for all records.

    Returns:
        ``{"exact_match": {...}, "semantic_match": {...}, "fuzzy_match": {...}}``, each with the scores
        ``edge_f1``, ``neighborhood_similarity``, ``taxonomy_similarity`` and ``graph_similarity``, from 0.0 to 1.0.

    Raises:
        ValueError: If one input holds records and the other triples, an ``"id"`` appears twice, or the two inputs
            have different ids.

    Example::

        y_true = [["Cheddar", "is-a", "cheese"], ["cheese", "is-a", "food"]]
        y_pred = [["cheddar", "is-a", "cheeses"]]
        scores = primitive_ontology_metrics(y_true, y_pred)  # downloads the default embedding model the first time
        scores["exact_match"]["edge_f1"]  # 0.0
        scores["fuzzy_match"]["edge_f1"]  # 0.666..., since "cheeses" is spelled like "cheese"
    """
    true_records = bool(y_true) and isinstance(y_true[0], dict)
    pred_records = bool(y_pred) and isinstance(y_pred[0], dict)
    if true_records or pred_records:
        if not true_records or not pred_records:
            raise ValueError("Ground truth and predictions must use the same format.")
        target = (
            "primitive-ontology-triples"
            if "primitive-ontology-triples" in y_true[0]
            else "extended-primitive-ontology-triples"
        )
        gold_by_id = {item["id"]: item[target] for item in y_true}
        pred_by_id = {item["id"]: item[target] for item in y_pred}
        if len(gold_by_id) != len(y_true) or len(pred_by_id) != len(y_pred):
            raise ValueError("Duplicate sample identifiers in evaluation data.")
        if gold_by_id.keys() != pred_by_id.keys():
            raise ValueError("Ground-truth and prediction identifiers do not match.")
        if embedding_model is None and any(
                gold_by_id[item_id] and pred_by_id[item_id]
                for item_id in gold_by_id
        ):
            embedding_model = load_embedding_model()
        record_scores = [
            primitive_ontology_metrics(
                y_true=gold_by_id[item_id],
                y_pred=pred_by_id[item_id],
                fuzzy_threshold=fuzzy_threshold,
                semantic_threshold=semantic_threshold,
                embedding_model=embedding_model,
            )
            for item_id in gold_by_id
        ]
        return {
            match_type: {
                metric: sum(
                    scores[match_type][metric] for scores in record_scores
                ) / len(record_scores)
                for metric in record_scores[0][match_type]
            }
            for match_type in ("exact_match", "semantic_match", "fuzzy_match")
        }
    gold = normalize_triples(y_true)
    predicted = normalize_triples(y_pred)
    exact_scores = graph_scores(gold, predicted)
    fuzzy_aligned = align_triples_fuzzy(gold, predicted, threshold=fuzzy_threshold)
    fuzzy_scores = graph_scores(gold, fuzzy_aligned)
    if gold and predicted:
        if embedding_model is None:
            embedding_model = load_embedding_model()
        embeddings = build_embeddings(gold, predicted, embedding_model)
        semantic_aligned = align_triples_semantic(
            gold, predicted, embeddings, threshold=semantic_threshold
        )
    else:
        semantic_aligned = predicted
    semantic_scores = graph_scores(gold, semantic_aligned)
    return {
        "exact_match": exact_scores,
        "semantic_match": semantic_scores,
        "fuzzy_match": fuzzy_scores,
    }

def text2onto_metrics(
    y_true: Dict[str, Any],
    y_pred: Dict[str, Any],
    similarity_threshold: float = 0.8
) -> Dict[str, Any]:
    """
    Expects:
      y_true = {"terms": [{"doc_id": str, "term": str}, ...],
               "types": [{"doc_id": str, "type": str}, ...]}
      y_pred = same shape

    Returns:
      {"terms": {...}, "types": {...}}
    """

    def jaccard_similarity(text_a: str, text_b: str) -> float:
        tokens_a = set(text_a.lower().split())
        tokens_b = set(text_b.lower().split())
        if not tokens_a and not tokens_b:
            return 1.0
        return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)

    def pairs_to_strings(rows: List[Dict[str, str]], value_key: str) -> List[str]:
        paired_strings: List[str] = []
        for row in rows or []:
            doc_id = (row.get("doc_id") or "").strip()
            value = (row.get(value_key) or "").strip()
            if doc_id and value:
                # keep doc association + allow token Jaccard
                paired_strings.append(f"{doc_id} {value}")
        return paired_strings

    def score_list(ground_truth_items: List[str], predicted_items: List[str]) -> Dict[str, Union[float, int]]:
        matched_ground_truth_indices: Set[int] = set()
        matched_predicted_indices: Set[int] = set()

        for predicted_index, predicted_item in enumerate(predicted_items):
            for ground_truth_index, ground_truth_item in enumerate(ground_truth_items):
                if ground_truth_index in matched_ground_truth_indices:
                    continue

                if jaccard_similarity(predicted_item, ground_truth_item) >= similarity_threshold:
                    matched_predicted_indices.add(predicted_index)
                    matched_ground_truth_indices.add(ground_truth_index)
                    break

        total_correct = len(matched_predicted_indices)
        total_predicted = len(predicted_items)
        total_ground_truth = len(ground_truth_items)

        precision = total_correct / total_predicted if total_predicted else 0.0
        recall = total_correct / total_ground_truth if total_ground_truth else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

        return {
            "f1_score": f1,
            "precision": precision,
            "recall": recall,
            "total_correct": total_correct,
            "total_predicted": total_predicted,
            "total_ground_truth": total_ground_truth,
        }

    ground_truth_terms = pairs_to_strings(y_true.get("terms", []), "term")
    predicted_terms = pairs_to_strings(y_pred.get("terms", []), "term")
    ground_truth_types = pairs_to_strings(y_true.get("types", []), "type")
    predicted_types = pairs_to_strings(y_pred.get("types", []), "type")

    terms_metrics = score_list(ground_truth_terms, predicted_terms)
    types_metrics = score_list(ground_truth_types, predicted_types)

    return {
        "terms": terms_metrics,
        "types": types_metrics,
    }

def term_typing_metrics(y_true: List[Dict[str, List[str]]], y_pred: List[Dict[str, List[str]]]) -> Dict[str, float | int]:
    """
    Compute precision, recall, and F1-score for term typing
    using (term, type) pair-level matching instead of ID-based lookups.

    Args:
        y_true: List of ground truth dicts, each with keys {"term": str, "types": List[str]}
        y_pred: List of predicted dicts, same format as y_true

    Returns:
        Dict: Containing precision, recall, and F1-score
    """
    # Flatten all (term, type) pairs from both y_true and y_pred
    true_pairs = set(
        (item["term"].strip().lower(), t.strip().lower())
        for item in y_true for t in item["types"]
    )
    pred_pairs = set(
        (item["term"].strip().lower(), t.strip().lower())
        for item in y_pred for t in item["types"]
    )
    correct_pairs = true_pairs.intersection(pred_pairs)
    total_correct = len(correct_pairs)
    total_predicted = len(pred_pairs)
    total_ground_truth = len(true_pairs)
    precision = total_correct / total_predicted if total_predicted > 0 else 0.0
    recall = total_correct / total_ground_truth if total_ground_truth > 0 else 0.0
    f1_score = (2 * precision * recall) / (precision + recall) if (precision + recall) > 0 else 0.0

    return {
        "f1_score": f1_score,
        "precision": precision,
        "recall": recall,
        "total_correct": total_correct,
        "total_predicted": total_predicted,
        "total_ground_truth": total_ground_truth
    }

def taxonomy_discovery_metrics(y_true: List[Dict[str, str]], y_pred: List[Dict[str, str]]) -> Dict[str, float | int]:
    total_predicted = len(y_pred)
    total_ground_truth = len(y_true)
    # Convert ground truth and predictions to sets of tuples for easy comparison
    ground_truth_set = {(item["parent"].lower(), item["child"].lower()) for item in y_true}
    predictions_set = {(item["parent"].lower(), item["child"].lower()) for item in y_pred}
    # Calculate correctly predicted pairs (intersection of sets)
    correct_predictions = ground_truth_set.intersection(predictions_set)
    total_correct = len(correct_predictions)
    # Calculate precision, recall, and F1-score
    precision = total_correct / total_predicted if total_predicted > 0 else 0
    recall = total_correct / total_ground_truth if total_ground_truth > 0 else 0
    if precision + recall > 0:
        f1_score = 2 * (precision * recall) / (precision + recall)
    else:
        f1_score = 0
    return {
        "f1_score": f1_score,
        "precision": precision,
        "recall": recall,
        "total_correct": total_correct,
        "total_predicted": total_predicted,
        "total_ground_truth": total_ground_truth
    }


def non_taxonomic_re_metrics(y_true: List[Dict[str, str]], y_pred: List[Dict[str, str]]) -> Dict[str, float | int]:
    def normalize_triple(item: Dict[str, str]) -> Tuple[str, str, str]:
        return (
            item["head"].strip().lower(),
            item["relation"].strip().lower(),
            item["tail"].strip().lower()
        )

    def expand_symmetric(triples: Set[Tuple[str, str, str]]) -> Set[Tuple[str, str, str]]:
        expanded = set()
        for h, r, t in triples:
            expanded.add((h, r, t))
            if r in SYMMETRIC_RELATIONS:
                expanded.add((t, r, h))  # add reverse for symmetric
        return expanded

    gt_set = expand_symmetric({normalize_triple(item) for item in y_true})
    pred_set = expand_symmetric({normalize_triple(item) for item in y_pred})

    correct = gt_set & pred_set
    total_correct = len(correct)
    total_predicted = len(pred_set)
    total_ground_truth = len(gt_set)

    precision = total_correct / total_predicted if total_predicted else 0
    recall = total_correct / total_ground_truth if total_ground_truth else 0
    f1_score = 2 * (precision * recall) / (precision + recall) if (precision + recall) else 0

    return {
        "f1_score": f1_score,
        "precision": precision,
        "recall": recall,
        "total_correct": total_correct,
        "total_predicted": total_predicted,
        "total_ground_truth": total_ground_truth
    }
