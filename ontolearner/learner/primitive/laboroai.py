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
import os
import re
import string
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Set
import networkx as nx
import numpy as np
from openai import OpenAI
from rank_bm25 import BM25Okapi
from sentence_transformers import SentenceTransformer

from ...base import PrimitiveOntologyLearner

class LaboroAIPrimitiveLearner(PrimitiveOntologyLearner):
    """
    Few-shot ontology construction and expansion, with one LLM request per document.

    For each document, the learner finds the ``k`` most similar training records and shows them to the model as solved
    examples ("few-shot": the prompt shows a few solved examples, and nothing is trained). Similar means sharing words
    (BM25) and, with ``use_dense``, close in meaning (sentence embeddings). The model answers with one triple per line,
    ``subject<TAB>relation<TAB>object``, and the answer is cleaned with fixed rules: spellings are tidied, repeated
    triples, ``[A, is-a, A]`` and ``is-a`` cycles are removed, and symmetric relations such as ``disjoint with`` are
    added in both directions. For expansion, the prompt also lists the record's seed terms, and only new triples between
    those terms are kept.

    The model is called through an OpenAI-compatible API: OpenAI's by default, Google's for ``gemini...`` models, or any
    other one with ``base_url``.

    How to use it:
    1. Create the learner with a model and an API key, and call ``load()``.
    2. Call ``fit`` with the training records: they become the examples.
    3. Call ``predict`` with the test records.

    Records are dicts, as ``SyntheticDataPreprocessor`` makes them:
    * construction: ``"id"`` and ``"context"`` (the document); training records also have
      ``"primitive-ontology-triples"`` (``construction_target``), as ``[subject, relation, object]`` lists;
    * expansion: ``"id"``, ``"context"``, ``"terms"``, ``"types"`` and ``"initial-primitive-ontology-triples"``
      (``initial_key``, the triples that the ontology already has); training records also have
      ``"extended-primitive-ontology-triples"`` (``expansion_target``), the triples to add.
    ``predict`` returns one ``{"id": ..., <field>: [...]}`` dict per test record, where ``<field>`` is
    ``construction_target`` or ``expansion_target``. For expansion, it holds the new triples only.

    Example::
        learner = LaboroAIPrimitiveLearner(model_id="gpt-5.4", api_key=api_key)
        learner.load()
        learner.fit(train_data, task="ontology_construction", ontologizer=False)
        predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:
    * ``load()`` connects to the model's API (it creates the API client). Everything that calls the model needs it:
      ``predict``, ``extract_triples`` and ``call_llm``.
    * ``fit(train_data, task=..., ontologizer=False)`` keeps the training records as examples, indexes them so that
      similar ones can be found, and collects the spellings of their entities (the gazetteer). Nothing is trained.
      ``predict`` and ``retrieve`` need it. With ``use_dense``, ``fit`` also loads the embedding model (and downloads it
      the first time).
    * The other methods, such as ``build_prompt``, ``parse_triples`` and ``postprocess``, need neither: they only work
      on what you give them.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you.
    Each step of ``predict`` is also a public method: ``retrieve`` finds the examples, ``build_task_prompt`` writes the
    prompt, ``call_llm`` sends it, ``parse_triples`` reads the answer and ``postprocess`` cleans it. ``get_config()``
    returns the current settings.
    """

    def __init__(self, model_id: str = "gpt-5.4", k: int = 6, use_dense: bool = True, *,
                 api_key: Optional[str] = None,
                 base_url: Optional[str] = None,
                 temperature: float = 0.0,
                 max_completion_tokens: int = 2048,
                 dense_model_id: str = "all-MiniLM-L6-v2",
                 device: Optional[str] = None,
                 predicates: Optional[Sequence[str]] = None,
                 symmetric_predicates: Optional[Sequence[str]] = None,
                 prompt_template: Optional[str] = None,
                 candidate_terms_block: Optional[str] = None,
                 examples_block: Optional[str] = None,
                 example_format: Optional[str] = None,
                 construction_target: str = "primitive-ontology-triples",
                 expansion_target: str = "extended-primitive-ontology-triples",
                 initial_key: str = "initial-primitive-ontology-triples") -> None:
        """
        Args:
            model_id: The chat model that writes the triples. ``gemini...`` models are called through Google's
                OpenAI-compatible API, other models through OpenAI's, unless ``base_url`` is given.
            k: How many similar training records each prompt shows as examples.
            use_dense: Find similar records by meaning too (sentence embeddings), not only by shared words (BM25). If
                the embedding model cannot be loaded, shared words are used alone; ``learner.dense_active`` tells which.
            api_key: Key for the model's API. ``None`` uses the ``OPENAI_API_KEY`` environment variable
                (``GEMINI_API_KEY`` for ``gemini...`` models).
            base_url: Address of another OpenAI-compatible API. ``None`` uses OpenAI's, or Google's for ``gemini...``
                models.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            max_completion_tokens: Longest answer, in tokens (a token is a word or a part of a word).
            dense_model_id: Sentence-transformers model for the embeddings.
            device: Where the embedding model runs: ``"cpu"`` or ``"cuda"``. ``None`` uses a GPU if there is one.
            predicates: Relations the model may use; triples with other relations are dropped. ``None`` uses the default
                list of 26 (``is-a``, ``instance-of``, ``part_of``, ``equivalent class`` and others).
            symmetric_predicates: Relations that hold in both directions: for ``[A, p, B]``, cleaning also adds
                ``[B, p, A]``. They must be among ``predicates``. ``None``: ``disjoint with`` and ``equivalent class``,
                if they are in ``predicates``.
            prompt_template: The prompt. It must contain ``{context}`` (the document) and can contain ``{predicates}``
                (the relations, one per line), ``{candidate_terms}`` (``candidate_terms_block``, for expansion) and
                ``{examples}`` (``examples_block``). Write literal braces as ``{{`` and ``}}``. ``None`` keeps the
                default prompt; ``learner.prompt_template`` shows it.
            candidate_terms_block: Text for ``{candidate_terms}`` in expansion prompts. It must contain ``{terms}``, the
                record's seed terms.
            examples_block: Text for ``{examples}``. It must contain ``{examples}``, the formatted examples.
            example_format: How one example is shown. It must contain ``{context}`` and ``{triples}`` (one tab-separated
                triple per line).
            construction_target: Record field that holds the triples, in construction training records and predictions.
            expansion_target: Record field that holds the triples to add, in expansion training records and predictions.
            initial_key: Record field that holds the triples that the ontology already has (expansion).

        Raises:
            ValueError: If ``k`` is below 1, if ``predicates`` is empty, if a symmetric predicate is not among
                ``predicates``, or if a prompt text is not a valid template or lacks a placeholder it needs.
        """
        super().__init__()
        if k < 1:
            raise ValueError("k must be at least 1.")
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.max_completion_tokens = max_completion_tokens
        self.client = None
        self.k = k
        self.use_dense = use_dense
        self.dense_model_id = dense_model_id
        self.device = device
        if predicates is None:
            predicates = [
                "is-a", "instance-of", "is defined by", "equivalent class", "disjoint with",
                "type", "part_of", "has part", "exact match", "same as", "database_cross_reference",
                "overlaps", "located in", "term replaced by", "see also", "broader",
                "develops_from", "derives from", "regulates", "positively regulates",
                "is_conjugate_base_of", "is_conjugate_acid_of", "has role", "domain", "range", "tree view",
            ]
        self.predicates: List[str] = list(predicates)
        if not self.predicates:
            raise ValueError("predicates must not be empty.")
        if symmetric_predicates is None:
            symmetric_predicates = [p for p in ("disjoint with", "equivalent class") if p in self.predicates]
        self.symmetric_predicates: Set[str] = set(symmetric_predicates)
        unknown = sorted(self.symmetric_predicates - set(self.predicates))
        if unknown:
            raise ValueError(f"symmetric_predicates must be among predicates; not found: {unknown}.")
        if prompt_template is None:
            prompt_template = (
                "You extract ontology triples from scientific text.\n"
                "Output ONLY triples, one per line, tab-separated: subject<TAB>predicate<TAB>object\n"
                "\n"
                "PREDICATE VOCABULARY, use ONLY these, with exact spelling:\n"
                "{predicates}\n"
                "{candidate_terms}\n"
                "RULES:\n"
                "1. Lowercase only for all subjects and objects.\n"
                "2. Only emit triples DIRECTLY supported by the text, missing a triple is far less harmful "
                "than emitting a wrong one.\n"
                "3. is-a vs instance-of: if there can be multiple things of this kind, use is-a; if it names "
                "a unique individual, use instance-of.\n"
                "4. Never emit cycles (A is-a B and B is-a A simultaneously).\n"
                "{examples}\n"
                "Text: {context}\n"
                "Triples:"
            )
        if candidate_terms_block is None:
            candidate_terms_block = "\nCandidate terms (from the seed ontology, use if relevant): {terms}\n"
        if examples_block is None:
            examples_block = "\nExamples:\n{examples}\n"
        if example_format is None:
            example_format = "Context: {context}\nTriples:\n{triples}"
        self.prompt_template = self._check_template(
            "prompt_template", prompt_template,
            allowed=("predicates", "candidate_terms", "examples", "context"), required=("context",))
        self.candidate_terms_block = self._check_template("candidate_terms_block", candidate_terms_block, ("terms",))
        self.examples_block = self._check_template("examples_block", examples_block, ("examples",))
        self.example_format = self._check_template("example_format", example_format, ("context", "triples"))
        self.construction_target = construction_target
        self.expansion_target = expansion_target
        self.initial_key = initial_key
        self.pool: List[Dict[str, Any]] = []
        self.bm25 = None
        self.dense_model = None
        self.dense_active = False
        self.pool_embeddings = None
        self.gazetteer: Dict[str, str] = {}

    def _check_template(self, name: str, template: str, allowed: Sequence[str],
                        required: Optional[Sequence[str]] = None) -> str:
        """
        Check that a prompt text is a valid template with the right placeholders. Used by ``__init__``.

        Args:
            name: Name of the setting, for the error message.
            template: The prompt text.
            allowed: Placeholders that the text may contain.
            required: Placeholders that it must contain. ``None``: all of ``allowed``.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the text has a brace that is not part of a placeholder, an unknown placeholder, or lacks a
                required one.
        """
        required = allowed if required is None else required
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(
                f"{name} is not a valid template ({exc}). Write literal braces as {{{{ and }}}}."
            ) from None
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"{name} has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed)
                + ". Write literal braces as {{ and }}."
            )
        missing = [f for f in required if f not in fields]
        if missing:
            raise ValueError(f"{name} must contain " + " and ".join("{" + f + "}" for f in missing) + ".")
        return template

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings, without the API key. Works at any time.

        Returns:
            A dict with each ``__init__`` argument except ``api_key``, and its current value.

        Example::

            config = learner.get_config()
            print(config["k"])  # 6
            same_learner = LaboroAIPrimitiveLearner(**config, api_key=api_key)  # a learner with the same settings
        """
        return {
            "model_id": self.model_id,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "max_completion_tokens": self.max_completion_tokens,
            "k": self.k,
            "use_dense": self.use_dense,
            "dense_model_id": self.dense_model_id,
            "device": self.device,
            "predicates": list(self.predicates),
            "symmetric_predicates": sorted(self.symmetric_predicates),
            "prompt_template": self.prompt_template,
            "candidate_terms_block": self.candidate_terms_block,
            "examples_block": self.examples_block,
            "example_format": self.example_format,
            "construction_target": self.construction_target,
            "expansion_target": self.expansion_target,
            "initial_key": self.initial_key,
        }

    def _is_gemini(self, model: str) -> bool:
        """
        Tell whether a model is one of Google's Gemini models, which are called through Google's API. Used by ``load``.

        Args:
            model: A model name.

        Returns:
            ``True`` if the name starts with ``"gemini"``.
        """
        return model.startswith("gemini")

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Connect to the model's API: create the API client that ``call_llm`` uses. No request is sent yet.

        Call it once before anything that calls the model: ``predict``, ``extract_triples`` and ``call_llm``.
        ``LearnerPipeline`` calls it for you. For ``gemini...`` models, the client uses Google's OpenAI-compatible
        API unless ``base_url`` is given, so the same calls work for them.

        Args:
            model_id: A model to use instead of ``model_id``. ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            EnvironmentError: If no ``api_key`` was given and the environment variable (``OPENAI_API_KEY``, or
                ``GEMINI_API_KEY`` for ``gemini...`` models) is not set either.

        Example::

            learner = LaboroAIPrimitiveLearner(model_id="gpt-5.4", api_key=api_key)
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        key_env = "GEMINI_API_KEY" if self._is_gemini(self.model_id) else "OPENAI_API_KEY"
        api_key = self.api_key or os.getenv(key_env)
        if not api_key:
            raise EnvironmentError(
                f"No API key for '{self.model_id}': pass api_key=... to {type(self).__name__}, or set the "
                f"{key_env} environment variable."
            )
        gemini_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
        base_url = self.base_url or (gemini_url if self._is_gemini(self.model_id) else None)
        self.client = OpenAI(api_key=api_key, base_url=base_url)

    def call_llm(self, prompt: str) -> str:
        """
        Send one prompt to the model and return its answer.

        Call ``load`` first: it connects to the model's API. ``fit`` is not needed. Errors of the API itself, such as a
        wrong key, are raised as the API reports them.

        Args:
            prompt: The prompt, sent as one user message.

        Returns:
            The model's answer, or ``""`` if it is empty.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner = LaboroAIPrimitiveLearner(model_id="gpt-5.4", api_key=api_key)
            learner.load()
            print(learner.call_llm("Name two units of length."))
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the model's API.")
        response = self.client.chat.completions.create(
            model=self.model_id,
            messages=[{"role": "user", "content": prompt}],
            temperature=self.temperature,
            max_completion_tokens=self.max_completion_tokens,
        )
        return response.choices[0].message.content or ""

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_construction"``.

        Training records (``test=False``) become the examples, with ``_fit``. Test records are predicted with
        ``_predict``, which needs ``fit`` and ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., construction_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples, task="ontology_construction")
        self._fit(samples, task="ontology_construction")
        return None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_expansion"``.

        Training records (``test=False``) become the examples, with ``_fit``. Test records are predicted with
        ``_predict``, which needs ``fit`` and ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., expansion_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples, task="ontology_expansion")
        self._fit(samples, task="ontology_expansion")
        return None

    def _pool_entry(self, sample: Dict[str, Any], task: str) -> Dict[str, Any]:
        """
        Turn a training record into an example: its text and all its triples. Used by ``_fit``.

        Args:
            sample: A training record.
            task: ``"ontology_construction"``, or ``"ontology_expansion"``: then the example's triples are the seed
                triples plus the added ones, so that the example shows the whole ontology.

        Returns:
            ``{"context": ..., construction_target: [...]}``, without repeated triples.

        Raises:
            ValueError: If the record has no ``construction_target`` field (construction) or no ``expansion_target``
                field (expansion).
        """
        if task == "ontology_construction":
            if self.construction_target not in sample:
                raise ValueError(f"Construction training records need '{self.construction_target}'.")
            triples = sample[self.construction_target]
        else:
            if self.expansion_target not in sample:
                raise ValueError(f"Expansion training records need '{self.expansion_target}'.")
            triples = list(sample.get(self.initial_key) or []) + list(sample[self.expansion_target])
        return {"context": sample["context"], self.construction_target: self.dedupe([list(t) for t in triples])}

    def _fit(self, data: List[Dict[str, Any]], task: str) -> None:
        """
        Keep the training records as examples, index them for ``retrieve``, and build the gazetteer. Used by ``fit``.

        With ``use_dense``, the embedding model is loaded here (and downloaded the first time).

        Args:
            data: The training records.
            task: ``"ontology_construction"`` or ``"ontology_expansion"``.

        Raises:
            ValueError: If there are no records, or if a record has no triples (see ``_pool_entry``).
        """
        pool = [self._pool_entry(sample, task) for sample in data]
        if not pool:
            raise ValueError(f"{type(self).__name__} needs at least one labeled training record for its example pool.")
        self._index_pool(pool)
        self.gazetteer = self.build_gazetteer(pool)

    def _predict(self, data: List[Dict[str, Any]], task: str) -> List[Dict[str, Any]]:
        """
        Predict the triples of each record, with one model request each. Used by ``predict``; needs ``fit`` and
        ``load``.

        For each record: ``build_task_prompt``, ``call_llm`` and ``_finalise``.

        Args:
            data: The test records.
            task: ``"ontology_construction"`` or ``"ontology_expansion"``.

        Returns:
            One ``{"id": ..., <field>: [...]}`` dict per record, in the same order, where ``<field>`` is
            ``construction_target`` or ``expansion_target``.

        Raises:
            RuntimeError: If ``fit`` or ``load`` has not been called.
        """
        self._require_fit()
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the model's API.")
        target = self.construction_target if task == "ontology_construction" else self.expansion_target
        predictions = []
        for sample in data:
            raw = self.call_llm(self.build_task_prompt(sample, task))
            predictions.append({"id": sample["id"], target: self._finalise(sample, raw, task)})
        return predictions

    def _finalise(self, sample: Dict[str, Any], raw: str, task: str) -> List[List[str]]:
        """
        Read and clean the triples of a model answer for a record. Used by ``_predict`` and ``extract_triples``.

        Construction: ``parse_triples``, then ``postprocess`` with the gazetteer of the training records. Expansion:
        ``parse_triples`` and ``postprocess`` without the gazetteer (the seed terms set the spellings), then
        ``subtract_seed_triples``, then ``filter_to_allowed_terms`` with the record's seed terms.

        Args:
            sample: The record.
            raw: The model's answer.
            task: ``"ontology_construction"`` or ``"ontology_expansion"``.

        Returns:
            The cleaned ``[subject, relation, object]`` lists.
        """
        triples = self.parse_triples(raw)
        if task == "ontology_construction":
            return self.postprocess(triples, gazetteer=self.gazetteer)
        triples = self.postprocess(triples)
        triples = self.subtract_seed_triples(triples, sample.get(self.initial_key, []))
        return self.filter_to_allowed_terms(triples, self.seed_terms(sample))

    def _require_fit(self) -> None:
        """
        Check that ``fit`` has been called. Used by ``_predict`` and ``retrieve``.

        Raises:
            RuntimeError: If ``fit`` has not been called.
        """
        if self.bm25 is None:
            raise RuntimeError("Call fit() with labeled training records first: the examples come from them.")

    def extract_triples(self, context: str) -> List[List[str]]:
        """
        Extract the triples of any text, as ``predict`` does for a construction record.

        Call ``load`` first: it connects to the model's API. Call ``fit`` too for the best results: without it, the
        prompt shows no examples, and the spellings of the entities are not matched to those of the training records.

        Args:
            context: The text.

        Returns:
            The cleaned ``[subject, relation, object]`` lists.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            print(learner.extract_triples("A cat is a mammal. A mammal is an animal."))
        """
        return self._finalise({"context": context}, self.call_llm(self.build_task_prompt(
            {"context": context}, "ontology_construction")), "ontology_construction")

    def _tokenize(self, text: str) -> List[str]:
        """
        Split a text into lowercase words, for BM25. Used by ``_index_pool`` and ``_retrieve_indices``.

        Args:
            text: The text.

        Returns:
            The words: runs of letters, digits and underscores.
        """
        return re.findall(r"\w+", text.lower())

    def _rank_norm(self, scores: np.ndarray) -> np.ndarray:
        """
        Turn scores into ranks between 0 and 1: 1 for the best score, 0 for the worst. Used by ``_retrieve_indices``, so
        that BM25 and embedding scores, whose scales differ, can be averaged.

        Args:
            scores: One score per example.

        Returns:
            One rank per example, evenly spaced from 1 to 0; a single example gets 1.
        """
        order = np.argsort(-scores)
        ranks = np.empty_like(order, dtype=float)
        ranks[order] = np.arange(len(scores))
        return 1.0 - ranks / max(len(scores) - 1, 1)

    def _index_pool(self, pool: List[Dict[str, Any]]) -> None:
        """
        Keep the examples and index them: with BM25 and, with ``use_dense``, with sentence embeddings. Used by ``_fit``.

        If the embedding model cannot be loaded or used, retrieval falls back to BM25 alone, and ``dense_active`` is set
        to ``False``.

        Args:
            pool: The examples, as ``_pool_entry`` returns them.
        """
        self.pool = pool
        self.bm25 = BM25Okapi([self._tokenize(s["context"]) for s in pool])
        self.dense_active = self.use_dense
        self.pool_embeddings = None
        if self.dense_active:
            try:
                if self.dense_model is None:
                    self.dense_model = SentenceTransformer(self.dense_model_id, device=self.device)
                self.pool_embeddings = self.dense_model.encode(
                    [s["context"] for s in pool], normalize_embeddings=True
                )
            except Exception:
                self.dense_active = False

    def _retrieve_indices(self, query_context: str) -> List[int]:
        """
        Return the positions of the ``k`` examples most similar to a text. Used by ``retrieve``; needs ``fit``.

        The BM25 ranking and, if ``dense_active``, the embedding ranking are averaged with equal weight.

        Args:
            query_context: The text.

        Returns:
            Up to ``k`` positions in ``pool``, most similar first.
        """
        bm25_scores = np.array(self.bm25.get_scores(self._tokenize(query_context)))
        combined = self._rank_norm(bm25_scores)
        if self.dense_active and len(self.pool) > 0:
            q_emb = self.dense_model.encode([query_context], normalize_embeddings=True)[0]
            dense_scores = self.pool_embeddings @ q_emb
            combined = 0.5 * combined + 0.5 * self._rank_norm(dense_scores)
        top_idx = np.argsort(-combined)[: self.k]
        return top_idx.tolist()

    def retrieve(self, context: str) -> List[Dict[str, Any]]:
        """
        Return the ``k`` training records most similar to a text: the examples that the prompt for this text shows.

        Call ``fit`` first: the examples come from the training records. ``load`` is not needed.

        Two rankings are averaged with equal weight: by shared words (BM25) and, if ``dense_active``, by meaning
        (sentence embeddings).

        Args:
            context: The text.

        Returns:
            Up to ``k`` examples, most similar first, as ``{"context": ..., construction_target: [...]}`` dicts. After
            an expansion ``fit``, an example's triples are its seed triples plus the added ones.

        Raises:
            RuntimeError: If ``fit`` has not been called.

        Example::

            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            for example in learner.retrieve(test_data[0]["context"]):
                print(example["context"][:80])
        """
        self._require_fit()
        return [self.pool[i] for i in self._retrieve_indices(context)]

    def format_examples(self, examples: List[Dict[str, Any]]) -> str:
        """
        Format examples as the prompt shows them, with ``example_format``. Needs no ``fit`` and no ``load``.

        Args:
            examples: Records with a ``"context"`` and their triples under ``construction_target``, such as the ones
                that ``retrieve`` returns.

        Returns:
            The formatted examples, separated by blank lines, with each triple on its own line as
            ``subject<TAB>relation<TAB>object``.

        Example:
            >>> learner = LaboroAIPrimitiveLearner()
            >>> example = {"context": "Cats are mammals.", "primitive-ontology-triples": [["cat", "is-a", "mammal"]]}
            >>> learner.format_examples([example])
            'Context: Cats are mammals.\\nTriples:\\ncat\\tis-a\\tmammal'
        """
        blocks = []
        for sample in examples:
            triple_lines = "\n".join(f"{s}\t{p}\t{o}" for s, p, o in sample[self.construction_target])
            blocks.append(self.example_format.format(context=sample["context"], triples=triple_lines))
        return "\n\n".join(blocks)

    def build_prompt(self, context: str, few_shot_text: str = "",
                     candidate_terms: Optional[List[str]] = None) -> str:
        """
        Fill ``prompt_template`` for a text. Needs no ``fit`` and no ``load``.

        ``build_task_prompt`` uses it with the examples and seed terms of a record; call it directly to see the prompt
        for your own text, examples or terms.

        Args:
            context: The text, for ``{context}``.
            few_shot_text: Formatted examples (see ``format_examples``), put into ``examples_block``. ``""`` leaves the
                examples out.
            candidate_terms: Terms for ``candidate_terms_block`` (expansion). ``None`` or ``[]`` leaves them out.

        Returns:
            The filled-in prompt. ``{predicates}`` becomes ``predicates``, one per line.

        Example::

            learner = LaboroAIPrimitiveLearner()
            print(learner.build_prompt("Cats are mammals.", candidate_terms=["cat", "mammal"]))
        """
        return self.prompt_template.format(
            predicates="\n".join(f"  {p}" for p in self.predicates),
            candidate_terms=self.candidate_terms_block.format(terms=", ".join(candidate_terms))
            if candidate_terms else "",
            examples=self.examples_block.format(examples=few_shot_text) if few_shot_text else "",
            context=context,
        )

    def build_task_prompt(self, sample: Dict[str, Any], task: str) -> str:
        """
        Return the prompt that ``predict`` sends for a record. ``load`` is not needed: the model is not called.

        After ``fit``, the prompt shows the ``k`` most similar training records as examples; before ``fit``, it shows
        none. For expansion, it also lists the record's seed terms (see ``seed_terms``).

        Args:
            sample: A record with a ``"context"`` (and, for expansion, its ``"terms"``, ``"types"`` and seed triples).
            task: ``"ontology_construction"`` or ``"ontology_expansion"``.

        Returns:
            The filled-in prompt.

        Example::

            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            print(learner.build_task_prompt(test_data[0], "ontology_construction"))
        """
        context = sample["context"]
        few_shot_text = self.format_examples(self.retrieve(context)) if self.pool else ""
        candidate_terms = self.seed_terms(sample) if task == "ontology_expansion" else None
        return self.build_prompt(context, few_shot_text=few_shot_text, candidate_terms=candidate_terms)

    def parse_triples(self, raw_text: str) -> List[List[str]]:
        """
        Read the triples in a model answer, before cleaning. Needs no ``fit`` and no ``load``.

        Each line of the form ``subject<TAB>relation<TAB>object`` gives a triple, also after a bullet (``-``, ``*``) or
        a number (``1.``, ``2)``). All three parts are lowercased. Other lines, and triples whose relation is not in
        ``predicates``, are skipped.

        Args:
            raw_text: The model's answer.

        Returns:
            The ``[subject, relation, object]`` lists.

        Example:
            >>> LaboroAIPrimitiveLearner().parse_triples("1. Wheel\\tpart_of\\tCar\\nSure, here you go:")
            [['wheel', 'part_of', 'car']]
        """
        triple_line = re.compile(r"^\s*(?:[-*]\s*|\d+[.)]\s*)?(.+?)\t(.+?)\t(.+?)\s*$")
        triples = []
        for line in raw_text.splitlines():
            m = triple_line.match(line)
            if not m:
                continue
            s, p, o = (x.strip().lower() for x in m.groups())
            if p not in self.predicates:
                continue
            triples.append([s, p, o])
        return triples

    def postprocess(self, triples: List[List[str]], gazetteer: Optional[Dict[str, str]] = None) -> List[List[str]]:
        """
        Clean triples, as ``predict`` does. Needs no ``fit`` and no ``load``.

        The steps, in this order:

        1. ``normalize``: tidy the spellings; drop triples with an empty entity or an unknown relation.
        2. ``gazetteer_snap``, if a ``gazetteer`` is given: spell the entities as the training records do.
        3. ``dedupe``: remove repeated triples.
        4. ``drop_self_isa``: remove ``[A, is-a, A]``.
        5. ``break_cycles``: remove ``is-a`` triples until no entity is its own parent, directly or through others.
        6. ``mirror_symmetric``: add ``[B, p, A]`` for each ``[A, p, B]`` with a symmetric relation.
        7. ``dedupe`` again.

        Args:
            triples: ``[subject, relation, object]`` lists, such as the ones that ``parse_triples`` returns.
            gazetteer: Spellings from ``build_gazetteer``. ``predict`` uses the training records' spellings for
                construction, and none for expansion.

        Returns:
            The cleaned triples, ``is-a`` triples first.

        Example:
            >>> LaboroAIPrimitiveLearner().postprocess([["Person", "is-a", "Agent"], ["person", "is-a", "person"],
            ...                                         ["Image", "disjoint with", "Person"]])
            [['person', 'is-a', 'agent'], ['image', 'disjoint with', 'person'], ['person', 'disjoint with', 'image']]
        """
        triples = self.normalize(triples)
        if gazetteer:
            triples = self.gazetteer_snap(triples, gazetteer)
        triples = self.dedupe(triples)
        triples = self.drop_self_isa(triples)
        triples = self.break_cycles(triples)
        triples = self.mirror_symmetric(triples)
        triples = self.dedupe(triples)
        return triples

    def _norm_span(self, s: str) -> str:
        """
        Tidy one entity: lowercase, underscores as spaces, single spaces, no trailing ``.,;:``. Used by ``normalize``,
        ``build_gazetteer`` and the expansion filters.

        Args:
            s: The entity.

        Returns:
            The tidied entity; ``""`` if nothing is left.
        """
        s = s.strip().lower().replace("_", " ")
        s = re.sub(r"\s+", " ", s)
        return s.rstrip(".,;:").strip()

    def normalize(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Tidy the subject and object of each triple, and drop the triples that cannot be used. Needs no ``fit`` and no
        ``load``.

        Subjects and objects are lowercased, underscores become spaces, repeated spaces become one, and trailing
        ``.,;:`` are removed. A triple is dropped if its subject or object is then empty, or if its relation is not in
        ``predicates``. Relations are kept as they are.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The tidied triples.

        Example:
            >>> LaboroAIPrimitiveLearner().normalize([["Red_Wine.", "is-a", "Wine"], ["x", "likes", "y"]])
            [['red wine', 'is-a', 'wine']]
        """
        out = []
        for s, p, o in triples:
            s2, o2 = self._norm_span(s), self._norm_span(o)
            if p in self.predicates and s2 and o2:
                out.append([s2, p, o2])
        return out

    def build_gazetteer(self, examples: List[Dict[str, Any]]) -> Dict[str, str]:
        """
        Collect the preferred spelling of each entity in some records. Needs no ``fit`` and no ``load``. ``fit`` calls
        it with the training records.

        Spellings that differ only in spaces count as one entity, such as ``"red wine"`` and ``"redwine"``. Of these,
        the spelling with the most spaces is preferred, then the most common one, then the first in alphabetical order.

        Args:
            examples: Records with their triples under ``construction_target``.

        Returns:
            A dict from each entity, written without spaces, to its preferred spelling.

        Example:
            >>> learner = LaboroAIPrimitiveLearner()
            >>> learner.build_gazetteer([{"primitive-ontology-triples": [["redwine", "is-a", "red wine"]]}])
            {'redwine': 'red wine'}
        """
        variants: Dict[str, Counter] = {}
        for sample in examples:
            for s, p, o in sample.get(self.construction_target, []):
                for span in (s, o):
                    span_n = self._norm_span(span)
                    key = span_n.replace(" ", "")
                    variants.setdefault(key, Counter())[span_n] += 1
        gazetteer = {}
        for key, counter in variants.items():
            canonical = sorted(counter.items(), key=lambda kv: (-kv[0].count(" "), -kv[1], kv[0]))[0][0]
            gazetteer[key] = canonical
        return gazetteer

    def gazetteer_snap(self, triples: List[List[str]], gazetteer: Dict[str, str]) -> List[List[str]]:
        """
        Respell the subject and object of each triple with a gazetteer. Needs no ``fit`` and no ``load``.

        Args:
            triples: ``[subject, relation, object]`` lists, already tidied (see ``normalize``).
            gazetteer: Spellings from ``build_gazetteer``.

        Returns:
            The triples, with each entity that the gazetteer knows (compared without spaces) in its preferred spelling.

        Example:
            >>> LaboroAIPrimitiveLearner().gazetteer_snap([["redwine", "is-a", "wine"]], {"redwine": "red wine"})
            [['red wine', 'is-a', 'wine']]
        """
        out = []
        for s, p, o in triples:
            out.append([gazetteer.get(s.replace(" ", ""), s), p, gazetteer.get(o.replace(" ", ""), o)])
        return out

    def dedupe(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove repeated triples, keeping the first of each, in order. Needs no ``fit`` and no ``load``.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The triples without repeats.

        Example:
            >>> LaboroAIPrimitiveLearner().dedupe([["a", "is-a", "b"], ["c", "is-a", "d"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b'], ['c', 'is-a', 'd']]
        """
        seen = set()
        out = []
        for t in triples:
            key = tuple(t)
            if key not in seen:
                seen.add(key)
                out.append(t)
        return out

    def drop_self_isa(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove ``is-a`` triples whose subject and object are the same, such as ``[cat, is-a, cat]``. Needs no ``fit``
        and no ``load``.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The other triples.

        Example:
            >>> LaboroAIPrimitiveLearner().drop_self_isa([["cat", "is-a", "cat"], ["cat", "is-a", "animal"]])
            [['cat', 'is-a', 'animal']]
        """
        return [[s, p, o] for s, p, o in triples if not (p == "is-a" and s == o)]

    def break_cycles(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove ``is-a`` triples until no entity is its own parent, directly or through others. Needs no ``fit`` and no
        ``load``.

        From each cycle, the triple whose subject comes last in alphabetical order is removed.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The remaining ``is-a`` triples (each once), then the other triples.

        Example:
            >>> triples = [["cat", "is-a", "pet"], ["pet", "is-a", "cat"], ["cat", "part_of", "home"]]
            >>> LaboroAIPrimitiveLearner().break_cycles(triples)
            [['cat', 'is-a', 'pet'], ['cat', 'part_of', 'home']]
        """
        isa_edges = [(s, o) for s, p, o in triples if p == "is-a"]
        other = [[s, p, o] for s, p, o in triples if p != "is-a"]
        g = nx.DiGraph()
        g.add_edges_from(isa_edges)
        while True:
            try:
                cycle = nx.find_cycle(g)
            except nx.NetworkXNoCycle:
                break
            edge_to_drop = max(cycle, key=lambda e: e[0])
            g.remove_edge(edge_to_drop[0], edge_to_drop[1])
        return [[s, "is-a", o] for s, o in g.edges()] + other

    def mirror_symmetric(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Add the reverse of each triple with a symmetric relation (``symmetric_predicates``), if it is missing. Needs no
        ``fit`` and no ``load``.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The triples, followed by the added reverses.

        Example:
            >>> LaboroAIPrimitiveLearner().mirror_symmetric([["cat", "disjoint with", "dog"]])
            [['cat', 'disjoint with', 'dog'], ['dog', 'disjoint with', 'cat']]
        """
        existing = set(map(tuple, triples))
        mirrored = list(triples)
        for s, p, o in triples:
            if p in self.symmetric_predicates and (o, p, s) not in existing:
                mirrored.append([o, p, s])
                existing.add((o, p, s))
        return mirrored

    def _triple_entities(self, triples: List[List[str]]) -> Set[str]:
        """
        Return the subjects and objects of some triples. Used by ``seed_terms``.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The set of subjects and objects.
        """
        ents = set()
        for s, p, o in triples:
            ents.add(s)
            ents.add(o)
        return ents

    def seed_terms(self, sample: Dict[str, Any]) -> List[str]:
        """
        Return a record's seed terms: its terms, its types and the entities of its seed triples. Needs no ``fit`` and no
        ``load``.

        For expansion, the prompt lists these terms, and only triples between them are kept.

        Args:
            sample: A record with ``"terms"``, ``"types"`` and the seed triples (``initial_key``); a missing field
                counts as empty.

        Returns:
            The terms, tidied (see ``normalize``), without repeats, in alphabetical order.

        Example:
            >>> record = {"terms": ["Siamese_Cat"], "types": ["cat"],
            ...           "initial-primitive-ontology-triples": [["cat", "is-a", "pet"]]}
            >>> LaboroAIPrimitiveLearner().seed_terms(record)
            ['cat', 'pet', 'siamese cat']
        """
        terms = set(sample.get("terms", [])) | set(sample.get("types", []))
        terms |= self._triple_entities(sample.get(self.initial_key, []))
        return sorted({self._norm_span(t) for t in terms if t})

    def subtract_seed_triples(self, triples: List[List[str]], initial_triples: List[List[str]]) -> List[List[str]]:
        """
        Remove the triples that the ontology already has. Needs no ``fit`` and no ``load``.

        Triples are compared after tidying (see ``normalize``), so ``[Cat, is-a, Pet]`` matches ``[cat, is-a, pet]``.

        Args:
            triples: Predicted ``[subject, relation, object]`` lists.
            initial_triples: The record's seed triples (``initial_key``).

        Returns:
            The triples that are not seed triples.

        Example:
            >>> predicted = [["cat", "is-a", "pet"], ["dog", "is-a", "pet"]]
            >>> LaboroAIPrimitiveLearner().subtract_seed_triples(predicted, [["Cat", "is-a", "Pet"]])
            [['dog', 'is-a', 'pet']]
        """
        seed_set = {tuple(self._norm_span(x) for x in t) for t in initial_triples}
        return [t for t in triples if tuple(self._norm_span(x) for x in t) not in seed_set]

    def filter_to_allowed_terms(self, triples: List[List[str]], allowed_terms: List[str]) -> List[List[str]]:
        """
        Keep only the triples whose subject and object are both allowed terms. Needs no ``fit`` and no ``load``.

        For expansion, the allowed terms are the record's seed terms (see ``seed_terms``), so the model cannot add new
        entities.

        Args:
            triples: ``[subject, relation, object]`` lists.
            allowed_terms: The allowed terms, tidied as ``seed_terms`` returns them.

        Returns:
            The triples between allowed terms.

        Example:
            >>> predicted = [["cat", "is-a", "pet"], ["cat", "is-a", "toy"]]
            >>> LaboroAIPrimitiveLearner().filter_to_allowed_terms(predicted, ["cat", "pet"])
            [['cat', 'is-a', 'pet']]
        """
        allowed = set(allowed_terms)
        return [[s, p, o] for s, p, o in triples if self._norm_span(s) in allowed and self._norm_span(o) in allowed]