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
from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import math
import re
import string
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from ...base import PrimitiveOntologyLearner


class VUL337FSLearner(PrimitiveOntologyLearner):
    """
    VUL337-OL's learner for ontology construction (LLMs4OL 2026, Task A, Flagship).

    It builds the ontology of each document from ``is-a`` and ``instance-of`` triples, in four steps. Each step asks a
    chat model behind an OpenAI-compatible API; the team used DeepSeek V4 Pro.

    1. ``discover_endpoints``: find the passages of the text that hold evidence, and the entities the triples can use.
    2. ``propose_pairs``: build and rank (subject, parent) pairs of those entities.
    3. ``select_parents``: choose the parents of each subject among its pairs. This gives a first graph.
    4. ``revise_graph``: check and correct that graph, with similar training documents as examples.

    It is few-shot: ``fit`` keeps the training records, which the steps use as examples; nothing is trained.
    ``predict`` runs the four steps. The steps, their prompts and their settings are the team's.

    Example::

        learner = VUL337FSLearner(api_key="sk-...")
        learner.load()
        learner.fit(train_records, task="ontology_construction", ontologizer=False)
        predictions = learner.predict(test_records, task="ontology_construction", ontologizer=False)
    """

    def __init__(
        self,
        model_id: str = "DeepSeek-V4-Pro",
        api_key: str = "",
        base_url: str = "https://api.deepseek.com",
        *,
        # Model calls (all four steps)
        temperature: float = 0.0,
        thinking_type: Optional[str] = "disabled",
        max_tokens_field: str = "max_tokens",
        max_retries: int = 4,
        empty_answer_retries: int = 1,
        max_parallel_requests: int = 4,
        # Settings of each step
        endpoint_discovery_settings: Optional[Dict[str, Any]] = None,
        pair_proposal_settings: Optional[Dict[str, Any]] = None,
        parent_selection_settings: Optional[Dict[str, Any]] = None,
        graph_revision_settings: Optional[Dict[str, Any]] = None,
        # Prompts
        system_prompts: Optional[Dict[str, str]] = None,
        # Running
        cache_dir: Optional[str] = None,
        show_progress: bool = True,
        # Record fields
        construction_target: str = "primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Name of the chat model. The team used ``DeepSeek-V4-Pro``.
            api_key: Key for the model's API.
            base_url: Address of the OpenAI-compatible API. Requests go to ``{base_url}/chat/completions``.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            thinking_type: Sent as ``{"thinking": {"type": ...}}`` with each request; the team turned reasoning off
                with ``"disabled"``. ``None`` sends nothing. If the server refuses the field, the request is sent
                again without it.
            max_tokens_field: Request field for the answer-length limit: ``"max_tokens"``, or
                ``"max_completion_tokens"`` for newer OpenAI models.
            max_retries: How often a request is sent again after a network error, a timeout or a server error.
            empty_answer_retries: How often a request is sent again when the answer is empty.
            max_parallel_requests: How many documents are sent to the model at the same time.
            endpoint_discovery_settings: Changes to the settings of step 1, such as ``{"text_char_limit": 4000}``.
                Settings that are not given keep the team's values, which are listed in ``__init__``.
            pair_proposal_settings: Changes to the settings of step 2, in the same way.
            parent_selection_settings: Changes to the settings of step 3, in the same way.
            graph_revision_settings: Changes to the settings of step 4, in the same way.
            system_prompts: Changes to the instructions sent with each kind of request, by name, such as
                ``{"graph_revision": "..."}``. Names that are not given keep the team's text, listed in ``__init__``.
            cache_dir: Folder where the model's answers are saved as JSON files, so that a repeated run does not send
                the same request again. ``None`` keeps them in memory, for one ``predict`` call.
            show_progress: Print the progress of each step.
            construction_target: Record field that holds the triples, in training records and in predictions.
        """
        super().__init__()
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.thinking_type = thinking_type
        self.max_tokens_field = max_tokens_field
        self.max_retries = max_retries
        self.empty_answer_retries = empty_answer_retries
        self.max_parallel_requests = max_parallel_requests
        if max_parallel_requests < 1:
            raise ValueError("max_parallel_requests must be at least 1.")

        # The team's settings of each step.
        default_endpoint_discovery_settings = {
            "method": "evidence_grounded_endpoint_discovery",
            "task_mode": "2026_entity_proxy",
            "pipeline_mode": "evidence_grounded_full_pipeline",
            "request_timeout_seconds": 90,
            "json_parse_retries": 1,
            "top_k_fewshot_examples": 3,
            "fewshot_gold_entities_per_example": 18,
            "hard_negatives_per_example": 10,
            "max_evidence_windows_per_doc": 20,
            "enable_dense_evidence_windows": True,
            "dense_window_min_signal_count": 4,
            "llm_window_batch_size": 6,
            "llm_window_max_tokens": 2600,
            "max_window_candidates_per_doc": 180,
            "canonical_labels_per_surface": 8,
            "canonical_retrieval_min_score": 0.36,
            "canonical_candidate_limit_per_doc": 320,
            "canonical_verification_batch_size": 35,
            "canonical_verification_accept_threshold": 0.62,
            "canonical_verifier_max_tokens": 3600,
            "stage3_selector_input_limit_per_doc": 120,
            "stage3_selector_batch_size": 40,
            "stage3_terms_budget_per_doc": 60,
            "stage3_candidate_output_limit_per_doc": 100,
            "deterministic_stage3_high_budget": 45,
            "deterministic_stage3_medium_budget": 35,
            "stage3_evidence_windows_per_doc": 8,
            "enable_stage3_rationale_hints": True,
            "stage3_parent_hint_limit": 12,
            "stage3_fewshot_rationale_limit": 5,
            "selector_max_tokens": 2800,
            "pair_repair_protected_top_k": 52,
            "pair_repair_zone_size": 8,
            "pair_repair_max_repairs_per_doc": 4,
            "pair_repair_pool_limit_per_doc": 100,
            "pair_repair_min_score": 4.0,
            "pair_repair_require_current_doc_evidence": True,
            "pair_repair_max_label_tokens": 5,
            "pair_repair_max_parent_tokens": 4,
            "pair_repair_block_fragments": True,
            "stage3_recall_reserve_protected_top_k": 52,
            "stage3_recall_reserve_pool_end": 100,
            "stage3_recall_reserve_max_promotions": 8,
            "stage3_recall_reserve_min_score": 4.0,
            "text_char_limit": 6500,
            "stage1_candidate_limit_per_doc": 260,
            "candidate_output_limit_per_doc": 180,
            "final_entity_budget_per_doc": 180,
            "llm_ner_max_tokens": 4200,
        }
        self.endpoint_discovery_settings = {**default_endpoint_discovery_settings, **(endpoint_discovery_settings or {})}
        default_pair_proposal_settings = {
            "method": "evidence_guided_directed_pair_proposal",
            "request_timeout_seconds": 120,
            "llm_pair_prompt_version": "evidence_guided_directed_pair_proposal_full",
            "llm_pair_max_tokens": 4096,
            "llm_pair_retry_on_json_parse": True,
            "llm_pair_retry_max_tokens": 4096,
            "top_k_candidates": 100,
            "max_candidates_for_llm": 100,
            "max_rule_pairs_for_llm": 120,
            "max_selected_rule_pairs_for_llm": 70,
            "max_llm_pairs_per_doc": 60,
            "max_evidence_windows_for_llm": 8,
            "max_document_chars_for_llm": 3600,
            "llm_max_dynamic_doc_type_anchor_rule_pairs": 35,
            "llm_max_same_window_parent_expansion_rule_pairs": 30,
            "llm_max_reverse_reserve_rule_pairs": 8,
            "llm_max_self_alias_reserve_rule_pairs": 8,
            "parent_anchor_labels": ["document", "product or service", "system"],
            "file_alias_suffixes": ["ttl", "rdf"],
            "max_file_alias_candidates_per_doc": 80,
            "parent_anchor_max_subjects_per_doc": 120,
            "semantic_type_anchor_labels": [
                "beef steak (raw)", "circumscissile capsule fruit", "Crohn's disease", "Etelinae",
                "food physical quality", "inflammatory bowel disease", "leaf", "Metacarcinus",
                "mm topic computational discrete", "opacity", "optical quality", "protein", "radioisotope",
                "radionuclide", "salt water", "suspended substance", "vascular leaf", "water vapor",
            ],
            "semantic_type_anchor_max_anchor_rank": 80,
            "semantic_type_anchor_max_anchors_per_doc": 8,
            "semantic_type_anchor_max_subject_rank": 90,
            "semantic_type_anchor_max_subjects_per_anchor": 70,
            "semantic_type_anchor_require_text_cue": True,
            "dynamic_type_anchor_max_anchors_per_doc": 4,
            "dynamic_type_anchor_max_subjects_per_anchor": 30,
            "dynamic_type_anchor_max_pairs_per_doc": 120,
            "dynamic_type_anchor_max_anchor_rank": 70,
            "dynamic_type_anchor_max_subject_rank": 90,
            "dynamic_type_anchor_max_token_count": 7,
            "dynamic_type_anchor_max_subject_tokens": 12,
            "dynamic_type_anchor_min_subjects": 2,
            "dynamic_type_anchor_min_score": 8,
            "rule_retention_boost_max_rank_sum": 140,
            "same_window_parent_expansion_max_object_rank": 90,
            "same_window_parent_expansion_max_subject_rank": 100,
            "same_window_parent_expansion_max_subjects_per_parent": 24,
            "max_reverse_reserve_pairs_per_doc": 60,
            "max_self_alias_reserve_pairs_per_doc": 60,
            "self_alias_reserve_max_rank": 80,
            "llm_candidate_evidence_chars": 80,
            "llm_rule_pair_evidence_chars": 90,
            "llm_evidence_window_chars": 320,
            "llm_retry_max_candidates_for_llm": 80,
            "llm_retry_max_rule_pairs_for_llm": 80,
            "llm_retry_max_evidence_windows_for_llm": 5,
            "llm_retry_max_document_chars_for_llm": 2400,
            "llm_retry_max_selected_rule_pairs": 45,
            "llm_retry_max_new_pairs": 30,
            "llm_retry_max_dynamic_doc_type_anchor_rule_pairs": 20,
            "llm_retry_max_same_window_parent_expansion_rule_pairs": 18,
            "llm_retry_max_reverse_reserve_rule_pairs": 5,
            "llm_retry_max_self_alias_reserve_rule_pairs": 5,
            "max_pairs_per_doc": 220,
            "max_candidates_per_window": 28,
            "train_profile_pair_min_count": 1000,
            "feature_weights": {
                "relation_cue": 1.6,
                "lexical_head": 1.5,
                "enumeration": 0.8,
                "parenthetical_variant": 1.0,
                "same_window": 0.5,
                "definition_or_classification": 0.7,
                "train_pattern": 0.25,
                "token_containment": 0.4,
                "candidate_layer_pair_diagnostic": 0.3,
                "downstream_parent_anchor": 4.0,
                "file_alias_subject": 0.6,
                "semantic_type_anchor": 3.4,
                "dynamic_doc_type_anchor": 3.5,
                "same_window_parent_expansion": 0.6,
                "rule_retention_boost": 1.2,
                "reverse_reserve": 2.4,
                "self_alias_reserve": 2.8,
            },
        }
        self.pair_proposal_settings = {**default_pair_proposal_settings, **(pair_proposal_settings or {})}
        default_parent_selection_settings = {
            "method": "subject_wise_competitive_parent_selection",
            "request_timeout_seconds": 120,
            "allowed_predicates": ["is-a", "instance-of"],
            "llm_parent_selection_prompt_version": "subject_wise_competitive_parent_selection_full",
            "parent_selection_max_tokens": 4096,
            "max_pairs_for_llm_per_doc": 180,
            "max_object_options_per_subject": 8,
            "max_selected_edges_per_subject": 2,
            "subject_group_batch_size": 12,
            "critic_batch_size": 25,
            "max_document_chars_for_llm": 3200,
            "max_evidence_windows_for_llm": 8,
            "window_evidence_chars": 320,
            "pair_evidence_chars": 360,
            "few_shot_examples_per_predicate": 8,
            "min_accept_confidence": 0.74,
            "max_verified_triples_per_doc": 35,
            "enable_anchor_profile_pass": True,
            "anchor_profile_targets": ["document", "product or service", "system"],
            "max_anchor_profile_pairs": 48,
            "anchor_profile_min_confidence": 0.72,
            "suppress_anchor_profile_prompt_for_profiles": ["ordinary_taxonomy", "unknown"],
            "product_anchor_require_llm_selected_or_explicit": True,
            "anchor_recovery_min_profile_confidence": 0.82,
            "anchor_recovery_min_pass1_confidence": 0.88,
            "anchor_recovery_confidence_cap": 0.82,
            "max_document_anchor_variants_per_base": 2,
            "enable_document_item_selection": True,
            "max_document_item_candidates_per_doc": 120,
            "document_item_batch_candidate_count": 36,
            "max_document_items_per_doc": 32,
            "max_document_item_variants_per_base": 1,
            "document_item_allow_two_independent_variants": True,
            "document_item_min_confidence": 0.78,
            "document_item_max_document_chars_for_llm": 1800,
            "document_item_max_evidence_windows_for_llm": 5,
            "document_item_window_evidence_chars": 220,
            "document_item_pair_evidence_chars": 140,
            "document_item_reject_evidence_types": ["weak"],
            "enable_second_chance_verifier": True,
            "second_chance_batch_size": 20,
            "max_second_chance_candidates_per_doc": 40,
            "max_second_chance_triples_per_doc": 12,
            "second_chance_free_rank": 80,
            "second_chance_max_rank": 120,
            "second_chance_min_confidence": 0.86,
            "second_chance_max_object_tokens": 7,
            "second_chance_max_accepted_context": 48,
            "second_chance_reject_existing_parent_without_multi_tag": True,
            "second_chance_reject_evidence_types": ["weak"],
            "second_chance_forbidden_risk_tags": ["too_broad", "reverse", "alias_only", "unsupported"],
        }
        self.parent_selection_settings = {**default_parent_selection_settings, **(parent_selection_settings or {})}
        default_graph_revision_settings = {
            "method": "retrieval_calibrated_graph_revision",
            "request_timeout_seconds": 120,
            "allowed_predicates": ["is-a", "instance-of"],
            "llm_graph_revision_prompt_version": "retrieval_calibrated_graph_revision_full",
            "graph_revision_max_tokens": 4096,
            "graph_revision_repair_max_tokens": 2048,
            "json_repair_bad_content_chars": 2400,
            "json_repair_original_prompt_chars": 3600,
            "max_pairs_for_context": 180,
            "max_candidates_for_context": 140,
            "max_document_chars_for_llm": 3200,
            "max_evidence_windows_for_llm": 8,
            "window_evidence_chars": 320,
            "pair_evidence_chars": 260,
            "title_chars": 220,
            "case_index_text_preview_chars": 1000,
            "case_index_retrieval_text_chars": 2400,
            "case_index_max_doc_triples": 80,
            "case_index_parent_examples": 12,
            "case_index_pattern_examples": 16,
            "case_index_pattern_parent_norms": 60,
            "case_index_max_edge_cards": 50000,
            "case_index_hard_negative_count": 12,
            "retrieval_query_text_chars": 2400,
            "retrieval_query_max_windows": 8,
            "retrieval_max_candidate_labels": 120,
            "retrieval_max_pair_labels": 180,
            "retrieval_query_parent_preview": 40,
            "retrieval_similar_train_documents": 2,
            "retrieval_parent_policy_cases": 6,
            "retrieval_subject_pattern_cases": 6,
            "retrieval_edge_contrast_cases": 6,
            "retrieval_hard_negative_cases": 6,
            "retrieval_doc_example_triples": 16,
            "retrieval_parent_examples": 6,
            "retrieval_pattern_examples": 6,
            "retrieval_pattern_parent_norms": 16,
            "retrieval_edge_neighbors": 4,
            "audit_similar_train_documents": 1,
            "audit_parent_policy_cases": 5,
            "audit_subject_pattern_cases": 3,
            "audit_edge_contrast_cases": 3,
            "audit_hard_negative_cases": 4,
            "audit_current_parent_candidates": 30,
            "critic_parent_policy_cases": 4,
            "critic_edge_contrast_cases": 4,
            "critic_hard_negative_cases": 4,
            "audit_min_confidence": 0.72,
            "max_base_triples_for_prompt": 80,
            "max_base_triples_for_edit": 80,
            "max_pairs_for_edit_candidates": 180,
            "max_missing_pair_action_items": 80,
            "max_current_parent_candidates": 60,
            "max_edit_actions_per_doc": 24,
            "max_actions_for_critic": 50,
            "edit_min_replace_confidence": 0.78,
            "edit_min_add_confidence": 0.84,
            "edit_min_reject_confidence": 0.78,
            "critic_min_confidence": 0.72,
            "systematic_replacement_min_examples": 3,
            "systematic_replacement_max_extra": 40,
            "max_verified_triples_per_doc": 45,
            "graph_summary_parent_count": 20,
            "graph_summary_sample_triples": 30,
            "candidate_parent_summary_count": 30,
            "candidate_label_summary_count": 40,
            "diagnostic_max_actions": 40,
        }
        self.graph_revision_settings = {**default_graph_revision_settings, **(graph_revision_settings or {})}

        # The team's instructions for each kind of request.
        default_system_prompts = {
            "endpoint_extraction": (
                "You extract high-recall ontology node candidates from the current "
                "document only. Return JSON only."
            ),
            "endpoint_window_extraction": (
                "You extract ontology node surface candidates from focused evidence "
                "windows. Return compact valid JSON only."
            ),
            "endpoint_selection": (
                "You are an evidence-aware listwise selector for ontology endpoint "
                "candidates. Select only from provided candidate IDs and return JSON only."
            ),
            "endpoint_label_verification": (
                "You verify whether retrieved train canonical ontology labels are "
                "supported by current-document evidence. Return JSON only."
            ),
            "pair_proposal": """You construct endpoint pairs for ontology triples.
You are not deciding final predicates. You only select or add subject-object endpoint pairs.
Use only the candidate IDs provided in the prompt. Do not invent new labels.
Return one compact JSON object only. No markdown, comments, evidence text, or explanations.""",
            "parent_anchor_profile": """You classify the document-level regime for taxonomy anchor handling.
Return one compact JSON object only. Do not output triples. Do not invent labels.""",
            "parent_subject_group": """You are selecting direct primitive taxonomy edges for ontology construction.
You compare candidate parents for the same subject and select only the closest direct parent edges.
Allowed predicates are exactly is-a and instance-of. Reject broad, transitive, associated, reverse, unsupported, or alias-only edges.
Return one compact JSON object only. No markdown or explanations.""",
            "parent_edge_critic": """You are a strict critic for primitive ontology triples.
Verify only direct taxonomy edges. Reject broad/transitive/associated/same-window-only edges.
Allowed final predicates are exactly is-a and instance-of.
Return one compact JSON object only. No markdown or explanations.""",
            "parent_document_item": """You select real document items from candidate document-anchor pairs.
Do not generate triples or labels. Reject generated aliases and unsupported file-like variants.
Return one compact JSON object only. No markdown or explanations.""",
            "parent_second_chance": """You are a conservative second-chance verifier for primitive ontology triples.
Accept only direct, well-supported is-a or instance-of edges. Reject broad, reverse, associated, unsupported, and alias-only pairs.
Return one compact JSON object only. No markdown or explanations.""",
            "graph_revision": (
                "You are a conservative ontology graph auditor. Return strict JSON only. "
                "Use retrieved train cases to infer annotation policy, but use current evidence for the target document."
            ),
            "graph_revision_repair": "Return strict valid JSON only. Repair or regenerate the requested object conservatively.",
        }
        self.system_prompts = {**default_system_prompts, **(system_prompts or {})}

        self.cache_dir = cache_dir
        self.show_progress = show_progress
        self.construction_target = construction_target

        self.train_data: Dict[str, List[Dict[str, Any]]] = {}
        self._context_pattern = re.compile(r"^\s*Title:\s*(?P<title>.*?)\s*\n\s*\n\s*Content:\s*\n?(?P<text>.*)$",
                                           re.DOTALL)
        # The team's helper objects (caches, API clients, training banks ...) are plain records made by the
        # ``_new_...`` methods below, with their methods attached.
        self._record = type("VUL337Record", (), {})
        # The two error types of the team's code.
        self._missing_api_key_error = type("MissingApiKeyError", (RuntimeError,), {})

        def json_parse_error_init(error, message: str, *, content: str = "", api_calls: int = 1):
            ValueError.__init__(error, message)
            error.content = str(content or "")
            error.content_preview = error.content[:500]
            error.api_calls = api_calls

        self._json_parse_error = type("JsonParseError", (ValueError,), {"__init__": json_parse_error_init})
        self._init_tables()

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings as a dict, without the API key.

        ``VUL337FSLearner(**learner.get_config())`` builds a learner with the same settings.
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """Nothing to load: each step sends its own requests. A ``model_id`` given here replaces the chat model."""
        if model_id is not None:
            self.model_id = model_id

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """Keep the training records, or predict the triples of each test record."""
        records = data if isinstance(data, list) else [data]
        if test:
            return self._construction_predict(records)
        self._construction_fit(records)
        return None

    # ---------------------------------------- The four steps

    def discover_endpoints(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Step 1: find the passages of each record that hold evidence, and the entities its triples can use.

        Args:
            records: Records with an ``"id"`` and a ``"context"`` (``"Title: ...\\n\\nContent:\\n..."``).

        Returns:
            The work so far, to pass to ``propose_pairs``: the records as the team's rows (``"inputs"``), their
            ``"ids"``, and for each record its candidate entities (``"candidates"``), first candidate pairs
            (``"candidate_pairs"``) and evidence passages (``"evidence_windows"``).
        """
        self._check_ready()
        config = self._stage_configs()["endpoint"]
        split = "test"  # the name the team's steps give the documents they predict
        inputs = self._plain(self._input_rows(records))
        self._stage_header("[1/4] Evidence-Grounded Endpoint Discovery", self.show_progress)
        documents = self._input_documents(inputs)
        example = self._build_example(split, documents, len(documents))
        raw_predictions = self._predict([example], config=config, train=self._plain(self.train_data))
        return {
            "ids": [str(document["record_id"]) for document in documents],
            "inputs": inputs,
            "candidates": self._plain(self._to_candidate_layer_records(raw_predictions, documents, split),
                                      sort_keys=True),
            "candidate_pairs": self._plain(self._to_candidate_pair_records(raw_predictions, documents, split),
                                           sort_keys=True),
            "evidence_windows": self._plain(self._to_evidence_window_records(raw_predictions, documents, split),
                                            sort_keys=True),
        }

    def propose_pairs(self, work: Dict[str, Any]) -> Dict[str, Any]:
        """
        Step 2: build and rank the (subject, parent) pairs of each record's entities.

        Args:
            work: What ``discover_endpoints`` returned.

        Returns:
            The work so far with the ranked pairs of each record (``"pairs"``), to pass to ``select_parents``.
        """
        self._check_ready()
        config = self._stage_configs()["pairs"]
        ids, inputs = work["ids"], work["inputs"]
        self._stage_header("[2/4] Evidence-Guided Directed Pair Proposal", self.show_progress)
        top_k = int(config.get("top_k_candidates") or 100)
        candidates_by_id = self._load_candidates_by_id(self._plain(work["candidates"]), ids=ids, top_k=top_k)
        windows_by_id = self._load_windows_by_id(self._plain(work["evidence_windows"]), ids=ids)
        inputs_by_id = self._load_inputs_by_id(self._plain(inputs), ids=ids)
        existing_pairs_by_id = self._load_existing_pairs_by_id(self._plain(work["candidate_pairs"]), ids=ids)
        candidates_by_id = self._inject_parent_anchors(
            ids=ids,
            candidates_by_id=candidates_by_id,
            inputs_by_id=inputs_by_id,
            config=config,
        )
        pairs = self._build_pair_records(
            ids=ids,
            candidates_by_id=candidates_by_id,
            windows_by_id=windows_by_id,
            inputs_by_id=inputs_by_id,
            existing_pairs_by_id=existing_pairs_by_id,
            train_bank=self._pair_pattern_bank_from_rows(self._plain(self.train_data["triples"])),
            config=config,
            split="test",
            progress_callback=self._pair_print_progress if self.show_progress else None,
        )
        return {**work, "pairs": self._plain(pairs)}

    def select_parents(self, work: Dict[str, Any]) -> Dict[str, Any]:
        """
        Step 3: choose the parents of each subject among its pairs, which gives a first graph for each record.

        Args:
            work: What ``propose_pairs`` returned.

        Returns:
            The work so far with the first graph of each record (``"base_graph"``), to pass to ``revise_graph``.
        """
        self._check_ready()
        config = self._stage_configs()["parents"]
        ids = work["ids"]
        self._stage_header("[3/4] Subject-Wise Competitive Parent Selection", self.show_progress)
        base_graph = self._build_parent_selection_records(
            ids=ids,
            pair_records_by_id=self._load_records_by_id(self._plain(work["pairs"]), ids=ids),
            windows_by_id=self._load_windows_by_id(self._plain(work["evidence_windows"]), ids=ids),
            inputs_by_id=self._load_inputs_by_id(self._plain(work["inputs"]), ids=ids),
            train_examples=self._parent_load_train_examples(self._plain(self.train_data["triples"]), config),
            config=config,
            split="test",
            progress_callback=self._print_parent_selection_progress if self.show_progress else None,
        )
        return {**work, "base_graph": self._plain(base_graph)}

    def revise_graph(self, work: Dict[str, Any]) -> Dict[str, Any]:
        """
        Step 4: check and correct the first graph of each record, with similar training documents as examples.

        Args:
            work: What ``select_parents`` returned.

        Returns:
            The work so far with the final graph (``"graph"``): one record per document, in input order, with its
            triples under ``"primitive_ontology_triples"``.
        """
        self._check_ready()
        config = self._stage_configs()["graph"]
        ids = work["ids"]
        self._stage_header("[4/4] Retrieval-Calibrated Graph Revision", self.show_progress)
        graph = self._build_graph_revision_records(
            ids=ids,
            base_records_by_id=self._load_records_by_id(self._plain(work["base_graph"]), ids=ids),
            pair_records_by_id=self._load_records_by_id(self._plain(work["pairs"]), ids=ids),
            candidates_by_id=self._load_candidates_by_id(
                self._plain(work["candidates"]), ids=ids, top_k=config.get("max_candidates_for_context")
            ),
            windows_by_id=self._load_windows_by_id(self._plain(work["evidence_windows"]), ids=ids),
            inputs_by_id=self._load_inputs_by_id(self._plain(work["inputs"]), ids=ids),
            train_case_index=self._build_train_case_index(
                train_inputs=self._plain(self.train_data["input"]),
                train_triples=self._plain(self.train_data["triples"]),
                config=config,
            ),
            config=config,
            split="test",
            progress_callback=self._graph_print_progress if self.show_progress else None,
        )
        return {**work, "graph": self._plain(graph)}

    # ---------------------------------------- Fit and predict

    def _construction_fit(self, data: List[Dict[str, Any]]) -> None:
        """Keep the training records as the team's three training tables: inputs, gold entities and gold triples."""
        if not data:
            raise ValueError(f"{type(self).__name__} needs at least one labeled training record.")
        for sample in data:
            if self.construction_target not in sample:
                raise ValueError(f"Construction training records need '{self.construction_target}'.")
        inputs = self._input_rows(data)
        self.train_data = {
            "input": inputs,
            "entities": [{"id": row["id"], "entities": self._entities(sample)} for row, sample in zip(inputs, data)],
            "triples": [{"id": row["id"],
                         "primitive_ontology_triples": [list(t) for t in sample[self.construction_target]]}
                        for row, sample in zip(inputs, data)],
        }

    def _construction_predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Run the four steps over the test records and return the triples of each."""
        if not data:
            return []
        work = self.revise_graph(self.select_parents(self.propose_pairs(self.discover_endpoints(data))))
        by_id = {str(record.get("id") or ""): record for record in work["graph"]}
        predictions = []
        for row, sample in zip(work["inputs"], data):
            if row["id"] not in by_id:
                raise RuntimeError(f"The graph revision step returned no prediction for record {row['id']}.")
            triples = []
            for triple in by_id[row["id"]].get("primitive_ontology_triples") or []:
                if isinstance(triple, (list, tuple)) and len(triple) == 3:
                    head, relation, tail = (str(value).strip() for value in triple)
                    if head and tail and relation in ("is-a", "instance-of"):
                        triples.append([head, relation, tail])
            predictions.append({"id": sample["id"], self.construction_target: triples})
        return predictions

    def _check_ready(self) -> None:
        if not self.train_data:
            raise RuntimeError("Call fit() with labeled training records first.")
        if not self.api_key and not self.cache_dir:
            raise RuntimeError("Pass api_key (or a cache_dir with saved answers) first.")

    def _stage_configs(self) -> Dict[str, Dict[str, Any]]:
        """Each step's settings together with the shared model settings, as the team's code reads them."""
        shared = {
            "model": self.model_id,
            "api_key": self.api_key,
            "deepseek_api_base": f"{self.base_url.rstrip('/')}/chat/completions",
            "temperature": self.temperature,
            "thinking_type": self.thinking_type or "",
            "max_tokens_field": self.max_tokens_field,
            "max_retries": self.max_retries,
            "empty_content_retries": self.empty_answer_retries,
            "max_parallel_requests": self.max_parallel_requests,
        }
        configs = {}
        for name, settings in (
            ("endpoint", self.endpoint_discovery_settings),
            ("pairs", self.pair_proposal_settings),
            ("parents", self.parent_selection_settings),
            ("graph", self.graph_revision_settings),
        ):
            config = self._plain({**settings, **shared})
            for key, file_name in self._stage_cache_files[name].items():
                config[key] = self._cache_path(self.cache_dir, file_name) if self.cache_dir else None
            configs[name] = config
        configs["endpoint"]["print_progress"] = self.show_progress
        return configs

    def _split_context(self, context: str) -> Tuple[str, str]:
        """Split a ``Title: ... Content: ...`` context into its title and text."""
        match = self._context_pattern.match(context or "")
        if match:
            return match.group("title").strip(), match.group("text").strip()
        return "", (context or "").strip()

    def _input_rows(self, records: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """Turn records into the team's input rows, ``{"id", "title", "text"}``."""
        rows, seen = [], set()
        for sample in records:
            doc_id = str(sample.get("id") or "").strip()
            if not doc_id:
                raise ValueError("Every record needs a non-empty 'id'.")
            if doc_id in seen:
                raise ValueError(f"Duplicate record id: {doc_id}")
            seen.add(doc_id)
            title, text = self._split_context(sample.get("context", ""))
            rows.append({"id": doc_id, "title": title, "text": text})
        return rows

    def _entities(self, sample: Dict[str, Any]) -> List[str]:
        """Return a training record's terms, types and triple entities, in first-seen order."""
        entities: Dict[str, None] = {}
        for label in list(sample.get("terms", [])) + list(sample.get("types", [])):
            entities[str(label)] = None
        for head, _, tail in sample[self.construction_target]:
            entities[str(head)] = None
            entities[str(tail)] = None
        return [label for label in entities if label.strip()]

    # ---------------------------------------- The team's code
    # Everything below is the team's code (``VUL337-OL_TaskA_Flagship``), moved into this class: each function is a
    # private method, each module constant is set in ``_init_tables``, and each helper class is a ``_new_<name>``
    # method that returns a plain record plus ``_<name>_<method>`` methods. Its prompts, budgets and thresholds are
    # unchanged; the instructions of each request come from ``system_prompts``.

    # =====================================================================================================================
    # Stage file input/output helpers (pipeline_io.py)
    # =====================================================================================================================
    # Shared JSON and pipeline-artifact readers.
    def _safe_int(self, value, default=0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _safe_float(self, value, default=0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _uses_rationale_guided_selection(self, cfg):
        return bool(cfg.get("enable_stage3_rationale_hints"))

    def _clean_label(self, value):
        text = str(value or "").strip()
        text = re.sub(r"^[\s:;,.'\"-]+", "", text)
        text = re.sub(r"[\s:;,'\"]+$", "", text)
        text = re.sub(r"\s+([)])", r"\1", text)
        text = re.sub(r"([(])\s+", r"\1", text)
        if text.endswith(".") and not re.search(r"\.(ttl|rdf)$", text, re.I):
            text = text[:-1].rstrip()
        while text.endswith((",", ";", ":")):
            text = text[:-1].rstrip()
        text = re.sub(r"\s+", " ", text)
        return text

    def _build_candidate_ner_prompt(self, document, text, windows, retrieved_examples, cfg):
        window_lines = []
        for window in windows[:8]:
            window_lines.append(
                f"- id={window.window_id} type={window.type} cue={window.cue}: {window.text[:360]}"
            )
        fewshot_blocks = []
        gold_limit = int(cfg.get("fewshot_gold_entities_per_example") or 18)
        hard_limit = int(cfg.get("hard_negatives_per_example") or 10)
        for item in retrieved_examples[: int(cfg.get("top_k_fewshot_examples") or 3)]:
            fewshot_blocks.append(
                json.dumps(
                    {
                        "train_id": item.get("id"),
                        "title": item.get("title"),
                        "snippet": item.get("snippet"),
                        "gold_nodes": item.get("entities", [])[:gold_limit],
                        "hard_negatives": item.get("hard_negatives", [])[:hard_limit],
                    },
                    ensure_ascii=False,
                )
            )
        return (
            "Extract a HIGH-RECALL list of ontology node candidates from this document.\n"
            "This is Stage 1 candidate generation. A later stage will filter false positives, "
            "so do NOT be conservative. If a phrase might be a primitive ontology triple "
            "subject/object, include it.\n\n"
            "Use the train examples only to learn annotation style. Do not copy train labels "
            "unless the same label or a direct textual variant is supported by the target document.\n\n"
            "Recall-oriented rules:\n"
            "- Output many candidates when the document contains lists; target 50-120 candidates if supported by text.\n"
            "- Extract every item in enumerations individually, not only combined phrases.\n"
            "- Preserve complete official-looking labels: parentheses, commas, slashes, hyphens, underscores, dots, file extensions.\n"
            "- Preserve parenthetical qualifiers such as '(raw)', '(eurofir)', '(efsa foodex2)', '(bone-in, raw)'.\n"
            "- For FoodEx/EFSA/EuroFIR/GS1-style text, extract the full food/product label with its qualifier, e.g. 'bovine, minced meat (efsa foodex2)', 'milk (eurofir)'.\n"
            "- For code lists, extract exact codes and code labels, preserving dots/spaces where visible, e.g. 'S.ESTC', 'H.STMIX', 'L.B.S.N.P'.\n"
            "- For country lists or glued country names, include normalized country labels if clearly present, e.g. 'Saudi Arabia', 'New Zealand', 'Timor Leste'.\n"
            "- For minerals, taxonomy, diseases, foods, equipment, files, and short technical terms, include short labels too; do not require multi-word phrases.\n"
            "- Include parent/umbrella nodes only when explicitly stated, e.g. 'country', 'mineral', 'sensor', 'berry fruit'.\n"
            "- Avoid generic background words only when they are clearly not node-like; recall is more important than precision here.\n"
            "- Do not predict relations or triples.\n"
            "\nFailure checklist:\n"
            "- Do not output only 'bovine minced meat efsa'; also output 'bovine, minced meat (efsa foodex2)' when supported.\n"
            "- Do not output only combined phrases such as 'blueleaf huckleberry oheloberry gooseberry'; split each item.\n"
            "- Do not drop codes like 'H.WADB', 'S.ESTC', 'A.ADM2'.\n"
            "- Do not skip one-word node labels when they are technical endpoints: 'camera', 'sensor', 'lidar', 'mineral', 'country'.\n"
            "\nReturn JSON with these exact top-level arrays. Use empty arrays if none:\n"
            "{\n"
            '  "food_product_labels": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "code_or_file_labels": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "country_or_place_labels": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "taxonomy_or_mineral_labels": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "biomedical_labels": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "general_ontology_nodes": [{"surface":"...","canonical_label":"...","evidence":"...","confidence":0.0}],\n'
            '  "candidates": [{"surface":"optional duplicate-compatible list","canonical_label":"...","evidence":"...","confidence":0.0}]\n'
            "}\n\n"
            f"Title: {document.get('title') or ''}\n\n"
            f"Selected evidence windows:\n" + "\n".join(window_lines) + "\n\n"
            "Similar train examples:\n"
            + "\n".join(fewshot_blocks)
            + "\n\n"
            f"Text:\n{text}"
        )

    def _build_window_candidate_ner_prompt(self, document, windows, cfg=None):
        del cfg
        prompt_windows = []
        for window in windows:
            prompt_windows.append(
                {
                    "window_id": window.window_id,
                    "type": window.type,
                    "profile": window.profile,
                    "cue": window.cue,
                    "text": window.text,
                }
            )
        return (
            "Extract high-recall ontology node SURFACE candidates from focused evidence windows.\n"
            "This is Stage 1 candidate generation only. A later stage may canonicalize or filter.\n\n"
            "Rules:\n"
            "- Use only the text inside each target window plus the title for context.\n"
            "- Extract every atomic list/enumeration item separately.\n"
            "- For dense windows, be exhaustive: scan the whole window and list all visible node-like labels.\n"
            "- Do not summarize a dense/list window as a category; enumerate the individual endpoints.\n"
            "- Include rare single-token technical labels when visible, especially compact mineral/protein/additive/file/code/taxonomy names.\n"
            "- Preserve parentheses, commas, dots, slashes, hyphens, underscores, and file/code punctuation exactly when visible.\n"
            "- Keep short technical nodes when explicit: codes, files, countries, minerals, taxonomy names, diseases, foods, equipment.\n"
            "- If a label appears with a parenthetical qualifier, keep the full parenthetical surface form.\n"
            "- If a code-like token appears alone in a list, output that code as its own surface candidate, not wrapped in a sentence.\n"
            "- Prefer complete node labels over surrounding sentence fragments.\n"
            "- Do not infer neighboring train labels or relations.\n"
            "- Return only JSON, no Markdown.\n\n"
            'Return JSON exactly as: {"windows":[{"window_id":"...", "entities":[{"surface":"...",'
            '"canonical_label":"...", "confidence":0.0, "reason":"definition|classification|enumeration|code|file|list"}]}]}\n\n'
            f"Document ID: {document.get('record_id') or document.get('id') or ''}\n"
            f"Title: {document.get('title') or ''}\n\n"
            "Evidence windows:\n"
            + json.dumps(prompt_windows, ensure_ascii=False, indent=2)
        )

    def _build_stage3_selector_prompt(
        self, document,
        candidates,
        windows,
        retrieved_examples,
        cfg,
        batch_start,
        context_candidates=None,
    ):
        candidate_items = []
        del batch_start
        rationale_enabled = self._uses_rationale_guided_selection(cfg)
        context_candidates = list(context_candidates or candidates)
        for candidate_id, candidate in enumerate(candidates, start=1):
            candidate_items.append(
                {
                    "id": candidate_id,
                    "label": candidate.canonical_label or candidate.label,
                    "profile": candidate.profile,
                    "stage2_rank": self._safe_int(getattr(candidate, "stage2_rank", candidate_id), candidate_id),
                    "stage2_score": round(float(candidate.score or 0.0), 4),
                    "sources": sorted(candidate.sources),
                    "evidence_type": candidate.evidence_type,
                    "evidence": candidate.evidence[:320],
                    "surface_label": candidate.surface_label or candidate.label,
                    "canonical_alignment_type": candidate.canonical_alignment_type,
                    "retrieval_reasons": candidate.retrieval_reasons,
                }
            )

        evidence_items = [
            {
                "window_id": item.get("window_id"),
                "type": item.get("type"),
                "text": str(item.get("text") or "")[:420],
                "cue": item.get("cue"),
                "profile": item.get("profile"),
            }
            for item in windows
        ]

        fewshot_blocks = []
        gold_limit = int(cfg.get("fewshot_gold_entities_per_example") or 18)
        hard_limit = int(cfg.get("hard_negatives_per_example") or 12)
        for item in retrieved_examples:
            block = {
                "train_id": item.get("id"),
                "title": item.get("title"),
                "gold_nodes": item.get("entities", [])[:gold_limit],
                "hard_negatives": item.get("hard_negatives", [])[:hard_limit],
                "lesson": (
                    "Gold nodes are official triple endpoints; hard negatives are "
                    "text phrases that looked relevant but were not selected."
                ),
            }
            if rationale_enabled:
                block["annotation_rationales"] = self._stage3_fewshot_rationales(item, cfg)
            fewshot_blocks.append(block)

        rationale_rules = ""
        document_hint_section = ""
        reason_enum = (
            "explicit_list_item|definition_target|classification_endpoint|file_or_code|"
            "canonical_variant|technical_endpoint|recall_reserve"
        )
        if rationale_enabled:
            reason_enum = (
                "explicit_list_item|definition_target|classification_endpoint|file_or_code|"
                "canonical_variant|technical_endpoint|parent_endpoint_for_list|recall_reserve"
            )
            document_hints = self._build_stage3_document_selection_hints(candidates, context_candidates, cfg)
            document_hint_section = (
                "\n\nDocument selection hints:\n"
                + json.dumps(document_hints, ensure_ascii=False, indent=2)
            )
            rationale_rules = (
                "- Short parent/class endpoints can be important downstream triple objects.\n"
                "- Do not drop a short parent/class endpoint only because it is broad if "
                "many candidate children or sibling labels depend on it.\n"
                "- When a short parent/class endpoint organizes a visible list or several "
                "specific children, use reason parent_endpoint_for_list.\n"
                "- Medium priority is a recall reserve for downstream triple extraction, "
                "not a final strong claim.\n"
            )

        return (
            "Task: Evidence-aware ontology endpoint selection.\n\n"
            "You are given a document title, evidence snippets, similar train examples, "
            "hard negatives, and a noisy list of candidate ontology node labels produced "
            "by earlier stages. Select candidate IDs that should remain in the candidate "
            "layer for downstream primitive ontology triple extraction.\n\n"
            "Rules:\n"
            "- This is NOT entity extraction.\n"
            "- Do NOT generate new labels.\n"
            "- Do NOT rewrite labels.\n"
            "- Do NOT merge or split labels.\n"
            "- Only select from the provided candidate IDs.\n"
            "- A selected candidate should be plausible as a subject or object of a primitive ontology triple.\n"
            "- Current-document evidence is mandatory.\n"
            "- Prefer atomic ontology endpoints over descriptive sentence fragments.\n"
            "- Keep recall: if a candidate is plausible but uncertain, mark it as medium.\n"
            + rationale_rules
            + "\n"
            "Prefer candidates that are explicit list items, classification targets, defined concepts, "
            "file/code labels, taxonomy/mineral/biomedical/product labels, or canonical variants verified by Stage2.\n\n"
            "Reject candidates that are document titles or section-like summaries, broad themes, sentence fragments "
            "or n-grams with verbs, research/background/process descriptions, unsupported siblings/neighbors, "
            "or generic words unless clearly used as ontology endpoints.\n\n"
            'Return JSON only: {"selected":[{"id":1,"priority":"high|medium","confidence":0.0,'
            f'"reason":"{reason_enum}"' + "}],"
            '"rejected":[{"id":2,"reason":"descriptive_fragment|document_title|background_topic|too_generic|unsupported_neighbor|overlong_ngram"}]}\n\n'
            f"Document title: {document.get('title') or ''}\n\n"
            "Evidence snippets:\n"
            + json.dumps(evidence_items, ensure_ascii=False, indent=2)
            + document_hint_section
            + "\n\nSimilar train examples:\n"
            + json.dumps(fewshot_blocks, ensure_ascii=False, indent=2)
            + "\n\nCandidates:\n"
            + json.dumps(candidate_items, ensure_ascii=False, indent=2)
        )

    def _stage3_fewshot_rationales(self, example, cfg):
        limit = max(1, int(cfg.get("stage3_fewshot_rationale_limit") or 5))
        entities = [str(item or "") for item in example.get("entities", [])]
        hard_negatives = [str(item or "") for item in example.get("hard_negatives", [])]
        rationales = self._new_ordered_labels()
        rationales.add("Specific listed child labels are often selected as subject endpoints.")
        rationales.add("Short parent/class labels can be selected when they organize multiple specific children.")
        rationales.add("Descriptive title phrases and process/background phrases are usually hard negatives.")
        if any(self._endpoint_profile_for_label(label) == "ontology_file" or self._code_signature(label) for label in entities):
            rationales.add("File, code, and ontology document labels are selected only when explicit in the text.")
        if any(1 <= len(self._endpoint_normalize_label(label).split()) <= 2 for label in entities):
            rationales.add("Short labels are kept when they act as official class or parent endpoints.")
        if any(self._endpoint_profile_for_label(label) in {"foodex", "chemical_food"} for label in entities):
            rationales.add("Product or food endpoints should be atomic labels rather than long descriptive fragments.")
        if any(self._endpoint_profile_for_label(label) == "taxonomy" for label in entities):
            rationales.add("Taxonomy labels are selected when they name a rank, class, family, genus, or species endpoint.")
        if hard_negatives:
            rationales.add("Text appearance alone is not enough; background phrases can be hard negatives.")
        return rationales.items()[:limit]

    def _build_stage3_document_selection_hints(self, candidates, context_candidates, cfg):
        profiles = {}
        for candidate in context_candidates[: max(1, int(cfg.get("stage3_selector_input_limit_per_doc") or 120))]:
            profile = str(candidate.profile or "default")
            profiles[profile] = profiles.get(profile, 0) + 1
        high_value_profiles = [
            profile
            for profile, _count in sorted(
                profiles.items(),
                key=lambda item: (
                    item[0] not in {"taxonomy", "chemical_food", "foodex", "ontology_file", "biomedical", "country"},
                    -item[1],
                    item[0],
                ),
            )[:6]
            if profile and profile != "generic_phrase"
        ]
        return {
            "possible_parent_endpoints": self._detect_stage3_parent_endpoint_hints(candidates, context_candidates, cfg),
            "high_value_profiles": high_value_profiles,
            "warning": "Do not drop short parent endpoints if many sibling or child candidates depend on them.",
        }

    def _detect_stage3_parent_endpoint_hints(self, candidates, context_candidates, cfg):
        limit = max(0, int(cfg.get("stage3_parent_hint_limit") or 12))
        if limit <= 0:
            return []
        context = []
        for candidate in context_candidates:
            label = self._clean_label(candidate.canonical_label or candidate.label)
            norm = self._endpoint_normalize_label(label)
            if not norm:
                continue
            context.append(
                {
                    "label": label,
                    "norm": norm,
                    "tokens": set(norm.split()),
                    "profile": str(candidate.profile or self._endpoint_profile_for_label(label) or "default"),
                }
            )
        scored = []
        for candidate in candidates:
            label = self._clean_label(candidate.canonical_label or candidate.label)
            norm = self._endpoint_normalize_label(label)
            tokens = norm.split()
            if not norm or len(tokens) > 4:
                continue
            if len(tokens) == 1 and norm in self._stopwords:
                continue
            profile = str(candidate.profile or self._endpoint_profile_for_label(label) or "default")
            token_set = set(tokens)
            child_support = 0
            child_examples = []
            for item in context:
                other_norm = item["norm"]
                if other_norm == norm:
                    continue
                other_tokens = item["tokens"]
                support = 0
                if len(other_norm.split()) > len(tokens) and f" {norm} " in f" {other_norm} ":
                    support = 2
                elif tokens and tokens[-1] in other_tokens and len(other_tokens) > len(tokens):
                    support = 1
                elif token_set and len(token_set & other_tokens) >= min(2, len(token_set)):
                    support = 1
                if support:
                    child_support += support
                    if len(child_examples) < 4:
                        child_examples.append(item["label"])
            evidence_text = " ".join(
                [
                    str(candidate.evidence or ""),
                    str(candidate.evidence_type or ""),
                    " ".join(str(reason or "") for reason in candidate.retrieval_reasons),
                ]
            )
            has_cue = bool(
                self._cue_re.search(evidence_text)
                or str(candidate.evidence_type or "") in {"classification", "definition", "enumeration", "long_enumeration"}
                or "canonical_verified" in candidate.sources
            )
            profile_boost = 2 if profile in {"taxonomy", "chemical_food", "foodex", "ontology_file", "biomedical", "country"} else 0
            short_boost = 1 if len(tokens) <= 2 else 0
            rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
            rank_boost = 2 if rank <= 40 else 1 if rank <= 80 else 0
            weak_penalty = 2 if norm in self._weak_labels and not has_cue else 0
            score = child_support + profile_boost + short_boost + rank_boost + int(has_cue) - weak_penalty
            if child_support < 2 and not has_cue and profile_boost == 0:
                continue
            if score < 3:
                continue
            scored.append(
                {
                    "label": label,
                    "profile": profile,
                    "supporting_children": child_examples,
                    "hint_score": score,
                }
            )
        scored.sort(key=lambda item: (-item["hint_score"], item["profile"], item["label"].lower()))
        seen = set()
        results = []
        for item in scored:
            norm = self._endpoint_normalize_label(item["label"])
            if norm in seen:
                continue
            seen.add(norm)
            results.append(item)
            if len(results) >= limit:
                break
        return results

    def _build_canonical_verifier_prompt(self, document, text, pairs):
        items = []
        for index, pair in enumerate(pairs, start=1):
            surface = pair["surface"]
            match = pair["match"]
            items.append(
                {
                    "id": index,
                    "surface": surface.canonical_label or surface.label,
                    "retrieved_canonical_label": match["label"],
                    "retrieval_score": round(float(match["score"]), 4),
                    "profile": self._endpoint_profile_for_label(match["label"]),
                    "surface_evidence": surface.evidence[:360],
                    "retrieval_reasons": match.get("reasons", []),
                    "suggested_alignment_type": self._canonical_alignment_type(
                        surface.canonical_label or surface.label,
                        match,
                    ),
                }
            )
        return (
            "Task: Canonical boundary alignment for ontology node candidates.\n\n"
            "You are given a surface candidate extracted from the current document, "
            "a canonical label retrieved from train-only official ontology labels, "
            "and current-document evidence. Decide whether the retrieved canonical "
            "label is a faithful canonical form of the surface candidate.\n\n"
            "Accept if:\n"
            "- The canonical label is the same node with cleaner official boundary.\n"
            "- The canonical label removes extra descriptive context from the surface.\n"
            "- The canonical label restores official punctuation, underscores, file extensions, or parenthetical qualifiers visible or strongly implied by the surface evidence.\n"
            "- The canonical label is a head/parent endpoint explicitly supported by the surface evidence.\n\n"
            "Reject if:\n"
            "- The retrieved label is only semantically related.\n"
            "- It is a sibling, neighbor, or train-only label not evidenced in the current document.\n"
            "- It introduces a new entity not present in the surface evidence.\n"
            "- It is a broad theme or document topic rather than an ontology node endpoint.\n\n"
            "Important: similarity alone is not enough. Train labels are only canonical-form candidates. Current-document evidence is mandatory.\n\n"
            'Return JSON: {"items":[{"id":1,"surface":"...","canonical_label":"...",'
            '"decision":"accept|reject","confidence":0.0,'
            '"alignment_type":"exact_variant|file_extension|remove_context|add_context|head_label|reject_sibling|reject_no_evidence",'
            '"evidence":"..."}]}\n\n'
            f"Title: {document.get('title') or ''}\n\n"
            f"Text:\n{text}\n\n"
            "Items:\n"
            + json.dumps(items, ensure_ascii=False, indent=2)
        )

    def _phrase_contains(self, container_norm, phrase_norm):
        container_norm = self._endpoint_normalize_label(container_norm)
        phrase_norm = self._endpoint_normalize_label(phrase_norm)
        if not container_norm or not phrase_norm:
            return False
        return f" {phrase_norm} " in f" {container_norm} "

    def _canonical_alignment_type(self, surface_label, match):
        reasons = set(match.get("reasons") or [])
        canonical_label = match.get("label", "")
        surface_norm = self._endpoint_normalize_label(surface_label)
        canonical_norm = self._endpoint_normalize_label(canonical_label)
        if reasons.intersection({"normalized_exact", "variant_exact", "punctuation_sensitive_match"}):
            return "exact_variant"
        if "file_extension_variant" in reasons:
            return "file_extension"
        if "underscore_space_variant" in reasons:
            return "exact_variant"
        if "candidate_has_extra_context" in reasons or self._phrase_contains(surface_norm, canonical_norm):
            return "remove_context"
        if "candidate_missing_context" in reasons or self._phrase_contains(canonical_norm, surface_norm):
            return "add_context"
        if "canonical_head_in_surface" in reasons:
            return "head_label"
        return "exact_variant" if surface_norm == canonical_norm else "llm_accept"

    def _code_signature(self, label):
        codes = re.findall(
            r"\b(?:[A-Z]\.){1,8}[A-Z0-9]+(?:\.[A-Z0-9]+)*\b",
            str(label or ""),
            flags=re.I,
        )
        if codes:
            return "|".join(sorted(code.upper() for code in codes))
        return ""

    def _new_ordered_labels(self):
        ordered_labels = self._record()
        ordered_labels.add = functools.partial(self._ordered_labels_add, ordered_labels)
        ordered_labels.items = functools.partial(self._ordered_labels_items, ordered_labels)
        ordered_labels._items = []
        ordered_labels._seen = set()
        return ordered_labels

    def _ordered_labels_add(self, ordered_labels, label):
        label = self._clean_label(label)
        norm = self._endpoint_normalize_label(label)
        if not label or not norm or norm in ordered_labels._seen:
            return False
        ordered_labels._seen.add(norm)
        ordered_labels._items.append(label)
        return True

    def _ordered_labels_items(self, ordered_labels):
        return list(ordered_labels._items)

    def _endpoint_normalize_label(self, value):
        text = str(value or "").strip().lower()
        text = text.replace("_", " ")
        text = re.sub(rf"[{re.escape(string.punctuation)}]", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text

    def _endpoint_profile_for_label(self, label):
        text = str(label or "").lower()
        if re.search(r"\b(efsa|foodex2?|foodex)\b", text) or re.match(r"\s*\d{2,6}\s+-", text):
            return "foodex"
        if re.search(r"\.(ttl|rdf)\b", text) or self._code_signature(label):
            return "ontology_file"
        if re.search(r"\b\d+(?:\.\d+)?/\d+(?:\.\d+)?\s+of\s+the\b", text):
            return "numeric_definition"
        if re.search(r"\b(tribe|subtribe|family|genus|species|aceae|inae|eae|idae|ales)\b", text):
            return "taxonomy"
        if re.search(r"\b(country|saudi arabia|new zealand|timor leste|united states|united kingdom)\b", text):
            return "country"
        if re.search(r"\b(disease|disorder|syndrome|cell|protein|gene|enzyme|receptor|cytokine|lymphocyte)\b", text):
            return "biomedical"
        if re.search(r"\b(acid|salt|carbonate|phosphate|chloride|protein|additive|meat|fruit|vegetable|tomato|berry)\b", text):
            return "chemical_food"
        if len(self._endpoint_normalize_label(text).split()) <= 1:
            return "generic_phrase"
        return "default"

    # =====================================================================================================================
    # Stage 2: evidence-guided directed pair proposal (evidence_guided_directed_pair_proposal.py)
    # =====================================================================================================================
    # Evidence-guided directed-pair proposal for the Full configuration.
    #
    # The component converts endpoint identifiers into a bounded set of directed
    # subject-object proposals. Rules, document evidence, train-only weak statistics,
    # and an LLM selector determine plausible directions; predicate acceptance is
    # deferred to subject-wise parent selection.
    def _pair_normalize_label(self, value) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).lower()
        text = re.sub(r"[^0-9a-z]+", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    def _build_prompt_bundle(
        self, *,
        doc_id: str,
        record: dict,
        candidates: list[dict],
        windows: list[dict],
        document: dict,
        config: dict,
        compact: bool = False,
    ) -> dict:
        max_candidates = self._safe_int(
            config.get("llm_retry_max_candidates_for_llm" if compact else "max_candidates_for_llm"),
            self._safe_int(config.get("max_candidates_for_llm"), 100),
        )
        max_rule_pairs = self._safe_int(
            config.get("llm_retry_max_rule_pairs_for_llm" if compact else "max_rule_pairs_for_llm"),
            self._safe_int(config.get("max_rule_pairs_for_llm"), 120),
        )
        max_windows = self._safe_int(
            config.get("llm_retry_max_evidence_windows_for_llm" if compact else "max_evidence_windows_for_llm"),
            self._safe_int(config.get("max_evidence_windows_for_llm"), 8),
        )
        max_document_chars = self._safe_int(
            config.get("llm_retry_max_document_chars_for_llm" if compact else "max_document_chars_for_llm"),
            self._safe_int(config.get("max_document_chars_for_llm"), 3600),
        )
        candidate_evidence_chars = self._safe_int(config.get("llm_candidate_evidence_chars"), 80)
        rule_evidence_chars = self._safe_int(config.get("llm_rule_pair_evidence_chars"), 90)
        window_chars = self._safe_int(config.get("llm_evidence_window_chars"), 320)
        if compact:
            candidate_evidence_chars = min(candidate_evidence_chars, 50)
            rule_evidence_chars = min(rule_evidence_chars, 50)
            window_chars = min(window_chars, 220)

        candidates = candidates[:max_candidates]
        candidate_items = []
        for index, candidate in enumerate(candidates, start=1):
            candidate_items.append(
                {
                    "id": index,
                    "label": candidate["canonical_label"],
                    "rank": candidate["rank"],
                    "score": round(self._safe_float(candidate.get("candidate_score"), 0.0), 4),
                    "profile": candidate.get("profile") or "",
                    "evidence": self._pair_clip_text(candidate.get("evidence") or "", candidate_evidence_chars),
                }
            )

        candidate_id_by_norm = {candidate["norm"]: index for index, candidate in enumerate(candidates, start=1)}
        rule_pairs = []
        prompt_pair_counters = Counter()
        for index, pair in enumerate(record.get("pairs") or [], start=1):
            subject_id = candidate_id_by_norm.get(self._pair_normalize_label(pair.get("subject")))
            object_id = candidate_id_by_norm.get(self._pair_normalize_label(pair.get("object")))
            if subject_id is None or object_id is None:
                continue
            if not self._should_include_rule_pair_in_prompt(pair, prompt_pair_counters, config, compact):
                continue
            rule_pairs.append(
                {
                    "id": len(rule_pairs) + 1,
                    "subject_id": subject_id,
                    "object_id": object_id,
                    "subject": pair.get("subject"),
                    "object": pair.get("object"),
                    "score": round(self._safe_float(pair.get("score"), 0.0), 4),
                    "sources": list(pair.get("sources") or []),
                    "evidence": self._pair_clip_text(pair.get("evidence") or "", rule_evidence_chars),
                    "_record_index": index - 1,
                }
            )
            if len(rule_pairs) >= max_rule_pairs:
                break

        evidence_windows = []
        for window in self._ranked_windows(windows, max_windows):
            evidence_windows.append(
                {
                    "window_id": window.get("window_id") or "",
                    "type": window.get("type") or "",
                    "cue": window.get("cue") or "",
                    "text": self._pair_clip_text(window.get("text") or "", window_chars),
                }
            )

        title = str(document.get("title") or "")
        text = str(document.get("text") or document.get("context") or "")
        max_selected = min(
            len(rule_pairs),
            self._safe_int(config.get("max_selected_rule_pairs_for_llm"), len(rule_pairs)),
        )
        max_new_pairs = self._safe_int(config.get("max_llm_pairs_per_doc"), 60)
        if compact:
            max_selected = min(max_selected, self._safe_int(config.get("llm_retry_max_selected_rule_pairs"), 45))
            max_new_pairs = min(max_new_pairs, self._safe_int(config.get("llm_retry_max_new_pairs"), 30))
        prompt_payload = {
            "task": "Select and add directed endpoint pairs for downstream ontology triple candidates.",
            "constraints": [
                "Use only candidate IDs listed under candidates.",
                "Do not invent labels or relation labels.",
                "selected_rule_pair_ids must refer to IDs under rule_pairs.",
                "new_pairs must use subject_id/object_id from candidates.",
                "relation_hint is diagnostic only; use is-a, instance-of, part-of, related, or unknown.",
                "Prefer pairs strongly supported by the document text or evidence windows.",
                "Return minified JSON only.",
                "Do not include evidence, reasons, comments, markdown, or any key outside the schema.",
            ],
            "output_schema": {
                "selected_rule_pair_ids": [1, 2],
                "new_pairs": [
                    {
                        "subject_id": 3,
                        "object_id": 5,
                        "relation_hint": "is-a",
                        "confidence": 0.8
                    }
                ],
            },
            "doc_id": doc_id,
            "title": self._pair_clip_text(title, 240),
            "text": self._pair_clip_text(text, max_document_chars),
            "evidence_windows": evidence_windows,
            "candidates": candidate_items,
            "rule_pairs": [{key: value for key, value in item.items() if not key.startswith("_")} for item in rule_pairs],
            "limits": {
                "max_new_pairs": max_new_pairs,
                "max_selected_rule_pairs": max_selected,
            },
        }
        prompt = json.dumps(prompt_payload, ensure_ascii=False, separators=(",", ":"))
        return {
            "prompt": prompt,
            "meta": {
                "candidate_count": len(candidate_items),
                "rule_pair_count": len(rule_pairs),
                "evidence_window_count": len(evidence_windows),
                "compact": compact,
                "prompt_chars": len(prompt),
            },
            "candidates": candidates,
            "rule_pairs": rule_pairs,
        }

    def _should_include_rule_pair_in_prompt(self, pair: dict, counters: Counter, config: dict, compact: bool) -> bool:
        features = pair.get("features") or {}
        sources = set(pair.get("sources") or [])
        is_dynamic = bool(features.get("dynamic_doc_type_anchor") or "dynamic_doc_type_anchor" in sources)
        is_same_window_expansion = bool(
            features.get("same_window_parent_expansion") or "same_window_parent_expansion" in sources
        )
        is_reverse = bool(features.get("reverse_reserve") or "reverse_reserve" in sources)
        is_self_alias = bool(features.get("self_alias_reserve") or "self_alias_reserve" in sources)

        checks = []
        if is_dynamic:
            limit = self._safe_int(config.get("llm_max_dynamic_doc_type_anchor_rule_pairs"), 35)
            if compact:
                limit = min(limit, self._safe_int(config.get("llm_retry_max_dynamic_doc_type_anchor_rule_pairs"), 20))
            checks.append(("dynamic_doc_type_anchor", limit))
        if is_same_window_expansion:
            limit = self._safe_int(config.get("llm_max_same_window_parent_expansion_rule_pairs"), 30)
            if compact:
                limit = min(limit, self._safe_int(config.get("llm_retry_max_same_window_parent_expansion_rule_pairs"), 18))
            checks.append(("same_window_parent_expansion", limit))
        if is_reverse:
            limit = self._safe_int(config.get("llm_max_reverse_reserve_rule_pairs"), 8)
            if compact:
                limit = min(limit, self._safe_int(config.get("llm_retry_max_reverse_reserve_rule_pairs"), 5))
            checks.append(("reverse_reserve", limit))
        if is_self_alias:
            limit = self._safe_int(config.get("llm_max_self_alias_reserve_rule_pairs"), 8)
            if compact:
                limit = min(limit, self._safe_int(config.get("llm_retry_max_self_alias_reserve_rule_pairs"), 5))
            checks.append(("self_alias_reserve", limit))
        for name, limit in checks:
            if counters[name] >= limit:
                return False
        for name, _limit in checks:
            counters[name] += 1
        return True

    def _ranked_windows(self, windows: list[dict], limit: int) -> list[dict]:
        preferred_types = {
            "title": 0,
            "definition": 1,
            "classification": 1,
            "relation_cue": 1,
            "enumeration": 2,
            "long_enumeration": 2,
        }
        ranked = sorted(
            [window for window in windows if isinstance(window, dict) and str(window.get("text") or "").strip()],
            key=lambda item: (
                preferred_types.get(str(item.get("type") or ""), 5),
                -self._safe_float(item.get("confidence"), 0.0),
                self._safe_int(item.get("start"), 10**9),
            ),
        )
        return ranked[: max(0, limit)]

    def _pair_clip_text(self, value: str, limit: int) -> str:
        text = " ".join(str(value or "").split())
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 3)].rstrip() + "..."

    # =====================================================================================================================
    # Stage 3 core and stage 4: subject-wise competitive parent selection and retrieval-calibrated graph revision (retrieval_calibrated_graph_revision.py)
    # =====================================================================================================================
    # Retrieval-calibrated graph revision for the Full configuration.
    #
    # The component audits a base graph produced by subject-wise competitive parent
    # selection. Train-only cases calibrate annotation policy, while current document
    # evidence, stable identifiers, and deterministic admissibility guards constrain
    # all graph edits. The output relation inventory is limited to ``is-a`` and
    # ``instance-of``.
    # ---------------------------------------------------------------------------
    # Section 2: Subject-wise competitive parent selection
    # ---------------------------------------------------------------------------
    # Parent-selection helpers use a parent_* prefix to distinguish them from graph
    # revision helpers. The standalone parent-selection runner imports this block.
    def _parent_normalize_label(self, value) -> str:
        text = unicodedata.normalize("NFKC", str(value or "")).lower()
        text = re.sub(r"[^0-9a-z]+", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    def _parent_anchor_profile_for_prompt(self, anchor_profile: dict | None, config: dict) -> dict | None:
        if not isinstance(anchor_profile, dict):
            return None
        suppressed = {
            self._parent_normalize_value(item).replace(" ", "_").replace("-", "_")
            for item in config.get("suppress_anchor_profile_prompt_for_profiles", [])
        }
        doc_profile = self._parent_normalize_value(anchor_profile.get("doc_profile")).replace(" ", "_").replace("-", "_")
        if doc_profile in suppressed:
            return None
        return anchor_profile

    def _parent_build_anchor_profile_prompt_bundle(
        self, *,
        doc_id: str,
        pairs: list[dict],
        windows: list[dict],
        document: dict,
        config: dict,
    ) -> dict:
        payload = {
            "task": "Classify the document-level taxonomy regime for anchor candidates. Do not generate triples.",
            "profile_definitions": {
                "ordinary_taxonomy": "The text defines ordinary class/subclass or instance relations without a dominant document/product anchor.",
                "document_repository": "The text primarily lists or describes document artifacts, records, standards, templates, files, forms, reports, or documentation assets.",
                "product_service_catalog": "The text primarily enumerates manufactured products, services, market offerings, consumer products, or catalog-like offerings.",
                "mixed": "Both a document-repository/product-service catalog regime and ordinary taxonomy cues are present.",
                "unknown": "Insufficient evidence to decide.",
            },
            "anchor_policy": [
                "Allowed anchor targets are limited to document, product or service, and system.",
                "Use document only when subjects are actual document/record/file/template/report artifacts in this document.",
                "Use product or service only when subjects are actual products, services, offerings, or catalog items in this document.",
                "Do not allow an anchor only because an ontology generator could create a .ttl/.rdf alias.",
                "This pass should describe the document regime only. It must not output subject-object triples.",
            ],
            "output_schema": {
                "doc_profile": "ordinary_taxonomy|document_repository|product_service_catalog|mixed|unknown",
                "allowed_anchor_targets": ["document", "product or service"],
                "predicate_policy": {"document": "instance-of", "product or service": "is-a"},
                "file_alias_policy": "canonical_or_literal_if_listed|literal_file_only|reject_generated_alias",
                "anchor_fanout_allowed": True,
                "confidence": 0.0,
                "rationale_tags": ["repository|catalog|enumeration|title_cue|weak"],
            },
            "doc": self._parent_doc_context(doc_id, 0, document, windows, config),
            "anchor_candidate_pairs": self._parent_anchor_profile_pairs(pairs, document, windows, config),
        }
        return {"prompt": json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "payload": payload}

    def _parent_anchor_profile_pairs(self, pairs: list[dict], document: dict, windows: list[dict], config: dict) -> list[dict]:
        max_pairs = max(1, self._safe_int(config.get("max_anchor_profile_pairs"), 48))
        targets = {self._parent_canonical_anchor_target(item) for item in config.get("anchor_profile_targets", [])}
        targets.discard(None)
        if not targets:
            targets = {"document", "product or service", "system"}
        items = []
        for pair in pairs:
            target = self._parent_anchor_target_label(pair)
            if target not in targets and "downstream_parent_anchor" not in set(pair.get("sources") or []):
                continue
            item = self._parent_prompt_pair(pair, config)
            item.update(
                {
                    "anchor_target": target,
                    "subject_appears_in_doc": self._parent_label_appears_in_context(pair.get("subject"), document, windows),
                    "object_appears_in_doc": self._parent_label_appears_in_context(pair.get("object"), document, windows),
                }
            )
            items.append(item)
        items.sort(key=lambda item: (0 if item.get("anchor_target") in {"document", "product or service"} else 1, item["rank"]))
        return items[:max_pairs]

    def _parent_build_subject_group_prompt_bundle(
        self, *,
        doc_id: str,
        batch_index: int,
        groups: list[dict],
        windows: list[dict],
        document: dict,
        train_examples: list[dict],
        config: dict,
        anchor_profile: dict | None = None,
    ) -> dict:
        payload = {
            "task": "For each subject group, compare all object options and select only direct primitive taxonomy edges.",
            "decision_rules": self._parent_direct_edge_rules(),
            "output_schema": {
                "subject_decisions": [
                    {
                        "subject_id": f"{doc_id}#subject_norm",
                        "subject_role": "class|instance|unknown",
                        "selected_edges": [
                            {
                                "pair_id": f"{doc_id}#1",
                                "predicate": "is-a|instance-of",
                                "confidence": 0.0,
                                "directness": "direct|too_broad|associated|reverse|alias_only|unsupported",
                                "evidence_type": "explicit|definition|enumeration|lexical|weak",
                                "risk_tags": [],
                            }
                        ],
                        "rejected_pair_ids": [],
                    }
                ]
            },
            "doc": self._parent_doc_context(doc_id, batch_index, document, windows, config),
            "anchor_profile": anchor_profile or None,
            "anchor_profile_rules": self._parent_anchor_profile_rules(anchor_profile),
            "train_only_positive_examples": train_examples,
            "train_only_hard_negative_archetypes": self._parent_hard_negative_archetypes(),
            "subject_groups": groups,
            "max_selected_edges_per_subject": self._safe_int(config.get("max_selected_edges_per_subject"), 2),
        }
        return {"prompt": json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "payload": payload}

    def _parent_build_critic_prompt_bundle(
        self, *,
        doc_id: str,
        batch_index: int,
        critic_items: list[dict],
        windows: list[dict],
        document: dict,
        train_examples: list[dict],
        config: dict,
        anchor_profile: dict | None = None,
    ) -> dict:
        payload = {
            "task": "Critique each proposed primitive taxonomy edge. Verify only direct edges.",
            "decision_rules": self._parent_direct_edge_rules(),
            "critic_rules": [
                "Reject if the edge is only related, associated, same-window, or a broad/transitive parent.",
                "Reject if a more direct competing parent option is present.",
                "Change predicate only between is-a and instance-of when the endpoint pair is otherwise direct.",
                "For raw/frozen/dried/state variants, prefer is-a over instance-of.",
                "For document/product/system anchors, require real subject evidence in the document or pair evidence.",
                "When an anchor_profile is provided, use it to decide whether document or product or service is an intended direct anchor in this document.",
                "Do not mark an allowed document_repository document anchor as alias_only merely because the subject has a file-like name.",
                "Do not mark an allowed product_service_catalog product or service anchor as too_broad merely because it is a high-level catalog target.",
            ],
            "output_schema": {
                "verifications": [
                    {
                        "pair_id": f"{doc_id}#1",
                        "verdict": "verify|reject|change_predicate",
                        "predicate": "is-a|instance-of|null",
                        "confidence": 0.0,
                        "failure_reason": "none|too_broad|not_direct|alias_only|unsupported|wrong_predicate|reverse",
                    }
                ]
            },
            "doc": self._parent_doc_context(doc_id, batch_index, document, windows, config),
            "anchor_profile": anchor_profile or None,
            "anchor_profile_rules": self._parent_anchor_profile_rules(anchor_profile),
            "train_only_positive_examples": train_examples,
            "train_only_hard_negative_archetypes": self._parent_hard_negative_archetypes(),
            "proposed_edges": critic_items,
        }
        return {"prompt": json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "payload": payload}

    def _parent_build_document_item_prompt_bundle(
        self, *,
        doc_id: str,
        batch_index: int,
        pairs: list[dict],
        windows: list[dict],
        document: dict,
        anchor_profile: dict,
        config: dict,
    ) -> dict:
        groups: dict[str, list[dict]] = defaultdict(list)
        for pair in pairs:
            groups[self._parent_document_anchor_base_label(pair.get("subject")) or self._parent_normalize_label(pair.get("subject"))].append(pair)
        payload_groups = []
        for base_label, group_pairs in sorted(groups.items(), key=lambda item: min(self._safe_int(p.get("rank"), 10**9) for p in item[1])):
            variants = []
            for pair in sorted(group_pairs, key=lambda item: self._safe_int(item.get("rank"), 10**9)):
                variants.append(self._parent_document_item_prompt_pair(pair, base_label, config))
            payload_groups.append({"base_label": base_label, "variants": variants})
        payload = {
            "task": "Select real document items from this batch of candidate document-anchor pairs. Do not generate triples.",
            "selection_rules": [
                "Accept only variants that are real listed files, forms, records, reports, templates, standards, or document items supported by the text/evidence.",
                "A generated .ttl/.rdf alias is not enough by itself.",
                "For each base_label, prefer one canonical/literal variant unless the text clearly lists multiple independent variants.",
                "Reject topical terms, generated aliases, and class names that are not actual document items.",
                "Return accepted items only. Omit rejected candidates from the output.",
            ],
            "output_schema": {
                "accepted_document_items": [
                    {
                        "pair_id": f"{doc_id}#1",
                        "base_label": "canonical base label",
                        "preferred_label": "literal label",
                        "confidence": 0.0,
                        "evidence_type": "listed_file|listed_item|repository_context|weak",
                        "risk_tags": [],
                    }
                ]
            },
            "doc": self._parent_document_item_doc_context(doc_id, batch_index, document, windows, config),
            "anchor_profile": anchor_profile,
            "max_document_items_per_doc": self._safe_int(config.get("max_document_items_per_doc"), 32),
            "batch_index": batch_index,
            "batch_candidate_count": len(pairs),
            "candidate_groups": payload_groups,
        }
        return {"prompt": json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "payload": payload}

    def _parent_document_item_prompt_pair(self, pair: dict, base_label: str, config: dict) -> dict:
        return {
            "pair_id": pair["pair_id"],
            "rank": pair["rank"],
            "subject": pair.get("subject"),
            "base_label": base_label,
            "sources": pair.get("sources") or [],
            "features": self._parent_true_feature_names(pair.get("features") or {}),
            "subject_appears_in_doc": bool(pair.get("_subject_appears_in_doc")),
            "file_like_subject": self._parent_is_file_like_label(pair.get("subject")),
            "evidence": self._parent_clip_text(pair.get("evidence") or "", self._safe_int(config.get("document_item_pair_evidence_chars"), 140)),
        }

    def _parent_document_item_doc_context(self, doc_id: str, batch_index: int, document: dict, windows: list[dict], config: dict) -> dict:
        local_config = dict(config)
        local_config["max_document_chars_for_llm"] = self._safe_int(config.get("document_item_max_document_chars_for_llm"), 1800)
        local_config["max_evidence_windows_for_llm"] = self._safe_int(config.get("document_item_max_evidence_windows_for_llm"), 5)
        local_config["window_evidence_chars"] = self._safe_int(config.get("document_item_window_evidence_chars"), 220)
        return self._parent_doc_context(doc_id, batch_index, document, windows, local_config)

    def _parent_build_second_chance_prompt_bundle(
        self, *,
        doc_id: str,
        batch_index: int,
        candidates: list[dict],
        accepted_triples: list[dict],
        groups_by_pair: dict[str, dict],
        windows: list[dict],
        document: dict,
        anchor_profile: dict | None,
        config: dict,
    ) -> dict:
        accepted_compact = [
            {
                "subject": item.get("subject"),
                "predicate": item.get("predicate"),
                "object": item.get("object"),
                "confidence": item.get("confidence"),
                "pair_rank": item.get("pair_rank"),
            }
            for item in accepted_triples[: self._safe_int(config.get("second_chance_max_accepted_context"), 48)]
        ]
        payload = {
            "task": "Second-chance verification for high-value candidate taxonomy pairs that were not output by the main verifier.",
            "decision_rules": self._parent_direct_edge_rules()
            + [
                "This pass is conservative: accept only if the candidate is a direct edge with explicit, definition, enumeration, or strong lexical evidence.",
                "Reject broad parents when the subject already has a more specific accepted parent, unless there is clear direct multi-parent evidence.",
                "Do not rescue same-window relatedness or generated aliases.",
            ],
            "output_schema": {
                "second_chance_decisions": [
                    {
                        "pair_id": f"{doc_id}#80",
                        "decision": "accept|reject",
                        "predicate": "is-a|instance-of|null",
                        "confidence": 0.0,
                        "directness": "direct|too_broad|associated|reverse|unsupported",
                        "evidence_type": "explicit|definition|enumeration|lexical|weak",
                        "risk_tags": [],
                    }
                ]
            },
            "doc": self._parent_doc_context(doc_id, batch_index, document, windows, config),
            "anchor_profile": anchor_profile or None,
            "anchor_profile_rules": self._parent_anchor_profile_rules(anchor_profile),
            "accepted_triples_so_far": accepted_compact,
            "candidate_pairs": candidates,
        }
        return {"prompt": json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "payload": payload}

    def _parent_prompt_pair(self, pair: dict, config: dict) -> dict:
        evidence_chars = self._safe_int(config.get("pair_evidence_chars"), 360)
        return {
            "pair_id": pair["pair_id"],
            "rank": pair["rank"],
            "subject": pair["subject"],
            "object": pair["object"],
            "pair_score": round(self._safe_float(pair.get("score"), 0.0), 4),
            "subject_rank": pair.get("subject_rank"),
            "object_rank": pair.get("object_rank"),
            "sources": pair.get("sources") or [],
            "features": self._parent_true_feature_names(pair.get("features") or {}),
            "relation_hint": pair.get("relation_hint"),
            "llm_pair_confidence": pair.get("llm_confidence"),
            "evidence": self._parent_clip_text(pair.get("evidence") or "", evidence_chars),
        }

    def _parent_prepare_windows(self, windows: list[dict], config: dict) -> list[dict]:
        max_windows = self._safe_int(config.get("max_evidence_windows_for_llm"), 8)
        text_chars = self._safe_int(config.get("window_evidence_chars"), 320)
        prepared = []
        sorted_windows = sorted(
            [item for item in windows if isinstance(item, dict)],
            key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), self._safe_int(item.get("start"), 10**9)),
        )
        for item in sorted_windows[:max_windows]:
            prepared.append(
                {
                    "type": item.get("type"),
                    "cue": item.get("cue"),
                    "text": self._parent_clip_text(item.get("text") or "", text_chars),
                }
            )
        return prepared

    def _parent_document_anchor_base_label(self, label) -> str:
        text = self._parent_clean_label(label).replace("_", " ")
        text = re.sub(r"(?i)(?:[.\\s_-]+(?:ttl|rdf|owl|json|xml))$", "", text).strip()
        return self._parent_normalize_label(text)

    def _parent_direct_edge_rules(self) -> list[str]:
        return [
            "A direct edge is the closest explicit class/type/instance relation supported by the text or pair evidence.",
            "If a more specific parent option is present for the same subject, reject the broader parent as too_broad.",
            "Same-window co-occurrence, topical relatedness, or shared domain vocabulary is not enough.",
            "raw/frozen/dried/canned/prepared and parenthetical state variants are normally is-a, not instance-of.",
            "Use instance-of only for codes, file/data items, named individuals, concrete document instances, or concrete records.",
            "document/product or service/system anchors require real evidence that the subject itself is mentioned or described.",
            "Generated .ttl/.rdf aliases are not sufficient evidence by themselves.",
            "Do not output non-taxonomic predicates.",
        ]

    def _parent_anchor_profile_rules(self, anchor_profile: dict | None) -> list[str]:
        if not anchor_profile:
            return []
        return [
            "The anchor_profile is a document-level prior, not a gold answer and not a license to accept unsupported edges.",
            "If doc_profile=document_repository and document is an allowed target, a direct subject -> document edge may be instance-of.",
            "If doc_profile=product_service_catalog and product or service is an allowed target, a direct subject -> product or service edge may be is-a.",
            "If doc_profile is ordinary_taxonomy or unknown, keep the normal strict direct-edge standard for document/product anchors.",
            "Generated .ttl/.rdf aliases are not enough unless the profile and evidence support the subject as a real document item.",
        ]

    def _parent_hard_negative_archetypes(self) -> list[dict]:
        return [
            {
                "subject": "berry fruit",
                "object": "fruit",
                "bad_predicate": "is-a",
                "reason": "too_broad when a closer direct parent is available in the candidate options",
            },
            {
                "subject": "frozen apple",
                "object": "apple",
                "bad_predicate": "instance-of",
                "correct_predicate": "is-a",
                "reason": "state/form variants are class refinements, not individual instances",
            },
            {
                "subject": "tool_name.ttl",
                "object": "document",
                "bad_predicate": "instance-of",
                "reason": "file-like alias is not sufficient unless the text supports this exact subject as a document instance",
            },
            {
                "subject": "manufacturing process",
                "object": "manufacturing",
                "bad_predicate": "is-a",
                "reason": "nominal topical containment can be too broad or non-direct",
            },
            {
                "subject": "A",
                "object": "B",
                "bad_predicate": "is-a",
                "reason": "terms appearing in the same sentence or list can be siblings or associated concepts",
            },
        ]

    def _parent_doc_context(self, doc_id: str, batch_index: int, document: dict, windows: list[dict], config: dict) -> dict:
        title = str(document.get("title") or "")
        text = str(document.get("text") or document.get("context") or "")
        return {
            "id": doc_id,
            "batch_index": batch_index,
            "title": self._parent_clip_text(title, 220),
            "text": self._parent_clip_text(text, self._safe_int(config.get("max_document_chars_for_llm"), 3200)),
            "evidence_windows": self._parent_prepare_windows(windows, config),
        }

    def _parent_label_appears_in_context(self, label, document: dict, windows: list[dict]) -> bool:
        norm_label = self._parent_normalize_label(label)
        if not norm_label:
            return False
        chunks = [
            str(document.get("title") or ""),
            str(document.get("text") or document.get("context") or ""),
        ]
        chunks.extend(str(item.get("text") or "") for item in windows if isinstance(item, dict))
        norm_text = self._parent_normalize_label(" ".join(chunks))
        if norm_label in norm_text:
            return True
        compact_label = re.sub(r"[^0-9a-z]+", "", norm_label)
        compact_text = re.sub(r"[^0-9a-z]+", "", norm_text)
        return bool(compact_label and compact_label in compact_text)

    def _parent_anchor_target_label(self, pair_or_label) -> str | None:
        if isinstance(pair_or_label, dict):
            return self._parent_canonical_anchor_target(pair_or_label.get("object"))
        return self._parent_canonical_anchor_target(pair_or_label)

    def _parent_canonical_anchor_target(self, value) -> str | None:
        text = self._parent_normalize_label(value)
        compact = text.replace(" and ", " ").replace(" or ", " ")
        compact = re.sub(r"[^0-9a-z]+", " ", compact).strip()
        aliases = {
            "document": "document",
            "documents": "document",
            "product service": "product or service",
            "products services": "product or service",
            "product or service": "product or service",
            "products or services": "product or service",
            "product and service": "product or service",
            "products and services": "product or service",
            "system": "system",
            "systems": "system",
        }
        return aliases.get(text) or aliases.get(compact)

    def _parent_is_file_like_label(self, label) -> bool:
        text = self._parent_normalize_label(label)
        return bool(re.search(r"\b(ttl|rdf|owl|json|xml|csv|xlsx?|pdf|docx?|txt|yaml|yml)\b$", text))

    def _parent_true_feature_names(self, features: dict) -> list[str]:
        if not isinstance(features, dict):
            if isinstance(features, list):
                return sorted(str(name) for name in features if str(name))
            return []
        return sorted(str(name) for name, enabled in features.items() if enabled)

    def _parent_clean_label(self, value) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip()

    def _parent_normalize_value(self, value) -> str:
        text = str(value or "").strip().lower().replace("_", " ")
        return re.sub(r"\s+", " ", text)

    def _parent_clip_text(self, value, limit: int) -> str:
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if limit <= 0 or len(text) <= limit:
            return text
        return text[: max(0, limit - 3)].rstrip() + "..."

    def _clean_text(self, value) -> str:
        return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()

    def _graph_normalize_label(self, value) -> str:
        value = unicodedata.normalize("NFKC", str(value or "")).lower()
        value = re.sub(r"[^0-9a-z]+", " ", value)
        return re.sub(r"\s+", " ", value).strip()

    def _graph_label_in_text(self, label: str, text: str) -> bool:
        norm = self._graph_normalize_label(label)
        if not norm:
            return False
        return norm in self._graph_normalize_label(text)

    def _build_audit_prompt_bundle(
        self, *,
        doc_id: str,
        document: dict,
        windows: list[dict],
        base_triples: list[tuple[str, str, str]],
        pairs: list[dict],
        candidates: list[dict],
        case_bundle: dict,
        config: dict,
    ) -> dict:
        payload = {
            "task": "Audit the base primitive ontology graph. Return short JSON only. Do not output final triples.",
            "rules": self._anti_overfit_rules()
            + [
                "Use no prose outside JSON.",
                "Keep arrays short: at most 3 affected_parent_patterns and at most 4 ids.",
                "If current evidence explicitly names a parent candidate, do not replace it with a broader train parent only by analogy.",
            ],
            "output_schema": {
                "graph_status": "healthy|local_noise|systematic_parent_mismatch|undergenerated|uncertain",
                "edit_recommendation": "keep_base|minimal_edit|needs_more_evidence",
                "confidence": 0.0,
                "defect_types": ["wrong_parent_family|too_broad_parent|wrong_predicate|alias_only|missing_direct_edges"],
                "affected_parent_patterns": [
                    {
                        "old_parent": "document",
                        "candidate_parent": "code",
                        "scope": "many_subjects|local",
                        "confidence": 0.0,
                    }
                ],
                "evidence_case_ids": ["case_id"],
                "current_evidence_ids": ["window#1"],
                "risk_score": 0.0,
            },
            "doc": self._doc_context(doc_id, document, windows, config),
            "base_graph_summary": self._graph_summary(base_triples, config),
            "candidate_parent_summary": self._candidate_parent_summary(pairs, candidates, config),
            "current_local_parent_candidates": self._current_parent_candidates(pairs, candidates, document, windows, config)[
                : self._safe_int(config.get("audit_current_parent_candidates"), 30)
            ],
            "retrieved_case_bundle": self._compact_case_bundle(case_bundle, config, mode="audit"),
        }
        return {"prompt": self._compact_json(payload), "payload": payload}

    def _build_edit_prompt_bundle(
        self, *,
        doc_id: str,
        document: dict,
        windows: list[dict],
        base_triples: list[tuple[str, str, str]],
        edit_items: dict,
        audit: dict,
        case_bundle: dict,
        config: dict,
    ) -> dict:
        payload = {
            "task": "Make conservative case-grounded graph edit decisions. Prefer KEEP_BASE unless retrieved train cases and current evidence support a correction.",
            "rules": self._anti_overfit_rules()
            + [
                "Allowed actions are KEEP_BASE, REPLACE, REJECT, and ADD.",
                "Each REPLACE/ADD/REJECT action must cite at least one retrieved case id or one current evidence id.",
                "The new object must come from current candidate/pair labels or retrieved train parent cases; train parents are not a closed set.",
                "Current local parent candidates with exact/evidence support outrank broader train analogies.",
                "Do not add non-taxonomic predicates.",
                "Do not rewrite healthy parts of the graph.",
            ],
            "output_schema": {
                "actions": [
                    {
                        "action_id": "a1",
                        "action": "KEEP_BASE|REPLACE|REJECT|ADD",
                        "old_triple_id": "base#1|null",
                        "old_triple": ["subject", "is-a", "object"],
                        "new_triple": ["subject", "is-a", "object"],
                        "source_pair_id": "doc#rank|null",
                        "confidence": 0.0,
                        "support_case_ids": ["case_id"],
                        "current_evidence_ids": ["window#1"],
                        "reason": "short reason",
                    }
                ]
            },
            "doc": self._doc_context(doc_id, document, windows, config),
            "audit": audit,
            "base_triples": self._base_triples_for_prompt(base_triples, config),
            "edit_candidates": edit_items,
            "retrieved_case_bundle": self._compact_case_bundle(case_bundle, config, mode="edit"),
        }
        return {"prompt": self._compact_json(payload), "payload": payload}

    def _build_critic_prompt_bundle(
        self, *,
        doc_id: str,
        document: dict,
        windows: list[dict],
        base_triples: list[tuple[str, str, str]],
        actions: list[dict],
        audit: dict,
        case_bundle: dict,
        config: dict,
    ) -> dict:
        payload = {
            "task": "Critique only the proposed changed edges/actions. Verify an action only if it is safer than keeping the submitted base graph.",
            "rules": self._anti_overfit_rules()
            + [
                "Verify REPLACE only when the new triple is more direct or has the correct parent/predicate.",
                "Verify ADD only when current evidence supports the direct edge.",
                "Verify REJECT only when the base triple is unsupported, alias-only, too broad, or wrong-parent.",
                "If unsure, reject the action so the base graph is preserved.",
            ],
            "output_schema": {
                "verifications": [
                    {
                        "action_id": "a1",
                        "verdict": "verify|reject",
                        "confidence": 0.0,
                        "failure_reason": "none|unsupported|harmful_prior|not_direct|wrong_predicate|insufficient_case_support",
                    }
                ]
            },
            "doc": self._doc_context(doc_id, document, windows, config),
            "audit": audit,
            "base_graph_summary": self._graph_summary(base_triples, config),
            "proposed_actions": actions[: self._safe_int(config.get("max_actions_for_critic"), 50)],
            "retrieved_case_bundle": self._compact_case_bundle(case_bundle, config, mode="critic"),
        }
        return {"prompt": self._compact_json(payload), "payload": payload}

    def _current_parent_candidates(self, pairs: list[dict], candidates: list[dict], document: dict, windows: list[dict], config: dict) -> list[dict]:
        counts = Counter()
        object_counts = Counter()
        candidate_counts = Counter()
        surfaces: dict[str, str] = {}
        for pair in pairs[: self._safe_int(config.get("max_pairs_for_edit_candidates"), 180)]:
            object_label = self._clean_text(pair.get("object"))
            if object_label:
                counts[object_label] += 1
                object_counts[self._graph_normalize_label(object_label)] += 1
                surfaces.setdefault(self._graph_normalize_label(object_label), object_label)
        for item in candidates[: self._safe_int(config.get("max_candidates_for_context"), 140)]:
            label = self._clean_text(item.get("canonical_label") or item.get("label") or item.get("entity"))
            if label:
                counts[label] += 1
                candidate_counts[self._graph_normalize_label(label)] += 1
                surfaces[self._graph_normalize_label(label)] = self._choose_surface(surfaces.get(self._graph_normalize_label(label)), label)
        text = " ".join(
            [self._clean_text(document.get("title")), self._clean_text(document.get("text") or document.get("context"))]
            + [self._clean_text(window.get("text") or window.get("window") or window.get("snippet")) for window in windows]
        )
        rows = []
        for label, count in counts.most_common(self._safe_int(config.get("max_current_parent_candidates"), 60)):
            norm = self._graph_normalize_label(label)
            rows.append(
                {
                    "label": self._choose_surface(surfaces.get(norm), label) or label,
                    "norm": norm,
                    "count": count,
                    "object_count": object_counts.get(norm, 0),
                    "candidate_count": candidate_counts.get(norm, 0),
                    "appears_in_current_text": self._graph_label_in_text(label, text),
                }
            )
        return rows

    def _choose_surface(self, current: str | None, candidate: str | None) -> str:
        candidate = self._clean_text(candidate)
        current = self._clean_text(current)
        if not current:
            return candidate
        if not candidate:
            return current
        return candidate if self._surface_quality(candidate) > self._surface_quality(current) else current

    def _surface_quality(self, label: str) -> tuple:
        text = self._clean_text(label)
        norm = self._graph_normalize_label(text)
        token_count = len(norm.split())
        dotted_code = 1 if re.fullmatch(r"[A-Za-z]\.[A-Za-z0-9]+(\.[A-Za-z0-9]+)?", text) else 0
        no_underscore = 1 if "_" not in text else 0
        has_space = 1 if " " in text else 0
        lower_underscore_penalty = -text.count("_")
        return (dotted_code, no_underscore, has_space if token_count >= 3 else 0, lower_underscore_penalty, -len(text))

    def _doc_context(self, doc_id: str, document: dict, windows: list[dict], config: dict) -> dict:
        max_chars = self._safe_int(config.get("max_document_chars_for_llm"), 3200)
        return {
            "id": doc_id,
            "title": self._clean_text(document.get("title"))[: self._safe_int(config.get("title_chars"), 220)],
            "text": self._clean_text(document.get("text") or document.get("context"))[:max_chars],
            "evidence_windows": [
                {
                    "id": f"window#{idx}",
                    "text": self._clean_text(window.get("text") or window.get("window") or window.get("snippet") or "")[
                        : self._safe_int(config.get("window_evidence_chars"), 320)
                    ],
                }
                for idx, window in enumerate(windows[: self._safe_int(config.get("max_evidence_windows_for_llm"), 8)], start=1)
            ],
        }

    def _graph_summary(self, triples: list[tuple[str, str, str]], config: dict) -> dict:
        parent_counts = Counter(object_label for _, _, object_label in triples)
        predicate_counts = Counter(predicate for _, predicate, _ in triples)
        return {
            "triple_count": len(triples),
            "predicate_counts": dict(predicate_counts),
            "parent_fanout": parent_counts.most_common(self._safe_int(config.get("graph_summary_parent_count"), 20)),
            "sample_triples": self._base_triples_for_prompt(triples, config)[: self._safe_int(config.get("graph_summary_sample_triples"), 30)],
        }

    def _candidate_parent_summary(self, pairs: list[dict], candidates: list[dict], config: dict) -> dict:
        pair_objects = Counter(self._clean_text(pair.get("object")) for pair in pairs if self._clean_text(pair.get("object")))
        candidate_labels = [self._clean_text(item.get("canonical_label") or item.get("label") or item.get("entity")) for item in candidates]
        return {
            "pair_object_fanout": pair_objects.most_common(self._safe_int(config.get("candidate_parent_summary_count"), 30)),
            "top_candidate_labels": [label for label in candidate_labels if label][: self._safe_int(config.get("candidate_label_summary_count"), 40)],
        }

    def _base_triples_for_prompt(self, triples: list[tuple[str, str, str]], config: dict) -> list[list[str]]:
        return [[subject, predicate, object_label] for subject, predicate, object_label in triples[: self._safe_int(config.get("max_base_triples_for_prompt"), 80)]]

    def _compact_case_bundle(self, case_bundle: dict, config: dict, mode: str = "full") -> dict:
        if mode == "audit":
            return {
                "query_profile": case_bundle.get("query_profile") or {},
                "similar_train_documents": [
                    {
                        "case_id": item.get("case_id"),
                        "title": item.get("title"),
                        "parent_fanout": item.get("parent_fanout"),
                        "predicate_counts": item.get("predicate_counts"),
                        "subject_pattern_distribution": item.get("subject_pattern_distribution"),
                    }
                    for item in self._compact_list(case_bundle.get("similar_train_documents"), self._safe_int(config.get("audit_similar_train_documents"), 1))
                ],
                "parent_policy_cases": [
                    {
                        "case_id": item.get("case_id"),
                        "label": item.get("label"),
                        "predicate_counts": item.get("predicate_counts"),
                        "majority_predicate": item.get("majority_predicate"),
                        "total_count": item.get("total_count"),
                        "subject_pattern_hints": item.get("subject_pattern_hints"),
                    }
                    for item in self._compact_list(case_bundle.get("parent_policy_cases"), self._safe_int(config.get("audit_parent_policy_cases"), 5))
                ],
                "subject_pattern_cases": [
                    {
                        "case_id": item.get("case_id"),
                        "pattern": item.get("pattern"),
                        "predicate_counts": item.get("predicate_counts"),
                        "top_parent_norms": item.get("top_parent_norms"),
                    }
                    for item in self._compact_list(case_bundle.get("subject_pattern_cases"), self._safe_int(config.get("audit_subject_pattern_cases"), 3))
                ],
                "edge_contrast_cases": [
                    {
                        "case_id": item.get("case_id"),
                        "subject": item.get("subject"),
                        "predicate": item.get("predicate"),
                        "object": item.get("object"),
                        "subject_pattern": item.get("subject_pattern"),
                    }
                    for item in self._compact_list(case_bundle.get("edge_contrast_cases"), self._safe_int(config.get("audit_edge_contrast_cases"), 3))
                ],
                "hard_negative_cases": [
                    {
                        "case_id": item.get("case_id"),
                        "negative_type": item.get("negative_type"),
                        "rule": item.get("rule"),
                    }
                    for item in self._compact_list(case_bundle.get("hard_negative_cases"), self._safe_int(config.get("audit_hard_negative_cases"), 4))
                ],
            }
        if mode == "critic":
            return {
                "parent_policy_cases": self._compact_list(case_bundle.get("parent_policy_cases"), self._safe_int(config.get("critic_parent_policy_cases"), 4)),
                "edge_contrast_cases": self._compact_list(case_bundle.get("edge_contrast_cases"), self._safe_int(config.get("critic_edge_contrast_cases"), 4)),
                "hard_negative_cases": self._compact_list(case_bundle.get("hard_negative_cases"), self._safe_int(config.get("critic_hard_negative_cases"), 4)),
            }
        return {
            "query_profile": case_bundle.get("query_profile") or {},
            "similar_train_documents": case_bundle.get("similar_train_documents") or [],
            "parent_policy_cases": case_bundle.get("parent_policy_cases") or [],
            "subject_pattern_cases": case_bundle.get("subject_pattern_cases") or [],
            "edge_contrast_cases": case_bundle.get("edge_contrast_cases") or [],
            "hard_negative_cases": case_bundle.get("hard_negative_cases") or [],
        }

    def _compact_list(self, items, limit: int) -> list:
        if not isinstance(items, list):
            return []
        return items[: max(0, limit)]

    def _anti_overfit_rules(self) -> list[str]:
        return [
            "Never use dev gold or locked_eval. Retrieved cases are train-only examples, not answers.",
            "Train parent cases teach annotation policy but are not a closed parent inventory.",
            "If a parent is absent from train but appears in current candidates, pair objects, or exact current evidence, it may still be valid.",
            "Do not use document id or memorized dev examples.",
            "Prefer preserving the submitted base graph unless an edit is clearly supported.",
            "Allowed predicates are exactly is-a and instance-of.",
        ]

    def _compact_json(self, payload) -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def _new_json_cache(self, path: str | Path | None, *, autosave: bool = True):
        json_cache = self._record()
        json_cache.get = functools.partial(self._json_cache_get, json_cache)
        json_cache.set = functools.partial(self._json_cache_set, json_cache)
        json_cache.save = functools.partial(self._json_cache_save, json_cache)
        json_cache._save_locked = functools.partial(self._json_cache__save_locked, json_cache)
        json_cache.path = Path(path) if path else None
        json_cache.autosave = autosave
        json_cache.lock = threading.Lock()
        json_cache.data: dict[str, object] = {}
        if json_cache.path is not None and json_cache.path.exists():
            try:
                payload = json.loads(json_cache.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid cache file: {json_cache.path}") from exc
            if not isinstance(payload, dict):
                raise ValueError(f"Cache must contain a JSON object: {json_cache.path}")
            json_cache.data = payload
        return json_cache

    def _json_cache_get(self, json_cache, key: str):
        with json_cache.lock:
            return json_cache.data.get(key)

    def _json_cache_set(self, json_cache, key: str, value) -> None:
        with json_cache.lock:
            json_cache.data[key] = value
            if json_cache.autosave:
                json_cache._save_locked()

    def _json_cache_save(self, json_cache) -> None:
        with json_cache.lock:
            json_cache._save_locked()

    def _json_cache__save_locked(self, json_cache) -> None:
        if json_cache.path is None:
            return
        json_cache.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = json_cache.path.with_suffix(json_cache.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(json_cache.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(json_cache.path)

    def _new_json_client(
        self, config: dict,
        *,
        api_key: str | None = None,
        purpose: str = "LLM inference",
        parse_retries: int = 0,
    ):
        json_client = self._record()
        json_client.call_json = functools.partial(self._json_client_call_json, json_client)
        json_client.config = config
        json_client.api_key = api_key if api_key is not None else config.get("api_key")
        json_client.purpose = purpose
        json_client.parse_retries = max(0, int(parse_retries))
        return json_client

    def _json_client_call_json(self, json_client, system: str, prompt: str, max_tokens: int) -> tuple[dict, int]:
        """Return the response's JSON object and the number of API calls it took."""
        if not json_client.api_key:
            raise self._missing_api_key_error(
                f"{json_client.purpose} needs an API key (api_key), but none was given and no cache entry was found."
            )
        payload = {
            "model": json_client.config.get("model", "deepseek-chat"),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": float(json_client.config.get("temperature", 0.0)),
            str(json_client.config.get("max_tokens_field") or "max_tokens"): int(max_tokens),
            "response_format": {"type": "json_object"},
        }
        thinking_type = json_client.config.get("thinking_type")
        if thinking_type:
            payload["thinking"] = {"type": str(thinking_type)}

        api_calls = 0
        last_content = ""
        last_error: Exception | None = None
        empty_retries = max(0, int(json_client.config.get("empty_content_retries", 1)))
        for _ in range(json_client.parse_retries + 1):
            content = ""
            for _ in range(empty_retries + 1):
                response = self._post_chat_completion(json_client.config, json_client.api_key, payload)
                api_calls += 1
                content = self._message_content(response).strip()
                if content:
                    break
            if not content:
                last_error = ValueError("Model returned empty content")
                continue
            last_content = content
            try:
                return self._parse_json_object(content), api_calls
            except ValueError as exc:
                last_error = exc

        detail = str(last_error or "unknown response error")
        raise self._json_parse_error(
            f"Model returned invalid JSON after {api_calls} API call(s): {detail}",
            content=last_content,
            api_calls=api_calls,
        )

    def _post_chat_completion(self, config: dict, api_key: str, payload: dict) -> dict:
        """Send one logical request, adapting unsupported optional fields once."""

        last_error: urllib.error.HTTPError | None = None
        for drop_thinking, drop_json_mode in ((False, False), (True, False), (False, True), (True, True)):
            variant = dict(payload)
            if drop_thinking:
                variant.pop("thinking", None)
            if drop_json_mode:
                variant.pop("response_format", None)
            try:
                return self._post_with_retries(config, api_key, variant)
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 422):
                    raise
                last_error = exc
        raise last_error or RuntimeError("Model request failed")

    def _post_with_retries(self, config: dict, api_key: str, payload: dict) -> dict:
        body = json.dumps(payload).encode("utf-8")
        timeout = int(config.get("request_timeout_seconds", 90))
        max_retries = max(0, int(config.get("max_retries", 3)))
        last_error: Exception | None = None
        for attempt in range(max_retries + 1):
            request = urllib.request.Request(
                str(config.get("deepseek_api_base")),
                data=body,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 400 or (exc.code < 500 and exc.code != 429):
                    raise
                last_error = exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
                last_error = exc
            if attempt < max_retries:
                time.sleep(min(2**attempt, 8))
        raise RuntimeError(f"Model request failed: {last_error}")

    def _message_content(self, response: dict) -> str:
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return ""
        return content if isinstance(content, str) else ""

    def _parse_json_object(self, text: str) -> dict:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return payload

        start = text.find("{")
        if start < 0:
            raise ValueError("No JSON object found")
        depth = 0
        in_string = False
        escape = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    payload = json.loads(text[start : index + 1])
                    if not isinstance(payload, dict):
                        raise ValueError("JSON response is not an object")
                    return payload
        raise ValueError("No complete JSON object found")

    # =====================================================================================================================
    # Stage record loaders (pipeline_io.py)
    # =====================================================================================================================
    # Shared loaders of the stages' records, by document id.
    def _load_candidates_by_id(
        self, records: list[dict],
        ids: list[str] | None = None,
        top_k: int | None = None,
    ) -> dict[str, list[dict]]:
        wanted = set(ids or [])
        by_id: dict[str, list[dict]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            doc_id = str(record.get("id") or "")
            if wanted and doc_id not in wanted:
                continue
            candidates = []
            for index, item in enumerate(
                record.get("candidates") or [],
                start=1,
            ):
                if not isinstance(item, dict):
                    continue
                candidate = dict(item)
                candidate.setdefault("rank", index)
                candidate.setdefault("canonical_label", candidate.get("label") or "")
                candidate.setdefault("label", candidate.get("canonical_label") or "")
                candidate.setdefault("doc_id", doc_id)
                candidates.append(candidate)
            candidates.sort(
                key=lambda item: (
                    self._safe_int(item.get("rank"), 10**9),
                    -self._safe_float(item.get("score"), 0.0),
                )
            )
            if top_k is not None and top_k > 0:
                candidates = candidates[:top_k]
            by_id[doc_id] = candidates
        self._require_record_coverage(by_id, ids, "Candidate")
        return by_id

    def _load_windows_by_id(
        self, records: list[dict],
        ids: list[str] | None = None,
    ) -> dict[str, list[dict]]:
        wanted = set(ids or [])
        by_id: dict[str, list[dict]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            doc_id = str(record.get("id") or "")
            if wanted and doc_id not in wanted:
                continue
            by_id[doc_id] = [
                dict(item)
                for item in record.get("evidence_windows") or []
                if isinstance(item, dict)
            ]
        self._require_record_coverage(by_id, ids, "Evidence-window")
        return by_id

    def _load_inputs_by_id(
        self, rows: list[dict],
        ids: list[str] | None = None,
    ) -> dict[str, dict]:
        wanted = set(ids or [])
        by_id: dict[str, dict] = {}
        for item in rows:
            doc_id = str(item.get("id") or "")
            if wanted and doc_id not in wanted:
                continue
            by_id[doc_id] = item
        self._require_record_coverage(by_id, ids, "Input")
        return by_id

    def _require_record_coverage(self, records: dict, ids: list[str] | None, label: str) -> None:
        missing = [doc_id for doc_id in ids or [] if doc_id not in records]
        if missing:
            raise ValueError(
                f"{label} records are missing {len(missing)} processed ids; "
                f"first missing id: {missing[0]}"
            )

    # ---------------------------------------------------------------------------
    # Section 2: Small logging and configuration helpers
    # ---------------------------------------------------------------------------

    def _prompt_version(self, cfg):
        mode = str(cfg.get("pipeline_mode") or "").lower()
        if "pair_repair" in mode:
            return self._pair_preserving_repair_prompt_version
        if cfg.get("enable_canonical_label_retrieval"):
            return self._canonical_alignment_prompt_version
        if cfg.get("enable_llm_window_candidate_ner"):
            return self._evidence_extraction_prompt_version
        if cfg.get("enable_stage3_rationale_hints"):
            return self._rationale_selection_prompt_version
        return self._endpoint_discovery_prompt_version

    def _log_prefix(self, cfg):
        mode = str(cfg.get("pipeline_mode") or cfg.get("method") or "evidence_grounded_endpoint_discovery")
        if "stage2" in mode or "canonical" in mode:
            return "Endpoint Discovery: Canonical Alignment"
        if "stage1" in mode:
            return "Endpoint Discovery: Evidence Extraction"
        if "stage3" in mode or "final" in mode:
            return "Endpoint Discovery: Candidate Selection"
        return "Endpoint Discovery"

    def _progress_log(self, cfg, message):
        if cfg.get("print_progress", True):
            print(message, flush=True)

    def _api_progress_log(self, cfg, message):
        if cfg.get("print_progress", True):
            print(message, flush=True)

    # ---------------------------------------------------------------------------
    # Section 3: In-memory endpoint and evidence records
    # ---------------------------------------------------------------------------

    def _new_candidate(
        self, label,
        canonical_label="",
        evidence="",
        evidence_type="",
        evidence_window_id="",
        profile="default",
        score=0.0,
        confidence=0.0,
        sources=None,
        selector_reason="",
        selected=False,
        rejected_reason="",
        surface_label="",
        canonical_retrieval_score=0.0,
        canonical_verification_decision="",
        canonical_verification_confidence=0.0,
        canonical_verification_evidence="",
        canonical_alignment_type="",
        retrieval_reasons=None,
    ):
        candidate = self._record()
        candidate.norm = functools.partial(self._candidate_norm, candidate)
        candidate.label = str(label or "")
        candidate.canonical_label = str(canonical_label or "")
        candidate.evidence = str(evidence or "")
        candidate.evidence_type = str(evidence_type or "")
        candidate.evidence_window_id = str(evidence_window_id or "")
        candidate.profile = str(profile or "default")
        candidate.score = float(score or 0.0)
        candidate.confidence = float(confidence or 0.0)
        candidate.sources = set(sources or [])
        candidate.selector_reason = str(selector_reason or "")
        candidate.selected = bool(selected)
        candidate.rejected_reason = str(rejected_reason or "")
        candidate.surface_label = str(surface_label or candidate.label)
        candidate.canonical_retrieval_score = float(canonical_retrieval_score or 0.0)
        candidate.canonical_verification_decision = str(canonical_verification_decision or "")
        candidate.canonical_verification_confidence = float(canonical_verification_confidence or 0.0)
        candidate.canonical_verification_evidence = str(canonical_verification_evidence or "")
        candidate.canonical_alignment_type = str(canonical_alignment_type or "")
        candidate.retrieval_reasons = list(retrieval_reasons or [])
        return candidate

    def _candidate_norm(self, candidate) -> str:
        return self._endpoint_normalize_label(candidate.canonical_label or candidate.label)

    def _new_evidence_window(
        self, doc_id,
        window_id,
        type,
        text,
        start,
        end,
        cue,
        confidence,
        profile,
    ):
        evidence_window = self._record()
        evidence_window.doc_id = str(doc_id or "")
        evidence_window.window_id = str(window_id or "")
        evidence_window.type = str(type or "")
        evidence_window.text = str(text or "")
        evidence_window.start = int(start or 0)
        evidence_window.end = int(end or 0)
        evidence_window.cue = str(cue or "")
        evidence_window.confidence = float(confidence or 0.0)
        evidence_window.profile = str(profile or "default")
        return evidence_window

    # ---------------------------------------------------------------------------
    # Section 4: Public predictor entry point
    # ---------------------------------------------------------------------------

    def _predict(self, examples, config=None, train=None):
        cfg = dict(self.endpoint_discovery_settings)
        if isinstance(config, dict):
            cfg.update(config)
        cfg["method"] = cfg.get("method") or self.endpoint_discovery_settings["method"]
        cfg["pipeline_mode"] = cfg.get("pipeline_mode") or self.endpoint_discovery_settings["pipeline_mode"]
        split = self._infer_split(examples)
        self._format_cache_paths(cfg, split)
        api_key = cfg.get("api_key")

        stage2_cache = self._new_json_cache(cfg.get("stage2_cache_path"), autosave=False)
        stage3_cache = self._new_json_cache(cfg.get("stage3_cache_path"), autosave=False)

        train = train or {}
        fewshot_bank = self._fewshot_bank_from_rows(train.get("input"), train.get("entities"))
        canonical_bank = self._canonical_label_bank_from_rows(train.get("entities"), train.get("triples"))
        pair_bank = self._pair_bank_from_rows(train.get("triples"))

        stage2 = self._new_stage2_aligner(cfg, api_key, stage2_cache, fewshot_bank, canonical_bank)
        stage3 = self._new_stage3_selector(cfg, api_key, stage3_cache, fewshot_bank, pair_bank)

        outputs = []
        for example_index, example in enumerate(examples, start=1):
            dataset_key = str(example.get("dataset_key") or f"dataset_{example_index}")
            documents = list(example.get("documents") or [])
            self._progress_log(
                cfg,
                f"[endpoint-discovery] dataset={dataset_key} docs={len(documents)} "
                f"stages=evidence+alignment+selection model={cfg.get('model')}",
            )

            doc_results = stage2.run(documents)
            doc_results = stage3.run(documents, doc_results)

            outputs.append(self._aggregate_dataset_prediction(doc_results))

        stage2_cache.save()
        stage3_cache.save()
        return outputs

    # ---------------------------------------------------------------------------
    # Section 5: Pipeline stages
    # ---------------------------------------------------------------------------

    def _new_stage1_extractor(self, cfg, api_key, cache, fewshot_bank):
        stage1_extractor = self._record()
        stage1_extractor.run = functools.partial(self._stage1_extractor_run, stage1_extractor)
        stage1_extractor.extract_one = functools.partial(self._stage1_extractor_extract_one, stage1_extractor)
        stage1_extractor.cfg = cfg
        stage1_extractor.api_key = api_key
        stage1_extractor.cache = cache
        stage1_extractor.fewshot_bank = fewshot_bank
        return stage1_extractor

    def _stage1_extractor_run(self, stage1_extractor, documents):
        stage_cfg = self._stage1_config(stage1_extractor.cfg)
        return self._run_parallel_documents(documents, stage_cfg, stage1_extractor.extract_one)

    def _stage1_extractor_extract_one(self, stage1_extractor, document, cfg):
        doc_id = str(document.get("record_id") or document.get("id") or "").strip()
        title = str(document.get("title") or "")
        text = str(document.get("text") or document.get("context") or "")
        text_limited = self._limit_text(text, int(cfg.get("text_char_limit") or 6500))
        windows = self._detect_evidence_windows(doc_id, title, text_limited, cfg)
        local_candidates = self._collect_local_candidates(doc_id, title, text_limited, windows, cfg)
        self._api_progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}][local] doc_id={doc_id} "
            f"windows={len(windows)} local_candidates={len(local_candidates)}",
        )
        retrieved = stage1_extractor.fewshot_bank.retrieve(
            title + "\n" + text_limited,
            int(cfg.get("top_k_fewshot_examples") or 3),
        )

        api_calls = 0
        cache_hits = 0
        llm_candidates = []
        window_candidates = []

        if cfg.get("enable_llm_candidate_ner", True):
            try:
                self._api_progress_log(cfg, f"[{self._log_prefix(cfg)}][llm_ner] doc_id={doc_id} start")
                response, source, calls = self._llm_candidate_ner(
                    document, text_limited, windows, retrieved, cfg, stage1_extractor.api_key, stage1_extractor.cache
                )
                cache_hits += int(source == "cache")
                api_calls += calls
                if source == "api":
                    stage1_extractor.cache.save()
                llm_candidates = self._candidates_from_llm_response(response, doc_id)
                self._api_progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}][llm_ner] doc_id={doc_id} done "
                    f"source={source} candidates={len(llm_candidates)}",
                )
            except (RuntimeError, ValueError, OSError) as exc:
                self._api_progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}][llm_ner] doc_id={doc_id} failed "
                    f"error={type(exc).__name__}",
                )

        if cfg.get("enable_llm_window_candidate_ner", False):
            try:
                window_candidates, window_stats = self._llm_window_candidate_ner(
                    document=document,
                    windows=windows,
                    cfg=cfg,
                    api_key=stage1_extractor.api_key,
                    cache=stage1_extractor.cache,
                )
                api_calls += int(window_stats.get("api_calls") or 0)
                cache_hits += int(window_stats.get("cache_hits") or 0)
            except (RuntimeError, ValueError, OSError):
                pass

        max_window_candidates = int(cfg.get("max_window_candidates_per_doc") or 120)
        if max_window_candidates >= 0:
            window_candidates = self._rank_stage1_candidates(
                self._merge_candidates(window_candidates), cfg
            )[:max_window_candidates]

        merged = self._merge_candidates(local_candidates + llm_candidates + window_candidates)
        self._align_candidates_to_train_labels(merged, stage1_extractor.fewshot_bank)
        ranked = self._rank_stage1_candidates(merged, cfg)
        output_limit = int(cfg.get("candidate_output_limit_per_doc") or 180)
        final_budget = int(cfg.get("final_entity_budget_per_doc") or output_limit)
        accepted = ranked[:final_budget]
        for candidate in accepted:
            candidate.selected = True
        candidate_layer = ranked[:output_limit]
        for candidate in candidate_layer:
            candidate.score = round(float(candidate.score or 0.0), 4)

        return {
            "doc_id": doc_id,
            "accepted": accepted,
            "candidates": candidate_layer,
            "windows": windows,
            "api_calls": api_calls,
            "cache_hits": cache_hits,
        }

    def _new_stage2_aligner(self, cfg, api_key, stage2_cache, fewshot_bank, canonical_bank):
        stage2_aligner = self._record()
        stage2_aligner.run = functools.partial(self._stage2_aligner_run, stage2_aligner)
        stage2_aligner.align_one = functools.partial(self._stage2_aligner_align_one, stage2_aligner)
        stage2_aligner.cfg = cfg
        stage2_aligner.api_key = api_key
        stage2_aligner.cache = stage2_cache
        stage2_aligner.fewshot_bank = fewshot_bank
        stage2_aligner.canonical_bank = canonical_bank
        stage2_aligner.stage1 = self._new_stage1_extractor(cfg, api_key, stage2_cache, fewshot_bank)
        return stage2_aligner

    def _stage2_aligner_run(self, stage2_aligner, documents):
        stage_cfg = self._stage2_config(stage2_aligner.cfg)
        return self._run_parallel_documents(documents, stage_cfg, stage2_aligner.align_one)

    def _stage2_aligner_align_one(self, stage2_aligner, document, cfg):
        doc_id = str(document.get("record_id") or document.get("id") or "").strip()
        self._api_progress_log(cfg, f"[{self._log_prefix(cfg)}][stage1_surface] doc_id={doc_id} start")
        result = stage2_aligner.stage1.extract_one(document, self._stage2_surface_config(cfg))
        self._api_progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}][stage1_surface] doc_id={doc_id} done "
            f"surface_candidates={len(result.get('candidates') or [])} "
            f"api_calls={result.get('api_calls') or 0} cache_hits={result.get('cache_hits') or 0}",
        )
        if not stage2_aligner.canonical_bank.records or not cfg.get("enable_canonical_label_retrieval", True):
            return result
        text = str(document.get("text") or document.get("context") or "")
        text_limited = self._limit_text(text, int(cfg.get("text_char_limit") or 6500))
        surface_candidates = self._rank_stage1_candidates(result.get("candidates") or [], cfg)
        self._api_progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}][canonical] doc_id={doc_id} start "
            f"surface_candidates={len(surface_candidates)}",
        )
        canonical_candidates, canonical_stats = self._expand_with_canonical_retrieval(
            document=document,
            text=text_limited,
            surface_candidates=surface_candidates,
            canonical_bank=stage2_aligner.canonical_bank,
            cfg=cfg,
            api_key=stage2_aligner.api_key,
            cache=stage2_aligner.cache,
        )
        self._api_progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}][canonical] doc_id={doc_id} done "
            f"retrieved={canonical_stats.get('canonical_retrieval_candidate_count') or 0} "
            f"verified={canonical_stats.get('canonical_verified_count') or 0} "
            f"rejected={canonical_stats.get('canonical_rejected_count') or 0} "
            f"api={canonical_stats.get('canonical_verifier_api_calls') or 0} "
            f"cache={canonical_stats.get('canonical_verifier_cache_hits') or 0}",
        )
        merged = self._merge_candidates(list(result.get("candidates") or []) + canonical_candidates)
        ranked = self._rank_stage1_candidates(merged, cfg)
        output_limit = int(cfg.get("candidate_output_limit_per_doc") or 180)
        final_budget = int(cfg.get("final_entity_budget_per_doc") or output_limit)
        accepted = ranked[:final_budget]
        for candidate in accepted:
            candidate.selected = True
        candidate_layer = ranked[:output_limit]
        for rank, candidate in enumerate(candidate_layer, start=1):
            candidate.stage2_rank = rank
            candidate.score = round(float(candidate.score or 0.0), 4)
        result.update(canonical_stats)
        result["api_calls"] = int(result.get("api_calls") or 0) + int(
            canonical_stats.get("canonical_verifier_api_calls") or 0
        )
        result["cache_hits"] = int(result.get("cache_hits") or 0) + int(
            canonical_stats.get("canonical_verifier_cache_hits") or 0
        )
        result["accepted"] = accepted
        result["candidates"] = candidate_layer
        return result

    def _new_stage3_selector(self, cfg, api_key, cache, fewshot_bank, pair_bank):
        stage3_selector = self._record()
        stage3_selector.run = functools.partial(self._stage3_selector_run, stage3_selector)
        stage3_selector._run_one = functools.partial(self._stage3_selector__run_one, stage3_selector)
        stage3_selector.cfg = cfg
        stage3_selector.api_key = api_key
        stage3_selector.cache = cache
        stage3_selector.fewshot_bank = fewshot_bank
        stage3_selector.pair_bank = pair_bank
        return stage3_selector

    def _stage3_selector_run(self, stage3_selector, documents, stage2_results):
        frozen_candidates = {
            result["doc_id"]: [self._clone_candidate(candidate) for candidate in result.get("candidates", [])]
            for result in stage2_results
        }
        frozen_windows = {
            result["doc_id"]: [self._window_to_record(window) for window in result.get("windows", [])]
            for result in stage2_results
        }
        stage2_by_doc = {result["doc_id"]: result for result in stage2_results}
        selector_cfg = self._stage3_selector_config(stage3_selector.cfg)
        repair_cfg = self._stage3_pair_repair_config(stage3_selector.cfg)
        max_workers = max(1, int(stage3_selector.cfg.get("max_parallel_requests") or 1))
        self._progress_log(stage3_selector.cfg, f"[endpoint-discovery] selection workers={max_workers}")
        results = [None] * len(documents)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {
                executor.submit(
                    stage3_selector._run_one,
                    document,
                    selector_cfg,
                    repair_cfg,
                    frozen_candidates,
                    frozen_windows,
                    stage2_by_doc,
                ): index
                for index, document in enumerate(documents)
            }
            completed = 0
            for future in as_completed(future_map):
                index = future_map[future]
                result = future.result()
                results[index] = result
                completed += 1
                self._progress_log(
                    stage3_selector.cfg,
                    f"[endpoint-discovery] selection doc {completed}/{len(documents)} done "
                    f"id={result.get('doc_id') or ''} "
                    f"accepted={len(result.get('accepted') or [])} "
                    f"repairs={result.get('pair_repair_accepted_count') or 0} "
                    f"api={result.get('api_calls') or 0} cache={result.get('cache_hits') or 0}",
                )
        return [result for result in results if result is not None]

    def _stage3_selector__run_one(self, stage3_selector, document, selector_cfg, repair_cfg, frozen_candidates, frozen_windows, stage2_by_doc):
        selected = self._predict_stage3_one_document(
            document=document,
            cfg=selector_cfg,
            api_key=stage3_selector.api_key,
            cache=stage3_selector.cache,
            bank=stage3_selector.fewshot_bank,
            frozen_candidates=frozen_candidates,
            frozen_windows=frozen_windows,
        )
        doc_id = selected["doc_id"]
        repaired, pair_records, repair_stats = self._select_pair_preserving_repair_candidates(
            doc_id=doc_id,
            candidates=selected.get("candidates", []),
            cfg=repair_cfg,
            pair_bank=stage3_selector.pair_bank,
        )
        repaired, reserve_stats = self._apply_stage3_recall_reserve_promotion(repaired, repair_cfg)
        terms_budget = int(stage3_selector.cfg.get("stage3_terms_budget_per_doc") or 60)
        output_limit = int(stage3_selector.cfg.get("stage3_candidate_output_limit_per_doc") or 100)
        accepted = repaired[:terms_budget]
        for candidate in accepted:
            candidate.selected = True
        candidate_layer = repaired[:output_limit]
        for rank, candidate in enumerate(candidate_layer, start=1):
            candidate.stage2_rank = rank
            candidate.score = round(float(candidate.score or 0.0), 4)
        previous = stage2_by_doc.get(doc_id, {})
        merged = dict(selected)
        merged["api_calls"] = int(previous.get("api_calls") or 0) + int(selected.get("api_calls") or 0)
        merged["cache_hits"] = int(previous.get("cache_hits") or 0) + int(selected.get("cache_hits") or 0)
        merged.update(repair_stats)
        merged.update(reserve_stats)
        merged["accepted"] = accepted
        merged["candidates"] = candidate_layer
        merged["candidate_pairs"] = pair_records
        return merged

    # ---------------------------------------------------------------------------
    # Section 6: Shared stage execution and aggregation helpers
    # ---------------------------------------------------------------------------

    def _run_parallel_documents(self, documents, cfg, worker):
        if not documents:
            return []
        max_workers = max(1, int(cfg.get("max_parallel_requests") or 1))
        self._progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}] document workers={max_workers} "
            f"window_ner={bool(cfg.get('enable_llm_window_candidate_ner', False))} "
            f"canonical_rag={bool(cfg.get('enable_canonical_label_retrieval', False))}",
        )
        results = [None] * len(documents)

        def run_one(index, document):
            doc_id = str(document.get("record_id") or document.get("id") or "")
            self._progress_log(cfg, f"[{self._log_prefix(cfg)}] doc {index + 1}/{len(documents)} start id={doc_id}")
            return worker(document, cfg)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(run_one, index, document): index for index, document in enumerate(documents)}
            completed = 0
            for future in as_completed(future_map):
                index = future_map[future]
                result = future.result()
                results[index] = result
                completed += 1
                self._progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}] doc {completed}/{len(documents)} done "
                    f"id={result.get('doc_id') or ''} "
                    f"accepted={len(result.get('accepted') or [])} "
                    f"candidates={len(result.get('candidates') or [])} "
                    f"windows={len(result.get('windows') or [])} "
                    f"canonical_verified={result.get('canonical_verified_count') or 0} "
                    f"api_calls={result.get('api_calls') or 0} cache_hits={result.get('cache_hits') or 0}",
                )
        return [item for item in results if item is not None]

    def _predict_stage3_one_document(self, document, cfg, api_key, cache, bank, frozen_candidates, frozen_windows):
        doc_id = str(document.get("record_id") or document.get("id") or "").strip()
        title = str(document.get("title") or "")
        text = str(document.get("text") or document.get("context") or "")
        frozen = list(frozen_candidates.get(doc_id) or [])
        input_limit = int(cfg.get("stage3_selector_input_limit_per_doc") or 120)
        selector_input = frozen[:input_limit]
        windows = self._select_stage3_evidence_windows(
            frozen_windows.get(doc_id) or [],
            selector_input,
            int(cfg.get("stage3_evidence_windows_per_doc") or 8),
        )
        retrieved = bank.retrieve(
            title + "\n" + self._limit_text(text, int(cfg.get("text_char_limit") or 6500)),
            int(cfg.get("top_k_fewshot_examples") or 3),
        )
        api_calls = cache_hits = 0
        selected = {}
        rejected = {}
        batch_size = max(1, int(cfg.get("stage3_selector_batch_size") or 40))
        if selector_input:
            for start in range(0, len(selector_input), batch_size):
                batch = selector_input[start : start + batch_size]
                try:
                    response, source, calls = self._llm_stage3_selector(
                        document=document,
                        candidates=batch,
                        windows=windows,
                        retrieved_examples=retrieved,
                        cfg=cfg,
                        api_key=api_key,
                        cache=cache,
                        batch_start=start,
                        context_candidates=selector_input,
                    )
                    cache_hits += int(source == "cache")
                    api_calls += calls
                    batch_selected, batch_rejected = self._apply_stage3_selector_response(batch, response)
                    selected.update(batch_selected)
                    rejected.update(batch_rejected)
                    if source == "api":
                        cache.save()
                except (RuntimeError, ValueError, OSError):
                    pass
        if not selected and selector_input:
            selected, rejected = self._deterministic_stage3_fallback_selection(selector_input, cfg)
        ranked = self._rank_stage3_candidates(selector_input, selected, rejected, cfg)
        terms_budget = int(cfg.get("stage3_terms_budget_per_doc") or 60)
        output_limit = int(cfg.get("stage3_candidate_output_limit_per_doc") or 100)
        accepted = ranked[:terms_budget]
        for candidate in accepted:
            candidate.selected = True
        candidate_layer = ranked[:output_limit]
        for candidate in candidate_layer:
            candidate.score = round(float(candidate.score), 4)
        return {
            "doc_id": doc_id,
            "accepted": accepted,
            "candidates": candidate_layer,
            "windows": [self._evidence_window_from_record(doc_id, item) for item in windows],
            "api_calls": api_calls,
            "cache_hits": cache_hits,
        }

    def _aggregate_dataset_prediction(self, doc_results):
        candidate_entities = []
        candidate_pairs = []
        evidence_windows = []
        for result in doc_results:
            doc_id = result.get("doc_id", "")
            for pair in result.get("candidate_pairs") or []:
                if isinstance(pair, dict):
                    candidate_pairs.append(pair)

            for rank, candidate in enumerate(result.get("candidates") or [], start=1):
                candidate_entities.append(self._candidate_record(doc_id, rank, candidate))

            for window in result.get("windows") or []:
                evidence_windows.append(self._window_record(doc_id, window))
        return {
            "candidate_entities": candidate_entities,
            "candidate_pairs": candidate_pairs,
            "evidence_windows": evidence_windows,
        }

    def _candidate_record(self, doc_id, rank, candidate):
        return {
            "doc_id": doc_id,
            "label": candidate.label,
            "canonical_label": candidate.canonical_label or candidate.label,
            "rank": rank,
            "score": round(float(candidate.score or 0.0), 4),
            "profile": candidate.profile,
            "sources": sorted(candidate.sources),
            "evidence_window_id": candidate.evidence_window_id,
            "evidence": candidate.evidence,
            "evidence_type": candidate.evidence_type,
            "evidence_strength": "strong" if candidate.evidence else "weak",
            "confidence": round(float(candidate.confidence or candidate.score or 0.0), 4),
            "selected": bool(candidate.selected),
            "selector_reason": candidate.selector_reason,
            "rejected_reason": candidate.rejected_reason,
            "stage3_priority": getattr(candidate, "stage3_priority", ""),
            "surface_label": candidate.surface_label or candidate.label,
            "canonical_retrieval_score": round(float(candidate.canonical_retrieval_score or 0.0), 4),
            "canonical_verification_decision": candidate.canonical_verification_decision,
            "canonical_verification_confidence": round(float(candidate.canonical_verification_confidence or 0.0), 4),
            "canonical_verification_evidence": candidate.canonical_verification_evidence,
            "canonical_alignment_type": candidate.canonical_alignment_type,
            "retrieval_reasons": candidate.retrieval_reasons,
        }

    def _window_record(self, doc_id, window):
        return {
            "doc_id": doc_id,
            "window_id": window.window_id,
            "type": window.type,
            "text": window.text,
            "start": window.start,
            "end": window.end,
            "cue": window.cue,
            "confidence": window.confidence,
            "profile": window.profile,
        }

    def _stage1_config(self, cfg):
        stage_cfg = dict(cfg)
        stage_cfg.update(
            {
                "method": "evidence_coverage_extraction",
                "pipeline_mode": "endpoint_discovery_stage1",
                "enable_llm_candidate_ner": True,
                "enable_llm_window_candidate_ner": True,
                "enable_canonical_label_retrieval": False,
                "enable_canonical_evidence_verification": False,
            }
        )
        return stage_cfg

    def _stage2_config(self, cfg):
        stage_cfg = self._stage1_config(cfg)
        stage_cfg.update(
            {
                "method": "train_label_canonical_alignment",
                "pipeline_mode": "endpoint_discovery_stage2",
                "enable_canonical_label_retrieval": True,
                "enable_canonical_evidence_verification": True,
            }
        )
        return stage_cfg

    def _stage2_surface_config(self, cfg):
        stage_cfg = self._stage2_config(cfg)
        stage_cfg.update(
            {
                "enable_canonical_label_retrieval": False,
                "enable_canonical_evidence_verification": False,
            }
        )
        return stage_cfg

    def _stage3_selector_config(self, cfg):
        stage_cfg = dict(cfg)
        stage_cfg.update(
            {
                "method": "rationale_guided_candidate_selection",
                "pipeline_mode": "endpoint_discovery_stage3_selection",
                "enable_stage3_rationale_hints": True,
            }
        )
        return stage_cfg

    def _stage3_pair_repair_config(self, cfg):
        stage_cfg = dict(cfg)
        stage_cfg.update(
            {
                "method": "pair_preserving_candidate_repair",
                "pipeline_mode": "endpoint_discovery_pair_repair",
            }
        )
        return stage_cfg

    def _window_to_record(self, window):
        return {
            "window_id": window.window_id,
            "type": window.type,
            "text": window.text,
            "start": window.start,
            "end": window.end,
            "cue": window.cue,
            "confidence": window.confidence,
            "profile": window.profile,
        }

    def _format_cache_paths(self, cfg, split):
        for key in (
            "stage2_cache_path",
            "stage3_cache_path",
        ):
            value = cfg.get(key)
            if isinstance(value, str):
                cfg[key] = value.format(split=split)

    # ---------------------------------------------------------------------------
    # Section 7: Evidence windows and local candidate generation
    # ---------------------------------------------------------------------------

    def _dense_window_signal_score(self, sentence):
        text = str(sentence or "")
        tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_./'-]*", text)
        reasons = []
        score = 0

        list_parts = [
            part.strip()
            for part in re.split(r",|;|\band\b|\bor\b", text, flags=re.I)
            if len(part.strip()) >= 3
        ]
        if len(list_parts) >= 4:
            score += min(6, len(list_parts) - 1)
            reasons.append("long_enumeration")

        rare_tokens = []
        for token in tokens:
            lower = token.lower().strip(".")
            if lower in self._stopwords or lower in self._weak_labels:
                continue
            if (
                len(lower) >= 9
                or "-" in token
                or "_" in token
                or "/" in token
                or re.search(r"[A-Za-z]\d|\d[A-Za-z]", token)
                or re.search(r"\.(ttl|rdf)$", token, re.I)
                or re.match(r"(?:[A-Z]\.){1,8}[A-Z0-9]+(?:\.[A-Z0-9]+)*$", token)
            ):
                rare_tokens.append(token)
        if rare_tokens:
            score += min(8, len(set(rare_tokens)))
            reasons.append("rare_tokens")

        parentheticals = re.findall(r"\([^)]{2,60}\)", text)
        if parentheticals:
            score += min(4, len(parentheticals) * 2)
            reasons.append("parenthetical_labels")

        format_hits = re.findall(
            r"\b[A-Za-z][A-Za-z0-9_-]+\.(?:ttl|rdf)\b|\b(?:[A-Z]\.){1,8}[A-Z0-9]+(?:\.[A-Z0-9]+)*\b",
            text,
        )
        if format_hits:
            score += min(6, len(set(format_hits)) * 3)
            reasons.append("format_tokens")

        long_alpha = [
            token
            for token in tokens
            if len(token) >= 7
            and token.lower() not in self._stopwords
            and token.lower() not in self._weak_labels
            and re.search(r"[A-Za-z]", token)
        ]
        if len(set(long_alpha)) >= 4:
            score += min(5, len(set(long_alpha)) // 2)
            reasons.append("technical_token_density")

        return score, reasons

    def _dense_window_type(self, sentence, reasons):
        reason_set = set(reasons or [])
        if "long_enumeration" in reason_set:
            return "long_enumeration"
        if reason_set.intersection({"rare_tokens", "format_tokens", "parenthetical_labels"}):
            return "rare_token_dense"
        return "entity_dense"

    def _evidence_window_sort_key(self, window):
        type_priority = {
            "title": 0,
            "definition": 1,
            "classification": 1,
            "relation_cue": 1,
            "format": 1,
            "enumeration": 2,
            "long_enumeration": 2,
            "rare_token_dense": 3,
            "entity_dense": 4,
        }
        return (
            type_priority.get(window.type, 9),
            -window.confidence,
            window.start,
            window.window_id,
        )

    def _detect_evidence_windows(self, doc_id, title, text, cfg):
        windows = []
        if title.strip():
            windows.append(
                self._new_evidence_window(
                    doc_id=doc_id,
                    window_id=f"{doc_id}:title",
                    type="title",
                    text=title.strip(),
                    start=0,
                    end=len(title),
                    cue="title",
                    confidence=0.95,
                    profile=self._endpoint_profile_for_label(title),
                )
            )
        sentences = self._sentence_spans(text)
        enable_dense = bool(cfg.get("enable_dense_evidence_windows", False))
        dense_min = int(cfg.get("dense_window_min_signal_count") or 4)
        for index, (start, end, sentence) in enumerate(sentences, start=1):
            cue_match = self._cue_re.search(sentence)
            if cue_match:
                windows.append(
                    self._new_evidence_window(
                        doc_id=doc_id,
                        window_id=f"{doc_id}:w{index}",
                        type=self._window_type_for_cue(cue_match.group(1)),
                        text=sentence.strip(),
                        start=start,
                        end=end,
                        cue=cue_match.group(1).lower(),
                        confidence=0.90,
                        profile=self._endpoint_profile_for_label(sentence),
                    )
                )
                continue
            if re.search(r"\.(ttl|rdf)\b|\b(efsa|foodex|gs1)\b", sentence, re.I):
                windows.append(
                    self._new_evidence_window(
                        doc_id=doc_id,
                        window_id=f"{doc_id}:w{index}",
                        type="format",
                        text=sentence.strip(),
                        start=start,
                        end=end,
                        cue="format",
                        confidence=0.86,
                        profile=self._endpoint_profile_for_label(sentence),
                    )
                )
                continue
            if "," in sentence and len(sentence.split(",")) >= 3:
                windows.append(
                    self._new_evidence_window(
                        doc_id=doc_id,
                        window_id=f"{doc_id}:w{index}",
                        type="enumeration",
                        text=sentence.strip(),
                        start=start,
                        end=end,
                        cue="comma_list",
                        confidence=0.74,
                        profile=self._endpoint_profile_for_label(sentence),
                    )
                )
                continue
            if enable_dense:
                signal_score, reasons = self._dense_window_signal_score(sentence)
                if signal_score >= dense_min:
                    window_type = self._dense_window_type(sentence, reasons)
                    confidence = {
                        "long_enumeration": 0.82,
                        "rare_token_dense": 0.80,
                        "entity_dense": 0.76,
                    }.get(window_type, 0.76)
                    windows.append(
                        self._new_evidence_window(
                            doc_id=doc_id,
                            window_id=f"{doc_id}:w{index}",
                            type=window_type,
                            text=sentence.strip(),
                            start=start,
                            end=end,
                            cue="+".join(reasons[:3]) or "dense",
                            confidence=confidence,
                            profile=self._endpoint_profile_for_label(sentence),
                        )
                    )
        max_windows = int(cfg.get("max_evidence_windows_per_doc") or 12)
        windows.sort(key=self._evidence_window_sort_key)
        return windows[:max_windows]

    def _collect_local_candidates(self, doc_id, title, text, windows, cfg):
        del doc_id
        candidates = []
        for window in windows:
            for label in self._extract_candidates_from_text(window.text):
                candidates.append(
                    self._new_candidate(
                        label=label,
                        canonical_label=label,
                        evidence=window.text[:320],
                        evidence_type=window.type,
                        evidence_window_id=window.window_id,
                        profile=self._endpoint_profile_for_label(label),
                        score=self._local_candidate_score(label, window),
                        sources={"local_ner", f"window:{window.type}"},
                    )
                )
        for label in self._extract_candidates_from_text(title):
            candidates.append(
                self._new_candidate(
                    label=label,
                    canonical_label=label,
                    evidence=title,
                    evidence_type="title",
                    evidence_window_id="title",
                    profile=self._endpoint_profile_for_label(label),
                    score=0.70,
                    sources={"title"},
                )
            )
        limit = int(cfg.get("stage1_candidate_limit_per_doc") or 95)
        return self._rank_stage1_candidates(self._merge_candidates(candidates), cfg)[:limit]

    def _extract_candidates_from_text(self, text):
        values = self._new_ordered_labels()
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if not clean:
            return []

        # Explicit file/code labels and parenthetical labels.
        for match in re.finditer(r"\b[A-Za-z][A-Za-z0-9_-]+\.(?:ttl|rdf)\b", clean):
            values.add(match.group(0))
        for match in re.finditer(r"\b(?:[A-Z]\.){1,8}[A-Z0-9]+(?:\.[A-Z0-9]+)*\b", clean):
            values.add(match.group(0))
        for match in re.finditer(r"\b\d{2,6}\s*-\s*[^,;.]{3,80}\((?:efsa|foodex)[^)]+\)", clean, re.I):
            values.add(match.group(0))
        for match in re.finditer(r"\b[A-Za-z][A-Za-z0-9 /_-]{2,80}\([^)]{2,45}\)", clean):
            values.add(match.group(0).strip())

        # Enumerated spans after cues are often official endpoints.
        enum_match = re.search(r"\b(?:including|such as|include|includes)\b(.+)", clean, re.I)
        if enum_match:
            tail = re.split(r"[.;:]", enum_match.group(1), maxsplit=1)[0]
            for part in re.split(r",|\band\b|\bor\b", tail):
                label = self._clean_label(part)
                if self._is_plausible_label(label):
                    values.add(label)

        # Cue-based subject/object snippets.
        cue_match = self._cue_re.search(clean)
        if cue_match:
            left = clean[: cue_match.start()]
            right = clean[cue_match.end() :]
            for span in (left[-110:], right[:140]):
                for label in self._nounish_ngrams(span, max_n=6):
                    values.add(label)

        for label in self._nounish_ngrams(clean, max_n=5):
            values.add(label)
        return values.items()

    def _candidate_sources_are_local_only(self, sources):
        sources = set(sources or [])
        if not sources:
            return False
        for source in sources:
            if source != "local_ner" and not str(source).startswith("window:"):
                return False
        return True

    def _has_dense_or_list_window_source(self, sources):
        dense_window_sources = {
            "window:enumeration",
            "window:long_enumeration",
            "window:rare_token_dense",
            "window:entity_dense",
        }
        return bool(set(sources or []).intersection(dense_window_sources))

    def _is_rare_single_token_label(self, label):
        text = self._clean_label(label)
        norm = self._endpoint_normalize_label(text)
        words = norm.split()
        if len(words) != 1:
            return False
        token = words[0]
        if token in self._stopwords or token in self._weak_labels:
            return False
        if len(token) >= 7:
            return True
        if re.search(r"[-_/]|\d|\.(ttl|rdf)$", text, re.I):
            return True
        if re.match(r"(?:[A-Z]\.){1,8}[A-Z0-9]+(?:\.[A-Z0-9]+)*$", text):
            return True
        return False

    def _nounish_ngrams(self, text, max_n=5):
        tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_./'-]*", text)
        labels = self._new_ordered_labels()
        for n in range(min(max_n, len(tokens)), 0, -1):
            for i in range(0, len(tokens) - n + 1):
                chunk = tokens[i : i + n]
                if chunk[0].lower() in self._stopwords or chunk[-1].lower() in self._stopwords:
                    continue
                label = self._clean_label(" ".join(chunk))
                if self._is_plausible_label(label):
                    labels.add(label)
        return labels.items()

    def _is_plausible_label(self, label):
        text = self._clean_label(label)
        if not text:
            return False
        norm = self._endpoint_normalize_label(text)
        if not norm or norm in self._stopwords:
            return False
        if len(text) < 3 or len(text) > 180:
            return False
        words = norm.split()
        if len(words) == 1 and norm in self._weak_labels:
            return False
        if len(words) > 9:
            return False
        if not re.search(r"[A-Za-z]", text):
            return False
        return True

    def _local_candidate_score(self, label, window):
        score = 0.25 + float(window.confidence or 0.0) * 0.35
        norm = self._endpoint_normalize_label(label)
        words = norm.split()
        if len(words) >= 2:
            score += 0.08
        if len(words) >= 4:
            score += 0.06
        if re.search(r"\.(ttl|rdf)\b|\b(efsa|foodex)\b|\d{2,6}\s*-", label, re.I):
            score += 0.16
        if window.type in {"classification", "definition", "enumeration"}:
            score += 0.12
        if window.type in {"long_enumeration", "rare_token_dense", "entity_dense"}:
            score += 0.08
        if window.type in {"long_enumeration", "rare_token_dense", "entity_dense", "enumeration"} and self._is_rare_single_token_label(label):
            score += 0.10
        if norm in self._weak_labels:
            score -= 0.25
        return max(0.0, min(1.0, score))

    def _merge_candidates(self, candidates):
        by_norm = {}
        for candidate in candidates:
            label = self._clean_label(candidate.canonical_label or candidate.label)
            if not self._is_plausible_label(label):
                continue
            candidate.canonical_label = label
            norm = candidate.norm()
            if not norm:
                continue
            if norm not in by_norm:
                by_norm[norm] = candidate
            else:
                existing = by_norm[norm]
                existing.sources.update(candidate.sources)
                if candidate.score > existing.score:
                    existing.label = candidate.label
                    existing.canonical_label = candidate.canonical_label
                    existing.evidence = candidate.evidence or existing.evidence
                    existing.evidence_type = candidate.evidence_type or existing.evidence_type
                    existing.evidence_window_id = candidate.evidence_window_id or existing.evidence_window_id
                    existing.profile = candidate.profile or existing.profile
                    existing.score = candidate.score
                    existing.canonical_retrieval_score = candidate.canonical_retrieval_score or existing.canonical_retrieval_score
                    existing.canonical_verification_decision = candidate.canonical_verification_decision or existing.canonical_verification_decision
                    existing.canonical_verification_confidence = candidate.canonical_verification_confidence or existing.canonical_verification_confidence
                    existing.canonical_verification_evidence = candidate.canonical_verification_evidence or existing.canonical_verification_evidence
                    existing.canonical_alignment_type = candidate.canonical_alignment_type or existing.canonical_alignment_type
                    existing.retrieval_reasons = candidate.retrieval_reasons or existing.retrieval_reasons
                else:
                    existing.score = max(existing.score, candidate.score)
                    if candidate.canonical_retrieval_score > existing.canonical_retrieval_score:
                        existing.canonical_retrieval_score = candidate.canonical_retrieval_score
                        existing.canonical_verification_decision = candidate.canonical_verification_decision or existing.canonical_verification_decision
                        existing.canonical_verification_confidence = candidate.canonical_verification_confidence or existing.canonical_verification_confidence
                        existing.canonical_verification_evidence = candidate.canonical_verification_evidence or existing.canonical_verification_evidence
                        existing.canonical_alignment_type = candidate.canonical_alignment_type or existing.canonical_alignment_type
                        existing.retrieval_reasons = candidate.retrieval_reasons or existing.retrieval_reasons
        return list(by_norm.values())

    def _rank_stage1_candidates(self, candidates, cfg):
        for candidate in candidates:
            local_only = self._candidate_sources_are_local_only(candidate.sources)
            word_count = len(self._endpoint_normalize_label(candidate.canonical_label or candidate.label).split())
            dense_or_list_window = self._has_dense_or_list_window_source(candidate.sources)
            if "llm_window" in candidate.sources:
                candidate.score += 0.18
                if dense_or_list_window:
                    candidate.score += 0.06
            if "llm_ner" in candidate.sources:
                candidate.score += 0.12
            if "title" in candidate.sources:
                candidate.score += 0.08
            if "train_canonical_alignment" in candidate.sources:
                candidate.score += 0.06
            if candidate.profile in {"foodex", "ontology_file", "numeric_definition"}:
                candidate.score += 0.06
            if candidate.profile == "generic_phrase":
                candidate.score -= 0.12
            if dense_or_list_window and self._is_rare_single_token_label(candidate.canonical_label or candidate.label):
                candidate.score += 0.10
            if local_only and word_count >= 6:
                candidate.score -= 0.10
            if local_only and word_count >= 8:
                candidate.score -= 0.12
            if self._is_unsupported_title_fragment(candidate):
                candidate.score -= 0.28
            candidate.score = max(0.0, min(1.0, candidate.score))
        return sorted(candidates, key=lambda item: (-item.score, item.canonical_label.lower()))

    def _is_unsupported_title_fragment(self, candidate):
        sources = set(candidate.sources or [])
        if "title" not in sources:
            return False
        if sources.intersection({"llm_ner", "llm_window", "canonical_verified", "train_canonical_retrieval"}):
            return False
        norm = self._endpoint_normalize_label(candidate.canonical_label or candidate.label)
        tokens = norm.split()
        if len(tokens) >= 3:
            return True
        title_words = {"overview", "advances", "classification", "documentation", "introduction", "systems"}
        return bool(set(tokens) & title_words)

    # ---------------------------------------------------------------------------
    # Section 8: LLM candidate extraction and Stage 3 selection prompts
    # ---------------------------------------------------------------------------

    def _llm_candidate_ner(self, document, text, windows, retrieved_examples, cfg, api_key, cache):
        doc_id = str(document.get("record_id") or document.get("id") or "")
        prompt = self._build_candidate_ner_prompt(document, text, windows, retrieved_examples, cfg)
        key = self._endpoint_cache_key("llm_ner", cfg, doc_id, prompt)
        cached = cache.get(key)
        if cached is not None:
            if isinstance(cached, dict) and "response" in cached:
                return cached.get("response") or {}, "cache", 0
            return cached, "cache", 0
        data, api_calls = self._call_json_api(
            cfg=cfg,
            api_key=api_key,
            system=self.system_prompts["endpoint_extraction"],
            prompt=prompt,
            max_tokens=int(cfg.get("llm_ner_max_tokens") or 1400),
        )
        cache.set(key, {"response": data})
        return data, "api", api_calls

    def _candidates_from_llm_response(self, response, doc_id):
        del doc_id
        raw_items = []
        if isinstance(response, dict):
            raw_items = []
            for key in (
                "food_product_labels",
                "code_or_file_labels",
                "country_or_place_labels",
                "taxonomy_or_mineral_labels",
                "biomedical_labels",
                "general_ontology_nodes",
                "candidates",
                "entities",
            ):
                values = response.get(key)
                if isinstance(values, list):
                    for value in values:
                        if isinstance(value, dict):
                            value = dict(value)
                            value.setdefault("__profile_key", key)
                        raw_items.append(value)
        candidates = []
        for item in raw_items if isinstance(raw_items, list) else []:
            if isinstance(item, str):
                label = item
                evidence = ""
                confidence = 0.55
                profile_key = ""
            elif isinstance(item, dict):
                label = item.get("canonical_label") or item.get("surface") or item.get("entity") or ""
                evidence = str(item.get("evidence") or "")
                confidence = self._safe_float(item.get("confidence"), 0.55)
                profile_key = str(item.get("__profile_key") or "")
            else:
                continue
            label = self._clean_label(label)
            if not self._is_plausible_label(label):
                continue
            profile = self._profile_for_llm_key(profile_key) or self._endpoint_profile_for_label(label)
            candidates.append(
                self._new_candidate(
                    label=label,
                    canonical_label=label,
                    evidence=evidence[:320],
                    evidence_type="llm_ner",
                    evidence_window_id="",
                    profile=profile,
                    score=0.58 + max(0.0, min(1.0, confidence)) * 0.22,
                    confidence=confidence,
                    sources={"llm_ner"},
                )
            )
        return candidates

    def _profile_for_llm_key(self, key):
        mapping = {
            "food_product_labels": "chemical_food",
            "code_or_file_labels": "ontology_file",
            "country_or_place_labels": "country",
            "taxonomy_or_mineral_labels": "taxonomy",
            "biomedical_labels": "biomedical",
            "general_ontology_nodes": "default",
        }
        return mapping.get(str(key or ""))

    def _llm_window_candidate_ner(self, document, windows, cfg, api_key, cache):
        stats = {
            "api_calls": 0,
            "cache_hits": 0,
        }
        candidates = []
        if not windows:
            return candidates, stats
        doc_id = str(document.get("record_id") or document.get("id") or "")
        batch_size = max(1, int(cfg.get("llm_window_batch_size") or 6))
        max_windows = int(cfg.get("max_evidence_windows_per_doc") or 12)
        selected_windows = list(windows)[:max_windows]
        total_batches = (len(selected_windows) + batch_size - 1) // batch_size if selected_windows else 0
        for start in range(0, len(selected_windows), batch_size):
            batch = selected_windows[start : start + batch_size]
            if not batch:
                continue
            batch_index = start // batch_size + 1
            try:
                self._api_progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}][window_ner] doc_id={doc_id} "
                    f"batch={batch_index}/{total_batches} start windows={len(batch)}",
                )
                response, source, calls = self._llm_window_candidate_ner_batch(
                    document=document,
                    windows=batch,
                    cfg=cfg,
                    api_key=api_key,
                    cache=cache,
                )
                stats["cache_hits"] += int(source == "cache")
                stats["api_calls"] += calls
                batch_candidates = self._candidates_from_window_llm_response(response, batch)
                candidates.extend(batch_candidates)
                if source == "api":
                    cache.save()
                self._api_progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}][window_ner] doc_id={doc_id} "
                    f"batch={batch_index}/{total_batches} done source={source} "
                    f"new_candidates={len(batch_candidates)} total_candidates={len(candidates)}",
                )
            except (RuntimeError, ValueError, OSError) as exc:
                self._api_progress_log(
                    cfg,
                    f"[{self._log_prefix(cfg)}][window_ner] doc_id={doc_id} "
                    f"batch={batch_index}/{total_batches} failed error={type(exc).__name__}",
                )
        return candidates, stats

    def _llm_window_candidate_ner_batch(self, document, windows, cfg, api_key, cache):
        doc_id = str(document.get("record_id") or document.get("id") or "")
        prompt = self._build_window_candidate_ner_prompt(document, windows, cfg)
        key = self._endpoint_cache_key(
            "llm_window_ner",
            cfg,
            doc_id,
            prompt,
        )
        cached = cache.get(key)
        if cached is not None:
            if isinstance(cached, dict) and "response" in cached:
                return cached.get("response") or {}, "cache", 0
            return cached, "cache", 0
        data, api_calls = self._call_json_api(
            cfg=cfg,
            api_key=api_key,
            system=self.system_prompts["endpoint_window_extraction"],
            prompt=prompt,
            max_tokens=int(cfg.get("llm_window_max_tokens") or 2200),
        )
        cache.set(key, {"response": data})
        return data, "api", api_calls

    def _candidates_from_window_llm_response(self, response, windows):
        by_id = {window.window_id: window for window in windows}
        raw_windows = []
        if isinstance(response, dict):
            raw_windows = response.get("windows") or response.get("items") or []
            if not raw_windows and response.get("entities") and len(windows) == 1:
                raw_windows = [
                    {
                        "window_id": windows[0].window_id,
                        "entities": response.get("entities"),
                    }
                ]
        if isinstance(raw_windows, dict):
            raw_windows = [raw_windows]
        candidates = []
        if not isinstance(raw_windows, list):
            return candidates
        for raw_window in raw_windows:
            if not isinstance(raw_window, dict):
                continue
            window = by_id.get(str(raw_window.get("window_id") or "")) or (
                windows[0] if len(windows) == 1 else None
            )
            if window is None:
                continue
            raw_entities = raw_window.get("entities") or raw_window.get("candidates") or raw_window.get("labels") or []
            if isinstance(raw_entities, (str, dict)):
                raw_entities = [raw_entities]
            if not isinstance(raw_entities, list):
                continue
            for item in raw_entities:
                if isinstance(item, str):
                    label = item
                    confidence = 0.60
                    reason = window.type
                elif isinstance(item, dict):
                    label = item.get("canonical_label") or item.get("surface") or item.get("entity") or item.get("label") or ""
                    confidence = self._safe_float(item.get("confidence"), 0.60)
                    reason = str(item.get("reason") or window.type)
                else:
                    continue
                label = self._clean_label(label)
                if not self._is_plausible_label(label):
                    continue
                candidates.append(
                    self._new_candidate(
                        label=label,
                        canonical_label=label,
                        evidence=window.text[:360],
                        evidence_type=reason or window.type,
                        evidence_window_id=window.window_id,
                        profile=self._endpoint_profile_for_label(label) or window.profile,
                        score=0.62 + max(0.0, min(1.0, confidence)) * 0.24,
                        confidence=confidence,
                        sources={"llm_window", f"window:{window.type}"},
                    )
                )
        return candidates

    def _select_stage3_evidence_windows(self, windows, candidates, limit):
        scored = []
        for item in windows:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            scored.append(
                (
                    self._stage3_window_priority(str(item.get("type") or "")),
                    -self._safe_float(item.get("confidence"), 0.0),
                    self._safe_int(item.get("start"), 0),
                    item,
                )
            )
        if not scored:
            seen = set()
            for candidate in candidates:
                evidence = str(candidate.evidence or "").strip()
                if not evidence or evidence in seen:
                    continue
                seen.add(evidence)
                scored.append(
                    (
                        self._stage3_window_priority(candidate.evidence_type),
                        -float(candidate.score or 0.0),
                        self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9),
                        {
                            "doc_id": "",
                            "window_id": candidate.evidence_window_id or f"candidate:{len(seen)}",
                            "type": candidate.evidence_type or "candidate_evidence",
                            "text": evidence,
                            "start": 0,
                            "end": len(evidence),
                            "cue": "candidate_evidence",
                            "confidence": candidate.score,
                            "profile": candidate.profile,
                        },
                    )
                )
                if len(scored) >= max(1, limit):
                    break
        scored.sort(key=lambda item: item[:3])
        return [item[-1] for item in scored[: max(0, limit)]]

    def _stage3_window_priority(self, window_type):
        priorities = {
            "title": 0,
            "definition": 1,
            "classification": 1,
            "relation_cue": 1,
            "format": 1,
            "enumeration": 2,
            "long_enumeration": 2,
            "rare_token_dense": 3,
            "entity_dense": 4,
        }
        return priorities.get(str(window_type or ""), 9)

    def _evidence_window_from_record(self, doc_id, item):
        return self._new_evidence_window(
            doc_id=doc_id,
            window_id=str(item.get("window_id") or ""),
            type=str(item.get("type") or ""),
            text=str(item.get("text") or ""),
            start=self._safe_int(item.get("start"), 0),
            end=self._safe_int(item.get("end"), 0),
            cue=str(item.get("cue") or ""),
            confidence=self._safe_float(item.get("confidence"), 0.0),
            profile=str(item.get("profile") or "default"),
        )

    def _select_pair_preserving_repair_candidates(self, doc_id, candidates, cfg, pair_bank):
        terms_budget = int(cfg.get("stage3_terms_budget_per_doc") or 60)
        output_limit = int(cfg.get("stage3_candidate_output_limit_per_doc") or 100)
        protected_top_k = min(terms_budget, int(cfg.get("pair_repair_protected_top_k") or 52))
        repair_zone_size = max(0, int(cfg.get("pair_repair_zone_size") or 8))
        max_repairs = max(0, int(cfg.get("pair_repair_max_repairs_per_doc") or 4))
        min_score = float(cfg.get("pair_repair_min_score") or 4.0)
        pool_limit = max(terms_budget, int(cfg.get("pair_repair_pool_limit_per_doc") or output_limit))
        base = list(candidates[: max(pool_limit, output_limit)])
        if len(base) <= terms_budget or max_repairs <= 0:
            return base[:output_limit], [], self._empty_pair_repair_stats()

        top = base[:terms_budget]
        protected = top[:protected_top_k]
        repair_zone = top[protected_top_k:terms_budget]
        repair_pool = base[terms_budget:pool_limit]
        top_norms = {candidate.norm() for candidate in top}
        repair_options = []
        rejected_count = 0
        reason_counts = {}
        pair_records = []

        for missing in repair_pool:
            if missing.norm() in top_norms:
                continue
            gate_ok, gate_reasons = self._passes_pair_repair_gate(missing, top, cfg)
            if not gate_ok:
                rejected_count += 1
                for reason in gate_reasons:
                    reason_counts[reason] = reason_counts.get(reason, 0) + 1
                continue
            best = None
            for anchor in top:
                score, score_reasons, features, direction = self._score_pair_repair_option(anchor, missing, pair_bank)
                if score <= 0:
                    continue
                subject = anchor if direction != "missing_subject" else missing
                object_candidate = missing if direction != "missing_subject" else anchor
                pair_records.append(
                    {
                        "doc_id": doc_id,
                        "subject": subject.canonical_label or subject.label,
                        "object": object_candidate.canonical_label or object_candidate.label,
                        "rank": len(pair_records) + 1,
                        "score": round(score, 4),
                        "sources": ["pair_preserving_repair"] + (["pair_memory"] if features.get("train_exact_pair") else []),
                        "evidence": self._pair_evidence(anchor, missing),
                        "features": features,
                        "score_reasons": score_reasons,
                    }
                )
                if best is None or score > best["score"]:
                    best = {
                        "candidate": missing,
                        "anchor": anchor,
                        "score": score,
                        "score_reasons": score_reasons,
                        "features": features,
                        "direction": direction,
                    }
            if best and best["score"] >= min_score:
                strong_ok, strong_reasons = self._is_strong_pair_repair_option(best)
                if strong_ok:
                    repair_options.append(best)
                else:
                    rejected_count += 1
                    for reason in strong_reasons:
                        reason_counts[reason] = reason_counts.get(reason, 0) + 1
            else:
                rejected_count += 1
                reason_counts["below_min_repair_score"] = reason_counts.get("below_min_repair_score", 0) + 1

        repair_options.sort(
            key=lambda item: (
                -item["score"],
                self._safe_int(getattr(item["candidate"], "stage2_rank", 10**9), 10**9),
                (item["candidate"].canonical_label or item["candidate"].label).lower(),
            )
        )
        accepted_repairs = []
        seen_repair_norms = set()
        for option in repair_options:
            candidate = option["candidate"]
            norm = candidate.norm()
            if norm in seen_repair_norms:
                continue
            seen_repair_norms.add(norm)
            candidate.sources.add("pair_preserving_repair")
            candidate.selector_reason = candidate.selector_reason or "pair_repair"
            candidate.stage3_priority = "repair"
            candidate.score = max(float(candidate.score or 0.0), min(0.93, 0.86 + option["score"] / 20.0))
            candidate.pair_repair_anchor = option["anchor"].canonical_label or option["anchor"].label
            candidate.pair_repair_score = round(option["score"], 4)
            candidate.pair_repair_reasons = list(option["score_reasons"])
            accepted_repairs.append(option)
            for reason in option["score_reasons"]:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
            if len(accepted_repairs) >= max_repairs:
                break

        eviction_count = min(len(accepted_repairs), repair_zone_size, len(repair_zone))
        evicted = self._select_pair_repair_evictions(repair_zone, eviction_count)
        evicted_norms = {candidate.norm() for candidate in evicted}
        repair_candidates = [option["candidate"] for option in accepted_repairs[:eviction_count]]
        final_top = (
            protected
            + repair_candidates
            + [candidate for candidate in repair_zone if candidate.norm() not in evicted_norms]
        )
        for candidate in top[terms_budget:]:
            if len(final_top) >= terms_budget:
                break
            if candidate.norm() not in {item.norm() for item in final_top}:
                final_top.append(candidate)
        final_norms = {candidate.norm() for candidate in final_top}
        final = final_top + [candidate for candidate in base if candidate.norm() not in final_norms]
        final = final[:output_limit]

        pair_records.sort(key=lambda item: (-float(item.get("score") or 0.0), item["subject"], item["object"]))
        for rank, item in enumerate(pair_records[:600], start=1):
            item["rank"] = rank

        stats = {
            "pair_preserving_repair_enabled": True,
            "pair_repair_candidate_count": len(repair_options),
            "pair_repair_accepted_count": len(repair_candidates),
            "pair_repair_rejected_count": rejected_count,
            "pair_repair_reason_counts": reason_counts,
            "pair_repair_preview": [
                {
                    "candidate": option["candidate"].canonical_label or option["candidate"].label,
                    "anchor": option["anchor"].canonical_label or option["anchor"].label,
                    "score": round(option["score"], 4),
                    "reasons": option["score_reasons"],
                }
                for option in accepted_repairs[:8]
            ],
            "pair_repair_evicted_preview": [
                {
                    "candidate": candidate.canonical_label or candidate.label,
                    "score": round(float(candidate.score or 0.0), 4),
                    "priority": getattr(candidate, "stage3_priority", ""),
                    "reason": candidate.selector_reason,
                }
                for candidate in evicted[:8]
            ],
        }
        return final, pair_records[:600], stats

    def _empty_pair_repair_stats(self):
        return {
            "pair_preserving_repair_enabled": True,
            "pair_repair_candidate_count": 0,
            "pair_repair_accepted_count": 0,
            "pair_repair_rejected_count": 0,
            "pair_repair_reason_counts": {},
            "pair_repair_preview": [],
            "pair_repair_evicted_preview": [],
        }

    def _is_strong_pair_repair_option(self, option):
        reasons = set(option.get("score_reasons") or [])
        features = option.get("features") or {}
        direction = option.get("direction") or ""
        strong_reasons = {
            "missing_parent_of_anchor",
            "shared_head_parent",
            "train_exact_pair",
            "train_missing_object_role",
            "canonical_verified",
            "stage3_parent_endpoint_hint",
            "stage3_structural_reason",
        }
        if reasons.intersection(strong_reasons):
            return True, ["pass"]
        if direction == "missing_subject" and not (features.get("train_exact_pair") or features.get("canonical_verified")):
            return False, ["child_fragment_without_strong_support"]
        return False, ["no_strong_parent_or_pair_signal"]

    def _passes_pair_repair_gate(self, candidate, top_candidates, cfg):
        reasons = []
        label = self._clean_label(candidate.canonical_label or candidate.label)
        norm = self._endpoint_normalize_label(label)
        tokens = norm.split()
        if cfg.get("pair_repair_require_current_doc_evidence", True) and not str(candidate.evidence or "").strip():
            reasons.append("no_current_doc_evidence")
        if getattr(candidate, "memory_only", False):
            reasons.append("memory_only")
        max_tokens = int(cfg.get("pair_repair_max_label_tokens") or 5)
        parent_max_tokens = int(cfg.get("pair_repair_max_parent_tokens") or 4)
        exact_variant = (
            candidate.canonical_alignment_type == "exact_variant"
            or candidate.canonical_verification_decision in {"local_accept", "accept"}
            or "canonical_verified" in candidate.sources
        )
        if len(tokens) > max_tokens and not exact_variant:
            reasons.append("too_many_tokens")
        if candidate.selector_reason == "parent_endpoint_for_list" and len(tokens) > parent_max_tokens:
            reasons.append("parent_label_too_long")
        if cfg.get("pair_repair_block_fragments", True) and self._is_fragment_like_label(candidate):
            reasons.append("fragment_like_label")
        if cfg.get("pair_repair_block_fragments", True) and self._contains_multiple_top_labels(candidate, top_candidates):
            reasons.append("list_concatenation_fragment")
        if tokens and tokens[0] in self._stopwords:
            reasons.append("starts_with_stopword")
        child_support = max(self._parent_child_shape_score(anchor, candidate)[0] for anchor in top_candidates) if top_candidates else 0
        cue = self._candidate_has_relation_cue(candidate)
        if norm in self._weak_labels and not cue and child_support < 2:
            reasons.append("weak_label_without_pair_support")
        return not reasons, reasons or ["pass"]

    def _score_pair_repair_option(self, anchor, missing, pair_bank):
        score = 0.0
        reasons = []
        features = {}
        direction = "missing_object"
        if anchor.evidence_window_id and anchor.evidence_window_id == missing.evidence_window_id:
            score += 2.0
            reasons.append("same_evidence_window")
            features["same_evidence_window"] = True
        if self._endpoint_normalize_label(anchor.evidence) and self._endpoint_normalize_label(anchor.evidence) == self._endpoint_normalize_label(missing.evidence):
            score += 1.0
            reasons.append("same_evidence_text")
            features["same_evidence_text"] = True
        if self._candidate_has_relation_cue(anchor) or self._candidate_has_relation_cue(missing):
            score += 1.25
            reasons.append("relation_cue")
            features["relation_cue"] = True
        if anchor.evidence_type in {"definition", "classification"} or missing.evidence_type in {"definition", "classification"}:
            score += 1.25
            reasons.append("definition_or_classification")
            features["definition_or_classification"] = True
        elif anchor.evidence_type in {"enumeration", "long_enumeration"} or missing.evidence_type in {"enumeration", "long_enumeration"}:
            score += 0.75
            reasons.append("enumeration")
            features["enumeration"] = True

        shape_score, shape_reason, shape_direction = self._parent_child_shape_score(anchor, missing)
        if shape_score:
            score += shape_score
            reasons.append(shape_reason)
            features[shape_reason] = True
            direction = shape_direction

        bank_score, bank_reasons, bank_features = pair_bank.score(anchor, missing)
        score += bank_score
        reasons.extend(bank_reasons)
        features.update(bank_features)

        if missing.selector_reason == "parent_endpoint_for_list":
            score += 1.25
            reasons.append("stage3_parent_endpoint_hint")
            features["stage3_parent_endpoint_hint"] = True
        if missing.selector_reason in {"classification_endpoint", "definition_target"}:
            score += 0.75
            reasons.append("stage3_structural_reason")
            features["stage3_structural_reason"] = True
        if "canonical_verified" in missing.sources or missing.canonical_verification_decision in {"local_accept", "accept"}:
            score += 0.5
            reasons.append("canonical_verified")
            features["canonical_verified"] = True
        if self._is_fragment_like_label(missing):
            score -= 2.0
            reasons.append("fragment_penalty")
            features["fragment_penalty"] = True
        return score, reasons, features, direction

    def _parent_child_shape_score(self, anchor, missing):
        anchor_norm = self._endpoint_normalize_label(anchor.canonical_label or anchor.label)
        missing_norm = self._endpoint_normalize_label(missing.canonical_label or missing.label)
        anchor_tokens = anchor_norm.split()
        missing_tokens = missing_norm.split()
        if not anchor_norm or not missing_norm or anchor_norm == missing_norm:
            return 0.0, "", "missing_object"
        if len(missing_tokens) < len(anchor_tokens) and f" {missing_norm} " in f" {anchor_norm} ":
            return 2.0, "missing_parent_of_anchor", "missing_object"
        if len(anchor_tokens) < len(missing_tokens) and f" {anchor_norm} " in f" {missing_norm} ":
            return 1.5, "missing_child_of_anchor", "missing_subject"
        if anchor_tokens and missing_tokens and anchor_tokens[-1] == missing_tokens[-1] and len(missing_tokens) < len(anchor_tokens):
            return 1.25, "shared_head_parent", "missing_object"
        overlap = set(anchor_tokens) & set(missing_tokens)
        if len(overlap) >= min(2, len(missing_tokens), len(anchor_tokens)):
            return 0.75, "token_overlap_pair", "missing_object"
        return 0.0, "", "missing_object"

    def _candidate_has_relation_cue(self, candidate):
        text = " ".join([str(candidate.evidence or ""), str(candidate.evidence_type or "")])
        return bool(self._cue_re.search(text) or candidate.evidence_type in {"definition", "classification", "relation_cue"})

    def _is_fragment_like_label(self, candidate):
        label = self._clean_label(candidate.canonical_label or candidate.label)
        norm = self._endpoint_normalize_label(label)
        tokens = norm.split()
        if not norm:
            return True
        if len(tokens) >= 4 and candidate.selector_reason == "parent_endpoint_for_list":
            return True
        if len(tokens) >= 6 and not (
            "canonical_verified" in candidate.sources or candidate.canonical_alignment_type == "exact_variant"
        ):
            return True
        if re.search(
            r"\b(and|or|while|when|including|feature|features|yield|yields|are|is|was|were|known|valued|classified|developed)\b",
            norm,
        ) and len(tokens) >= 3:
            return True
        if re.search(r"[a-z]{18,}", norm) and len(tokens) <= 3:
            return True
        if re.search(r"(itisreferredto|whilewhen|shouldthedisease|classificationof|withinthe)", norm):
            return True
        return False

    def _contains_multiple_top_labels(self, candidate, top_candidates):
        label_norm = self._endpoint_normalize_label(candidate.canonical_label or candidate.label)
        tokens = label_norm.split()
        if len(tokens) < 3:
            return False
        contained = []
        for other in top_candidates:
            other_norm = self._endpoint_normalize_label(other.canonical_label or other.label)
            if not other_norm or other_norm == label_norm:
                continue
            other_tokens = other_norm.split()
            if not other_tokens:
                continue
            if len(other_tokens) == 1 and other_norm in self._weak_labels:
                continue
            if f" {other_norm} " in f" {label_norm} ":
                contained.append(other_norm)
            if len(contained) >= 2:
                return True
        return False

    def _select_pair_repair_evictions(self, repair_zone, count):
        if count <= 0:
            return []
        ranked = []
        for candidate in repair_zone:
            priority = getattr(candidate, "stage3_priority", "") or ""
            priority_penalty = {"fallback": 4, "medium": 2, "repair": 1, "high": 0}.get(priority, 3)
            canonical_bonus = 1 if ("canonical_verified" in candidate.sources or candidate.canonical_alignment_type == "exact_variant") else 0
            fragment_penalty = 2 if self._is_fragment_like_label(candidate) else 0
            rejected_penalty = 2 if candidate.rejected_reason else 0
            rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
            score = (
                priority_penalty
                + fragment_penalty
                + rejected_penalty
                - canonical_bonus
                - float(candidate.score or 0.0)
                + min(rank, 999) / 1000.0
            )
            ranked.append((score, rank, candidate.norm(), candidate))
        ranked.sort(reverse=True, key=lambda item: item[:3])
        return [item[-1] for item in ranked[:count]]

    def _apply_stage3_recall_reserve_promotion(self, candidates, cfg):
        terms_budget = int(cfg.get("stage3_terms_budget_per_doc") or 60)
        protected_top_k = min(terms_budget, int(cfg.get("stage3_recall_reserve_protected_top_k") or 52))
        pool_end = max(terms_budget, int(cfg.get("stage3_recall_reserve_pool_end") or 100))
        max_promotions = max(0, int(cfg.get("stage3_recall_reserve_max_promotions") or 4))
        min_score = float(cfg.get("stage3_recall_reserve_min_score") or 4.5)
        base = list(candidates)
        if len(base) <= terms_budget or protected_top_k >= terms_budget or max_promotions <= 0:
            return base, self._empty_stage3_recall_reserve_stats()

        zone = base[protected_top_k:terms_budget]
        pool = base[terms_budget:pool_end]
        options = []
        for candidate in pool:
            score, reasons = self._stage3_recall_reserve_score(candidate)
            if score >= min_score:
                options.append((score, self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9), candidate.norm(), candidate, reasons))
        options.sort(key=lambda item: (-item[0], item[1], item[2]))
        if not options:
            return base, self._empty_stage3_recall_reserve_stats(candidate_count=0)

        evictions = self._select_stage3_recall_reserve_evictions(zone, min(max_promotions, len(options), len(zone)))
        eviction_norms = {candidate.norm() for candidate in evictions}
        promoted = []
        seen = set()
        for score, _rank, _norm, candidate, reasons in options:
            if candidate.norm() in seen:
                continue
            seen.add(candidate.norm())
            candidate.sources.add("stage3_recall_reserve")
            candidate.stage3_priority = getattr(candidate, "stage3_priority", "") or "medium"
            candidate.selector_reason = candidate.selector_reason or "recall_reserve"
            candidate.score = max(float(candidate.score or 0.0), min(0.94, 0.86 + score / 30.0))
            candidate.stage3_recall_reserve_score = round(score, 4)
            candidate.stage3_recall_reserve_reasons = reasons
            promoted.append(candidate)
            if len(promoted) >= len(evictions):
                break

        promoted_norms = {candidate.norm() for candidate in promoted}
        final_top = (
            base[:protected_top_k]
            + promoted
            + [candidate for candidate in zone if candidate.norm() not in eviction_norms]
        )
        final_norms = {candidate.norm() for candidate in final_top}
        remainder = [
            candidate
            for candidate in base
            if candidate.norm() not in final_norms and candidate.norm() not in promoted_norms
        ]
        final = (final_top + remainder)[: len(base)]
        stats = {
            "stage3_recall_reserve_candidate_count": len(options),
            "stage3_recall_reserve_promoted_count": len(promoted),
            "stage3_recall_reserve_evicted_count": len(evictions),
            "stage3_recall_reserve_preview": [
                {
                    "candidate": candidate.canonical_label or candidate.label,
                    "score": getattr(candidate, "stage3_recall_reserve_score", 0.0),
                    "reasons": getattr(candidate, "stage3_recall_reserve_reasons", []),
                }
                for candidate in promoted[:8]
            ],
        }
        return final, stats

    def _empty_stage3_recall_reserve_stats(self, candidate_count=0):
        return {
            "stage3_recall_reserve_candidate_count": candidate_count,
            "stage3_recall_reserve_promoted_count": 0,
            "stage3_recall_reserve_evicted_count": 0,
            "stage3_recall_reserve_preview": [],
        }

    def _stage3_recall_reserve_score(self, candidate):
        sources = set(candidate.sources or [])
        reasons = []
        label = candidate.canonical_label or candidate.label
        norm = self._endpoint_normalize_label(label)
        tokens = norm.split()
        if not norm:
            return -10.0, ["empty"]
        if self._is_unsupported_title_fragment(candidate):
            return -8.0, ["unsupported_title_fragment"]
        if self._is_fragment_like_label(candidate) and "canonical_verified" not in sources:
            return -6.0, ["fragment_like"]

        score = 0.0
        if "canonical_verified" in sources or candidate.canonical_verification_decision in {"local_accept", "accept"}:
            score += 2.2
            reasons.append("canonical_verified")
        if "llm_window" in sources:
            score += 2.0
            reasons.append("llm_window")
        if "llm_ner" in sources:
            score += 1.2
            reasons.append("llm_ner")
        if candidate.evidence_type in {"enumeration", "long_enumeration"}:
            score += 1.0
            reasons.append("enumeration")
        elif candidate.evidence_type in {"classification", "definition", "relation_cue", "rare_token_dense"}:
            score += 1.1
            reasons.append(candidate.evidence_type)
        if candidate.profile in {"taxonomy", "biomedical", "chemical_food", "ontology_file", "foodex", "country", "numeric_definition"}:
            score += 0.6
            reasons.append("high_value_profile")
        if len(tokens) <= 3 and norm not in self._weak_labels and (candidate.evidence_type or sources.intersection({"llm_window", "llm_ner"})):
            score += 0.7
            reasons.append("atomic_label")
        if "llm_window" in sources and candidate.evidence_type in {"enumeration", "long_enumeration", "rare_token_dense", "definition"}:
            score += 0.7
            reasons.append("window_structural_support")
        if "llm_window" in sources and self._has_special_endpoint_shape(label):
            score += 1.0
            reasons.append("special_endpoint_shape")
        if self._is_rare_single_token_label(label) and candidate.evidence_type in {"rare_token_dense", "classification", "definition"}:
            score += 1.0
            reasons.append("rare_single_token")
        if self._candidate_has_relation_cue(candidate) and len(tokens) <= 4:
            score += 0.7
            reasons.append("relation_cue")
        if self._candidate_sources_are_local_only(sources):
            score -= 1.4
            reasons.append("local_only_penalty")
        if "title" in sources and not sources.intersection({"llm_window", "llm_ner", "canonical_verified"}):
            score -= 1.0
            reasons.append("title_only_penalty")
        if norm in self._weak_labels and not self._candidate_has_relation_cue(candidate):
            score -= 1.2
            reasons.append("weak_label_penalty")
        return score, reasons

    def _has_special_endpoint_shape(self, label):
        text = str(label or "")
        norm = self._endpoint_normalize_label(text)
        tokens = norm.split()
        return bool(
            re.search(r"[-/:()]", text)
            or re.search(r"\b[A-Za-z]+\\d+\\b|\\b\\d+[A-Za-z]+\\b", text)
            or re.search(r"\\.(ttl|rdf)\\b", text, re.I)
            or any(len(token) >= 12 for token in tokens)
        )

    def _select_stage3_recall_reserve_evictions(self, zone, count):
        if count <= 0:
            return []
        ranked = []
        for candidate in zone:
            sources = set(candidate.sources or [])
            rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
            badness = 0.0
            if self._is_fragment_like_label(candidate):
                badness += 4.0
            if self._is_unsupported_title_fragment(candidate):
                badness += 4.0
            if self._candidate_sources_are_local_only(sources):
                badness += 2.0
            if "canonical_verified" not in sources and candidate.canonical_verification_decision not in {"local_accept", "accept"}:
                badness += 1.0
            if not sources.intersection({"llm_window", "llm_ner", "canonical_verified", "stage3_recall_reserve"}):
                badness += 1.0
            if getattr(candidate, "stage3_priority", "") == "repair":
                badness += 0.8
            badness -= min(float(candidate.score or 0.0), 1.0)
            badness += min(rank, 999) / 1000.0
            ranked.append((badness, rank, candidate.norm(), candidate))
        ranked.sort(reverse=True, key=lambda item: item[:3])
        return [item[-1] for item in ranked[:count]]

    def _pair_evidence(self, anchor, missing):
        anchor_evidence = str(anchor.evidence or "").strip()
        missing_evidence = str(missing.evidence or "").strip()
        if anchor_evidence and anchor_evidence == missing_evidence:
            return anchor_evidence[:500]
        return (anchor_evidence[:240] + "\n" + missing_evidence[:240]).strip()

    def _llm_stage3_selector(
        self, document,
        candidates,
        windows,
        retrieved_examples,
        cfg,
        api_key,
        cache,
        batch_start,
        context_candidates=None,
    ):
        doc_id = str(document.get("record_id") or document.get("id") or "")
        prompt = self._build_stage3_selector_prompt(
            document,
            candidates,
            windows,
            retrieved_examples,
            cfg,
            batch_start,
            context_candidates=context_candidates,
        )
        key = self._endpoint_cache_key("stage3_reasoning_selector", cfg, doc_id, prompt)
        cached = cache.get(key)
        if cached is not None:
            if isinstance(cached, dict) and "response" in cached:
                return cached.get("response") or {}, "cache", 0
            return cached, "cache", 0
        data, api_calls = self._call_json_api(
            cfg=cfg,
            api_key=api_key,
            system=self.system_prompts["endpoint_selection"],
            prompt=prompt,
            max_tokens=int(cfg.get("selector_max_tokens") or 2600),
        )
        cache.set(key, {"response": data})
        return data, "api", api_calls

    def _apply_stage3_selector_response(self, candidates, response):
        selected = {}
        rejected = {}
        if not isinstance(response, dict):
            return selected, rejected
        by_id = {index: candidate for index, candidate in enumerate(candidates, start=1)}
        # Candidate IDs in the prompt may be globally offset, so also accept direct
        # rank-based lookup by matching labels when an ID is outside the local batch.
        for item in response.get("selected") or response.get("accepted") or []:
            if not isinstance(item, dict):
                continue
            item_id = self._safe_int(item.get("id"), -1)
            candidate = by_id.get(item_id)
            if candidate is None:
                label = self._clean_label(item.get("label") or item.get("candidate") or item.get("canonical_label") or "")
                candidate = next(
                    (
                        cand
                        for cand in candidates
                        if self._endpoint_normalize_label(cand.canonical_label or cand.label) == self._endpoint_normalize_label(label)
                    ),
                    None,
                )
            if candidate is None:
                continue
            priority = str(item.get("priority") or "medium").lower()
            if priority not in {"high", "medium"}:
                priority = "medium"
            candidate.selector_reason = str(item.get("reason") or "")
            candidate.confidence = self._safe_float(item.get("confidence"), candidate.confidence or 0.70)
            candidate.stage3_priority = priority
            selected[candidate.norm()] = {
                "priority": priority,
                "confidence": candidate.confidence,
                "reason": candidate.selector_reason,
            }
        for item in response.get("rejected") or response.get("rejected_preview") or []:
            if not isinstance(item, dict):
                continue
            item_id = self._safe_int(item.get("id"), -1)
            candidate = by_id.get(item_id)
            if candidate is None:
                continue
            reason = str(item.get("reason") or "")
            candidate.rejected_reason = reason
            rejected[candidate.norm()] = reason
        return selected, rejected

    def _deterministic_stage3_fallback_selection(self, candidates, cfg):
        """Conservative cache-miss fallback for the stage3 selector.

    The LLM selector remains the main Stage3 method. This fallback prevents
    no-key or cache-miss runs from degrading to raw Stage2 ordering, where title
    fragments and local-only n-grams are often over-ranked.
    """
        selected = {}
        rejected = {}
        scored = []
        for candidate in candidates:
            score, priority, reason = self._deterministic_stage3_candidate_judgment(candidate)
            norm = candidate.norm()
            if priority == "reject":
                rejected[norm] = reason
                continue
            rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
            scored.append((score, rank, norm, candidate, priority, reason))
        scored.sort(key=lambda item: (-item[0], item[1], item[2]))

        high_budget = int(cfg.get("deterministic_stage3_high_budget") or 45)
        medium_budget = int(cfg.get("deterministic_stage3_medium_budget") or 35)
        high_count = 0
        medium_count = 0
        for score, _rank, norm, _candidate, priority, reason in scored:
            if priority == "high" and high_count < high_budget:
                selected[norm] = {
                    "priority": "high",
                    "confidence": min(0.99, max(0.72, score)),
                    "reason": reason,
                }
                high_count += 1
            elif priority in {"high", "medium"} and medium_count < medium_budget:
                selected[norm] = {
                    "priority": "medium",
                    "confidence": min(0.92, max(0.55, score)),
                    "reason": reason,
                }
                medium_count += 1
        return selected, rejected

    def _deterministic_stage3_candidate_judgment(self, candidate):
        sources = set(candidate.sources or [])
        label = candidate.canonical_label or candidate.label
        norm = self._endpoint_normalize_label(label)
        tokens = norm.split()
        word_count = len(tokens)
        evidence_type = str(candidate.evidence_type or "")
        canonical = (
            "canonical_verified" in sources
            or candidate.canonical_verification_decision in {"local_accept", "accept"}
            or candidate.canonical_alignment_type in {"exact_variant", "file_extension", "underscore_space_variant"}
        )
        llm_supported = bool(sources.intersection({"llm_window", "llm_ner"}))
        structural = evidence_type in {
            "enumeration",
            "long_enumeration",
            "classification",
            "definition",
            "relation_cue",
            "rare_token_dense",
        }
        local_only = self._candidate_sources_are_local_only(sources)

        if self._is_unsupported_title_fragment(candidate):
            return 0.05, "reject", "document_title"
        if self._is_fragment_like_label(candidate) and not canonical:
            return 0.08, "reject", "overlong_ngram"
        if local_only and word_count >= 5 and not structural:
            return 0.12, "reject", "descriptive_fragment"
        if norm in self._weak_labels and not canonical and not self._candidate_has_relation_cue(candidate):
            return 0.25, "medium", "recall_reserve"

        score = float(candidate.score or candidate.confidence or 0.0)
        priority = "medium"
        reason = "recall_reserve"
        if canonical:
            score += 0.24
            reason = "canonical_variant"
        if "llm_window" in sources:
            score += 0.20
            reason = "explicit_list_item" if evidence_type in {"enumeration", "long_enumeration"} else "technical_endpoint"
        if "llm_ner" in sources:
            score += 0.12
            if reason == "recall_reserve":
                reason = "technical_endpoint"
        if structural:
            score += 0.14
            if evidence_type in {"classification", "relation_cue"}:
                reason = "classification_endpoint"
            elif evidence_type == "definition":
                reason = "definition_target"
        if candidate.profile in {
            "taxonomy",
            "biomedical",
            "chemical_food",
            "ontology_file",
            "foodex",
            "country",
            "numeric_definition",
        }:
            score += 0.08
            if reason == "recall_reserve":
                reason = "technical_endpoint"
        if word_count <= 3 and (canonical or structural or llm_supported) and norm not in self._weak_labels:
            score += 0.06
        if self._candidate_has_relation_cue(candidate) and word_count <= 4:
            score += 0.08
            if norm in self._weak_labels or word_count <= 2:
                reason = "parent_endpoint_for_list"
        if local_only:
            score -= 0.18
        if "title" in sources and not llm_supported and not canonical:
            score -= 0.25

        if score >= 0.82 and (canonical or llm_supported or structural):
            priority = "high"
        elif score >= 0.55:
            priority = "medium"
        else:
            priority = "reject"
            reason = "background_topic"
        return score, priority, reason

    def _rank_stage3_candidates(self, candidates, selected, rejected, cfg):
        ranked = []
        for candidate in candidates:
            norm = candidate.norm()
            item = selected.get(norm)
            if item:
                priority = item.get("priority") or "medium"
                confidence = self._safe_float(item.get("confidence"), candidate.confidence or candidate.score)
                candidate.selector_reason = item.get("reason") or candidate.selector_reason
            else:
                priority = "fallback"
                confidence = float(candidate.confidence or candidate.score or 0.0)
            if norm in rejected:
                candidate.rejected_reason = rejected[norm]
            candidate.stage3_priority = priority
            rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
            priority_rank = {"high": 0, "medium": 1, "fallback": 2}.get(priority, 2)
            if norm in rejected:
                priority_rank = 3
            score = float(candidate.score or 0.0)
            if priority == "high":
                score = max(score, 0.94 + min(confidence, 1.0) * 0.04)
            elif priority == "medium":
                score = max(score, 0.86 + min(confidence, 1.0) * 0.04)
            elif norm in rejected:
                score = min(score, 0.35)
            candidate.score = score
            ranked.append((priority_rank, -confidence, rank, -(candidate.score or 0.0), candidate.norm(), candidate))
        ranked.sort(key=lambda item: item[:-1])
        return [item[-1] for item in ranked]

    # ---------------------------------------------------------------------------
    # Section 9: Train-only canonical alignment
    # ---------------------------------------------------------------------------

    def _align_candidates_to_train_labels(self, candidates, bank):
        for candidate in candidates:
            canonical = bank.canonical_for(candidate.canonical_label or candidate.label)
            if canonical and canonical != candidate.canonical_label:
                candidate.canonical_label = canonical
                candidate.sources.add("train_canonical_alignment")
                candidate.profile = self._endpoint_profile_for_label(canonical)

    def _expand_with_canonical_retrieval(self, document, text, surface_candidates, canonical_bank, cfg, api_key, cache):
        doc_id = str(document.get("record_id") or document.get("id") or "")
        stats = {
            "canonical_retrieval_candidate_count": 0,
            "canonical_verified_count": 0,
            "canonical_rejected_count": 0,
            "canonical_verifier_api_calls": 0,
            "canonical_verifier_cache_hits": 0,
        }
        if not surface_candidates or not canonical_bank.records:
            return [], stats

        top_k = int(cfg.get("canonical_labels_per_surface") or 5)
        min_score = float(cfg.get("canonical_retrieval_min_score") or 0.42)
        pair_limit = int(cfg.get("canonical_candidate_limit_per_doc") or 180)
        accepted = []
        verification_pairs = []
        seen_pairs = set()

        for surface in surface_candidates:
            if len(verification_pairs) + len(accepted) >= pair_limit:
                break
            surface_label = surface.canonical_label or surface.label
            matches = canonical_bank.retrieve(surface_label, surface.profile, top_k, min_score)
            for match in matches:
                key = (surface.norm(), self._endpoint_normalize_label(match["label"]))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                stats["canonical_retrieval_candidate_count"] += 1
                local_accept, alignment_type = self._local_canonical_accept_decision(surface_label, match, cfg)
                if local_accept:
                    accepted.append(
                        self._canonical_candidate_from_match(
                            surface,
                            match,
                            decision="local_accept",
                            confidence=max(0.72, float(match["score"])),
                            alignment_type=alignment_type,
                        )
                    )
                    stats["canonical_verified_count"] += 1
                else:
                    verification_pairs.append({"surface": surface, "match": match})
                if len(verification_pairs) + len(accepted) >= pair_limit:
                    break
        self._api_progress_log(
            cfg,
            f"[{self._log_prefix(cfg)}][canonical] doc_id={doc_id} retrieval_done "
            f"retrieved={stats['canonical_retrieval_candidate_count']} "
            f"local_verified={len(accepted)} verifier_pairs={len(verification_pairs)}",
        )

        if (
            cfg.get("enable_canonical_evidence_verification", True)
            and verification_pairs
        ):
            batch_size = max(1, int(cfg.get("canonical_verification_batch_size") or 35))
            threshold = float(cfg.get("canonical_verification_accept_threshold") or 0.62)
            total_batches = (len(verification_pairs) + batch_size - 1) // batch_size
            for start in range(0, len(verification_pairs), batch_size):
                batch = verification_pairs[start : start + batch_size]
                batch_index = start // batch_size + 1
                try:
                    self._api_progress_log(
                        cfg,
                        f"[{self._log_prefix(cfg)}][canonical_verifier] doc_id={doc_id} "
                        f"batch={batch_index}/{total_batches} start pairs={len(batch)}",
                    )
                    response, source, calls = self._llm_canonical_evidence_verifier(
                        document=document,
                        text=text,
                        pairs=batch,
                        cfg=cfg,
                        api_key=api_key,
                        cache=cache,
                    )
                    stats["canonical_verifier_cache_hits"] += int(source == "cache")
                    stats["canonical_verifier_api_calls"] += calls
                    if source == "api":
                        cache.save()
                    accepted_items, rejected_count = self._apply_canonical_verifier_response(
                        batch,
                        response,
                        threshold,
                    )
                    accepted.extend(accepted_items)
                    stats["canonical_verified_count"] += len(accepted_items)
                    stats["canonical_rejected_count"] += rejected_count
                    self._api_progress_log(
                        cfg,
                        f"[{self._log_prefix(cfg)}][canonical_verifier] doc_id={doc_id} "
                        f"batch={batch_index}/{total_batches} done source={source} "
                        f"accepted={len(accepted_items)} rejected={rejected_count}",
                    )
                except (RuntimeError, ValueError, OSError) as exc:
                    stats["canonical_rejected_count"] += len(batch)
                    self._api_progress_log(
                        cfg,
                        f"[{self._log_prefix(cfg)}][canonical_verifier] doc_id={doc_id} "
                        f"batch={batch_index}/{total_batches} failed error={type(exc).__name__}",
                    )
        else:
            stats["canonical_rejected_count"] += len(verification_pairs)

        return accepted, stats

    def _local_canonical_accept_decision(self, surface_label, match, cfg=None):
        surface_norm = self._endpoint_normalize_label(surface_label)
        canonical_norm = self._endpoint_normalize_label(match["label"])
        if not surface_norm or not canonical_norm:
            return False, ""
        reasons = set(match.get("reasons") or [])
        alignment_type = self._canonical_alignment_type(surface_label, match)
        if surface_norm == canonical_norm and float(match["score"]) >= 0.82:
            return True, "exact_variant"
        if reasons.intersection({"variant_exact", "file_extension_variant", "underscore_space_variant", "punctuation_sensitive_match"}):
            if float(match["score"]) >= 0.86:
                return True, alignment_type
        if float(match["score"]) >= 0.94:
            canonical = match["label"]
            if re.search(r"\.(ttl|rdf)$", canonical, re.I):
                return True, "file_extension"
            if re.match(r"^\d{2,6}\s*-\s*", canonical):
                return (
                    re.search(r"^\d{2,6}\s*-\s*", surface_label.strip()) is not None,
                    "exact_variant",
                )
        if float(match["score"]) >= 0.96 and "canonical_head_in_surface" in reasons:
            canonical_tokens = canonical_norm.split()
            if len(canonical_tokens) >= 2 and canonical_norm not in self._weak_labels:
                return True, "remove_context"
        return False, alignment_type

    def _canonical_candidate_from_match(self, surface_candidate, match, decision, confidence, evidence="", alignment_type=""):
        canonical = self._clean_label(match["label"])
        alignment_type = alignment_type or self._canonical_alignment_type(surface_candidate.canonical_label or surface_candidate.label, match)
        base_score = max(surface_candidate.score, 0.56) + 0.10 + min(float(match["score"]), 1.0) * 0.12
        candidate = self._new_candidate(
            label=surface_candidate.label,
            canonical_label=canonical,
            evidence=(evidence or surface_candidate.evidence)[:360],
            evidence_type=surface_candidate.evidence_type or "canonical_retrieval",
            evidence_window_id=surface_candidate.evidence_window_id,
            profile=self._endpoint_profile_for_label(canonical),
            score=min(base_score, 1.0),
            confidence=confidence,
            sources=set(surface_candidate.sources) | {"train_canonical_retrieval", "canonical_verified"},
            surface_label=surface_candidate.canonical_label or surface_candidate.label,
            canonical_retrieval_score=float(match["score"]),
            canonical_verification_decision=decision,
            canonical_verification_confidence=confidence,
            canonical_verification_evidence=(evidence or surface_candidate.evidence)[:360],
            canonical_alignment_type=alignment_type,
            retrieval_reasons=match.get("reasons", []),
        )
        candidate.score = max(0.0, min(1.0, candidate.score))
        return candidate

    def _llm_canonical_evidence_verifier(self, document, text, pairs, cfg, api_key, cache):
        doc_id = str(document.get("record_id") or document.get("id") or "")
        prompt = self._build_canonical_verifier_prompt(document, text, pairs)
        key = self._endpoint_cache_key("canonical_evidence_verifier", cfg, doc_id, prompt)
        cached = cache.get(key)
        if cached is not None:
            if isinstance(cached, dict) and "response" in cached:
                return cached.get("response") or {}, "cache", 0
            return cached, "cache", 0
        data, api_calls = self._call_json_api(
            cfg=cfg,
            api_key=api_key,
            system=self.system_prompts["endpoint_label_verification"],
            prompt=prompt,
            max_tokens=int(cfg.get("canonical_verifier_max_tokens") or 3200),
        )
        cache.set(key, {"response": data})
        return data, "api", api_calls

    def _apply_canonical_verifier_response(self, pairs, response, threshold):
        accepted = []
        rejected = 0
        if not isinstance(response, dict):
            return accepted, len(pairs)
        by_id = {index: pair for index, pair in enumerate(pairs, start=1)}
        seen = set()
        for item in response.get("items") or response.get("accepted") or []:
            if not isinstance(item, dict):
                continue
            item_id = self._safe_int(item.get("id"), -1)
            pair = by_id.get(item_id)
            if pair is None:
                continue
            seen.add(item_id)
            decision = str(item.get("decision") or "").lower()
            confidence = self._safe_float(item.get("confidence"), 0.0)
            match = dict(pair["match"])
            alignment_type = str(item.get("alignment_type") or "") or self._canonical_alignment_type(
                pair["surface"].canonical_label or pair["surface"].label,
                match,
            )
            if decision != "accept" or confidence < threshold:
                rejected += 1
                continue
            if not alignment_type or alignment_type.startswith("reject"):
                rejected += 1
                continue
            canonical = self._clean_label(item.get("canonical_label") or pair["match"]["label"])
            if self._endpoint_normalize_label(canonical) != self._endpoint_normalize_label(pair["match"]["label"]):
                canonical = pair["match"]["label"]
            match["label"] = canonical
            accepted.append(
                self._canonical_candidate_from_match(
                    pair["surface"],
                    match,
                    decision="llm_accept",
                    confidence=confidence,
                    evidence=str(item.get("evidence") or pair["surface"].evidence),
                    alignment_type=alignment_type,
                )
            )
        rejected += max(0, len(pairs) - len(seen))
        return accepted, rejected

    def _clone_candidate(self, candidate):
        clone = self._new_candidate(
            label=candidate.label,
            canonical_label=candidate.canonical_label,
            evidence=candidate.evidence,
            evidence_type=candidate.evidence_type,
            evidence_window_id=candidate.evidence_window_id,
            profile=candidate.profile,
            score=candidate.score,
            confidence=candidate.confidence,
            sources=set(candidate.sources),
            selector_reason=candidate.selector_reason,
            selected=candidate.selected,
            rejected_reason=candidate.rejected_reason,
            surface_label=candidate.surface_label,
            canonical_retrieval_score=candidate.canonical_retrieval_score,
            canonical_verification_decision=candidate.canonical_verification_decision,
            canonical_verification_confidence=candidate.canonical_verification_confidence,
            canonical_verification_evidence=candidate.canonical_verification_evidence,
            canonical_alignment_type=candidate.canonical_alignment_type,
            retrieval_reasons=list(candidate.retrieval_reasons),
        )
        clone.stage2_rank = self._safe_int(getattr(candidate, "stage2_rank", 10**9), 10**9)
        clone.stage3_priority = str(getattr(candidate, "stage3_priority", ""))
        return clone

    # ---------------------------------------------------------------------------
    # Section 10: Train-only retrieval banks
    # ---------------------------------------------------------------------------

    def _new_canonical_label_bank(self, records, variant_index, token_index):
        canonical_label_bank = self._record()
        canonical_label_bank.retrieve = functools.partial(self._canonical_label_bank_retrieve, canonical_label_bank)
        canonical_label_bank.records = records
        canonical_label_bank.variant_index = variant_index
        canonical_label_bank.token_index = token_index
        return canonical_label_bank

    def _canonical_label_bank_empty(self):
        return self._new_canonical_label_bank([], {}, {})

    def _canonical_label_bank_from_rows(self, entity_rows, triple_rows):
        if entity_rows is None:
            return self._canonical_label_bank_empty()
        labels_by_norm = {}
        for doc_id, entities in self._entities_by_id(entity_rows).items():
            for label in entities:
                self._add_label_record(labels_by_norm, label, doc_id, "entity")
        if triple_rows is not None:
            for doc_id, labels in self._triple_endpoints_by_id(triple_rows).items():
                for label in labels:
                    self._add_label_record(labels_by_norm, label, doc_id, "triple_endpoint")

        records = list(labels_by_norm.values())
        variant_index = {}
        token_index = {}
        for index, record in enumerate(records):
            for variant in record["variants"]:
                variant_index.setdefault(variant, set()).add(index)
            for token in record["tokens"]:
                token_index.setdefault(token, set()).add(index)
        return self._new_canonical_label_bank(records, variant_index, token_index)

    def _canonical_label_bank_retrieve(self, canonical_label_bank, label, profile, k, min_score):
        label = self._clean_label(label)
        if not label:
            return []
        surface_norm = self._endpoint_normalize_label(label)
        surface_tokens = set(surface_norm.split())
        pool = set()
        for variant in self._label_variants(label):
            pool.update(canonical_label_bank.variant_index.get(self._endpoint_normalize_label(variant), set()))
        for token in surface_tokens:
            pool.update(canonical_label_bank.token_index.get(token, set()))
        if not pool:
            return []
        scored = []
        for index in pool:
            record = canonical_label_bank.records[index]
            score, reasons = self._score_canonical_record(label, surface_norm, surface_tokens, profile, record)
            if score >= min_score:
                scored.append(
                    {
                        "label": record["label"],
                        "score": score,
                        "profile": record["profile"],
                        "frequency": record["frequency"],
                        "source_doc_ids": record["source_doc_ids"][:5],
                        "reasons": reasons,
                    }
                )
        scored.sort(key=lambda item: (-item["score"], -item["frequency"], item["label"].lower()))
        return scored[:k]

    def _add_label_record(self, labels_by_norm, label, doc_id, source):
        label = self._clean_label(label)
        if not self._is_plausible_label(label):
            return
        norm = self._endpoint_normalize_label(label)
        if not norm:
            return
        record = labels_by_norm.get(norm)
        if record is None:
            variants = {self._endpoint_normalize_label(value) for value in self._label_variants(label) if self._endpoint_normalize_label(value)}
            tokens = set(norm.split())
            record = {
                "label": label,
                "norm": norm,
                "variants": variants,
                "tokens": tokens,
                "char_ngrams": self._char_ngrams(norm),
                "profile": self._endpoint_profile_for_label(label),
                "source_doc_ids": [],
                "sources": set(),
                "frequency": 0,
            }
            labels_by_norm[norm] = record
        record["frequency"] += 1
        record["sources"].add(source)
        if doc_id and doc_id not in record["source_doc_ids"]:
            record["source_doc_ids"].append(doc_id)

    def _score_canonical_record(self, label, surface_norm, surface_tokens, profile, record):
        reasons = []
        score = 0.0
        if surface_norm == record["norm"]:
            score += 0.72
            reasons.append("normalized_exact")
        elif surface_norm in record["variants"]:
            score += 0.66
            reasons.append("variant_exact")

        if surface_tokens and record["tokens"]:
            overlap = len(surface_tokens & record["tokens"])
            union = len(surface_tokens | record["tokens"])
            containment = overlap / max(1, min(len(surface_tokens), len(record["tokens"])))
            jaccard = overlap / max(1, union)
            score += 0.34 * containment + 0.22 * jaccard
            if containment >= 0.75:
                reasons.append("token_containment")

            surface_contains_canonical = self._phrase_contains(surface_norm, record["norm"])
            canonical_contains_surface = self._phrase_contains(record["norm"], surface_norm)
            if surface_contains_canonical and surface_norm != record["norm"]:
                score += 0.26
                reasons.append("canonical_head_in_surface")
                reasons.append("candidate_has_extra_context")
            if canonical_contains_surface and surface_norm != record["norm"]:
                score += 0.20
                reasons.append("surface_head_in_canonical")
                reasons.append("candidate_missing_context")

        if self._file_extension_variant_match(label, record["label"]):
            score += 0.28
            reasons.append("file_extension_variant")

        if self._underscore_space_variant_match(label, record["label"]):
            score += 0.16
            reasons.append("underscore_space_variant")

        if self._parenthetical_overlap(label, record["label"]):
            score += 0.14
            reasons.append("parenthetical_overlap")

        if self._compact_alnum(label) and self._compact_alnum(label) == self._compact_alnum(record["label"]):
            if surface_norm != record["norm"]:
                score += 0.55
                reasons.append("variant_exact")
            else:
                score += 0.16
            reasons.append("punctuation_sensitive_match")

        surface_chars = self._char_ngrams(surface_norm)
        if surface_chars and record["char_ngrams"]:
            dice = 2 * len(surface_chars & record["char_ngrams"]) / max(1, len(surface_chars) + len(record["char_ngrams"]))
            score += 0.18 * dice
            if dice >= 0.74:
                reasons.append("char_ngram")

        if profile and profile == record["profile"]:
            score += 0.08
            reasons.append("profile_match")
        if self._code_signature(label) and self._code_signature(label) == self._code_signature(record["label"]):
            score += 0.16
            reasons.append("code_match")
        if re.search(r"\b(efsa|foodex|eurofir|gs1)\b", label, re.I) and re.search(
            r"\b(efsa|foodex|eurofir|gs1)\b",
            record["label"],
            re.I,
        ):
            score += 0.08
            reasons.append("controlled_vocab_match")

        return min(score, 1.0), reasons

    def _compact_alnum(self, label):
        return re.sub(r"[^a-z0-9]+", "", str(label or "").lower())

    def _file_extension_variant_match(self, surface_label, canonical_label):
        canonical = str(canonical_label or "")
        if not re.search(r"\.(ttl|rdf)$", canonical, re.I):
            return False
        canonical_stem = re.sub(r"\.(ttl|rdf)$", "", canonical, flags=re.I)
        return self._endpoint_normalize_label(surface_label) == self._endpoint_normalize_label(canonical_stem)

    def _underscore_space_variant_match(self, surface_label, canonical_label):
        surface = str(surface_label or "")
        canonical = str(canonical_label or "")
        if "_" not in surface and "_" not in canonical:
            return False
        return self._endpoint_normalize_label(surface) == self._endpoint_normalize_label(canonical)

    def _parenthetical_overlap(self, surface_label, canonical_label):
        surface_parts = {
            self._endpoint_normalize_label(value)
            for value in re.findall(r"\(([^)]{2,80})\)", str(surface_label or ""))
            if self._endpoint_normalize_label(value)
        }
        canonical_parts = {
            self._endpoint_normalize_label(value)
            for value in re.findall(r"\(([^)]{2,80})\)", str(canonical_label or ""))
            if self._endpoint_normalize_label(value)
        }
        return bool(surface_parts and canonical_parts and surface_parts.intersection(canonical_parts))

    def _char_ngrams(self, norm, n=3):
        text = re.sub(r"\s+", " ", str(norm or "").strip())
        if len(text) <= n:
            return {text} if text else set()
        return {text[index : index + n] for index in range(0, len(text) - n + 1)}

    def _new_fewshot_bank(self, examples, canonical_map, idf):
        fewshot_bank = self._record()
        fewshot_bank.canonical_for = functools.partial(self._fewshot_bank_canonical_for, fewshot_bank)
        fewshot_bank.retrieve = functools.partial(self._fewshot_bank_retrieve, fewshot_bank)
        fewshot_bank.examples = examples
        fewshot_bank.canonical_map = canonical_map
        fewshot_bank.idf = idf
        fewshot_bank._vectors = [self._tfidf_vector(example["tokens"], idf) for example in examples]
        fewshot_bank._norms = [self._vector_norm(vector) for vector in fewshot_bank._vectors]
        return fewshot_bank

    def _fewshot_bank_empty(self):
        return self._new_fewshot_bank([], {}, {})

    def _fewshot_bank_from_rows(self, input_rows, entity_rows):
        if input_rows is None or entity_rows is None:
            return self._fewshot_bank_empty()
        documents = self._rows_by_id(input_rows)
        gold = self._entities_by_id(entity_rows)
        examples = []
        canonical_map = {}
        docs_for_idf = []
        for doc_id, document in documents.items():
            entities = gold.get(doc_id, [])
            for entity in entities:
                for variant in self._label_variants(entity):
                    canonical_map.setdefault(self._endpoint_normalize_label(variant), entity)
            text = f"{document.get('title', '')}\n{document.get('text', '')}"
            tokens = self._tokenize(text)
            hard_negatives = self._train_hard_negatives(document, entities)
            examples.append(
                {
                    "id": doc_id,
                    "title": document.get("title", ""),
                    "text": document.get("text", ""),
                    "snippet": self._limit_text(document.get("text", ""), 500),
                    "entities": entities,
                    "hard_negatives": hard_negatives,
                    "tokens": tokens,
                }
            )
            docs_for_idf.append(tokens)
        idf = self._build_idf(docs_for_idf)
        return self._new_fewshot_bank(examples, canonical_map, idf)

    def _fewshot_bank_canonical_for(self, fewshot_bank, label):
        for variant in self._label_variants(label):
            norm = self._endpoint_normalize_label(variant)
            if norm in fewshot_bank.canonical_map:
                return fewshot_bank.canonical_map[norm]
        return ""

    def _fewshot_bank_retrieve(self, fewshot_bank, query, k):
        if not fewshot_bank.examples or not fewshot_bank.idf:
            return []
        query_vector = self._tfidf_vector(self._tokenize(query), fewshot_bank.idf)
        query_norm = self._vector_norm(query_vector)
        scored = []
        for example, vector, norm in zip(fewshot_bank.examples, fewshot_bank._vectors, fewshot_bank._norms):
            score = self._cosine(query_vector, query_norm, vector, norm)
            scored.append((score, example))
        scored.sort(key=lambda item: -item[0])
        results = []
        for score, example in scored[:k]:
            item = {key: value for key, value in example.items() if key != "tokens"}
            item["similarity"] = round(score, 4)
            results.append(item)
        return results

    def _new_pair_bank(self, exact_pairs, profile_pair_counts, object_counts, subject_counts, object_profile_counts):
        pair_bank = self._record()
        pair_bank.score = functools.partial(self._pair_bank_score, pair_bank)
        pair_bank.exact_pairs = exact_pairs
        pair_bank.profile_pair_counts = profile_pair_counts
        pair_bank.object_counts = object_counts
        pair_bank.subject_counts = subject_counts
        pair_bank.object_profile_counts = object_profile_counts
        return pair_bank

    def _pair_bank_empty(self):
        return self._new_pair_bank(set(), {}, {}, {}, {})

    def _pair_bank_from_rows(self, triple_rows):
        if triple_rows is None:
            return self._pair_bank_empty()
        exact_pairs = set()
        profile_pair_counts = {}
        object_counts = {}
        subject_counts = {}
        object_profile_counts = {}
        for item in triple_rows:
            for triple in item.get("primitive_ontology_triples", []):
                if not isinstance(triple, (list, tuple)) or len(triple) < 3:
                    continue
                subject = self._clean_label(triple[0])
                object_label = self._clean_label(triple[2])
                subject_norm = self._endpoint_normalize_label(subject)
                object_norm = self._endpoint_normalize_label(object_label)
                if not subject_norm or not object_norm or subject_norm == object_norm:
                    continue
                exact_pairs.add(tuple(sorted((subject_norm, object_norm))))
                subject_profile = self._endpoint_profile_for_label(subject)
                object_profile = self._endpoint_profile_for_label(object_label)
                profile_key = tuple(sorted((subject_profile, object_profile)))
                profile_pair_counts[profile_key] = profile_pair_counts.get(profile_key, 0) + 1
                object_counts[object_norm] = object_counts.get(object_norm, 0) + 1
                subject_counts[subject_norm] = subject_counts.get(subject_norm, 0) + 1
                object_profile_counts[object_profile] = object_profile_counts.get(object_profile, 0) + 1
        return self._new_pair_bank(exact_pairs, profile_pair_counts, object_counts, subject_counts, object_profile_counts)

    def _pair_bank_score(self, pair_bank, anchor, missing):
        anchor_norm = self._endpoint_normalize_label(anchor.canonical_label or anchor.label)
        missing_norm = self._endpoint_normalize_label(missing.canonical_label or missing.label)
        anchor_profile = str(anchor.profile or self._endpoint_profile_for_label(anchor.canonical_label or anchor.label))
        missing_profile = str(missing.profile or self._endpoint_profile_for_label(missing.canonical_label or missing.label))
        score = 0.0
        reasons = []
        features = {}
        pair_key = tuple(sorted((anchor_norm, missing_norm)))
        if pair_key in pair_bank.exact_pairs:
            score += 4.0
            reasons.append("train_exact_pair")
            features["train_exact_pair"] = True
        profile_key = tuple(sorted((anchor_profile, missing_profile)))
        profile_count = int(pair_bank.profile_pair_counts.get(profile_key, 0))
        if profile_count:
            boost = min(1.5, math.log1p(profile_count) / 3.0)
            score += boost
            reasons.append("train_profile_pair")
            features["train_profile_pair_count"] = profile_count
        object_count = int(pair_bank.object_counts.get(missing_norm, 0))
        if object_count:
            boost = min(2.0, math.log1p(object_count) / 2.0)
            score += boost
            reasons.append("train_missing_object_role")
            features["train_missing_object_count"] = object_count
        subject_count = int(pair_bank.subject_counts.get(anchor_norm, 0))
        if subject_count:
            score += min(0.75, math.log1p(subject_count) / 5.0)
            reasons.append("train_anchor_subject_role")
            features["train_anchor_subject_count"] = subject_count
        object_profile_count = int(pair_bank.object_profile_counts.get(missing_profile, 0))
        if object_profile_count:
            score += min(0.5, math.log1p(object_profile_count) / 8.0)
            features["train_missing_object_profile_count"] = object_profile_count
        return score, reasons, features

    def _train_hard_negatives(self, document, entities):
        gold_norm = {self._endpoint_normalize_label(entity) for entity in entities}
        title = str(document.get("title") or "")
        text = self._limit_text(str(document.get("text") or ""), 2500)
        windows = self._detect_evidence_windows(str(document.get("id") or ""), title, text, {"max_evidence_windows_per_doc": 8})
        candidates = self._collect_local_candidates(str(document.get("id") or ""), title, text, windows, {"stage1_candidate_limit_per_doc": 80})
        hard = []
        for candidate in candidates:
            norm = candidate.norm()
            if norm and norm not in gold_norm and norm not in self._weak_labels:
                hard.append(candidate.canonical_label)
            if len(hard) >= 24:
                break
        return hard

    def _rows_by_id(self, rows):
        by_id = {}
        for item in rows:
            doc_id = str(item.get("id") or item.get("record_id") or "")
            by_id[doc_id] = item
        return by_id

    def _entities_by_id(self, rows):
        by_id = {}
        for item in rows:
            doc_id = str(item.get("id") or item.get("record_id") or "")
            entities = [self._clean_label(value) for value in item.get("entities", []) if self._clean_label(value)]
            by_id[doc_id] = entities
        return by_id

    def _triple_endpoints_by_id(self, rows):
        by_id = {}
        for item in rows:
            doc_id = str(item.get("id") or item.get("record_id") or "")
            labels = self._new_ordered_labels()
            for triple in item.get("primitive_ontology_triples", []):
                if isinstance(triple, (list, tuple)) and len(triple) >= 3:
                    labels.add(str(triple[0] or ""))
                    labels.add(str(triple[2] or ""))
            by_id[doc_id] = labels.items()
        return by_id

    def _tokenize(self, text):
        return [
            token.lower()
            for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_./'-]*", str(text or ""))
            if token.lower() not in self._stopwords and len(token) > 1
        ]

    def _build_idf(self, docs):
        df = {}
        for tokens in docs:
            for token in set(tokens):
                df[token] = df.get(token, 0) + 1
        n_docs = max(1, len(docs))
        return {token: math.log((1 + n_docs) / (1 + count)) + 1.0 for token, count in df.items()}

    def _tfidf_vector(self, tokens, idf):
        counts = {}
        for token in tokens:
            if token in idf:
                counts[token] = counts.get(token, 0) + 1
        total = float(sum(counts.values()) or 1.0)
        return {token: (count / total) * idf[token] for token, count in counts.items()}

    def _vector_norm(self, vector):
        return math.sqrt(sum(value * value for value in vector.values()))

    def _cosine(self, a, a_norm, b, b_norm):
        if not a_norm or not b_norm:
            return 0.0
        if len(a) > len(b):
            a, b = b, a
        dot = sum(value * b.get(key, 0.0) for key, value in a.items())
        return dot / (a_norm * b_norm)

    # ---------------------------------------------------------------------------
    # Section 11: LLM JSON client
    # ---------------------------------------------------------------------------

    def _new_endpoint_client(self, cfg: dict, api_key: str | None):
        endpoint_client = self._new_json_client(
            cfg,
            api_key=api_key,
            purpose="Endpoint discovery",
            parse_retries=int(cfg.get("json_parse_retries", 1)),
        )
        return endpoint_client

    def _call_json_api(self, cfg, api_key, system, prompt, max_tokens):
        return self._new_endpoint_client(cfg, api_key).call_json(system, prompt, max_tokens)

    def _endpoint_cache_key(self, kind, cfg, doc_id, prompt):
        payload = {
            "kind": kind,
            "prompt_version": self._prompt_version(cfg),
            "model": cfg.get("model"),
            "thinking_type": cfg.get("thinking_type"),
            "doc_id": doc_id,
            "prompt": prompt,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _label_variants(self, label):
        text = self._clean_label(label)
        if not text:
            return []
        variants = self._new_ordered_labels()
        variants.add(text)
        variants.add(text.replace("_", " "))
        variants.add(text.replace(" ", "_"))
        variants.add(re.sub(r"^\d{2,6}\s*-\s*", "", text))
        if re.search(r"\.(ttl|rdf)$", text, re.I):
            variants.add(re.sub(r"\.(ttl|rdf)$", "", text, flags=re.I).replace("_", " "))
        return variants.items()

    def _window_type_for_cue(self, cue):
        cue = str(cue or "").lower()
        if "including" in cue or "such as" in cue or "include" in cue:
            return "enumeration"
        if "classified" in cue or "categorized" in cue or "type of" in cue or "subclass" in cue:
            return "classification"
        if "known as" in cue or "referred to" in cue or "is a" in cue or "is an" in cue:
            return "definition"
        return "relation_cue"

    def _sentence_spans(self, text):
        spans = []
        start = 0
        for match in re.finditer(r"(?<=[.!?])\s+", text):
            end = match.start()
            sentence = text[start:end].strip()
            if sentence:
                spans.append((start, end, sentence))
            start = match.end()
        tail = text[start:].strip()
        if tail:
            spans.append((start, len(text), tail))
        if len(spans) <= 1:
            # Some 2026 texts intentionally remove spaces/punctuation.  Keep a few
            # chunks so local evidence still exists when sentence splitting fails.
            spans = []
            chunk_size = 900
            for chunk_start in range(0, len(text), chunk_size):
                chunk = text[chunk_start : chunk_start + chunk_size].strip()
                if chunk:
                    spans.append((chunk_start, chunk_start + len(chunk), chunk))
        return spans

    def _limit_text(self, text, limit):
        text = str(text or "")
        if len(text) <= limit:
            return text
        head = int(limit * 0.70)
        tail = limit - head
        return text[:head] + "\n...[middle truncated]...\n" + text[-tail:]

    def _infer_split(self, examples):
        for example in examples or []:
            split = example.get("split")
            if split:
                return str(split)
        return "dev"

    # ---------------------------------------------------------------------------
    # Section 12: Input documents and candidate-layer records
    # ---------------------------------------------------------------------------

    def _input_documents(self, rows: list[dict]) -> list[dict]:
        documents = []
        for row_no, item in enumerate(rows, start=1):
            record_id = str(item.get("id") or "").strip()
            if not record_id:
                raise ValueError(f"Missing id in input row {row_no}")
            documents.append(
                {
                    "record_id": record_id,
                    "title": str(item.get("title") or ""),
                    "text": str(item.get("text") or ""),
                    "context": str(item.get("context") or ""),
                }
            )
        return documents

    def _build_example(self, split: str, documents: list[dict], available_count: int) -> dict:
        return {
            "dataset_key": f"2026_entity_proxy:{split}",
            "domain": "mixed",
            "split": split,
            "documents": documents,
            "metadata": {
                "task": "2026_entity_proxy",
                "gold_labels_hidden": True,
                "available_document_count": available_count,
                "gold_files_read_by_predictor": False,
            },
        }

    def _to_candidate_layer_records(self, raw_predictions: list[dict], documents: list[dict], split: str) -> list[dict]:
        ids = [str(document["record_id"]) for document in documents]
        id_set = set(ids)
        by_doc = {record_id: [] for record_id in ids}
        seen = {record_id: set() for record_id in ids}

        for prediction in raw_predictions:
            for item in prediction.get("candidate_entities", []) or []:
                if not isinstance(item, dict):
                    continue
                doc_id = str(item.get("doc_id") or "").strip()
                if doc_id not in id_set:
                    continue
                label = str(item.get("canonical_label") or item.get("label") or "").strip()
                rank = item.get("rank")
                key = (label, rank)
                if not label or key in seen[doc_id]:
                    continue
                seen[doc_id].add(key)
                by_doc[doc_id].append(
                    {
                        "doc_id": doc_id,
                        "label": str(item.get("label") or label),
                        "canonical_label": label,
                        "rank": rank,
                        "score": item.get("score"),
                        "profile": item.get("profile"),
                        "sources": item.get("sources") or [],
                        "evidence_window_id": item.get("evidence_window_id", ""),
                        "evidence": item.get("evidence", ""),
                        "evidence_type": item.get("evidence_type", ""),
                        "evidence_strength": item.get("evidence_strength", ""),
                        "memory_only": bool(item.get("memory_only", False)),
                        "gate_decision": item.get("gate_decision", ""),
                        "gate_reasons": item.get("gate_reasons") or [],
                        "confidence": item.get("confidence"),
                        "selected": bool(item.get("selected")),
                        "selector_reason": item.get("selector_reason", ""),
                        "rejected_reason": item.get("rejected_reason", ""),
                        "stage3_priority": item.get("stage3_priority", ""),
                        "surface_label": item.get("surface_label", ""),
                        "canonical_retrieval_score": item.get("canonical_retrieval_score"),
                        "canonical_verification_decision": item.get("canonical_verification_decision", ""),
                        "canonical_verification_confidence": item.get("canonical_verification_confidence"),
                        "canonical_verification_evidence": item.get("canonical_verification_evidence", ""),
                        "canonical_alignment_type": item.get("canonical_alignment_type", ""),
                        "retrieval_reasons": item.get("retrieval_reasons") or [],
                    }
                )

        return [
            {
                "id": record_id,
                "candidates": sorted(
                    by_doc[record_id],
                    key=lambda item: (
                        int(item.get("rank") or 10**9),
                        -float(item.get("score") or 0.0),
                        str(item.get("canonical_label") or "").lower(),
                    ),
                ),
                "metadata": {
                    "task": "2026_entity_proxy",
                    "split": split,
                    "source": "predictor_candidate_entities",
                },
            }
            for record_id in ids
        ]

    def _to_candidate_pair_records(self, raw_predictions: list[dict], documents: list[dict], split: str) -> list[dict]:
        ids = [str(document["record_id"]) for document in documents]
        id_set = set(ids)
        by_doc = {record_id: [] for record_id in ids}
        seen = {record_id: set() for record_id in ids}

        for prediction in raw_predictions:
            for item in prediction.get("candidate_pairs", []) or []:
                if not isinstance(item, dict):
                    continue
                doc_id = str(item.get("doc_id") or "").strip()
                if doc_id not in id_set:
                    continue
                subject = str(item.get("subject") or "").strip()
                object_label = str(item.get("object") or "").strip()
                rank = item.get("rank")
                key = (subject, object_label, rank)
                if not subject or not object_label or key in seen[doc_id]:
                    continue
                seen[doc_id].add(key)
                by_doc[doc_id].append(
                    {
                        "doc_id": doc_id,
                        "subject": subject,
                        "object": object_label,
                        "rank": rank,
                        "score": item.get("score"),
                        "sources": item.get("sources") or [],
                        "evidence": item.get("evidence", ""),
                        "memory_ids": item.get("memory_ids") or [],
                        "features": item.get("features") or {},
                        "score_reasons": item.get("score_reasons") or [],
                    }
                )

        return [
            {
                "id": record_id,
                "candidate_pairs": sorted(
                    by_doc[record_id],
                    key=lambda item: (
                        int(item.get("rank") or 10**9),
                        -float(item.get("score") or 0.0),
                        str(item.get("subject") or "").lower(),
                        str(item.get("object") or "").lower(),
                    ),
                ),
                "metadata": {
                    "task": "2026_entity_proxy",
                    "split": split,
                    "source": "predictor_candidate_pairs",
                },
            }
            for record_id in ids
        ]

    def _to_evidence_window_records(self, raw_predictions: list[dict], documents: list[dict], split: str) -> list[dict]:
        ids = [str(document["record_id"]) for document in documents]
        id_set = set(ids)
        by_doc = {record_id: [] for record_id in ids}
        seen = {record_id: set() for record_id in ids}

        for prediction in raw_predictions:
            for item in prediction.get("evidence_windows", []) or []:
                if not isinstance(item, dict):
                    continue
                doc_id = str(item.get("doc_id") or "").strip()
                if doc_id not in id_set:
                    continue
                window_id = str(item.get("window_id") or "").strip()
                if not window_id or window_id in seen[doc_id]:
                    continue
                seen[doc_id].add(window_id)
                by_doc[doc_id].append(
                    {
                        "doc_id": doc_id,
                        "window_id": window_id,
                        "type": item.get("type"),
                        "text": item.get("text", ""),
                        "start": item.get("start"),
                        "end": item.get("end"),
                        "cue": item.get("cue"),
                        "confidence": item.get("confidence"),
                        "profile": item.get("profile"),
                    }
                )

        return [
            {
                "id": record_id,
                "evidence_windows": sorted(
                    by_doc[record_id],
                    key=lambda item: (
                        -float(item.get("confidence") or 0.0),
                        int(item.get("start") or 0),
                        str(item.get("window_id") or ""),
                    ),
                ),
                "metadata": {
                    "task": "2026_entity_proxy",
                    "split": split,
                    "source": "predictor_evidence_windows",
                },
            }
            for record_id in ids
        ]

    # =====================================================================================================================
    # Stage 2: evidence-guided directed pair proposal (evidence_guided_directed_pair_proposal.py)
    # =====================================================================================================================
    # Evidence-guided directed-pair proposal for the Full configuration.
    #
    # The component converts endpoint identifiers into a bounded set of directed
    # subject-object proposals. Rules, document evidence, train-only weak statistics,
    # and an LLM selector determine plausible directions; predicate acceptance is
    # deferred to subject-wise parent selection.
    def _load_existing_pairs_by_id(self, records: list[dict], ids: list[str] | None = None) -> dict[str, list[dict]]:
        wanted = set(ids or [])
        by_id: dict[str, list[dict]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            doc_id = str(record.get("id") or "")
            if wanted and doc_id not in wanted:
                continue
            by_id[doc_id] = [
                dict(item)
                for item in record.get("candidate_pairs") or []
                if isinstance(item, dict)
            ]
        missing = [doc_id for doc_id in ids or [] if doc_id not in by_id]
        if missing:
            raise ValueError(f"Candidate-pair records are missing {len(missing)} processed ids; first missing id: {missing[0]}")
        return by_id

    # ---------------------------------------------------------------------------
    # Section 1: LLM JSON client and cache keys
    # ---------------------------------------------------------------------------

    def _new_pair_client(self, config: dict):
        pair_client = self._new_json_client(config, purpose="Directed pair proposal")
        return pair_client

    def _pair_cache_key(self, kind: str, config: dict, doc_id: str, prompt: str) -> str:
        payload = {
            "kind": kind,
            "prompt_version": config.get("llm_pair_prompt_version"),
            "model": config.get("model"),
            "thinking_type": config.get("thinking_type"),
            "doc_id": doc_id,
            "prompt": prompt,
            "max_candidates_for_llm": config.get("max_candidates_for_llm"),
            "max_rule_pairs_for_llm": config.get("max_rule_pairs_for_llm"),
            "max_llm_pairs_per_doc": config.get("max_llm_pairs_per_doc"),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _compact_label(self, value) -> str:
        return re.sub(r"[^0-9a-z]+", "", unicodedata.normalize("NFKC", str(value or "")).lower())

    def _label_tokens(self, value) -> list[str]:
        return self._word_re.findall(self._pair_normalize_label(value))

    def _pair_label_in_text(self, label, text) -> bool:
        norm_label = self._pair_normalize_label(label)
        if not norm_label:
            return False
        norm_text = self._pair_normalize_label(text)
        if norm_label in norm_text:
            return True
        compact = self._compact_label(label)
        return bool(compact and compact in self._compact_label(text))

    def _token_suffix_match(self, child, parent) -> bool:
        child_tokens = self._label_tokens(child)
        parent_tokens = self._label_tokens(parent)
        if not child_tokens or not parent_tokens:
            return False
        if len(parent_tokens) >= len(child_tokens):
            return False
        return child_tokens[-len(parent_tokens) :] == parent_tokens

    def _token_containment(self, child, parent) -> bool:
        child_tokens = set(self._label_tokens(child))
        parent_tokens = set(self._label_tokens(parent))
        if not child_tokens or not parent_tokens:
            return False
        if len(parent_tokens) >= len(child_tokens):
            return False
        return parent_tokens.issubset(child_tokens)

    def _strip_parenthetical_state(self, label) -> str:
        text = str(label or "")
        text = re.sub(r"\s*\([^)]{1,80}\)\s*", " ", text)
        text = re.sub(r"^\s*(fresh|raw|frozen|dried|canned|jarred|prepared|milled|cultivated|wild)\s+", "", text, flags=re.I)
        return re.sub(r"\s+", " ", text).strip()

    def _is_parenthetical_or_state_variant(self, child, parent) -> bool:
        child_norm = self._pair_normalize_label(child)
        parent_norm = self._pair_normalize_label(parent)
        if not child_norm or not parent_norm or child_norm == parent_norm:
            return False
        stripped = self._pair_normalize_label(self._strip_parenthetical_state(child))
        if stripped == parent_norm:
            return True
        if child_norm.startswith(("fresh ", "raw ", "frozen ", "dried ", "canned ", "jarred ")) and child_norm.endswith(parent_norm):
            return True
        return False

    def _is_fragment_like(self, label) -> bool:
        text = str(label or "").strip()
        norm = self._pair_normalize_label(text)
        tokens = norm.split()
        if not norm:
            return True
        if len(tokens) >= 14:
            return True
        if re.search(r"\b(and|or|within|through|across|alongside|including)\b", norm) and len(tokens) >= 4:
            return True
        if any(token in {"also", "numerous", "broader", "specific", "commercial"} for token in tokens) and len(tokens) >= 4:
            return True
        if text.count(".ttl") + text.count(".rdf") >= 2:
            return True
        return False

    def _short_label_score(self, label) -> float:
        n = len(self._label_tokens(label))
        if n == 0:
            return 0.0
        if n == 1:
            return 0.35
        if n <= 3:
            return 0.25
        if n <= 5:
            return 0.10
        return -0.20

    # ---------------------------------------------------------------------------
    # Section 3: Train-only weak pair pattern bank
    # ---------------------------------------------------------------------------

    def _pair_profile_for_label(self, label) -> str:
        text = str(label or "").lower()
        norm = self._pair_normalize_label(text)
        if ".ttl" in text or ".rdf" in text:
            return "ontology_file"
        if "foodex" in text or "efsa" in text or "eurofir" in text or re.search(r"\b\d{4,}\b", text):
            return "foodex"
        if any(word in norm.split() for word in {"disease", "colitis", "protein", "cell", "immune", "gene"}):
            return "biomedical"
        if any(word in norm.split() for word in {"tomato", "fruit", "leaf", "mushroom", "milk", "fish", "meat", "grain"}):
            return "chemical_food"
        if any(word in norm.split() for word in {"country", "city", "province", "region"}):
            return "country"
        if any(word in norm.split() for word in {"genus", "species", "family"}):
            return "taxonomy"
        return "default"

    def _new_pair_pattern_bank(self) -> None:
        pair_pattern_bank = self._record()
        pair_pattern_bank.profile_pair_count = functools.partial(self._pair_pattern_bank_profile_pair_count, pair_pattern_bank)
        pair_pattern_bank.object_count = functools.partial(self._pair_pattern_bank_object_count, pair_pattern_bank)
        pair_pattern_bank.profile_pair_counts: Counter[tuple[str, str]] = Counter()
        pair_pattern_bank.object_counts: Counter[str] = Counter()
        pair_pattern_bank.total_pairs = 0
        return pair_pattern_bank

    def _pair_pattern_bank_from_rows(self, rows: list[dict]) -> Any:
        bank = self._new_pair_pattern_bank()
        for item in rows:
            triples = item.get("primitive_ontology_triples") or []
            for triple in triples:
                if isinstance(triple, dict):
                    subject = triple.get("subject") or triple.get("sub") or ""
                    object_label = triple.get("object") or triple.get("obj") or ""
                elif isinstance(triple, list) and len(triple) >= 3:
                    subject, _, object_label = triple[:3]
                else:
                    continue
                subject_norm = self._pair_normalize_label(subject)
                object_norm = self._pair_normalize_label(object_label)
                if not subject_norm or not object_norm:
                    continue
                bank.profile_pair_counts[(self._pair_profile_for_label(subject), self._pair_profile_for_label(object_label))] += 1
                bank.object_counts[object_norm] += 1
                bank.total_pairs += 1
        return bank

    def _pair_pattern_bank_profile_pair_count(self, pair_pattern_bank, subject_profile: str, object_profile: str) -> int:
        return int(pair_pattern_bank.profile_pair_counts[(subject_profile or "default", object_profile or "default")])

    def _pair_pattern_bank_object_count(self, pair_pattern_bank, label) -> int:
        return int(pair_pattern_bank.object_counts[self._pair_normalize_label(label)])

    def _inject_parent_anchors(
        self, *,
        ids: list[str],
        candidates_by_id: dict[str, list[dict]],
        inputs_by_id: dict[str, dict],
        config: dict,
    ) -> dict[str, list[dict]]:
        """Inject conservative downstream-only parent anchors and file aliases."""

        updated = {}
        for doc_id in ids:
            original = [dict(item) for item in candidates_by_id.get(doc_id, [])]
            document = inputs_by_id.get(doc_id, {})
            updated[doc_id] = self._inject_for_doc(doc_id, original, document, config)
        return updated

    def _inject_for_doc(self, doc_id: str, candidates: list[dict], document: dict, config: dict) -> list[dict]:
        text = self._document_text(document)
        title = str(document.get("title") or "")
        existing_norms = {self._pair_normalize_label(item.get("canonical_label") or item.get("label")) for item in candidates}
        existing_norms.discard("")
        next_rank = min([self._safe_int(item.get("rank"), 10**6) for item in candidates] or [1000]) - 1
        if next_rank <= -1000:
            next_rank = 0

        injected = [dict(item) for item in candidates]
        document_file_cues = bool(self._file_suffix_re.search(text))
        document_cue = bool(self._document_cue_re.search(text)) or document_file_cues
        product_service_cue = bool(self._product_service_cue_re.search(title))
        system_cue = bool(self._system_cue_re.search(title))

        if document_cue and "document" in self._configured_parent_anchors(config):
            added = self._add_anchor_candidate(
                injected,
                existing_norms,
                doc_id,
                "document",
                next_rank,
                "document_cue_or_file_suffix",
                document,
            )
            if added:
                next_rank -= 1

        if product_service_cue and "product or service" in self._configured_parent_anchors(config):
            added = self._add_anchor_candidate(
                injected,
                existing_norms,
                doc_id,
                "product or service",
                next_rank,
                "product_service_cue",
                document,
            )
            if added:
                next_rank -= 1

        if system_cue and "system" in self._configured_parent_anchors(config):
            added = self._add_anchor_candidate(
                injected,
                existing_norms,
                doc_id,
                "system",
                next_rank,
                "system_title_cue",
                document,
            )
            if added:
                next_rank -= 1

        alias_limit = self._safe_int(config.get("max_file_alias_candidates_per_doc"), 80)
        if alias_limit > 0 and (document_cue or product_service_cue):
            aliases = self._build_file_alias_candidates(doc_id, candidates, document, config)
            alias_count = 0
            for alias in aliases:
                if alias_count >= alias_limit:
                    break
                norm = self._pair_normalize_label(alias.get("canonical_label") or alias.get("label"))
                if not norm or norm in existing_norms:
                    continue
                existing_norms.add(norm)
                injected.append(alias)
                alias_count += 1

        return injected

    def _configured_parent_anchors(self, config: dict) -> set[str]:
        labels = config.get("parent_anchor_labels")
        if not isinstance(labels, list):
            labels = ["document", "product or service", "system"]
        return {self._pair_normalize_label(label) for label in labels if self._pair_normalize_label(label)}

    def _add_anchor_candidate(
        self, candidates: list[dict],
        existing_norms: set[str],
        doc_id: str,
        label: str,
        rank: int,
        trigger: str,
        document: dict,
    ) -> bool:
        norm = self._pair_normalize_label(label)
        if not norm or norm in existing_norms:
            return False
        existing_norms.add(norm)
        candidates.append(
            {
                "canonical_label": label,
                "label": label,
                "surface_label": label,
                "doc_id": doc_id,
                "rank": rank,
                "score": 0.99,
                "confidence": 0.99,
                "profile": "parent_anchor",
                "evidence": self._anchor_evidence(label, trigger, document),
                "evidence_type": "downstream_parent_anchor",
                "evidence_window_id": "",
                "sources": ["downstream_parent_anchor", f"anchor_trigger:{trigger}"],
                "anchor_type": trigger,
            }
        )
        return True

    def _build_file_alias_candidates(self, doc_id: str, candidates: list[dict], document: dict, config: dict) -> list[dict]:
        text = self._document_text(document)
        doc_has_file_suffix = bool(self._file_suffix_re.search(text))
        aliases = []
        for item in sorted(candidates, key=lambda value: (self._safe_int(value.get("rank"), 10**6), -self._safe_float(value.get("score"), 0.0))):
            label = str(item.get("canonical_label") or item.get("label") or "").strip()
            if not label:
                continue
            base = self._strip_file_suffix(label)
            if not base:
                continue
            if base != label:
                aliases.append(self._alias_candidate(doc_id, item, base, "strip_file_suffix"))
                for suffix in self._configured_file_suffixes(config):
                    aliases.append(self._alias_candidate(doc_id, item, f"{base}.{suffix}", "alternate_file_suffix"))
                continue
            if doc_has_file_suffix and self._is_aliasable_subject(label):
                for suffix in self._configured_file_suffixes(config):
                    aliases.append(self._alias_candidate(doc_id, item, f"{base}.{suffix}", "document_file_suffix_alias"))
        return aliases

    def _alias_candidate(self, doc_id: str, source: dict, label: str, alias_type: str) -> dict:
        evidence = str(source.get("evidence") or "")
        sources = list(source.get("sources") or [])
        return {
            "canonical_label": label,
            "label": label,
            "surface_label": label,
            "doc_id": doc_id,
            "rank": self._safe_int(source.get("rank"), 1000),
            "score": max(0.60, self._safe_float(source.get("score"), self._safe_float(source.get("confidence"), 0.80)) - 0.03),
            "confidence": max(0.60, self._safe_float(source.get("confidence"), self._safe_float(source.get("score"), 0.80)) - 0.03),
            "profile": str(source.get("profile") or self._pair_profile_for_label(label) or "default"),
            "evidence": evidence,
            "evidence_type": str(source.get("evidence_type") or "downstream_file_alias"),
            "evidence_window_id": str(source.get("evidence_window_id") or ""),
            "sources": sorted(set(sources + ["downstream_file_alias", f"alias_type:{alias_type}"])),
            "alias_type": alias_type,
            "alias_source_label": str(source.get("canonical_label") or source.get("label") or ""),
        }

    def _configured_file_suffixes(self, config: dict) -> list[str]:
        suffixes = config.get("file_alias_suffixes")
        if not isinstance(suffixes, list):
            suffixes = ["ttl", "rdf"]
        clean = []
        for suffix in suffixes:
            suffix = str(suffix or "").lower().lstrip(".")
            if suffix in {"ttl", "rdf"} and suffix not in clean:
                clean.append(suffix)
        return clean or ["ttl", "rdf"]

    def _strip_file_suffix(self, label: str) -> str:
        text = re.sub(r"\s*\.(ttl|rdf)\b\s*$", "", str(label or "").strip(), flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", text.replace("_", " ")).strip()

    def _is_aliasable_subject(self, label: str) -> bool:
        tokens = self._label_tokens(label)
        if not tokens:
            return False
        if len(tokens) > 8:
            return False
        if self._pair_normalize_label(label) in {"document", "product or service", "system"}:
            return False
        return True

    def _anchor_evidence(self, label: str, trigger: str, document: dict) -> str:
        title = str(document.get("title") or "").strip()
        return f"Downstream parent anchor '{label}' injected by {trigger}. Title: {title}"[:500]

    def _build_pair_records(
        self, *,
        ids: list[str],
        candidates_by_id: dict[str, list[dict]],
        windows_by_id: dict[str, list[dict]],
        inputs_by_id: dict[str, dict],
        existing_pairs_by_id: dict[str, list[dict]] | None,
        train_bank: Any,
        config: dict,
        split: str = "dev",
        progress_callback: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        records = []
        total_docs = len(ids)
        for index, doc_id in enumerate(ids, start=1):
            record = self._build_doc_pairs(
                doc_id=doc_id,
                candidates=candidates_by_id.get(doc_id, []),
                windows=windows_by_id.get(doc_id, []),
                document=inputs_by_id.get(doc_id, {}),
                existing_pairs=(existing_pairs_by_id or {}).get(doc_id, []),
                train_bank=train_bank,
                config=config,
            )
            records.append(record)
            if progress_callback is not None:
                progress_callback(
                    {
                        "phase": "rule",
                        "index": index,
                        "total": total_docs,
                        "doc_id": doc_id,
                        "pair_count": len(record.get("pairs") or []),
                    }
                )

        return self._augment_pairs_with_llm(
            records=records,
            candidates_by_id=candidates_by_id,
            windows_by_id=windows_by_id,
            inputs_by_id=inputs_by_id,
            config=config,
            split=split,
            progress_callback=progress_callback,
        )

    def _build_doc_pairs(
        self, *,
        doc_id: str,
        candidates: list[dict],
        windows: list[dict],
        document: dict,
        existing_pairs: list[dict],
        train_bank: Any,
        config: dict,
    ) -> dict:
        candidates = self._prepare_candidates(candidates)
        builder = self._new_pair_accumulator(doc_id, candidates, train_bank, config)
        builder.add_lexical_pairs()
        builder.add_parenthetical_pairs()
        builder.add_window_pairs(windows, document)
        builder.add_downstream_anchor_pairs(document)
        builder.add_semantic_type_anchor_pairs(document)
        builder.add_dynamic_doc_type_anchor_pairs(document)
        builder.add_self_alias_reserve_pairs(document)
        builder.add_existing_pair_diagnostics(existing_pairs)
        builder.add_reverse_reserve_pairs()
        pairs = builder.finalize()
        return {
            "id": doc_id,
            "pair_count": len(pairs),
            "pairs": pairs,
            "metadata": {
                "task": "2026_entity_proxy",
                "source": str(config.get("method") or "evidence_guided_directed_pair_proposal"),
                "candidate_top_k": int(config.get("top_k_candidates") or 100),
                "dynamic_doc_type_anchors": builder.dynamic_anchor_events[:12],
            },
        }

    def _new_pair_accumulator(self, doc_id: str, candidates: list[dict], train_bank: Any, config: dict) -> None:
        pair_accumulator = self._record()
        pair_accumulator.add_pair = functools.partial(self._pair_accumulator_add_pair, pair_accumulator)
        pair_accumulator.add_train_features = functools.partial(self._pair_accumulator_add_train_features, pair_accumulator)
        pair_accumulator.add_lexical_pairs = functools.partial(self._pair_accumulator_add_lexical_pairs, pair_accumulator)
        pair_accumulator.add_parenthetical_pairs = functools.partial(self._pair_accumulator_add_parenthetical_pairs, pair_accumulator)
        pair_accumulator.add_window_pairs = functools.partial(self._pair_accumulator_add_window_pairs, pair_accumulator)
        pair_accumulator.add_same_window_parent_expansion = functools.partial(self._pair_accumulator_add_same_window_parent_expansion, pair_accumulator)
        pair_accumulator.add_explicit_cue_pairs = functools.partial(self._pair_accumulator_add_explicit_cue_pairs, pair_accumulator)
        pair_accumulator.add_title_pairs = functools.partial(self._pair_accumulator_add_title_pairs, pair_accumulator)
        pair_accumulator.add_downstream_anchor_pairs = functools.partial(self._pair_accumulator_add_downstream_anchor_pairs, pair_accumulator)
        pair_accumulator.add_semantic_type_anchor_pairs = functools.partial(self._pair_accumulator_add_semantic_type_anchor_pairs, pair_accumulator)
        pair_accumulator.semantic_type_anchors = functools.partial(self._pair_accumulator_semantic_type_anchors, pair_accumulator)
        pair_accumulator.add_dynamic_doc_type_anchor_pairs = functools.partial(self._pair_accumulator_add_dynamic_doc_type_anchor_pairs, pair_accumulator)
        pair_accumulator.dynamic_doc_type_anchors = functools.partial(self._pair_accumulator_dynamic_doc_type_anchors, pair_accumulator)
        pair_accumulator.add_self_alias_reserve_pairs = functools.partial(self._pair_accumulator_add_self_alias_reserve_pairs, pair_accumulator)
        pair_accumulator.add_reverse_reserve_pairs = functools.partial(self._pair_accumulator_add_reverse_reserve_pairs, pair_accumulator)
        pair_accumulator.add_existing_pair_diagnostics = functools.partial(self._pair_accumulator_add_existing_pair_diagnostics, pair_accumulator)
        pair_accumulator.finalize = functools.partial(self._pair_accumulator_finalize, pair_accumulator)
        pair_accumulator.apply_rule_retention_boosts = functools.partial(self._pair_accumulator_apply_rule_retention_boosts, pair_accumulator)
        pair_accumulator.doc_id = doc_id
        pair_accumulator.candidates = candidates
        pair_accumulator.train_bank = train_bank
        pair_accumulator.config = config
        pair_accumulator.by_norm = {candidate["norm"]: candidate for candidate in candidates}
        pair_accumulator.pairs: dict[tuple[str, str], dict] = {}
        pair_accumulator.dynamic_anchor_events: list[dict] = []
        return pair_accumulator

    def _pair_accumulator_add_pair(
        self, pair_accumulator, subject: dict,
        object_candidate: dict,
        source: str,
        evidence: str,
        features: dict | None = None,
        *,
        allow_self: bool = False,
    ) -> None:
        if subject["norm"] == object_candidate["norm"] and not allow_self:
            return
        key = (subject["norm"], object_candidate["norm"])
        pair = pair_accumulator.pairs.get(key)
        if pair is None:
            pair = {
                "doc_id": pair_accumulator.doc_id,
                "subject": subject["canonical_label"],
                "object": object_candidate["canonical_label"],
                "subject_rank": subject["rank"],
                "object_rank": object_candidate["rank"],
                "subject_score": subject["candidate_score"],
                "object_score": object_candidate["candidate_score"],
                "subject_profile": subject["profile"],
                "object_profile": object_candidate["profile"],
                "score": 0.0,
                "evidence": evidence[:500],
                "features": {},
                "sources": [],
            }
            pair_accumulator.pairs[key] = pair
        if source not in pair["sources"]:
            pair["sources"].append(source)
        if evidence and len(str(evidence)) > len(str(pair.get("evidence") or "")):
            pair["evidence"] = evidence[:500]
        for name, value in (features or {}).items():
            if value:
                pair["features"][name] = True
        pair_accumulator.add_train_features(pair, subject, object_candidate)

    def _pair_accumulator_add_train_features(self, pair_accumulator, pair: dict, subject: dict, object_candidate: dict) -> None:
        count = pair_accumulator.train_bank.profile_pair_count(subject["profile"], object_candidate["profile"])
        min_count = int(pair_accumulator.config.get("train_profile_pair_min_count") or 20)
        if count >= min_count:
            pair["features"]["train_pattern"] = True
            pair["train_profile_pair_count"] = count
        object_count = pair_accumulator.train_bank.object_count(object_candidate["canonical_label"])
        if object_count:
            pair["train_object_count"] = object_count

    def _pair_accumulator_add_lexical_pairs(self, pair_accumulator) -> None:
        for subject in pair_accumulator.candidates:
            for object_candidate in pair_accumulator.candidates:
                if subject is object_candidate:
                    continue
                if self._token_suffix_match(subject["canonical_label"], object_candidate["canonical_label"]):
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "lexical_head",
                        subject["evidence"] or object_candidate["evidence"],
                        {"lexical_head": True},
                    )
                elif len(self._label_tokens(object_candidate["canonical_label"])) >= 2 and self._token_containment(subject["canonical_label"], object_candidate["canonical_label"]):
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "lexical_containment",
                        subject["evidence"] or object_candidate["evidence"],
                        {"lexical_head": True, "token_containment": True},
                    )

    def _pair_accumulator_add_parenthetical_pairs(self, pair_accumulator) -> None:
        for subject in pair_accumulator.candidates:
            for object_candidate in pair_accumulator.candidates:
                if subject is object_candidate:
                    continue
                if self._is_parenthetical_or_state_variant(subject["canonical_label"], object_candidate["canonical_label"]):
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "parenthetical_variant",
                        subject["evidence"] or object_candidate["evidence"],
                        {"parenthetical_variant": True},
                    )

    def _pair_accumulator_add_window_pairs(self, pair_accumulator, windows: list[dict], document: dict) -> None:
        window_limit = int(pair_accumulator.config.get("max_candidates_per_window") or 28)
        for window in windows:
            text = str(window.get("text") or "")
            if not text:
                continue
            window_type = str(window.get("type") or "")
            candidates = self._candidates_for_window(pair_accumulator.candidates, window, text)[:window_limit]
            if len(candidates) < 2:
                continue
            evidence = text
            relation_cue = self._has_relation_cue(text)
            enumeration = window_type in {"enumeration", "long_enumeration", "classification"}
            if window_type in self._relation_window_types:
                for subject, object_candidate in self._directed_window_pairs(candidates, text):
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "same_window",
                        evidence,
                        {
                            "same_window": True,
                            "relation_cue": relation_cue,
                            "enumeration": enumeration,
                            "definition_or_classification": window_type in {"definition", "classification", "relation_cue"},
                        },
                    )
                pair_accumulator.add_same_window_parent_expansion(candidates, text, evidence, window_type)
            pair_accumulator.add_explicit_cue_pairs(candidates, text, evidence, window_type)
        pair_accumulator.add_title_pairs(document)

    def _pair_accumulator_add_same_window_parent_expansion(self, pair_accumulator, candidates: list[dict], text: str, evidence: str, window_type: str) -> None:
        if window_type not in {"classification", "enumeration", "long_enumeration", "relation_cue"} and not self._has_relation_cue(text):
            return
        parent_candidates = [
            candidate
            for candidate in candidates
            if self._is_parent_like_candidate(candidate, text)
            and candidate["rank"] <= self._safe_int(pair_accumulator.config.get("same_window_parent_expansion_max_object_rank"), 90)
        ]
        if not parent_candidates:
            return
        subject_limit = self._safe_int(pair_accumulator.config.get("same_window_parent_expansion_max_subjects_per_parent"), 24)
        for object_candidate in parent_candidates:
            subjects = [
                candidate
                for candidate in candidates
                if candidate["norm"] != object_candidate["norm"]
                and candidate["rank"] <= self._safe_int(pair_accumulator.config.get("same_window_parent_expansion_max_subject_rank"), 100)
                and self._is_dynamic_anchor_subject(candidate, object_candidate, pair_accumulator.config)
            ]
            subjects = sorted(subjects, key=lambda item: (item["rank"], -item["candidate_score"]))[:subject_limit]
            for subject in subjects:
                pair_accumulator.add_pair(
                    subject,
                    object_candidate,
                    "same_window_parent_expansion",
                    evidence,
                    {
                        "same_window": True,
                        "same_window_parent_expansion": True,
                        "relation_cue": self._has_relation_cue(text),
                        "enumeration": window_type in {"classification", "enumeration", "long_enumeration"},
                        "definition_or_classification": window_type in {"classification", "relation_cue"},
                    },
                )

    def _pair_accumulator_add_explicit_cue_pairs(self, pair_accumulator, candidates: list[dict], text: str, evidence: str, window_type: str) -> None:
        norm_text = " " + self._pair_normalize_label(text) + " "
        spans = self._candidate_positions(candidates, text)
        if not spans:
            return
        for cue in self._parent_after_cues:
            idx = norm_text.find(cue)
            if idx < 0:
                continue
            for subject, subject_pos in spans:
                if subject_pos >= idx:
                    continue
                for object_candidate, object_pos in spans:
                    if object_pos <= idx or subject["norm"] == object_candidate["norm"]:
                        continue
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "explicit_parent_after_cue",
                        evidence,
                        {"relation_cue": True, "same_window": True, "definition_or_classification": True},
                    )
        for cue in self._parent_before_cues:
            idx = norm_text.find(cue)
            if idx < 0:
                continue
            for object_candidate, object_pos in spans:
                if object_pos >= idx:
                    continue
                for subject, subject_pos in spans:
                    if subject_pos <= idx or subject["norm"] == object_candidate["norm"]:
                        continue
                    pair_accumulator.add_pair(
                        subject,
                        object_candidate,
                        "explicit_parent_before_cue",
                        evidence,
                        {"relation_cue": True, "same_window": True, "enumeration": True},
                    )

    def _pair_accumulator_add_title_pairs(self, pair_accumulator, document: dict) -> None:
        title = str(document.get("title") or "")
        if not title:
            return
        title_candidates = [candidate for candidate in pair_accumulator.candidates if self._pair_label_in_text(candidate["canonical_label"], title)]
        if len(title_candidates) < 2:
            return
        for subject, object_candidate in self._directed_window_pairs(title_candidates, title):
            pair_accumulator.add_pair(
                subject,
                object_candidate,
                "title_cooccurrence",
                title,
                {"same_window": True},
            )

    def _pair_accumulator_add_downstream_anchor_pairs(self, pair_accumulator, document: dict) -> None:
        anchors = [
            candidate
            for candidate in pair_accumulator.candidates
            if self._downstream_parent_anchor_source in set(candidate.get("sources") or [])
        ]
        if not anchors:
            return
        subject_limit = self._safe_int(pair_accumulator.config.get("parent_anchor_max_subjects_per_doc"), 120)
        subjects = [
            candidate
            for candidate in pair_accumulator.candidates
            if self._downstream_parent_anchor_source not in set(candidate.get("sources") or [])
            and not self._is_fragment_like(candidate["canonical_label"])
        ]
        subjects = sorted(subjects, key=lambda item: (item["rank"], -item["candidate_score"]))[:subject_limit]
        evidence = str(document.get("title") or document.get("text") or "")
        for anchor in anchors:
            for subject in subjects:
                if subject["norm"] == anchor["norm"]:
                    continue
                features = {
                    "downstream_parent_anchor": True,
                    "file_alias_subject": self._downstream_file_alias_source in set(subject.get("sources") or []),
                }
                pair_accumulator.add_pair(subject, anchor, "downstream_parent_anchor", evidence or anchor.get("evidence") or "", features)

    def _pair_accumulator_add_semantic_type_anchor_pairs(self, pair_accumulator, document: dict) -> None:
        anchors = pair_accumulator.semantic_type_anchors(document)
        if not anchors:
            return
        subject_limit = self._safe_int(pair_accumulator.config.get("semantic_type_anchor_max_subjects_per_anchor"), 70)
        max_subject_rank = self._safe_int(pair_accumulator.config.get("semantic_type_anchor_max_subject_rank"), 90)
        evidence = str(document.get("title") or document.get("text") or "")
        for anchor in anchors:
            subjects = [
                candidate
                for candidate in pair_accumulator.candidates
                if candidate["norm"] != anchor["norm"]
                and candidate["rank"] <= max_subject_rank
                and self._downstream_parent_anchor_source not in set(candidate.get("sources") or [])
                and self._downstream_file_alias_source not in set(candidate.get("sources") or [])
                and not self._is_fragment_like(candidate["canonical_label"])
            ]
            subjects = sorted(subjects, key=lambda item: (item["rank"], -item["candidate_score"]))[:subject_limit]
            for subject in subjects:
                pair_accumulator.add_pair(
                    subject,
                    anchor,
                    "semantic_type_anchor",
                    evidence or anchor.get("evidence") or "",
                    {"semantic_type_anchor": True},
                )

    def _pair_accumulator_semantic_type_anchors(self, pair_accumulator, document: dict) -> list[dict]:
        configured = self._configured_semantic_type_anchor_labels(pair_accumulator.config)
        max_anchor_rank = self._safe_int(pair_accumulator.config.get("semantic_type_anchor_max_anchor_rank"), 80)
        max_anchor_count = self._safe_int(pair_accumulator.config.get("semantic_type_anchor_max_anchors_per_doc"), 8)
        require_text_cue = bool(pair_accumulator.config.get("semantic_type_anchor_require_text_cue", True))
        doc_text = " ".join(str(document.get(key) or "") for key in ("title", "text", "context"))
        anchors = []
        for candidate in pair_accumulator.candidates:
            if candidate["rank"] > max_anchor_rank:
                continue
            if self._is_fragment_like(candidate["canonical_label"]):
                continue
            sources = set(candidate.get("sources") or [])
            if self._downstream_parent_anchor_source in sources or self._downstream_file_alias_source in sources:
                continue
            if candidate["norm"] not in configured:
                continue
            if require_text_cue and not (
                self._pair_label_in_text(candidate["canonical_label"], doc_text) or self._pair_label_in_text(candidate["canonical_label"], candidate.get("evidence"))
            ):
                continue
            anchors.append(candidate)
            if len(anchors) >= max_anchor_count:
                break
        return sorted(anchors, key=lambda item: (item["rank"], -item["candidate_score"]))

    def _pair_accumulator_add_dynamic_doc_type_anchor_pairs(self, pair_accumulator, document: dict) -> None:
        anchors = pair_accumulator.dynamic_doc_type_anchors(document)
        if not anchors:
            return
        max_subjects = self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_max_subjects_per_anchor"), 40)
        max_pairs = self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_max_pairs_per_doc"), 120)
        evidence = self._document_text(document)
        added = 0
        for anchor in anchors:
            subjects = [
                candidate
                for candidate in pair_accumulator.candidates
                if self._is_dynamic_anchor_subject(candidate, anchor, pair_accumulator.config)
            ]
            subjects = sorted(subjects, key=lambda item: (item["rank"], -item["candidate_score"]))[:max_subjects]
            subject_count = 0
            for subject in subjects:
                if added >= max_pairs:
                    break
                features = {
                    "dynamic_doc_type_anchor": True,
                    "topic_parent_propagation": anchor.get("dynamic_topic_parent", False),
                }
                pair_accumulator.add_pair(
                    subject,
                    anchor,
                    self._dynamic_doc_type_anchor_source,
                    evidence or anchor.get("evidence") or subject.get("evidence") or "",
                    features,
                )
                added += 1
                subject_count += 1
            if subject_count:
                pair_accumulator.dynamic_anchor_events.append(
                    {
                        "doc_id": pair_accumulator.doc_id,
                        "title": str(document.get("title") or "")[:160],
                        "anchor": anchor["canonical_label"],
                        "anchor_rank": anchor["rank"],
                        "anchor_score": anchor.get("dynamic_anchor_score"),
                        "subject_count": subject_count,
                    }
                )
            if added >= max_pairs:
                break

    def _pair_accumulator_dynamic_doc_type_anchors(self, pair_accumulator, document: dict) -> list[dict]:
        max_anchor_rank = self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_max_anchor_rank"), 70)
        min_score = self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_min_score"), 8)
        max_anchors = self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_max_anchors_per_doc"), 4)
        candidates = []
        for candidate in pair_accumulator.candidates:
            if candidate["rank"] > max_anchor_rank:
                continue
            score = self._dynamic_anchor_score(candidate, document)
            if not self._is_dynamic_anchor_candidate(candidate, document, pair_accumulator.config, score):
                continue
            item = dict(candidate)
            item["dynamic_anchor_score"] = score
            item["dynamic_topic_parent"] = score >= min_score and (
                self._pair_label_in_text(candidate["canonical_label"], self._document_text(document))
                or self._pair_label_in_text(candidate["canonical_label"], candidate.get("evidence"))
            )
            subject_count = sum(
                1
                for subject in pair_accumulator.candidates
                if self._is_dynamic_anchor_subject(subject, item, pair_accumulator.config)
            )
            if subject_count < self._safe_int(pair_accumulator.config.get("dynamic_type_anchor_min_subjects"), 2):
                continue
            item["dynamic_subject_count_estimate"] = subject_count
            candidates.append(item)
        return sorted(
            candidates,
            key=lambda item: (
                -self._safe_float(item.get("dynamic_anchor_score"), 0.0),
                -self._safe_int(item.get("dynamic_subject_count_estimate"), 0),
                item["rank"],
                item["canonical_label"].lower(),
            ),
        )[:max_anchors]

    def _pair_accumulator_add_self_alias_reserve_pairs(self, pair_accumulator, document: dict) -> None:
        limit = self._safe_int(pair_accumulator.config.get("max_self_alias_reserve_pairs_per_doc"), 60)
        max_rank = self._safe_int(pair_accumulator.config.get("self_alias_reserve_max_rank"), 80)
        if limit <= 0:
            return
        evidence = str(document.get("title") or document.get("text") or "")
        added = 0
        for candidate in sorted(pair_accumulator.candidates, key=lambda item: (item["rank"], -item["candidate_score"])):
            if added >= limit:
                break
            if candidate["rank"] > max_rank:
                continue
            sources = set(candidate.get("sources") or [])
            if self._downstream_parent_anchor_source in sources or self._downstream_file_alias_source in sources:
                continue
            if self._is_fragment_like(candidate["canonical_label"]):
                continue
            pair_accumulator.add_pair(
                candidate,
                candidate,
                "self_alias_reserve",
                candidate.get("evidence") or evidence,
                {"self_alias_reserve": True},
                allow_self=True,
            )
            added += 1

    def _pair_accumulator_add_reverse_reserve_pairs(self, pair_accumulator) -> None:
        limit = self._safe_int(pair_accumulator.config.get("max_reverse_reserve_pairs_per_doc"), 60)
        if limit <= 0:
            return
        candidates = []
        for pair in pair_accumulator.pairs.values():
            if self._should_skip_reverse_reserve(pair):
                continue
            subject = pair_accumulator.by_norm.get(self._pair_normalize_label(pair.get("subject")))
            object_candidate = pair_accumulator.by_norm.get(self._pair_normalize_label(pair.get("object")))
            if subject is None or object_candidate is None:
                continue
            if subject["norm"] == object_candidate["norm"]:
                continue
            reverse_key = (object_candidate["norm"], subject["norm"])
            if reverse_key in pair_accumulator.pairs:
                continue
            candidates.append((self._reverse_reserve_priority(pair), pair, subject, object_candidate))
        for _priority, pair, subject, object_candidate in sorted(candidates, key=lambda item: item[0])[:limit]:
            pair_accumulator.add_pair(
                object_candidate,
                subject,
                "reverse_reserve",
                str(pair.get("evidence") or ""),
                {"reverse_reserve": True},
            )

    def _pair_accumulator_add_existing_pair_diagnostics(self, pair_accumulator, existing_pairs: list[dict]) -> None:
        for item in existing_pairs:
            subject_norm = self._pair_normalize_label(item.get("subject"))
            object_norm = self._pair_normalize_label(item.get("object"))
            subject = pair_accumulator.by_norm.get(subject_norm)
            object_candidate = pair_accumulator.by_norm.get(object_norm)
            if subject is None or object_candidate is None:
                continue
            pair_accumulator.add_pair(
                subject,
                object_candidate,
                "candidate_layer_pair_diagnostic",
                str(item.get("evidence") or ""),
                {"candidate_layer_pair_diagnostic": True},
            )

    def _pair_accumulator_finalize(self, pair_accumulator) -> list[dict]:
        pair_accumulator.apply_rule_retention_boosts()
        for pair in pair_accumulator.pairs.values():
            pair["score"] = round(self._score_pair(pair, pair_accumulator.config), 4)
            pair["features"] = {key: bool(value) for key, value in sorted(pair["features"].items())}
            pair["sources"] = sorted(pair["sources"])
        max_pairs = int(pair_accumulator.config.get("max_pairs_per_doc") or 220)
        pairs = sorted(
            pair_accumulator.pairs.values(),
            key=lambda item: (
                -self._safe_float(item.get("score"), 0.0),
                self._safe_int(item.get("subject_rank"), 10**9) + self._safe_int(item.get("object_rank"), 10**9),
                str(item.get("subject") or "").lower(),
                str(item.get("object") or "").lower(),
            ),
        )
        if max_pairs > 0:
            pairs = pairs[:max_pairs]
        for rank, pair in enumerate(pairs, start=1):
            pair["rank"] = rank
        return pairs

    def _pair_accumulator_apply_rule_retention_boosts(self, pair_accumulator) -> None:
        for pair in pair_accumulator.pairs.values():
            if self._should_rule_retention_boost(pair, pair_accumulator.config):
                pair["features"]["rule_retention_boost"] = True

    def _prepare_candidates(self, candidates: list[dict]) -> list[dict]:
        prepared = []
        seen = set()
        for index, item in enumerate(candidates, start=1):
            label = str(item.get("canonical_label") or item.get("label") or "").strip()
            norm = self._pair_normalize_label(label)
            if not norm or norm in seen:
                continue
            if self._is_local_list_fragment_candidate(item, label):
                continue
            seen.add(norm)
            rank = self._safe_int(item.get("rank"), index)
            profile = str(item.get("profile") or self._pair_profile_for_label(label) or "default")
            prepared.append(
                {
                    "canonical_label": label,
                    "surface_label": str(item.get("surface_label") or item.get("label") or label),
                    "norm": norm,
                    "rank": rank,
                    "candidate_score": self._safe_float(item.get("score"), self._safe_float(item.get("confidence"), 0.0)),
                    "profile": profile,
                    "evidence": str(item.get("evidence") or ""),
                    "evidence_window_id": str(item.get("evidence_window_id") or ""),
                    "evidence_type": str(item.get("evidence_type") or ""),
                    "sources": list(item.get("sources") or []),
                }
            )
        return sorted(prepared, key=lambda item: (item["rank"], -item["candidate_score"], item["canonical_label"].lower()))

    def _candidates_for_window(self, candidates: list[dict], window: dict, text: str) -> list[dict]:
        window_id = str(window.get("window_id") or "")
        selected = []
        for candidate in candidates:
            if candidate.get("evidence_window_id") == window_id or self._pair_label_in_text(candidate["canonical_label"], text):
                selected.append(candidate)
        return sorted(selected, key=lambda item: (item["rank"], -item["candidate_score"]))

    def _document_text(self, document: dict) -> str:
        return " ".join(
            str(document.get(key) or "")
            for key in ("title", "text", "context")
            if str(document.get(key) or "").strip()
        )

    def _dynamic_anchor_score(self, candidate: dict, document: dict) -> int:
        label = candidate["canonical_label"]
        norm = candidate["norm"]
        tokens = self._label_tokens(label)
        sources = set(candidate.get("sources") or [])
        title = str(document.get("title") or "")
        text = self._document_text(document)
        score = 0
        if candidate["rank"] <= 30:
            score += 2
        elif candidate["rank"] <= 60:
            score += 1
        if self._safe_float(candidate.get("candidate_score"), 0.0) >= 0.9:
            score += 1
        if self._label_or_simple_plural_in_text(label, title):
            score += 3
        if self._label_or_simple_plural_in_text(label, text):
            score += 2
        if self._label_or_simple_plural_in_text(label, candidate.get("evidence")):
            score += 1
        if sources & self._anchor_support_sources:
            score += 1
        if 1 <= len(tokens) <= 6:
            score += 1
        if self._parent_like_token_count(norm):
            score += 2
        if len(tokens) == 1 and norm in self._overgeneral_singleton_anchors:
            score -= 5
        if set(tokens) & self._dynamic_anchor_specificity_penalty_tokens:
            score -= 2
        return score

    def _is_dynamic_anchor_candidate(self, candidate: dict, document: dict, config: dict, score: int | None = None) -> bool:
        if not candidate.get("norm") or self._is_fragment_like(candidate["canonical_label"]):
            return False
        sources = set(candidate.get("sources") or [])
        if self._downstream_parent_anchor_source in sources or self._downstream_file_alias_source in sources:
            return False
        tokens = self._label_tokens(candidate["canonical_label"])
        if not tokens or len(tokens) > self._safe_int(config.get("dynamic_type_anchor_max_token_count"), 7):
            return False
        if len(tokens) == 1 and candidate["norm"] in self._overgeneral_singleton_anchors:
            return False
        text = self._document_text(document)
        has_text_cue = self._label_or_simple_plural_in_text(candidate["canonical_label"], text) or self._label_or_simple_plural_in_text(
            candidate["canonical_label"], candidate.get("evidence")
        )
        has_support_source = bool(sources & self._anchor_support_sources)
        if not (has_text_cue or has_support_source):
            return False
        observed_score = self._dynamic_anchor_score(candidate, document) if score is None else score
        return observed_score >= self._safe_int(config.get("dynamic_type_anchor_min_score"), 8)

    def _is_dynamic_anchor_subject(self, subject: dict, anchor: dict, config: dict) -> bool:
        if subject["norm"] == anchor["norm"]:
            return False
        if subject["rank"] > self._safe_int(config.get("dynamic_type_anchor_max_subject_rank"), 90):
            return False
        sources = set(subject.get("sources") or [])
        if self._downstream_parent_anchor_source in sources or self._downstream_file_alias_source in sources:
            return False
        if self._is_fragment_like(subject["canonical_label"]):
            return False
        subject_tokens = self._label_tokens(subject["canonical_label"])
        anchor_tokens = self._label_tokens(anchor["canonical_label"])  # noqa: F841
        if not subject_tokens or len(subject_tokens) > self._safe_int(config.get("dynamic_type_anchor_max_subject_tokens"), 12):
            return False
        has_lexical_support = (
            self._token_suffix_match(subject["canonical_label"], anchor["canonical_label"])
            or self._token_containment(subject["canonical_label"], anchor["canonical_label"])
            or self._is_parenthetical_or_state_variant(subject["canonical_label"], anchor["canonical_label"])
        )
        if self._parent_like_token_count(anchor["norm"]):
            return True
        if not has_lexical_support:
            return False
        return True

    def _is_parent_like_candidate(self, candidate: dict, text: str) -> bool:
        if not candidate.get("norm") or self._is_fragment_like(candidate["canonical_label"]):
            return False
        tokens = self._label_tokens(candidate["canonical_label"])
        if not tokens or len(tokens) > 7:
            return False
        if len(tokens) == 1 and candidate["norm"] in self._overgeneral_singleton_anchors:
            return False
        if self._parent_like_token_count(candidate["norm"]):
            return True
        if self._pair_label_in_text(candidate["canonical_label"], text) and len(tokens) >= 2:
            return True
        return False

    def _parent_like_token_count(self, norm_label: str) -> int:
        tokens = set(self._label_tokens(norm_label))
        return len(tokens & self._parent_like_tokens)

    def _label_or_simple_plural_in_text(self, label: str, text: str) -> bool:
        if self._pair_label_in_text(label, text):
            return True
        tokens = self._label_tokens(label)
        if not tokens:
            return False
        plural_tokens = list(tokens)
        last = plural_tokens[-1]
        if last.endswith("s"):
            return False
        plural_tokens[-1] = last[:-1] + "ies" if last.endswith("y") else last + "s"
        plural_label = " ".join(plural_tokens)
        return self._pair_label_in_text(plural_label, text)

    def _configured_semantic_type_anchor_labels(self, config: dict) -> set[str]:
        labels = config.get("semantic_type_anchor_labels")
        if not isinstance(labels, list):
            return set(self._default_semantic_type_anchors)
        return {self._pair_normalize_label(label) for label in labels if self._pair_normalize_label(label)}

    def _directed_window_pairs(self, candidates: list[dict], text: str) -> list[tuple[dict, dict]]:
        pairs = []
        for left in candidates:
            for right in candidates:
                if left is right:
                    continue
                if self._likely_child_parent(left, right, text):
                    pairs.append((left, right))
        return pairs

    def _likely_child_parent(self, subject: dict, object_candidate: dict, text: str) -> bool:
        subject_label = subject["canonical_label"]
        object_label = object_candidate["canonical_label"]
        if self._is_fragment_like(subject_label) or self._is_fragment_like(object_label):
            return False
        if self._token_suffix_match(subject_label, object_label) or self._is_parenthetical_or_state_variant(subject_label, object_label):
            return True
        subject_tokens = self._label_tokens(subject_label)
        object_tokens = self._label_tokens(object_label)
        if not subject_tokens or not object_tokens:
            return False
        if len(object_tokens) >= 2 and len(object_tokens) < len(subject_tokens) and self._pair_label_in_text(object_label, text):
            return True
        if len(object_tokens) <= 3 and object_candidate["rank"] > subject["rank"] and self._has_relation_cue(text):
            return True
        return False

    def _candidate_positions(self, candidates: list[dict], text: str) -> list[tuple[dict, int]]:
        norm_text = " " + self._pair_normalize_label(text) + " "
        positions = []
        for candidate in candidates:
            norm = self._pair_normalize_label(candidate["canonical_label"])
            if not norm:
                continue
            pos = norm_text.find(" " + norm + " ")
            if pos < 0:
                compact = re.sub(r"\s+", "", norm)
                pos = re.sub(r"\s+", "", norm_text).find(compact)
            if pos >= 0:
                positions.append((candidate, pos))
        return positions

    def _has_relation_cue(self, text: str) -> bool:
        norm = " " + self._pair_normalize_label(text) + " "
        return any(cue in norm for cue in self._parent_after_cues + self._parent_before_cues)

    def _reverse_reserve_priority(self, pair: dict) -> tuple:
        features = pair.get("features") or {}
        sources = set(pair.get("sources") or [])
        strong_source = bool(
            sources
            & {
                "candidate_layer_pair_diagnostic",
                "explicit_parent_after_cue",
                "explicit_parent_before_cue",
                "same_window",
                "semantic_type_anchor",
                "dynamic_doc_type_anchor",
            }
        )
        support = sum(
            1
            for name in (
                "definition_or_classification",
                "enumeration",
                "relation_cue",
                "same_window",
                "train_pattern",
                "semantic_type_anchor",
                "dynamic_doc_type_anchor",
            )
            if features.get(name)
        )
        rank_sum = self._safe_int(pair.get("subject_rank"), 10**9) + self._safe_int(pair.get("object_rank"), 10**9)
        return (0 if strong_source else 1, -support, rank_sum, str(pair.get("subject") or ""), str(pair.get("object") or ""))

    def _should_rule_retention_boost(self, pair: dict, config: dict) -> bool:
        features = pair.get("features") or {}
        sources = set(pair.get("sources") or [])
        if features.get("reverse_reserve") or features.get("self_alias_reserve"):
            return False
        if not (sources & self._strong_rule_retention_sources):
            return False
        rank_sum = self._safe_int(pair.get("subject_rank"), 10**9) + self._safe_int(pair.get("object_rank"), 10**9)
        if rank_sum > self._safe_int(config.get("rule_retention_boost_max_rank_sum"), 140):
            return False
        if features.get("lexical_head") or features.get("parenthetical_variant") or features.get("token_containment"):
            return True
        if features.get("same_window") and (features.get("relation_cue") or features.get("definition_or_classification")):
            return True
        if sources & {"explicit_parent_after_cue", "explicit_parent_before_cue", "candidate_layer_pair_diagnostic"}:
            return True
        return False

    def _score_pair(self, pair: dict, config: dict) -> float:
        weights = config.get("feature_weights") or {}
        features = pair.get("features") or {}
        score = 0.0
        for name, value in features.items():
            if value:
                score += self._safe_float(weights.get(name), self._default_weight(name))
        source_bonus = 0.15 * len(pair.get("sources") or [])
        candidate_bonus = 0.25 * (self._safe_float(pair.get("subject_score"), 0.0) + self._safe_float(pair.get("object_score"), 0.0))
        rank_penalty = 0.008 * (self._safe_int(pair.get("subject_rank"), 0) + self._safe_int(pair.get("object_rank"), 0))
        fragment_penalty = 3.0 if self._is_fragment_like(pair.get("subject")) or self._is_fragment_like(pair.get("object")) else 0.0
        low_score_penalty = 0.0
        if self._safe_float(pair.get("subject_score"), 0.0) < 0.7:
            low_score_penalty += 0.5
        if self._safe_float(pair.get("object_score"), 0.0) < 0.7:
            low_score_penalty += 0.5
        generality_bonus = self._short_label_score(pair.get("object"))
        return max(0.0, score + source_bonus + candidate_bonus + generality_bonus - rank_penalty - fragment_penalty - low_score_penalty)

    def _default_weight(self, name: str) -> float:
        defaults = {
            "relation_cue": 2.0,
            "lexical_head": 1.5,
            "enumeration": 1.2,
            "parenthetical_variant": 1.0,
            "same_window": 0.8,
            "train_pattern": 0.5,
            "definition_or_classification": 0.8,
            "token_containment": 0.4,
            "candidate_layer_pair_diagnostic": 0.3,
            "downstream_parent_anchor": 4.0,
            "file_alias_subject": 0.6,
            "semantic_type_anchor": 3.4,
            "dynamic_doc_type_anchor": 3.5,
            "same_window_parent_expansion": 0.6,
            "rule_retention_boost": 1.2,
            "reverse_reserve": 2.4,
            "self_alias_reserve": 2.8,
        }
        return defaults.get(name, 0.0)

    def _new_llm_doc_result(self, doc_id, record, stats):
        llm_doc_result = self._record()
        llm_doc_result.doc_id = doc_id
        llm_doc_result.record = record
        llm_doc_result.stats = stats
        return llm_doc_result

    def _augment_pairs_with_llm(
        self, *,
        records: list[dict],
        candidates_by_id: dict[str, list[dict]],
        windows_by_id: dict[str, list[dict]],
        inputs_by_id: dict[str, dict],
        config: dict,
        split: str = "dev",
        progress_callback: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        """Use the LLM to select high-value rule pairs and add missing candidate-id pairs."""

        cache_path = self._format_cache_path(str(config.get("llm_pair_cache_path") or ""), split)
        cache = self._new_json_cache(cache_path)
        client = self._new_pair_client(config)
        max_workers = max(1, self._safe_int(config.get("max_parallel_requests"), 1))
        if len(records) <= 1:
            max_workers = 1

        results_by_id: dict[str, Any] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self._augment_one_doc,
                    record=record,
                    candidates=candidates_by_id.get(str(record.get("id") or ""), []),
                    windows=windows_by_id.get(str(record.get("id") or ""), []),
                    document=inputs_by_id.get(str(record.get("id") or ""), {}),
                    config=config,
                    cache=cache,
                    client=client,
                ): str(record.get("id") or "")
                for record in records
            }
            total_docs = len(records)
            completed = 0
            for future in as_completed(futures):
                doc_id = futures[future]
                result = future.result()
                results_by_id[doc_id] = result
                completed += 1
                if progress_callback is not None:
                    progress_callback(
                        {
                            "phase": "llm",
                            "index": completed,
                            "total": total_docs,
                            "doc_id": doc_id,
                            "pair_count": len(result.record.get("pairs") or []),
                            "stats": dict(result.stats),
                            "failure_reason": (result.record.get("metadata") or {}).get("llm_failure_reason"),
                        }
                    )

        return [results_by_id.get(str(record.get("id") or ""), self._new_llm_doc_result("", record, Counter())).record for record in records]

    def _augment_one_doc(
        self, *,
        record: dict,
        candidates: list[dict],
        windows: list[dict],
        document: dict,
        config: dict,
        cache: Any,
        client: Any,
    ) -> Any:
        doc_id = str(record.get("id") or "")
        prepared_candidates = self._prepare_candidates_for_llm(candidates)[: self._safe_int(config.get("max_candidates_for_llm"), 100)]
        if len(prepared_candidates) < 2:
            stats = Counter({"fallback_rule_only_count": 1})
            return self._new_llm_doc_result(doc_id, record, stats)

        stats = Counter()
        prompt_bundle = self._build_prompt_bundle(
            doc_id=doc_id,
            record=record,
            candidates=prepared_candidates,
            windows=windows,
            document=document,
            config=config,
            compact=False,
        )
        try:
            response, active_bundle = self._load_or_call_llm(
                doc_id=doc_id,
                prompt_bundle=prompt_bundle,
                record=record,
                candidates=prepared_candidates,
                windows=windows,
                document=document,
                config=config,
                cache=cache,
                client=client,
                stats=stats,
                retry_on_parse_error=bool(config.get("llm_pair_retry_on_json_parse", True)),
            )
        except self._missing_api_key_error:
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            stats.update({"failure_count": 1, "fallback_rule_only_count": 1})
            return self._new_llm_doc_result(doc_id, self._mark_fallback(record, f"{type(exc).__name__}: {exc}"), stats)

        merged, merge_stats = self._merge_llm_response(
            record=record,
            response=response,
            candidates=active_bundle["candidates"],
            rule_pair_prompt_items=active_bundle["rule_pairs"],
            config=config,
        )
        stats.update(merge_stats)
        return self._new_llm_doc_result(doc_id, merged, stats)

    def _load_or_call_llm(
        self, *,
        doc_id: str,
        prompt_bundle: dict,
        record: dict,
        candidates: list[dict],
        windows: list[dict],
        document: dict,
        config: dict,
        cache: Any,
        client: Any,
        stats: Counter,
        retry_on_parse_error: bool,
    ) -> tuple[dict, dict]:
        response = self._load_cached_response(doc_id, prompt_bundle, config, cache, stats, "primary")
        if response is not None:
            return response, prompt_bundle

        try:
            response = self._call_and_cache_response(
                doc_id=doc_id,
                prompt_bundle=prompt_bundle,
                config=config,
                cache=cache,
                client=client,
                stats=stats,
                cache_kind="directed_pair_proposal",
                max_tokens=self._safe_int(config.get("llm_pair_max_tokens"), 4096),
            )
            return response, prompt_bundle
        except self._json_parse_error as exc:
            repaired = self._repair_partial_pair_response(exc.content)
            stats["json_parse_failure_count"] += 1
            if repaired:
                stats["json_partial_repair_count"] += 1
                self._cache_repaired_response(doc_id, prompt_bundle, config, cache, repaired, "primary")
                return repaired, prompt_bundle
            if not retry_on_parse_error:
                raise

        retry_bundle = self._build_prompt_bundle(
            doc_id=doc_id,
            record=record,
            candidates=candidates,
            windows=windows,
            document=document,
            config=config,
            compact=True,
        )
        retry_response = self._load_cached_response(doc_id, retry_bundle, config, cache, stats, "retry")
        if retry_response is not None:
            return retry_response, retry_bundle

        stats["llm_retry_count"] += 1
        try:
            retry_response = self._call_and_cache_response(
                doc_id=doc_id,
                prompt_bundle=retry_bundle,
                config=config,
                cache=cache,
                client=client,
                stats=stats,
                cache_kind="directed_pair_proposal_json_retry",
                max_tokens=self._safe_int(config.get("llm_pair_retry_max_tokens"), self._safe_int(config.get("llm_pair_max_tokens"), 4096)),
            )
            return retry_response, retry_bundle
        except self._json_parse_error as exc:
            stats["json_parse_failure_count"] += 1
            repaired = self._repair_partial_pair_response(exc.content)
            if repaired:
                stats["json_partial_repair_count"] += 1
                self._cache_repaired_response(doc_id, retry_bundle, config, cache, repaired, "retry")
                return repaired, retry_bundle
            raise

    def _load_cached_response(
        self, doc_id: str,
        prompt_bundle: dict,
        config: dict,
        cache: Any,
        stats: Counter,
        attempt_name: str,
    ) -> dict | None:
        key = self._pair_cache_key(self._cache_kind_for_attempt(attempt_name), config, doc_id, prompt_bundle["prompt"])
        cached = cache.get(key)
        if cached is None:
            return None
        stats["cache_hits"] += 1
        response = cached.get("response") if isinstance(cached, dict) else cached
        return response if isinstance(response, dict) else None

    def _call_and_cache_response(
        self, *,
        doc_id: str,
        prompt_bundle: dict,
        config: dict,
        cache: Any,
        client: Any,
        stats: Counter,
        cache_kind: str,
        max_tokens: int,
    ) -> dict:
        try:
            response, api_calls = client.call_json(self.system_prompts["pair_proposal"], prompt_bundle["prompt"], max_tokens)
        except self._json_parse_error as exc:
            stats["api_calls"] += exc.api_calls
            raise
        stats["api_calls"] += api_calls
        key = self._pair_cache_key(cache_kind, config, doc_id, prompt_bundle["prompt"])
        cache.set(key, {"response": response})
        return response

    def _cache_repaired_response(
        self, doc_id: str,
        prompt_bundle: dict,
        config: dict,
        cache: Any,
        response: dict,
        attempt_name: str,
    ) -> None:
        key = self._pair_cache_key(self._cache_kind_for_attempt(attempt_name), config, doc_id, prompt_bundle["prompt"])
        cache.set(key, {"response": response})

    def _cache_kind_for_attempt(self, attempt_name: str) -> str:
        return "directed_pair_proposal_json_retry" if attempt_name == "retry" else "directed_pair_proposal"

    def _repair_partial_pair_response(self, text: str) -> dict | None:
        """Recover complete arrays from a truncated pair-constructor response."""

        repaired: dict[str, list] = {}
        selected = self._extract_json_array_for_key(text, "selected_rule_pair_ids")
        if isinstance(selected, list):
            repaired["selected_rule_pair_ids"] = selected
        new_pairs = self._extract_json_array_for_key(text, "new_pairs")
        if isinstance(new_pairs, list):
            repaired["new_pairs"] = new_pairs
        elif "selected_rule_pair_ids" in repaired:
            repaired["new_pairs"] = []
        return repaired if repaired else None

    def _extract_json_array_for_key(self, text: str, key: str):
        key_pos = text.find(f'"{key}"')
        if key_pos < 0:
            return None
        start = text.find("[", key_pos)
        if start < 0:
            return None
        end = self._find_matching_bracket(text, start)
        if end < 0:
            return None
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, list) else None

    def _find_matching_bracket(self, text: str, start: int) -> int:
        depth = 0
        in_string = False
        escape = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    return index
        return -1

    def _merge_llm_response(
        self, *,
        record: dict,
        response: Any,
        candidates: list[dict],
        rule_pair_prompt_items: list[dict],
        config: dict,
    ) -> tuple[dict, Counter]:
        stats = Counter()
        if not isinstance(response, dict):
            fallback = self._mark_fallback(record, "LLM response was not a JSON object.")
            stats.update({"failure_count": 1, "fallback_rule_only_count": 1})
            return fallback, stats

        candidate_by_id = {index: candidate for index, candidate in enumerate(candidates, start=1)}
        rule_item_by_id = {self._safe_int(item.get("id"), -1): item for item in rule_pair_prompt_items}
        pairs = [dict(pair) for pair in record.get("pairs") or []]
        for pair in pairs:
            pair["features"] = dict(pair.get("features") or {})
            pair["sources"] = list(pair.get("sources") or [])

        selected_ids = self._parse_selected_rule_pair_ids(response.get("selected_rule_pair_ids") or response.get("selected_pairs"))
        max_selected_ids = self._safe_int(config.get("max_selected_rule_pairs_for_llm"), len(rule_pair_prompt_items))
        if max_selected_ids > 0:
            selected_ids = selected_ids[:max_selected_ids]
        for pair_id in selected_ids:
            item = rule_item_by_id.get(pair_id)
            if item is None:
                continue
            record_index = self._safe_int(item.get("_record_index"), -1)
            if not (0 <= record_index < len(pairs)):
                continue
            pair = pairs[record_index]
            pair["features"]["llm_selected"] = True
            if "llm_selected" not in pair["sources"]:
                pair["sources"].append("llm_selected")
            pair["llm_selected"] = True
            pair["score"] = round(self._safe_float(pair.get("score"), 0.0) + 5.0, 4)
            stats["llm_selected_pair_count"] += 1

        existing = {(self._pair_normalize_label(pair.get("subject")), self._pair_normalize_label(pair.get("object"))): pair for pair in pairs}
        max_new_pairs = self._safe_int(config.get("max_llm_pairs_per_doc"), 80)
        for item in self._parse_new_pairs(response.get("new_pairs") or response.get("added_pairs") or []):
            if stats["llm_added_pair_count"] >= max_new_pairs:
                break
            subject = candidate_by_id.get(item["subject_id"])
            object_candidate = candidate_by_id.get(item["object_id"])
            if subject is None or object_candidate is None or subject["norm"] == object_candidate["norm"]:
                continue
            key = (subject["norm"], object_candidate["norm"])
            relation_hint = self._sanitize_hint(item.get("relation_hint"))
            confidence = self._clamp(self._safe_float(item.get("confidence"), 0.0), 0.0, 1.0)
            evidence = self._pair_clip_text(item.get("evidence") or "", 500)
            if key in existing:
                pair = existing[key]
                pair["features"]["llm_selected"] = True
                if "llm_selected" not in pair["sources"]:
                    pair["sources"].append("llm_selected")
                pair["llm_selected"] = True
                if relation_hint:
                    pair["relation_hint"] = relation_hint
                if confidence:
                    pair["llm_confidence"] = max(confidence, self._safe_float(pair.get("llm_confidence"), 0.0))
                if evidence and len(evidence) > len(str(pair.get("evidence") or "")):
                    pair["evidence"] = evidence
                pair["score"] = round(self._safe_float(pair.get("score"), 0.0) + 5.0 + confidence, 4)
                stats["llm_selected_pair_count"] += 1
                continue
            pair = {
                "doc_id": record.get("id"),
                "subject": subject["canonical_label"],
                "object": object_candidate["canonical_label"],
                "subject_rank": subject["rank"],
                "object_rank": object_candidate["rank"],
                "subject_score": subject["candidate_score"],
                "object_score": object_candidate["candidate_score"],
                "subject_profile": subject["profile"],
                "object_profile": object_candidate["profile"],
                "score": round(5.0 + confidence, 4),
                "evidence": evidence or subject.get("evidence") or object_candidate.get("evidence") or "",
                "features": {"llm_added": True},
                "sources": ["llm_added"],
                "relation_hint": relation_hint or "unknown",
                "llm_confidence": confidence,
            }
            pairs.append(pair)
            existing[key] = pair
            stats["llm_added_pair_count"] += 1

        self._add_self_alias_reserve_pairs(pairs, candidates, config)
        self._add_reverse_reserve_pairs(pairs, candidates, config)

        max_pairs = self._safe_int(config.get("max_pairs_per_doc"), 220)
        pairs = sorted(pairs, key=self._llm_rank_key)
        if max_pairs > 0:
            pairs = pairs[:max_pairs]
        for rank, pair in enumerate(pairs, start=1):
            pair["rank"] = rank
            pair["features"] = {key: bool(value) for key, value in sorted((pair.get("features") or {}).items())}
            pair["sources"] = sorted(set(pair.get("sources") or []))

        merged = dict(record)
        metadata = dict(record.get("metadata") or {})
        metadata["llm_pair_constructor"] = True
        metadata["llm_pair_prompt_version"] = config.get("llm_pair_prompt_version")
        merged["pairs"] = pairs
        merged["pair_count"] = len(pairs)
        merged["metadata"] = metadata
        return merged, stats

    def _add_self_alias_reserve_pairs(self, pairs: list[dict], candidates: list[dict], config: dict) -> None:
        limit = self._safe_int(config.get("max_self_alias_reserve_pairs_per_doc"), 60)
        max_rank = self._safe_int(config.get("self_alias_reserve_max_rank"), 80)
        if limit <= 0:
            return
        existing = {(self._pair_normalize_label(pair.get("subject")), self._pair_normalize_label(pair.get("object"))) for pair in pairs}
        added = 0
        for candidate in sorted(candidates, key=lambda item: (self._safe_int(item.get("rank"), 10**9), -self._safe_float(item.get("candidate_score"), 0.0))):
            if added >= limit:
                break
            label = str(candidate.get("canonical_label") or "")
            norm = self._pair_normalize_label(label)
            if not norm or (norm, norm) in existing:
                continue
            if self._safe_int(candidate.get("rank"), 10**9) > max_rank:
                continue
            if str(candidate.get("profile") or "") == "parent_anchor" or norm in {"document", "product or service", "system"}:
                continue
            if self._is_fragment_like(label):
                continue
            pairs.append(
                {
                    "doc_id": pairs[0].get("doc_id") if pairs else "",
                    "subject": label,
                    "object": label,
                    "subject_rank": candidate["rank"],
                    "object_rank": candidate["rank"],
                    "subject_score": candidate["candidate_score"],
                    "object_score": candidate["candidate_score"],
                    "subject_profile": candidate["profile"],
                    "object_profile": candidate["profile"],
                    "score": round(2.8 + 0.5 * self._safe_float(candidate.get("candidate_score"), 0.0), 4),
                    "evidence": str(candidate.get("evidence") or "")[:500],
                    "features": {"self_alias_reserve": True},
                    "sources": ["self_alias_reserve"],
                }
            )
            existing.add((norm, norm))
            added += 1

    def _add_reverse_reserve_pairs(self, pairs: list[dict], candidates: list[dict], config: dict) -> None:
        limit = self._safe_int(config.get("max_reverse_reserve_pairs_per_doc"), 60)
        if limit <= 0:
            return
        candidate_by_norm = {candidate["norm"]: candidate for candidate in candidates}
        existing = {(self._pair_normalize_label(pair.get("subject")), self._pair_normalize_label(pair.get("object"))) for pair in pairs}
        proposals = []
        for pair in pairs:
            if self._should_skip_reverse_reserve(pair):
                continue
            subject_norm = self._pair_normalize_label(pair.get("subject"))
            object_norm = self._pair_normalize_label(pair.get("object"))
            if not subject_norm or not object_norm or subject_norm == object_norm:
                continue
            if (object_norm, subject_norm) in existing:
                continue
            subject = candidate_by_norm.get(subject_norm)
            object_candidate = candidate_by_norm.get(object_norm)
            if subject is None or object_candidate is None:
                continue
            proposals.append((self._llm_reverse_reserve_priority(pair), pair, subject, object_candidate))

        added = 0
        for _priority, source_pair, subject, object_candidate in sorted(proposals, key=lambda item: item[0]):
            if added >= limit:
                break
            reverse_key = (object_candidate["norm"], subject["norm"])
            if reverse_key in existing:
                continue
            score = max(2.4, min(4.2, self._safe_float(source_pair.get("score"), 0.0) * 0.45))
            pairs.append(
                {
                    "doc_id": source_pair.get("doc_id") or "",
                    "subject": object_candidate["canonical_label"],
                    "object": subject["canonical_label"],
                    "subject_rank": object_candidate["rank"],
                    "object_rank": subject["rank"],
                    "subject_score": object_candidate["candidate_score"],
                    "object_score": subject["candidate_score"],
                    "subject_profile": object_candidate["profile"],
                    "object_profile": subject["profile"],
                    "score": round(score, 4),
                    "evidence": str(source_pair.get("evidence") or "")[:500],
                    "features": {"reverse_reserve": True},
                    "sources": ["reverse_reserve"],
                }
            )
            existing.add(reverse_key)
            added += 1

    def _llm_reverse_reserve_priority(self, pair: dict) -> tuple:
        features = pair.get("features") or {}
        sources = set(pair.get("sources") or [])
        llm_backed = bool(features.get("llm_selected") or features.get("llm_added") or sources & {"llm_selected", "llm_added"})
        support = sum(1 for value in features.values() if value)
        return (
            0 if llm_backed else 1,
            -self._safe_float(pair.get("llm_confidence"), 0.0),
            -self._safe_float(pair.get("score"), 0.0),
            -support,
            self._safe_int(pair.get("subject_rank"), 10**9) + self._safe_int(pair.get("object_rank"), 10**9),
        )

    def _should_skip_reverse_reserve(self, pair: dict) -> bool:
        features = pair.get("features") or {}
        sources = set(pair.get("sources") or [])
        blocked = {
            "downstream_parent_anchor",
            "dynamic_doc_type_anchor",
            "semantic_type_anchor",
            "self_alias_reserve",
            "reverse_reserve",
        }
        return any(features.get(name) for name in blocked) or bool(sources & blocked)

    def _parse_selected_rule_pair_ids(self, raw) -> list[int]:
        ids = []
        if not isinstance(raw, list):
            return ids
        for item in raw:
            if isinstance(item, dict):
                value = item.get("id") or item.get("pair_id") or item.get("rule_pair_id")
            else:
                value = item
            parsed = self._safe_int(value, -1)
            if parsed > 0 and parsed not in ids:
                ids.append(parsed)
        return ids

    def _parse_new_pairs(self, raw) -> list[dict]:
        if not isinstance(raw, list):
            return []
        pairs = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            subject_id = self._safe_int(
                item.get("subject_id") or item.get("subj_id") or item.get("source_id") or item.get("child_id"),
                -1,
            )
            object_id = self._safe_int(
                item.get("object_id") or item.get("obj_id") or item.get("target_id") or item.get("parent_id"),
                -1,
            )
            if subject_id <= 0 or object_id <= 0:
                continue
            pairs.append(
                {
                    "subject_id": subject_id,
                    "object_id": object_id,
                    "relation_hint": item.get("relation_hint") or item.get("hint") or item.get("predicate_hint"),
                    "confidence": item.get("confidence"),
                    "evidence": item.get("evidence") or item.get("reason") or "",
                }
            )
        return pairs

    def _llm_rank_key(self, pair: dict) -> tuple:
        features = pair.get("features") or {}
        llm_priority = 0 if (features.get("llm_selected") or features.get("llm_added")) else 1
        return (
            llm_priority,
            -self._safe_float(pair.get("llm_confidence"), 0.0),
            -self._safe_float(pair.get("score"), 0.0),
            self._safe_int(pair.get("subject_rank"), 10**9) + self._safe_int(pair.get("object_rank"), 10**9),
            str(pair.get("subject") or "").lower(),
            str(pair.get("object") or "").lower(),
        )

    def _mark_fallback(self, record: dict, reason: str) -> dict:
        updated = dict(record)
        metadata = dict(record.get("metadata") or {})
        metadata["llm_pair_constructor"] = True
        metadata["llm_fallback_rule_only"] = True
        metadata["llm_failure_reason"] = self._pair_clip_text(reason, 500)
        updated["metadata"] = metadata
        return updated

    def _prepare_candidates_for_llm(self, candidates: list[dict]) -> list[dict]:
        prepared = []
        seen = set()
        for index, item in enumerate(candidates, start=1):
            label = str(item.get("canonical_label") or item.get("label") or "").strip()
            norm = self._pair_normalize_label(label)
            if not norm or norm in seen:
                continue
            if self._is_local_list_fragment_candidate(item, label):
                continue
            seen.add(norm)
            prepared.append(
                {
                    "canonical_label": label,
                    "norm": norm,
                    "rank": self._safe_int(item.get("rank"), index),
                    "candidate_score": self._safe_float(item.get("score"), self._safe_float(item.get("confidence"), 0.0)),
                    "profile": str(item.get("profile") or self._pair_profile_for_label(label) or "default"),
                    "evidence": str(item.get("evidence") or ""),
                }
            )
        return sorted(prepared, key=lambda item: (item["rank"], -item["candidate_score"], item["canonical_label"].lower()))

    def _is_local_list_fragment_candidate(self, item: dict, label: str) -> bool:
        sources = {str(value) for value in (item.get("sources") or [])}
        if sources & {"llm_ner", "llm_window", "canonical_verified", "train_canonical_retrieval"}:
            return False
        evidence_type = str(item.get("evidence_type") or "")
        if evidence_type not in {"enumeration", "long_enumeration", "classification"}:
            return False
        tokens = self._label_tokens(label)
        if len(tokens) < 4:
            return False
        return bool(sources) and all(source == "local_ner" or source.startswith("window:") for source in sources)

    def _format_cache_path(self, path: str, split: str) -> str:
        return path.format(split=split)

    def _sanitize_hint(self, value) -> str:
        text = re.sub(r"\s+", " ", str(value or "").strip().lower())
        if text in {"is-a", "isa", "subclass", "taxonomic"}:
            return "is-a"
        if text in {"instance-of", "instance", "type"}:
            return "instance-of"
        if text in {"part-of", "part"}:
            return "part-of"
        if text in {"related", "non-tax", "nontaxonomic"}:
            return "related"
        if text == "unknown":
            return "unknown"
        return "unknown" if text else ""

    def _clamp(self, value: float, low: float, high: float) -> float:
        return min(high, max(low, value))

    # ---------------------------------------------------------------------------
    # Section 7: Progress lines
    # ---------------------------------------------------------------------------

    def _pair_print_progress(self, event: dict) -> None:
        phase = str(event.get("phase") or "")
        index = int(event.get("index") or 0)
        total = int(event.get("total") or 0)
        doc_id = str(event.get("doc_id") or "")
        pair_count = int(event.get("pair_count") or 0)
        if phase == "rule":
            print(f"[pair][rule {index}/{total}] doc_id={doc_id} pairs={pair_count}", flush=True)
            return
        if phase == "llm":
            stats = event.get("stats") or {}
            reason = str(event.get("failure_reason") or "")
            suffix = f" reason={self._pair_clip_text(reason, 140)}" if reason else ""
            print(
                "[pair][llm "
                f"{index}/{total}] doc_id={doc_id} pairs={pair_count} "
                f"api_calls={int(stats.get('api_calls') or 0)} "
                f"cache_hits={int(stats.get('cache_hits') or 0)} "
                f"failures={int(stats.get('failure_count') or 0)} "
                f"fallback={int(stats.get('fallback_rule_only_count') or 0)} "
                f"selected={int(stats.get('llm_selected_pair_count') or 0)} "
                f"added={int(stats.get('llm_added_pair_count') or 0)} "
                f"retry={int(stats.get('llm_retry_count') or 0)} "
                f"json_fail={int(stats.get('json_parse_failure_count') or 0)} "
                f"repaired={int(stats.get('json_partial_repair_count') or 0)}"
                f"{suffix}",
                flush=True,
            )

    # =====================================================================================================================
    # Stage 3 core and stage 4: subject-wise competitive parent selection and retrieval-calibrated graph revision (retrieval_calibrated_graph_revision.py)
    # =====================================================================================================================
    # Retrieval-calibrated graph revision for the Full configuration.
    #
    # The component audits a base graph produced by subject-wise competitive parent
    # selection. Train-only cases calibrate annotation policy, while current document
    # evidence, stable identifiers, and deterministic admissibility guards constrain
    # all graph edits. The output relation inventory is limited to ``is-a`` and
    # ``instance-of``.
    def _new_graph_client(self, config: dict):
        graph_client = self._new_json_client(config, purpose="Ontology induction")
        return graph_client

    def _parent_load_train_examples(self, rows: list[dict], config: dict) -> list[dict]:
        """Load compact positive examples from train gold only."""

        per_predicate = max(0, self._safe_int(config.get("few_shot_examples_per_predicate"), 8))
        if per_predicate == 0:
            return []
        buckets: dict[str, list[dict]] = {predicate: [] for predicate in self._parent_selection_allowed_predicates}
        for record in rows:
            triples = record.get("primitive_ontology_triples") or record.get("triples") or []
            if not isinstance(triples, list):
                continue
            for item in triples:
                triple = self._parent_parse_triple(item)
                if triple is None:
                    continue
                subject, predicate, object_label = triple
                predicate = self._parent_canonical_predicate(predicate)
                if predicate not in buckets or len(buckets[predicate]) >= per_predicate:
                    continue
                buckets[predicate].append(
                    {
                        "subject": subject,
                        "predicate": predicate,
                        "object": object_label,
                        "decision": "accept_is_a" if predicate == "is-a" else "accept_instance_of",
                    }
                )
            if all(len(items) >= per_predicate for items in buckets.values()):
                break
        examples = []
        for predicate in ("is-a", "instance-of"):
            examples.extend(buckets[predicate])
        return examples

    def _parent_parse_triple(self, item) -> tuple[str, str, str] | None:
        if isinstance(item, dict):
            subject = item.get("subject")
            predicate = item.get("predicate") or item.get("relation")
            object_label = item.get("object") or item.get("type")
        elif isinstance(item, list) and len(item) >= 3:
            subject, predicate, object_label = item[:3]
        else:
            return None
        subject = self._parent_clean_label(subject)
        predicate = self._parent_clean_label(predicate)
        object_label = self._parent_clean_label(object_label)
        if not subject or not predicate or not object_label:
            return None
        return subject, predicate, object_label

    def _parent_canonical_predicate(self, value) -> str:
        raw = self._parent_clean_label(value).lower().replace("_", " ")
        raw = re.sub(r"\s+", " ", raw).strip()
        compact = raw.replace(" ", "").replace("-", "")
        aliases = {
            "isa": "is-a",
            "is a": "is-a",
            "is-a": "is-a",
            "subclass": "is-a",
            "subclassof": "is-a",
            "subclass of": "is-a",
            "instanceof": "instance-of",
            "instance of": "instance-of",
            "instance-of": "instance-of",
        }
        return aliases.get(raw) or aliases.get(compact) or raw

    def _new_parent_selection_result(self, doc_id, record, diagnostics, stats):
        parent_selection_result = self._record()
        parent_selection_result.doc_id = doc_id
        parent_selection_result.record = record
        parent_selection_result.diagnostics = diagnostics
        parent_selection_result.stats = stats
        return parent_selection_result

    def _build_parent_selection_records(
        self, *,
        ids: list[str],
        pair_records_by_id: dict[str, dict],
        windows_by_id: dict[str, list[dict]],
        inputs_by_id: dict[str, dict],
        train_examples: list[dict],
        config: dict,
        split: str,
        progress_callback: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        """Validate directed pair proposals and assemble a base graph."""

        cache_path = self._parent_format_cache_path(str(config.get("parent_selection_cache_path") or ""), split)
        cache = self._new_json_cache(cache_path)
        client = self._new_graph_client(config)
        max_workers = max(1, self._safe_int(config.get("max_parallel_requests"), 1))
        if len(ids) <= 1:
            max_workers = 1

        results_by_id: dict[str, Any] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self._select_parents_for_document,
                    doc_index=ids.index(doc_id) + 1,
                    doc_total=len(ids),
                    doc_id=doc_id,
                    pair_record=pair_records_by_id.get(doc_id, {"id": doc_id, "pairs": []}),
                    windows=windows_by_id.get(doc_id, []),
                    document=inputs_by_id.get(doc_id, {}),
                    train_examples=train_examples,
                    config=config,
                    split=split,
                    cache=cache,
                    client=client,
                    progress_callback=progress_callback,
                ): doc_id
                for doc_id in ids
            }
            completed = 0
            total_docs = len(ids)
            for future in as_completed(futures):
                doc_id = futures[future]
                result = future.result()
                results_by_id[doc_id] = result
                completed += 1
                if progress_callback is not None:
                    progress_callback(
                        {
                            "phase": "parent_selection",
                            "index": completed,
                            "total": total_docs,
                            "doc_id": doc_id,
                            "stats": dict(result.stats),
                            "diagnostics": result.diagnostics,
                        }
                    )

        return [results_by_id[doc_id].record for doc_id in ids]

    def _select_parents_for_document(
        self, *,
        doc_index: int,
        doc_total: int,
        doc_id: str,
        pair_record: dict,
        windows: list[dict],
        document: dict,
        train_examples: list[dict],
        config: dict,
        split: str,
        cache: Any,
        client: Any,
        progress_callback: Callable[[dict], None] | None = None,
    ) -> Any:
        pairs = self._parent_prepare_pairs(doc_id, pair_record)[: self._safe_int(config.get("max_pairs_for_llm_per_doc"), 180)]
        stats = Counter({"pair_count": len(pairs), "validated_pair_count": len(pairs)})
        groups = self._parent_build_subject_groups(doc_id, pairs, document, windows, config)
        use_anchor_profile = self._parent_anchor_profile_enabled(config)
        anchor_profile = self._parent_default_anchor_profile()
        if progress_callback is not None:
            progress_callback(
                {
                    "phase": "parent_selection_start",
                    "index": doc_index,
                    "total": doc_total,
                    "doc_id": doc_id,
                    "pair_count": len(pairs),
                    "batch_count": len(list(self._parent_chunked(groups, max(1, self._safe_int(config.get("subject_group_batch_size"), 12))))),
                }
            )

        if use_anchor_profile:
            bundle = self._parent_build_anchor_profile_prompt_bundle(
                doc_id=doc_id,
                pairs=pairs,
                windows=windows,
                document=document,
                config=config,
            )
            try:
                before_api = stats.get("api_calls", 0)
                before_cache = stats.get("cache_hits", 0)
                response = self._parent_load_or_call_json(
                    kind="parent_selection_anchor_profile",
                    doc_id=doc_id,
                    batch_index=0,
                    prompt=bundle["prompt"],
                    config=config,
                    cache=cache,
                    client=client,
                    stats=stats,
                    system=self.system_prompts["parent_anchor_profile"],
                    retry_schema='{"doc_profile":"unknown","allowed_anchor_targets":[],"predicate_policy":{},"file_alias_policy":"reject_generated_alias","anchor_fanout_allowed":false,"confidence":0.0,"rationale_tags":[]}',
                )
                anchor_profile, profile_stats = self._parent_parse_anchor_profile(response, config)
                stats.update(profile_stats)
                stats["anchor_profile_api_calls"] += stats.get("api_calls", 0) - before_api
                stats["anchor_profile_cache_hits"] += stats.get("cache_hits", 0) - before_cache
            except self._missing_api_key_error:
                raise
            except (RuntimeError, ValueError, OSError) as exc:
                stats["failure_count"] += 1
                stats["anchor_profile_failure_count"] += 1
                stats[f"batch_failure:{type(exc).__name__}"] += 1
                anchor_profile = self._parent_default_anchor_profile()
            if progress_callback is not None:
                progress_callback(
                    {
                        "phase": "parent_selection_profile",
                        "index": doc_index,
                        "total": doc_total,
                        "doc_id": doc_id,
                        "anchor_profile": anchor_profile,
                        "stats": dict(stats),
                    }
                )

        prompt_anchor_profile = self._parent_anchor_profile_for_prompt(anchor_profile, config) if use_anchor_profile else None
        if use_anchor_profile and anchor_profile and prompt_anchor_profile is None:
            stats["anchor_profile_prompt_suppressed_count"] += 1

        pass1_selected: dict[str, dict] = {}
        pass1_subject_roles: dict[str, str] = {}
        subject_groups_by_id = {group["subject_id"]: group for group in groups}  # noqa: F841
        groups_by_pair = {}
        for group in groups:
            for option in group["object_options"]:
                groups_by_pair[option["pair_id"]] = group

        group_batches = list(self._parent_chunked(groups, max(1, self._safe_int(config.get("subject_group_batch_size"), 12))))
        for batch_index, batch in enumerate(group_batches, start=1):
            bundle = self._parent_build_subject_group_prompt_bundle(
                doc_id=doc_id,
                batch_index=batch_index,
                groups=batch,
                windows=windows,
                document=document,
                train_examples=train_examples,
                config=config,
                anchor_profile=prompt_anchor_profile,
            )
            try:
                response = self._parent_load_or_call_json(
                    kind="parent_selection_subject_group",
                    doc_id=doc_id,
                    batch_index=batch_index,
                    prompt=bundle["prompt"],
                    config=config,
                    cache=cache,
                    client=client,
                    stats=stats,
                    system=self.system_prompts["parent_subject_group"],
                    retry_schema='{"subject_decisions":[{"subject_id":"doc#subject","subject_role":"class","selected_edges":[],"rejected_pair_ids":[]}]}',
                )
                selected, parse_stats = self._parent_parse_subject_group_decisions(response, batch, config)
                stats.update(parse_stats)
                for item in selected:
                    pair_id = item["pair_id"]
                    current = pass1_selected.get(pair_id)
                    if current is None or self._safe_float(item.get("confidence"), 0.0) > self._safe_float(current.get("confidence"), 0.0):
                        pass1_selected[pair_id] = item
                        pass1_subject_roles[pair_id] = item.get("subject_role", "unknown")
            except self._missing_api_key_error:
                raise
            except (RuntimeError, ValueError, OSError) as exc:
                stats["failure_count"] += 1
                stats["batch_failure_count"] += 1
                stats[f"batch_failure:{type(exc).__name__}"] += 1
                parse_stats = Counter()
            if progress_callback is not None:
                progress_callback(
                    {
                        "phase": "parent_selection_batch",
                        "pass_name": "pass1",
                        "index": doc_index,
                        "total": doc_total,
                        "doc_id": doc_id,
                        "batch_index": batch_index,
                        "batch_total": len(group_batches),
                        "batch_pair_count": sum(len(group["object_options"]) for group in batch),
                        "stats": dict(stats),
                        "accepted_so_far": len(pass1_selected),
                        "rejected_so_far": stats.get("pass1_rejected_count", 0),
                    }
                )

        critic_items = self._parent_build_critic_items(pass1_selected, groups_by_pair, pairs, config)
        verified: dict[str, dict] = {}
        critic_batches = list(self._parent_chunked(critic_items, max(1, self._safe_int(config.get("critic_batch_size"), 25))))
        for batch_index, batch in enumerate(critic_batches, start=1):
            bundle = self._parent_build_critic_prompt_bundle(
                doc_id=doc_id,
                batch_index=batch_index,
                critic_items=batch,
                windows=windows,
                document=document,
                train_examples=train_examples,
                config=config,
                anchor_profile=prompt_anchor_profile,
            )
            try:
                response = self._parent_load_or_call_json(
                    kind="parent_selection_direct_edge_critic",
                    doc_id=doc_id,
                    batch_index=batch_index,
                    prompt=bundle["prompt"],
                    config=config,
                    cache=cache,
                    client=client,
                    stats=stats,
                    system=self.system_prompts["parent_edge_critic"],
                    retry_schema='{"verifications":[{"pair_id":"doc#rank","verdict":"reject","predicate":null,"confidence":0.0,"failure_reason":"unsupported"}]}',
                )
                parsed, parse_stats = self._parent_parse_critic_verifications(response, batch, config)
                stats.update(parse_stats)
                verified.update(parsed)
            except self._missing_api_key_error:
                raise
            except (RuntimeError, ValueError, OSError) as exc:
                stats["failure_count"] += 1
                stats["batch_failure_count"] += 1
                stats[f"batch_failure:{type(exc).__name__}"] += 1
            if progress_callback is not None:
                progress_callback(
                    {
                        "phase": "parent_selection_batch",
                        "pass_name": "pass2",
                        "index": doc_index,
                        "total": doc_total,
                        "doc_id": doc_id,
                        "batch_index": batch_index,
                        "batch_total": len(critic_batches),
                        "batch_pair_count": len(batch),
                        "stats": dict(stats),
                        "accepted_so_far": stats.get("pass2_verified_count", 0) + stats.get("change_predicate_count", 0),
                        "rejected_so_far": stats.get("pass2_rejected_count", 0),
                    }
                )

        document_item_selection = self._parent_empty_document_item_selection()
        if self._parent_document_item_selection_enabled(config) and self._parent_document_item_selector_applicable(anchor_profile, config):
            doc_item_candidates = self._parent_document_item_candidate_pairs(pairs, document, windows, config)
            stats["document_item_candidate_count"] += len(doc_item_candidates)
            if doc_item_candidates:
                batch_selections = []
                doc_item_batches = self._parent_document_item_candidate_batches(doc_item_candidates, config)
                stats["document_item_selector_batch_count"] += len(doc_item_batches)
                for item_batch_index, item_batch in enumerate(doc_item_batches, start=1):
                    bundle = self._parent_build_document_item_prompt_bundle(
                        doc_id=doc_id,
                        batch_index=item_batch_index,
                        pairs=item_batch,
                        windows=windows,
                        document=document,
                        anchor_profile=anchor_profile,
                        config=config,
                    )
                    try:
                        before_api = stats.get("api_calls", 0)
                        before_cache = stats.get("cache_hits", 0)
                        response = self._parent_load_or_call_json(
                            kind="parent_selection_document_item",
                            doc_id=doc_id,
                            batch_index=item_batch_index,
                            prompt=bundle["prompt"],
                            config=config,
                            cache=cache,
                            client=client,
                            stats=stats,
                            system=self.system_prompts["parent_document_item"],
                            retry_schema='{"accepted_document_items":[]}',
                        )
                        batch_selection, item_stats = self._parent_parse_document_item_selection(response, item_batch, config)
                        batch_selections.append(batch_selection)
                        stats.update(item_stats)
                        stats["document_item_selector_api_calls"] += stats.get("api_calls", 0) - before_api
                        stats["document_item_selector_cache_hits"] += stats.get("cache_hits", 0) - before_cache
                    except self._missing_api_key_error:
                        raise
                    except (RuntimeError, ValueError, OSError) as exc:
                        stats["failure_count"] += 1
                        stats["document_item_selector_failure_count"] += 1
                        stats[f"batch_failure:{type(exc).__name__}"] += 1
                document_item_selection, merge_stats = self._parent_merge_document_item_selections(batch_selections, doc_item_candidates, config)
                stats.update(merge_stats)
            if progress_callback is not None:
                progress_callback(
                    {
                        "phase": "parent_selection_document_items",
                        "index": doc_index,
                        "total": doc_total,
                        "doc_id": doc_id,
                        "stats": dict(stats),
                        "document_item_selection": document_item_selection,
                    }
                )

        base_preview, _ = self._parent_collect_base_verified_triples(
            pairs=pairs,
            pass1_selected=pass1_selected,
            verifications=verified,
            groups_by_pair=groups_by_pair,
            subject_roles=pass1_subject_roles,
            config=config,
            anchor_profile=anchor_profile if use_anchor_profile else None,
            document_item_selection=document_item_selection,
        )
        base_preview = self._parent_dedupe_triples(base_preview)
        second_chance_candidates: list[dict] = []
        second_chance_decisions: dict[str, dict] = {}
        if self._parent_second_chance_enabled(config):
            second_chance_candidates = self._parent_build_second_chance_candidates(
                doc_id=doc_id,
                pairs=pairs,
                groups_by_pair=groups_by_pair,
                pass1_selected=pass1_selected,
                verifications=verified,
                accepted_triples=base_preview,
                document_item_selection=document_item_selection,
                anchor_profile=anchor_profile if use_anchor_profile else None,
                config=config,
            )
            stats["second_chance_candidate_count"] += len(second_chance_candidates)
            sc_batches = list(self._parent_chunked(second_chance_candidates, max(1, self._safe_int(config.get("second_chance_batch_size"), 20))))
            for batch_index, batch in enumerate(sc_batches, start=1):
                bundle = self._parent_build_second_chance_prompt_bundle(
                    doc_id=doc_id,
                    batch_index=batch_index,
                    candidates=batch,
                    accepted_triples=base_preview,
                    groups_by_pair=groups_by_pair,
                    windows=windows,
                    document=document,
                    anchor_profile=prompt_anchor_profile,
                    config=config,
                )
                try:
                    before_api = stats.get("api_calls", 0)
                    before_cache = stats.get("cache_hits", 0)
                    response = self._parent_load_or_call_json(
                        kind="parent_selection_second_chance",
                        doc_id=doc_id,
                        batch_index=batch_index,
                        prompt=bundle["prompt"],
                        config=config,
                        cache=cache,
                        client=client,
                        stats=stats,
                        system=self.system_prompts["parent_second_chance"],
                        retry_schema='{"second_chance_decisions":[{"pair_id":"doc#rank","decision":"reject","predicate":null,"confidence":0.0,"directness":"unsupported","evidence_type":"weak","risk_tags":["unsupported"]}]}',
                    )
                    parsed, parse_stats = self._parent_parse_second_chance_decisions(response, batch, config)
                    stats.update(parse_stats)
                    second_chance_decisions.update(parsed)
                    stats["second_chance_api_calls"] += stats.get("api_calls", 0) - before_api
                    stats["second_chance_cache_hits"] += stats.get("cache_hits", 0) - before_cache
                except self._missing_api_key_error:
                    raise
                except (RuntimeError, ValueError, OSError) as exc:
                    stats["failure_count"] += 1
                    stats["second_chance_failure_count"] += 1
                    stats[f"batch_failure:{type(exc).__name__}"] += 1
                if progress_callback is not None:
                    progress_callback(
                        {
                            "phase": "parent_selection_batch",
                            "pass_name": "pass3",
                            "index": doc_index,
                            "total": doc_total,
                            "doc_id": doc_id,
                            "batch_index": batch_index,
                            "batch_total": len(sc_batches),
                            "batch_pair_count": len(batch),
                            "stats": dict(stats),
                            "accepted_so_far": stats.get("second_chance_model_accept_count", 0),
                            "rejected_so_far": stats.get("second_chance_model_reject_count", 0),
                        }
                    )

        record, doc_diag, gate_stats = self._assemble_parent_selection_record(
            doc_id=doc_id,
            pairs=pairs,
            pass1_selected=pass1_selected,
            verifications=verified,
            groups_by_pair=groups_by_pair,
            subject_roles=pass1_subject_roles,
            config=config,
            anchor_profile=anchor_profile if use_anchor_profile else None,
            document_item_selection=document_item_selection,
            second_chance_candidates=second_chance_candidates,
            second_chance_decisions=second_chance_decisions,
        )
        stats.update(gate_stats)
        doc_diag["validated_pair_count"] = len(pairs)
        doc_diag["second_chance_accepted_count"] = stats.get("second_chance_accepted_count", 0)
        return self._new_parent_selection_result(doc_id=doc_id, record=record, diagnostics=doc_diag, stats=stats)

    def _parent_load_or_call_json(
        self, *,
        kind: str,
        doc_id: str,
        batch_index: int,
        prompt: str,
        config: dict,
        cache: Any,
        client: Any,
        stats: Counter,
        system: str,
        retry_schema: str,
    ) -> dict:
        key = self._parent_triple_cache_key_for_kind(kind, doc_id, batch_index, prompt, config)
        cached = cache.get(key)
        if cached is not None:
            stats["cache_hits"] += 1
            if isinstance(cached, dict) and isinstance(cached.get("response"), dict):
                return cached["response"]
            if isinstance(cached, dict):
                return cached
        if not client.api_key:
            raise self._missing_api_key_error(
                "Parent selection needs an API key (api_key), but none was given and no cache entry was found."
            )
        max_tokens = self._safe_int(config.get("parent_selection_max_tokens"), 4096)
        try:
            response, api_calls = client.call_json(system, prompt, max_tokens)
            stats["api_calls"] += api_calls
        except self._json_parse_error as exc:
            stats["api_calls"] += exc.api_calls
            stats["json_parse_failure_count"] += 1
            retry_prompt = prompt + "\n\nReturn valid compact JSON only with this schema: " + retry_schema
            stats["llm_retry_count"] += 1
            try:
                response, api_calls = client.call_json(system, retry_prompt, max_tokens)
                stats["api_calls"] += api_calls
            except self._json_parse_error as retry_exc:
                stats["api_calls"] += retry_exc.api_calls
                stats["json_parse_failure_count"] += 1
                raise
        cache.set(key, {"response": response})
        return response

    def _parent_anchor_profile_enabled(self, config: dict) -> bool:
        return bool(config.get("enable_anchor_profile_pass"))

    def _parent_default_anchor_profile(self) -> dict:
        return {
            "doc_profile": "unknown",
            "allowed_anchor_targets": [],
            "predicate_policy": {},
            "file_alias_policy": "reject_generated_alias",
            "anchor_fanout_allowed": False,
            "confidence": 0.0,
            "rationale_tags": [],
        }

    def _parent_parse_anchor_profile(self, response: dict, config: dict) -> tuple[dict, Counter]:
        stats = Counter()
        profile = self._parent_default_anchor_profile()
        if not isinstance(response, dict):
            stats["invalid_anchor_profile_count"] += 1
            return profile, stats
        allowed_profiles = {"ordinary_taxonomy", "document_repository", "product_service_catalog", "mixed", "unknown"}
        doc_profile = self._parent_normalize_value(response.get("doc_profile") or "unknown").replace(" ", "_").replace("-", "_")
        if doc_profile not in allowed_profiles:
            doc_profile = "unknown"
            stats["invalid_anchor_profile_label_count"] += 1
        allowed_targets = []
        for value in response.get("allowed_anchor_targets") or []:
            target = self._parent_canonical_anchor_target(value)
            if target and target not in allowed_targets:
                allowed_targets.append(target)
        predicate_policy = {}
        raw_policy = response.get("predicate_policy") or {}
        if isinstance(raw_policy, dict):
            for key, value in raw_policy.items():
                target = self._parent_canonical_anchor_target(key)
                predicate = self._parent_canonical_allowed_predicate(value)
                if target and predicate in {"is-a", "instance-of"}:
                    predicate_policy[target] = predicate
        if "document" in allowed_targets and "document" not in predicate_policy:
            predicate_policy["document"] = "instance-of"
        if "product or service" in allowed_targets and "product or service" not in predicate_policy:
            predicate_policy["product or service"] = "is-a"
        file_alias_policy = self._parent_normalize_value(response.get("file_alias_policy") or "reject_generated_alias").replace(" ", "_")
        if file_alias_policy not in {"canonical_or_literal_if_listed", "literal_file_only", "reject_generated_alias"}:
            file_alias_policy = "reject_generated_alias"
        confidence = self._parent_clamp(self._safe_float(response.get("confidence"), 0.0), 0.0, 1.0)
        profile.update(
            {
                "doc_profile": doc_profile,
                "allowed_anchor_targets": allowed_targets,
                "predicate_policy": predicate_policy,
                "file_alias_policy": file_alias_policy,
                "anchor_fanout_allowed": bool(response.get("anchor_fanout_allowed")),
                "confidence": confidence,
                "rationale_tags": self._parent_normalize_tags(response.get("rationale_tags")),
            }
        )
        stats["anchor_profile_count"] += 1
        stats[f"anchor_profile:{doc_profile}"] += 1
        stats["anchor_profile_confidence_sum"] += confidence
        for target in allowed_targets:
            stats[f"anchor_profile_allowed_target:{target}"] += 1
        return profile, stats

    def _parent_build_subject_groups(
        self, doc_id: str,
        pairs: list[dict],
        document: dict,
        windows: list[dict],
        config: dict,
    ) -> list[dict]:
        max_options = max(1, self._safe_int(config.get("max_object_options_per_subject"), 8))
        by_subject: dict[str, dict] = {}
        for pair in pairs:
            subject_norm = self._parent_normalize_label(pair.get("subject"))
            object_norm = self._parent_normalize_label(pair.get("object"))
            if not subject_norm or not object_norm:
                continue
            group = by_subject.setdefault(
                subject_norm,
                {
                    "subject_id": f"{doc_id}#{subject_norm}",
                    "subject": pair.get("subject"),
                    "subject_norm": subject_norm,
                    "options_by_object": {},
                },
            )
            current = group["options_by_object"].get(object_norm)
            if current is None or self._parent_subject_option_sort_key(pair) < self._parent_subject_option_sort_key(current):
                group["options_by_object"][object_norm] = pair

        groups = []
        for group in by_subject.values():
            options = sorted(group["options_by_object"].values(), key=self._parent_subject_option_sort_key)[:max_options]
            if not options:
                continue
            groups.append(
                {
                    "subject_id": group["subject_id"],
                    "subject": group["subject"],
                    "subject_norm": group["subject_norm"],
                    "subject_appears_in_doc": self._parent_label_appears_in_context(group["subject"], document, windows),
                    "object_options": [self._parent_subject_group_option(item, document, windows, config) for item in options],
                }
            )
        groups.sort(key=lambda item: min(self._safe_int(option.get("rank"), 10**9) for option in item["object_options"]))
        return groups

    def _parent_subject_group_option(self, pair: dict, document: dict, windows: list[dict], config: dict) -> dict:
        return {
            "pair_id": pair["pair_id"],
            "rank": pair["rank"],
            "object": pair.get("object"),
            "object_appears_in_doc": self._parent_label_appears_in_context(pair.get("object"), document, windows),
            "pair_score": round(self._safe_float(pair.get("score"), 0.0), 4),
            "sources": pair.get("sources") or [],
            "features": self._parent_true_feature_names(pair.get("features") or {}),
            "relation_hint": pair.get("relation_hint"),
            "llm_pair_confidence": pair.get("llm_confidence"),
            "evidence": self._parent_clip_text(pair.get("evidence") or "", self._safe_int(config.get("pair_evidence_chars"), 360)),
        }

    def _parent_subject_option_sort_key(self, pair: dict) -> tuple:
        return (
            -self._parent_source_strength(pair),
            self._safe_int(pair.get("rank"), 10**9),
            -self._safe_float(pair.get("llm_confidence"), 0.0),
            -self._safe_float(pair.get("score"), 0.0),
            self._parent_normalize_label(pair.get("object")),
        )

    def _parent_source_strength(self, pair: dict) -> float:
        sources = set(pair.get("sources") or [])
        features = self._parent_feature_name_set(pair.get("features"))
        names = sources | features
        weights = {
            "llm_selected": 5.0,
            "semantic_type_anchor": 4.0,
            "dynamic_doc_type_anchor": 3.5,
            "explicit_parent_after_cue": 3.0,
            "explicit_parent_before_cue": 3.0,
            "lexical_head": 2.5,
            "lexical_containment": 2.2,
            "llm_added": 2.0,
            "same_window_parent_expansion": 1.5,
            "downstream_parent_anchor": 1.2,
            "same_window": 1.0,
            "reverse_reserve": -1.0,
        }
        return sum(weights.get(name, 0.0) for name in names)

    def _parent_parse_subject_group_decisions(self, response: dict, groups: list[dict], config: dict) -> tuple[list[dict], Counter]:
        stats = Counter()
        allowed_subjects = {group["subject_id"]: group for group in groups}
        pair_to_group = {}
        for group in groups:
            for option in group["object_options"]:
                pair_to_group[option["pair_id"]] = group
        raw = response.get("subject_decisions") if isinstance(response, dict) else None
        if not isinstance(raw, list):
            stats["invalid_response_count"] += 1
            return [], stats
        selected = []
        max_selected = max(1, self._safe_int(config.get("max_selected_edges_per_subject"), 2))
        for item in raw:
            if not isinstance(item, dict):
                stats["invalid_subject_decision_count"] += 1
                continue
            subject_id = str(item.get("subject_id") or "").strip()
            if subject_id not in allowed_subjects:
                stats["invalid_subject_id_count"] += 1
                continue
            subject_role = self._parent_normalize_value(item.get("subject_role") or "unknown")
            edges = item.get("selected_edges") or []
            if not isinstance(edges, list):
                stats["invalid_edge_list_count"] += 1
                continue
            for edge in edges[:max_selected]:
                if not isinstance(edge, dict):
                    stats["invalid_selected_edge_count"] += 1
                    continue
                pair_id = str(edge.get("pair_id") or "").strip()
                if pair_id not in pair_to_group or pair_to_group[pair_id]["subject_id"] != subject_id:
                    stats["invalid_pair_id_count"] += 1
                    continue
                predicate = self._parent_canonical_allowed_predicate(edge.get("predicate"))
                if predicate not in {"is-a", "instance-of"}:
                    stats["invalid_predicate_count"] += 1
                    continue
                directness = self._parent_canonical_directness(edge.get("directness") or "unsupported")
                evidence_type = self._parent_normalize_value(edge.get("evidence_type") or "weak")
                risk_tags = self._parent_normalize_tags(edge.get("risk_tags"))
                result = {
                    "pair_id": pair_id,
                    "subject_id": subject_id,
                    "subject_role": subject_role,
                    "predicate": predicate,
                    "confidence": self._parent_clamp(self._safe_float(edge.get("confidence"), 0.0), 0.0, 1.0),
                    "directness": directness,
                    "evidence_type": evidence_type,
                    "risk_tags": risk_tags,
                }
                selected.append(result)
                stats["pass1_selected_count"] += 1
                stats[f"pass1_predicate:{predicate}"] += 1
                stats[f"directness:{directness}"] += 1
            rejected = item.get("rejected_pair_ids") or []
            if isinstance(rejected, list):
                stats["pass1_rejected_count"] += len([value for value in rejected if str(value).strip()])
        return selected, stats

    def _parent_build_critic_items(
        self, selected: dict[str, dict],
        groups_by_pair: dict[str, dict],
        pairs: list[dict],
        config: dict,
    ) -> list[dict]:
        pairs_by_id = {pair["pair_id"]: pair for pair in pairs}
        items = []
        for pair_id, edge in selected.items():
            pair = pairs_by_id.get(pair_id)
            group = groups_by_pair.get(pair_id)
            if pair is None or group is None:
                continue
            competing = []
            for option in group.get("object_options") or []:
                if option["pair_id"] == pair_id:
                    continue
                competing.append(
                    {
                        "pair_id": option["pair_id"],
                        "object": option.get("object"),
                        "rank": option.get("rank"),
                        "sources": option.get("sources") or [],
                        "features": option.get("features") or [],
                    }
                )
            items.append(
                {
                    "pair_id": pair_id,
                    "subject": pair.get("subject"),
                    "selected_object": pair.get("object"),
                    "anchor_target": self._parent_anchor_target_label(pair),
                    "pass1_predicate": edge.get("predicate"),
                    "pass1_confidence": edge.get("confidence"),
                    "pass1_directness": edge.get("directness"),
                    "pass1_evidence_type": edge.get("evidence_type"),
                    "pass1_risk_tags": edge.get("risk_tags") or [],
                    "pair_rank": pair.get("rank"),
                    "pair_score": round(self._safe_float(pair.get("score"), 0.0), 4),
                    "sources": pair.get("sources") or [],
                    "features": self._parent_true_feature_names(pair.get("features") or {}),
                    "evidence": self._parent_clip_text(pair.get("evidence") or "", self._safe_int(config.get("pair_evidence_chars"), 360)),
                    "competing_parent_options": competing,
                    "competing_parent_count": len(competing),
                }
            )
        items.sort(key=lambda item: (self._safe_int(item.get("pair_rank"), 10**9), str(item.get("pair_id"))))
        return items

    def _parent_parse_critic_verifications(self, response: dict, critic_items: list[dict], config: dict) -> tuple[dict[str, dict], Counter]:
        stats = Counter()
        valid_ids = {item["pair_id"] for item in critic_items}
        raw = response.get("verifications") if isinstance(response, dict) else None
        if not isinstance(raw, list):
            stats["invalid_response_count"] += 1
            return {}, stats
        parsed = {}
        for item in raw:
            if not isinstance(item, dict):
                stats["invalid_verification_count"] += 1
                continue
            pair_id = str(item.get("pair_id") or "").strip()
            if pair_id not in valid_ids:
                stats["invalid_pair_id_count"] += 1
                continue
            verdict = self._parent_normalize_value(item.get("verdict") or "reject").replace(" ", "_").replace("-", "_")
            if verdict not in {"verify", "reject", "change_predicate"}:
                stats["invalid_verdict_count"] += 1
                continue
            predicate = self._parent_canonical_allowed_predicate(item.get("predicate"))
            failure_reason = self._parent_normalize_value(item.get("failure_reason") or "none").replace(" ", "_").replace("-", "_")
            confidence = self._parent_clamp(self._safe_float(item.get("confidence"), 0.0), 0.0, 1.0)
            parsed[pair_id] = {
                "pair_id": pair_id,
                "verdict": verdict,
                "predicate": predicate,
                "confidence": confidence,
                "failure_reason": failure_reason,
            }
            if verdict == "verify":
                stats["pass2_verified_count"] += 1
            elif verdict == "change_predicate":
                stats["change_predicate_count"] += 1
            else:
                stats["pass2_rejected_count"] += 1
            stats[f"failure_reason:{failure_reason}"] += 1
        stats["missing_verification_count"] += len(valid_ids - set(parsed))
        return parsed, stats

    def _parent_document_item_selection_enabled(self, config: dict) -> bool:
        return bool(config.get("enable_document_item_selection"))

    def _parent_document_item_selector_applicable(self, anchor_profile: dict | None, config: dict) -> bool:
        if not isinstance(anchor_profile, dict):
            return False
        doc_profile = self._parent_normalize_value(anchor_profile.get("doc_profile")).replace(" ", "_").replace("-", "_")
        return doc_profile in {"document_repository", "mixed"} and "document" in set(
            anchor_profile.get("allowed_anchor_targets") or []
        )

    def _parent_empty_document_item_selection(self, *, failed: bool = False) -> dict:
        return {
            "accepted_pair_ids": set(),
            "rejected_pair_ids": set(),
            "groups": [],
            "failed": failed,
        }

    def _parent_document_item_candidate_pairs(
        self, pairs: list[dict],
        document: dict,
        windows: list[dict],
        config: dict,
    ) -> list[dict]:
        max_candidates = max(1, self._safe_int(config.get("max_document_item_candidates_per_doc"), 120))
        candidates = []
        for pair in pairs:
            if self._parent_anchor_target_label(pair) != "document":
                continue
            item = dict(pair)
            item["_subject_appears_in_doc"] = self._parent_label_appears_in_context(pair.get("subject"), document, windows)
            item["_object_appears_in_doc"] = self._parent_label_appears_in_context(pair.get("object"), document, windows)
            candidates.append(item)
        candidates.sort(key=lambda pair: (self._safe_int(pair.get("rank"), 10**9), -self._parent_source_strength(pair)))
        return candidates[:max_candidates]

    def _parent_document_item_candidate_batches(self, candidates: list[dict], config: dict) -> list[list[dict]]:
        max_batch = max(1, self._safe_int(config.get("document_item_batch_candidate_count"), 36))
        grouped: dict[str, list[dict]] = defaultdict(list)
        for pair in candidates:
            base_label = self._parent_document_anchor_base_label(pair.get("subject")) or self._parent_normalize_label(pair.get("subject"))
            grouped[base_label].append(pair)
        ordered_groups = sorted(
            grouped.values(),
            key=lambda group: min(self._safe_int(pair.get("rank"), 10**9) for pair in group),
        )
        batches: list[list[dict]] = []
        current: list[dict] = []
        current_count = 0
        for group in ordered_groups:
            group = sorted(group, key=lambda pair: self._safe_int(pair.get("rank"), 10**9))
            if current and current_count + len(group) > max_batch:
                batches.append(current)
                current = []
                current_count = 0
            if len(group) > max_batch:
                for start in range(0, len(group), max_batch):
                    batches.append(group[start : start + max_batch])
                continue
            current.extend(group)
            current_count += len(group)
        if current:
            batches.append(current)
        return batches

    def _parent_parse_document_item_selection(self, response: dict, candidates: list[dict], config: dict) -> tuple[dict, Counter]:
        stats = Counter()
        selection = self._parent_empty_document_item_selection()
        valid_by_id = {pair["pair_id"]: pair for pair in candidates}
        base_by_pair = {
            pair["pair_id"]: self._parent_document_anchor_base_label(pair.get("subject")) or self._parent_normalize_label(pair.get("subject"))
            for pair in candidates
        }
        if isinstance(response, dict) and isinstance(response.get("accepted_document_items"), list):
            raw_items = response.get("accepted_document_items") or []
            normalized_groups = []
            for item in raw_items:
                if not isinstance(item, dict):
                    stats["invalid_document_item_group_count"] += 1
                    continue
                pair_id = str(item.get("pair_id") or "").strip()
                if pair_id not in valid_by_id:
                    stats["invalid_document_item_pair_id_count"] += 1
                    continue
                normalized_groups.append(
                    {
                        "base_label": item.get("base_label") or base_by_pair.get(pair_id),
                        "accepted_pair_ids": [pair_id],
                        "preferred_label": item.get("preferred_label"),
                        "confidence": item.get("confidence"),
                        "evidence_type": item.get("evidence_type"),
                        "reject_pair_ids": [],
                        "risk_tags": item.get("risk_tags") or [],
                    }
                )
            raw_groups = normalized_groups
        else:
            raw_groups = response.get("document_item_groups") if isinstance(response, dict) else None
        if not isinstance(raw_groups, list):
            stats["invalid_document_item_response_count"] += 1
            return selection, stats
        min_conf = self._safe_float(config.get("document_item_min_confidence"), 0.78)
        reject_evidence = {self._parent_normalize_value(item) for item in config.get("document_item_reject_evidence_types", ["weak"])}
        max_per_base_default = max(1, self._safe_int(config.get("max_document_item_variants_per_base"), 1))
        max_per_base_if_independent = max_per_base_default
        if bool(config.get("document_item_allow_two_independent_variants", True)):
            max_per_base_if_independent = max(max_per_base_default, 2)
        max_items = max(1, self._safe_int(config.get("max_document_items_per_doc"), 32))
        accepted_candidates = []
        rejected_ids = set()
        for group in raw_groups:
            if not isinstance(group, dict):
                stats["invalid_document_item_group_count"] += 1
                continue
            confidence = self._parent_clamp(self._safe_float(group.get("confidence"), 0.0), 0.0, 1.0)
            evidence_type = self._parent_normalize_value(group.get("evidence_type") or "weak").replace(" ", "_")
            risk_tags = self._parent_normalize_tags(group.get("risk_tags"))
            group_accepts = []
            for value in group.get("accepted_pair_ids") or []:
                pair_id = str(value or "").strip()
                if pair_id not in valid_by_id:
                    stats["invalid_document_item_pair_id_count"] += 1
                    continue
                if confidence < min_conf or evidence_type in reject_evidence or self._parent_forbidden_tag(risk_tags):
                    rejected_ids.add(pair_id)
                    continue
                group_accepts.append(
                    {
                        "pair_id": pair_id,
                        "base_label": base_by_pair.get(pair_id, ""),
                        "preferred_label": self._parent_clean_label(group.get("preferred_label") or valid_by_id[pair_id].get("subject")),
                        "confidence": confidence,
                        "evidence_type": evidence_type,
                        "risk_tags": risk_tags,
                        "rank": self._safe_int(valid_by_id[pair_id].get("rank"), 10**9),
                        "independent_variants": "independent_variants" in risk_tags
                        or "multiple_listed_variants" in risk_tags,
                    }
                )
            for value in group.get("reject_pair_ids") or []:
                pair_id = str(value or "").strip()
                if pair_id in valid_by_id:
                    rejected_ids.add(pair_id)
            accepted_candidates.extend(group_accepts)
            selection["groups"].append(
                {
                    "base_label": self._parent_clean_label(group.get("base_label")),
                    "accepted_pair_ids": [item["pair_id"] for item in group_accepts],
                    "preferred_label": self._parent_clean_label(group.get("preferred_label")),
                    "confidence": confidence,
                    "evidence_type": evidence_type,
                    "risk_tags": risk_tags,
                }
            )
        by_base: dict[str, list[dict]] = defaultdict(list)
        for item in accepted_candidates:
            by_base[item["base_label"]].append(item)
        controlled = []
        for items in by_base.values():
            items.sort(key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), item.get("rank", 10**9)))
            limit = max_per_base_if_independent if any(item.get("independent_variants") for item in items) else max_per_base_default
            controlled.extend(items[:limit])
            if len(items) > limit:
                stats["document_item_variant_trimmed_count"] += len(items) - limit
        controlled.sort(key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), item.get("rank", 10**9)))
        if len(controlled) > max_items:
            stats["document_item_variant_trimmed_count"] += len(controlled) - max_items
            controlled = controlled[:max_items]
        accepted_ids = {item["pair_id"] for item in controlled}
        selection["accepted_pair_ids"] = accepted_ids
        selection["rejected_pair_ids"] = rejected_ids | (set(valid_by_id) - accepted_ids)
        stats["document_item_raw_selected_count"] += len(accepted_ids)
        stats["document_item_raw_rejected_count"] += len(selection["rejected_pair_ids"])
        return selection, stats

    def _parent_merge_document_item_selections(self, selections: list[dict], candidates: list[dict], config: dict) -> tuple[dict, Counter]:
        stats = Counter()
        merged = self._parent_empty_document_item_selection(failed=bool(candidates) and not selections)
        valid_by_id = {pair["pair_id"]: pair for pair in candidates}
        conf_by_pair: dict[str, float] = {}
        group_rows = []
        for selection in selections:
            for group in selection.get("groups") or []:
                if not isinstance(group, dict):
                    continue
                confidence = self._parent_clamp(self._safe_float(group.get("confidence"), 0.0), 0.0, 1.0)
                accepted_ids = []
                for pair_id in group.get("accepted_pair_ids") or []:
                    pair_id = str(pair_id or "").strip()
                    if pair_id not in valid_by_id:
                        continue
                    accepted_ids.append(pair_id)
                    conf_by_pair[pair_id] = max(confidence, conf_by_pair.get(pair_id, 0.0))
                if accepted_ids:
                    row = dict(group)
                    row["accepted_pair_ids"] = accepted_ids
                    group_rows.append(row)
        max_per_base_default = max(1, self._safe_int(config.get("max_document_item_variants_per_base"), 1))
        max_per_base_if_independent = max_per_base_default
        if bool(config.get("document_item_allow_two_independent_variants", True)):
            max_per_base_if_independent = max(max_per_base_default, 2)
        max_items = max(1, self._safe_int(config.get("max_document_items_per_doc"), 32))
        accepted_candidates = []
        for pair_id, confidence in conf_by_pair.items():
            pair = valid_by_id[pair_id]
            base_label = self._parent_document_anchor_base_label(pair.get("subject")) or self._parent_normalize_label(pair.get("subject"))
            accepted_candidates.append(
                {
                    "pair_id": pair_id,
                    "base_label": base_label,
                    "rank": self._safe_int(pair.get("rank"), 10**9),
                    "confidence": confidence,
                    "independent_variants": False,
                }
            )
        by_base: dict[str, list[dict]] = defaultdict(list)
        for item in accepted_candidates:
            by_base[item["base_label"]].append(item)
        controlled = []
        for items in by_base.values():
            items.sort(key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), item.get("rank", 10**9)))
            limit = max_per_base_if_independent if any(item.get("independent_variants") for item in items) else max_per_base_default
            controlled.extend(items[:limit])
            if len(items) > limit:
                stats["document_item_variant_trimmed_count"] += len(items) - limit
        controlled.sort(key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), item.get("rank", 10**9)))
        if len(controlled) > max_items:
            stats["document_item_variant_trimmed_count"] += len(controlled) - max_items
            controlled = controlled[:max_items]
        accepted_ids = {item["pair_id"] for item in controlled}
        merged["accepted_pair_ids"] = accepted_ids
        merged["rejected_pair_ids"] = set(valid_by_id) - accepted_ids
        merged["groups"] = group_rows
        stats["document_item_selected_count"] += len(accepted_ids)
        stats["document_item_rejected_count"] += len(merged["rejected_pair_ids"])
        return merged, stats

    def _parent_forbidden_tag(self, tags: list[str]) -> bool:
        return bool(set(tags) & {"alias_only", "generated_alias", "unsupported", "not_document_item", "too_broad"})

    def _parent_second_chance_enabled(self, config: dict) -> bool:
        return bool(config.get("enable_second_chance_verifier"))

    def _parent_build_second_chance_candidates(
        self, *,
        doc_id: str,
        pairs: list[dict],
        groups_by_pair: dict[str, dict],
        pass1_selected: dict[str, dict],
        verifications: dict[str, dict],
        accepted_triples: list[dict],
        document_item_selection: dict,
        anchor_profile: dict | None,
        config: dict,
    ) -> list[dict]:
        accepted_pair_ids = {item.get("pair_id") for item in accepted_triples if item.get("pair_id")}
        accepted_by_subject: dict[str, list[dict]] = defaultdict(list)
        for triple in accepted_triples:
            accepted_by_subject[self._parent_normalize_label(triple.get("subject"))].append(
                {"object": triple.get("object"), "predicate": triple.get("predicate"), "pair_rank": triple.get("pair_rank")}
            )
        candidates = []
        max_rank = self._safe_int(config.get("second_chance_max_rank"), 120)
        free_rank = self._safe_int(config.get("second_chance_free_rank"), 80)
        max_candidates = max(1, self._safe_int(config.get("max_second_chance_candidates_per_doc"), 40))
        for pair in pairs:
            pair_id = pair["pair_id"]
            if pair_id in accepted_pair_ids:
                continue
            rank = self._safe_int(pair.get("rank"), 10**9)
            if rank > max_rank:
                continue
            has_signal = self._parent_pair_has_second_chance_signal(pair)
            if rank > free_rank and not has_signal:
                continue
            if self._parent_second_chance_high_risk_pair(pair):
                continue
            if not (has_signal or self._parent_second_chance_parent_like(pair, config)):
                continue
            if self._parent_document_item_gate_required(pair, anchor_profile, config):
                if pair_id not in set(document_item_selection.get("accepted_pair_ids") or []):
                    continue
            group = groups_by_pair.get(pair_id) or {}
            competing = []
            for option in group.get("object_options") or []:
                if option.get("pair_id") == pair_id:
                    continue
                competing.append(
                    {
                        "pair_id": option.get("pair_id"),
                        "object": option.get("object"),
                        "rank": option.get("rank"),
                        "sources": option.get("sources") or [],
                        "features": option.get("features") or [],
                    }
                )
            item = self._parent_prompt_pair(pair, config)
            item.update(
                {
                    "anchor_target": self._parent_anchor_target_label(pair),
                    "predicate_hint": self._parent_second_chance_predicate_hint(pair, anchor_profile),
                    "prior_pass1": pass1_selected.get(pair_id),
                    "prior_pass2": verifications.get(pair_id),
                    "accepted_parents_for_subject": accepted_by_subject.get(self._parent_normalize_label(pair.get("subject")), []),
                    "competing_parent_options": competing,
                    "competing_parent_count": len(competing),
                    "source_strength": round(self._parent_source_strength(pair), 3),
                }
            )
            candidates.append(item)
        candidates.sort(
            key=lambda item: (
                self._safe_int(item.get("rank"), 10**9),
                -self._safe_float(item.get("source_strength"), 0.0),
                self._parent_normalize_label(item.get("object")),
            )
        )
        return candidates[:max_candidates]

    def _parent_parse_second_chance_decisions(self, response: dict, candidates: list[dict], config: dict) -> tuple[dict[str, dict], Counter]:
        stats = Counter()
        valid_ids = {item["pair_id"] for item in candidates}
        raw = response.get("second_chance_decisions") if isinstance(response, dict) else None
        if not isinstance(raw, list):
            stats["invalid_second_chance_response_count"] += 1
            return {}, stats
        parsed = {}
        for item in raw:
            if not isinstance(item, dict):
                stats["invalid_second_chance_decision_count"] += 1
                continue
            pair_id = str(item.get("pair_id") or "").strip()
            if pair_id not in valid_ids:
                stats["invalid_second_chance_pair_id_count"] += 1
                continue
            decision = self._parent_normalize_value(item.get("decision") or "reject").replace(" ", "_").replace("-", "_")
            if decision not in {"accept", "reject"}:
                stats["invalid_second_chance_decision_label_count"] += 1
                decision = "reject"
            predicate = self._parent_canonical_allowed_predicate(item.get("predicate"))
            confidence = self._parent_clamp(self._safe_float(item.get("confidence"), 0.0), 0.0, 1.0)
            directness = self._parent_canonical_directness(item.get("directness") or "unsupported")
            evidence_type = self._parent_normalize_value(item.get("evidence_type") or "weak").replace(" ", "_")
            risk_tags = self._parent_normalize_tags(item.get("risk_tags"))
            parsed[pair_id] = {
                "pair_id": pair_id,
                "decision": decision,
                "predicate": predicate,
                "confidence": confidence,
                "directness": directness,
                "evidence_type": evidence_type,
                "risk_tags": risk_tags,
            }
            if decision == "accept":
                stats["second_chance_model_accept_count"] += 1
            else:
                stats["second_chance_model_reject_count"] += 1
        stats["second_chance_missing_decision_count"] += len(valid_ids - set(parsed))
        return parsed, stats

    def _parent_pair_has_second_chance_signal(self, pair: dict) -> bool:
        names = set(pair.get("sources") or []) | self._parent_feature_name_set(pair.get("features"))
        return bool(names & self._second_chance_strong_signals)

    def _parent_second_chance_high_risk_pair(self, pair: dict) -> bool:
        names = set(pair.get("sources") or []) | self._parent_feature_name_set(pair.get("features"))
        return bool(names & {"reverse_reserve", "self_alias_reserve", "alias_only"})

    def _parent_second_chance_parent_like(self, pair: dict, config: dict) -> bool:
        if self._parent_anchor_target_label(pair):
            return True
        object_norm = self._parent_normalize_label(pair.get("object"))
        if not object_norm:
            return False
        max_tokens = max(1, self._safe_int(config.get("second_chance_max_object_tokens"), 7))
        if len(object_norm.split()) <= max_tokens:
            return True
        return self._parent_pair_has_second_chance_signal(pair, config)

    def _parent_second_chance_predicate_hint(self, pair: dict, anchor_profile: dict | None) -> str:
        policy = self._parent_profile_anchor_policy_predicate(pair, anchor_profile)
        if policy:
            return policy
        if self._parent_anchor_target_label(pair) == "document" or self._parent_is_file_like_label(pair.get("subject")):
            return "instance-of"
        return "is-a"

    def _assemble_parent_selection_record(
        self, *,
        doc_id: str,
        pairs: list[dict],
        pass1_selected: dict[str, dict],
        verifications: dict[str, dict],
        groups_by_pair: dict[str, dict],
        subject_roles: dict[str, str],
        config: dict,
        anchor_profile: dict | None = None,
        document_item_selection: dict | None = None,
        second_chance_candidates: list[dict] | None = None,
        second_chance_decisions: dict[str, dict] | None = None,
    ) -> tuple[dict, dict, Counter]:
        stats = Counter()
        accepted, base_stats = self._parent_collect_base_verified_triples(
            pairs=pairs,
            pass1_selected=pass1_selected,
            verifications=verifications,
            groups_by_pair=groups_by_pair,
            subject_roles=subject_roles,
            config=config,
            anchor_profile=anchor_profile,
            document_item_selection=document_item_selection,
        )
        stats.update(base_stats)
        if second_chance_candidates and second_chance_decisions is not None:
            sc_triples, sc_stats = self._parent_second_chance_decisions_to_triples(
                candidates=second_chance_candidates,
                decisions=second_chance_decisions,
                accepted_triples=accepted,
                groups_by_pair=groups_by_pair,
                document_item_selection=document_item_selection or self._parent_empty_document_item_selection(),
                anchor_profile=anchor_profile,
                config=config,
            )
            accepted.extend(sc_triples)
            stats.update(sc_stats)
        if self._safe_int(config.get("max_document_anchor_variants_per_base"), 0) > 0:
            accepted, variant_stats = self._parent_apply_document_anchor_variant_control(accepted, config)
            stats.update(variant_stats)
        deduped = self._parent_dedupe_triples(accepted)
        max_verified = self._safe_int(config.get("max_verified_triples_per_doc"), 35)
        if max_verified > 0 and len(deduped) > max_verified:
            stats["cap_trimmed_count"] += len(deduped) - max_verified
            deduped = deduped[:max_verified]
        primitive = [[item["subject"], item["predicate"], item["object"]] for item in deduped]
        record = {
            "id": doc_id,
            "primitive_ontology_triples": primitive,
            "verified_triples": deduped,
            "candidate_triples": [],
        }
        doc_diag = {
            "accepted_is_a": sum(1 for item in deduped if item["predicate"] == "is-a"),
            "accepted_instance_of": sum(1 for item in deduped if item["predicate"] == "instance-of"),
            "rejected_count": len(pass1_selected) - len(deduped),
            "output_triple_count": len(deduped),
            "pass1_selected_count": len(pass1_selected),
            "pass2_verification_count": len(verifications),
            "document_anchor_verified_count": sum(
                1 for item in deduped if item.get("anchor_target") == "document"
            ),
            "product_or_service_anchor_verified_count": sum(
                1 for item in deduped if item.get("anchor_target") == "product or service"
            ),
            "system_anchor_verified_count": sum(1 for item in deduped if item.get("anchor_target") == "system"),
            "anchor_recovered_count": sum(1 for item in deduped if item.get("profile_recovered")),
            "document_item_candidate_count": stats.get("document_item_candidate_count", 0),
            "document_item_selected_count": stats.get("document_item_selected_count", 0),
            "document_item_rejected_count": stats.get("document_item_rejected_count", 0),
            "second_chance_candidate_count": stats.get("second_chance_candidate_count", 0),
            "second_chance_accepted_count": stats.get("second_chance_accepted_count", 0),
            "second_chance_rejected_count": stats.get("second_chance_rejected_count", 0),
        }
        stats["rejected_count"] += max(0, len(pass1_selected) - len(deduped))
        stats["output_triple_count"] += len(deduped)
        return record, doc_diag, stats

    def _parent_collect_base_verified_triples(
        self, *,
        pairs: list[dict],
        pass1_selected: dict[str, dict],
        verifications: dict[str, dict],
        groups_by_pair: dict[str, dict],
        subject_roles: dict[str, str],
        config: dict,
        anchor_profile: dict | None = None,
        document_item_selection: dict | None = None,
    ) -> tuple[list[dict], Counter]:
        stats = Counter()
        pairs_by_id = {pair["pair_id"]: pair for pair in pairs}
        accepted = []
        for pair_id, edge in pass1_selected.items():
            pair = pairs_by_id.get(pair_id)
            if pair is None:
                stats["skip:missing_pair"] += 1
                continue
            if self._parent_document_item_gate_required(pair, anchor_profile, config):
                accepted_doc_items = set((document_item_selection or {}).get("accepted_pair_ids") or [])
                if pair_id not in accepted_doc_items:
                    stats["skip:document_item_selector_reject"] += 1
                    stats["document_item_selector_gate_reject_count"] += 1
                    stats[f"anchor_reject_reason:document:document_item_selector_reject"] += 1  # noqa: F541
                    continue
            verification = verifications.get(pair_id)
            if verification is None:
                stats["skip:missing_verification"] += 1
                continue
            triple, reason = self._verified_parent_edge_to_triple(
                pair=pair,
                edge=edge,
                verification=verification,
                group=groups_by_pair.get(pair_id, {}),
                subject_role=subject_roles.get(pair_id, "unknown"),
                config=config,
                anchor_profile=anchor_profile,
            )
            if triple is None:
                stats[f"skip:{reason}"] += 1
                if reason == "anchor_evidence_fail":
                    stats["anchor_evidence_fail_count"] += 1
                if reason == "product_anchor_gate_fail":
                    stats["product_anchor_gate_fail_count"] += 1
                target = self._parent_anchor_target_label(pair)
                if target:
                    stats[f"anchor_reject_reason:{self._parent_anchor_key(target)}:{reason}"] += 1
                continue
            accepted.append(triple)
            stats[f"accepted:{triple['predicate']}"] += 1
            target = self._parent_anchor_target_label(pair)
            if target:
                stats[f"{self._parent_anchor_key(target)}_anchor_verified_count"] += 1
                if triple.get("profile_recovered"):
                    stats["anchor_recovered_count"] += 1
                    stats[f"anchor_recovered:{target}"] += 1
            if triple["predicate"] == "is-a" and "parenthetical_variant" in set(triple.get("pair_features") or []):
                stats["state_variant_is_a_count"] += 1
            for source in triple.get("pair_sources") or []:
                stats[f"accepted_source:{source}"] += 1
        return accepted, stats

    def _parent_document_item_gate_required(self, pair: dict, anchor_profile: dict | None, config: dict) -> bool:
        if not self._parent_document_item_selection_enabled(config):
            return False
        if self._parent_anchor_target_label(pair) != "document":
            return False
        return self._parent_document_item_selector_applicable(anchor_profile, config)

    def _parent_second_chance_decisions_to_triples(
        self, *,
        candidates: list[dict],
        decisions: dict[str, dict],
        accepted_triples: list[dict],
        groups_by_pair: dict[str, dict],
        document_item_selection: dict,
        anchor_profile: dict | None,
        config: dict,
    ) -> tuple[list[dict], Counter]:
        stats = Counter()
        accepted_subjects: dict[str, list[dict]] = defaultdict(list)
        for triple in accepted_triples:
            accepted_subjects[self._parent_normalize_label(triple.get("subject"))].append(triple)
        accepted = []
        pairs_by_id = {item["pair_id"]: item for item in candidates}
        for pair_id, candidate in pairs_by_id.items():
            decision = decisions.get(pair_id)
            if decision is None:
                stats["second_chance_rejected_count"] += 1
                stats["second_chance_reject_reason:missing_decision"] += 1
                continue
            triple, reason = self._parent_second_chance_decision_to_triple(
                pair=candidate,
                decision=decision,
                group=groups_by_pair.get(pair_id, {}),
                existing_subject_parents=accepted_subjects.get(self._parent_normalize_label(candidate.get("subject")), []),
                document_item_selection=document_item_selection,
                anchor_profile=anchor_profile,
                config=config,
            )
            if triple is None:
                stats["second_chance_rejected_count"] += 1
                stats[f"second_chance_reject_reason:{reason}"] += 1
                continue
            accepted.append(triple)
            accepted_subjects[self._parent_normalize_label(triple.get("subject"))].append(triple)
        accepted.sort(key=self._parent_triple_sort_key)
        max_added = self._safe_int(config.get("max_second_chance_triples_per_doc"), 12)
        if max_added > 0 and len(accepted) > max_added:
            stats["second_chance_cap_trimmed_count"] += len(accepted) - max_added
            accepted = accepted[:max_added]
        for triple in accepted:
            stats["second_chance_accepted_count"] += 1
            stats[f"accepted:{triple['predicate']}"] += 1
            stats[f"second_chance_accepted_{triple['predicate'].replace('-', '_')}_count"] += 1
            target = triple.get("anchor_target")
            if target:
                stats[f"{self._parent_anchor_key(target)}_anchor_verified_count"] += 1
            for source in triple.get("pair_sources") or []:
                stats[f"accepted_source:{source}"] += 1
                stats[f"second_chance_source:{source}"] += 1
        return accepted, stats

    def _parent_second_chance_decision_to_triple(
        self, *,
        pair: dict,
        decision: dict,
        group: dict,
        existing_subject_parents: list[dict],
        document_item_selection: dict,
        anchor_profile: dict | None,
        config: dict,
    ) -> tuple[dict | None, str]:
        if decision.get("decision") != "accept":
            return None, "model_reject"
        confidence = self._parent_clamp(self._safe_float(decision.get("confidence"), 0.0), 0.0, 1.0)
        if confidence < self._safe_float(config.get("second_chance_min_confidence"), 0.86):
            return None, "low_confidence"
        directness = self._parent_canonical_directness(decision.get("directness") or "unsupported")
        if directness != "direct":
            return None, directness or "not_direct"
        evidence_type = self._parent_normalize_value(decision.get("evidence_type") or "weak").replace(" ", "_")
        if evidence_type in {self._parent_normalize_value(item).replace(" ", "_") for item in config.get("second_chance_reject_evidence_types", ["weak"])}:
            return None, "weak_evidence"
        risk_tags = self._parent_normalize_tags(decision.get("risk_tags"))
        forbidden = {self._parent_normalize_value(item).replace(" ", "_") for item in config.get("second_chance_forbidden_risk_tags", ["too_broad", "reverse", "alias_only", "unsupported"])}
        if set(risk_tags) & forbidden:
            return None, "risk_" + sorted(set(risk_tags) & forbidden)[0]
        predicate = self._parent_canonical_allowed_predicate(decision.get("predicate"))
        if predicate not in {"is-a", "instance-of"}:
            return None, "invalid_predicate"
        policy_predicate = self._parent_profile_anchor_policy_predicate(pair, anchor_profile)
        if policy_predicate:
            predicate = policy_predicate
        if self._parent_document_item_gate_required(pair, anchor_profile, config):
            if pair["pair_id"] not in set(document_item_selection.get("accepted_pair_ids") or []):
                return None, "document_item_selector_reject"
        target = self._parent_anchor_target_label(pair)
        if target in {"document", "product or service", "system"}:
            if not self._parent_profile_anchor_edge_allowed(pair, group, predicate, anchor_profile, config):
                return None, "product_anchor_gate_fail" if target == "product or service" else "anchor_evidence_fail"
        elif self._parent_anchor_requires_real_evidence(pair) and not self._parent_pair_has_real_anchor_evidence(pair):
            return None, "anchor_evidence_fail"
        if existing_subject_parents and bool(config.get("second_chance_reject_existing_parent_without_multi_tag", True)):
            multi_tags = {"multi_inheritance", "multiple_direct_parent", "co_direct_parent", "independent_direct_parent"}
            if not (set(risk_tags) & multi_tags):
                return None, "existing_parent"
        subject = self._parent_clean_label(pair.get("subject"))
        object_label = self._parent_clean_label(pair.get("object"))
        if not subject or not object_label:
            return None, "empty_endpoint"
        if self._parent_normalize_label(subject) == self._parent_normalize_label(object_label):
            return None, "same_endpoint"
        return (
            {
                "subject": subject,
                "predicate": predicate,
                "object": object_label,
                "confidence": round(confidence, 4),
                "second_chance_confidence": round(confidence, 4),
                "second_chance_reason": evidence_type,
                "directness": directness,
                "evidence_type": evidence_type,
                "failure_reason": "second_chance_verified",
                "anchor_profile": (anchor_profile or {}).get("doc_profile"),
                "anchor_target": target,
                "profile_recovered": False,
                "subject_role": "unknown",
                "competing_parent_count": max(0, len(group.get("object_options") or []) - 1),
                "pair_id": pair["pair_id"],
                "pair_rank": pair["rank"],
                "pair_score": round(self._safe_float(pair.get("pair_score", pair.get("score")), 0.0), 4),
                "pair_sources": pair.get("sources") or [],
                "pair_features": pair.get("features") if isinstance(pair.get("features"), list) else self._parent_true_feature_names(pair.get("features") or {}),
                "evidence": self._parent_clip_text(pair.get("evidence") or "", 360),
                "decision_source": "second_chance_verifier",
            },
            "",
        )

    def _verified_parent_edge_to_triple(
        self, *,
        pair: dict,
        edge: dict,
        verification: dict,
        group: dict,
        subject_role: str,
        config: dict,
        anchor_profile: dict | None = None,
    ) -> tuple[dict | None, str]:
        verdict = verification.get("verdict")
        profile_recovered = False
        if verdict not in {"verify", "change_predicate"}:
            if not self._parent_can_recover_anchor_reject(
                pair=pair,
                edge=edge,
                verification=verification,
                anchor_profile=anchor_profile,
                config=config,
            ):
                return None, f"critic_{verification.get('failure_reason') or 'reject'}"
            profile_recovered = True
            verdict = "verify"
            verification = dict(verification)
            verification["predicate"] = self._parent_profile_anchor_policy_predicate(pair, anchor_profile) or edge.get("predicate")
            verification["confidence"] = min(
                self._safe_float(edge.get("confidence"), 0.0),
                self._safe_float((anchor_profile or {}).get("confidence"), 0.0),
                self._safe_float(config.get("anchor_recovery_confidence_cap"), 0.82),
            )
            verification["failure_reason"] = "profile_recovered_too_broad"
        if verdict not in {"verify", "change_predicate"}:
            return None, f"critic_{verification.get('failure_reason') or 'reject'}"
        failure_reason = verification.get("failure_reason") or "none"
        if failure_reason not in {"none", "", "profile_recovered_too_broad"} and verdict != "change_predicate":
            return None, f"critic_{failure_reason}"
        if verdict == "change_predicate" and failure_reason not in {"none", "", "wrong_predicate"}:
            return None, f"critic_{failure_reason}"
        confidence = self._parent_clamp(self._safe_float(verification.get("confidence"), 0.0), 0.0, 1.0)
        if confidence < self._safe_float(config.get("min_accept_confidence"), 0.74):
            return None, "low_confidence"
        predicate = self._parent_canonical_allowed_predicate(verification.get("predicate")) or edge.get("predicate")
        if predicate not in {"is-a", "instance-of"}:
            return None, "invalid_predicate"
        policy_predicate = self._parent_profile_anchor_policy_predicate(pair, anchor_profile)
        if policy_predicate and self._parent_profile_anchor_edge_allowed(pair, group, policy_predicate, anchor_profile, config):
            predicate = policy_predicate
        directness = self._parent_canonical_directness(edge.get("directness") or "")
        if directness and directness != "direct":
            return None, f"not_direct_{directness}"
        target = self._parent_anchor_target_label(pair)
        if self._parent_anchor_requires_real_evidence(pair) and not self._parent_pair_has_real_anchor_evidence(pair):
            if not self._parent_profile_anchor_edge_allowed(pair, group, predicate, anchor_profile, config):
                return None, "product_anchor_gate_fail" if target == "product or service" else "anchor_evidence_fail"
        elif target in {"document", "product or service"} and anchor_profile and not self._parent_profile_anchor_edge_allowed(
            pair, group, predicate, anchor_profile, config
        ):
            return None, "product_anchor_gate_fail" if target == "product or service" else "anchor_evidence_fail"
        subject = self._parent_clean_label(pair.get("subject"))
        object_label = self._parent_clean_label(pair.get("object"))
        if not subject or not object_label:
            return None, "empty_endpoint"
        if self._parent_normalize_label(subject) == self._parent_normalize_label(object_label):
            return None, "same_endpoint"
        return (
            {
                "subject": subject,
                "predicate": predicate,
                "object": object_label,
                "confidence": round(confidence, 4),
                "pass1_confidence": round(self._safe_float(edge.get("confidence"), 0.0), 4),
                "pass2_confidence": round(confidence, 4),
                "directness": directness or "direct",
                "evidence_type": edge.get("evidence_type") or "weak",
                "failure_reason": failure_reason,
                "anchor_profile": (anchor_profile or {}).get("doc_profile"),
                "anchor_target": target,
                "profile_recovered": profile_recovered,
                "subject_role": subject_role,
                "competing_parent_count": max(0, len(group.get("object_options") or []) - 1),
                "pair_id": pair["pair_id"],
                "pair_rank": pair["rank"],
                "pair_score": round(self._safe_float(pair.get("score"), 0.0), 4),
                "pair_sources": pair.get("sources") or [],
                "pair_features": self._parent_true_feature_names(pair.get("features") or {}),
                "evidence": self._parent_clip_text(pair.get("evidence") or "", 360),
                "decision_source": "anchor_aware_critic" if anchor_profile else "direct_edge_critic",
            },
            "",
        )

    def _parent_dedupe_triples(self, items: list[dict]) -> list[dict]:
        best: dict[tuple[str, str, str], dict] = {}
        for item in items:
            key = (self._parent_normalize_label(item["subject"]), item["predicate"], self._parent_normalize_label(item["object"]))
            current = best.get(key)
            if current is None or self._parent_triple_sort_key(item) < self._parent_triple_sort_key(current):
                best[key] = item
        return sorted(best.values(), key=self._parent_triple_sort_key)

    def _parent_apply_document_anchor_variant_control(self, items: list[dict], config: dict) -> tuple[list[dict], Counter]:
        max_variants = max(1, self._safe_int(config.get("max_document_anchor_variants_per_base"), 2))
        stats = Counter()
        grouped: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        passthrough = []
        for item in items:
            if item.get("anchor_target") == "document" and item.get("predicate") == "instance-of":
                key = (
                    self._parent_document_anchor_base_label(item.get("subject")),
                    item.get("predicate", ""),
                    self._parent_normalize_label(item.get("object")),
                )
                if key[0] and key[2]:
                    grouped[key].append(item)
                    continue
            passthrough.append(item)
        controlled = list(passthrough)
        for group_items in grouped.values():
            if len(group_items) <= max_variants:
                controlled.extend(group_items)
                continue
            kept = sorted(group_items, key=self._parent_document_anchor_variant_sort_key)[:max_variants]
            controlled.extend(kept)
            stats["document_anchor_variant_trimmed_count"] += len(group_items) - len(kept)
        return controlled, stats

    def _parent_document_anchor_variant_sort_key(self, item: dict) -> tuple:
        return (
            -self._safe_float(item.get("confidence"), 0.0),
            self._safe_int(item.get("pair_rank"), 10**9),
            0 if self._parent_is_file_like_label(item.get("subject")) else 1,
            self._parent_normalize_label(item.get("subject")),
        )

    def _parent_triple_sort_key(self, item: dict) -> tuple:
        return (-self._safe_float(item.get("confidence"), 0.0), self._safe_int(item.get("pair_rank"), 10**9), item.get("predicate", ""))

    def _parent_prepare_pairs(self, doc_id: str, pair_record: dict) -> list[dict]:
        pairs = []
        for index, item in enumerate(pair_record.get("pairs") or [], start=1):
            if not isinstance(item, dict):
                continue
            pair = dict(item)
            rank = self._safe_int(pair.get("rank"), index)
            pair["rank"] = rank
            pair["pair_id"] = f"{doc_id}#{rank}"
            pair["doc_id"] = doc_id
            pair["subject"] = self._parent_clean_label(pair.get("subject"))
            pair["object"] = self._parent_clean_label(pair.get("object"))
            if pair["subject"] and pair["object"]:
                pairs.append(pair)
        pairs.sort(key=lambda item: self._safe_int(item.get("rank"), 10**9))
        return pairs

    def _parent_triple_cache_key_for_kind(self, kind: str, doc_id: str, batch_index: int, prompt: str, config: dict) -> str:
        payload = {
            "kind": kind,
            "prompt_version": config.get("llm_parent_selection_prompt_version"),
            "model": config.get("model"),
            "thinking_type": config.get("thinking_type"),
            "doc_id": doc_id,
            "batch_index": batch_index,
            "prompt": prompt,
            "max_pairs_for_llm_per_doc": config.get("max_pairs_for_llm_per_doc"),
            "subject_group_batch_size": config.get("subject_group_batch_size"),
            "critic_batch_size": config.get("critic_batch_size"),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _parent_canonical_allowed_predicate(self, value) -> str | None:
        text = self._parent_normalize_value(value).replace("_", " ")
        compact = text.replace(" ", "").replace("-", "")
        aliases = {
            "is a": "is-a",
            "is-a": "is-a",
            "isa": "is-a",
            "subclass": "is-a",
            "subclass of": "is-a",
            "subclassof": "is-a",
            "instance of": "instance-of",
            "instance-of": "instance-of",
            "instanceof": "instance-of",
        }
        return aliases.get(text) or aliases.get(compact)

    def _parent_canonical_directness(self, value) -> str:
        text = self._parent_normalize_value(value).replace("_", " ")
        compact = text.replace(" ", "").replace("-", "")
        aliases = {
            "direct": "direct",
            "directedge": "direct",
            "closestdirect": "direct",
            "too broad": "too_broad",
            "toobroad": "too_broad",
            "broad": "too_broad",
            "transitive": "too_broad",
            "associated": "associated",
            "related": "associated",
            "reverse": "reverse",
            "alias": "alias_only",
            "alias only": "alias_only",
            "aliasonly": "alias_only",
            "unsupported": "unsupported",
            "none": "unsupported",
        }
        return aliases.get(text) or aliases.get(compact) or text.replace(" ", "_").replace("-", "_")

    def _parent_normalize_tags(self, value) -> list[str]:
        if not isinstance(value, list):
            return []
        return [self._parent_normalize_value(item).replace(" ", "_").replace("-", "_") for item in value if self._parent_normalize_value(item)]

    def _parent_anchor_requires_real_evidence(self, pair: dict) -> bool:
        object_norm = self._parent_normalize_label(pair.get("object"))
        sources = set(pair.get("sources") or [])
        return object_norm in {"document", "product or service", "system"} or "downstream_parent_anchor" in sources

    def _parent_anchor_key(self, target: str | None) -> str:
        return str(target or "unknown").replace(" ", "_").replace("-", "_")

    def _parent_profile_anchor_policy_predicate(self, pair: dict, anchor_profile: dict | None) -> str | None:
        target = self._parent_anchor_target_label(pair)
        if not target or not isinstance(anchor_profile, dict):
            return None
        if target not in set(anchor_profile.get("allowed_anchor_targets") or []):
            return None
        predicate = (anchor_profile.get("predicate_policy") or {}).get(target)
        return self._parent_canonical_allowed_predicate(predicate)

    def _parent_profile_anchor_edge_allowed(
        self, pair: dict,
        group: dict,
        predicate: str,
        anchor_profile: dict | None,
        config: dict,
    ) -> bool:
        target = self._parent_anchor_target_label(pair)
        if not target or not isinstance(anchor_profile, dict):
            return False
        if target not in set(anchor_profile.get("allowed_anchor_targets") or []):
            return False
        if self._safe_float(anchor_profile.get("confidence"), 0.0) < self._safe_float(config.get("anchor_profile_min_confidence"), 0.72):
            return False
        if not bool(anchor_profile.get("anchor_fanout_allowed")):
            return False
        doc_profile = self._parent_normalize_value(anchor_profile.get("doc_profile")).replace(" ", "_").replace("-", "_")
        policy_predicate = self._parent_profile_anchor_policy_predicate(pair, anchor_profile)
        if policy_predicate and predicate != policy_predicate:
            return False
        subject_in_doc = bool(group.get("subject_appears_in_doc"))
        evidence_ok = self._parent_pair_has_real_anchor_evidence(pair)
        sources = set(pair.get("sources") or [])
        features = self._parent_feature_name_set(pair.get("features"))
        strong_anchor_source = "downstream_parent_anchor" in sources and (
            "llm_selected" in sources or "llm_added" in sources or "explicit_parent_after_cue" in features
        )
        if target == "document":
            if doc_profile not in {"document_repository", "mixed"}:
                return False
            if predicate != "instance-of":
                return False
            file_alias_policy = str(anchor_profile.get("file_alias_policy") or "")
            return bool(
                subject_in_doc
                or evidence_ok
                or (self._parent_is_file_like_label(pair.get("subject")) and file_alias_policy != "reject_generated_alias" and strong_anchor_source)
            )
        if target == "product or service":
            if doc_profile not in {"product_service_catalog", "mixed"}:
                return False
            if predicate != "is-a":
                return False
            if bool(config.get("product_anchor_require_llm_selected_or_explicit")) and not self._parent_product_anchor_has_strong_signal(pair):
                return False
            return bool(subject_in_doc or evidence_ok or strong_anchor_source)
        if target == "system":
            if doc_profile not in {"mixed", "ordinary_taxonomy"}:
                return False
            return bool(subject_in_doc or evidence_ok)
        return False

    def _parent_product_anchor_has_strong_signal(self, pair: dict) -> bool:
        sources = set(pair.get("sources") or [])
        features = self._parent_feature_name_set(pair.get("features"))
        if "llm_selected" in sources or "llm_added" in sources:
            return True
        explicit_features = {
            "explicit_parent_after_cue",
            "explicit_parent_before_cue",
            "same_window_parent_expansion",
        }
        return bool(features & explicit_features)

    def _parent_can_recover_anchor_reject(
        self, *,
        pair: dict,
        edge: dict,
        verification: dict,
        anchor_profile: dict | None,
        config: dict,
    ) -> bool:
        target = self._parent_anchor_target_label(pair)
        if target != "product or service":
            return False
        if not isinstance(anchor_profile, dict):
            return False
        doc_profile = self._parent_normalize_value(anchor_profile.get("doc_profile")).replace(" ", "_").replace("-", "_")
        if doc_profile not in {"product_service_catalog", "mixed"}:
            return False
        if target not in set(anchor_profile.get("allowed_anchor_targets") or []):
            return False
        if self._safe_float(anchor_profile.get("confidence"), 0.0) < self._safe_float(
            config.get("anchor_recovery_min_profile_confidence"), 0.82
        ):
            return False
        if self._safe_float(edge.get("confidence"), 0.0) < self._safe_float(config.get("anchor_recovery_min_pass1_confidence"), 0.88):
            return False
        if self._parent_canonical_directness(edge.get("directness") or "") != "direct":
            return False
        failure_reason = self._parent_normalize_value(verification.get("failure_reason") or "").replace(" ", "_").replace("-", "_")
        if verification.get("verdict") != "reject" or failure_reason != "too_broad":
            return False
        sources = set(pair.get("sources") or [])
        features = self._parent_feature_name_set(pair.get("features"))
        if bool(config.get("product_anchor_require_llm_selected_or_explicit")):
            return "downstream_parent_anchor" in sources and self._parent_product_anchor_has_strong_signal(pair)
        return "downstream_parent_anchor" in sources and (
            "llm_selected" in sources
            or "llm_added" in sources
            or "dynamic_doc_type_anchor" in sources
            or "explicit_parent_after_cue" in features
        )

    def _parent_pair_has_real_anchor_evidence(self, pair: dict) -> bool:
        subject = self._parent_normalize_label(pair.get("subject"))
        evidence = self._parent_normalize_label(pair.get("evidence"))
        if not subject or not evidence:
            return False
        if subject in evidence:
            return True
        stripped = re.sub(r"\b(ttl|rdf)\b$", "", subject).strip()
        return bool(stripped and stripped in evidence and stripped != subject)

    def _parent_feature_name_set(self, features) -> set[str]:
        if isinstance(features, dict):
            return {str(name) for name, enabled in features.items() if enabled}
        if isinstance(features, list):
            return {str(name) for name in features if str(name)}
        return set()

    def _parent_chunked(self, items: list[dict], size: int):
        for index in range(0, len(items), size):
            yield items[index : index + size]

    def _parent_clamp(self, value: float, lower: float, upper: float) -> float:
        return max(lower, min(upper, value))

    def _parent_format_cache_path(self, template: str, split: str) -> str:
        return template.format(split=split)

    def _build_train_case_index(self, *, train_inputs: list[dict], train_triples: list[dict], config: dict) -> dict:
        """Construct document, parent, pattern, edge, and hard-negative cards from train only."""

        inputs_by_id = {self._record_id(row): row for row in train_inputs}
        gold_records = {self._record_id(row): row for row in train_triples}
        parent_stats: dict[str, dict] = {}
        pattern_stats: dict[str, dict] = {}
        doc_cards = []
        edge_cards = []
        triple_count = 0

        max_doc_triples = self._safe_int(config.get("case_index_max_doc_triples"), 80)
        max_parent_examples = self._safe_int(config.get("case_index_parent_examples"), 12)
        max_pattern_examples = self._safe_int(config.get("case_index_pattern_examples"), 16)
        max_edge_cards = self._safe_int(config.get("case_index_max_edge_cards"), 50000)

        for doc_id, record in gold_records.items():
            triples = [triple for triple in self._iter_triples(record) if triple[1] in self._allowed_predicates]
            if not triples:
                continue
            triple_count += len(triples)
            input_record = inputs_by_id.get(doc_id, {})
            title = self._clean_text(input_record.get("title"))
            text = self._clean_text(input_record.get("text") or input_record.get("context"))
            parent_counter = Counter(object_label for _, _, object_label in triples)
            predicate_counter = Counter(predicate for _, predicate, _ in triples)
            pattern_counter = Counter(self._subject_pattern(subject) for subject, _, _ in triples)
            doc_cards.append(
                {
                    "case_id": f"doc:{doc_id}",
                    "card_type": "document_card",
                    "doc_id": doc_id,
                    "title": title,
                    "text_preview": self._graph_clip_text(text, self._safe_int(config.get("case_index_text_preview_chars"), 1000)),
                    "gold_parent_set": [label for label, _ in parent_counter.most_common(40)],
                    "parent_fanout": parent_counter.most_common(24),
                    "predicate_counts": dict(predicate_counter),
                    "subject_pattern_distribution": dict(pattern_counter),
                    "example_triples": [
                        {"subject": s, "predicate": p, "object": o}
                        for s, p, o in triples[:max_doc_triples]
                    ],
                    "retrieval_text": " ".join(
                        [
                            title,
                            self._graph_clip_text(text, self._safe_int(config.get("case_index_retrieval_text_chars"), 2400)),
                            " ".join(parent_counter),
                            " ".join(pattern_counter),
                        ]
                    ),
                }
            )
            for index, (subject, predicate, object_label) in enumerate(triples, start=1):
                parent_norm = self._graph_normalize_label(object_label)
                pat = self._subject_pattern(subject)
                parent = parent_stats.setdefault(
                    parent_norm,
                    {
                        "label": object_label,
                        "parent_norm": parent_norm,
                        "predicate_counts": Counter(),
                        "subject_pattern_counts": Counter(),
                        "doc_ids": set(),
                        "examples": [],
                        "competing_parent_counts": Counter(),
                    },
                )
                parent["predicate_counts"][predicate] += 1
                parent["subject_pattern_counts"][pat] += 1
                parent["doc_ids"].add(doc_id)
                if len(parent["examples"]) < max_parent_examples:
                    parent["examples"].append(
                        {"doc_id": doc_id, "subject": subject, "predicate": predicate, "object": object_label}
                    )

                pattern_entry = pattern_stats.setdefault(
                    pat,
                    {"pattern": pat, "predicate_counts": Counter(), "parent_counts": Counter(), "examples": []},
                )
                pattern_entry["predicate_counts"][predicate] += 1
                pattern_entry["parent_counts"][parent_norm] += 1
                if len(pattern_entry["examples"]) < max_pattern_examples:
                    pattern_entry["examples"].append(
                        {"doc_id": doc_id, "subject": subject, "predicate": predicate, "object": object_label}
                    )

                if len(edge_cards) < max_edge_cards:
                    siblings = [
                        {"subject": s, "predicate": p, "object": o}
                        for s, p, o in triples
                        if self._graph_normalize_label(s) != self._graph_normalize_label(subject)
                        and (self._graph_normalize_label(o) == parent_norm or self._subject_pattern(s) == pat)
                    ][:6]
                    edge_cards.append(
                        {
                            "case_id": f"edge:{doc_id}:{index}",
                            "card_type": "edge_contrast_card",
                            "doc_id": doc_id,
                            "subject": subject,
                            "predicate": predicate,
                            "object": object_label,
                            "subject_pattern": pat,
                            "parent_norm": parent_norm,
                            "same_parent_or_pattern_examples": siblings,
                            "retrieval_text": f"{subject} {predicate} {object_label} {pat} {title}",
                        }
                    )

        for doc_id, record in gold_records.items():
            triples = [triple for triple in self._iter_triples(record) if triple[1] in self._allowed_predicates]
            for subject, predicate, object_label in triples:
                same_subject = [
                    other_object
                    for other_subject, other_predicate, other_object in triples
                    if self._graph_normalize_label(other_subject) == self._graph_normalize_label(subject)
                    and other_predicate == predicate
                    and self._graph_normalize_label(other_object) != self._graph_normalize_label(object_label)
                ]
                parent = parent_stats.get(self._graph_normalize_label(object_label))
                if parent:
                    parent["competing_parent_counts"].update(self._graph_normalize_label(item) for item in same_subject)

        parent_cards = [self._parent_policy_card(entry) for entry in parent_stats.values()]
        pattern_cards = [self._subject_pattern_card(entry, config) for entry in pattern_stats.values()]
        hard_negative_cards = self._build_hard_negative_cards(parent_stats, pattern_stats, config)

        cards = {
            "document_cards": sorted(doc_cards, key=lambda item: item["case_id"]),
            "parent_policy_cards": sorted(parent_cards, key=lambda item: item["case_id"]),
            "subject_pattern_cards": sorted(pattern_cards, key=lambda item: item["case_id"]),
            "edge_contrast_cards": sorted(edge_cards, key=lambda item: item["case_id"]),
            "hard_negative_cards": sorted(hard_negative_cards, key=lambda item: item["case_id"]),
        }
        card_counts = {name: len(items) for name, items in cards.items()}
        return {
            "version": self._train_case_index_version,
            "source": "train_only",
            "train_doc_count": len(gold_records),
            "train_input_doc_count": len(inputs_by_id),
            "train_triple_count": triple_count,
            "card_counts_by_type": card_counts,
            "parent_coverage_stats": self._parent_coverage_stats(parent_cards),
            "cards": cards,
        }

    def _parent_policy_card(self, entry: dict) -> dict:
        predicate_counts = dict(entry["predicate_counts"])
        total = sum(predicate_counts.values())
        return {
            "case_id": f"parent:{entry['parent_norm']}",
            "card_type": "parent_policy_card",
            "label": entry["label"],
            "parent_norm": entry["parent_norm"],
            "predicate_counts": predicate_counts,
            "majority_predicate": self._majority_predicate(predicate_counts),
            "total_count": total,
            "doc_count": len(entry["doc_ids"]),
            "subject_pattern_hints": entry["subject_pattern_counts"].most_common(10),
            "positive_examples": entry["examples"],
            "common_competing_parents": entry["competing_parent_counts"].most_common(8),
            "retrieval_text": " ".join(
                [
                    entry["label"],
                    entry["parent_norm"],
                    " ".join(dict(entry["subject_pattern_counts"]).keys()),
                    " ".join(example["subject"] for example in entry["examples"][:8]),
                ]
            ),
        }

    def _subject_pattern_card(self, entry: dict, config: dict) -> dict:
        return {
            "case_id": f"pattern:{entry['pattern']}",
            "card_type": "subject_pattern_card",
            "pattern": entry["pattern"],
            "predicate_counts": dict(entry["predicate_counts"]),
            "top_parent_norms": entry["parent_counts"].most_common(self._safe_int(config.get("case_index_pattern_parent_norms"), 60)),
            "examples": entry["examples"],
            "retrieval_text": " ".join(
                [
                    entry["pattern"],
                    " ".join(parent for parent, _ in entry["parent_counts"].most_common(16)),
                    " ".join(example["subject"] for example in entry["examples"][:12]),
                ]
            ),
        }

    def _build_hard_negative_cards(self, parent_stats: dict[str, dict], pattern_stats: dict[str, dict], config: dict) -> list[dict]:
        """Build generic train-backed negative archetypes without dev labels."""

        cards = []
        document = parent_stats.get("document")
        code = parent_stats.get("code")
        if document or code:
            cards.append(
                {
                    "case_id": "negative:document_vs_code",
                    "card_type": "hard_negative_card",
                    "negative_type": "document_vs_code",
                    "rule": "File/document artifacts may be instance-of document, but code-like labels should not be redirected to document when code is the better parent.",
                    "positive_side": (document or {}).get("examples", [])[:5],
                    "contrast_side": (code or {}).get("examples", [])[:5],
                    "retrieval_text": "document code file suffix dotted code identifier alias generated document",
                }
            )
        cards.append(
            {
                "case_id": "negative:broad_or_transitive_parent",
                "card_type": "hard_negative_card",
                "negative_type": "broad_or_transitive_parent",
                "rule": "Reject broad, transitive, associated, or same-window parents when a more direct parent is available.",
                "positive_side": [],
                "contrast_side": [],
                "retrieval_text": "broad parent transitive too general same window associated direct parent",
            }
        )
        cards.append(
            {
                "case_id": "negative:wrong_predicate",
                "card_type": "hard_negative_card",
                "negative_type": "wrong_predicate",
                "rule": "Use instance-of for code/file/named item instances; use is-a for subclasses, variants, and taxonomic categories.",
                "positive_side": [],
                "contrast_side": [],
                "retrieval_text": "wrong predicate instance of is a code file variant subclass",
            }
        )
        cards.append(
            {
                "case_id": "negative:current_parent_absent_in_train",
                "card_type": "hard_negative_card",
                "negative_type": "current_parent_absent_in_train",
                "rule": "A parent absent from train may still be correct if it is a candidate/pair object and is explicitly supported by current evidence.",
                "positive_side": [],
                "contrast_side": [],
                "retrieval_text": "unseen parent current document exact phrase candidate pair evidence",
            }
        )
        return cards[: self._safe_int(config.get("case_index_hard_negative_count"), 12)]

    def _parent_coverage_stats(self, parent_cards: list[dict]) -> dict:
        buckets = Counter()
        for card in parent_cards:
            total = self._safe_int(card.get("total_count"), 0)
            if total == 0:
                buckets["zero"] += 1
            elif total < 5:
                buckets["rare_1_4"] += 1
            elif total < 30:
                buckets["medium_5_29"] += 1
            else:
                buckets["common_30plus"] += 1
        return dict(buckets)

    def _iter_triples(self, record: dict):
        raw = record.get("primitive_ontology_triples") or record.get("triples") or []
        if not isinstance(raw, list):
            return
        for item in raw:
            if isinstance(item, dict):
                subject = item.get("subject") or item.get("sub")
                predicate = item.get("predicate") or item.get("pred") or item.get("relation")
                object_label = item.get("object") or item.get("obj") or item.get("type")
            elif isinstance(item, list) and len(item) >= 3:
                subject, predicate, object_label = item[:3]
            else:
                continue
            subject = self._clean_text(subject)
            predicate = self._canonical_predicate(predicate)
            object_label = self._clean_text(object_label)
            if subject and predicate and object_label:
                yield subject, predicate, object_label

    def _record_id(self, record: dict) -> str:
        return str(record.get("id") or "").strip()

    def _graph_clip_text(self, value, limit: int) -> str:
        text = self._clean_text(value)
        if limit <= 0 or len(text) <= limit:
            return text
        return text[:limit].rstrip() + " ..."

    def _canonical_predicate(self, value) -> str:
        raw = self._clean_text(value).lower().replace("_", " ")
        raw = re.sub(r"\s+", " ", raw).strip()
        compact = raw.replace(" ", "").replace("-", "")
        aliases = {
            "isa": "is-a",
            "is a": "is-a",
            "is-a": "is-a",
            "subclass": "is-a",
            "subclassof": "is-a",
            "subclass of": "is-a",
            "instanceof": "instance-of",
            "instance of": "instance-of",
            "instance-of": "instance-of",
        }
        return aliases.get(raw) or aliases.get(compact) or raw

    def _majority_predicate(self, counts: dict[str, int]) -> str:
        if not counts:
            return "is-a"
        allowed = {predicate: self._safe_int(count) for predicate, count in counts.items() if predicate in self._allowed_predicates}
        if not allowed:
            return "is-a"
        return max(allowed.items(), key=lambda item: (item[1], item[0]))[0]

    def _subject_pattern(self, label) -> str:
        raw = self._clean_text(label).lower()
        norm = self._graph_normalize_label(raw)
        if re.search(r"\.(ttl|rdf|owl|xml|json|csv|txt)$", raw):
            return "file_suffix"
        if re.fullmatch(r"[a-z]\.[a-z0-9]+(\.[a-z0-9]+)?", raw):
            return "dotted_code"
        if re.fullmatch(r"[a-z]{1,4}\.[a-z0-9_\-]+", raw):
            return "dotted_code"
        if "_" in raw:
            return "underscore_topic"
        if re.match(r"^(raw|frozen|dried|fresh|cooked|uncooked|smoked|ground|canned|prepared)\b", norm):
            return "state_variant"
        if re.search(r"\b(code|identifier|id)\b", norm):
            return "code_word"
        tokens = norm.split()
        if len(tokens) <= 2:
            return "short_label"
        return "phrase"

    # ---------------------------------------------------------------------------
    # Section 4: Multi-view train case retriever
    # ---------------------------------------------------------------------------

    def _build_query_profile(
        self, *,
        doc_id: str,
        document: dict,
        windows: list[dict],
        candidates: list[dict],
        pairs: list[dict],
        base_triples: list[tuple[str, str, str]],
        config: dict,
    ) -> dict:
        """Create the retrieval query profile for one input document."""

        title = self._clean_text(document.get("title"))
        text = self._clean_text(document.get("text") or document.get("context"))
        max_text = self._safe_int(config.get("retrieval_query_text_chars"), 2400)
        max_windows = self._safe_int(config.get("retrieval_query_max_windows"), 8)
        candidate_labels = []
        for item in candidates[: self._safe_int(config.get("retrieval_max_candidate_labels"), 120)]:
            label = item.get("canonical_label") or item.get("label") or item.get("entity")
            if label:
                candidate_labels.append(self._clean_text(label))
        pair_subjects = []
        pair_objects = []
        for item in pairs[: self._safe_int(config.get("retrieval_max_pair_labels"), 180)]:
            subject = item.get("subject")
            object_label = item.get("object")
            if subject:
                pair_subjects.append(self._clean_text(subject))
            if object_label:
                pair_objects.append(self._clean_text(object_label))
        base_subjects = [subject for subject, _, _ in base_triples]
        base_objects = [object_label for _, _, object_label in base_triples]
        pattern_counts = Counter(self._subject_pattern(label) for label in pair_subjects + base_subjects if label)
        base_parent_counts = Counter(self._graph_normalize_label(label) for label in base_objects if label)
        pair_parent_counts = Counter(self._graph_normalize_label(label) for label in pair_objects if label)
        evidence = []
        for window in windows[:max_windows]:
            evidence.append(
                self._clean_text(
                    window.get("text")
                    or window.get("window")
                    or window.get("snippet")
                    or window.get("evidence")
                    or ""
                )
            )
        current_text = " ".join([title, text[:max_text], " ".join(evidence)])
        candidate_parent_norms = sorted({self._graph_normalize_label(label) for label in pair_objects + candidate_labels if self._graph_normalize_label(label)})
        return {
            "doc_id": doc_id,
            "title": title,
            "text_preview": text[:max_text],
            "evidence_windows": evidence,
            "candidate_labels": candidate_labels,
            "pair_subjects": pair_subjects,
            "pair_objects": pair_objects,
            "candidate_parent_norms": candidate_parent_norms,
            "base_parent_counts": dict(base_parent_counts),
            "pair_parent_counts": dict(pair_parent_counts),
            "subject_pattern_counts": dict(pattern_counts),
            "lexical_query": " ".join(
                [
                    title,
                    text[:max_text],
                    " ".join(evidence),
                    " ".join(candidate_labels[:80]),
                    " ".join(pair_objects[:100]),
                ]
            ),
            "label_query": " ".join(pair_subjects[:160] + pair_objects[:160] + candidate_labels[:100]),
            "current_text": current_text,
        }

    def _new_case_retriever(self, index: dict, config: dict):
        case_retriever = self._record()
        case_retriever.retrieve = functools.partial(self._case_retriever_retrieve, case_retriever)
        case_retriever.retrieve_document_cards = functools.partial(self._case_retriever_retrieve_document_cards, case_retriever)
        case_retriever.retrieve_parent_policy_cards = functools.partial(self._case_retriever_retrieve_parent_policy_cards, case_retriever)
        case_retriever.retrieve_subject_pattern_cards = functools.partial(self._case_retriever_retrieve_subject_pattern_cards, case_retriever)
        case_retriever.retrieve_edge_contrast_cards = functools.partial(self._case_retriever_retrieve_edge_contrast_cards, case_retriever)
        case_retriever.retrieve_hard_negative_cards = functools.partial(self._case_retriever_retrieve_hard_negative_cards, case_retriever)
        case_retriever._build_vectorizers = functools.partial(self._case_retriever__build_vectorizers, case_retriever)
        case_retriever.index = index
        case_retriever.config = config
        cards = index.get("cards") or {}
        case_retriever.document_cards = list(cards.get("document_cards") or [])
        case_retriever.parent_cards = list(cards.get("parent_policy_cards") or [])
        case_retriever.pattern_cards = list(cards.get("subject_pattern_cards") or [])
        case_retriever.edge_cards = list(cards.get("edge_contrast_cards") or [])
        case_retriever.negative_cards = list(cards.get("hard_negative_cards") or [])
        case_retriever.parent_by_norm = {card.get("parent_norm"): card for card in case_retriever.parent_cards if card.get("parent_norm")}
        case_retriever.pattern_by_name = {card.get("pattern"): card for card in case_retriever.pattern_cards if card.get("pattern")}
        case_retriever._build_vectorizers()
        return case_retriever

    def _case_retriever_retrieve(self, case_retriever, query_profile: dict) -> dict:
        """Return a route-budgeted case bundle for one document."""

        similar_docs, doc_scores = case_retriever.retrieve_document_cards(query_profile)
        parent_cases, parent_scores = case_retriever.retrieve_parent_policy_cards(query_profile)
        pattern_cases, pattern_scores = case_retriever.retrieve_subject_pattern_cards(query_profile)
        edge_cases, edge_scores = case_retriever.retrieve_edge_contrast_cards(query_profile)
        negative_cases, negative_scores = case_retriever.retrieve_hard_negative_cards(query_profile)
        bundle = {
            "query_profile": self._compact_query_profile(query_profile, case_retriever.config),
            "similar_train_documents": similar_docs,
            "parent_policy_cases": parent_cases,
            "subject_pattern_cases": pattern_cases,
            "edge_contrast_cases": edge_cases,
            "hard_negative_cases": negative_cases,
            "retrieval_case_counts_by_type": {
                "document": len(similar_docs),
                "parent_policy": len(parent_cases),
                "subject_pattern": len(pattern_cases),
                "edge_contrast": len(edge_cases),
                "hard_negative": len(negative_cases),
            },
            "retrieval_route_scores": {
                "document": doc_scores,
                "parent_policy": parent_scores,
                "subject_pattern": pattern_scores,
                "edge_contrast": edge_scores,
                "hard_negative": negative_scores,
            },
        }
        bundle["train_case_ids_used"] = sorted(self._case_ids_from_bundle(bundle))
        return bundle

    def _case_retriever_retrieve_document_cards(self, case_retriever, query: dict) -> tuple[list[dict], list[dict]]:
        budget = self._safe_int(case_retriever.config.get("retrieval_similar_train_documents"), 2)
        if not case_retriever.document_cards or budget <= 0:
            return [], []
        lexical_ranks = self._rank_by_tfidf(case_retriever.doc_vectorizer, case_retriever.doc_matrix, query.get("lexical_query", ""))
        parent_ranks = self._rank_by_overlap(
            [
                {self._graph_normalize_label(parent) for parent in (card.get("gold_parent_set") or [])}
                | {self._graph_normalize_label(parent) for parent, _ in card.get("parent_fanout") or []}
                for card in case_retriever.document_cards
            ],
            set(query.get("candidate_parent_norms") or []),
        )
        graph_ranks = self._rank_by_graph_distance(case_retriever.document_cards, query)
        fused = self._rrf_fuse([lexical_ranks, parent_ranks, graph_ranks])
        items = []
        scores = []
        for idx, score in fused:
            card = self._trim_document_card(case_retriever.document_cards[idx], case_retriever.config)
            if card.get("case_id") == f"doc:{query.get('exclude_train_doc_id')}":
                continue
            items.append(card)
            scores.append({"case_id": card["case_id"], "score": round(score, 6), "route": "document"})
            if len(items) >= budget:
                break
        return items, scores

    def _case_retriever_retrieve_parent_policy_cards(self, case_retriever, query: dict) -> tuple[list[dict], list[dict]]:
        budget = self._safe_int(case_retriever.config.get("retrieval_parent_policy_cases"), 6)
        if budget <= 0:
            return [], []
        parent_norms = Counter()
        parent_norms.update(query.get("pair_parent_counts") or {})
        parent_norms.update(query.get("base_parent_counts") or {})
        for norm in query.get("candidate_parent_norms") or []:
            parent_norms[norm] += 1
        candidates = []
        for norm, count in parent_norms.items():
            aliases = self._parent_aliases(norm)
            for key in {norm, *aliases}:
                card = case_retriever.parent_by_norm.get(key)
                if card:
                    score = 8.0 + math.log1p(count) + math.log1p(self._safe_int(card.get("total_count"), 0))
                    candidates.append((score, card["case_id"], card))
        char_ranks = self._rank_by_tfidf(case_retriever.parent_vectorizer, case_retriever.parent_matrix, query.get("label_query", ""))
        for idx, rank_score in char_ranks[: max(20, budget * 4)]:
            card = case_retriever.parent_cards[idx]
            candidates.append((2.0 + rank_score, card["case_id"], card))
        best = {}
        for score, _, card in candidates:
            case_id = card["case_id"]
            if score > best.get(case_id, (float("-inf"), None))[0]:
                best[case_id] = (score, card)
        ranked = sorted(best.values(), key=lambda item: (-item[0], item[1]["case_id"]))[:budget]
        items = [self._trim_parent_card(card, case_retriever.config) for _, card in ranked]
        scores = [
            {"case_id": card["case_id"], "score": round(score, 6), "route": "parent_policy"}
            for score, card in ranked
        ]
        return items, scores

    def _case_retriever_retrieve_subject_pattern_cards(self, case_retriever, query: dict) -> tuple[list[dict], list[dict]]:
        budget = self._safe_int(case_retriever.config.get("retrieval_subject_pattern_cases"), 6)
        pattern_counts = Counter(query.get("subject_pattern_counts") or {})
        ranked = []
        for pattern, count in pattern_counts.items():
            card = case_retriever.pattern_by_name.get(pattern)
            if card:
                ranked.append((self._safe_float(count), card))
        ranked.sort(key=lambda item: (-item[0], item[1]["case_id"]))
        items = [self._trim_pattern_card(card, case_retriever.config) for _, card in ranked[:budget]]
        scores = [
            {"case_id": card["case_id"], "score": round(score, 6), "route": "subject_pattern"}
            for score, card in ranked[:budget]
        ]
        return items, scores

    def _case_retriever_retrieve_edge_contrast_cards(self, case_retriever, query: dict) -> tuple[list[dict], list[dict]]:
        budget = self._safe_int(case_retriever.config.get("retrieval_edge_contrast_cases"), 6)
        if budget <= 0 or not case_retriever.edge_cards:
            return [], []
        label_ranks = self._rank_by_tfidf(case_retriever.edge_vectorizer, case_retriever.edge_matrix, query.get("label_query", ""))
        parent_norms = set(query.get("candidate_parent_norms") or [])
        pattern_counts = Counter(query.get("subject_pattern_counts") or {})
        scored = []
        for idx, tfidf_score in label_ranks[: max(60, budget * 10)]:
            card = case_retriever.edge_cards[idx]
            if card.get("doc_id") == query.get("exclude_train_doc_id"):
                continue
            score = tfidf_score
            if card.get("parent_norm") in parent_norms:
                score += 2.5
            if card.get("subject_pattern") in pattern_counts:
                score += 1.2
            scored.append((score, card))
        scored.sort(key=lambda item: (-item[0], item[1]["case_id"]))
        items = [self._trim_edge_card(card, case_retriever.config) for _, card in scored[:budget]]
        scores = [
            {"case_id": card["case_id"], "score": round(score, 6), "route": "edge_contrast"}
            for score, card in scored[:budget]
        ]
        return items, scores

    def _case_retriever_retrieve_hard_negative_cards(self, case_retriever, query: dict) -> tuple[list[dict], list[dict]]:
        budget = self._safe_int(case_retriever.config.get("retrieval_hard_negative_cases"), 6)
        if budget <= 0:
            return [], []
        parent_norms = set(query.get("candidate_parent_norms") or [])
        patterns = set((query.get("subject_pattern_counts") or {}).keys())
        scored = []
        for card in case_retriever.negative_cards:
            score = 1.0
            ntype = card.get("negative_type")
            if ntype == "document_vs_code" and ({"document", "code"} & parent_norms or "dotted_code" in patterns):
                score += 5.0
            if ntype == "wrong_predicate" and ({"file_suffix", "dotted_code", "state_variant"} & patterns):
                score += 3.0
            if ntype == "current_parent_absent_in_train":
                score += 2.0
            if ntype == "broad_or_transitive_parent":
                score += 2.0
            scored.append((score, card))
        scored.sort(key=lambda item: (-item[0], item[1]["case_id"]))
        items = [self._trim_negative_card(card, case_retriever.config) for _, card in scored[:budget]]
        scores = [
            {"case_id": card["case_id"], "score": round(score, 6), "route": "hard_negative"}
            for score, card in scored[:budget]
        ]
        return items, scores

    def _case_retriever__build_vectorizers(self, case_retriever) -> None:
        doc_texts = [card.get("retrieval_text") or "" for card in case_retriever.document_cards] or [""]
        parent_texts = [card.get("retrieval_text") or "" for card in case_retriever.parent_cards] or [""]
        edge_texts = [card.get("retrieval_text") or "" for card in case_retriever.edge_cards] or [""]
        case_retriever.doc_vectorizer = TfidfVectorizer(lowercase=True, ngram_range=(1, 2), min_df=1)
        case_retriever.parent_vectorizer = TfidfVectorizer(lowercase=True, analyzer="char_wb", ngram_range=(3, 5), min_df=1)
        case_retriever.edge_vectorizer = TfidfVectorizer(lowercase=True, analyzer="char_wb", ngram_range=(3, 5), min_df=1)
        case_retriever.doc_matrix = case_retriever.doc_vectorizer.fit_transform(doc_texts)
        case_retriever.parent_matrix = case_retriever.parent_vectorizer.fit_transform(parent_texts)
        case_retriever.edge_matrix = case_retriever.edge_vectorizer.fit_transform(edge_texts)

    def _rank_by_tfidf(self, vectorizer: TfidfVectorizer, matrix, query: str) -> list[tuple[int, float]]:
        if matrix.shape[0] == 0:
            return []
        vector = vectorizer.transform([query or ""])
        scores = (matrix @ vector.T).toarray().reshape(-1)
        order = np.argsort(-scores)
        return [(int(idx), float(scores[idx])) for idx in order if scores[idx] > 0]

    def _rank_by_overlap(self, card_sets: list[set[str]], query_set: set[str]) -> list[tuple[int, float]]:
        if not query_set:
            return []
        rows = []
        for idx, values in enumerate(card_sets):
            if not values:
                continue
            overlap = len(values & query_set)
            if overlap:
                denom = math.sqrt(len(values)) * math.sqrt(len(query_set))
                rows.append((idx, overlap / denom if denom else 0.0))
        rows.sort(key=lambda item: (-item[1], item[0]))
        return rows

    def _rank_by_graph_distance(self, document_cards: list[dict], query: dict) -> list[tuple[int, float]]:
        query_patterns = Counter(query.get("subject_pattern_counts") or {})
        query_parents = Counter(query.get("pair_parent_counts") or {})
        rows = []
        for idx, card in enumerate(document_cards):
            pattern_score = self._cosine_counter(query_patterns, Counter(card.get("subject_pattern_distribution") or {}))
            parent_score = self._cosine_counter(
                query_parents,
                Counter({self._graph_normalize_label(parent): count for parent, count in (card.get("parent_fanout") or [])}),
            )
            score = 0.55 * pattern_score + 0.45 * parent_score
            if score > 0:
                rows.append((idx, score))
        rows.sort(key=lambda item: (-item[1], item[0]))
        return rows

    def _rrf_fuse(self, rankings: list[list[tuple[int, float]]], k: int = 60) -> list[tuple[int, float]]:
        scores = defaultdict(float)
        for ranking in rankings:
            for rank, (idx, _score) in enumerate(ranking, start=1):
                scores[idx] += 1.0 / (k + rank)
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))

    def _cosine_counter(self, left: Counter, right: Counter) -> float:
        if not left or not right:
            return 0.0
        keys = set(left) | set(right)
        dot = sum(self._safe_float(left.get(key), 0.0) * self._safe_float(right.get(key), 0.0) for key in keys)
        lnorm = math.sqrt(sum(self._safe_float(value, 0.0) ** 2 for value in left.values()))
        rnorm = math.sqrt(sum(self._safe_float(value, 0.0) ** 2 for value in right.values()))
        if not lnorm or not rnorm:
            return 0.0
        return dot / (lnorm * rnorm)

    def _compact_query_profile(self, query: dict, config: dict) -> dict:
        return {
            "doc_id": query.get("doc_id"),
            "title": query.get("title"),
            "candidate_parent_norms": (query.get("candidate_parent_norms") or [])[
                : self._safe_int(config.get("retrieval_query_parent_preview"), 40)
            ],
            "subject_pattern_counts": query.get("subject_pattern_counts") or {},
            "base_parent_counts": dict(list((query.get("base_parent_counts") or {}).items())[:40]),
            "pair_parent_counts": dict(list((query.get("pair_parent_counts") or {}).items())[:40]),
        }

    def _case_ids_from_bundle(self, bundle: dict) -> set[str]:
        ids = set()
        for key in (
            "similar_train_documents",
            "parent_policy_cases",
            "subject_pattern_cases",
            "edge_contrast_cases",
            "hard_negative_cases",
        ):
            for item in bundle.get(key) or []:
                if item.get("case_id"):
                    ids.add(item["case_id"])
        return ids

    def _trim_document_card(self, card: dict, config: dict) -> dict:
        return {
            "case_id": card.get("case_id"),
            "title": card.get("title"),
            "gold_parent_set": (card.get("gold_parent_set") or [])[:20],
            "parent_fanout": (card.get("parent_fanout") or [])[:12],
            "predicate_counts": card.get("predicate_counts") or {},
            "subject_pattern_distribution": card.get("subject_pattern_distribution") or {},
            "example_triples": (card.get("example_triples") or [])[
                : self._safe_int(config.get("retrieval_doc_example_triples"), 16)
            ],
        }

    def _trim_parent_card(self, card: dict, config: dict) -> dict:
        return {
            "case_id": card.get("case_id"),
            "label": card.get("label"),
            "parent_norm": card.get("parent_norm"),
            "predicate_counts": card.get("predicate_counts") or {},
            "majority_predicate": card.get("majority_predicate"),
            "total_count": card.get("total_count"),
            "doc_count": card.get("doc_count"),
            "subject_pattern_hints": (card.get("subject_pattern_hints") or [])[:8],
            "positive_examples": (card.get("positive_examples") or [])[
                : self._safe_int(config.get("retrieval_parent_examples"), 6)
            ],
            "common_competing_parents": (card.get("common_competing_parents") or [])[:6],
        }

    def _trim_pattern_card(self, card: dict, config: dict) -> dict:
        return {
            "case_id": card.get("case_id"),
            "pattern": card.get("pattern"),
            "predicate_counts": card.get("predicate_counts") or {},
            "top_parent_norms": (card.get("top_parent_norms") or [])[
                : self._safe_int(config.get("retrieval_pattern_parent_norms"), 16)
            ],
            "examples": (card.get("examples") or [])[: self._safe_int(config.get("retrieval_pattern_examples"), 6)],
        }

    def _trim_edge_card(self, card: dict, config: dict) -> dict:
        return {
            "case_id": card.get("case_id"),
            "doc_id": card.get("doc_id"),
            "subject": card.get("subject"),
            "predicate": card.get("predicate"),
            "object": card.get("object"),
            "subject_pattern": card.get("subject_pattern"),
            "same_parent_or_pattern_examples": (card.get("same_parent_or_pattern_examples") or [])[
                : self._safe_int(config.get("retrieval_edge_neighbors"), 4)
            ],
        }

    def _trim_negative_card(self, card: dict, config: dict) -> dict:
        return {
            "case_id": card.get("case_id"),
            "negative_type": card.get("negative_type"),
            "rule": card.get("rule"),
            "positive_side": (card.get("positive_side") or [])[:4],
            "contrast_side": (card.get("contrast_side") or [])[:4],
        }

    def _parent_aliases(self, norm: str) -> set[str]:
        aliases = set()
        if norm in {"documents", "files", "file", "record", "records"}:
            aliases.add("document")
        if norm in {"codes", "feature code", "feature codes", "coding standard", "coding standards"}:
            aliases.add("code")
        if norm in {"product", "service", "products", "services"}:
            aliases.add("product or service")
        if norm in {"unit", "units"}:
            aliases.add("unit division")
        if norm in {"countries", "nation", "nations"}:
            aliases.add("country")
        return aliases

    # ---------------------------------------------------------------------------
    # Section 5: Case-retrieved graph transduction
    # ---------------------------------------------------------------------------

    def _new_graph_revision_result(self, doc_id, record, stats):
        graph_revision_result = self._record()
        graph_revision_result.doc_id = doc_id
        graph_revision_result.record = record
        graph_revision_result.stats = stats
        return graph_revision_result

    def _build_graph_revision_records(
        self, *,
        ids: list[str],
        base_records_by_id: dict[str, dict],
        pair_records_by_id: dict[str, dict],
        candidates_by_id: dict[str, list[dict]],
        windows_by_id: dict[str, list[dict]],
        inputs_by_id: dict[str, dict],
        train_case_index: dict,
        config: dict,
        split: str,
        progress_callback=None,
    ) -> list[dict]:
        """Run graph revision over the requested records."""

        cache_path = config.get("graph_revision_cache_path")
        cache = self._new_json_cache(str(cache_path).format(split=split) if cache_path else None)
        client = self._new_graph_client(config)
        retriever = self._new_case_retriever(train_case_index, config)
        max_workers = max(1, self._safe_int(config.get("max_parallel_requests"), 1))
        if len(ids) <= 1:
            max_workers = 1

        results_by_id: dict[str, Any] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self._process_doc,
                    doc_id=doc_id,
                    index=index,
                    total=len(ids),
                    base_record=base_records_by_id.get(doc_id, {"id": doc_id, "primitive_ontology_triples": []}),
                    pair_record=pair_records_by_id.get(doc_id, {"id": doc_id, "pairs": []}),
                    candidates=candidates_by_id.get(doc_id, []),
                    windows=windows_by_id.get(doc_id, []),
                    document=inputs_by_id.get(doc_id, {}),
                    retriever=retriever,
                    cache=cache,
                    client=client,
                    config=config,
                    progress_callback=progress_callback,
                ): doc_id
                for index, doc_id in enumerate(ids, start=1)
            }
            for future in as_completed(futures):
                doc_id = futures[future]
                try:
                    result = future.result()
                except self._missing_api_key_error:
                    raise
                results_by_id[doc_id] = result

        return [results_by_id[doc_id].record for doc_id in ids]

    def _process_doc(
        self, *,
        doc_id: str,
        index: int,
        total: int,
        base_record: dict,
        pair_record: dict,
        candidates: list[dict],
        windows: list[dict],
        document: dict,
        retriever: Any,
        cache: Any,
        client: Any,
        config: dict,
        progress_callback=None,
    ) -> Any:
        stats = Counter()
        base_triples = self._parse_record_triples(base_record)
        pairs = self._prepare_pairs(pair_record, config)
        self._emit(
            progress_callback,
            {
                "phase": "graph_revision_start",
                "index": index,
                "total": total,
                "doc_id": doc_id,
                "base_triple_count": len(base_triples),
                "pair_count": len(pairs),
                "candidate_count": len(candidates),
                "stats": stats,
            },
        )
        query_profile = self._build_query_profile(
            doc_id=doc_id,
            document=document,
            windows=windows,
            candidates=candidates,
            pairs=pairs,
            base_triples=base_triples,
            config=config,
        )
        case_bundle = retriever.retrieve(query_profile)

        try:
            audit_bundle = self._build_audit_prompt_bundle(
                doc_id=doc_id,
                document=document,
                windows=windows,
                base_triples=base_triples,
                pairs=pairs,
                candidates=candidates,
                case_bundle=case_bundle,
                config=config,
            )
            audit = self._call_cached_json(
                cache=cache,
                client=client,
                config=config,
                kind="graph_revision_audit",
                doc_id=doc_id,
                prompt=audit_bundle["prompt"],
                stats=stats,
            )
            audit = self._parse_audit(audit)
            self._emit(
                progress_callback,
                {
                    "phase": "graph_revision_audit",
                    "index": index,
                    "total": total,
                    "doc_id": doc_id,
                    "audit": audit,
                    "case_bundle": case_bundle,
                    "stats": stats,
                },
            )
            if self._should_passthrough(audit, config):
                record = self._passthrough_record(doc_id, base_triples, config)
                self._emit_doc(progress_callback, index, total, doc_id, audit, case_bundle, self._parse_record_triples(record), stats)
                return self._new_graph_revision_result(doc_id=doc_id, record=record, stats=stats)

            edit_items = self._build_edit_items(base_triples=base_triples, pairs=pairs, candidates=candidates, document=document, windows=windows, config=config)
            edit_bundle = self._build_edit_prompt_bundle(
                doc_id=doc_id,
                document=document,
                windows=windows,
                base_triples=base_triples,
                edit_items=edit_items,
                audit=audit,
                case_bundle=case_bundle,
                config=config,
            )
            edit_response = self._call_cached_json(
                cache=cache,
                client=client,
                config=config,
                kind="graph_revision_edit",
                doc_id=doc_id,
                prompt=edit_bundle["prompt"],
                stats=stats,
            )
            actions, action_stats = self._parse_actions(
                edit_response,
                edit_items,
                base_triples,
                pairs,
                candidates,
                document,
                windows,
                case_bundle,
                config,
            )
            stats.update(action_stats)
            self._emit(
                progress_callback,
                {
                    "phase": "graph_revision_edit",
                    "index": index,
                    "total": total,
                    "doc_id": doc_id,
                    "action_count": len(actions),
                    "stats": stats,
                },
            )
            if not actions:
                record = self._passthrough_record(doc_id, base_triples, config)
                self._emit_doc(progress_callback, index, total, doc_id, audit, case_bundle, self._parse_record_triples(record), stats)
                return self._new_graph_revision_result(doc_id=doc_id, record=record, stats=stats)

            critic_bundle = self._build_critic_prompt_bundle(
                doc_id=doc_id,
                document=document,
                windows=windows,
                base_triples=base_triples,
                actions=actions,
                audit=audit,
                case_bundle=case_bundle,
                config=config,
            )
            critic_response = self._call_cached_json(
                cache=cache,
                client=client,
                config=config,
                kind="graph_revision_critic",
                doc_id=doc_id,
                prompt=critic_bundle["prompt"],
                stats=stats,
            )
            verified_actions, critic_stats = self._parse_critic_response(critic_response, actions, config)
            stats.update(critic_stats)
            verified_actions, expansion_stats = self._expand_systematic_replacements(
                verified_actions,
                base_triples=base_triples,
                pairs=pairs,
                candidates=candidates,
                document=document,
                windows=windows,
                case_bundle=case_bundle,
                config=config,
            )
            stats.update(expansion_stats)
            output_triples = self._canonicalize_triples(
                self._apply_actions(base_triples, verified_actions, config),
                pairs,
                candidates,
                document,
                windows,
                config,
            )
            record = self._output_record(doc_id, output_triples, verified_actions, config)
            self._emit_doc(progress_callback, index, total, doc_id, audit, case_bundle, output_triples, stats)
            return self._new_graph_revision_result(doc_id=doc_id, record=record, stats=stats)
        except self._missing_api_key_error:
            raise
        except (RuntimeError, ValueError, OSError):
            stats["failure_count"] += 1
            record = self._passthrough_record(doc_id, base_triples, config)
            self._emit_doc(progress_callback, index, total, doc_id, {"graph_status": "fallback"}, case_bundle,
                     self._parse_record_triples(record), stats)
            return self._new_graph_revision_result(doc_id=doc_id, record=record, stats=stats)

    def _call_cached_json(
        self, *,
        cache: Any,
        client: Any,
        config: dict,
        kind: str,
        doc_id: str,
        prompt: str,
        stats: Counter,
    ) -> dict:
        key = self._graph_cache_key(kind, config, doc_id, prompt)
        cached = cache.get(key)
        if isinstance(cached, dict):
            stats["cache_hits"] += 1
            return cached.get("response") if isinstance(cached.get("response"), dict) else cached
        try:
            response, api_calls = client.call_json(
                system=self.system_prompts["graph_revision"],
                prompt=prompt,
                max_tokens=self._safe_int(config.get("graph_revision_max_tokens"), 4096),
            )
            stats["api_calls"] += api_calls
        except self._json_parse_error as exc:
            stats["json_parse_failure_count"] += 1
            stats["api_calls"] += exc.api_calls
            response = self._retry_json_repair(
                client=client,
                config=config,
                kind=kind,
                doc_id=doc_id,
                original_prompt=prompt,
                bad_content=exc.content,
                stats=stats,
            )
        cache.set(key, {"response": response})
        return response

    def _retry_json_repair(
        self, *,
        client: Any,
        config: dict,
        kind: str,
        doc_id: str,
        original_prompt: str,
        bad_content: str,
        stats: Counter,
    ) -> dict:
        """Ask once more for a compact valid JSON object after malformed/incomplete output."""

        retry_prompt = self._compact_json(
            {
                "task": "Your previous response was invalid or incomplete JSON. Return one complete compact JSON object only.",
                "doc_id": doc_id,
                "required_schema": self._retry_schema_for_kind(kind),
                "constraints": [
                    "No markdown.",
                    "No explanation outside JSON.",
                    "Use short strings.",
                    "If uncertain, choose conservative keep_base/reject.",
                ],
                "previous_partial_response": self._clean_text(bad_content)[: self._safe_int(config.get("json_repair_bad_content_chars"), 2400)],
                "original_task_context": self._clean_text(original_prompt)[: self._safe_int(config.get("json_repair_original_prompt_chars"), 3600)],
            }
        )
        try:
            response, api_calls = client.call_json(
                system=self.system_prompts["graph_revision_repair"],
                prompt=retry_prompt,
                max_tokens=self._safe_int(config.get("graph_revision_repair_max_tokens"), 2048),
            )
        except self._json_parse_error as exc:
            stats["api_calls"] += exc.api_calls
            raise
        stats["json_repair_success_count"] += 1
        stats["api_calls"] += api_calls
        return response

    def _retry_schema_for_kind(self, kind: str) -> dict:
        if kind == "graph_revision_audit":
            return {
                "graph_status": "healthy|local_noise|systematic_parent_mismatch|undergenerated|uncertain",
                "edit_recommendation": "keep_base|minimal_edit|needs_more_evidence",
                "confidence": 0.0,
                "defect_types": [],
                "affected_parent_patterns": [],
                "evidence_case_ids": [],
                "current_evidence_ids": [],
                "risk_score": 0.0,
            }
        if kind == "graph_revision_edit":
            return {"actions": []}
        if kind == "graph_revision_critic":
            return {"verifications": []}
        return {}

    def _graph_cache_key(self, kind: str, config: dict, doc_id: str, prompt: str) -> str:
        payload = {
            "kind": kind,
            "prompt_version": config.get("llm_graph_revision_prompt_version", "retrieval_calibrated_graph_revision"),
            "model": config.get("model"),
            "thinking_type": config.get("thinking_type"),
            "doc_id": doc_id,
            "prompt": prompt,
        }
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    def _parse_audit(self, response: dict) -> dict:
        if not isinstance(response, dict):
            return {"graph_status": "uncertain", "edit_recommendation": "keep_base", "confidence": 0.0}
        status = str(response.get("graph_status") or "uncertain")
        if status not in {"healthy", "local_noise", "systematic_parent_mismatch", "undergenerated", "uncertain"}:
            status = "uncertain"
        recommendation = str(response.get("edit_recommendation") or "keep_base")
        if recommendation not in {"keep_base", "minimal_edit", "needs_more_evidence"}:
            recommendation = "keep_base"
        return {
            "graph_status": status,
            "edit_recommendation": recommendation,
            "confidence": max(0.0, min(1.0, self._safe_float(response.get("confidence"), 0.0))),
            "defect_types": [str(item) for item in response.get("defect_types") or [] if str(item)],
            "affected_parent_patterns": [item for item in response.get("affected_parent_patterns") or [] if isinstance(item, dict)],
            "evidence_case_ids": [str(item) for item in response.get("evidence_case_ids") or []],
            "current_evidence_ids": [str(item) for item in response.get("current_evidence_ids") or []],
            "risk_score": max(0.0, min(1.0, self._safe_float(response.get("risk_score"), 0.0))),
        }

    def _should_passthrough(self, audit: dict, config: dict) -> bool:
        if audit.get("graph_status") in {"healthy", "uncertain"}:
            return True
        if audit.get("edit_recommendation") != "minimal_edit":
            return True
        return self._safe_float(audit.get("confidence"), 0.0) < self._safe_float(config.get("audit_min_confidence"), 0.72)

    def _parse_actions(
        self, response: dict,
        edit_items: dict,
        base_triples: list[tuple[str, str, str]],
        pairs: list[dict],
        candidates: list[dict],
        document: dict,
        windows: list[dict],
        case_bundle: dict,
        config: dict,
    ) -> tuple[list[dict], Counter]:
        stats = Counter()
        raw = response.get("actions") if isinstance(response, dict) else None
        if not isinstance(raw, list):
            stats["edit_rejected_count"] += 1
            return [], stats
        valid_base = {item["triple_id"]: item for item in edit_items.get("base_triples") or []}
        valid_pairs = {item["pair_id"]: item for item in edit_items.get("missing_pair_candidates") or []}
        supported_parents = self._parent_support_set(candidates, pairs, document, windows, case_bundle)
        current_parent_items = self._current_parent_candidates(pairs, candidates, document, windows, config)
        current_parent_by_norm = {self._graph_normalize_label(item.get("label")): item for item in current_parent_items if self._graph_normalize_label(item.get("label"))}
        current_parent_norms = {
            self._graph_normalize_label(item.get("label"))
            for item in current_parent_items
            if self._safe_int(item.get("object_count"), 0) >= 2
            or (self._safe_int(item.get("object_count"), 0) >= 1 and item.get("appears_in_current_text"))
        }
        case_ids = set(case_bundle.get("train_case_ids_used") or [])
        evidence_ids = {f"window#{idx}" for idx in range(1, len(windows) + 1)} | {"title", "text"}
        actions = []
        for index, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").upper()
            if action not in {"KEEP_BASE", "REPLACE", "REJECT", "ADD"} or action == "KEEP_BASE":
                continue
            confidence = self._safe_float(item.get("confidence"), 0.0)
            if confidence < self._min_confidence_for_action(action, config):
                stats["edit_rejected_count"] += 1
                continue
            support_case_ids = [str(case_id) for case_id in item.get("support_case_ids") or [] if str(case_id) in case_ids]
            current_evidence_ids = [str(eid) for eid in item.get("current_evidence_ids") or [] if str(eid) in evidence_ids or str(eid).startswith("current:")]
            if not support_case_ids and not current_evidence_ids:
                stats["edit_rejected_count"] += 1
                continue
            old_id = str(item.get("old_triple_id") or "")
            source_pair_id = str(item.get("source_pair_id") or "")
            new_triple = self._parse_triple_value(item.get("new_triple"))
            old_triple = None
            if action in {"REPLACE", "REJECT"}:
                base_item = valid_base.get(old_id)
                if not base_item:
                    stats["edit_rejected_count"] += 1
                    continue
                old_triple = tuple(base_item["triple"])
            if action in {"REPLACE", "ADD"}:
                if new_triple is None or new_triple[1] not in self._allowed_predicates:
                    stats["edit_rejected_count"] += 1
                    continue
                if self._graph_normalize_label(new_triple[2]) not in supported_parents:
                    stats["edit_rejected_count"] += 1
                    continue
                if old_triple and self._is_broader_train_analogy(
                    old_triple=old_triple,
                    new_triple=new_triple,
                    current_parent_norms=current_parent_norms,
                    case_bundle=case_bundle,
                ):
                    stats["harmful_prior_rejected_count"] += 1
                    stats["edit_rejected_count"] += 1
                    continue
                if old_triple and self._is_train_parent_over_current_local_subject(
                    old_triple=old_triple,
                    new_triple=new_triple,
                    current_parent_by_norm=current_parent_by_norm,
                    case_bundle=case_bundle,
                    config=config,
                ):
                    stats["local_parent_role_rejected_count"] += 1
                    stats["edit_rejected_count"] += 1
                    continue
            if action == "ADD" and source_pair_id and source_pair_id not in valid_pairs:
                stats["edit_rejected_count"] += 1
                continue
            action_id = self._clean_text(item.get("action_id")) or f"a{index}"
            parsed = {
                "action_id": action_id,
                "action": action,
                "old_triple_id": old_id or None,
                "old_triple": list(old_triple) if old_triple else None,
                "new_triple": list(new_triple) if new_triple else None,
                "source_pair_id": source_pair_id or None,
                "confidence": confidence,
                "support_case_ids": support_case_ids,
                "current_evidence_ids": current_evidence_ids,
                "reason": self._clean_text(item.get("reason")),
                "decision_source": "retrieval_calibrated_edit",
            }
            actions.append(parsed)
            stats["edit_attempt_count"] += 1
            stats[f"{action.lower()}_count"] += 1
            if action in {"REPLACE", "ADD"} and new_triple and self._graph_normalize_label(new_triple[2]) not in self._train_parent_norms(case_bundle):
                stats["unseen_parent_edit_count"] += 1
            if support_case_ids:
                stats["train_case_supported_edit_count"] += 1
            if current_evidence_ids:
                stats["current_evidence_supported_edit_count"] += 1
        max_actions = self._safe_int(config.get("max_edit_actions_per_doc"), 24)
        actions.sort(key=lambda item: (-self._safe_float(item.get("confidence"), 0.0), item.get("action_id") or ""))
        return actions[:max_actions], stats

    def _parse_critic_response(self, response: dict, actions: list[dict], config: dict) -> tuple[list[dict], Counter]:
        stats = Counter()
        raw = response.get("verifications") if isinstance(response, dict) else None
        if not isinstance(raw, list):
            stats["edit_rejected_count"] += len(actions)
            return [], stats
        by_id = {action["action_id"]: action for action in actions}
        verified = []
        min_conf = self._safe_float(config.get("critic_min_confidence"), 0.72)
        for item in raw:
            if not isinstance(item, dict):
                continue
            action = by_id.get(str(item.get("action_id") or ""))
            if not action:
                continue
            if str(item.get("verdict") or "").lower() != "verify":
                stats["edit_rejected_count"] += 1
                stats[f"critic_reject_{item.get('failure_reason') or 'unknown'}"] += 1
                continue
            confidence = self._safe_float(item.get("confidence"), 0.0)
            if confidence < min_conf:
                stats["edit_rejected_count"] += 1
                continue
            enriched = dict(action)
            enriched["critic_confidence"] = confidence
            enriched["critic_failure_reason"] = str(item.get("failure_reason") or "none")
            verified.append(enriched)
            stats["edit_applied_count"] += 1
        stats["changed_edge_count"] += len(verified)
        return verified, stats

    def _expand_systematic_replacements(
        self, actions: list[dict],
        *,
        base_triples: list[tuple[str, str, str]],
        pairs: list[dict],
        candidates: list[dict],
        document: dict,
        windows: list[dict],
        case_bundle: dict,
        config: dict,
    ) -> tuple[list[dict], Counter]:
        """Propagate verified same-pattern parent replacements inside one document graph."""

        stats = Counter()
        groups: dict[tuple[str, str, str, str, str], list[dict]] = defaultdict(list)
        replaced_old_keys = set()
        for action in actions:
            if action.get("action") != "REPLACE" or not action.get("old_triple") or not action.get("new_triple"):
                continue
            old = tuple(action["old_triple"])
            new = tuple(action["new_triple"])
            key = (old[1], self._graph_normalize_label(old[2]), new[1], self._graph_normalize_label(new[2]), self._subject_pattern(old[0]))
            groups[key].append(action)
            replaced_old_keys.add(self._triple_key(old))

        min_examples = self._safe_int(config.get("systematic_replacement_min_examples"), 3)
        max_extra = self._safe_int(config.get("systematic_replacement_max_extra"), 40)
        if min_examples <= 0 or max_extra <= 0:
            return actions, stats

        support = self._parent_support_set(candidates, pairs, document, windows, case_bundle)
        expanded = list(actions)
        added = 0
        for (old_predicate, old_object_norm, new_predicate, new_object_norm, pattern), examples in groups.items():
            if len(examples) < min_examples or new_object_norm not in support:
                continue
            template = sorted(examples, key=lambda item: -self._safe_float(item.get("critic_confidence") or item.get("confidence"), 0.0))[0]
            new_object_surface = template["new_triple"][2]
            support_case_ids = sorted({case_id for item in examples for case_id in item.get("support_case_ids") or []})
            current_evidence_ids = sorted({eid for item in examples for eid in item.get("current_evidence_ids") or []})
            confidence = max(0.0, min(1.0, self._safe_float(template.get("critic_confidence") or template.get("confidence"), 0.0) - 0.02))
            for subject, predicate, object_label in base_triples:
                if added >= max_extra:
                    break
                old = (subject, predicate, object_label)
                if self._triple_key(old) in replaced_old_keys:
                    continue
                if predicate != old_predicate or self._graph_normalize_label(object_label) != old_object_norm:
                    continue
                if self._subject_pattern(subject) != pattern:
                    continue
                new = (subject, new_predicate, new_object_surface)
                if self._triple_key(new) == self._triple_key(old) or self._graph_normalize_label(subject) == new_object_norm:
                    continue
                expanded.append(
                    {
                        "action_id": f"sys_replace#{added + 1}",
                        "action": "REPLACE",
                        "old_triple_id": None,
                        "old_triple": list(old),
                        "new_triple": list(new),
                        "source_pair_id": None,
                        "confidence": confidence,
                        "critic_confidence": confidence,
                        "support_case_ids": support_case_ids,
                        "current_evidence_ids": current_evidence_ids,
                        "reason": "same document same-pattern replacement verified by multiple examples",
                        "decision_source": "systematic_replacement_expansion",
                    }
                )
                replaced_old_keys.add(self._triple_key(old))
                added += 1
            if added >= max_extra:
                break
        if added:
            stats["systematic_replacement_added_count"] += added
            stats["edit_applied_count"] += added
            stats["changed_edge_count"] += added
            stats["replace_count"] += added
        return expanded, stats

    def _apply_actions(self, base_triples: list[tuple[str, str, str]], actions: list[dict], config: dict) -> list[tuple[str, str, str]]:
        triples = list(base_triples)
        triple_set = {self._triple_key(triple) for triple in triples}
        for action in actions:
            old = tuple(action["old_triple"]) if action.get("old_triple") else None
            new = tuple(action["new_triple"]) if action.get("new_triple") else None
            if action["action"] in {"REJECT", "REPLACE"} and old:
                key = self._triple_key(old)
                triples = [triple for triple in triples if self._triple_key(triple) != key]
                triple_set.discard(key)
            if action["action"] in {"REPLACE", "ADD"} and new and new[1] in self._allowed_predicates:
                if self._graph_normalize_label(new[0]) == self._graph_normalize_label(new[2]):
                    continue
                key = self._triple_key(new)
                if key not in triple_set:
                    triples.append(new)
                    triple_set.add(key)
        max_triples = self._safe_int(config.get("max_verified_triples_per_doc"), 45)
        triples = sorted(triples, key=lambda item: (self._graph_normalize_label(item[0]), item[1], self._graph_normalize_label(item[2])))
        return triples[:max_triples]

    def _build_edit_items(
        self, *,
        base_triples: list[tuple[str, str, str]],
        pairs: list[dict],
        candidates: list[dict],
        document: dict,
        windows: list[dict],
        config: dict,
    ) -> dict:
        base_items = [
            {"triple_id": f"base#{idx}", "triple": [subject, predicate, object_label]}
            for idx, (subject, predicate, object_label) in enumerate(base_triples, start=1)
        ][: self._safe_int(config.get("max_base_triples_for_edit"), 80)]
        existing_pairs = {(self._graph_normalize_label(subject), self._graph_normalize_label(object_label)) for subject, _, object_label in base_triples}
        missing = []
        for pair in pairs[: self._safe_int(config.get("max_pairs_for_edit_candidates"), 180)]:
            subject = self._clean_text(pair.get("subject"))
            object_label = self._clean_text(pair.get("object"))
            if not subject or not object_label:
                continue
            if (self._graph_normalize_label(subject), self._graph_normalize_label(object_label)) in existing_pairs:
                continue
            missing.append(
                {
                    "pair_id": str(pair.get("pair_id") or pair.get("id") or f"pair#{len(missing)+1}"),
                    "rank": self._safe_int(pair.get("rank"), len(missing) + 1),
                    "subject": subject,
                    "object": object_label,
                    "sources": pair.get("sources") or pair.get("source") or [],
                    "features": pair.get("features") or {},
                    "evidence": self._clean_text(pair.get("evidence") or pair.get("pair_evidence") or "")[
                        : self._safe_int(config.get("pair_evidence_chars"), 260)
                    ],
                }
            )
            if len(missing) >= self._safe_int(config.get("max_missing_pair_action_items"), 80):
                break
        return {
            "base_triples": base_items,
            "missing_pair_candidates": missing,
            "current_parent_candidates": self._current_parent_candidates(pairs, candidates, document, windows, config),
        }

    def _parent_support_set(self, candidates: list[dict], pairs: list[dict], document: dict, windows: list[dict], case_bundle: dict) -> set[str]:
        norms = set()
        for item in candidates:
            norms.add(self._graph_normalize_label(item.get("canonical_label") or item.get("label") or item.get("entity")))
        for pair in pairs:
            norms.add(self._graph_normalize_label(pair.get("object")))
        for case in case_bundle.get("parent_policy_cases") or []:
            norms.add(self._graph_normalize_label(case.get("label") or case.get("parent_norm")))
        current_text = " ".join(
            [self._clean_text(document.get("title")), self._clean_text(document.get("text") or document.get("context"))]
            + [self._clean_text(window.get("text") or window.get("window") or window.get("snippet")) for window in windows]
        )
        for item in list(norms):
            if item and item in self._graph_normalize_label(current_text):
                norms.add(item)
        return {norm for norm in norms if norm}

    def _is_broader_train_analogy(
        self, *,
        old_triple: tuple[str, str, str],
        new_triple: tuple[str, str, str],
        current_parent_norms: set[str],
        case_bundle: dict,
    ) -> bool:
        """Block replacing a local/current parent with a broader retrieved train analogy."""

        new_norm = self._graph_normalize_label(new_triple[2])
        old_norm = self._graph_normalize_label(old_triple[2])
        if new_norm not in self._train_parent_norms(case_bundle):
            return False
        if old_norm == new_norm:
            return False
        new_tokens = set(new_norm.split())
        if not new_tokens:
            return False
        for current_norm in current_parent_norms:
            if current_norm in {new_norm, old_norm}:
                continue
            current_tokens = set(current_norm.split())
            if new_tokens < current_tokens or current_norm.endswith(" " + new_norm):
                return True
        return False

    def _is_train_parent_over_current_local_subject(
        self, *,
        old_triple: tuple[str, str, str],
        new_triple: tuple[str, str, str],
        current_parent_by_norm: dict[str, dict],
        case_bundle: dict,
        config: dict,
    ) -> bool:
        """Avoid turning a current document's own local parent node into a broad train parent."""

        new_norm = self._graph_normalize_label(new_triple[2])
        if new_norm not in self._train_parent_norms(case_bundle):
            return False
        subject_norm = self._graph_normalize_label(old_triple[0])
        if self._subject_pattern(old_triple[0]) in {"dotted_code", "file_suffix"}:
            return False
        subject_info = current_parent_by_norm.get(subject_norm)
        if not subject_info:
            return False
        subject_is_parent_like = self._safe_int(subject_info.get("object_count"), 0) >= 2 or (
            self._safe_int(subject_info.get("object_count"), 0) >= 1 and bool(subject_info.get("appears_in_current_text"))
        )
        if not subject_is_parent_like:
            return False
        new_info = current_parent_by_norm.get(new_norm)
        if new_info and new_info.get("appears_in_current_text"):
            return False
        return True

    def _train_parent_norms(self, case_bundle: dict) -> set[str]:
        return {
            self._graph_normalize_label(case.get("label") or case.get("parent_norm"))
            for case in case_bundle.get("parent_policy_cases") or []
            if self._graph_normalize_label(case.get("label") or case.get("parent_norm"))
        }

    def _canonicalize_triples(
        self, triples: list[tuple[str, str, str]],
        pairs: list[dict],
        candidates: list[dict],
        document: dict,
        windows: list[dict],
        config: dict | None = None,
    ) -> list[tuple[str, str, str]]:
        """Map LLM-generated surfaces back to candidate/pair/current-document surfaces when possible."""

        surfaces = self._build_surface_map(pairs, candidates, document, windows)
        rows = []
        for subject, predicate, object_label in triples:
            subject_surface = surfaces.get(self._graph_normalize_label(subject), subject)
            object_surface = surfaces.get(self._graph_normalize_label(object_label), object_label)
            subject_surface = self._preferred_output_surface(subject_surface, config)
            object_surface = self._preferred_output_surface(object_surface, config)
            rows.append((subject_surface, predicate, object_surface))
        return self._dedupe_triples(rows)

    def _build_surface_map(self, pairs: list[dict], candidates: list[dict], document: dict, windows: list[dict]) -> dict[str, str]:
        surfaces: dict[str, str] = {}
        for item in candidates:
            label = self._clean_text(item.get("canonical_label") or item.get("label") or item.get("entity"))
            if label:
                self._add_surface(surfaces, label)
        for pair in pairs:
            for key in ("subject", "object"):
                label = self._clean_text(pair.get(key))
                if label:
                    self._add_surface(surfaces, label)
        for text in [document.get("title"), document.get("text") or document.get("context")]:
            for phrase in self._extract_surface_phrases(text):
                self._add_surface(surfaces, phrase)
        for window in windows:
            for phrase in self._extract_surface_phrases(window.get("text") or window.get("window") or window.get("snippet")):
                self._add_surface(surfaces, phrase)
        return surfaces

    def _add_surface(self, surfaces: dict[str, str], label: str) -> None:
        norm = self._graph_normalize_label(label)
        if not norm:
            return
        surfaces[norm] = self._choose_surface(surfaces.get(norm), label)

    def _preferred_output_surface(self, label: str, config: dict | None = None) -> str:
        text = self._clean_text(label)
        if not text:
            return text
        if "_" in text:
            spaced = self._clean_text(text.replace("_", " "))
            if spaced:
                return spaced.lower()
        return text

    def _extract_surface_phrases(self, value) -> list[str]:
        text = self._clean_text(value)
        if not text:
            return []
        # Keep this intentionally conservative: current text helps surface forms, not open generation.
        phrases = []
        for match in re.finditer(r"\b[A-Za-z]+(?:[_ ][A-Za-z0-9]+){1,5}\b", text):
            phrase = self._clean_text(match.group(0))
            if 2 <= len(phrase.split()) <= 6 or "_" in phrase:
                phrases.append(phrase)
        return phrases[:80]

    def _parse_record_triples(self, record: dict) -> list[tuple[str, str, str]]:
        raw = record.get("primitive_ontology_triples")
        if raw is None:
            raw = record.get("verified_triples") or record.get("triples") or []
        triples = []
        for item in raw if isinstance(raw, list) else []:
            triple = self._parse_triple_value(item)
            if triple and triple[1] in self._allowed_predicates:
                triples.append(triple)
        return self._dedupe_triples(triples)

    def _parse_triple_value(self, value) -> tuple[str, str, str] | None:
        if isinstance(value, dict):
            subject = value.get("subject")
            predicate = value.get("predicate") or value.get("relation")
            object_label = value.get("object") or value.get("type")
        elif isinstance(value, (list, tuple)) and len(value) >= 3:
            subject, predicate, object_label = value[:3]
        else:
            return None
        subject = self._clean_text(subject)
        predicate = self._canonical_predicate(predicate)
        object_label = self._clean_text(object_label)
        if subject and predicate and object_label:
            return subject, predicate, object_label
        return None

    def _prepare_pairs(self, pair_record: dict, config: dict) -> list[dict]:
        pairs = pair_record.get("pairs") or []
        rows = []
        for index, item in enumerate(pairs if isinstance(pairs, list) else [], start=1):
            if not isinstance(item, dict):
                continue
            row = dict(item)
            row.setdefault("rank", index)
            row.setdefault("pair_id", f"{pair_record.get('id') or 'doc'}#{self._safe_int(row.get('rank'), index)}")
            rows.append(row)
        rows.sort(key=lambda item: self._safe_int(item.get("rank"), 10**9))
        return rows[: self._safe_int(config.get("max_pairs_for_context"), 180)]

    def _output_record(self, doc_id: str, triples: list[tuple[str, str, str]], actions: list[dict], config: dict) -> dict:
        primitive = [[subject, predicate, object_label] for subject, predicate, object_label in triples]
        action_by_new = {self._triple_key(tuple(action["new_triple"])): action for action in actions if action.get("new_triple")}
        verified = []
        for subject, predicate, object_label in triples:
            action = action_by_new.get(self._triple_key((subject, predicate, object_label)), {})
            verified.append(
                {
                    "subject": subject,
                    "predicate": predicate,
                    "object": object_label,
                    "confidence": action.get("critic_confidence") or action.get("confidence") or 1.0,
                    "decision_source": action.get("decision_source") or "base_graph_passthrough",
                    "support_case_ids": action.get("support_case_ids") or [],
                    "current_evidence_ids": action.get("current_evidence_ids") or [],
                }
            )
        return {"id": doc_id, "primitive_ontology_triples": primitive, "verified_triples": verified, "candidate_triples": []}

    def _passthrough_record(self, doc_id: str, base_triples: list[tuple[str, str, str]], config: dict) -> dict:
        return self._output_record(doc_id, base_triples[: self._safe_int(config.get("max_verified_triples_per_doc"), 45)], [], config)

    def _dedupe_triples(self, triples: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
        seen = set()
        rows = []
        for triple in triples:
            key = self._triple_key(triple)
            if key not in seen:
                rows.append(triple)
                seen.add(key)
        return rows

    def _triple_key(self, triple: tuple[str, str, str]) -> tuple[str, str, str]:
        return (self._graph_normalize_label(triple[0]), self._canonical_predicate(triple[1]), self._graph_normalize_label(triple[2]))

    def _min_confidence_for_action(self, action: str, config: dict) -> float:
        if action == "ADD":
            return self._safe_float(config.get("edit_min_add_confidence"), 0.84)
        if action == "REPLACE":
            return self._safe_float(config.get("edit_min_replace_confidence"), 0.78)
        if action == "REJECT":
            return self._safe_float(config.get("edit_min_reject_confidence"), 0.78)
        return 1.0

    def _emit(self, callback, event: dict) -> None:
        if callback:
            callback(event)

    def _emit_doc(
        self, callback,
        index: int,
        total: int,
        doc_id: str,
        audit: dict,
        case_bundle: dict,
        output_triples: list,
        stats: Counter,
    ) -> None:
        self._emit(
            callback,
            {
                "phase": "graph_revision_summary",
                "index": index,
                "total": total,
                "doc_id": doc_id,
                "audit": audit,
                "case_bundle": case_bundle,
                "output_triple_count": len(output_triples),
                "stats": stats,
            },
        )

    # ---------------------------------------------------------------------------
    # Section 6: Pipeline records and progress lines
    # ---------------------------------------------------------------------------

    def _load_records_by_id(self, records: list[dict], ids: list[str] | None = None) -> dict[str, dict]:
        wanted = set(ids or [])
        by_id: dict[str, dict] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            doc_id = str(record.get("id") or "")
            if wanted and doc_id not in wanted:
                continue
            by_id[doc_id] = record
        missing = [doc_id for doc_id in ids or [] if doc_id not in by_id]
        if missing:
            raise ValueError(f"Records are missing {len(missing)} processed ids; first missing id: {missing[0]}")
        return by_id

    def _print_parent_selection_progress(self, event: dict) -> None:
        phase = str(event.get("phase") or "")
        index = int(event.get("index") or 0)
        total = int(event.get("total") or 0)
        doc_id = str(event.get("doc_id") or "")
        stats = event.get("stats") or {}
        if phase == "parent_selection_start":
            print(
                "[parent-selection][start "
                f"{index}/{total}] doc_id={doc_id} "
                f"pairs={int(event.get('pair_count') or 0)} "
                f"batches={int(event.get('batch_count') or 0)}",
                flush=True,
            )
            return
        if phase == "parent_selection_profile":
            profile = event.get("anchor_profile") or {}
            allowed = ",".join(profile.get("allowed_anchor_targets") or []) or "-"
            print(
                "[parent-selection][profile "
                f"{index}/{total}] doc_id={doc_id} "
                f"profile={profile.get('doc_profile') or 'unknown'} "
                f"allowed={allowed} "
                f"confidence={float(profile.get('confidence') or 0.0):.2f} "
                f"api={int(stats.get('api_calls') or 0)} "
                f"cache={int(stats.get('cache_hits') or 0)} "
                f"fail={int(stats.get('failure_count') or 0)}",
                flush=True,
            )
            return
        if phase == "parent_selection_document_items":
            selection = event.get("document_item_selection") or {}
            print(
                "[parent-selection][doc-items "
                f"{index}/{total}] doc_id={doc_id} "
                f"selected={len(selection.get('accepted_pair_ids') or [])} "
                f"rejected={len(selection.get('rejected_pair_ids') or [])} "
                f"api={int(stats.get('api_calls') or 0)} "
                f"cache={int(stats.get('cache_hits') or 0)} "
                f"fail={int(stats.get('failure_count') or 0)}",
                flush=True,
            )
            return
        if phase == "parent_selection_batch":
            reason = str(event.get("failure_reason") or "")
            suffix = f" reason={self._base_clip_text(reason, 140)}" if reason else ""
            pass_name = str(event.get("pass_name") or "batch")
            print(
                f"[parent-selection][{pass_name} "
                f"{index}/{total}] doc_id={doc_id} "
                f"batch={int(event.get('batch_index') or 0)}/{int(event.get('batch_total') or 0)} "
                f"pairs={int(event.get('batch_pair_count') or 0)} "
                f"api={int(stats.get('api_calls') or 0)} "
                f"cache={int(stats.get('cache_hits') or 0)} "
                f"fail={int(stats.get('failure_count') or 0)} "
                f"accepted_so_far={int(event.get('accepted_so_far') or 0)} "
                f"rejected_so_far={int(event.get('rejected_so_far') or 0)}"
                f"{suffix}",
                flush=True,
            )
            return
        diagnostics = event.get("diagnostics") or {}
        print(
            "[parent-selection][doc "
            f"{index}/{total}] doc_id={doc_id} "
            f"api={int(stats.get('api_calls') or 0)} "
            f"cache={int(stats.get('cache_hits') or 0)} "
            f"fail={int(stats.get('failure_count') or 0)} "
            f"validated={int(diagnostics.get('validated_pair_count') or 0)} "
            f"is_a={int(diagnostics.get('accepted_is_a') or 0)} "
            f"instance_of={int(diagnostics.get('accepted_instance_of') or 0)} "
            f"rejected={int(diagnostics.get('rejected_count') or 0)} "
            f"output={int(diagnostics.get('output_triple_count') or 0)} "
            f"second_chance={int(diagnostics.get('second_chance_accepted_count') or 0)}",
            flush=True,
        )

    def _base_clip_text(self, value: str, limit: int) -> str:
        text = " ".join(str(value or "").split())
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 3)].rstrip() + "..."

    def _graph_print_progress(self, event: dict) -> None:
        phase = str(event.get("phase") or "")
        index = int(event.get("index") or 0)
        total = int(event.get("total") or 0)
        doc_id = str(event.get("doc_id") or "")
        stats = event.get("stats") or {}
        if phase == "graph_revision_start":
            print(
                "[graph-revision][start "
                f"{index}/{total}] doc_id={doc_id} "
                f"base_triples={int(event.get('base_triple_count') or 0)} "
                f"pairs={int(event.get('pair_count') or 0)} "
                f"candidates={int(event.get('candidate_count') or 0)}",
                flush=True,
            )
            return
        if phase == "graph_revision_audit":
            audit = event.get("audit") or {}
            counts = (event.get("case_bundle") or {}).get("retrieval_case_counts_by_type") or {}
            print(
                "[graph-revision][audit "
                f"{index}/{total}] doc_id={doc_id} "
                f"status={audit.get('graph_status') or 'unknown'} "
                f"recommend={audit.get('edit_recommendation') or '-'} "
                f"confidence={float(audit.get('confidence') or 0.0):.2f} "
                "retrieved="
                f"document:{int(counts.get('document') or 0)} "
                f"parent:{int(counts.get('parent_policy') or 0)} "
                f"pattern:{int(counts.get('subject_pattern') or 0)} "
                f"contrast:{int(counts.get('edge_contrast') or 0)} "
                f"negative:{int(counts.get('hard_negative') or 0)} "
                f"api={int(stats.get('api_calls') or 0)} "
                f"cache={int(stats.get('cache_hits') or 0)} "
                f"fail={int(stats.get('failure_count') or 0)}",
                flush=True,
            )
            return
        if phase == "graph_revision_edit":
            print(
                "[graph-revision][edit "
                f"{index}/{total}] doc_id={doc_id} "
                f"actions={int(event.get('action_count') or 0)} "
                f"api={int(stats.get('api_calls') or 0)} "
                f"cache={int(stats.get('cache_hits') or 0)} "
                f"fail={int(stats.get('failure_count') or 0)}",
                flush=True,
            )
            return
        counts = (event.get("case_bundle") or {}).get("retrieval_case_counts_by_type") or {}
        print(
            "[graph-revision][doc "
            f"{index}/{total}] doc_id={doc_id} "
            f"audit={(event.get('audit') or {}).get('graph_status') or 'unknown'} "
            "retrieved="
            f"document:{int(counts.get('document') or 0)} "
            f"parent:{int(counts.get('parent_policy') or 0)} "
            f"pattern:{int(counts.get('subject_pattern') or 0)} "
            f"contrast:{int(counts.get('edge_contrast') or 0)} "
            f"negative:{int(counts.get('hard_negative') or 0)} "
            f"edits={int(stats.get('replace_count') or 0)}/"
            f"{int(stats.get('add_count') or 0)}/"
            f"{int(stats.get('reject_count') or 0)} "
            f"changed_edges={int(stats.get('changed_edge_count') or 0)} "
            f"output={int(event.get('output_triple_count') or 0)} "
            f"api={int(stats.get('api_calls') or 0)} "
            f"cache={int(stats.get('cache_hits') or 0)} "
            f"fail={int(stats.get('failure_count') or 0)}",
            flush=True,
        )

    def _plain(self, value, sort_keys: bool = False):
        """
    Copy a stage's result the way the submission's JSON files passed it to the next stage: new dicts and lists,
    tuples as lists, plain numbers and strings, string keys, and, with ``sort_keys``, sorted keys (endpoint discovery
    wrote its files with sorted keys).
    """
        if isinstance(value, dict):
            items = sorted(value.items()) if sort_keys else value.items()
            return {self._plain_key(key): self._plain(item, sort_keys) for key, item in items}
        if isinstance(value, (list, tuple)):
            return [self._plain(item, sort_keys) for item in value]
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            return float(value)
        if isinstance(value, str):
            return str(value)
        return value

    def _plain_key(self, key) -> str:
        """A dict key as a JSON object key."""
        if isinstance(key, str):
            return str(key)
        if key is None:
            return "null"
        if isinstance(key, bool):
            return "true" if key else "false"
        if isinstance(key, float):
            return float.__repr__(float(key))
        return int.__repr__(int(key))

    def _cache_path(self, cache_dir: str | Path, file_name: str) -> str:
        """A cache file's path; the stages fill in its ``{split}``, so braces in the folder name are escaped."""
        folder = str(Path(cache_dir)).replace("{", "{{").replace("}", "}}")
        return str(Path(folder) / file_name)

    def _stage_header(self, label: str, show_progress: bool) -> None:
        if show_progress:
            print(f"\n[VUL337] {label}", flush=True)

    def _init_tables(self):
        """Set the tables and patterns of the submission's code."""

        # =====================================================================================================================
        # Stage 1: evidence-grounded endpoint discovery (evidence_grounded_endpoint_discovery.py)
        # =====================================================================================================================
        # Evidence-grounded endpoint discovery for the Full configuration.
        #
        # The component selects document evidence windows, extracts local surface forms,
        # aligns supported forms to a train-only canonical label bank, and exports a
        # bounded endpoint pool with stable identifiers and provenance. Development and
        # evaluation gold are not consumed by the prediction path.
        self._stopwords = {
            "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
            "in", "into", "is", "it", "of", "on", "or", "that", "the", "their",
            "these", "this", "to", "with", "within",
        }

        self._weak_labels = {
            "accuracy", "activity", "analysis", "approach", "background", "category",
            "classification", "complexity", "component", "context", "data",
            "development", "document", "example", "feature", "information", "method",
            "model", "operation", "process", "quality", "reference", "research",
            "result", "system", "technique", "technology", "type", "value",
        }

        self._cue_re = re.compile(
            r"\b("
            r"is a|is an|are a|are an|classified as|categorized as|known as|"
            r"referred to as|belongs to|subclass of|variant of|type of|"
            r"includes|including|such as|consists of|encompasses|represents"
            r")\b",
            re.I,
        )

        # =====================================================================================================================
        # Stage 1: evidence-grounded endpoint discovery (evidence_grounded_endpoint_discovery.py)
        # =====================================================================================================================
        # Evidence-grounded endpoint discovery for the Full configuration.
        #
        # The component selects document evidence windows, extracts local surface forms,
        # aligns supported forms to a train-only canonical label bank, and exports a
        # bounded endpoint pool with stable identifiers and provenance. Development and
        # evaluation gold are not consumed by the prediction path.
        self._evidence_extraction_prompt_version = "endpoint_discovery_evidence_extraction"
        self._canonical_alignment_prompt_version = "endpoint_discovery_canonical_alignment"
        self._rationale_selection_prompt_version = "endpoint_discovery_rationale_selection"
        self._pair_preserving_repair_prompt_version = "endpoint_discovery_pair_repair"
        self._endpoint_discovery_prompt_version = "endpoint_discovery_full"

        # ---------------------------------------------------------------------------
        # Section 2: Label normalization and lexical features
        # ---------------------------------------------------------------------------

        self._word_re = re.compile(r"[0-9a-z]+")

        # ---------------------------------------------------------------------------
        # Section 4: Parent-anchor and file-alias injection
        # ---------------------------------------------------------------------------

        self._document_cue_re = re.compile(
            r"\b(document|documentation|repository|archive|archival|metadata|catalog|knowledge base|"
            r"technical documentation|document management|data archive|registry)\b",
            re.IGNORECASE,
        )
        self._product_service_cue_re = re.compile(
            r"\b(product|products|service|services|consumer market|consumer markets|industrial ecosystem|"
            r"industrial ecosystems|asset catalog|asset cataloging)\b",
            re.IGNORECASE,
        )
        self._system_cue_re = re.compile(
            r"\b(environmental system|observing system|transport system|constructed transport system|processing line|"
            r"conveyor system|hydrographic feature|carbonate system of ocean water|interrelations of diverse systems)\b",
            re.IGNORECASE,
        )
        self._file_suffix_re = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_ .()'/-]{0,80}\.(?:ttl|rdf)\b", re.IGNORECASE)

        # ---------------------------------------------------------------------------
        # Section 5: Rule-based pair proposal builder
        # ---------------------------------------------------------------------------

        self._parent_after_cues = (
            " is a ",
            " is an ",
            " are a ",
            " are an ",
            " is classified as ",
            " are classified as ",
            " classified as ",
            " categorized as ",
            " belongs to ",
            " belong to ",
            " type of ",
            " subclass of ",
            " subset of ",
            " member of ",
            " recognized as ",
            " defined as ",
            " serves as ",
            " falls under ",
        )

        self._parent_before_cues = (
            " includes ",
            " include ",
            " including ",
            " encompasses ",
            " comprise ",
            " comprises ",
            " such as ",
        )

        self._relation_window_types = {"classification", "definition", "relation_cue", "enumeration", "long_enumeration"}
        self._parent_like_tokens = {
            "additive",
            "category",
            "class",
            "classification",
            "codelist",
            "configuration",
            "current",
            "disease",
            "entity",
            "family",
            "food",
            "hake",
            "method",
            "mineral",
            "model",
            "process",
            "product",
            "substance",
            "topic",
            "type",
            "unit",
        }
        self._overgeneral_singleton_anchors = {
            "berry",
            "class",
            "disease",
            "entity",
            "fruit",
            "group",
            "object",
            "product",
            "substance",
            "thing",
            "type",
            "variety",
        }
        self._dynamic_anchor_specificity_penalty_tokens = {"form", "forms", "mixed", "overview", "subclass"}
        self._anchor_support_sources = {"canonical_verified", "llm_window", "train_canonical_retrieval"}
        self._strong_rule_retention_sources = {
            "candidate_layer_pair_diagnostic",
            "explicit_parent_after_cue",
            "explicit_parent_before_cue",
            "lexical_containment",
            "lexical_head",
            "parenthetical_variant",
            "same_window",
        }
        self._default_semantic_type_anchors = {
            "beef steak raw",
            "circumscissile capsule fruit",
            "crohn s disease",
            "etelinae",
            "food physical quality",
            "inflammatory bowel disease",
            "leaf",
            "metacarcinus",
            "mm topic computational discrete",
            "opacity",
            "optical quality",
            "protein",
            "radioisotope",
            "radionuclide",
            "salt water",
            "suspended substance",
            "vascular leaf",
            "water vapor",
        }
        self._downstream_parent_anchor_source = "downstream_parent_anchor"
        self._downstream_file_alias_source = "downstream_file_alias"
        self._dynamic_doc_type_anchor_source = "dynamic_doc_type_anchor"

        self._parent_selection_allowed_predicates = {"is-a", "instance-of"}

        self._second_chance_strong_signals = {
            "llm_selected",
            "llm_added",
            "semantic_type_anchor",
            "dynamic_doc_type_anchor",
            "explicit_parent_after_cue",
            "explicit_parent_before_cue",
            "rule_retention_boost",
            "topic_parent_propagation",
            "same_window_parent_expansion",
            "definition_or_classification",
            "enumeration",
        }

        # ---------------------------------------------------------------------------
        # Section 3: Train-only case index
        # ---------------------------------------------------------------------------
        self._allowed_predicates = {"is-a", "instance-of"}
        self._train_case_index_version = "train_case_index"

        # =====================================================================================================================
        # In-memory runner
        # =====================================================================================================================
        # The four stages in order, as the submission's command-line entry points ran them, with their results passed on as
        # lists and dicts instead of JSON files.

        # LLM response cache files of each stage, kept in ``run_stages``'s ``cache_dir``.
        self._stage_cache_files = {
            "endpoint": {
                "stage2_cache_path": "candidates_stage2_{split}_cache.json",
                "stage3_cache_path": "candidates_stage3_{split}_cache.json",
            },
            "pairs": {"llm_pair_cache_path": "pair_construction_llm_{split}_cache.json"},
            "parents": {"parent_selection_cache_path": "parent_selection_{split}_cache.json"},
            "graph": {"graph_revision_cache_path": "graph_revision_{split}_cache.json"},
        }


class VUL337ZSLearner(PrimitiveOntologyLearner):
    """
    VUL337-OL's learner for ontology expansion (LLMs4OL 2026, Task B, Reuse).

    For each record it finds the new terms: the record's terms and types that are not yet in its initial ontology. One
    request to a chat model then gives every new term one parent, chosen among the parents of the initial ontology,
    and one relation. So each new term gets at most one triple. The team used Xiaomi's ``mimo-v2.5-pro``.

    It is zero-shot: ``fit`` does nothing.

    Example::

        learner = VUL337ZSLearner(api_key="...")
        learner.load()
        predictions = learner.predict(test_records, task="ontology_expansion", ontologizer=False)
    """

    def __init__(
        self,
        model_id: str = "mimo-v2.5-pro",
        api_key: str = "",
        base_url: str = "https://api.xiaomimimo.com/v1",
        *,
        # Model calls
        temperature: float = 0.1,
        max_new_tokens: int = 4096,
        max_tokens_field: str = "max_tokens",
        thinking_type: Optional[str] = "disabled",
        request_timeout: float = 120.0,
        max_attempts: int = 3,
        # Prompts
        relations: Optional[List[str]] = None,
        system_prompt: Optional[str] = None,
        user_prompt_template: Optional[str] = None,
        # Record fields
        initial_ontology_field: str = "initial-primitive-ontology-triples",
        expansion_target: str = "extended-primitive-ontology-triples",
    ) -> None:
        """
        Args:
            model_id: Name of the chat model. The team used ``mimo-v2.5-pro``.
            api_key: Key for the model's API.
            base_url: Address of the OpenAI-compatible API. The team used Xiaomi MiMo's.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            max_new_tokens: Longest answer, in tokens.
            max_tokens_field: Request field for the answer-length limit: ``"max_tokens"``, or
                ``"max_completion_tokens"`` for newer OpenAI models.
            thinking_type: Sent as ``{"thinking": {"type": ...}}`` with each request; the team turned reasoning off
                with ``"disabled"``. ``None`` sends nothing (use this for APIs without the field, such as OpenAI's).
            request_timeout: Seconds to wait for one answer.
            max_attempts: How often a record is tried when the request fails or the answer has no usable triples.
                After the last try the record gets no triples.
            relations: Relations the model may use, offered after the relations of the record's initial ontology.
                ``None`` uses the team's 21.
            system_prompt: Instructions sent with each request. ``None`` uses the team's.
            user_prompt_template: Request for one record; it can use ``{context}``, ``{triples}``, ``{parents}``,
                ``{relations}`` and ``{terms}``. ``None`` uses the team's.
            initial_ontology_field: Record field with the initial triples.
            expansion_target: Record field where the predicted triples are written.
        """
        super().__init__()
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.temperature = temperature
        self.max_new_tokens = max_new_tokens
        self.max_tokens_field = max_tokens_field
        self.thinking_type = thinking_type
        self.request_timeout = request_timeout
        self.max_attempts = max_attempts

        if relations is None:
            relations = [
                "is-a", "instance-of", "equivalent class", "equivalent-class", "exact match", "same as",
                "part_of", "has part", "develops_from", "regulates", "disjoint with", "disjoint-with",
                "is defined by", "is-defined-by", "type", "tree view", "broader", "see also",
                "derives from", "domain", "range",
            ]
        self.relations = list(relations)
        if system_prompt is None:
            system_prompt = """You are an ontology extension expert. Your task is to classify new terms into an existing ontology hierarchy.

Rules:
1. Each new term must be assigned to exactly one parent from the candidate parent classes.
2. Choose the most appropriate relation type from the provided "Available relation types" for each term. Common types include "is-a" (subclass), "instance-of" (term typing), and others like "part_of", "equivalent class", etc.
3. Use the context passage and existing ontology triples to understand the semantic relationships.
4. For each term, choose the most semantically appropriate relation, parent, and briefly explain why.

You must respond with a JSON array in this exact format:
```json
[
  {"term": "new term name", "relation": "chosen relation type", "parent": "chosen parent", "reason": "brief explanation"},
  ...
]
```

No other text outside the JSON array."""
        self.system_prompt = system_prompt
        if user_prompt_template is None:
            user_prompt_template = """Context passage:
{context}

Existing ontology triples:
{triples}

Candidate parent classes: {parents}
Available relation types: {relations}
New terms to classify: {terms}

For each new term, assign it to the most appropriate parent class using the most fitting relation type. Prefer relation types that appear in the existing ontology triples, but use others if semantically justified. Respond with the JSON array."""
        self.user_prompt_template = user_prompt_template

        self.initial_ontology_field = initial_ontology_field
        self.expansion_target = expansion_target
        self.client = None
        self._fenced_block = re.compile(r"```(?:json)?\s*(.*?)```", flags=re.IGNORECASE | re.DOTALL)

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings as a dict, without the API key.

        ``VUL337ZSLearner(**learner.get_config())`` builds a learner with the same settings.
        """
        names = inspect.signature(type(self).__init__).parameters
        return {name: copy.deepcopy(getattr(self, name)) for name in names if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """Create the API client. A ``model_id`` given here replaces the chat model."""
        if model_id is not None:
            self.model_id = model_id
        from openai import OpenAI

        self.client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.request_timeout)

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """Do nothing for training records, or predict the new triples of each test record."""
        records = data if isinstance(data, list) else [data]
        if test:
            return [self.expand_record(record) for record in records]
        return None

    def expand_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """
        Predict the new triples of one record, with one request (none if the record has no new terms).

        Returns:
            ``{"id": ..., <expansion_target>: [[term, relation, parent], ...]}``.
        """
        if self.client is None:
            raise RuntimeError("Call load() before predict().")
        prepared = self._prepare(record)
        triples = self._request_triples(prepared) if prepared["new_terms"] else []
        return {"id": record["id"], self.expansion_target: triples}

    def _prepare(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """
        Find a record's new terms, its candidate parents (the objects of its initial triples) and its most common
        relation.
        """
        initial_triples = [list(triple) for triple in record.get(self.initial_ontology_field) or []]
        initial_entities = {entity for triple in initial_triples for entity in (triple[0], triple[2])}
        new_terms = sorted((set(record.get("types", [])) | set(record.get("terms", []))) - initial_entities)
        relation_counts = Counter(triple[1] for triple in initial_triples)
        return {
            "id": record["id"],
            "context": record.get("context", ""),
            "initial_triples": initial_triples,
            "candidate_parents": sorted({triple[2] for triple in initial_triples}),
            "new_terms": new_terms,
            "relation_type": relation_counts.most_common(1)[0][0] if relation_counts else "is-a",
        }

    def _relation_types(self, prepared: Dict[str, Any]) -> List[str]:
        """The relations of the initial ontology first, then the other ``relations``."""
        local = {triple[1] for triple in prepared["initial_triples"]} or {prepared["relation_type"]}
        relation_types = sorted(local)
        relation_types.extend(relation for relation in self.relations if relation not in local)
        return relation_types

    def _build_messages(self, prepared: Dict[str, Any]) -> List[Dict[str, str]]:
        """The system and user messages for one record."""
        user_content = self.user_prompt_template.format(
            context=prepared["context"],
            triples="\n".join(f"  - {s} {r} {o}" for s, r, o in prepared["initial_triples"]),
            parents=", ".join(prepared["candidate_parents"]),
            relations=", ".join(self._relation_types(prepared)),
            terms=", ".join(prepared["new_terms"]),
        )
        return [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_content},
        ]

    def _parse_json_array(self, text: Optional[str]) -> List[Any]:
        """
        Read the JSON array of an answer: the whole answer, a fenced code block, or the text from the first ``[`` on.
        Returns an empty list if none of them is a JSON array.
        """
        if not text or not text.strip():
            return []
        stripped = text.strip()
        candidates = [stripped]
        candidates.extend(match.strip() for match in self._fenced_block.findall(stripped))
        array_start = stripped.find("[")
        if array_start >= 0:
            candidates.append(stripped[array_start:])
        decoder = json.JSONDecoder()
        for candidate in candidates:
            try:
                value, _ = decoder.raw_decode(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(value, list):
                return value
        return []

    def _items_to_triples(self, items: List[Any], default_relation: str) -> List[List[str]]:
        """Turn the answer's ``{"term", "relation", "parent"}`` objects into triples."""
        triples = []
        for item in items:
            if not isinstance(item, dict):
                continue
            term, parent = item.get("term"), item.get("parent")
            relation = item.get("relation", default_relation)
            if all(isinstance(value, str) and value for value in (term, relation, parent)):
                triples.append([term, relation, parent])
        return triples

    def _call_llm(self, messages: List[Dict[str, str]]) -> str:
        """Send one request and return the answer."""
        request: Dict[str, Any] = {
            "model": self.model_id,
            "messages": messages,
            "temperature": self.temperature,
            self.max_tokens_field: self.max_new_tokens,
        }
        if self.thinking_type:
            request["extra_body"] = {"thinking": {"type": self.thinking_type}}
        response = self.client.chat.completions.create(**request)
        return response.choices[0].message.content or ""

    def _request_triples(self, prepared: Dict[str, Any]) -> List[List[str]]:
        """
        Ask the model to place a record's new terms. A failed request, or an answer without usable triples, is tried
        again after 1, 2, 4 ... (at most 8) seconds, up to ``max_attempts`` times. If the last answer still has no
        usable triples, the record gets none; if the last request failed, its error is raised.
        """
        messages = self._build_messages(prepared)
        last_error = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                answer = self._call_llm(messages)
            except Exception as error:
                last_error = error
            else:
                last_error = None
                triples = self._items_to_triples(self._parse_json_array(answer), prepared["relation_type"])
                if triples:
                    return triples
            if attempt < self.max_attempts:
                time.sleep(min(2 ** (attempt - 1), 8))
        if last_error is not None:
            raise RuntimeError(f"The request for record {prepared['id']} failed {self.max_attempts} times: "
                               f"{last_error}") from last_error
        return []