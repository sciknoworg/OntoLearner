import inspect
import io
import json
import re
import urllib.error

import pytest
from unittest.mock import MagicMock, patch

from ontolearner.learner.primitive import VUL337FSLearner, VUL337ZSLearner

MODULE = "ontolearner.learner.primitive.vul337"
TARGET = "primitive-ontology-triples"

TRAIN = [
    ("t1", "Dairy products",
     "Cheese is a dairy product. Cheddar and Brie are cheeses. Butter is a dairy product made from cream. "
     "The category dairy product includes milk (eurofir), yogurt and cheese.",
     [["cheese", "is-a", "dairy product"], ["cheddar", "is-a", "cheese"], ["brie", "is-a", "cheese"],
      ["butter", "is-a", "dairy product"], ["milk (eurofir)", "is-a", "dairy product"],
      ["yogurt", "is-a", "dairy product"]]),
    ("t2", "Minerals",
     "Quartz is a mineral. Feldspar is classified as a mineral. Minerals include calcite, gypsum and talc. "
     "Amethyst is a variety of quartz.",
     [["quartz", "is-a", "mineral"], ["feldspar", "is-a", "mineral"], ["calcite", "is-a", "mineral"],
      ["gypsum", "is-a", "mineral"], ["talc", "is-a", "mineral"], ["amethyst", "is-a", "quartz"]]),
    ("t3", "Data files",
     "The repository lists the files data.ttl, schema.rdf and index.ttl. Each file is a document. "
     "The code S.ESTC is a code. H.STMIX is a code in the code list.",
     [["data.ttl", "instance-of", "document"], ["schema.rdf", "instance-of", "document"],
      ["index.ttl", "instance-of", "document"], ["S.ESTC", "instance-of", "code"], ["H.STMIX", "instance-of", "code"]]),
    ("t4", "Sensors",
     "A camera is a sensor. Lidar is a sensor used on vehicles. Sensors include radar and sonar. "
     "A thermal camera is a camera.",
     [["camera", "is-a", "sensor"], ["lidar", "is-a", "sensor"], ["radar", "is-a", "sensor"],
      ["sonar", "is-a", "sensor"], ["thermal camera", "is-a", "camera"]]),
]
TEST = [
    ("x1", "Fruits",
     "A berry is a fruit. Blueberry and gooseberry are berries. The category fruit includes apple, pear and "
     "berry fruit. Apple (raw) is an apple."),
    ("x2", "Countries and files",
     "Countries include Saudi Arabia, New Zealand and Timor Leste. The archive contains the files "
     "countries.ttl and regions.rdf; each file is a document. The code A.ADM2 is a code."),
    ("x3", "Vehicles",
     "A sedan is a car. A car is a vehicle. Vehicles include trucks, buses and bicycles. A truck is a vehicle."),
    ("x4", "Consumer products and services",
     "The catalogue lists the toaster T-1000, the kettle K-2 and the blender B-7. A toaster is a kitchen appliance. "
     "Each listed item is a product or service. Kettle K-2 is a kettle."),
    ("x5", "Conveyor system of the processing line",
     "A belt conveyor is a conveyor. A conveyor is a conveyor system. Hydroxyapatite-like microcrystalline "
     "structures (calcium phosphate) or fluorapatite-rich variants (fluoride phosphate) occur near conveyors."),
]
STOP = {"the", "a", "an", "and", "is", "are", "of", "in", "on", "to", "each", "used", "made", "from", "include",
        "includes", "category", "contains", "lists", "list", "files", "file", "variety", "classified", "as",
        "code", "repository", "archive"}


def labels_in(text):
    """The entity-like phrases of a text: codes, file names, 'X is a Y' parts and listed items."""
    found = [m.group(1) for m in re.finditer(r"([A-Z]\.[A-Z0-9.]+|[\w-]+\.(?:ttl|rdf))", text)]
    for m in re.finditer(
            r"(?:^|[.;] )(?:A |An |The )?([A-Za-z][\w()-]*(?: [\w()-]+){0,2}?) (?:is|are) "
            r"(?:a |an |classified as a |a variety of )?([a-z][\w()-]*(?: [a-z][\w()-]*)?)(?:[.;,]| made| used| in )",
            text):
        found += [m.group(1), m.group(2)]
    for m in re.finditer(r"includes? ([^.]+)\.", text):
        found += [x.strip() for x in re.split(r",| and ", m.group(1)) if x.strip()]
    out, seen = [], set()
    for x in found:
        x = re.sub(r"^(the|a|an|each) ", "", x.strip(), flags=re.I)
        if x and x.lower() not in STOP and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


