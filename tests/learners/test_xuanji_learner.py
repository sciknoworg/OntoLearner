import doctest
import re

import httpx
import pytest
from openai import APIConnectionError, APITimeoutError, RateLimitError
from unittest.mock import MagicMock, patch

from ontolearner.learner.primitive import XuanJiFSLearner
from ontolearner.learner.primitive import xuanji

MODULE = "ontolearner.learner.primitive.xuanji"
TARGET = "primitive-ontology-triples"
REQUEST = httpx.Request("POST", "https://api.example.org/v1/chat/completions")
KEEP_ALL = ["is-a", "instance-of", "equivalent class", "part of", "has part", "same as", "disjointwith",
            "consists of", "derives from", "also known as"]


def record(record_id, title, text, triples=None):
    """A record with a ``Title: ...\\n\\nContent: ...`` context and, for training, its triples."""
    sample = {"id": record_id, "context": f"Title: {title}\n\nContent: {text}"}
    if triples is not None:
        sample[TARGET] = triples
    return sample


TRAIN = [
    record("inst", "Cities", "Paris is a city in France.", [["Paris", "instance-of", "city"]]),
    record("other", "Cars", "The wheel is part of the car.", [["wheel", "part of", "car"]]),
    record("mixed", "Cheeses", "Cheddar is a cheese. Brie is a cheese.",
           [["cheddar", "is-a", "cheese"], ["Brie", "instance-of", "cheese"]]),
    record("isa", "Trees", "An oak is a tree.", [["oak", "is-a", "tree"]]),
]


def document_of(prompt):
    """The document text in a prompt made from the default template."""
    return prompt.rsplit("Text: ", 1)[1].split("\n\nReturn one triple", 1)[0]


def pipe_answer(text):
    """A model answer: one triple per ``X is a Y.`` sentence, with lines that parsing must skip."""
    lines = ["# triples", "", "head | relation | tail", "not a triple", "Same | is-a | same"]
    for sentence in re.split(r"[.\n]", text):
        match = re.match(r"^\s*(?:(?:an?|the)\s+)?(.+?) is an? (.+)$", sentence, re.IGNORECASE)
        if match:
            lines.append(f"{match.group(1).lower()} | subclass of | {match.group(2)}")
    lines.append("Paris | type | City")
    return "\n".join(lines)


def chat_response(text):
    """An OpenAI chat completion with one answer."""
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text))])


@pytest.fixture
def mock_openai():
    """Patch the OpenAI client: each prompt gets ``pipe_answer`` for its document."""
    with patch(f"{MODULE}.OpenAI") as mock_client:
        mock_client.return_value.chat.completions.create.side_effect = (
            lambda **request: chat_response(pipe_answer(document_of(request["messages"][0]["content"]))))
        yield mock_client


@pytest.fixture
def mock_sleep():
    """Patch the pauses between retries."""
    with patch(f"{MODULE}.time.sleep") as sleep:
        yield sleep


@pytest.fixture
def learner(mock_openai):
    """A loaded learner with two examples per prompt."""
    learner = XuanJiFSLearner(model_id="test-model", api_key="test-key", examples_per_prompt=2)
    learner.load()
    return learner


def requests_sent(mock_openai):
    """The requests that the patched client received."""
    return [call.kwargs for call in mock_openai.return_value.chat.completions.create.call_args_list]


@pytest.mark.parametrize("settings, message", [
    ({"prompt_template": "{title}"}, "prompt_template must contain {text}"),
    ({"prompt_template": "{text} {examples}"}, "unknown placeholders {examples}"),
    ({"prompt_template": "{text} }"}, "not a valid template"),
    ({"examples_section_template": "none"}, "must contain {examples}"),
    ({"example_template": "{number} {extra}"}, "unknown placeholders {extra}"),
    ({"retrieval_score_weights": {"tfidf": 1.0}}, "needs exactly the scores"),
])
def test_settings_are_checked(settings, message):
    """Wrong templates and weights are refused when the learner is created."""
    with pytest.raises(ValueError, match=message):
        XuanJiFSLearner(**settings)


