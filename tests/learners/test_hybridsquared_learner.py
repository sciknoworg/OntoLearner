import doctest
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch
from unittest.mock import patch

from ontolearner.learner.primitive import (
    HybridAISquaredPerRelationLearner,
    HybridAISquaredSFTLearner,
    HybridAISquaredZSLearner,
)
from ontolearner.learner.primitive import hybridsquared

MODULE = "ontolearner.learner.primitive.hybridsquared"
TARGET = "extended-primitive-ontology-triples"
INITIAL = "initial-primitive-ontology-triples"
ALL_CLASSES = [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner, HybridAISquaredSFTLearner]
SPECIAL_TOKENS = ("<|im_start|>", "<|im_end|>")
SUBJECTS = ["kilogram", "metre", "second", "cheddar", "apple", "oak"]
PARENTS = ["mass unit", "length unit", "time unit", "cheese", "fruit", "tree"]


def make_record(index, with_answers=True):
    """One expansion record; ``index`` picks its subject and parent."""
    subject, parent = SUBJECTS[index % len(SUBJECTS)], PARENTS[index % len(PARENTS)]
    record = {"id": f"doc-{index}", "context": f"Title: Note {index}\n\n Content: \nThe {subject} is a {parent}.",
              "terms": [subject], "types": [parent, "thing"], INITIAL: [[parent, "is-a", "thing"]]}
    if with_answers:
        record[TARGET] = [[subject, "is-a", parent]]
    return record


class FakeBatch(dict):
    """What a tokenizer returns with ``return_tensors="pt"``."""

    def to(self, device):
        return self


class FakeTokenizer:
    """A tokenizer with one token per character and Qwen's chat layout."""

    def __init__(self, chat_switch=True):
        self.pad_token = None
        self.eos_token = "<|im_end|>"
        self.pad_token_id = 0
        self.chat_switch = chat_switch
        self.saved_to = []

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False, **kwargs):
        if "enable_thinking" in kwargs and not self.chat_switch:
            raise TypeError("apply_chat_template() got an unexpected keyword argument 'enable_thinking'")
        text = "".join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>\n" for m in messages)
        return text + ("<|im_start|>assistant\n" if add_generation_prompt else "")

    def __call__(self, texts, return_tensors=None, truncation=False, max_length=None):
        ids = [[ord(c) for c in text][:max_length if truncation else None] for text in texts]
        if return_tensors == "pt":
            return FakeBatch(input_ids=torch.tensor(ids), attention_mask=torch.ones(len(ids), len(ids[0])))
        return {"input_ids": ids, "attention_mask": [[1] * len(row) for row in ids]}

    def decode(self, ids, skip_special_tokens=False):
        text = "".join(chr(int(i)) for i in ids)
        for token in SPECIAL_TOKENS if skip_special_tokens else ():
            text = text.replace(token, "")
        return text

    def save_pretrained(self, path):
        self.saved_to.append(path)


class FakeModel:
    """A causal language model whose answer comes from ``answer(prompt)``; it records each generate call."""

    def __init__(self):
        self.device = "cpu"
        self.answer = lambda prompt: '<think>Units.</think>[["kilogram", "is-a", "mass unit"]]'
        self.prompts = []
        self.settings = []

    def to(self, device):
        return self

    def eval(self):
        return self

    def generate(self, input_ids, attention_mask=None, **settings):
        prompt = "".join(chr(int(i)) for i in input_ids[0])
        self.prompts.append(prompt)
        self.settings.append(settings)
        answer = torch.tensor([[ord(c) for c in self.answer(prompt)]], dtype=input_ids.dtype)
        return torch.cat([input_ids, answer], dim=1)


@pytest.fixture
def mock_hf():
    """Patch the Hugging Face loaders: every model is one FakeModel; tokenizers are FakeTokenizers."""
    with patch(f"{MODULE}.AutoTokenizer") as auto_tokenizer, \
            patch(f"{MODULE}.AutoModelForCausalLM") as auto_model, \
            patch(f"{MODULE}.PeftModel") as peft_model, \
            patch(f"{MODULE}.BitsAndBytesConfig") as quantization:
        hf = SimpleNamespace(model=FakeModel(), tokenizers=[], chat_switch=True, auto_tokenizer=auto_tokenizer,
                             auto_model=auto_model, peft_model=peft_model, quantization=quantization)

        def new_tokenizer(model_id, **kwargs):
            hf.tokenizers.append(FakeTokenizer(hf.chat_switch))
            return hf.tokenizers[-1]

        auto_tokenizer.from_pretrained.side_effect = new_tokenizer
        auto_model.from_pretrained.side_effect = lambda model_id, **kwargs: hf.model
        peft_model.from_pretrained.side_effect = lambda model, path: model
        yield hf


