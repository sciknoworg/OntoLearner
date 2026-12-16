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
import re
from typing import Any, Dict, List, Optional
import numpy as np
import torch
from sentence_transformers import SentenceTransformer
from transformers import AutoModelForCausalLM, AutoTokenizer
from ...base import PrimitiveOntologyLearner

class ProTeamPrimitiveLearner(PrimitiveOntologyLearner):
    """
    Retrieval-augmented learner for primitive ontology construction and expansion.

    This learner uses semantic retrieval and few-shot prompting to extract ontology triples from textual documents.
    For ontology expansion, it combines LLM-generated triples with pattern-based term typing and vocabulary-constrained filtering.

    Example::

        >>> learner = ProTeamPrimitiveLearner()
        >>> learner.load()
        >>> learner.fit(train_data, task="ontology_construction", ontologizer=True)
        >>> predictions = learner.predict(test_data, task="ontology_construction", ontologizer=True)
    """

    def __init__(
            self,
            model_id: str = "Qwen/Qwen2.5-14B-Instruct",
            retriever_model_id: str = "sentence-transformers/all-MiniLM-L6-v2",
            device: str = "cuda",
            batch_size: int = 10,
            max_input_length: int = 3072,
            construction_top_k: int = 5,
            expansion_top_k: int = 2,
            construction_max_new_tokens: int = 900,
            expansion_max_new_tokens: int = 200,
            construction_prompt: Optional[str] = None,
            expansion_prompt: Optional[str] = None,
    ) -> None:
        """
        Initialize the learner configuration; models are loaded later by ``load()``.

        Args:
            model_id: Hugging Face model identifier or local model path.
            retriever_model_id: Sentence embedding model for example retrieval.
            device: Device for inference (``"cuda"`` or ``"cpu"``).
            batch_size: Documents processed per generation batch.
            max_input_length: Maximum input length in tokens.
            construction_top_k: Training examples shown per construction record.
            expansion_top_k: Training examples shown per expansion record.
            construction_max_new_tokens: Maximum new tokens for construction.
            expansion_max_new_tokens: Maximum new tokens for expansion.
            construction_prompt: Construction instructions; ``None`` uses the default.
            expansion_prompt: Expansion instructions; ``None`` uses the default.
        """
        super().__init__()

        # Models and device
        self.model_id = model_id
        self.retriever_model_id = retriever_model_id
        self.device = device

        # Generation
        self.batch_size = batch_size
        self.max_input_length = max_input_length

        # Retrieval of examples
        self.construction_top_k = construction_top_k
        self.expansion_top_k = expansion_top_k

        # Generation limits
        self.construction_max_new_tokens = construction_max_new_tokens
        self.expansion_max_new_tokens = expansion_max_new_tokens

        # Prompts
        if construction_prompt is None:
            construction_prompt = """You are an expert ontology engineer. Extract ALL ontology triples from the passage.

    A triple is [subject, relation, object].

    HOW TO EXTRACT:
    1. Read the passage. It explicitly states relationships between concepts.
    2. Extract EVERY relationship the text states — do not skip any, do not invent any
       that the text does not state.
    3. Copy each subject and object EXACTLY as it appears in the text: preserve spelling,
       spacing, hyphens, parentheses, numbers, and codes. Do NOT merge words, do NOT
       drop spaces, do NOT paraphrase. If the text says "provolone cheese", output
       "provolone cheese" — never "provolonecheese".

    RELATION MAPPING (map the text's wording to these exact relation strings):
      "subclass of" / "type of" / "kind of" / "category of"  -> "is-a"
      "instance of" / "example of" / "is a valid instance"    -> "instance-of"
      "disjoint" / "mutually exclusive"                        -> "disjoint with"
      "equivalent" / "same as" / "equal to"                    -> "equivalent class"
      "part of" / "component of"                               -> "part_of"
      "has part" / "contains"                                  -> "has part"
    Use "is-a" as the default for hierarchy/subtype relations (it is by far the most common).

    OUTPUT:
      Output ONLY a JSON array of [subject, relation, object]. No explanation, no markdown.
      Format: [["exact term", "is-a", "exact parent term"], ...]"""
        self.construction_prompt = construction_prompt

        if expansion_prompt is None:
            expansion_prompt = """You are an expert ontology engineer performing ONTOLOGY EXTENSION.

    You will receive:
    1. A text passage (context)
    2. An existing ontology (initial triples)
    3. New terms that need to be typed (terms) — SHORT noun phrases
    4. Available types for typing (types) — SHORT noun phrases

    Your task: Generate the EXTENDED triples that ADD new knowledge.

    CRITICAL RULES:
    1. Only use terms/types from the provided lists — do NOT invent new ones.
    2. Use "is-a" for subclass relationships (most common).
    3. Do NOT repeat triples already in the initial ontology.
    4. Output ONLY a JSON array of [subject, relation, object]. No explanation.

    Valid relations: "is-a", "instance-of", "disjoint with", "equivalent class", "has part", "part_of"

    Format: [["subj", "rel", "obj"], ...]"""
        self.expansion_prompt = expansion_prompt

        # Built by load() and fit()
        self.tokenizer = None
        self.model = None
        self.retriever = None
        self.train_data: Dict[str, List[Dict[str, Any]]] = {}
        self.train_embeddings: Dict[str, np.ndarray] = {}

    def load(self, model_id: Optional[str] = None, retriever_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Load the language model, tokenizer and retriever.

        This method prepares the learner for prediction by loading the language model that generates the triples
        and the sentence embedding model that finds similar training examples.

        Args:
            model_id: Optional language model identifier or local path; overrides ``model_id`` from the constructor.
            retriever_id: Optional embedding model identifier or local path; overrides ``retriever_model_id``.
            **kwargs: Additional framework keyword arguments accepted for compatibility.

        Raises:
            RuntimeError: If the language model cannot be loaded with any supported attention implementation.

        Example::

            >>> learner = ProTeamPrimitiveLearner(device="cpu")
            >>> learner.load(model_id="Qwen/Qwen2.5-0.5B-Instruct")
        """
        if model_id is not None:
            self.model_id = model_id
        if retriever_id is not None:
            self.retriever_model_id = retriever_id

        self.tokenizer = AutoTokenizer.from_pretrained(self.model_id, trust_remote_code=True, padding_side="left")
        self.tokenizer.truncation_side = "left"
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token

        self.model = None
        # Try optimized attention first, then fall back to supported implementations.
        for attention in ("flash_attention_2", "sdpa", "eager"):
            try:
                self.model = AutoModelForCausalLM.from_pretrained(
                    self.model_id,
                    torch_dtype=torch.float32 if self.device == "cpu" else torch.float16,
                    device_map="auto",
                    trust_remote_code=True,
                    attn_implementation=attention,
                )
                break
            except Exception:
                continue
        if self.model is None:
            raise RuntimeError("Could not load the language model.")

        self.model.eval()
        self.retriever = SentenceTransformer(self.retriever_model_id, device=self.device)

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Build the retrieval index or predict primitive ontology triples.

        Args:
            data: Ontology construction samples.
            test: If ``True`` predict triples; otherwise index the training samples.

        Returns:
            Predictions ``{"id", "primitive-ontology-triples"}`` per sample when ``test`` is ``True``, else ``None``.
        """
        if test:
            return self._predict_triples(data, task="ontology_construction")
        self._fit_retriever(data, task="ontology_construction")
        return None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Build the retrieval index or predict ontology expansion triples.

        Args:
            data: Ontology expansion samples.
            test: If ``True`` predict triples; otherwise index the training samples.

        Returns:
            Predictions ``{"id", "extended-primitive-ontology-triples"}`` per sample when ``test`` is ``True``,
            else ``None``.
        """
        if test:
            return self._predict_triples(data, task="ontology_expansion")
        self._fit_retriever(data, task="ontology_expansion")
        return None

    def _get_context(self, sample: Dict[str, Any]) -> str:
        """
        Return the textual context supplied by primitive ontology task samples.

        Args:
            sample: Task sample with a ``"context"`` field.

        Returns:
            The sample's context text.

        Raises:
            KeyError: If the sample has no ``"context"`` field.
            TypeError: If the context is not a string.
        """
        context = sample["context"]
        if not isinstance(context, str):
            raise TypeError("Expected 'context' to be a string.")
        return context

    def _fit_retriever(self, data: List[Dict[str, Any]], task: str) -> None:
        """
        Encode the labeled training documents for few-shot retrieval.

        Args:
            data: Labeled training samples for the task.
            task: Either ``"ontology_construction"`` or ``"ontology_expansion"``.

        Raises:
            RuntimeError: If ``load()`` has not been called.
            KeyError: If a sample lacks the task's gold triples.
            ValueError: If ``data`` is empty.
        """
        if self.retriever is None:
            raise RuntimeError("Call load() before fit().")

        target = "primitive-ontology-triples" if task == "ontology_construction" else "extended-primitive-ontology-triples"
        for sample in data:
            if target not in sample:
                raise KeyError(f"Missing '{target}' in {task} training sample.")
        if not data:
            raise ValueError("Training data must contain at least one labeled sample.")

        self.train_data[task] = data
        self.train_embeddings[task] = self.retriever.encode(
            [self._get_context(sample) for sample in data],
            batch_size=512,
            show_progress_bar=True,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )

    def retrieve_examples(self, data: List[Dict[str, Any]], task: str) -> List[List[Dict[str, Any]]]:
        """
        Retrieve the most similar labeled examples for each input sample.

        This method compares each input document with the stored training documents and returns the closest
        ones, which serve as few-shot demonstrations for the language model.

        Args:
            data: Input samples containing textual contexts.
            task: Either ``"ontology_construction"`` or ``"ontology_expansion"``.

        Returns:
            One list of training samples per input sample, ordered by decreasing similarity.

        Raises:
            RuntimeError: If ``load()`` and ``fit()`` have not been called for ``task``.

        Example::

            >>> data = [{"context": "A dog is a type of animal."}]
            >>> examples = learner.retrieve_examples(data, task="ontology_construction")
            >>> # [[{'id': ..., 'context': 'A cat is an animal.', 'primitive-ontology-triples': [...]}, ...]]
        """
        if self.retriever is None or task not in self.train_embeddings:
            raise RuntimeError("Call load() and fit() for this task before retrieving examples.")
        if not data:
            return []

        query_embeddings = self.retriever.encode(
            [self._get_context(sample) for sample in data],
            batch_size=256,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        scores = query_embeddings @ self.train_embeddings[task].T
        top_k = self.construction_top_k if task == "ontology_construction" else self.expansion_top_k
        top_k = min(top_k, len(self.train_data[task]))

        examples = []
        for row in scores:
            indices = np.argpartition(row, -top_k)[-top_k:]
            indices = indices[np.argsort(row[indices])[::-1]]
            examples.append([self.train_data[task][index] for index in indices])
        return examples

    def build_construction_prompt(self, sample: Dict[str, Any], examples: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Build a few-shot chat prompt for ontology construction.

        This method turns a document and its retrieved examples into a chat conversation that first shows the model
        how triples were extracted from similar texts and then asks it to extract the triples of the new document.

        Args:
            sample: Target sample with a ``"context"`` field.
            examples: Retrieved training samples with ``"primitive-ontology-triples"``.

        Returns:
            Chat messages ``{"role", "content"}``.

        Raises:
            KeyError: If an example has no ``"primitive-ontology-triples"`` field.
            TypeError: If a context is not a string.

        Example::

            >>> learner = ProTeamPrimitiveLearner()
            >>> sample = {"context": "A dog is a type of animal."}
            >>> examples = [{"context": "A cat is an animal.", "primitive-ontology-triples": [["cat", "is-a", "animal"]]}]
            >>> messages = learner.build_construction_prompt(sample, examples)
            >>> messages[-1]["content"]
            >>> # 'TEXT:\\nA dog is a type of animal.'
        """
        messages = [{"role": "system", "content": self.construction_prompt}]
        for example in examples:
            # Limit each example to 900 characters and 16 triples.
            context = self._get_context(example)[:900]
            triples = example["primitive-ontology-triples"][:16]
            messages.append({"role": "user", "content": f"TEXT:\n{context}"})
            messages.append({"role": "assistant", "content": json.dumps(triples)})
        messages.append({"role": "user", "content": f"TEXT:\n{self._get_context(sample)}"})
        return messages

    def _format_expansion_input(self, sample: Dict[str, Any]) -> str:
        """
        Format the context, initial triples, terms, and types for expansion.

        Args:
            sample: Expansion sample with ``"context"`` and optional initial triples, terms and types.

        Returns:
            The user message text for the sample.

        Raises:
            TypeError: If the context is not a string.
        """
        initial = json.dumps(sample.get("initial-primitive-ontology-triples", []))
        terms = json.dumps(sample.get("terms", []))
        types = json.dumps(sample.get("types", []))
        return (
            f"CONTEXT:\n{self._get_context(sample)}\n\n"
            f"EXISTING ONTOLOGY TRIPLES:\n{initial}\n\n"
            f"NEW TERMS TO TYPE: {terms}\n"
            f"AVAILABLE TYPES: {types}"
        )

    def build_expansion_prompt(self, sample: Dict[str, Any], examples: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """
        Build a few-shot chat prompt for ontology expansion.

        This method turns a document, its existing ontology, and its new terms and types into a chat
        conversation that first shows the model similar solved examples and then asks it for the triples that
        extend the ontology.

        Args:
            sample: Target sample with ``"context"`` and optional initial triples, terms and types.
            examples: Retrieved training samples with ``"extended-primitive-ontology-triples"``.

        Returns:
            Chat messages ``{"role", "content"}``.

        Raises:
            KeyError: If an example has no ``"extended-primitive-ontology-triples"`` field.
            TypeError: If a context is not a string.

        Example::

            >>> learner = ProTeamPrimitiveLearner()
            >>> sample = {"context": "Paris is a city.", "terms": ["Paris"], "types": ["city"]}
            >>> examples = [{"context": "Rome is a city.", "terms": ["Rome"], "types": ["city"], "extended-primitive-ontology-triples": [["rome", "instance-of", "city"]]}]
            >>> messages = learner.build_expansion_prompt(sample, examples)
            >>> 'NEW TERMS TO TYPE: ["Paris"]' in messages[-1]["content"]
            >>> # True
        """
        messages = [{"role": "system", "content": self.expansion_prompt}]
        for example in examples:
            messages.append({"role": "user", "content": self._format_expansion_input(example)})
            messages.append({"role": "assistant", "content": json.dumps(example["extended-primitive-ontology-triples"])})
        messages.append({"role": "user", "content": self._format_expansion_input(sample)})
        return messages

    def generate_batch(self, messages_list: List[List[Dict[str, str]]], max_new_tokens: int) -> List[str]:
        """
        Generate text responses from chat messages using batched inference.

        This method sends the prepared conversations to the language model in batches and collects the model's
        answers in the same order.

        Args:
            messages_list: Conversations, each a list of messages with ``"role"`` and ``"content"``.
            max_new_tokens: Maximum number of new tokens to generate per conversation.

        Returns:
            Decoded model responses in the same order as the input conversations, without the prompts.

        Raises:
            RuntimeError: If the model or tokenizer is not loaded.

        Example::

            >>> messages = learner.build_construction_prompt({"context": "A cat is an animal."}, [])
            >>> responses = learner.generate_batch([messages], max_new_tokens=100)
            >>> # ['[["cat", "is-a", "animal"]]']
        """
        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() before generating responses.")

        results = []
        for start in range(0, len(messages_list), self.batch_size):
            messages = messages_list[start:start + self.batch_size]
            texts = [self.tokenizer.apply_chat_template(message, tokenize=False, add_generation_prompt=True) for message in messages]
            inputs = self.tokenizer(
                texts,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=self.max_input_length,
            ).to(self.device)
            with torch.no_grad():
                outputs = self.model.generate(
                    **inputs,
                    max_new_tokens=max_new_tokens,
                    do_sample=False,
                    temperature=None,
                    top_p=None,
                    pad_token_id=self.tokenizer.eos_token_id,
                )
            # Decode only tokens generated after the padded input.
            prompt_length = inputs["input_ids"].shape[1]
            for output in outputs:
                results.append(self.tokenizer.decode(output[prompt_length:], skip_special_tokens=True).strip())
        return results

    def parse_triples(self, raw: str) -> List[List[str]]:
        """
        Extract ontology triples from a generated text response.

        This method reads the model's answer and recovers the triples it contains, even when the answer is not
        clean JSON, and returns them in a normalized form.

        Args:
            raw: Raw model response.

        Returns:
            Cleaned triples ``[subject, relation, object]``.

        Example::

            >>> learner = ProTeamPrimitiveLearner()
            >>> learner.parse_triples('[["Dog", "is-a", "Animal"]]')
            >>> # [['dog', 'is-a', 'animal']]
        """
        raw = raw.strip()
        try:
            result = json.loads(raw)
            if isinstance(result, list):
                return self._clean_triples(result)
        except Exception:
            pass

        # Try a JSON array embedded in surrounding text.
        match = re.search(r'\[[\s\S]*\]', raw)
        if match:
            try:
                result = json.loads(match.group())
                if isinstance(result, list):
                    return self._clean_triples(result)
            except Exception:
                pass

        triples = []
        # Recover quoted triples if JSON parsing fails.
        patterns = [r'"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"', r"'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'"]
        for pattern in patterns:
            for line in raw.split('\n'):
                for subject, relation, obj in re.findall(pattern, line):
                    triples.append([subject.strip(), relation.strip(), obj.strip()])
        return self._clean_triples(triples)

    def _clean_triples(self, triples: List[Any]) -> List[List[str]]:
        """
        Normalize triples and discard malformed, empty, or hierarchical self-references.

        Args:
            triples: Candidate triples of any shape.

        Returns:
            Lowercased, stripped triples ``[subject, relation, object]``.
        """
        cleaned = []
        for triple in triples:
            if not isinstance(triple, (list, tuple)) or len(triple) != 3:
                continue
            subject, relation, obj = [str(value).strip().lower() for value in triple]
            if not subject or not relation or not obj:
                continue
            if subject == obj and relation in {"is-a", "instance-of"}:
                continue
            cleaned.append([subject, relation, obj])
        return cleaned

    def predict_term_typings(self, sample: Dict[str, Any]) -> List[List[str]]:
        """
        Predict term-typing triples using contextual co-occurrence and proximity.

        This method assigns each new term to the type mentioned closest to it in the document, producing typing
        triples that complement the model's predictions.

        Args:
            sample: Expansion sample with ``"context"``, ``"terms"`` and ``"types"``.

        Returns:
            Lowercased triples ``[term, "instance-of", type]``.

        Raises:
            KeyError: If the sample has no ``"context"`` field.
            TypeError: If the context is not a string.

        Example::

            >>> learner = ProTeamPrimitiveLearner()
            >>> sample = {"context": "Paris is a city.", "terms": ["Paris"], "types": ["city"]}
            >>> learner.predict_term_typings(sample)
            >>> # [['paris', 'instance-of', 'city']]
        """
        triples = []
        context = self._get_context(sample).lower()
        terms = [term.lower() for term in sample.get("terms", [])]
        types = [typ.lower() for typ in sample.get("types", [])]

        for term in terms:
            best_type, best_score = None, 0
            for typ in types:
                for sentence in re.split(r'[.;]\s*', context):
                    if term in sentence and typ in sentence:
                        # Prefer the type appearing closest to the term in the same segment.
                        distance = abs(sentence.find(term) - sentence.find(typ))
                        score = 1 + max(0, 50 - distance) / 50
                        if score > best_score:
                            best_score, best_type = score, typ
            if best_type:
                triples.append([term, "instance-of", best_type])
        return triples

    def filter_expansion_triples(self, triples: List[List[str]], sample: Dict[str, Any]) -> List[List[str]]:
        """
        Filter expansion triples against the vocabulary of the supplied sample.

        This method keeps only the new triples that relate to the document's vocabulary, dropping those already
        present in the existing ontology and any duplicates.

        Args:
            triples: Candidate triples ``[subject, relation, object]``, already lowercased.
            sample: Expansion sample with optional ``"terms"``, ``"types"`` and initial triples.

        Returns:
            The kept triples, in input order.

        Example::

            >>> learner = ProTeamPrimitiveLearner()
            >>> sample = {"terms": ["paris"], "types": ["city"], "initial-primitive-ontology-triples": [["city", "is-a", "place"]]}
            >>> triples = [["city", "is-a", "place"], ["paris", "instance-of", "city"], ["dog", "is-a", "animal"]]
            >>> learner.filter_expansion_triples(triples, sample)
            >>> # [['paris', 'instance-of', 'city']]
        """
        terms = {term.lower().strip() for term in sample.get("terms", [])}
        types = {typ.lower().strip() for typ in sample.get("types", [])}
        for triple in sample.get("initial-primitive-ontology-triples", []):
            if len(triple) == 3:
                terms.add(str(triple[0]).lower().strip())
                types.add(str(triple[2]).lower().strip())
        known = terms | types

        initial = {
            tuple(str(value).lower().strip() for value in triple)
            for triple in sample.get("initial-primitive-ontology-triples", [])
            if len(triple) == 3
        }
        # Exclude seed triples and repeated candidates in one pass.
        seen = set(initial)
        filtered = []
        for triple in triples:
            current = tuple(triple)
            if current in seen:
                continue
            subject, relation, obj = triple
            if not known or subject in known or obj in known:
                filtered.append(triple)
                seen.add(current)
        return filtered

    def _predict_triples(self, data: List[Dict[str, Any]], task: str) -> List[Dict[str, Any]]:
        """
        Generate triples and return the task-specific ontology predictions.

        Args:
            data: Test samples with ``"id"`` and ``"context"``.
            task: Either ``"ontology_construction"`` or ``"ontology_expansion"``.

        Returns:
            Predictions ``{"id", "primitive-ontology-triples"}`` or ``{"id", "extended-primitive-ontology-triples"}``.

        Raises:
            RuntimeError: If the model or retrieval index is not ready for ``task``.
        """
        examples = self.retrieve_examples(data, task)
        if task == "ontology_construction":
            messages = [self.build_construction_prompt(sample, retrieved) for sample, retrieved in zip(data, examples)]
            target = "primitive-ontology-triples"
            max_new_tokens = self.construction_max_new_tokens
        else:
            messages = [self.build_expansion_prompt(sample, retrieved) for sample, retrieved in zip(data, examples)]
            target = "extended-primitive-ontology-triples"
            max_new_tokens = self.expansion_max_new_tokens

        results = []
        for start in range(0, len(messages), self.batch_size):
            batch_messages = messages[start:start + self.batch_size]
            batch_samples = data[start:start + self.batch_size]
            responses = self.generate_batch(batch_messages, max_new_tokens)
            for sample, response in zip(batch_samples, responses):
                triples = self.parse_triples(response)
                if task == "ontology_construction":
                    seen = set()
                    unique = []
                    for triple in triples:
                        current = tuple(triple)
                        if current not in seen:
                            seen.add(current)
                            unique.append(triple)
                    triples = unique
                else:
                    # Combine model predictions with contextual term typing before filtering.
                    patterns = self.predict_term_typings(sample)
                    merged = {tuple(triple) for triple in triples} | {tuple(triple) for triple in patterns}
                    triples = self.filter_expansion_triples([list(triple) for triple in merged], sample)
                results.append({"id": sample["id"], target: triples})
        return results