def item(label, conf=0.8):
    """One extracted entity, as step 1's prompts ask for it."""
    canon = label if re.match(r"[A-Z]\.", label) else label.lower()
    return {"surface": label, "canonical_label": canon, "evidence": label, "confidence": conf}


def step_one_answer(prompt):
    """Answers to the plain-text prompts of step 1: extraction, evidence windows, selection and label checks."""
    if "Extract a HIGH-RECALL list" in prompt:
        labels = labels_in(prompt.split("\nText:\n", 1)[-1])
        return {"general_ontology_nodes": [item(x) for x in labels[::2]],
                "candidates": [item(x, 0.6) for x in labels[1::2]], "food_product_labels": [],
                "code_or_file_labels": [], "country_or_place_labels": [], "taxonomy_or_mineral_labels": [],
                "biomedical_labels": []}
    if 'Return JSON exactly as: {"windows"' in prompt:
        windows = json.loads(prompt.split("Evidence windows:\n", 1)[1])
        return {"windows": [{"window_id": w["window_id"],
                             "entities": [dict(item(x), reason="definition") for x in labels_in(w["text"])]}
                            for w in windows]}
    if 'Return JSON only: {"selected"' in prompt:
        ids = [c["id"] for c in json.loads(prompt.split("\n\nCandidates:\n", 1)[1])]
        return {"selected": [{"id": i, "priority": "high" if i % 2 else "medium", "confidence": 0.7,
                              "reason": "definition"} for i in ids if i % 3 != 0],
                "rejected": [{"id": i, "reason": "too_generic"} for i in ids if i % 3 == 0]}
    if 'Return JSON: {"items"' in prompt:
        items = json.loads(prompt.split("\nItems:\n", 1)[1])
        return {"items": [{"id": it["id"], "surface": it["surface"], "canonical_label": it["retrieved_canonical_label"],
                           "decision": "accept" if it["id"] % 2 else "reject", "confidence": 0.7,
                           "alignment_type": "exact_variant", "evidence": it["surface"]} for it in items]}
    return {}


def find_items(node, key):
    """All dicts under ``node`` (depth first) that have ``key``."""
    out = []
    if isinstance(node, dict):
        if key in node:
            out.append(node)
        for name, value in node.items():
            if name != "output_schema":
                out += find_items(value, key)
    elif isinstance(node, list):
        for value in node:
            out += find_items(value, key)
    return out


def looks_like_instance(label):
    """File names and codes are instances."""
    return bool(re.search(r"\.(ttl|rdf)$|^[A-Z]\.", str(label)))


def edit_actions(payload):
    """Graph edits: keep, reject and replace some base triples, and add some pairs."""
    actions = []
    pairs = find_items(payload, "pair_id")
    for k, t in enumerate((find_items(payload, "triple_id") or [])[:4]):
        action = ["KEEP_BASE", "REJECT", "REPLACE", "KEEP_BASE"][k]
        parent = pairs[-1].get("object") if pairs else "thing"
        new = [t["triple"][0], "is-a", parent] if action == "REPLACE" and t.get("triple") else None
        actions.append({"action_id": f"a{k + 1}", "action": action, "old_triple_id": t.get("triple_id"),
                        "old_triple": t.get("triple"), "new_triple": new, "source_pair_id": None,
                        "confidence": 0.9, "support_case_ids": [], "current_evidence_ids": ["text"],
                        "reason": "test"})
    for k, p in enumerate(pairs[:2]):
        actions.append({"action_id": f"n{k + 1}", "action": "ADD", "old_triple_id": None, "old_triple": None,
                        "new_triple": [p.get("subject"), "is-a", p.get("object")], "source_pair_id": p["pair_id"],
                        "confidence": 0.95, "support_case_ids": [], "current_evidence_ids": ["text"],
                        "reason": "test"})
    return actions