@pytest.fixture
def mock_gpu():
    """Pretend that a GPU is there, without bfloat16."""
    with patch(f"{MODULE}.torch.cuda.is_available", return_value=True), \
            patch(f"{MODULE}.torch.cuda.is_bf16_supported", return_value=False), \
            patch(f"{MODULE}.torch.cuda.empty_cache") as empty_cache:
        yield empty_cache


@pytest.fixture
def mock_training():
    """Patch the training classes: the trainer and its arguments are MagicMocks."""
    with patch(f"{MODULE}.Trainer") as trainer, patch(f"{MODULE}.TrainingArguments") as arguments, \
            patch(f"{MODULE}.get_peft_model", side_effect=lambda model, config: model) as get_peft_model, \
            patch(f"{MODULE}.prepare_model_for_kbit_training", side_effect=lambda model, **kw: model) as prepare, \
            patch(f"{MODULE}.DataCollatorForLanguageModeling"), patch(f"{MODULE}.set_seed") as set_seed:
        yield SimpleNamespace(trainer=trainer, arguments=arguments, get_peft_model=get_peft_model, prepare=prepare,
                              set_seed=set_seed)


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_cleaning_steps(cls):
    """Each cleaning step removes its kind of triple, without load."""
    learner = cls("tiny-model")
    assert learner.drop_duplicate_triples([["a", "is-a", "b"], ["c", "is-a", "d"], ["a", "is-a", "b"]]) == [
        ["a", "is-a", "b"], ["c", "is-a", "d"]]
    assert learner.drop_seed_triples([["a", "is-a", "b"], ["c", "is-a", "d"]], existing=[("a", "is-a", "b")]) == [
        ["c", "is-a", "d"]]
    assert learner.drop_self_relations([["a", "is-a", "a"], ["a", "is defined by", "b"], ["a", "is-a", "b"]]) == [
        ["a", "is-a", "b"]]
    assert learner.drop_redundant_relations([["a", "is-a", "b"], ["a", "type", "b"], ["a", "broader", "c"]]) == [
        ["a", "is-a", "b"], ["a", "broader", "c"]]


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_clean_triples_follows_the_settings(cls):
    """clean_triples runs the steps that are switched on, keeps three-item rows and leaves its input as it is."""
    learner = cls("tiny-model", remove_duplicate_triples=True, remove_seed_triples=False, remove_self_relations=True,
                  redundant_relations={"is defined by": ["type"], "is-a": ["see also"]},
                  removed_relations=["comment"])
    predicted = [["dog", "is-a", "animal"], ["dog", "is-a", "animal"], ["dog", "see also", "animal"],
                 ["dog", "comment", "x"], ["cat", "is-a", "cat"], ["a", 1, 2], ["too", "short"], "text"]
    before = json.dumps(predicted)
    assert learner.clean_triples(predicted, existing=[["dog", "is-a", "animal"]]) == [
        ["dog", "is-a", "animal"], ["a", "1", "2"]]
    assert json.dumps(predicted) == before
    assert learner.clean_triples("not a list", existing=[]) == []
    assert learner.drop_redundant_relations([["a", "is defined by", "a"], ["a", "type", "a"]]) == [
        ["a", "is defined by", "a"], ["a", "type", "a"]]


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_clean_triples_defaults(cls):
    """By default the seed triples and the weaker relations are removed."""
    learner = cls("tiny-model")
    predicted = [["dog", "is-a", "animal"], ["dog", "type", "animal"], ["cat", "is-a", "pet"], ["dog", "is-a", "dog"]]
    assert learner.clean_triples(predicted, existing=[["cat", "is-a", "pet"]]) == [
        ["dog", "is-a", "animal"], ["dog", "is-a", "dog"]]


