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
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple
import numpy as np
from ...base import AutoLearner

class LISTCortAIxBaseLearner(AutoLearner):
    """
    Shared base class for the LISTCortAIx learners.

    It holds what every LISTCortAIx learner needs: an OpenAI-compatible chat model that answers in JSON, a sentence embedding model, the training document
    index used to retrieve few-shot examples, the TF-IDF gates that skip documents with nothing to extract, and parallel LLM calls per item.

    The default backend is a vLLM server running ``Qwen/Qwen3.5-27B`` with thinking enabled(``llm_profile="qwen"``).
    Use ``llm_profile="openai"`` for endpoints that only accept the standard OpenAI parameters, such as Ollama.

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> learner = LISTCortAIxText2OntoLearner(model_id="Qwen/Qwen3.5-27B", client=client)
        >>> learner.load()
    """

    def __init__(
        self,
        model_id: str = "Qwen/Qwen3.5-27B",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        client: Optional[Any] = None,
        llm_profile: str = "qwen",
        reasoning_effort: Optional[str] = None,
        temperature: float = 0.0,
        top_p: float = 0.95,
        top_k: int = 20,
        min_p: float = 0.0,
        presence_penalty: float = 1.5,
        repetition_penalty: float = 1.0,
        max_tokens: int = 16384,
        thinking_budget: Optional[int] = 4096,
        json_mode: bool = True,
        request_timeout: float = 900.0,
        max_request_attempts: int = 3,
        max_consecutive_errors: int = 5,
        workers: int = 20,
        embedding_model_id: str = "all-MiniLM-L6-v2",
        embedding_batch_size: int = 512,
        gate_cv_folds: int = 5,
        gate_min_recall: float = 0.95,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the model access, generation, request, retrieval and gate settings.

        Args:
            model_id: Chat model name as served by the endpoint.
            api_key: Endpoint API key (a vLLM server accepts any value, such as ``"EMPTY"``).
            base_url: OpenAI-compatible endpoint URL, such as ``"http://localhost:30000/v1"``.
            client: Optional preconfigured OpenAI-compatible client; when given, api_key and base_url are not used.
            llm_profile: Backend profile: ``"qwen"`` (vLLM with Qwen3 thinking control), ``"gpt-oss"`` (vLLM with ``reasoning_effort``), ``"vllm"`` (vLLM sampling options only) or ``"openai"`` (standard OpenAI parameters only).
            reasoning_effort: ``"low"``, ``"medium"`` or ``"high"`` for the ``"gpt-oss"`` profile.
            temperature: Sampling temperature; 0.0 gives deterministic answers.
            top_p: Nucleus sampling probability mass.
            top_k: Most likely tokens considered per step (vLLM profiles only).
            min_p: Minimum token probability relative to the most likely token (vLLM profiles only).
            presence_penalty: Penalty for tokens already present in the answer.
            repetition_penalty: Penalty for repeated tokens (vLLM profiles only).
            max_tokens: Token budget per answer, reasoning included.
            thinking_budget: Most reasoning tokens before the model must answer (``"qwen"`` profile).
            json_mode: Ask the endpoint for JSON output (``response_format``); turn off for endpoints without it.
            request_timeout: Seconds to wait for one answer.
            max_request_attempts: Tries per request before it fails; waits 1, 2, 4, ... seconds (at most 30) between tries.
            max_consecutive_errors: Failed requests in a row that stop a prediction step.
            workers: Parallel LLM calls.
            embedding_model_id: Sentence embedding model used for retrieval.
            embedding_batch_size: Texts encoded per batch when indexing training data.
            gate_cv_folds: Cross-validation folds used to tune a gate threshold set to ``None``.
            gate_min_recall: Recall a tuned gate threshold must keep on documents that need the LLM.
            **kwargs: Additional arguments passed to AutoLearner.

        Raises:
            ValueError: If ``llm_profile`` is not one of the supported profiles.
        """
        super().__init__(**kwargs)
        # Per-profile capabilities: vLLM sampling extensions and the way reasoning is requested
        self.llm_profiles = {
            "qwen": {"vllm_sampling": True, "reasoning": "qwen"},
            "gpt-oss": {"vllm_sampling": True, "reasoning": "effort"},
            "vllm": {"vllm_sampling": True, "reasoning": None},
            "openai": {"vllm_sampling": False, "reasoning": None},
        }
        if llm_profile not in self.llm_profiles:
            raise ValueError(f"Unknown llm_profile {llm_profile!r}; choose from {sorted(self.llm_profiles)}.")

        # Model access
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.llm_profile = llm_profile
        self.reasoning_effort = reasoning_effort

        # Generation
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.min_p = min_p
        self.presence_penalty = presence_penalty
        self.repetition_penalty = repetition_penalty
        self.max_tokens = max_tokens
        self.thinking_budget = thinking_budget
        self.json_mode = json_mode

        # Requests
        self.request_timeout = request_timeout
        self.max_request_attempts = max_request_attempts
        self.max_consecutive_errors = max_consecutive_errors
        self.workers = workers

        # Retrieval
        self.embedding_model_id = embedding_model_id
        self.embedding_batch_size = embedding_batch_size

        # Gates
        self.gate_cv_folds = gate_cv_folds
        self.gate_min_recall = gate_min_recall

        # Kept private so the client and models are not copied with the settings
        self._client = client
        self._embedder = None
        self._document_index: Optional[LISTCortAIxBaseLearner.DocumentIndex] = None

    class DocumentIndex:
        """
        Embedding index over training documents, used to pick few-shot examples.

        It keeps the training documents with their terms, types and is-a pairs, so that each step can find the
        documents most similar to a text and show them to the model as examples.

        Example::

            >>> index = LISTCortAIxBaseLearner.DocumentIndex(documents, embedder)
            >>> similar = index.query("Title: Cheese ...", k=3, required_field="taxonomic_pairs")
        """

        def __init__(self, documents: List[Dict[str, Any]], embedder: Any, batch_size: int = 512) -> None:
            """
            Encode the training documents.

            Args:
                documents: Training documents, as built by ``LISTCortAIxBaseLearner.build_index_documents``.
                embedder: Sentence embedding model with an ``encode`` method.
                batch_size: Documents encoded per batch.
            """
            self.documents = documents
            self.embedder = embedder
            texts = [d["text"] for d in documents]
            self.embeddings = embedder.encode(
                texts, batch_size=batch_size, normalize_embeddings=True, show_progress_bar=False
            ).astype(np.float32)

        def query(self, text: str, k: int = 3, required_field: Optional[str] = None) -> List[Dict[str, Any]]:
            """
            Return the training documents most similar to a text.

            This method finds the training documents closest in meaning to the given text, and can keep only the
            documents that have the requested information.

            Args:
                text: Query text.
                k: Number of documents to return.
                required_field: Skip documents whose value for this field is empty.

            Returns:
                Up to ``k`` documents, most similar first.

            Example::

                >>> index.query("Title: Cheese ...", k=len(index.documents))
                >>> # [{'id': 'd3', 'text': 'Title: Cheese ...', 'terms': ['brie'], ...}, ...]
            """
            query_embedding = self.embedder.encode([text], normalize_embeddings=True, show_progress_bar=False)
            scores = self.embeddings @ query_embedding[0]
            results: List[Dict[str, Any]] = []
            for idx in np.argsort(scores)[::-1]:
                document = self.documents[int(idx)]
                if required_field is not None and not document.get(required_field):
                    continue
                results.append(document)
                if len(results) == k:
                    break
            return results

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Set the chat model and load the sentence embedding model.

        This method prepares the learner for training and prediction by loading the embedding model used to find similar
        examples. The connection to the language model is opened on the first request.

        Args:
            model_id: Optional chat model name overriding ``model_id``.
            **kwargs: Additional framework arguments accepted for compatibility.

        Example::

            >>> learner.load(model_id="Qwen/Qwen3.5-27B")
        """
        if model_id:
            self.model_id = model_id
        self._get_embedder()

    def _get_client(self) -> Any:
        """
        Return the configured client, building an OpenAI client on first use when none was given.

        Returns:
            OpenAI-compatible client without its own retries, as ``call_llm`` retries.
        """
        if self._client is None:
            from openai import OpenAI
            # Retries are handled by call_llm, as in the original HTTP client
            self._client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.request_timeout, max_retries=0)
        return self._client

    def _get_embedder(self) -> Any:
        """
        Return the sentence embedding model, loading it on first use.

        Returns:
            SentenceTransformer model named by ``embedding_model_id``.
        """
        if self._embedder is None:
            from sentence_transformers import SentenceTransformer
            self._embedder = SentenceTransformer(self.embedding_model_id)
        return self._embedder

    def build_request(self, messages: List[Dict[str, str]], enable_thinking: bool, model_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Build the chat completion arguments for one request.

        This method turns the chat messages and the learner's generation settings into one request for the language
        model, adding the options that the selected backend profile supports.

        Args:
            messages: Chat messages.
            enable_thinking: Whether the model may reason before answering (``"qwen"`` profile).
            model_id: Model to call; ``None`` uses ``model_id``.

        Returns:
            Keyword arguments for ``client.chat.completions.create``.

        Example::

            >>> request = learner.build_request([{"role": "user", "content": "Hi"}], enable_thinking=False)
            >>> request["extra_body"]
            >>> # {'top_k': 20, 'min_p': 0.0, 'repetition_penalty': 1.0,
            >>> #  'chat_template_kwargs': {'enable_thinking': False}}
        """
        capabilities = self.llm_profiles[self.llm_profile]
        request = {
            "model": model_id or self.model_id,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "top_p": self.top_p,
            "presence_penalty": self.presence_penalty,
        }
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}
        extra_body: Dict[str, Any] = {}
        # vLLM sampling extensions, only for backends that accept them
        if capabilities["vllm_sampling"]:
            extra_body.update({"top_k": self.top_k, "min_p": self.min_p, "repetition_penalty": self.repetition_penalty})
        if capabilities["reasoning"] == "qwen":
            if not enable_thinking:
                extra_body["chat_template_kwargs"] = {"enable_thinking": False}
            elif self.thinking_budget is not None:
                extra_body["thinking_token_budget"] = self.thinking_budget
        elif capabilities["reasoning"] == "effort" and self.reasoning_effort:
            extra_body["reasoning_effort"] = self.reasoning_effort
        if extra_body:
            request["extra_body"] = extra_body
        return request

    def call_llm(self,messages: List[Dict[str, str]], enable_thinking: bool = True, model_id: Optional[str] = None, client: Optional[Any] = None,) -> str:
        """
        Send one chat request and return the answer text.

        This method sends the messages to the language model and returns its reply, trying again after a short wait when
        a request fails or the reply is incomplete.

        Args:
            messages: Chat messages.
            enable_thinking: Whether the model may reason before answering.
            model_id: Model to call; ``None`` uses ``model_id``.
            client: Client to call it with; ``None`` uses the learner's client.

        Returns:
            Answer text.

        Raises:
            RuntimeError: If every attempt fails; a truncated or empty answer counts as a failed attempt.

        Example::

            >>> learner.call_llm([{"role": "user", "content": 'Answer {"ok": true}'}])
            >>> # '{"ok": true}'
        """
        request = self.build_request(messages, enable_thinking, model_id)
        client = client or self._get_client()
        attempts = max(1, self.max_request_attempts)
        for attempt in range(attempts):
            try:
                response = client.chat.completions.create(**request)
                choice = response.choices[0]
                content = choice.message.content
                if choice.finish_reason == "length" or content is None:
                    raise RuntimeError(f"LLM response truncated or empty (finish_reason={choice.finish_reason!r})")
                return content
            except Exception as exc:
                if attempt == attempts - 1:
                    raise RuntimeError(f"LLM call failed after {attempts} attempts: {exc}") from exc
                time.sleep(min(2.0 ** attempt, 30.0))
        raise RuntimeError("Unreachable")

    def call_llm_json(self, messages: List[Dict[str, str]], enable_thinking: bool = True, model_id: Optional[str] = None, client: Optional[Any] = None) -> Dict[str, Any]:
        """
        Send one chat request and parse the answer as a JSON object.

        This method sends the messages to the language model and returns its reply as a dictionary, for the steps that
        expect a structured answer.

        Args:
            messages: Chat messages.
            enable_thinking: Whether the model may reason before answering.
            model_id: Model to call; ``None`` uses ``model_id``.
            client: Client to call it with; ``None`` uses the learner's client.

        Returns:
            Parsed JSON object.

        Example::

            >>> learner.call_llm_json(messages, enable_thinking=False).get("types", [])
            >>> # ['cheese', 'food']
        """
        return self.parse_json_response(self.call_llm(messages, enable_thinking, model_id, client))

    @staticmethod
    def parse_json_response(text: str) -> Dict[str, Any]:
        """
        Extract the first JSON object from a model answer.

        This method reads the structured answer out of a model reply, ignoring any reasoning or formatting the model
        adds around it.

        Args:
            text: Model answer.

        Returns:
            Parsed JSON object.

        Raises:
            ValueError: If no JSON object can be parsed.

        Example::

            >>> LISTCortAIxBaseLearner.parse_json_response('<think>...</think>```json\\n{"terms": []}\\n```')
            {'terms': []}
        """
        text = text.strip()
        # Remove complete thinking blocks, then a thinking block cut off by the token limit
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        text = re.sub(r"<think>.*", "", text, flags=re.DOTALL).strip()
        # Remove markdown code fences
        if text.startswith("```"):
            lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
            text = "\n".join(lines).strip()
        try:
            result = json.loads(text)
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass
        # Parse the first complete JSON object and ignore trailing content
        start = text.find("{")
        if start == -1:
            raise ValueError(f"No JSON object found in response: {text[:200]!r}")
        try:
            result, _ = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON parse failed: {exc} | text: {text[start:start + 200]!r}") from exc
        if not isinstance(result, dict):
            raise ValueError(f"JSON is not an object: {type(result)}")
        return result

    def _map_parallel(self, fn: Callable[[Any], Any], items: Sequence[Any], step: str) -> Iterator[Tuple[Any, Any]]:
        """
        Run a function on every item with ``workers`` threads and yield each result as it finishes.

        Args:
            fn: Function called with one item.
            items: Items to process.
            step: Step name used in warnings and errors.

        Returns:
            Iterator of ``(item, result)`` pairs in completion order; failed items are logged and skipped.

        Raises:
            RuntimeError: If ``max_consecutive_errors`` items fail in a row.
        """
        # A failed item is logged and skipped; max_consecutive_errors failures in a row stop the step
        consecutive_errors = 0
        logger = logging.getLogger(__name__)
        with ThreadPoolExecutor(max_workers=max(1, self.workers)) as executor:
            future_to_item = {executor.submit(fn, item): item for item in items}
            for future in as_completed(future_to_item):
                item = future_to_item[future]
                try:
                    result = future.result()
                except Exception:
                    consecutive_errors += 1
                    logger.warning("%s failed for one item", step, exc_info=True)
                    if consecutive_errors >= self.max_consecutive_errors:
                        raise RuntimeError(f"{step} aborted: {consecutive_errors} consecutive LLM failures")
                    continue
                consecutive_errors = 0
                yield item, result

    @staticmethod
    def prepare_documents(records: Iterable[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Turn construction records into ``{"id", "text"}`` documents.

        This method gives every input document the same simple form, an id and its text, so that all steps can read it.

        Args:
            records: Records with ``id`` and ``context`` (or ``text``).

        Returns:
            Documents with string ids.

        Example::

            >>> LISTCortAIxBaseLearner.prepare_documents([{"id": 7, "context": "Title: A"}])
            >>> # [{'id': '7', 'text': 'Title: A'}]
        """
        return [
            {"id": str(record["id"]), "text": record.get("context", record.get("text", "")) or ""}
            for record in records
        ]

    @staticmethod
    def build_index_documents(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Turn training construction records into documents for the few-shot index.

        This method summarises each training document with its terms, types and is-a pairs, which later serve as few-shot examples.

        Args:
            records: Records with ``id``, ``context`` and ``primitive-ontology-triples``.

        Returns:
            Documents with ``id``, ``text``, sorted ``terms`` and ``types``, and ``taxonomic_pairs``.

        Example::

            >>> triples = [["brie", "instance-of", "cheese"], ["cheese", "is-a", "food"]]
            >>> records = [{"id": "d1", "context": "...", "primitive-ontology-triples": triples}]
            >>> LISTCortAIxBaseLearner.build_index_documents(records)[0]["types"]
            ['cheese', 'food']
        """
        documents = []
        for record in records:
            triples = [t for t in record.get("primitive-ontology-triples", []) if len(t) == 3]
            # Types are instance-of objects and both sides of is-a triples
            types = {t[2] for t in triples if t[1] == "instance-of"}
            types.update(label for t in triples if t[1] == "is-a" for label in (t[0], t[2]))
            documents.append({
                "id": record["id"],
                "text": record["context"],
                "terms": sorted({t[0] for t in triples if t[1] == "instance-of"}),
                "types": sorted(types),
                "taxonomic_pairs": [{"parent": t[2], "child": t[0]} for t in triples if t[1] == "is-a"],
            })
        return documents

    def build_document_index(self, documents: List[Dict[str, Any]]) -> "LISTCortAIxBaseLearner.DocumentIndex":
        """
        Encode training documents into a few-shot index and keep it on the learner.

        This method makes the training documents searchable by meaning, so that every step can find similar documents to show as examples.

        Args:
            documents: Documents from ``build_index_documents`` or ``text2onto_index_documents``.

        Returns:
            The new index.

        Example::

            >>> index = learner.build_document_index(learner.build_index_documents(train_records))
        """
        self._document_index = self.DocumentIndex(documents, self._get_embedder(), self.embedding_batch_size)
        return self._document_index

    def train_gate(self, texts: List[str], labels: List[int], threshold: Optional[float]) -> Optional[Dict[str, Any]]:
        """
        Train a TF-IDF and logistic regression gate that predicts whether a document needs the LLM.

        This method learns a lightweight classifier that tells which documents are likely to have something to extract,
        so that documents with nothing to extract can skip the language model.

        Args:
            texts: Training document texts.
            labels: 1 when the document has something to extract, else 0.
            threshold: Decision threshold; ``None`` picks, by ``gate_cv_folds``-fold cross-validation, the most
                precise threshold that keeps recall at ``gate_min_recall`` or more.

        Returns:
            ``{"pipeline", "threshold"}``, or ``None`` when the labels have a single class (gate off).

        Example::

            >>> gate = learner.train_gate(["Brie is a cheese.", "Contents."], [1, 0], threshold=0.5)
            >>> gate["threshold"]
            >>> # 0.5
        """
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import precision_recall_curve
        from sklearn.model_selection import cross_val_predict
        from sklearn.pipeline import Pipeline
        from sklearn.utils.class_weight import compute_class_weight

        # A gate cannot be learned when every document is in the same class
        if len(set(labels)) < 2:
            return None
        weights = compute_class_weight("balanced", classes=np.array([0, 1]), y=np.array(labels))
        class_weight = {0: weights[0], 1: weights[1]}

        def make_pipeline() -> Pipeline:
            return Pipeline([
                ("tfidf", TfidfVectorizer(ngram_range=(1, 2), max_features=50_000, sublinear_tf=True, min_df=2)),
                ("clf", LogisticRegression(class_weight=class_weight, max_iter=1000, C=1.0, solver="lbfgs")),
            ])

        if threshold is None:
            # Tune the threshold on out-of-fold probabilities
            proba = cross_val_predict(
                make_pipeline(), texts, labels, cv=self.gate_cv_folds, method="predict_proba", n_jobs=-1
            )[:, 1]
            precisions, recalls, thresholds = precision_recall_curve(labels, proba)
            valid = [(p, r, t) for p, r, t in zip(precisions, recalls, thresholds) if r >= self.gate_min_recall]
            threshold = max(valid, key=lambda x: x[0])[2] if valid else thresholds[np.argmax(recalls)]
        pipeline = make_pipeline()
        pipeline.fit(texts, labels)
        return {"pipeline": pipeline, "threshold": threshold}

    @staticmethod
    def apply_gate(documents: List[Dict[str, str]], gate: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Keep the documents the gate sends to the LLM.

        This method filters documents with a trained gate, keeping only those likely to have something to extract.

        Args:
            documents: ``{"id", "text"}`` documents.
            gate: Gate from ``train_gate``; ``None`` keeps every document.

        Returns:
            Documents scored at or above the gate threshold.

        Example::

            >>> kept = LISTCortAIxBaseLearner.apply_gate(documents, gate)
        """
        if gate is None or not documents:
            return documents
        proba = gate["pipeline"].predict_proba([d.get("text", "") for d in documents])[:, 1]
        return [d for d, p in zip(documents, proba) if p >= gate["threshold"]]

class LISTCortAIxText2OntoLearner(LISTCortAIxBaseLearner):
    """
    Retrieval-augmented term and type extraction from documents (``task="text2onto"``).

    Each document gets two LLM calls, both with few-shot examples retrieved from similar training documents:

    1. Term extraction: a TF-IDF gate first skips documents predicted to have no terms. The prompt shows similar
       documents with terms and similar documents without terms, so returning no terms is a valid answer.
    2. Type extraction: the prompt shows similar documents with their types and asks the model to follow a
       step-by-step extraction procedure (without thinking mode).

    ``fit`` indexes the training documents and trains the term gate.

    Example::

        >>> from openai import OpenAI
        >>> client = OpenAI(api_key="EMPTY", base_url="http://localhost:30000/v1")
        >>> learner = LISTCortAIxText2OntoLearner(model_id="Qwen/Qwen3.5-27B", client=client)
        >>> learner.load()
        >>> learner.fit(train_data, task="text2onto", ontologizer=False)
        >>> predictions = learner.predict(test_data, task="text2onto", ontologizer=False)
    """

    def __init__(
        self,
        k_term_examples: int = 10,
        k_term_free_examples: int = 10,
        term_gate_threshold: Optional[float] = 0.5,
        term_thinking: bool = True,
        term_system_prompt: Optional[str] = None,
        k_type_examples: int = 20,
        type_thinking: bool = False,
        type_system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the term and type extraction settings.

        Args:
            k_term_examples: Similar training documents with terms shown per term-extraction prompt.
            k_term_free_examples: Similar training documents without terms shown per term-extraction prompt.
            term_gate_threshold: Score a document needs from the term gate to be sent to the LLM; ``None`` tunes it by cross-validation (see ``gate_cv_folds`` and ``gate_min_recall``).
            term_thinking: Let the model reason before extracting terms.
            term_system_prompt: System prompt for term extraction; ``None`` uses the default.
            k_type_examples: Similar training documents shown per type-extraction prompt.
            type_thinking: Let the model reason before extracting types.
            type_system_prompt: System prompt for type extraction; ``None`` uses the default.
            **kwargs: Model access and shared settings for LISTCortAIxBaseLearner.
        """
        super().__init__(**kwargs)
        self.k_term_examples = k_term_examples
        self.k_term_free_examples = k_term_free_examples
        self.term_gate_threshold = term_gate_threshold
        self.term_thinking = term_thinking
        self.k_type_examples = k_type_examples
        self.type_thinking = type_thinking

        # Default term extraction prompt, with documents that have and have no terms as examples
        self.term_system_prompt = term_system_prompt or (
            "You are an expert ontology engineer performing term extraction.\n"
            "Given a single document, extract specific named individuals — entities that would "
            "appear as subjects of \"instance-of\" triples in an ontology.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\"terms\": [\"term1\", \"term2\", ...]}\n""\n"
            "Rules:\n"
            "- Terms are specific named entities, NOT abstract categories or generic nouns.\n"
            "- Always use the exact form as it appears in the document text, lowercase. "
            "The examples below are for guidance — their output format may differ from the text; "
            "always follow the text form.\n"
            "- Be selective: only entities the document specifically defines or characterises.\n"
            "- Exclude stopwords, generic verbs, overly abstract words (\"thing\", \"entity\").\n"
            "- The examples include documents WITH terms and documents WITHOUT terms (type-only "
            "ontology descriptions with no specific instances). Use them to judge which case "
            "applies to the current document.\n"
            "- If nothing qualifies, return {\"terms\": []}."
        )
        # Default type extraction prompt, with a step-by-step extraction procedure
        self.type_system_prompt = type_system_prompt or (
            "You are an expert ontology engineer performing type extraction.\n"
            "Given a single document, identify the abstract ontological types (class labels) "
            "that domain entities in the document are instances of.\n""\n"
            "Return a JSON object with this exact schema:\n"
            "{\"types\": [\"type1\", \"type2\", ...]}\n""\n"
            "Rules:\n"
            "- Types are abstract, reusable categories (e.g. \"sensor\", \"control device\"), "
            "NOT specific instances like \"temperature sensor\".\n"
            "- Canonical (singular, uninflected) form, lowercase.\n"
            "- Prefer coarser types over fine-grained ones — broader is more reusable.\n"
            "- Exclude overly generic labels (\"thing\", \"entity\", \"concept\", \"object\").\n"
            "- If nothing qualifies, return {\"types\": []}.\n""\n""\n"
            "Before producing the final answer, reason internally using the following extraction procedure:\n""\n"
            "Step 1 — Understand the domain\n"
            "Read the text and infer the general domain or situation being described. Keep this context in mind "
            "when deciding which concepts are ontology-relevant.\n""\n"
            "Step 2 — Detect candidate concepts\n"
            "Identify important nouns, noun phrases, actors, objects, events, processes, places, documents, roles, "
            "organizations, and abstract notions mentioned or strongly implied in the text.\n""\n"
            "Step 3 — Decide whether each candidate is a class\n"
            "For each candidate, ask whether it represents a general category that could have multiple instances.\n"
            "Keep it as a class if it answers the question: “What kind of thing is this?”\n"
            "Reject it if it is only a specific individual, a literal value, an attribute, or a relationship.\n""\n"
            "Step 4 — Generalize when appropriate\n"
            "If the text mentions a specific entity, infer the corresponding class only when useful.\n"
            "For example:\n"
            "- “Marie Curie” may suggest the class “Scientist”\n"
            "- “Paris” may suggest the class “City”\n"
            "- “Visa card” may suggest “CreditCard” or “PaymentCard”\n""\n"
            "Step 5 — Separate classes from properties and values\n"
            "Do not confuse entities with their attributes or relations.\n"
            "For example:\n"
            "- “Patient” is a class\n"
            "- “age” is usually an attribute\n"
            "- “treated by” is a relationship\n"
            "- “urgent” is usually a value, unless the domain requires a class such as “PriorityLevel”\n""\n"
            "Step 6 — Normalize and merge\n"
            "Normalize each class name using singular PascalCase.\n"
            "Merge synonyms or near-duplicates.\n"
            "Avoid overly generic classes unless they are important in the domain.\n"
        )
        self._term_gate: Optional[Dict[str, Any]] = None

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> Any:
        """
        Pass text2onto bundles through unchanged; other tasks use the base former.

        This method prepares task data for the learner. Text2Onto data is already in the form the learner reads, so it
        is passed on as it is.

        Args:
            data: Text2Onto bundle with ``documents`` (and ``terms2docs`` and ``terms2types`` for training).
            task: Task name.
            test: Whether the data is for prediction.

        Returns:
            The bundle for ``task="text2onto"``, otherwise the base formatting.

        Example::

            >>> bundle = learner.tasks_data_former(train_data, task="text2onto")
        """
        if task == "text2onto":
            return data
        return super().tasks_data_former(data=data, task=task, test=test)

    def _text2onto(self, data: Any, test: bool = False) -> Optional[Dict[str, List[Dict[str, str]]]]:
        """
        Fit on a text2onto training bundle, or extract terms and types for a test bundle.

        Args:
            data: Text2Onto bundle.
            test: Whether the data is for prediction.

        Returns:
            ``None`` after fitting, else ``{"terms": [{"doc_id", "term"}], "types": [{"doc_id", "type"}]}``.
        """
        if not test:
            self.fit_documents(self.text2onto_index_documents(data))
            return None
        documents = [
            {"id": str(doc["id"]), "text": self._document_text(doc)}
            for doc in data.get("documents", []) or []
        ]
        terms = self.extract_terms(documents)
        types = self.extract_types(documents)
        return {
            "terms": [{"doc_id": doc_id, "term": t["text"]} for t in terms for doc_id in t["source_doc_ids"]],
            "types": [{"doc_id": doc_id, "type": t["text"]} for t in types for doc_id in t["source_doc_ids"]],
        }

    @staticmethod
    def _document_text(document: Dict[str, Any]) -> str:
        """
        Return a text2onto document in the ``Title: ... Content: ...`` layout of construction records.

        Args:
            document: Text2Onto document with ``text`` and an optional ``title``.

        Returns:
            Document text, with its title in front when it has one.
        """
        title = (document.get("title") or "").strip()
        text = document.get("text", "") or ""
        return f"Title: {title} \n\n Content: \n{text}" if title else text

    @classmethod
    def text2onto_index_documents(cls, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Turn a text2onto training bundle into documents for the few-shot index.

        This method summarises each Text2Onto training document with its terms and their types, which later serve as few-shot examples.

        Args:
            data: Bundle with ``documents``, ``terms2docs`` and optional ``terms2types``.

        Returns:
            Documents with ``id``, ``text``, sorted ``terms`` and ``types``, and no ``taxonomic_pairs``.

        Example::

            >>> docs = [{"id": "d1", "text": "Brie is soft."}]
            >>> data = {"documents": docs, "terms2docs": {"brie": ["d1"]}, "terms2types": {"brie": ["cheese"]}}
            >>> LISTCortAIxText2OntoLearner.text2onto_index_documents(data)[0]["types"]
            >>> # ['cheese']
        """
        terms2types = data.get("terms2types", {}) or {}
        doc_terms: Dict[str, set] = {}
        for term, doc_ids in (data.get("terms2docs", {}) or {}).items():
            for doc_id in doc_ids or []:
                doc_terms.setdefault(str(doc_id), set()).add(term)
        documents = []
        for doc in data.get("documents", []) or []:
            terms = doc_terms.get(str(doc["id"]), set())
            documents.append({
                "id": str(doc["id"]),
                "text": cls._document_text(doc),
                "terms": sorted(terms),
                "types": sorted({typ for term in terms for typ in terms2types.get(term, []) or []}),
                "taxonomic_pairs": [],
            })
        return documents

    def fit_documents(self, documents: List[Dict[str, Any]], document_index: Optional["LISTCortAIxBaseLearner.DocumentIndex"] = None) -> None:
        """
        Index the training documents and train the term gate.

        This method prepares term and type extraction from the training documents: it makes them searchable as examples
        and learns which documents contain terms.

        Args:
            documents: Training documents from ``build_index_documents`` or ``text2onto_index_documents``.
            document_index: Optional prebuilt index of the same documents, shared with other learners.

        Example::

            >>> learner.fit_documents(learner.build_index_documents(train_records))
        """
        self._document_index = document_index or self.build_document_index(documents)
        # Gate labels: 1 when the document has at least one term
        labels = [1 if doc["terms"] else 0 for doc in documents]
        self._term_gate = self.train_gate([doc["text"] for doc in documents], labels, self.term_gate_threshold)

    def extract_terms(self, documents: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        """
        Extract terms from each document, one LLM call per document that passes the gate.

        This method asks the language model for the named terms in each document, showing similar training documents as
        examples, and combines the results across documents.

        Args:
            documents: ``{"id", "text"}`` documents.

        Returns:
            Terms sorted by text, each ``{"text", "source_doc_ids", "context_sentence"}``.

        Example::

            >>> learner.extract_terms([{"id": "d1", "text": "Title: Cheeses ..."}])
            >>> # [{'text': 'brie', 'source_doc_ids': ['d1'], 'context_sentence': 'Brie is a soft cheese.'}]
        """
        documents = self.apply_gate(documents, self._term_gate)
        term_map: Dict[str, Dict[str, Any]] = {}
        for _, doc_terms in self._map_parallel(self._extract_document_terms, documents, "term extraction"):
            for term, data in doc_terms.items():
                if term not in term_map:
                    term_map[term] = {"doc_ids": set(data["doc_ids"]), "context": data["context"]}
                else:
                    term_map[term]["doc_ids"].update(data["doc_ids"])
        return [
            {"text": t, "source_doc_ids": sorted(term_map[t]["doc_ids"]), "context_sentence": term_map[t]["context"]}
            for t in sorted(term_map)
        ]

    def _extract_document_terms(self, document: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
        """
        Extract the terms of one document.

        Args:
            document: ``{"id", "text"}`` document.

        Returns:
            Term -> ``{"doc_ids", "context"}``.
        """
        doc_id, text = str(document["id"]), document["text"]
        examples, term_free_examples = self.retrieve_term_examples(doc_id, text)
        response = self.call_llm_json(self.build_term_prompt(text, examples, term_free_examples), self.term_thinking)
        result: Dict[str, Dict[str, Any]] = {}
        for raw in response.get("terms", []):
            term = raw.strip().lower()
            if term and term not in result:
                result[term] = {"doc_ids": [doc_id], "context": self.find_context_sentence(term, text)}
        return result

    def retrieve_term_examples(self, doc_id: str, text: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Pick the most similar training documents with terms, and those without terms.

        This method selects the training documents most similar to the target document, both with and without terms, so
        that the model also learns when a document has none.

        Args:
            doc_id: Id of the target document, never used as its own example.
            text: Target document text; its first 500 characters are the query.

        Returns:
            ``(examples_with_terms, examples_without_terms)``.

        Example::

            >>> with_terms, without_terms = learner.retrieve_term_examples("d1", text)
        """
        if self._document_index is None or self.k_term_examples <= 0:
            return [], []
        candidates = [
            ex for ex in self._document_index.query(text[:500], k=len(self._document_index.documents))
            if str(ex.get("id", "")) != doc_id
        ]
        examples = [ex for ex in candidates if ex.get("terms")][:self.k_term_examples]
        term_free_examples = [ex for ex in candidates if not ex.get("terms")][:max(0, self.k_term_free_examples)]
        return examples, term_free_examples

    def build_term_prompt(self, text: str, examples: List[Dict[str, Any]], term_free_examples: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Build the term extraction prompt for one document.

        This method writes the instructions, examples and document that are sent to the language model for term
        extraction.

        Args:
            text: Document text.
            examples: Similar training documents with terms.
            term_free_examples: Similar training documents without terms.

        Returns:
            System and user messages.

        Example::

            >>> messages = learner.build_term_prompt(text, *learner.retrieve_term_examples("d1", text))
        """
        examples_block = ""
        if examples:
            lines = ["Examples from similar documents:\n"]
            for ex in examples:
                lines.append(ex["text"].strip())
                lines.append(json.dumps({"terms": ex.get("terms", [])}) + "\n")
            examples_block = "\n".join(lines) + "\n"
        term_free_block = ""
        if term_free_examples:
            lines = ["Examples of type-only documents (no terms):\n"]
            for ex in term_free_examples:
                lines.append(ex["text"].strip())
                lines.append(json.dumps({"terms": []}) + "\n")
            term_free_block = "\n".join(lines) + "\n"
        return [
            {"role": "system", "content": self.term_system_prompt},
            {"role": "user", "content": f"{examples_block}{term_free_block}Document:\n{text.strip()}"},
        ]

    @staticmethod
    def find_context_sentence(term: str, text: str) -> str:
        """
        Return the first sentence that mentions a term, or the start of the text.

        This method finds the sentence that shows how a term is used in a document, which later helps to type the term.

        Args:
            term: Extracted term.
            text: Document text.

        Returns:
            The sentence, or the first 200 characters of the text when no sentence mentions the term.

        Example::

            >>> LISTCortAIxText2OntoLearner.find_context_sentence("brie", "Cheese is food. Brie is soft.")
            >>> # 'Brie is soft.'
        """
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if term.lower() in sentence.lower():
                return sentence.strip()
        return text[:200].strip()

    def extract_types(self, documents: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        """
        Extract types from each document, one LLM call per document.

        This method asks the language model for the ontology types in each document, showing similar training documents
        as examples, and combines the results across documents.

        Args:
            documents: ``{"id", "text"}`` documents.

        Returns:
            Types sorted by text, each ``{"text", "source_doc_ids"}``.

        Example::

            >>> learner.extract_types([{"id": "d1", "text": "Title: Cheeses ..."}])
            >>> # [{'text': 'cheese', 'source_doc_ids': ['d1']}]
        """
        type_map: Dict[str, set] = {}
        for _, doc_types in self._map_parallel(self._extract_document_types, documents, "type extraction"):
            for typ, doc_id in doc_types:
                type_map.setdefault(typ, set()).add(doc_id)
        return [{"text": t, "source_doc_ids": sorted(type_map[t])} for t in sorted(type_map)]

    def _extract_document_types(self, document: Dict[str, str]) -> List[Tuple[str, str]]:
        """
        Extract the types of one document.

        Args:
            document: ``{"id", "text"}`` document.

        Returns:
            ``(type, doc_id)`` pairs.
        """
        doc_id, text = str(document["id"]), document["text"]
        messages = self.build_type_prompt(text, self.retrieve_type_examples(doc_id, text))
        response = self.call_llm_json(messages, self.type_thinking)
        return [(raw.strip().lower(), doc_id) for raw in response.get("types", []) if raw.strip()]

    def retrieve_type_examples(self, doc_id: str, text: str) -> List[Dict[str, Any]]:
        """
        Pick the most similar training documents that have types.

        This method selects the training documents most similar to the target document that have types, to show the
        model as examples.

        Args:
            doc_id: Id of the target document, never used as its own example.
            text: Target document text; its first 500 characters are the query.

        Returns:
            Up to ``k_type_examples`` documents.

        Example::

            >>> examples = learner.retrieve_type_examples("d1", text)
        """
        if self._document_index is None or self.k_type_examples <= 0:
            return []
        examples = []
        for ex in self._document_index.query(text[:500], k=len(self._document_index.documents)):
            if str(ex.get("id", "")) == doc_id:
                continue
            if ex.get("types"):
                examples.append(ex)
                if len(examples) == self.k_type_examples:
                    break
        return examples

    def build_type_prompt(self, text: str, examples: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Build the type extraction prompt for one document.

        This method writes the instructions, examples and document that are sent to the language model for type extraction.

        Args:
            text: Document text.
            examples: Similar training documents with types.

        Returns:
            System and user messages.

        Example::

            >>> messages = learner.build_type_prompt(text, learner.retrieve_type_examples("d1", text))
        """
        examples_block = ""
        if examples:
            lines = ["Examples from similar documents:\n"]
            for i, ex in enumerate(examples):
                lines.append(f"[Example {i}] {ex['text'].strip()}")
                lines.append(f"  → types: {', '.join(ex.get('types', [])) or '(none)'}\n")
            examples_block = "\n".join(lines) + "\n"
        return [
            {"role": "system", "content": self.type_system_prompt},
            {"role": "user", "content": f"{examples_block}Document:\n{text.strip()}"},
        ]