def test_get_config_has_no_api_key():
    """get_config returns copies of every setting except the API key, and builds the same learner again."""
    learner = XuanJiFSLearner(api_key="secret", examples_per_prompt=3, relations_to_keep=["is-a"])
    config = learner.get_config()
    assert "api_key" not in config and config["examples_per_prompt"] == 3 and config["relations_to_keep"] == {"isa"}
    config["domain_keywords"]["food"].add("tofu")
    assert "tofu" not in learner.domain_keywords["food"]
    assert XuanJiFSLearner(**learner.get_config()).get_config() == learner.get_config()


def test_load_passes_only_the_given_settings(mock_openai):
    """load always sets the timeout, and the key and address only when they are given."""
    XuanJiFSLearner(request_timeout=5.0).load()
    learner = XuanJiFSLearner(api_key="test-key", base_url="http://localhost:8000/v1")
    learner.load(model_id="other-model")
    assert mock_openai.call_args_list[0].kwargs == {"timeout": 5.0}
    assert mock_openai.call_args_list[1].kwargs == {"timeout": 120.0, "api_key": "test-key",
                                                    "base_url": "http://localhost:8000/v1"}
    assert learner.model_id == "other-model"


def test_steps_need_fit_and_load(mock_openai):
    """The model needs load, and the examples need fit."""
    learner = XuanJiFSLearner()
    with pytest.raises(RuntimeError, match="Call load"):
        learner.call_llm("hello")
    with pytest.raises(RuntimeError, match="Call fit"):
        learner.find_similar_examples("Title", "text")
    with pytest.raises(RuntimeError, match="Call fit"):
        learner.predict([record("x", "T", "text")], task="ontology_construction", ontologizer=False)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    with pytest.raises(RuntimeError, match="Call load"):
        learner.extract_triples("Title: T\n\nContent: text")


@pytest.mark.parametrize("records, message", [
    ([], "at least one labeled training record"),
    ([record("x", "T", "text")], "need 'primitive-ontology-triples'"),
])
def test_fit_needs_labeled_records(records, message):
    """fit needs at least one record, each with its triples."""
    with pytest.raises(ValueError, match=message):
        XuanJiFSLearner().fit(records, task="ontology_construction", ontologizer=False)


def test_expansion_is_not_supported():
    """Ontology expansion raises NotImplementedError."""
    with pytest.raises(NotImplementedError, match="ontology construction only"):
        XuanJiFSLearner().fit(TRAIN, task="ontology_expansion", ontologizer=False)
    with pytest.raises(NotImplementedError):
        XuanJiFSLearner().predict(TRAIN, task="ontology_expansion", ontologizer=False)


def test_fit_picks_varied_fixed_examples():
    """The fixed examples start with the best documents with instance-of, other and mixed relations."""
    learner = XuanJiFSLearner(fixed_example_pool_size=4)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    assert [doc["id"] for doc in learner.fixed_examples] == ["mixed", "other", "isa", "inst"]
    assert learner.fixed_examples[0] == {"id": "mixed", "title": "Cheeses",
                                         "text": "Cheddar is a cheese. Brie is a cheese.",
                                         "triples": TRAIN[2][TARGET]}
    learner = XuanJiFSLearner(fixed_example_pool_size=2)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    assert [doc["id"] for doc in learner.fixed_examples] == ["mixed", "other"]


def test_fixed_examples_take_their_title_and_text_from_any_context():
    """Contexts without a Content line, without text or without a title are read too; texts are cut to 4000."""
    train = [{"id": "a", "context": "Title: Plain\n\nNo content prefix.", TARGET: [["x", "is-a", "y"]]},
             {"id": "b", "context": "Title: Only a title", TARGET: [["p", "type", "q"]]},
             {"id": "c", "context": "Untitled " + "word " * 1000, TARGET: [["m", "rdf:type", "n"]]}]
    learner = XuanJiFSLearner(fixed_example_pool_size=3)
    learner.fit(train, task="ontology_construction", ontologizer=False)
    by_id = {doc["id"]: doc for doc in learner.fixed_examples}
    assert (by_id["a"]["title"], by_id["a"]["text"]) == ("Plain", "No content prefix.")
    assert (by_id["b"]["title"], by_id["b"]["text"]) == ("Only a title", "Title: Only a title")
    assert by_id["c"]["title"] == "" and len(by_id["c"]["text"]) == 4000


