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


import ast
import copy
import gc
import inspect
import json
import re
import string
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from tqdm import tqdm

from ...base import PrimitiveOntologyLearner

Triple = List[str]


class HybridAISquaredZSLearner(PrimitiveOntologyLearner):
    """
    Zero-shot learner: one prompt per record predicts all new triples (0.7357 in the submission).

    The model sees the record's terms, types, title and text and the allowed relations; the answer is then
    cleaned with the ``remove_*`` steps. ``get_config()`` returns the current settings.
    """

    def __init__(
        self,
        model_id: str,
        device: str = "cuda",
        max_new_tokens: int = 20000,
        temperature: float = 0.1,
        enable_thinking: bool = True,
        load_in_4bit: bool = False,
        *,
        # Sampling
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        # Cleaning of the predicted triples
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        # Prompt
        prompt_templates: Optional[Dict[str, str]] = None,
        # Record fields
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Hugging Face model or local path, e.g. ``Qwen/Qwen3-0.6B`` on CPU (submission:
                ``Qwen/Qwen3-30B-A3B``).
            device: Device for inference (``"cuda"`` or ``"cpu"``).
            max_new_tokens: Maximum number of generated tokens, reasoning included.
            temperature: Sampling temperature; 0 decodes greedily.
            enable_thinking: Let Qwen3 reason before answering.
            load_in_4bit: Load the model in 4-bit (CUDA only).
            top_p: Optional nucleus sampling threshold.
            top_k: Optional top-k sampling threshold.
            remove_duplicate_triples: Remove repeated triples.
            remove_seed_triples: Remove triples that the seed ontology already has.
            remove_self_relations: Remove triples from an entity to itself, and triples with a relation in
                ``removed_relations``.
            remove_redundant_relations: Remove relations made redundant by a stronger one on the same pair.
            redundant_relations: Relation -> relations it makes redundant on the same pair; ``None`` uses the
                submission's (``is-a`` over ``type``, ``broader`` and others; ``instance-of`` over ``broader``).
            removed_relations: Relations that ``remove_self_relations`` always removes.
            prompt_templates: Prompt to replace, by name: ``{"direct_predict": text}``; see
                ``learner.prompt_templates``.
            expansion_target: Record field holding the triples to add.
            initial_key: Record field holding the seed triples.
        """
        super().__init__()
        self.model_id = model_id
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.enable_thinking = enable_thinking
        self.load_in_4bit = load_in_4bit

        self.remove_duplicate_triples = remove_duplicate_triples
        self.remove_seed_triples = remove_seed_triples
        self.remove_self_relations = remove_self_relations
        self.remove_redundant_relations = remove_redundant_relations
        if redundant_relations is None:
            # A relation (key) makes the listed relations redundant for the same subject and object.
            redundant_relations = {
                "is-a": ["is defined by", "is-defined-by", "type", "equivalent class", "equivalent-class", "broader"],
                "instance-of": ["broader"],
            }
        self.redundant_relations = {relation: list(dropped) for relation, dropped in redundant_relations.items()}
        self.removed_relations = list(removed_relations)

        self.expansion_target = expansion_target
        self.initial_key = initial_key

        self.tokenizer = None
        self.model = None
        self._loaded_model_id: Optional[str] = None

        # ---- Prompts: the submission's; prompt_templates={name: text} replaces one ----
        self._set_prompt_templates(prompt_templates, defaults={
            "direct_predict": """Analyze the provided **TITLE** and **CONTENT** to identify relations from **RELATIONS** among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify Relations**
   - Review the list of provided **RELATIONS**. For each relation:
     - Write a brief, one-line description.
     - Specify its domain and range (e.g., TERM–TERM, TERM–TYPE, TYPE–TYPE, etc.).
   - For each **TERM** and **TYPE**:
     - Identify possible new relations using only the provided **RELATIONS**.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable relations, or none, for each item.
     - Not all relation types may be relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**RELATIONS**
["is-a", "instance-of", "is defined by", "equivalent class", "disjoint with",, "type", "tree view", "exact match", "part_of", "database_cross_reference",, "has part", "same as", "develops_from", "see also", "is_conjugate_acid_of",, "is_conjugate_base_of", "disjoint-with", "is-defined-by", "regulates",, "range", "broader", "is tautomer of", "overlaps", "equivalent-class",, "ro_0002229", "has quality", "holds", "has name", "has prepared surface",, "close match", "is about", "derives from", "term replaced by", "domain",, "ro_0002220"]

**OUTPUT STRUCTURE**
[
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
        })

    def _check_template(self, name: str, template: str) -> str:
        """Return the template if it uses only the placeholders that ``build_prompt`` fills."""
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(
                f"Prompt template '{name}' is not a valid template ({exc}). Write literal braces as {{{{ and }}}}."
            ) from None
        allowed = list(self._prompt_values({"context": ""}))
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"Prompt template '{name}' has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + "."
            )
        return template

    def _set_prompt_templates(self, prompt_templates: Optional[Dict[str, str]], defaults: Dict[str, str],
                              allow_new: bool = False) -> None:
        """Use the default prompts, each replaced by the prompt of the same name in ``prompt_templates``."""
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """Return the current settings as a dict of ``__init__`` arguments."""
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """Load the language model and tokenizer: ``model_id``, or the model given here."""
        if model_id is not None:
            self.model_id = model_id
        if self.model is not None and self._loaded_model_id == self.model_id:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str) -> Tuple[Any, Any]:
        """Load a tokenizer and causal language model, optionally in 4-bit."""
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True, padding_side="left")
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token

        kwargs: Dict[str, Any] = {"trust_remote_code": True}
        if self.device == "cpu":
            if self.load_in_4bit:
                raise ValueError("4-bit loading requires a CUDA device.")
            kwargs["dtype"] = torch.float32
        else:
            dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float16
            kwargs.update(dtype=dtype, device_map="auto")
            if self.load_in_4bit:
                kwargs["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=dtype,
                    bnb_4bit_use_double_quant=True,
                )
        model = AutoModelForCausalLM.from_pretrained(model_id, **kwargs)
        if self.device == "cpu":
            model = model.to("cpu")
        model.eval()
        return tokenizer, model

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """Not supported: the submission addresses ontology expansion only."""
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only (LLMs4OL 2026 Task B, Reuse)."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """Predict the new triples of each test record; there is nothing to train."""
        samples = data if isinstance(data, list) else [data]
        return self._predict(samples) if test else None

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Predict all new triples of each record with one prompt."""
        conversations = [[{"role": "user", "content": self.build_prompt(sample, "direct_predict")}] for sample in data]
        responses = self.generate(conversations)
        return [
            self._finalise(sample, self.clean_triples(self.parse_response(response), sample.get(self.initial_key, [])))
            for sample, response in zip(data, responses)
        ]

    def _title_and_content(self, context: str) -> Tuple[str, str]:
        """Split a context into its title and content."""
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """Return the value of each placeholder for a record; these are the placeholders a template may use."""
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """Fill a template with a record's terms, types, seed triples (or ``existing_triples``), title and content."""
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """Format messages with the chat template, with Qwen3 reasoning if enabled."""
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """Generate one answer per conversation (a list of chat messages). Needs ``load``."""
        import torch

        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() before predict().")
        generate_kwargs: Dict[str, Any] = {
            "max_new_tokens": self.max_new_tokens,
            "pad_token_id": self.tokenizer.pad_token_id,
        }
        if self.temperature and self.temperature > 0:
            generate_kwargs.update(do_sample=True, temperature=self.temperature)
            if self.top_p is not None:
                generate_kwargs["top_p"] = self.top_p
            if self.top_k is not None:
                generate_kwargs["top_k"] = self.top_k
        else:
            generate_kwargs.update(do_sample=False, temperature=None, top_p=None, top_k=None)

        responses: List[str] = []
        for messages in tqdm(conversations, desc=type(self).__name__):
            inputs = self.tokenizer([self._chat_prompt(messages)], return_tensors="pt").to(self.model.device)
            with torch.inference_mode():
                output = self.model.generate(**inputs, **generate_kwargs)[0]
            prompt_length = 0 if include_prompt else inputs["input_ids"].shape[1]
            responses.append(self.tokenizer.decode(output[prompt_length:], skip_special_tokens=True))
        return responses

    def _split_zero_shot_answer(self, response: str) -> Tuple[str, Any]:
        """Split a zero-shot answer into its reasoning and its list of triples."""
        response = response.replace("```", "")
        parts = response.rsplit("</think>", 1)
        reasoning = parts[0].replace("<think>", "").strip()
        if len(parts) == 1:
            prediction = []
        else:
            prediction = parts[1].strip()
            try:
                prediction = json.loads(prediction)
            except Exception:
                try:
                    check = ast.literal_eval(prediction)
                    if type(check) is list and check and type(check[0]) is list:
                        prediction = check
                    else:
                        prediction = prediction.split("],")
                        prediction = "[" + "],".join(prediction) + "]"
                        prediction = json.loads(prediction)
                except Exception:
                    check = re.split(
                        r"\*\*(Final )?(Correct |Corrected )?(Answer|Output):?\*\*",
                        prediction,
                    )
                    check = check[-1].split("[")[-1]
                    if (
                        "empty" in check
                        or "above" in check
                        or check.strip() == "]"
                        or check.replace(" ", "") == "[[]"
                    ):
                        prediction = "[]"
                    else:
                        prediction = "[[" + check
                    try:
                        prediction = json.loads(prediction)
                    except Exception:
                        prediction = []
            try:
                if prediction and type(prediction[0]) is not list:
                    prediction = [prediction]
            except (KeyError, TypeError):
                # A JSON object or number as the answer; the original script raises here.
                prediction = []
        return reasoning, prediction

    def _as_triples(self, prediction: Any) -> List[Triple]:
        """Keep the three-item rows of a parsed answer, as strings."""
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the predicted triples from a model answer, before cleaning.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('<think>Agents.</think>[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        if not self.enable_thinking and "</think>" not in response:
            # Without reasoning the answer has no </think>; add it so the answer is not discarded.
            response = "</think>" + response
        return self._split_zero_shot_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[Triple]) -> List[Triple]:
        """Remove duplicate triples, keeping the order."""
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[Triple], existing: List[Any]) -> List[Triple]:
        """Drop triples that are already in the seed ontology."""
        # Compare as lists, as the submission did with triples loaded from JSON.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples from an entity to itself, and triples with a relation in ``removed_relations``."""
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples made redundant by a stronger relation on the same pair (see ``redundant_relations``)."""
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[Triple]:
        """
        Apply the cleaning steps that are switched on (``remove_*``); ``existing`` holds the record's seed triples.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.clean_triples([["person", "is-a", "agent"], ["person", "type", "agent"], ["car", "is-a", "vehicle"]],
            ...               existing=[["car", "is-a", "vehicle"]])
            [['person', 'is-a', 'agent']]
        """
        triples = self._as_triples(prediction)
        if self.remove_duplicate_triples:
            triples = self.drop_duplicate_triples(triples)
        if self.remove_seed_triples:
            triples = self.drop_seed_triples(triples, existing)
        if self.remove_self_relations:
            triples = self.drop_self_relations(triples)
        if self.remove_redundant_relations:
            triples = self.drop_redundant_relations(triples)
        return triples

    def _finalise(self, sample: Dict[str, Any], cleaned: List[Triple]) -> Dict[str, Any]:
        """Return a record's prediction in the OntoLearner format."""
        return {"id": sample["id"], self.expansion_target: cleaned}


