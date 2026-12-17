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
import copy
import gc
import inspect
import json
import re
import string
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import torch
from datasets import Dataset
from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
from sklearn.model_selection import train_test_split
from tqdm import tqdm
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

from ...base import PrimitiveOntologyLearner

class HybridAISquaredZSLearner(PrimitiveOntologyLearner):
    """
    Ontology expansion with one zero-shot prompt per record.

    The learner adds new triples to an existing ontology. For each document, one prompt gives a Qwen3 model the
    document, its terms and types and the list of allowed relations, and asks for the new
    ``[subject, relation, object]`` triples. "Zero-shot" means that the prompt shows no solved examples and nothing is
    trained. The answer is then cleaned (the ``remove_...`` settings): by default, triples that the ontology already has
    are removed, and so is a weaker relation that a stronger one makes unnecessary, such as ``[A, type, B]`` next to
    ``[A, is-a, B]``. Ontology construction is not supported.

    The model runs on your own machine, with Hugging Face ``transformers``; no API is called. ``Qwen/Qwen3-0.6B`` runs
    on a CPU; larger Qwen3 models, such as ``Qwen/Qwen3-30B-A3B``, give better triples but need a GPU.

    How to use it:

    1. Create the learner with a model and call ``load()``.
    2. Call ``fit`` with the training records. Nothing is trained, so ``fit`` does nothing here; it exists because every
       OntoLearner learner has it, and ``LearnerPipeline`` calls it.
    3. Call ``predict`` with the test records.

    Records are dicts, as ``SyntheticDataPreprocessor`` makes them with ``task="ontology_expansion"``:

    * ``"id"``, and ``"context"``: the document, as ``"Title: ... \\n\\n Content: \\n..."``;
    * ``"terms"`` and ``"types"``: the entities that the new triples may use;
    * ``"initial-primitive-ontology-triples"`` (``initial_key``): the triples that the ontology already has, as
      ``[subject, relation, object]`` lists;
    * only in training records: ``"extended-primitive-ontology-triples"`` (``expansion_target``), the triples to add.

    ``predict`` returns one ``{"id": ..., "extended-primitive-ontology-triples": [...]}`` dict per test record, holding
    the new triples only.

    Example::

        learner = HybridAISquaredZSLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
        learner.load()
        predictions = learner.predict(test_data, task="ontology_expansion", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` downloads the model (the first time) and loads it into memory, on ``device``. Everything that runs the
      model needs it: ``predict`` and ``generate``.
    * ``fit`` does nothing for this learner, so no method needs it.
    * ``build_prompt``, ``parse_response``, ``clean_triples``, the ``drop_...`` methods and ``get_config`` need
      neither: they only work on what you give them.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you.

    Each step of ``predict`` is also a public method, so you can look at what happens to one record: ``build_prompt``
    writes the prompt, ``generate`` runs the model, ``parse_response`` reads the triples in the answer and
    ``clean_triples`` cleans them. ``get_config()`` returns the current settings.
    """
    def __init__(
        self,
        model_id: str,
        device: str = "cuda",
        max_new_tokens: int = 20000,
        temperature: float = 0.1,
        enable_thinking: bool = True,
        load_in_4bit: bool = False,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        prompt_templates: Optional[Dict[str, str]] = None,
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: The language model: a Hugging Face model name or a local folder. ``Qwen/Qwen3-0.6B`` runs on a
                CPU; larger Qwen3 models, such as ``Qwen/Qwen3-30B-A3B``, give better triples but need a GPU. A
                ``model_id`` given to ``load`` replaces it.
            device: Where the model runs: ``"cuda"`` (a GPU) or ``"cpu"``.
            max_new_tokens: Longest answer, in tokens (a token is a word or a part of a word), reasoning included. A
                smaller limit is faster, but an answer that is cut off while the model is still reasoning gives no
                triples.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            enable_thinking: Let the model reason step by step before it answers (Qwen3 models). The answers are often
                better, but take much longer.
            load_in_4bit: Load the model with 4 bits per weight, which needs about a quarter of the memory (GPU only).
            top_p: Only pick the next token from the most likely tokens that together have this probability, such as
                0.95. ``None`` uses the model's own setting. Used only when ``temperature`` is above 0.
            top_k: Only pick the next token from this many most likely tokens, such as 20. ``None`` uses the model's own
                setting. Used only when ``temperature`` is above 0.
            remove_duplicate_triples: Keep only the first of repeated triples.
            remove_seed_triples: Remove the triples that the ontology already has (``initial_key``), so that only new
                triples are returned.
            remove_self_relations: Remove triples whose subject and object are the same, such as ``[A, is-a, A]``, and
                all triples with a relation in ``removed_relations``.
            remove_redundant_relations: Remove a weaker relation when a stronger one links the same subject and object,
                as set in ``redundant_relations``.
            redundant_relations: For each relation, the relations that it makes unnecessary between the same subject and
                object. For example, with ``{"is-a": ["type"]}``, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is
                there too. ``None``: ``is-a`` removes ``is defined by``, ``type``, ``equivalent class`` and ``broader``
                (also spelled with hyphens), and ``instance-of`` removes ``broader``.
            removed_relations: Relations that ``remove_self_relations`` removes everywhere.
            prompt_templates: Your own prompt, as ``{"direct_predict": text}``. A prompt can use the placeholders
                ``{terms}``, ``{types}``, ``{existing_triples}`` (the ontology's triples), ``{title}`` and ``{content}``
                (the document's text), and should ask for a Python list of ``[subject, relation, object]`` lists,
                because that is how the answer is read. Write literal braces as ``{{`` and ``}}``. ``None`` keeps the
                default prompt; ``learner.prompt_templates`` shows it.
            expansion_target: Record field that holds the new triples in the predictions.
            initial_key: Record field that holds the triples that the ontology already has.

        Raises:
            ValueError: If ``prompt_templates`` has a name other than ``"direct_predict"``, or if a prompt uses an
                unknown placeholder or has an unmatched brace.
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
        """
        Check that a prompt template uses only the placeholders that ``build_prompt`` can fill. Used by ``__init__``.

        Args:
            name: Name of the prompt, for the error message.
            template: The prompt text.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the template has an unknown placeholder, or a brace that is not part of a placeholder
                (literal braces are written as ``{{`` and ``}}``).
        """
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
        """
        Set ``prompt_templates``: the default prompts, each replaced by the user's prompt of the same name. Used by
        ``__init__``.

        Args:
            prompt_templates: The user's prompts by name, or ``None`` to keep the default prompts.
            defaults: The learner's default prompts by name.
            allow_new: Also accept names that are not in ``defaults``; the per-relation learner uses this for new
                relation categories.

        Raises:
            ValueError: If a name is not one of the default prompts and ``allow_new`` is ``False``, or if a prompt is
                not a valid template (see ``_check_template``).
        """
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        Returns:
            A dict with each ``__init__`` argument and its current value.

        Example::

            config = learner.get_config()
            print(config["temperature"])  # 0.1
            same_learner = HybridAISquaredZSLearner(**config)  # a learner with the same settings
        """
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Load the language model and its tokenizer into memory, on ``device``.

        Call it once before anything that runs the model: ``predict`` and ``generate``. ``LearnerPipeline`` calls it for
        you. The first time, the model is downloaded from Hugging Face, which can take a while for a large model.
        Calling it again for the same model does nothing.

        Args:
            model_id: A model to use instead of ``model_id`` (a Hugging Face model name or a local folder). ``None``
                keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            ValueError: If ``load_in_4bit=True`` and ``device="cpu"``: 4-bit loading needs a GPU.

        Example::

            learner = HybridAISquaredZSLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        if self.model is not None and self._loaded_model_id == self.model_id:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str) -> Tuple[Any, Any]:
        """
        Load a tokenizer and a language model, from Hugging Face or a local folder. Used by ``load``.

        With ``device="cpu"``, the model is loaded in full precision. On a GPU, it is loaded in 16-bit (bfloat16 where
        the GPU supports it, else float16) and spread over the available GPUs; with ``load_in_4bit``, it is stored with
        4 bits per weight instead.

        Args:
            model_id: A Hugging Face model name or a local folder.

        Returns:
            ``(tokenizer, model)``, with the model ready for generating (evaluation mode).

        Raises:
            ValueError: If ``load_in_4bit`` is on and ``device="cpu"``: 4-bit loading needs a GPU.
        """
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
        """
        Not supported: this learner adds triples to an existing ontology, but does not build one from text alone.

        ``fit`` and ``predict`` call this method when ``task="ontology_construction"``.

        Args:
            data: The records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only: it adds triples to an existing ontology."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_expansion"``.

        Nothing is trained, so training records (``test=False``) are ignored. Test records are predicted with
        ``_predict``, which needs ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., expansion_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        return self._predict(samples) if test else None

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Predict the new triples of each record with one prompt per record. Used by ``predict``; needs ``load``.

        For each record: ``build_prompt`` with ``"direct_predict"``, ``generate``, ``parse_response`` and
        ``clean_triples``.

        Args:
            data: The test records.

        Returns:
            One ``{"id": ..., expansion_target: [...]}`` dict per record, in the same order.
        """
        conversations = [[{"role": "user", "content": self.build_prompt(sample, "direct_predict")}] for sample in data]
        responses = self.generate(conversations)
        return [
            self._finalise(sample, self.clean_triples(self.parse_response(response), sample.get(self.initial_key, [])))
            for sample, response in zip(data, responses)
        ]

    def _title_and_content(self, context: str) -> Tuple[str, str]:
        """
        Split a record's ``"context"`` into its title and its text. Used by ``_prompt_values``.

        The context is expected as ``"Title: ... \\n\\n Content: \\n..."``, as ``SyntheticDataPreprocessor`` writes it.

        Args:
            context: The record's context.

        Returns:
            ``(title, content)``. If the context has no blank line, the title is ``""`` and the content is the whole
            context.
        """
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """
        Return the value of each placeholder for a record. Used by ``build_prompt`` and ``_check_template``: its keys
        are the placeholders that a prompt may use.

        Args:
            sample: A record.
            existing_triples: The value for ``{existing_triples}``. ``None`` uses the record's seed triples
                (``initial_key``).

        Returns:
            A dict with ``"terms"``, ``"types"``, ``"existing_triples"``, ``"title"`` and ``"content"``. A field that
            the record does not have gives an empty list.

        Raises:
            KeyError: If the record has no ``"context"``.
        """
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """
        Return the prompt for a record: the prompt template, with the record's terms, types, triples, title and text
        filled in. Needs no ``load``: the model is not run.

        Args:
            sample: A record, with ``"context"`` and usually ``"terms"``, ``"types"`` and the seed triples
                (``initial_key``).
            template_name: Name of the prompt in ``prompt_templates``; this learner uses ``"direct_predict"``.
            existing_triples: Triples for the ``{existing_triples}`` placeholder, if the prompt has it (the default
                prompt does not). ``None`` uses the record's seed triples.

        Returns:
            The filled-in prompt.

        Raises:
            KeyError: If there is no prompt called ``template_name``.

        Example::

            learner = HybridAISquaredZSLearner(model_id="Qwen/Qwen3-0.6B")
            record = {
                "id": "r1",
                "context": "Title: Units \\n\\n Content: \\nThe metre is a unit of length.",
                "terms": ["metre"],
                "types": ["unit of length", "unit"],
                "initial-primitive-ontology-triples": [["unit of length", "is-a", "unit"]],
            }
            print(learner.build_prompt(record, "direct_predict"))
        """
        if template_name not in self.prompt_templates:
            raise KeyError(f"No prompt called {template_name!r}; the prompts are {sorted(self.prompt_templates)}.")
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """
        Turn chat messages into the prompt text, with the model's chat template. Used by ``generate``; needs the
        tokenizer that ``load`` loads.

        The text ends where the model's answer starts. ``enable_thinking`` switches the reasoning of Qwen3 models on or
        off; for a model whose chat template has no such switch, it is left out.

        Args:
            messages: Chat messages, such as ``[{"role": "user", "content": prompt}]``.

        Returns:
            The prompt text.
        """
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """
        Run the model on chat conversations and return its answers.

        Call ``load`` first: it loads the model into memory. ``fit`` is not needed.

        The conversations run one after the other, with a progress bar. With ``temperature`` above 0, the answer is
        sampled (``top_p`` and ``top_k`` also apply), so it can differ from run to run; with 0 it is always the same.

        Args:
            conversations: One conversation per answer. Each is a list of chat messages, such as
                ``[{"role": "user", "content": prompt}]``.
            include_prompt: Return the prompt text in front of each answer. ``False`` returns the answers only.

        Returns:
            One answer per conversation, as text. With ``enable_thinking``, an answer starts with the model's reasoning,
            which ends with ``</think>``.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner = HybridAISquaredZSLearner(model_id="Qwen/Qwen3-0.6B", device="cpu", enable_thinking=False)
            learner.load()
            answers = learner.generate([[{"role": "user", "content": "Name two units of length."}]])
            print(answers[0])
        """
        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() first: it loads the language model.")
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
        """
        Split a model answer into its reasoning and its list of triples. Used by ``parse_response``.

        The reasoning is the text before the last ``</think>``, and the list is read from the text after it: as JSON,
        else as a Python list, else after repairs such as adding missing brackets or dropping a heading like
        ``**Final Answer:**``.

        Args:
            response: The model's answer.

        Returns:
            ``(reasoning, triples)``. ``triples`` is ``[]`` if the answer has no ``</think>``, if no list could be read,
            or if the answer is a JSON object or a number. A single triple is returned inside a list.
        """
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
                # The answer is a JSON object or a number, not a list: no triples.
                prediction = []
        return reasoning, prediction

    def _as_triples(self, prediction: Any) -> List[List[str]]:
        """
        Keep the rows of a parsed answer that have three items, with every item as a string. Used by ``clean_triples``
        and ``_predict``.

        Args:
            prediction: What ``parse_response`` returned.

        Returns:
            The ``[subject, relation, object]`` lists, or ``[]`` if ``prediction`` is not a list.
        """
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the triples in a model answer, before cleaning. Needs no ``load``: the model is not run.

        The answer should be the model's reasoning, ending with ``</think>``, then a JSON or Python list of
        ``[subject, relation, object]`` lists. Markdown code fences, text around the list and some mistakes in the list
        are handled. With ``enable_thinking`` off, an answer without ``</think>`` is read as a whole; with it on, such
        an answer (for example, one cut off by ``max_new_tokens`` while the model was reasoning) gives ``[]``.

        Args:
            response: The model's answer, as ``generate`` returns it.

        Returns:
            The list read from the answer, usually ``[subject, relation, object]`` lists, or ``[]`` if no list could be
            read. Rows that are not triples are removed later, by ``clean_triples``.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('<think>Agents.</think>[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        if not self.enable_thinking and "</think>" not in response:
            # Without reasoning the answer has no </think>; add it so the answer is not discarded.
            response = "</think>" + response
        return self._split_zero_shot_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove repeated triples, keeping the first of each, in order. Needs no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The triples without repeats.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_duplicate_triples([["a", "is-a", "b"], ["c", "is-a", "d"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b'], ['c', 'is-a', 'd']]
        """
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[List[str]], existing: List[Any]) -> List[List[str]]:
        """
        Remove the triples that the ontology already has. Needs no ``load``: the model is not run.

        Args:
            triples: Predicted ``[subject, relation, object]`` lists.
            existing: The record's seed triples (its ``initial_key`` field), as lists or tuples.

        Returns:
            The triples that are not in ``existing``. A triple must match exactly, case included, to be removed.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_seed_triples([["a", "is-a", "b"], ["c", "is-a", "d"]], existing=[("a", "is-a", "b")])
            [['c', 'is-a', 'd']]
        """
        # Compare as lists: seed triples may be tuples, while predicted triples are lists.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove triples whose subject and object are the same, and all triples with a relation in ``removed_relations``
        (by default ``is defined by``). Needs no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The remaining triples.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_self_relations([["a", "is-a", "a"], ["a", "is defined by", "b"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b']]
        """
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove a weaker relation when a stronger one links the same subject and object, as set in
        ``redundant_relations``: for example, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is there too. Needs no
        ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists. The list you pass is not changed.

        Returns:
            The triples without the weaker ones.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_redundant_relations([["a", "is-a", "b"], ["a", "type", "b"], ["a", "broader", "c"]])
            [['a', 'is-a', 'b'], ['a', 'broader', 'c']]
        """
        triples = list(triples)  # leave the caller's list as it is
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[List[str]]:
        """
        Clean predicted triples, as ``predict`` does. Needs no ``load``: the model is not run.

        First, rows that are not lists of three items are dropped, and every item becomes a string. Then the steps that
        are switched on run, in this order:

        1. ``remove_duplicate_triples`` (off by default): ``drop_duplicate_triples``.
        2. ``remove_seed_triples`` (on): ``drop_seed_triples``.
        3. ``remove_self_relations`` (off): ``drop_self_relations``.
        4. ``remove_redundant_relations`` (on): ``drop_redundant_relations``.

        Args:
            prediction: The triples read from an answer, as ``parse_response`` returns them.
            existing: The record's seed triples (its ``initial_key`` field), for step 2.

        Returns:
            The cleaned ``[subject, relation, object]`` lists.

        Example:
            >>> learner = HybridAISquaredZSLearner("Qwen/Qwen3-0.6B")
            >>> predicted = [["dog", "is-a", "animal"], ["dog", "type", "animal"], ["cat", "is-a", "pet"]]
            >>> learner.clean_triples(predicted, existing=[["cat", "is-a", "pet"]])
            [['dog', 'is-a', 'animal']]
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

    def _finalise(self, sample: Dict[str, Any], cleaned: List[List[str]]) -> Dict[str, Any]:
        """
        Return a record's prediction in the form that ``predict`` returns. Used by ``_predict``.

        Args:
            sample: The test record.
            cleaned: Its cleaned triples.

        Returns:
            ``{"id": sample["id"], expansion_target: cleaned}``.
        """
        return {"id": sample["id"], self.expansion_target: cleaned}


class HybridAISquaredPerRelationLearner(PrimitiveOntologyLearner):
    """
    Ontology expansion with one zero-shot prompt per kind of relation.

    Like ``HybridAISquaredZSLearner``, but each record gets several prompts, and each prompt asks for one kind of
    relation only (a "relation category"). The triples of all prompts are combined and then cleaned (the ``remove_...``
    settings). With the default ``relation_categories=3``, the prompts ask for:

    1. ``is-a`` triples between types,
    2. ``instance-of`` triples from terms to types,
    3. all other allowed relations.

    ``relation_categories=7`` gives ``is defined by``, ``equivalent class``, ``disjoint with`` and ``type`` their own
    prompts too. With ``chain_prompts=True``, each prompt also lists the triples that the earlier prompts found, and
    asks for new ones only. Every prompt is a separate run of the model, so a record takes three (or seven) times as
    long as with ``HybridAISquaredZSLearner``. Ontology construction is not supported.

    The model runs on your own machine, with Hugging Face ``transformers``; no API is called. ``Qwen/Qwen3-0.6B`` runs
    on a CPU; larger Qwen3 models, such as ``Qwen/Qwen3-30B-A3B``, give better triples but need a GPU.

    How to use it:

    1. Create the learner with a model and call ``load()``.
    2. Call ``fit`` with the training records. Nothing is trained, so ``fit`` does nothing here; it exists because every
       OntoLearner learner has it, and ``LearnerPipeline`` calls it.
    3. Call ``predict`` with the test records.

    Records are dicts, as ``SyntheticDataPreprocessor`` makes them with ``task="ontology_expansion"``:

    * ``"id"``, and ``"context"``: the document, as ``"Title: ... \\n\\n Content: \\n..."``;
    * ``"terms"`` and ``"types"``: the entities that the new triples may use;
    * ``"initial-primitive-ontology-triples"`` (``initial_key``): the triples that the ontology already has, as
      ``[subject, relation, object]`` lists;
    * only in training records: ``"extended-primitive-ontology-triples"`` (``expansion_target``), the triples to add.

    ``predict`` returns one ``{"id": ..., "extended-primitive-ontology-triples": [...]}`` dict per test record, holding
    the new triples only.

    Example::

        learner = HybridAISquaredPerRelationLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
        learner.load()
        predictions = learner.predict(test_data, task="ontology_expansion", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` downloads the model (the first time) and loads it into memory, on ``device``. Everything that runs the
      model needs it: ``predict`` and ``generate``.
    * ``fit`` does nothing for this learner, so no method needs it.
    * ``build_prompt``, ``parse_response``, ``clean_triples``, the ``drop_...`` methods and ``get_config`` need
      neither: they only work on what you give them.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you.

    Each step of ``predict`` is also a public method: ``build_prompt`` writes the prompt of one category (the names are
    in ``learner.prompt_templates``), ``generate`` runs the model, ``parse_response`` reads the triples in the answer
    and ``clean_triples`` cleans them. ``get_config()`` returns the current settings.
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
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        prompt_templates: Optional[Dict[str, str]] = None,
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: The language model: a Hugging Face model name or a local folder. ``Qwen/Qwen3-0.6B`` runs on a
                CPU; larger Qwen3 models, such as ``Qwen/Qwen3-30B-A3B``, give better triples but need a GPU. A
                ``model_id`` given to ``load`` replaces it.
            relation_categories: Which prompts each record gets, one per category. ``3``: ``is-a``, ``instance-of``, and
                all other relations. ``7``: ``is-a``, ``instance-of``, ``is defined by``, ``equivalent class``,
                ``disjoint with``, ``type``, and the rest. Or a list of category names, each with a prompt
                ``per_relation_<name>`` (add your own with ``prompt_templates``).
            chain_prompts: Show each prompt the triples that the earlier prompts found, and ask for new ones only. Uses
                the ``per_relation_chain_<name>`` prompts, which exist for the three default categories.
            device: Where the model runs: ``"cuda"`` (a GPU) or ``"cpu"``.
            max_new_tokens: Longest answer of one prompt, in tokens (a token is a word or a part of a word), reasoning
                included. A smaller limit is faster, but an answer that is cut off while the model is still reasoning
                gives no triples. ``None``: 20000, or 25000 with ``chain_prompts``.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            enable_thinking: Let the model reason step by step before it answers (Qwen3 models). The answers are often
                better, but take much longer.
            load_in_4bit: Load the model with 4 bits per weight, which needs about a quarter of the memory (GPU only).
            clean_after_combining: Clean the triples of all prompts together. ``False`` cleans the triples of each
                prompt on their own, so that a relation from one prompt does not remove a weaker one from another
                prompt, and repeats across prompts stay.
            top_p: Only pick the next token from the most likely tokens that together have this probability, such as
                0.95. ``None`` uses the model's own setting. Used only when ``temperature`` is above 0.
            top_k: Only pick the next token from this many most likely tokens, such as 20. ``None`` uses the model's own
                setting. Used only when ``temperature`` is above 0.
            remove_duplicate_triples: Keep only the first of repeated triples.
            remove_seed_triples: Remove the triples that the ontology already has (``initial_key``), so that only new
                triples are returned.
            remove_self_relations: Remove triples whose subject and object are the same, such as ``[A, is-a, A]``, and
                all triples with a relation in ``removed_relations``.
            remove_redundant_relations: Remove a weaker relation when a stronger one links the same subject and object,
                as set in ``redundant_relations``.
            redundant_relations: For each relation, the relations that it makes unnecessary between the same subject and
                object. For example, with ``{"is-a": ["type"]}``, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is
                there too. ``None``: ``is-a`` removes ``is defined by``, ``type``, ``equivalent class`` and ``broader``
                (also spelled with hyphens), and ``instance-of`` removes ``broader``.
            removed_relations: Relations that ``remove_self_relations`` removes everywhere.
            prompt_templates: Prompts to replace or add, by name: ``per_relation_<category>`` and, for
                ``chain_prompts``, ``per_relation_chain_<category>``; ``learner.prompt_templates`` shows the default
                ones. A prompt can use the placeholders ``{terms}``, ``{types}``, ``{existing_triples}`` (the ontology's
                triples), ``{title}`` and ``{content}`` (the document's text), and should ask for a Python list of
                ``[subject, relation, object]`` lists, because that is how the answer is read. Write literal braces as
                ``{{`` and ``}}``.
            expansion_target: Record field that holds the new triples in the predictions.
            initial_key: Record field that holds the triples that the ontology already has.

        Raises:
            ValueError: If ``relation_categories`` is not 3, 7 or a list, if ``chain_prompts`` is used with 7
                categories, if a category has no prompt, or if a prompt uses an unknown placeholder or has an unmatched
                brace.
        """
        if isinstance(relation_categories, int):
            if relation_categories not in (3, 7):
                raise ValueError("relation_categories must be 3, 7 or a list of category names.")
            if chain_prompts and relation_categories != 3:
                raise ValueError("Chained prompting is defined for the three-category setup only.")
            # 3 prompts (is-a, instance-of, the rest), or 7, in which five relations get a prompt of their own.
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
        """
        Check that a prompt template uses only the placeholders that ``build_prompt`` can fill. Used by ``__init__``.

        Args:
            name: Name of the prompt, for the error message.
            template: The prompt text.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the template has an unknown placeholder, or a brace that is not part of a placeholder
                (literal braces are written as ``{{`` and ``}}``).
        """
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
        """
        Set ``prompt_templates``: the default prompts, each replaced by the user's prompt of the same name. Used by
        ``__init__``.

        Args:
            prompt_templates: The user's prompts by name, or ``None`` to keep the default prompts.
            defaults: The learner's default prompts by name.
            allow_new: Also accept names that are not in ``defaults``; the per-relation learner uses this for new
                relation categories.

        Raises:
            ValueError: If a name is not one of the default prompts and ``allow_new`` is ``False``, or if a prompt is
                not a valid template (see ``_check_template``).
        """
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        Returns:
            A dict with each ``__init__`` argument and its current value.

        Example::

            config = learner.get_config()
            print(config["temperature"])  # 0.1
            same_learner = HybridAISquaredPerRelationLearner(**config)  # a learner with the same settings
        """
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Load the language model and its tokenizer into memory, on ``device``.

        Call it once before anything that runs the model: ``predict`` and ``generate``. ``LearnerPipeline`` calls it for
        you. The first time, the model is downloaded from Hugging Face, which can take a while for a large model.
        Calling it again for the same model does nothing.

        Args:
            model_id: A model to use instead of ``model_id`` (a Hugging Face model name or a local folder). ``None``
                keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Raises:
            ValueError: If ``load_in_4bit=True`` and ``device="cpu"``: 4-bit loading needs a GPU.

        Example::

            learner = HybridAISquaredPerRelationLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        if self.model is not None and self._loaded_model_id == self.model_id:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str) -> Tuple[Any, Any]:
        """
        Load a tokenizer and a language model, from Hugging Face or a local folder. Used by ``load``.

        With ``device="cpu"``, the model is loaded in full precision. On a GPU, it is loaded in 16-bit (bfloat16 where
        the GPU supports it, else float16) and spread over the available GPUs; with ``load_in_4bit``, it is stored with
        4 bits per weight instead.

        Args:
            model_id: A Hugging Face model name or a local folder.

        Returns:
            ``(tokenizer, model)``, with the model ready for generating (evaluation mode).

        Raises:
            ValueError: If ``load_in_4bit`` is on and ``device="cpu"``: 4-bit loading needs a GPU.
        """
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
        """
        Not supported: this learner adds triples to an existing ontology, but does not build one from text alone.

        ``fit`` and ``predict`` call this method when ``task="ontology_construction"``.

        Args:
            data: The records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only: it adds triples to an existing ontology."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_expansion"``.

        Nothing is trained, so training records (``test=False``) are ignored. Test records are predicted with
        ``_predict``, which needs ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., expansion_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        return self._predict(samples) if test else None

    def _template_key(self, category: str) -> str:
        """
        Return the name of a relation category's prompt. Used by ``__init__`` and ``_predict``.

        Args:
            category: A category name, such as ``"is-a"``.

        Returns:
            ``"per_relation_chain_<category>"`` with ``chain_prompts``, otherwise ``"per_relation_<category>"``.
        """
        return f"per_relation_chain_{category}" if self.chain_prompts else f"per_relation_{category}"

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Predict the new triples of each record with one prompt per relation category. Used by ``predict``; needs
        ``load``.

        The categories run one after the other, and each one prompts every record. The triples of each prompt are added
        to the record's triples; with ``chain_prompts``, the later prompts also see them. With
        ``clean_after_combining``, a record's triples are cleaned once at the end; otherwise the triples of each prompt
        are cleaned on their own.

        Args:
            data: The test records.

        Returns:
            One ``{"id": ..., expansion_target: [...]}`` dict per record, in the same order.
        """
        combined: List[List[List[str]]] = [[] for _ in data]
        context: List[List[Any]] = [list(sample.get(self.initial_key, [])) for sample in data]
        for category in self.category_names:
            key = self._template_key(category)
            conversations = [
                [{"role": "user",
                  "content": self.build_prompt(sample, key, context[index] if self.chain_prompts else None)}]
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
        """
        Split a record's ``"context"`` into its title and its text. Used by ``_prompt_values``.

        The context is expected as ``"Title: ... \\n\\n Content: \\n..."``, as ``SyntheticDataPreprocessor`` writes it.

        Args:
            context: The record's context.

        Returns:
            ``(title, content)``. If the context has no blank line, the title is ``""`` and the content is the whole
            context.
        """
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """
        Return the value of each placeholder for a record. Used by ``build_prompt`` and ``_check_template``: its keys
        are the placeholders that a prompt may use.

        Args:
            sample: A record.
            existing_triples: The value for ``{existing_triples}``. ``None`` uses the record's seed triples
                (``initial_key``).

        Returns:
            A dict with ``"terms"``, ``"types"``, ``"existing_triples"``, ``"title"`` and ``"content"``. A field that
            the record does not have gives an empty list.

        Raises:
            KeyError: If the record has no ``"context"``.
        """
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """
        Return the prompt of one category for a record: the prompt template, with the record's terms, types, triples,
        title and text filled in. Needs no ``load``: the model is not run.

        Args:
            sample: A record, with ``"context"`` and usually ``"terms"``, ``"types"`` and the seed triples
                (``initial_key``).
            template_name: Name of the prompt in ``prompt_templates``: ``"per_relation_<category>"``, such as
                ``"per_relation_is-a"``, or ``"per_relation_chain_<category>"`` with ``chain_prompts``.
            existing_triples: Triples for the ``{existing_triples}`` placeholder: ``predict`` gives the chained prompts
                the seed triples plus the triples of the earlier prompts. ``None`` uses the record's seed triples.

        Returns:
            The filled-in prompt.

        Raises:
            KeyError: If there is no prompt called ``template_name``.

        Example::

            learner = HybridAISquaredPerRelationLearner(model_id="Qwen/Qwen3-0.6B")
            print(sorted(learner.prompt_templates))  # the prompt names
            record = {
                "id": "r1",
                "context": "Title: Units \\n\\n Content: \\nThe metre is a unit of length.",
                "terms": ["metre"],
                "types": ["unit of length", "unit"],
                "initial-primitive-ontology-triples": [["unit of length", "is-a", "unit"]],
            }
            print(learner.build_prompt(record, "per_relation_is-a"))
        """
        if template_name not in self.prompt_templates:
            raise KeyError(f"No prompt called {template_name!r}; the prompts are {sorted(self.prompt_templates)}.")
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """
        Turn chat messages into the prompt text, with the model's chat template. Used by ``generate``; needs the
        tokenizer that ``load`` loads.

        The text ends where the model's answer starts. ``enable_thinking`` switches the reasoning of Qwen3 models on or
        off; for a model whose chat template has no such switch, it is left out.

        Args:
            messages: Chat messages, such as ``[{"role": "user", "content": prompt}]``.

        Returns:
            The prompt text.
        """
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """
        Run the model on chat conversations and return its answers.

        Call ``load`` first: it loads the model into memory. ``fit`` is not needed.

        The conversations run one after the other, with a progress bar. With ``temperature`` above 0, the answer is
        sampled (``top_p`` and ``top_k`` also apply), so it can differ from run to run; with 0 it is always the same.

        Args:
            conversations: One conversation per answer. Each is a list of chat messages, such as
                ``[{"role": "user", "content": prompt}]``.
            include_prompt: Return the prompt text in front of each answer. ``False`` returns the answers only.

        Returns:
            One answer per conversation, as text. With ``enable_thinking``, an answer starts with the model's reasoning,
            which ends with ``</think>``.

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner = HybridAISquaredPerRelationLearner(model_id="Qwen/Qwen3-0.6B", device="cpu", enable_thinking=False)
            learner.load()
            answers = learner.generate([[{"role": "user", "content": "Name two units of length."}]])
            print(answers[0])
        """
        if self.model is None or self.tokenizer is None:
            raise RuntimeError("Call load() first: it loads the language model.")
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
        """
        Split a model answer into its reasoning and its list of triples. Used by ``parse_response``.

        The reasoning is the text before the last ``</think>``, and the list is read from the text after it: as JSON,
        else as a Python list, else after repairs such as adding missing brackets or dropping a heading like
        ``**Final Answer:**``.

        Args:
            response: The model's answer.

        Returns:
            ``(reasoning, triples)``. ``triples`` is ``[]`` if the answer has no ``</think>``, if no list could be read,
            or if the answer is a JSON object or a number. A single triple is returned inside a list.
        """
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
                # The answer is a JSON object or a number, not a list: no triples.
                prediction = []
        return reasoning, prediction

    def _as_triples(self, prediction: Any) -> List[List[str]]:
        """
        Keep the rows of a parsed answer that have three items, with every item as a string. Used by ``clean_triples``
        and ``_predict``.

        Args:
            prediction: What ``parse_response`` returned.

        Returns:
            The ``[subject, relation, object]`` lists, or ``[]`` if ``prediction`` is not a list.
        """
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the triples in a model answer, before cleaning. Needs no ``load``: the model is not run.

        The answer should be the model's reasoning, ending with ``</think>``, then a JSON or Python list of
        ``[subject, relation, object]`` lists. Markdown code fences, text around the list and some mistakes in the list
        are handled. With ``enable_thinking`` off, an answer without ``</think>`` is read as a whole; with it on, such
        an answer (for example, one cut off by ``max_new_tokens`` while the model was reasoning) gives ``[]``.

        Args:
            response: The model's answer, as ``generate`` returns it.

        Returns:
            The list read from the answer, usually ``[subject, relation, object]`` lists, or ``[]`` if no list could be
            read. Rows that are not triples are removed later, by ``clean_triples``.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('<think>Agents.</think>[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        if not self.enable_thinking and "</think>" not in response:
            # Without reasoning the answer has no </think>; add it so the answer is not discarded.
            response = "</think>" + response
        return self._split_zero_shot_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove repeated triples, keeping the first of each, in order. Needs no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The triples without repeats.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_duplicate_triples([["a", "is-a", "b"], ["c", "is-a", "d"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b'], ['c', 'is-a', 'd']]
        """
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[List[str]], existing: List[Any]) -> List[List[str]]:
        """
        Remove the triples that the ontology already has. Needs no ``load``: the model is not run.

        Args:
            triples: Predicted ``[subject, relation, object]`` lists.
            existing: The record's seed triples (its ``initial_key`` field), as lists or tuples.

        Returns:
            The triples that are not in ``existing``. A triple must match exactly, case included, to be removed.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_seed_triples([["a", "is-a", "b"], ["c", "is-a", "d"]], existing=[("a", "is-a", "b")])
            [['c', 'is-a', 'd']]
        """
        # Compare as lists: seed triples may be tuples, while predicted triples are lists.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove triples whose subject and object are the same, and all triples with a relation in ``removed_relations``
        (by default ``is defined by``). Needs no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The remaining triples.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_self_relations([["a", "is-a", "a"], ["a", "is defined by", "b"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b']]
        """
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove a weaker relation when a stronger one links the same subject and object, as set in
        ``redundant_relations``: for example, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is there too. Needs no
        ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists. The list you pass is not changed.

        Returns:
            The triples without the weaker ones.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_redundant_relations([["a", "is-a", "b"], ["a", "type", "b"], ["a", "broader", "c"]])
            [['a', 'is-a', 'b'], ['a', 'broader', 'c']]
        """
        triples = list(triples)  # leave the caller's list as it is
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[List[str]]:
        """
        Clean predicted triples, as ``predict`` does. Needs no ``load``: the model is not run.

        First, rows that are not lists of three items are dropped, and every item becomes a string. Then the steps that
        are switched on run, in this order:

        1. ``remove_duplicate_triples`` (off by default): ``drop_duplicate_triples``.
        2. ``remove_seed_triples`` (on): ``drop_seed_triples``.
        3. ``remove_self_relations`` (off): ``drop_self_relations``.
        4. ``remove_redundant_relations`` (on): ``drop_redundant_relations``.

        Args:
            prediction: The triples read from an answer, as ``parse_response`` returns them.
            existing: The record's seed triples (its ``initial_key`` field), for step 2.

        Returns:
            The cleaned ``[subject, relation, object]`` lists.

        Example:
            >>> learner = HybridAISquaredPerRelationLearner("Qwen/Qwen3-0.6B")
            >>> predicted = [["dog", "is-a", "animal"], ["dog", "type", "animal"], ["cat", "is-a", "pet"]]
            >>> learner.clean_triples(predicted, existing=[["cat", "is-a", "pet"]])
            [['dog', 'is-a', 'animal']]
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

    def _finalise(self, sample: Dict[str, Any], cleaned: List[List[str]]) -> Dict[str, Any]:
        """
        Return a record's prediction in the form that ``predict`` returns. Used by ``_predict``.

        Args:
            sample: The test record.
            cleaned: Its cleaned triples.

        Returns:
            ``{"id": sample["id"], expansion_target: cleaned}``.
        """
        return {"id": sample["id"], self.expansion_target: cleaned}


class HybridAISquaredSFTLearner(PrimitiveOntologyLearner):
    """
    Ontology expansion with a fine-tuned model.

    ``fit`` fine-tunes a Qwen3 model on the training records: the model sees each training document with its terms,
    types and existing triples, and learns to answer with the triples to add. Only a small set of extra weights, a LoRA
    adapter, is trained and saved; the base model itself is not changed. ``predict`` then asks the fine-tuned model for
    the new triples of each test record and cleans its answer (the ``remove_...`` settings): by default, triples that
    the ontology already has are removed, and so is a weaker relation that a stronger one makes unnecessary. Ontology
    construction is not supported.

    The model runs on your own machine, with Hugging Face ``transformers``; no API is called. With ``device="cuda"``,
    the base model is loaded in 4-bit, which needs much less GPU memory (this is called QLoRA). With ``device="cpu"``,
    it is trained in full precision, which suits small models such as ``Qwen/Qwen3-0.6B`` only.

    How to use it:

    1. Create the learner with a base model.
    2. Call ``fit`` with the training records. It trains the adapter, saves it in ``output_dir/adapter`` and loads the
       model with it. If you already have an adapter, pass its folder as ``adapter_path`` and call ``load()`` instead;
       ``fit`` then trains nothing.
    3. Call ``predict`` with the test records.

    Records are dicts, as ``SyntheticDataPreprocessor`` makes them with ``task="ontology_expansion"``:

    * ``"id"``, and ``"context"``: the document, as ``"Title: ... \\n\\n Content: \\n..."``;
    * ``"terms"`` and ``"types"``: the entities that the new triples may use;
    * ``"initial-primitive-ontology-triples"`` (``initial_key``): the triples that the ontology already has, as
      ``[subject, relation, object]`` lists;
    * only in training records: ``"extended-primitive-ontology-triples"`` (``expansion_target``), the triples to add.

    ``predict`` returns one ``{"id": ..., "extended-primitive-ontology-triples": [...]}`` dict per test record, holding
    the new triples only.

    Example::

        learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
        learner.fit(train_data, task="ontology_expansion", ontologizer=False)  # trains, then loads the model
        predictions = learner.predict(test_data, task="ontology_expansion", ontologizer=False)

        # Later: reuse the saved adapter instead of training again
        learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B", device="cpu",
                                            adapter_path="./results/hybridaisquared/adapter")
        learner.load()
        predictions = learner.predict(test_data, task="ontology_expansion", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``fit(train_data, task="ontology_expansion", ontologizer=False)`` trains the adapter on the training records (they
      need their ``"extended-primitive-ontology-triples"``), saves it, and loads the base model with it. With an
      ``adapter_path``, it trains nothing.
    * ``load()`` loads the base model with the adapter in ``adapter_path``. Without an adapter it does nothing, because
      there is no fine-tuned model yet; ``fit`` loads the model itself once it has trained one.
    * ``predict`` and ``generate`` need the fine-tuned model: call ``fit``, or ``load`` with an ``adapter_path``.
    * ``build_messages``, ``build_prompt``, ``parse_response``, ``clean_triples``, the ``drop_...`` methods and
      ``get_config`` need neither: they only work on what you give them.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you.

    Each step of ``predict`` is also a public method: ``build_messages`` writes the chat messages, ``generate`` runs the
    model, ``parse_response`` reads the triples in the answer and ``clean_triples`` cleans them. ``get_config()``
    returns the current settings.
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
        remove_duplicate_triples: bool = False,
        remove_seed_triples: bool = True,
        remove_self_relations: bool = False,
        remove_redundant_relations: bool = True,
        redundant_relations: Optional[Dict[str, Sequence[str]]] = None,
        removed_relations: Sequence[str] = ("is defined by", "is-defined-by"),
        prompt_templates: Optional[Dict[str, str]] = None,
        expansion_target: str = "extended-primitive-ontology-triples",
        initial_key: str = "initial-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: The base model to fine-tune: a Hugging Face model name or a local folder. ``Qwen/Qwen3-0.6B`` can
                be trained on a CPU; larger Qwen3 models, such as ``Qwen/Qwen3-14B``, give better triples but need a
                GPU. With an ``adapter_path``, this must be the model that the adapter was trained on.
            device: ``"cuda"`` trains and runs the model on a GPU, loaded in 4-bit (4 bits per weight, about a quarter
                of the memory). ``"cpu"`` uses full precision, which suits small models only.
            adapter_path: Folder of an adapter that ``fit`` saved before. ``fit`` then trains nothing, and ``load``
                loads the base model with this adapter. ``None``: ``fit`` trains a new adapter.
            output_dir: Folder for the training checkpoints; the trained adapter is saved in ``output_dir/adapter``.
            eval_fraction: Share of the training records held out from training, to check the model while it trains (see
                ``early_stopping_patience``).
            max_new_tokens: Longest answer, in tokens (a token is a word or a part of a word), reasoning included.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            top_p: Only pick the next token from the most likely tokens that together have this probability. Used only
                with a ``temperature`` above 0.
            top_k: Only pick the next token from this many most likely tokens. Used only with a ``temperature`` above 0.
            enable_thinking: Let the model reason step by step before it answers (Qwen3 models). Takes much longer.
            lora_rank: Size of the adapter: a larger one can learn more, but trains slower and needs more memory.
            lora_alpha: How strongly the adapter changes the model's answers.
            lora_dropout: Share of the adapter's inputs set to 0 at random while training, which can help against
                learning the training records by heart. 0 sets none.
            lora_target_modules: Layers of the model that get adapter weights; the default names are Qwen3's attention
                and feed-forward layers.
            learning_rate: How big each training update is.
            num_train_epochs: How many times training goes through all training records.
            train_batch_size: Records per training step (and per evaluation step).
            gradient_accumulation_steps: Number of steps whose changes are added up before the model is updated; each
                update then learns from ``train_batch_size`` times this many records.
            warmup_steps: Number of first updates during which the learning rate grows from 0 to ``learning_rate``.
            weight_decay: Pulls the adapter's weights a little towards 0 at each update, which can help against learning
                the training records by heart.
            eval_interval_steps: Every this many updates, the model is checked on the held-out records and a checkpoint
                is saved.
            early_stopping_patience: Training stops when the error on the held-out records (their loss) has not gone
                down this many checks in a row. The best checkpoint is kept.
            max_train_sequence_length: Training conversations (prompt and answer) longer than this many tokens are cut.
            eval_split_seed: Random seed for choosing the held-out records; the same seed holds out the same records.
            training_seed: Random seed of the training, so that a run can be repeated.
            remove_duplicate_triples: Keep only the first of repeated triples.
            remove_seed_triples: Remove the triples that the ontology already has (``initial_key``), so that only new
                triples are returned.
            remove_self_relations: Remove triples whose subject and object are the same, such as ``[A, is-a, A]``, and
                all triples with a relation in ``removed_relations``.
            remove_redundant_relations: Remove a weaker relation when a stronger one links the same subject and object,
                as set in ``redundant_relations``.
            redundant_relations: For each relation, the relations that it makes unnecessary between the same subject and
                object. For example, with ``{"is-a": ["type"]}``, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is
                there too. ``None``: ``is-a`` removes ``is defined by``, ``type``, ``equivalent class`` and ``broader``
                (also spelled with hyphens), and ``instance-of`` removes ``broader``.
            removed_relations: Relations that ``remove_self_relations`` removes everywhere.
            prompt_templates: Prompts to replace, by name: ``"finetune_system"`` (the instructions) and
                ``"finetune_input"`` (the record; it can use ``{terms}``, ``{types}``, ``{existing_triples}``,
                ``{title}`` and ``{content}``). ``learner.prompt_templates`` shows the default ones. Training and
                prediction must use the same prompts. Write literal braces as ``{{`` and ``}}``.
            expansion_target: Record field that holds the triples to add: in the training records, and in the
                predictions.
            initial_key: Record field that holds the triples that the ontology already has.

        Raises:
            ValueError: If ``prompt_templates`` has a name other than ``"finetune_system"`` and ``"finetune_input"``, or
                if a prompt uses an unknown placeholder or has an unmatched brace.
        """
        super().__init__()
        self.model_id = model_id
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.enable_thinking = enable_thinking
        self.load_in_4bit = device.startswith("cuda")  # 4-bit on a GPU (QLoRA), full precision on a CPU
        self.remove_duplicate_triples = remove_duplicate_triples
        self.remove_seed_triples = remove_seed_triples
        self.remove_self_relations = remove_self_relations
        self.remove_redundant_relations = remove_redundant_relations
        if redundant_relations is None:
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
        """
        Check that a prompt template uses only the placeholders that ``build_prompt`` can fill. Used by ``__init__``.

        Args:
            name: Name of the prompt, for the error message.
            template: The prompt text.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the template has an unknown placeholder, or a brace that is not part of a placeholder
                (literal braces are written as ``{{`` and ``}}``).
        """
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
        """
        Set ``prompt_templates``: the default prompts, each replaced by the user's prompt of the same name. Used by
        ``__init__``.

        Args:
            prompt_templates: The user's prompts by name, or ``None`` to keep the default prompts.
            defaults: The learner's default prompts by name.
            allow_new: Also accept names that are not in ``defaults``; the per-relation learner uses this for new
                relation categories.

        Raises:
            ValueError: If a name is not one of the default prompts and ``allow_new`` is ``False``, or if a prompt is
                not a valid template (see ``_check_template``).
        """
        unknown = sorted(set(prompt_templates or {}) - set(defaults))
        if unknown and not allow_new:
            raise ValueError(f"Unknown prompt templates {unknown}; {type(self).__name__} uses {sorted(defaults)}.")
        self.prompt_templates = dict(defaults)
        for name, text in (prompt_templates or {}).items():
            self.prompt_templates[name] = self._check_template(name, text)

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        Returns:
            A dict with each ``__init__`` argument and its current value.

        Example::

            config = learner.get_config()
            print(config["temperature"])  # 0.6
            same_learner = HybridAISquaredSFTLearner(**config)  # a learner with the same settings
        """
        config = {}
        for name in inspect.signature(type(self).__init__).parameters:
            if name != "self":
                value = getattr(self, name)
                config[name] = str(value) if isinstance(value, Path) else copy.deepcopy(value)
        return config

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Load the base model with the fine-tuned adapter in ``adapter_path``.

        Without an adapter (no ``adapter_path`` given, and no ``fit`` yet) it does nothing, because there is no
        fine-tuned model to load yet: ``fit`` trains the adapter and then loads the model itself. ``LearnerPipeline``
        calls ``load`` before ``fit``, so this is the usual case there.

        Args:
            model_id: A base model to use instead of ``model_id``; it must be the model that the adapter was trained on.
                ``None`` keeps ``model_id``.
            **kwargs: Not used; accepted so that every learner's ``load`` can be called the same way.

        Example::

            learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B", device="cpu",
                                                adapter_path="./results/hybridaisquared/adapter")
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        if self.adapter_path is None:
            return
        self.tokenizer, self.model = self._load_causal_lm(self.model_id, adapter_path=self.adapter_path)
        self._loaded_model_id = self.model_id

    def _load_causal_lm(self, model_id: str, adapter_path: Optional[Path] = None) -> Tuple[Any, Any]:
        """
        Load a tokenizer and the base model, with a LoRA adapter on top if one is given. Used by ``load``.

        With ``device="cpu"``, the model is loaded in full precision. On a GPU, it is stored with 4 bits per weight and
        computes in 16-bit (bfloat16 where the GPU supports it, else float16), as in training.

        Args:
            model_id: The base model: a Hugging Face model name or a local folder.
            adapter_path: Folder of a trained adapter. ``None`` loads the base model only.

        Returns:
            ``(tokenizer, model)``, with the model ready for generating (evaluation mode).
        """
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
            model = PeftModel.from_pretrained(model, str(adapter_path))
        if self.device == "cpu":
            model = model.to("cpu")
        model.eval()
        return tokenizer, model

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Not supported: this learner adds triples to an existing ontology, but does not build one from text alone.

        ``fit`` and ``predict`` call this method when ``task="ontology_construction"``.

        Args:
            data: The records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(
            f"{type(self).__name__} supports ontology expansion only: it adds triples to an existing ontology."
        )

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_expansion"``.

        Training records (``test=False``) are used to fine-tune the model, with ``_fit``. Test records are predicted
        with ``_predict``, which needs the fine-tuned model.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., expansion_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples)
        self._fit(samples)
        return None

    def _fit(self, data: List[Dict[str, Any]]) -> None:
        """
        Fine-tune a LoRA adapter on the training records, save it and load the model with it. Used by ``fit``.

        A share of the records (``eval_fraction``) is held out to check the model while it trains. The adapter is saved
        in ``output_dir/adapter``, which becomes ``adapter_path``. If ``adapter_path`` was given to ``__init__``,
        nothing is trained.

        Args:
            data: The training records, each with the triples to add (``expansion_target``).

        Raises:
            KeyError: If a record has no ``expansion_target`` field.
            ValueError: If there are fewer than two records.
        """
        if self._existing_adapter:
            return
        for sample in data:
            if self.expansion_target not in sample:
                raise KeyError(f"A training record has no '{self.expansion_target}' field: fine-tuning needs "
                               "the triples to add.")
        if len(data) < 2:
            raise ValueError("Fine-tuning needs at least two training records: some are held out to check the "
                             "model while it trains (eval_fraction).")

        train_rows, eval_rows = train_test_split(
            data, test_size=self.eval_fraction, shuffle=True, random_state=self.eval_split_seed
        )
        self.adapter_path = self.output_dir / "adapter"
        self._train(train_rows, eval_rows, self.adapter_path)
        self.load()

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Predict the new triples of each record with the fine-tuned model. Used by ``predict``; needs ``fit``, or
        ``load`` with an ``adapter_path``.

        For each record: ``build_messages``, ``generate`` (with the prompt in front of the answer), ``parse_response``
        and ``clean_triples``.

        Args:
            data: The test records.

        Returns:
            One ``{"id": ..., expansion_target: [...]}`` dict per record, in the same order.
        """
        conversations = [self.build_messages(sample) for sample in data]
        responses = self.generate(conversations, include_prompt=True)
        return [
            self._finalise(
                sample, self.clean_triples(self.parse_response(response), sample.get(self.initial_key, []))
            )
            for sample, response in zip(data, responses)
        ]

    def _title_and_content(self, context: str) -> Tuple[str, str]:
        """
        Split a record's ``"context"`` into its title and its text. Used by ``_prompt_values``.

        The context is expected as ``"Title: ... \\n\\n Content: \\n..."``, as ``SyntheticDataPreprocessor`` writes it.

        Args:
            context: The record's context.

        Returns:
            ``(title, content)``. If the context has no blank line, the title is ``""`` and the content is the whole
            context.
        """
        if "\n\n" not in context:
            return "", context.strip()
        title, content = context.split("\n\n", 1)
        title = title.replace("Title: ", "").strip()
        content = content.replace(" Content: \n", "").strip()
        return title, content

    def _prompt_values(self, sample: Dict[str, Any], existing_triples: Any = None) -> Dict[str, Any]:
        """
        Return the value of each placeholder for a record. Used by ``build_prompt`` and ``_check_template``: its keys
        are the placeholders that a prompt may use.

        Args:
            sample: A record.
            existing_triples: The value for ``{existing_triples}``. ``None`` uses the record's seed triples
                (``initial_key``).

        Returns:
            A dict with ``"terms"``, ``"types"``, ``"existing_triples"``, ``"title"`` and ``"content"``. A field that
            the record does not have gives an empty list.

        Raises:
            KeyError: If the record has no ``"context"``.
        """
        title, content = self._title_and_content(sample["context"])
        return {
            "terms": sample.get("terms", []),
            "types": sample.get("types", []),
            "existing_triples": existing_triples if existing_triples is not None else sample.get(self.initial_key, []),
            "title": title,
            "content": content,
        }

    def build_prompt(self, sample: Dict[str, Any], template_name: str, existing_triples: Any = None) -> str:
        """
        Fill a prompt template with a record's terms, types, triples, title and text. Needs no ``fit`` and no ``load``:
        the model is not run.

        ``build_messages`` uses it for the user message (``"finetune_input"``); you rarely need it directly.

        Args:
            sample: A record, with ``"context"`` and usually ``"terms"``, ``"types"`` and the seed triples
                (``initial_key``).
            template_name: Name of the prompt in ``prompt_templates``: ``"finetune_input"`` (``"finetune_system"`` has
                no placeholders).
            existing_triples: Triples for the ``{existing_triples}`` placeholder. ``None`` uses the record's seed
                triples.

        Returns:
            The filled-in prompt.

        Raises:
            KeyError: If there is no prompt called ``template_name``.

        Example::

            learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B")
            record = {
                "id": "r1",
                "context": "Title: Units \\n\\n Content: \\nThe metre is a unit of length.",
                "terms": ["metre"],
                "types": ["unit of length", "unit"],
                "initial-primitive-ontology-triples": [["unit of length", "is-a", "unit"]],
            }
            print(learner.build_prompt(record, "finetune_input"))
        """
        if template_name not in self.prompt_templates:
            raise KeyError(f"No prompt called {template_name!r}; the prompts are {sorted(self.prompt_templates)}.")
        return self.prompt_templates[template_name].format(**self._prompt_values(sample, existing_triples))

    def build_messages(self, sample: Dict[str, Any], with_target: bool = False) -> List[Dict[str, str]]:
        """
        Return the chat messages for a record: the instructions (``"finetune_system"``) as the system message, and the
        record (``"finetune_input"``) as the user message. Needs no ``fit`` and no ``load``: the model is not run.

        Args:
            sample: A record, with ``"context"`` and usually ``"terms"``, ``"types"`` and the seed triples
                (``initial_key``).
            with_target: Also add the record's triples to add (its ``expansion_target`` field), as JSON, as the model's
                answer. ``fit`` trains on these full conversations; ``predict`` sends them without the answer.

        Returns:
            A list of ``{"role": ..., "content": ...}`` dicts: system, user and, with ``with_target``, assistant.

        Raises:
            KeyError: If ``with_target`` is ``True`` and the record has no ``expansion_target`` field.

        Example::

            learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B")
            record = {
                "id": "r1",
                "context": "Title: Units \\n\\n Content: \\nThe metre is a unit of length.",
                "terms": ["metre"],
                "types": ["unit of length", "unit"],
                "initial-primitive-ontology-triples": [["unit of length", "is-a", "unit"]],
            }
            messages = learner.build_messages(record)
            print(messages[1]["content"])  # the record's terms, types, triples, title and text
        """
        messages = [
            {"role": "system", "content": self.prompt_templates["finetune_system"]},
            {"role": "user", "content": self.build_prompt(sample, "finetune_input")},
        ]
        if with_target:
            messages.append({"role": "assistant", "content": json.dumps(sample[self.expansion_target], indent=4)})
        return messages

    def _chat_prompt(self, messages: List[Dict[str, str]]) -> str:
        """
        Turn chat messages into the prompt text, with the model's chat template. Used by ``generate``; needs the
        tokenizer that ``load`` loads.

        The text ends where the model's answer starts. ``enable_thinking`` switches the reasoning of Qwen3 models on or
        off; for a model whose chat template has no such switch, it is left out.

        Args:
            messages: Chat messages, such as ``[{"role": "user", "content": prompt}]``.

        Returns:
            The prompt text.
        """
        kwargs = {"tokenize": False, "add_generation_prompt": True}
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=self.enable_thinking, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def generate(self, conversations: List[List[Dict[str, str]]], include_prompt: bool = False) -> List[str]:
        """
        Run the fine-tuned model on chat conversations and return the decoded text.

        Call ``fit`` first (it trains the adapter and loads the model), or give an ``adapter_path`` and call ``load``.

        The conversations run one after the other, with a progress bar. With ``temperature`` above 0, the answer is
        sampled (``top_p`` and ``top_k`` also apply), so it can differ from run to run; with 0 it is always the same.

        Args:
            conversations: One conversation per answer, such as the ones from ``build_messages``.
            include_prompt: Return the prompt text in front of each answer. ``predict`` uses ``True``, because
                ``parse_response`` finds the answer after the last ``assistant`` line of the text.

        Returns:
            One text per conversation.

        Raises:
            RuntimeError: If there is no fine-tuned model yet.

        Example::

            learner = HybridAISquaredSFTLearner(model_id="Qwen/Qwen3-0.6B", device="cpu")
            learner.fit(train_data, task="ontology_expansion", ontologizer=False)
            text = learner.generate([learner.build_messages(test_data[0])], include_prompt=True)[0]
            print(learner.parse_response(text))
        """
        if self.model is None or self.tokenizer is None:
            raise RuntimeError("No fine-tuned model yet: call fit() to train one, or pass adapter_path= and "
                               "call load().")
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
        """
        Split the fine-tuned model's output into the text before the answer and the list of triples. Used by
        ``parse_response``.

        The answer is the text after the last ``assistant`` line, and the list starts at its first ``[``. One extra pair
        of brackets around the list is removed, and rows that do not have three items are dropped.

        Args:
            response: The decoded prompt and answer.

        Returns:
            ``(text_before, triples)``: the prompt and any reasoning, without ``<think>`` tags, and the triples.
            ``triples`` is ``[]`` if the answer has no list that can be read.
        """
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

    def _as_triples(self, prediction: Any) -> List[List[str]]:
        """
        Keep the rows of a parsed answer that have three items, with every item as a string. Used by ``clean_triples``
        and ``_predict``.

        Args:
            prediction: What ``parse_response`` returned.

        Returns:
            The ``[subject, relation, object]`` lists, or ``[]`` if ``prediction`` is not a list.
        """
        if not isinstance(prediction, (list, tuple)):
            return []
        return [[str(item) for item in row] for row in prediction
                if isinstance(row, (list, tuple)) and len(row) == 3]

    def parse_response(self, response: str) -> Any:
        """
        Read the triples in the fine-tuned model's output, before cleaning. Needs no ``fit`` and no ``load``: the model
        is not run.

        The output is the prompt followed by the answer, as ``generate(..., include_prompt=True)`` returns them. The
        answer is the text after the last ``assistant`` line, and the list of triples starts at its first ``[``. Rows
        that do not have three items are dropped.

        Args:
            response: The decoded prompt and answer.

        Returns:
            The ``[subject, relation, object]`` lists, or ``[]`` if no list could be read.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.parse_response('user\\n...\\nassistant\\n[["person", "is-a", "agent"]]')
            [['person', 'is-a', 'agent']]
        """
        return self._split_finetuned_answer(response)[1]

    def drop_duplicate_triples(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove repeated triples, keeping the first of each, in order. Needs no ``fit`` and no ``load``: the model is not
        run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The triples without repeats.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_duplicate_triples([["a", "is-a", "b"], ["c", "is-a", "d"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b'], ['c', 'is-a', 'd']]
        """
        unique, seen = [], set()
        for triple in triples:
            if tuple(triple) not in seen:
                seen.add(tuple(triple))
                unique.append(triple)
        return unique

    def drop_seed_triples(self, triples: List[List[str]], existing: List[Any]) -> List[List[str]]:
        """
        Remove the triples that the ontology already has. Needs no ``fit`` and no ``load``: the model is not run.

        Args:
            triples: Predicted ``[subject, relation, object]`` lists.
            existing: The record's seed triples (its ``initial_key`` field), as lists or tuples.

        Returns:
            The triples that are not in ``existing``. A triple must match exactly, case included, to be removed.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_seed_triples([["a", "is-a", "b"], ["c", "is-a", "d"]], existing=[("a", "is-a", "b")])
            [['c', 'is-a', 'd']]
        """
        # Compare as lists: seed triples may be tuples, while predicted triples are lists.
        existing = [list(t) if isinstance(t, tuple) else t for t in existing]
        return [t for t in triples if t not in existing]

    def drop_self_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove triples whose subject and object are the same, and all triples with a relation in ``removed_relations``
        (by default ``is defined by``). Needs no ``fit`` and no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists.

        Returns:
            The remaining triples.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_self_relations([["a", "is-a", "a"], ["a", "is defined by", "b"], ["a", "is-a", "b"]])
            [['a', 'is-a', 'b']]
        """
        return [t for t in triples if t[1] not in self.removed_relations and t[0] != t[-1]]

    def drop_redundant_relations(self, triples: List[List[str]]) -> List[List[str]]:
        """
        Remove a weaker relation when a stronger one links the same subject and object, as set in
        ``redundant_relations``: for example, ``[A, type, B]`` is removed when ``[A, is-a, B]`` is there too. Needs no
        ``fit`` and no ``load``: the model is not run.

        Args:
            triples: ``[subject, relation, object]`` lists. The list you pass is not changed.

        Returns:
            The triples without the weaker ones.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> learner.drop_redundant_relations([["a", "is-a", "b"], ["a", "type", "b"], ["a", "broader", "c"]])
            [['a', 'is-a', 'b'], ['a', 'broader', 'c']]
        """
        triples = list(triples)  # leave the caller's list as it is
        # Loop over a copy: removing from the list being looped over would skip the next triple.
        for subj, reln, obj in list(triples):
            for drop_relation in self.redundant_relations.get(reln, []):
                if subj == obj and reln in ["is defined by", "is-defined-by"]:
                    continue
                if [subj, drop_relation, obj] in triples:
                    triples.remove([subj, drop_relation, obj])
        return triples

    def clean_triples(self, prediction: Any, existing: List[Any]) -> List[List[str]]:
        """
        Clean predicted triples, as ``predict`` does. Needs no ``fit`` and no ``load``: the model is not run.

        First, rows that are not lists of three items are dropped, and every item becomes a string. Then the steps that
        are switched on run, in this order:

        1. ``remove_duplicate_triples`` (off by default): ``drop_duplicate_triples``.
        2. ``remove_seed_triples`` (on): ``drop_seed_triples``.
        3. ``remove_self_relations`` (off): ``drop_self_relations``.
        4. ``remove_redundant_relations`` (on): ``drop_redundant_relations``.

        Args:
            prediction: The triples read from an answer, as ``parse_response`` returns them.
            existing: The record's seed triples (its ``initial_key`` field), for step 2.

        Returns:
            The cleaned ``[subject, relation, object]`` lists.

        Example:
            >>> learner = HybridAISquaredSFTLearner("Qwen/Qwen3-0.6B")
            >>> predicted = [["dog", "is-a", "animal"], ["dog", "type", "animal"], ["cat", "is-a", "pet"]]
            >>> learner.clean_triples(predicted, existing=[["cat", "is-a", "pet"]])
            [['dog', 'is-a', 'animal']]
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

    def _finalise(self, sample: Dict[str, Any], cleaned: List[List[str]]) -> Dict[str, Any]:
        """
        Return a record's prediction in the form that ``predict`` returns. Used by ``_predict``.

        Args:
            sample: The test record.
            cleaned: Its cleaned triples.

        Returns:
            ``{"id": sample["id"], expansion_target: cleaned}``.
        """
        return {"id": sample["id"], self.expansion_target: cleaned}

    def _to_dataset(self, tokenizer: Any, rows: List[Dict[str, Any]]) -> Any:
        """
        Turn training records into tokenized training examples. Used by ``_train``.

        Each record becomes its full chat from ``build_messages(..., with_target=True)``: the instructions, the record
        and the expected answer. A chat longer than ``max_train_sequence_length`` tokens is cut.

        Args:
            tokenizer: The base model's tokenizer.
            rows: Training records.

        Returns:
            A Hugging Face ``Dataset`` with ``"input_ids"`` and ``"attention_mask"``.
        """
        texts = [
            tokenizer.apply_chat_template(self.build_messages(row, with_target=True), tokenize=False)
            for row in rows
        ]
        encoded = tokenizer(texts, truncation=True, max_length=self.max_train_sequence_length)
        return Dataset.from_dict({"input_ids": encoded["input_ids"], "attention_mask": encoded["attention_mask"]})

    def _train(self, train_rows: List[Dict[str, Any]], eval_rows: List[Dict[str, Any]], adapter_dir: Path) -> None:
        """
        Fine-tune a LoRA adapter on the base model and save it. Used by ``_fit``.

        On a GPU, the base model is stored in 4-bit and trained in 16-bit (QLoRA); on a CPU, it is trained in full
        precision. The model is checked on ``eval_rows`` every ``eval_interval_steps`` updates. Training stops early
        when the error on them (the loss) stops going down (``early_stopping_patience``), and the best checkpoint is
        kept. Afterwards the training model is removed from memory, to make room for the model that ``load`` loads.

        Args:
            train_rows: Records to train on.
            eval_rows: Held-out records to check the model on.
            adapter_dir: Folder to save the adapter and the tokenizer in.
        """
        set_seed(self.training_seed)
        on_cuda = self.device.startswith("cuda")
        tokenizer = AutoTokenizer.from_pretrained(self.model_id, trust_remote_code=True)
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token
        if on_cuda:
            # The base model in 4-bit (NF4), with LoRA on top (QLoRA).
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
        del trainer, model
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()