@pytest.mark.parametrize("cls", [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner])
@pytest.mark.parametrize("response, expected", [
    ('<think>Agents.</think>[["person", "is-a", "agent"]]', [["person", "is-a", "agent"]]),
    ('<think>x</think>\n```\n[["a", "is-a", "b"], ["c", "is-a", "d"]]\n```', [["a", "is-a", "b"],
                                                                           ["c", "is-a", "d"]]),
    ("<think>x</think>[['a', 'is-a', 'b']]", [["a", "is-a", "b"]]),
    ('<think>x</think>["a", "is-a", "b"]', [["a", "is-a", "b"]]),
    ('<think>x</think>[["a", "is-a", "b"], ["c", "is-a", "d"],]', [["a", "is-a", "b"], ["c", "is-a", "d"]]),
    ('<think>x</think>["a", "is-a", "b"], ["c", "is-a", "d"]', [["a", "is-a", "b"], ["c", "is-a", "d"]]),
    ('<think>x</think>**Final Answer:** [["a", "is-a", "b"]]', [["a", "is-a", "b"]]),
    ("<think>x</think>The list is empty.", []),
    ("<think>x</think>[[]", []),
    ('<think>x</think>{"a": 1}', []),
    ("<think>x</think>42", []),
    ("<think>x</think>no list at all", []),
    ("I was still thinking when the answer was cut", []),
])
def test_parse_response_reads_the_answer_after_thinking(cls, response, expected):
    """The list after </think> is read as JSON, as Python or after repairs; without </think> there is none."""
    assert cls("tiny-model").parse_response(response) == expected


@pytest.mark.parametrize("cls", [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner])
def test_parse_response_without_thinking_keeps_the_answer(cls):
    """With enable_thinking off, an answer without </think> is read as a whole."""
    assert cls("tiny-model", enable_thinking=False).parse_response('[["person", "is-a", "agent"]]') == [
        ["person", "is-a", "agent"]]


@pytest.mark.parametrize("response, expected", [
    ('user\n...\nassistant\n[["person", "is-a", "agent"]]', [["person", "is-a", "agent"]]),
    ('system\nx\nassistant\n<think></think>\n```\n[[["a", "is-a", "b"], ["c", "d"]]]\n```', [["a", "is-a", "b"]]),
    ('user\nx\nassistant\n[[\\"a\\", \\"is-a\\", \\"b\\"]]', [["a", "is-a", "b"]]),
    ("user\nx\nassistant\nno list", []),
    ("user\nx\nassistant\n[broken", []),
    ("no assistant turn", []),
])
def test_sft_parse_response_reads_the_assistant_turn(response, expected):
    """The fine-tuned answer is the list after the last assistant line."""
    assert HybridAISquaredSFTLearner("tiny-model").parse_response(response) == expected


def test_build_prompt_fills_the_record():
    """build_prompt fills terms, types, triples, title and text; a context without a blank line is all text."""
    learner = HybridAISquaredZSLearner("tiny-model", prompt_templates={
        "direct_predict": "{title}|{content}|{terms}|{types}|{existing_triples}"})
    record = make_record(0)
    assert learner.build_prompt(record, "direct_predict") == (
        "Note 0|The kilogram is a mass unit.|['kilogram']|['mass unit', 'thing']|[['mass unit', 'is-a', 'thing']]")
    assert learner.build_prompt({"context": "Just text."}, "direct_predict", existing_triples=[]) == (
        "|Just text.|[]|[]|[]")
    assert "kilogram" in HybridAISquaredZSLearner("tiny-model").build_prompt(record, "direct_predict")
    for cls in ALL_CLASSES:
        with pytest.raises(KeyError, match="no_such_prompt"):
            cls("tiny-model").build_prompt(record, "no_such_prompt")


@pytest.mark.parametrize("cls, settings, message", [
    (HybridAISquaredZSLearner, {"prompt_templates": {"other_prompt": "x"}}, "Unknown prompt templates"),
    (HybridAISquaredSFTLearner, {"prompt_templates": {"other_prompt": "x"}}, "Unknown prompt templates"),
    (HybridAISquaredZSLearner, {"prompt_templates": {"direct_predict": "{not_a_placeholder}"}}, "unknown placeholders"),
    (HybridAISquaredSFTLearner, {"prompt_templates": {"finetune_input": "{terms"}}, "not a valid template"),
    (HybridAISquaredPerRelationLearner, {"prompt_templates": {"per_relation_is-a": "{x}"}}, "unknown placeholders"),
    (HybridAISquaredPerRelationLearner, {"prompt_templates": {"per_relation_is-a": "}"}}, "not a valid template"),
    (HybridAISquaredZSLearner, {"prompt_templates": {"direct_predict": "{"}}, "not a valid template"),
    (HybridAISquaredSFTLearner, {"prompt_templates": {"finetune_input": "{x}"}}, "unknown placeholders"),
    (HybridAISquaredPerRelationLearner, {"relation_categories": 5}, "must be 3, 7 or a list"),
    (HybridAISquaredPerRelationLearner, {"relation_categories": 7, "chain_prompts": True}, "three-category"),
    (HybridAISquaredPerRelationLearner, {"relation_categories": ["part_of"]}, "No prompt template"),
])
def test_settings_are_checked(cls, settings, message):
    """Unknown prompts, placeholders and categories are refused when the learner is created."""
    with pytest.raises(ValueError, match=message):
        cls("tiny-model", **settings)