def structured_answer(payload):
    """Answers to the JSON prompts of steps 2 to 4, recognised by their output schema."""
    schema = payload.get("output_schema", {})
    doc_text = json.dumps(payload.get("doc", payload.get("text", "")))
    if "selected_rule_pair_ids" in schema:
        rules, cands = payload.get("rule_pairs", []), payload.get("candidates", [])
        new = ([{"subject_id": cands[0]["id"], "object_id": cands[-1]["id"], "relation_hint": "is-a",
                 "confidence": 0.7}] if len(cands) >= 2 else [])
        return {"selected_rule_pair_ids": [r["id"] for r in rules if r["id"] % 3 != 0], "new_pairs": new}
    if "doc_profile" in schema:
        repo = "file" in doc_text or ".ttl" in doc_text
        return {"doc_profile": "document_repository" if repo else "ordinary_taxonomy",
                "allowed_anchor_targets": ["document"] if repo else [], "predicate_policy": {"document": "instance-of"},
                "file_alias_policy": "canonical_or_literal_if_listed", "anchor_fanout_allowed": repo,
                "confidence": 0.7, "rationale_tags": ["enumeration"]}
    if "subject_decisions" in schema:
        decisions = []
        for i, group in enumerate(payload.get("subject_groups", [])):
            instance = looks_like_instance(group.get("subject"))
            edges = [{"pair_id": opt["pair_id"], "predicate": "instance-of" if instance else "is-a",
                      "confidence": 0.96 - 0.1 * j, "directness": "direct" if j == 0 else "too_broad",
                      "evidence_type": "explicit", "risk_tags": []}
                     for j, opt in enumerate(group.get("object_options", [])[:2])]
            decisions.append({"subject_id": group["subject_id"], "subject_role": "instance" if instance else "class",
                              "selected_edges": edges if i % 4 != 3 else []})
        return {"subject_decisions": decisions}
    if "second_chance_decisions" in schema:
        return {"second_chance_decisions": [
            {"pair_id": it["pair_id"], "decision": "accept" if k < 2 else "reject",
             "predicate": "is-a" if k < 2 else None, "confidence": 0.95, "directness": "direct",
             "evidence_type": "lexical", "risk_tags": []}
            for k, it in enumerate(payload.get("candidate_pairs", []))]}
    if "accepted_document_items" in schema:
        items = find_items({k: v for k, v in payload.items() if k != "doc"}, "pair_id")
        return {"accepted_document_items": [
            {"pair_id": it["pair_id"], "base_label": str(it.get("subject", "")),
             "preferred_label": str(it.get("subject", "")), "confidence": 0.9, "evidence_type": "listed_file",
             "risk_tags": []} for it in items if looks_like_instance(it.get("subject"))]}
    if "verifications" in schema and "pair_id" in json.dumps(schema):
        items = find_items({k: v for k, v in payload.items() if k != "doc"}, "pair_id")
        return {"verifications": [
            {"pair_id": it["pair_id"], "verdict": "reject" if k % 4 == 3 else "verify",
             "predicate": "instance-of" if looks_like_instance(it.get("subject")) else "is-a", "confidence": 0.95,
             "failure_reason": "too_broad" if k % 4 == 3 else "none"} for k, it in enumerate(items)]}
    if "graph_status" in schema:
        count = payload.get("base_graph_summary", {}).get("triple_count", 0)
        return {"graph_status": "local_noise" if count else "undergenerated", "edit_recommendation": "minimal_edit",
                "confidence": 0.9, "defect_types": ["too_broad_parent"], "affected_parent_patterns": [],
                "evidence_case_ids": [], "current_evidence_ids": ["text"], "risk_score": 0.2}
    if "actions" in schema:
        return {"actions": edit_actions(payload)}
    if "verifications" in schema:
        return {"verifications": [
            {"action_id": it["action_id"], "verdict": "reject" if k % 3 == 2 else "verify", "confidence": 0.95,
             "failure_reason": "none"} for k, it in enumerate(find_items(payload.get("proposed_actions", []),
                                                                          "action_id"))]}
    return {}


def answer(body):
    """The fake model: plain prompts are step 1, JSON prompts are steps 2 to 4."""
    prompt = body["messages"][-1]["content"]
    try:
        payload = json.loads(prompt)
    except ValueError:
        return json.dumps(step_one_answer(prompt))
    return json.dumps(structured_answer(payload))