def test_max_train_records_prefers_varied_relations():
    """With max_train_records, records with other relations come first, then mixed ones, then the rest."""
    train = TRAIN + [record("other2", "Parts", "A leaf is part of a tree.", [["leaf", "part_of", "tree"]]),
                     record("typed", "Units", "The metre is a unit.", [["metre", "type", "unit"],
                                                                        ["unit", "subclass of", "quantity"]])]
    learner = XuanJiFSLearner(max_train_records=3, fixed_example_pool_size=10)
    learner.fit(train, task="ontology_construction", ontologizer=False)
    assert {doc["id"] for doc in learner.fixed_examples} == {"other", "other2", "mixed"}
    learner = XuanJiFSLearner(max_train_records=10, fixed_example_pool_size=10)
    learner.fit(train, task="ontology_construction", ontologizer=False)
    assert {doc["id"] for doc in learner.fixed_examples} == {"other", "other2", "mixed", "typed", "inst", "isa"}


def test_construction_end_to_end(learner, mock_openai):
    """predict sends one prompt per record with the fixed examples, and keeps the corrected taxonomic triples."""
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    test = [record("doc-1", "Fruits", "An apple is a fruit.\nParis is a city."),
            {"id": "doc-2", "context": "Title: Wine\n\nRed wine is a wine."}]
    predictions = learner.predict(test, task="ontology_construction", ontologizer=False)
    requests = requests_sent(mock_openai)
    assert len(requests) == 2
    assert requests[0]["model"] == "test-model" and requests[0]["stream"] is False
    assert requests[0]["max_completion_tokens"] == 32768 and "extra_body" not in requests[0]
    prompt = requests[0]["messages"][0]["content"]
    assert prompt.startswith("Here are examples:\nExample 1:\nTitle: Cheeses") and "Example 3:" not in prompt
    assert "Title: Fruits\nText: An apple is a fruit.\nParis is a city." in prompt
    assert predictions == [
        {"id": "doc-1", TARGET: [["Paris", "instance-of", "city"], ["apple", "is-a", "fruit"],
                                 ["Paris", "is-a", "city"]]},
        {"id": "doc-2", TARGET: [["Paris", "instance-of", "City"], ["Red wine", "is-a", "wine"]]}]


def test_predict_reads_titles_and_texts_of_any_form(learner, mock_openai):
    """A context with only a title, or without a title, is sent as text with an empty title."""
    learner.fit(TRAIN, task="ontology_construction")
    learner.predict({"id": "a", "context": "Title: A cat is a pet."}, task="ontology_construction", ontologizer=False)
    learner.predict([{"id": "b", "context": "A dog is a pet."}], task="ontology_construction")
    prompts = [request["messages"][0]["content"] for request in requests_sent(mock_openai)]
    assert "Title: \nText: A cat is a pet.\n" in prompts[0] and "Title: \nText: A dog is a pet.\n" in prompts[1]


def test_extract_triples_for_any_text(learner):
    """extract_triples returns the corrected triples of one text."""
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    assert learner.extract_triples("Title: Units\n\nContent: A metre is a length unit.") == [
        ["Paris", "instance-of", "City"], ["metre", "is-a", "length unit"]]


def test_similar_examples_in_predict(mock_openai):
    """With retrieve_similar_examples, each prompt shows the training documents most similar to it."""
    learner = XuanJiFSLearner(api_key="test-key", examples_per_prompt=1, retrieve_similar_examples=True)
    learner.load()
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    learner.predict([record("q", "Cheeses", "Gouda is a cheese.")], task="ontology_construction", ontologizer=False)
    assert "Example 1:\nTitle: Cheeses\n" in requests_sent(mock_openai)[0]["messages"][0]["content"]