def test_per_relation_categories_and_token_limits():
    """3 or 7 categories, or a list with its own prompts; the token limit depends on chain_prompts."""
    assert HybridAISquaredPerRelationLearner("m").category_names == ["is-a", "instance-of", "rest_all"]
    assert len(HybridAISquaredPerRelationLearner("m", relation_categories=7).category_names) == 7
    assert HybridAISquaredPerRelationLearner("m").max_new_tokens == 20000
    assert HybridAISquaredPerRelationLearner("m", chain_prompts=True).max_new_tokens == 25000
    custom = HybridAISquaredPerRelationLearner("m", relation_categories=["part_of"],
                                               prompt_templates={"per_relation_part_of": "{terms}"})
    assert custom.category_names == ["part_of"] and custom.relation_categories == ["part_of"]


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_construction_is_not_supported(cls):
    """Ontology construction raises NotImplementedError."""
    with pytest.raises(NotImplementedError, match="expansion only"):
        cls("tiny-model").predict([make_record(0, with_answers=False)], task="ontology_construction",
                                  ontologizer=False)


@pytest.mark.parametrize("cls, message", [(HybridAISquaredZSLearner, "Call load"),
                                          (HybridAISquaredPerRelationLearner, "Call load"),
                                          (HybridAISquaredSFTLearner, "No fine-tuned model yet")])
def test_generate_needs_a_model(cls, message):
    """generate needs load (or, for the SFT learner, fit)."""
    with pytest.raises(RuntimeError, match=message):
        cls("tiny-model").generate([[{"role": "user", "content": "hi"}]])


@pytest.mark.parametrize("cls", [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner])
def test_load_on_a_cpu(cls, mock_hf):
    """On a CPU the model is loaded in full precision, once; the pad token falls back to the end token."""
    learner = cls("tiny-model", device="cpu")
    learner.load()
    learner.load()
    assert mock_hf.auto_model.from_pretrained.call_count == 1
    mock_hf.auto_tokenizer.from_pretrained.assert_called_once_with("tiny-model", trust_remote_code=True,
                                                                   padding_side="left")
    mock_hf.auto_model.from_pretrained.assert_called_once_with("tiny-model", trust_remote_code=True,
                                                               dtype=torch.float32)
    assert learner.tokenizer.pad_token == "<|im_end|>" and learner.model is mock_hf.model
    learner.load(model_id="other-model")
    assert mock_hf.auto_model.from_pretrained.call_count == 2 and learner.model_id == "other-model"
    with pytest.raises(ValueError, match="4-bit loading requires a CUDA device"):
        cls("tiny-model", device="cpu", load_in_4bit=True).load()


@pytest.mark.parametrize("cls", [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner])
def test_load_on_a_gpu(cls, mock_hf, mock_gpu):
    """On a GPU the model is spread over the GPUs in 16-bit, or stored in 4-bit with load_in_4bit."""
    cls("tiny-model", device="cuda").load()
    assert mock_hf.auto_model.from_pretrained.call_args.kwargs == {"trust_remote_code": True,
                                                                   "dtype": torch.float16, "device_map": "auto"}
    with patch(f"{MODULE}.torch.cuda.is_bf16_supported", return_value=True):
        cls("tiny-model", device="cuda", load_in_4bit=True).load()
    kwargs = mock_hf.auto_model.from_pretrained.call_args.kwargs
    assert kwargs["dtype"] == torch.bfloat16 and kwargs["quantization_config"] is mock_hf.quantization.return_value
    mock_hf.quantization.assert_called_once_with(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                 bnb_4bit_compute_dtype=torch.bfloat16, bnb_4bit_use_double_quant=True)


