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
import copy
import gc
import inspect
import itertools
import json
import math
import os
import pickle
import random
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import numpy as np
import torch
from openai import OpenAI
from sentence_transformers import SentenceTransformer
from sklearn.ensemble import RandomForestClassifier
from torch.utils.data import DataLoader
from transformers import AutoModelForSequenceClassification, AutoTokenizer, get_linear_schedule_with_warmup

from ...base import AutoLearner

class ELLMoZSLearner(AutoLearner):
    """
    Zero-shot prompting: an LLM finds the is-a links among a list of types.

    The LLM gets all test types as a numbered list and answers with a 0/1 matrix, where row ``r`` and column ``c`` hold
    1 when type ``r`` is-a type ``c``. Two other ways of asking can be switched on:

    * ``ask_for_triples``: the LLM answers with ``["child", "is-a", "parent"]`` triples instead of a matrix.
    * ``ask_row_by_row``: one request per type, asking only for that type's parents.

    Nothing is trained. The LLM is called through an OpenAI-compatible API: OpenAI's, or your own server such as vLLM
    (``base_url``).

    How to use it:

    1. Create the learner and call ``load()``.
    2. Call ``predict`` with the test data and ``task="taxonomy-discovery"``. ``fit`` does nothing here; it exists
       because every OntoLearner learner has it, and ``LearnerPipeline`` calls it.

    The test data can be an ontology split, a list of ``{"parent": ..., "child": ...}`` pairs (only their types are
    used) or a list of types. ``predict`` returns ``{"parent": ..., "child": ...}`` dicts.

    Example::

        learner = ELLMoZSLearner(model_id="gpt-4o-mini", api_key=api_key, ask_for_triples=True)
        learner.load()
        predictions = learner.predict(test_data, task="taxonomy-discovery")

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` connects to the LLM's API. ``predict`` and ``find_is_a`` need it.
    * ``fit`` does nothing for this learner, so no method needs it.
    * ``build_prompt``, ``build_row_prompt``, ``parse_answer``, ``tasks_data_former`` and ``get_config`` need neither.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you. The prompt and parsing steps are public
    methods too, so you can look at what is sent to the LLM and how its answer is read.
    """

    def __init__(
        self,
        model_id: str = "google/gemma-4-31B-it",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        *,
        temperature: Optional[float] = 0.0,
        max_new_tokens: Optional[int] = 120000,
        request_timeout: float = 900.0,
        max_request_retries: int = 5,
        retry_backoff_seconds: float = 2.0,
        ask_for_triples: bool = False,
        ask_row_by_row: bool = False,
        use_batch_api: bool = False,
        batch_timeout_seconds: float = 7200.0,
        batch_poll_interval_seconds: float = 5.0,
        system_prompt: Optional[str] = None,
        matrix_prompt_template: Optional[str] = None,
        triples_prompt_template: Optional[str] = None,
        row_prompt_template: Optional[str] = None,
        row_triples_prompt_template: Optional[str] = None,
    ):
        """
        Args:
            model_id: Name of the chat model.
            api_key: Key for the model's API. ``None`` reads the ``OPENAI_API_KEY`` environment variable. A vLLM
                server (``base_url``) needs no key.
            base_url: Address of an OpenAI-compatible server, such as vLLM. ``None`` uses OpenAI.
            temperature: Randomness of the answers; 0 gives the same answer every time. ``None`` leaves it to the
                server (some models, such as gpt-5.5, accept no temperature).
            max_new_tokens: Longest answer, in tokens. A matrix for many types is long, so the default allows
                120000; OpenAI models accept less (16384 for gpt-4o-mini). ``None`` keeps the server's default.
            request_timeout: Seconds to wait for one answer.
            max_request_retries: How often a request that failed for a passing reason (rate limit, server error,
                timeout) is tried again. Other errors are raised at once.
            retry_backoff_seconds: Wait before the first retry; it doubles each time, plus up to one random
                second.
            ask_for_triples: Ask for ``["child", "is-a", "parent"]`` triples instead of a 0/1 matrix. The answer
                is much shorter when there are many types.
            ask_row_by_row: Send one request per type, asking only for its parents, instead of one request for
                all types.
            use_batch_api: Send the request through OpenAI's Batch API first; if that fails, the request is sent
                directly. Batch results can take hours.
            batch_timeout_seconds: How long to wait for a batch before sending the request directly.
            batch_poll_interval_seconds: Seconds between checks of the batch's status.
            system_prompt: Instructions sent with every request. ``None`` uses the default instructions.
            matrix_prompt_template: Prompt that asks for the matrix; it can use ``{entity_count}`` and
                ``{numbered_entities}``. ``None`` uses the default prompt.
            triples_prompt_template: Prompt that asks for triples (``ask_for_triples``), with the same
                placeholders.
            row_prompt_template: Prompt that asks for one matrix row (``ask_row_by_row``); it can also use
                ``{child_entity}`` and ``{child_number}``.
            row_triples_prompt_template: Prompt that asks for one type's parents as triples (both settings on),
                with the same placeholders.
        """
        super().__init__()
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.max_new_tokens = max_new_tokens
        self.request_timeout = request_timeout
        self.max_request_retries = max_request_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.ask_for_triples = ask_for_triples
        self.ask_row_by_row = ask_row_by_row
        self.use_batch_api = use_batch_api
        self.batch_timeout_seconds = batch_timeout_seconds
        self.batch_poll_interval_seconds = batch_poll_interval_seconds
        self.system_prompt = "You are a helpful assistant." if system_prompt is None else system_prompt
        if matrix_prompt_template is None:
            matrix_prompt_template = """You are given a numbered list of entities.

Task:
Infer 'is-a' relationships among ONLY these entities.

Return a square {entity_count}x{entity_count} binary matrix M in JSON format ONLY.
- Rows correspond to child entities.
- Columns correspond to parent entities.
- M[r][c] = 1 means entity r is-a entity c.
- M[r][c] = 0 otherwise.
- Use 1-based indexing from the numbered list below.
- Diagonal entries must be 0.

Output format requirements:
1) Output only valid JSON.
2) Return either:
   - a raw matrix: [[0,1,...], [...], ...]
   OR
   - an object with key "matrix": {{"matrix": [[...], ...]}}
3) No markdown, no explanations, no extra keys besides optional "matrix".

Entities (1..{entity_count}):
{numbered_entities}
"""
        self.matrix_prompt_template = matrix_prompt_template
        if triples_prompt_template is None:
            triples_prompt_template = """You are given a numbered list of entities.

Task:
Infer all valid 'is-a' relationships among ONLY these entities.

Return ONLY valid JSON as a list of triples.
Each triple MUST be exactly: ["entity_1", "is-a", "entity_2"], where:
- entity_1 is the child term
- entity_2 is the parent term

Important constraints:
- Include every valid is-a relation among these entities (all-to-all coverage).
- Do not include relations involving terms not in the list.
- Do not include self-relations (entity_1 == entity_2).
- Use predicate exactly "is-a".
- If no relations exist, return []

Output format requirements:
1) Output only valid JSON.
2) Return either:
   - a raw list: [["entity_1","is-a","entity_2"], ...]
   OR
   - an object with key "triples": {{"triples": [[...], ...]}}
3) No markdown, no explanations, no extra keys besides optional "triples".

Entities (1..{entity_count}):
{numbered_entities}
"""
        self.triples_prompt_template = triples_prompt_template
        if row_prompt_template is None:
            row_prompt_template = """You are given a numbered list of entities.

Task:
For child entity index {child_number} ('{child_entity}'), infer whether it is-a each entity in the same list as parent.

Return ONLY a JSON array of length {entity_count} with binary values.
- Output[c] = 1 means child entity {child_number} is-a entity c.
- Output[c] = 0 otherwise.
- Use 1-based indexing from the list below.
- The self relation at index {child_number} MUST be 0.

Output format requirements:
1) Output only valid JSON.
2) Return either:
   - a raw row array: [0,1,...]
   OR
   - an object with key "row": {{"row": [0,1,...]}}
3) No markdown, no explanations, no extra keys besides optional "row".

Entities (1..{entity_count}):
{numbered_entities}
"""
        self.row_prompt_template = row_prompt_template
        if row_triples_prompt_template is None:
            row_triples_prompt_template = """You are given a numbered list of entities.

Task:
For this one child entity only, infer all parents X such that:
"{child_entity}" is-a X

Return ONLY valid JSON as a list of triples.
Each triple MUST be exactly: ["entity_1", "is-a", "entity_2"].
For this query:
- entity_1 MUST always be exactly "{child_entity}"
- entity_2 must be chosen from the entities below

Important constraints:
- Include all valid parents for this one child (one-to-all coverage).
- Do not include any triple whose child is not "{child_entity}".
- Do not include self-relations; never return ["{child_entity}","is-a","{child_entity}"].
- Use predicate exactly "is-a".
- If no parents exist, return []

Output format requirements:
1) Output only valid JSON.
2) Return either:
   - a raw list: [["entity_1","is-a","entity_2"], ...]
   OR
   - an object with key "triples": {{"triples": [[...], ...]}}
3) No markdown, no explanations, no extra keys besides optional "triples".

Entities (1..{entity_count}):
{numbered_entities}
"""
        self.row_triples_prompt_template = row_triples_prompt_template
        self.client = None

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings, without the API key. Works at any time.

        Returns:
            A dict with each ``__init__`` argument except ``api_key``, and its current value. The prompts are included,
            also when the defaults are used.

        Example::

            config = learner.get_config()
            same_learner = ELLMoZSLearner(**config, api_key=api_key)  # a learner with the same settings
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Connect to the LLM's API.

        Call it once before ``predict`` and ``find_is_a``. ``LearnerPipeline`` calls it for you.

        Args:
            model_id: A chat model to use instead of ``model_id``. ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            EnvironmentError: If there is no API key: no ``api_key``, no ``OPENAI_API_KEY`` environment variable and no
                ``base_url`` (a server at ``base_url``, such as vLLM, needs no key, so any value is sent).

        Example::

            learner = ELLMoZSLearner(model_id="gpt-4o-mini", api_key=api_key)
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        api_key = self.api_key or os.getenv("OPENAI_API_KEY") or ("anything" if self.base_url else None)
        if not api_key:
            raise EnvironmentError(f"No API key for '{self.model_id}': pass api_key=... or base_url=....")
        self.client = OpenAI(api_key=api_key, base_url=self.base_url, timeout=self.request_timeout)

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> Any:
        """
        Prepare the data for ``fit`` or ``predict``. They call it for you (unless ``ontologizer=False``); needs no
        ``load``.

        Args:
            data: An ontology split, a list of ``{"parent": ..., "child": ...}`` pairs or a list of types.
            task: The task. Only ``"taxonomy-discovery"`` is handled here; other tasks go to the base class.
            test: ``True`` for test data, ``False`` for training data.

        Returns:
            For test data, the unique types, sorted. Training data is returned as it is, since this learner does not use
            it.

        Example:
            >>> learner = ELLMoZSLearner()
            >>> learner.tasks_data_former([{"parent": "animal", "child": "dog"}], task="taxonomy-discovery", test=True)
            ['animal', 'dog']
        """
        if task != "taxonomy-discovery":
            return super().tasks_data_former(data, task, test)
        return self._read_types(data) if test else data

    def _taxonomy_discovery(self, data: Any, test: bool = False) -> Optional[List[Dict[str, str]]]:
        """
        Do the work of ``fit`` and ``predict``, which call it. ``predict`` needs ``load``.

        Training does nothing. At test time, the is-a links among the test types are found with ``find_is_a``.

        Args:
            data: The data from ``tasks_data_former``.
            test: ``True`` to predict, ``False`` to train.

        Returns:
            ``None`` when training; otherwise ``{"parent": ..., "child": ...}`` dicts.

        Raises:
            RuntimeError: If ``load`` has not been called (at test time).
        """
        if not test:
            return None
        return self.find_is_a(self._read_types(data))

    def build_prompt(self, entities: Sequence[str]) -> str:
        """
        Return the prompt that asks for all is-a links among ``entities``. Needs no ``load``.

        The prompt is ``matrix_prompt_template``, or ``triples_prompt_template`` with ``ask_for_triples``, filled in
        with the number of entities and the numbered list. ``find_is_a`` sends it with the types sorted.

        Args:
            entities: The types, in the order they should be numbered.

        Returns:
            The prompt.

        Example:
            >>> prompt = ELLMoZSLearner().build_prompt(["animal", "dog"])
            >>> prompt.splitlines()[-3:]
            ['Entities (1..2):', '1. animal', '2. dog']
        """
        template = self.triples_prompt_template if self.ask_for_triples else self.matrix_prompt_template
        return template.format(entity_count=len(entities), numbered_entities=self._numbered(entities))

    def build_row_prompt(self, entities: Sequence[str], child_index: int) -> str:
        """
        Return the prompt that asks for the parents of ``entities[child_index]`` only. Needs no ``load``.

        With ``ask_row_by_row``, ``find_is_a`` sends one such prompt per type. The prompt is ``row_prompt_template``, or
        ``row_triples_prompt_template`` with ``ask_for_triples``.

        Args:
            entities: The types, in the order they should be numbered.
            child_index: Position of the type whose parents are asked for, counted from 0 (the prompt counts from 1).

        Returns:
            The prompt.

        Raises:
            IndexError: If ``child_index`` is not a position in ``entities``.

        Example:
            >>> prompt = ELLMoZSLearner(ask_row_by_row=True).build_row_prompt(["animal", "dog"], 1)
            >>> prompt.splitlines()[3]
            "For child entity index 2 ('dog'), infer whether it is-a each entity in the same list as parent."
        """
        template = self.row_triples_prompt_template if self.ask_for_triples else self.row_prompt_template
        return template.format(entity_count=len(entities), numbered_entities=self._numbered(entities),
                               child_entity=entities[child_index], child_number=child_index + 1)

    def parse_answer(self, answer: str, entities: Sequence[str],
                     child_index: Optional[int] = None) -> List[Tuple[str, str]]:
        """
        Read the LLM's answer and return its is-a links. Needs no ``load``.

        The answer is read in the form the prompt asked for: a matrix, or triples with ``ask_for_triples``. Give
        ``child_index`` for the answer to a row prompt (``build_row_prompt``). JSON inside a code fence or other text is
        found. An answer that cannot be read gives no links.

        Args:
            answer: The LLM's answer.
            entities: The types, in the order they were numbered in the prompt.
            child_index: For the answer to a row prompt, the position of its type; ``None`` otherwise.

        Returns:
            ``(child, parent)`` pairs, sorted by the positions of child and parent.

        Example:
            >>> ELLMoZSLearner().parse_answer("[[0, 1], [0, 0]]", ["dog", "animal"])
            [('dog', 'animal')]
            >>> ELLMoZSLearner(ask_for_triples=True).parse_answer('[["Dog", "is-a", "animal"]]', ["animal", "dog"])
            [('dog', 'animal')]
        """
        try:
            edges = self._parse_edges(answer, list(entities), child_index)
        except Exception:
            edges = set()
        return [(entities[r], entities[c]) for r, c in sorted(edges)]

    def find_is_a(self, types: Sequence[str]) -> List[Dict[str, str]]:
        """
        Find the is-a links among ``types`` with the LLM. Call ``load`` first: it connects to the LLM's API.

        ``predict`` calls this with the test types. The types are made unique and sorted, then sent in one request, or
        in one request per type with ``ask_row_by_row``. With ``use_batch_api``, the single request goes through
        OpenAI's Batch API first, and directly if that fails. An answer that cannot be read gives no links.

        Args:
            types: The types.

        Returns:
            ``{"parent": ..., "child": ...}`` dicts, sorted by the positions of child and parent in the sorted types.

        Raises:
            RuntimeError: If ``load`` has not been called.
            Exception: The API's error, if a request fails for a reason that does not pass, or still fails after
                ``max_request_retries`` retries.

        Example::

            learner = ELLMoZSLearner(model_id="gpt-4o-mini", api_key=api_key)
            learner.load()
            learner.find_is_a(["animal", "dog", "cat", "mammal"])
            # for example: [{'parent': 'animal', 'child': 'cat'}, {'parent': 'mammal', 'child': 'cat'}, ...]
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        entities = sorted({str(t) for t in types})
        if not entities:
            return []
        edges: Set[Tuple[int, int]] = set()
        if self.ask_row_by_row:
            for child_index in range(len(entities)):
                answer = self._ask(self.build_row_prompt(entities, child_index))
                try:
                    edges |= self._parse_edges(answer, entities, child_index)
                except Exception:
                    pass
        else:
            prompt = self.build_prompt(entities)
            answer = self._ask_with_batch_api(prompt) if self.use_batch_api else None
            if answer is None:
                answer = self._ask(prompt)
            try:
                edges = self._parse_edges(answer, entities, None)
            except Exception:
                edges = set()
        return [{"parent": entities[c], "child": entities[r]} for r, c in sorted(edges)]

    def _numbered(self, entities: Sequence[str]) -> str:
        """
        Number the types from 1, one per line, as in the prompts.

        Args:
            entities: The types.

        Returns:
            Lines such as ``"1. animal"``.
        """
        return "\n".join(f"{i + 1}. {e}" for i, e in enumerate(entities))

    def _messages(self, prompt: str) -> List[Dict[str, str]]:
        """
        Build the chat messages for one prompt: ``system_prompt``, then the prompt.

        Args:
            prompt: The prompt.

        Returns:
            A system message and a user message.
        """
        return [{"role": "system", "content": self.system_prompt}, {"role": "user", "content": prompt}]

    def _ask(self, prompt: str) -> str:
        """
        Send one prompt to the LLM and return its answer. Used by ``find_is_a``; needs ``load``.

        ``temperature`` and ``max_new_tokens`` are sent unless they are ``None``. A request that fails for a reason that
        may pass (see ``_is_passing_error``) is sent again, up to ``max_request_retries`` times. The first wait is
        ``retry_backoff_seconds``, each next one twice as long, plus up to one random second.

        Args:
            prompt: The prompt.

        Returns:
            The LLM's answer.

        Raises:
            RuntimeError: If ``load`` has not been called.
            Exception: The API's error, if it does not pass or the retries are used up.
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        options: Dict[str, Any] = {"timeout": float(self.request_timeout)}
        if self.temperature is not None:
            options["temperature"] = self.temperature
        if self.max_new_tokens is not None:
            options["max_tokens"] = self.max_new_tokens
        attempt = 0
        while True:
            try:
                completion = self.client.chat.completions.create(
                    model=self.model_id, messages=self._messages(prompt), **options)
                return completion.choices[0].message.content
            except Exception as error:
                if attempt >= self.max_request_retries or not self._is_passing_error(error):
                    raise
                time.sleep(self.retry_backoff_seconds * (2 ** attempt) + random.uniform(0.0, 1.0))
                attempt += 1

    def _is_passing_error(self, error: Exception) -> bool:
        """
        Tell whether an error may pass when the request is sent again: rate limits, server errors, time-outs and dropped
        connections.

        Args:
            error: The error raised by the API client.

        Returns:
            ``True`` if the error's message or type shows one of these causes.
        """
        message, kind = str(error).lower(), type(error).__name__.lower()
        signs = ("429", "rate limit", "no deployments available", "try again", "500", "502", "503", "504",
                 "gateway time-out", "gateway timeout", "internal server error", "service unavailable",
                 "bad gateway", "timed out", "timeout", "connection reset", "temporarily unavailable")
        return any(s in message for s in signs) or any(
            s in kind for s in ("internalservererror", "apitimeouterror", "apiconnectionerror"))

    def _ask_with_batch_api(self, prompt: str) -> Optional[str]:
        """
        Send one prompt through OpenAI's Batch API and return the answer. Used by ``find_is_a`` with ``use_batch_api``;
        needs ``load``.

        The request is uploaded as a one-line batch file, and the batch's status is checked every
        ``batch_poll_interval_seconds``. A batch still running after ``batch_timeout_seconds`` is cancelled.

        Args:
            prompt: The prompt.

        Returns:
            The answer, or ``None`` if the batch failed, expired, was cancelled or timed out, or anything else went
            wrong. ``find_is_a`` then sends the request directly.

        Raises:
            RuntimeError: If ``load`` has not been called.
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the LLM's API.")
        body: Dict[str, Any] = {"model": self.model_id, "messages": self._messages(prompt)}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.max_new_tokens is not None:
            body["max_tokens"] = int(self.max_new_tokens)
        line = json.dumps({"custom_id": "taxonomy", "method": "POST", "url": "/v1/chat/completions", "body": body},
                          ensure_ascii=False)
        try:
            input_file = self.client.files.create(file=("ellmo_batch.jsonl", line.encode("utf-8")), purpose="batch")
            batch = self.client.batches.create(input_file_id=input_file.id, endpoint="/v1/chat/completions",
                                               completion_window="24h")
            deadline = time.perf_counter() + self.batch_timeout_seconds
            while True:
                batch = self.client.batches.retrieve(batch.id)
                status = getattr(batch, "status", None)
                if status == "completed":
                    break
                if status in {"failed", "cancelled", "expired"} or time.perf_counter() > deadline:
                    if status not in {"failed", "cancelled", "expired"}:
                        try:
                            self.client.batches.cancel(batch.id)
                        except Exception:
                            pass
                    return None
                time.sleep(self.batch_poll_interval_seconds)
            blob = self.client.files.content(batch.output_file_id)
            text = blob.text if hasattr(blob, "text") else blob.read().decode("utf-8")
            for row in text.splitlines():
                if row.strip():
                    result = json.loads(row)
                    response = result.get("response") or {}
                    if result.get("custom_id") == "taxonomy" and int(response.get("status_code", 0)) == 200:
                        return str(response["body"]["choices"][0]["message"]["content"])
        except Exception:
            return None
        return None

    def _parse_edges(self, answer: str, entities: List[str], child_index: Optional[int]) -> Set[Tuple[int, int]]:
        """
        Read the links in an answer, in the form the prompt asked for. Used by ``parse_answer`` and ``find_is_a``.

        Args:
            answer: The LLM's answer.
            entities: The types, in the order they were numbered.
            child_index: For the answer to a row prompt, the position of its type; ``None`` otherwise.

        Returns:
            ``(child position, parent position)`` pairs, without self-links.

        Raises:
            ValueError: If the answer holds no JSON of the expected shape.
        """
        n = len(entities)
        if self.ask_for_triples:
            return self._parse_triples(answer, entities, child_index)
        if child_index is not None:
            row = self._parse_row(answer, n, child_index)
            return {(child_index, c) for c in range(n) if c != child_index and row[c] == 1}
        matrix = self._parse_matrix(answer, n)
        return {(r, c) for r in range(n) for c in range(n) if r != c and matrix[r][c] == 1}

    def _load_json_answer(self, answer: str) -> Any:
        """
        Find and read the JSON in an answer.

        A Markdown code fence around the answer is removed. If the rest is not valid JSON, the first complete JSON list
        in it, or else the first complete object, is read.

        Args:
            answer: The LLM's answer.

        Returns:
            The JSON value.

        Raises:
            ValueError: If no JSON can be read from the answer.
        """
        raw = (answer or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw).strip()
        try:
            return json.loads(raw)
        except Exception:
            for opening, closing in (("[", "]"), ("{", "}")):
                start = raw.find(opening)
                if start < 0:
                    continue
                depth = 0
                for i in range(start, len(raw)):
                    if raw[i] == opening:
                        depth += 1
                    elif raw[i] == closing:
                        depth -= 1
                        if depth == 0:
                            return json.loads(raw[start:i + 1])
            raise ValueError("Could not find JSON payload in model output.")

    def _to_bit(self, value: Any) -> int:
        """
        Turn a matrix cell into 0 or 1.

        Args:
            value: The cell, such as ``1``, ``"1"`` or ``0.7``.

        Returns:
            1 for a number above 0 (also when written as text), otherwise 0.
        """
        try:
            return 1 if float(value) > 0 else 0
        except Exception:
            return 0

    def _parse_matrix(self, answer: str, n: int) -> List[List[int]]:
        """
        Read an ``n`` x ``n`` 0/1 matrix from an answer.

        The answer is a list of rows or ``{"matrix": ...}``. Missing rows and cells count as 0, extra ones are ignored,
        and the diagonal is always 0.

        Args:
            answer: The LLM's answer.
            n: Number of types.

        Returns:
            ``n`` rows of ``n`` values, each 0 or 1.

        Raises:
            ValueError: If the answer holds no JSON, or no matrix.
        """
        parsed = self._load_json_answer(answer)
        if isinstance(parsed, dict):
            matrix = parsed.get("matrix")
        elif isinstance(parsed, list):
            matrix = parsed
        else:
            raise ValueError(f"Unexpected JSON root type: {type(parsed).__name__}")
        if not isinstance(matrix, list):
            raise ValueError("Parsed matrix is not a list.")
        out = []
        for r in range(n):
            row = matrix[r] if r < len(matrix) and isinstance(matrix[r], list) else []
            out.append([0 if r == c else self._to_bit(row[c] if c < len(row) else 0) for c in range(n)])
        return out

    def _parse_row(self, answer: str, n: int, child_index: int) -> List[int]:
        """
        Read one 0/1 row of length ``n`` from the answer to a row prompt.

        The answer is a list or ``{"row": ...}``. Missing cells count as 0, extra ones are ignored, and the type's own
        cell is always 0.

        Args:
            answer: The LLM's answer.
            n: Number of types.
            child_index: Position of the type the row is for.

        Returns:
            ``n`` values, each 0 or 1.

        Raises:
            ValueError: If the answer holds no JSON, or no row.
        """
        parsed = self._load_json_answer(answer)
        if isinstance(parsed, dict):
            row = parsed.get("row")
        elif isinstance(parsed, list):
            row = parsed
        else:
            raise ValueError(f"Unexpected JSON root type for row response: {type(parsed).__name__}")
        if not isinstance(row, list):
            raise ValueError("Parsed row is not a list.")
        return [0 if c == child_index else self._to_bit(row[c] if c < len(row) else 0) for c in range(n)]

    def _parse_triples(self, answer: str, entities: List[str], child_index: Optional[int]) -> Set[Tuple[int, int]]:
        """
        Read ``[child, "is-a", parent]`` triples from an answer.

        The answer is a list, or an object with the list under ``"triples"``, ``"edges"`` or ``"relations"`` (an object
        without these is read as one triple). A triple can also be a dict with ``entity_1``, ``child`` or ``subject``;
        ``relation``, ``predicate`` or ``pred``; and ``entity_2``, ``parent`` or ``object``. A triple is skipped if its
        relation is not is-a (``is-a``, ``isa``, ``is_a`` or ``is a``, in any case), if a type is not in the list (types
        are matched exactly, or else ignoring case), or if it links a type to itself. With ``child_index``, only triples
        with that child are kept.

        Args:
            answer: The LLM's answer.
            entities: The types, in the order they were numbered.
            child_index: For the answer to a row prompt, the position of its type; ``None`` otherwise.

        Returns:
            ``(child position, parent position)`` pairs.

        Raises:
            ValueError: If the answer holds no JSON, or JSON that is neither a list nor an object.
        """
        parsed = self._load_json_answer(answer)
        if isinstance(parsed, dict):
            for key in ("triples", "edges", "relations"):
                if isinstance(parsed.get(key), list):
                    items = parsed.get(key)
                    break
            else:
                items = [parsed]
        elif isinstance(parsed, list):
            items = parsed
        else:
            raise ValueError(f"Unexpected JSON root type for triples response: {type(parsed).__name__}")
        exact = {e: i for i, e in enumerate(entities)}
        any_case = {e.lower(): i for i, e in enumerate(entities)}

        def index_of(value: Any) -> Optional[int]:
            text = str(value).strip()
            if not text:
                return None
            found = exact.get(text)
            return found if found is not None else any_case.get(text.lower())
        edges = set()
        for item in items:
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                child, predicate, parent = item[0], item[1], item[2]
            elif isinstance(item, dict):
                child = item.get("entity_1", item.get("child", item.get("subject")))
                predicate = item.get("relation", item.get("predicate", item.get("pred", "is-a")))
                parent = item.get("entity_2", item.get("parent", item.get("object")))
            else:
                continue
            if str(predicate).strip().lower().replace("_", "-").replace(" ", "-") not in {"is-a", "isa"}:
                continue
            c, p = index_of(child), index_of(parent)
            if c is None or p is None or c == p or (child_index is not None and c != child_index):
                continue
            edges.add((c, p))
        return edges

    def _read_types(self, data: Any) -> List[str]:
        """
        Collect the types in the data. Used by ``tasks_data_former`` and ``_taxonomy_discovery``.

        Args:
            data: An ontology split (its is-a links are used), ``{"parent": ..., "child": ...}`` dicts,
                ``(child, parent)`` tuples (their first and last items are used) or types.

        Returns:
            The unique types, sorted, without spaces at either end; empty ones are left out.
        """
        if hasattr(data, "type_taxonomies"):
            items = [v for rel in data.type_taxonomies.taxonomies for v in (rel.parent, rel.child)]
        else:
            items = []
            for item in data or []:
                if isinstance(item, dict):
                    items.extend([item.get("parent"), item.get("child")])
                elif isinstance(item, (list, tuple)):
                    items.extend([item[0], item[-1]])
                else:
                    items.append(item)
        return sorted({str(v).strip() for v in items if v is not None and str(v).strip()})


class ELLMoRFLearner(AutoLearner):
    """
    Embedding downselect: embeddings and a random forest pick related type pairs, and a fine-tuned cross-encoder decides
    which type of each pair is the parent.

    ``fit`` trains two models on the training is-a pairs:

    1. A random forest that tells related pairs from unrelated ones. For each pair (A, B) and each embedding model, it
       sees six cosine distances: between A and B, and between A, B, "A B" and "B A". Unrelated pairs are sampled at
       random, as many as there are is-a pairs.
    2. A direction model: a cross-encoder (ModernBERT-large) that learns "child, parent" (label 1) against "parent,
       child" (label 0).

    To predict, every pair of test types is scored by the random forest, and for each related pair the direction model
    reads it both ways and picks the more likely child.

    How to use it:

    1. Create the learner. Calling ``load()`` is optional (see below).
    2. Call ``fit`` with the training data and ``task="taxonomy-discovery"``.
    3. Call ``predict`` with the test data and the same task.

    The training data is an ontology split or a list of ``{"parent": ..., "child": ...}`` pairs; the test data can also
    be a list of types. ``predict`` returns ``{"parent": ..., "child": ...}`` dicts. A GPU makes training much faster.

    Example::

        learner = ELLMoRFLearner(work_dir="./results/ellmo_rf/")
        learner.load()
        learner.fit(train_data, task="taxonomy-discovery")
        predictions = learner.predict(test_data, task="taxonomy-discovery")

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` only chooses the device: a GPU when there is one, unless ``device`` is set. If you skip it, the device
      is chosen the first time it is needed. The models load in ``fit`` and ``predict``, not here.
    * ``fit`` trains the random forest and the direction model and saves them in ``work_dir``. ``predict`` and
      ``find_is_a`` need it, ``select_candidate_pairs`` needs the random forest and ``orient_pairs`` the direction
      model. You can also train one model at a time with ``train_forest`` and ``train_direction_model``.
    * ``build_training_examples``, ``tasks_data_former`` and ``get_config`` need neither.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you. Each step is also a public method, so you
    can run the steps one by one and look at what each returns.
    """

    def __init__(
        self,
        direction_model_id: str = "answerdotai/ModernBERT-large",
        *,
        embedding_models: Optional[Dict[str, Dict[str, str]]] = None,
        device: Optional[str] = None,
        negative_sampling_seed: int = 1234,
        train_embedding_batch_size: int = 64,
        test_embedding_batch_size: int = 128,
        test_pair_chunk_size: int = 4096,
        forest_trees: int = 200,
        forest_max_depth: Optional[int] = None,
        forest_min_samples_split: int = 2,
        forest_min_samples_leaf: int = 1,
        forest_jobs: int = -1,
        forest_random_state: int = 42,
        forest_threshold: float = 0.5,
        normalize_direction_training_labels: bool = True,
        direction_max_length: int = 32,
        direction_epochs: int = 1,
        direction_train_batch_size: int = 16,
        direction_eval_batch_size: int = 16,
        direction_learning_rate: float = 2e-5,
        direction_weight_decay: float = 0.01,
        direction_warmup_ratio: float = 0.1,
        direction_seed: int = 42,
        direction_inference_batch_size: int = 128,
        validation_fraction: float = 0.0,
        work_dir: Optional[str] = None,
    ):
        """
        Args:
            direction_model_id: Hugging Face model that is fine-tuned as the direction model.
            embedding_models: Embedding models for the random forest's features, as ``{name: {"hf_name": ...,
                "prefix": ..., "feature_prefix": ...}}``; ``prefix`` is put before every text (some models
                expect one). Models that need ``trust_remote_code`` are skipped. ``None`` uses ten default
                models.
            device: ``"cpu"`` or ``"cuda"``. ``None`` uses a GPU when there is one.
            negative_sampling_seed: Random seed for sampling the unrelated training pairs.
            train_embedding_batch_size: Texts per batch when the training pairs are embedded.
            test_embedding_batch_size: Texts per batch when the test pairs are embedded.
            test_pair_chunk_size: Test pairs embedded together, to bound memory.
            forest_trees: Number of trees in the random forest.
            forest_max_depth: Deepest a tree may grow. ``None`` means no limit.
            forest_min_samples_split: Fewest pairs a tree node needs to be split.
            forest_min_samples_leaf: Fewest pairs in a tree leaf.
            forest_jobs: CPU cores the random forest uses; -1 uses all.
            forest_random_state: Random seed of the random forest.
            forest_threshold: Lowest random forest probability for a pair to count as related.
            normalize_direction_training_labels: Before training the direction model, turn hyphens and
                underscores into spaces and split joined words ("MediaType" becomes "Media Type"). Test types
                are not changed.
            direction_max_length: Longest input of the direction model, in tokens.
            direction_epochs: Training passes over the data.
            direction_train_batch_size: Pairs per training step.
            direction_eval_batch_size: Pairs per batch when the validation pairs are scored.
            direction_learning_rate: Learning rate of the direction model.
            direction_weight_decay: Weight decay of the direction model.
            direction_warmup_ratio: Share of the training steps in which the learning rate rises.
            direction_seed: Random seed of the direction model's training.
            direction_inference_batch_size: Pairs per batch when the test pairs are oriented.
            validation_fraction: Share of the training is-a pairs kept out to choose the best training pass of
                the direction model. With the default single pass there is nothing to choose, so 0 uses all
                pairs for training.
            work_dir: Folder for the trained models. ``None`` uses a temporary folder.
        """
        super().__init__()
        self.direction_model_id = direction_model_id
        self.embedding_models = embedding_models if embedding_models is not None else {
            "bge-m3": {"hf_name": "BAAI/bge-m3", "prefix": "", "feature_prefix": "bge_m3"},
            "e5-multilingual-large": {"hf_name": "intfloat/multilingual-e5-large", "prefix": "query: ",
                                      "feature_prefix": "e5_multilingual_large"},
            "gte-large-en": {"hf_name": "Alibaba-NLP/gte-large-en-v1.5", "prefix": "",
                             "feature_prefix": "gte_large_en"},
            "mpnet": {"hf_name": "sentence-transformers/all-mpnet-base-v2", "prefix": "", "feature_prefix": "mpnet"},
            "minilm-l6-v2": {"hf_name": "sentence-transformers/all-MiniLM-L6-v2", "prefix": "",
                             "feature_prefix": "minilm_l6_v2"},
            "jina-v3": {"hf_name": "jinaai/jina-embeddings-v3", "prefix": "", "feature_prefix": "jina_v3"},
            "nomic-v1.5": {"hf_name": "nomic-ai/nomic-embed-text-v1.5", "prefix": "search_document: ",
                           "feature_prefix": "nomic_v1_5"},
            "snowflake-arctic-l-v2": {"hf_name": "Snowflake/snowflake-arctic-embed-l-v2.0", "prefix": "",
                                      "feature_prefix": "snowflake_arctic_l_v2"},
            "mixedbread-large-v1": {"hf_name": "mixedbread-ai/mxbai-embed-large-v1", "prefix": "",
                                    "feature_prefix": "mixedbread_large_v1"},
            "labse": {"hf_name": "sentence-transformers/LaBSE", "prefix": "", "feature_prefix": "labse"},
        }
        self.device = device
        self.negative_sampling_seed = negative_sampling_seed
        self.train_embedding_batch_size = train_embedding_batch_size
        self.test_embedding_batch_size = test_embedding_batch_size
        self.test_pair_chunk_size = test_pair_chunk_size
        self.forest_trees = forest_trees
        self.forest_max_depth = forest_max_depth
        self.forest_min_samples_split = forest_min_samples_split
        self.forest_min_samples_leaf = forest_min_samples_leaf
        self.forest_jobs = forest_jobs
        self.forest_random_state = forest_random_state
        self.forest_threshold = forest_threshold
        self.normalize_direction_training_labels = normalize_direction_training_labels
        self.direction_max_length = direction_max_length
        self.direction_epochs = direction_epochs
        self.direction_train_batch_size = direction_train_batch_size
        self.direction_eval_batch_size = direction_eval_batch_size
        self.direction_learning_rate = direction_learning_rate
        self.direction_weight_decay = direction_weight_decay
        self.direction_warmup_ratio = direction_warmup_ratio
        self.direction_seed = direction_seed
        self.direction_inference_batch_size = direction_inference_batch_size
        self.validation_fraction = validation_fraction
        self.work_dir = work_dir
        self.forest = None
        self.used_embedding_models: List[str] = []
        self.direction_model_dir: Optional[str] = None

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        After ``load`` and ``fit``, ``device`` and ``work_dir`` hold the device and the folder that were chosen.

        Returns:
            A dict with each ``__init__`` argument and its current value.

        Example::

            config = learner.get_config()
            same_learner = ELLMoRFLearner(**config)  # a learner with the same settings
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name != "self"}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Choose the device: a GPU when there is one, unless ``device`` is set. The models load in ``fit``, not here.

        Calling it is optional: if you skip it, the device is chosen the first time it is needed. ``LearnerPipeline``
        calls it for you.

        Args:
            model_id: A Hugging Face model to fine-tune as the direction model instead of ``direction_model_id``.
                ``None`` keeps ``direction_model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Example::

            learner = ELLMoRFLearner()
            learner.load()
            learner.device  # 'cuda' or 'cpu'
        """
        if model_id is not None:
            self.direction_model_id = model_id
        if self.device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> Any:
        """
        Prepare the data for ``fit`` or ``predict``. They call it for you (unless ``ontologizer=False``); needs no
        ``load``.

        Args:
            data: An ontology split or a list of ``{"parent": ..., "child": ...}`` pairs. Test data can also be a list
                of types.
            task: The task. Only ``"taxonomy-discovery"`` is handled here; other tasks go to the base class.
            test: ``True`` for test data, ``False`` for training data.

        Returns:
            For training data, ``(child, parent)`` pairs; for test data, the unique types, sorted.

        Raises:
            ValueError: If an item of the training data is neither a dict nor a pair.
            KeyError: If a dict in the training data has no ``"parent"`` or ``"child"``.

        Example:
            >>> learner = ELLMoRFLearner()
            >>> learner.tasks_data_former([{"parent": "animal", "child": "dog"}], task="taxonomy-discovery")
            [('dog', 'animal')]
        """
        if task != "taxonomy-discovery":
            return super().tasks_data_former(data, task, test)
        return self._read_types(data) if test else self._read_pairs(data)

    def _taxonomy_discovery(self, data: Any, test: bool = False) -> Optional[List[Dict[str, str]]]:
        """
        Do the work of ``fit`` and ``predict``, which call it.

        When training, the random forest learns from all is-a pairs (``train_forest``), and the direction model from all
        of them except the ``validation_fraction`` kept out to choose its best training pass
        (``train_direction_model``). At test time, the is-a links among the test types are found with ``find_is_a``.

        Args:
            data: The data from ``tasks_data_former``.
            test: ``True`` to predict, ``False`` to train.

        Returns:
            ``None`` when training; otherwise ``{"parent": ..., "child": ...}`` dicts.

        Raises:
            ValueError: If the training data holds no is-a pairs.
            RuntimeError: If ``predict`` is called before ``fit``, or an embedding model cannot be loaded.
        """
        if test:
            return self.find_is_a(self._read_types(data))
        pairs = self._read_pairs(data)
        if not pairs:
            raise ValueError("No is-a pairs to train on.")
        self.train_forest(pairs)
        self.train_direction_model(*self._split_validation(pairs))
        return None

    def build_training_examples(self, pairs: Any) -> List[Dict[str, Any]]:
        """
        Return the random forest's training pairs. Needs no ``load`` or ``fit``; ``train_forest`` calls it.

        Each is-a pair comes once as ``(child, parent)``, with label 1. Then as many unrelated pairs (label 0) are drawn
        at random from the types of the is-a pairs, with ``negative_sampling_seed``. A drawn pair that is an is-a pair
        in that order is skipped; the reversed order counts as unrelated. With very few types, fewer unrelated pairs may
        be found.

        Args:
            pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an ontology split.

        Returns:
            ``{"entity_1": ..., "entity_2": ..., "label": ...}`` dicts: the is-a pairs first, then the unrelated pairs.

        Raises:
            ValueError: If an item is neither a dict nor a pair.

        Example:
            >>> learner = ELLMoRFLearner()
            >>> examples = learner.build_training_examples([("dog", "animal"), ("cat", "animal")])
            >>> examples[0]
            {'entity_1': 'dog', 'entity_2': 'animal', 'label': 1}
            >>> [example["label"] for example in examples]
            [1, 1, 0, 0]
        """
        positives, pair_set, entity_set = [], set(), set()
        for child, parent in self._read_pairs(pairs):
            if (child, parent) not in pair_set:
                positives.append({"entity_1": child, "entity_2": parent, "label": 1})
                pair_set.add((child, parent))
            entity_set.update([child, parent])
        entities = sorted(entity_set)
        rng = random.Random(self.negative_sampling_seed)
        negatives: Set[Tuple[str, str]] = set()
        if len(entities) >= 2:
            attempts, max_attempts = 0, max(1000, len(pair_set) * 50)
            while len(negatives) < len(pair_set) and attempts < max_attempts:
                a, b = rng.sample(entities, 2)
                attempts += 1
                if (a, b) not in pair_set:
                    negatives.add((a, b))
        return positives + [{"entity_1": a, "entity_2": b, "label": 0} for a, b in negatives]

    def train_forest(self, pairs: Any) -> None:
        """
        Train the random forest that tells related type pairs from unrelated ones. ``fit`` calls it; needs no ``load``.

        The training pairs come from ``build_training_examples``. For each embedding model in ``embedding_models``, the
        types and the texts "A B" and "B A" are embedded, and six cosine distances per pair become the features. A model
        that cannot be loaded without remote code is skipped; ``used_embedding_models`` lists the ones used. The forest
        is saved as ``random_forest_model.pkl`` in ``work_dir``.

        Args:
            pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an ontology split.

        Raises:
            RuntimeError: If none of the embedding models can be loaded.
            ValueError: If an item is neither a dict nor a pair.

        Example::

            learner = ELLMoRFLearner(work_dir="./results/ellmo_rf/")
            learner.train_forest([("dog", "animal"), ("cat", "animal"), ("oak", "tree")])
            learner.used_embedding_models  # for example: ['bge-m3', 'e5-multilingual-large', 'mpnet', ...]
        """
        examples = self.build_training_examples(pairs)
        entities = sorted({e for ex in examples for e in (ex["entity_1"], ex["entity_2"])})
        pair_texts = sorted({t for ex in examples for t in (f"{ex['entity_1']} {ex['entity_2']}",
                                                            f"{ex['entity_2']} {ex['entity_1']}")})
        rows = [{} for _ in examples]
        self.used_embedding_models = []
        for name, spec in self.embedding_models.items():
            model = self._load_embedding_model(spec)
            if model is None:
                continue
            self.used_embedding_models.append(name)
            single = self._embed(model, entities, spec.get("prefix", ""), self.train_embedding_batch_size)
            joined = self._embed(model, pair_texts, spec.get("prefix", ""), self.train_embedding_batch_size)
            prefix = spec["feature_prefix"]
            for row, ex in zip(rows, examples):
                a, b = single[ex["entity_1"]], single[ex["entity_2"]]
                ab, ba = joined[f"{ex['entity_1']} {ex['entity_2']}"], joined[f"{ex['entity_2']} {ex['entity_1']}"]
                pairs_of_vectors = ((a, b), (ab, ba), (a, ab), (b, ab), (a, ba), (b, ba))
                for suffix, (x, y) in zip(self._distance_names(), pairs_of_vectors):
                    row[f"{prefix}_{suffix}"] = 1.0 - float(x.dot(y).item())
            del model, single, joined
            self._free_memory()
        if not self.used_embedding_models:
            raise RuntimeError("None of the embedding models could be loaded without trust_remote_code.")
        columns = self._feature_columns()
        features = np.array([[row[c] for c in columns] for row in rows], dtype=np.float64).astype(np.float32)
        labels = np.array([ex["label"] for ex in examples], dtype=np.int64)
        self.forest = RandomForestClassifier(
            n_estimators=self.forest_trees, max_depth=self.forest_max_depth,
            min_samples_split=self.forest_min_samples_split, min_samples_leaf=self.forest_min_samples_leaf,
            n_jobs=self.forest_jobs, random_state=self.forest_random_state)
        self.forest.fit(features, labels)
        with open(os.path.join(self._work_path(), "random_forest_model.pkl"), "wb") as f:
            pickle.dump(self.forest, f)

    def train_direction_model(self, pairs: Any, validation_pairs: Any = None) -> None:
        """
        Fine-tune the direction model. ``fit`` calls it; needs no ``load``.

        The model (``direction_model_id``) learns ``(child, parent)`` as label 1 and ``(parent, child)`` as label 0;
        with ``normalize_direction_training_labels``, the type names are cleaned first. Training runs for
        ``direction_epochs`` passes, with mixed precision on a GPU. Before each pass, one batch iterator is made and
        dropped: it uses up one random number, which sets the batch order of the pass. With ``validation_pairs``, the
        pass with the best accuracy on them is kept; otherwise the last pass is kept. The model is saved in the folder
        ``direction_model`` in ``work_dir``.

        Args:
            pairs: The training is-a pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an
                ontology split.
            validation_pairs: Is-a pairs to choose the best pass with, in the same forms. ``None`` keeps the last pass.

        Raises:
            ValueError: If there are no pairs to train on, or an item is neither a dict nor a pair.

        Example::

            learner = ELLMoRFLearner(work_dir="./results/ellmo_rf/")
            learner.train_direction_model([("dog", "animal"), ("cat", "animal")], validation_pairs=[("oak", "tree")])
            learner.direction_model_dir  # './results/ellmo_rf/direction_model'
        """
        self._seed_everything(self.direction_seed)
        train_rows = self._direction_rows(pairs)
        val_rows = self._direction_rows(validation_pairs) if validation_pairs else []
        if not train_rows:
            raise ValueError("No is-a pairs to train the direction model on.")
        tokenizer = AutoTokenizer.from_pretrained(self.direction_model_id)

        def collate(batch: List[Dict[str, Any]]) -> Any:
            enc = tokenizer([x["text_a"] for x in batch], [x["text_b"] for x in batch], truncation=True,
                            max_length=self.direction_max_length, padding=True, return_tensors="pt")
            enc["labels"] = torch.tensor([x["label"] for x in batch], dtype=torch.long)
            return enc
        train_loader = DataLoader(train_rows, batch_size=self.direction_train_batch_size, shuffle=True,
                                  collate_fn=collate)
        val_loader = DataLoader(val_rows, batch_size=self.direction_eval_batch_size, shuffle=False,
                                collate_fn=collate)
        device = torch.device(self._torch_device())
        model = AutoModelForSequenceClassification.from_pretrained(self.direction_model_id, num_labels=2).to(device)
        optimizer = torch.optim.AdamW(model.parameters(), lr=self.direction_learning_rate,
                                      weight_decay=self.direction_weight_decay)
        total_steps = max(1, self.direction_epochs * len(train_loader))
        scheduler = get_linear_schedule_with_warmup(
            optimizer, num_warmup_steps=int(math.floor(total_steps * self.direction_warmup_ratio)),
            num_training_steps=total_steps)
        use_amp = device.type == "cuda"
        scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
        best_accuracy = -1.0
        best_dir = os.path.join(self._work_path(), "direction_model")
        os.makedirs(best_dir, exist_ok=True)
        for _ in range(self.direction_epochs):
            model.train()
            iter(train_loader)
            for batch in train_loader:
                labels = batch["labels"].to(device)
                optimizer.zero_grad(set_to_none=True)
                with torch.autocast(device_type="cuda", enabled=use_amp):
                    loss = model(input_ids=batch["input_ids"].to(device),
                                 attention_mask=batch["attention_mask"].to(device), labels=labels).loss
                scaler.scale(loss).backward()
                scaler.step(optimizer)
                scaler.update()
                scheduler.step()
            accuracy = self._direction_accuracy(model, val_loader, device) if val_rows else None
            if accuracy is None or accuracy > best_accuracy:
                best_accuracy = -1.0 if accuracy is None else accuracy
                model.save_pretrained(best_dir)
                tokenizer.save_pretrained(best_dir)
        self.direction_model_dir = best_dir
        del model
        self._free_memory()

    def select_candidate_pairs(self, types: Sequence[str]) -> List[Dict[str, Any]]:
        """
        Find the related pairs among ``types`` with the random forest. Call ``fit`` (or ``train_forest``) first: it
        trains the random forest.

        Every pair of the unique, sorted types is embedded with the embedding models used in training, in chunks of
        ``test_pair_chunk_size`` pairs to bound memory, and scored. Pairs with a probability of at least
        ``forest_threshold`` are kept.

        Args:
            types: The types, or an ontology split or list of pairs whose types are used.

        Returns:
            ``{"entity_a": ..., "entity_b": ..., "probability": ...}`` dicts, in the order the pairs were scored
            (``entity_a`` comes first in the sorted types). This order says nothing about which type is the parent.

        Raises:
            RuntimeError: If the random forest has not been trained, or an embedding model used in training cannot be
                loaded now.

        Example::

            learner.fit(train_data, task="taxonomy-discovery")
            learner.select_candidate_pairs(["animal", "cat", "dog", "oak"])
            # for example: [{'entity_a': 'animal', 'entity_b': 'cat', 'probability': 0.83}, ...]
        """
        if self.forest is None:
            raise RuntimeError("Train the random forest first, with fit() or train_forest().")
        entities = self._read_types(types)
        if len(entities) < 2:
            return []
        columns_by_model = {name: [] for name in self.used_embedding_models}
        pairs: List[Tuple[str, str]] = []
        for name in self.used_embedding_models:
            spec = self.embedding_models[name]
            model = self._load_embedding_model(spec)
            if model is None:
                raise RuntimeError(f"The embedding model '{name}' used in training could not be loaded.")
            prefix = spec.get("prefix", "")
            single = self._embed(model, entities, prefix, self.test_embedding_batch_size)
            chunks = []
            pairs = []
            iterator = itertools.combinations(entities, 2)
            while True:
                chunk = list(itertools.islice(iterator, self.test_pair_chunk_size))
                if not chunk:
                    break
                pairs.extend(chunk)
                a = torch.stack([single[x] for x, _ in chunk])
                b = torch.stack([single[y] for _, y in chunk])
                texts = [f"{x} {y}" for x, y in chunk] + [f"{y} {x}" for x, y in chunk]
                joined = self._embed_list(model, texts, prefix, self.test_embedding_batch_size)
                ab, ba = joined[:len(chunk)], joined[len(chunk):]
                distances = [(a, b), (ab, ba), (a, ab), (b, ab), (a, ba), (b, ba)]
                chunks.append({f"{spec['feature_prefix']}_{suffix}":
                               (1.0 - (x * y).sum(dim=1)).to(torch.float32).numpy()
                               for suffix, (x, y) in zip(self._distance_names(), distances)})
            columns_by_model[name] = chunks
            del model, single
            self._free_memory()
        merged: Dict[str, np.ndarray] = {}
        for chunks in columns_by_model.values():
            for column in chunks[0]:
                merged[column] = np.concatenate([c[column] for c in chunks])
        features = np.column_stack([merged[c] for c in self._feature_columns()])
        probabilities = self.forest.predict_proba(features)[:, 1]
        return [{"entity_a": a, "entity_b": b, "probability": float(p)}
                for (a, b), p in zip(pairs, probabilities) if p >= float(self.forest_threshold)]

    def orient_pairs(self, candidates: Sequence[Any]) -> List[Tuple[str, str]]:
        """
        Decide which type of each related pair is the child. Call ``fit`` (or ``train_direction_model``) first: it
        trains the direction model.

        Each pair is read both ways, "A, B" and "B, A", and the way with the higher "child, parent" probability wins; on
        a tie, the type that comes first alphabetically is the child. Each pair is kept once, whichever way round it is
        given; empty names and self-pairs are skipped.

        Args:
            candidates: ``select_candidate_pairs`` results, or ``(a, b)`` tuples.

        Returns:
            ``(child, parent)`` pairs, sorted alphabetically by their two types.

        Raises:
            RuntimeError: If the direction model has not been trained.

        Example::

            learner.fit(train_data, task="taxonomy-discovery")
            learner.orient_pairs([("animal", "dog"), ("cat", "mammal")])
            # for example: [('dog', 'animal'), ('cat', 'mammal')]
        """
        if self.direction_model_dir is None:
            raise RuntimeError("Train the direction model first, with fit() or train_direction_model().")
        unique: Dict[Tuple[str, str], bool] = {}
        for item in candidates:
            a, b = (item["entity_a"], item["entity_b"]) if isinstance(item, dict) else (item[0], item[1])
            a, b = str(a).strip(), str(b).strip()
            if a and b and a != b:
                unique[(a, b) if a <= b else (b, a)] = True
        rows = sorted(unique)
        if not rows:
            return []
        device = torch.device(self._torch_device())
        tokenizer = AutoTokenizer.from_pretrained(self.direction_model_dir)
        model = AutoModelForSequenceClassification.from_pretrained(self.direction_model_dir).to(device)
        model.eval()
        oriented = []
        batch_size = max(1, int(self.direction_inference_batch_size))
        for start in range(0, len(rows), batch_size):
            chunk = rows[start:start + batch_size]
            text_a = [t for a, b in chunk for t in (a, b)]
            text_b = [t for a, b in chunk for t in (b, a)]
            enc = tokenizer(text_a, text_b, padding=True, truncation=True, max_length=self.direction_max_length,
                            return_tensors="pt")
            enc = {k: v.to(device) for k, v in enc.items()}
            with torch.no_grad():
                probs = torch.softmax(model(**enc).logits, dim=-1)[:, 1].detach().cpu().tolist()
            for i, (a, b) in enumerate(chunk):
                oriented.append((a, b) if probs[2 * i] >= probs[2 * i + 1] else (b, a))
        del model
        self._free_memory()
        return oriented

    def find_is_a(self, types: Sequence[str]) -> List[Dict[str, str]]:
        """
        Find the is-a links among ``types``. Call ``fit`` first: it trains both models.

        ``predict`` calls this with the test types. It runs ``select_candidate_pairs``, then ``orient_pairs``.

        Args:
            types: The types, or an ontology split or list of pairs whose types are used.

        Returns:
            ``{"parent": ..., "child": ...}`` dicts, sorted alphabetically by their two types.

        Raises:
            RuntimeError: If ``fit`` has not been called, or an embedding model used in training cannot be loaded now.

        Example::

            learner.fit(train_data, task="taxonomy-discovery")
            learner.find_is_a(["animal", "cat", "dog", "mammal"])
            # for example: [{'parent': 'animal', 'child': 'cat'}, {'parent': 'mammal', 'child': 'cat'}, ...]
        """
        return [{"parent": parent, "child": child}
                for child, parent in self.orient_pairs(self.select_candidate_pairs(types))]

    def _distance_names(self) -> List[str]:
        """
        Name the six cosine distances computed per embedding model, in the order they are computed.

        Returns:
            The six names, such as ``"single_single_cosine_distance"`` (the distance between A and B).
        """
        return ["single_single_cosine_distance", "ab_ba_cosine_distance", "a_ab_cosine_distance",
                "b_ab_cosine_distance", "a_ba_cosine_distance", "b_ba_cosine_distance"]

    def _feature_columns(self) -> List[str]:
        """
        Name the random forest's features: each used embedding model's ``feature_prefix`` with each distance name.

        Returns:
            The feature names, sorted; the forest's columns are in this order.
        """
        return sorted(f"{self.embedding_models[name]['feature_prefix']}_{suffix}"
                      for name in self.used_embedding_models for suffix in self._distance_names())

    def _load_embedding_model(self, spec: Dict[str, str]) -> Any:
        """
        Load one sentence-transformers embedding model on the chosen device, without remote code.

        Args:
            spec: One entry of ``embedding_models``; its ``"hf_name"`` is loaded.

        Returns:
            The model, or ``None`` if it cannot be loaded (for example because it needs ``trust_remote_code``).
        """
        try:
            return SentenceTransformer(spec["hf_name"], device=self._torch_device(), trust_remote_code=False)
        except Exception:
            return None

    def _embed_list(self, model: Any, texts: List[str], prefix: str, batch_size: int) -> Any:
        """
        Embed texts in batches. The embeddings have length 1, so a dot product gives the cosine similarity.

        Args:
            model: A sentence-transformers model.
            texts: The texts.
            prefix: Text put before every text; some models expect one, such as ``"query: "``.
            batch_size: Texts per batch.

        Returns:
            One CPU tensor with a row per text.
        """
        prefixed = [prefix + t for t in texts] if prefix else texts
        parts = []
        with torch.inference_mode():
            for i in range(0, len(prefixed), batch_size):
                parts.append(model.encode(prefixed[i:i + batch_size], batch_size=batch_size, convert_to_tensor=True,
                                          normalize_embeddings=True, show_progress_bar=False,
                                          device=self._torch_device()).detach().cpu())
        return parts[0] if len(parts) == 1 else torch.cat(parts, dim=0)

    def _embed(self, model: Any, texts: List[str], prefix: str, batch_size: int) -> Dict[str, Any]:
        """
        Embed texts and return each text's embedding.

        Args:
            model: A sentence-transformers model.
            texts: The texts.
            prefix: Text put before every text; some models expect one, such as ``"query: "``.
            batch_size: Texts per batch.

        Returns:
            ``{text: embedding}``.
        """
        vectors = self._embed_list(model, texts, prefix, batch_size)
        return {text: vectors[i] for i, text in enumerate(texts)}

    def _normalize_label(self, label: str) -> str:
        """
        Clean a type name for the direction model's training.

        Hyphens, dashes and underscores become spaces, joined words are split before a capital letter ("MediaType"
        becomes "Media Type"), and runs of spaces become one.

        Args:
            label: The type name.

        Returns:
            The cleaned name.
        """
        text = re.sub(r"[‐‑‒–—−\-]", " ", str(label)).replace("_", " ")
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    def _direction_rows(self, pairs: Any) -> List[Dict[str, Any]]:
        """
        Build the direction model's rows from is-a pairs. Used by ``train_direction_model``.

        Each pair gives ``(child, parent)`` with label 1 and ``(parent, child)`` with label 0. With
        ``normalize_direction_training_labels``, the names are cleaned first (``_normalize_label``), and pairs that
        become empty or repeat a cleaned pair are skipped. Self-links and repeated rows are always skipped.

        Args:
            pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an ontology split.

        Returns:
            ``{"text_a": ..., "text_b": ..., "label": ...}`` dicts.

        Raises:
            ValueError: If an item is neither a dict nor a pair.
        """
        rows, seen, cleaned_edges = [], set(), set()
        for child, parent in self._read_pairs(pairs):
            if self.normalize_direction_training_labels:
                child, parent = self._normalize_label(child), self._normalize_label(parent)
                if not child or not parent or child == parent or (child, parent) in cleaned_edges:
                    continue
                cleaned_edges.add((child, parent))
            if child == parent:
                continue
            for row in ((child, parent, 1), (parent, child, 0)):
                if row not in seen:
                    rows.append({"text_a": row[0], "text_b": row[1], "label": row[2]})
                    seen.add(row)
        return rows

    def _direction_accuracy(self, model: Any, loader: Any, device: Any) -> float:
        """
        Measure the direction model's accuracy on the validation pairs. Used by ``train_direction_model``.

        The model is switched to evaluation mode. As in training, one batch iterator is made and dropped first: it uses
        up one random number.

        Args:
            model: The direction model.
            loader: The validation pairs, in batches.
            device: The torch device the model is on.

        Returns:
            The share of rows whose label is predicted correctly; 0.0 when there are no rows.
        """
        model.eval()
        truth, guesses = [], []
        iter(loader)
        with torch.no_grad():
            for batch in loader:
                logits = model(input_ids=batch["input_ids"].to(device),
                               attention_mask=batch["attention_mask"].to(device),
                               labels=batch["labels"].to(device)).logits
                guesses.extend(torch.argmax(logits, dim=-1).cpu().tolist())
                truth.extend(batch["labels"].tolist())
        return float(np.mean(np.array(truth) == np.array(guesses))) if truth else 0.0

    def _split_validation(self, pairs: List[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
        """
        Keep ``validation_fraction`` of the is-a pairs out for validation. Used by ``fit``.

        The pairs to keep out are drawn at random with ``direction_seed``. If the share rounds to no pairs or to all
        pairs, nothing is kept out.

        Args:
            pairs: ``(child, parent)`` pairs.

        Returns:
            The training pairs and the validation pairs, each in their original order.
        """
        count = int(round(len(pairs) * float(self.validation_fraction or 0)))
        if count <= 0 or count >= len(pairs):
            return pairs, []
        order = list(range(len(pairs)))
        random.Random(self.direction_seed).shuffle(order)
        held_out = set(order[:count])
        return ([p for i, p in enumerate(pairs) if i not in held_out],
                [p for i, p in enumerate(pairs) if i in held_out])

    def _seed_everything(self, seed: int) -> None:
        """
        Seed the random numbers of Python, NumPy and PyTorch (on the GPU too), so that training can be repeated.

        Args:
            seed: The seed.
        """
        random.seed(seed)
        np.random.seed(seed)
        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)

    def _torch_device(self) -> str:
        """
        Return the device to use, choosing it with ``load`` if that has not been done.

        Returns:
            ``device``: ``"cuda"`` or ``"cpu"``, or the device that was set.
        """
        if self.device is None:
            self.load()
        return self.device

    def _free_memory(self) -> None:
        """
        Free memory between the heavy steps: Python's unused objects and PyTorch's cached GPU memory.
        """
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def _work_path(self) -> str:
        """
        Return the folder for the trained models, and create it if needed.

        If ``work_dir`` is not set, a new temporary folder is made and kept in ``work_dir``.

        Returns:
            The folder's path.
        """
        if self.work_dir is None:
            self.work_dir = tempfile.mkdtemp(prefix="ellmo_taxonomy_")
        os.makedirs(self.work_dir, exist_ok=True)
        return self.work_dir

    def _read_pairs(self, data: Any) -> List[Tuple[str, str]]:
        """
        Collect the is-a pairs in the data. Used by ``tasks_data_former``, ``_taxonomy_discovery`` and the training
        steps.

        Args:
            data: An ontology split (its is-a links), ``{"parent": ..., "child": ...}`` dicts, or ``(child, parent)`` or
                ``(child, relation, parent)`` tuples.

        Returns:
            ``(child, parent)`` pairs as text, in the order given.

        Raises:
            ValueError: If an item is neither a dict nor a tuple or list of two or three items.
            KeyError: If a dict has no ``"parent"`` or ``"child"``.
        """
        if hasattr(data, "type_taxonomies"):
            return [(str(r.child), str(r.parent)) for r in data.type_taxonomies.taxonomies]
        pairs = []
        for item in data or []:
            if isinstance(item, dict):
                pairs.append((str(item["child"]), str(item["parent"])))
            elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
                pairs.append((str(item[0]), str(item[-1])))
            else:
                raise ValueError("Training data must hold is-a pairs, such as {'parent': ..., 'child': ...}.")
        return pairs

    def _read_types(self, data: Any) -> List[str]:
        """
        Collect the types in the data. Used by ``tasks_data_former`` and ``_taxonomy_discovery``.

        Args:
            data: An ontology split (its is-a links are used), ``{"parent": ..., "child": ...}`` dicts,
                ``(child, parent)`` tuples (their first and last items are used) or types.

        Returns:
            The unique types, sorted, without spaces at either end; empty ones are left out.
        """
        if hasattr(data, "type_taxonomies"):
            items = [v for rel in data.type_taxonomies.taxonomies for v in (rel.parent, rel.child)]
        else:
            items = []
            for item in data or []:
                if isinstance(item, dict):
                    items.extend([item.get("parent"), item.get("child")])
                elif isinstance(item, (list, tuple)):
                    items.extend([item[0], item[-1]])
                else:
                    items.append(item)
        return sorted({str(v).strip() for v in items if v is not None and str(v).strip()})


class ELLMoSFTLearner(AutoLearner):
    """
    Three-way cross-encoder: one fine-tuned model reads a type pair (A, B) and says "A is-a B", "B is-a A" or "not
    related".

    ``fit`` fine-tunes a cross-encoder (ModernBERT-large) on three kinds of training pairs: each is-a pair as (child,
    parent) with label 1, the same pair reversed with label 2, and random unrelated pairs with label 0. Part of the is-a
    pairs (``validation_fraction``) is kept out, and the weights that score best on it are kept.

    To predict, every pair of test types is classified, and labels 1 and 2 become is-a links.

    How to use it:

    1. Create the learner. Calling ``load()`` is optional (see below).
    2. Call ``fit`` with the training data and ``task="taxonomy-discovery"``.
    3. Call ``predict`` with the test data and the same task.

    The training data is an ontology split or a list of ``{"parent": ..., "child": ...}`` pairs; the test data can also
    be a list of types. ``predict`` returns ``{"parent": ..., "child": ...}`` dicts. A GPU makes training much faster.

    Example::

        learner = ELLMoSFTLearner(work_dir="./results/ellmo_sft/")
        learner.load()
        learner.fit(train_data, task="taxonomy-discovery")
        predictions = learner.predict(test_data, task="taxonomy-discovery")

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` only chooses the device: a GPU when there is one, unless ``device`` is set. If you skip it, the device
      is chosen the first time it is needed. The model loads in ``fit`` and ``predict``, not here.
    * ``fit`` fine-tunes the model and saves its weights in ``work_dir``. ``predict``, ``find_is_a`` and
      ``classify_pairs`` need it. You can also train with ``train``.
    * ``build_training_examples``, ``tasks_data_former`` and ``get_config`` need neither.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you. Each step is also a public method, so you
    can run the steps one by one and look at what each returns.
    """

    def __init__(
        self,
        model_id: str = "answerdotai/ModernBERT-large",
        *,
        device: Optional[str] = None,
        seed: int = 42,
        epochs: int = 3,
        learning_rate: float = 2e-5,
        weight_decay: float = 0.01,
        warmup_ratio: float = 0.1,
        max_length: int = 16,
        truncate_inputs: bool = True,
        train_batch_size: int = 64,
        eval_batch_size: int = 128,
        negative_ratio: float = 1.0,
        mixed_precision: bool = True,
        freeze_backbone: bool = False,
        evaluate_every_batch: bool = False,
        evaluate_every_n_batches: int = 1,
        max_train_batches: Optional[int] = None,
        dataloader_workers: int = 0,
        validation_fraction: float = 0.1,
        inference_batch_size: int = 128,
        work_dir: Optional[str] = None,
    ):
        """
        Args:
            model_id: Hugging Face model that is fine-tuned.
            device: ``"cpu"`` or ``"cuda"``. ``None`` uses a GPU when there is one.
            seed: Random seed for sampling the training pairs and for training.
            epochs: Training passes over the data.
            learning_rate: Learning rate.
            weight_decay: Weight decay.
            warmup_ratio: Share of the training steps in which the learning rate rises.
            max_length: Longest input, in tokens (type names are short).
            truncate_inputs: Cut inputs longer than ``max_length``.
            train_batch_size: Pairs per training step.
            eval_batch_size: Pairs per batch when the validation pairs are scored.
            negative_ratio: Unrelated pairs sampled per is-a pair.
            mixed_precision: Train in half precision on a GPU (faster, less memory).
            freeze_backbone: Train only the classification head, not the whole model.
            evaluate_every_batch: Score the validation pairs after every ``evaluate_every_n_batches`` training
                steps instead of after every pass.
            evaluate_every_n_batches: How often to score the validation pairs with ``evaluate_every_batch``.
            max_train_batches: Stop each pass after this many steps. ``None`` means no limit.
            dataloader_workers: Processes that prepare the batches. The result is the same for any number; 0
                avoids problems on Windows and in notebooks.
            validation_fraction: Share of the training is-a pairs kept out to choose the best training pass.
                0 trains on all pairs and keeps the last pass.
            inference_batch_size: Pairs per batch when the test pairs are classified.
            work_dir: Folder for the trained model. ``None`` uses a temporary folder.
        """
        super().__init__()
        self.model_id = model_id
        self.device = device
        self.seed = seed
        self.epochs = epochs
        self.learning_rate = learning_rate
        self.weight_decay = weight_decay
        self.warmup_ratio = warmup_ratio
        self.max_length = max_length
        self.truncate_inputs = truncate_inputs
        self.train_batch_size = train_batch_size
        self.eval_batch_size = eval_batch_size
        self.negative_ratio = negative_ratio
        self.mixed_precision = mixed_precision
        self.freeze_backbone = freeze_backbone
        self.evaluate_every_batch = evaluate_every_batch
        self.evaluate_every_n_batches = evaluate_every_n_batches
        self.max_train_batches = max_train_batches
        self.dataloader_workers = dataloader_workers
        self.validation_fraction = validation_fraction
        self.inference_batch_size = inference_batch_size
        self.work_dir = work_dir
        self.model_path: Optional[str] = None

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        After ``load`` and ``fit``, ``device`` and ``work_dir`` hold the device and the folder that were chosen.

        Returns:
            A dict with each ``__init__`` argument and its current value.

        Example::

            config = learner.get_config()
            same_learner = ELLMoSFTLearner(**config)  # a learner with the same settings
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name != "self"}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Choose the device: a GPU when there is one, unless ``device`` is set. The model loads in ``fit``, not here.

        Calling it is optional: if you skip it, the device is chosen the first time it is needed. ``LearnerPipeline``
        calls it for you.

        Args:
            model_id: A Hugging Face model to fine-tune instead of ``model_id``. ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Example::

            learner = ELLMoSFTLearner()
            learner.load()
            learner.device  # 'cuda' or 'cpu'
        """
        if model_id is not None:
            self.model_id = model_id
        if self.device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> Any:
        """
        Prepare the data for ``fit`` or ``predict``. They call it for you (unless ``ontologizer=False``); needs no
        ``load``.

        Args:
            data: An ontology split or a list of ``{"parent": ..., "child": ...}`` pairs. Test data can also be a list
                of types.
            task: The task. Only ``"taxonomy-discovery"`` is handled here; other tasks go to the base class.
            test: ``True`` for test data, ``False`` for training data.

        Returns:
            For training data, ``(child, parent)`` pairs; for test data, the unique types, sorted.

        Raises:
            ValueError: If an item of the training data is neither a dict nor a pair.
            KeyError: If a dict in the training data has no ``"parent"`` or ``"child"``.

        Example:
            >>> learner = ELLMoSFTLearner()
            >>> learner.tasks_data_former([{"parent": "animal", "child": "dog"}], task="taxonomy-discovery")
            [('dog', 'animal')]
        """
        if task != "taxonomy-discovery":
            return super().tasks_data_former(data, task, test)
        return self._read_types(data) if test else self._read_pairs(data)

    def _taxonomy_discovery(self, data: Any, test: bool = False) -> Optional[List[Dict[str, str]]]:
        """
        Do the work of ``fit`` and ``predict``, which call it.

        When training, the model is fine-tuned on all is-a pairs except the ``validation_fraction`` kept out to choose
        the best weights (``train``). At test time, the is-a links among the test types are found with ``find_is_a``.

        Args:
            data: The data from ``tasks_data_former``.
            test: ``True`` to predict, ``False`` to train.

        Returns:
            ``None`` when training; otherwise ``{"parent": ..., "child": ...}`` dicts.

        Raises:
            ValueError: If the training data holds no is-a pairs.
            RuntimeError: If ``predict`` is called before ``fit``.
        """
        if test:
            return self.find_is_a(self._read_types(data))
        pairs = self._read_pairs(data)
        if not pairs:
            raise ValueError("No is-a pairs to train on.")
        self.train(*self._split_validation(pairs))
        return None

    def build_training_examples(self, pairs: Any) -> List[Tuple[str, str, int]]:
        """
        Return the training examples. Needs no ``load`` or ``fit``; ``train`` calls it.

        Each is-a pair gives ``(child, parent, 1)`` and ``(parent, child, 2)``, once. Then ``negative_ratio`` unrelated
        pairs per is-a pair are drawn at random from the types, with ``seed``; pairs that are linked either way are
        skipped. With very few types, fewer unrelated pairs may be found. Type names lose spaces at either end, and the
        examples are shuffled with ``seed``.

        Args:
            pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an ontology split.

        Returns:
            ``(a, b, label)`` tuples.

        Raises:
            ValueError: If an item is neither a dict nor a pair.

        Example:
            >>> learner = ELLMoSFTLearner()
            >>> examples = learner.build_training_examples([("dog", "animal"), ("oak", "tree")])
            >>> sorted(label for _, _, label in examples)
            [0, 0, 1, 1, 2, 2]
        """
        rng = random.Random(self.seed)
        directed: Set[Tuple[str, str]] = set()
        undirected: Set[Tuple[str, ...]] = set()
        vocab: Set[str] = set()
        for child, parent in self._read_pairs(pairs):
            child, parent = child.strip(), parent.strip()
            directed.add((child, parent))
            undirected.add(tuple(sorted((child, parent))))
            vocab.update([child, parent])
        examples: List[Tuple[str, str, int]] = []
        for child, parent in directed:
            examples.append((child, parent, 1))
            examples.append((parent, child, 2))
        words, negatives = sorted(vocab), set()
        wanted = int(len(directed) * self.negative_ratio)
        if len(words) >= 2:
            attempts, max_attempts = 0, max(1000, wanted * 20)
            while len(negatives) < wanted and attempts < max_attempts:
                a, b = rng.sample(words, 2)
                if tuple(sorted((a, b))) not in undirected:
                    negatives.add((a, b))
                attempts += 1
        examples.extend((a, b, 0) for a, b in list(negatives))
        rng.shuffle(examples)
        return examples

    def train(self, pairs: Any, validation_pairs: Any = None) -> None:
        """
        Fine-tune the three-way model. ``fit`` calls it with the training pairs; needs no ``load``.

        The training examples come from ``build_training_examples``. Training runs for ``epochs`` passes of at most
        ``max_train_batches`` steps each, with mixed precision on a GPU when ``mixed_precision`` is on. With
        ``freeze_backbone``, only the classification head learns.

        With ``validation_pairs``, the model is scored on their examples (built the same way) before training and after
        each pass, or every ``evaluate_every_n_batches`` steps with ``evaluate_every_batch``, and the weights with the
        best accuracy are kept. After a check in the middle of a pass, training goes on in evaluation mode (dropout off)
        until the next pass starts. Without ``validation_pairs``, the last weights are kept. The weights are saved as
        ``best_model.pt`` in ``work_dir``.

        Args:
            pairs: The training is-a pairs: ``(child, parent)`` tuples, ``{"parent": ..., "child": ...}`` dicts or an
                ontology split.
            validation_pairs: Is-a pairs to choose the best weights with, in the same forms. ``None`` keeps the last
                weights.

        Raises:
            ValueError: If there are no pairs to train on, an item is neither a dict nor a pair, or ``freeze_backbone``
                is on and the model has no ``base_model``.

        Example::

            learner = ELLMoSFTLearner(epochs=1, work_dir="./results/ellmo_sft/")
            learner.train([("dog", "animal"), ("cat", "animal"), ("oak", "tree")])
            learner.model_path  # './results/ellmo_sft/best_model.pt'
        """
        random.seed(self.seed)
        torch.manual_seed(self.seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(self.seed)
        train_examples = self.build_training_examples(pairs)
        val_examples = self.build_training_examples(validation_pairs) if validation_pairs else []
        if not train_examples:
            raise ValueError("No is-a pairs to train on.")
        device = torch.device(self._torch_device())
        tokenizer = AutoTokenizer.from_pretrained(self.model_id)
        model = AutoModelForSequenceClassification.from_pretrained(self.model_id, num_labels=3).to(device)
        if self.freeze_backbone:
            if not hasattr(model, "base_model"):
                raise ValueError("Could not find base_model on the cross-encoder to freeze.")
            for parameter in model.base_model.parameters():
                parameter.requires_grad = False

        def collate(batch: List[Tuple[str, str, int]]) -> Any:
            options: Dict[str, Any] = {"padding": True, "truncation": self.truncate_inputs, "return_tensors": "pt"}
            if self.truncate_inputs:
                options["max_length"] = self.max_length
            enc = tokenizer([x[0] for x in batch], [x[1] for x in batch], **options)
            enc["labels"] = torch.tensor([x[2] for x in batch], dtype=torch.long)
            return enc
        train_loader = DataLoader(train_examples, batch_size=self.train_batch_size, shuffle=True,
                                  num_workers=self.dataloader_workers, collate_fn=collate)
        val_loader = DataLoader(val_examples, batch_size=self.eval_batch_size, shuffle=False,
                                num_workers=self.dataloader_workers, collate_fn=collate)
        steps_per_epoch = len(train_loader)
        if self.max_train_batches is not None:
            steps_per_epoch = min(steps_per_epoch, self.max_train_batches)
        total_steps = max(steps_per_epoch * self.epochs, 1)
        optimizer = torch.optim.AdamW(filter(lambda p: p.requires_grad, model.parameters()), lr=self.learning_rate,
                                      weight_decay=self.weight_decay)
        scheduler = get_linear_schedule_with_warmup(optimizer, num_warmup_steps=int(total_steps * self.warmup_ratio),
                                                    num_training_steps=total_steps)
        use_amp = self.mixed_precision and device.type == "cuda"
        scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
        best_path = os.path.join(self._work_path(), "best_model.pt")
        best_accuracy = -float("inf")

        def keep_if_best() -> None:
            nonlocal best_accuracy
            accuracy = self._accuracy(model, val_loader, device)
            if accuracy > best_accuracy:
                best_accuracy = accuracy
                torch.save(model.state_dict(), best_path)
        if val_examples:
            keep_if_best()
        for _ in range(self.epochs):
            model.train()
            for batch_index, batch in enumerate(train_loader, start=1):
                batch = {k: v.to(device) for k, v in batch.items()}
                optimizer.zero_grad()
                with torch.autocast(device_type="cuda", enabled=use_amp):
                    loss = model(**batch).loss
                scaler.scale(loss).backward()
                scaler.step(optimizer)
                scaler.update()
                scheduler.step()
                every = max(int(self.evaluate_every_n_batches), 1)
                if val_examples and self.evaluate_every_batch and batch_index % every == 0:
                    keep_if_best()
                if self.max_train_batches is not None and batch_index >= self.max_train_batches:
                    break
            if val_examples and not self.evaluate_every_batch:
                keep_if_best()
        if not val_examples:
            torch.save(model.state_dict(), best_path)
        self.model_path = best_path
        model = None
        self._free_memory()

    def classify_pairs(self, pairs: Sequence[Tuple[str, str]]) -> List[int]:
        """
        Classify type pairs with the trained model. Call ``fit`` (or ``train``) first: it trains the model.

        The model is built from ``model_id`` with the trained weights, for each call.

        Args:
            pairs: ``(a, b)`` pairs.

        Returns:
            One label per pair: 0 = not related, 1 = a is-a b, 2 = b is-a a.

        Raises:
            RuntimeError: If the model has not been trained.

        Example::

            learner.fit(train_data, task="taxonomy-discovery")
            learner.classify_pairs([("dog", "animal"), ("animal", "dog"), ("dog", "car")])
            # for example: [1, 2, 0]
        """
        if self.model_path is None:
            raise RuntimeError("Train the model first, with fit() or train().")
        pairs = list(pairs)
        if not pairs:
            return []
        device = torch.device(self._torch_device())
        tokenizer = AutoTokenizer.from_pretrained(self.model_id)
        model = AutoModelForSequenceClassification.from_pretrained(self.model_id, num_labels=3)
        model.load_state_dict(torch.load(self.model_path, map_location=device))
        model.to(device)
        model.eval()
        labels: List[int] = []
        batch_size = max(int(self.inference_batch_size), 1)
        with torch.no_grad():
            for start in range(0, len(pairs), batch_size):
                chunk = pairs[start:start + batch_size]
                enc = tokenizer([a for a, _ in chunk], [b for _, b in chunk], padding=True,
                                truncation=self.truncate_inputs, max_length=self.max_length, return_tensors="pt")
                enc = {k: v.to(device) for k, v in enc.items()}
                labels.extend(int(x) for x in torch.argmax(model(**enc).logits, dim=-1).cpu().tolist())
        del model
        self._free_memory()
        return labels

    def find_is_a(self, types: Sequence[str]) -> List[Dict[str, str]]:
        """
        Find the is-a links among ``types``. Call ``fit`` first: it trains the model.

        ``predict`` calls this with the test types. The types are made unique and sorted, and every pair is classified
        once, as (first, second) in that order.

        Args:
            types: The types, or an ontology split or list of pairs whose types are used.

        Returns:
            ``{"parent": ..., "child": ...}`` dicts, in the order of the pairs.

        Raises:
            RuntimeError: If ``fit`` has not been called.

        Example::

            learner.fit(train_data, task="taxonomy-discovery")
            learner.find_is_a(["animal", "cat", "dog", "mammal"])
            # for example: [{'parent': 'animal', 'child': 'cat'}, {'parent': 'animal', 'child': 'dog'}, ...]
        """
        entities = self._read_types(types)
        pairs = list(itertools.combinations(entities, 2))
        links, seen = [], set()
        for (a, b), label in zip(pairs, self.classify_pairs(pairs)):
            link = (a, b) if label == 1 else (b, a) if label == 2 else None
            if link is not None and link not in seen:
                seen.add(link)
                links.append({"parent": link[1], "child": link[0]})
        return links

    def _accuracy(self, model: Any, loader: Any, device: Any) -> float:
        """
        Measure the model's accuracy on the validation examples. Used by ``train``.

        The model is switched to evaluation mode.

        Args:
            model: The model.
            loader: The validation examples, in batches.
            device: The torch device the model is on.

        Returns:
            The share of examples whose label (0, 1 or 2) is predicted correctly.
        """
        model.eval()
        logits, labels = [], []
        with torch.no_grad():
            for batch in loader:
                batch = {k: v.to(device) for k, v in batch.items()}
                logits.append(model(**batch).logits.cpu())
                labels.append(batch["labels"].cpu())
        return float((torch.cat(logits).argmax(dim=-1) == torch.cat(labels)).float().mean().item())

    def _split_validation(self, pairs: List[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
        """
        Keep ``validation_fraction`` of the is-a pairs out for validation. Used by ``fit``.

        The pairs to keep out are drawn at random with ``seed``. If the share rounds to no pairs or to all pairs,
        nothing is kept out.

        Args:
            pairs: ``(child, parent)`` pairs.

        Returns:
            The training pairs and the validation pairs, each in their original order.
        """
        count = int(round(len(pairs) * float(self.validation_fraction or 0)))
        if count <= 0 or count >= len(pairs):
            return pairs, []
        order = list(range(len(pairs)))
        random.Random(self.seed).shuffle(order)
        held_out = set(order[:count])
        return ([p for i, p in enumerate(pairs) if i not in held_out],
                [p for i, p in enumerate(pairs) if i in held_out])

    def _torch_device(self) -> str:
        """
        Return the device to use, choosing it with ``load`` if that has not been done.

        Returns:
            ``device``: ``"cuda"`` or ``"cpu"``, or the device that was set.
        """
        if self.device is None:
            self.load()
        return self.device

    def _free_memory(self) -> None:
        """
        Free memory after training or prediction: Python's unused objects and PyTorch's cached GPU memory.
        """
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def _work_path(self) -> str:
        """
        Return the folder for the trained model, and create it if needed.

        If ``work_dir`` is not set, a new temporary folder is made and kept in ``work_dir``.

        Returns:
            The folder's path.
        """
        if self.work_dir is None:
            self.work_dir = tempfile.mkdtemp(prefix="ellmo_taxonomy_")
        os.makedirs(self.work_dir, exist_ok=True)
        return self.work_dir

    def _read_pairs(self, data: Any) -> List[Tuple[str, str]]:
        """
        Collect the is-a pairs in the data. Used by ``tasks_data_former``, ``_taxonomy_discovery`` and the training
        steps.

        Args:
            data: An ontology split (its is-a links), ``{"parent": ..., "child": ...}`` dicts, or ``(child, parent)`` or
                ``(child, relation, parent)`` tuples.

        Returns:
            ``(child, parent)`` pairs as text, in the order given.

        Raises:
            ValueError: If an item is neither a dict nor a tuple or list of two or three items.
            KeyError: If a dict has no ``"parent"`` or ``"child"``.
        """
        if hasattr(data, "type_taxonomies"):
            return [(str(r.child), str(r.parent)) for r in data.type_taxonomies.taxonomies]
        pairs = []
        for item in data or []:
            if isinstance(item, dict):
                pairs.append((str(item["child"]), str(item["parent"])))
            elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
                pairs.append((str(item[0]), str(item[-1])))
            else:
                raise ValueError("Training data must hold is-a pairs, such as {'parent': ..., 'child': ...}.")
        return pairs

    def _read_types(self, data: Any) -> List[str]:
        """
        Collect the types in the data. Used by ``tasks_data_former`` and ``_taxonomy_discovery``.

        Args:
            data: An ontology split (its is-a links are used), ``{"parent": ..., "child": ...}`` dicts,
                ``(child, parent)`` tuples (their first and last items are used) or types.

        Returns:
            The unique types, sorted, without spaces at either end; empty ones are left out.
        """
        if hasattr(data, "type_taxonomies"):
            items = [v for rel in data.type_taxonomies.taxonomies for v in (rel.parent, rel.child)]
        else:
            items = []
            for item in data or []:
                if isinstance(item, dict):
                    items.extend([item.get("parent"), item.get("child")])
                elif isinstance(item, (list, tuple)):
                    items.extend([item[0], item[-1]])
                else:
                    items.append(item)
        return sorted({str(v).strip() for v in items if v is not None and str(v).strip()})