def http_response(content):
    """What urlopen returns: a context manager whose body is a chat completion with ``content``."""
    response = MagicMock()
    response.read.return_value = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
    response.__enter__.return_value = response
    return response


@pytest.fixture
def mock_urlopen():
    """Patch urlopen: every request gets the fake model's answer; ``bodies`` keeps the request bodies."""
    with patch(f"{MODULE}.urllib.request.urlopen") as urlopen:
        urlopen.bodies = []

        def reply(request, timeout=None):
            body = json.loads(request.data)
            urlopen.bodies.append(body)
            return http_response(urlopen.answer(body))

        urlopen.answer = answer
        urlopen.side_effect = reply
        yield urlopen


@pytest.fixture
def mock_sleep():
    """Patch the pauses between retries."""
    with patch(f"{MODULE}.time.sleep") as sleep:
        yield sleep


def construction_records():
    """The training and test records in the challenge format."""
    train = [{"id": i, "context": f"Title: {t}\n\nContent:\n{x}", "terms": [], "types": [], TARGET: triples}
             for i, t, x, triples in TRAIN]
    test = [{"id": i, "context": f"Title: {t}\n\nContent:\n{x}", "terms": [], "types": []} for i, t, x in TEST]
    return train, test


def construction_learner(**settings):
    """A learner for the fake model, fitted on the training records."""
    settings = {"model_id": "test-model", "api_key": "test-key", "base_url": "http://localhost:9/v1/",
                "max_parallel_requests": 4, "show_progress": False, **settings}
    learner = VUL337FSLearner(**settings)
    learner.load()
    learner.fit(construction_records()[0], task="ontology_construction", ontologizer=False)
    return learner


def test_construction_runs_all_four_steps(mock_urlopen):
    """predict runs the four steps and returns direct is-a and instance-of triples for each record."""
    learner = construction_learner()
    predictions = learner.predict(construction_records()[1], task="ontology_construction", ontologizer=False)
    assert [p["id"] for p in predictions] == ["x1", "x2", "x3", "x4", "x5"]
    triples = [t for p in predictions for t in p[TARGET]]
    assert triples
    assert all(len(t) == 3 and t[1] in {"is-a", "instance-of"} and t[0] != t[2] for t in triples)
    assert all(body["model"] == "test-model" and body["temperature"] == 0.0 for body in mock_urlopen.bodies)
    assert all(body["thinking"] == {"type": "disabled"} for body in mock_urlopen.bodies)
    assert all(body["response_format"] == {"type": "json_object"} for body in mock_urlopen.bodies)
    request = mock_urlopen.call_args_list[0].args[0]
    assert request.full_url == "http://localhost:9/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-key"
    assert len(mock_urlopen.bodies) > len(predictions)


def test_construction_gives_the_same_result_every_time(mock_urlopen):
    """Two runs with the same answers give the same triples, whatever the order of the parallel requests."""
    results = [construction_learner().predict(construction_records()[1], task="ontology_construction",
                                              ontologizer=False) for _ in range(2)]
    assert results[0] == results[1]


def test_the_four_steps_can_be_called_one_by_one(mock_urlopen):
    """Each step is a public method that adds its part to the work."""
    learner = construction_learner(max_parallel_requests=1)
    work = learner.discover_endpoints(construction_records()[1][:1])
    assert set(work) == {"ids", "inputs", "candidates", "candidate_pairs", "evidence_windows"}
    assert work["ids"] == ["x1"] and work["inputs"][0]["title"] == "Fruits"
    work = learner.propose_pairs(work)
    assert work["pairs"]
    work = learner.select_parents(work)
    assert work["base_graph"]
    work = learner.revise_graph(work)
    assert [record["id"] for record in work["graph"]] == ["x1"]
    assert "primitive_ontology_triples" in work["graph"][0]


def test_show_progress_prints_each_step(mock_urlopen, capsys):
    """With show_progress, each step prints its header and its progress."""
    construction_learner(show_progress=True).predict(construction_records()[1], task="ontology_construction",
                                                     ontologizer=False)
    printed = capsys.readouterr().out
    for header in ("[1/4] Evidence-Grounded Endpoint Discovery", "[2/4] Evidence-Guided Directed Pair Proposal",
                   "[3/4] Subject-Wise Competitive Parent Selection", "[4/4] Retrieval-Calibrated Graph Revision"):
        assert f"[VUL337] {header}" in printed
    assert "[pair]" in printed