class HybridAISquaredPerRelationLearner(PrimitiveOntologyLearner):
    """
    Zero-shot learner with one prompt per relation category (0.7113 in the submission, 3 categories).

    The predictions of all prompts are combined, then cleaned. With ``chain_prompts=True``, each prompt also sees the
    earlier prompts' predictions. ``get_config()`` returns the current settings.
    """

    def __init__(
        self,
        model_id: str,
        relation_categories: Union[int, Sequence[str]] = 3,
        chain_prompts: bool = False,
        device: str = "cuda",
        max_new_tokens: Optional[int] = None,
        temperature: float = 0.1,
        enable_thinking: bool = True,
        load_in_4bit: bool = False,
        clean_after_combining: bool = True,
        *,
        # Sampling
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        # Cleaning of the predicted triples
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        # Prompts
        prompt_templates: Optional[Dict[str, str]] = None,
        # Record fields
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Hugging Face model or local path, e.g. ``Qwen/Qwen3-0.6B`` on CPU (submission:
                ``Qwen/Qwen3-30B-A3B``).
            relation_categories: 3 (``is-a``, ``instance-of``, the rest), 7 (five relations on their own, then the rest), or
                a list of category names, each with a ``per_relation_<name>`` prompt.
            chain_prompts: Chain the prompts; each then uses its ``per_relation_chain_<name>`` prompt.
            device: Device for inference (``"cuda"`` or ``"cpu"``).
            max_new_tokens: Maximum number of generated tokens per prompt; ``None``: 20000, or 25000 when chained.
            temperature: Sampling temperature; 0 decodes greedily.
            enable_thinking: Let Qwen3 reason before answering.
            load_in_4bit: Load the model in 4-bit (CUDA only).
            clean_after_combining: Clean the combined predictions; ``False`` cleans each category's predictions.
            top_p: Optional nucleus sampling threshold.
            top_k: Optional top-k sampling threshold.
            remove_duplicate_triples: Remove repeated triples.
            remove_seed_triples: Remove triples that the seed ontology already has.
            remove_self_relations: Remove triples from an entity to itself, and triples with a relation in
                ``removed_relations``.
            remove_redundant_relations: Remove relations made redundant by a stronger one on the same pair.
            redundant_relations: Relation -> relations it makes redundant on the same pair; ``None`` uses the
                submission's (``is-a`` over ``type``, ``broader`` and others; ``instance-of`` over ``broader``).
            removed_relations: Relations that ``remove_self_relations`` always removes.
            prompt_templates: Prompts to replace or add, by name (``per_relation_<category>``); see
                ``learner.prompt_templates``.
            expansion_target: Record field holding the triples to add.
            initial_key: Record field holding the seed triples.
        """
        if isinstance(relation_categories, int):
            if relation_categories not in (3, 7):
                raise ValueError("relation_categories must be 3, 7 or a list of category names.")
            if chain_prompts and relation_categories != 3:
                raise ValueError("Chained prompting is defined for the three-category setup only.")
            # The submission's categories: 3 prompts, or 7 with five relations on their own.
            category_names = {
                3: ["is-a", "instance-of", "rest_all"],
                7: ["is-a", "instance-of", "is_defined_by", "equivalent_class", "disjoint_with", "type", "rest"],
            }[relation_categories]
        else:
            category_names = list(relation_categories)
        if max_new_tokens is None:
            max_new_tokens = 25000 if chain_prompts else 20000
        super().__init__()
        self.model_id = model_id
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.enable_thinking = enable_thinking
        self.load_in_4bit = load_in_4bit

        self.remove_duplicate_triples = remove_duplicate_triples
        self.remove_seed_triples = remove_seed_triples
        self.remove_self_relations = remove_self_relations
        self.remove_redundant_relations = remove_redundant_relations
        if redundant_relations is None:
            # A relation (key) makes the listed relations redundant for the same subject and object.
            redundant_relations = {
                "is-a": ["is defined by", "is-defined-by", "type", "equivalent class", "equivalent-class", "broader"],
                "instance-of": ["broader"],
            }
        self.redundant_relations = {relation: list(dropped) for relation, dropped in redundant_relations.items()}
        self.removed_relations = list(removed_relations)

        self.expansion_target = expansion_target
        self.initial_key = initial_key

        self.tokenizer = None
        self.model = None
        self._loaded_model_id: Optional[str] = None
        self.relation_categories = (relation_categories if isinstance(relation_categories, int)
                                    else list(relation_categories))
        self.chain_prompts = chain_prompts
        self.clean_after_combining = clean_after_combining
        self.category_names = category_names

        # ---- Prompts: the submission's, one per category; prompt_templates={name: text} replaces or adds one ----
        self._set_prompt_templates(prompt_templates, allow_new=True, defaults={
            "per_relation_is-a": """Analyze the provided **TITLE** and **CONTENT** to identify 'is-a' relations among the given **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Types**
   - Enumerate all provided **TYPES**. The list may be empty.

2. **Identify 'is-a' Relations**
   - Identify 'is-a' relations only between different **TYPES** from the provided list. An 'is-a' relation designates one **TYPE** as a subclass of another **TYPE**. Do not identify any 'is-a' relations if the list contains zero or one **TYPE**.
   - Do not create new **TYPES**.
   - There may be multiple applicable 'is-a' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified 'is-a' relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "is-a", "object"],
    ["subject", "is-a", "object"],
    ["subject", "is-a", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_instance-of": """Analyze the provided **TITLE** and **CONTENT** to identify 'instance-of' relations among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify 'instance-of' Relations**
   - An 'instance-of' relation may only be established if the subject is a **TERM** from the provided **TERMS** list and the object is a **TYPE** from the provided **TYPES** list. The 'instance-of' relation designates a **TERM** as an instance of the specified **TYPE**. If the **TERMS** list is empty, do not create any new 'instance-of' relations.
   - For each **TERM** and **TYPE**:
     - Identify possible new 'instance-of' relations.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable 'instance-of' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "instance-of", "object"],
    ["subject", "instance-of", "object"],
    ["subject", "instance-of", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_is_defined_by": """Analyze the provided **TITLE** and **CONTENT** to identify 'is defined by' relations among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify 'is defined by' Relations**S
   - An 'is defined by' relation links a **TERM** or a **TYPE** from the provided list of **TERMS** and **TYPES** to another **TERM** or **TYPE** that provides its definition.
   - For each **TERM** and **TYPE**:
     - Identify possible new 'is defined by' relations.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable 'is defined by' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "is defined by", "object"],
    ["subject", "is defined by", "object"],
    ["subject", "is defined by", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_equivalent_class": """Annalyze the provided **TITLE** and **CONTENT** to identify 'equivalent class' relations among the given **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Types**
   - Enumerate all provided **TYPES**. The list may be empty.

2. **Identify 'equivalent class' Relations**
   - Identify 'equivalent class' relations only between different **TYPES** from the provided list. An 'equivalent class' relation designates two **TYPES** to have the same class extension i.e the same set of individuals. Do not identify any 'equivalent class' relations if the list contains zero or one **TYPE**.
   - Do not create new **TYPES**.
   - There may be multiple applicable 'equivalent class' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified 'equivalent class' relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "equivalent class", "object"],
    ["subject", "equivalent class", "object"],
    ["subject", "equivalent class", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_disjoint_with": """Analyze the provided **TITLE** and **CONTENT** to identify 'disjoint with' relations among the given **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Types**
   - Enumerate all provided **TYPES**. The list may be empty.

2. **Identify 'disjoint with' Relations**
   - Identify 'disjoint with' relations only between different **TYPES** from the provided list. A 'disjoint with' relation asserts that two **TYPES** have no individuals in common. Do not identify any 'disjoint with' relations if the list contains zero or one **TYPE**.
   - Do not create new **TYPES**.
   - There may be multiple applicable 'disjoint with' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified 'disjoint with' relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "disjoint with", "object"],
    ["subject", "disjoint with", "object"],
    ["subject", "disjoint with", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_type": """Analyze the provided **TITLE** and **CONTENT** to identify 'type' relations among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify 'type' Relations**
   - A 'type' relation may only be established between a **TERM** or a **TYPE** from the provided **TERMS** and **TYPES** lists and, a **TYPE** from the provided **TYPES** list. The 'type' relation designates a **TERM** or a **TYPE** as an instance of the specified **TYPE**. Do not identify any 'type' relations if the list contains zero or one **TYPE**.
   - For each **TERM** and **TYPE**:
     - Identify possible new 'type' relations.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable 'type' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "type", "object"],
    ["subject", "type", "object"],
    ["subject", "type", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_rest": """Analyze the provided **TITLE** and **CONTENT** to identify relations from **RELATIONS** among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify Relations**
   - Review the list of provided **RELATIONS**. For each relation:
     - Write a brief, one-line description.
     - Specify its domain and range (e.g., TERM–TERM, TERM–TYPE, TYPE–TYPE, etc.).
   - For each **TERM** and **TYPE**:
     - Identify possible new relations using only the provided **RELATIONS**.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable relations, or none, for each item.
     - Not all relation types may be relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**RELATIONS**
["tree view", "exact match", "part_of", "database_cross_reference",, "has part", "same as", "develops_from", "see also", "is_conjugate_acid_of",, "is_conjugate_base_of", "disjoint-with", "is-defined-by", "regulates",, "range", "broader", "is tautomer of", "overlaps", "equivalent-class",, "ro_0002229", "has quality", "holds", "has name", "has prepared surface",, "close match", "is about", "derives from", "term replaced by", "domain",, "ro_0002220"]

**OUTPUT STRUCTURE**
[
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_rest_all": """Analyze the provided **TITLE** and **CONTENT** to identify relations from **RELATIONS** among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify Relations**
   - Review the list of provided **RELATIONS**. For each relation:
     - Write a brief, one-line description.
     - Specify its domain and range (e.g., TERM–TERM, TERM–TYPE, TYPE–TYPE, etc.).
   - For each **TERM** and **TYPE**:
     - Identify possible new relations using only the provided **RELATIONS**.
     - Do not create new **TERMS** or **TYPES**.
     - There may be multiple applicable relations, or none, for each item.
     - Not all relation types may be relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**RELATIONS**
["is defined by", "equivalent class", "disjoint with", "type", "tree view", "exact match", "part_of", "database_cross_reference",, "has part", "same as", "develops_from", "see also", "is_conjugate_acid_of",, "is_conjugate_base_of", "disjoint-with", "is-defined-by", "regulates",, "range", "broader", "is tautomer of", "overlaps", "equivalent-class",, "ro_0002229", "has quality", "holds", "has name", "has prepared surface",, "close match", "is about", "derives from", "term replaced by", "domain",, "ro_0002220"]

**OUTPUT STRUCTURE**
[
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
]

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_chain_is-a": """Analyze the provided **TITLE** and **CONTENT** to identify 'is-a' relations among the given **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Types**
   - Enumerate all provided **TYPES**. The list may be empty.

2. **Identify 'is-a' Relations**
   - Identify 'is-a' relations only between different **TYPES** from the provided list. An 'is-a' relation designates one **TYPE** as a subclass of another **TYPE**. Do not identify any 'is-a' relations if the list contains zero or one **TYPE**.
   - Do not create new **TYPES**.
   - Exclude any relations already listed in **EXISTING TRIPLES**.
   - There may be multiple applicable 'is-a' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified 'is-a' relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "is-a", "object"],
    ["subject", "is-a", "object"],
    ["subject", "is-a", "object"],
]

