import json
import logging
import random
import re
import threading
from collections import Counter
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, patch

from ontolearner.data_structure import (Document, NonTaxonomicRelation, NonTaxonomicRelations, OntologyData,
                                        PseudoSentence, SyntheticText2OntoData, TypeTaxonomies)
from ontolearner.text2onto import SyntheticDataPreprocessor

MODULE = "ontolearner.text2onto.preprocessing"
TRIPLES = "primitive-ontology-triples"
INITIAL = "initial-primitive-ontology-triples"
EXTENDED = "extended-primitive-ontology-triples"
PARAGRAPH_PREFIX = SyntheticDataPreprocessor.CONTEXT_CLEANING_PROMPT.split("{context}")[0]


class ScriptedAnswers:
    """The answers of a fake OpenAI client, step by step. The text cleaning echoes the text, the label cleaning
    splits CamelCase, the judge rates a text with ``UNSUPPORTED`` as ``not_aligned``, and the deep cleaning returns
    the context unchanged. ``fail[step] = n`` makes the next ``n`` requests of that step raise."""

    def __init__(self):
        self.fail = Counter()
        self.steps = []
        self.threads = []
        self.lock = threading.Lock()
        self.answers = {
            "clean_paragraph": lambda prompt: {"paragraph": prompt[len(PARAGRAPH_PREFIX):].strip()},
            "clean_phrase": lambda prompt: {"phrase": re.sub(r"([a-z])([A-Z])", r"\1 \2",
                                                             prompt.rsplit("Input:\n", 1)[1].strip()).lower()},
            "annotation": lambda prompt: ({"alignment": "not_aligned", "rating": 1, "rational": "off topic"}
                                          if "UNSUPPORTED" in prompt else
                                          {"alignment": "aligned", "rating": 5, "rational": "supported"}),
            "deep_clean": lambda payload: json.dumps({"context_cleaned": payload["context"], "entity_corrections": {}}),
        }

    def count(self, step):
        return self.steps.count(step)

    def __call__(self, **request):
        step = request["tool_choice"]["function"]["name"] if "tools" in request else "deep_clean"
        with self.lock:
            self.steps.append(step)
            self.threads.append(threading.current_thread().name)
            failing = self.fail[step] > 0
            if failing:
                self.fail[step] -= 1
        if failing:
            raise ConnectionError(f"{step} is down")
        prompt = request["messages"][-1]["content"]
        if step == "deep_clean":
            return MagicMock(choices=[MagicMock(message=MagicMock(content=self.answers[step](json.loads(prompt))))])
        call = MagicMock(function=MagicMock(arguments=json.dumps(self.answers[step](prompt))))
        return MagicMock(choices=[MagicMock(message=MagicMock(tool_calls=[call]))])


def fake_client():
    """A MagicMock OpenAI client whose answers come from ``ScriptedAnswers``."""
    client = MagicMock()
    client.script = ScriptedAnswers()
    client.chat.completions.create.side_effect = client.script
    return client


def requests_of(client, step):
    """The requests a fake client got for one step."""
    return [call.kwargs for call, name in zip(client.chat.completions.create.call_args_list, client.script.steps)
            if name == step]


def make_synthetic_data():
    """Three documents with their pseudo-sentences, and one document without any."""
    batches = [
        PseudoSentence(id="0", pseudo_sentences=["Person is subclass of Agent", "Organization is subclass of Agent",
                                                 "Group is subclass of Agent", "Alice is instance of Person",
                                                 "Alice knows Bob"],
                       terms=["Alice"], types=["Person", "Organization", "Group", "Agent"]),
        PseudoSentence(id="1", pseudo_sentences=["Image is subclass of Document"], terms=[],
                       types=["Image", "Document"]),
        PseudoSentence(id="2", pseudo_sentences=["OnlineChatAccount is subclass of OnlineAccount",
                                                 "OnlineGamingAccount is subclass of OnlineAccount"],
                       terms=[], types=["OnlineChatAccount", "OnlineGamingAccount", "OnlineAccount"]),
    ]
    docs = [Document(id="0", title="Agents", text="People, organizations and groups are agents. Alice is a person."),
            Document(id=1, title="Images", text="An image is a kind of document."),
            Document(id="2", title="Accounts", text="UNSUPPORTED text about something else."),
            Document(id="9", title="Orphan", text="A document without pseudo-sentences.")]
    return SyntheticText2OntoData(child_to_parent={}, pseudo_sentences=batches, generated_docs=docs)