@pytest.mark.parametrize("cls", [HybridAISquaredZSLearner, HybridAISquaredPerRelationLearner])
def test_generate_settings(cls, mock_hf):
    """Temperature 0 is greedy; above 0 it samples with top_p and top_k; include_prompt keeps the prompt."""
    greedy = cls("tiny-model", device="cpu", temperature=0.0, max_new_tokens=7)
    greedy.load()
    assert greedy.generate([[{"role": "user", "content": "hi"}]]) == [
        '<think>Units.</think>[["kilogram", "is-a", "mass unit"]]']
    assert mock_hf.model.settings[-1] == {"max_new_tokens": 7, "pad_token_id": 0, "do_sample": False,
                                          "temperature": None, "top_p": None, "top_k": None}
    sampled = cls("tiny-model", device="cpu", temperature=0.6, top_p=0.9, top_k=20)
    sampled.load()
    answer = sampled.generate([[{"role": "user", "content": "hi"}]], include_prompt=True)[0]
    assert answer.startswith("user\nhi\nassistant\n<think>Units.</think>")
    assert mock_hf.model.settings[-1]["do_sample"] is True and mock_hf.model.settings[-1]["top_k"] == 20
    assert mock_hf.model.settings[-1]["top_p"] == 0.9 and mock_hf.model.settings[-1]["temperature"] == 0.6
    plain = cls("tiny-model", device="cpu", temperature=0.6)
    plain.load()
    plain.generate([[{"role": "user", "content": "hi"}]])
    assert "top_p" not in mock_hf.model.settings[-1] and "top_k" not in mock_hf.model.settings[-1]


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_generate_without_a_thinking_switch(mock_hf, cls, tmp_path):
    """A chat template without enable_thinking is used without it."""
    mock_hf.chat_switch = False
    learner = cls("tiny-model", device="cpu", **({"adapter_path": str(tmp_path)} if cls is ALL_CLASSES[2] else {}))
    learner.load()
    assert learner.generate([[{"role": "user", "content": "hi"}]])[0].startswith("<think>")
    assert mock_hf.model.prompts[-1] == "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\n"


def test_zero_shot_predict_cleans_the_answers(mock_hf):
    """predict sends one prompt per record and cleans each answer; fit does nothing."""
    answers = {"doc-0": '<think>x</think>[["kilogram", "is-a", "mass unit"], ["mass unit", "is-a", "thing"], '
                        '["kilogram", "type", "mass unit"]]', "doc-3": "<think>x</think>not a list"}
    mock_hf.model.answer = lambda prompt: answers["doc-0" if "kilogram" in prompt else "doc-3"]
    learner = HybridAISquaredZSLearner("tiny-model", device="cpu")
    learner.load()
    learner.fit([make_record(1)], task="ontology_expansion", ontologizer=False)
    assert mock_hf.model.prompts == []
    predictions = learner.predict([make_record(0, with_answers=False), make_record(3, with_answers=False)],
                                  task="ontology_expansion", ontologizer=False)
    assert predictions == [{"id": "doc-0", TARGET: [["kilogram", "is-a", "mass unit"]]}, {"id": "doc-3", TARGET: []}]
    assert len(mock_hf.model.prompts) == 2 and "Title: " not in mock_hf.model.prompts[0]
    single = learner.predict(make_record(0, with_answers=False), task="ontology_expansion")
    assert single == predictions[:1]


def test_per_relation_sends_one_prompt_per_category(mock_hf):
    """Each record gets one prompt per category, and the triples of all prompts are cleaned together."""
    mock_hf.model.answer = lambda prompt: '<think>x</think>[["kilogram", "is-a", "mass unit"]]'
    learner = HybridAISquaredPerRelationLearner("tiny-model", device="cpu")
    learner.load()
    predictions = learner.predict([make_record(0, with_answers=False)], task="ontology_expansion", ontologizer=False)
    assert len(mock_hf.model.prompts) == 3
    assert "'is-a' relations" in mock_hf.model.prompts[0] and "'instance-of' relations" in mock_hf.model.prompts[1]
    assert predictions == [{"id": "doc-0", TARGET: [["kilogram", "is-a", "mass unit"]] * 3}]
    each = HybridAISquaredPerRelationLearner("tiny-model", device="cpu", clean_after_combining=False,
                                             remove_duplicate_triples=True, relation_categories=7)
    each.load()
    result = each.predict([make_record(0, with_answers=False)], task="ontology_expansion", ontologizer=False)
    assert len(mock_hf.model.prompts) == 10 and result[0][TARGET] == [["kilogram", "is-a", "mass unit"]] * 7