def domain_train():
    """Training documents about food, cars and a subject without keywords, with names in them."""
    return [record("food", "Cheese Making", "Cheddar is a hard cheese made from milk in Somerset.",
                   [["Cheddar", "is-a", "cheese"], ["Cheddar", "type", "dairy"], ["milk", "derives from", "cow"]]),
            record("cars", "Car Engines", "A diesel engine is an engine of a car, truck or vehicle.",
                   [["diesel engine", "is-a", "engine"]]),
            {"id": "plain", "context": "Title: Somerset Notes\n\nSomerset cheese notes without other words.",
             TARGET: [["Somerset", "instance-of", "county"]]},
            {"id": "untitled", "context": "Gouda cheese from Holland.", TARGET: [["Gouda", "is-a", "cheese"]]},
            {"id": "bare", "context": "Title: Cheese shop", TARGET: [["shop", "is-a", "store"]]}]


def test_find_similar_examples_ranks_by_all_four_scores():
    """Similar documents are ranked by shared words, subject, names and triples, and cut to the example limits."""
    learner = XuanJiFSLearner(retrieve_similar_examples=True, max_example_chars=20, max_example_triples=2,
                              fixed_example_pool_size=5)
    learner.fit(domain_train(), task="ontology_construction", ontologizer=False)
    examples = learner.find_similar_examples("Cheese Making", "Somerset Cheddar is a hard cheese from milk, "
                                                                "GAZ_00522818.", k=5)
    assert examples[0] == {"id": "food", "title": "Cheese Making", "text": "Cheddar is a hard ch",
                           "triples": [["Cheddar", "is-a", "cheese"], ["Cheddar", "type", "dairy"]]}
    assert {doc["id"] for doc in examples} == {"food", "cars", "plain", "untitled", "bare"}
    assert len(learner.find_similar_examples("Cheese Making", "Cheddar cheese.")) == 5


@pytest.mark.parametrize("weights, first", [
    ({"tfidf": 0.0, "domain": 0.0, "entities": 1.0, "density": 0.0}, "plain"),
    ({"tfidf": 1.0, "domain": 0.0, "entities": 0.0, "density": 0.0}, "plain"),
])
def test_retrieval_score_weights_change_the_ranking(weights, first):
    """Each score can decide the ranking on its own."""
    learner = XuanJiFSLearner(retrieve_similar_examples=True, retrieval_score_weights=weights)
    learner.fit(domain_train(), task="ontology_construction", ontologizer=False)
    assert learner.find_similar_examples("Somerset Notes", "Somerset cheese notes.", k=1)[0]["id"] == first


def test_domain_scores_for_same_other_and_unknown_subjects():
    """A car document scores lower than a document without a subject for a food query, which scores lower than food."""
    weights = {"tfidf": 0.0, "domain": 1.0, "entities": 0.0, "density": 0.0}
    learner = XuanJiFSLearner(retrieve_similar_examples=True, retrieval_score_weights=weights,
                              min_tfidf_similarity=0.0, fixed_example_pool_size=1)
    train = [record("cars", "Car Engines", "A diesel engine of a car, truck and vehicle.", [["a", "is-a", "b"]]),
             record("none", "Notes", "Plain notes about engines and cheese.", [["c", "is-a", "d"]]),
             record("food", "Cheese", "A cheese made from milk with salt.", [["e", "is-a", "f"]])]
    learner.fit(train, task="ontology_construction", ontologizer=False)
    ranked = learner.find_similar_examples("Cheese", "Cheese from milk and butter with engines and car.", k=3)
    assert [doc["id"] for doc in ranked] == ["food", "none", "cars"]


def test_too_dissimilar_documents_are_replaced_by_fixed_examples():
    """Documents below min_tfidf_similarity are skipped, and fixed examples fill the gap."""
    learner = XuanJiFSLearner(retrieve_similar_examples=True, min_tfidf_similarity=0.99, fixed_example_pool_size=3)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    assert learner.find_similar_examples("Cheeses", "Cheddar is a cheese.", k=2) == learner.fixed_examples[:2]
    learner = XuanJiFSLearner(retrieve_similar_examples=True, fixed_example_pool_size=4, examples_per_prompt=3)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    examples = learner.find_similar_examples("Cheeses", "Cheddar is a cheese. Brie is a cheese.")
    assert len(examples) == 3 and examples[0]["id"] == "mixed" and len({doc["id"] for doc in examples}) == 3


