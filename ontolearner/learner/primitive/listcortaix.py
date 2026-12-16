# Copyright (c) 2026 SciKnowOrg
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

import hashlib
import json
import logging
import random
from collections import defaultdict
from itertools import combinations
from typing import Any, Dict, List, Optional, Set, Tuple
from ...base import PrimitiveOntologyLearner
from ..term_typing.listcortaix import LISTCortAIxTermTypingLearner
from ..text2onto.listcortaix import LISTCortAIxBaseLearner, LISTCortAIxText2OntoLearner

class LISTCortAIxBasePrimitiveLearner(PrimitiveOntologyLearner, LISTCortAIxBaseLearner):
    """
    Shared base class for the LISTCortAIx ontology construction learners (``task="ontology_construction"``).

    Each document goes through five steps, each with few-shot examples retrieved from similar training documents:

    1. Term extraction and 2. type extraction, with ``LISTCortAIxText2OntoLearner``.
    3. Term typing with the full document as context, with ``LISTCortAIxTermTypingLearner``; predicted types are snapped to the extracted types.
    4. Taxonomy discovery: every ordered pair of a document's extracted types is a candidate. Candidates are grouped by child and the LLM labels
    each pair as is-a, related but not is-a, or invalid, after contrastive examples ("A is a B, but A is not C").
    5. Non-taxonomic relations: the LLM extracts relations between the document's types from the text, after similar training documents with
    their relations. A TF-IDF gate can skip documents predicted to have none.

    The final ontology of a document is the union of its instance-of, is-a and non-taxonomic triples. Subclasses decide which model extracts
    the non-taxonomic relations (``call_relation_llm``) and whether the relation prompt gets a domain description (``describe_domain``).

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> learner = LISTCortAIxPrimitiveLearner(model_id="Qwen/Qwen3.5-27B", client=client)
        >>> learner.load()
        >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
        >>> predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)
    """

    def __init__(
        self,
        text2onto_learner: Optional[LISTCortAIxText2OntoLearner] = None,
        term_typing_learner: Optional[LISTCortAIxTermTypingLearner] = None,
        taxonomy_batch_size: int = 10,
        taxonomy_k_examples: int = 3,
        taxonomy_max_positive_examples: int = 20,
        taxonomy_max_negative_examples: int = 20,
        taxonomy_example_seed: int = 13,
        taxonomy_thinking: bool = False,
        taxonomy_system_prompt: Optional[str] = None,
        relation_k_examples: int = 10,
        relation_examples_with_text: bool = True,
        relation_gate: bool = True,
        relation_gate_threshold: Optional[float] = 0.65,
        relation_system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the reused learners and the taxonomy and relation settings.

        Args:
            text2onto_learner: Term and type extraction learner; ``None`` builds one with the shared model settings.
            term_typing_learner: Term typing learner; ``None`` builds one with the shared model settings.
            taxonomy_batch_size: Candidate (parent, child) pairs per LLM call.
            taxonomy_k_examples: Similar training documents whose is-a pairs are shown as examples.
            taxonomy_max_positive_examples: Most is-a example pairs per document.
            taxonomy_max_negative_examples: Most negative example pairs per document, built from the positive ones.
            taxonomy_example_seed: Seed for picking negative examples.
            taxonomy_thinking: Let the model reason before labelling pairs.
            taxonomy_system_prompt: System prompt for taxonomy discovery; ``None`` uses the default.
            relation_k_examples: Similar training documents shown with their relations (0 turns examples off).
            relation_examples_with_text: Show each example document's text (first 800 characters).
            relation_gate: Train a relation gate in ``fit`` and skip documents it predicts to have no relation.
            relation_gate_threshold: Score a document needs from the relation gate to be sent to the LLM; ``None`` tunes it by cross-validation (see ``gate_cv_folds`` and ``gate_min_recall``).
            relation_system_prompt: System prompt for relation extraction; ``None`` uses the default.
            **kwargs: Model access and shared settings for LISTCortAIxBaseLearner, also used by the text2onto and term typing learners built here.
        """
        super().__init__(**kwargs)
        # Settings shared with the text2onto and term typing learners
        shared = {
            "model_id": self.model_id, "api_key": self.api_key, "base_url": self.base_url, "client": self._client, "llm_profile": self.llm_profile, "reasoning_effort": self.reasoning_effort,
            "temperature": self.temperature, "top_p": self.top_p, "top_k": self.top_k, "min_p": self.min_p, "presence_penalty": self.presence_penalty, "repetition_penalty": self.repetition_penalty,
            "max_tokens": self.max_tokens, "thinking_budget": self.thinking_budget, "json_mode": self.json_mode, "request_timeout": self.request_timeout, "max_request_attempts": self.max_request_attempts,
            "max_consecutive_errors": self.max_consecutive_errors, "workers": self.workers, "embedding_model_id": self.embedding_model_id, "embedding_batch_size": self.embedding_batch_size,
            "gate_cv_folds": self.gate_cv_folds, "gate_min_recall": self.gate_min_recall,
        }
        self.text2onto_learner = text2onto_learner or LISTCortAIxText2OntoLearner(**shared)
        self.term_typing_learner = term_typing_learner or LISTCortAIxTermTypingLearner(**shared)

        # Taxonomy discovery
        self.taxonomy_batch_size = taxonomy_batch_size
        self.taxonomy_k_examples = taxonomy_k_examples
        self.taxonomy_max_positive_examples = taxonomy_max_positive_examples
        self.taxonomy_max_negative_examples = taxonomy_max_negative_examples
        self.taxonomy_example_seed = taxonomy_example_seed
        self.taxonomy_thinking = taxonomy_thinking

        # Non-taxonomic relations
        self.relation_k_examples = relation_k_examples
        self.relation_examples_with_text = relation_examples_with_text
        self.relation_gate = relation_gate
        self.relation_gate_threshold = relation_gate_threshold

        # Default taxonomy prompt: three-way labelling of candidate pairs with a direction check
        self.taxonomy_system_prompt = taxonomy_system_prompt or (
            "You are an expert ontology engineer performing taxonomy discovery.\n"
            "For each concept pair (A, B) you are asked: \"What is the relation between A and B?\"\n""\n"
            "A valid taxonomic parent-child relation means:\n"
            "every instance of B is necessarily an instance of A "
            "(strict subsumption: B ⊆ A).\n""\n"
            "Critically check the direction: if \"every B is an A\" is true but \"every A is "
            "a B\" is false, then A is the parent and B is the child.\n""\n"
            "Classify each pair into exactly one of these three labels:\n""\n"
            "1. TAXONOMIC_IS_A\n"
            "Use this label only if A is a strict parent of B:\n"
            "every B is an A, but NOT every A is a B.\n""\n"
            "2. RELATED_BUT_NOT_TAXONOMIC\n"
            "Use this label if A and B are semantically or scientifically related, but A is "
            "not a strict parent of B.\n"
            "This includes cases such as association, part-of, co-occurrence, thematic "
            "similarity, causal relation, mechanism relation, process-outcome relation, "
            "or domain-related relation.\n""\n"
            "3. INVALID_OR_UNCLEAR\n"
            "Use this label if there is no clear relation between A and B, if the relation "
            "is too ambiguous, if the reverse taxonomic direction holds, or if both "
            "directions hold as equivalent concepts.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\n"
            "  \"results\": [\n"
            "    {\n"
            "      \"pair_index\": <int>,\n"
            "      \"parent\": \"<concept>\",\n"
            "      \"child\": \"<concept>\",\n"
            "      \"relation_label\": \"TAXONOMIC_IS_A|RELATED_BUT_NOT_TAXONOMIC|INVALID_OR_UNCLEAR\"\n"
            "    }\n"
            "  ]\n"
            "}\n""\n"
            "Rules:\n"
            "- Include one entry per pair in the same order as the input.\n"
            "- relation_label=TAXONOMIC_IS_A means: every [child] is a [parent], but NOT "
            "every [parent] is a [child].\n"
            "- If the reverse direction holds, mark INVALID_OR_UNCLEAR.\n"
            "- If both directions hold, mark INVALID_OR_UNCLEAR because the concepts are "
            "equivalent, not parent-child.\n"
            "- Be conservative: use TAXONOMIC_IS_A only when the subsumption is unambiguous.\n"
        )
        # Default relation prompt: context-grounded relations between the document's types
        self.relation_system_prompt = relation_system_prompt or (
            "You are an expert ontology engineer. You are given a document and the list of its "
            "ontological TYPES (classes). Use the document's CONTEXT to decide which types are "
            "related, and output the non-taxonomic relations that hold between them. Both the "
            "subject and object of every relation MUST be types from the list.\n""\n"
            "Prefer relations the passage STATES or STRONGLY IMPLIES:\n"
            "- alternative names / abbreviations / variants of the same concept → \"equivalent class\" "
            "(e.g. \"X and Y are both …\", \"Y, also called X\", \"X (abbrev. Y)\") [symmetric]\n"
            "- composition → \"has part\" / \"part_of\";  spatial containment → \"located in\"\n"
            "- a class given a formal/scientific id or cross-ontology counterpart → \"database_cross_reference\"\n"
            "- origin / development → \"derives from\" / \"develops_from\";  related but not equal → \"see also\"\n"
            "- a class formally defined here → \"is defined by\" as a self-loop [X, is defined by, X]\n"
            "- a class declared as an individual → [X, type, \"named individual\"]\n""\n"
            "You MAY also assert a structural ontology axiom that clearly follows from the classes' "
            "meaning, but be conservative:\n"
            "- \"equivalent class\" for classes that denote the same concept (synonyms / aliases), "
            "whether explicitly stated or well established.\n"
            "- \"disjoint with\" ONLY for two classes that are mutually exclusive; do NOT assert "
            "disjointness by default across a set of sibling / coordinate types (e.g. do not relate "
            "every pair of measurement units, climate categories, or scales).\n""\n"
            "Use one of these exact labels; only if none fits, a short verb phrase from the text.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\n"
            "  \"triples\": [\n"
            "    {\"subject\": \"<type>\", \"relation\": \"<relation label or verb phrase>\", \"object\": \"<type>\"}\n"
            "  ]\n"
            "}\n"
            "Return an empty triples list if no relation clearly holds."
        )
        self._relation_examples: Dict[str, Dict[str, Any]] = {}
        self._relation_gate: Optional[Dict[str, Any]] = None

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Set the chat model and load one embedding model shared by all steps.

        This method prepares every step for training and prediction, loading the embedding model once and sharing it
        with the reused learners.

        Args:
            model_id: Optional chat model name for every step.
            **kwargs: Additional framework arguments accepted for compatibility.

        Example::

            >>> learner.load()
        """
        super().load(model_id=model_id, **kwargs)
        for learner in (self.text2onto_learner, self.term_typing_learner):
            if model_id:
                learner.model_id = model_id
            if learner.embedding_model_id == self.embedding_model_id:
                learner._embedder = self._get_embedder()

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[List[Dict[str, Any]]]:
        """
        Fit every step on training records, or construct the ontology of each test record.

        Args:
            data: Construction records.
            test: Whether the data is for prediction.

        Returns:
            ``None`` after fitting, else one ``{"id", "primitive-ontology-triples"}`` per record.
        """
        if not test:
            self.fit_records(data)
            return None
        return self.construct_ontologies(data)

    def fit_records(self, records: List[Dict[str, Any]]) -> None:
        """
        Fit every step on training records.

        This method prepares all five steps from the training records, so that each step can show similar training
        documents as examples and skip documents with nothing to extract.

        Args:
            records: Records with ``id``, ``context`` and ``primitive-ontology-triples``.

        Example::

            >>> learner.fit_records(train_records)
        """
        documents = self.build_index_documents(records)
        index = self.build_document_index(documents)
        self.text2onto_learner.fit_documents(documents, document_index=index)
        self.term_typing_learner.fit_term_typings(self.term_typing_learner.build_term_type_pairs(records))
        self._relation_examples = self.build_relation_examples(records)
        # Gate labels: 1 when the document has a relation other than is-a and instance-of
        labels = [
            int(any(
                len(t) == 3 and t[1] not in ("is-a", "instance-of") for t in r.get("primitive-ontology-triples", [])
            ))
            for r in records
        ]
        self._relation_gate = (
            self.train_gate([r["context"] for r in records], labels, self.relation_gate_threshold)
            if self.relation_gate else None
        )

    def construct_ontologies(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Run the five steps and return the triples of each record.

        This method extracts the terms and types of each document, types the terms, finds the is-a and other relations
        between the types, and gathers everything into one ontology per document.

        Args:
            records: Records with ``id`` and ``context``.

        Returns:
            One ``{"id", "primitive-ontology-triples"}`` per record, in input order.

        Example::

            >>> learner.construct_ontologies([{"id": "d1", "context": "Title: Cheeses ..."}])
            >>> # [{'id': 'd1', 'primitive-ontology-triples': [['brie', 'instance-of', 'cheese'], ...]}]
        """
        documents = self.prepare_documents(records)
        terms = self.text2onto_learner.extract_terms(documents)
        types = self.text2onto_learner.extract_types(documents)
        typings = self.term_typing_learner.predict_term_typings(terms, documents=documents, type_vocabulary={t["text"].strip().lower() for t in types})
        taxonomy = self.predict_taxonomy(types, documents)
        relations = self.predict_non_taxonomic_relations(documents, terms, typings, types)
        return self.assemble_triples(records, terms, typings, taxonomy, relations)

    def predict_taxonomy(self, types: List[Dict[str, Any]], documents: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        """
        Find is-a pairs among the extracted types of each document.

        This method asks the language model which types of a document are more specific kinds of its other types, showing similar training documents as examples.

        Args:
            types: Extracted types ``{"text", "source_doc_ids"}``.
            documents: ``{"id", "text"}`` documents, used to retrieve examples.

        Returns:
            ``{"parent", "child", "source_doc_ids"}`` pairs, grouped by document.

        Example::

            >>> types = [{"text": "cheese", "source_doc_ids": ["d1"]}]
            >>> types.append({"text": "soft cheese", "source_doc_ids": ["d1"]})
            >>> learner.predict_taxonomy(types, documents)
            >>> # [{'parent': 'cheese', 'child': 'soft cheese', 'source_doc_ids': ['d1']}]
        """
        doc_to_types: Dict[str, Set[str]] = defaultdict(set)
        for typ in types:
            label = typ["text"].strip()
            if label:
                for doc_id in typ["source_doc_ids"]:
                    doc_to_types[doc_id].add(label)
        # Candidate pairs are every ordered pair of a document's types
        doc_candidates = {
            doc_id: list(dict.fromkeys(
                pair for first, second in combinations(sorted(labels), 2) for pair in ((first, second), (second, first))
            ))
            for doc_id, labels in doc_to_types.items()
            if len(labels) >= 2
        }
        texts = {str(d["id"]): d.get("text", "") for d in documents}
        gold_pairs = {
            (str(p.get("parent", "")).strip(), str(p.get("child", "")).strip())
            for doc in (self._document_index.documents if self._document_index else [])
            for p in doc.get("taxonomic_pairs", []) or []
        }
        tasks = []
        for doc_id, candidates in doc_candidates.items():
            examples = self.retrieve_taxonomy_examples(doc_id, texts.get(doc_id, ""), gold_pairs)
            tasks += [(doc_id, batch, examples) for batch in self.group_pairs_by_child(candidates)]
        confirmed: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for (doc_id, _, _), pairs in self._map_parallel(lambda task: self._label_pairs(task[1], task[2]), tasks, "taxonomy discovery"):
            confirmed[doc_id].extend(pairs)
        results = []
        for doc_id in doc_candidates:
            # Deduplicate the is-a pairs of each document, keeping the first occurrence
            for parent, child in dict.fromkeys(confirmed.get(doc_id, [])):
                results.append({"parent": parent, "child": child, "source_doc_ids": [doc_id]})
        return results

    def retrieve_taxonomy_examples(self, doc_id: str, text: str, gold_pairs: Set[Tuple[str, str]]) -> List[Dict[str, Any]]:
        """
        Build the contrastive examples for one document.

        This method picks is-a pairs from similar training documents as positive examples, and pairs that are not is-a
        as negative examples, so that the model sees both.

        Args:
            doc_id: Target document id, which seeds the negative sampling.
            text: Target document text; its first 500 characters are the query.
            gold_pairs: All training is-a pairs ``(parent, child)``.

        Returns:
            Examples ``{"parent", "child", "is_parent"}``.

        Example::

            >>> learner.retrieve_taxonomy_examples("d1", text, gold_pairs)
            >>> # [{'parent': 'cheese', 'child': 'brie', 'is_parent': True}, ...]
        """
        if not text or self._document_index is None:
            return []
        similar = self._document_index.query(text[:500], k=self.taxonomy_k_examples, required_field="taxonomic_pairs")
        positive: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, str]] = set()
        for doc in similar:
            for pair in doc.get("taxonomic_pairs", []) or []:
                key = (str(pair.get("parent", "")).strip(), str(pair.get("child", "")).strip())
                if key[0] and key[1] and key not in seen:
                    seen.add(key)
                    positive.append({"parent": key[0], "child": key[1], "is_parent": True})
        positive = positive[:max(0, self.taxonomy_max_positive_examples)]
        if self.taxonomy_max_negative_examples <= 0 or len(positive) < 2:
            return positive
        # Negative candidates recombine the positive parents and children
        parents = list(dict.fromkeys(e["parent"] for e in positive))
        children = list(dict.fromkeys(e["child"] for e in positive))
        positive_pairs = {(e["parent"], e["child"]) for e in positive}
        candidates = [
            (parent, child) for parent in parents for child in children
            if parent != child and (parent, child) not in positive_pairs and (parent, child) not in gold_pairs
        ]
        seed = int(hashlib.sha256(f"{self.taxonomy_example_seed}:{doc_id}".encode()).hexdigest()[:16], 16)
        random.Random(seed).shuffle(candidates)
        negative = [{"parent": p, "child": c, "is_parent": False} for p, c in candidates[:self.taxonomy_max_negative_examples]]
        return positive + negative

    def group_pairs_by_child(self, candidates: List[Tuple[str, str]]) -> List[List[Tuple[str, str]]]:
        """
        Split candidate pairs into batches that keep each child's pairs together.

        This method splits the candidate pairs into batches for the language model, keeping the pairs that share a child together where possible.

        Args:
            candidates: Candidate ``(parent, child)`` pairs.

        Returns:
            Batches of at most ``taxonomy_batch_size`` pairs.

        Raises:
            ValueError: If ``taxonomy_batch_size`` is not positive.

        Example::

            >>> learner.group_pairs_by_child([("a", "b"), ("c", "b"), ("b", "a")])
            >>> # [[('a', 'b'), ('c', 'b'), ('b', 'a')]]
        """
        size = self.taxonomy_batch_size
        if size <= 0:
            raise ValueError(f"taxonomy_batch_size must be positive, got {size}")
        by_child: Dict[str, List[Tuple[str, str]]] = {}
        for pair in candidates:
            by_child.setdefault(pair[1], []).append(pair)
        batches: List[List[Tuple[str, str]]] = []
        current: List[Tuple[str, str]] = []
        for child_pairs in by_child.values():
            if len(child_pairs) > size:
                if current:
                    batches.append(current)
                    current = []
                batches.extend(child_pairs[i:i + size] for i in range(0, len(child_pairs), size))
                continue
            if current and len(current) + len(child_pairs) > size:
                batches.append(current)
                current = []
            current.extend(child_pairs)
        if current:
            batches.append(current)
        return batches

    def _label_pairs(self, pairs: List[Tuple[str, str]], examples: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
        """
        Label one batch of candidate pairs and return the is-a pairs.

        Args:
            pairs: Candidate ``(parent, child)`` pairs.
            examples: Contrastive examples from ``retrieve_taxonomy_examples``.

        Returns:
            Pairs labelled ``TAXONOMIC_IS_A``.
        """
        response = self.call_llm_json(self.build_taxonomy_prompt(pairs, examples), self.taxonomy_thinking)
        confirmed = []
        for entry in response.get("results", []):
            if str(entry.get("relation_label", "")).strip().upper() != "TAXONOMIC_IS_A":
                continue
            try:
                index = int(entry.get("pair_index"))
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(pairs) and pairs[index][0] and pairs[index][1]:
                confirmed.append(pairs[index])
        return confirmed

    def build_taxonomy_prompt(self, pairs: List[Tuple[str, str]], examples: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Build the taxonomy prompt for one batch of candidate pairs.

        This method writes the instructions, examples and candidate pairs that are sent to the language model for
        taxonomy discovery.

        Args:
            pairs: Candidate ``(parent, child)`` pairs.
            examples: Contrastive examples from ``retrieve_taxonomy_examples``.

        Returns:
            System and user messages.

        Example::

            >>> messages = learner.build_taxonomy_prompt([("cheese", "brie")], [])
        """
        numbered = "\n".join(
            f"[{i}] Is every {c!r} a {p!r}? → parent={p!r}, child={c!r}" for i, (p, c) in enumerate(pairs)
        )
        user = (
            "For each pair below, classify the relation with exactly one relation_label:\n"
            "TAXONOMIC_IS_A, RELATED_BUT_NOT_TAXONOMIC, or INVALID_OR_UNCLEAR.\n"
            "Use TAXONOMIC_IS_A only when every [child] is a [parent] by definition.\n"
            "Use INVALID_OR_UNCLEAR if the reverse relationship is valid or if the concepts "
            "are equivalent.\n""\n"
            f"{len(pairs)} concept pair(s) to evaluate:\n""\n"
            f"{numbered}"
        )
        if examples:
            # Contrastive statements grouped by child: "'a' is a 'b', but 'a' is not 'c'"
            positive_by_child: Dict[str, List[str]] = {}
            negative_by_child: Dict[str, List[str]] = {}
            for e in examples:
                parent, child = str(e.get("parent", "")).strip(), str(e.get("child", "")).strip()
                if parent and child:
                    target = positive_by_child if e.get("is_parent") else negative_by_child
                    target.setdefault(child, []).append(parent)
            lines = ["Contrastive examples from similar training documents:"]
            for child, parents in positive_by_child.items():
                statement = " and ".join(f"{child!r} is a {parent!r}" for parent in dict.fromkeys(parents))
                negative_parts = [
                    f"{child!r} is not {parent!r}" for parent in dict.fromkeys(negative_by_child.get(child, []))
                ]
                if negative_parts:
                    statement = f"{statement}, but {', and '.join(negative_parts)}"
                lines.append(f"- {statement}.")
            user = "\n".join(lines) + "\n\n" + user
        return [{"role": "system", "content": self.taxonomy_system_prompt}, {"role": "user", "content": user}]

    @staticmethod
    def build_relation_examples(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """
        Collect every training document's types and non-taxonomic relations as relation examples.

        This method gathers the types and non-taxonomic relations of each training document, keeping documents without
        relations so that the model also learns when there are none.

        Args:
            records: Records with ``id`` and ``primitive-ontology-triples``.

        Returns:
            Document id -> ``{"types", "triples"}``, for documents with at least one type.

        Example::

            >>> triples = [["cheese", "is-a", "food"], ["cheese", "disjoint with", "wine"]]
            >>> records = [{"id": "d1", "primitive-ontology-triples": triples}]
            >>> LISTCortAIxPrimitiveLearner.build_relation_examples(records)["d1"]["triples"]
            >>> # [{'subject': 'cheese', 'relation': 'disjoint with', 'object': 'wine'}]
        """
        types: Dict[str, Set[str]] = defaultdict(set)
        relation_docs: Dict[Tuple[str, str, str], Set[str]] = defaultdict(set)
        for record in records:
            doc_id = str(record["id"])
            for triple in record.get("primitive-ontology-triples", []):
                if len(triple) != 3:
                    continue
                head, relation, tail = triple
                if relation == "is-a":
                    types[doc_id].update((head, tail))
                elif relation == "instance-of":
                    types[doc_id].add(tail)
                else:
                    relation_docs[(head, relation, tail)].add(doc_id)
        triples: Dict[str, List[Dict[str, str]]] = defaultdict(list)
        for (head, relation, tail), doc_ids in sorted(relation_docs.items()):
            for doc_id in doc_ids:
                triples[doc_id].append({"subject": head, "relation": relation, "object": tail})
        return {
            doc_id: {"types": sorted(labels), "triples": triples.get(doc_id, [])} for doc_id, labels in types.items()
        }

    def predict_non_taxonomic_relations(self, documents: List[Dict[str, str]], terms: List[Dict[str, Any]], typings: List[Dict[str, Any]], types: List[Dict[str, Any]], ) -> List[Dict[str, str]]:
        """
        Extract non-taxonomic relations between the types of each document.

        This method asks the relation model for the relations between the types of each document, showing similar
        training documents as examples, and skips documents that are unlikely to have any.

        Args:
            documents: ``{"id", "text"}`` documents.
            terms: Extracted terms ``{"text", "source_doc_ids"}``.
            typings: Typed terms ``{"term", "types"}``.
            types: Extracted types ``{"text", "source_doc_ids"}``.

        Returns:
            Deduplicated ``{"head", "relation", "tail", "source_doc_id"}`` triples.

        Example::

            >>> learner.predict_non_taxonomic_relations(documents, terms, typings, types)
            >>> # [{'head': 'cheese', 'relation': 'disjoint with', 'tail': 'wine', 'source_doc_id': 'd1'}]
        """
        documents = self.apply_gate(documents, self._relation_gate)
        if not documents:
            return []
        typing_map = {row["term"]: row["types"] for row in typings}
        doc_typed_terms: Dict[str, List[Tuple[str, str]]] = {d["id"]: [] for d in documents}
        for term in terms:
            for typ in typing_map.get(term["text"], []):
                for doc_id in term["source_doc_ids"]:
                    if doc_id in doc_typed_terms:
                        doc_typed_terms[doc_id].append((term["text"], typ))
        doc_types: Dict[str, List[str]] = {d["id"]: [] for d in documents}
        for typ in types:
            for doc_id in typ["source_doc_ids"]:
                if doc_id in doc_types:
                    doc_types[doc_id].append(typ["text"])
        domain_description = self.describe_domain([t["text"] for t in types], documents)
        tasks = [
            (
                doc,
                doc_typed_terms.get(doc["id"], []),
                self.retrieve_relation_examples(doc),
                sorted(set(doc_types.get(doc["id"], []))) or None,
            )
            for doc in documents
        ]
        relations = []
        for _, found in self._map_parallel(
            lambda task: self._extract_document_relations(*task, domain_description), tasks, "relation extraction"
        ):
            relations.extend(found)
        # Deduplicate per document, keeping the first occurrence
        unique = dict.fromkeys((r["source_doc_id"], r["head"], r["relation"], r["tail"]) for r in relations)
        return [{"head": h, "relation": r, "tail": t, "source_doc_id": d} for d, h, r, t in unique]

    def describe_domain(self, type_labels: List[str], documents: List[Dict[str, str]]) -> Optional[str]:
        """
        Return a domain description put in front of every relation prompt.

        This method gives the relation step a short description of the corpus domain. The base learner gives none, and LISTCortAIxPrimitiveLearner infers one.

        Args:
            type_labels: Extracted type labels of the corpus.
            documents: ``{"id", "text"}`` documents sent to relation extraction.

        Returns:
            Domain description, or ``None``.

        Example::

            >>> learner.describe_domain(["cheese", "wine"], documents)
            >>> # None
        """
        return None

    def call_relation_llm(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Send one relation extraction prompt and parse the JSON answer.

        This method sends one relation extraction request to the relation model; each construction learner decides which model that is.

        Args:
            messages: Messages from ``build_relation_prompt``.

        Returns:
            Parsed answer ``{"triples": [...]}``.

        Raises:
            NotImplementedError: In the base learner; subclasses choose the model.

        Example::

            >>> messages = learner.build_relation_prompt("Brie is a cheese.", [], doc_types=["cheese"])
            >>> learner.call_relation_llm(messages)
            >>> # {'triples': []}
        """
        raise NotImplementedError("Subclasses choose the relation extraction model.")

    def retrieve_relation_examples(self, document: Dict[str, str]) -> Optional[List[Dict[str, Any]]]:
        """
        Pick the most similar training documents, with or without relations, as relation examples.

        This method selects the training documents most similar to the target document, with their types and relations,
        to show the model as examples.

        Args:
            document: ``{"id", "text"}`` target document; its text is the query.

        Returns:
            Up to ``relation_k_examples`` examples ``{"types", "triples", "text"}``, or ``None``.

        Example::

            >>> learner.retrieve_relation_examples({"id": "d1", "text": "Title: Cheeses ..."})
            >>> # [{'types': ['cheese', 'food'], 'triples': [], 'text': 'Title: Dairy ...'}, ...]
        """
        if self._document_index is None or not self._relation_examples or self.relation_k_examples <= 0:
            return None
        neighbours = self._document_index.query(document.get("text", ""), k=max(self.relation_k_examples * 100, 500))
        examples: List[Dict[str, Any]] = []
        for neighbour in neighbours:
            doc_id = str(neighbour.get("id"))
            if doc_id == str(document["id"]) or doc_id not in self._relation_examples:
                continue
            example = dict(self._relation_examples[doc_id])
            if self.relation_examples_with_text and neighbour.get("text"):
                example["text"] = neighbour["text"]
            examples.append(example)
            if len(examples) >= self.relation_k_examples:
                break
        return examples or None

    def _extract_document_relations(self,document: Dict[str, str],typed_terms: List[Tuple[str, str]],examples: Optional[List[Dict[str, Any]]],doc_types: Optional[List[str]],domain_description: Optional[str]) -> List[Dict[str, str]]:
        """
        Extract the relations of one document.

        Args:
            document: ``{"id", "text"}`` document.
            typed_terms: ``(term, type)`` pairs of the document.
            examples: Examples from ``retrieve_relation_examples``, or ``None``.
            doc_types: Document types, or ``None``.
            domain_description: Domain description, or ``None``.

        Returns:
            ``{"head", "relation", "tail", "source_doc_id"}`` triples.

        Raises:
            NotImplementedError: In the base learner.
            RuntimeError: If every request attempt fails.
            ValueError: If the answer holds no JSON object, or the relation model is not set.
        """
        messages = self.build_relation_prompt(document["text"], typed_terms, domain_description, examples, doc_types)
        response = self.call_relation_llm(messages)
        found = []
        for entry in response.get("triples", []):
            subject = (entry.get("subject") or "").strip()
            relation = (entry.get("relation") or "").strip()
            obj = (entry.get("object") or "").strip()
            if subject and relation and obj:
                found.append({"head": subject, "relation": relation, "tail": obj, "source_doc_id": str(document["id"])})
        return found

    def build_relation_prompt(self,passage: str,typed_terms: List[Tuple[str, str]], domain_description: Optional[str] = None,examples: Optional[List[Dict[str, Any]]] = None, doc_types: Optional[List[str]] = None) -> List[Dict[str, str]]:
        """
        Build the relation extraction prompt for one document.

        This method writes the instructions, examples and document that are sent to the model for relation extraction.

        Args:
            passage: Document text.
            typed_terms: ``(term, type)`` pairs of the document.
            domain_description: Optional domain description put in front of the system prompt.
            examples: Optional examples from ``retrieve_relation_examples``.
            doc_types: Document types; ``None`` uses the types of ``typed_terms``.

        Returns:
            System and user messages.

        Example::

            >>> messages = learner.build_relation_prompt("Brie is a cheese.", [("brie", "cheese")], doc_types=["cheese"])
        """
        system = self.relation_system_prompt
        if domain_description:
            system = f"Domain context: {domain_description}\n\n{system}"
        if doc_types is None:
            doc_types = sorted({typ for _, typ in typed_terms}) if typed_terms else []
        typed_terms_text = (
            "\n".join(f"- {term} ({typ})" for term, typ in typed_terms) if typed_terms else "(none identified)"
        )
        user = (
            f"Types in this document: {', '.join(doc_types) if doc_types else '(none)'}\n""\n"
            f"Typed terms: {typed_terms_text}\n""\n"
            f"Document:\n{passage.strip()}"
        )
        if examples:
            blocks = []
            for i, example in enumerate(examples, 1):
                lines = [f"Example {i}:"]
                if example.get("text"):
                    lines.append(f"Document: {example['text'].strip()[:800]}")
                lines.append("Types: " + (", ".join(example.get("types", [])) or "(none)"))
                if example.get("triples"):
                    lines.append("Relations:")
                    lines += [
                        f'  {{"subject": "{t["subject"]}", "relation": "{t["relation"]}", "object": "{t["object"]}"}}'
                        for t in example["triples"]
                    ]
                else:
                    lines.append("Relations: (none)")
                blocks.append("\n".join(lines))
            user = (
                "Examples from similar documents — each shows a type vocabulary and the "
                "non-taxonomic relations that hold (note self-referential axioms like "
                '"is defined by" / "exact match", and "type" → "named individual"):\n\n'
                + "\n\n".join(blocks) + f"\n\n{user}"
            )
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    @staticmethod
    def assemble_triples(records: List[Dict[str, Any]],terms: List[Dict[str, Any]],typings: List[Dict[str, Any]],taxonomy: List[Dict[str, Any]],relations: List[Dict[str, str]],) -> List[Dict[str, Any]]:
        """
        Collect the instance-of, is-a and non-taxonomic triples of each record.

        This method gathers the predicted term types, is-a pairs and other relations into one list of triples for each
        record.

        Args:
            records: Input records, whose ids and order are kept.
            terms: Extracted terms ``{"text", "source_doc_ids"}``.
            typings: Typed terms ``{"term", "types", "source_doc_ids"}``.
            taxonomy: Is-a pairs ``{"parent", "child", "source_doc_ids"}``.
            relations: Relations ``{"head", "relation", "tail", "source_doc_id"}``.

        Returns:
            One ``{"id", "primitive-ontology-triples"}`` per record.

        Example::

            >>> taxonomy = [{"parent": "food", "child": "cheese", "source_doc_ids": ["d1"]}]
            >>> LISTCortAIxPrimitiveLearner.assemble_triples([{"id": "d1"}], [], [], taxonomy, [])
            [{'id': 'd1', 'primitive-ontology-triples': [['cheese', 'is-a', 'food']]}]
        """
        term_to_docs = {t["text"]: t["source_doc_ids"] for t in terms}
        doc_triples: Dict[str, Dict[Tuple[str, str, str], None]] = defaultdict(dict)
        for row in typings:
            for typ in row["types"]:
                for doc_id in row["source_doc_ids"]:
                    doc_triples[doc_id][(row["term"], "instance-of", typ)] = None
        for row in taxonomy:
            for doc_id in row["source_doc_ids"]:
                doc_triples[doc_id][(row["child"], "is-a", row["parent"])] = None
        for row in relations:
            # Relations without a document follow the documents of their head term
            for doc_id in ([row["source_doc_id"]] if row.get("source_doc_id") else term_to_docs.get(row["head"], [])):
                doc_triples[doc_id][(row["head"], row["relation"], row["tail"])] = None
        return [
            {
                "id": record["id"],
                "primitive-ontology-triples": [list(t) for t in doc_triples.get(str(record["id"]), {})],
            }
            for record in records
        ]

class LISTCortAIxPrimitiveLearner(LISTCortAIxBasePrimitiveLearner):
    """
    Step-wise, retrieval-augmented ontology construction with one prompted model for every step
    (``task="ontology_construction"``).

    Each document goes through term extraction, type extraction, term typing, taxonomy discovery and non-taxonomic relation extraction
    (see ``LISTCortAIxBasePrimitiveLearner``). Non-taxonomic relations are extracted by the same model with thinking enabled, after a
    domain description inferred once for the corpus, and a TF-IDF gate skips documents predicted to have none.

    ``fit`` indexes the training documents, trains both gates and indexes the training term types.

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> learner = LISTCortAIxPrimitiveLearner(model_id="Qwen/Qwen3.5-27B", client=client)
        >>> learner.load()
        >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
        >>> predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)
    """

    def __init__(
        self,
        infer_domain: bool = True,
        relation_thinking: bool = True,
        domain_system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the prompted relation extraction settings.

        Args:
            infer_domain: Infer a domain description once and put it in front of every relation prompt.
            relation_thinking: Let the model reason before inferring the domain and extracting relations.
            domain_system_prompt: System prompt for domain inference; ``None`` uses the default.
            **kwargs: Settings of LISTCortAIxBasePrimitiveLearner and LISTCortAIxBaseLearner.
        """
        super().__init__(**kwargs)
        self.infer_domain = infer_domain
        self.relation_thinking = relation_thinking
        # Default domain inference prompt
        self.domain_system_prompt = domain_system_prompt or (
            "You are an expert ontology engineer.\n"
            "Given a set of semantic type labels and sample passages from a corpus, "
            "infer the knowledge domain of the corpus.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\n"
            "  \"domain_name\": \"<short domain name, 1-3 words>\",\n"
            "  \"domain_description\": \"<1-2 sentence description of the domain scope and typical terminology>\"\n"
            "}"
        )

    def describe_domain(self, type_labels: List[str], documents: List[Dict[str, str]]) -> Optional[str]:
        """
        Infer the corpus domain once, from the type labels and the first five documents.

        This method asks the language model once for a short description of the corpus domain, which helps the relation
        step. If this fails, relation extraction continues without it.

        Args:
            type_labels: Extracted type labels of the corpus.
            documents: ``{"id", "text"}`` documents sent to relation extraction.

        Returns:
            Domain description, or ``None`` when ``infer_domain`` is off, there are no types or inference fails.

        Example::

            >>> learner.describe_domain(["cheese", "wine"], [{"id": "d1", "text": "Brie is a soft cheese."}])
            >>> # 'Food products such as cheeses and wines ...'
        """
        logger = logging.getLogger(__name__)
        if not self.infer_domain or not type_labels:
            return None
        try:
            return self.infer_domain_description(type_labels, [d["text"] for d in documents[:5]])
        except Exception:
            logger.warning("Domain inference failed, continuing without it", exc_info=True)
            return None

    def infer_domain_description(self, type_labels: List[str], passages: List[str]) -> Optional[str]:
        """
        Infer a one- or two-sentence description of the corpus domain.

        This method shows the language model the type labels and a few sample passages and asks it to describe the
        domain they belong to.

        Args:
            type_labels: Extracted type labels (the first 50 are shown).
            passages: Sample passages (the first 5, 300 characters each, are shown).

        Returns:
            Domain description, or ``None`` when the answer is empty.

        Example::

            >>> learner.infer_domain_description(["cheese", "wine"], ["Brie is a soft cheese."])
            >>> # 'Food products such as cheeses and wines ...'
        """
        passages_text = "\n\n".join(f"[{i}] {p[:300]}" for i, p in enumerate(passages[:5]))
        messages = [
            {"role": "system", "content": self.domain_system_prompt},
            {
                "role": "user",
                "content": (
                    f"Semantic type vocabulary:\n{', '.join(type_labels[:50])}\n\n"
                    f"Sample passages:\n{passages_text}"
                ),
            },
        ]
        description = self.call_llm_json(messages, self.relation_thinking).get("domain_description", "").strip()
        return description or None

    def call_relation_llm(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Send one relation extraction prompt to the main model and parse the JSON answer.

        This method sends one relation extraction request to the main language model, which may reason before answering.

        Args:
            messages: Messages from ``build_relation_prompt``.

        Returns:
            Parsed answer ``{"triples": [...]}``.

        Example::

            >>> messages = learner.build_relation_prompt("Brie is a cheese.", [], doc_types=["cheese"])
            >>> learner.call_relation_llm(messages)
            >>> # {'triples': []}
        """
        return self.call_llm_json(messages, self.relation_thinking)

class LISTCortAIxFTPrimitiveLearner(LISTCortAIxBasePrimitiveLearner):
    """
    Step-wise ontology construction with a fine-tuned non-taxonomic relation model
    (``task="ontology_construction"``).

    Term extraction, type extraction, term typing and taxonomy discovery run on the main model, as in ``LISTCortAIxPrimitiveLearner``.
    Non-taxonomic relations come from a QLoRA adapter on ``Qwen/Qwen3-14B``, served separately by an OpenAI-compatible server (such as vLLM with LoRA enabled).
    It gets the same relation prompt and retrieved examples, with thinking and domain inference off, and no relation gate by default.

    ``fit`` indexes the training documents, trains the term gate and indexes the training term types, then builds the fine-tuning data and trains the
    adapter into ``output_dir``, unless ``adapter_path`` is given. Serve the adapter under ``relation_model_id`` before ``predict``.

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> relation_client = OpenAI(api_key="EMPTY", base_url="http://localhost:30001/v1")
        >>> relation_settings = {"relation_model_id": "relation-ft", "relation_client": relation_client}
        >>> learner = LISTCortAIxFTPrimitiveLearner(model_id="Qwen/Qwen3.5-27B", client=client, **relation_settings)
        >>> learner.load()
        >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
        >>> predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)
    """

    def __init__(
        self,
        relation_model_id: Optional[str] = None,
        relation_api_key: Optional[str] = None,
        relation_base_url: Optional[str] = None,
        relation_client: Optional[Any] = None,
        relation_gate: bool = False,
        base_model_id: str = "Qwen/Qwen3-14B",
        adapter_path: Optional[str] = None,
        output_dir: str = "relation_adapter",
        num_train_epochs: float = 3.0,
        learning_rate: float = 2e-4,
        train_batch_size: int = 1,
        gradient_accumulation_steps: int = 16,
        max_seq_length: int = 4096,
        lora_r: int = 16,
        lora_alpha: int = 32,
        lora_dropout: float = 0.05,
        load_in_4bit: bool = True,
        oversample_positive: int = 1,
        max_empty_examples: int = 0,
        finetune_seed: int = 13,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the relation model endpoint and the fine-tuning settings.

        Args:
            relation_model_id: Name the fine-tuned adapter is served under; required for ``predict``.
            relation_api_key: API key of the relation model endpoint; ``None`` uses ``api_key``.
            relation_base_url: OpenAI-compatible URL serving the adapter, such as ``"http://localhost:30001/v1"``.
            relation_client: Optional preconfigured client for the relation model; when given, relation_api_key and relation_base_url are not used.
            relation_gate: Train a relation gate and skip documents it predicts to have no relation; off by default, as the fine-tuned model learns when to return no relation.
            base_model_id: Base model the adapter is trained on.
            adapter_path: Existing adapter directory; ``fit`` then skips fine-tuning.
            output_dir: Directory for checkpoints and the trained adapter.
            num_train_epochs: Training epochs.
            learning_rate: Peak learning rate (cosine schedule, 3% warm-up).
            train_batch_size: Examples per device and step.
            gradient_accumulation_steps: Steps accumulated per optimizer update.
            max_seq_length: Longest training sequence, in tokens.
            lora_r: LoRA rank.
            lora_alpha: LoRA scaling factor.
            lora_dropout: LoRA dropout.
            load_in_4bit: Train on the base model quantized to 4 bits (QLoRA); ``False`` trains plain LoRA.
            oversample_positive: Times each training document with relations is repeated in the fine-tuning data.
            max_empty_examples: Most training documents without relations kept (0 keeps all).
            finetune_seed: Seed for sampling and shuffling the fine-tuning data.
            **kwargs: Settings of LISTCortAIxBasePrimitiveLearner and LISTCortAIxBaseLearner.
        """
        super().__init__(relation_gate=relation_gate, **kwargs)

        # Relation model endpoint
        self.relation_model_id = relation_model_id
        self.relation_api_key = relation_api_key
        self.relation_base_url = relation_base_url
        self._relation_client = relation_client

        # Fine-tuning
        self.base_model_id = base_model_id
        self.adapter_path = adapter_path
        self.output_dir = output_dir
        self.num_train_epochs = num_train_epochs
        self.learning_rate = learning_rate
        self.train_batch_size = train_batch_size
        self.gradient_accumulation_steps = gradient_accumulation_steps
        self.max_seq_length = max_seq_length
        self.lora_r = lora_r
        self.lora_alpha = lora_alpha
        self.lora_dropout = lora_dropout
        self.load_in_4bit = load_in_4bit
        self.oversample_positive = oversample_positive
        self.max_empty_examples = max_empty_examples
        self.finetune_seed = finetune_seed

    def fit_records(self, records: List[Dict[str, Any]]) -> None:
        """
        Fit every step on training records, then fine-tune the relation model unless ``adapter_path`` is set.

        This method prepares all five steps from the training records and, unless a trained adapter is given, fine-tunes the relation model on them.

        Args:
            records: Records with ``id``, ``context`` and ``primitive-ontology-triples``.

        Example::

            >>> learner.fit_records(train_records)
            >>> learner.adapter_path
            >>> # 'relation_adapter'
        """
        super().fit_records(records)
        if self.adapter_path is None:
            self.adapter_path = self.finetune_relation_model(self.build_relation_finetune_data(records))

    def build_relation_finetune_data(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Build chat-format fine-tuning examples, one per training document.

        This method turns each training document into one training example for the relation model: the relation prompt
        it would see and the relations it should answer, so that documents without relations teach the model to answer
        with none. The training documents must be indexed first.

        Args:
            records: Training records with ``id``, ``context`` and ``primitive-ontology-triples``.

        Returns:
            Examples ``{"messages": [system, user, assistant]}``, with documents with relations repeated
            ``oversample_positive`` times and at most ``max_empty_examples`` documents without relations.

        Example::

            >>> examples = learner.build_relation_finetune_data(train_records)
            >>> examples[0]["messages"][-1]
            >>> # {'role': 'assistant', 'content': '{"triples": []}'}
        """
        # Typed terms of each document, with every gold type of the term
        doc_typed_terms: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for pair in self.term_typing_learner.build_term_type_pairs(records):
            for doc_id in pair["source_doc_ids"]:
                for typ in pair["types"]:
                    doc_typed_terms[str(doc_id)].append((pair["term"], typ))
        # Gold relations of each document, in sorted triple order
        relation_docs: Dict[Tuple[str, str, str], Set[str]] = defaultdict(set)
        for record in records:
            for triple in record.get("primitive-ontology-triples", []):
                if len(triple) == 3 and triple[1] not in ("is-a", "instance-of"):
                    relation_docs[tuple(triple)].add(str(record["id"]))
        doc_triples: Dict[str, List[Dict[str, str]]] = defaultdict(list)
        for (head, relation, tail), doc_ids in sorted(relation_docs.items()):
            for doc_id in doc_ids:
                doc_triples[doc_id].append({"subject": head, "relation": relation, "object": tail})
        examples = []
        for record in records:
            doc_id, text = str(record["id"]), record.get("context", "")
            doc_types = self._relation_examples.get(doc_id, {}).get("types", [])
            messages = self.build_relation_prompt(
                text,
                doc_typed_terms.get(doc_id, []),
                None,
                self.retrieve_relation_examples({"id": doc_id, "text": text}),
                doc_types or None,
            )
            answer = json.dumps({"triples": doc_triples.get(doc_id, [])}, ensure_ascii=False)
            examples.append({"messages": messages + [{"role": "assistant", "content": answer}]})
        if self.oversample_positive > 1 or self.max_empty_examples:
            # Rebalance documents with and without relations
            rng = random.Random(self.finetune_seed)
            positive = [e for e in examples if json.loads(e["messages"][-1]["content"])["triples"]]
            empty = [e for e in examples if not json.loads(e["messages"][-1]["content"])["triples"]]
            if self.max_empty_examples and len(empty) > self.max_empty_examples:
                empty = rng.sample(empty, self.max_empty_examples)
            examples = positive * self.oversample_positive + empty
            rng.shuffle(examples)
        return examples

    def finetune_relation_model(self, examples: List[Dict[str, Any]]) -> str:
        """
        Train a LoRA adapter on ``base_model_id`` with the fine-tuning examples and save it to ``output_dir``.

        This method fine-tunes the base model on the training examples with LoRA and saves the adapter, which is then
        served for relation extraction. It needs a GPU and the torch, transformers, trl, peft, datasets and (for 4-bit)
        bitsandbytes packages.

        Args:
            examples: Examples from ``build_relation_finetune_data``.

        Returns:
            The adapter directory (``output_dir``).

        Example::

            >>> adapter = learner.finetune_relation_model(learner.build_relation_finetune_data(train_records))
        """
        import torch
        from datasets import Dataset
        from peft import LoraConfig
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
        from trl import SFTConfig, SFTTrainer

        tokenizer = AutoTokenizer.from_pretrained(self.base_model_id)
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        quantization = None
        if self.load_in_4bit:
            quantization = BitsAndBytesConfig(
                load_in_4bit=True, bnb_4bit_quant_type="nf4",
                bnb_4bit_compute_dtype=torch.bfloat16, bnb_4bit_use_double_quant=True,
            )
        model = AutoModelForCausalLM.from_pretrained(
            self.base_model_id, quantization_config=quantization, torch_dtype=torch.bfloat16, device_map="auto",
        )
        lora_config = LoraConfig(
            r=self.lora_r, lora_alpha=self.lora_alpha, lora_dropout=self.lora_dropout, bias="none",
            task_type="CAUSAL_LM",
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        )
        # Render each conversation to plain text with thinking disabled
        dataset = Dataset.from_list([
            {"text": tokenizer.apply_chat_template(e["messages"], tokenize=False, enable_thinking=False)}
            for e in examples
        ])
        config = SFTConfig(
            output_dir=self.output_dir,
            num_train_epochs=self.num_train_epochs,
            per_device_train_batch_size=self.train_batch_size,
            gradient_accumulation_steps=self.gradient_accumulation_steps,
            learning_rate=self.learning_rate, lr_scheduler_type="cosine", warmup_ratio=0.03,
            logging_steps=10, save_strategy="epoch", eval_strategy="no", per_device_eval_batch_size=1,
            bf16=True, max_length=self.max_seq_length, packing=False, gradient_checkpointing=True,
            dataset_text_field="text", report_to="none",
        )
        trainer = SFTTrainer(
            model=model, args=config, train_dataset=dataset, peft_config=lora_config, processing_class=tokenizer,
        )
        trainer.train()
        trainer.save_model(self.output_dir)
        tokenizer.save_pretrained(self.output_dir)
        return self.output_dir

    def _get_relation_client(self) -> Any:
        """
        Return the relation model client, building an OpenAI client for ``relation_base_url`` on first use.

        Returns:
            The given relation client, a client for ``relation_base_url``, or the main client when neither is set.
        """
        if self._relation_client is None:
            if self.relation_base_url is None:
                return self._get_client()
            from openai import OpenAI
            # Retries are handled by call_llm
            self._relation_client = OpenAI(
                api_key=self.relation_api_key or self.api_key, base_url=self.relation_base_url,
                timeout=self.request_timeout, max_retries=0,
            )
        return self._relation_client

    def call_relation_llm(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Send one relation extraction prompt to the fine-tuned model and parse the JSON answer.

        This method sends one relation extraction request to the served fine-tuned model, which answers without reasoning.

        Args:
            messages: Messages from ``build_relation_prompt``.

        Returns:
            Parsed answer ``{"triples": [...]}``.

        Raises:
            ValueError: If ``relation_model_id`` is not set, or the answer holds no JSON object.
            RuntimeError: If every request attempt fails.

        Example::

            >>> messages = learner.build_relation_prompt("Brie is a cheese.", [], doc_types=["cheese"])
            >>> learner.call_relation_llm(messages)
            >>> # {'triples': []}
        """
        if not self.relation_model_id:
            raise ValueError("Set relation_model_id to the name the fine-tuned adapter is served under.")
        return self.call_llm_json(messages, False, self.relation_model_id, self._get_relation_client())
