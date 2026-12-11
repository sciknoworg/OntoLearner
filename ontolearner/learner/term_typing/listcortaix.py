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

import json
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set
import numpy as np
from ..text2onto.listcortaix import LISTCortAIxBaseLearner

class LISTCortAIxTermTypingLearner(LISTCortAIxBaseLearner):
    """
    Retrieval-augmented term typing (``task="term-typing"``).

    For each term the learner retrieves the most similar training terms with their types and asks the LLM to assign one or two types
    at the granularity of those examples. The most frequent training types are offered as a fallback when no example type fits.

    With OntoLearner term-typing data the terms have no documents, so terms are typed ten per LLM call. Given documents
    (as in ``LISTCortAIxPrimitiveLearner``), each document's terms are typed in one call with the full document as context,
    and predicted types outside a given type vocabulary are snapped to the closest vocabulary type by embedding similarity.

    ``fit`` indexes the training (term, types) pairs.

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> learner = LISTCortAIxTermTypingLearner(model_id="Qwen/Qwen3.5-27B", client=client)
        >>> learner.load()
        >>> learner.fit(train_data, task="term-typing")
        >>> predictions = learner.predict(test_data, task="term-typing")
    """

    def __init__(
        self,
        k_examples: int = 10,
        frequent_types: int = 10,
        batch_size: int = 0,
        snap_to_vocabulary: bool = True,
        enable_thinking: bool = True,
        system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the term typing settings.

        Args:
            k_examples: Similar training (term, types) pairs shown per term.
            frequent_types: Most frequent training types offered as a fallback; 0 turns the fallback off.
            batch_size: Terms per LLM call; 0 types a document's terms in one call, or 10 terms per call without documents.
            snap_to_vocabulary: Snap predicted types outside a given type vocabulary to the closest vocabulary type.
            enable_thinking: Let the model reason before typing.
            system_prompt: System prompt for term typing; ``None`` uses the default.
            **kwargs: Model access and shared settings for LISTCortAIxBaseLearner.
        """
        super().__init__(**kwargs)
        self.k_examples = k_examples
        self.frequent_types = frequent_types
        self.batch_size = batch_size
        self.snap_to_vocabulary = snap_to_vocabulary
        self.enable_thinking = enable_thinking

        # Default term typing prompt, guided by retrieved (term, types) examples
        self.system_prompt = system_prompt or (
            "You are an expert ontology engineer performing term typing.\n"
            "For each term you are given a few similar training examples showing the correct\n"
            "ontological type at the appropriate level of specificity for this domain.\n"
            "Assign the most specific type(s) to each term, following the granularity shown\n"
            "in the examples.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\n"
            "  \"results\": [\n"
            "    {\n"
            "      \"term_index\": <int>,\n"
            "      \"term\": \"<term>\",\n"
            "      \"types\": [\"type1\"]\n"
            "    }\n"
            "  ]\n"
            "}\n""\n"
            "Rules:\n"
            "- Include one entry per term, in the same order as the input.\n"
            "- Types must be lowercase ontological class labels matching the style of the examples.\n"
            "- Return 1–2 types maximum; prefer the single most specific type that applies.\n"
            "- If none of the retrieved examples are relevant, infer the most specific type\n"
            "  you can from the term itself and the domain context.\n"
            "- Do NOT use generic super-types (\"entity\", \"thing\", \"concept\", \"substance\")\n"
            "  unless the examples themselves use that level of generality."
        )
        self._pairs: List[Dict[str, Any]] = []
        self._pair_embeddings: Optional[np.ndarray] = None

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> Any:
        """
        Turn term-typing data into training pairs or prediction terms.

        This method prepares term-typing data for the learner: training data becomes one entry per term with all its
        types, and test data becomes the list of terms to type.

        Args:
            data: OntologyData with ``term_typings``.
            task: Task name.
            test: Whether the data is for prediction.

        Returns:
            Sorted ``{"term", "types"}`` pairs for training, or the unique terms for prediction; other tasks use the base formatting.

        Example::

            >>> pairs = learner.tasks_data_former(train_data, task="term-typing")
            >>> # [{'term': 'brie', 'types': ['cheese']}, ...]
        """
        if task != "term-typing":
            return super().tasks_data_former(data=data, task=task, test=test)
        if test:
            return list(dict.fromkeys(typing.term for typing in data.term_typings))
        # Merge the types of repeated terms, as one training pair per term
        term_types: Dict[str, Set[str]] = {}
        for typing in data.term_typings:
            term_types.setdefault(typing.term, set()).update(typing.types)
        return [{"term": term, "types": sorted(types)} for term, types in sorted(term_types.items())]

    def _term_typing(self, data: Any, test: bool = False) -> Optional[List[Dict[str, Any]]]:
        """
        Index the training pairs, or type the test terms.

        Args:
            data: Training pairs, or test terms.
            test: Whether the data is for prediction.

        Returns:
            ``None`` after fitting, else one ``{"term", "types"}`` per test term.
        """
        if not test:
            self.fit_term_typings(data)
            return None
        typed = self.predict_term_typings([{"text": term, "source_doc_ids": []} for term in data])
        return [{"term": row["term"], "types": row["types"]} for row in typed]

    @staticmethod
    def build_term_type_pairs(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Collect (term, types) pairs from the instance-of triples of construction records.

        This method gathers every term of the training records together with its types and the documents it appears in.

        Args:
            records: Records with ``id`` and ``primitive-ontology-triples``.

        Returns:
            Pairs sorted by term, each ``{"term", "types", "source_doc_ids"}``.

        Example::

            >>> records = [{"id": "d1", "primitive-ontology-triples": [["brie", "instance-of", "cheese"]]}]
            >>> LISTCortAIxTermTypingLearner.build_term_type_pairs(records)
            >>> # [{'term': 'brie', 'types': ['cheese'], 'source_doc_ids': ['d1']}]
        """
        term_types: Dict[str, Set[str]] = {}
        term_docs: Dict[str, Set[str]] = {}
        for record in records:
            for triple in record.get("primitive-ontology-triples", []):
                if len(triple) == 3 and triple[1] == "instance-of":
                    term_types.setdefault(triple[0], set()).add(triple[2])
                    term_docs.setdefault(triple[0], set()).add(record["id"])
        return [
            {"term": term, "types": sorted(types), "source_doc_ids": sorted(term_docs[term])}
            for term, types in sorted(term_types.items())
        ]

    def fit_term_typings(self, pairs: List[Dict[str, Any]]) -> None:
        """
        Index training (term, types) pairs for retrieval.

        This method prepares term typing by making the training terms searchable, so that similar terms and their types
        can be shown as examples.

        Args:
            pairs: Pairs ``{"term", "types"}``.

        Example::

            >>> learner.fit_term_typings([{"term": "brie", "types": ["cheese"]}])
        """
        self._pairs = list(pairs)
        texts = [pair["term"] for pair in self._pairs]
        self._pair_embeddings = (
            self._get_embedder()
            .encode(texts, batch_size=self.embedding_batch_size, normalize_embeddings=True, show_progress_bar=False)
            .astype(np.float32)
            if texts else None
        )

    def retrieve_examples(self, queries: List[str]) -> List[List[Dict[str, Any]]]:
        """
        Return the ``k_examples`` most similar training pairs for each query.

        This method finds, for each term, the training terms closest in meaning together with their types.

        Args:
            queries: Query texts, one per term.

        Returns:
            One list of pairs per query, most similar first.

        Example::

            >>> learner.retrieve_examples(["camembert"])[0][0]
            >>> # {'term': 'brie', 'types': ['cheese']}
        """
        if self._pair_embeddings is None:
            return [[] for _ in queries]
        query_embeddings = self._get_embedder().encode(queries, normalize_embeddings=True, show_progress_bar=False)
        results = []
        for query_embedding in query_embeddings:
            scores = self._pair_embeddings @ query_embedding
            results.append([self._pairs[i] for i in np.argsort(scores)[::-1][:self.k_examples]])
        return results

    def most_frequent_types(self) -> List[str]:
        """
        Return the ``frequent_types`` most frequent training types (lowercased).

        This method lists the types used most often in the training data, which the model may fall back on when no example fits.

        Returns:
            Type labels, most frequent first; empty when ``frequent_types`` is 0.

        Example::

            >>> learner.most_frequent_types()
            >>> # ['cheese', 'wine', ...]
        """
        if self.frequent_types <= 0:
            return []
        counts: Counter = Counter()
        for pair in self._pairs:
            for typ in pair.get("types", []):
                label = typ.strip().lower()
                if label:
                    counts[label] += 1
        return [label for label, _ in counts.most_common(self.frequent_types)]

    def predict_term_typings(self, terms: List[Dict[str, Any]], documents: Optional[List[Dict[str, str]]] = None, type_vocabulary: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
        """
        Assign types to terms, one LLM call per batch.

        This method asks the language model for the types of each term, showing similar training terms as examples and, when available,
        the document the terms come from. Predicted types can also be aligned with a given list of allowed types.

        Args:
            terms: Terms ``{"text", "source_doc_ids", "context_sentence"}``; ``context_sentence`` is optional.
            documents: Optional ``{"id", "text"}`` documents; each term is typed with the text of its first document.
            type_vocabulary: Optional lowercase type labels; predictions outside it are snapped to the closest label.

        Returns:
            One ``{"term", "types", "source_doc_ids"}`` per input term, in input order.

        Example::

            >>> terms = [{"text": "brie", "source_doc_ids": ["d1"]}]
            >>> documents = [{"id": "d1", "text": "Brie is a soft cheese."}]
            >>> learner.predict_term_typings(terms, documents=documents, type_vocabulary={"cheese"})
            >>> # [{'term': 'brie', 'types': ['cheese'], 'source_doc_ids': ['d1']}]
        """
        doc_text = {str(d["id"]): d.get("text", "") for d in documents} if documents else {}
        batches = []
        if doc_text:
            # Type each term once, together with the other terms of its first document
            by_doc: Dict[str, List[Dict[str, Any]]] = {}
            for term in terms:
                doc_id = str(term["source_doc_ids"][0]) if term.get("source_doc_ids") else ""
                by_doc.setdefault(doc_id, []).append(term)
            for doc_id, doc_terms in by_doc.items():
                size = max(len(doc_terms) if self.batch_size <= 0 else self.batch_size, 1)
                batches += [(doc_text.get(doc_id, ""), doc_terms[i:i + size]) for i in range(0, len(doc_terms), size)]
        else:
            size = self.batch_size if self.batch_size > 0 else 10
            batches = [("", terms[i:i + size]) for i in range(0, len(terms), size)]
        frequent = self.most_frequent_types()
        results: Dict[str, List[str]] = {}
        use_context = bool(doc_text)
        for _, batch_types in self._map_parallel(
            lambda batch: self._type_batch(batch[1], batch[0], frequent, use_context), batches, "term typing"
        ):
            results.update(batch_types)
        typed = [
            {
                "term": term["text"],
                "types": results.get(term["text"], []),
                "source_doc_ids": term.get("source_doc_ids", []),
            }
            for term in terms
        ]
        if type_vocabulary and self.snap_to_vocabulary:
            typed = self.snap_types(typed, type_vocabulary)
        return typed

    def _type_batch(self, terms: List[Dict[str, Any]], doc_text: str, frequent: List[str], use_context: bool) -> Dict[str, List[str]]:
        """
        Type one batch of terms.

        Args:
            terms: Terms of the batch.
            doc_text: Document text shown as context, or ``""``.
            frequent: Most frequent training types offered as a fallback.
            use_context: Whether the document text is used, in which case context sentences are not added
                to the retrieval queries.

        Returns:
            Term -> lowercased types.
        """
        # Each term is the retrieval query, followed by its context sentence when documents are not used
        queries = [
            term["text"]
            if use_context or not term.get("context_sentence")
            else f"{term['text']}: {term['context_sentence'][:100]}"
            for term in terms
        ]
        examples = self.retrieve_examples(queries)
        response = self.call_llm_json(self.build_prompt(terms, examples, doc_text, frequent), self.enable_thinking)
        output: Dict[str, List[str]] = {}
        for entry in response.get("results", []):
            term_text = entry.get("term", "").strip()
            if not term_text:
                index = int(entry.get("term_index", -1))
                if 0 <= index < len(terms):
                    term_text = terms[index]["text"]
            if term_text:
                output[term_text] = [t.strip().lower() for t in entry.get("types", []) if t.strip()]
        return output

    def build_prompt(self, terms: List[Dict[str, Any]], examples: List[List[Dict[str, Any]]], doc_text: str = "", frequent: Sequence[str] = ()) -> List[Dict[str, str]]:
        """
        Build the term typing prompt for one batch.

        This method writes the instructions, examples and terms that are sent to the language model for term typing.

        Args:
            terms: Terms of the batch.
            examples: Retrieved training pairs for each term.
            doc_text: Optional document text shown once as context.
            frequent: Most frequent training types offered as a fallback.

        Returns:
            System and user messages.

        Example::

            >>> messages = learner.build_prompt([{"text": "brie"}], learner.retrieve_examples(["brie"]))
        """
        items = []
        for i, (term, term_examples) in enumerate(zip(terms, examples)):
            lines = [f"[{i}] {term['text']}"]
            if term.get("context_sentence"):
                lines.append(f'    Context: "{term["context_sentence"][:150].strip()}"')
            if term_examples:
                lines.append("    Similar examples (term → expected output):")
                lines += [f'    {ex["term"]} → {json.dumps({"types": ex.get("types", [])})}' for ex in term_examples]
            items.append("\n".join(lines))
        user = (
            f"Assign ontological type(s) to the following {len(terms)} term(s).\n"
            "For each term, use the similar training examples as guidance for specificity.\n"
            "\n" + "\n\n".join(items)
        )
        if frequent:
            # Frequent types are a fallback tier, used only when no example type fits
            labels = ", ".join(f'"{t}"' for t in frequent)
            user = (
                "When choosing each term's type, follow this priority:\n"
                "1. Prefer a type shown in that term's similar examples when one fits.\n"
                "2. Only if no example type fits, you MAY use one of the most frequent ontology types "
                f"when it genuinely fits: {labels}.\n"
                "3. Otherwise, infer the most accurate type yourself.\n"
                "Never replace a specific type that already fits with a more general one.\n\n" + user
            )
        if doc_text:
            user = (
                f"Document the terms were extracted from (for context):\n\"\"\"\n{doc_text.strip()}\n\"\"\"\n\n" + user
            )
        return [{"role": "system", "content": self.system_prompt}, {"role": "user", "content": user}]

    def snap_types(self, typed: List[Dict[str, Any]], type_vocabulary: Set[str]) -> List[Dict[str, Any]]:
        """
        Replace types outside the vocabulary with the closest vocabulary type by embedding similarity.

        This method aligns predicted types with a list of allowed types by replacing each unknown type with the closest
        allowed one.

        Args:
            typed: Typed terms ``{"term", "types", "source_doc_ids"}``.
            type_vocabulary: Allowed type labels.

        Returns:
            Typed terms with snapped, deduplicated types.

        Example::

            >>> learner.snap_types([{"term": "brie", "types": ["soft cheese"], "source_doc_ids": []}], {"cheese"})
            >>> # [{'term': 'brie', 'types': ['cheese'], 'source_doc_ids': []}]
        """
        out_of_vocabulary = sorted({t for row in typed for t in row["types"] if t not in type_vocabulary})
        if not out_of_vocabulary:
            return typed
        vocabulary = sorted(type_vocabulary)
        embedder = self._get_embedder()
        vocabulary_embeddings = embedder.encode(vocabulary, normalize_embeddings=True, show_progress_bar=False)
        oov_embeddings = embedder.encode(out_of_vocabulary, normalize_embeddings=True, show_progress_bar=False)
        scores = oov_embeddings @ vocabulary_embeddings.T
        snap = {label: vocabulary[int(scores[i].argmax())] for i, label in enumerate(out_of_vocabulary)}
        return [
            {
                "term": row["term"],
                "types": list(dict.fromkeys(snap.get(t, t) for t in row["types"])),
                "source_doc_ids": row["source_doc_ids"],
            }
            for row in typed
        ]