@pytest.mark.parametrize("bad_answer", ["not json at all", "", '["a list", "not an object"]', '{"cut": '])
def test_construction_survives_useless_answers(mock_urlopen, bad_answer):
    """Answers that are empty or not JSON objects leave the documents with fewer triples, not with an error."""
    mock_urlopen.answer = lambda body: bad_answer
    predictions = construction_learner().predict(construction_records()[1], task="ontology_construction",
                                                 ontologizer=False)
    assert [p["id"] for p in predictions] == ["x1", "x2", "x3", "x4", "x5"]
    assert all(isinstance(p[TARGET], list) for p in predictions)


def pair_answers(modes):
    """The fake model, except that the n-th pair-proposal answer of each document follows ``modes[n]``: ``cut`` stops
    in the middle of the new pairs, ``garbage`` is not JSON."""
    seen = {}

    def reply(body):
        content = answer(body)
        try:
            payload = json.loads(body["messages"][-1]["content"])
        except ValueError:
            return content
        if "selected_rule_pair_ids" not in payload.get("output_schema", {}):
            return content
        count = seen[payload["doc_id"]] = seen.get(payload["doc_id"], -1) + 1
        mode = modes[min(count, len(modes) - 1)]
        if mode == "cut":
            return content[:content.index('"new_pairs"') + 30]
        return "garbage" if mode == "garbage" else content

    return reply


@pytest.mark.parametrize("modes", [["cut"], ["garbage", "cut"], ["garbage", "garbage"], ["garbage", "ok"]])
def test_cut_or_broken_pair_answers_are_repaired_or_retried(mock_urlopen, modes):
    """A cut pair answer keeps its complete lists; a broken one is asked again in a shorter form."""
    mock_urlopen.answer = pair_answers(modes)
    predictions = construction_learner().predict(construction_records()[1], task="ontology_construction",
                                                 ontologizer=False)
    assert len(predictions) == 5 and all(isinstance(p[TARGET], list) for p in predictions)


def test_json_inside_other_text_is_read(mock_urlopen):
    """A JSON object inside other text, with braces and quotes in its strings, is read."""
    mock_urlopen.answer = lambda body: 'Here it is: ' + answer(body).replace('{', '{"note": "a \\"}\\" {", ', 1) + " ok"
    predictions = construction_learner().predict(construction_records()[1], task="ontology_construction",
                                                 ontologizer=False)
    assert any(p[TARGET] for p in predictions)


def test_answers_are_cached_on_disk(mock_urlopen, tmp_path):
    """With cache_dir, a second run sends no requests and gives the same triples."""
    first = construction_learner(cache_dir=str(tmp_path / "cache{x}")).predict(
        construction_records()[1], task="ontology_construction", ontologizer=False)
    requests_sent = mock_urlopen.call_count
    assert any((tmp_path / "cache{x}").iterdir())
    second = construction_learner(cache_dir=str(tmp_path / "cache{x}"), api_key="").predict(
        construction_records()[1], task="ontology_construction", ontologizer=False)
    assert second == first and mock_urlopen.call_count == requests_sent


def test_a_broken_cache_file_is_reported(mock_urlopen, tmp_path):
    """A cache file that is not a JSON object is refused."""
    learner = construction_learner(cache_dir=str(tmp_path))
    learner.predict(construction_records()[1][:1], task="ontology_construction", ontologizer=False)
    for path in tmp_path.rglob("*.json"):
        path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError, match="Cache must contain a JSON object"):
        construction_learner(cache_dir=str(tmp_path)).predict(construction_records()[1][:1],
                                                              task="ontology_construction", ontologizer=False)
    for path in tmp_path.rglob("*.json"):
        path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid cache file"):
        construction_learner(cache_dir=str(tmp_path)).predict(construction_records()[1][:1],
                                                              task="ontology_construction", ontologizer=False)


def http_error(code):
    """An HTTP error with a status code."""
    return urllib.error.HTTPError("http://localhost:9/v1/chat/completions", code, "error", {}, io.BytesIO(b""))