**EXISTING_TRIPLES**
{existing_triples}

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_chain_instance-of": """Analyze the provided **TITLE** and **CONTENT** to identify 'instance-of' relations among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify 'instance-of' Relations**
   - An 'instance-of' relation may only be established if the subject is a **TERM** from the provided **TERMS** list and the object is a **TYPE** from the provided **TYPES** list. The 'instance-of' relation designates a **TERM** as an instance of the specified **TYPE**. If the **TERMS** list is empty, do not create any new 'instance-of' relations.
   - For each **TERM** and **TYPE**:
     - Identify possible new 'instance-of' relations.
     - Do not create new **TERMS** or **TYPES**.
     - Exclude any relations already listed in **EXISTING TRIPLES**.
     - There may be multiple applicable 'instance-of' relations, or none, relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**OUTPUT STRUCTURE**
[
    ["subject", "instance-of", "object"],
    ["subject", "instance-of", "object"],
    ["subject", "instance-of", "object"],
]

**EXISTING TRIPLES**
{existing_triples}

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
            "per_relation_chain_rest_all": """Analyze the provided **TITLE** and **CONTENT** to identify relations from **RELATIONS** among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify Relations**
   - Review the list of provided **RELATIONS**. For each relation:
     - Write a brief, one-line description.
     - Specify its domain and range (e.g., TERM–TERM, TERM–TYPE, TYPE–TYPE, etc.).
   - For each **TERM** and **TYPE**:
     - Identify possible new relations using only the provided **RELATIONS**.
     - Do not create new **TERMS** or **TYPES**.
     - Exclude any relations already listed in **EXISTING TRIPLES**.
     - There may be multiple applicable relations, or none, for each item.
     - Not all relation types may be relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**TERMS**
{terms}

**TYPES**
{types}

**RELATIONS**
["is defined by", "equivalent class", "disjoint with",, "type", "tree view", "exact match", "part_of", "database_cross_reference",, "has part", "same as", "develops_from", "see also", "is_conjugate_acid_of",, "is_conjugate_base_of", "disjoint-with", "is-defined-by", "regulates",, "range", "broader", "is tautomer of", "overlaps", "equivalent-class",, "ro_0002229", "has quality", "holds", "has name", "has prepared surface",, "close match", "is about", "derives from", "term replaced by", "domain",, "ro_0002220"]

**OUTPUT STRUCTURE**
[
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
]

**EXISTING TRIPLES**
{existing_triples}

**TITLE**
{title}

**CONTENT**
{content}

Respond only with the Python list of new relations as specified.
""",
        })
        missing = [key for key in map(self._template_key, category_names) if key not in self.prompt_templates]
        if missing:
            raise ValueError(f"No prompt template for {missing}; add them with prompt_templates={{name: text}}.")

    def _check_template(self, name: str, template: str) -> str:
        """Return the template if it uses only the placeholders that ``build_prompt`` fills."""
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(
                f"Prompt template '{name}' is not a valid template ({exc}). Write literal braces as {{{{ and }}}}."
            ) from None
        allowed = list(self._prompt_values({"context": ""}))
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"Prompt template '{name}' has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + "."
            )
        return template

    def _set_prompt_templates(self, prompt_templates: Optional[Dict[str, str]], defaults: Dict[str, str],
                              allow_new: bool = False) -> None:
        """Use the default prompts, each replaced by the prompt of the same name in ``prompt_templates``."""
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """Return the current settings as a dict of ``__init__`` arguments."""
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """Load the language model and tokenizer: ``model_id``, or the model given here."""
        if model_id is not None:
            self.model_id = model_id
        if self.model is not None and self._loaded_model_id == self.model_id:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str) -> Tuple[Any, Any]:
        """Load a tokenizer and causal language model, optionally in 4-bit."""
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True, padding_side="left")
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token

        kwargs: Dict[str, Any] = {"trust_remote_code": True}
        if self.device == "cpu":
            if self.load_in_4bit:
                raise ValueError("4-bit loading requires a CUDA device.")
            kwargs["dtype"] = torch.float32
        else:
            dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float16
            kwargs.update(dtype=dtype, device_map="auto")
            if self.load_in_4bit:
                kwargs["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=dtype,
                    bnb_4bit_use_double_quant=True,
                )
        model = AutoModelForCausalLM.from_pretrained(model_id, **kwargs)
        if self.device == "cpu":
            model = model.to("cpu")
        model.eval()
        return tokenizer, model

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """Not supported: the submission addresses ontology expansion only."""
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only (LLMs4OL 2026 Task B, Reuse)."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """Predict the new triples of each test record; there is nothing to train."""
        samples = data if isinstance(data, list) else [data]
        return self._predict(samples) if test else None

    def _template_key(self, category: str) -> str:
        """Return the prompt template of a relation category."""
        return f"per_relation_chain_{category}" if self.chain_prompts else f"per_relation_{category}"

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Run each category's prompt and combine and clean the predictions of each record."""
        combined: List[List[Triple]] = [[] for _ in data]
        # Chained prompts see the seed triples plus each earlier prediction.
        context: List[List[Any]] = [list(sample.get(self.initial_key, [])) for sample in data]
        for category in self.category_names:
            key = self._template_key(category)
            conversations = [
                [{"role": "user", "content": self.build_prompt(sample, key, context[index] if self.chain_prompts else None)}]
                for index, sample in enumerate(data)
            ]
            responses = self.generate(conversations)
            for index, (sample, response) in enumerate(zip(data, responses)):
                prediction = self.parse_response(response)
                if self.chain_prompts:
                    context[index].extend(self._as_triples(prediction))
                if self.clean_after_combining:
                    combined[index].extend(self._as_triples(prediction))
                else:
                    combined[index].extend(self.clean_triples(prediction, sample.get(self.initial_key, [])))
        if self.clean_after_combining:
            combined = [self.clean_triples(triples, sample.get(self.initial_key, []))
                        for sample, triples in zip(data, combined)]
        return [self._finalise(sample, triples) for sample, triples in zip(data, combined)]

    def _title_and_content(self, context: str) -> Tuple[str, str]:
        """Split a context into its title and content."""
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """Return the value of each placeholder for a record; these are the placeholders a template may use."""
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """Fill a template with a record's terms, types, seed triples (or ``existing_triples``), title and content."""
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """Format messages with the chat template, with Qwen3 reasoning if enabled."""
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """Generate one answer per conversation (a list of chat messages). Needs ``load``."""
        import torch

        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() before predict().")
        generate_kwargs: Dict[str, Any] = {
            "max_new_tokens": self.max_new_tokens,
            "pad_token_id": self.tokenizer.pad_token_id,
        }
        if self.temperature and self.temperature > 0:
            generate_kwargs.update(do_sample=True, temperature=self.temperature)
            if self.top_p is not None:
                generate_kwargs["top_p"] = self.top_p
            if self.top_k is not None:
                generate_kwargs["top_k"] = self.top_k
        else:
            generate_kwargs.update(do_sample=False, temperature=None, top_p=None, top_k=None)

        responses: List[str] = []
        for messages in tqdm(conversations, desc=type(self).__name__):
            inputs = self.tokenizer([self._chat_prompt(messages)], return_tensors="pt").to(self.model.device)
            with torch.inference_mode():
                output = self.model.generate(**inputs, **generate_kwargs)[0]
            prompt_length = 0 if include_prompt else inputs["input_ids"].shape[1]
            responses.append(self.tokenizer.decode(output[prompt_length:], skip_special_tokens=True))
        return responses

    def _split_zero_shot_answer(self, response: str) -> Tuple[str, Any]:
        """Split a zero-shot answer into its reasoning and its list of triples."""
        response = response.replace("```", "")
        parts = response.rsplit("</think>", 1)
        reasoning = parts[0].replace("<think>", "").strip()
        if len(parts) == 1:
            prediction = []
        else:
            prediction = parts[1].strip()
            try:
                prediction = json.loads(prediction)
            except Exception:
                try:
                    check = ast.literal_eval(prediction)
                    if type(check) is list and check and type(check[0]) is list:
                        prediction = check
                    else:
                        prediction = prediction.split("],")
                        prediction = "[" + "],".join(prediction) + "]"
                        prediction = json.loads(prediction)
                except Exception:
                    check = re.split(
                        r"\*\*(Final )?(Correct |Corrected )?(Answer|Output):?\*\*",
                        prediction,
                    )
                    check = check[-1].split("[")[-1]
                    if (
                        "empty" in check
                        or "above" in check
                        or check.strip() == "]"
                        or check.replace(" ", "") == "[[]"
                    ):
                        prediction = "[]"
                    else:
                        prediction = "[[" + check
                    try:
                        prediction = json.loads(prediction)
                    except Exception:
                        prediction = []
            try:
                if prediction and type(prediction[0]) is not list:
                    prediction = [prediction]
            except (KeyError, TypeError):
                # A JSON object or number as the answer; the original script raises here.
                prediction = []
        return reasoning, prediction

    def _as_triples(self, prediction: Any) -> List[Triple]:
        """Keep the three-item rows of a parsed answer, as strings."""
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the predicted triples from a model answer, before cleaning.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('<think>Agents.</think>[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        if not self.enable_thinking and "</think>" not in response:
            # Without reasoning the answer has no </think>; add it so the answer is not discarded.
            response = "</think>" + response
        return self._split_zero_shot_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[Triple]) -> List[Triple]:
        """Remove duplicate triples, keeping the order."""
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[Triple], existing: List[Any]) -> List[Triple]:
        """Drop triples that are already in the seed ontology."""
        # Compare as lists, as the submission did with triples loaded from JSON.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples from an entity to itself, and triples with a relation in ``removed_relations``."""
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples made redundant by a stronger relation on the same pair (see ``redundant_relations``)."""
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[Triple]:
        """
        Apply the cleaning steps that are switched on (``remove_*``); ``existing`` holds the record's seed triples.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.clean_triples([["person", "is-a", "agent"], ["person", "type", "agent"], ["car", "is-a", "vehicle"]],
            ...               existing=[["car", "is-a", "vehicle"]])
            [['person', 'is-a', 'agent']]
        """
        triples = self._as_triples(prediction)
        if self.remove_duplicate_triples:
            triples = self.drop_duplicate_triples(triples)
        if self.remove_seed_triples:
            triples = self.drop_seed_triples(triples, existing)
        if self.remove_self_relations:
            triples = self.drop_self_relations(triples)
        if self.remove_redundant_relations:
            triples = self.drop_redundant_relations(triples)
        return triples

    def _finalise(self, sample: Dict[str, Any], cleaned: List[Triple]) -> Dict[str, Any]:
        """Return a record's prediction in the OntoLearner format."""
        return {"id": sample["id"], self.expansion_target: cleaned}


