import hashlib
import json
import os
from types import SimpleNamespace

import pytest
import torch
from unittest.mock import MagicMock, patch

from ontolearner.learner.taxonomy_discovery import ELLMoRFLearner, ELLMoSFTLearner, ELLMoZSLearner

MODULE = "ontolearner.learner.taxonomy_discovery.ellmo"
IS_A = [("cat", "animal"), ("dog", "animal"), ("animal", "organism"), ("oak", "tree"), ("tree", "plant"),
        ("plant", "organism")]
TYPES = sorted({t for pair in IS_A for t in pair})
SAVED_CLASSIFIERS = {}


class DummyData:
    """Ontology-like object with is-a pairs, as OntoLearner's ontologies give them."""

    class TaxPair:
        def __init__(self, parent, child):
            self.parent = parent
            self.child = child

    class TaxonomyContainer:
        def __init__(self, pairs):
            self.taxonomies = pairs

    def __init__(self, pairs=IS_A):
        self.type_taxonomies = DummyData.TaxonomyContainer([DummyData.TaxPair(p, c) for c, p in pairs])


def chat_response(text):
    """An OpenAI chat completion with one answer."""
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text))])


def matrix_for(entities, pairs=IS_A):
    """The is-a matrix of ``entities``: M[r][c] = 1 when entity r is-a entity c."""
    return [[1 if (child, parent) in pairs else 0 for parent in entities] for child in entities]


def entities_in(prompt):
    """The numbered entities of a prompt."""
    return [line.split(". ", 1)[1] for line in prompt.splitlines() if line[:1].isdigit() and ". " in line]


def zs_answer(**request):
    """The ZS model: the true matrix, row or triples for the entities in the prompt."""
    prompt = request["messages"][-1]["content"]
    entities = entities_in(prompt)
    child = prompt.split("child entity index ", 1)[1].split(" ", 1)[0] if "child entity index " in prompt else None
    rows = matrix_for(entities)
    if "triples" in prompt.lower() and "matrix" not in prompt.lower():
        pairs = [[c, "is-a", p] for c, p in IS_A if c in entities and p in entities]
        if child is not None:
            pairs = [t for t in pairs if t[0] == entities[int(child) - 1]]
        return chat_response(json.dumps(pairs))
    if child is not None:
        return chat_response(json.dumps(rows[int(child) - 1]))
    return chat_response("```json\n" + json.dumps({"matrix": rows}) + "\n```")


@pytest.fixture
def mock_openai():
    """Patch OpenAI: chat answers come from ``zs_answer``."""
    with patch(f"{MODULE}.OpenAI") as mock_client:
        mock_client.return_value.chat.completions.create.side_effect = zs_answer
        yield mock_client


@pytest.fixture
def mock_sleep():
    """Patch the pauses between retries and status checks."""
    with patch(f"{MODULE}.time.sleep") as sleep:
        yield sleep


@pytest.fixture
def zs(mock_openai):
    """A loaded ZS learner."""
    learner = ELLMoZSLearner(model_id="test-model", api_key="test-key")
    learner.load()
    return learner


def test_zs_prompts_number_the_sorted_types():
    """The prompts number the entities from 1; the row prompt names its child entity."""
    learner = ELLMoZSLearner()
    prompt = learner.build_prompt(["animal", "cat"])
    assert "2x2" in prompt and "1. animal\n2. cat" in prompt
    row = learner.build_row_prompt(["animal", "cat"], 1)
    assert "child entity index 2 ('cat')" in row
    triples = ELLMoZSLearner(ask_for_triples=True, triples_prompt_template="{entity_count}:{numbered_entities}",
                             row_triples_prompt_template="{child_entity}/{child_number}")
    assert triples.build_prompt(["a", "b"]) == "2:1. a\n2. b"
    assert triples.build_row_prompt(["a", "b"], 0) == "a/1"


@pytest.mark.parametrize("answer, expected", [
    ('{"matrix": [[0, 1], [0, 0]]}', [("animal", "cat")]),
    ("[[0, 0], [1, 0]]", [("cat", "animal")]),
    ('Here: [[1, "x"], ["1", 0]] done', [("cat", "animal")]),
    ("[[0, 0], [0.7]]", [("cat", "animal")]),
    ('{"other": 1} [[0, 0], [2, 0]]', [("cat", "animal")]),
    ('"text"', []),
    ('{"matrix": "none"}', []),
    ("no json", []),
])
def test_zs_parse_answer_reads_matrices(answer, expected):
    """A matrix is read from JSON, a dict, or the first JSON inside text; bad answers give no pairs."""
    assert ELLMoZSLearner().parse_answer(answer, ["animal", "cat"]) == expected