def make_ontology():
    """An ontology with one relation between two types of the first document."""
    relations = [NonTaxonomicRelation(head="Person", relation="memberOf", tail="Group"),
                 NonTaxonomicRelation(head="Image", relation="depicts", tail="Agent")]
    return OntologyData(term_typings=[], type_taxonomies=TypeTaxonomies(types=[], taxonomies=[]),
                        type_non_taxonomic_relations=NonTaxonomicRelations(types=[], relations=[],
                                                                           non_taxonomies=relations))


def make_preprocessor(client=None, **settings):
    """A preprocessor with a fake client, working in one thread unless max_workers is given."""
    settings.setdefault("max_workers", 1)
    return SyntheticDataPreprocessor(client=client or fake_client(), **settings)


@pytest.fixture
def mock_sleep():
    """Patch the pauses between retries."""
    with patch(f"{MODULE}.time.sleep") as sleep:
        yield sleep


def waits(mock_sleep):
    """The pauses that were made, in seconds."""
    return [call.args[0] for call in mock_sleep.call_args_list]


def test_the_constructor_checks_its_settings():
    """A client is needed, and the task and relation style must be known ones."""
    with pytest.raises(ValueError, match="client"):
        SyntheticDataPreprocessor(client=None)
    with pytest.raises(ValueError, match="task"):
        SyntheticDataPreprocessor(client=MagicMock(), task="term_typing")
    with pytest.raises(ValueError, match="relation_style"):
        SyntheticDataPreprocessor(client=MagicMock(), relation_style="camel")
    preprocessor = SyntheticDataPreprocessor(client=MagicMock(), task="ontology_expansion", relation_style=None)
    assert preprocessor.task == "ontology_expansion" and preprocessor.relation_style is None
    assert preprocessor.label_cache == {"disjointWith": "disjoint with"}


def test_preprocess_construction_runs_every_step_and_drops_unaligned_documents(caplog):
    """preprocess cleans texts and labels, deep-cleans, rates and filters, and returns construction samples."""
    client = fake_client()
    with caplog.at_level(logging.WARNING, logger=MODULE):
        samples = make_preprocessor(client).preprocess(make_synthetic_data(), make_ontology())
    assert client.script.count("clean_paragraph") == 3 and client.script.count("deep_clean") == 3
    assert client.script.count("annotation") == 3 and client.script.count("clean_phrase") == 11
    assert "No pseudo-sentence batch for document 9" in caplog.text
    assert "Unrecognised pseudo-sentence: 'Alice knows Bob'" in caplog.text
    assert [sample["context"].split(" \n")[0] for sample in samples] == ["Title: Agents", "Title: Images"]
    agents = samples[0]
    assert set(agents) == {"id", "context", "terms", "types", TRIPLES}
    assert agents[TRIPLES] == [["person", "is-a", "agent"], ["organization", "is-a", "agent"],
                               ["group", "is-a", "agent"], ["alice", "instance-of", "person"],
                               ["person", "member-of", "group"]]
    assert agents["terms"] == ["alice"] and agents["types"] == ["person", "organization", "group", "agent"]
    assert samples[1][TRIPLES] == [["image", "is-a", "document"]]


def test_preprocess_expansion_splits_the_triples():
    """For expansion, each record's triples are split, and records with nothing to add are dropped."""
    samples = make_preprocessor(task="ontology_expansion").preprocess(make_synthetic_data(), make_ontology())
    assert len(samples) == 1
    sample = samples[0]
    assert set(sample) == {"id", "context", "terms", "types", INITIAL, EXTENDED}
    assert len(sample[INITIAL]) == 3 and len(sample[EXTENDED]) == 2
    assert {triple[2] for triple in sample[EXTENDED]} == {"agent"}
    assert sample["terms"] == []
    assert sample["types"] == sorted({triple[0] for triple in sample[EXTENDED]} | {"agent"})


def test_train_and_test_data_get_the_same_steps_and_the_same_split():
    """The same random_state gives the same split, call after call and preprocessor after preprocessor."""
    preprocessor = make_preprocessor(task="ontology_expansion")
    first = preprocessor.preprocess(make_synthetic_data(), make_ontology())
    second = preprocessor.preprocess(make_synthetic_data(), make_ontology())
    other = make_preprocessor(task="ontology_expansion").preprocess(make_synthetic_data(), make_ontology())

    def key(samples):
        return [(s["context"], s[INITIAL], s[EXTENDED]) for s in samples]

    assert key(first) == key(second) == key(other)