def test_without_usable_words_the_fixed_examples_are_used():
    """If the training texts have no usable words, there is no index and the fixed examples are returned."""
    train = [{"id": "x", "context": "a b c 12", TARGET: [["a", "is-a", "b"]]}]
    learner = XuanJiFSLearner(retrieve_similar_examples=True)
    learner.fit(train, task="ontology_construction", ontologizer=False)
    assert learner.find_similar_examples("", "anything") == learner.fixed_examples


def test_other_tfidf_errors_are_raised():
    """A TF-IDF error that is not about an empty vocabulary is raised."""
    with pytest.raises(ValueError):
        XuanJiFSLearner(retrieve_similar_examples=True, tfidf_ngram_range=(2, 1)).fit(
            TRAIN, task="ontology_construction", ontologizer=False)


def test_set_retrieve_similar_examples_builds_the_index_once():
    """Switching similar examples on after fit builds the index; before fit, or when built, it does not."""
    learner = XuanJiFSLearner(examples_per_prompt=1, fixed_example_pool_size=1)
    learner.set_retrieve_similar_examples(False)
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    assert learner.find_similar_examples("Trees", "An oak is a tree.") == learner.fixed_examples
    with patch(f"{MODULE}.TfidfVectorizer", wraps=xuanji.TfidfVectorizer) as vectorizer:
        learner.set_retrieve_similar_examples(True)
        learner.set_retrieve_similar_examples(True)
    assert vectorizer.call_count == 1 and learner.retrieve_similar_examples is True
    assert learner.find_similar_examples("Trees", "An oak is a tree.")[0]["id"] == "isa"
    early = XuanJiFSLearner()
    early.set_retrieve_similar_examples(1)
    assert early.retrieve_similar_examples is True


def test_format_examples_and_build_prompt():
    """Examples follow example_template, within the limits; build_prompt fills the template and cuts the text."""
    learner = XuanJiFSLearner(examples_per_prompt=2, max_example_chars=5, max_example_triples=1,
                              prompt_template="{examples_section}[{title}]{text}", max_document_chars=4,
                              examples_section_template="E:{examples}",
                              example_template="{number}.{title}/{text}/{triples}")
    documents = [{"title": "T1", "text": "abcdefgh", "triples": [["a", "is-a", "b"], ["c", "is-a", "d"]]},
                 {"text": "xy", "triples": []}, {"title": "T3", "text": "unused", "triples": []}]
    assert learner.format_examples(documents) == "1.T1/abcde/a | is-a | b\n2./xy/(none)"
    assert learner.format_examples([]) == ""
    assert learner.build_prompt("cheddar", "Cheese") == "[Cheese]ched"
    assert learner.build_prompt("cheddar", examples=documents[1:2]) == "E:1./xy/(none)[]ched"


@pytest.mark.parametrize("raw, relation, expected", [
    ("Apple | is-a | Fruit\nhead | relation | tail\nx | is-a | X", None, [("Apple", "is-a", "Fruit")]),
    ("# note\n\n a | is-a | b \nc | part of | d\ne | f", None, [("a", "is-a", "b"), ("c", "part of", "d")]),
    ("a | IS-A | b\nc | part of | d", "is-a", [("a", "IS-A", "b")]),
    ("Term | Instance-Of | Type", None, []),
])
def test_parse_triples(raw, relation, expected):
    """Lines with three parts are read; comments, self links and the prompt's own examples are skipped."""
    assert XuanJiFSLearner().parse_triples(raw, relation=relation) == expected


def test_relation_synonyms_are_renamed_in_predict(learner, mock_openai):
    """Synonyms of instance-of and is-a are renamed, and other relations dropped, in the order instance, is-a."""
    learner.fit(TRAIN, task="ontology_construction", ontologizer=False)
    mock_openai.return_value.chat.completions.create.side_effect = None
    mock_openai.return_value.chat.completions.create.return_value = chat_response(
        "dog | subtype of | animal\nrex | instanciates | dog\ncat | is a | animal\ntom | rdf_type | cat\n"
        "tail | part of | dog\nfido | rdf:type | dog")
    assert learner.extract_triples("Title: Pets\n\nContent: Some pets.") == [
        ["rex", "instance-of", "dog"], ["tom", "instance-of", "cat"], ["dog", "is-a", "animal"],
        ["cat", "is-a", "animal"], ["fido", "rdf:type", "dog"]]