@pytest.mark.parametrize("answer, expected", [
    ('{"row": [1, 1]}', [("cat", "animal")]),
    ("[1]", [("cat", "animal")]),
    ('{"row": 1}', []),
    ("7", []),
])
def test_zs_parse_answer_reads_rows(answer, expected):
    """A row answer links the child to each entity with a 1, never to itself."""
    assert ELLMoZSLearner().parse_answer(answer, ["animal", "cat"], child_index=1) == expected


@pytest.mark.parametrize("answer, child_index, expected", [
    ('[["cat", "is-a", "animal"], ["Cat", "is_a", "ANIMAL"], ["cat", "part of", "animal"], ["x"]]', None,
     [("cat", "animal")]),
    ('{"edges": [{"child": "cat", "parent": "animal"}, {"subject": "dog", "predicate": "isa", "object": "cat"}]}',
     None, [("cat", "animal"), ("dog", "cat")]),
    ('{"entity_1": "dog", "relation": "is a", "entity_2": "animal"}', None, [("dog", "animal")]),
    ('[["dog", "is-a", "dog"], ["", "is-a", "cat"], ["fish", "is-a", "cat"], "text"]', None, []),
    ('[["cat", "is-a", "animal"], ["dog", "is-a", "animal"]]', 2, [("dog", "animal")]),
    ('"text"', None, []),
])
def test_zs_parse_answer_reads_triples(answer, child_index, expected):
    """Triples are read from lists or dicts with several key names; only is-a links between listed entities count."""
    learner = ELLMoZSLearner(ask_for_triples=True)
    assert learner.parse_answer(answer, ["animal", "cat", "dog"], child_index=child_index) == expected


def test_zs_find_is_a_through_the_api(zs, mock_openai):
    """find_is_a sends one prompt with the sorted types and returns the parent-child links."""
    assert zs.find_is_a(["dog", "cat", "animal", "cat"]) == [{"parent": "animal", "child": "cat"},
                                                             {"parent": "animal", "child": "dog"}]
    request = mock_openai.return_value.chat.completions.create.call_args.kwargs
    assert request["model"] == "test-model" and request["temperature"] == 0.0 and request["max_tokens"] == 120000
    assert request["messages"][0] == {"role": "system", "content": "You are a helpful assistant."}
    assert zs.find_is_a([]) == []


@pytest.mark.parametrize("settings", [{"ask_row_by_row": True}, {"ask_for_triples": True},
                                      {"ask_row_by_row": True, "ask_for_triples": True}])
def test_zs_row_by_row_and_triples(mock_openai, settings):
    """Row by row sends one request per type; triples answers give the same links."""
    learner = ELLMoZSLearner(api_key="test-key", **settings)
    learner.load()
    assert learner.find_is_a(["animal", "cat", "dog"]) == [{"parent": "animal", "child": "cat"},
                                                           {"parent": "animal", "child": "dog"}]
    expected_requests = 3 if settings.get("ask_row_by_row") else 1
    assert mock_openai.return_value.chat.completions.create.call_count == expected_requests


def test_zs_unreadable_answers_give_no_links(zs, mock_openai):
    """An answer that cannot be read gives no links, for the whole matrix or for one row."""
    mock_openai.return_value.chat.completions.create.side_effect = lambda **request: chat_response("no json")
    assert zs.find_is_a(["animal", "cat"]) == []
    zs.ask_row_by_row = True
    assert zs.find_is_a(["animal", "cat"]) == []


def test_zs_without_temperature_or_token_limit(mock_openai):
    """temperature=None and max_new_tokens=None are left out of the request."""
    learner = ELLMoZSLearner(api_key="test-key", temperature=None, max_new_tokens=None, system_prompt="SYS")
    learner.load()
    learner.find_is_a(["animal", "cat"])
    request = mock_openai.return_value.chat.completions.create.call_args.kwargs
    assert "temperature" not in request and "max_tokens" not in request
    assert request["messages"][0]["content"] == "SYS"


def test_zs_needs_load():
    """The API steps need load."""
    with pytest.raises(RuntimeError, match="Call load"):
        ELLMoZSLearner().find_is_a(["animal", "cat"])