class HybridAISquaredSFTLearner(PrimitiveOntologyLearner):
    """
    Fine-tuned learner: a LoRA adapter on the base model predicts all new triples (0.9013 in the submission).

    ``fit`` fine-tunes the adapter on the training records (4-bit on CUDA, as in the submission; full precision on
    CPU); ``predict`` generates with it and cleans the answers. ``get_config()`` returns the current settings.
    """

    def __init__(
        self,
        model_id: str,
        device: str = "cuda",
        adapter_path: Optional[str] = None,
        output_dir: str = "./results/hybridaisquared",
        eval_fraction: float = 0.25,
        max_new_tokens: int = 20000,
        temperature: float = 0.6,
        top_p: float = 0.95,
        top_k: int = 20,
        enable_thinking: bool = True,
        *,
        # Fine-tuning (the submission's 4-bit LoRA settings)
        lora_rank: int = 32,
        lora_alpha: int = 32,
        lora_dropout: float = 0.0,
        lora_target_modules: Sequence[str] = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj",
                                              "down_proj"),
        learning_rate: float = 2e-4,
        num_train_epochs: int = 1,
        train_batch_size: int = 4,
        gradient_accumulation_steps: int = 4,
        warmup_steps: int = 5,
        weight_decay: float = 0.001,
        eval_interval_steps: int = 20,
        early_stopping_patience: int = 5,
        max_train_sequence_length: int = 20000,
        eval_split_seed: int = 3047,
        training_seed: int = 3407,
        # Cleaning of the predicted triples
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        # Prompts
        prompt_templates: Optional[Dict[str, str]] = None,
        # Record fields
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Hugging Face base model to fine-tune, e.g. ``Qwen/Qwen3-0.6B`` on CPU (submission:
                ``Qwen/Qwen3-14B``).
            device: ``"cuda"`` (4-bit LoRA, as in the submission) or ``"cpu"`` (full-precision LoRA).
            adapter_path: Existing adapter directory; ``fit`` then skips training.
            output_dir: Directory for checkpoints and the trained adapter.
            eval_fraction: Share of the training records held out for early stopping.
            max_new_tokens: Maximum number of generated tokens, reasoning included.
            temperature: Sampling temperature; 0 decodes greedily.
            top_p: Nucleus sampling threshold.
            top_k: Top-k sampling threshold.
            enable_thinking: Let Qwen3 reason before answering.
            lora_rank: LoRA rank.
            lora_alpha: LoRA scaling factor.
            lora_dropout: LoRA dropout.
            lora_target_modules: Modules that get LoRA weights.
            learning_rate: Learning rate.
            num_train_epochs: Training epochs.
            train_batch_size: Batch size, for training and evaluation.
            gradient_accumulation_steps: Batches accumulated per optimizer step.
            warmup_steps: Learning-rate warm-up steps.
            weight_decay: Weight decay.
            eval_interval_steps: Steps between evaluations and checkpoints.
            early_stopping_patience: Evaluations without improvement before training stops.
            max_train_sequence_length: Longest training sequence, in tokens.
            eval_split_seed: Seed of the train/eval split.
            training_seed: Seed of the training run.
            remove_duplicate_triples: Remove repeated triples.
            remove_seed_triples: Remove triples that the seed ontology already has.
            remove_self_relations: Remove triples from an entity to itself, and triples with a relation in
                ``removed_relations``.
            remove_redundant_relations: Remove relations made redundant by a stronger one on the same pair.
            redundant_relations: Relation -> relations it makes redundant on the same pair; ``None`` uses the
                submission's (``is-a`` over ``type``, ``broader`` and others; ``instance-of`` over ``broader``).
            removed_relations: Relations that ``remove_self_relations`` always removes.
            prompt_templates: Prompts to replace, by name: ``"finetune_system"`` and ``"finetune_input"``;
                see ``learner.prompt_templates``.
            expansion_target: Record field holding the triples to add.
            initial_key: Record field holding the seed triples.
        """
        super().__init__()
        self.model_id = model_id
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.enable_thinking = enable_thinking
        self.load_in_4bit = device.startswith("cuda")  # 4-bit on CUDA, as in the submission

        self.remove_duplicate_triples = remove_duplicate_triples
        self.remove_seed_triples = remove_seed_triples
        self.remove_self_relations = remove_self_relations
        self.remove_redundant_relations = remove_redundant_relations
        if redundant_relations is None:
            # A relation (key) makes the listed relations redundant for the same subject and object.
            redundant_relations = {
                "is-a": ["is defined by", "is-defined-by", "type", "equivalent class", "equivalent-class", "broader"],
                "instance-of": ["broader"],
            }
        self.redundant_relations = {relation: list(dropped) for relation, dropped in redundant_relations.items()}
        self.removed_relations = list(removed_relations)

        self.expansion_target = expansion_target
        self.initial_key = initial_key

        self.tokenizer = None
        self.model = None
        self._loaded_model_id: Optional[str] = None

        self.adapter_path = Path(adapter_path) if adapter_path is not None else None
        self._existing_adapter = adapter_path is not None
        self.output_dir = Path(output_dir)
        self.eval_fraction = eval_fraction

        # Fine-tuning settings; the defaults are the submission's (4-bit LoRA).
        self.lora_rank = lora_rank
        self.lora_alpha = lora_alpha
        self.lora_dropout = lora_dropout
        self.lora_target_modules = list(lora_target_modules)
        self.learning_rate = learning_rate
        self.num_train_epochs = num_train_epochs
        self.train_batch_size = train_batch_size
        self.gradient_accumulation_steps = gradient_accumulation_steps
        self.warmup_steps = warmup_steps
        self.weight_decay = weight_decay
        self.eval_interval_steps = eval_interval_steps
        self.early_stopping_patience = early_stopping_patience
        self.max_train_sequence_length = max_train_sequence_length
        self.eval_split_seed = eval_split_seed
        self.training_seed = training_seed

        # ---- Prompts: the submission's system prompt and input; prompt_templates={name: text} replaces one ----
        self._set_prompt_templates(prompt_templates, defaults={
            "finetune_system": """Analyze the provided **TITLE** and **CONTENT** to identify relations from **RELATIONS** among the given **TERMS** and **TYPES**. Follow the steps below explicitly:

**INSTRUCTIONS**

1. **List Terms and Types**
   - Enumerate all provided **TERMS** and **TYPES**. Either list may be empty.

2. **Identify Relations**
   - Review the list of provided **RELATIONS**. For each relation:
     - Write a brief, one-line description.
     - Specify its domain and range (e.g., TERM–TERM, TERM–TYPE, TYPE–TYPE, etc.).
   - For each **TERM** and **TYPE**:
     - Identify possible new relations using only the provided **RELATIONS**.
     - Do not create new **TERMS** or **TYPES**.
     - Exclude any relations already listed in **EXISTING TRIPLES**.
     - There may be multiple applicable relations, or none, for each item.
     - Not all relation types may be relevant to the **TITLE** and **CONTENT**.

3. **Generate Output**
   - Present only the newly identified relations as a valid Python list, following the **OUTPUT STRUCTURE**.

**OUTPUT STRUCTURE**
[
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
    ["subject", "relation", "object"],
]
""",
            "finetune_input": """**TERMS**
{terms}

**TYPES**
{types}

**RELATIONS**
["is-a", "instance-of", "is defined by", "equivalent class", "disjoint with",, "type", "tree view", "exact match", "part_of", "database_cross_reference",, "has part", "same as", "develops_from", "see also", "is_conjugate_acid_of",, "is_conjugate_base_of", "disjoint-with", "is-defined-by", "regulates",, "range", "broader", "is tautomer of", "overlaps", "equivalent-class",, "ro_0002229", "has quality", "holds", "has name", "has prepared surface",, "close match", "is about", "derives from", "term replaced by", "domain",, "ro_0002220"]