def test_call_llm_sends_the_settings_and_strips_the_answer(mock_openai):
    """call_llm sends one user message; disable_thinking adds the thinking switch; empty answers give ''."""
    learner = XuanJiFSLearner(model_id="m", temperature=0.4, max_new_tokens=10, disable_thinking=True)
    learner.load()
    mock_openai.return_value.chat.completions.create.side_effect = [chat_response("  a | is-a | b \n"),
                                                                    chat_response(None)]
    assert learner.call_llm("prompt") == "a | is-a | b"
    assert learner.call_llm("prompt") == ""
    assert requests_sent(mock_openai)[0] == {"model": "m", "messages": [{"role": "user", "content": "prompt"}],
                                             "max_completion_tokens": 10, "temperature": 0.4, "stream": False,
                                             "extra_body": {"thinking": {"type": "disabled"}}}


def test_busy_api_errors_are_retried_with_growing_pauses(mock_openai, mock_sleep):
    """Rate limits, connection errors and timeouts are retried, with pauses 2, 4, 8 ... up to 30 seconds."""
    learner = XuanJiFSLearner(max_request_attempts=7)
    learner.load()
    rate_limit = RateLimitError("slow down", response=httpx.Response(429, request=REQUEST), body=None)
    errors = [rate_limit, APIConnectionError(request=REQUEST)] + [APITimeoutError(request=REQUEST)] * 4
    mock_openai.return_value.chat.completions.create.side_effect = errors + [chat_response("ok")]
    assert learner.call_llm("prompt") == "ok"
    assert [call.args[0] for call in mock_sleep.call_args_list] == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


@pytest.mark.parametrize("message", ["Too Many Requests", "Rate limit reached", "Request timeout",
                                     "Service temporarily unavailable", "upstream_error", "request_failed",
                                     "Invalid request parameter (request id: 42)"])
def test_errors_that_say_the_api_is_busy_are_retried(mock_openai, mock_sleep, message):
    """Other errors whose message says the API is busy are retried too."""
    learner = XuanJiFSLearner()
    learner.load()
    mock_openai.return_value.chat.completions.create.side_effect = [Exception(message), chat_response("ok")]
    assert learner.call_llm("prompt") == "ok" and mock_sleep.call_count == 1


def test_other_errors_and_the_last_attempt_are_raised(mock_openai, mock_sleep):
    """Other errors are raised at once, and a busy error is raised after the last attempt."""
    learner = XuanJiFSLearner(max_request_attempts=2)
    learner.load()
    create = mock_openai.return_value.chat.completions.create
    create.side_effect = [ValueError("bad request")]
    with pytest.raises(ValueError, match="bad request"):
        learner.call_llm("prompt")
    create.side_effect = [APITimeoutError(request=REQUEST)] * 2
    with pytest.raises(APITimeoutError):
        learner.call_llm("prompt")
    create.side_effect = [Exception("rate limit")] * 2
    with pytest.raises(Exception, match="rate limit"):
        learner.call_llm("prompt")
    assert mock_sleep.call_count == 2


def test_no_attempts_means_no_answer(mock_openai):
    """With max_request_attempts=0 nothing is sent and the answer is ''."""
    learner = XuanJiFSLearner(max_request_attempts=0)
    learner.load()
    assert learner.call_llm("prompt") == ""
    mock_openai.return_value.chat.completions.create.assert_not_called()