def test_preprocess_also_takes_a_list_of_items():
    """preprocess accepts the items of prepare_items as well."""
    preprocessor = make_preprocessor()
    items = preprocessor.prepare_items(make_synthetic_data())
    assert [s[TRIPLES] for s in preprocessor.preprocess(items[1:2], make_ontology())] == [[["image", "is-a", "document"]]]


def test_preprocess_works_in_parallel_in_the_same_order():
    """With several workers, the requests run in threads and the samples keep the documents' order."""
    client = fake_client()
    samples = make_preprocessor(client, max_workers=4).preprocess(make_synthetic_data(), make_ontology())
    assert [sample["context"].split(" \n")[0] for sample in samples] == ["Title: Agents", "Title: Images"]
    assert any(name != threading.main_thread().name for name in client.script.threads)


def test_one_record_is_cleaned_without_threads():
    """A single record is handled in the calling thread, even with several workers."""
    client = fake_client()
    make_preprocessor(client, max_workers=4).deep_clean([{"id": "a", "context": "Brie.", TRIPLES: []}])
    assert client.script.threads == [threading.main_thread().name]


def test_prepare_items_pairs_each_document_with_its_pseudo_sentences(caplog):
    """Documents are paired with the batch of the same id; documents without one are skipped."""
    with caplog.at_level(logging.WARNING, logger=MODULE):
        items = make_preprocessor().prepare_items(make_synthetic_data())
    assert [(item["id"], item["title"]) for item in items] == [("0", "Agents"), (1, "Images"), ("2", "Accounts")]
    assert items[1]["structured_data"] == {"id": "1", "pseudo_sentences": ["Image is subclass of Document"],
                                           "terms": [], "types": ["Image", "Document"]}
    assert "No pseudo-sentence batch for document 9" in caplog.text


def test_prepare_record_builds_triples_from_the_sentences_and_the_ontology():
    """The triples come from the pseudo-sentences and the ontology relations between the document's types."""
    client = fake_client()
    preprocessor = make_preprocessor(client)
    item = preprocessor.prepare_items(make_synthetic_data())[0]
    record = preprocessor.prepare_record(item, make_ontology())
    assert re.fullmatch(r"[0-9a-f]{32}", record["id"])
    assert record["context"] == ("Title: Agents \n\n Content: \n"
                                 "People, organizations and groups are agents. Alice is a person.")
    assert record["terms"] == ["alice"] and record["types"] == ["person", "organization", "group", "agent"]
    assert record[TRIPLES] == [["person", "is-a", "agent"], ["organization", "is-a", "agent"],
                               ["group", "is-a", "agent"], ["alice", "instance-of", "person"],
                               ["person", "member of", "group"]]
    assert client.script.count("clean_paragraph") == 1 and client.script.count("clean_phrase") == 6
    assert preprocessor.prepare_record(item, make_ontology())["id"] != record["id"]


def test_prepare_record_handles_missing_lists_and_an_ontology_without_relations():
    """Missing lists count as empty, and an ontology without relations adds nothing."""
    item = {"title": "Empty", "text": "Nothing here.",
            "structured_data": {"pseudo_sentences": None, "terms": None, "types": None}}
    record = make_preprocessor().prepare_record(item, SimpleNamespace())
    assert (record["terms"], record["types"], record[TRIPLES]) == ([], [], [])


@pytest.mark.parametrize("answer, expected", [
    ({"paragraph": "Cheddar is a cheese."}, "Cheddar is a cheese."),
    ({"paragraph": "   "}, "Cheddaris acheese."),
    ({"other": "x"}, "Cheddaris acheese."),
])
def test_clean_context_uses_the_answer_only_when_it_has_text(answer, expected):
    """A cleaned paragraph replaces the text only when it has text."""
    client = fake_client()
    client.script.answers["clean_paragraph"] = lambda prompt: answer
    assert make_preprocessor(client, model="judge").clean_context("Cheddaris acheese.") == expected
    request = client.chat.completions.create.call_args.kwargs
    assert request["model"] == "judge"
    assert request["messages"] == [{"role": "user", "content": SyntheticDataPreprocessor.CONTEXT_CLEANING_PROMPT
                                    .format(context="Cheddaris acheese.")}]
    assert request["tools"][0]["function"]["name"] == "clean_paragraph"
    assert request["tools"][0]["function"]["parameters"]["required"] == ["paragraph"]
    assert request["tool_choice"] == {"type": "function", "function": {"name": "clean_paragraph"}}