def test_chained_prompts_see_the_earlier_triples(mock_hf):
    """With chain_prompts, each prompt lists the triples that the earlier prompts found."""
    answers = iter(['[["kilogram", "is-a", "mass unit"]]', '[["kilogram", "instance-of", "thing"]]', "[]"])
    mock_hf.model.answer = lambda prompt: next(answers)
    learner = HybridAISquaredPerRelationLearner("tiny-model", device="cpu", chain_prompts=True,
                                                enable_thinking=False)
    learner.load()
    predictions = learner.predict([make_record(0, with_answers=False)], task="ontology_expansion", ontologizer=False)
    assert "['kilogram', 'is-a', 'mass unit']" not in mock_hf.model.prompts[0]
    assert "['kilogram', 'is-a', 'mass unit']" in mock_hf.model.prompts[1]
    assert "['kilogram', 'instance-of', 'thing']" in mock_hf.model.prompts[2]
    assert predictions[0][TARGET] == [["kilogram", "is-a", "mass unit"], ["kilogram", "instance-of", "thing"]]


def test_sft_builds_training_messages():
    """build_messages gives the instructions, the record and, for training, the answer as JSON."""
    learner = HybridAISquaredSFTLearner("tiny-model")
    messages = learner.build_messages(make_record(0), with_target=True)
    assert [m["role"] for m in messages] == ["system", "user", "assistant"]
    assert messages[-1]["content"] == json.dumps([["kilogram", "is-a", "mass unit"]], indent=4)
    assert "**EXISTING TRIPLES**\n[['mass unit', 'is-a', 'thing']]" in messages[1]["content"]
    assert [m["role"] for m in learner.build_messages(make_record(0))] == ["system", "user"]
    with pytest.raises(KeyError):
        learner.build_messages(make_record(0, with_answers=False), with_target=True)


def test_sft_fit_needs_answers_and_two_records():
    """fit needs the triples to add in every record, and at least two records."""
    learner = HybridAISquaredSFTLearner("tiny-model", device="cpu")
    with pytest.raises(KeyError, match=TARGET):
        learner.fit([make_record(0, with_answers=False)] * 2, task="ontology_expansion", ontologizer=False)
    with pytest.raises(ValueError, match="at least two training records"):
        learner.fit([make_record(0)], task="ontology_expansion", ontologizer=False)


def test_sft_load_without_an_adapter_does_nothing(mock_hf):
    """Before fit, and without adapter_path, load has no fine-tuned model to load."""
    learner = HybridAISquaredSFTLearner("tiny-model", device="cpu")
    learner.load(model_id="other-model")
    assert learner.model is None and learner.model_id == "other-model"
    mock_hf.auto_model.from_pretrained.assert_not_called()


def test_sft_trains_on_a_cpu_saves_and_predicts(mock_hf, mock_training, tmp_path):
    """fit trains an adapter in full precision, saves it in output_dir/adapter, loads it and predicts with it."""
    mock_hf.model.answer = lambda prompt: '[["kilogram", "is-a", "mass unit"], ["mass unit", "is-a", "thing"]]'
    learner = HybridAISquaredSFTLearner("tiny-model", device="cpu", output_dir=str(tmp_path), lora_rank=2,
                                        lora_target_modules=("q_proj",), max_train_sequence_length=50,
                                        eval_interval_steps=3, temperature=0.0, training_seed=7)
    learner.fit([make_record(i) for i in range(4)], task="ontology_expansion", ontologizer=False)
    mock_training.set_seed.assert_called_once_with(7)
    mock_training.prepare.assert_not_called()
    assert mock_hf.auto_model.from_pretrained.call_args_list[0].kwargs == {"trust_remote_code": True,
                                                                           "dtype": torch.float32}
    lora = mock_training.get_peft_model.call_args.args[1]
    assert lora.r == 2 and set(lora.target_modules) == {"q_proj"}
    arguments = mock_training.arguments.call_args.kwargs
    assert arguments["output_dir"] == str(tmp_path / "adapter") and arguments["use_cpu"] is True
    assert arguments["optim"] == "adamw_torch" and arguments["bf16"] is False and arguments["eval_steps"] == 3
    trainer_kwargs = mock_training.trainer.call_args.kwargs
    assert len(trainer_kwargs["train_dataset"]) == 3 and len(trainer_kwargs["eval_dataset"]) == 1
    assert max(len(ids) for ids in trainer_kwargs["train_dataset"]["input_ids"]) == 50
    mock_training.trainer.return_value.train.assert_called_once()
    mock_training.trainer.return_value.save_model.assert_called_once_with(str(tmp_path / "adapter"))
    assert mock_hf.tokenizers[0].saved_to == [str(tmp_path / "adapter")]
    assert learner.adapter_path == tmp_path / "adapter"
    mock_hf.peft_model.from_pretrained.assert_called_once_with(mock_hf.model, str(tmp_path / "adapter"))
    predictions = learner.predict([make_record(0, with_answers=False)], task="ontology_expansion", ontologizer=False)
    assert predictions == [{"id": "doc-0", TARGET: [["kilogram", "is-a", "mass unit"]]}]
    assert mock_hf.model.prompts[-1].startswith("<|im_start|>system\n")