def test_zs_load_needs_a_key_or_a_server(mock_openai, monkeypatch):
    """load uses api_key, the environment, or 'anything' for a server at base_url."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(EnvironmentError, match="No API key"):
        ELLMoZSLearner().load()
    ELLMoZSLearner(base_url="http://localhost:8000/v1", request_timeout=5.0).load(model_id="local")
    mock_openai.assert_called_with(api_key="anything", base_url="http://localhost:8000/v1", timeout=5.0)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    ELLMoZSLearner().load()
    assert mock_openai.call_args.kwargs["api_key"] == "env-key"


@pytest.mark.parametrize("error", [Exception("Error 429: rate limit"), Exception("502 Bad Gateway"),
                                   TimeoutError("timed out")])
def test_zs_retries_passing_errors(zs, mock_openai, mock_sleep, error):
    """Errors that pass, such as rate limits, are retried with growing pauses."""
    mock_openai.return_value.chat.completions.create.side_effect = [error, error, zs_answer(
        messages=[{"content": zs.build_prompt(["animal", "cat"])}])]
    assert zs.find_is_a(["animal", "cat"]) == [{"parent": "animal", "child": "cat"}]
    pauses = [call.args[0] for call in mock_sleep.call_args_list]
    assert 2.0 <= pauses[0] < 3.0 and 4.0 <= pauses[1] < 5.0


def test_zs_raises_other_errors_and_the_last_retry(zs, mock_openai, mock_sleep):
    """Other errors are raised at once, and a passing error after max_request_retries."""
    create = mock_openai.return_value.chat.completions.create
    create.side_effect = ValueError("bad request")
    with pytest.raises(ValueError, match="bad request"):
        zs.find_is_a(["animal", "cat"])
    zs.max_request_retries = 1
    create.side_effect = type("InternalServerError", (Exception,), {})("boom")
    with pytest.raises(Exception, match="boom"):
        zs.find_is_a(["animal", "cat"])
    assert mock_sleep.call_count == 1


def batch_client(mock_openai, statuses, output):
    """Set up the Batch API calls: the batch goes through ``statuses``, then gives ``output``."""
    client = mock_openai.return_value
    client.batches.retrieve.side_effect = [MagicMock(status=s, output_file_id="out") for s in statuses]
    client.files.content.return_value = output
    return client


def batch_line(content, status_code=200, custom_id="taxonomy"):
    """One line of a Batch API output file."""
    return json.dumps({"custom_id": custom_id, "response": {"status_code": status_code,
                                                            "body": {"choices": [{"message": {"content": content}}]}}})


def test_zs_batch_api_success(mock_openai, mock_sleep):
    """With use_batch_api, the prompt is sent as a batch and its output is read."""
    output = MagicMock(text="\n" + batch_line("x", custom_id="other") + "\n" + batch_line("[[0, 0], [1, 0]]"))
    client = batch_client(mock_openai, ["validating", "in_progress", "completed"], output)
    learner = ELLMoZSLearner(model_id="test-model", api_key="test-key", use_batch_api=True,
                             batch_poll_interval_seconds=3.0)
    learner.load()
    assert learner.find_is_a(["animal", "cat"]) == [{"parent": "animal", "child": "cat"}]
    client.chat.completions.create.assert_not_called()
    line = json.loads(client.files.create.call_args.kwargs["file"][1].decode())
    assert line["body"]["model"] == "test-model" and line["body"]["max_tokens"] == 120000
    assert [call.args[0] for call in mock_sleep.call_args_list] == [3.0, 3.0]


def test_zs_batch_output_read_from_bytes(mock_openai):
    """An output file without .text is read as bytes."""
    output = MagicMock(spec=["read"])
    output.read.return_value = batch_line("[[0, 0], [1, 0]]").encode()
    batch_client(mock_openai, ["completed"], output)
    learner = ELLMoZSLearner(api_key="test-key", use_batch_api=True, temperature=None, max_new_tokens=None)
    learner.load()
    assert learner.find_is_a(["animal", "cat"]) == [{"parent": "animal", "child": "cat"}]


@pytest.mark.parametrize("statuses, output", [
    (["failed"], None),
    (["completed"], MagicMock(text=batch_line("x", status_code=500))),
    (["completed"], MagicMock(text="not json")),
])
def test_zs_batch_api_falls_back_to_a_normal_request(mock_openai, statuses, output):
    """A failed batch, or one without a usable answer, falls back to a normal request."""
    client = batch_client(mock_openai, statuses, output)
    learner = ELLMoZSLearner(api_key="test-key", use_batch_api=True)
    learner.load()
    assert learner.find_is_a(["animal", "cat"]) == [{"parent": "animal", "child": "cat"}]
    client.chat.completions.create.assert_called_once()


def test_zs_batch_api_cancels_a_batch_that_takes_too_long(mock_openai, mock_sleep):
    """A batch still running after batch_timeout_seconds is cancelled, even if cancelling fails."""
    client = batch_client(mock_openai, ["in_progress"] * 3, None)
    client.batches.cancel.side_effect = RuntimeError("cannot cancel")
    learner = ELLMoZSLearner(api_key="test-key", use_batch_api=True, batch_timeout_seconds=-1.0)
    learner.load()
    assert learner.find_is_a(["animal", "cat"]) == [{"parent": "animal", "child": "cat"}]
    client.batches.cancel.assert_called_once()


def test_zs_fit_trains_nothing_and_predict_reads_any_data(zs, mock_openai):
    """fit does nothing; predict reads an ontology, dicts, lists or names, and other tasks use the base former."""
    zs.fit(DummyData(), task="taxonomy-discovery")
    mock_openai.return_value.chat.completions.create.assert_not_called()
    assert zs.predict(DummyData([("cat", "animal")]), task="taxonomy-discovery") == [
        {"parent": "animal", "child": "cat"}]
    data = [{"parent": "animal", "child": "cat"}, ["dog", "is-a", "animal"], "  ", None]
    assert zs.tasks_data_former(data, "taxonomy-discovery", test=True) == ["animal", "cat", "dog"]
    assert zs.tasks_data_former(data, "taxonomy-discovery") is data
    typings = SimpleNamespace(term_typings=[SimpleNamespace(term="Tom", types=["cat"])])
    assert zs.tasks_data_former(typings, "term-typing", test=True) == ["Tom"]


def test_zs_get_config_has_no_api_key():
    """get_config returns every setting except the API key, and builds the same learner again."""
    config = ELLMoZSLearner(api_key="secret", ask_row_by_row=True).get_config()
    assert "api_key" not in config and config["ask_row_by_row"] is True
    assert ELLMoZSLearner(**config).get_config() == config


class FakePairTokenizer:
    """A tokenizer for text pairs: one id per character, 0 for padding."""

    def __init__(self, name=None):
        self.name = name

    @classmethod
    def from_pretrained(cls, name):
        return cls(name)

    def __call__(self, text_a, text_b, truncation=False, max_length=None, padding=True, return_tensors="pt"):
        rows = [[ord(c) % 256 for c in f"{a}|{b}"] for a, b in zip(text_a, text_b)]
        rows = [row[:max_length] if truncation and max_length else row for row in rows]
        width = max(len(row) for row in rows)
        ids = torch.tensor([row + [0] * (width - len(row)) for row in rows])
        return {"input_ids": ids, "attention_mask": (ids > 0).long()}

    def save_pretrained(self, path):
        open(os.path.join(path, "tokenizer.txt"), "w").write(self.name or "")


def pair_texts(input_ids):
    """The (a, b) pairs encoded by FakePairTokenizer."""
    return ["".join(chr(int(i)) for i in row if int(i)).split("|", 1) for row in input_ids]


class FakeClassifier(torch.nn.Module):
    """A pair classifier that knows the true is-a pairs; with two labels, 1 means a is-a b; with three, 1 means
    a is-a b and 2 means b is-a a. Its bias is trainable, so training steps run."""

    def __init__(self, num_labels=2):
        super().__init__()
        self.num_labels = num_labels
        self.base_model = torch.nn.Linear(1, 1)
        self.bias = torch.nn.Parameter(torch.zeros(num_labels))

    @classmethod
    def from_pretrained(cls, name, num_labels=None):
        return cls(num_labels or SAVED_CLASSIFIERS.get(name, 2))

    def save_pretrained(self, path):
        SAVED_CLASSIFIERS[path] = self.num_labels

    def forward(self, input_ids, attention_mask=None, labels=None):
        rows = []
        for a, b in pair_texts(input_ids):
            label = 1 if (a, b) in IS_A else 2 if (b, a) in IS_A and self.num_labels == 3 else 0
            rows.append([5.0 if i == label else -5.0 for i in range(self.num_labels)])
        logits = torch.tensor(rows) + self.bias
        loss = torch.nn.functional.cross_entropy(logits, labels) if labels is not None else None
        return SimpleNamespace(logits=logits, loss=loss)


def bag_of_words(texts, dimension=16):
    """Unit vectors that are close for texts that share words."""
    rows = []
    for text in texts:
        vector = torch.zeros(dimension)
        for word in text.lower().split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % dimension] += 1.0
        rows.append(vector / (vector.norm() or 1.0))
    return torch.stack(rows)


@pytest.fixture
def mock_encoders():
    """Patch the Hugging Face classes: pair tokenizers, FakeClassifiers and bag-of-words sentence embedders.
    A sentence model called ``missing`` cannot be loaded."""
    def sentence_transformer(name, device=None, trust_remote_code=False):
        if name == "missing":
            raise OSError("needs trust_remote_code")
        model = MagicMock()
        model.encode.side_effect = lambda texts, **options: bag_of_words(texts)
        return model

    with patch(f"{MODULE}.AutoTokenizer", FakePairTokenizer), \
            patch(f"{MODULE}.AutoModelForSequenceClassification", FakeClassifier), \
            patch(f"{MODULE}.SentenceTransformer", side_effect=sentence_transformer) as embedder:
        yield embedder


def rf_learner(tmp_path, **settings):
    """A small RF learner on the CPU that works in a temporary folder."""
    models = {"small": {"hf_name": "small-model", "prefix": "query: ", "feature_prefix": "small"},
              "broken": {"hf_name": "missing", "prefix": "", "feature_prefix": "broken"}}
    settings = {"embedding_models": models, "device": "cpu", "forest_trees": 10, "forest_jobs": 1,
                "direction_train_batch_size": 4, "direction_max_length": 64, "work_dir": str(tmp_path), **settings}
    return ELLMoRFLearner("tiny-bert", **settings)


def test_rf_training_examples_are_balanced():
    """There are as many negative pairs as positive ones, and no negative is a true pair."""
    examples = ELLMoRFLearner().build_training_examples(IS_A + IS_A[:1])
    positives = [e for e in examples if e["label"] == 1]
    negatives = [(e["entity_1"], e["entity_2"]) for e in examples if e["label"] == 0]
    assert len(positives) == len(IS_A) == len(negatives) and not set(negatives) & set(IS_A)
    assert ELLMoRFLearner().build_training_examples([("a", "a")]) == [{"entity_1": "a", "entity_2": "a", "label": 1}]


def test_rf_steps_need_fit():
    """Candidate selection and orientation need the trained models; fit needs is-a pairs."""
    learner = ELLMoRFLearner()
    with pytest.raises(RuntimeError, match="random forest"):
        learner.select_candidate_pairs(["a", "b"])
    with pytest.raises(RuntimeError, match="direction model"):
        learner.orient_pairs([("a", "b")])
    with pytest.raises(ValueError, match="No is-a pairs"):
        learner.fit([], task="taxonomy-discovery")
    with pytest.raises(ValueError, match="must hold is-a pairs"):
        learner.fit(["just a name"], task="taxonomy-discovery")
    with pytest.raises(ValueError, match="No is-a pairs to train the direction model"):
        learner.train_direction_model([("same", "same")])


def test_rf_end_to_end(mock_encoders, tmp_path):
    """fit trains the forest (skipping models that cannot load) and the direction model; predict links types."""
    learner = rf_learner(tmp_path, forest_threshold=0.0, validation_fraction=0.34, direction_epochs=2)
    learner.load()
    learner.fit(DummyData(), task="taxonomy-discovery")
    assert learner.used_embedding_models == ["small"] and (tmp_path / "random_forest_model.pkl").exists()
    assert learner.direction_model_dir == str(tmp_path / "direction_model")
    assert (tmp_path / "direction_model" / "tokenizer.txt").exists()
    mock_encoders.assert_any_call("missing", device="cpu", trust_remote_code=False)
    links = learner.predict(DummyData([("cat", "animal"), ("dog", "animal")]), task="taxonomy-discovery")
    assert {"parent": "animal", "child": "cat"} in links and {"parent": "animal", "child": "dog"} in links
    assert len(links) == 3


def test_rf_candidates_follow_the_threshold(mock_encoders, tmp_path):
    """select_candidate_pairs keeps pairs at or above forest_threshold; small chunks give the same pairs."""
    learner = rf_learner(tmp_path, test_pair_chunk_size=2)
    learner.fit(IS_A, task="taxonomy-discovery", ontologizer=False)
    learner.forest_threshold = 0.0
    candidates = learner.select_candidate_pairs(TYPES)
    assert len(candidates) == len(TYPES) * (len(TYPES) - 1) // 2
    assert all(0.0 <= c["probability"] <= 1.0 for c in candidates)
    learner.forest_threshold = 1.01
    assert learner.select_candidate_pairs(TYPES) == [] and learner.select_candidate_pairs(["one"]) == []


def test_rf_errors_with_embedding_models(mock_encoders, tmp_path):
    """Training needs one model that loads; prediction needs the models used in training."""
    with pytest.raises(RuntimeError, match="None of the embedding models"):
        rf_learner(tmp_path, embedding_models={"b": {"hf_name": "missing", "feature_prefix": "b"}}).train_forest(IS_A)
    learner = rf_learner(tmp_path)
    learner.train_forest(IS_A)
    learner.embedding_models["small"]["hf_name"] = "missing"
    with pytest.raises(RuntimeError, match="'small' used in training could not be loaded"):
        learner.select_candidate_pairs(TYPES)


def test_rf_orient_pairs_puts_the_child_first(mock_encoders, tmp_path):
    """orient_pairs returns each pair once, as (child, parent), and drops empty and self pairs."""
    learner = rf_learner(tmp_path, direction_inference_batch_size=1)
    learner.train_direction_model(IS_A + [("Hot-Dog", "food_item"), ("hotDog", "Hot dog")])
    candidates = [{"entity_a": "animal", "entity_b": "cat"}, ("dog", "animal"), ("animal", "dog"), ("x", "x"),
                  (" ", "y")]
    assert learner.orient_pairs(candidates) == [("cat", "animal"), ("dog", "animal")]
    assert learner.orient_pairs([]) == []


def test_rf_direction_training_without_label_cleaning(mock_encoders, tmp_path):
    """normalize_direction_training_labels=False keeps the labels as written."""
    learner = rf_learner(tmp_path, normalize_direction_training_labels=False)
    learner.train_direction_model([("Hot-Dog", "food"), ("same", "same")], validation_pairs=[("cat", "animal")])
    assert learner.direction_model_dir is not None


def test_rf_load_picks_a_device_and_a_work_folder(mock_encoders):
    """Without a device, load picks the GPU if there is one; without work_dir, a temporary folder is used."""
    learner = ELLMoRFLearner(embedding_models={"small": {"hf_name": "small", "feature_prefix": "s"}},
                             forest_trees=5, forest_jobs=1)
    learner.train_forest(IS_A[:2])
    assert learner.device == ("cuda" if torch.cuda.is_available() else "cpu")
    assert "ellmo_taxonomy_" in learner.work_dir
    learner.load(model_id="other-bert")
    assert learner.direction_model_id == "other-bert"
    data = [{"parent": "animal", "child": "cat"}, ["dog", "is-a", "animal"], "oak"]
    assert learner.tasks_data_former(data, "taxonomy-discovery", test=True) == ["animal", "cat", "dog", "oak"]


def sft_learner(tmp_path, **settings):
    """A small SFT learner on the CPU that works in a temporary folder."""
    settings = {"device": "cpu", "epochs": 1, "train_batch_size": 4, "max_length": 64, "work_dir": str(tmp_path),
                **settings}
    return ELLMoSFTLearner("tiny-bert", **settings)


def test_sft_training_examples_have_three_labels():
    """Each pair gives (child, parent, 1) and (parent, child, 2); negatives (label 0) are unrelated pairs."""
    examples = ELLMoSFTLearner(negative_ratio=1.0).build_training_examples(IS_A)
    assert {(a, b) for a, b, label in examples if label == 1} == set(IS_A)
    assert {(b, a) for a, b, label in examples if label == 2} == set(IS_A)
    negatives = [(a, b) for a, b, label in examples if label == 0]
    assert len(negatives) == len(IS_A)
    assert not {tuple(sorted(n)) for n in negatives} & {tuple(sorted(p)) for p in IS_A}


def test_sft_needs_fit():
    """classify_pairs needs a trained model; fit needs is-a pairs."""
    with pytest.raises(RuntimeError, match="Train the model first"):
        ELLMoSFTLearner().classify_pairs([("a", "b")])
    with pytest.raises(ValueError, match="No is-a pairs"):
        ELLMoSFTLearner().fit([], task="taxonomy-discovery")
    with pytest.raises(ValueError, match="No is-a pairs"):
        ELLMoSFTLearner().train([])


def test_sft_end_to_end(mock_encoders, tmp_path):
    """fit trains the classifier, keeps the best checkpoint, and predict turns labels into links."""
    learner = sft_learner(tmp_path, validation_fraction=0.34)
    learner.load()
    learner.fit(DummyData(), task="taxonomy-discovery")
    assert learner.model_path == str(tmp_path / "best_model.pt") and os.path.exists(learner.model_path)
    links = learner.predict(DummyData([("cat", "animal"), ("dog", "animal"), ("oak", "tree")]),
                            task="taxonomy-discovery")
    assert sorted(links, key=lambda link: link["child"]) == [
        {"parent": "animal", "child": "cat"}, {"parent": "animal", "child": "dog"}, {"parent": "tree", "child": "oak"}]
    assert learner.classify_pairs([]) == []


@pytest.mark.parametrize("settings", [
    {"evaluate_every_batch": True, "evaluate_every_n_batches": 1, "max_train_batches": 1, "epochs": 2,
     "validation_fraction": 0.34},
    {"freeze_backbone": True, "truncate_inputs": False, "validation_fraction": 0.0},
    {"validation_fraction": 1.0, "mixed_precision": False},
])
def test_sft_training_settings(mock_encoders, tmp_path, settings):
    """Training works with evaluation every batch, a frozen backbone, no truncation and no held-out pairs."""
    learner = sft_learner(tmp_path, **settings)
    learner.fit(DummyData(), task="taxonomy-discovery")
    assert os.path.exists(learner.model_path)
    assert learner.find_is_a(["cat", "animal"]) == [{"parent": "animal", "child": "cat"}]


def test_sft_freeze_backbone_needs_a_base_model(mock_encoders, tmp_path):
    """freeze_backbone needs a model with a base_model."""
    no_base_model = classmethod(lambda cls, name, num_labels=None: torch.nn.Linear(1, 1))
    with patch.object(FakeClassifier, "from_pretrained", no_base_model):
        with pytest.raises(ValueError, match="base_model"):
            sft_learner(tmp_path, freeze_backbone=True).train(IS_A)


def test_sft_load_and_data_forms(mock_encoders):
    """load picks a device; the data former reads pairs for fit and names for predict."""
    learner = ELLMoSFTLearner("tiny-bert", epochs=1, max_length=64, validation_fraction=0.0)
    learner.fit([{"child": "cat", "parent": "animal"}, ("dog", "animal")], task="taxonomy-discovery",
                ontologizer=False)
    assert learner.device in {"cpu", "cuda"} and "ellmo_taxonomy_" in learner.work_dir
    with pytest.raises(ValueError, match="must hold is-a pairs"):
        learner.fit(["just a name"], task="taxonomy-discovery", ontologizer=False)
    assert learner.tasks_data_former([{"parent": "animal", "child": "cat"}], "taxonomy-discovery", test=True) == [
        "animal", "cat"]
    learner.load(model_id="other-bert")
    assert learner.model_id == "other-bert"
    assert learner.tasks_data_former(DummyData([("cat", "animal")]), "taxonomy-discovery") == [("cat", "animal")]
    assert learner.tasks_data_former([("cat", "is-a", "animal")], "taxonomy-discovery", test=True) == ["animal", "cat"]
    assert ELLMoRFLearner().tasks_data_former([{"child": "cat", "parent": "animal"}], "taxonomy-discovery") == [
        ("cat", "animal")]
    typings = SimpleNamespace(term_typings=[SimpleNamespace(term="Tom", types=["cat"])])
    assert learner.tasks_data_former(typings, "term-typing") == ["cat"]
    assert ELLMoRFLearner().tasks_data_former(typings, "term-typing", test=True) == ["Tom"]


@pytest.mark.parametrize("cls", [ELLMoRFLearner, ELLMoSFTLearner])
def test_get_config_rebuilds_the_learner(cls):
    """get_config returns every setting and builds the same learner again."""
    config = cls(device="cpu", work_dir="somewhere").get_config()
    assert config["device"] == "cpu" and config["work_dir"] == "somewhere"
    assert cls(**config).get_config() == config