def test_clean_context_keeps_the_text_when_every_request_fails(mock_sleep):
    """After max_retries failed requests, the text is kept; the pauses double."""
    client = fake_client()
    client.script.fail["clean_paragraph"] = 3
    assert make_preprocessor(client, max_retries=3).clean_context("Some text.") == "Some text."
    assert client.script.count("clean_paragraph") == 3 and waits(mock_sleep) == [1, 2]


def test_clean_label_asks_once_per_label_and_skips_taxonomic_relations():
    """Labels are cleaned once and cached; is-a, instance-of and known labels are not sent."""
    client = fake_client()
    preprocessor = make_preprocessor(client)
    assert preprocessor.clean_gold([["CompoundSubstance", "is-a", "Substance"],
                                    ["Water", "instance-of", "CompoundSubstance"],
                                    ["Oil", "disjointWith", "Water"]]) == [
        ["compound substance", "is-a", "substance"], ["water", "instance-of", "compound substance"],
        ["oil", "disjoint with", "water"]]
    assert client.script.count("clean_phrase") == 4
    assert preprocessor.clean_label("CompoundSubstance") == "compound substance"
    assert client.script.count("clean_phrase") == 4
    assert preprocessor.label_cache["CompoundSubstance"] == "compound substance"


def test_clean_label_keeps_a_label_it_cannot_clean(mock_sleep, caplog):
    """An empty or failed answer leaves the label as it is, and it is not cached."""
    client = fake_client()
    client.script.answers["clean_phrase"] = lambda prompt: {"phrase": ""}
    preprocessor = make_preprocessor(client)
    with caplog.at_level(logging.WARNING, logger=MODULE):
        assert preprocessor.clean_label("MadeFrom") == "MadeFrom"
    assert "MadeFrom" not in preprocessor.label_cache
    assert "Label cleaning failed for 'MadeFrom'" in caplog.text
    client.script.fail["clean_phrase"] = 5
    assert preprocessor.clean_label("HasPart") == "HasPart"


@pytest.mark.parametrize("text, strip_backticks, expected", [
    ("a\x07b\x1fc", False, "abc"),
    ("line\\nnext", False, "line\nnext"),
    ("tab\\there", False, "tab here"),
    ('say \\"hi\\" \\\\ ok\\r', False, 'say "hi" \\ ok'),
    ("a <!-- a note\n over lines --> b", False, "a b"),
    ("<b>bold</b> and <br/>text", False, "bold and text"),
    ("fish &amp; chips &#169;", False, "fish chips"),
    ("Result ok. Traceback (most recent call last):\n  File \"x.py\", line 1", False, "Result ok."),
    ('Data {"key": "value"} end', False, "Data end"),
    ("see https://example.org/page?x=1 now", False, "see now"),
    ("wow!!! really??? yes,,,", False, "wow! really? yes,"),
    ("wait..... now", False, "wait... now"),
    ("a -- b --- c", False, "a — b — c"),
    ("He said â€œ yes", False, 'He said " yes'),
    ("a,, b:: c;; d", False, "a, b: c; d"),
    ("the `FooBar` class", True, "the FooBar class"),
    ("the `FooBar` class", False, "the `FooBar` class"),
    ("  a   b\t\tc\n\n\n\nd  ", False, "a b c\n\nd"),
    ("café", False, "café"),
    (None, False, ""),
])
def test_structural_cleanup(text, strip_backticks, expected):
    """Each rule removes or repairs its kind of noise."""
    assert make_preprocessor().structural_cleanup(text, strip_backticks=strip_backticks) == expected


@pytest.mark.parametrize("entity, expected", [
    ("Non-MetalicCompound", "non metalic compound"),
    ("HTMLParser", "html parser"),
    ("made_from", "made from"),
    ("  blood   vessel ", "blood vessel"),
    ("H.PNDSN", "H.PNDSN"),
    ("h. sea", "h.sea"),
    (42, ""),
])
def test_normalize_entity(entity, expected):
    """Entities are split, lowercased and tidied; dotted codes stay as they are."""
    assert make_preprocessor().normalize_entity(entity) == expected