def test_sft_trains_on_a_gpu_in_4_bit(mock_hf, mock_training, mock_gpu, tmp_path):
    """On a GPU, the base model is stored in 4-bit and trained in 16-bit, and the GPU memory is freed after."""
    learner = HybridAISquaredSFTLearner("tiny-model", device="cuda", output_dir=str(tmp_path))
    assert learner.load_in_4bit is True
    learner.fit([make_record(i) for i in range(4)], task="ontology_expansion", ontologizer=False)
    first = mock_hf.auto_model.from_pretrained.call_args_list[0].kwargs
    assert first["dtype"] == torch.float16 and first["device_map"] == "auto"
    assert first["quantization_config"] is mock_hf.quantization.return_value
    mock_training.prepare.assert_called_once_with(mock_hf.model, use_gradient_checkpointing=True)
    arguments = mock_training.arguments.call_args.kwargs
    assert arguments["optim"] == "adamw_8bit" and arguments["fp16"] is True and arguments["bf16"] is False
    assert arguments["use_cpu"] is False and arguments["gradient_checkpointing"] is True
    mock_gpu.assert_called_once()
    assert mock_hf.auto_model.from_pretrained.call_count == 2


def test_sft_with_an_existing_adapter(mock_hf, mock_training, tmp_path):
    """With adapter_path, fit trains nothing and load loads the base model with that adapter."""
    learner = HybridAISquaredSFTLearner("tiny-model", device="cpu", adapter_path=str(tmp_path / "saved"),
                                        output_dir=str(tmp_path / "x"))
    learner.fit([make_record(i) for i in range(4)], task="ontology_expansion", ontologizer=False)
    mock_training.trainer.assert_not_called()
    learner.load()
    mock_hf.peft_model.from_pretrained.assert_called_once_with(mock_hf.model, str(tmp_path / "saved"))
    assert learner.generate([learner.build_messages(make_record(0))])[0].startswith("<think>")


def test_sft_load_on_a_gpu_and_the_4_bit_check(mock_hf, mock_gpu, tmp_path):
    """Loading an adapter on a GPU uses 4-bit; a CPU learner told to use 4-bit refuses to load."""
    learner = HybridAISquaredSFTLearner("tiny-model", device="cuda", adapter_path=str(tmp_path))
    learner.load()
    assert mock_hf.auto_model.from_pretrained.call_args.kwargs["quantization_config"] is (
        mock_hf.quantization.return_value)
    cpu = HybridAISquaredSFTLearner("tiny-model", device="cpu", adapter_path=str(tmp_path))
    cpu.load_in_4bit = True
    with pytest.raises(ValueError, match="4-bit loading requires a CUDA device"):
        cpu.load()


@pytest.mark.parametrize("cls", ALL_CLASSES)
def test_get_config_builds_the_same_learner(cls):
    """get_config returns every setting, with paths as text, and builds the same learner again."""
    config = cls("tiny-model", device="cpu").get_config()
    assert config["model_id"] == "tiny-model" and config["device"] == "cpu"
    assert cls(**config).get_config() == config
    if cls is HybridAISquaredSFTLearner:
        assert config["output_dir"] == str(Path("results/hybridaisquared")) and config["adapter_path"] is None


def test_docstring_examples():
    """The examples in the docstrings give the results they show."""
    assert doctest.testmod(hybridsquared).failed == 0