def test_refused_optional_fields_are_dropped(mock_urlopen):
    """If the server refuses a request (400 or 422), it is sent again without thinking, then without JSON mode."""
    refusals = [http_error(400), http_error(422), http_error(400)]

    def reply(request, timeout=None):
        body = json.loads(request.data)
        mock_urlopen.bodies.append(body)
        if refusals:
            raise refusals.pop(0)
        return http_response(answer(body))

    mock_urlopen.side_effect = reply
    construction_learner(max_parallel_requests=1).predict(construction_records()[1][:1],
                                                          task="ontology_construction", ontologizer=False)
    first = mock_urlopen.bodies[:4]
    assert ["thinking" in body for body in first] == [True, False, True, False]
    assert ["response_format" in body for body in first] == [True, True, False, False]


def test_server_errors_are_retried_and_other_errors_are_not(mock_urlopen, mock_sleep):
    """Server errors, rate limits and network errors are retried with pauses; a wrong key is not retried."""
    errors = [http_error(500), http_error(429), urllib.error.URLError("down"), TimeoutError()]

    def reply(request, timeout=None):
        if errors:
            raise errors.pop(0)
        return http_response(answer(json.loads(request.data)))

    mock_urlopen.side_effect = reply
    learner = construction_learner(max_parallel_requests=1, max_retries=4)
    assert learner.predict(construction_records()[1][:1], task="ontology_construction", ontologizer=False)
    assert [call.args[0] for call in mock_sleep.call_args_list[:4]] == [1, 2, 4, 8]
    mock_sleep.reset_mock()
    mock_urlopen.side_effect = http_error(401)
    predictions = construction_learner().predict(construction_records()[1][:1], task="ontology_construction",
                                                 ontologizer=False)
    assert predictions == [{"id": "x1", TARGET: []}] and mock_sleep.call_count == 0


def test_a_server_that_stays_down_fails_the_request(mock_urlopen, mock_sleep):
    """After max_retries, a request that keeps failing is given up."""
    mock_urlopen.side_effect = urllib.error.URLError("down")
    predictions = construction_learner(max_retries=1).predict(construction_records()[1][:1],
                                                              task="ontology_construction", ontologizer=False)
    assert predictions == [{"id": "x1", TARGET: []}] or isinstance(predictions[0][TARGET], list)
    assert mock_sleep.call_count >= 1


def test_settings_change_the_requests(mock_urlopen):
    """thinking_type=None sends no thinking field; max_tokens_field names the length limit."""
    construction_learner(thinking_type=None, max_tokens_field="max_completion_tokens", temperature=0.3).predict(
        construction_records()[1][:1], task="ontology_construction", ontologizer=False)
    body = mock_urlopen.bodies[0]
    assert "thinking" not in body and "max_completion_tokens" in body and "max_tokens" not in body
    assert body["temperature"] == 0.3


def test_step_settings_and_prompts_can_be_changed(mock_urlopen):
    """Settings and system prompts given by name replace the defaults; the others stay."""
    learner = construction_learner(endpoint_discovery_settings={"enable_dense_evidence_windows": False},
                                   system_prompts={"endpoint_extraction": "EXTRACT"})
    assert learner.endpoint_discovery_settings["enable_dense_evidence_windows"] is False
    assert learner.endpoint_discovery_settings["top_k_fewshot_examples"] == 3
    learner.predict(construction_records()[1][:1], task="ontology_construction", ontologizer=False)
    systems = {body["messages"][0]["content"] for body in mock_urlopen.bodies}
    assert "EXTRACT" in systems and learner.system_prompts["graph_revision"] in systems


def test_records_without_a_title_and_one_record(mock_urlopen):
    """A context without a title is used as the text; a single record can be passed alone."""
    learner = construction_learner()
    prediction = learner.predict({"id": "plain", "context": "A sedan is a car. A car is a vehicle."},
                                 task="ontology_construction", ontologizer=False)
    assert prediction[0]["id"] == "plain"
    assert learner.predict([], task="ontology_construction", ontologizer=False) == []