@pytest.mark.parametrize("relation, style, expected", [
    ("madeFrom", "hyphen", "made-from"),
    ("made_from", "hyphen", "made-from"),
    ("made from", "hyphen", "made-from"),
    ("made-from", "snake", "made_from"),
    ("madeFrom", "space", "made from"),
    ("is-a", "hyphen", "is-a"),
    ("isA", "hyphen", "is-a"),
    ("is-a", "snake", "is_a"),
    ("instance-of", "space", "instance-of"),
    ("is_a", "space", "is-a"),
    ("  madeFrom ", None, "madeFrom"),
    (None, "hyphen", ""),
])
def test_normalize_relation(relation, style, expected):
    """Relations are written in the chosen style; is-a and instance-of keep their hyphen."""
    assert make_preprocessor().normalize_relation(relation, style) == expected


def test_normalize_relation_rejects_an_unknown_style():
    """Only the hyphen, snake and space styles are known."""
    with pytest.raises(ValueError, match="relation style"):
        make_preprocessor().normalize_relation("madeFrom", "camel")


def test_normalize_types_lowercases_splits_known_names_and_drops_repeats():
    """Types are lowercased, known glued names are split, and empty types and repeats are dropped."""
    types = ["AmorphousMetal", "amorphousmetal", " Cheese ", "", "   ", None, "cheese", "h.sea", "ElectricCurrent"]
    assert make_preprocessor().normalize_types(types) == ["amorphous metal", "cheese", "h.sea", "electric current"]


@pytest.mark.parametrize("entity, invalid", [
    ("", True), ("a", True), (" b ", True), ("_:b1", True), ("q42", True), ("node_7", True), ("anon_3", True),
    ("tmp_1", True), ("x9", True), ("?x", True), ("42", True), ("3.14", True), ("!!", True),
    ("cheese", False), ("x-ray", False), ("q fever", False), ("Q1 report", False),
])
def test_is_invalid_entity(entity, invalid):
    """Blank nodes, variables, numbers and one-letter entities are invalid."""
    assert make_preprocessor().is_invalid_entity(entity) is invalid


def test_filter_triples_normalizes_drops_invalid_and_removes_repeats():
    """Triples are normalized; invalid, malformed and repeated ones are dropped."""
    triples = [["Person", "isA", "Agent"], ["node_7", "is-a", "Agent"], ["_:b1", "is-a", "Agent"], ["Cheese"],
               ["a", "is-a", "Agent"], ["Person", "is_a", "Agent"], ["42", "madeFrom", "Milk"],
               ["Cheddar", "madeFrom", "Milk"], ("Brie", "made_from", "Milk"), ["Blue Cheese", "", "Cheese"], "abc"]
    assert make_preprocessor().filter_triples(triples) == [["person", "is-a", "agent"], ["cheddar", "made-from", "milk"],
                                                           ["brie", "made-from", "milk"]]
    assert make_preprocessor(relation_style="snake").filter_triples(triples) == [
        ["person", "is_a", "agent"], ["cheddar", "made_from", "milk"], ["brie", "made_from", "milk"]]
    assert make_preprocessor(relation_style=None).filter_triples(triples)[0] == ["person", "isA", "agent"]


def deep_clean_payloads(client):
    """The JSON payloads that the deep cleaning sent to the model."""
    return [json.loads(request["messages"][1]["content"]) for request in requests_of(client, "deep_clean")]


def test_deep_clean_record_runs_every_stage_on_a_copy():
    """The text is tidied, the triples and types normalized, the LLM asked, and the input left as it is."""
    client = fake_client()
    record = {"id": "r1", "context": "Title: `FooBar`   text\x07 <b>x</b>", "terms": ["t"],
              "types": ["AmorphousMetal", "amorphousmetal"],
              TRIPLES: [["FooBar", "isA", "Thing"], ["q1", "is-a", "Thing"], ["FooBar", "is_a", "Thing"]]}
    original = json.loads(json.dumps(record))
    cleaned = make_preprocessor(client, deep_clean_model="cleaner").deep_clean_record(record)
    assert cleaned == {"id": "r1", "context": "Title: FooBar text x", "terms": ["t"], "types": ["amorphous metal"],
                       TRIPLES: [["foo bar", "is-a", "thing"]]}
    assert record == original
    assert deep_clean_payloads(client) == [{"context": "Title: FooBar text x", "flagged_entities": []}]
    request = requests_of(client, "deep_clean")[0]
    assert request["model"] == "cleaner" and request["temperature"] == 0.0
    assert request["response_format"] == {"type": "json_object"}
    assert [message["role"] for message in request["messages"]] == ["system", "user"]


