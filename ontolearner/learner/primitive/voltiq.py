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
import os
import re
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse
from ...base import PrimitiveOntologyLearner

class VoltIQPrimitiveLearner(PrimitiveOntologyLearner):
    """
    Hybrid learner for primitive ontology construction and expansion.

    This learner uses constrained LLM generation and textual entity support filtering to extract ontology
    triples from textual documents. For ontology expansion, it combines lexical and contextual rules,
    training-based relation memory, and external ontology lookup through seventeen selectable strategies.

    Example::

        >>> learner = VoltIQPrimitiveLearner(expansion_method="hybrid_expansion")
        >>> learner.expansion_method
        >>> # 'hybrid_expansion'
    """

    expansion_methods = (
        "constrained_lex", "context_rules", "type_link", "hybrid_expansion", "memorized_lexical",
        "memorized_lexical_strict", "obo_direct", "obo_memorized_hybrid", "obo_memorized_selective",
        "obo_foodon_hybrid", "obo_foodon_selective", "obo_foodon_to_direct", "obo_foodon_to_terms_only",
        "obo_foodon_to_hybrid", "obo_foodon_to_selective", "obo_foodon_to_selective_threshold_4",
        "obo_foodon_to_selective_threshold_8",
    )

    def __init__(
        self,
        model_id: str = "qwen3.6:27b",
        base_url: str = "http://127.0.0.1:11434",
        workers: int = 1,
        timeout: float = 600.0,
        expansion_method: str = "obo_foodon_to_terms_only",
        generator: Optional[Any] = None,
        cache_dir: Optional[str | Path] = None,
        system_prompt: Optional[str] = None,
        construction_prompt: Optional[str] = None,
        construction_predicate_map: Optional[Dict[str, str]] = None,
        generic_entities: Optional[Iterable[str]] = None,
        expansion_relation_map: Optional[Dict[str, str]] = None,
        obo_source_urls: Optional[Dict[str, str]] = None,
        extra_obo_source_urls: Optional[Dict[str, str]] = None,
        foodon_owl_url: str = "http://purl.obolibrary.org/obo/foodon.owl",
        download_timeout: float = 180.0,
        temperature: float = 0.0,
        max_retries: int = 3,
        lexical_parent_score_threshold: float = 2.0,
        memorized_parent_score_threshold: float = 1.0,
        strict_memorized_parent_score_threshold: float = 1.2,
    ) -> None:
        """
        Initialize the learner configuration; the Ollama connection is opened later, on first construction use.

        Args:
            model_id: Installed Ollama model for construction.
            base_url: Local Ollama endpoint using loopback HTTP.
            workers: Number of parallel construction requests.
            timeout: Local inference timeout in seconds.
            expansion_method: Strategy from ``expansion_methods``.
            generator: Optional backend with ``generate(system=..., user=...)``.
            cache_dir: Ontology resource cache; None uses the default cache.
            system_prompt: Custom system instructions; None uses the default.
            construction_prompt: User prompt template with the ``{context}`` placeholder.
            construction_predicate_map: Overrides for normalized construction predicate aliases.
            generic_entities: Excluded generic entity labels; None uses the defaults.
            expansion_relation_map: Overrides for normalized expansion relation aliases.
            obo_source_urls: Standard OBO resource URLs; None uses the default sources.
            extra_obo_source_urls: Additional OBO resources; None uses the Trait Ontology.
            foodon_owl_url: FoodOn OWL resource URL.
            download_timeout: Ontology download timeout in seconds.
            temperature: Sampling temperature for local Ollama generation only.
            max_retries: Maximum extraction attempts, including the first attempt.
            lexical_parent_score_threshold: Minimum lexical hierarchy score.
            memorized_parent_score_threshold: Minimum lexical fallback score for memory-based hierarchy.
            strict_memorized_parent_score_threshold: Fallback score for the strict memory strategy.

        Raises:
            ValueError: If the expansion strategy is unsupported.
        """
        super().__init__()
        if expansion_method not in self.expansion_methods:
            raise ValueError(f"Unknown ontology expansion method: {expansion_method}")

        # Local model and inference
        self.model_id = model_id
        self.base_url = base_url
        self.workers = workers
        self.timeout = timeout
        self.expansion_method = expansion_method
        self.generator = generator

        # Construction prompts and filtering
        if system_prompt is None:
            system_prompt = """You are an ontology triple extractor. Extract triples from text as
    [subject, predicate, object]. Perform one careful extraction: quality beats quantity.

    For every triple, apply this checklist:
    1. The subject is a concise noun phrase, not a sentence fragment.
    2. The relation is explicitly supported by an exact sentence or clause.
    3. The object is a concise noun phrase, not a sentence fragment.
    4. Both entities and the relation have specific textual evidence.
    5. The triple is not a duplicate.

    Predicate rules:
    - is-a is the default for class hierarchy: X is a type, kind, or subclass of Y.
      It also applies when the text enumerates several items as types of one category.
    - instance-of is only for a unique individual or a numbered instance such as type VI.
    - disjoint with requires explicit disjoint or mutually exclusive wording.
    - equivalent class requires explicit equivalent-to or same-as wording.
    - part_of and has_part require explicit part/component wording.

    Entity rules:
    - Copy entity names from the text and preserve meaningful punctuation.
    - Keep parenthetical qualifiers and long compound names intact.
    - Do not split a multi-word entity into unrelated pieces.
    - Do not invent generic entities or relations merely because terms co-occur.
    - Never emit a self-loop.
    - When evidence is vague, omit the candidate.

    Return only JSON in this form:
    {"triples": [["subject", "predicate", "object"], ...]}"""
        self.system_prompt = system_prompt

        if construction_prompt is None:
            construction_prompt = """Extract all ontology triples supported by the following text. Apply
    the evidence checklist to every candidate and remain conservative.

    Text:
    {context}

    Return only {{"triples": [["subject", "predicate", "object"], ...]}}."""
        self.construction_prompt = construction_prompt

        default_construction_predicate_map = {
            "is-a": "is-a", "is a": "is-a", "isa": "is-a", "is_a": "is-a", "subclass of": "is-a", "subclassof": "is-a",
            "type of": "is-a", "instance-of": "instance-of", "instance of": "instance-of", "instanceof": "instance-of",
            "member of": "instance-of", "example of": "instance-of", "part_of": "part_of", "part of": "part_of",
            "partof": "part_of", "is part of": "part_of", "component of": "part_of", "has_part": "has_part",
            "has part": "has_part", "haspart": "has_part", "contains": "has_part", "consists of": "has_part",
            "composed of": "has_part", "equivalent to": "equivalent class", "equivalent class": "equivalent class",
            "same as": "equivalent class", "disjoint": "disjoint with", "disjoint with": "disjoint with",
            "located in": "located in", "found in": "located in", "derives from": "derives from",
            "develops from": "develops_from", "develops_from": "develops_from", "has role": "has role",
        }
        self.construction_predicate_map = {**default_construction_predicate_map, **(construction_predicate_map or {})}

        if generic_entities is None:
            generic_entities = {
                "category", "class", "concept", "concepts", "data", "different", "entities", "entity", "group",
                "individuals", "item", "items", "kind", "object", "other", "particular", "process", "several",
                "specific", "thing", "things", "type", "types", "various",
            }
        self.generic_entities = set(generic_entities)

        # Expansion relations and ontology resources
        default_expansion_relation_map = {"is a": "is-a", "isa": "is-a", "instance of": "instance-of", "part of": "part_of"}
        self.expansion_relation_map = {**default_expansion_relation_map, **(expansion_relation_map or {})}

        if obo_source_urls is None:
            obo_source_urls = {
                "go": "http://current.geneontology.org/ontology/go-basic.obo",
                "cl": "http://purl.obolibrary.org/obo/cl.obo", "envo": "http://purl.obolibrary.org/obo/envo.obo",
                "pato": "http://purl.obolibrary.org/obo/pato.obo", "uo": "http://purl.obolibrary.org/obo/uo.obo",
                "bfo": "http://purl.obolibrary.org/obo/bfo.obo", "obi": "http://purl.obolibrary.org/obo/obi.obo",
                "ro": "http://purl.obolibrary.org/obo/ro.obo", "po": "http://purl.obolibrary.org/obo/po.obo",
                "uberon": "http://purl.obolibrary.org/obo/uberon.obo", "chebi": "http://purl.obolibrary.org/obo/chebi.obo",
                "mondo": "http://purl.obolibrary.org/obo/mondo.obo", "hp": "http://purl.obolibrary.org/obo/hp.obo",
                "doid": "http://purl.obolibrary.org/obo/doid.obo", "ncit": "http://purl.obolibrary.org/obo/ncit.obo",
            }
        self.obo_source_urls = dict(obo_source_urls)

        if extra_obo_source_urls is None:
            extra_obo_source_urls = {"to": "http://purl.obolibrary.org/obo/to.obo"}
        self.extra_obo_source_urls = dict(extra_obo_source_urls)
        self._all_obo_source_urls = {**self.obo_source_urls, **self.extra_obo_source_urls}
        self.foodon_owl_url = foodon_owl_url
        self.download_timeout = download_timeout

        # Generation settings
        self.temperature = temperature
        self.max_retries = max_retries

        # Lexical hierarchy thresholds
        self.lexical_parent_score_threshold = lexical_parent_score_threshold
        self.memorized_parent_score_threshold = memorized_parent_score_threshold
        self.strict_memorized_parent_score_threshold = strict_memorized_parent_score_threshold

        # Resource cache
        self.cache_dir = (
            Path(cache_dir).expanduser() if cache_dir is not None else
            Path(os.environ.get("LLMS4OL_CACHE_DIR", Path.home() / ".cache" / "ontolearner" / "voltiq")) / "expansion"
        )
        self._obo_cache_dir = self.cache_dir / "obo_probe"
        self._owl_cache_dir = self.cache_dir / "owl_probe"
        self._foodon_owl_path = self._owl_cache_dir / "foodon.owl"

        # Fixed JSON schema and runtime state
        self._ollama_json_schema = {
            "type": "object",
            "properties": {
                "triples": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3},
                }
            },
            "required": ["triples"],
        }
        self.train_data: Optional[List[Dict[str, Any]]] = None
        self._ollama_opener = None
        self._ollama_checked = False

    def load(self, model_id: Optional[str] = None, generator: Optional[Any] = None, **kwargs: Any) -> None:
        """
        Configure the local Ollama model or a custom generation backend.

        This method sets the model or backend used for ontology construction. The connection to Ollama is only
        made when construction first runs, so ontology expansion works without a running Ollama server.

        Args:
            model_id: Optional Ollama model name; overrides ``model_id`` from the constructor.
            generator: Optional backend with ``generate(system=..., user=...)`` used instead of Ollama.
            **kwargs: Additional framework keyword arguments accepted for compatibility.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.load(model_id="qwen2.5:1.5b")
            >>> learner.model_id
            >>> # 'qwen2.5:1.5b'
        """
        if model_id is not None:
            self.model_id = model_id
            self._ollama_checked = False
            self._ollama_opener = None
        if generator is not None:
            self.generator = generator

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Prepare construction records or extract their text-supported triples.

        Args:
            data: Ontology construction samples.
            test: If ``True`` extract triples; otherwise do nothing, since construction needs no training.

        Returns:
            Predictions ``{"id", "primitive-ontology-triples"}`` per record when ``test`` is ``True``, else ``None``.

        Raises:
            ValueError: If a record lacks ``id`` or ``context``, or the Ollama endpoint is not loopback HTTP.
            RuntimeError: If Ollama is unavailable or extraction fails for a record.
        """
        records = self.tasks_data_former(data, task="ontology_construction", test=test)
        if not test:
            # The construction extractor requires no fine-tuning.
            return None

        if self.generator is None:
            self._initialize_ollama()

        return self._predict_construction(records, workers=self.workers, generator=self.generator)

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Store expansion supervision or run the selected strategy.

        Args:
            data: Ontology expansion samples.
            test: If ``True`` predict extensions; otherwise store the labeled samples.

        Returns:
            Predictions ``{"id", "extended-primitive-ontology-triples"}`` per record when ``test`` is ``True``,
            else ``None``.

        Raises:
            KeyError: If a training record lacks gold triples or a test record lacks terms, types or initial triples.
            RuntimeError: If ``fit()`` has not been called before prediction.
        """
        records = self.tasks_data_former(data, task="ontology_expansion", test=test)
        if not test:
            for record in records:
                if "extended-primitive-ontology-triples" not in record:
                    raise KeyError("Training requires 'extended-primitive-ontology-triples'.")
            self.train_data = records
            return None
        if self.train_data is None:
            raise RuntimeError("Call fit() with ontology expansion samples before predict().")
        for record in records:
            for field in ("terms", "types", "initial-primitive-ontology-triples"):
                if field not in record:
                    raise KeyError(f"Expansion prediction requires '{field}'.")
        return self.predict_expansion(records, train_records=self.train_data, method=self.expansion_method)

    def _initialize_ollama(self) -> None:
        """
        Initialize the local Ollama connection when construction is requested.

        Raises:
            ValueError: If ``base_url`` is not a loopback HTTP endpoint.
            RuntimeError: If Ollama is unavailable or the model is not installed.
        """
        if self._ollama_checked:
            return
        parsed = urlparse(self.base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("ontology construction only permits an offline Ollama endpoint on loopback HTTP.")
        self._ollama_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._require_installed_model()
        self._ollama_checked = True

    def _ollama_request(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Send an HTTP request to the local Ollama service.

        Args:
            path: API path such as ``"/api/chat"``.
            payload: JSON body for a POST request; None sends a GET request.

        Returns:
            The decoded JSON response.

        Raises:
            RuntimeError: If the request fails, Ollama is unavailable, or the response is not a JSON object.
        """
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url.rstrip('/')}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        try:
            with self._ollama_opener.open(request, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Local Ollama request failed ({exc.code}): {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError("Local Ollama is unavailable. Start the local Ollama service before ontology construction inference.") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Local Ollama returned an invalid response.")
        return result

    def _require_installed_model(self) -> None:
        """
        Check that the configured model is available in local Ollama.

        Raises:
            RuntimeError: If Ollama is unavailable or ``model_id`` is not installed.
        """
        tags = self._ollama_request("/api/tags").get("models", [])
        installed = {value for row in tags if isinstance(row, dict) for value in (row.get("name"), row.get("model")) if isinstance(value, str)}
        if self.model_id not in installed:
            raise RuntimeError(
                f"Offline model {self.model_id!r} is not installed in Ollama. "
                "Install the model locally before running ontology construction."
            )

    def _ollama_generate(self, *, system: str, user: str) -> str:
        """
        Generate constrained JSON using the local Ollama settings.

        Args:
            system: System instructions.
            user: User prompt.

        Returns:
            The model's text content.

        Raises:
            RuntimeError: If the request fails or the response has no text content.
        """
        response = self._ollama_request(
            "/api/chat",
            {
                "model": self.model_id,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "stream": False,
                "format": self._ollama_json_schema,
                "options": {"temperature": self.temperature},
            },
        )
        message = response.get("message", {})
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise RuntimeError("Local Ollama response did not contain text content.")
        return content

    def _extract_json_object(self, text: str) -> dict[str, Any]:
        """
        Parse a JSON object from a direct or fenced model response.

        Args:
            text: Raw model response.

        Returns:
            The first JSON object found, or an empty dictionary.
        """
        if not text:
            return {}
        value = text.strip()
        if value.startswith("```"):
            value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.IGNORECASE)
            value = re.sub(r"\s*```$", "", value)
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            pass

        # Recover an embedded JSON object if direct parsing fails.
        decoder = json.JSONDecoder()
        for index, character in enumerate(value):
            if character != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(value[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return {}

    def parse_triples(self, text: str) -> list[list[str]]:
        """
        Extract nonempty triples from a JSON response without normalizing relations.

        This method reads the model's answer and returns the triples it lists, keeping their original wording.

        Args:
            text: Raw model response.

        Returns:
            Stripped triples ``[subject, predicate, object]``, in response order.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.parse_triples('{"triples": [["Cat", "is-a", "Animal"]]}')
            >>> # [['Cat', 'is-a', 'Animal']]
        """
        parsed = self._extract_json_object(text)
        triples = parsed.get("triples", [])
        if not isinstance(triples, list):
            return []

        result = []
        for triple in triples:
            if not isinstance(triple, (list, tuple)) or len(triple) != 3:
                continue
            values = [str(item).strip() for item in triple]
            if all(values):
                result.append(values)
        return result

    def _normalize_predicate(self, predicate: str) -> str:
        """
        Normalize a generated relation to the supported predicate vocabulary.

        Args:
            predicate: Generated relation.

        Returns:
            The mapped predicate, or an empty string if it is unsupported.
        """
        value = re.sub(r"\s+", " ", predicate.strip().lower())
        if value in self.construction_predicate_map:
            return self.construction_predicate_map[value]
        if any(word in value for word in ("subclass", "type", "kind", "category")):
            return "is-a"
        if any(word in value for word in ("member", "example", "instance")):
            return "instance-of"
        return ""

    def _entity_is_supported(self, entity: str, context: str) -> bool:
        """
        Check whether an entity has textual support in the input document.

        Args:
            entity: Entity label.
            context: Source document text.

        Returns:
            ``True`` if the entity occurs in the text or enough of its content words do.
        """
        value = entity.strip().lower()
        if len(value) < 2 or len(value) > 200 or value in self.generic_entities:
            return False
        if value.startswith(("abstract:", "content:", "title:")):
            return False

        context_lower = context.lower()
        if value in context_lower:
            return True
        content_words = [word for word in re.findall(r"[a-z0-9]+", value) if len(word) >= 4]
        if not content_words:
            return False
        supported = sum(word in context_lower for word in content_words)
        return supported >= max(1, (2 * len(content_words) + 2) // 3)

    def _fix_instance_relations(self, triples: list[list[str]]) -> list[list[str]]:
        """
        Correct taxonomy and instance relations using the numeric heuristic.

        Args:
            triples: Normalized triples ``[subject, predicate, object]``.

        Returns:
            Triples with ``instance-of`` kept only for numbered subjects.
        """
        result = []
        for subject, predicate, object_value in triples:
            if predicate == "instance-of" and not re.search(r"\d", subject):
                result.append([subject, "is-a", object_value])
                continue
            if predicate == "is-a" and re.search(r"\d", subject):
                stem = re.sub(r"\s+\d+[a-z]?$", "", subject.lower())
                if stem == object_value.lower() or object_value.lower() in stem:
                    result.append([subject, "instance-of", object_value])
                    continue
            result.append([subject, predicate, object_value])
        return result

    def filter_construction_triples(self, triples: list[list[str]], context: str) -> list[list[str]]:
        """
        Normalize and filter candidate ontology construction triples.

        This method cleans up the model's candidate triples so that only well-formed relations between entities
        actually mentioned in the document remain.

        Args:
            triples: Candidate triples ``[subject, predicate, object]``.
            context: Source document text used to check entity support.

        Returns:
            Filtered triples with normalized predicates, in input order.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.filter_construction_triples([["Cat", "subclass of", "Animal"]], "Cat is an Animal.")
            >>> # [['Cat', 'is-a', 'Animal']]
        """
        cleaned = []
        for triple in triples:
            if not isinstance(triple, list) or len(triple) != 3:
                continue
            subject, predicate, object_value = (str(item).strip() for item in triple)
            relation = self._normalize_predicate(predicate)
            if not relation or subject.casefold() == object_value.casefold():
                continue
            if not self._entity_is_supported(subject, context) or not self._entity_is_supported(object_value, context):
                continue
            cleaned.append([subject, relation, object_value])

        # Correct instance relations before deduplication.
        seen = set()
        result = []
        for triple in self._fix_instance_relations(cleaned):
            key = (triple[0].casefold(), triple[1], triple[2].casefold())
            if key in seen:
                continue
            seen.add(key)
            result.append(triple)
        return result

    def build_construction_prompt(self, context: str) -> str:
        """
        Insert the source text into the construction prompt template.

        This method fills the construction prompt template with the document text to produce the request sent to
        the model.

        Args:
            context: Source document text.

        Returns:
            The user prompt for the document.

        Raises:
            KeyError: If the template contains a placeholder other than ``{context}``.

        Example::

            >>> learner = VoltIQPrimitiveLearner(construction_prompt="Text: {context}")
            >>> learner.build_construction_prompt("Cats are animals.")
            >>> # 'Text: Cats are animals.'
        """
        return self.construction_prompt.format(context=context)

    def extract_triples(self, context: str, *, generator: Any | None = None, max_retries: Optional[int] = None) -> list[list[str]]:
        """
        Extract ontology triples from a text passage using a language model.

        This method asks the language model for the triples stated in a document and keeps only those supported
        by the text, retrying when the model fails to answer.

        Args:
            context: Source text for construction.
            generator: Optional backend; defaults to the configured backend or local Ollama.
            max_retries: Total extraction attempts; None uses the configured limit.

        Returns:
            Filtered triples ``[subject, predicate, object]``.

        Raises:
            ValueError: If local Ollama is used and ``base_url`` is not loopback HTTP.
            RuntimeError: If Ollama is unavailable, the model is not installed, or every attempt fails.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> triples = learner.extract_triples("A cat is a subclass of animal.")
            >>> # [['cat', 'is-a', 'animal']]
        """
        active_generator = generator if generator is not None else self.generator
        if active_generator is None:
            self._initialize_ollama()
        prompt = self.build_construction_prompt(context)
        max_retries = self.max_retries if max_retries is None else max_retries
        last_error: Exception | None = None

        for attempt in range(max_retries):
            try:
                content = (
                    active_generator.generate(system=self.system_prompt, user=prompt)
                    if active_generator is not None
                    else self._ollama_generate(system=self.system_prompt, user=prompt)
                )
                return self.filter_construction_triples(self.parse_triples(content), context)
            except Exception as exc:
                last_error = exc
                if attempt + 1 < max_retries:
                    time.sleep(2 ** attempt)

        raise RuntimeError(f"ontology construction extraction failed after {max_retries} attempts") from last_error

    def _predict_construction(self, records: list[dict[str, Any]], *, workers: int = 1, generator: Any | None = None) -> list[dict[str, Any]]:
        """
        Predict ontology construction records while preserving the input order and IDs.

        Args:
            records: Construction records with ``id`` and ``context``.
            workers: Number of parallel extraction requests.
            generator: Optional backend; defaults to the configured backend or local Ollama.

        Returns:
            Predictions ``{"id", "primitive-ontology-triples"}`` in input order.

        Raises:
            ValueError: If a record lacks ``id`` or ``context``.
            RuntimeError: If extraction fails or a record gets no prediction.
        """
        for index, record in enumerate(records):
            if not isinstance(record, dict) or "id" not in record or "context" not in record:
                raise ValueError(f"ontology construction record {index} must contain id and context")

        active_generator = generator if generator is not None else self.generator
        if active_generator is None:
            self._initialize_ollama()
        predictions: list[dict[str, Any] | None] = [None] * len(records)

        # Restore input order even when requests finish out of order.
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = {
                executor.submit(self._process_construction_record, index, record, active_generator): index
                for index, record in enumerate(records)
            }
            for future in as_completed(futures):
                index, prediction = future.result()
                predictions[index] = prediction

        if any(prediction is None for prediction in predictions):
            raise RuntimeError("ontology construction did not produce a prediction for every input record")
        return [prediction for prediction in predictions if prediction is not None]

    def _process_construction_record(self, index: int, record: dict[str, Any], generator: Any | None) -> tuple[int, dict[str, Any]]:
        """
        Extract triples for one construction record.

        Args:
            index: Position of the record in the input.
            record: Construction record with ``id`` and ``context``.
            generator: Optional backend; None uses local Ollama.

        Returns:
            The index and the prediction ``{"id", "primitive-ontology-triples"}``.

        Raises:
            RuntimeError: If every extraction attempt fails.
        """
        triples = self.extract_triples(str(record["context"]), generator=generator)
        return index, {"id": record["id"], "primitive-ontology-triples": triples}

    def _normalize_label(self, text: str) -> str:
        """
        Normalize ontology labels for relation lookup and filtering.

        Args:
            text: Raw label.

        Returns:
            Lowercased label with underscores and punctuation replaced by single spaces.
        """
        value = text.lower().strip()
        value = value.replace("_", " ")
        value = re.sub(r"[^\w\s]", " ", value)
        value = re.sub(r"\s+", " ", value)
        return value.strip()

    def _normalize_relation(self, text: str) -> str:
        """
        Normalize relation aliases using the canonical relation map.

        Args:
            text: Raw relation.

        Returns:
            The canonical relation, or the normalized text if it has no alias.
        """
        value = self._normalize_label(text)
        return self.expansion_relation_map.get(value, value)

    def _token_set(self, text: str) -> set[str]:
        """
        Return normalized lexical tokens from an ontology label.

        Args:
            text: Raw label.

        Returns:
            The label's normalized tokens.
        """
        return {token for token in self._normalize_label(text).split() if token}

    def _clean_context_label(self, text: str) -> str:
        """
        Clean labels extracted from the document context.

        Args:
            text: Phrase taken from the context.

        Returns:
            Normalized label without leading discourse markers and articles.
        """
        value = self._normalize_label(text)
        value = re.sub(
            r"^(within this domain|in this domain|for instance|for example|specifically|similarly|likewise)\s+",
            "",
            value,
        )
        value = re.sub(r"^(the|a|an)\s+", "", value)
        return value.strip()

    def _sentence_split(self, text: str) -> list[str]:
        """
        Split a document into candidate evidence sentences.

        Args:
            text: Document text.

        Returns:
            Nonempty sentences, split after ``.``, ``!`` and ``?``.
        """
        value = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()
        return [item.strip() for item in re.split(r"(?<=[.!?])\s+", value) if item.strip()]

    def _split_enumeration(self, text: str) -> list[str]:
        """
        Extract candidate labels from a coordinated phrase.

        Args:
            text: Phrase listing items separated by commas, ``and`` or ``or``.

        Returns:
            Cleaned, nonempty item labels.
        """
        value = re.sub(r"\s+(?:and|or)\s+", ", ", text.strip(), flags=re.IGNORECASE)
        parts = [self._clean_context_label(part) for part in value.split(",")]
        return [part for part in parts if part]

    def filter_expansion_triples(self, triples: list[list[str]], initial_triples: list[list[str]]) -> list[list[str]]:
        """
        Normalize and filter candidate ontology expansion triples.

        This method cleans up candidate expansion triples so that only new, well-formed relations remain,
        dropping those already present in the existing ontology.

        Args:
            triples: Candidate triples ``[head, relation, tail]``.
            initial_triples: Existing ontology triples to exclude.

        Returns:
            Normalized new triples, sorted by head, relation and tail.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> triples = [["Cat", "is-a", "Animal"], ["Dog", "is-a", "Animal"]]
            >>> learner.filter_expansion_triples(triples, [["cat", "is-a", "animal"]])
            >>> # [['dog', 'is-a', 'animal']]
        """
        initial_set = {
            (self._normalize_label(head), self._normalize_relation(relation), self._normalize_label(tail))
            for head, relation, tail in initial_triples
            if all(isinstance(item, str) for item in (head, relation, tail))
        }
        cleaned = []
        seen = set()
        for triple in triples:
            if not isinstance(triple, list) or len(triple) != 3:
                continue
            head, relation, tail = triple
            if not all(isinstance(item, str) for item in (head, relation, tail)):
                continue
            normalized = (self._normalize_label(head), self._normalize_relation(relation), self._normalize_label(tail))
            if not all(normalized) or normalized[0] == normalized[2]:
                continue
            if normalized in initial_set or normalized in seen:
                continue
            seen.add(normalized)
            cleaned.append(list(normalized))
        return sorted(cleaned, key=lambda triple: (triple[0], triple[1], triple[2]))

    def _lexical_parent_score(self, child: str, parent: str, parent_counts: Counter[str]) -> float:
        """
        Score a lexical type-parent candidate.

        Args:
            child: Normalized child label.
            parent: Normalized candidate parent label.
            parent_counts: Parent occurrence counts from training.

        Returns:
            Score from token overlap, suffix and substring matches, length and the parent prior; -1.0 if invalid.
        """
        child_tokens = child.split()
        parent_tokens = parent.split()
        if not child_tokens or not parent_tokens or child == parent:
            return -1.0
        if len(parent_tokens) > len(child_tokens):
            return -1.0
        overlap = len(set(child_tokens) & set(parent_tokens))
        suffix_bonus = 2.0 if child_tokens[-1] == parent_tokens[-1] else 0.0
        substring_bonus = 3.0 if parent in child else 0.0
        length_bonus = 1.0 / max(1, len(child_tokens) - len(parent_tokens) + 1)
        prior_bonus = parent_counts[parent] / max(1, sum(parent_counts.values()))
        return overlap + suffix_bonus + substring_bonus + length_bonus + prior_bonus

    def _memorized_parent_score(self, child: str, parent: str, parent_counts: Counter[str]) -> float:
        """
        Score type parents with lexical and training-frequency evidence.

        Args:
            child: Child label.
            parent: Candidate parent label.
            parent_counts: Parent occurrence counts from training.

        Returns:
            Score from token overlap, prefix, suffix and substring matches, length and the parent prior; -1.0 if invalid.
        """
        child_norm = self._normalize_label(child)
        parent_norm = self._normalize_label(parent)
        if not child_norm or not parent_norm or child_norm == parent_norm:
            return -1.0
        child_tokens = child_norm.split()
        parent_tokens = parent_norm.split()
        overlap = len(set(child_tokens) & set(parent_tokens))
        suffix_bonus = 2.0 if child_tokens and parent_tokens and child_tokens[-1] == parent_tokens[-1] else 0.0
        prefix_bonus = 1.0 if child_tokens and parent_tokens and child_tokens[0] == parent_tokens[0] else 0.0
        substring_bonus = 3.0 if parent_norm in child_norm else 0.0
        length_bonus = 1.0 / max(1, len(child_tokens) - len(parent_tokens) + 1)
        prior_bonus = parent_counts[parent_norm] / max(1, sum(parent_counts.values()))
        return overlap + suffix_bonus + prefix_bonus + substring_bonus + length_bonus + prior_bonus

    def _extract_context_is_a_pairs(self, context: str) -> list[tuple[str, str]]:
        """
        Recover explicit hierarchical pairs from the document context.

        Args:
            context: Document text.

        Returns:
            Pairs ``(child, parent)`` found by subclass, classification and inclusion patterns.
        """
        patterns = [
            re.compile(
                r"(?P<parent>[^.;:]+?)\s+category\s+serves\s+as\s+(?:a|the)\s+(?:broad|general)\s+classification",
                re.IGNORECASE,
            ),
            re.compile(
                r"(?P<child>[^.;:]+?)\s+(?:is|are|was|were)\s+(?:a|an)\s+(?:distinct\s+subclass|subclass|class|category)\s+of\s+(?P<parent>[^.;:]+)",
                re.IGNORECASE,
            ),
            re.compile(
                r"(?P<child>[^.;:]+?)\s+(?:is|are|was|were)\s+recognized\s+as\s+(?:a|an)\s+distinct\s+subclass",
                re.IGNORECASE,
            ),
            re.compile(
                r"(?P<child>[^.;:]+?)\s+(?:is|are|was|were)\s+(?:categorized|classified|recognized|identified)\s+as\s+(?P<parent>[^.;:]+)",
                re.IGNORECASE,
            ),
            re.compile(r"(?P<child>[^.;:]+?)\s+(?:falls?\s+under|belongs?\s+to)\s+(?P<parent>[^.;:]+)", re.IGNORECASE),
        ]
        include_patterns = [re.compile(r"(?:this group|this category|this class|this domain|the category|the class)\s+includes?\s+(?P<children>[^.;:]+)", re.IGNORECASE)]
        pairs = []
        broad_parent = None
        for sentence in self._sentence_split(context):
            broad_match = patterns[0].search(sentence)
            if broad_match:
                broad_parent = self._clean_context_label(broad_match.group("parent"))
            for pattern in patterns[1:]:
                for match in pattern.finditer(sentence):
                    child = self._clean_context_label(match.group("child"))
                    parent = (
                        self._clean_context_label(match.group("parent"))
                        if "parent" in match.groupdict() and match.group("parent")
                        else broad_parent
                    )
                    if child and parent and child != parent:
                        pairs.append((child, parent))
            if broad_parent:
                for pattern in include_patterns:
                    for match in pattern.finditer(sentence):
                        for child in self._split_enumeration(match.group("children")):
                            if child and child != broad_parent:
                                pairs.append((child, broad_parent))
        return pairs

    def extract_context_triples(self, context: str, *, terms: list[str], types: list[str], initial_triples: list[list[str]]) -> list[list[str]]:
        """
        Extract candidate subclass relationships from textual context.

        This method finds subclass relations that the document states explicitly, linking the given terms and
        types to parents among the known types and ontology entities.

        Args:
            context: Source document text.
            terms: Candidate child terms.
            types: Candidate child and parent types.
            initial_triples: Existing ontology triples supplying candidate parent labels.

        Returns:
            Normalized triples ``[child, "is-a", parent]``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.extract_context_triples("Cat is a subclass of animal.", terms=["cat"], types=["animal"], initial_triples=[])
            >>> # [['cat', 'is-a', 'animal']]
        """
        known_children = sorted(
            {self._normalize_label(item) for item in [*terms, *types] if self._normalize_label(item)},
            key=lambda item: (-len(item.split()), item),
        )
        known_parents = sorted(
            {self._normalize_label(item) for item in types if self._normalize_label(item)}
            | {
                self._normalize_label(triple[0])
                for triple in initial_triples
                if isinstance(triple, list) and len(triple) == 3 and isinstance(triple[0], str)
            }
            | {
                self._normalize_label(triple[2])
                for triple in initial_triples
                if isinstance(triple, list) and len(triple) == 3 and isinstance(triple[2], str)
            },
            key=lambda item: (-len(item.split()), item),
        )
        parent_set = set(known_parents)
        child_set = set(known_children)
        triples: list[list[str]] = []

        for child, parent in self._extract_context_is_a_pairs(context):
            child_norm = self._normalize_label(child)
            parent_norm = self._normalize_label(parent)
            if child_norm in child_set and parent_norm in parent_set and child_norm != parent_norm:
                triples.append([child_norm, "is-a", parent_norm])

        for sentence in self._sentence_split(context):
            normalized_sentence = self._clean_context_label(sentence)
            if not normalized_sentence:
                continue
            for child in known_children:
                match = re.search(rf"(?:^|\b){re.escape(child)}\s+(?:is|are|was|were)\s+(?P<parent>[^.;:,]+)", normalized_sentence)
                if not match:
                    continue
                parent_phrase = self._clean_context_label(match.group("parent"))
                parent_tokens = parent_phrase.split()
                parent_candidates = [" ".join(parent_tokens[:width]) for width in range(min(len(parent_tokens), 6), 0, -1)]
                for parent in parent_candidates:
                    if parent in parent_set and parent != child:
                        triples.append([child, "is-a", parent])
                        break
                break
        return triples

    def build_parent_statistics(self, train_records: list[dict[str, Any]]) -> tuple[Counter[str], dict[str, str]]:
        """
        Build parent frequency statistics from labeled ontology expansion records.

        This method learns from the training data how often each concept appears as a parent and which parent
        each child was first given.

        Args:
            train_records: Labeled expansion records with ``"extended-primitive-ontology-triples"``.

        Returns:
            Parent occurrence counts and a mapping from each child to its first observed parent.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> records = [{"extended-primitive-ontology-triples": [["cat", "is-a", "animal"]]}]
            >>> counts, parents = learner.build_parent_statistics(records)
            >>> counts["animal"], parents["cat"]
            >>> # (1, 'animal')
        """
        parent_counts: Counter[str] = Counter()
        child_to_parent: dict[str, str] = {}
        for row in train_records:
            for triple in row.get("extended-primitive-ontology-triples", []):
                if not isinstance(triple, list) or len(triple) != 3:
                    continue
                head, relation, tail = triple
                relation = self._normalize_relation(relation)
                head = self._normalize_label(head)
                tail = self._normalize_label(tail)
                if relation != "is-a" or not head or not tail or head == tail:
                    continue
                parent_counts[tail] += 1
                child_to_parent.setdefault(head, tail)
        return parent_counts, child_to_parent

    def build_relation_memory(self, train_records: list[dict[str, Any]]) -> dict[tuple[str, str], Counter[str]]:
        """
        Build a relation memory from labeled ontology expansion records.

        This method remembers, from the training data, which relations each entity took part in and how often,
        so that later predictions can reuse them.

        Args:
            train_records: Labeled expansion records with ``"extended-primitive-ontology-triples"``.

        Returns:
            Mapping from ``(head, relation)`` to a counter of observed tails.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> records = [{"extended-primitive-ontology-triples": [["cat", "is-a", "animal"]]}]
            >>> memory = learner.build_relation_memory(records)
            >>> memory[("cat", "is-a")]["animal"]
            >>> # 1
        """
        memory: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
        for row in train_records:
            for triple in row.get("extended-primitive-ontology-triples", []):
                if not isinstance(triple, list) or len(triple) != 3:
                    continue
                head, relation, tail = triple
                if not all(isinstance(item, str) for item in (head, relation, tail)):
                    continue
                head_norm = self._normalize_label(head)
                relation_norm = self._normalize_relation(relation)
                tail_norm = self._normalize_label(tail)
                if not head_norm or not relation_norm or not tail_norm or head_norm == tail_norm:
                    continue
                memory[(head_norm, relation_norm)][tail_norm] += 1
        return memory

    def predict_type_extensions(self, context: str, types: list[str], initial_triples: list[list[str]], parent_counts: Counter[str] | None = None) -> list[list[str]]:
        """
        Predict type hierarchy extensions using contextual and lexical evidence.

        This method attaches each type to a parent type, preferring parents stated in the document and otherwise
        choosing the label that looks most similar.

        Args:
            context: Source text containing potential hierarchical statements.
            types: Candidate type labels.
            initial_triples: Existing ontology triples supplying candidate parent labels.
            parent_counts: Optional parent occurrence counts from ``build_parent_statistics()``; None uses no training-derived frequency prior.

        Returns:
            Normalized triples ``[type, "is-a", parent]``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.predict_type_extensions("", ["red apple", "apple"], [])
            >>> # [['red apple', 'is-a', 'apple']]
        """
        parent_counts = parent_counts or Counter()
        normalized_types = sorted({self._normalize_label(item) for item in types if self._normalize_label(item)})
        initial_heads = {
            self._normalize_label(triple[0])
            for triple in initial_triples
            if isinstance(triple, list) and len(triple) == 3 and isinstance(triple[0], str) and self._normalize_label(triple[0])
        }
        initial_tails = {
            self._normalize_label(triple[2])
            for triple in initial_triples
            if isinstance(triple, list) and len(triple) == 3 and isinstance(triple[2], str) and self._normalize_label(triple[2])
        }
        initial_nodes = sorted(initial_heads | initial_tails)
        parent_candidates = sorted(set(normalized_types) | set(initial_nodes))
        context_pairs = self._extract_context_is_a_pairs(context)
        pair_map = defaultdict(list)
        for child, parent in context_pairs:
            pair_map[child].append(parent)

        predicted = []
        for child in normalized_types:
            if child in pair_map:
                for parent in pair_map[child]:
                    if parent in parent_candidates and child != parent:
                        predicted.append([child, "is-a", parent])
                        break
                if predicted and predicted[-1][0] == child:
                    continue
            # Avoid attaching existing root-like types by lexical fallback.
            if child in initial_tails and child not in initial_heads:
                continue

            best_parent = None
            best_score = -1.0
            for parent in parent_candidates:
                if parent == child:
                    continue
                score = self._lexical_parent_score(child, parent, parent_counts)
                if score > best_score:
                    best_score = score
                    best_parent = parent
            if best_parent and best_score >= self.lexical_parent_score_threshold:
                predicted.append([child, "is-a", best_parent])
        return predicted

    def predict_term_typings(self, terms: list[str], types: list[str], context: str) -> list[list[str]]:
        """
        Predict term typings using contextual rules and lexical similarity.

        This method assigns each term to a type, preferring types stated in the document and otherwise choosing
        the type whose label is most similar to the term.

        Args:
            terms: Terms to assign to types.
            types: Candidate type labels.
            context: Source text containing potential typing evidence.

        Returns:
            Normalized triples ``[term, "instance-of", type]``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.predict_term_typings(["red apple"], ["apple"], "")
            >>> # [['red apple', 'instance-of', 'apple']]
        """
        normalized_terms = sorted({self._normalize_label(item) for item in terms if self._normalize_label(item)})
        normalized_types = sorted({self._normalize_label(item) for item in types if self._normalize_label(item)})
        context_pairs = self._extract_context_is_a_pairs(context)
        pair_map = defaultdict(list)
        for child, parent in context_pairs:
            pair_map[child].append(parent)

        predicted = []
        for term in normalized_terms:
            parent = None
            if "user" in term and "person" in normalized_types:
                parent = "person"
            if term in pair_map:
                for candidate in pair_map[term]:
                    if candidate in normalized_types:
                        parent = candidate
                        break
            if parent is None:
                term_tokens = self._token_set(term)
                best_score = -1.0
                for candidate in normalized_types:
                    candidate_tokens = self._token_set(candidate)
                    overlap = len(term_tokens & candidate_tokens)
                    suffix_bonus = 1.0 if term.split() and candidate.split() and term.split()[-1] == candidate.split()[-1] else 0.0
                    score = overlap + suffix_bonus
                    if score > best_score:
                        best_score = score
                        parent = candidate
            if parent:
                predicted.append([term, "instance-of", parent])
        return predicted

    def predict_memorized_type_extensions(self, *, types: list[str], relation_memory: dict[tuple[str, str], Counter[str]], parent_counts: Counter[str], score_threshold: Optional[float] = None) -> list[list[str]]:
        """
        Predict subclass edges using relation memory and lexical fallback.

        This method attaches each type to a parent type, reusing parents seen in the training data and otherwise
        choosing the label that looks most similar. It does not check that the resulting hierarchy is free of cycles.

        Args:
            types: Candidate type labels.
            relation_memory: Memory from ``build_relation_memory()``.
            parent_counts: Parent occurrence counts from ``build_parent_statistics()``.
            score_threshold: Minimum lexical fallback score; None uses ``memorized_parent_score_threshold``.

        Returns:
            Normalized triples ``[type, "is-a", parent]``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.predict_memorized_type_extensions(types=["apple", "red apple"], relation_memory={}, parent_counts=Counter(), score_threshold=5.0)
            >>> # [['red apple', 'is-a', 'apple']]
        """
        score_threshold = self.memorized_parent_score_threshold if score_threshold is None else score_threshold
        normalized_types = sorted({self._normalize_label(item) for item in types if self._normalize_label(item)})
        type_set = set(normalized_types)
        predicted = []

        for child in normalized_types:
            parent = None
            memorized = relation_memory.get((child, "is-a"))
            if memorized:
                candidates = [
                    (candidate_parent, count)
                    for candidate_parent, count in memorized.items()
                    if candidate_parent in type_set and candidate_parent != child
                ]
                if candidates:
                    candidates.sort(key=lambda item: (-(item[1] + 0.15 * self._memorized_parent_score(child, item[0], parent_counts)), item[0]))
                    parent = candidates[0][0]
            if parent is None:
                best_parent = None
                best_score = -1.0
                for candidate_parent in normalized_types:
                    if candidate_parent == child:
                        continue
                    score = self._memorized_parent_score(child, candidate_parent, parent_counts)
                    if score > best_score:
                        best_score = score
                        best_parent = candidate_parent
                if best_parent and best_score >= score_threshold:
                    parent = best_parent
            if parent:
                predicted.append([child, "is-a", parent])
        return predicted

    def predict_memorized_term_typings(self, *, terms: list[str], types: list[str], relation_memory: dict[tuple[str, str], Counter[str]]) -> list[list[str]]:
        """
        Predict term typings using observed relations and lexical fallback.

        This method assigns each term to a type, reusing typings seen in the training data and otherwise
        choosing the most similar type label, so every term receives a type whenever types are available.

        Args:
            terms: Terms to assign to types.
            types: Candidate type labels.
            relation_memory: Memory from ``build_relation_memory()``.

        Returns:
            Normalized triples ``[term, "instance-of", type]``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> learner.predict_memorized_term_typings(terms=["red apple"], types=["apple"], relation_memory={})
            >>> # [['red apple', 'instance-of', 'apple']]
        """
        normalized_terms = sorted({self._normalize_label(item) for item in terms if self._normalize_label(item)})
        normalized_types = sorted({self._normalize_label(item) for item in types if self._normalize_label(item)})
        type_set = set(normalized_types)
        predicted = []

        for term in normalized_terms:
            parent = None
            memorized = relation_memory.get((term, "instance-of"))
            if memorized:
                candidates = [(candidate_parent, count) for candidate_parent, count in memorized.items() if candidate_parent in type_set]
                if candidates:
                    candidates.sort(key=lambda item: (-item[1], item[0]))
                    parent = candidates[0][0]
            if parent is None and normalized_types:
                term_tokens = self._token_set(term)
                best_parent = None
                best_score = -1.0
                for candidate_parent in normalized_types:
                    candidate_tokens = self._token_set(candidate_parent)
                    overlap = len(term_tokens & candidate_tokens)
                    suffix_bonus = 1.0 if term.split() and candidate_parent.split() and term.split()[-1] == candidate_parent.split()[-1] else 0.0
                    score = overlap + suffix_bonus
                    if score > best_score:
                        best_score = score
                        best_parent = candidate_parent
                if best_parent:
                    parent = best_parent
            if parent:
                predicted.append([term, "instance-of", parent])
        return predicted

    def _ensure_expansion_obo_source_cached(self, source_key: str) -> Path:
        """
        Resolve cached OBO resources, downloading if necessary.

        Args:
            source_key: Key of a configured OBO source.

        Returns:
            Path to the cached OBO file.

        Raises:
            ValueError: If ``source_key`` is not a configured source.
            urllib.error.URLError: If the download fails.
        """
        if source_key not in self._all_obo_source_urls:
            raise ValueError(f"Unknown ontology expansion OBO source: {source_key}")
        self._obo_cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._obo_cache_dir / f"{source_key}.obo"
        if path.exists() and path.stat().st_size > 1000:
            return path
        request = urllib.request.Request(self._all_obo_source_urls[source_key], headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=self.download_timeout) as response:
            path.write_bytes(response.read())
        return path

    @lru_cache(maxsize=None)
    def _load_expansion_obo_source_terms(self, source_key: str) -> tuple[dict[str, Any], ...]:
        """
        Read labels, synonyms, and direct parents from an OBO resource.

        Args:
            source_key: Key of a configured OBO source.

        Returns:
            Non-obsolete terms ``{"id", "name", "parents", "synonyms"}`` with normalized labels.

        Raises:
            ValueError: If ``source_key`` is not a configured source.
            urllib.error.URLError: If the download fails.
        """
        path = self._ensure_expansion_obo_source_cached(source_key)
        terms: list[dict[str, Any]] = []
        current_id = None
        current_name = None
        current_parents: list[str] = []
        current_synonyms: list[str] = []
        is_obsolete = False
        in_term = False

        def flush_term() -> None:
            """Append the current term if it has an ID and name and is not obsolete."""
            if not current_id or not current_name or is_obsolete:
                return
            terms.append(
                {
                    "id": current_id,
                    "name": self._normalize_label(current_name),
                    "parents": list(current_parents),
                    "synonyms": [self._normalize_label(item) for item in current_synonyms if self._normalize_label(item)],
                }
            )

        for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if line == "[Term]":
                flush_term()
                current_id = None
                current_name = None
                current_parents = []
                current_synonyms = []
                is_obsolete = False
                in_term = True
                continue
            if line.startswith("["):
                flush_term()
                current_id = None
                current_name = None
                current_parents = []
                current_synonyms = []
                is_obsolete = False
                in_term = False
                continue
            if not in_term:
                continue
            if line.startswith("id: "):
                current_id = line[4:].strip()
            elif line.startswith("name: "):
                current_name = line[6:].strip()
            elif line.startswith("is_a: "):
                current_parents.append(line.split()[1])
            elif line.startswith("synonym: "):
                match = re.match(r'synonym: "(.+?)"\s', line)
                if match:
                    current_synonyms.append(match.group(1))
            elif line == "is_obsolete: true":
                is_obsolete = True
        flush_term()
        return tuple(terms)

    def _ensure_expansion_foodon_owl_cached(self) -> Path:
        """
        Resolve the cached FoodOn ontology.

        Returns:
            Path to the cached FoodOn OWL file.

        Raises:
            urllib.error.URLError: If the download fails.
        """
        self._owl_cache_dir.mkdir(parents=True, exist_ok=True)
        if self._foodon_owl_path.exists() and self._foodon_owl_path.stat().st_size > 1_000_000:
            return self._foodon_owl_path
        request = urllib.request.Request(self.foodon_owl_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=self.download_timeout) as response:
            self._foodon_owl_path.write_bytes(response.read())
        return self._foodon_owl_path

    @lru_cache(maxsize=1)
    def _load_expansion_foodon_owl_terms(self) -> tuple[dict[str, Any], ...]:
        """
        Read labels and direct subclass relations from FoodOn.

        Returns:
            Terms ``{"id", "labels", "parents"}`` with normalized labels and synonyms.

        Raises:
            RuntimeError: If ``rdflib`` is not installed.
            urllib.error.URLError: If the download fails.
        """
        try:
            import rdflib
            from rdflib import URIRef
        except ImportError as exc:  # pragma: no cover - dependency is provided by OntoLearner
            raise RuntimeError("rdflib is required to parse FoodOn OWL.") from exc

        owl_path = self._ensure_expansion_foodon_owl_cached()
        graph = rdflib.Graph()
        graph.parse(str(owl_path), format="xml")
        obo_in_owl_prefix = "http://www.geneontology.org/formats/oboInOwl#"
        label_predicates = {
            rdflib.namespace.RDFS.label,
            URIRef(f"{obo_in_owl_prefix}hasExactSynonym"),
            URIRef(f"{obo_in_owl_prefix}hasRelatedSynonym"),
            URIRef(f"{obo_in_owl_prefix}hasBroadSynonym"),
        }
        labels_by_uri: dict[str, list[str]] = defaultdict(list)
        parent_uris: dict[str, list[str]] = defaultdict(list)

        for subject, predicate, object_value in graph.triples((None, None, None)):
            if predicate in label_predicates and isinstance(subject, URIRef):
                label = self._normalize_label(str(object_value))
                subject_id = str(subject)
                if label and label not in labels_by_uri[subject_id]:
                    labels_by_uri[subject_id].append(label)
        # Only named-class direct subclass links are used.
        for subject, object_value in graph.subject_objects(rdflib.namespace.RDFS.subClassOf):
            if isinstance(subject, URIRef) and isinstance(object_value, URIRef):
                parent_uris[str(subject)].append(str(object_value))

        return tuple({"id": term_id, "labels": tuple(labels), "parents": tuple(parent_uris.get(term_id, []))} for term_id, labels in labels_by_uri.items())

    def _collect_obo_candidate_labels(self, row: dict[str, Any]) -> set[str]:
        """
        Collect record-local labels for public-ontology matching.

        Args:
            row: Expansion record with terms and types.

        Returns:
            Normalized, nonempty labels of the record's terms and types.
        """
        return {
            self._normalize_label(item)
            for item in [*row.get("types", []), *row.get("terms", [])]
            if isinstance(item, str) and self._normalize_label(item)
        }

    def build_ontology_index(self, records: list[dict[str, Any]], *, source_keys: tuple[str, ...] | None = None, include_foodon_owl: bool = False) -> dict[str, Any]:
        """
        Index matching labels, synonyms and direct parent links in public ontologies.

        This method looks up the records' vocabulary in public ontologies, such as the OBO Foundry resources and
        FoodOn, and gathers their labels and direct parents so that known hierarchy links can be reused.
        Resources are downloaded on first use and cached; use a separate cache directory when changing resource
        URLs.

        Args:
            records: Expansion records containing terms and types.
            source_keys: OBO sources; None uses the standard configured sources.
            include_foodon_owl: Include the FoodOn OWL resource.

        Returns:
            Index with ``name_to_ids``, ``id_to_labels``, ``id_to_parents``, ``source_term_counts`` and
            ``matched_label_count``.

        Raises:
            ValueError: If a source key is not configured.
            RuntimeError: If FoodOn is requested and ``rdflib`` is not installed.
            urllib.error.URLError: If a resource download fails.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> records = [{"terms": [], "types": ["cell", "neuron"]}]
            >>> index = learner.build_ontology_index(records, source_keys=("cl",))
            >>> index["matched_label_count"]
            >>> # 2
        """
        if source_keys is None:
            source_keys = tuple(self.obo_source_urls)
        label_universe = set()
        for row in records:
            label_universe.update(self._collect_obo_candidate_labels(row))

        name_to_ids: dict[str, list[tuple[str, str]]] = defaultdict(list)
        id_to_labels: dict[tuple[str, str], list[str]] = defaultdict(list)
        id_to_parents: dict[tuple[str, str], list[tuple[str, str]]] = {}
        source_term_counts: dict[str, int] = {}

        # Keep parent IDs source-qualified and index only labels used by the records.
        for source_key in source_keys:
            terms = self._load_expansion_obo_source_terms(source_key)
            source_term_counts[source_key] = len(terms)
            for term in terms:
                term_key = (source_key, term["id"])
                id_to_parents[term_key] = [(source_key, parent_id) for parent_id in term["parents"]]
                labels = []
                if term["name"]:
                    labels.append(term["name"])
                labels.extend(synonym for synonym in term["synonyms"] if synonym and synonym not in labels)
                for label in labels:
                    if label not in label_universe:
                        continue
                    name_to_ids[label].append(term_key)
                    id_to_labels[term_key].append(label)

        if include_foodon_owl:
            source_key = "foodon_owl"
            foodon_terms = self._load_expansion_foodon_owl_terms()
            source_term_counts[source_key] = len(foodon_terms)
            for term in foodon_terms:
                term_key = (source_key, term["id"])
                id_to_parents[term_key] = [(source_key, parent_id) for parent_id in term["parents"]]
                for label in term["labels"]:
                    if label not in label_universe:
                        continue
                    name_to_ids[label].append(term_key)
                    id_to_labels[term_key].append(label)

        return {
            "name_to_ids": dict(name_to_ids),
            "id_to_labels": dict(id_to_labels),
            "id_to_parents": id_to_parents,
            "source_term_counts": source_term_counts,
            "matched_label_count": len(name_to_ids),
        }

    def predict_ontology_edges(self, row: dict[str, Any], obo_index: dict[str, Any]) -> list[list[str]]:
        """
        Predict direct subclass relationships using an external ontology index.

        This method proposes the subclass relations between a record's terms and types that public ontologies already contain.

        Args:
            row: Expansion record with terms and types.
            obo_index: Index from ``build_ontology_index()``.

        Returns:
            Triples ``[child, "is-a", parent]``.

        Raises:
            KeyError: If ``obo_index`` lacks ``name_to_ids``, ``id_to_labels`` or ``id_to_parents``.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> index = learner.build_ontology_index([], source_keys=())
            >>> learner.predict_ontology_edges({"terms": [], "types": ["cell"]}, index)
            >>> # []
        """
        labels = self._collect_obo_candidate_labels(row)
        name_to_ids = obo_index["name_to_ids"]
        id_to_labels = obo_index["id_to_labels"]
        id_to_parents = obo_index["id_to_parents"]
        predicted = []

        for child in sorted(labels):
            for term_key in name_to_ids.get(child, []):
                for parent_key in id_to_parents.get(term_key, []):
                    for parent in id_to_labels.get(parent_key, []):
                        if parent in labels and parent != child:
                            predicted.append([child, "is-a", parent])
        return predicted

    def predict_expansion(self, records: list[dict[str, Any]], train_records: list[dict[str, Any]] | None = None, *, method: Optional[str] = None) -> list[dict[str, Any]]:
        """
        Generate ontology extensions using a selected expansion strategy.

        This method applies lexical and contextual rules, training-based relation memory, external ontology lookup, or a combination of these approaches
        depending on the selected strategy. Candidate triples are filtered to exclude existing ontology triples and duplicates.

        Available expansion strategies:

        - ``constrained_lex``: Context-aware lexical hierarchy and term typing.
        - ``context_rules``: Explicit contextual subclass rules only.
        - ``type_link``: Context-aware lexical term typing only.
        - ``hybrid_expansion``: Combine the three rule-based components.
        - ``memorized_lexical``: Memory-based hierarchy and term typing.
        - ``memorized_lexical_strict``: Memory-based prediction with a stricter lexical hierarchy fallback threshold.
        - ``obo_direct``: Direct subclass lookup in standard OBO resources.
        - ``obo_memorized_hybrid``: Combine OBO lookup and memory-based predictions.
        - ``obo_memorized_selective``: Use memory-based hierarchy predictions only for children without OBO edges; include memory-based term typing.
        - ``obo_foodon_hybrid``: Hybrid with FoodOn OWL added.
        - ``obo_foodon_selective``: Selective hybrid with FoodOn OWL added.
        - ``obo_foodon_to_direct``: Direct lookup with FoodOn and additional OBO sources.
        - ``obo_foodon_to_terms_only``: Direct lookup plus memory-based term typing.
        - ``obo_foodon_to_hybrid``: Hybrid with FoodOn and additional OBO sources.
        - ``obo_foodon_to_selective``: Selective hybrid with those sources.
        - ``obo_foodon_to_selective_threshold_4``: Selective hybrid with lexical fallback threshold 4.0.
        - ``obo_foodon_to_selective_threshold_8``: Selective hybrid with lexical fallback threshold 8.0.

        Args:
            records: Expansion records with IDs, contexts, terms, types and initial triples.
            train_records: Labeled expansion data; None uses no training records, even after fit().
            method: Strategy from ``expansion_methods``; None uses the configured strategy.

        Returns:
            Predictions ``{"id", "extended-primitive-ontology-triples"}``, one per record.

        Raises:
            ValueError: If ``method`` is not a supported strategy.
            KeyError: If a record lacks ``id``, or ``context`` for a context-based strategy.
            RuntimeError: If a FoodOn strategy is used and ``rdflib`` is not installed.
            urllib.error.URLError: If an ontology resource download fails.

        Example::

            >>> learner = VoltIQPrimitiveLearner()
            >>> records = [{"id": "1", "context": "", "terms": ["red apple"], "types": ["apple"], "initial-primitive-ontology-triples": []}]
            >>> learner.predict_expansion(records, method="type_link")
            >>> # [{'id': '1', 'extended-primitive-ontology-triples': [['red apple', 'instance-of', 'apple']]}]
        """
        method = self.expansion_method if method is None else method
        if method not in self.expansion_methods:
            raise ValueError(f"Unknown ontology expansion method {method!r}. Expected one of: {', '.join(self.expansion_methods)}")

        # Build training-derived evidence once for all expansion records.
        parent_counts, _ = self.build_parent_statistics(train_records or [])
        relation_memory = self.build_relation_memory(train_records or [])
        obo_index = (
            self.build_ontology_index(
                records,
                source_keys=tuple(self._all_obo_source_urls)
                if method in {
                    "obo_foodon_to_direct", "obo_foodon_to_terms_only", "obo_foodon_to_hybrid", "obo_foodon_to_selective",
                    "obo_foodon_to_selective_threshold_4", "obo_foodon_to_selective_threshold_8",
                }
                else tuple(self.obo_source_urls),
                include_foodon_owl=method in {
                    "obo_foodon_hybrid", "obo_foodon_selective", "obo_foodon_to_direct", "obo_foodon_to_terms_only",
                    "obo_foodon_to_hybrid", "obo_foodon_to_selective", "obo_foodon_to_selective_threshold_4",
                    "obo_foodon_to_selective_threshold_8",
                },
            )
            if method in {
                "obo_direct", "obo_memorized_hybrid", "obo_memorized_selective", "obo_foodon_hybrid", "obo_foodon_selective",
                "obo_foodon_to_direct", "obo_foodon_to_terms_only", "obo_foodon_to_hybrid", "obo_foodon_to_selective",
                "obo_foodon_to_selective_threshold_4", "obo_foodon_to_selective_threshold_8",
            }
            else None
        )
        predictions = []
        for row in records:
            initial_triples = row.get("initial-primitive-ontology-triples", [])
            context_extensions = []
            type_extensions = []
            term_extensions = []
            memorized_extensions = []
            obo_extensions = []
            if method in {"context_rules", "hybrid_expansion"}:
                context_extensions = self.extract_context_triples(
                    row["context"],
                    terms=row.get("terms", []),
                    types=row.get("types", []),
                    initial_triples=initial_triples,
                )
            if method in {"constrained_lex", "hybrid_expansion"}:
                type_extensions = self.predict_type_extensions(
                    context=row["context"],
                    types=row.get("types", []),
                    initial_triples=initial_triples,
                    parent_counts=parent_counts,
                )
            if method in {"constrained_lex", "type_link", "hybrid_expansion"}:
                term_extensions = self.predict_term_typings(terms=row.get("terms", []), types=row.get("types", []), context=row["context"])
            if method in {"memorized_lexical", "memorized_lexical_strict"}:
                memorized_extensions = self.predict_memorized_type_extensions(
                    types=row.get("types", []),
                    relation_memory=relation_memory,
                    parent_counts=parent_counts,
                    score_threshold=self.memorized_parent_score_threshold if method == "memorized_lexical" else self.strict_memorized_parent_score_threshold,
                )
                memorized_extensions.extend(self.predict_memorized_term_typings(terms=row.get("terms", []), types=row.get("types", []), relation_memory=relation_memory))
            if method in {
                "obo_direct", "obo_memorized_hybrid", "obo_memorized_selective", "obo_foodon_hybrid", "obo_foodon_selective",
                "obo_foodon_to_direct", "obo_foodon_to_terms_only", "obo_foodon_to_hybrid", "obo_foodon_to_selective",
                "obo_foodon_to_selective_threshold_4", "obo_foodon_to_selective_threshold_8",
            }:
                obo_extensions = self.predict_ontology_edges(row, obo_index or {})
            if method in {
                "obo_memorized_hybrid", "obo_memorized_selective", "obo_foodon_hybrid", "obo_foodon_selective",
                "obo_foodon_to_hybrid", "obo_foodon_to_selective", "obo_foodon_to_selective_threshold_4",
                "obo_foodon_to_selective_threshold_8",
            }:
                threshold_by_method = {"obo_foodon_to_selective_threshold_4": 4.0, "obo_foodon_to_selective_threshold_8": 8.0}
                memorized_extensions = self.predict_memorized_type_extensions(
                    types=row.get("types", []),
                    relation_memory=relation_memory,
                    parent_counts=parent_counts,
                    score_threshold=threshold_by_method.get(method, self.memorized_parent_score_threshold),
                )
                if method in {
                    "obo_memorized_selective", "obo_foodon_selective", "obo_foodon_to_selective",
                    "obo_foodon_to_selective_threshold_4", "obo_foodon_to_selective_threshold_8",
                }:
                    # Prefer ontology-derived hierarchy edges in selective strategies.
                    obo_children = {triple[0] for triple in obo_extensions if len(triple) == 3 and triple[1] == "is-a"}
                    memorized_extensions = [
                        triple
                        for triple in memorized_extensions
                        if len(triple) != 3 or triple[1] != "is-a" or triple[0] not in obo_children
                    ]
                memorized_extensions.extend(self.predict_memorized_term_typings(terms=row.get("terms", []), types=row.get("types", []), relation_memory=relation_memory))

            if method == "context_rules":
                candidate_triples = context_extensions
            elif method == "type_link":
                candidate_triples = term_extensions
            elif method == "hybrid_expansion":
                candidate_triples = context_extensions + type_extensions + term_extensions
            elif method in {"memorized_lexical", "memorized_lexical_strict"}:
                candidate_triples = memorized_extensions
            elif method in {"obo_direct", "obo_foodon_to_direct"}:
                candidate_triples = obo_extensions
            elif method == "obo_foodon_to_terms_only":
                candidate_triples = obo_extensions + self.predict_memorized_term_typings(
                    terms=row.get("terms", []),
                    types=row.get("types", []),
                    relation_memory=relation_memory,
                )
            elif method in {
                "obo_memorized_hybrid", "obo_memorized_selective", "obo_foodon_hybrid", "obo_foodon_selective",
                "obo_foodon_to_hybrid", "obo_foodon_to_selective", "obo_foodon_to_selective_threshold_4",
                "obo_foodon_to_selective_threshold_8",
            }:
                candidate_triples = obo_extensions + memorized_extensions
            else:
                candidate_triples = type_extensions + term_extensions

            extended = self.filter_expansion_triples(candidate_triples, initial_triples)
            predictions.append({"id": row["id"], "extended-primitive-ontology-triples": extended})
        return predictions
