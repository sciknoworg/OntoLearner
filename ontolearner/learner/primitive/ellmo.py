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
import ast
import contextlib
import copy
import hashlib
import inspect
import io
import json
import math
import os
import random
import re
import string
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import dspy
import numpy as np
import spacy
from openai import OpenAI
from sentence_transformers import SentenceTransformer
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, precision_recall_fscore_support
from tqdm import tqdm

from ...base import PrimitiveOntologyLearner

class ELLMoHybridLearner(PrimitiveOntologyLearner):
    """
    Ontology construction in five steps, with spaCy, an LLM and clustering.

    For each document:

    1. ``extract_candidates``: spaCy lists candidate entities: noun phrases, names and single nouns.
    2. ``clean_candidates``: simple rules remove junk (articles, pronouns, punctuation) and repeats.
    3. ``refine_entities``: the LLM keeps only the candidates that are real ontology terms of the text.
    4. ``cluster_entities``: HDBSCAN groups similar terms, by their embeddings.
    5. ``relate_entities``: the LLM writes ``[subject, relation, object]`` triples between the terms.

    Nothing is trained. The LLM is called through an OpenAI-compatible API: OpenAI's, or your own server such as vLLM
    (``base_url``). Ontology expansion is not supported.

    How to use it:

    1. Create the learner and call ``load()``.
    2. Call ``predict`` with the test records. ``fit`` does nothing here; it exists because every OntoLearner learner
       has it, and ``LearnerPipeline`` calls it.

    Records are dicts with an ``"id"`` and a ``"context"``: the document, as ``"Title: ...\\n\\nContent: ..."``. Steps 1
    to 3 use the text after ``Content:``; step 5 sees the whole context. ``predict`` returns one
    ``{"id": ..., "primitive-ontology-triples": [...]}`` dict per record (the field is ``construction_target``).

    Example::

        learner = ELLMoHybridLearner(model_id="gpt-4o-mini", api_key=api_key)
        learner.load()
        predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` loads the spaCy pipeline (``spacy_model``) and the embedding model (``embedding_model_id``), and
      connects to the LLM's API. ``predict`` and steps 1, 3, 4 and 5 need it.
    * ``fit`` does nothing for this learner, so no method needs it.
    * ``clean_candidates`` (step 2) and ``get_config`` need neither.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you. Each step is also a public method, so you
    can run the steps one by one and look at what each returns.
    """

    def __init__(
        self,
        model_id: str = "google/gemma-4-31B-it",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        *,
        temperature: Optional[float] = None,
        request_timeout: float = 1200.0,
        max_request_attempts: int = 6,
        max_concurrent_requests: int = 256,
        spacy_model: str = "en_core_web_sm",
        noun_phrase_extending_prepositions: Sequence[str] = ("of", "from", "for"),
        add_all_nouns: bool = True,
        add_all_proper_nouns: bool = True,
        non_entity_words: Optional[Sequence[str]] = None,
        leading_words_to_strip: Sequence[str] = ("a", "an", "the", "this", "that", "these", "those"),
        min_entity_length: int = 2,
        conjunction_to_split: str = " and ",
        embedding_model_id: str = "nomic-ai/nomic-embed-text-v1.5",
        device: Optional[str] = None,
        trust_remote_code: bool = True,
        hdbscan_min_cluster_size: int = 2,
        hdbscan_min_samples: int = 2,
        relations: Optional[Sequence[str]] = None,
        entity_cleaning_prompt_template: Optional[str] = None,
        relation_system_prompt_template: Optional[str] = None,
        relation_user_prompt_template: str = ('Generate a list of all related entities using the following clusters. '
                                              '{retry_instruction} \nclusters = "{clusters}"\ntext = "{text}"'),
        format_retry_instruction: str = "YOUR OUTPUT MUST BE A COMPATIBLE PYTHON-FORMATTED LIST OF TRIPLES.",
        unclustered_retry_instruction: str = ("Since you weren't able to find connections when the clusters were "
                                              "provided previously, try again with the unstructured entities."),
        construction_target: str = "primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Name of the chat model.
            api_key: Key for the model's API. ``None`` reads the ``OPENAI_API_KEY`` environment variable; a server at
                ``base_url``, such as vLLM, needs no key.
            base_url: Address of an OpenAI-compatible server, such as vLLM. ``None`` uses OpenAI.
            temperature: Randomness of the answers; 0 gives the same answer every time. ``None`` keeps the server's
                default.
            request_timeout: Seconds to wait for one answer.
            max_request_attempts: How often a failed request is tried before the error is raised.
            max_concurrent_requests: How many documents are sent to the LLM at the same time in step 3.
            spacy_model: spaCy pipeline used in step 1.
            noun_phrase_extending_prepositions: A noun phrase is extended by a following phrase that starts with one of
                these words, so ``bowl`` and ``of rice`` become ``bowl of rice``.
            add_all_nouns: Also use every single noun as a candidate.
            add_all_proper_nouns: Together with ``add_all_nouns``, also use every single name.
            non_entity_words: Words that are never entities, such as pronouns. ``None`` uses the default list.
            leading_words_to_strip: Words removed from the start of a candidate, such as ``the``.
            min_entity_length: Candidates shorter than this many characters are dropped.
            conjunction_to_split: A candidate ``A and B`` is split into ``A`` and ``B`` when both appear in the text.
            embedding_model_id: Sentence-transformers model that turns the terms into embeddings for step 4.
            device: Device for the embedding model, such as ``"cpu"`` or ``"cuda"``. ``None`` picks one.
            trust_remote_code: Let the embedding model run its own code (the default nomic model needs this).
            hdbscan_min_cluster_size: Smallest number of terms that HDBSCAN reports as a group.
            hdbscan_min_samples: How many close neighbours a term needs to be the centre of a group.
            relations: Relations the LLM may use in step 5. ``None`` uses the default ten.
            entity_cleaning_prompt_template: Prompt of step 3; it can use ``{text}`` and ``{entities}``. ``None`` uses
                the default prompt.
            relation_system_prompt_template: Instructions of step 5; it can use ``{relations}``. ``None`` uses the
                default prompt.
            relation_user_prompt_template: Request of step 5; it can use ``{retry_instruction}``, ``{clusters}`` and
                ``{text}``.
            format_retry_instruction: Added to the request when the answer was not a Python list; the LLM then gets one
                more try.
            unclustered_retry_instruction: Added when the LLM found no triples; the terms are then sent again without
                groups.
            construction_target: Record field where the predicted triples are written.

        Raises:
            ValueError: If a prompt template has an unknown placeholder, or a brace that is not part of a placeholder.
        """
        super().__init__()
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.request_timeout = request_timeout
        self.max_request_attempts = max_request_attempts
        self.max_concurrent_requests = max_concurrent_requests
        self.spacy_model = spacy_model
        self.noun_phrase_extending_prepositions = list(noun_phrase_extending_prepositions)
        self.add_all_nouns = add_all_nouns
        self.add_all_proper_nouns = add_all_proper_nouns
        if non_entity_words is None:
            non_entity_words = ["a", "an", "the", "this", "that", "these", "those", "which", "who", "whom",
                                "it", "they", "we", "i", "you", "he", "she", "them", "us"]
        self.non_entity_words = list(non_entity_words)
        self.leading_words_to_strip = list(leading_words_to_strip)
        self.min_entity_length = min_entity_length
        self.conjunction_to_split = conjunction_to_split
        self.embedding_model_id = embedding_model_id
        self.device = device
        self.trust_remote_code = trust_remote_code
        self.hdbscan_min_cluster_size = hdbscan_min_cluster_size
        self.hdbscan_min_samples = hdbscan_min_samples
        if relations is None:
            relations = ["is-a", "instance-of", "is defined by", "equivalent class", "has part", "part_of",
                         "tree view", "exact match", "type", "disjoint with"]
        self.relations = list(relations)
        if entity_cleaning_prompt_template is None:
            entity_cleaning_prompt_template = """You are an entity-extraction post-processor.

            INPUTS
            - SOURCE_TEXT: the original passage.
            - PRE_CLEANED_ENTITIES: candidate entity strings already cleaned by code.

            GOAL
            Return a filtered list of ontology entities (stable term/class labels) supported by SOURCE_TEXT.

            HARD CONSTRAINTS
            1) No invention: only keep/modify/split/merge items derived from PRE_CLEANED_ENTITIES.
            2) Exact-match output: every final entity must be an EXACT substring of SOURCE_TEXT.
            3) Output must be STRICT JSON only with exactly: {{ "entities": [...] }}.

            ADDITIONAL RULES (to improve recall under exact-substring scoring)
            - Canonical span preference: if multiple in-text substrings could match a candidate, output the MOST CANONICAL ontology label by:
                (i) preferring the exact in-text spelling/case/punctuation/spacing (including underscores vs spaces),
                (ii) preferring the SHORTEST clean noun-phrase label when the longer span just adds descriptive modifiers.
            Example: if SOURCE_TEXT contains both "latch" and "heavy-duty latch", output "latch" (unless the longer form is the only match).
            - If SOURCE_TEXT contains BOTH a general label and a more specific label, and both are present as exact substrings, keep BOTH.
            Example: keep "plume" if "bubble plume" is kept and "plume" appears in SOURCE_TEXT.

            DECISION POLICY (optimize F1: keep recall reasonable without losing precision)

            TIER 1: DEFINITONAL / TAXONOMIC KEEP (high confidence)
            Keep a candidate if it appears in the SAME SENTENCE as one of these cues (case-insensitive):
            - "is a", "is an", "is-a"
            - "subclass of", "sub-class of"
            - "instance of", "instance-of"
            - "classified as", "categorized as", "belongs to"
            - "a type of", "a kind of", "a form of"
            - "defined as", "recognized as", "referred to as", "treated as"
            - "serves as", "functions as", "represents", "falls under", "under the umbrella of"
            - "disjoint with"

            TIER 2: ONTOLOGY-LABEL KEEP (medium confidence; use when Tier 1 fails)
            If Tier 1 does not apply, you MAY still keep a candidate only if ALL are true:
            a) The candidate looks like an ontology label (not a full clause):
            - noun phrase, often multi-word; may include parentheses/commas like "(raw)" or "(baked, frozen)"
            - may be a Latin taxon-like token (e.g., "equidae") or a technical compound unit
            b) The candidate is NOT merely an incidental item (ingredient/tool/person/place) in narrative context.
            c) The candidate appears in a classification context, e.g., same sentence contains words like:
            "taxonomy", "classification", "category", "group", "term", "designation", "ontology", "hierarchy".
            OR the candidate appears in an explicit list of subtypes/examples (e.g., "including X, Y, Z").
            OR the candidate appears near a definitional cue within +/- 1 sentence (to avoid missing terms when wording spans sentences).

            DROP RULES (still apply)
            - Drop generic narrative nouns/abstract qualities ("consistency", "position", "mobility") unless clearly used as a term/class.
            - Drop roles ("engineers") and generic activities ("testing") unless clearly used as an ontology term.
            - Drop long clause fragments containing verbs (e.g., "structure governs ...")—not entity labels.

            ALLOWED OPERATIONS
            - Verify/repair exact match by selecting the correct in-text substring (capitalization/hyphen/apostrophe/underscore/spacing fixes).
            - Boundary fix (shorten/expand) only if the final result is an exact substring.
            - Split/merge when justified.
            - If PRE_CLEANED_ENTITIES contains a non-matching formatting variant (e.g., underscores vs spaces), you may output the matching in-text variant.

            OUTPUT (STRICT JSON ONLY)
            {{ "entities": ["..."] }}

            SOURCE_TEXT:
            <<<{text}>>>

            PRE_CLEANED_ENTITIES:
            {entities}

            Return the JSON now."""
        if relation_system_prompt_template is None:
            relation_system_prompt_template = """
    You have the critical task of determining taxonomic relations within a body of text.
    Expect a list of suggested clusters of entities and a paragraph of context as your input. From this,
    you must determine which relations best describe the connectivity of entities within the same clusters and entities in different cluster.

    You should return output formatted like:

    [[
        "entity1",
        "instance-of",
        "entity2"
    ],
    [
        "entity2",
        "is-a",
        "entity4"
    ]]

    Only consider the given entities within the cluster when deriving relations. 
    If you cannot find a logical taxonomic relation between ANY of the entities, return None.
    Do NOT output any extra text besides your final answser.

    The list of relations you may use are:
    {relations}
    """
        self.entity_cleaning_prompt_template = self._check_template(
            "entity_cleaning_prompt_template", entity_cleaning_prompt_template, ["text", "entities"])
        self.relation_system_prompt_template = self._check_template(
            "relation_system_prompt_template", relation_system_prompt_template, ["relations"])
        self.relation_user_prompt_template = self._check_template(
            "relation_user_prompt_template", relation_user_prompt_template, ["retry_instruction", "clusters", "text"])
        self.format_retry_instruction = format_retry_instruction
        self.unclustered_retry_instruction = unclustered_retry_instruction
        self.construction_target = construction_target
        self.nlp = None
        self.embedding_model = None
        self.client = None

    def _check_template(self, name: str, template: str, allowed: Sequence[str]) -> str:
        """
        Check that a prompt template uses only the allowed placeholders. Used by ``__init__``.

        Args:
            name: Name of the setting, for the error message.
            template: The prompt text.
            allowed: Placeholders that the text may contain.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the text has an unknown placeholder, or a brace that is not part of a placeholder.
        """
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(f"{name} is not a valid template ({exc}). Write literal braces as {{{{ and }}}}.") from None
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"{name} has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + ". Write literal braces as {{ and }}."
            )
        return template

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings, without the API key. Works at any time.

        Returns:
            A dict with each ``__init__`` argument except ``api_key``, and its current value.

        Example::

            config = learner.get_config()
            same_learner = ELLMoHybridLearner(**config, api_key=api_key)  # a learner with the same settings
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Load spaCy and the embedding model, and connect to the LLM's API.

        Call it once before ``predict``, and before steps 1, 3, 4 and 5. ``LearnerPipeline`` calls it for you. The spaCy
        pipeline must be installed first (for the default: ``python -m spacy download en_core_web_sm``); the embedding
        model is downloaded the first time.

        Args:
            model_id: A chat model to use instead of ``model_id``. ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            EnvironmentError: If there is no API key: no ``api_key``, no ``OPENAI_API_KEY`` environment variable and no
                ``base_url`` (a server at ``base_url``, such as vLLM, needs no key, so any value is sent).

        Example::

            learner = ELLMoHybridLearner(model_id="gpt-4o-mini", api_key=api_key)
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        self.nlp = spacy.load(self.spacy_model)
        self.embedding_model = SentenceTransformer(self.embedding_model_id, device=self.device,
                                                   trust_remote_code=self.trust_remote_code)
        api_key = self.api_key or os.getenv("OPENAI_API_KEY") or ("anything" if self.base_url else None)
        if not api_key:
            raise EnvironmentError(f"No API key for '{self.model_id}': pass api_key=... or base_url=....")
        self.client = OpenAI(api_key=api_key, base_url=self.base_url, timeout=self.request_timeout)

    def _chat(self, messages: List[Dict[str, str]]) -> str:
        """
        Send chat messages to the LLM and return its answer. Used by ``refine_entities`` and ``_ask_for_triples``; needs
        ``load``.

        A failed request is sent again, up to ``max_request_attempts`` tries, after waiting 1, 2, 4, ... seconds (at
        most 30).

        Args:
            messages: Chat messages, such as ``[{"role": "user", "content": prompt}]``.

        Returns:
            The LLM's answer, or ``""`` if it is empty.

        Raises:
            RuntimeError: If ``load`` has not been called.
            Exception: The error of the last try, if every try failed.
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        options = {} if self.temperature is None else {"temperature": self.temperature}
        for attempt in range(1, self.max_request_attempts + 1):
            try:
                response = self.client.chat.completions.create(model=self.model_id, messages=messages, **options)
                return response.choices[0].message.content or ""
            except Exception:
                if attempt == self.max_request_attempts:
                    raise
                time.sleep(min(2 ** (attempt - 1), 30))
        return ""

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_construction"``.

        Nothing is trained, so training records (``test=False``) are ignored. Test records are predicted with
        ``_predict``, which needs ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., construction_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        return self._predict(samples) if test else None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Not supported: this learner builds an ontology from text, but does not extend an existing one.

        ``fit`` and ``predict`` call this method when ``task="ontology_expansion"``.

        Args:
            data: The records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(f"{type(self).__name__} supports ontology construction only.")

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Run the five steps on every record. Used by ``predict``; needs ``load``.

        Steps 1 to 3 use the text after ``Content:``, and step 3 runs for up to ``max_concurrent_requests`` records at a
        time. Steps 4 and 5 run for each record with at least two terms; step 5 sees the whole context, with literal
        ``\\n`` sequences removed.

        Args:
            data: The test records.

        Returns:
            One ``{"id": ..., construction_target: [...]}`` dict per record, in the same order.

        Raises:
            RuntimeError: If ``load`` has not been called.
        """
        if self.nlp is None or self.embedding_model is None:
            raise RuntimeError("Call load() first: it loads spaCy and the embedding model.")
        texts = [self._content(sample.get("context", "")) for sample in data]
        candidates = [self.clean_candidates(self.extract_candidates(text), text) for text in texts]
        with ThreadPoolExecutor(max_workers=max(1, self.max_concurrent_requests)) as pool:
            entities = list(pool.map(self.refine_entities, candidates, texts))
        predictions = []
        for sample, found in tqdm(list(zip(data, entities)), desc="ELLMo hybrid"):
            context = sample.get("context", "").replace("\\n", "")
            triples = self.relate_entities(self.cluster_entities(found), context, found) if len(found) > 1 else []
            predictions.append({"id": sample["id"], self.construction_target: triples})
        return predictions

    def _content(self, context: str) -> str:
        """
        Return the text after ``Content:`` in a record's context. Used by ``_predict``.

        Args:
            context: The record's context.

        Returns:
            The text after ``Content:`` (case ignored), or the whole context if it has none.
        """
        match = re.search(r"(?is)\bcontent\s*:\s*(.*)\Z", context)
        return match.group(1).lstrip() if match else context

    def extract_candidates(self, text: str) -> List[str]:
        """
        Step 1: return the candidate entities of a text, in the order they appear.

        Call ``load`` first: it loads the spaCy pipeline.

        The candidates are noun phrases (extended by a following phrase that starts with one of
        ``noun_phrase_extending_prepositions``), runs of names, and, with ``add_all_nouns``, every single noun. They are
        sorted by their place in the text, so the prompts are the same in every run. Repeats and junk are removed in
        step 2.

        Args:
            text: The document's text.

        Returns:
            The candidates, as text.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            learner.extract_candidates("The kilogram is a unit of mass. Cheddar and Brie are cheeses.")
            # ['The', 'The kilogram', 'kilogram', 'a unit of mass', 'unit', 'mass', 'mass', 'Cheddar', 'Cheddar', ...]
        """
        if self.nlp is None:
            raise RuntimeError("Call load() first: it loads spaCy.")
        doc = self.nlp(text)
        mentions, names = [], []
        for chunk in doc.noun_chunks:
            mention = self._extend_noun_phrase(chunk)
            mentions.append(mention)
            names.extend(self._proper_noun_groups(mention))
        candidates = set(self._unique_spans(mentions)).union(self._unique_spans(names))
        if self.add_all_nouns:
            kinds = {"NOUN", "PROPN"} if self.add_all_proper_nouns else {"NOUN"}
            candidates = candidates.union(token for token in doc if token.pos_ in kinds)
        return [c.text for c in sorted(candidates, key=lambda c: (c.idx, c.idx + len(c.text)) if hasattr(c, "idx")
                                       else (c.start_char, c.end_char))]

    def _extend_noun_phrase(self, chunk: Any) -> Any:
        """
        Extend a spaCy noun phrase with a following phrase that starts with one of
        ``noun_phrase_extending_prepositions``, so that ``bowl`` and ``of rice`` become ``bowl of rice``. Used by
        ``extract_candidates``.

        Args:
            chunk: A spaCy noun chunk.

        Returns:
            The extended spaCy span.
        """
        end = chunk.end
        for prep in chunk.root.children:
            if prep.dep_ == "prep" and prep.lower_ in self.noun_phrase_extending_prepositions:
                end = max(end, max(token.i for token in prep.subtree) + 1)
        return chunk.doc[chunk.start:end]

    def _proper_noun_groups(self, span: Any) -> List[Any]:
        """
        Return the runs of names in a span: a name or a title-case word, followed by any names. Used by
        ``extract_candidates``.

        Args:
            span: A spaCy span.

        Returns:
            The runs, as spaCy spans.
        """
        doc, groups, i = span.doc, [], span.start
        while i < span.end:
            if doc[i].pos_ == "PROPN" or doc[i].text.istitle():
                j = i + 1
                while j < span.end and doc[j].pos_ == "PROPN":
                    j += 1
                groups.append(doc[i:j])
                i = j
            else:
                i += 1
        return groups

    def _unique_spans(self, spans: List[Any]) -> List[Any]:
        """
        Remove spans with the same start and end in the text, keeping the first. Used by ``extract_candidates``.

        Args:
            spans: spaCy spans.

        Returns:
            The spans without repeats.
        """
        seen, unique = set(), []
        for span in spans:
            if (span.start_char, span.end_char) not in seen:
                seen.add((span.start_char, span.end_char))
                unique.append(span)
        return unique

    def clean_candidates(self, candidates: List[str], text: str) -> List[str]:
        """
        Step 2: tidy the candidates and drop junk. Needs no ``load``.

        Words such as ``the`` are removed from the start (``leading_words_to_strip``), trailing punctuation is removed,
        and ``A and B`` is split when both parts appear in the text. Junk (see ``non_entity_words`` and
        ``min_entity_length``) and repeats (case ignored) are dropped.

        Args:
            candidates: The candidates of step 1.
            text: The document's text.

        Returns:
            The cleaned candidates, in order.

        Example:
            >>> learner = ELLMoHybridLearner()
            >>> candidates = ["The kilogram", "a unit of mass.", "Cheddar and Brie", "it", "kilogram"]
            >>> learner.clean_candidates(candidates, "The kilogram is a unit of mass. Cheddar and Brie are cheeses.")
            ['kilogram', 'unit of mass', 'Cheddar', 'Brie']
        """
        normal_text = re.sub(r"\s+", " ", text).strip().replace("’", "'")
        cleaned = []
        for candidate in candidates:
            if self._is_junk(candidate):
                continue
            candidate = re.sub(r"\s+", " ", candidate).strip()
            candidate = re.sub(r"\s+", " ", re.sub(r"\s*\)\s*", ")", re.sub(r"\s*\(\s*", " (", candidate))).strip()
            candidate = candidate.replace("’", "'")
            words = candidate.split()
            while words and words[0].lower() in self.leading_words_to_strip:
                words = words[1:]
            candidate = re.sub(r"[ \t\r\n\.,;:!?]+$", "", " ".join(words)).strip()
            cleaned.extend(part for part in self._split_conjunction(candidate, normal_text) if not self._is_junk(part))
        unique, seen = [], set()
        for entity in cleaned:
            if entity.lower() not in seen:
                seen.add(entity.lower())
                unique.append(entity)
        return unique

    def _is_junk(self, entity: str) -> bool:
        """
        Tell whether a candidate is junk: empty, shorter than ``min_entity_length``, one of ``non_entity_words`` (case
        ignored), or without any letter or digit. Used by ``clean_candidates``.

        Args:
            entity: A candidate.

        Returns:
            ``True`` for junk.
        """
        return (not entity or len(entity) < self.min_entity_length or entity.lower() in self.non_entity_words
                or not any(ch.isalnum() for ch in entity))

    def _split_conjunction(self, entity: str, text: str) -> List[str]:
        """
        Split a candidate ``A and B`` (``conjunction_to_split``) into the parts that appear in the text. Used by
        ``clean_candidates``.

        Args:
            entity: A candidate.
            text: The document's text.

        Returns:
            The parts that appear in the text, or the candidate itself if it has no conjunction or neither part appears.
        """
        if self.conjunction_to_split not in entity:
            return [entity]
        left, right = (part.strip() for part in entity.split(self.conjunction_to_split, 1))
        parts = [part for part in (left, right) if part and part in text]
        return parts or [entity]

    def refine_entities(self, candidates: List[str], text: str) -> List[str]:
        """
        Step 3: ask the LLM which candidates are real ontology terms of the text.

        Call ``load`` first: it connects to the LLM's API. The prompt is ``entity_cleaning_prompt_template``.

        Args:
            candidates: The cleaned candidates of step 2.
            text: The document's text.

        Returns:
            The terms that the LLM kept; it may also fix their spelling to match the text. If its answer is not JSON of
            the form ``{"entities": [...]}``, all candidates are kept.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            text = "The kilogram is a unit of mass."
            terms = learner.refine_entities(learner.clean_candidates(learner.extract_candidates(text), text), text)
        """
        prompt = self.entity_cleaning_prompt_template.format(text=text, entities=candidates)
        answer = self._chat([{"role": "user", "content": prompt}])
        try:
            parsed = json.loads(answer)
        except json.JSONDecodeError:
            return list(candidates)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("entities"), list):
            return list(candidates)
        return [e.text if hasattr(e, "text") else str(e) for e in parsed["entities"]]

    def cluster_entities(self, entities: List[str]) -> Dict[str, List[str]]:
        """
        Step 4: group the terms by their embeddings, with HDBSCAN.

        Call ``load`` first: it loads the embedding model.

        Args:
            entities: The terms of step 3; at least two.

        Returns:
            ``{group label: terms}``, such as ``{"0": [...], "1": [...], "-1": [...]}``. The label ``"-1"`` holds the
            terms that are in no group.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            learner.cluster_entities(["kilogram", "gram", "metre", "centimetre"])
            # for example {'0': ['kilogram', 'gram'], '1': ['metre', 'centimetre']}
        """
        if self.embedding_model is None:
            raise RuntimeError("Call load() first: it loads the embedding model.")
        hdbscan = HDBSCAN(min_cluster_size=self.hdbscan_min_cluster_size, min_samples=self.hdbscan_min_samples,
                          n_jobs=-1)
        labels = hdbscan.fit_predict(self.embedding_model.encode(entities))
        clusters = {}
        for label in set(labels):
            clusters[str(label)] = [entities[i] for i in range(len(entities)) if labels[i] == label]
        return clusters

    def relate_entities(self, clusters: Any, text: str, entities: List[str]) -> List[List[str]]:
        """
        Step 5: ask the LLM for ``[subject, relation, object]`` triples among the grouped terms.

        Call ``load`` first: it connects to the LLM's API.

        The instructions (``relation_system_prompt_template``, listing ``relations``) and the request
        (``relation_user_prompt_template``) are sent together. If the answer is not a Python list, the LLM gets one more
        try (``format_retry_instruction``). If it finds no triples, the terms are sent once more without groups
        (``unclustered_retry_instruction``).

        Args:
            clusters: The groups of step 4.
            text: The text shown to the LLM; ``predict`` gives the whole context.
            entities: The terms of step 3, for the try without groups.

        Returns:
            The ``[subject, relation, object]`` lists; ``[]`` if the LLM found none.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            groups = learner.cluster_entities(terms)
            learner.relate_entities(groups, text, terms)
            # for example [['kilogram', 'instance-of', 'unit of mass']]
        """
        triples = self._ask_for_triples(clusters, text)
        if triples is None:
            triples = self._ask_for_triples(entities, text, self.unclustered_retry_instruction, format_retry=False)
            if triples is None:
                return []
        if not isinstance(triples, (list, tuple, set)):
            return []
        return [[str(item) for item in triple] for triple in triples
                if isinstance(triple, (list, tuple)) and len(triple) == 3]

    def _ask_for_triples(self, clusters: Any, text: str, retry_instruction: str = "", format_retry: bool = True) -> Any:
        """
        Send the relation prompt once and read the answer as a Python value. Used by ``relate_entities``; needs
        ``load``.

        The instructions are sent as an assistant message, followed by the request as a user message. If the answer
        cannot be read and ``format_retry`` is on, the request is sent once more with ``format_retry_instruction``.

        Args:
            clusters: The groups (or, for the try without groups, the terms) put into ``{clusters}``.
            text: The text put into ``{text}``.
            retry_instruction: Text put into ``{retry_instruction}``.
            format_retry: Try once more when the answer cannot be read.

        Returns:
            The answer as a Python value, normally a list of triples, or ``None`` if it could not be read.
        """
        system_prompt = self.relation_system_prompt_template.format(
            relations="[" + ",\n    ".join(f'"{relation}"' for relation in self.relations) + "]")
        user_prompt = self.relation_user_prompt_template.format(
            retry_instruction=retry_instruction, clusters=clusters, text=text)
        answer = self._chat([{"role": "assistant", "content": system_prompt}, {"role": "user", "content": user_prompt}])
        try:
            return ast.literal_eval(answer)
        except Exception:
            if format_retry:
                return self._ask_for_triples(clusters, text, self.format_retry_instruction, format_retry=False)
            return None


class ELLMoPipelineLearner(PrimitiveOntologyLearner):
    """
    Ontology construction and expansion with an LLM pipeline and trained relation classifiers.

    For each document:

    1. ``extract_terms_and_types``: DSPy asks the LLM for the document's terms (instances, like ``Cheddar``) and types
       (classes, like ``cheese``).
    2. ``find_instance_of``: the LLM links terms to their types: ``[Cheddar, instance-of, cheese]``.
    3. ``find_is_a``: the LLM links types to broader types: ``[cheese, is-a, dairy product]``.
    4. ``find_non_taxonomic``: trained relation classifiers add the other relations between the entities, such as
       ``seeAlso``.

    ``fit`` trains the classifiers of step 4 on the training triples. For each relation, the LLM writes down which
    signals point to it (shared words, similar embeddings, other names of the entities), and a logistic regression
    learns how much each signal counts. Steps 1 to 3 need no training. To extend an ontology
    (``task="ontology_expansion"``), the steps also see the record's known terms, types and triples, and known triples
    are not predicted again.

    The LLM and the embedding model are called through an OpenAI-compatible API: OpenAI's, or your own server such as
    vLLM (``base_url``).

    How to use it:

    1. Create the learner and call ``load()``.
    2. Call ``fit`` with the training records: it trains the classifiers of step 4.
    3. Call ``predict`` with the test records.

    Records are dicts, as ``SyntheticDataPreprocessor`` makes them:

    * construction: ``"id"`` and ``"context"`` (the document); training records also have
      ``"primitive-ontology-triples"`` (``construction_target``);
    * expansion: ``"id"``, ``"context"``, ``"terms"``, ``"types"`` and ``"initial-primitive-ontology-triples"``
      (``initial_key``, the known triples); training records also have ``"extended-primitive-ontology-triples"``
      (``expansion_target``).

    ``predict`` returns one ``{"id": ..., <field>: [...]}`` dict per record, where ``<field>`` is
    ``construction_target`` or ``expansion_target``.

    Example::

        learner = ELLMoPipelineLearner(model_id="gpt-4o-mini", api_key=api_key,
                                       embedding_model_id="text-embedding-3-small", enable_thinking=None)
        learner.load()
        learner.fit(train_data, task="ontology_construction", ontologizer=False)
        predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` connects to the LLM's API, for the API client and for DSPy. Steps 1 to 3 and ``predict`` need it, and
      so does ``fit``, which uses the API key that ``load`` found.
    * ``fit(train_data, task=..., ontologizer=False)`` trains the classifiers of step 4
      (``train_relation_classifiers``), unless ``predict_non_taxonomic`` is off. It calls the LLM and the embedding
      model many times and writes its files to ``work_dir``. Step 4 needs it; without it, step 4 adds nothing.
    * ``build_messages`` and ``get_config`` need neither.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you. Each step is also a public method, so you
    can run the steps one by one and look at what each returns.
    """

    def __init__(
        self,
        model_id: str = "google/gemma-4-31B-it",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
        request_timeout: float = 120.0,
        max_request_attempts: int = 3,
        retry_wait_seconds: float = 5.0,
        predict_instance_of: bool = True,
        predict_is_a: bool = True,
        predict_non_taxonomic: bool = True,
        term_type_chain_of_thought: bool = True,
        term_type_program_path: Optional[str] = None,
        extract_terms_types: bool = True,
        merge_seed_terms_types: bool = True,
        instance_of_uses_text: bool = True,
        is_a_uses_text: bool = True,
        instance_of_includes_both: bool = True,
        is_a_includes_both: bool = False,
        instance_of_known_examples: int = 8,
        is_a_known_examples: int = 8,
        keep_known_instance_of: bool = False,
        keep_known_is_a: bool = False,
        non_taxonomic_relations: Optional[Sequence[str]] = None,
        embedding_model_id: str = "sentence-transformers/all-MiniLM-L6-v2",
        enable_thinking: Optional[bool] = True,
        relation_annotation_mode: str = "deterministic",
        relation_pruning_mode: str = "strict",
        relation_workers: int = 1,
        relation_batch_size: int = 2000,
        max_pairs_per_relation: Optional[int] = 100000,
        relate_entity_to_itself: bool = False,
        include_seed_entities: bool = True,
        drop_seed_triples: bool = True,
        work_dir: Optional[str] = None,
        verbose: bool = False,
        include_seed_triples_in_output: bool = False,
        classifier_request_timeout: float = 12000.0,
        classifier_random_seed: int = 42,
        classifier_train_fraction: float = 0.7,
        classifier_validation_fraction: float = 0.15,
        classifier_max_split_attempts: int = 100,
        schema_positive_examples: int = 20,
        schema_negative_examples: int = 20,
        schema_prompt_max_train_examples: int = 40,
        schema_prompt_max_annotation_examples: int = 25,
        max_schema_generation_retries: int = 3,
        revise_schemas: bool = True,
        max_schema_revision_retries: int = 3,
        revision_max_error_examples: int = 12,
        revision_max_correct_examples: int = 8,
        llm_term_enrichment: bool = True,
        term_guess_batch_size: int = 20,
        term_guess_parallel_requests: int = 8,
        embedding_batch_size: int = 128,
        grounding_max_candidates_per_guess: int = 50,
        grounding_top_lexical_candidates: int = 20,
        grounding_top_embedding_candidates: int = 20,
        grounding_accept_exact_matches: bool = True,
        grounding_min_score: float = 0.62,
        grounding_min_margin: float = 0.08,
        grounding_exact_weight: float = 1.0,
        grounding_character_weight: float = 0.25,
        grounding_token_weight: float = 0.2,
        grounding_embedding_weight: float = 0.55,
        negatives_per_positive: int = 1,
        max_negative_sampling_attempts: int = 50,
        logistic_regression_c: float = 1.0,
        logistic_regression_max_iterations: int = 2000,
        probability_threshold_grid: Optional[Sequence[float]] = None,
        min_probability_threshold: float = 0.25,
        prompt_templates: Optional[Dict[str, str]] = None,
        construction_target: str = "primitive-ontology-triples",
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Name of the chat model used by every step.
            api_key: Key for the model's API. ``None`` reads the ``OPENAI_API_KEY`` environment variable. A vLLM server
                (``base_url``) needs no key.
            base_url: Address of an OpenAI-compatible server, such as vLLM. ``None`` uses OpenAI.
            temperature: Randomness of the answers in steps 1 to 3; 0 gives the same answer every time.
            max_tokens: Longest answer in steps 1 to 3. ``None`` keeps the server's default.
            request_timeout: Seconds to wait for one answer in steps 1 to 3.
            max_request_attempts: How often a failed request in steps 2 and 3 is tried before the error is raised.
            retry_wait_seconds: Seconds to wait before a failed request is tried again.
            predict_instance_of: Run step 2.
            predict_is_a: Run step 3.
            predict_non_taxonomic: Run step 4 (and train it in ``fit``). It is skipped when the training triples have no
                relation other than ``is-a`` and ``instance-of``.
            term_type_chain_of_thought: In step 1, let the LLM reason before it lists the terms and types.
            term_type_program_path: A saved DSPy program to use in step 1 instead of the default.
            extract_terms_types: Extension only: ask the LLM for terms and types in step 1. ``False`` uses only the
                record's own terms and types.
            merge_seed_terms_types: Extension only: keep the record's own terms and types next to the LLM's.
            instance_of_uses_text: Show the document in the step 2 prompt. ``False`` sends only the lists of terms and
                types.
            is_a_uses_text: Show the document in the step 3 prompt. ``False`` sends only the list of types.
            instance_of_includes_both: In step 2, labels that are both a term and a type can be on either side.
            is_a_includes_both: In step 3, labels that are both a term and a type are linked too.
            instance_of_known_examples: Extension only: how many known instance-of triples the step 2 prompt shows.
            is_a_known_examples: Extension only: how many known is-a triples the step 3 prompt shows.
            keep_known_instance_of: Extension only: also return instance-of triples that are already known.
            keep_known_is_a: Extension only: also return is-a triples that are already known.
            non_taxonomic_relations: Relations that step 4 learns and predicts. ``None`` takes every relation of the
                training triples except ``is-a`` and ``instance-of``.
            embedding_model_id: Embedding model at the same server, used by step 4. On OpenAI use, for example,
                ``text-embedding-3-small``.
            enable_thinking: Let the model reason while step 4 trains (an option of vLLM). Use ``None`` with OpenAI,
                which does not accept vLLM options.
            relation_annotation_mode: How step 4 describes entities it did not see in training: ``"deterministic"``
                (fixed rules, no LLM calls) or ``"llm"`` (asks the LLM).
            relation_pruning_mode: How step 4 picks the entity pairs it checks: ``"strict"`` misses none,
                ``"heuristic"`` is faster but may miss some.
            relation_workers: Number of processes that check entity pairs in step 4.
            relation_batch_size: Entity pairs given to a process at a time.
            max_pairs_per_relation: Most entity pairs checked per relation. ``None`` means no limit.
            relate_entity_to_itself: Also check each entity paired with itself.
            include_seed_entities: Extension only: also check the entities of the record's known triples.
            drop_seed_triples: Extension only: do not return step 4 triples that are already known.
            work_dir: Folder for step 4's training files, caches and models. ``None`` uses a temporary folder.
            verbose: Print step 4's progress messages.
            include_seed_triples_in_output: Extension only: return the record's known triples together with the new
                ones.
            classifier_request_timeout: Seconds to wait for one answer while step 4 trains.
            classifier_random_seed: Random seed of step 4's training, so that runs can be repeated.
            classifier_train_fraction: Share of each relation's training triples that its classifier learns from.
            classifier_validation_fraction: Share used to choose the decision threshold and to judge the revision (see
                ``revise_schemas``). The rest is kept for a final test.
            classifier_max_split_attempts: Tries to split the triples so that every part has every relation.
            schema_positive_examples: Triples of a relation shown to the LLM when it writes the relation's signals.
            schema_negative_examples: Triples of other relations shown to the LLM as counter-examples.
            schema_prompt_max_train_examples: Most training triples listed in that prompt.
            schema_prompt_max_annotation_examples: Most entity descriptions listed in that prompt.
            max_schema_generation_retries: Tries to get usable signals from the LLM for a relation.
            revise_schemas: Let the LLM revise each relation's signals once, after seeing its mistakes. The revision is
                kept only if it scores better.
            max_schema_revision_retries: Tries to get a usable revision.
            revision_max_error_examples: Mistakes per relation shown to the LLM for the revision.
            revision_max_correct_examples: Correct finds per relation shown to the LLM for the revision.
            llm_term_enrichment: Let the LLM suggest other names for each entity (aliases, formal names); these help to
                find relations.
            term_guess_batch_size: Entities per request for those suggestions.
            term_guess_parallel_requests: Suggestion requests sent at the same time.
            embedding_batch_size: Texts per embedding request.
            grounding_max_candidates_per_guess: Known entities compared with each suggested name.
            grounding_top_lexical_candidates: How many of them are picked by similar spelling.
            grounding_top_embedding_candidates: How many of them are picked by similar embedding.
            grounding_accept_exact_matches: Accept a suggested name that is exactly a known entity.
            grounding_min_score: Lowest match score for a suggested name to be linked to a known entity.
            grounding_min_margin: How far the best match must be ahead of the second best.
            grounding_exact_weight: Weight of an exact match in the match score.
            grounding_character_weight: Weight of similar characters in the match score.
            grounding_token_weight: Weight of shared words in the match score.
            grounding_embedding_weight: Weight of embedding similarity in the match score.
            negatives_per_positive: Wrong entity pairs sampled per correct pair, so that a classifier also learns what
                is not its relation.
            max_negative_sampling_attempts: Tries to find one such wrong pair.
            logistic_regression_c: Regularisation of the classifiers; smaller values give simpler classifiers.
            logistic_regression_max_iterations: Iteration limit when a classifier is trained.
            probability_threshold_grid: Decision thresholds tried on the validation triples. ``None`` tries 0.05 to 0.95
                in steps of 0.05.
            min_probability_threshold: Lowest decision threshold a relation can get.
            prompt_templates: Prompts to replace, by name; ``learner.prompt_templates`` shows all 14. The step 2 and 3
                prompts can use ``{text}``, ``{terms}``, ``{types}`` and ``{known_links}``; the ``term_type_...``
                instructions of step 1 are plain text, not templates.
            construction_target: Record field holding the triples of a document (construction).
            expansion_target: Record field holding the triples to add (expansion).
            initial_key: Record field holding the known triples (expansion).

        Raises:
            ValueError: If ``relation_annotation_mode`` or ``relation_pruning_mode`` is unknown, if ``prompt_templates``
                has an unknown name, or if a prompt has an unknown placeholder or a brace that is not part of a
                placeholder.
        """
        super().__init__()
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.request_timeout = request_timeout
        self.max_request_attempts = max_request_attempts
        self.retry_wait_seconds = retry_wait_seconds
        self.predict_instance_of = predict_instance_of
        self.predict_is_a = predict_is_a
        self.predict_non_taxonomic = predict_non_taxonomic
        self.term_type_chain_of_thought = term_type_chain_of_thought
        self.term_type_program_path = term_type_program_path
        self.extract_terms_types = extract_terms_types
        self.merge_seed_terms_types = merge_seed_terms_types
        self.instance_of_uses_text = instance_of_uses_text
        self.is_a_uses_text = is_a_uses_text
        self.instance_of_includes_both = instance_of_includes_both
        self.is_a_includes_both = is_a_includes_both
        self.instance_of_known_examples = instance_of_known_examples
        self.is_a_known_examples = is_a_known_examples
        self.keep_known_instance_of = keep_known_instance_of
        self.keep_known_is_a = keep_known_is_a
        self.non_taxonomic_relations = list(non_taxonomic_relations) if non_taxonomic_relations is not None else None
        self.embedding_model_id = embedding_model_id
        self.enable_thinking = enable_thinking
        if relation_annotation_mode not in ("deterministic", "llm"):
            raise ValueError("relation_annotation_mode must be 'deterministic' or 'llm'.")
        if relation_pruning_mode not in ("strict", "heuristic"):
            raise ValueError("relation_pruning_mode must be 'strict' or 'heuristic'.")
        self.relation_annotation_mode = relation_annotation_mode
        self.relation_pruning_mode = relation_pruning_mode
        self.relation_workers = relation_workers
        self.relation_batch_size = relation_batch_size
        self.max_pairs_per_relation = max_pairs_per_relation
        self.relate_entity_to_itself = relate_entity_to_itself
        self.include_seed_entities = include_seed_entities
        self.drop_seed_triples = drop_seed_triples
        self.work_dir = work_dir
        self.verbose = verbose
        self.include_seed_triples_in_output = include_seed_triples_in_output
        self.classifier_request_timeout = classifier_request_timeout
        self.classifier_random_seed = classifier_random_seed
        self.classifier_train_fraction = classifier_train_fraction
        self.classifier_validation_fraction = classifier_validation_fraction
        self.classifier_max_split_attempts = classifier_max_split_attempts
        self.schema_positive_examples = schema_positive_examples
        self.schema_negative_examples = schema_negative_examples
        self.schema_prompt_max_train_examples = schema_prompt_max_train_examples
        self.schema_prompt_max_annotation_examples = schema_prompt_max_annotation_examples
        self.max_schema_generation_retries = max_schema_generation_retries
        self.revise_schemas = revise_schemas
        self.max_schema_revision_retries = max_schema_revision_retries
        self.revision_max_error_examples = revision_max_error_examples
        self.revision_max_correct_examples = revision_max_correct_examples
        self.llm_term_enrichment = llm_term_enrichment
        self.term_guess_batch_size = term_guess_batch_size
        self.term_guess_parallel_requests = term_guess_parallel_requests
        self.embedding_batch_size = embedding_batch_size
        self.grounding_max_candidates_per_guess = grounding_max_candidates_per_guess
        self.grounding_top_lexical_candidates = grounding_top_lexical_candidates
        self.grounding_top_embedding_candidates = grounding_top_embedding_candidates
        self.grounding_accept_exact_matches = grounding_accept_exact_matches
        self.grounding_min_score = grounding_min_score
        self.grounding_min_margin = grounding_min_margin
        self.grounding_exact_weight = grounding_exact_weight
        self.grounding_character_weight = grounding_character_weight
        self.grounding_token_weight = grounding_token_weight
        self.grounding_embedding_weight = grounding_embedding_weight
        self.negatives_per_positive = negatives_per_positive
        self.max_negative_sampling_attempts = max_negative_sampling_attempts
        self.logistic_regression_c = logistic_regression_c
        self.logistic_regression_max_iterations = logistic_regression_max_iterations
        if probability_threshold_grid is None:
            probability_threshold_grid = [round(0.05 * i, 2) for i in range(1, 20)]
        self.probability_threshold_grid = list(probability_threshold_grid)
        self.min_probability_threshold = min_probability_threshold
        self.construction_target = construction_target
        self.expansion_target = expansion_target
        self.initial_key = initial_key
        defaults = self._default_prompt_templates()
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown:
            raise ValueError(f"Unknown prompt templates {unknown}; the prompts are {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            if not name.startswith("term_type"):
                self._check_template(name, text, ["text", "terms", "types", "known_links"])
            self.prompt_templates[name] = text
        self.client = None
        self.term_type_lm = None
        self._relation_settings: Dict[str, Any] = {}
        self._relation_api_client = None
        self.trained_relations: List[str] = []
        self._model_dir: Optional[str] = None

    def _check_template(self, name: str, template: str, allowed: Sequence[str]) -> str:
        """Return the template if it uses only the allowed placeholders."""
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(f"{name} is not a valid template ({exc}). Write literal braces as {{{{ and }}}}.") from None
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"{name} has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + ". Write literal braces as {{ and }}."
            )
        return template

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings, without the API key. Works at any time.

        Returns:
            A dict with each ``__init__`` argument except ``api_key``, and its current value.

        Example::

            config = learner.get_config()
            same_learner = ELLMoPipelineLearner(**config, api_key=api_key)  # a learner with the same settings
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Connect to the LLM's API: create the API client and the DSPy model of step 1. No request is sent yet.

        Call it once before ``fit`` and ``predict``, and before steps 1 to 3. ``LearnerPipeline`` calls it for you. DSPy
        calls the model through LiteLLM, where a ``model_id`` without a provider prefix (such as ``openai/`` or
        ``hosted_vllm/``) is sent to an OpenAI-compatible API.

        Args:
            model_id: A chat model to use instead of ``model_id``. ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            EnvironmentError: If there is no API key: no ``api_key``, no ``OPENAI_API_KEY`` environment variable and no
                ``base_url`` (a server at ``base_url``, such as vLLM, needs no key, so any value is sent).

        Example::

            learner = ELLMoPipelineLearner(model_id="gpt-4o-mini", api_key=api_key,
                                           embedding_model_id="text-embedding-3-small", enable_thinking=None)
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        api_key = self.api_key or os.getenv("OPENAI_API_KEY") or ("anything" if self.base_url else None)
        if not api_key:
            raise EnvironmentError(f"No API key for '{self.model_id}': pass api_key=... or base_url=....")
        self.client = OpenAI(api_key=api_key, base_url=self.base_url, timeout=self.request_timeout)
        providers = ("openai/", "hosted_vllm/", "anthropic/", "azure/", "gemini/", "vertex_ai/", "ollama/",
                     "bedrock/", "cohere/", "mistral/", "huggingface/")
        dspy_model = self.model_id if self.model_id.startswith(providers) else f"openai/{self.model_id}"
        options = {"api_base": self.base_url, "api_key": api_key, "temperature": self.temperature}
        if self.max_tokens is not None:
            options["max_tokens"] = self.max_tokens
        self.term_type_lm = dspy.LM(model=dspy_model, **options)

    def _api_key(self) -> str:
        """Return the key the API client uses."""
        return self.client.api_key if self.client is not None else (self.api_key or "anything")

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """Train the relation classifiers on the labeled records, or predict the triples of each test record."""
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples, expansion=False)
        self._fit(samples, expansion=False)
        return None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """Train the relation classifiers on the labeled records, or predict the new triples of each test record."""
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples, expansion=True)
        self._fit(samples, expansion=True)
        return None

    def _work_path(self, *parts: str) -> str:
        """Return a path in the working directory (a temporary one unless ``work_dir`` is set)."""
        if self.work_dir is None:
            self.work_dir = tempfile.mkdtemp(prefix="ellmo_")
        path = os.path.join(self.work_dir, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def _relation_config(self, name: str) -> Dict[str, Any]:
        """Return the classifier settings, with the learner's model, endpoint and paths."""
        config = {setting_name: getattr(self, argument) for argument, setting_name in (
            ("classifier_request_timeout", "timeout"),
            ("classifier_random_seed", "random_seed"),
            ("classifier_train_fraction", "train_frac"),
            ("classifier_validation_fraction", "valid_frac"),
            ("classifier_max_split_attempts", "max_split_attempts"),
            ("schema_positive_examples", "representative_examples_per_relation"),
            ("schema_negative_examples", "contrastive_negative_examples_per_relation"),
            ("schema_prompt_max_train_examples", "max_train_examples_for_schema_prompt"),
            ("schema_prompt_max_annotation_examples", "max_annotation_examples_for_schema_prompt"),
            ("max_schema_generation_retries", "max_schema_generation_retries"),
            ("revise_schemas", "enable_schema_revision_loop"),
            ("max_schema_revision_retries", "max_revision_retries"),
            ("revision_max_error_examples", "max_error_examples_per_relation_for_revision"),
            ("revision_max_correct_examples", "max_correct_examples_per_relation_for_revision"),
            ("llm_term_enrichment", "enable_llm_term_enrichment"),
            ("term_guess_batch_size", "llm_guess_batch_size"),
            ("term_guess_parallel_requests", "llm_guess_parallel_calls"),
            ("embedding_batch_size", "embedding_batch_size"),
            ("grounding_max_candidates_per_guess", "grounding_max_vocab_candidates_per_guess"),
            ("grounding_top_lexical_candidates", "grounding_top_lexical_candidates"),
            ("grounding_top_embedding_candidates", "grounding_top_embedding_candidates"),
            ("grounding_accept_exact_matches", "grounding_exact_accept"),
            ("grounding_min_score", "grounding_min_score"),
            ("grounding_min_margin", "grounding_min_margin"),
            ("grounding_exact_weight", "grounding_weight_exact"),
            ("grounding_character_weight", "grounding_weight_char"),
            ("grounding_token_weight", "grounding_weight_token"),
            ("grounding_embedding_weight", "grounding_weight_embed"),
            ("negatives_per_positive", "negatives_per_positive_eval"),
            ("max_negative_sampling_attempts", "max_neg_sampling_attempts"),
            ("logistic_regression_c", "logreg_C"),
            ("logistic_regression_max_iterations", "logreg_max_iter"),
            ("probability_threshold_grid", "threshold_grid"),
            ("min_probability_threshold", "min_probability_threshold"),
        )}
        config.update({
            "base_url": self.base_url, "api_key": self._api_key(), "chat_model": self.model_id,
            "embedding_model": self.embedding_model_id, "enable_thinking": self.enable_thinking,
            "types_file": self._work_path(name, "types.txt"), "relations_file": self._work_path(name, "relations.txt"),
            "pairs_file": self._work_path(name, "pairs.json"), "cache_dir": self._work_path(name, "cache", ""),
            "output_dir": self._work_path(name, "model", ""),
        })
        return config

    def _fit(self, data: List[Dict[str, Any]], expansion: bool) -> None:
        """Train step 4 (the other steps need no training)."""
        if self.predict_non_taxonomic:
            self.train_relation_classifiers(data, expansion)

    def train_relation_classifiers(self, records: List[Dict[str, Any]], expansion: bool = False) -> None:
        """
        Train the relation classifiers of step 4 on the triples of training records. ``fit`` calls it.

        Call ``load`` first: training calls the chat and embedding models many times, with the API key that ``load``
        found. Each relation other than ``is-a`` and ``instance-of`` (or each of ``non_taxonomic_relations``) gets its
        own classifier; ``learner.trained_relations`` lists them afterwards. Files, caches and models are written to
        ``work_dir``. If the records have no such triples, nothing is trained, and step 4 adds nothing.

        Args:
            records: Training records.
            expansion: Read the triples from ``initial_key`` and ``expansion_target`` instead of
                ``construction_target``.

        Example::

            learner.load()
            learner.train_relation_classifiers(train_data)
            print(learner.trained_relations)  # for example ['seeAlso', 'part_of']
        """
        fields = [self.initial_key, self.expansion_target] if expansion else [self.construction_target]
        pairs, entities = [], []
        for record in records:
            for field in fields:
                for item in record.get(field, []) or []:
                    triple = self._parse_triple(item)
                    if triple is None:
                        continue
                    head, relation, tail = triple
                    entities.extend([head, tail])
                    if relation in ("is-a", "instance-of"):
                        continue
                    if self.non_taxonomic_relations is not None and relation not in self.non_taxonomic_relations:
                        continue
                    pairs.append({"ID": f"{record.get('id')}:{len(pairs)}", "head": head, "tail": tail,
                                  "relation": relation})
        relations = self._dedupe_exact(p["relation"] for p in pairs)
        if not pairs:
            self.trained_relations = []
            return
        config = self._relation_config("relations")
        with open(config["types_file"], "w", encoding="utf-8") as f:
            f.write("\n".join(self._dedupe_exact(entities)))
        with open(config["relations_file"], "w", encoding="utf-8") as f:
            f.write("\n".join(relations))
        with open(config["pairs_file"], "w", encoding="utf-8") as f:
            json.dump(pairs, f, indent=2, ensure_ascii=False)
        self._relation_settings = config
        self._build_feature_tables()
        with self._quiet():
            self._train_relation_model()
        self.trained_relations, self._model_dir = relations, config["output_dir"]

    def _quiet(self) -> Any:
        """Silence the classifiers' progress messages unless ``verbose``."""
        return contextlib.nullcontext() if self.verbose else contextlib.redirect_stdout(io.StringIO())

    def _predict(self, data: List[Dict[str, Any]], expansion: bool) -> List[Dict[str, Any]]:
        """Run the steps on every record and combine their triples."""
        if self.client is None or self.term_type_lm is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        records = [self.extract_terms_and_types(sample, expansion) for sample in tqdm(data, desc="ELLMo terms/types")]
        instance_of = [self.find_instance_of(record, expansion) if self.predict_instance_of else []
                       for record in tqdm(records, desc="ELLMo instance-of")]
        is_a = [self.find_is_a(record, expansion) if self.predict_is_a else []
                for record in tqdm(records, desc="ELLMo is-a")]
        non_taxonomic = self.find_non_taxonomic(records, expansion)
        target = self.expansion_target if expansion else self.construction_target
        predictions = []
        for sample, record, pairs_i, pairs_a, extra in zip(data, records, instance_of, is_a, non_taxonomic):
            triples = [[a, "instance-of", b] for a, b in pairs_i] + [[a, "is-a", b] for a, b in pairs_a] + extra
            if expansion and self.include_seed_triples_in_output:
                triples = [list(t) for t in self._initial_triples(record)] + triples
            predictions.append({"id": sample.get("id"), target: self._dedupe_triples(triples)})
        return predictions

    def _dedupe_exact(self, items: Any) -> List[str]:
        """Remove repeats (exact strings), keeping the order."""
        seen, out = set(), []
        for item in items:
            text = str(item)
            if text and text not in seen:
                seen.add(text)
                out.append(text)
        return out

    def _dedupe_pairs(self, pairs: Any) -> List[Tuple[str, str]]:
        """Remove repeated and empty pairs, keeping the order."""
        seen, out = set(), []
        for a, b in pairs:
            pair = (str(a), str(b))
            if pair[0] and pair[1] and pair not in seen:
                seen.add(pair)
                out.append(pair)
        return out

    def _dedupe_triples(self, triples: List[List[str]]) -> List[List[str]]:
        """Remove repeated triples, keeping the order."""
        seen, out = set(), []
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                out.append(list(triple))
        return out

    def _as_list(self, value: Any) -> List[str]:
        """Return a value as a list of strings, without cleaning."""
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(x) for x in value if x is not None]
        return [str(value)]

    def _canonical_predicate(self, predicate: Any) -> str:
        """Map spellings of instance-of and is-a to one name."""
        aliases = {"instance-of": "instance-of", "instance of": "instance-of", "instance_of": "instance-of",
                   "instanceof": "instance-of", "instance": "instance-of", "is-a": "is-a", "isa": "is-a",
                   "is a": "is-a"}
        text = str(predicate)
        return aliases.get(text.strip().lower(), text)

    def _parse_triple(self, item: Any) -> Optional[Tuple[str, str, str]]:
        """Read a triple given as a list or a dict."""
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            subject, predicate, object_ = item[0], item[1], item[2]
        elif isinstance(item, dict):
            subject = item.get("subject") or item.get("head") or item.get("a") or item.get("instance")
            predicate = item.get("predicate") or item.get("relation")
            object_ = item.get("object") or item.get("tail") or item.get("b") or item.get("type")
        else:
            return None
        if subject is None or predicate is None or object_ is None:
            return None
        return str(subject), self._canonical_predicate(predicate), str(object_)

    def _initial_triples(self, record: Dict[str, Any]) -> List[Tuple[str, str, str]]:
        """Return a record's seed triples, without repeats."""
        triples = [t for t in map(self._parse_triple, record.get(self.initial_key, []) or []) if t is not None]
        seen, out = set(), []
        for triple in triples:
            if all(triple) and triple not in seen:
                seen.add(triple)
                out.append(triple)
        return out

    def _initial_pairs(self, record: Dict[str, Any], predicate: str) -> List[Tuple[str, str]]:
        """Return the seed pairs of a relation (no self-pairs)."""
        pairs = [(s, o) for s, p, o in (t for t in map(self._parse_triple, record.get(self.initial_key, []) or [])
                                        if t is not None) if p == predicate and s != o]
        return self._dedupe_pairs(pairs)

    def _term_type_program(self, expansion: bool) -> Any:
        """Build the DSPy program of the term/type step."""
        both = "labels that function as both terms and types"
        if expansion:
            fields = {
                "context": (str, dspy.InputField(desc="scientific text with title and content body")),
                "seed_terms": (list[str], dspy.InputField(
                    desc="partial/incomplete list of known terms from the input record")),
                "seed_types": (list[str], dspy.InputField(
                    desc="partial/incomplete list of known types/classes from the input record")),
                "initial_ontology_examples": (str, dspy.InputField(desc=(
                    "Known initial ontology triples for guidance. Use these to understand what counts as terms and "
                    "types. Do not output triples; output only terms, types, and both."))),
                "terms": (list[str], dspy.OutputField(desc=(
                    "complete list of terms/instances/individuals supported by the context; include seed terms when "
                    "appropriate and add missing terms"))),
                "types": (list[str], dspy.OutputField(desc=(
                    "complete list of types/classes/categories supported by the context; include seed types when "
                    "appropriate and add missing types"))),
                "both": (list[str], dspy.OutputField(desc=both)),
            }
            instructions = self.prompt_templates["term_type_expansion_instructions"]
        else:
            fields = {
                "context": (str, dspy.InputField(desc="scientific text with title and content body")),
                "terms": (list[str], dspy.OutputField(
                    desc="concrete instances/individuals, usually instance-of subjects")),
                "types": (list[str], dspy.OutputField(desc="abstract classes/categories/classes, usually is-a nodes")),
                "both": (list[str], dspy.OutputField(desc=both)),
            }
            instructions = self.prompt_templates["term_type_instructions"]
        signature = dspy.Signature(fields, instructions)
        program = dspy.ChainOfThought(signature) if self.term_type_chain_of_thought else dspy.Predict(signature)
        if self.term_type_program_path:
            program.load(self.term_type_program_path)
        return program

    def _dspy_lm(self) -> Any:
        """Use the learner's model for DSPy calls."""
        if self.term_type_lm is None:
            raise RuntimeError("Call load() first: it connects DSPy to the LLM.")
        return dspy.context(lm=self.term_type_lm)

    def _labels(self, value: Any, strip: bool) -> List[str]:
        """Read a DSPy output as a list of labels (construction strips them, expansion keeps them as given)."""
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(x).strip() for x in value if str(x).strip()] if strip else [str(x) for x in value if x is not None]
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return ([str(x).strip() for x in parsed if str(x).strip()] if strip
                                else [str(x) for x in parsed if x is not None])
                except json.JSONDecodeError:
                    pass
            if "\n" in text:
                return [x.strip("-• \t") for x in text.splitlines() if x.strip("-• \t")]
            if "," in text:
                return [x.strip() for x in text.split(",") if x.strip()]
            return [text] if text else []
        return ([str(value).strip()] if str(value).strip() else []) if strip else [str(value)]

    def _dedupe_ignoring_case(self, items: List[str]) -> List[str]:
        """Remove repeats ignoring case and outer spaces, keeping the first spelling."""
        seen, out = set(), []
        for item in items or []:
            text = str(item).strip()
            if text and text.lower() not in seen:
                seen.add(text.lower())
                out.append(text)
        return out

    def extract_terms_and_types(self, sample: Dict[str, Any], expansion: bool = False) -> Dict[str, Any]:
        """
        Step 1: find the terms and types of a record with DSPy.

        Call ``load`` first: it connects DSPy to the LLM. ``fit`` is not needed.

        Args:
            sample: A record with a ``"context"`` (and, for expansion, its ``"terms"``, ``"types"`` and known triples).
            expansion: Also show the LLM the record's own terms, types and known triples, and keep the record's own
                labels (``merge_seed_terms_types``). With ``extract_terms_types=False``, only the record's own labels
                are used.

        Returns:
            A copy of the record with four new fields: ``"found-terms"`` (instances), ``"found-types"`` (classes),
            ``"found-both"`` (labels that are both) and ``"found-entities"`` (all of them, without repeats). Steps 2 to
            4 take this record.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner.load()
            record = learner.extract_terms_and_types(test_data[0])
            print(record["found-terms"], record["found-types"])
        """
        record = dict(sample)
        if not expansion:
            with self._dspy_lm():
                prediction = self._term_type_program(False)(context=sample.get("context", ""))
            terms = self._dedupe_ignoring_case(self._labels(prediction.terms, strip=True))
            types = self._dedupe_ignoring_case(self._labels(prediction.types, strip=True))
            both = self._dedupe_ignoring_case(self._labels(prediction.both, strip=True))
            both_keys = {str(x).lower().strip() for x in both if str(x).lower().strip()}
            terms = [x for x in terms if str(x).lower().strip() not in both_keys]
            types = [x for x in types if str(x).lower().strip() not in both_keys]
            record.update({"found-terms": terms, "found-types": types, "found-both": both,
                           "found-entities": self._dedupe_ignoring_case(terms + types + both)})
            return record
        seed_terms = self._dedupe_exact(self._as_list(sample.get("terms", [])))
        seed_types = self._dedupe_exact(self._as_list(sample.get("types", [])))
        seed_both = self._dedupe_exact(self._as_list(sample.get("both", [])))
        predicted_terms, predicted_types, predicted_both = [], [], []
        if self.extract_terms_types:
            with self._dspy_lm():
                prediction = self._term_type_program(True)(
                    context=sample.get("context", ""), seed_terms=seed_terms, seed_types=seed_types,
                    initial_ontology_examples=self._seed_examples_text(sample))
            predicted_terms = self._dedupe_exact(self._labels(prediction.terms, strip=False))
            predicted_types = self._dedupe_exact(self._labels(prediction.types, strip=False))
            predicted_both = self._dedupe_exact(self._labels(prediction.both, strip=False))
        if self.merge_seed_terms_types:
            terms = self._dedupe_exact(seed_terms + predicted_terms)
            types = self._dedupe_exact(seed_types + predicted_types)
            both = self._dedupe_exact(seed_both + predicted_both)
        else:
            terms, types, both = predicted_terms, predicted_types, predicted_both
        both_set = set(both)
        terms = [x for x in terms if x not in both_set]
        types = [x for x in types if x not in both_set]
        record.update({"terms": seed_terms, "types": seed_types, "both": seed_both, "found-terms": terms,
                       "found-types": types, "found-both": both,
                       "found-entities": self._dedupe_exact(terms + types + both)})
        return record

    def _seed_examples_text(self, record: Dict[str, Any]) -> str:
        """Describe a record's known instance-of and is-a links for the expansion term/type step."""
        def lines(pairs: List[Tuple[str, str]], predicate: str, left: str, right: str) -> str:
            if not pairs:
                return "No known examples provided."
            return "\n".join(f'- {left}: "{a}" | predicate: "{predicate}" | {right}: "{b}"' for a, b in pairs)
        return "\n".join(["Known initial instance-of links:",
                          lines(self._initial_pairs(record, "instance-of"), "instance-of", "term", "type"),
                          "\nKnown initial is-a links:",
                          lines(self._initial_pairs(record, "is-a"), "is-a", "subtype", "supertype")])

    def _bullets(self, items: List[str]) -> str:
        """Format a candidate list for a prompt."""
        return "\n".join(f"- {x}" for x in items) if items else "(empty)"

    def _known_links(self, pairs: List[Tuple[str, str]], limit: int, predicate: str) -> str:
        """Format known links for an expansion prompt."""
        if not pairs or limit <= 0:
            return "No known examples provided."
        left, right = ("instance", "type") if predicate == "instance-of" else ("subtype", "supertype")
        return "\n".join(f'- {left}: "{a}" | predicate: "{predicate}" | {right}: "{b}"' for a, b in pairs[:limit])

    def _call_llm(self, messages: List[Dict[str, str]]) -> str:
        """Send chat messages to the model, retrying failed requests."""
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        options = {"temperature": self.temperature}
        if self.max_tokens is not None and self.max_tokens > 0:
            options["max_tokens"] = self.max_tokens
        for attempt in range(self.max_request_attempts):
            try:
                response = self.client.chat.completions.create(model=self.model_id, messages=messages, **options)
                return response.choices[0].message.content or ""
            except Exception:
                if attempt == self.max_request_attempts - 1:
                    raise
                time.sleep(self.retry_wait_seconds)
        return ""

    def build_messages(self, step: str, record: Dict[str, Any], expansion: bool = False,
                       terms: Optional[List[str]] = None, types: Optional[List[str]] = None,
                       known_pairs: Optional[List[Tuple[str, str]]] = None) -> List[Dict[str, str]]:
        """
        Return the chat messages that step 2 or step 3 sends for a record. Needs no ``load`` and no ``fit``: the model
        is not called.

        Args:
            step: ``"instance_of"`` (step 2) or ``"is_a"`` (step 3).
            record: A record; its ``"context"`` fills ``{text}`` when the step shows the text
                (``instance_of_uses_text``, ``is_a_uses_text``).
            expansion: Use the expansion prompts, which also list the known links.
            terms: Terms for ``{terms}``, one per line.
            types: Types for ``{types}``, one per line.
            known_pairs: Known ``(left, right)`` pairs for ``{known_links}`` (expansion); at most
                ``instance_of_known_examples`` or ``is_a_known_examples`` of them are shown.

        Returns:
            ``[{"role": "system", "content": ...}, {"role": "user", "content": ...}]``.

        Raises:
            KeyError: If ``step`` is not ``"instance_of"`` or ``"is_a"``.

        Example:
            >>> learner = ELLMoPipelineLearner()
            >>> record = {"context": "A cheddar is a cheese."}
            >>> messages = learner.build_messages("is_a", record, types=["cheddar", "cheese"])
            >>> messages[1]["content"][:65]
            'SOURCE_TEXT:\\n\\nA cheddar is a cheese.\\n\\nTYPES / candidate classes:\\n'
        """
        uses_text = self.instance_of_uses_text if step == "instance_of" else self.is_a_uses_text
        limit = self.instance_of_known_examples if step == "instance_of" else self.is_a_known_examples
        name = step + ("_expansion" if expansion else "")
        user = self.prompt_templates[f"{name}_{'with' if uses_text else 'without'}_text"].format(
            text=record.get("context", "") or "", terms=self._bullets(terms or []), types=self._bullets(types or []),
            known_links=self._known_links(known_pairs or [], limit, step.replace("_", "-")))
        return [{"role": "system", "content": self.prompt_templates[f"{name}_system"]},
                {"role": "user", "content": user}]

    def _parse_pairs(self, raw_text: str, left_keys: Sequence[str], right_keys: Sequence[str], line_pattern: str,
                     allowed_left: List[str], allowed_right: List[str], drop_self: bool) -> List[Tuple[str, str]]:
        """Read pairs from the model's JSON (or ``a -> b`` lines) and keep those among the candidates."""
        try:
            parsed = self._parse_json(raw_text)
        except Exception:
            parsed = None

        def first(item: Dict[str, Any], keys: Sequence[str]) -> Any:
            value = None
            for key in keys:
                value = item.get(key)
                if value:
                    break
            return value

        def pair_of(item: Dict[str, Any]) -> Optional[Tuple[str, str]]:
            left, right = first(item, left_keys), first(item, right_keys)
            return (str(left), str(right)) if left is not None and right is not None else None
        pairs = []
        if isinstance(parsed, dict):
            pairs.extend(p for p in [pair_of(parsed)] if p)
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    pairs.extend(p for p in [pair_of(item)] if p)
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    pairs.append((str(item[0]), str(item[1])))
        else:
            for line in raw_text.splitlines():
                line = line.strip()
                match = re.match(line_pattern, line, re.IGNORECASE) if line else None
                if match:
                    pairs.append((match.group("a"), match.group("b")))
        left_set, right_set = set(allowed_left), set(allowed_right)
        return self._dedupe_pairs((a, b) for a, b in pairs
                                  if not (drop_self and a == b) and a in left_set and b in right_set)

    def _parse_json(self, text: str) -> Any:
        """Parse JSON from an answer: the whole answer without code fences, else its first array or object."""
        if not text:
            return None
        stripped = self._strip_fence(text)
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
        stripped = self._strip_fence(stripped)
        for opening, closing in (("[", "]"), ("{", "}")):
            start = stripped.find(opening)
            if start == -1:
                continue
            depth, in_string, escape = 0, False, False
            for i in range(start, len(stripped)):
                ch = stripped[i]
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = not in_string
                elif not in_string and ch == opening:
                    depth += 1
                elif not in_string and ch == closing and depth:
                    depth -= 1
                    if not depth:
                        return json.loads(stripped[start:i + 1])
        return None

    def _strip_fence(self, text: str) -> str:
        """Remove an outer Markdown code fence."""
        if not text:
            return ""
        stripped = text.strip()
        if not stripped.startswith("```"):
            return stripped
        lines = stripped.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()

    def find_instance_of(self, record: Dict[str, Any], expansion: bool = False) -> List[Tuple[str, str]]:
        """
        Step 2: return the ``(term, type)`` pairs that the LLM finds for a record.

        Call ``load`` first: it connects to the LLM's API.

        Only pairs of the record's own labels are kept: terms (with ``instance_of_includes_both``, also the labels that
        are both) on the left, types on the right. For expansion, known pairs are left out, unless
        ``keep_known_instance_of``.

        Args:
            record: A record from ``extract_terms_and_types``.
            expansion: Use the expansion prompts and leave out known pairs.

        Returns:
            ``(term, type)`` pairs, without repeats; ``[]`` if the record has no terms or no types.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            record = learner.extract_terms_and_types(test_data[0])
            print(learner.find_instance_of(record))  # for example [('Cheddar', 'cheese')]
        """
        terms = self._as_list(record.get("found-terms", []))
        types = self._as_list(record.get("found-types", []))
        both = self._as_list(record.get("found-both", []))
        if expansion and not terms:
            terms = self._as_list(record.get("terms", []))
        if expansion and not types:
            types = self._as_list(record.get("types", []))
        if self.instance_of_includes_both:
            terms, types = terms + both, types + both
        terms, types = self._dedupe_exact(terms), self._dedupe_exact(types)
        if not terms or not types:
            return []
        known = self._initial_pairs(record, "instance-of") if expansion else []
        answer = self._call_llm(self.build_messages("instance_of", record, expansion, terms, types, known))
        pairs = self._parse_pairs(
            answer, ("instance", "term", "subject", "a"), ("type", "class", "object", "b"),
            r'["\']?(?P<a>.+?)["\']?\s*(->|=>|:|instance-of|instance of|is a|is|is-a)\s*["\']?(?P<b>.+?)["\']?$',
            terms, types, drop_self=False)
        if expansion and not self.keep_known_instance_of:
            pairs = self._dedupe_pairs(p for p in pairs if p not in set(known))
        return pairs

    def find_is_a(self, record: Dict[str, Any], expansion: bool = False) -> List[Tuple[str, str]]:
        """
        Step 3: return the ``(subtype, supertype)`` pairs that the LLM finds among a record's types.

        Call ``load`` first: it connects to the LLM's API.

        Only pairs of the record's own types (with ``is_a_includes_both``, also the labels that are both) are kept, and
        no type is linked to itself. For expansion, known pairs are left out, unless ``keep_known_is_a``.

        Args:
            record: A record from ``extract_terms_and_types``.
            expansion: Use the expansion prompts and leave out known pairs.

        Returns:
            ``(subtype, supertype)`` pairs, without repeats; ``[]`` if the record has no types.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            record = learner.extract_terms_and_types(test_data[0])
            print(learner.find_is_a(record))  # for example [('cheese', 'dairy product')]
        """
        types = self._as_list(record.get("found-types", []))
        if expansion and not types:
            types = self._as_list(record.get("types", []))
        if self.is_a_includes_both:
            types = types + self._as_list(record.get("found-both", []))
        types = self._dedupe_exact(types)
        if not types:
            return []
        known = self._initial_pairs(record, "is-a") if expansion else []
        answer = self._call_llm(self.build_messages("is_a", record, expansion, types=types, known_pairs=known))
        pairs = self._parse_pairs(
            answer, ("a", "subclass", "subject", "left", "term_a"), ("b", "superclass", "object", "right", "term_b"),
            r'["\']?(?P<a>.+?)["\']?\s*(->|=>|:|is-a|is a|is)\s*["\']?(?P<b>.+?)["\']?$',
            types, types, drop_self=True)
        if expansion and not self.keep_known_is_a:
            pairs = self._dedupe_pairs(p for p in pairs if p not in set(known))
        return pairs

    def _record_entities(self, record: Dict[str, Any], expansion: bool) -> List[str]:
        """Return the entities of a record for the classifiers (its labels, and in expansion its seed entities)."""
        entities = (list(record.get("found-terms") or []) + list(record.get("found-types") or [])
                    + list(record.get("found-both") or []))
        if not entities:
            entities = list(record.get("found-entities") or [])
        if expansion and self.include_seed_entities:
            for subject, _, object_ in self._initial_triples(record):
                entities.extend([subject, object_])
        return self._dedupe_exact(entities)

    def find_non_taxonomic(self, records: List[Dict[str, Any]], expansion: bool = False) -> List[List[List[str]]]:
        """
        Step 4: return the non-taxonomic triples of each record.

        Call ``fit`` first: it trains the classifiers. Without trained classifiers (or with ``predict_non_taxonomic``
        off), every record gets ``[]``.

        The entities of all records are classified together, and each record gets the triples whose two entities it
        contains. For expansion, known triples are left out (``drop_seed_triples``).

        Args:
            records: Records from ``extract_terms_and_types``.
            expansion: Also use the entities of each record's known triples (``include_seed_entities``), and leave out
                known triples.

        Returns:
            One list of ``[head, relation, tail]`` triples per record.

        Example::

            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            records = [learner.extract_terms_and_types(record) for record in test_data]
            triples_per_record = learner.find_non_taxonomic(records)
        """
        if not self.predict_non_taxonomic or not self.trained_relations:
            return [[] for _ in records]
        record_entities = [self._record_entities(r, expansion) for r in records]
        triples = self.classify_relations(self._dedupe_exact(e for ents in record_entities for e in ents))
        if expansion and self.drop_seed_triples:
            known = {t for r in records for t in self._initial_triples(r)}
            triples = [t for t in triples if (str(t[0]), self._canonical_predicate(t[1]), str(t[2])) not in known]
        results = []
        for ents in record_entities:
            names = {self._normalize_space(e) for e in ents}
            results.append([t for t in triples if t[0] in names and t[2] in names])
        return results

    def classify_relations(self, entities: List[str]) -> List[List[str]]:
        """
        Step 4 for a list of entities: return the triples that the trained classifiers find between them.

        Call ``fit`` (or ``train_relation_classifiers``) first: it trains the classifiers. With
        ``relation_annotation_mode="llm"``, the LLM is called too, with the API key that ``load`` found.

        Every relation in ``trained_relations`` is checked for the pairs of entities that ``relation_pruning_mode``
        picks.

        Args:
            entities: The entities.

        Returns:
            ``[head, relation, tail]`` lists.

        Raises:
            RuntimeError: If no classifiers are trained.

        Example::

            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            triples = learner.classify_relations(["sweet corn", "maize", "rice flour"])
            # for example [['sweet corn', 'seeAlso', 'maize']]
        """
        if not self.trained_relations:
            raise RuntimeError("No trained relation classifiers: call fit() or train_relation_classifiers() first.")
        out = self._work_path("relations", "predictions.jsonl")
        self._relation_settings.update(self._relation_config("relations"))
        with self._quiet():
            self._apply_relation_model(
                entities=self._dedupe_exact(entities), requested_relations=self.trained_relations,
                model_dir=self._model_dir, out=out, annotation_mode=self.relation_annotation_mode,
                cache_dir=self._work_path("relations", "inference_cache", ""), pruning_mode=self.relation_pruning_mode,
                include_self=self.relate_entity_to_itself, workers=self.relation_workers,
                batch_size=self.relation_batch_size, max_pairs_per_relation=self.max_pairs_per_relation)
        with open(out, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        return [[row["head"], row["relation"], row["tail"]] for row in rows]

    def _default_prompt_templates(self) -> Dict[str, str]:
        """Return the default prompts, by name."""
        return {
            "term_type_instructions": """Extract ontology terms and types from scientific text.

A term is a concrete instance or individual entity, usually appearing as
the subject of an instance-of relationship.

A type is an abstract class or category, usually appearing as a subject or
object of is-a, disjoint with, or equivalent class relationships.

A node can be both if it functions as both a term and a type.""",
            "term_type_expansion_instructions": """Extract ontology terms and types from scientific text.

You are given:
- the source context
- seed terms that may be incomplete
- seed types that may be incomplete
- initial ontology triples that are already known

Your task is to return complete lists of ontology labels found or supported
by the context.

Definitions:
- A term is usually an instance/individual/member, often the subject of an
  instance-of relation.
- A type is usually a class/category, often a node in is-a relations or the
  object of instance-of.
- both means labels that function as both a term and a type.

Include the seed terms/types when appropriate, and add missing labels from
the context.""",
            "instance_of_system": """You identify instance-of relations between candidate ontology terms and candidate ontology types. Be precise. Output only valid JSON.""",
            "instance_of_with_text": """SOURCE_TEXT:

{text}

TERMS / candidate instances:
{terms}

TYPES / candidate classes:
{types}

Task: Identify all instance-of relations where a term is an instance/member/example of a type according to SOURCE_TEXT.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"instance": "term from provided terms list", "type": "type from provided types list"}}
]

Rules:
- Include only instance-of relations.
- The "instance" value must come exactly from the provided TERMS list.
- The "type" value must come exactly from the provided TYPES list.
- Do not invent new terms or types.
- Do not include duplicates.
- If there are no valid instance-of relations, return [].""",
            "instance_of_without_text": """TERMS / candidate instances:
{terms}

TYPES / candidate classes:
{types}

Task: Identify all instance-of relations based on the provided candidate lists and general ontology knowledge.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"instance": "term from provided terms list", "type": "type from provided types list"}}
]

Rules:
- Include only instance-of relations.
- The "instance" value must come exactly from the provided TERMS list.
- The "type" value must come exactly from the provided TYPES list.
- Do not invent new terms or types.
- Do not include duplicates.
- If there are no valid instance-of relations, return [].""",
            "instance_of_expansion_system": """You identify additional instance-of relations between candidate ontology terms and candidate ontology types. Be precise. Output only valid JSON.""",
            "instance_of_expansion_with_text": """SOURCE_TEXT:

{text}

TERMS / candidate instances:
{terms}

TYPES / candidate classes:
{types}

KNOWN INSTANCE-OF LINKS:

{known_links}

Task: Identify all additional instance-of relations where a term is an instance/member/example of a type according to SOURCE_TEXT. Use the known links as examples of the intended relation style, but do not repeat known links.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"instance": "term from provided terms list", "type": "type from provided types list"}}
]

Rules:
- Include only instance-of relations.
- The "instance" value must come exactly from the provided TERMS list.
- The "type" value must come exactly from the provided TYPES list.
- Do not invent new terms or types.
- Do not include duplicates.
- Do not repeat known instance-of links.
- If there are no additional valid instance-of relations, return [].""",
            "instance_of_expansion_without_text": """TERMS / candidate instances:
{terms}

TYPES / candidate classes:
{types}

KNOWN INSTANCE-OF LINKS:

{known_links}

Task: Identify all additional instance-of relations based on the provided candidate lists and general ontology knowledge. Use the known links as examples of the intended relation style, but do not repeat known links.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"instance": "term from provided terms list", "type": "type from provided types list"}}
]

Rules:
- Include only instance-of relations.
- The "instance" value must come exactly from the provided TERMS list.
- The "type" value must come exactly from the provided TYPES list.
- Do not invent new terms or types.
- Do not include duplicates.
- Do not repeat known instance-of links.
- If there are no additional valid instance-of relations, return [].""",
            "is_a_system": """You identify is-a subclass/superclass relations among candidate ontology types. Be precise. Output only valid JSON.""",
            "is_a_with_text": """SOURCE_TEXT:

{text}

TYPES / candidate classes:
{types}

Task: Identify all is-a relations where one type is a subtype/subclass/specialization of another type according to SOURCE_TEXT.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"a": "type from provided type list", "b": "supertype from provided type list"}}
]

Rules:
- Include only is-a relations.
- An is-a relation means "a is a subtype/subclass/specialization of b".
- Both "a" and "b" must come exactly from the provided TYPES list.
- Do not invent new types.
- Do not include duplicates.
- Do not include self-relations where a and b are identical.
- If there are no valid is-a relations, return [].""",
            "is_a_without_text": """TYPES / candidate classes:
{types}

Task: Identify all is-a relations based on the provided type list and general ontology knowledge.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"a": "type from provided type list", "b": "supertype from provided type list"}}
]

Rules:
- Include only is-a relations.
- An is-a relation means "a is a subtype/subclass/specialization of b".
- Both "a" and "b" must come exactly from the provided TYPES list.
- Do not invent new types.
- Do not include duplicates.
- Do not include self-relations where a and b are identical.
- If there are no valid is-a relations, return [].""",
            "is_a_expansion_system": """You identify additional is-a subclass/superclass relations among candidate ontology types. Be precise. Output only valid JSON.""",
            "is_a_expansion_with_text": """SOURCE_TEXT:

{text}

TYPES / candidate classes:
{types}

KNOWN IS-A LINKS:

{known_links}

Task: Identify all additional is-a relations where one type is a subtype/subclass/specialization of another type according to SOURCE_TEXT. Use the known links as examples of the intended relation style, but do not repeat known links.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"a": "type from provided type list", "b": "supertype from provided type list"}}
]

Rules:
- Include only is-a relations.
- An is-a relation means "a is a subtype/subclass/specialization of b".
- Both "a" and "b" must come exactly from the provided TYPES list.
- Do not invent new types.
- Do not include duplicates.
- Do not include self-relations where a and b are identical.
- Do not repeat known is-a links.
- If there are no additional valid is-a relations, return [].""",
            "is_a_expansion_without_text": """TYPES / candidate classes:
{types}

KNOWN IS-A LINKS:

{known_links}

Task: Identify all additional is-a relations based on the provided type list and general ontology knowledge. Use the known links as examples of the intended relation style, but do not repeat known links.

Return ONLY a JSON array. Do not include Markdown fences or explanation text.

Required format:
[
  {{"a": "type from provided type list", "b": "supertype from provided type list"}}
]

Rules:
- Include only is-a relations.
- An is-a relation means "a is a subtype/subclass/specialization of b".
- Both "a" and "b" must come exactly from the provided TYPES list.
- Do not invent new types.
- Do not include duplicates.
- Do not include self-relations where a and b are identical.
- Do not repeat known is-a links.
- If there are no additional valid is-a relations, return [].""",
        }

    def __getstate__(self) -> Dict[str, Any]:
        """Copy the learner without its API clients, which cannot be pickled (for the step 4 worker processes)."""
        state = dict(self.__dict__)
        state.update(client=None, term_type_lm=None, _relation_api_client=None)
        return state

    def _build_feature_tables(self):
        """
        Build the tables of the pair features that step 4 uses: their names, families and tags, and the sets of features
        with a special role. Used by ``train_relation_classifiers``.

        One of these sets holds the features that inverted indexes can produce exactly. When a relation requires one of
        them, looking pairs up in its index finds every pair that can pass, so no pair is missed (``"strict"`` pruning).
        """
        self._feature_registry = {
            "head_is_obsolete": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "directional", "structural", "blocker_candidate"],
                "description": "True if the head term is explicitly marked obsolete or deprecated."
            },
            "tail_is_obsolete": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "directional", "structural", "blocker_candidate"],
                "description": "True if the tail term is explicitly marked obsolete or deprecated."
            },
            "exactly_one_side_obsolete": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "structural", "directional", "replacement_relevant"],
                "description": "True if exactly one side of the pair is obsolete."
            },
            "both_sides_obsolete": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "structural", "blocker_candidate"],
                "description": "True if both sides of the pair are obsolete."
            },
            "neither_side_obsolete": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "structural"],
                "description": "True if neither side of the pair is obsolete."
            },
            "head_obsolete_tail_active": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "directional", "replacement_relevant", "structural", "bridge_candidate"],
                "description": "True if the head is obsolete and the tail is active."
            },
            "tail_obsolete_head_active": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["status", "directional", "structural"],
                "description": "True if the tail is obsolete and the head is active."
            },
            "head_obsolete_tail_reference_like": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["status", "directional", "replacement_relevant", "type_compatibility"],
                "description": "True if the head is obsolete and the tail looks formal or reference-like."
            },
            "tail_obsolete_head_reference_like": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["status", "directional", "type_compatibility"],
                "description": "True if the tail is obsolete and the head looks formal or reference-like."
            },
            "head_has_formal": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the head looks like a formal/systematic/identifier-like label."
            },
            "tail_has_formal": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the tail looks like a formal/systematic/identifier-like label."
            },
            "head_has_common": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the head looks like a common/informal label."
            },
            "tail_has_common": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the tail looks like a common/informal label."
            },
            "head_has_identifier": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the head contains an identifier-like surface form."
            },
            "tail_has_identifier": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if the tail contains an identifier-like surface form."
            },
            "head_is_reference_like": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility", "xref_relevant"],
                "description": "True if the head looks like a reference-like formal or identifier label."
            },
            "tail_is_reference_like": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility", "xref_relevant"],
                "description": "True if the tail looks like a reference-like formal or identifier label."
            },
            "exactly_one_side_formal": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility", "directional"],
                "description": "True if exactly one side appears formal or systematic."
            },
            "both_sides_formal": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if both sides appear formal or systematic."
            },
            "exactly_one_side_common": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility", "directional"],
                "description": "True if exactly one side appears common or informal."
            },
            "both_sides_common": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if both sides appear common or informal."
            },
            "exactly_one_side_identifier": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility", "directional"],
                "description": "True if exactly one side appears identifier-like."
            },
            "both_sides_identifier": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["structural", "type_compatibility"],
                "description": "True if both sides appear identifier-like."
            },
            "head_formal_tail_common": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional", "xref_relevant"],
                "description": "True if the head appears formal/systematic and the tail appears common/informal."
            },
            "head_common_tail_formal": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional", "xref_relevant"],
                "description": "True if the head appears common/informal and the tail appears formal/systematic."
            },
            "head_identifier_tail_lexical": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional", "xref_relevant"],
                "description": "True if the head is identifier-like and the tail is lexical."
            },
            "tail_identifier_head_lexical": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional", "xref_relevant"],
                "description": "True if the tail is identifier-like and the head is lexical."
            },
            "naming_asymmetry": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional"],
                "description": "True if the two sides differ in naming style, such as common-like versus formal-like or identifier-like."
            },
            "naming_asymmetry_without_bridge": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["type_compatibility", "directional", "blocker_candidate"],
                "description": "True if naming asymmetry is present but no lexical or name bridge is detected."
            },
            "normalized_exact_match": {
                "family": "continuous_similarity",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate", "equivalence_relevant"],
                "description": "True if normalized prefix-stripped labels are exactly equal."
            },
            "normalized_containment": {
                "family": "continuous_similarity",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate"],
                "description": "True if one normalized label contains the other."
            },
            "token_jaccard": {
                "family": "continuous_similarity",
                "value_type": "continuous",
                "tags": ["lexical", "bridge_candidate", "thresholdable"],
                "description": "Jaccard similarity between token sets."
            },
            "char3_jaccard": {
                "family": "continuous_similarity",
                "value_type": "continuous",
                "tags": ["lexical", "bridge_candidate", "thresholdable"],
                "description": "Character 3-gram Jaccard similarity between labels."
            },
            "token_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate"],
                "description": "True if token sets overlap."
            },
            "parenthetical_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate"],
                "description": "True if parenthetical qualifier sets overlap."
            },
            "weak_relatedness": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["lexical", "relatedness_relevant"],
                "description": "True if there is weak lexical or qualifier-based relatedness between the terms."
            },
            "weak_lexical_bridge": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate"],
                "description": "True if a weak lexical bridge exists through containment, moderate token similarity, moderate character similarity, or name overlap."
            },
            "strong_lexical_bridge": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["lexical", "bridge_candidate", "high_precision"],
                "description": "True if a strong lexical bridge exists through exact normalization, canonical overlap, alias overlap, or strong similarity."
            },
            "canonical_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "equivalence_relevant"],
                "description": "True if canonical label groups overlap."
            },
            "alias_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "equivalence_relevant"],
                "description": "True if alias groups overlap."
            },
            "all_name_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate"],
                "description": "True if any grounded or normalized name-like groups overlap."
            },
            "common_to_formal_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "xref_relevant"],
                "description": "True if head common or informal names overlap tail formal names."
            },
            "formal_to_common_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "xref_relevant"],
                "description": "True if head formal names overlap tail common or informal names."
            },
            "common_to_common_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate"],
                "description": "True if common or informal groups overlap."
            },
            "formal_to_formal_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate"],
                "description": "True if formal or scientific groups overlap."
            },
            "canonical_to_formal_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "xref_relevant"],
                "description": "True if canonical labels on one side overlap formal names on the other."
            },
            "canonical_to_common_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["grounded_group", "bridge_candidate", "xref_relevant"],
                "description": "True if canonical labels on one side overlap common names on the other."
            },
            "raw_guess_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["guess_bridge", "bridge_candidate"],
                "description": "True if raw LLM guess sets overlap across the two sides."
            },
            "raw_guess_to_canonical_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["guess_bridge", "bridge_candidate", "grounded_group"],
                "description": "True if raw guesses from one side overlap the canonical label group on the other."
            },
            "raw_guess_to_formal_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["guess_bridge", "bridge_candidate", "grounded_group", "xref_relevant"],
                "description": "True if raw guesses from one side overlap the formal-name group on the other."
            },
            "raw_guess_to_common_overlap": {
                "family": "group_match",
                "value_type": "boolean",
                "tags": ["guess_bridge", "bridge_candidate", "grounded_group"],
                "description": "True if raw guesses from one side overlap the common or informal-name group on the other."
            },
            "raw_guess_embedding_bridge": {
                "family": "composed_relational",
                "value_type": "boolean",
                "tags": ["guess_bridge", "bridge_candidate"],
                "description": "True if raw guess similarity to the other side’s grounded names exceeds a bridge threshold."
            },
            "raw_guess_embedding_bridge_score": {
                "family": "continuous_similarity",
                "value_type": "continuous",
                "tags": ["guess_bridge", "bridge_candidate", "thresholdable"],
                "description": "Best bridge score between a side’s raw guesses and the other side’s grounded names."
            },
            "has_contradiction_cue": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["contradiction", "disjoint_relevant", "blocker_candidate"],
                "description": "True if contradiction patterns are detected across the pair."
            },
            "numeric_range_conflict": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["range", "disjoint_relevant", "blocker_candidate"],
                "description": "True if extracted numeric intervals are non-overlapping."
            },
            "has_numeric_range_both": {
                "family": "structural_boolean",
                "value_type": "boolean",
                "tags": ["range", "disjoint_relevant"],
                "description": "True if both sides contain range-like numeric patterns."
            },
        }
        self._features_by_family = defaultdict(list)
        self._features_by_tag = defaultdict(list)
        for fname, meta in self._feature_registry.items():
            self._features_by_family[meta["family"]].append(fname)
            for tag in meta["tags"]:
                self._features_by_tag[tag].append(fname)
        self._feature_catalog = list(self._feature_registry.keys())
        self._status_only_features = {
            "head_is_obsolete",
            "tail_is_obsolete",
            "exactly_one_side_obsolete",
            "both_sides_obsolete",
            "neither_side_obsolete",
        }
        self._specificity_priority = {
            "high": 3,
            "medium": 2,
            "low": 1
        }
        self._specificity_priority = {
            "high": 3,
            "medium": 2,
            "low": 1,
        }
        self._exact_indexable_features = {
            "normalized_exact_match",
            "canonical_overlap",
            "alias_overlap",
            "all_name_overlap",
            "common_to_formal_overlap",
            "formal_to_common_overlap",
            "common_to_common_overlap",
            "formal_to_formal_overlap",
            "canonical_to_formal_overlap",
            "canonical_to_common_overlap",
            "raw_guess_overlap",
            "raw_guess_to_canonical_overlap",
            "raw_guess_to_formal_overlap",
            "raw_guess_to_common_overlap",
            "token_overlap",
            "parenthetical_overlap",
            "head_obsolete_tail_active",
            "tail_obsolete_head_active",
            "head_obsolete_tail_reference_like",
            "tail_obsolete_head_reference_like",
            "exactly_one_side_obsolete",
            "both_sides_obsolete",
            "neither_side_obsolete",
        }
        self._heuristic_broad_features = [
            "all_name_overlap",
            "canonical_overlap",
            "alias_overlap",
            "raw_guess_overlap",
            "raw_guess_to_canonical_overlap",
            "raw_guess_to_formal_overlap",
            "raw_guess_to_common_overlap",
            "token_overlap",
            "parenthetical_overlap",
            "head_obsolete_tail_active",
            "tail_obsolete_head_active",
        ]

    def _ensure_dirs(self):
        os.makedirs(self._relation_settings["cache_dir"], exist_ok=True)
        os.makedirs(self._relation_settings["output_dir"], exist_ok=True)

    def _set_seed(self, seed):
        random.seed(seed)
        np.random.seed(seed)

    def _sha1_text(self, s):
        return hashlib.sha1(s.encode("utf-8")).hexdigest()

    def _read_lines(self, path):
        with open(path, "r", encoding="utf-8") as f:
            return [line.rstrip("\n") for line in f if line.strip()]

    def _read_json(self, path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _write_json(self, obj, path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)

    def _normalize_space(self, s):
        return re.sub(r"\s+", " ", s.strip())

    def _normalize_basic(self, s):
        s = s.lower().strip()
        s = re.sub(r"\s+", " ", s)
        return s

    def _safe_json_loads(self, text, default=None):
        try:
            return json.loads(text)
        except Exception:
            pass
        m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, flags=re.S)
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                pass
        return default if default is not None else {}

    def _chunked(self, lst, n):
        for i in range(0, len(lst), n):
            yield lst[i:i+n]

    def _sample_list(self, lst, k):
        if len(lst) <= k:
            return list(lst)
        return random.sample(lst, k)

    def _term_is_obsolete(self, term):
        return self._normalize_basic(term).startswith("obsolete:")

    def _prefix_strip_obsolete(self, s):
        return re.sub(r"^obsolete:\s*", "", s, flags=re.I).strip()

    def _relation_as_list(self, v):
        if v is None:
            return []
        if isinstance(v, list):
            return v
        return [v]

    def _safe_lower(self, x):
        return str(x).strip().lower()

    def _list_to_lower_set(self, v):
        return set(self._safe_lower(x) for x in self._relation_as_list(v) if str(x).strip())

    def _unique_preserve(self, seq):
        seen = set()
        out = []
        for x in seq:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return out

    def _jaccard_set(self, a, b):
        if not a and not b:
            return 0.0
        inter = len(a & b)
        union = len(a | b)
        return inter / union if union else 0.0

    def _char_ngrams(self, s, n=3):
        s = f" {self._normalize_basic(s)} "
        if len(s) < n:
            return {s}
        return {s[i:i+n] for i in range(len(s) - n + 1)}

    def _char_ngram_jaccard(self, a, b, n=3):
        A = self._char_ngrams(a, n=n)
        B = self._char_ngrams(b, n=n)
        return self._jaccard_set(A, B)

    def _contains_after_normalization(self, a, b):
        na = self._normalize_basic(self._prefix_strip_obsolete(a))
        nb = self._normalize_basic(self._prefix_strip_obsolete(b))
        return (na in nb) or (nb in na)

    def _has_range_pattern(self, s):
        s = self._normalize_basic(s)
        return bool(re.search(r"\b\d+\s*[-–]\s*\d+\b", s) or re.search(r"(<=|>=|<|>)", s))

    def _extract_numeric_intervals(self, s):
        s = self._normalize_basic(s)
        intervals = []
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)", s):
            a = float(m.group(1))
            b = float(m.group(2))
            lo, hi = min(a, b), max(a, b)
            intervals.append((lo, hi))
        return intervals

    def _intervals_non_overlapping(self, ints1, ints2):
        if not ints1 or not ints2:
            return False
        for a1, b1 in ints1:
            for a2, b2 in ints2:
                if b1 <= a2 or b2 <= a1:
                    return True
        return False

    def _looks_identifier_like_text(self, s):
        s = str(s)
        patterns = [
            r"\b[A-Za-z]+_[0-9]+\b",
            r"\b[A-Z]{2,}[:_][A-Za-z0-9]+\b",
            r"\b[a-z]+:[A-Za-z0-9_]+\b",
        ]
        return any(re.search(p, s) for p in patterns)

    def _looks_binomial_like_text(self, s):
        s = str(s).strip()
        return bool(re.match(r"^[A-Z][a-zA-Z-]+ [a-z][a-zA-Z-]+(?:\b.*)?$", s))

    def _contradiction_patterns(self):
        return [
            (r"\bwith\b", r"\bwithout\b"),
            (r"\bwithout\b", r"\bwith\b"),
            (r"\bfully\b", r"\bpartially\b"),
            (r"\bpartially\b", r"\bfully\b"),
            (r"\bhigh\b", r"\blow\b"),
            (r"\blow\b", r"\bhigh\b"),
            (r"\bdry\b", r"\bliquid\b"),
            (r"\bliquid\b", r"\bdry\b"),
            (r"\bwhite\b", r"\bblack\b"),
            (r"\bblack\b", r"\bwhite\b"),
        ]

    def _tokenize_label(self, s):
        return re.findall(r"[A-Za-z0-9_]+", self._normalize_basic(s))

    def _extract_parenthetical_qualifiers(self, s):
        return [self._normalize_basic(x) for x in re.findall(r"\((.*?)\)", s)]

    def _guess_headword_and_modifiers(self, label):
        toks = self._tokenize_label(self._prefix_strip_obsolete(label))
        if not toks:
            return [], []
        headword = toks[-1]
        modifiers = toks[:-1]
        return [headword], modifiers

    def _cosine_similarity(self, a, b):
        an = np.linalg.norm(a)
        bn = np.linalg.norm(b)
        if an == 0 or bn == 0:
            return 0.0
        return float(np.dot(a, b) / (an * bn))

    def _format_seconds(self, sec):
        sec = max(0, float(sec))
        if sec < 60:
            return f"{sec:.1f}s"
        mins = int(sec // 60)
        rem = sec % 60
        return f"{mins}m {rem:.1f}s"

    def _load_data(self):
        types = self._read_lines(self._relation_settings["types_file"])
        relations = self._read_lines(self._relation_settings["relations_file"])
        pairs = self._read_json(self._relation_settings["pairs_file"])
        cleaned_pairs = []
        for p in pairs:
            cleaned_pairs.append({
                "ID": p["ID"],
                "head": self._normalize_space(p["head"]),
                "tail": self._normalize_space(p["tail"]),
                "relation": self._normalize_space(p["relation"]),
            })
        return types, relations, cleaned_pairs

    def _stratified_relation_split(self, pairs, relations):
        by_rel = defaultdict(list)
        for p in pairs:
            by_rel[p["relation"]].append(p)
        for _attempt in range(self._relation_settings["max_split_attempts"]):
            train, valid, test = [], [], []
            ok = True
            for rel in relations:
                items = by_rel.get(rel, [])[:]
                if not items:
                    continue
                random.shuffle(items)
                n = len(items)
                n_train = max(1, int(round(n * self._relation_settings["train_frac"])))
                n_valid = max(1, int(round(n * self._relation_settings["valid_frac"]))) if n >= 3 else 0
                n_test = n - n_train - n_valid
                if n_test < 1 and n >= 3:
                    n_test = 1
                    if n_train > 1:
                        n_train -= 1
                    elif n_valid > 1:
                        n_valid -= 1
                if n_train < 1:
                    ok = False
                    break
                train.extend(items[:n_train])
                valid.extend(items[n_train:n_train+n_valid])
                test.extend(items[n_train+n_valid:])
            required_rels = set(r for r in relations if any(pp["relation"] == r for pp in pairs))
            train_rels = set(p["relation"] for p in train)
            if ok and required_rels.issubset(train_rels):
                return train, valid, test
        raise RuntimeError("Could not produce a split with all relations represented in train.")

    def _build_positive_set(self, pairs):
        return set((p["head"], p["tail"], p["relation"]) for p in pairs)

    def _build_all_terms(self, pairs):
        return sorted(set([p["head"] for p in pairs] + [p["tail"] for p in pairs]))

    def _generate_negative_examples(self, split_pairs, all_pairs, negatives_per_positive=1):
        positives = self._build_positive_set(all_pairs)
        all_terms = self._build_all_terms(all_pairs)
        negatives = []
        for p in split_pairs:
            for _ in range(negatives_per_positive):
                made = False
                for _attempt in range(self._relation_settings["max_neg_sampling_attempts"]):
                    if random.random() < 0.5:
                        new_head = p["head"]
                        new_tail = random.choice(all_terms)
                    else:
                        new_head = random.choice(all_terms)
                        new_tail = p["tail"]
                    if (new_head, new_tail, p["relation"]) not in positives and not (new_head == p["head"] and new_tail == p["tail"]):
                        negatives.append({
                            "ID": f"NEG_{self._sha1_text(p['ID'] + new_head + new_tail)[:10]}",
                            "head": new_head,
                            "tail": new_tail,
                            "relation": "NO_RELATION",
                            "source_positive_relation": p["relation"]
                        })
                        made = True
                        break
                if not made:
                    pass
        return negatives

    def _get_embedding_cache_path(self, name):
        return os.path.join(self._relation_settings["cache_dir"], f"{name}_embeddings.json")

    def _embed_terms(self, llm, terms, cache_name="terms"):
        cache_path = self._get_embedding_cache_path(cache_name)
        cache = {}
        if os.path.exists(cache_path):
            cache = self._read_json(cache_path)
        missing = [t for t in terms if t not in cache]
        batches = list(self._chunked(missing, self._relation_settings["embedding_batch_size"]))
        total_batches = len(batches)
        start_time = time.time()
        for i, batch in enumerate(batches, start=1):
            elapsed = time.time() - start_time
            avg_per_batch = elapsed / i if i > 0 else 0.0
            remaining = avg_per_batch * (total_batches - i)
            print(f"[embed_terms:{cache_name}] batch {i}/{total_batches} ({len(batch)} terms) | elapsed={self._format_seconds(elapsed)} | eta={self._format_seconds(remaining)}")
            vecs = llm._relation_embed(batch)
            for t, v in zip(batch, vecs):
                cache[t] = v.tolist()
            self._write_json(cache, cache_path)
        return {t: np.array(cache[t], dtype=np.float32) for t in terms}

    def _select_representative_terms(self, term_list, embeddings, k=10):
        if len(term_list) <= k:
            return term_list[:]
        X = np.array([embeddings[t] for t in term_list])
        n_clusters = min(k, len(term_list))
        kmeans = KMeans(n_clusters=n_clusters, random_state=self._relation_settings["random_seed"], n_init=10)
        labels = kmeans.fit_predict(X)
        centers = kmeans.cluster_centers_
        reps = []
        for c in range(n_clusters):
            idxs = np.where(labels == c)[0]
            if len(idxs) == 0:
                continue
            center = centers[c]
            best_idx = min(idxs, key=lambda i: np.linalg.norm(X[i] - center))
            reps.append(term_list[best_idx])
        return reps

    def _build_relation_examples(self, train_pairs, relation, embeddings):
        pos = [p for p in train_pairs if p["relation"] == relation]
        neg = [p for p in train_pairs if p["relation"] != relation]
        pos_sample = self._sample_list(pos, self._relation_settings["representative_examples_per_relation"])
        neg_sample = self._sample_list(neg, self._relation_settings["contrastive_negative_examples_per_relation"])
        terms = sorted(set([p["head"] for p in pos_sample] + [p["tail"] for p in pos_sample]))
        reps = self._select_representative_terms(terms, embeddings, k=min(10, len(terms))) if terms else []
        return pos_sample, neg_sample, reps

    def _registry_for_prompt(self):
        prompt_registry = {}
        for fname, meta in self._feature_registry.items():
            prompt_registry[fname] = {
                "family": meta["family"],
                "value_type": meta["value_type"],
                "tags": meta["tags"],
                "description": meta["description"]
            }
        return prompt_registry

    def _generate_relation_strategy(self, llm, relation, pos_examples, neg_examples, representative_terms):
        prompt = f"""
You are designing a transferable relation-classification strategy for an ontology dataset.

Target relation: {relation}

Positive examples:
{json.dumps(pos_examples, indent=2)}

Contrastive examples:
{json.dumps(neg_examples, indent=2)}

Representative terms:
{json.dumps(representative_terms, indent=2)}

Task:
Infer a robust natural-language strategy for recognizing whether a pair (head, tail) satisfies this relation.

Important:
- Do NOT overfit to a specific domain such as biology.
- Focus on abstract pairwise evidence:
  - lexical overlap or mismatch
  - alias or normalized-form correspondence
  - deprecation/replacement asymmetry
  - identifier/label asymmetry
  - contradiction cues
  - directional vs symmetric behavior
  - bridge evidence linking the two terms
- Distinguish unary term properties from true pairwise relation evidence.

Return JSON with keys:
- relation
- relation_summary
- recognition_strategy
- pairwise_positive_signals
- pairwise_negative_signals
- directionality
- specificity
- term_annotation_schema
- suggested_feature_usage
- bad_proxies_to_avoid
"""
        messages = [
            {"role": "system", "content": "You are an ontology relation induction expert. Return valid JSON only."},
            {"role": "user", "content": prompt}
        ]
        out = llm._relation_chat(messages, temperature=0)
        data = self._safe_json_loads(out["content"], default={
            "relation": relation,
            "relation_summary": "",
            "recognition_strategy": "",
            "pairwise_positive_signals": [],
            "pairwise_negative_signals": [],
            "directionality": "unknown",
            "specificity": "medium",
            "term_annotation_schema": {},
            "suggested_feature_usage": [],
            "bad_proxies_to_avoid": []
        })
        return data

    def _empty_entry_lists(self):
        return {
            "alias_entries": [],
            "scientific_or_formal_name_entries": [],
            "common_or_informal_name_entries": []
        }

    def _make_entry(
        self, value,
        source,
        grounded=False,
        matched_vocab_term=None,
        matched_normalized=None,
        grounding_score=None,
        grounding_components=None,
        guess_origin_field=None
    ):
        return {
            "value": self._normalize_basic(value),
            "normalized_value": self._normalize_basic(value),
            "source": source,
            "grounded": bool(grounded),
            "matched_vocab_term": matched_vocab_term,
            "matched_normalized": matched_normalized,
            "grounding_score": grounding_score,
            "grounding_components": grounding_components if grounding_components is not None else {},
            "guess_origin_field": guess_origin_field
        }

    def _dedupe_entries(self, entries):
        seen = set()
        out = []
        for e in entries:
            key = (
                e.get("normalized_value"),
                e.get("source"),
                e.get("grounded"),
                e.get("matched_normalized"),
                e.get("guess_origin_field")
            )
            if key not in seen:
                seen.add(key)
                out.append(e)
        return out

    def _entry_values(self, entries):
        return sorted(set(e["normalized_value"] for e in entries if e.get("normalized_value")))

    def _get_term_annotation_cache_path(self):
        return os.path.join(self._relation_settings["cache_dir"], "term_annotations.json")

    def _get_term_guess_cache_path(self):
        return os.path.join(self._relation_settings["cache_dir"], "term_guess_enrichments.json")

    def _deterministic_term_annotation(self, term):
        original = self._normalize_space(term)
        normalized = self._normalize_basic(original)
        stripped = self._prefix_strip_obsolete(original)
        stripped_normalized = self._normalize_basic(stripped)
        is_obsolete = self._term_is_obsolete(original)
        status_markers = ["obsolete"] if is_obsolete else []
        token_set = self._tokenize_label(original)
        parenthetical_qualifiers = self._extract_parenthetical_qualifiers(original)
        lexical_headwords, descriptive_modifiers = self._guess_headword_and_modifiers(original)
        identifier_like_tokens = re.findall(r"\b[A-Za-z]+_[0-9]+\b", original)
        formal_like = self._looks_identifier_like_text(original) or self._looks_binomial_like_text(stripped)
        common_like = not formal_like
        scientific_or_formal_names = [stripped_normalized] if formal_like else []
        common_or_informal_names = [stripped_normalized] if common_like else []
        ann = {
            "original_label": original,
            "normalized_label": normalized,
            "is_obsolete": is_obsolete,
            "leading_status_markers": status_markers,
            "prefix_stripped_label": stripped_normalized,
            "candidate_canonical_labels": [stripped_normalized],
            "aliases": [],
            "scientific_or_formal_names": scientific_or_formal_names,
            "common_or_informal_names": common_or_informal_names,
            "identifier_like_tokens": identifier_like_tokens,
            "database_reference_like_tokens": [],
            "replacement_cues": ["obsolete"] if is_obsolete else [],
            "lexical_headwords": lexical_headwords,
            "descriptive_modifiers": descriptive_modifiers,
            "parenthetical_qualifiers": parenthetical_qualifiers,
            "token_set": sorted(set(token_set)),
            "notes": "",
            "raw_llm_guesses": {
                "aliases": [],
                "scientific_or_formal_names": [],
                "common_or_informal_names": []
            },
            "grounded_enrichment_provenance": []
        }
        ann.update(self._empty_entry_lists())
        for val in scientific_or_formal_names:
            ann["scientific_or_formal_name_entries"].append(
                self._make_entry(
                    value=val,
                    source="deterministic_formal",
                    grounded=True,
                    matched_vocab_term=original,
                    matched_normalized=self._normalize_basic(original),
                    grounding_score=999.0,
                    grounding_components={"exact": 1.0}
                )
            )
        for val in common_or_informal_names:
            ann["common_or_informal_name_entries"].append(
                self._make_entry(
                    value=val,
                    source="deterministic_common",
                    grounded=True,
                    matched_vocab_term=original,
                    matched_normalized=self._normalize_basic(original),
                    grounding_score=999.0,
                    grounding_components={"exact": 1.0}
                )
            )
        return ann

    def _sanitize_lower_string_list(self, values):
        out = []
        seen = set()
        for v in self._relation_as_list(values):
            s = self._normalize_basic(str(v))
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def _direct_surface_variants(self, term):
        original = self._normalize_space(term)
        stripped = self._prefix_strip_obsolete(original)
        stripped_norm = self._normalize_basic(stripped)
        variants = set()
        variants.add(stripped_norm)
        no_paren = self._normalize_basic(re.sub(r"\(.*?\)", "", stripped))
        if no_paren:
            variants.add(no_paren)
        punct_light = self._normalize_basic(re.sub(r"[-_/]", " ", stripped))
        if punct_light:
            variants.add(punct_light)
        weak = stripped_norm
        weak = re.sub(r"\bfood product\b", "", weak).strip()
        weak = re.sub(r"\bproduct\b", "", weak).strip()
        weak = re.sub(r"\bplant\b", "", weak).strip()
        weak = self._normalize_space(weak).lower()
        if weak:
            variants.add(weak)
        variants.discard("")
        return sorted(variants)

    def _llm_guess_term_batch(self, llm, terms):
        prompt = f"""
You will propose possible alternate labels for ontology terms.

Important:
- You MAY use world knowledge.
- Return only short label-like guesses.
- These are hypotheses and may be filtered later.
- Prioritize plausible guesses over returning nothing.
- If there are multiple plausible guesses, return them.
- If something is unclear, unknown, or likely nonexistent, use an empty list for that field.
- Do NOT provide explanations beyond a short optional note.
- Avoid long descriptions or sentences.

For each term, return:
- original_label
- guessed_aliases
- guessed_scientific_or_formal_names
- guessed_common_or_informal_names
- notes

Try to provide 1-3 plausible guesses per field when appropriate.

Terms:
{json.dumps(terms, indent=2)}
"""
        messages = [
            {"role": "system", "content": "You are an ontology enrichment guess generator. Prefer plausible short guesses over empty outputs when reasonable."},
            {"role": "user", "content": prompt}
        ]
        schema = {'$defs': {'TermGuessRecord': {'properties': {'original_label': {'title': 'Original Label',
                                                                                  'type': 'string'},
                                                               'guessed_aliases': {'items': {'type': 'string'},
                                                                                   'title': 'Guessed Aliases',
                                                                                   'type': 'array'},
                                                               'guessed_scientific_or_formal_names': {'items': {'type': 'string'},
                                                                                                      'title': 'Guessed '
                                                                                                               'Scientific '
                                                                                                               'Or '
                                                                                                               'Formal '
                                                                                                               'Names',
                                                                                                      'type': 'array'},
                                                               'guessed_common_or_informal_names': {'items': {'type': 'string'},
                                                                                                    'title': 'Guessed '
                                                                                                             'Common '
                                                                                                             'Or '
                                                                                                             'Informal '
                                                                                                             'Names',
                                                                                                    'type': 'array'},
                                                               'notes': {'default': '',
                                                                         'title': 'Notes',
                                                                         'type': 'string'}},
                                                'required': ['original_label'],
                                                'title': 'TermGuessRecord',
                                                'type': 'object'}},
                  'properties': {'terms': {'items': {'$ref': '#/$defs/TermGuessRecord'},
                                           'title': 'Terms',
                                           'type': 'array'}},
                  'required': ['terms'],
                  'title': 'TermGuessBatch',
                  'type': 'object'}
        try:
            out = llm._relation_chat_json_schema(
                messages=messages,
                schema=schema,
                temperature=0,
                enable_thinking_override=False,
                max_tokens=4096
            )
            data = self._safe_json_loads(out["content"], default={"terms": []})
            return data.get("terms", [])
        except Exception:
            out = llm._relation_chat(messages, temperature=0, enable_thinking_override=False)
            data = self._safe_json_loads(out["content"], default={"terms": []})
            return data.get("terms", [])

    def _build_vocab_maps(self, terms):
        vocab_norm_to_originals = defaultdict(list)
        for t in terms:
            vocab_norm_to_originals[self._normalize_basic(t)].append(t)
        return vocab_norm_to_originals

    def _lexical_candidate_terms(self, guess_norm, vocab_terms):
        guess_tokens = set(self._tokenize_label(guess_norm))
        scored = []
        for t in vocab_terms:
            tn = self._normalize_basic(t)
            if tn == guess_norm:
                scored.append((1.0, t))
                continue
            score = 0.0
            if self._contains_after_normalization(guess_norm, tn):
                score += 1.0
            score += 0.5 * self._jaccard_set(guess_tokens, set(self._tokenize_label(tn)))
            score += 0.5 * self._char_ngram_jaccard(guess_norm, tn, n=3)
            if score > 0:
                scored.append((score, t))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in scored[:self._relation_settings["grounding_top_lexical_candidates"]]]

    def _top_embedding_candidates(self, guess_norm, guess_vec, term_embeddings, vocab_terms):
        sims = []
        for t in vocab_terms:
            sims.append((self._cosine_similarity(guess_vec, term_embeddings[t]), t))
        sims.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in sims[:self._relation_settings["grounding_top_embedding_candidates"]]]

    def _grounding_score(self, guess_norm, vocab_term, guess_vec, term_embeddings):
        vocab_norm = self._normalize_basic(vocab_term)
        exact = 1.0 if guess_norm == vocab_norm else 0.0
        char_sim = self._char_ngram_jaccard(guess_norm, vocab_norm, n=3)
        token_sim = self._jaccard_set(set(self._tokenize_label(guess_norm)), set(self._tokenize_label(vocab_norm)))
        embed_sim = self._cosine_similarity(guess_vec, term_embeddings[vocab_term])
        score = (
            self._relation_settings["grounding_weight_exact"] * exact
            + self._relation_settings["grounding_weight_char"] * char_sim
            + self._relation_settings["grounding_weight_token"] * token_sim
            + self._relation_settings["grounding_weight_embed"] * embed_sim
        )
        return score, {
            "exact": exact,
            "char3": char_sim,
            "token_jaccard": token_sim,
            "embedding_cosine": embed_sim
        }

    def _ground_guess_to_vocab(self, guess, llm, term_embeddings, vocab_terms, vocab_norm_to_originals):
        guess_norm = self._normalize_basic(guess)
        if not guess_norm:
            return None
        if self._relation_settings["grounding_exact_accept"] and guess_norm in vocab_norm_to_originals:
            matched = vocab_norm_to_originals[guess_norm][0]
            return {
                "guess": guess_norm,
                "matched_vocab_term": matched,
                "matched_normalized": guess_norm,
                "score": 999.0,
                "components": {"exact": 1.0, "char3": 1.0, "token_jaccard": 1.0, "embedding_cosine": 1.0},
                "method": "exact_normalized_match"
            }
        guess_vec = llm._relation_embed([guess_norm])[0]
        lexical_cands = self._lexical_candidate_terms(guess_norm, vocab_terms)
        embed_cands = self._top_embedding_candidates(guess_norm, guess_vec, term_embeddings, vocab_terms)
        candidates = self._unique_preserve(lexical_cands + embed_cands)
        candidates = candidates[:self._relation_settings["grounding_max_vocab_candidates_per_guess"]]
        if not candidates:
            return None
        scored = []
        for cand in candidates:
            score, components = self._grounding_score(guess_norm, cand, guess_vec, term_embeddings)
            scored.append((score, cand, components))
        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_term, best_components = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else -999.0
        margin = best_score - second_score
        if best_score >= self._relation_settings["grounding_min_score"] and margin >= self._relation_settings["grounding_min_margin"]:
            return {
                "guess": guess_norm,
                "matched_vocab_term": best_term,
                "matched_normalized": self._normalize_basic(best_term),
                "score": float(best_score),
                "components": best_components,
                "method": "similarity_grounding"
            }
        return None

    def _classify_grounded_match_field(self, matched_vocab_term):
        if self._looks_identifier_like_text(matched_vocab_term) or self._looks_binomial_like_text(self._prefix_strip_obsolete(matched_vocab_term)):
            return "scientific_or_formal_name_entries"
        return "common_or_informal_name_entries"

    def _rebuild_flat_fields_from_entries(self, ann):
        alias_entries = ann.get("alias_entries", [])
        formal_entries = ann.get("scientific_or_formal_name_entries", [])
        common_entries = ann.get("common_or_informal_name_entries", [])
        ann["aliases"] = self._entry_values(alias_entries)
        ann["scientific_or_formal_names"] = self._entry_values(formal_entries)
        ann["common_or_informal_names"] = self._entry_values(common_entries)
        return ann

    def _merge_grounded_enrichment(self, base_ann, grounded_records, raw_guesses=None):
        merged = json.loads(json.dumps(base_ann))
        provenance = []
        if raw_guesses is None:
            raw_guesses = {}
        merged["raw_llm_guesses"] = {
            "aliases": self._sanitize_lower_string_list(raw_guesses.get("guessed_aliases", [])),
            "scientific_or_formal_names": self._sanitize_lower_string_list(raw_guesses.get("guessed_scientific_or_formal_names", [])),
            "common_or_informal_names": self._sanitize_lower_string_list(raw_guesses.get("guessed_common_or_informal_names", []))
        }
        alias_entries = merged.get("alias_entries", [])
        formal_entries = merged.get("scientific_or_formal_name_entries", [])
        common_entries = merged.get("common_or_informal_name_entries", [])
        for rec in grounded_records:
            if rec is None:
                continue
            matched_norm = rec["matched_normalized"]
            matched_vocab_term = rec["matched_vocab_term"]
            entry = self._make_entry(
                value=matched_norm,
                source=rec.get("method", "grounded"),
                grounded=True,
                matched_vocab_term=matched_vocab_term,
                matched_normalized=matched_norm,
                grounding_score=rec.get("score"),
                grounding_components=rec.get("components", {}),
                guess_origin_field=rec.get("guess_origin_field")
            )
            if matched_norm != merged["prefix_stripped_label"]:
                alias_entries.append(entry)
            target_family = self._classify_grounded_match_field(matched_vocab_term)
            if target_family == "scientific_or_formal_name_entries":
                formal_entries.append(entry)
            else:
                common_entries.append(entry)
            provenance.append(rec)
        merged["alias_entries"] = self._dedupe_entries(alias_entries)
        merged["scientific_or_formal_name_entries"] = self._dedupe_entries(formal_entries)
        merged["common_or_informal_name_entries"] = self._dedupe_entries(common_entries)
        merged["grounded_enrichment_provenance"] = provenance
        merged = self._rebuild_flat_fields_from_entries(merged)
        return merged

    def _annotate_terms_parallel(self, llm, terms, relation_strategies, term_embeddings):
        cache_path = self._get_term_annotation_cache_path()
        guess_cache_path = self._get_term_guess_cache_path()
        cache = {}
        if os.path.exists(cache_path):
            cache = self._read_json(cache_path)
        guess_cache = {}
        if os.path.exists(guess_cache_path):
            guess_cache = self._read_json(guess_cache_path)
        missing = [t for t in terms if t not in cache]
        if not missing:
            return {t: cache[t] for t in terms}
        base_annotations = {t: self._deterministic_term_annotation(t) for t in missing}
        if self._relation_settings["enable_llm_term_enrichment"]:
            missing_guess = [t for t in missing if t not in guess_cache]
            if missing_guess:
                batches = list(self._chunked(missing_guess, self._relation_settings["llm_guess_batch_size"]))
                total_batches = len(batches)
                completed_batches = 0
                start_time = time.time()
                print(f"[term_guess_enrichment] starting {total_batches} batches for {len(missing_guess)} terms")
                with ThreadPoolExecutor(max_workers=self._relation_settings["llm_guess_parallel_calls"]) as ex:
                    futures = {
                        ex.submit(self._llm_guess_term_batch, llm, batch): batch
                        for batch in batches
                    }
                    for fut in as_completed(futures):
                        batch = futures[fut]
                        completed_batches += 1
                        elapsed = time.time() - start_time
                        avg_per_batch = elapsed / completed_batches if completed_batches > 0 else 0.0
                        remaining = avg_per_batch * (total_batches - completed_batches)
                        print(
                            f"[term_guess_enrichment] completed batch {completed_batches}/{total_batches} "
                            f"({len(batch)} terms) | elapsed={self._format_seconds(elapsed)} | eta={self._format_seconds(remaining)}"
                        )
                        try:
                            anns = fut.result()
                            preview = anns[:2] if isinstance(anns, list) else []
                            if preview:
                                print(f"[term_guess_enrichment] preview guesses: {json.dumps(preview, ensure_ascii=False)[:500]}")
                            by_term = {}
                            for a in anns:
                                term = a.get("original_label")
                                if term:
                                    by_term[self._normalize_space(term)] = a
                            for t in batch:
                                guess_cache[t] = by_term.get(t, {
                                    "original_label": t,
                                    "guessed_aliases": [],
                                    "guessed_scientific_or_formal_names": [],
                                    "guessed_common_or_informal_names": [],
                                    "notes": ""
                                })
                        except Exception:
                            for t in batch:
                                guess_cache[t] = {
                                    "original_label": t,
                                    "guessed_aliases": [],
                                    "guessed_scientific_or_formal_names": [],
                                    "guessed_common_or_informal_names": [],
                                    "notes": ""
                                }
                        self._write_json(guess_cache, guess_cache_path)
            vocab_terms = terms[:]
            vocab_norm_to_originals = self._build_vocab_maps(vocab_terms)
            print(f"[term_grounding] grounding enrichments for {len(missing)} terms")
            start_time = time.time()
            for idx, t in enumerate(missing, start=1):
                if idx % 50 == 0 or idx == 1 or idx == len(missing):
                    elapsed = time.time() - start_time
                    avg_per_term = elapsed / idx if idx > 0 else 0.0
                    remaining = avg_per_term * (len(missing) - idx)
                    print(
                        f"[term_grounding] term {idx}/{len(missing)} | elapsed={self._format_seconds(elapsed)} | eta={self._format_seconds(remaining)}"
                    )
                base = base_annotations[t]
                guesses = guess_cache.get(t, {
                    "guessed_aliases": [],
                    "guessed_scientific_or_formal_names": [],
                    "guessed_common_or_informal_names": [],
                    "notes": ""
                })
                grounded_records = []
                surface_vars = self._direct_surface_variants(t)
                for sv in surface_vars:
                    if sv in vocab_norm_to_originals:
                        grounded_records.append({
                            "guess": sv,
                            "matched_vocab_term": vocab_norm_to_originals[sv][0],
                            "matched_normalized": sv,
                            "score": 999.0,
                            "components": {"exact": 1.0, "char3": 1.0, "token_jaccard": 1.0, "embedding_cosine": 1.0},
                            "method": "surface_exact",
                            "guess_origin_field": "surface_variant"
                        })
                raw_guess_items = []
                for field_name, guess_field in [
                    ("aliases", "guessed_aliases"),
                    ("scientific_or_formal_names", "guessed_scientific_or_formal_names"),
                    ("common_or_informal_names", "guessed_common_or_informal_names"),
                ]:
                    for guess in guesses.get(guess_field, []):
                        raw_guess_items.append((field_name, guess))
                seen_guess_norms = set()
                for origin_field, guess in raw_guess_items:
                    guess_norm = self._normalize_basic(guess)
                    if not guess_norm or guess_norm in seen_guess_norms:
                        continue
                    seen_guess_norms.add(guess_norm)
                    grounded = self._ground_guess_to_vocab(
                        guess=guess,
                        llm=llm,
                        term_embeddings=term_embeddings,
                        vocab_terms=vocab_terms,
                        vocab_norm_to_originals=vocab_norm_to_originals
                    )
                    if grounded is not None:
                        grounded["guess_origin_field"] = origin_field
                        grounded_records.append(grounded)
                merged = self._merge_grounded_enrichment(base, grounded_records, raw_guesses=guesses)
                merged["notes"] = guesses.get("notes") or ""
                cache[t] = merged
        else:
            for t in missing:
                cache[t] = base_annotations[t]
        self._write_json(cache, cache_path)
        return {t: cache[t] for t in terms}

    def _get_raw_guess_set(self, ann):
        raw = ann.get("raw_llm_guesses", {})
        vals = []
        vals.extend(raw.get("aliases", []))
        vals.extend(raw.get("scientific_or_formal_names", []))
        vals.extend(raw.get("common_or_informal_names", []))
        return set(self._normalize_basic(x) for x in vals if self._normalize_basic(x))

    def _best_raw_guess_bridge_score(self, raw_guesses, target_name_set):
        if not raw_guesses or not target_name_set:
            return 0.0
        best = 0.0
        for g in raw_guesses:
            gtoks = set(self._tokenize_label(g))
            for t in target_name_set:
                score = 0.6 * self._char_ngram_jaccard(g, t, n=3) + 0.4 * self._jaccard_set(gtoks, set(self._tokenize_label(t)))
                if score > best:
                    best = score
        return best

    def _extract_pair_features(self, pair, annotations):
        h = annotations[pair["head"]]
        t = annotations[pair["tail"]]
        head_original = pair["head"]
        tail_original = pair["tail"]
        head_stripped = self._prefix_strip_obsolete(head_original)
        tail_stripped = self._prefix_strip_obsolete(tail_original)
        head_tokens = self._list_to_lower_set(h.get("token_set", []))
        tail_tokens = self._list_to_lower_set(t.get("token_set", []))
        head_aliases = self._list_to_lower_set(h.get("aliases", []))
        tail_aliases = self._list_to_lower_set(t.get("aliases", []))
        head_canonical = self._list_to_lower_set(h.get("candidate_canonical_labels", []))
        tail_canonical = self._list_to_lower_set(t.get("candidate_canonical_labels", []))
        head_formal = self._list_to_lower_set(h.get("scientific_or_formal_names", []))
        tail_formal = self._list_to_lower_set(t.get("scientific_or_formal_names", []))
        head_common = self._list_to_lower_set(h.get("common_or_informal_names", []))
        tail_common = self._list_to_lower_set(t.get("common_or_informal_names", []))
        head_id = self._list_to_lower_set(h.get("identifier_like_tokens", []))
        tail_id = self._list_to_lower_set(t.get("identifier_like_tokens", []))
        head_parenthetical = self._list_to_lower_set(h.get("parenthetical_qualifiers", []))
        tail_parenthetical = self._list_to_lower_set(t.get("parenthetical_qualifiers", []))
        stripped_head_norm = self._normalize_basic(head_stripped)
        stripped_tail_norm = self._normalize_basic(tail_stripped)
        all_head_names = set().union(head_aliases, head_canonical, head_formal, head_common, {stripped_head_norm})
        all_tail_names = set().union(tail_aliases, tail_canonical, tail_formal, tail_common, {stripped_tail_norm})
        head_raw_guess_set = self._get_raw_guess_set(h)
        tail_raw_guess_set = self._get_raw_guess_set(t)
        contradiction_hits = []
        for a, b in self._contradiction_patterns():
            if re.search(a, head_original, flags=re.I) and re.search(b, tail_original, flags=re.I):
                contradiction_hits.append(f"{a}__{b}")
            elif re.search(a, tail_original, flags=re.I) and re.search(b, head_original, flags=re.I):
                contradiction_hits.append(f"{b}__{a}")
        if re.search(r"\bnot\s+", head_original, flags=re.I):
            stripped = re.sub(r"\bnot\s+", "", head_original, flags=re.I).strip().lower()
            if stripped == tail_original.strip().lower():
                contradiction_hits.append("not_x_vs_x")
        if re.search(r"\bnot\s+", tail_original, flags=re.I):
            stripped = re.sub(r"\bnot\s+", "", tail_original, flags=re.I).strip().lower()
            if stripped == head_original.strip().lower():
                contradiction_hits.append("x_vs_not_x")
        head_intervals = self._extract_numeric_intervals(head_original)
        tail_intervals = self._extract_numeric_intervals(tail_original)
        numeric_range_conflict = self._intervals_non_overlapping(head_intervals, tail_intervals)
        token_j = self._jaccard_set(head_tokens, tail_tokens)
        char3_j = self._char_ngram_jaccard(head_original, tail_original, n=3)
        norm_containment = self._contains_after_normalization(head_original, tail_original)
        norm_exact = stripped_head_norm == stripped_tail_norm
        all_name_overlap = len(all_head_names & all_tail_names) > 0
        canonical_overlap = len(head_canonical & tail_canonical) > 0
        alias_overlap = len(head_aliases & tail_aliases) > 0
        weak_lexical_bridge = (
            norm_containment
            or token_j >= 0.20
            or char3_j >= 0.25
            or all_name_overlap
        )
        strong_lexical_bridge = (
            norm_exact
            or canonical_overlap
            or alias_overlap
            or token_j >= 0.50
            or char3_j >= 0.50
        )
        head_has_formal = len(head_formal) > 0 or self._looks_binomial_like_text(head_original) or self._looks_binomial_like_text(head_stripped)
        tail_has_formal = len(tail_formal) > 0 or self._looks_binomial_like_text(tail_original) or self._looks_binomial_like_text(tail_stripped)
        head_has_common = len(head_common) > 0
        tail_has_common = len(tail_common) > 0
        head_has_identifier = len(head_id) > 0 or self._looks_identifier_like_text(head_original)
        tail_has_identifier = len(tail_id) > 0 or self._looks_identifier_like_text(tail_original)
        head_is_reference_like = head_has_identifier or head_has_formal
        tail_is_reference_like = tail_has_identifier or tail_has_formal
        naming_asymmetry = (
            ((head_has_common and tail_has_formal) or (head_has_formal and tail_has_common))
            or (head_has_identifier ^ tail_has_identifier)
        )
        naming_asymmetry_without_bridge = naming_asymmetry and (not weak_lexical_bridge)
        head_obsolete_tail_active = bool(h.get("is_obsolete", False)) and not bool(t.get("is_obsolete", False))
        tail_obsolete_head_active = bool(t.get("is_obsolete", False)) and not bool(h.get("is_obsolete", False))
        head_obsolete_tail_reference_like = head_obsolete_tail_active and tail_is_reference_like
        tail_obsolete_head_reference_like = tail_obsolete_head_active and head_is_reference_like
        raw_guess_overlap = len(head_raw_guess_set & tail_raw_guess_set) > 0
        raw_guess_to_canonical_overlap = (len(head_raw_guess_set & tail_canonical) > 0) or (len(tail_raw_guess_set & head_canonical) > 0)
        raw_guess_to_formal_overlap = (len(head_raw_guess_set & tail_formal) > 0) or (len(tail_raw_guess_set & head_formal) > 0)
        raw_guess_to_common_overlap = (len(head_raw_guess_set & tail_common) > 0) or (len(tail_raw_guess_set & head_common) > 0)
        head_guess_bridge = self._best_raw_guess_bridge_score(head_raw_guess_set, all_tail_names)
        tail_guess_bridge = self._best_raw_guess_bridge_score(tail_raw_guess_set, all_head_names)
        raw_guess_embedding_bridge_score = max(head_guess_bridge, tail_guess_bridge)
        raw_guess_embedding_bridge = raw_guess_embedding_bridge_score >= 0.55
        features = {
            "head_is_obsolete": bool(h.get("is_obsolete", False)),
            "tail_is_obsolete": bool(t.get("is_obsolete", False)),
            "exactly_one_side_obsolete": bool(h.get("is_obsolete", False)) ^ bool(t.get("is_obsolete", False)),
            "both_sides_obsolete": bool(h.get("is_obsolete", False)) and bool(t.get("is_obsolete", False)),
            "neither_side_obsolete": not bool(h.get("is_obsolete", False)) and not bool(t.get("is_obsolete", False)),
            "head_has_formal": head_has_formal,
            "tail_has_formal": tail_has_formal,
            "head_has_common": head_has_common,
            "tail_has_common": tail_has_common,
            "head_has_identifier": head_has_identifier,
            "tail_has_identifier": tail_has_identifier,
            "head_is_reference_like": head_is_reference_like,
            "tail_is_reference_like": tail_is_reference_like,
            "exactly_one_side_formal": head_has_formal ^ tail_has_formal,
            "both_sides_formal": head_has_formal and tail_has_formal,
            "exactly_one_side_common": head_has_common ^ tail_has_common,
            "both_sides_common": head_has_common and tail_has_common,
            "exactly_one_side_identifier": head_has_identifier ^ tail_has_identifier,
            "both_sides_identifier": head_has_identifier and tail_has_identifier,
            "normalized_exact_match": norm_exact,
            "normalized_containment": norm_containment,
            "token_jaccard": token_j,
            "char3_jaccard": char3_j,
            "canonical_overlap": canonical_overlap,
            "alias_overlap": alias_overlap,
            "token_overlap": len(head_tokens & tail_tokens) > 0,
            "parenthetical_overlap": len(head_parenthetical & tail_parenthetical) > 0,
            "all_name_overlap": all_name_overlap,
            "common_to_formal_overlap": len(head_common & tail_formal) > 0,
            "formal_to_common_overlap": len(head_formal & tail_common) > 0,
            "common_to_common_overlap": len(head_common & tail_common) > 0,
            "formal_to_formal_overlap": len(head_formal & tail_formal) > 0,
            "canonical_to_formal_overlap": len(head_canonical & tail_formal) > 0 or len(tail_canonical & head_formal) > 0,
            "canonical_to_common_overlap": len(head_canonical & tail_common) > 0 or len(tail_canonical & head_common) > 0,
            "head_obsolete_tail_active": head_obsolete_tail_active,
            "tail_obsolete_head_active": tail_obsolete_head_active,
            "head_obsolete_tail_reference_like": head_obsolete_tail_reference_like,
            "tail_obsolete_head_reference_like": tail_obsolete_head_reference_like,
            "head_formal_tail_common": head_has_formal and tail_has_common,
            "head_common_tail_formal": head_has_common and tail_has_formal,
            "head_identifier_tail_lexical": head_has_identifier and (len(tail_tokens) > 0),
            "tail_identifier_head_lexical": tail_has_identifier and (len(head_tokens) > 0),
            "has_contradiction_cue": len(contradiction_hits) > 0,
            "contradiction_hits": contradiction_hits,
            "numeric_range_conflict": numeric_range_conflict,
            "has_numeric_range_both": self._has_range_pattern(head_original) and self._has_range_pattern(tail_original),
            "weak_relatedness": (
                (len(head_tokens & tail_tokens) > 0)
                or norm_containment
                or (len(head_parenthetical & tail_parenthetical) > 0)
            ),
            "weak_lexical_bridge": weak_lexical_bridge,
            "strong_lexical_bridge": strong_lexical_bridge,
            "naming_asymmetry": naming_asymmetry,
            "naming_asymmetry_without_bridge": naming_asymmetry_without_bridge,
            "raw_guess_overlap": raw_guess_overlap,
            "raw_guess_to_canonical_overlap": raw_guess_to_canonical_overlap,
            "raw_guess_to_formal_overlap": raw_guess_to_formal_overlap,
            "raw_guess_to_common_overlap": raw_guess_to_common_overlap,
            "raw_guess_embedding_bridge": raw_guess_embedding_bridge,
            "raw_guess_embedding_bridge_score": raw_guess_embedding_bridge_score,
        }
        NON_REGISTRY_TRACE_FIELDS = {"contradiction_hits"}
        missing_in_registry = [
            k for k in features.keys()
            if k not in self._feature_registry and k not in NON_REGISTRY_TRACE_FIELDS
        ]
        if missing_in_registry:
            raise ValueError(f"Features missing from registry: {missing_in_registry}")
        return features

    def _regularize_schema(self, schema):
        schema = json.loads(json.dumps(schema))
        schema["supporting"] = [
            item for item in schema.get("supporting", [])
            if item["feature"] not in self._status_only_features
        ]
        if schema.get("specificity") == "high":
            req_any = schema.get("required_any", [])
            if not req_any:
                supporting_feats = [item["feature"] for item in schema.get("supporting", [])]
                bridge_feats = [
                    f for f in supporting_feats
                    if f in self._feature_registry and "bridge_candidate" in self._feature_registry[f]["tags"]
                ]
                if bridge_feats:
                    schema["required_any"] = sorted(set(bridge_feats))
                else:
                    schema["required_any"] = [
                        "strong_lexical_bridge",
                        "normalized_exact_match",
                        "canonical_overlap",
                        "all_name_overlap",
                        "raw_guess_overlap"
                    ]
        return schema

    def _build_schema_prompt_examples(self, train_pairs, relation, annotations):
        pos = [p for p in train_pairs if p["relation"] == relation]
        neg = [p for p in train_pairs if p["relation"] != relation]
        pos = self._sample_list(pos, self._relation_settings["max_train_examples_for_schema_prompt"])
        neg = self._sample_list(neg, self._relation_settings["max_train_examples_for_schema_prompt"])
        pos_examples = []
        for p in pos[:self._relation_settings["max_annotation_examples_for_schema_prompt"]]:
            feats = self._extract_pair_features(p, annotations)
            pos_examples.append({"pair": p, "features": feats})
        neg_examples = []
        for p in neg[:self._relation_settings["max_annotation_examples_for_schema_prompt"]]:
            feats = self._extract_pair_features(p, annotations)
            neg_examples.append({"pair": p, "features": feats})
        return pos_examples, neg_examples

    def _generate_relation_evidence_schema(self, llm, relation, strategy, pos_examples, neg_examples):
        prompt = f"""
You are designing a transferable evidence schema for one ontology relation.

Target relation:
{relation}

Relation strategy:
{json.dumps(strategy, indent=2)}

Available pairwise feature registry:
{json.dumps(self._registry_for_prompt(), indent=2)}

Positive examples with extracted features:
{json.dumps(pos_examples, indent=2)}

Contrastive negative examples with extracted features:
{json.dumps(neg_examples, indent=2)}

Task:
Choose a conservative, transferable evidence schema that uses the available pairwise features.

Important general principles:
- Prefer pairwise evidence over unary type evidence.
- Avoid dataset-specific lexical quirks.
- Avoid using "both sides look formal/common" as sufficient evidence.
- Distinguish:
  - required evidence
  - optional supporting evidence
  - blocking evidence
  - directionality
- Distinguish carefully between:
  (a) naming-style asymmetry, such as common-like vs formal-like labels, and
  (b) actual bridge evidence linking the two terms.
- The feature naming_asymmetry_without_bridge means the two sides differ in naming style
  but there is no lexical/name bridge between them.
- For high-specificity identity-like or mapping-like relations, naming_asymmetry_without_bridge
  is usually a blocking signal or should strongly disfavor the relation unless stronger bridge
  evidence is also present.
- Features tagged with type_compatibility should almost never be sufficient by themselves for a high-specificity relation.
- Prefer features tagged with bridge_candidate when deciding high-specificity mappings.
- Features tagged with guess_bridge can be useful soft bridge evidence but should not automatically dominate stronger grounded evidence.
- head_obsolete_tail_reference_like means an obsolete source points to an active reference-like target.
  This may be useful for replacement-like relations, but it should still not override strong negative evidence.
- For low-specificity associative relations, naming-style asymmetry alone should not be enough.
- Each supporting weight MUST be exactly one of: 1, 2, or 3.

Return valid JSON with exactly this structure:
{{
  "relation": "<relation>",
  "specificity": "high|medium|low",
  "directionality": "symmetric|directional_head_to_tail|directional_tail_to_head|unknown",
  "required_all": ["feature_name", "..."],
  "required_any": ["feature_name", "..."],
  "supporting": [
    {{"feature": "feature_name", "weight": 1}},
    {{"feature": "feature_name", "weight": 2}},
    {{"feature": "feature_name", "weight": 3}}
  ],
  "blocking": ["feature_name", "..."],
  "score_threshold": <integer>,
  "bad_proxies_to_avoid": ["...", "..."],
  "notes": "brief explanation"
}}
"""
        messages = [
            {"role": "system", "content": "You are an ontology evidence-schema induction engine. Return valid JSON only."},
            {"role": "user", "content": prompt}
        ]
        out = llm._relation_chat(messages, temperature=0)
        data = self._safe_json_loads(out["content"], default=None)
        if not data:
            raise ValueError(f"Failed to parse evidence schema for relation {relation}")
        return data

    def _validate_and_normalize_evidence_schema(self, schema):
        allowed_specificity = {"high", "medium", "low"}
        allowed_directionality = {
            "symmetric",
            "directional_head_to_tail",
            "directional_tail_to_head",
            "unknown"
        }
        schema = json.loads(json.dumps(schema))
        if schema.get("specificity") not in allowed_specificity:
            return None, "invalid specificity"
        if schema.get("directionality") not in allowed_directionality:
            return None, "invalid directionality"
        for k in ["required_all", "required_any", "blocking"]:
            vals = schema.get(k, [])
            if not isinstance(vals, list):
                return None, f"{k} must be a list"
            for feat in vals:
                if feat not in self._feature_catalog:
                    return None, f"invalid feature in {k}: {feat}"
        normalized_supporting = []
        for item in schema.get("supporting", []):
            feat = item.get("feature")
            w = item.get("weight")
            if feat not in self._feature_catalog:
                return None, f"invalid supporting feature: {feat}"
            try:
                w = int(round(float(w)))
            except Exception:
                return None, f"invalid supporting weight: {w}"
            w = max(1, min(3, w))
            normalized_supporting.append({
                "feature": feat,
                "weight": w
            })
        schema["supporting"] = normalized_supporting
        thr = schema.get("score_threshold")
        try:
            thr = int(round(float(thr)))
        except Exception:
            return None, "invalid score_threshold"
        thr = max(0, min(10, thr))
        schema["score_threshold"] = thr
        return schema, None

    def _generate_validated_evidence_schema(self, llm, relation, strategy, pos_examples, neg_examples):
        last_err = None
        for _attempt in range(self._relation_settings["max_schema_generation_retries"]):
            schema = self._generate_relation_evidence_schema(llm, relation, strategy, pos_examples, neg_examples)
            schema, err = self._validate_and_normalize_evidence_schema(schema)
            if schema is not None:
                return schema
            last_err = err
        raise ValueError(f"Could not generate valid evidence schema for relation {relation}: {last_err}")

    def _feature_value_truthy(self, features, feat):
        val = features.get(feat)
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            if feat in {"token_jaccard", "char3_jaccard", "raw_guess_embedding_bridge_score"}:
                return val > 0
            return val != 0
        if isinstance(val, list):
            return len(val) > 0
        return bool(val)

    def _evaluate_gates(self, schema, features):
        trace = {
            "required_all_failed": [],
            "required_any_satisfied": [],
            "required_any_failed": [],
            "blocking_triggered": [],
        }
        for feat in schema.get("blocking", []):
            if self._feature_value_truthy(features, feat):
                trace["blocking_triggered"].append(feat)
        if trace["blocking_triggered"]:
            return False, trace
        for feat in schema.get("required_all", []):
            if not self._feature_value_truthy(features, feat):
                trace["required_all_failed"].append(feat)
        if trace["required_all_failed"]:
            return False, trace
        req_any = schema.get("required_any", [])
        if req_any:
            any_ok = False
            for feat in req_any:
                if self._feature_value_truthy(features, feat):
                    trace["required_any_satisfied"].append(feat)
                    any_ok = True
            if not any_ok:
                trace["required_any_failed"] = req_any[:]
                return False, trace
        return True, trace

    def _symbolic_support_score(self, schema, features):
        score = 0.0
        triggered = []
        for item in schema.get("supporting", []):
            feat = item["feature"]
            weight = float(item["weight"])
            val = features.get(feat)
            if isinstance(val, bool):
                feat_score = 1.0 if val else 0.0
            elif feat in {"token_jaccard", "char3_jaccard", "raw_guess_embedding_bridge_score"}:
                feat_score = float(val)
            elif isinstance(val, (int, float)):
                feat_score = float(val)
            else:
                feat_score = 1.0 if self._feature_value_truthy(features, feat) else 0.0
            if feat_score > 0:
                contribution = weight * feat_score
                score += contribution
                triggered.append({
                    "feature": feat,
                    "family": self._feature_registry[feat]["family"],
                    "tags": self._feature_registry[feat]["tags"],
                    "value": float(feat_score),
                    "schema_weight": weight,
                    "contribution": contribution
                })
        return score, triggered

    def _numeric_feature_transform(self, feat_name, val):
        if isinstance(val, bool):
            return float(val)
        if feat_name in {"token_jaccard", "char3_jaccard", "raw_guess_embedding_bridge_score"}:
            return float(val)
        if isinstance(val, (int, float)):
            return float(val)
        return 0.0

    def _build_relation_training_matrix(self, examples, annotations, schema, target_relation):
        support_feats = [item["feature"] for item in schema.get("supporting", [])]
        X = []
        y = []
        meta = []
        for ex in examples:
            feats = self._extract_pair_features(ex, annotations)
            gate_ok, gate_trace = self._evaluate_gates(schema, feats)
            row = []
            for feat in support_feats:
                row.append(self._numeric_feature_transform(feat, feats.get(feat, 0)))
            X.append(row)
            y.append(1 if ex["relation"] == target_relation else 0)
            meta.append({
                "ID": ex["ID"],
                "gold": ex["relation"],
                "gate_ok": gate_ok,
                "gate_trace": gate_trace,
                "features": feats
            })
        X = np.array(X, dtype=np.float32) if X else np.zeros((0, len(support_feats)), dtype=np.float32)
        y = np.array(y, dtype=np.int32)
        return X, y, meta, support_feats

    def _fit_relation_model(self, train_examples, valid_examples, annotations, schema, relation):
        X_train, y_train, train_meta, support_feats = self._build_relation_training_matrix(train_examples, annotations, schema, relation)
        X_valid, y_valid, valid_meta, _ = self._build_relation_training_matrix(valid_examples, annotations, schema, relation)
        gate_ok_train = np.array([m["gate_ok"] for m in train_meta], dtype=bool)
        gate_ok_valid = np.array([m["gate_ok"] for m in valid_meta], dtype=bool)
        model_info = {
            "relation": relation,
            "support_features": support_feats,
            "coefficients": {},
            "intercept": 0.0,
            "threshold": 1.0,
            "used_logreg": False,
            "fallback_mode": "symbolic_schema_score"
        }
        X_fit = X_train[gate_ok_train]
        y_fit = y_train[gate_ok_train]
        if len(support_feats) == 0 or len(X_fit) == 0 or len(set(y_fit.tolist())) < 2:
            model_info["used_logreg"] = False
            model_info["threshold"] = float(schema.get("score_threshold", 1))
            return model_info
        clf = LogisticRegression(
            C=self._relation_settings["logreg_C"],
            max_iter=self._relation_settings["logreg_max_iter"],
            random_state=self._relation_settings["random_seed"]
        )
        clf.fit(X_fit, y_fit)
        model_info["used_logreg"] = True
        model_info["intercept"] = float(clf.intercept_[0])
        model_info["coefficients"] = {
            feat: float(coef)
            for feat, coef in zip(support_feats, clf.coef_[0])
        }
        valid_probs = np.zeros(len(y_valid), dtype=np.float32)
        if len(X_valid) > 0 and np.any(gate_ok_valid):
            valid_probs[gate_ok_valid] = clf.predict_proba(X_valid[gate_ok_valid])[:, 1]
        best_thresh = 0.5
        best_f1 = -1.0
        for thr in self._relation_settings["threshold_grid"]:
            y_pred = np.zeros(len(y_valid), dtype=np.int32)
            y_pred[(gate_ok_valid) & (valid_probs >= thr)] = 1
            _, _, f1, _ = precision_recall_fscore_support(
                y_valid, y_pred, average="binary", zero_division=0
            )
            if f1 > best_f1:
                best_f1 = f1
                best_thresh = thr
        best_thresh = max(best_thresh, self._relation_settings["min_probability_threshold"])
        model_info["threshold"] = float(best_thresh)
        return model_info

    def _fit_all_relation_models(self, train_examples, valid_examples, annotations, schemas, relations):
        models = {}
        print("[fit_relation_models] learning relation-specific weights")
        for idx, rel in enumerate(relations, start=1):
            print(f"[fit_relation_models] {idx}/{len(relations)}: {rel}")
            models[rel] = self._fit_relation_model(train_examples, valid_examples, annotations, schemas[rel], rel)
        return models

    def _evaluate_relation_with_model(self, schema, learned_model, features):
        gate_ok, gate_trace = self._evaluate_gates(schema, features)
        trace = {
            "relation": schema.get("relation"),
            "required_all_failed": gate_trace["required_all_failed"],
            "required_any_satisfied": gate_trace["required_any_satisfied"],
            "required_any_failed": gate_trace["required_any_failed"],
            "blocking_triggered": gate_trace["blocking_triggered"],
            "supporting_triggered": [],
            "symbolic_score": float("-inf") if not gate_ok else 0.0,
            "score": float("-inf") if not gate_ok else 0.0,
            "probability": 0.0,
            "passed": False,
            "directionality": schema.get("directionality"),
            "specificity": schema.get("specificity"),
            "threshold": learned_model.get("threshold", 1.0),
            "used_logreg": learned_model.get("used_logreg", False),
            "fallback_mode": learned_model.get("fallback_mode", None),
        }
        if not gate_ok:
            return trace
        symbolic_score, symbolic_triggered = self._symbolic_support_score(schema, features)
        trace["symbolic_score"] = symbolic_score
        if learned_model.get("used_logreg", False):
            support_feats = learned_model.get("support_features", [])
            x = np.array([
                self._numeric_feature_transform(f, features.get(f, 0))
                for f in support_feats
            ], dtype=np.float32)
            triggered = []
            for feat, val in zip(support_feats, x):
                if abs(float(val)) > 1e-12:
                    triggered.append({
                        "feature": feat,
                        "family": self._feature_registry[feat]["family"],
                        "tags": self._feature_registry[feat]["tags"],
                        "value": float(val),
                        "weight": float(learned_model.get("coefficients", {}).get(feat, 0.0))
                    })
            trace["supporting_triggered"] = triggered
            z = float(learned_model["intercept"])
            for feat, val in zip(support_feats, x):
                z += learned_model["coefficients"].get(feat, 0.0) * float(val)
            prob = 1.0 / (1.0 + math.exp(-z))
            trace["score"] = z
            trace["probability"] = prob
            trace["passed"] = prob >= learned_model["threshold"]
        else:
            trace["supporting_triggered"] = symbolic_triggered
            trace["score"] = symbolic_score
            trace["probability"] = 0.0
            trace["passed"] = symbolic_score >= float(schema.get("score_threshold", 1))
        return trace

    def _classify_pair_with_traces(self, pair, annotations, schemas, learned_models):
        features = self._extract_pair_features(pair, annotations)
        traces = {}
        passing = []
        for rel, schema in schemas.items():
            tr = self._evaluate_relation_with_model(schema, learned_models[rel], features)
            traces[rel] = tr
            if tr["passed"]:
                passing.append((rel, tr))
        if not passing:
            return "NO_RELATION", traces, features
        high_med = []
        low = []
        for rel, tr in passing:
            spec = schemas[rel].get("specificity", "medium")
            if spec in {"high", "medium"}:
                high_med.append((rel, tr))
            else:
                low.append((rel, tr))
        if high_med:
            high_med_sorted = sorted(
                high_med,
                key=lambda x: (
                    1 if x[1]["used_logreg"] else 0,
                    x[1]["probability"],
                    x[1]["score"],
                    self._specificity_priority.get(schemas[x[0]].get("specificity", "medium"), 2)
                ),
                reverse=True
            )
            pred = high_med_sorted[0][0]
            return pred, traces, features
        low_sorted = sorted(
            low,
            key=lambda x: (
                1 if x[1]["used_logreg"] else 0,
                x[1]["probability"],
                x[1]["score"]
            ),
            reverse=True
        )
        pred = low_sorted[0][0]
        return pred, traces, features

    def _evaluate_split(self, name, examples, annotations, schemas, learned_models, relations):
        y_true = []
        y_pred = []
        rows = []
        total = len(examples)
        start_time = time.time()
        for i, ex in enumerate(examples, start=1):
            if i % 200 == 0 or i == 1 or i == total:
                elapsed = time.time() - start_time
                avg = elapsed / i if i > 0 else 0.0
                eta = avg * (total - i)
                print(f"[evaluate:{name}] {i}/{total} | elapsed={self._format_seconds(elapsed)} | eta={self._format_seconds(eta)}")
            pred, traces, features = self._classify_pair_with_traces(ex, annotations, schemas, learned_models)
            y_true.append(ex["relation"])
            y_pred.append(pred)
            rows.append({
                "ID": ex["ID"],
                "head": ex["head"],
                "tail": ex["tail"],
                "gold": ex["relation"],
                "pred": pred,
                "features": features,
                "traces": traces
            })
        labels = relations + ["NO_RELATION"]
        p, r, f1, support = precision_recall_fscore_support(
            y_true, y_pred, labels=labels, zero_division=0
        )
        metrics = []
        for rel, pp, rr, ff, ss in zip(labels, p, r, f1, support):
            metrics.append({
                "relation": rel,
                "precision": float(pp),
                "recall": float(rr),
                "f1": float(ff),
                "support": int(ss)
            })
        report = classification_report(y_true, y_pred, labels=labels, zero_division=0, output_dict=True)
        return {
            "split": name,
            "metrics": metrics,
            "report": report,
            "rows": rows
        }

    def _sample_correct_incorrect(self, rows, relation, n=5):
        correct = [r for r in rows if r["gold"] == relation and r["pred"] == relation]
        incorrect = [r for r in rows if r["gold"] == relation and r["pred"] != relation]
        if len(correct) > n:
            correct = random.sample(correct, n)
        if len(incorrect) > n:
            incorrect = random.sample(incorrect, n)
        return correct, incorrect

    def _save_human_readable_summary(self, eval_result, relations, path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# Split: {eval_result['split']}\n\n")
            f.write("## Metrics\n\n")
            for m in eval_result["metrics"]:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
            f.write("\n## Examples by relation\n\n")
            for rel in relations + ["NO_RELATION"]:
                c, ic = self._sample_correct_incorrect(eval_result["rows"], rel)
                f.write(f"### Relation: {rel}\n")
                f.write("Correct samples:\n")
                for row in c:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.write("Incorrect samples:\n")
                for row in ic:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.write("\n")

    def _summarize_relation_errors(self, eval_result, relation):
        rows = eval_result["rows"]
        tp = [r for r in rows if r["gold"] == relation and r["pred"] == relation]
        fn = [r for r in rows if r["gold"] == relation and r["pred"] != relation]
        fp = [r for r in rows if r["gold"] != relation and r["pred"] == relation]
        return {
            "true_positives": self._sample_list(tp, self._relation_settings["max_correct_examples_per_relation_for_revision"]),
            "false_negatives": self._sample_list(fn, self._relation_settings["max_error_examples_per_relation_for_revision"]),
            "false_positives": self._sample_list(fp, self._relation_settings["max_error_examples_per_relation_for_revision"]),
        }

    def _summarize_feature_patterns(self, rows, relation):
        fp_rows = [r for r in rows if r["gold"] != relation and r["pred"] == relation]
        fn_rows = [r for r in rows if r["gold"] == relation and r["pred"] != relation]
        tp_rows = [r for r in rows if r["gold"] == relation and r["pred"] == relation]

        def count_active_feature_names(subrows):
            counter = Counter()
            for r in subrows:
                feats = r["features"]
                for fname, val in feats.items():
                    if fname == "contradiction_hits":
                        continue
                    active = False
                    if isinstance(val, bool):
                        active = val
                    elif isinstance(val, (int, float)):
                        active = val > 0
                    if active:
                        counter[fname] += 1
            return counter

        def count_triggered_support(subrows, relation_name):
            counter = Counter()
            for r in subrows:
                tr = r["traces"].get(relation_name, {})
                for item in tr.get("supporting_triggered", []):
                    fname = item["feature"]
                    counter[fname] += 1
            return counter
        summary = {
            "tp_active_features_top": count_active_feature_names(tp_rows).most_common(15),
            "fn_active_features_top": count_active_feature_names(fn_rows).most_common(15),
            "fp_active_features_top": count_active_feature_names(fp_rows).most_common(15),
            "tp_triggered_support_top": count_triggered_support(tp_rows, relation).most_common(15),
            "fn_triggered_support_top": count_triggered_support(fn_rows, relation).most_common(15),
            "fp_triggered_support_top": count_triggered_support(fp_rows, relation).most_common(15),
        }
        return summary

    def _relation_metric_lookup(self, eval_result):
        metrics = {}
        for m in eval_result["metrics"]:
            metrics[m["relation"]] = m
        return metrics

    def _generate_revised_schema(
        self, llm,
        relation,
        current_schema,
        relation_strategy,
        learned_model,
        valid_eval_result,
    ):
        metrics = self._relation_metric_lookup(valid_eval_result).get(relation, {})
        examples = self._summarize_relation_errors(valid_eval_result, relation)
        patterns = self._summarize_feature_patterns(valid_eval_result["rows"], relation)
        prompt = f"""
You are revising a transferable ontology relation evidence schema.

Target relation:
{relation}

Current relation strategy:
{json.dumps(relation_strategy, indent=2)}

Current schema:
{json.dumps(current_schema, indent=2)}

Current learned model:
{json.dumps(learned_model, indent=2)}

Feature registry:
{json.dumps(self._registry_for_prompt(), indent=2)}

Validation metrics for this relation:
{json.dumps(metrics, indent=2)}

Validation examples:
{json.dumps(examples, indent=2)}

Feature pattern summary:
{json.dumps(patterns, indent=2)}

Task:
Revise the evidence schema conservatively to improve validation behavior for this relation.

Important:
- Stay within the existing feature inventory.
- Do NOT invent new features.
- Prefer bridge_candidate features over pure type_compatibility features for high-specificity relations.
- Use blocker_candidate, contradiction, range, status, and directional features appropriately.
- Try to reduce the observed false positives and false negatives while preserving transferability.
- Be conservative: do not overfit to specific lexical tokens from this dataset.
- Keep the same JSON schema format as before.

Return valid JSON with exactly this structure:
{{
  "relation": "<relation>",
  "specificity": "high|medium|low",
  "directionality": "symmetric|directional_head_to_tail|directional_tail_to_head|unknown",
  "required_all": ["feature_name", "..."],
  "required_any": ["feature_name", "..."],
  "supporting": [
    {{"feature": "feature_name", "weight": 1}},
    {{"feature": "feature_name", "weight": 2}},
    {{"feature": "feature_name", "weight": 3}}
  ],
  "blocking": ["feature_name", "..."],
  "score_threshold": <integer>,
  "bad_proxies_to_avoid": ["...", "..."],
  "notes": "brief explanation"
}}
"""
        messages = [
            {"role": "system", "content": "You are an ontology schema revision engine. Return valid JSON only."},
            {"role": "user", "content": prompt}
        ]
        last_err = None
        for _attempt in range(self._relation_settings["max_revision_retries"]):
            out = llm._relation_chat(messages, temperature=0)
            data = self._safe_json_loads(out["content"], default=None)
            if not data:
                last_err = "could not parse JSON"
                continue
            data, err = self._validate_and_normalize_evidence_schema(data)
            if data is None:
                last_err = err
                continue
            data = self._regularize_schema(data)
            return data
        raise ValueError(f"Could not revise schema for {relation}: {last_err}")

    def _revise_all_schemas(
        self, llm,
        relations,
        schemas,
        relation_strategies,
        learned_models,
        valid_eval_result,
    ):
        revised = {}
        print("[schema_revision] revising schemas using validation errors")
        for idx, rel in enumerate(relations, start=1):
            print(f"[schema_revision] {idx}/{len(relations)}: {rel}")
            revised[rel] = self._generate_revised_schema(
                llm=llm,
                relation=rel,
                current_schema=schemas[rel],
                relation_strategy=relation_strategies[rel],
                learned_model=learned_models[rel],
                valid_eval_result=valid_eval_result,
            )
        return revised

    def _write_learned_models(self, learned_models, path):
        self._write_json(learned_models, path)

    def _train_relation_model(self):
        self._ensure_dirs()
        self._set_seed(self._relation_settings["random_seed"])
        llm = self
        print("Loading data...")
        types, relations, pairs = self._load_data()
        print(f"Loaded {len(types)} types, {len(relations)} relations, {len(pairs)} positive pairs")
        print("Splitting data...")
        train_pos, valid_pos, test_pos = self._stratified_relation_split(pairs, relations)
        print(f"Train positives: {len(train_pos)}")
        print(f"Valid positives: {len(valid_pos)}")
        print(f"Test positives: {len(test_pos)}")
        print("Generating negatives...")
        train_neg = self._generate_negative_examples(train_pos, pairs, self._relation_settings["negatives_per_positive_eval"])
        valid_neg = self._generate_negative_examples(valid_pos, pairs, self._relation_settings["negatives_per_positive_eval"])
        test_neg = self._generate_negative_examples(test_pos, pairs, self._relation_settings["negatives_per_positive_eval"])
        train_eval = train_pos + train_neg
        valid_eval = valid_pos + valid_neg
        test_eval = test_pos + test_neg
        all_terms = self._build_all_terms(pairs)
        print(f"Embedding {len(all_terms)} terms...")
        term_embeddings = self._embed_terms(llm, all_terms, cache_name="all_terms")
        print("Generating relation strategies...")
        relation_strategies = {}
        for idx, rel in enumerate(relations, start=1):
            print(f"[relation_strategy] {idx}/{len(relations)}: {rel}")
            pos_examples, neg_examples, rep_terms = self._build_relation_examples(train_pos, rel, term_embeddings)
            relation_strategies[rel] = self._generate_relation_strategy(llm, rel, pos_examples, neg_examples, rep_terms)
        self._write_json(relation_strategies, os.path.join(self._relation_settings["output_dir"], "relation_strategies.json"))
        print("Annotating terms with deterministic core + graded guesses + grounding...")
        annotations = self._annotate_terms_parallel(llm, all_terms, relation_strategies, term_embeddings)
        self._write_json(annotations, os.path.join(self._relation_settings["output_dir"], "term_annotations.json"))
        print("Generating relation evidence schemas...")
        schemas = {}
        for idx, rel in enumerate(relations, start=1):
            print(f"[relation_schema] {idx}/{len(relations)}: {rel}")
            pos_ex, neg_ex = self._build_schema_prompt_examples(train_pos, rel, annotations)
            schema = self._generate_validated_evidence_schema(
                llm,
                rel,
                relation_strategies[rel],
                pos_ex,
                neg_ex
            )
            schema = self._regularize_schema(schema)
            schemas[rel] = schema
        self._write_json(self._feature_registry, os.path.join(self._relation_settings["output_dir"], "feature_registry.json"))
        self._write_json(schemas, os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_initial.json"))
        print("Learning initial relation-specific weights and thresholds...")
        learned_models = self._fit_all_relation_models(train_eval, valid_eval, annotations, schemas, relations)
        self._write_learned_models(learned_models, os.path.join(self._relation_settings["output_dir"], "learned_relation_models_initial.json"))
        print("Evaluating initial validation...")
        valid_result_initial = self._evaluate_split("valid_initial", valid_eval, annotations, schemas, learned_models, relations)
        self._write_json(valid_result_initial, os.path.join(self._relation_settings["output_dir"], "valid_eval_initial.json"))
        final_schemas = schemas
        final_models = learned_models
        if self._relation_settings["enable_schema_revision_loop"]:
            print("Running schema revision loop...")
            revised_schemas = self._revise_all_schemas(
                llm=llm,
                relations=relations,
                schemas=schemas,
                relation_strategies=relation_strategies,
                learned_models=learned_models,
                valid_eval_result=valid_result_initial,
            )
            self._write_json(revised_schemas, os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_revised.json"))
            print("Learning revised relation-specific weights and thresholds...")
            revised_models = self._fit_all_relation_models(train_eval, valid_eval, annotations, revised_schemas, relations)
            self._write_learned_models(revised_models, os.path.join(self._relation_settings["output_dir"], "learned_relation_models_revised.json"))
            print("Evaluating revised validation...")
            valid_result_revised = self._evaluate_split("valid_revised", valid_eval, annotations, revised_schemas, revised_models, relations)
            self._write_json(valid_result_revised, os.path.join(self._relation_settings["output_dir"], "valid_eval_revised.json"))

            def macro_f1(res):
                vals = [m["f1"] for m in res["metrics"]]
                return float(sum(vals) / len(vals)) if vals else 0.0
            if macro_f1(valid_result_revised) >= macro_f1(valid_result_initial):
                print("[schema_revision] revised schemas selected")
                final_schemas = revised_schemas
                final_models = revised_models
            else:
                print("[schema_revision] initial schemas retained")
                final_schemas = schemas
                final_models = learned_models
        self._write_json(final_schemas, os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_final.json"))
        self._write_learned_models(final_models, os.path.join(self._relation_settings["output_dir"], "learned_relation_models_final.json"))
        print("Evaluating train...")
        train_result = self._evaluate_split("train", train_eval, annotations, final_schemas, final_models, relations)
        self._write_json(train_result, os.path.join(self._relation_settings["output_dir"], "train_eval.json"))
        self._save_human_readable_summary(train_result, relations, os.path.join(self._relation_settings["output_dir"], "train_summary.txt"))
        print("Evaluating valid...")
        valid_result = self._evaluate_split("valid", valid_eval, annotations, final_schemas, final_models, relations)
        self._write_json(valid_result, os.path.join(self._relation_settings["output_dir"], "valid_eval.json"))
        self._save_human_readable_summary(valid_result, relations, os.path.join(self._relation_settings["output_dir"], "valid_summary.txt"))
        print("Evaluating test...")
        test_result = self._evaluate_split("test", test_eval, annotations, final_schemas, final_models, relations)
        self._write_json(test_result, os.path.join(self._relation_settings["output_dir"], "test_eval.json"))
        self._save_human_readable_summary(test_result, relations, os.path.join(self._relation_settings["output_dir"], "test_summary.txt"))
        print("\nDone.")
        print("Outputs:")
        print(os.path.join(self._relation_settings["output_dir"], "relation_strategies.json"))
        print(os.path.join(self._relation_settings["output_dir"], "term_annotations.json"))
        print(os.path.join(self._relation_settings["output_dir"], "feature_registry.json"))
        print(os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_initial.json"))
        print(os.path.join(self._relation_settings["output_dir"], "learned_relation_models_initial.json"))
        print(os.path.join(self._relation_settings["output_dir"], "valid_eval_initial.json"))
        print(os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_revised.json"))
        print(os.path.join(self._relation_settings["output_dir"], "learned_relation_models_revised.json"))
        print(os.path.join(self._relation_settings["output_dir"], "valid_eval_revised.json"))
        print(os.path.join(self._relation_settings["output_dir"], "relation_evidence_schemas_final.json"))
        print(os.path.join(self._relation_settings["output_dir"], "learned_relation_models_final.json"))
        print(os.path.join(self._relation_settings["output_dir"], "train_eval.json"))
        print(os.path.join(self._relation_settings["output_dir"], "valid_eval.json"))
        print(os.path.join(self._relation_settings["output_dir"], "test_eval.json"))

    def _read_flat_string_list(self, path: str, name: str) -> List[str]:
        data = self._read_json(path)
        if not isinstance(data, list):
            raise ValueError(f"{name} must be a flat JSON list of strings: {path}")
        out = []
        seen = set()
        for i, x in enumerate(data):
            if not isinstance(x, str):
                raise ValueError(f"{name}[{i}] is not a string: {repr(x)}")
            s = self._normalize_space(x)
            if not s:
                continue
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def _load_schemas_and_models(
        self, model_dir: str,
        schemas_filename: str,
        models_filename: str,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        schemas_path = os.path.join(model_dir, schemas_filename)
        models_path = os.path.join(model_dir, models_filename)
        if not os.path.exists(schemas_path):
            raise FileNotFoundError(f"Schema file not found: {schemas_path}")
        if not os.path.exists(models_path):
            raise FileNotFoundError(f"Learned model file not found: {models_path}")
        schemas = self._read_json(schemas_path)
        learned_models = self._read_json(models_path)
        if not isinstance(schemas, dict):
            raise ValueError(f"Schemas file must contain a JSON object: {schemas_path}")
        if not isinstance(learned_models, dict):
            raise ValueError(f"Models file must contain a JSON object: {models_path}")
        return schemas, learned_models

    def _load_trained_annotations(self, model_dir: str, annotations_filename: str) -> Dict[str, Any]:
        path = os.path.join(model_dir, annotations_filename)
        if not os.path.exists(path):
            print(f"[annotations] trained annotation file not found: {path}")
            return {}
        anns = self._read_json(path)
        if not isinstance(anns, dict):
            raise ValueError(f"Annotation file must contain a JSON object: {path}")
        print(f"[annotations] loaded {len(anns)} trained annotations from {path}")
        return anns

    def _validate_requested_relations(
        self, requested_relations: List[str],
        schemas: Dict[str, Any],
        learned_models: Dict[str, Any],
    ) -> List[str]:
        missing_from_schemas = [r for r in requested_relations if r not in schemas]
        missing_from_models = [r for r in requested_relations if r not in learned_models]
        if missing_from_schemas:
            raise ValueError(
                "Requested relations missing from trained schemas:\n"
                + json.dumps(missing_from_schemas, indent=2)
            )
        if missing_from_models:
            raise ValueError(
                "Requested relations missing from learned models:\n"
                + json.dumps(missing_from_models, indent=2)
            )
        return requested_relations

    def _annotation_cache_path(self, cache_dir: str) -> str:
        return os.path.join(cache_dir, "inference_annotations.json")

    def _build_annotations_for_entities(
        self, entities: List[str],
        trained_annotations: Dict[str, Any],
        annotation_mode: str,
        cache_dir: str,
        force_reannotate: bool = False,
    ) -> Dict[str, Any]:
        """
    Every entity gets an annotation.

    annotation_mode:
      deterministic:
        Use trained annotation if available, otherwise deterministic annotation.

      llm:
        Use the same enrichment/grounding pipeline as training for all missing
        entities. Existing inference cache is reused unless force_reannotate
        is set.
    """
        os.makedirs(cache_dir, exist_ok=True)
        inf_cache_path = self._annotation_cache_path(cache_dir)
        inference_cache = {}
        if os.path.exists(inf_cache_path) and not force_reannotate:
            inference_cache = self._read_json(inf_cache_path)
            if not isinstance(inference_cache, dict):
                inference_cache = {}
            print(f"[annotations] loaded {len(inference_cache)} cached inference annotations")
        if annotation_mode == "deterministic":
            annotations = {}
            n_trained = 0
            n_cached = 0
            n_det = 0
            for ent in entities:
                if ent in inference_cache:
                    annotations[ent] = inference_cache[ent]
                    n_cached += 1
                elif ent in trained_annotations:
                    annotations[ent] = trained_annotations[ent]
                    n_trained += 1
                else:
                    annotations[ent] = self._deterministic_term_annotation(ent)
                    n_det += 1
            self._write_json(annotations, inf_cache_path)
            print(
                "[annotations] deterministic mode complete | "
                f"cached={n_cached}, trained={n_trained}, new_deterministic={n_det}"
            )
            return annotations
        if annotation_mode != "llm":
            raise ValueError(f"Unsupported annotation mode: {annotation_mode}")
        missing = [ent for ent in entities if ent not in inference_cache]
        if not missing:
            print("[annotations] all entities found in inference annotation cache")
            return {ent: inference_cache[ent] for ent in entities}
        print(f"[annotations] LLM mode: annotating {len(missing)} missing entities")
        self._relation_settings["cache_dir"] = cache_dir
        os.makedirs(self._relation_settings["cache_dir"], exist_ok=True)
        llm = self
        print(f"[annotations] embedding {len(entities)} total entities")
        term_embeddings = self._embed_terms(llm, entities, cache_name="inference_entities")
        inferred_annotations = self._annotate_terms_parallel(
            llm=llm,
            terms=entities,
            relation_strategies={},
            term_embeddings=term_embeddings,
        )
        annotations = {}
        for ent in entities:
            if ent in inferred_annotations:
                annotations[ent] = inferred_annotations[ent]
            elif ent in inference_cache:
                annotations[ent] = inference_cache[ent]
            elif ent in trained_annotations:
                annotations[ent] = trained_annotations[ent]
            else:
                annotations[ent] = self._deterministic_term_annotation(ent)
        self._write_json(annotations, inf_cache_path)
        print(f"[annotations] wrote inference annotations to {inf_cache_path}")
        return annotations

    def _as_norm_set(self, values: Any) -> Set[str]:
        if values is None:
            return set()
        if not isinstance(values, list):
            values = [values]
        return {self._normalize_basic(str(v)) for v in values if self._normalize_basic(str(v))}

    def _raw_guess_set(self, ann: Dict[str, Any]) -> Set[str]:
        raw = ann.get("raw_llm_guesses", {}) or {}
        vals = set()
        vals.update(self._as_norm_set(raw.get("aliases", [])))
        vals.update(self._as_norm_set(raw.get("scientific_or_formal_names", [])))
        vals.update(self._as_norm_set(raw.get("common_or_informal_names", [])))
        return vals

    def _compiled_term_record(self, term: str, ann: Dict[str, Any]) -> Dict[str, Any]:
        stripped_norm = self._normalize_basic(self._prefix_strip_obsolete(term))
        canonical = self._as_norm_set(ann.get("candidate_canonical_labels", []))
        aliases = self._as_norm_set(ann.get("aliases", []))
        formal = self._as_norm_set(ann.get("scientific_or_formal_names", []))
        common = self._as_norm_set(ann.get("common_or_informal_names", []))
        tokens = self._as_norm_set(ann.get("token_set", []))
        parenthetical = self._as_norm_set(ann.get("parenthetical_qualifiers", []))
        raw = self._raw_guess_set(ann)
        all_names = set()
        all_names.update(canonical)
        all_names.update(aliases)
        all_names.update(formal)
        all_names.update(common)
        all_names.add(stripped_norm)
        is_obsolete = bool(ann.get("is_obsolete", False))
        has_formal = len(formal) > 0
        has_identifier = len(self._as_norm_set(ann.get("identifier_like_tokens", []))) > 0
        is_reference_like = has_formal or has_identifier
        return {
            "stripped": {stripped_norm},
            "canonical": canonical,
            "aliases": aliases,
            "formal": formal,
            "common": common,
            "tokens": tokens,
            "parenthetical": parenthetical,
            "raw": raw,
            "all_names": all_names,
            "is_obsolete": is_obsolete,
            "is_active": not is_obsolete,
            "is_reference_like": is_reference_like,
        }

    def _add_index_values(self, index: Dict[str, Set[int]], values: Set[str], idx: int) -> None:
        for v in values:
            if v:
                index[v].add(idx)

    def _build_indexes(
        self, entities: List[str],
        annotations: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Set[int]]], Dict[str, Set[int]]]:
        print("[indexes] compiling annotations and building inverted indexes")
        compiled = []
        indexes = {
            "stripped": defaultdict(set),
            "canonical": defaultdict(set),
            "aliases": defaultdict(set),
            "formal": defaultdict(set),
            "common": defaultdict(set),
            "tokens": defaultdict(set),
            "parenthetical": defaultdict(set),
            "raw": defaultdict(set),
            "all_names": defaultdict(set),
        }
        groups = {
            "obsolete": set(),
            "active": set(),
            "reference_like": set(),
            "non_reference_like": set(),
        }
        for idx, ent in enumerate(entities):
            ann = annotations[ent]
            rec = self._compiled_term_record(ent, ann)
            compiled.append(rec)
            for field in indexes.keys():
                self._add_index_values(indexes[field], rec[field], idx)
            if rec["is_obsolete"]:
                groups["obsolete"].add(idx)
            else:
                groups["active"].add(idx)
            if rec["is_reference_like"]:
                groups["reference_like"].add(idx)
            else:
                groups["non_reference_like"].add(idx)
        print("[indexes] done")
        print(f"[indexes] obsolete={len(groups['obsolete'])}, active={len(groups['active'])}")
        return compiled, indexes, groups

    def _ordered_pairs_from_same_bucket(
        self, index: Dict[str, Set[int]],
        include_self: bool = False,
        max_bucket_size: Optional[int] = None,
    ) -> Iterable[Tuple[int, int]]:
        for _value, ents_set in index.items():
            n = len(ents_set)
            if n == 0:
                continue
            if max_bucket_size is not None and n > max_bucket_size:
                continue
            ents = list(ents_set)
            for h in ents:
                for t in ents:
                    if not include_self and h == t:
                        continue
                    yield h, t

    def _ordered_pairs_from_cross_indexes(
        self, left_index: Dict[str, Set[int]],
        right_index: Dict[str, Set[int]],
        include_self: bool = False,
        max_bucket_product: Optional[int] = None,
    ) -> Iterable[Tuple[int, int]]:
        shared_values = set(left_index.keys()) & set(right_index.keys())
        for value in shared_values:
            left = list(left_index[value])
            right = list(right_index[value])
            if max_bucket_product is not None and len(left) * len(right) > max_bucket_product:
                continue
            for h in left:
                for t in right:
                    if not include_self and h == t:
                        continue
                    yield h, t

    def _ordered_pairs_from_groups(
        self, left: Set[int],
        right: Set[int],
        include_self: bool = False,
    ) -> Iterable[Tuple[int, int]]:
        for h in left:
            for t in right:
                if not include_self and h == t:
                    continue
                yield h, t

    def _all_ordered_pairs(
        self, n: int,
        include_self: bool = False,
    ) -> Iterable[Tuple[int, int]]:
        for h in range(n):
            for t in range(n):
                if not include_self and h == t:
                    continue
                yield h, t

    def _candidate_pairs_for_feature(
        self, feature: str,
        indexes: Dict[str, Dict[str, Set[int]]],
        groups: Dict[str, Set[int]],
        include_self: bool,
        max_token_bucket_size: Optional[int],
        max_cross_bucket_product: Optional[int],
    ) -> Iterable[Tuple[int, int]]:
        if feature == "normalized_exact_match":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["stripped"],
                include_self=include_self,
            )
        elif feature == "canonical_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["canonical"],
                include_self=include_self,
            )
        elif feature == "alias_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["aliases"],
                include_self=include_self,
            )
        elif feature == "all_name_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["all_names"],
                include_self=include_self,
            )
        elif feature == "common_to_formal_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["common"],
                indexes["formal"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "formal_to_common_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["formal"],
                indexes["common"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "common_to_common_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["common"],
                include_self=include_self,
            )
        elif feature == "formal_to_formal_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["formal"],
                include_self=include_self,
            )
        elif feature == "canonical_to_formal_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["canonical"],
                indexes["formal"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["formal"],
                indexes["canonical"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "canonical_to_common_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["canonical"],
                indexes["common"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["common"],
                indexes["canonical"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "raw_guess_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["raw"],
                include_self=include_self,
            )
        elif feature == "raw_guess_to_canonical_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["raw"],
                indexes["canonical"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["canonical"],
                indexes["raw"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "raw_guess_to_formal_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["raw"],
                indexes["formal"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["formal"],
                indexes["raw"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "raw_guess_to_common_overlap":
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["raw"],
                indexes["common"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
            yield from self._ordered_pairs_from_cross_indexes(
                indexes["common"],
                indexes["raw"],
                include_self=include_self,
                max_bucket_product=max_cross_bucket_product,
            )
        elif feature == "token_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["tokens"],
                include_self=include_self,
                max_bucket_size=max_token_bucket_size,
            )
        elif feature == "parenthetical_overlap":
            yield from self._ordered_pairs_from_same_bucket(
                indexes["parenthetical"],
                include_self=include_self,
            )
        elif feature == "head_obsolete_tail_active":
            yield from self._ordered_pairs_from_groups(
                groups["obsolete"],
                groups["active"],
                include_self=include_self,
            )
        elif feature == "tail_obsolete_head_active":
            yield from self._ordered_pairs_from_groups(
                groups["active"],
                groups["obsolete"],
                include_self=include_self,
            )
        elif feature == "head_obsolete_tail_reference_like":
            yield from self._ordered_pairs_from_groups(
                groups["obsolete"],
                groups["active"] & groups["reference_like"],
                include_self=include_self,
            )
        elif feature == "tail_obsolete_head_reference_like":
            yield from self._ordered_pairs_from_groups(
                groups["active"] & groups["reference_like"],
                groups["obsolete"],
                include_self=include_self,
            )
        elif feature == "exactly_one_side_obsolete":
            yield from self._ordered_pairs_from_groups(
                groups["obsolete"],
                groups["active"],
                include_self=include_self,
            )
            yield from self._ordered_pairs_from_groups(
                groups["active"],
                groups["obsolete"],
                include_self=include_self,
            )
        elif feature == "both_sides_obsolete":
            yield from self._ordered_pairs_from_groups(
                groups["obsolete"],
                groups["obsolete"],
                include_self=include_self,
            )
        elif feature == "neither_side_obsolete":
            yield from self._ordered_pairs_from_groups(
                groups["active"],
                groups["active"],
                include_self=include_self,
            )
        else:
            return

    def _choose_candidate_strategy_for_relation(
        self, relation: str,
        schema: Dict[str, Any],
        pruning_mode: str,
    ) -> Tuple[str, List[str], bool]:
        """
    Returns:
      strategy_name:
        one of "required_all_index", "required_any_index", "heuristic", "all_pairs"

      feature_sources:
        list of feature names to use as candidate generators

      complete:
        True if candidate generation is complete with respect to schema gates,
        False if heuristic.
    """
        required_all = schema.get("required_all", []) or []
        required_any = schema.get("required_any", []) or []
        indexable_required_all = [
            f for f in required_all
            if f in self._exact_indexable_features
        ]
        if indexable_required_all:
            return "required_all_index", [indexable_required_all[0]], True
        if required_any:
            all_req_any_indexable = all(f in self._exact_indexable_features for f in required_any)
            if all_req_any_indexable:
                return "required_any_index", list(required_any), True
            if pruning_mode == "strict":
                return "all_pairs", [], True
            heuristic_sources = [
                f for f in required_any
                if f in self._exact_indexable_features
            ]
            if not heuristic_sources:
                heuristic_sources = self._heuristic_broad_features[:]
            return "heuristic", heuristic_sources, False
        if pruning_mode == "strict":
            return "all_pairs", [], True
        return "heuristic", self._heuristic_broad_features[:], False

    def _relation_candidate_pair_iterator(
        self, relation: str,
        schema: Dict[str, Any],
        num_entities: int,
        indexes: Dict[str, Dict[str, Set[int]]],
        groups: Dict[str, Set[int]],
        include_self: bool,
        pruning_mode: str,
        max_token_bucket_size: Optional[int],
        max_cross_bucket_product: Optional[int],
    ) -> Tuple[str, bool, Iterable[Tuple[int, int]]]:
        strategy_name, feature_sources, complete = self._choose_candidate_strategy_for_relation(
            relation=relation,
            schema=schema,
            pruning_mode=pruning_mode,
        )
        if strategy_name == "all_pairs":
            return strategy_name, complete, self._all_ordered_pairs(
                num_entities,
                include_self=include_self,
            )

        def gen() -> Iterable[Tuple[int, int]]:
            seen = set()
            for feature in feature_sources:
                for h, t in self._candidate_pairs_for_feature(
                    feature=feature,
                    indexes=indexes,
                    groups=groups,
                    include_self=include_self,
                    max_token_bucket_size=max_token_bucket_size,
                    max_cross_bucket_product=max_cross_bucket_product,
                ):
                    key = (h, t)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield h, t
        return strategy_name, complete, gen()

    def _write_jsonl_row(self, f, row: Dict[str, Any]) -> None:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _make_output_row(
        self, head: str,
        tail: str,
        relation: str,
        trace: Dict[str, Any],
        features: Optional[Dict[str, Any]] = None,
        include_features: bool = False,
        include_trace: bool = False,
    ) -> Dict[str, Any]:
        row = {
            "head": head,
            "tail": tail,
            "relation": relation,
            "score": float(trace.get("score", 0.0)),
            "probability": float(trace.get("probability", 0.0)),
            "used_logreg": bool(trace.get("used_logreg", False)),
            "specificity": trace.get("specificity"),
            "directionality": trace.get("directionality"),
            "threshold": trace.get("threshold"),
            "required_any_satisfied": trace.get("required_any_satisfied", []),
            "supporting_triggered": trace.get("supporting_triggered", []),
        }
        if include_features and features is not None:
            row["features"] = features
        if include_trace:
            row["trace"] = trace
        return row

    def _classify_pair_for_relation(
        self, h_idx: int,
        t_idx: int,
        entities: List[str],
        annotations: Dict[str, Any],
        relation: str,
        schema: Dict[str, Any],
        learned_model: Dict[str, Any],
        include_features: bool,
        include_trace: bool,
        min_probability: Optional[float],
        min_score: Optional[float],
    ) -> Optional[Dict[str, Any]]:
        h = entities[h_idx]
        t = entities[t_idx]
        pair = {
            "ID": f"INFER_{h_idx}_{t_idx}",
            "head": h,
            "tail": t,
            "relation": "UNKNOWN",
        }
        features = self._extract_pair_features(pair, annotations)
        trace = self._evaluate_relation_with_model(
            schema=schema,
            learned_model=learned_model,
            features=features,
        )
        if not trace.get("passed", False):
            return None
        prob = float(trace.get("probability", 0.0))
        score = float(trace.get("score", 0.0))
        if min_probability is not None and trace.get("used_logreg", False):
            if prob < min_probability:
                return None
        if min_score is not None:
            if score < min_score:
                return None
        return self._make_output_row(
            head=h,
            tail=t,
            relation=relation,
            trace=trace,
            features=features,
            include_features=include_features,
            include_trace=include_trace,
        )

    def _chunked_iterable(
        self, it: Iterable[Tuple[int, int]],
        batch_size: int,
        max_items: Optional[int] = None,
    ) -> Iterable[List[Tuple[int, int]]]:
        batch = []
        count = 0
        for item in it:
            if max_items is not None and count >= max_items:
                break
            batch.append(item)
            count += 1
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch

    def _estimate_all_pair_count(self, n: int, include_self: bool) -> int:
        if include_self:
            return n * n
        return n * max(0, n - 1)

    def _classify_relation_sequential(
        self, relation: str,
        pair_iter: Iterable[Tuple[int, int]],
        entities: List[str],
        annotations: Dict[str, Any],
        schema: Dict[str, Any],
        learned_model: Dict[str, Any],
        out_f,
        include_features: bool,
        include_trace: bool,
        min_probability: Optional[float],
        min_score: Optional[float],
        progress_every: int,
        max_pairs: Optional[int],
    ) -> Tuple[int, int]:
        evaluated = 0
        emitted = 0
        start = time.time()
        for h_idx, t_idx in pair_iter:
            if max_pairs is not None and evaluated >= max_pairs:
                break
            evaluated += 1
            row = self._classify_pair_for_relation(
                h_idx=h_idx,
                t_idx=t_idx,
                entities=entities,
                annotations=annotations,
                relation=relation,
                schema=schema,
                learned_model=learned_model,
                include_features=include_features,
                include_trace=include_trace,
                min_probability=min_probability,
                min_score=min_score,
            )
            if row is not None:
                self._write_jsonl_row(out_f, row)
                emitted += 1
            if evaluated == 1 or evaluated % progress_every == 0:
                elapsed = time.time() - start
                print(
                    f"[apply:{relation}] evaluated={evaluated} emitted={emitted} "
                    f"elapsed={self._format_seconds(elapsed)}"
                )
        return evaluated, emitted

    def _classify_relation_parallel(
        self, relation: str,
        pair_iter: Iterable[Tuple[int, int]],
        entities: List[str],
        annotations: Dict[str, Any],
        schema: Dict[str, Any],
        learned_model: Dict[str, Any],
        out_f,
        include_features: bool,
        include_trace: bool,
        min_probability: Optional[float],
        min_score: Optional[float],
        progress_every: int,
        max_pairs: Optional[int],
        workers: int,
        batch_size: int,
    ) -> Tuple[int, int]:
        evaluated = 0
        emitted = 0
        start = time.time()
        batch_iter = self._chunked_iterable(
            pair_iter,
            batch_size=batch_size,
            max_items=max_pairs,
        )
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=ELLMoPipelineLearner._start_worker_process,
            initargs=(
                self,
                entities,
                annotations,
                relation,
                schema,
                learned_model,
                include_features,
                include_trace,
                min_probability,
                min_score,
            ),
        ) as ex:
            for rows in ex.map(ELLMoPipelineLearner._classify_batch_in_worker, batch_iter, chunksize=1):
                for row in rows:
                    self._write_jsonl_row(out_f, row)
                    emitted += 1
                evaluated += batch_size
                if evaluated == batch_size or evaluated % progress_every < batch_size:
                    elapsed = time.time() - start
                    print(
                        f"[apply:{relation}] evaluated≈{evaluated} emitted={emitted} "
                        f"elapsed={self._format_seconds(elapsed)}"
                    )
        if max_pairs is not None:
            evaluated = min(evaluated, max_pairs)
        return evaluated, emitted

    def _relation_api(self) -> Any:
        """Return the API client, created on first use."""
        if self._relation_api_client is None:
            self._relation_api_client = OpenAI(base_url=self._relation_settings["base_url"],
                                               timeout=self._relation_settings["timeout"],
                                               api_key=self._relation_settings["api_key"])
        return self._relation_api_client

    def _relation_chat(self, messages, temperature=0, enable_thinking_override=None):
        enable_thinking = self._relation_settings["enable_thinking"] if enable_thinking_override is None else enable_thinking_override
        extra_body = None if enable_thinking is None else {
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
            "skip_special_tokens": False
        }
        completion = self._relation_api().chat.completions.create(
            model=self._relation_settings["chat_model"],
            messages=messages,
            temperature=temperature,
            extra_body=extra_body,
        )
        msg = completion.choices[0].message
        reasoning = getattr(msg, "reasoning", None)
        content = msg.content
        return {"content": content, "reasoning": reasoning}

    def _relation_chat_json_schema(self, messages, schema, temperature=0, enable_thinking_override=None):
        enable_thinking = self._relation_settings["enable_thinking"] if enable_thinking_override is None else enable_thinking_override
        extra_body = None if enable_thinking is None else {
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
            "skip_special_tokens": False
        }
        completion = self._relation_api().chat.completions.create(
            model=self._relation_settings["chat_model"],
            messages=messages,
            temperature=temperature,
            extra_body=extra_body,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "structured-output",
                    "schema": schema
                },
            },
        )
        msg = completion.choices[0].message
        reasoning = getattr(msg, "reasoning", None)
        content = msg.content
        return {"content": content, "reasoning": reasoning}

    def _relation_embed(self, texts):
        response = self._relation_api().embeddings.create(
            model=self._relation_settings["embedding_model"],
            input=texts
        )
        return [np.array(d.embedding, dtype=np.float32) for d in response.data]

    @staticmethod
    def _start_worker_process(model, entities, annotations, relation, schema, learned_model, include_features,
                              include_trace, min_probability, min_score) -> None:
        """Keep the classification inputs in a worker process (state of that process only)."""
        ELLMoPipelineLearner._worker_inputs = {
            "model": model, "entities": entities, "annotations": annotations, "relation": relation,
            "schema": schema, "learned_model": learned_model, "include_features": include_features,
            "include_trace": include_trace, "min_probability": min_probability, "min_score": min_score,
        }

    @staticmethod
    def _classify_batch_in_worker(batch: List[Tuple[int, int]]) -> List[Dict[str, Any]]:
        """Classify a batch of pairs in a worker process."""
        inputs = ELLMoPipelineLearner._worker_inputs
        rows = []
        for h_idx, t_idx in batch:
            row = inputs["model"]._classify_pair_for_relation(
                h_idx=h_idx,
                t_idx=t_idx,
                entities=inputs["entities"],
                annotations=inputs["annotations"],
                relation=inputs["relation"],
                schema=inputs["schema"],
                learned_model=inputs["learned_model"],
                include_features=inputs["include_features"],
                include_trace=inputs["include_trace"],
                min_probability=inputs["min_probability"],
                min_score=inputs["min_score"],
            )
            if row is not None:
                rows.append(row)
        return rows

    def _apply_relation_model(
        self,
        entities: List[str],
        requested_relations: List[str],
        model_dir: str,
        out: str,
        schemas_file: str = "relation_evidence_schemas_final.json",
        models_file: str = "learned_relation_models_final.json",
        annotations_file: str = "term_annotations.json",
        annotation_mode: str = "llm",
        cache_dir: str = "./cache_relation_pipeline_apply",
        force_reannotate: bool = False,
        pruning_mode: str = "strict",
        include_self: bool = False,
        include_features: bool = False,
        include_trace: bool = False,
        min_probability: Optional[float] = None,
        min_score: Optional[float] = None,
        workers: int = 1,
        batch_size: int = 2000,
        progress_every: int = 100000,
        max_pairs_per_relation: Optional[int] = None,
        max_token_bucket_size: int = 2000,
        max_cross_bucket_product: int = 500000,
    ) -> None:
        """Classify the pairs of ``entities`` for each relation and write the rows to ``out`` (JSON lines)."""
        seen, entity_list = set(), []
        for i, x in enumerate(entities):
            if not isinstance(x, str):
                raise ValueError(f"entities[{i}] is not a string: {repr(x)}")
            s = self._normalize_space(x)
            if s and s not in seen:
                seen.add(s)
                entity_list.append(s)
        entities = entity_list
        seen, relation_list = set(), []
        for x in requested_relations:
            s = self._normalize_space(str(x))
            if s and s not in seen:
                seen.add(s)
                relation_list.append(s)
        schemas, learned_models = self._load_schemas_and_models(
            model_dir=model_dir,
            schemas_filename=schemas_file,
            models_filename=models_file,
        )
        candidate_relations = self._validate_requested_relations(
            requested_relations=relation_list,
            schemas=schemas,
            learned_models=learned_models,
        )
        trained_annotations = self._load_trained_annotations(
            model_dir=model_dir,
            annotations_filename=annotations_file,
        )
        annotations = self._build_annotations_for_entities(
            entities=entities,
            trained_annotations=trained_annotations,
            annotation_mode=annotation_mode,
            cache_dir=cache_dir,
            force_reannotate=force_reannotate,
        )
        compiled, indexes, groups = self._build_indexes(
            entities=entities,
            annotations=annotations,
        )
        del compiled
        max_token_bucket_size = None if max_token_bucket_size == 0 else max_token_bucket_size
        max_cross_bucket_product = None if max_cross_bucket_product == 0 else max_cross_bucket_product
        n = len(entities)
        all_pair_count = self._estimate_all_pair_count(n, include_self)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        total_evaluated = 0
        total_emitted = 0
        global_start = time.time()
        with open(out, "w", encoding="utf-8") as out_f:
            for rel_idx, relation in enumerate(candidate_relations, start=1):
                schema = schemas[relation]
                learned_model = learned_models[relation]
                strategy_name, complete, pair_iter = self._relation_candidate_pair_iterator(
                    relation=relation,
                    schema=schema,
                    num_entities=n,
                    indexes=indexes,
                    groups=groups,
                    include_self=include_self,
                    pruning_mode=pruning_mode,
                    max_token_bucket_size=max_token_bucket_size,
                    max_cross_bucket_product=max_cross_bucket_product,
                )
                print(
                    f"\n[relation {rel_idx}/{len(candidate_relations)}] {relation} | "
                    f"candidate_strategy={strategy_name} | complete={complete}"
                )
                if not complete:
                    print(f"[relation:{relation}] WARNING: heuristic pruning is enabled; "
                          "some true candidates may be missed.")
                if strategy_name == "all_pairs":
                    print(f"[relation:{relation}] WARNING: using all ordered pairs "
                          f"({all_pair_count:,}) because no safe indexable schema gate was found.")
                start = time.time()
                common = dict(relation=relation, pair_iter=pair_iter, entities=entities, annotations=annotations,
                              schema=schema, learned_model=learned_model, out_f=out_f,
                              include_features=include_features, include_trace=include_trace,
                              min_probability=min_probability, min_score=min_score,
                              progress_every=progress_every, max_pairs=max_pairs_per_relation)
                if workers <= 1:
                    evaluated, emitted = self._classify_relation_sequential(**common)
                else:
                    evaluated, emitted = self._classify_relation_parallel(**common, workers=workers,
                                                                         batch_size=batch_size)
                total_evaluated += evaluated
                total_emitted += emitted
                print(f"[relation:{relation}] done | evaluated={evaluated:,} "
                      f"emitted={emitted:,} elapsed={self._format_seconds(time.time() - start)}")
        print(f"\nDone. Evaluated {total_evaluated:,} pairs, emitted {total_emitted:,} rows in "
              f"{self._format_seconds(time.time() - global_start)}.")