def test_deep_clean_record_skips_the_llm_for_an_empty_text():
    """A record without text gets no request; types that are not a list are left alone."""
    client = fake_client()
    cleaned = make_preprocessor(client).deep_clean_record({"id": "r2", "context": "<b></b>", "types": "cheese",
                                                           TRIPLES: [["Brie", "isA", "Cheese"]]})
    assert cleaned == {"id": "r2", "context": "", "types": "cheese", TRIPLES: [["brie", "is-a", "cheese"]]}
    assert make_preprocessor(client).deep_clean_record({"id": "r3"}) == {"id": "r3", "context": "", TRIPLES: []}
    client.chat.completions.create.assert_not_called()


def test_long_entities_are_flagged_for_the_llm():
    """Entities longer than max_entity_length are sent to the LLM as flagged entities."""
    client = fake_client()
    make_preprocessor(client, max_entity_length=10).deep_clean_record(
        {"id": "r", "context": "Text.", TRIPLES: [["short", "is-a", "a very long entity name"], ["tiny", "is-a", "small"]]})
    assert deep_clean_payloads(client)[0]["flagged_entities"] == ["a very long entity name", "short"]


def test_the_llm_gets_at_most_max_context_tokens():
    """A long text is cut to max_context_tokens * 4 characters before it is sent."""
    client = fake_client()
    preprocessor = make_preprocessor(client, max_context_tokens=5)
    context = "Cheddar is a cheese made from cow milk."
    assert preprocessor.deep_clean_record({"id": "r", "context": context})["context"] == context[:20]
    preprocessor.deep_clean_record({"id": "r", "context": "Brie is soft."})
    assert [payload["context"] for payload in deep_clean_payloads(client)] == [context[:20], "Brie is soft."]


@pytest.mark.parametrize("context_cleaned, expected", [
    ("Cheddar is a cheese.", "Cheddar is a cheese."),
    ("Cheddar is a cheese. " * 3, "Cheddaris a cheese."),
    ("  ", "Cheddaris a cheese."),
    (None, "Cheddaris a cheese."),
])
def test_a_cleaned_text_that_grew_too_much_is_rejected(context_cleaned, expected):
    """The cleaned text replaces the old one only if it is not empty and did not grow too much."""
    client = fake_client()
    client.script.answers["deep_clean"] = lambda payload: json.dumps({"context_cleaned": context_cleaned})
    assert make_preprocessor(client).deep_clean_record({"id": "r", "context": "Cheddaris a cheese."})[
        "context"] == expected


def test_only_valid_entity_corrections_are_applied():
    """Corrections to strings that are valid entities are applied; others are ignored."""
    client = fake_client()
    corrections = {"cheddarcheese": "cheddar cheese", "milk": 5, "camembert": "?x"}
    client.script.answers["deep_clean"] = lambda payload: json.dumps({"context_cleaned": "Fixed.",
                                                                      "entity_corrections": corrections})
    record = {"id": "r", "context": "Text.", TRIPLES: [["cheddarcheese", "is-a", "cheese"],
                                                        ["brie", "made-from", "milk"], ["camembert", "is-a", "cheese"]]}
    assert make_preprocessor(client).deep_clean_record(record) == {"id": "r", "context": "Fixed.", TRIPLES: [
        ["cheddar cheese", "is-a", "cheese"], ["brie", "made-from", "milk"], ["camembert", "is-a", "cheese"]]}
    client.script.answers["deep_clean"] = lambda payload: json.dumps({"context_cleaned": "Fixed.",
                                                                      "entity_corrections": ["cheddarcheese"]})
    assert make_preprocessor(client).deep_clean_record(record)[TRIPLES] == record[TRIPLES]


def test_fenced_json_is_read():
    """An answer in a json code fence is read."""
    client = fake_client()
    client.script.answers["deep_clean"] = lambda payload: '```json\n{"context_cleaned": "ok"}\n```'
    assert make_preprocessor(client).deep_clean_record({"id": "r", "context": "Text."})["context"] == "ok"


@pytest.mark.parametrize("answer", ["not json", "{broken"])
def test_an_answer_that_is_not_json_keeps_the_record(answer, caplog):
    """An answer that is not JSON keeps the text and triples, and is not asked again."""
    client = fake_client()
    client.script.answers["deep_clean"] = lambda payload: answer
    record = {"id": "r7", "context": "Text.", TRIPLES: [["brie", "is-a", "cheese"]]}
    with caplog.at_level(logging.WARNING, logger=MODULE):
        assert make_preprocessor(client).deep_clean_record(record) == record
    assert client.script.count("deep_clean") == 1
    assert "[r7] LLM cleaning failed" in caplog.text