def test_correct_triples_copies_entities_as_the_text_writes_them():
    """Entities are respelled as in the text: exact, ignoring case, or with other spacing; unknown ones stay."""
    text = "The Green Pea and the frozen   blueberry are foods."
    triples = [("green pea", "is-a", "food"), ["Frozen Blueberry", "is-a", "Food"], ["", "is-a", "x"],
               ["kiwi", "is-a", "fruit"], ["too", "short"]]
    assert XuanJiFSLearner().correct_triples(triples, text=text) == [
        ["Green Pea", "is-a", "food"], ["frozen   blueberry", "is-a", "food"], ["", "is-a", "x"],
        ["kiwi", "is-a", "fruit"]]
    assert XuanJiFSLearner().correct_triples([["kiwi", "is-a", "fruit"]], text="Nothing here.") == [
        ["kiwi", "is-a", "fruit"]]


def test_overview_titles_add_the_disease_parent():
    """In an 'Overview of X diseases' document, diseases with an is-a parent also get 'X disease'."""
    triples = [["glaucoma disease", "is-a", "disorder"], ["cataract", "is-a", "lens problem"],
               ["eye disease", "is-a", "disease"], ["dry eye syndrome", "is-a", "eye disease"],
               ["retina", "part of", "eye"], ["pink eye", "is-a", "infection"],
               ["glaucoma disease", "is-a", "eye disease"]]
    learner = XuanJiFSLearner(relations_to_keep=["is-a"])
    corrected = learner.correct_triples([list(t) for t in triples], title="Overview of Eye diseases")
    assert corrected == [t for t in triples if t[1] == "is-a"] + [["cataract", "is-a", "eye disease"]]
    for title in ("Eye diseases", "Overview of   diseases"):
        assert learner.correct_triples([list(t) for t in triples], title=title) == [t for t in triples
                                                                                    if t[1] == "is-a"]


def test_size_hierarchies_get_the_skipped_link():
    """[A, is-a, B size] and [B size, is-a, C size] add [A, is-a, C size], unless it exists or loops."""
    triples = [["big", "is-a", "big size"], ["big size", "is-a", "clothing size"], ["big size", "is-a", "label"],
               ["small", "is-a", "small size"], ["small size", "is-a", "clothing size"],
               ["small", "is-a", "clothing size"], ["tiny size", "is-a", "mini size"], ["mini size", "is-a", "tiny size"]]
    assert XuanJiFSLearner().correct_triples([list(t) for t in triples]) == triples + [["big", "is-a", "clothing size"]]


def test_acronyms_in_brackets_become_equivalent_classes():
    """Acronyms explained in brackets, either way round, give equivalent-class triples once."""
    text = ("Body Mass Index (BMI) is used. BMI (body mass index) again. WHO (World Health Organization) is old. "
            "dna (deoxyribose nucleic acid) here. RNA (ribo nucleic acid) not listed. NASA (National Space Agency).")
    triples = [["who", "is-a", "organisation"], ["bmi", "is-a", "measure"],
               ["dna", "equivalent class", "deoxyribose nucleic acid"]]
    learner = XuanJiFSLearner(relations_to_keep=["is-a", "equivalent class"])
    assert learner.correct_triples(triples, text=text) == [
        ["WHO", "is-a", "organisation"], ["BMI", "is-a", "measure"],
        ["dna", "equivalent class", "deoxyribose nucleic acid"], ["bmi", "equivalent class", "body mass index"],
        ["who", "equivalent class", "world health organization"]]


def test_instance_of_retagging_rules():
    """Element instances in element documents, named individuals and listed pairs are retagged."""
    triples = [["Iron", "instance-of", "Elements"], ["Gold", "instance-of", "metal"], ["Zinc", "is-a", "element"],
               ["representative_cube", "instance-of", "named individual"],
               ["Refractive Index", "instance-of", "Named Individual"], ["other", "instance-of", "named individual"],
               ["Relative Humidity Set", "instance-of", "relative_humidity"], ["x", "is-a", "named individual"]]
    assert XuanJiFSLearner().correct_triples(triples, title="Chemical Elements of Earth") == [
        ["Iron", "is-a", "element"], ["Gold", "instance-of", "metal"], ["Zinc", "is-a", "element"],
        ["cube", "instance-of", "cube"], ["Refractive Index", "instance-of", "refractive index"],
        ["other", "instance-of", "named individual"], ["Relative Humidity Set", "is-a", "relative_humidity"],
        ["x", "is-a", "named individual"]]
    assert XuanJiFSLearner().correct_triples([["Iron", "instance-of", "element"]], title="Metals") == [
        ["Iron", "instance-of", "element"]]