def test_construction_needs_fit_a_key_and_good_records():
    """predict needs fit and a key or cache; fit needs labeled records with unique ids."""
    train, test = construction_records()
    with pytest.raises(RuntimeError, match="Call fit"):
        VUL337FSLearner(api_key="k").predict(test, task="ontology_construction", ontologizer=False)
    learner = VUL337FSLearner()
    learner.fit(train, task="ontology_construction", ontologizer=False)
    with pytest.raises(RuntimeError, match="Pass api_key"):
        learner.predict(test, task="ontology_construction", ontologizer=False)
    with pytest.raises(ValueError, match="at least one labeled training record"):
        learner.fit([], task="ontology_construction", ontologizer=False)
    with pytest.raises(ValueError, match="need 'primitive-ontology-triples'"):
        learner.fit(test, task="ontology_construction", ontologizer=False)
    with pytest.raises(ValueError, match="Duplicate record id"):
        learner.fit(train + train[:1], task="ontology_construction", ontologizer=False)
    with pytest.raises(ValueError, match="non-empty 'id'"):
        learner.fit([{**train[0], "id": ""}], task="ontology_construction", ontologizer=False)
    with pytest.raises(ValueError, match="max_parallel_requests"):
        VUL337FSLearner(max_parallel_requests=0)


def test_construction_only():
    """VUL337FSLearner does not expand, and VUL337ZSLearner does not construct."""
    with pytest.raises(NotImplementedError):
        VUL337FSLearner().predict([{"id": "a", "context": "x"}], task="ontology_expansion", ontologizer=False)
    with pytest.raises(NotImplementedError):
        VUL337ZSLearner().predict([{"id": "a", "context": "x"}], task="ontology_construction", ontologizer=False)


@pytest.mark.parametrize("cls", [VUL337FSLearner, VUL337ZSLearner])
def test_get_config_has_every_setting_but_the_key(cls):
    """get_config lists every argument except the key, and builds the same learner again."""
    config = cls(api_key="secret").get_config()
    assert "api_key" not in config
    assert set(config) == set(inspect.signature(cls.__init__).parameters) - {"self", "api_key"}
    assert cls(**config).get_config() == config


EXPANSION_RECORD = {
    "id": "abc",
    "context": "Title: Agents \n\n Content: \nA person is an agent; an organization is an agent.",
    "terms": [],
    "types": ["organization", "group", "agent", "document"],
    "initial-primitive-ontology-triples": [["person", "is-a", "agent"], ["image", "is-a", "document"]],
}


def chat_response(text):
    """An OpenAI chat completion with one answer."""
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text))])


@pytest.fixture
def mock_openai():
    """Patch the OpenAI client of the expansion learner."""
    with patch(f"{MODULE}.OpenAI") as mock_client:
        yield mock_client


def expansion_learner(mock_openai, answers, **settings):
    """A loaded expansion learner whose requests get ``answers`` in turn."""
    mock_openai.return_value.chat.completions.create.side_effect = answers
    learner = VUL337ZSLearner(api_key="test-key", **settings)
    learner.load(model_id="mimo")
    return learner