@pytest.mark.parametrize("failures, expected, pauses", [(2, "Text.", [1, 2]), (3, "Text.", [1, 2])])
def test_failed_deep_clean_requests_are_retried(mock_sleep, failures, expected, pauses):
    """Failed deep-cleaning requests are retried max_retries times; then the record is kept."""
    client = fake_client()
    client.script.fail["deep_clean"] = failures
    assert make_preprocessor(client, max_retries=3).deep_clean_record({"id": "r", "context": "Text."})[
        "context"] == expected
    assert client.script.count("deep_clean") == 3 and waits(mock_sleep) == pauses


def test_deep_clean_keeps_a_record_whose_cleaning_fails(caplog):
    """A record whose cleaning raises is kept unchanged; the others are cleaned, in order."""
    preprocessor = make_preprocessor(max_workers=4)
    records = [{"id": "a", "context": "x"}, {"id": "bad", "context": "x"}, {"id": "c", "context": "x"}]

    def clean(record):
        if record["id"] == "bad":
            raise RuntimeError("broken record")
        return {**record, "cleaned": True}

    with patch.object(SyntheticDataPreprocessor, "deep_clean_record", side_effect=clean), \
            caplog.at_level(logging.ERROR, logger=MODULE):
        result = preprocessor.deep_clean(records)
    assert result == [{"id": "a", "context": "x", "cleaned": True}, records[1], {"id": "c", "context": "x", "cleaned": True}]
    assert result[1] is records[1]
    assert "Cleaning failed for record bad" in caplog.text


def test_annotate_alignment_adds_the_judges_rating_to_copies():
    """Each record gets the judge's rating; the judge sees the text and the triples."""
    client = fake_client()
    records = [{"id": "a", "context": "Brie is a cheese.", TRIPLES: [["brie", "is-a", "cheese"]]},
               {"id": "b", "context": "UNSUPPORTED", TRIPLES: [["x", "is-a", "y"]]}]
    annotated = make_preprocessor(client).annotate_alignment(records)
    assert [record["annotation"]["alignment"] for record in annotated] == ["aligned", "not_aligned"]
    assert "annotation" not in records[0]
    request = requests_of(client, "annotation")[0]
    assert "Brie is a cheese." in request["messages"][0]["content"]
    assert "[['brie', 'is-a', 'cheese']]" in request["messages"][0]["content"]
    assert request["tools"][0]["function"]["parameters"]["properties"] == SyntheticDataPreprocessor.ALIGNMENT_SCHEMA
    assert request["tools"][0]["function"]["parameters"]["required"] == ["alignment", "rating", "rational"]


def test_a_record_the_judge_cannot_rate_is_dropped(mock_sleep, caplog):
    """After annotation_retries failed requests, a record has no rating and is filtered out."""
    client = fake_client()
    client.script.fail["annotation"] = 2
    preprocessor = make_preprocessor(client, annotation_retries=2)
    records = [{"id": "a", "context": "Brie is a cheese.", TRIPLES: [["brie", "is-a", "cheese"]]}]
    with caplog.at_level(logging.WARNING, logger=MODULE):
        annotated = preprocessor.annotate_alignment(records)
    assert annotated[0]["annotation"] is None
    assert "1 of 1 records could not be annotated" in caplog.text
    assert preprocessor.filter_by_alignment(annotated) == []
    assert waits(mock_sleep) == [1]


def test_the_judge_is_asked_until_it_answers(mock_sleep):
    """With annotation_retries=None, the judge is asked until it answers; the pauses stop growing at 60 s."""
    client = fake_client()
    client.script.fail["annotation"] = 8
    annotated = make_preprocessor(client, annotation_retries=None).annotate_alignment(
        [{"id": "a", "context": "Brie.", TRIPLES: []}])
    assert annotated[0]["annotation"]["rating"] == 5
    assert waits(mock_sleep) == [1, 2, 4, 8, 16, 32, 60, 60]


