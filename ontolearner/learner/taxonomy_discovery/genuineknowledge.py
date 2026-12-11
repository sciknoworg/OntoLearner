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
import os
import re
import string
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple
import networkx as nx
from ...base import AutoLearner

class GenuineKnowledgeBaseTaxonomyLearner(AutoLearner):
    """
    Shared base class for the GenuineKnowledge taxonomy discovery learners.

    These learners need no training: given only the type labels of a target ontology and a short domain hint, they
    ask a chat model which labels are direct subtypes of which. This class holds what the learners share: model
    access, reading edges from model answers, caching, label clean-up and the final tidy-up of the taxonomy, which
    removes duplicates and loops. Subclasses implement ``induce_taxonomy_edges()``.

    Configure ``OPENAI_API_KEY`` and ``OPENAI_BASE_URL`` (or pass ``api_key``,
    ``base_url`` or a preconfigured ``client``) before live inference.
    """

    def __init__(
        self,
        model_id: str = "claude-opus-4-7",
        target_domain: Optional[str] = None,
        domain_hint: Optional[str] = None,
        domain_hints: Optional[Dict[str, str]] = None,
        temperature: float = 0.0,
        transitive_reduction: bool = False,
        cache_dir: Optional[str | Path] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        client: Optional[Any] = None,
        completion_fn: Optional[Callable[[str, str, List[Dict[str, str]], Dict[str, Any]], str]] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the shared model access and domain settings.

        Args:
            model_id: Chat completion model used by every LLM step.
            target_domain: Optional named target domain (a key of domain_hints) whose preset defaults are used.
            domain_hint: Short natural-language description of the target ontology; ``None`` uses the target_domain hint.
            domain_hints: Preset domain hints keyed by target domain; ``None`` uses the defaults for Archeon, Hylex, Biora and Phyra.
            temperature: Generation temperature for all LLM calls.
            transitive_reduction: Whether to remove transitive edges after cycle removal.
            cache_dir: Optional directory for caching LLM responses; ``None`` disables disk caching.
            api_key: Optional API key; ``None`` reads ``OPENAI_API_KEY``.
            base_url: Optional endpoint URL; ``None`` reads ``OPENAI_BASE_URL``.
            client: Optional preconfigured OpenAI-compatible client; when given, api_key and base_url are not used.
            completion_fn: Optional callable accepting role, model, messages and request kwargs and returning the response text.
            **kwargs: Additional arguments passed to AutoLearner.

        Raises:
            ValueError: If the target domain is unknown.
        """
        super().__init__(**kwargs)

        # Preset domain hints for the named target domains
        if domain_hints is None:
            domain_hints = {
            "Archeon": (
                "Upper-ontology-flavoured taxonomy (BFO-style: continuant vs occurrent, "
                "material vs immaterial, realizable entities like roles/plans/dispositions), "
                "with a domain overlay covering academic disciplines, academic events, "
                "identifiers, software, RDF/OWL formats, textual entities, and NFDI resources."
            ),
            "Hylex": (
                "Additive-manufacturing and materials-modeling ontology. Common semantic "
                "axes include: material subtypes; phenomena; models; modeling "
                "assumptions; physical properties; predictions; process parameters; "
                "process signatures; numerical methods; laws of physics."
            ),
            "Biora": (
                "Terms come from a large biology ontology covering biological "
                "processes, molecular functions, and cellular components."
            ),
            "Phyra": (
                "Terms come from an Earth-science ontology covering minerals, "
                "hydrology, atmospheric phenomena, and geological processes."
            ),
        }
        self.domain_hints = dict(domain_hints)

        if target_domain is not None and target_domain not in self.domain_hints:
            raise ValueError(f"Unknown target_domain: {target_domain}. Use one of {sorted(self.domain_hints)}.")

        # Model and domain
        self.model_id = model_id
        self.target_domain = target_domain
        # Fall back to a generic hint for ontologies outside the named target domains.
        self.domain_hint = domain_hint or self.domain_hints.get(target_domain, "Terms come from a single domain ontology.")

        # Generation and post-processing
        self.temperature = temperature
        self.transitive_reduction = transitive_reduction

        # Cache and model access
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.api_key = api_key
        self.base_url = base_url
        self.completion_fn = completion_fn

        # Kept private so get_config() does not copy the client; a missing client is built on the first LLM call.
        self._client = client

    @staticmethod
    def _check_template(name: str, template: str, allowed: Sequence[str], required: Sequence[str] = ()) -> str:
        """
        Return the template if its placeholders are allowed and include the required ones.

        Args:
            name: Parameter name used in error messages.
            template: Prompt template to check.
            allowed: Placeholder names the template may use.
            required: Placeholder names the template must use.

        Returns:
            The unchanged template.

        Raises:
            ValueError: If the template is malformed, uses an unknown placeholder or misses a required one.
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
        missing = [f for f in required if f not in fields]
        if missing:
            raise ValueError(f"{name} must contain " + " and ".join("{" + f + "}" for f in missing) + ".")
        return template

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Configure the chat completion model and prepare the cache directory.

        This method gets the learner ready for prediction. It can switch the chat model and creates the cache folder
        when caching is turned on. The connection to the model is opened later, on the first request.

        Args:
            model_id: Optional model identifier overriding ``model_id``.
            **kwargs: Additional framework arguments accepted for compatibility.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner(target_domain="Archeon")
            >>> learner.load(model_id="claude-opus-4-7")
            >>> learner.model_id
            >>> # 'claude-opus-4-7'
        """
        if model_id:
            self.model_id = model_id
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _taxonomy_discovery(self, data: Any, test: bool = False) -> Optional[List[Dict[str, str]]]:
        """
        Skip training or predict taxonomy relations for the type labels.

        Args:
            data: Type labels, or OntologyData whose type labels are extracted.
            test: If ``True`` predict relations; otherwise do nothing, since the learners need no training.

        Returns:
            Relations with parent and child keys when ``test`` is ``True``, else ``None``.
        """
        # The pipeline is training-free, so training data is not used.
        if not test:
            return None
        # With ontologizer=False the raw OntologyData arrives here, so extract its type labels first.
        if hasattr(data, "type_taxonomies"):
            data = self.tasks_data_former(data=data, task="taxonomy-discovery", test=True)
        return self.predict_taxonomy(data)

    def predict_taxonomy(self, types: Sequence[str]) -> List[Dict[str, str]]:
        """
        Induce, filter, and post-process is-a edges for a list of type labels.

        This method builds the taxonomy for a list of type labels. It asks the model for parent-child links, keeps only
        links between the given labels, removes duplicates and loops, and returns the result using the labels' original
        spelling.

        Args:
            types: Type labels of the target ontology.

        Returns:
            Sorted list of relations with parent and child keys.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner(target_domain="Archeon")
            >>> learner.predict_taxonomy(["Fruit", "Apple"])
            >>> # [{'parent': 'Fruit', 'child': 'Apple'}]
        """
        terms, original_labels = self.normalize_type_labels(types)
        if not terms:
            return []
        term_set = set(terms)
        # Keep only edges whose endpoints both belong to the closed type inventory.
        edges = {(parent, child) for parent, child in self.induce_taxonomy_edges(terms) if parent in term_set and child in term_set}
        relations = self.clean_taxonomy_edges(edges)
        return [
            {"parent": original_labels.get(row["parent"], row["parent"]), "child": original_labels.get(row["child"], row["child"])}
            for row in relations
        ]

    def induce_taxonomy_edges(self, terms: List[str]) -> Set[Tuple[str, str]]:
        """
        Induce raw ``(parent, child)`` edges among normalized terms.

        Args:
            terms: Normalized type labels.

        Returns:
            Set of ``(parent, child)`` edges.

        Raises:
            NotImplementedError: Always; subclasses implement this method.
        """
        raise NotImplementedError("induce_taxonomy_edges() must be implemented by the learner.")

    @staticmethod
    def normalize_type_labels(types: Iterable[str]) -> Tuple[List[str], Dict[str, str]]:
        """
        Lowercase, strip, deduplicate, and sort type labels.

        This method puts type labels into one consistent form so that the same label written differently is treated as
        one term, and remembers each label's original spelling so results can be shown as written.

        Args:
            types: Type labels in their original surface forms.

        Returns:
            Sorted normalized terms and a mapping back to the first original label.

        Example::

            >>> GenuineKnowledgeBaseTaxonomyLearner.normalize_type_labels(["Model ", "model", "Process"])
            >>> # (['model', 'process'], {'model': 'Model ', 'process': 'Process'})
        """
        original_labels: Dict[str, str] = {}
        for label in types:
            if not isinstance(label, str) or not label.strip():
                continue
            original_labels.setdefault(label.strip().lower(), label)
        return sorted(original_labels), original_labels

    def call_llm(self, role: str, messages: List[Dict[str, str]], max_tokens: int) -> str:
        """
        Send one chat completion request for a pipeline step.

        This method sends a chat conversation to the configured model and returns its answer. Each step of the learners
        calls the model through this method; retrying failed requests is left to the step that asked.

        Args:
            role: Pipeline step name, such as ``induction``, ``pattern``, ``qualifier``, ``substitution``, ``extraction`` or ``verification``.
            messages: Chat messages containing role and content fields.
            max_tokens: Response token limit.

        Returns:
            Model response text.

        Raises:
            TypeError: If ``completion_fn`` does not return a string.
            EnvironmentError: If no API key or client is configured for live inference.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner(target_domain="Archeon")
            >>> learner.call_llm("induction", [{"role": "user", "content": "List edges."}], max_tokens=16)
            >>> # '[]'
        """
        kwargs = dict(model=self.model_id, messages=messages, max_tokens=max_tokens, temperature=self.temperature)
        if self.completion_fn is not None:
            # An injected backend bypasses client creation and retry handling.
            response = self.completion_fn(role, self.model_id, messages, kwargs)
            if not isinstance(response, str):
                raise TypeError("completion_fn must return a string.")
            return response
        result = self._get_client().chat.completions.create(**kwargs)
        return result.choices[0].message.content or ""

    def _with_retries(self, fn: Callable[[], Any], attempts: int, backoff_cap: float = 20.0) -> Any:
        """
        Run a step, retrying any failure with exponential backoff.

        Args:
            fn: Step to run.
            attempts: Maximum number of attempts.
            backoff_cap: Maximum wait in seconds between attempts.

        Returns:
            The step's result.

        Raises:
            RuntimeError: If every attempt fails.
        """
        last_error = None
        for attempt in range(attempts):
            try:
                return fn()
            except Exception as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    time.sleep(min(2 ** attempt, backoff_cap))
        raise RuntimeError(f"All {attempts} attempts failed: {last_error}") from last_error

    def _get_client(self) -> Any:
        """
        Return the configured client or lazily build an OpenAI client.

        Returns:
            OpenAI-compatible chat completion client.

        Raises:
            EnvironmentError: If no client or API key is configured.
        """
        if self._client is None:
            from openai import OpenAI
            api_key = self.api_key or os.getenv("OPENAI_API_KEY")
            if not api_key:
                raise EnvironmentError("Set OPENAI_API_KEY or pass api_key for live inference.")
            self._client = OpenAI(api_key=api_key, base_url=self.base_url or os.getenv("OPENAI_BASE_URL") or None)
        return self._client

    @staticmethod
    def parse_taxonomy_edges(text: str, term_set: Set[str], strict: bool = False) -> Set[Tuple[str, str]]:
        """
        Parse a JSON array of parent/child objects into in-vocabulary edges.

        This method reads a model answer and pulls out the parent-child links it lists, keeping only links whose two
        labels both belong to the given vocabulary.

        Args:
            text: Model response containing a JSON array.
            term_set: Normalized terms allowed as edge endpoints.
            strict: Whether to raise when no valid JSON array is found.

        Returns:
            Set of ``(parent, child)`` edges whose endpoints are both in term_set.

        Raises:
            ValueError: If strict is True and the response has no valid JSON array.

        Example::

            >>> GenuineKnowledgeBaseTaxonomyLearner.parse_taxonomy_edges('[{"parent": "Fruit", "child": "apple"}]', {"fruit", "apple"})
            >>> # {('fruit', 'apple')}
        """
        text = (text or "").strip()
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            if strict:
                raise ValueError(f"No JSON array in model output: {text[:200]!r}")
            return set()
        try:
            rows = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            if strict:
                raise
            return set()
        edges: Set[Tuple[str, str]] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            parent = (row.get("parent") or "").strip().lower()
            child = (row.get("child") or "").strip().lower()
            if parent and child and parent != child and parent in term_set and child in term_set:
                edges.add((parent, child))
        return edges

    @staticmethod
    def _extract_json(text: str) -> Any:
        """
        Strip Markdown code fences and decode a JSON payload.

        Args:
            text: Model response, optionally fenced.

        Returns:
            Decoded JSON value.
        """
        raw = (text or "").strip()
        raw = re.sub(r"^```(?:json)?", "", raw).strip()
        raw = re.sub(r"```$", "", raw).strip()
        return json.loads(raw)

    def _cache_path(self, stage: str, payload: Any, suffix: str = ".json") -> Optional[Path]:
        """
        Return a cache file keyed by the step, model, and request payload.

        Args:
            stage: Pipeline step name used as the file prefix.
            payload: Request payload hashed into the file name.
            suffix: File extension.

        Returns:
            Cache file path, or ``None`` when caching is disabled.
        """
        if self.cache_dir is None:
            return None
        digest = hashlib.sha256(
            json.dumps([stage, self.model_id, payload], ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:20]
        return self.cache_dir / f"{stage}_{digest}{suffix}"

    @staticmethod
    def _read_cache(path: Optional[Path]) -> Optional[Any]:
        """
        Read a JSON cache file when it exists.

        Args:
            path: Cache file path, or ``None``.

        Returns:
            Cached data, or ``None`` if the file is missing or unreadable.
        """
        if path is None or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_cache(path: Optional[Path], data: Any) -> None:
        """
        Write a JSON cache file when caching is enabled.

        Args:
            path: Cache file path, or ``None`` to skip writing.
            data: JSON-serializable data to store.
        """
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def clean_taxonomy_edges(self, edges: Iterable[Tuple[str, str]]) -> List[Dict[str, str]]:
        """
        Deduplicate edges, remove cycles, optionally apply transitive reduction, and sort the edges.

        This method turns a raw list of parent-child links into a clean taxonomy. Repeated links are merged, loops are
        broken by dropping their weakest link, shortcut links can optionally be removed, and the result is sorted.

        Args:
            edges: ``(parent, child)`` edges, possibly with duplicates and cycles.

        Returns:
            Sorted list of relations with parent and child keys.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner()
            >>> learner.clean_taxonomy_edges([("a", "b"), ("b", "a"), ("b", "c")])
            >>> # [{'parent': 'b', 'child': 'a'}, {'parent': 'b', 'child': 'c'}]
        """
        graph = nx.DiGraph()
        for parent, child in edges:
            if graph.has_edge(parent, child):
                graph[parent][child]["weight"] += 1
            else:
                graph.add_edge(parent, child, weight=1)
        # Break one cycle at a time until every strongly connected component is a single node.
        changed = True
        while changed:
            changed = False
            for component in list(nx.strongly_connected_components(graph)):
                if len(component) <= 1:
                    continue
                candidates = sorted(graph.subgraph(component).edges(data=True), key=lambda edge: (edge[2]["weight"], edge[0], edge[1]))
                graph.remove_edge(candidates[0][0], candidates[0][1])
                changed = True
                break
        if self.transitive_reduction:
            graph = nx.transitive_reduction(graph)
        return sorted(({"parent": parent, "child": child} for parent, child in graph.edges()), key=lambda row: (row["parent"], row["child"]))

class GenuineKnowledgeSingleShotLearner(GenuineKnowledgeBaseTaxonomyLearner):
    """
    Single-shot LLM taxonomy induction for small type inventories.

    This learner shows the model the complete list of type labels at once, so it can compare every label with its siblings,
    and asks for all direct is-a links in a single answer. The Archeon and Hylex presets use this learner.
    ``build_induction_prompt(types)`` shows the prompt for a type list.

    Example::

        >>> learner = GenuineKnowledgeSingleShotLearner(target_domain="Archeon")
        >>> learner.load()
        >>> learner.fit(train_data, task="taxonomy-discovery")
        >>> predictions = learner.predict(test_data, task="taxonomy-discovery")
    """

    def __init__(
        self,
        model_id: str = "claude-opus-4-7",
        target_domain: Optional[str] = None,
        domain_hint: Optional[str] = None,
        edge_count_range: Optional[Tuple[int, int]] = None,
        edge_count_ranges: Optional[Dict[str, Tuple[int, int]]] = None,
        max_tokens: int = 16000,
        system_prompt: Optional[str] = None,
        user_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the single-shot induction learner.

        Literal braces in custom templates must be escaped as ``{{`` and ``}}``.

        Args:
            model_id: Chat completion model used for induction.
            target_domain: Optional named target domain whose preset hint and edge count range are used.
            domain_hint: Short natural-language description of the target ontology; ``None`` uses the target_domain hint.
            edge_count_range: Approximate minimum and maximum number of edges requested from the model; ``None`` uses the target_domain range, or (150, 250).
            edge_count_ranges: Preset edge count ranges keyed by target domain; ``None`` uses the defaults for Archeon and Hylex.
            max_tokens: Response token limit for the induction call.
            system_prompt: System template with ``{domain}`` and ``{terms}``; ``None`` uses the default.
            user_prompt: User template with ``{min_edges}`` and ``{max_edges}``; ``None`` uses the default.
            **kwargs: Shared settings passed to GenuineKnowledgeBaseTaxonomyLearner.

        Raises:
            ValueError: If the edge count range, token limit, or a prompt template is invalid.
        """
        super().__init__(model_id=model_id, target_domain=target_domain, domain_hint=domain_hint, **kwargs)

        # Preset edge count ranges for the named target domains
        if edge_count_ranges is None:
            edge_count_ranges = {"Archeon": (150, 250), "Hylex": (200, 350)}
        self.edge_count_ranges = dict(edge_count_ranges)

        if edge_count_range is None:
            edge_count_range = self.edge_count_ranges.get(target_domain, (150, 250))
        if len(edge_count_range) != 2 or not 0 < edge_count_range[0] <= edge_count_range[1]:
            raise ValueError("edge_count_range must be a (min, max) pair of positive integers.")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive.")

        # Induction
        self.edge_count_range = tuple(edge_count_range)
        self.max_tokens = max_tokens

        # Prompts
        if system_prompt is None:
            system_prompt = """You are an ontology curator.

Domain: {domain}

Below is the COMPLETE term list for this domain. Study it carefully and
identify the semantic axes the ontology uses.

Terms:
{terms}
"""
        self.system_prompt = self._check_template("system_prompt", system_prompt, ("domain", "terms"), ("terms",))

        if user_prompt is None:
            user_prompt = """From the term list above, output ALL DIRECT is-a
edges (parent -> child) among the terms.

Rules:
- Use term strings EXACTLY as they appear (lowercase, spaces preserved).
- Only DIRECT edges: no transitive/redundant edges.
- A child may appear under multiple direct parents when multiple axes apply.
- Emit around {min_edges}-{max_edges} edges to cover the full hierarchy.
- Return ONE JSON array of objects: [{{"parent": "...", "child": "..."}}, ...]
- No prose, no code fences - the JSON array only.
"""
        self.user_prompt = self._check_template("user_prompt", user_prompt, ("min_edges", "max_edges"), ())

    def build_induction_prompt(self, terms: List[str]) -> List[Dict[str, str]]:
        """
        Build the single-shot induction messages for a term list.

        This method assembles the messages sent to the model: the domain description with the complete term list, and
        the instruction to return all direct is-a links.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            System and user chat messages.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner(domain_hint="Food taxonomy.")
            >>> [message["role"] for message in learner.build_induction_prompt(["apple", "fruit"])]
            >>> # ['system', 'user']
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        return [
            {"role": "system", "content": self.system_prompt.format(
                domain=self.domain_hint, terms="\n".join(f"- {term}" for term in terms))},
            {"role": "user", "content": self.user_prompt.format(
                min_edges=self.edge_count_range[0], max_edges=self.edge_count_range[1])},
        ]

    def induce_taxonomy_edges(self, terms: List[str]) -> Set[Tuple[str, str]]:
        """
        Induce direct is-a edges with one LLM call over the complete term list.

        This method asks the model once for all direct is-a links among the terms and keeps the ones between known terms.
        Answers are cached, so running it again on the same terms does not call the model.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            Set of ``(parent, child)`` edges among the terms.

        Raises:
            ValueError: If the model response contains no valid JSON array.

        Example::

            >>> learner = GenuineKnowledgeSingleShotLearner(target_domain="Archeon")
            >>> learner.induce_taxonomy_edges(["apple", "fruit"])
            >>> # {('fruit', 'apple')}
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        messages = self.build_induction_prompt(terms)
        # Reuse cached edges so re-runs skip the API call.
        cache_path = self._cache_path("single_shot", messages)
        cached = self._read_cache(cache_path)
        if cached is not None:
            return {(parent, child) for parent, child in cached["edges"]}
        # A single call lets request and parsing errors propagate.
        edges = self.parse_taxonomy_edges(self.call_llm("induction", messages, max_tokens=self.max_tokens), set(terms), strict=True)
        self._write_cache(cache_path, {"model": self.model_id, "edges": sorted(edges)})
        return edges

class GenuineKnowledgeHybridLearner(GenuineKnowledgeBaseTaxonomyLearner):
    """
    Hybrid rule and LLM taxonomy induction for large type inventories.

    This learner combines two recall engines with one precision filter, and
    the Biora and Phyra presets use it:

    - Stage 0: the LLM induces a surface-pattern schema from a stratified term sample.
    - Stage 1: the schema compiles into eight surface rules (F1-F8) applied to cheap candidate pairs.
    - Stage 2: terms are clustered with sentence embeddings and K-Means, and the LLM extracts edges per cluster batch.
    - Stage 3: every candidate edge is verified with a strict per-edge yes/no LLM question.
    - Stage 4: verified edges are deduplicated and cycles are removed.

    Example::

        >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
        >>> learner.load()
        >>> learner.fit(train_data, task="taxonomy-discovery")
        >>> predictions = learner.predict(test_data, task="taxonomy-discovery")
    """

    def __init__(
        self,
        model_id: str = "claude-opus-4-7",
        target_domain: Optional[str] = None,
        domain_hint: Optional[str] = None,
        pattern_sample_size: int = 400,
        include_seed_edges: Optional[bool] = None,
        embedding_model_id: str = "sentence-transformers/all-MiniLM-L6-v2",
        embedding_fn: Optional[Callable[[List[str]], Any]] = None,
        device: Optional[str] = None,
        batch_size: int = 300,
        max_workers: int = 16,
        pattern_max_tokens: int = 4096,
        qualifier_max_tokens: int = 800,
        substitution_max_tokens: int = 2000,
        extraction_max_tokens: int = 16000,
        verification_max_tokens: int = 8,
        pattern_prompt: Optional[str] = None,
        qualifier_prompt: Optional[str] = None,
        substitution_prompt: Optional[str] = None,
        extraction_system_prompt: Optional[str] = None,
        extraction_prompt: Optional[str] = None,
        verification_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the hybrid rule and LLM induction learner.

        Literal braces in templates formatted with ``str.format()`` must be escaped as ``{{`` and ``}}``.

        Args:
            model_id: Chat completion model used by every LLM step.
            target_domain: Optional named target domain whose preset hint and seed-edge setting are used.
            domain_hint: Short natural-language description of the target ontology; ``None`` uses the target_domain hint.
            pattern_sample_size: Maximum number of terms shown to the pattern inducer.
            include_seed_edges: Whether to add the LLM hierarchy seed edges directly to the rule candidates; ``None`` enables it only for the Phyra preset.
            embedding_model_id: Sentence embedding model used to cluster terms into batches.
            embedding_fn: Optional callable mapping terms to an embedding matrix, used instead of embedding_model_id.
            device: Optional device for the embedding model; ``None`` selects it automatically.
            batch_size: Maximum number of terms per LLM extraction batch.
            max_workers: Thread-pool size for batched extraction and per-edge verification.
            pattern_max_tokens: Response token limit for pattern schema induction.
            qualifier_max_tokens: Response token limit for qualifier-phrase mining.
            substitution_max_tokens: Response token limit for substitution mining.
            extraction_max_tokens: Response token limit for each extraction batch.
            verification_max_tokens: Response token limit for each edge verification.
            pattern_prompt: Pattern schema template with ``{domain_hint}`` and ``{term_sample}``; ``None`` uses the default.
            qualifier_prompt: Qualifier-phrase template with ``{sample_block}``; ``None`` uses the default.
            substitution_prompt: Substitution template with ``{domain_hint}`` and ``{last_words}``; ``None`` uses the default.
            extraction_system_prompt: Batch extraction system template with ``{domain}`` and ``{terms}``; ``None`` uses the default.
            extraction_prompt: Batch extraction user instruction; ``None`` uses the default.
            verification_prompt: Verification template with ``{domain_hint}``, ``{parent}`` and ``{child}``; ``None`` uses the default.
            **kwargs: Shared settings passed to GenuineKnowledgeBaseTaxonomyLearner.

        Raises:
            ValueError: If a size, token limit, worker count, or prompt template is invalid.
        """
        super().__init__(model_id=model_id, target_domain=target_domain, domain_hint=domain_hint, **kwargs)
        if min(pattern_sample_size, batch_size, max_workers) < 1:
            raise ValueError("pattern_sample_size, batch_size and max_workers must be positive.")
        if min(pattern_max_tokens, qualifier_max_tokens, substitution_max_tokens, extraction_max_tokens, verification_max_tokens) < 1:
            raise ValueError("Token limits must be positive.")

        # Pattern induction and rule engine
        self.pattern_sample_size = pattern_sample_size
        self.include_seed_edges = target_domain == "Phyra" if include_seed_edges is None else include_seed_edges

        # Batched extraction and verification
        self.embedding_model_id = embedding_model_id
        self.embedding_fn = embedding_fn
        self.device = device
        self.batch_size = batch_size
        self.max_workers = max_workers

        # Token limits
        self.pattern_max_tokens = pattern_max_tokens
        self.qualifier_max_tokens = qualifier_max_tokens
        self.substitution_max_tokens = substitution_max_tokens
        self.extraction_max_tokens = extraction_max_tokens
        self.verification_max_tokens = verification_max_tokens

        # Prompts
        if pattern_prompt is None:
            pattern_prompt = """You are analysing a scientific ontology to help extract
its is-a taxonomy from a flat term list.

Domain hint: {domain_hint}

Below is a stratified sample of the term list (one per line):
{term_sample}

Your task is to identify SURFACE-FORM patterns that suggest is-a
relationships. Do NOT invent any pairs; only describe patterns that are
visible in the term names above.

Return a single JSON object with these fields:

{{
  "modifiers": [
    "leading modifier tokens (each ends with a space) such that removing
     them yields a more general term in the list. Examples:
     'positive regulation of ', 'crystalline ', 'abyssal '."
  ],
  "family_heads": [
    "head-noun family words (last word of many multi-word terms).
     Examples: 'process', 'activity', 'model', 'property', 'trench'."
  ],
  "anchor_suffixes": [
    "multi-word suffixes (each STARTING with a space) that mark broad
     anchor classes. Examples: ' modeling assumption', ' physical property'."
  ],
  "suffix_to_parent": {{
    "tail-suffix (starting with a space) -> MORE GENERAL PARENT TERM
     that must also appear in the list. Only include when the parent is
     a distinct broader class, not just the suffix word."
  }},
  "token_substitutions": [
    {{"from": "catabolic process", "to": "metabolic process"}},
    {{"from": "biosynthetic process", "to": "metabolic process"}}
  ],
  "hierarchy_seed": {{
    "parent-term -> list of direct children (all in the list). Include
     only the 10-30 highest-confidence parents; keep each list under 20."
  }},
  "single_token_anchor": "a short generic term in the list that would
     naturally parent dozens of single-word specialisations (chemical
     species, plant taxa, minerals). Return null if there is no such term."
}}

Rules:
- Return AT MOST 30 items per list.
- Do NOT repeat similar entries.
- Return ONLY the JSON, no prose. Keep it under 3000 characters.

Answer:"""
        self.pattern_prompt = self._check_template("pattern_prompt", pattern_prompt, ("domain_hint", "term_sample"), ("term_sample",))

        if qualifier_prompt is None:
            qualifier_prompt = """You are an ontology curator. Below are long terms
from a scientific ontology.

{sample_block}

Some terms contain qualifier phrases indicating they are more specific
versions of a shorter term (for example, "protein binding involved in
cell adhesion" is more specific than "protein binding").

Identify the connector phrases in this ontology that mark such
qualifier-driven specialisations. A connector phrase is a short
expression (like "involved in", "to", " in response to", "via") that
appears in the middle of a term and separates a general parent term
from a specific qualifier suffix.

Return a JSON array of connector phrases (each STARTING with a space
and ENDING with a space). Maximum 15 items. Return [] if none.

Answer:"""
        self.qualifier_prompt = self._check_template("qualifier_prompt", qualifier_prompt, ("sample_block",), ("sample_block",))

        if substitution_prompt is None:
            substitution_prompt = """You are an ontology expert.

Domain hint: {domain_hint}

Below is a list of last-word tokens that appear at the end of many terms
in this ontology (each token appears at least a few times):

{last_words}

Identify pairs of last-words (A, B) where terms ending in " A" are
usually is-a a term ending in " B" (i.e. A is a specialisation of B).
Examples: "assembly" is-a "organization"; "import" is-a "transport".

Rules:
- Only include pairs where the substitution is a STANDARD specific-to-
  general relationship for this domain.
- Do NOT include pairs where A equals B.
- Return AT MOST 30 pairs as [{{"from":"A","to":"B"}}, ...]. Nothing else.

Answer:"""
        self.substitution_prompt = self._check_template("substitution_prompt", substitution_prompt, ("domain_hint", "last_words"), ("last_words",))

        if extraction_system_prompt is None:
            extraction_system_prompt = """You are an ontology curator.

Domain: {domain}

Below is a related group of terms drawn from this ontology (clustered by
semantic similarity in embedding space).

Terms:
{terms}
"""
        self.extraction_system_prompt = self._check_template("extraction_system_prompt", extraction_system_prompt, ("domain", "terms"), ("terms",))

        if extraction_prompt is None:
            extraction_prompt = """From the term list above, output ALL DIRECT is-a
edges (parent -> child) that hold among these terms.

Rules:
- Use term strings EXACTLY as they appear (lowercase, punctuation preserved).
- Only DIRECT immediate is-a — no transitive/redundant edges.
- A child may have multiple direct parents when multiple axes apply.
- Only propose an edge if you are confident the child is a proper subtype
  of the parent. Skip uncertain cases.
- Return ONE JSON array of objects: [{"parent": "...", "child": "..."}, ...]
- No prose, no code fences — the JSON array only.
"""
        self.extraction_prompt = extraction_prompt

        if verification_prompt is None:
            verification_prompt = """You are an ontology curator. Answer only "yes" or "no".

Domain hint: {domain_hint}

Two terms:
  Child term: {child}
  Candidate parent: {parent}

Question: Is "{parent}" the MOST SPECIFIC direct is-a parent of "{child}"?
Say "no" if a more specific intermediate class is standard in this domain
(for example: between "X" and "positive regulation of X" there is usually
"regulation of X"; between "quality" and "material property" there may be
"physical property"). Only answer "yes" if you cannot think of a more
specific intermediate class from this domain that would sit between them.

Answer:"""
        self.verification_prompt = self._check_template("verification_prompt", verification_prompt, ("domain_hint", "parent", "child"), ("parent", "child"))

        # Built lazily during prediction
        self._embedding_model = None
        self._verdicts: Dict[Tuple[str, str], str] = {}
        self._verdict_lock = threading.Lock()
        self._verdict_source: Optional[Path] = None
        self._verdicts_loaded = False

    def induce_taxonomy_edges(self, terms: List[str]) -> Set[Tuple[str, str]]:
        """
        Run the pattern, rule, extraction, and verification steps.

        This method proposes links in two ways, from naming rules and from model answers on groups of similar terms, and
        keeps only the links that the model then confirms one by one.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            Set of verified ``(parent, child)`` edges.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.induce_taxonomy_edges(["metabolic process", "process"])
            >>> # {('process', 'metabolic process')}
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        term_set = set(terms)
        # Induce the pattern schema and apply the surface rules.
        patterns = self.induce_surface_patterns(terms)
        rule_edges = set(self.generate_rule_candidates(terms, patterns))
        if self.include_seed_edges:
            # Seed edges proposed by the pattern inducer enter the candidate pool directly.
            for parent, children in (patterns.get("hierarchy_seed") or {}).items():
                for child in children:
                    if parent != child and parent in term_set and child in term_set:
                        rule_edges.add((parent.lower(), child.lower()))
        # Extract edges from embedding-clustered batches.
        batch_edges = self.extract_cluster_edges(terms)
        # Keep only the candidate edges the model verifies.
        candidates = {(p, c) for p, c in rule_edges | batch_edges if p in term_set and c in term_set}
        return self.verify_taxonomy_edges(candidates)

    def induce_surface_patterns(self, terms: List[str]) -> Dict[str, Any]:
        """
        Induce the surface-pattern schema consumed by the rule engine.

        This method asks the model to describe how the ontology names its terms, for example which leading words make a
        term more specific or which word endings mark a family of terms. It also asks for common specific-to-general word
        swaps and for connector phrases. If a request fails, the related part of the schema is left empty.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            Schema with ``modifiers``, ``family_heads``, ``anchor_suffixes``, ``suffix_to_parent``,
            ``token_substitutions``, ``hierarchy_seed``, ``single_token_anchor`` and ``qualifier_phrases`` fields.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.induce_surface_patterns(["metabolic process", "process"])["family_heads"]
            >>> # ['process']
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        prompt = self.pattern_prompt.format(domain_hint=self.domain_hint, term_sample="\n".join(f"- {term}" for term in self._sample_terms(terms)))
        cache_path = self._cache_path("patterns", [prompt, terms])
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached

        def induce() -> Dict[str, Any]:
            schema = self._coerce_schema(self._extract_json(self._request_json("pattern", prompt, self.pattern_max_tokens)))
            # Merge the substitution miner output into the schema substitutions.
            existing = {(row["from"], row["to"]) for row in schema["token_substitutions"]}
            for row in self._induce_substitutions(terms):
                if (row["from"], row["to"]) not in existing:
                    schema["token_substitutions"].append(row)
                    existing.add((row["from"], row["to"]))
            schema["qualifier_phrases"] = self._induce_qualifier_phrases(terms)
            return schema

        try:
            schema = self._with_retries(induce, 5)
        except RuntimeError:
            return self._empty_schema()
        self._write_cache(cache_path, schema)
        return schema

    def _request_json(self, role: str, prompt: str, max_tokens: int) -> str:
        """
        Send a schema-mining prompt as system message and request JSON.

        Args:
            role: Pipeline step name.
            prompt: Schema-mining prompt.
            max_tokens: Response token limit.

        Returns:
            Model response text.
        """
        return self.call_llm(role, [{"role": "system", "content": prompt}, {"role": "user", "content": "Return the JSON now."}], max_tokens=max_tokens)

    def _sample_terms(self, terms: List[str]) -> List[str]:
        """
        Sample terms for pattern induction, favouring short top-level terms.

        Args:
            terms: Normalized terms.

        Returns:
            At most ``pattern_sample_size`` terms.
        """
        k = self.pattern_sample_size
        if len(terms) <= k:
            return list(terms)
        short = [t for t in terms if len(t.split()) <= 2]
        long_terms = [t for t in terms if len(t.split()) > 2]
        if len(short) >= k:
            return short[::max(1, len(short) // k)][:k]
        remaining = k - len(short)
        return short + long_terms[::max(1, len(long_terms) // remaining)][:remaining]

    def _induce_qualifier_phrases(self, terms: List[str]) -> List[str]:
        """
        Mine connector phrases that separate a parent term from a qualifier.

        Args:
            terms: Normalized terms.

        Returns:
            Lowercase connector phrases padded with spaces, or an empty list if mining fails.
        """
        long_terms = [t for t in terms if len(t.split()) >= 5][:150]
        if len(long_terms) < 10:
            return []
        prompt = self.qualifier_prompt.format(sample_block="\n".join(f"- {t}" for t in long_terms))

        def mine() -> List[str]:
            phrases: List[str] = []
            for row in self._extract_json(self._request_json("qualifier", prompt, self.qualifier_max_tokens)):
                if not isinstance(row, str) or not row.strip():
                    continue
                # Pad connector phrases with spaces so they only match whole words.
                phrase = f" {row.strip()} ".lower()
                if phrase not in phrases:
                    phrases.append(phrase)
            return phrases

        try:
            return self._with_retries(mine, 4)
        except RuntimeError:
            return []

    def _induce_substitutions(self, terms: List[str]) -> List[Dict[str, str]]:
        """
        Mine specific-to-general last-word substitutions.

        Args:
            terms: Normalized terms.

        Returns:
            Substitutions with ``from`` and ``to`` keys, or an empty list if mining fails.
        """
        last_words: Counter[str] = Counter(t.split()[-1] for t in terms if len(t.split()) >= 2)
        top_words = [w for w, n in last_words.most_common(50) if n >= 3]
        if not top_words:
            return []
        prompt = self.substitution_prompt.format(domain_hint=self.domain_hint, last_words=", ".join(top_words))

        def mine() -> List[Dict[str, str]]:
            substitutions: List[Dict[str, str]] = []
            for row in self._extract_json(self._request_json("substitution", prompt, self.substitution_max_tokens)):
                if not isinstance(row, dict):
                    continue
                source, target = row.get("from"), row.get("to")
                if isinstance(source, str) and isinstance(target, str) and source and target and source != target:
                    substitutions.append({"from": source.lower().strip(), "to": target.lower().strip()})
            return substitutions

        try:
            return self._with_retries(mine, 4)
        except RuntimeError:
            return []

    @staticmethod
    def _coerce_schema(obj: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate and lowercase the LLM pattern schema fields.

        Args:
            obj: Raw pattern schema from the model.

        Returns:
            Schema with validated, lowercased fields.
        """
        suffix_to_parent: Dict[str, str] = {}
        for key, value in (obj.get("suffix_to_parent", {}) or {}).items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            # Skip comment-like keys, empty parents, and self-mapping suffixes.
            if key.startswith("//") or not value.strip() or key.lower().strip() == value.lower():
                continue
            suffix_to_parent[key.lower()] = value.lower()
        substitutions = [
            {"from": row["from"].lower(), "to": row["to"].lower()}
            for row in obj.get("token_substitutions", []) or []
            if isinstance(row, dict) and isinstance(row.get("from"), str) and isinstance(row.get("to"), str)
        ]
        hierarchy_seed: Dict[str, List[str]] = {}
        for key, values in (obj.get("hierarchy_seed", {}) or {}).items():
            if not isinstance(key, str) or key.startswith("//") or not isinstance(values, list):
                continue
            children = [child.lower() for child in values if isinstance(child, str) and child]
            if children:
                hierarchy_seed[key.lower()] = children
        anchor = obj.get("single_token_anchor")
        return {
            "modifiers": [x for x in obj.get("modifiers", []) if isinstance(x, str)],
            "family_heads": [x.lower() for x in obj.get("family_heads", []) if isinstance(x, str)],
            "anchor_suffixes": [x for x in obj.get("anchor_suffixes", []) if isinstance(x, str)],
            "suffix_to_parent": suffix_to_parent,
            "token_substitutions": substitutions,
            "hierarchy_seed": hierarchy_seed,
            "single_token_anchor": str(anchor).lower() if anchor else None,
        }

    @staticmethod
    def _empty_schema() -> Dict[str, Any]:
        """
        Return a pattern schema with every field empty.

        Returns:
            Empty pattern schema.
        """
        return {
            "modifiers": [], "family_heads": [], "anchor_suffixes": [], "suffix_to_parent": {},
            "token_substitutions": [], "qualifier_phrases": [], "hierarchy_seed": {}, "single_token_anchor": None,
        }

    def build_surface_rules(self, patterns: Dict[str, Any]) -> List[Tuple[str, Callable[[str, str], Optional[str]]]]:
        """
        Compile the pattern schema into the eight surface rules F1-F8.

        This method turns the naming patterns into eight simple rules. Each rule looks at a pair of terms and says which
        one, if either, is the parent of the other, judging only from how the terms are worded.

        Args:
            patterns: Pattern schema returned by ``induce_surface_patterns()``.

        Returns:
            List of rule names and rule callables. Each rule receives a term pair ``(a, b)`` and returns ``"child"`` when
            b is-a a, ``"parent"`` when a is-a b, or ``None`` to abstain.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.")
            >>> rules = dict(learner.build_surface_rules({"modifiers": ["positive regulation of "]}))
            >>> rules["F2_modifier_drop"]("growth", "positive regulation of growth")
            >>> # 'child'
        """
        modifiers = tuple(patterns.get("modifiers") or ())
        family_heads = set(patterns.get("family_heads") or ())
        single_token_anchor = patterns.get("single_token_anchor")
        suffix_to_parent = dict(patterns.get("suffix_to_parent") or {})
        substitutions = list(patterns.get("token_substitutions") or [])
        qualifier_phrases = list(patterns.get("qualifier_phrases") or [])
        hierarchy_pairs = {
            (parent.lower(), child.lower())
            for parent, children in (patterns.get("hierarchy_seed") or {}).items()
            for child in children if parent != child
        }
        single_token_re = re.compile(r"^[a-z][a-z0-9\-']{4,}(\s*\([^)]+\))?$")

        def head_noun(a: str, b: str) -> Optional[str]:
            # F1: a is a proper multi-word suffix of b.
            a_tokens, b_tokens = a.split(), b.split()
            if len(a_tokens) < len(b_tokens) and b_tokens[-len(a_tokens):] == a_tokens:
                return "child"
            return None

        def modifier_drop(a: str, b: str) -> Optional[str]:
            # F2: removing a leading modifier from b yields a.
            for modifier in modifiers:
                if b.startswith(modifier) and b[len(modifier):] == a:
                    return "child"
            return None

        def single_token_anchor_rule(a: str, b: str) -> Optional[str]:
            # F3: the generic anchor parents single-token specialisations.
            if not single_token_anchor:
                return None
            if a == single_token_anchor and b != a and single_token_re.match(b):
                return "child"
            if b == single_token_anchor and a != b and single_token_re.match(a):
                return "parent"
            return None

        def shared_head(a: str, b: str) -> Optional[str]:
            # F4: terms sharing a family head word; the shorter one is the parent.
            a_tokens, b_tokens = a.split(), b.split()
            if len(a_tokens) < 2 or len(b_tokens) < 2 or a == b:
                return None
            if a_tokens[-1] != b_tokens[-1] or a_tokens[-1] not in family_heads:
                return None
            if len(a_tokens) < len(b_tokens):
                return "child"
            if len(b_tokens) < len(a_tokens):
                return "parent"
            return None

        def suffix_class(a: str, b: str) -> Optional[str]:
            # F5: a term ending in a known tail suffix is-a the mapped broader parent.
            for suffix, parent in suffix_to_parent.items():
                if not suffix or not parent:
                    continue
                if a == parent and b.endswith(suffix) and b != parent and b != suffix.strip():
                    return "child"
                if b == parent and a.endswith(suffix) and a != parent and a != suffix.strip():
                    return "parent"
            return None

        def token_substitution(a: str, b: str) -> Optional[str]:
            # F6: replacing a specific tail token with its general form yields the parent.
            for row in substitutions:
                source, target = row.get("from"), row.get("to")
                if not source or not target:
                    continue
                if (b.endswith(" " + source) or b == source) and b[:-len(source)] + target == a:
                    return "child"
                if (a.endswith(" " + source) or a == source) and a[:-len(source)] + target == b:
                    return "parent"
            return None

        def hierarchy_seed(a: str, b: str) -> Optional[str]:
            # F7: the pair was proposed as a high-confidence seed edge.
            if (a, b) in hierarchy_pairs:
                return "child"
            if (b, a) in hierarchy_pairs:
                return "parent"
            return None

        def qualifier_phrase(a: str, b: str) -> Optional[str]:
            # F8: the text before a qualifier connector is the parent term.
            for term, other, verdict in ((b, a, "child"), (a, b, "parent")):
                for phrase in qualifier_phrases:
                    if phrase in term and term.split(phrase, 1)[0] == other:
                        return verdict
            return None

        return [
            ("F1_head_noun", head_noun),
            ("F2_modifier_drop", modifier_drop),
            ("F3_single_token_anchor", single_token_anchor_rule),
            ("F4_shared_head", shared_head),
            ("F5_suffix_class", suffix_class),
            ("F6_token_substitution", token_substitution),
            ("F7_hierarchy_seed", hierarchy_seed),
            ("F8_qualifier_phrase", qualifier_phrase),
        ]

    def _iter_candidate_pairs(self, terms: List[str], patterns: Dict[str, Any]) -> Iterator[Tuple[str, str]]:
        """
        Yield the term pairs on which the surface rules are evaluated.

        Args:
            terms: Normalized terms.
            patterns: Pattern schema returned by ``induce_surface_patterns()``.

        Returns:
            Iterator of ``(a, b)`` term pairs.
        """
        term_set = set(terms)
        # Head-noun stream: every proper multi-word suffix that is itself a term.
        for term in terms:
            tokens = term.split()
            for k in range(1, len(tokens)):
                suffix = " ".join(tokens[k:])
                if suffix in term_set:
                    yield suffix, term
        # Anchor stream: pair the generic anchor with every other term.
        anchor = patterns.get("single_token_anchor")
        if anchor and anchor in term_set:
            for term in terms:
                if term != anchor:
                    yield anchor, term
        # Substitution stream: rewrite the tail token to its general form.
        substitutions = [
            (row["from"], row["to"]) for row in patterns.get("token_substitutions") or []
            if isinstance(row, dict) and row.get("from") and row.get("to")
        ]
        for term in terms:
            for source, target in substitutions:
                if term == source:
                    if target in term_set and target != term:
                        yield target, term
                elif term.endswith(" " + source):
                    candidate = term[:-len(source)] + target
                    if candidate in term_set and candidate != term:
                        yield candidate, term
        # Qualifier stream: the prefix before a connector phrase.
        for term in terms:
            for phrase in patterns.get("qualifier_phrases") or []:
                if phrase in term:
                    prefix = term.split(phrase, 1)[0]
                    if prefix in term_set and prefix != term:
                        yield prefix, term

    def generate_rule_candidates(self, terms: List[str], patterns: Dict[str, Any]) -> Dict[Tuple[str, str], List[str]]:
        """
        Apply the surface rules to candidate pairs and aggregate their votes.

        This method runs the naming rules over likely term pairs and collects the links they propose, along with the
        names of the rules that proposed each one. When a child has two candidate parents and one is a more specific
        version of the other, only the more specific parent is kept.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.
            patterns: Pattern schema returned by ``induce_surface_patterns()``.

        Returns:
            Mapping of ``(parent, child)`` edges to the names of the rules that fired.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(domain_hint="Biology.")
            >>> learner.generate_rule_candidates(["Metabolic Process", "process"], {})
            >>> # {('process', 'metabolic process'): ['F1_head_noun']}
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        rules = self.build_surface_rules(patterns)
        edges: Dict[Tuple[str, str], List[str]] = {}
        for a, b in self._iter_candidate_pairs(terms, patterns):
            for name, rule in rules:
                verdict = rule(a, b)
                if verdict == "child":
                    edges.setdefault((a, b), []).append(name)
                elif verdict == "parent":
                    edges.setdefault((b, a), []).append(name)
        # Drop parents that are suffixes of a more specific candidate parent for the same child.
        parents_by_child: Dict[str, Set[str]] = {}
        for parent, child in edges:
            parents_by_child.setdefault(child, set()).add(parent)
        keep = {
            (parent, child)
            for child, parents in parents_by_child.items()
            for parent in parents
            if not any(other != parent and other.endswith(" " + parent) for other in parents)
        }
        return {edge: sources for edge, sources in edges.items() if edge in keep}

    def cluster_terms(self, terms: List[str]) -> List[List[str]]:
        """
        Group semantically related terms into LLM extraction batches.

        This method puts terms with similar meaning into the same group so the model can compare related terms side by
        side. Groups that are too large are split so that no batch exceeds ``batch_size`` terms.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            List of term batches, each at most ``batch_size`` terms long.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora", batch_size=2)
            >>> learner.cluster_terms(["growth", "metabolic process", "process"])
            >>> # [['metabolic process', 'process'], ['growth']]
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        import numpy as np
        from sklearn.cluster import KMeans

        if not terms:
            return []
        n_clusters = min(len(terms), max(1, (len(terms) + self.batch_size - 1) // self.batch_size))
        if n_clusters == 1:
            labels = [0] * len(terms)
        else:
            vectors = np.asarray(self.encode_terms(terms), dtype=np.float32)
            labels = KMeans(n_clusters=n_clusters, random_state=20260705, n_init=10).fit_predict(vectors)
        groups: Dict[int, List[str]] = {}
        for term, label in zip(terms, labels):
            groups.setdefault(int(label), []).append(term)
        return [members[i:i + self.batch_size] for _, members in sorted(groups.items()) for i in range(0, len(members), self.batch_size)]

    def encode_terms(self, terms: List[str]) -> Any:
        """
        Encode terms into normalized sentence embeddings.

        This method turns each term into a vector so that terms with similar meaning end up close together, which is
        what the grouping step relies on.

        Args:
            terms: Terms to encode.

        Returns:
            Embedding matrix with one row per term.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.encode_terms(["process"]).shape
            >>> # (1, 384)
        """
        if self.embedding_fn is not None:
            return self.embedding_fn(terms)
        if self._embedding_model is None:
            from sentence_transformers import SentenceTransformer
            self._embedding_model = SentenceTransformer(self.embedding_model_id, device=self.device)
        return self._embedding_model.encode(terms, batch_size=256, show_progress_bar=False, convert_to_numpy=True, normalize_embeddings=True)

    def extract_cluster_edges(self, terms: List[str]) -> Set[Tuple[str, str]]:
        """
        Extract direct is-a edges from each embedding-clustered term batch.

        This method asks the model for direct is-a links within each group of similar terms. Groups are processed in
        parallel, and a group whose request keeps failing contributes no links.

        Args:
            terms: Type labels of the target ontology; they are lowercased, deduplicated and sorted first.

        Returns:
            Union of the edges extracted from every batch.

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.extract_cluster_edges(["growth", "process"])
            >>> # {('process', 'growth')}
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        terms, _ = self.normalize_type_labels(terms)
        term_set = set(terms)
        batches = self.cluster_terms(terms)
        edges: Set[Tuple[str, str]] = set()
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = [executor.submit(self._extract_cluster, members, term_set) for members in batches]
            for future in as_completed(futures):
                edges.update(future.result())
        return edges

    def _extract_cluster(self, members: List[str], term_set: Set[str]) -> Set[Tuple[str, str]]:
        """
        Extract and cache edges for one term batch.

        Args:
            members: Terms in the batch.
            term_set: Normalized terms allowed as edge endpoints.

        Returns:
            Edges extracted from the batch, or an empty set if every attempt fails.
        """
        messages = [
            {"role": "system", "content": self.extraction_system_prompt.format(
                domain=self.domain_hint, terms="\n".join(f"- {term}" for term in members))},
            {"role": "user", "content": self.extraction_prompt},
        ]
        cache_path = self._cache_path("batch", messages)
        cached = self._read_cache(cache_path)
        if cached is not None:
            return {(parent, child) for parent, child in cached["edges"]}
        try:
            edges = self._with_retries(lambda: self.parse_taxonomy_edges(
                self.call_llm("extraction", messages, max_tokens=self.extraction_max_tokens), term_set,
            ), 4, 30.0)
        except RuntimeError:
            # A failed batch is cached with no edges.
            edges = set()
        self._write_cache(cache_path, {"members": members, "edges": sorted(edges)})
        return edges

    def verify_taxonomy_edge(self, parent: str, child: str) -> bool:
        """
        Ask whether a parent is the most specific direct is-a parent of a child.

        This method puts one yes/no question to the model about a proposed link. Answers are remembered, and saved to disk
        when a cache folder is set, so the same link is never asked twice. A request that keeps failing counts as "no".

        Args:
            parent: Candidate parent term.
            child: Child term.

        Returns:
            True if the model answers "yes".

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.verify_taxonomy_edge("process", "metabolic process")
            >>> # True
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        parent, child = parent.strip().lower(), child.strip().lower()
        self._load_verdicts()
        with self._verdict_lock:
            verdict = self._verdicts.get((parent, child))
        if verdict is None:
            prompt = self.verification_prompt.format(domain_hint=self.domain_hint, parent=parent, child=child)
            try:
                answer = self._with_retries(lambda: self.call_llm(
                    "verification", [{"role": "user", "content": prompt}], max_tokens=self.verification_max_tokens,
                ), 5)
                verdict = "yes" if "yes" in answer.strip().lower() else "no"
            except RuntimeError:
                verdict = "no"
            self._store_verdict(parent, child, verdict)
        return verdict == "yes"

    def verify_taxonomy_edges(self, edges: Iterable[Tuple[str, str]]) -> Set[Tuple[str, str]]:
        """
        Keep the candidate edges that the model confirms as direct is-a edges.

        This method checks many proposed links in parallel with ``verify_taxonomy_edge()`` and keeps the ones the modelconfirms.

        Args:
            edges: Candidate ``(parent, child)`` edges.

        Returns:
            Subset of the normalized edges answered with "yes".

        Example::

            >>> learner = GenuineKnowledgeHybridLearner(target_domain="Biora")
            >>> learner.verify_taxonomy_edges([("process", "growth"), ("growth", "process")])
            >>> # {('process', 'growth')}
        """
        # Normalize labels so standalone calls match the prediction pipeline.
        edges = list(dict.fromkeys((parent.strip().lower(), child.strip().lower()) for parent, child in edges))
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            verdicts = list(executor.map(lambda edge: self.verify_taxonomy_edge(*edge), edges))
        return {edge for edge, keep in zip(edges, verdicts) if keep}

    def _verdict_cache_path(self) -> Optional[Path]:
        """
        Return the JSONL verdict cache for the current model and domain.

        Returns:
            Verdict cache path, or ``None`` when caching is disabled.
        """
        return self._cache_path("verify", [self.verification_prompt, self.domain_hint], suffix=".jsonl")

    def _load_verdicts(self) -> None:
        """Load cached verdicts once for the current verdict cache file."""
        path = self._verdict_cache_path()
        with self._verdict_lock:
            if self._verdicts_loaded and self._verdict_source == path:
                return
            self._verdicts = {}
            self._verdict_source = path
            self._verdicts_loaded = True
            if path is not None and path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        row = json.loads(line)
                        self._verdicts[(row["parent"], row["child"])] = row["verdict"]

    def _store_verdict(self, parent: str, child: str, verdict: str) -> None:
        """
        Record a verdict in memory and append it to the JSONL cache.

        Args:
            parent: Candidate parent term.
            child: Child term.
            verdict: ``"yes"`` or ``"no"``.
        """
        with self._verdict_lock:
            if (parent, child) in self._verdicts:
                return
            self._verdicts[(parent, child)] = verdict
            path = self._verdict_source
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"parent": parent, "child": child, "verdict": verdict}) + "\n")