def test_spelling_rules():
    """Spelling corrections, 'N mya', 'foodproduct' and document file names are fixed."""
    triples = [["Minerals", "is-a", "thing"], ["Jurassic", "instance-of", "150 MYA"],
               ["Dairy foodproduct", "is-a", "Foodproduct"], ["led lamp rdf", "instance-of", "document"],
               ["My File.TTL", "instance-of", "Document"], ["plain doc", "instance-of", "document"],
               ["a.ttl", "instance-of", "document"], ["led lamp rdf", "is-a", "document"]]
    learner = XuanJiFSLearner(entity_spelling_corrections={"MINERALS": "mineral"})
    assert learner.correct_triples(triples) == [
        ["mineral", "is-a", "thing"], ["Jurassic", "instance-of", "150mya"],
        ["Dairy food product", "is-a", "food product"], ["led_lamp.rdf", "instance-of", "document"],
        ["my_file.ttl", "instance-of", "Document"], ["plain_doc", "instance-of", "document"],
        ["a.ttl", "instance-of", "document"], ["led lamp rdf", "is-a", "document"]]


def test_flux_and_action_bridges():
    """Known links between flux types and to 'action' are added once, never as self links."""
    triples = [["radiative flux", "is-a", "energy flux"], ["solar flux", "is-a", "radiative flux"],
               ["energy flux", "is-a", "radiative flux"], ["heat flux density", "is-a", "flux density"],
               ["mass flux density", "is-a", "flux density"], ["mass flux density", "is-a", "flux"],
               ["walk", "is-a", "move action"], ["move action", "is-a", "action"], ["move action", "is-a", "verb"],
               ["action", "is-a", "move action"], ["run", "is-a", "move action"], ["run", "is-a", "action"]]
    assert XuanJiFSLearner().correct_triples([list(t) for t in triples]) == triples + [
        ["solar flux", "is-a", "energy flux"], ["heat flux density", "is-a", "flux"], ["walk", "is-a", "action"]]
    assert XuanJiFSLearner().correct_triples([["solar flux", "is-a", "radiative flux"]]) == [
        ["solar flux", "is-a", "radiative flux"]]


def test_text_rules_find_other_relations():
    """The regular-expression rules add relations from the text, skipping generic, small, long or is-a phrases."""
    text = "\n".join(["The wheel is part of the car.", "The wheel is part of the car.", "Example is part of a figure.",
                      "It is part of this.", "A dog is a part of the pack.", "tofu is same as tofu.",
                      ") is part of car.", "x" * 130 + " has part bolt.", "Milk derives from cows.",
                      "An engine consists of pistons."])
    learner = XuanJiFSLearner(relations_to_keep=KEEP_ALL)
    assert learner.correct_triples([["wheel", "part of", "car"]], text=text) == [
        ["wheel", "part of", "car"], ["engine", "consists of", "pistons"], ["Milk", "derives from", "cows"]]
    assert XuanJiFSLearner().correct_triples([], text=text) == []


def test_opposite_words_give_disjoint_triples():
    """Entities starting or ending with opposite words get a disjointwith triple, unless they are already linked."""
    learner = XuanJiFSLearner(relations_to_keep=KEEP_ALL, opposite_word_pairs=[("benign", "malignant"),
                                                                                ("acute", "chronic")])
    triples = [["benign tumor", "is-a", "tumor"], ["malignant tumor", "is-a", "tumor"]]
    assert learner.correct_triples(triples) == triples + [["benign tumor", "disjointwith", "malignant tumor"]]
    linked = [["acute pain", "is-a", "pain"], ["chronic pain", "disjointwith", "acute pain"]]
    assert learner.correct_triples(linked) == linked
    assert XuanJiFSLearner(opposite_word_pairs=[("benign", "malignant")]).correct_triples(triples) == triples


def test_docstring_examples():
    """The examples in the docstrings give the results they show."""
    assert doctest.testmod(xuanji).failed == 0