@pytest.mark.parametrize("annotation, kept", [
    (None, False),
    ({}, False),
    ({"alignment": "aligned", "rating": 1}, True),
    ({"alignment": "partially_aligned", "rating": 3}, True),
    ({"alignment": "partially_aligned", "rating": "4"}, True),
    ({"alignment": "partially_aligned", "rating": 2}, False),
    ({"alignment": "partially_aligned"}, False),
    ({"alignment": "partially_aligned", "rating": "high"}, False),
    ({"alignment": "partially_aligned", "rating": None}, False),
    ({"alignment": "not_aligned", "rating": 5}, False),
])
def test_which_ratings_are_kept(annotation, kept):
    """Aligned records are kept, partially aligned ones with a rating of at least min_partial_rating."""
    assert bool(make_preprocessor().filter_by_alignment([{"id": "a", "annotation": annotation}])) is kept


def test_filter_by_alignment_uses_min_partial_rating_and_removes_the_annotation():
    """The kept records lose their annotation."""
    records = [{"id": "a", "annotation": {"alignment": "aligned", "rating": 5}},
               {"id": "b", "annotation": {"alignment": "partially_aligned", "rating": 2}},
               {"id": "c", "annotation": {"alignment": "not_aligned", "rating": 1}}]
    assert make_preprocessor().filter_by_alignment(records) == [{"id": "a"}]
    assert make_preprocessor(min_partial_rating=2).filter_by_alignment(records) == [{"id": "a"}, {"id": "b"}]


def test_prepare_samples_for_construction_copies_the_records():
    """Construction samples are copies with the five fields."""
    record = {"id": "a", "context": "Text.", "terms": ["brie"], "types": ["cheese"],
              TRIPLES: [["brie", "is-a", "cheese"]], "extra": 1}
    samples = make_preprocessor().prepare_samples([record, {"id": "b", "context": "", TRIPLES: []}])
    assert samples == [{"id": "a", "context": "Text.", "terms": ["brie"], "types": ["cheese"],
                        TRIPLES: [["brie", "is-a", "cheese"]]},
                       {"id": "b", "context": "", "terms": [], "types": [], TRIPLES: []}]
    samples[0][TRIPLES][0][0] = "changed"
    assert record[TRIPLES] == [["brie", "is-a", "cheese"]]


def test_prepare_samples_for_expansion_takes_terms_and_types_from_the_extension():
    """The terms are the heads of instance-of triples to add; the types are the other heads and all tails."""
    record = {"id": "a", "context": "Text.", TRIPLES: [
        ["cheddar", "is-a", "cheese"], ["brie", "is-a", "cheese"], ["camembert", "is-a", "cheese"],
        ["alice", "instance_of", "person"], ["bob", "instance_of", "person"]]}
    lonely = {"id": "b", "context": "Text.", TRIPLES: [["x", "is-a", "y"]]}
    preprocessor = make_preprocessor(task="ontology_expansion", random_state=7)
    samples = preprocessor.prepare_samples([record, lonely])
    assert [sample["id"] for sample in samples] == ["a"]
    sample = samples[0]
    assert len(sample[INITIAL]) == 2 and len(sample[EXTENDED]) == 3
    assert sorted(map(tuple, sample[INITIAL] + sample[EXTENDED])) == sorted(map(tuple, record[TRIPLES]))
    extended_instances = [head for head, relation, tail in sample[EXTENDED] if relation == "instance_of"]
    assert sample["terms"] == extended_instances and len(extended_instances) == 1
    assert sample["types"] == sorted({head for head, relation, tail in sample[EXTENDED] if relation == "is-a"}
                                     | {"cheese", "person"})
    assert (sample[INITIAL], sample[EXTENDED]) == preprocessor.split_triples(record[TRIPLES], random.Random(7))
    assert preprocessor.prepare_samples([record, lonely]) == samples


def test_split_triples_keeps_at_least_half_of_each_group_in_the_initial_ontology():
    """Triples are grouped by tail; at least one, and about half, of each group stays in the initial ontology."""
    triples = [[f"a{i}", "is-a", "A"] for i in range(4)] + [[f"b{i}", "is-a", "B"] for i in range(3)] + [
        ["c0", "is-a", "C"]]
    original = [list(triple) for triple in triples]
    initial, extended = make_preprocessor().split_triples(triples, random.Random(0))
    assert Counter(t[2] for t in initial) == {"A": 2, "B": 1, "C": 1}
    assert Counter(t[2] for t in extended) == {"A": 2, "B": 2}
    assert triples == original
    assert not any(part is triple for part in initial + extended for triple in triples)