**EXISTING TRIPLES**
{existing_triples}

**TITLE**
{title}

**CONTENT**
{content}
""",
        })

    def _check_template(self, name: str, template: str) -> str:
        """Return the template if it uses only the placeholders that ``build_prompt`` fills."""
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(
                f"Prompt template '{name}' is not a valid template ({exc}). Write literal braces as {{{{ and }}}}."
            ) from None
        allowed = list(self._prompt_values({"context": ""}))
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"Prompt template '{name}' has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + "."
            )
        return template

    def _set_prompt_templates(self, prompt_templates: Optional[Dict[str, str]], defaults: Dict[str, str],
                              allow_new: bool = False) -> None:
        """Use the default prompts, each replaced by the prompt of the same name in ``prompt_templates``."""
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """Return the current settings as a dict of ``__init__`` arguments."""
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """Load the base model with its adapter; without an adapter, loading waits until ``fit`` has trained one."""
        if model_id is not None:
            self.model_id = model_id
        if self.adapter_path is None:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id, adapter_path=self.adapter_path)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str, adapter_path: Optional[Path] = None) -> Tuple[Any, Any]:
        """Load a tokenizer and causal language model, optionally in 4-bit and with a LoRA adapter."""
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True, padding_side="left")
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token

        kwargs: Dict[str, Any] = {"trust_remote_code": True}
        if self.device == "cpu":
            if self.load_in_4bit:
                raise ValueError("4-bit loading requires a CUDA device.")
            kwargs["dtype"] = torch.float32
        else:
            dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float16
            kwargs.update(dtype=dtype, device_map="auto")
            if self.load_in_4bit:
                kwargs["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=dtype,
                    bnb_4bit_use_double_quant=True,
                )
        model = AutoModelForCausalLM.from_pretrained(model_id, **kwargs)
        if adapter_path is not None:
            from peft import PeftModel

            model = PeftModel.from_pretrained(model, str(adapter_path))
        if self.device == "cpu":
            model = model.to("cpu")
        model.eval()
        return tokenizer, model

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """Not supported: the submission addresses ontology expansion only."""
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only (LLMs4OL 2026 Task B, Reuse)."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """Train on the labeled records, or predict the new triples of each test record."""
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples)
        self._fit(samples)
        return None

    def _fit(self, data: List[Dict[str, Any]]) -> None:
        """Fine-tune the LoRA adapter on the training records, unless an adapter was given."""
        if self._existing_adapter:
            return
        for sample in data:
            if self.expansion_target not in sample:
                raise KeyError(f"Missing '{self.expansion_target}' in expansion training sample.")
        if len(data) < 2:
            raise ValueError("Fine-tuning needs at least two labeled samples for the train/eval split.")

        from sklearn.model_selection import train_test_split

        train_rows, eval_rows = train_test_split(
            data, test_size=self.eval_fraction, shuffle=True, random_state=self.eval_split_seed
        )
        self.adapter_path = self.output_dir / "adapter"
        self._train(train_rows, eval_rows, self.adapter_path)
        self.load()

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Predict all new triples of each record with the fine-tuned model."""
        conversations = [self.build_messages(sample) for sample in data]
        responses = self.generate(conversations, include_prompt=True)
        return [
            self._finalise(sample, self.clean_triples(self.parse_response(response),
                                              sample.get(self.initial_key, [])))
            for sample, response in zip(data, responses)
        ]

    def _title_and_content(self, context: str) -> Tuple[str, str]:
        """Split a context into its title and content."""
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """Return the value of each placeholder for a record; these are the placeholders a template may use."""
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """Fill a template with a record's terms, types, seed triples (or ``existing_triples``), title and content."""
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def build_messages(self, sample: Dict[str, Any], with_target: bool = False) -> List[Dict[str, str]]:
        """Build the chat messages for a record, with the gold triples as the answer if ``with_target``."""
        messages = [
            {"role": "system", "content": self.prompt_templates["finetune_system"]},
            {"role": "user", "content": self.build_prompt(sample, "finetune_input")},
        ]
        if with_target:
            messages.append({"role": "assistant", "content": json.dumps(sample[self.expansion_target], indent=4)})
        return messages

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """Format messages with the chat template, with Qwen3 reasoning if enabled."""
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """Generate one answer per conversation (a list of chat messages). Needs ``load``."""
        import torch

        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() before predict().")
        generate_kwargs: Dict[str, Any] = {
            "max_new_tokens": self.max_new_tokens,
            "pad_token_id": self.tokenizer.pad_token_id,
        }
        if self.temperature and self.temperature > 0:
            generate_kwargs.update(do_sample=True, temperature=self.temperature)
            if self.top_p is not None:
                generate_kwargs["top_p"] = self.top_p
            if self.top_k is not None:
                generate_kwargs["top_k"] = self.top_k
        else:
            generate_kwargs.update(do_sample=False, temperature=None, top_p=None, top_k=None)

        responses: List[str] = []
        for messages in tqdm(conversations, desc=type(self).__name__):
            inputs = self.tokenizer([self._chat_prompt(messages)], return_tensors="pt").to(self.model.device)
            with torch.inference_mode():
                output = self.model.generate(**inputs, **generate_kwargs)[0]
            prompt_length = 0 if include_prompt else inputs["input_ids"].shape[1]
            responses.append(self.tokenizer.decode(output[prompt_length:], skip_special_tokens=True))
        return responses

    def _split_finetuned_answer(self, response: str) -> Tuple[str, Any]:
        """Read the list of triples from a fine-tuned model's decoded prompt and answer."""
        response = response.replace("```", "")
        parts = response.rsplit("\nassistant", 1)
        reasoning = parts[0].replace("<think>", "").replace("</think>", "").strip()
        if len(parts) == 1:
            prediction = []
        else:
            prediction = parts[1].strip()
            first = prediction.index("[") if "[" in prediction else None
            if first is not None:
                prediction = prediction[first::]
                if prediction.startswith("[[["):
                    prediction = prediction[1::]
                if prediction.endswith("]]]"):
                    prediction = prediction[:-1]
                try:
                    prediction = prediction.replace('\\"', '"')
                    prediction = ast.literal_eval(prediction)
                    if not all([len(v) == 3 for v in prediction]):
                        prediction = [v for v in prediction if len(v) == 3]
                except Exception:
                    prediction = []
            else:
                prediction = []
        return reasoning, prediction

    def _as_triples(self, prediction: Any) -> List[Triple]:
        """Keep the three-item rows of a parsed answer, as strings."""
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the predicted triples from the decoded prompt and answer, before cleaning.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('user\\n...\\nassistant\\n[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        return self._split_finetuned_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[Triple]) -> List[Triple]:
        """Remove duplicate triples, keeping the order."""
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[Triple], existing: List[Any]) -> List[Triple]:
        """Drop triples that are already in the seed ontology."""
        # Compare as lists, as the submission did with triples loaded from JSON.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples from an entity to itself, and triples with a relation in ``removed_relations``."""
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[Triple]) -> List[Triple]:
        """Drop triples made redundant by a stronger relation on the same pair (see ``redundant_relations``)."""
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[Triple]:
        """
        Apply the cleaning steps that are switched on (``remove_*``); ``existing`` holds the record's seed triples.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.clean_triples([["person", "is-a", "agent"], ["person", "type", "agent"], ["car", "is-a", "vehicle"]],
            ...               existing=[["car", "is-a", "vehicle"]])
            [['person', 'is-a', 'agent']]
        """
        triples = self._as_triples(prediction)
        if self.remove_duplicate_triples:
            triples = self.drop_duplicate_triples(triples)
        if self.remove_seed_triples:
            triples = self.drop_seed_triples(triples, existing)
        if self.remove_self_relations:
            triples = self.drop_self_relations(triples)
        if self.remove_redundant_relations:
            triples = self.drop_redundant_relations(triples)
        return triples

    def _finalise(self, sample: Dict[str, Any], cleaned: List[Triple]) -> Dict[str, Any]:
        """Return a record's prediction in the OntoLearner format."""
        return {"id": sample["id"], self.expansion_target: cleaned}

    def _to_dataset(self, tokenizer: Any, rows: List[Dict[str, Any]]) -> Any:
        """Tokenize the full training chats."""
        from datasets import Dataset

        texts = [
            tokenizer.apply_chat_template(self.build_messages(row, with_target=True), tokenize=False)
            for row in rows
        ]
        encoded = tokenizer(texts, truncation=True, max_length=self.max_train_sequence_length)
        return Dataset.from_dict({"input_ids": encoded["input_ids"], "attention_mask": encoded["attention_mask"]})

    def _train(self, train_rows: List[Dict[str, Any]], eval_rows: List[Dict[str, Any]], adapter_dir: Path) -> None:
        """Fine-tune a LoRA adapter and save it: 4-bit on CUDA, full precision on CPU."""
        import torch
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import (
            AutoModelForCausalLM,
            AutoTokenizer,
            BitsAndBytesConfig,
            DataCollatorForLanguageModeling,
            EarlyStoppingCallback,
            Trainer,
            TrainingArguments,
            set_seed,
        )

        set_seed(self.training_seed)
        on_cuda = self.device.startswith("cuda")
        tokenizer = AutoTokenizer.from_pretrained(self.model_id, trust_remote_code=True)
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        if on_cuda:
            # The submission's setup: 4-bit NF4 base model with LoRA (QLoRA).
            bf16 = torch.cuda.is_bf16_supported()
            dtype = torch.bfloat16 if bf16 else torch.float16
            model = AutoModelForCausalLM.from_pretrained(
                self.model_id,
                trust_remote_code=True,
                dtype=dtype,
                device_map="auto",
                quantization_config=BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=dtype,
                    bnb_4bit_use_double_quant=True,
                ),
            )
            model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
        else:
            # CPU: 4-bit loading needs CUDA, so LoRA is trained on the full-precision model.
            bf16 = False
            model = AutoModelForCausalLM.from_pretrained(self.model_id, trust_remote_code=True, dtype=torch.float32)
        model = get_peft_model(
            model,
            LoraConfig(
                r=self.lora_rank,
                lora_alpha=self.lora_alpha,
                lora_dropout=self.lora_dropout,
                bias="none",
                task_type="CAUSAL_LM",
                target_modules=self.lora_target_modules,
            ),
        )
        trainer = Trainer(
            model=model,
            args=TrainingArguments(
                output_dir=str(adapter_dir),
                per_device_train_batch_size=self.train_batch_size,
                per_device_eval_batch_size=self.train_batch_size,
                gradient_accumulation_steps=self.gradient_accumulation_steps,
                warmup_steps=self.warmup_steps,
                num_train_epochs=self.num_train_epochs,
                learning_rate=self.learning_rate,
                optim="adamw_8bit" if on_cuda else "adamw_torch",
                weight_decay=self.weight_decay,
                lr_scheduler_type="linear",
                seed=self.training_seed,
                bf16=on_cuda and bf16,
                fp16=on_cuda and not bf16,
                fp16_full_eval=on_cuda,
                use_cpu=not on_cuda,
                gradient_checkpointing=on_cuda,
                gradient_checkpointing_kwargs={"use_reentrant": False},
                save_strategy="steps",
                save_steps=self.eval_interval_steps,
                eval_strategy="steps",
                eval_steps=self.eval_interval_steps,
                metric_for_best_model="eval_loss",
                greater_is_better=False,
                load_best_model_at_end=True,
                report_to="none",
            ),
            train_dataset=self._to_dataset(tokenizer, train_rows),
            eval_dataset=self._to_dataset(tokenizer, eval_rows),
            data_collator=DataCollatorForLanguageModeling(tokenizer=tokenizer, mlm=False),
            callbacks=[EarlyStoppingCallback(early_stopping_patience=self.early_stopping_patience)],
        )
        trainer.train()
        adapter_dir.mkdir(parents=True, exist_ok=True)
        trainer.save_model(str(adapter_dir))
        tokenizer.save_pretrained(str(adapter_dir))

        # Free training memory before the adapter is loaded for inference.
        del trainer, model
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()