def test_expansion_reads_the_answer_and_sends_one_request(mock_openai):
    """One request per record; the answer's triples become the predictions."""
    learner = expansion_learner(mock_openai, [chat_response(
        'Sure:\n```json\n[{"term":"group","relation":"is-a","parent":"agent"},'
        '{"term":"organization","relation":"is-a","parent":"agent"}, "junk", {"term": 1}]\n```')])
    predictions = learner.predict([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)
    assert predictions == [{"id": "abc", "extended-primitive-ontology-triples": [
        ["group", "is-a", "agent"], ["organization", "is-a", "agent"]]}]
    mock_openai.assert_called_once_with(api_key="test-key", base_url="https://api.xiaomimimo.com/v1", timeout=120.0)
    request = mock_openai.return_value.chat.completions.create.call_args.kwargs
    assert request["model"] == "mimo" and request["max_tokens"] == 4096
    assert request["extra_body"] == {"thinking": {"type": "disabled"}}
    assert request["messages"][0]["role"] == "system"
    user = request["messages"][1]["content"]
    assert "Candidate parent classes: agent, document" in user
    assert "New terms to classify: group, organization" in user
    assert "Available relation types: is-a, instance-of" in user and "  - person is-a agent" in user


@pytest.mark.parametrize("text", ['[{"term":"group","parent":"agent"}] trailing words',
                                  'Answer: [{"term":"group","parent":"agent"}] done',
                                  '```\n[{"term":"group","parent":"agent"}]\n```'])
def test_expansion_finds_the_array_in_the_answer(mock_openai, text):
    """The array is read from the whole answer, a fenced block, or from the first bracket on."""
    learner = expansion_learner(mock_openai, [chat_response(text)])
    assert learner.predict(EXPANSION_RECORD, task="ontology_expansion")[0][
        "extended-primitive-ontology-triples"] == [["group", "is-a", "agent"]]


def test_expansion_retries_and_gives_up(mock_openai, mock_sleep):
    """Failed requests and answers without triples are tried again; the last error is raised."""
    learner = expansion_learner(mock_openai, [RuntimeError("timeout"), chat_response(None), chat_response("{}"),
                                              chat_response('[{"term":"group","relation":"is-a","parent":"agent"}]')],
                                max_attempts=4)
    predictions = learner.predict([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)
    assert predictions[0]["extended-primitive-ontology-triples"] == [["group", "is-a", "agent"]]
    assert [call.args[0] for call in mock_sleep.call_args_list] == [1, 2, 4]
    learner = expansion_learner(mock_openai, [chat_response("[]"), chat_response("[]"), RuntimeError("401 bad key")])
    with pytest.raises(RuntimeError, match="failed 3 times: 401 bad key"):
        learner.predict([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)
    learner = expansion_learner(mock_openai, [chat_response("no array")] * 2, max_attempts=2)
    assert learner.predict([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)[0][
        "extended-primitive-ontology-triples"] == []


def test_expansion_skips_records_without_new_terms(mock_openai):
    """A record whose terms are all in its ontology gets no request and no triples."""
    learner = expansion_learner(mock_openai, [])
    record = {**EXPANSION_RECORD, "types": ["agent", "document"]}
    assert learner.predict([record], task="ontology_expansion", ontologizer=False) == [
        {"id": "abc", "extended-primitive-ontology-triples": []}]
    mock_openai.return_value.chat.completions.create.assert_not_called()


def test_expansion_settings_are_used(mock_openai):
    """Relations, prompts, field names and request fields follow the settings; fit does nothing."""
    learner = expansion_learner(mock_openai, [chat_response('[{"term":"sedan","parent":"vehicle"}]')],
                                thinking_type=None, max_tokens_field="max_completion_tokens",
                                relations=["is-a", "broader"], system_prompt="SYS",
                                user_prompt_template="T={terms} R={relations} P={parents}",
                                initial_ontology_field="init", expansion_target="out")
    learner.fit([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)
    record = {"id": "r", "context": "", "init": [["car", "broader", "vehicle"], ["van", "broader", "vehicle"]],
              "terms": ["sedan"], "types": []}
    assert learner.predict([record], task="ontology_expansion", ontologizer=False) == [
        {"id": "r", "out": [["sedan", "broader", "vehicle"]]}]
    request = mock_openai.return_value.chat.completions.create.call_args.kwargs
    assert "extra_body" not in request and "max_tokens" not in request and request["max_completion_tokens"] == 4096
    assert request["messages"] == [{"role": "system", "content": "SYS"},
                                   {"role": "user", "content": "T=sedan R=broader, is-a P=vehicle"}]


def test_expansion_without_initial_triples_uses_is_a(mock_openai):
    """Without initial triples, is-a is the default relation and comes first."""
    learner = expansion_learner(mock_openai, [chat_response('[{"term":"x","parent":"y"}]')],
                                user_prompt_template="{relations}")
    assert learner.predict([{"id": "r", "terms": ["x"]}], task="ontology_expansion", ontologizer=False) == [
        {"id": "r", "extended-primitive-ontology-triples": [["x", "is-a", "y"]]}]
    assert mock_openai.return_value.chat.completions.create.call_args.kwargs["messages"][1][
        "content"].startswith("is-a, instance-of")


def test_expansion_needs_load_and_one_attempt():
    """predict needs load, and max_attempts must be at least 1."""
    with pytest.raises(RuntimeError, match="Call load"):
        VUL337ZSLearner().predict([EXPANSION_RECORD], task="ontology_expansion", ontologizer=False)
    with pytest.raises(ValueError, match="max_attempts"):
        VUL337ZSLearner(max_attempts=0)
