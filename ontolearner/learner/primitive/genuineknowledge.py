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

import hashlib
import json
import os
import re
import time
from collections import Counter, OrderedDict, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import numpy as np
from rapidfuzz import fuzz
from ...base import PrimitiveOntologyLearner

class GenuineKnowledgePrimitiveLearner(PrimitiveOntologyLearner):
    """
    Retrieval-augmented learner for primitive ontology construction and expansion.

    This learner uses domain-aware semantic retrieval, few-shot prompting, surface correction, and non-taxonomic relation refinement to construct
    primitive ontologies. For ontology expansion, it combines multi-model generation, debate-based conflict resolution, and relation verification.

    Example::

        >>> learner = GenuineKnowledgePrimitiveLearner()
        >>> learner.load()
        >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
        >>> predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)
    """

    def __init__(
        self,
        model_id: str = "claude-opus-4-6",
        embedding_model_id: str = "Qwen/Qwen3-Embedding-4B",
        expansion_models: Sequence[str] = ("deepseek-v4-flash", "claude-opus-4-6", "claude-opus-4-7"),
        arbiter_model_id: str = "claude-opus-4-7",
        domain_model_id: Optional[str] = None,
        non_taxonomic_model_id: Optional[str] = None,
        device: str = "cuda",
        batch_size: Optional[int] = None,
        embed_max_length: int = 2048,
        construction_k: int = 8,
        expansion_k: int = 5,
        domain_min_pool: int = 8,
        debate_rounds: int = 2,
        temperature: float = 0.0,
        max_tokens: int = 16384,
        max_retries: int = 3,
        request_timeout: float = 300.0,
        cache_dir: Optional[str] = None,
        model_settings: Optional[Dict[str, Dict[str, Any]]] = None,
        completion_fn: Optional[Any] = None,
        embedding_fn: Optional[Any] = None,
        client: Optional[Any] = None,
        debate_models: Optional[Sequence[str]] = None,
        debate_few_shot: int = 1,
        construction_max_example_triples: int = 0,
        expansion_max_example_triples: int = 0,
        debate_max_example_triples: int = 0,
        expansion_domain_model_id: Optional[str] = None,
        construction_train_data: Optional[List[Dict[str, Any]]] = None,
        debate_enabled: bool = True,
        non_taxonomic_llm: bool = True,
        construction_embed_max_length: int = 4096,
        debate_max_tokens: Optional[int] = None,
        construction_batch_size: int = 16,
        expansion_batch_size: int = 1,
        construction_judge_max_tokens: int = 1800,
        construction_system_prompt: Optional[str] = None,
        construction_header: Optional[str] = None,
        construction_rules_block_head: Optional[str] = None,
        construction_relation_prompt: Optional[str] = None,
        construction_term_hygiene: Optional[str] = None,
        construction_domain_prompt: Optional[str] = None,
        construction_prompt: Optional[str] = None,
        construction_training_judge_system: Optional[str] = None,
        construction_training_judge_prompt: Optional[str] = None,
        construction_equivalence_prune_system: Optional[str] = None,
        construction_equivalence_prune_prompt: Optional[str] = None,
        expansion_system_prompt: Optional[str] = None,
        expansion_prompt: Optional[str] = None,
        expansion_abstractness_score_system: Optional[str] = None,
        expansion_abstractness_score_prompt: Optional[str] = None,
        expansion_non_taxonomic_verify_system: Optional[str] = None,
        expansion_non_taxonomic_verify_prompt: Optional[str] = None,
        domain_anchors: Optional[Sequence[Tuple[str, str]]] = None,
        domain_system_prompt: Optional[str] = None,
        domain_prompt: Optional[str] = None,
        debate_system_prompt: Optional[str] = None,
        debate_prompt: Optional[str] = None,
        debate_reconsideration_prompt: Optional[str] = None,
        arbiter_prompt: Optional[str] = None,
        min_relation_count: int = 5,
        min_reflex_count: int = 5,
        domain_max_tokens: int = 64,
        expansion_verify_max_tokens: int = 300,
        expansion_train_fuzzy_mode: str = "guarded",
        expansion_fuzzy_threshold: float = 90.0,
        expansion_self_loop_relations: Optional[Sequence[str]] = None,
        min_self_loop_frequency: int = 2,
        min_abstractness_score: int = 9,
        min_relation_score: int = 8,
    ) -> None:
        """
        Configure the learner's models, retrieval settings, prompts and relation filters.

        Custom prompt templates support the placeholders documented below. Literal braces must be escaped as ``{{`` and ``}}`` in templates formatted using ``str.format()``.

        Args:
            model_id: Construction extraction model identifier.
            embedding_model_id: Embedding model identifier used for retrieval.
            expansion_models: Three expansion generator model identifiers.
            arbiter_model_id: Model used when debate agents do not converge.
            domain_model_id: Optional shared domain model override for both tasks.
            non_taxonomic_model_id: Optional non-taxonomic relation verifier model.
            device: Device used for passage embeddings.
            batch_size: Optional shared override for both embedding batch sizes.
            embed_max_length: Maximum expansion embedding input tokens.
            construction_k: Number of construction demonstrations.
            expansion_k: Number of expansion demonstrations.
            domain_min_pool: Minimum number of in-domain construction examples.
            debate_rounds: Maximum number of expansion debate rounds.
            temperature: Default generation temperature.
            max_tokens: Default maximum response length.
            max_retries: Number of retry attempts for model requests.
            request_timeout: Request timeout in seconds.
            cache_dir: Optional directory for domain labels and embeddings.
            model_settings: Per-role model, API key, base URL, temperature and extra request kwargs.
            completion_fn: Optional callable accepting role, model, messages and request kwargs.
            embedding_fn: Optional callable mapping passages to an embedding matrix.
            client: Optional preconfigured chat completion client.
            debate_models: Three optional debater models, independent of generators.
            debate_few_shot: Number of retrieved examples shown during debate.
            construction_max_example_triples: Construction demonstration limit (0 for all).
            expansion_max_example_triples: Expansion demonstration limit (0 for all).
            debate_max_example_triples: Maximum target triples in a debate example (0 for none).
            expansion_domain_model_id: Optional expansion domain-classification model.
            construction_train_data: Optional construction labeled samples for expansion non-taxonomic profiles.
            debate_enabled: Whether to resolve competing taxonomy parents by debate.
            non_taxonomic_llm: Whether to verify non-taxonomic candidates using an LLM during ontology expansion.
            construction_embed_max_length: Input token limit for construction retrieval.
            debate_max_tokens: Token limit for debate calls (``None`` uses max_tokens).
            construction_batch_size: Construction embedding batch size.
            expansion_batch_size: Expansion embedding batch size.
            construction_judge_max_tokens: Token limit for construction refinement judgments.
            construction_system_prompt: Construction system prompt; ``None`` uses the default.
            construction_header: Opening instruction of the construction user prompt; ``None`` uses the default.
            construction_rules_block_head: Triple extraction rules and relation decision tree; ``None`` uses the default.
            construction_relation_prompt: Relation inventory template with ``{reflexive_relations}`` and ``{non_taxonomic_relations}``; ``None`` uses the default.
            construction_term_hygiene: Construction term hygiene rules; ``None`` uses the default.
            construction_domain_prompt: Construction domain hint template with ``{domain}`` and ``{extras}``; ``None`` uses the default.
            construction_prompt: Final construction task template with the ``{context}`` placeholder; other blocks are assembled separately. ``None`` uses the default.
            construction_training_judge_system: Construction training judge system prompt; ``None`` uses the default.
            construction_training_judge_prompt: Candidate verification template with ``{context}`` and ``{candidates}``; ``None`` uses the default.
            construction_equivalence_prune_system: Construction equivalence pruning system prompt; ``None`` uses the default.
            construction_equivalence_prune_prompt: Equivalence pruning template with ``{context}`` and ``{candidates}``; ``None`` uses the default.
            expansion_system_prompt: Expansion system prompt; ``None`` uses the default.
            expansion_prompt: Expansion user template with ``{item_domain}``, ``{examples}`` and ``{task}`` (serialized item and candidate pairs); ``None`` uses the default.
            expansion_abstractness_score_system: Expansion abstractness scoring system prompt; ``None`` uses the default.
            expansion_abstractness_score_prompt: Class abstractness user template with ``{surface}``, ``{relation}``, ``{parents}`` and ``{children}``; ``None`` uses the default.
            expansion_non_taxonomic_verify_system: Expansion non-taxonomic verification system prompt; ``None`` uses the default.
            expansion_non_taxonomic_verify_prompt: Relation verifier user template with ``{head}``, ``{tail}``, ``{relation}`` and ``{context}``; ``None`` uses the default.
            domain_anchors: Domain label and description pairs; ``None`` uses the 13 original anchors. Use a fresh cache directory when changing these anchors.
            domain_system_prompt: System instructions shared by construction and expansion domain classifiers; ``None`` uses the default.
            domain_prompt: Domain user template with ``{domains}``, ``{allowed}`` and ``{context}``; ``None`` uses the default.
            debate_system_prompt: Debate and arbiter system template with ``{head}`` and ``{phrase}``; ``None`` uses the default.
            debate_prompt: Debate user template with ``{fewshot_prefix}``, ``{context}``, ``{head}``, ``{relation}``, ``{phrase}`` and ``{numbered}`` (candidate list); ``None`` uses the default.
            debate_reconsideration_prompt: Follow-up template with ``{lines}`` containing other agents' choices; ``None`` uses the default.
            arbiter_prompt: Arbitration user template with ``{fewshot_prefix}``, ``{context}``, ``{head}``, ``{relation}``, ``{phrase}`` and ``{expert_lines}``; ``None`` uses the default.
            min_relation_count: Minimum construction non-taxonomic relation frequency in the prompt inventory.
            min_reflex_count: Minimum construction reflexive relation frequency in the prompt inventory.
            domain_max_tokens: Response token budget for domain classification.
            expansion_verify_max_tokens: Response token budget for relation and abstractness verification.
            expansion_train_fuzzy_mode: Training relation candidate mode: ``"guarded"``, ``"nonself"``, ``"off"`` or ``"raw"``. This does not disable separate LLM verification.
            expansion_fuzzy_threshold: Minimum fuzzy label similarity (0–100) for intermediate self-loop candidates in raw training mode. Final self-loops are handled by the separate verification stage.
            expansion_self_loop_relations: Eligible reflexive relation labels; ``None`` uses ``is defined by`` and ``exact match``.
            min_self_loop_frequency: Minimum training frequency for an eligible self-loop.
            min_abstractness_score: Minimum abstractness score for an eligible self-loop.
            min_relation_score: Minimum verifier score for an ambiguous non-taxonomic candidate.

        Raises:
            ValueError: If model counts or retrieval and generation limits are invalid.
        """
        super().__init__()
        if len(expansion_models) != 3:
            raise ValueError("Ontology expansion requires exactly three generator models.")
        if (construction_k < 1 or expansion_k < 1 or construction_batch_size < 1
                or expansion_batch_size < 1 or (batch_size is not None and batch_size < 1)):
            raise ValueError("Retrieval k and batch_size must be positive.")
        if debate_rounds < 1:
            raise ValueError("debate_rounds must be positive.")
        if (min(construction_embed_max_length, embed_max_length, max_tokens, max_retries,
                construction_judge_max_tokens) < 1 or request_timeout <= 0
                or (debate_max_tokens is not None and debate_max_tokens < 1)):
            raise ValueError("Embedding length and token limits must be positive.")
        if debate_models is not None and len(debate_models) != 3:
            raise ValueError("Ontology expansion requires exactly three debate models.")
        if debate_few_shot < 0 or any(n < 0 for n in (construction_max_example_triples, expansion_max_example_triples, debate_max_example_triples)):
            raise ValueError("Example limits must not be negative.")
        if min(domain_max_tokens, expansion_verify_max_tokens) < 1:
            raise ValueError("Domain and verification token limits must be positive.")
        if min(min_relation_count, min_reflex_count) < 0:
            raise ValueError("Relation frequency limits must not be negative.")
        if not 0 <= expansion_fuzzy_threshold <= 100:
            raise ValueError("expansion_fuzzy_threshold must be between 0 and 100.")
        if expansion_train_fuzzy_mode not in ("guarded", "nonself", "off", "raw"):
            raise ValueError("Unknown expansion_train_fuzzy_mode.")

        # Models and inference roles
        self.model_id = model_id
        self.embedding_model_id = embedding_model_id
        self.expansion_models = tuple(expansion_models)
        self.debate_models = tuple(debate_models or expansion_models)
        self.arbiter_model_id = arbiter_model_id
        self.domain_model_id = domain_model_id
        # Expansion uses the first generator for domain labels unless overridden.
        self.expansion_domain_model_id = (expansion_domain_model_id or domain_model_id or self.expansion_models[0])

        # Demonstrations and optional supervision
        self.debate_few_shot = debate_few_shot
        self.construction_max_example_triples = construction_max_example_triples
        self.expansion_max_example_triples = expansion_max_example_triples
        self.debate_max_example_triples = debate_max_example_triples
        self.construction_train_data = list(construction_train_data or [])
        self.debate_enabled = debate_enabled
        self.non_taxonomic_llm = non_taxonomic_llm
        self.non_taxonomic_model_id = non_taxonomic_model_id

        # Embedding configuration
        self.device = device
        self.batch_size = batch_size
        self.construction_batch_size = construction_batch_size if batch_size is None else batch_size
        self.expansion_batch_size = expansion_batch_size if batch_size is None else batch_size
        self.construction_judge_max_tokens = construction_judge_max_tokens
        self.embed_max_length = embed_max_length
        self.construction_embed_max_length = construction_embed_max_length

        # Generation and retrieval limits
        self.debate_max_tokens = debate_max_tokens or max_tokens
        self.construction_k = construction_k
        self.expansion_k = expansion_k
        self.domain_min_pool = domain_min_pool
        self.debate_rounds = debate_rounds
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_retries = max_retries
        self.request_timeout = request_timeout

        # Cache and model access
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.model_settings = model_settings or {}
        self.completion_fn = completion_fn
        self.embedding_fn = embedding_fn
        self.client = client

        # Construction prompts
        if construction_system_prompt is None:
            construction_system_prompt = 'You are an ontology construction assistant. You convert a passage of domain text into a primitive ontology, returned strictly as a JSON array of [head, relation, tail] triples.'
        self.construction_system_prompt = construction_system_prompt

        if construction_rules_block_head is None:
            construction_rules_block_head = """\
============================================================
TRIPLE TYPES TO EXTRACT
============================================================
Your output must cover ALL of the following stages:

1. Term Typing            -> (term, instance-of, type)
   Links a specific instance / member / named entity to its class.
   HEAD is an individual concept; TAIL is a class/category.

2. Taxonomic Discovery    -> (type, is-a, type)
   Links a subclass to its superclass.
   BOTH head and tail are classes/categories.

3. Non-taxonomic Relations -> (head, relation, tail)
   Any other semantic relation directly expressed in the passage.
   The relation label is a short verb or verb phrase in lower-case.
   Do NOT use "is-a" or "instance-of" here.

============================================================
RULES
============================================================
- A Term must be a noun phrase that explicitly appears in the passage.
  Keep the exact surface form used in the text; lowercase it; trim
  surrounding articles ("the", "a", "an") and trailing punctuation.
- A Type is the category/class a Term belongs to. It may be taken
  directly from the passage when one is stated, OR generalized from
  the Term itself. Prefer wording from retrieved examples and the
  passage; otherwise pick a concise, standard category label, lowercased.
- Only emit a triple when the passage directly states or unambiguously
  implies it. No world-knowledge guessing for non-taxonomic relations.

============================================================
RELATION DECISION TREE (read top to bottom, stop at first match)
============================================================
A. Look at the closest retrieved example that mentions HEAD (or a
   structurally similar phrase). If it uses "is-a", you use "is-a".
   If it uses "instance-of", you use "instance-of". DO NOT flip.
   This is the strongest signal — examples beat the abstract rules.

B. If no example matches, default to "is-a" for any
   subclass/superclass / category / cultivar / variety / named
   member of a botanical-or-domain class
   (e.g. "fuji apple is-a apple", "tomato is-a berry fruit",
    "tango apple is-a apple"). Do NOT use "instance-of" here:
   cultivars, varieties, named foods, and named products in this
   corpus are encoded as "is-a" in the gold ontology.

C. If no example matches, choose between "instance-of" and "is-a"
   by ontology role, not by whether the passage uses a list.

   Use "instance-of" when HEAD is a concrete member / named term /
   code / value / status / unit symbol or unit name / element / compound /
   part-of-speech label / document item / named individual /
   controlled-vocabulary entry that belongs to TAIL.

   Use "is-a" when HEAD is itself a class, subtype, category, role,
   property, process, entity, object, material type, disease type, or
   other class-like phrase. Class-like heads often end with words such
   as "type", "class", "category", "role", "unit", "property",
   "process", "entity", "object", "material", "disease", or
   "measurement unit".

   When unsure: prefer "instance-of" if HEAD looks like a
   member/value/code/name; prefer "is-a" if HEAD looks class-like or
   subtype-like.
"""
        self.construction_rules_block_head = construction_rules_block_head

        if construction_term_hygiene is None:
            construction_term_hygiene = """\
============================================================
TERM HYGIENE
============================================================
- Keep ontology term boundaries tight. Prefer the exact term form
  shown in retrieved examples or the shortest explicit noun phrase
  in the passage.
- Do not add extra head nouns or modifiers (e.g. "food", "flour")
  unless they are part of the ontology term in the passage / example.
- Match singular/plural and parenthetical state ("(raw)", "(dried)")
  to whatever the example or passage uses.

============================================================
OUTPUT FORMAT
============================================================
Return ONLY a JSON array, one triple per element, no commentary,
no markdown fencing:

[
  ["<head>", "<relation>", "<tail>"],
  ...
]
"""
        self.construction_term_hygiene = construction_term_hygiene

        if construction_training_judge_system is None:
            construction_training_judge_system = 'You are a conservative but recall-aware ontology relation judge.'
        self.construction_training_judge_system = construction_training_judge_system

        if construction_training_judge_prompt is None:
            construction_training_judge_prompt = '''You are judging candidate non-taxonomic ontology relations for one passage.

The candidates are legal because the exact compact label pair and relation family appeared in train.
Your job is only to decide whether this current passage gives enough local evidence to emit the relation.

General rules:
- Use only the passage; do not use outside facts.
- Be precision-oriented, but do not require the exact relation word.
- A candidate may be supported by ontology-style phrasing such as subclass, type, category, class, instance, parent, member, role, function, component, part, variant, alias, abbreviation, or contrast.

Relation-specific rules:
- is defined by: KEEP self-triples when the passage introduces the term as a class/concept/category/type/role/function, or when other items are described as subclasses/types/instances/examples of that term. This task often uses [X, is defined by, X] as a schema-definition marker.
- equivalent class: KEEP for clear aliases, abbreviations, same concept, full form/short form, spelling/word-order variants, or interchangeable names. DROP if terms are merely siblings under a broader class.
- disjoint with: KEEP only for mutually exclusive or clearly contrasted ontology categories, or when the passage says they are distinct/incompatible/non-overlapping. DROP merely different related examples.
- part of / has part / tree view: KEEP for structural containment, component, substructure, hierarchy, or anatomical/developmental part-whole evidence.
- type: KEEP only when the head is an instance/example/value/unit of the tail class.
- range / seealso: KEEP only with explicit property/reference semantics; otherwise DROP.
- derives from / develops from / overlaps: KEEP when that relation is directly stated or strongly implied by process/structural wording.

Passage:
"""
{context}
"""

Candidates:
{candidates}

Return ONLY valid JSON:
{{"accepted":[{{"candidate_id":0,"confidence":"high|medium","reason":"short"}}]}}
'''
        self.construction_training_judge_prompt = construction_training_judge_prompt

        if construction_equivalence_prune_system is None:
            construction_equivalence_prune_system = 'You are a conservative ontology annotation judge. Use only the current passage and candidate graph context.'
        self.construction_equivalence_prune_system = construction_equivalence_prune_system

        if construction_equivalence_prune_prompt is None:
            construction_equivalence_prune_prompt = '''Judge candidate [head, equivalent class, tail] triples for this passage.

You are in PRUNE mode: these triples already came from the current prediction graph.
Default to KEEP unless the passage gives clear evidence that the two labels are not aliases.

Dataset style:
- KEEP for true aliases, spelling variants, short form/full form, word-order variants, or two labels presented as the same ontology concept.
- KEEP is possible even when the passage says both labels share a parent class, if the two labels are lexical variants of the same concept.
- KEEP simple morphology when the passage uses both labels for the same concept/process/action, including gerunds such as "rank" vs "ranking".
- DROP when the two terms are only related examples, sibling classes, an adjective and a noun state, or two methods/processes that merely occur together.
- DROP a verb/noun pair only when the context uses one as an action/event and the other as a different object/state/concept. Do not drop solely because one label is a verb form.
- DROP when the passage says the terms differ, contrast, or are distinct subtypes.
- Do not use outside knowledge. If the passage/context is insufficient to justify a DROP, KEEP.

Train-style calibration:
1. "steam and water vapor describe the gaseous states of water substance" -> steam equivalent class water vapor: KEEP.
2. "gcm (general circulation model)" -> gcm equivalent class general circulation model: KEEP.
3. "percolate ... percolation" -> percolate equivalent class percolation: KEEP only when used as the same named process, not merely verb/action wording.
4. "Type A and Type B are both categorized under Parent and differ in behavior" -> Type A equivalent class Type B: DROP.
5. "unstable due to instability" -> unstable equivalent class instability: DROP, adjective/state evidence is not an alias.

Current passage:
"""
{context}
"""

Candidates:
{candidates}

Return ONLY valid JSON:
{{"drop":[{{"candidate_id":0,"confidence":"high|medium","reason":"short"}}],"keep":[{{"candidate_id":1,"reason":"short"}}]}}
'''
        self.construction_equivalence_prune_prompt = construction_equivalence_prune_prompt

        # Expansion prompts
        if expansion_system_prompt is None:
            expansion_system_prompt = 'You are an ontology reuse assistant. Given a text, candidate ontology terms/types, a domain label, and initial ontology triples, extend the ontology with missing primitive taxonomy and term-typing triples. Return only JSON.'
        self.expansion_system_prompt = expansion_system_prompt

        if expansion_abstractness_score_system is None:
            expansion_abstractness_score_system = ('You rate how strongly an ontology type is an ABSTRACT, top-level schema class (the kind that carries a reflexive self-annotation X-RELATION-X), on a 0-10 integer scale, from the label\'s MEANING only. 10 = broad upper-ontology category (e.g. agent, creative work, material artifact, place, event); '
                                           '0 = a specific concrete instance-like entity (e.g. a particular house, beach, reservoir, bare code/value). Qualities/attributes (width, depth) and specific identifiers sit low-to-mid. The absence of a parent in the item is NOT evidence of abstractness. Answer strict JSON: {"score": <0-10 integer>, "reason": "<one sentence>"}.')
        self.expansion_abstractness_score_system = expansion_abstractness_score_system

        if expansion_non_taxonomic_verify_system is None:
            expansion_non_taxonomic_verify_system = ('You verify whether a specific NON-TAXONOMIC ontology relation holds between two types, on a 0-10 integer confidence scale, from the labels\' MEANING plus the given local taxonomy context. The relation is NOT is-a / instance-of. 10 = the relation clearly and correctly holds for this ordered pair; 0 = it does not hold, is backwards, '
                                             'or the two types are merely topically related. Judge the exact relation asked (e.g. \'broader\' = head is a broader concept than tail; \'has part\' = tail is a component of head; \'type\' = head is of type tail). Do not reward mere co-occurrence. Answer strict JSON: {"score": <0-10 integer>, "reason": "<one sentence>"}.')
        self.expansion_non_taxonomic_verify_system = expansion_non_taxonomic_verify_system

        # Domain classification
        if domain_anchors is None:
            domain_anchors = [
                ('Biomedical', 'Biomedical and life sciences. Covers human and animal diseases, syndromes, infections, cancers and pathological conditions; biological investigations, assays, study designs, anatomical structures, cells, tissues, proteins, genes, biomedical instruments and clinical specimens.'),
                ('Chemistry', 'Chemistry. Chemical elements, the periodic table, atomic number, groups and periods; chemical reactions, reagents, yields, batch and continuous processes, unit operations; vibrational and infrared spectroscopy, spectra, peaks, vibrational modes.'),
                ('MaterialsScience', 'Materials science. Alloys, polymers, ceramics, composites; microstructures, phases, processing-structure-property relations; characterisation methods, simulation results, materials property databases and modelling workflows.'),
                ('FoodAndAgriculture', 'Food, agriculture and plant biology. Foods, ingredients, cuisines, recipes, processing and dietary categories; agronomic management, crops, cultivars, soil, irrigation, farming practices; plant phenotypes, growth stages, anatomical parts; wines, grape varieties, vintages, wineries and regions.'),
                ('EarthAndEnvironment', 'Earth and environmental science. Atmospheric and geophysical phenomena, climate, biomes, ecosystems, habitats; geological time scale eras, periods, epochs and stratigraphic units; environmental materials and processes; geographic features, populated places, administrative divisions, mountains, lakes, rivers, coordinates.'),
                ('EngineeringAndIndustry', 'Engineering and industry. Engineering research-data lifecycle, experimental setups, instruments, methods and tools used in engineering sciences; automotive vehicles, drivetrains, transmissions, powertrains, collision testing, crashworthiness, automotive parts, assembly lines and safety classifications.'),
                ('UnitsAndMeasurement', 'Units of measure and physical quantities. SI units, derived units, prefixed units, unit systems, dimensional analysis, measurement scales, physical quantities such as length, mass, temperature, time, energy.'),
                ('ScholarlyAndBibliographic', 'Scholarly publications and bibliographic authority. Documents, sections, paragraphs, abstracts, captions, figures, tables, citations and references; document components such as headings, bibliographies, footnotes; conferences, sessions, papers, authors, programme committees, tracks; library authority records for persons, corporate bodies, conferences, geographic names, subject headings.'),
                ('WebAndGeneralKnowledge', 'Web entity types and encyclopaedic knowledge. Schema.org entity types: products, events, organizations, creative works, places, structured data for search engines; encyclopaedic entities such as people, places, films, books, with their categories and infobox-derived properties.'),
                ('UpperOntology', 'Upper / foundational ontology. Top-level categories such as continuants, occurrents, independent continuants, processes, qualities, endurants, perdurants, abstract entities, agents, artifacts, events, information content entities.'),
                ('SocialAndMultimedia', 'Social entities, music and time. People, agents, accounts, organizations and the social-graph relations between them; music artists, albums, tracks, performances, signals, genres, lyrics; instants, intervals, time series, temporal alignment of media segments.'),
                ('LegalAndCommerce', 'Legal and commercial. Copyright works, authorship, licences, derivatives, rights holders, exclusive rights, royalties, public domain; commercial products, offerings, prices, business entities, warranties, payment methods, transactions.'),
                ('Linguistics', 'Linguistics and lexicography. Lexical entries, parts of speech, morphological features, syntactic categories, glosses, synonyms, antonyms, lemmas.'),
            ]
        self.domain_anchors = list(domain_anchors)

        # Construction prompt templates
        if construction_header is None:
            construction_header = """You are given a passage of domain text. Produce a primitive ontology as a flat list of triples.
"""
        self.construction_header = construction_header

        if construction_prompt is None:
            construction_prompt = '''\
============================================================
NOW DO THE TASK
============================================================
Passage:
"""
{context}
"""
Output:
'''
        self.construction_prompt = construction_prompt

        if construction_domain_prompt is None:
            construction_domain_prompt = """\
============================================================
DOMAIN CONTEXT
============================================================
This passage is classified under the ontology family: {domain}.
{extras}Use this hint as a guide for vocabulary and typical relation
shapes. Do not introduce world knowledge that the passage does
not support, but DO emit non-taxonomic triples (is defined by,
equivalent class, disjoint with, type, exact match, etc.) when
the passage clearly defines a top-level concept of this domain
or relates classes in a way that the retrieved examples model.
Prefer surface forms shown in the retrieved examples.
"""
        self.construction_domain_prompt = construction_domain_prompt

        if construction_relation_prompt is None:
            construction_relation_prompt = """\
============================================================
D. REFLEXIVE TRIPLES (head == tail)
============================================================
Reflexive triples are RARE. Emit a reflex ONLY when (i) the
relation appears in the list below AND (ii) at least one
retrieved example uses a reflex on the same relation. The
list is taken from the training set; the count shows how
often each relation occurs as a reflex.

{reflexive_relations}

============================================================
E. NON-TAXONOMIC RELATIONS
============================================================
Use a non-taxonomic relation label only when the passage
states or unambiguously implies the relation, AND the label
appears in the list below. The list is extracted from train
and ordered by frequency. Stick to the surface form shown
(e.g. "part_of" with an underscore, not "part of"; "same as"
with a space, not "same-as").
{non_taxonomic_relations}
"""
        self.construction_relation_prompt = construction_relation_prompt

        # Expansion prompt templates
        if expansion_prompt is None:
            expansion_prompt = """You must predict ONLY the missing taxonomy and term-typing extended primitive
triples.

The current item domain is: {item_domain}

Decision procedure:
1. Read the domain label first. Use it to interpret the terminology and to
   prioritize same-domain analogies from the retrieved examples.
2. Read the initial ontology triples next. Treat them as strong local
   ontology evidence for this item, not as weak background context. Repeated
   initial is-a patterns often reveal the intended parent class for other
   candidate types in the same item.
3. For is-a, inspect every candidate is-a type pair [head, tail]. Add
   [head, "is-a", tail] only when head and tail are both copied exactly from
   the provided types list and the context, domain, retrieved examples, or
   initial ontology imply that head is a subclass/specialization of tail.
4. When several initial is-a triples already attach similar types to the same
   parent, extend that pattern to other similar candidate types in this item
   even when the passage does not restate every member explicitly.
5. Only apply an extra parent-selection check when there are genuinely
   competing candidate parents for the same head inside this item. In that
   situation, prefer the most specific direct parent already supported by the
   local pattern in this item.
6. When there is no clear competing parent, do not replace a well-supported
   repeated local parent with a broader, more generic, or merely more obvious
   ancestor.
7. Topic-related or nearby concepts are not enough for is-a. Use this warning
   only as a tie-breaker when multiple parent candidates compete. Do not let
   it suppress an otherwise clear repeated-parent completion.
8. For instance-of, inspect only the candidate instance-of pairs [term, type].
   Add [term, "instance-of", type] only when the term is copied exactly from
   the provided terms list and the type is copied exactly from the provided
   types list. If terms is empty, output no instance-of triples.
9. Prefer same-domain few-shot analogies over cross-domain analogies when the
    two conflict.
10. Do not output an initial triple again. The target is the extension, not
    the union of initial plus extension.
11. The only allowed node labels are terms and types from this item. Never use
    a node that appears only in context or only in initial triples.
12. Use the exact surface forms from the input. Return a JSON array only.

Retrieved training examples:
{examples}

Now solve this item:
{task}

Output format:
[
  ["<head>", "is-a", "<tail>"],
  ["<head>", "instance-of", "<tail>"]
]
"""
        self.expansion_prompt = expansion_prompt

        if expansion_non_taxonomic_verify_prompt is None:
            expansion_non_taxonomic_verify_prompt = """Relation to verify: {head!r}  [{relation}]  {tail!r}
local is-a context: {context}

Does '{head}' {relation} '{tail}' hold here? JSON only."""
        self.expansion_non_taxonomic_verify_prompt = expansion_non_taxonomic_verify_prompt

        if expansion_abstractness_score_prompt is None:
            expansion_abstractness_score_prompt = """Type label: {surface!r}  (relation: {relation})
parents (is-a): {parents}
children (is-a): {children}

Rate 0-10 how strongly this is an abstract top-level schema class. JSON only."""
        self.expansion_abstractness_score_prompt = expansion_abstractness_score_prompt

        # Domain prompt templates
        if domain_system_prompt is None:
            domain_system_prompt = 'You classify an ontology passage into exactly one broad domain label. Use only the allowed labels. Return strict JSON only, with no explanation.'
        self.domain_system_prompt = domain_system_prompt

        if domain_prompt is None:
            domain_prompt = '''Allowed labels:
{domains}

Allowed label strings: {allowed}

Passage:
"""
{context}
"""

Output:
{{"domain":"<one allowed label>"}}'''
        self.domain_prompt = domain_prompt

        # Debate prompt templates
        if debate_system_prompt is None:
            debate_system_prompt = 'You are resolving a taxonomy conflict for an ontology-learning task. Exactly one candidate is the best tail T such that "{head}" {phrase} T. Pick the single most correct candidate. Reply with the candidate text verbatim on the first line, then one short sentence of justification.'
        self.debate_system_prompt = debate_system_prompt

        if debate_prompt is None:
            debate_prompt = """{fewshot_prefix}Context:
{context}

Head: {head}
Relation: {relation} ({phrase})
Candidate tails:
{numbered}

Which single candidate best completes "{head}" {phrase} ___ ?"""
        self.debate_prompt = debate_prompt

        if debate_reconsideration_prompt is None:
            debate_reconsideration_prompt = """

Other experts so far:
{lines}
Reconsider, then give your own final choice."""
        self.debate_reconsideration_prompt = debate_reconsideration_prompt

        if arbiter_prompt is None:
            arbiter_prompt = """{fewshot_prefix}Context:
{context}

Head: {head}
Relation: {relation} ({phrase})
{expert_lines}

As a neutral arbiter, output only the single correct tail verbatim on the first line."""
        self.arbiter_prompt = arbiter_prompt

        # Relation inventory and inference limits
        self.min_relation_count = min_relation_count
        self.min_reflex_count = min_reflex_count
        self.domain_max_tokens = domain_max_tokens
        self.expansion_verify_max_tokens = expansion_verify_max_tokens
        self.expansion_train_fuzzy_mode = expansion_train_fuzzy_mode
        self.expansion_fuzzy_threshold = expansion_fuzzy_threshold
        if expansion_self_loop_relations is None:
            expansion_self_loop_relations = ("is defined by", "exact match")
        self.expansion_self_loop_relations = tuple(expansion_self_loop_relations)

        # Verification thresholds
        self.min_self_loop_frequency = min_self_loop_frequency
        self.min_abstractness_score = min_abstractness_score
        self.min_relation_score = min_relation_score

        # Internal relation conventions
        self._construction_non_taxonomic_ignored_relations = {"isa", "is-a", "instanceof", "instance-of"}
        self._expansion_taxonomy_relations = ('instance-of', 'instanceof', 'is-a', 'isa')
        self._expansion_train_fuzzy_modes = ('guarded', 'nonself', 'off', 'raw')
        self._expansion_postprocess_term_relation = 'instance-of'
        self._expansion_postprocess_taxonomy_relation = 'is-a'
        self._expansion_postprocess_initial_triples_key = 'initial-primitive-ontology-triples'
        self._expansion_postprocess_extension_triples_key = 'extended-primitive-ontology-triples'
        self._expansion_postprocess_relation_order = {'instance-of': 0, 'is-a': 1}

        # Built by load() and fit()
        self._clients: Dict[Tuple[str, str], Any] = {}
        self._embedding_model = None
        self._expansion_embedding_model = None
        self._expansion_embedding_tokenizer = None
        self._train: Dict[str, List[Dict[str, Any]]] = {}
        self._train_domains: Dict[str, List[str]] = {}
        self._train_embeddings: Dict[str, np.ndarray] = {}
        self._domain_cache: Dict[str, str] = {}
        self._construction_relation_table: Dict[str, Any] = {}
        self._construction_surface_maps: Dict[Tuple[str, str], Dict[str, str]] = {}
        self._construction_relation_canonical: Dict[str, str] = {}
        self._construction_symmetric: set[str] = set()
        self._expansion_relation_surfaces: Dict[str, str] = {}
        self._expansion_fuzzy_relations: set[str] = set()
        self._expansion_non_taxonomic_profile: Dict[str, Any] = {}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Configure the construction model and load cached domain labels.

        This method prepares the learner for use. It can switch the construction model and, when a cache directory is set, reloads
        domain labels saved by earlier runs. Embedding models and API clients are set up later, the first time they are needed.

        Args:
            model_id: Optional construction model identifier.
            **kwargs: Additional framework arguments accepted for compatibility.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> learner.load(model_id="claude-opus-4-7")
            >>> learner.model_id
            >>> # 'claude-opus-4-7'
        """
        if model_id is not None:
            self.model_id = model_id
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = self.cache_dir / "domains.json"
            if cache_file.is_file():
                try:
                    data = json.loads(cache_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self._domain_cache = {str(k): str(v) for k, v in data.items()}
                except (OSError, ValueError):
                    pass

    @staticmethod
    def _get_context(sample: Dict[str, Any]) -> str:
        """
        Return the string context of a primitive ontology sample.

        Args:
            sample: Primitive ontology record.

        Returns:
            The record's ``context`` text.

        Raises:
            TypeError: If ``context`` is not a string.
        """
        context = sample["context"]
        if not isinstance(context, str):
            raise TypeError("Expected 'context' to be a string.")
        return context

    def _prepare_samples(self, data: Any, task: str, *, test: bool) -> List[Dict[str, Any]]:
        """
        Validate sample identifiers, required fields, and training labels.

        Args:
            data: Primitive ontology records.
            task: Ontology construction or expansion task identifier.
            test: Whether the records are prediction inputs, whose gold triples are dropped.

        Returns:
            Copied records ready for fitting or prediction.

        Raises:
            ValueError: If no records are given or a sample ID is duplicated.
            KeyError: If an expansion record lacks a required field or a training record lacks its gold triples.
        """
        target = "primitive-ontology-triples" if task == "ontology_construction" else "extended-primitive-ontology-triples"
        rows = data if isinstance(data, (list, tuple)) else [data]
        if not rows:
            raise ValueError("At least one primitive ontology sample is required.")
        prepared = []
        ids = set()
        for sample in rows:
            record = dict(sample)
            record["context"] = self._get_context(sample)
            record["id"] = str(record["id"])
            if record["id"] in ids:
                raise ValueError(f"Duplicate ontology sample ID: {record['id']}")
            ids.add(record["id"])
            if task == "ontology_expansion":
                for field in ("terms", "types", "initial-primitive-ontology-triples"):
                    if field not in record:
                        raise KeyError(f"Expansion samples require '{field}'.")
            if not test and target not in record:
                raise KeyError(f"Labeled {task} training samples require '{target}'.")
            if test:
                record.pop("primitive-ontology-triples", None)
                record.pop("extended-primitive-ontology-triples", None)
            prepared.append(record)
        return prepared

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Prepare construction resources or predict primitive ontology triples.

        Args:
            data: Ontology construction records.
            test: If ``True`` predict triples; otherwise fit on the labeled records.

        Returns:
            Predictions ``{"id", "primitive-ontology-triples"}`` per record when ``test`` is ``True``, else ``None``.
        """
        if test:
            return self._predict_construction(self._prepare_samples(data, "ontology_construction", test=True))
        rows = self._prepare_samples(data, "ontology_construction", test=False)
        self._prepare_task_retrieval("ontology_construction", rows)
        # Mine the relation inventory and surface statistics from labeled examples.
        self._construction_relation_table = self.build_relation_table(rows, min_relation_count=self.min_relation_count,
                                     min_reflex_count=self.min_reflex_count)
        self._construction_surface_maps = self._build_surface_maps(rows)
        self._construction_relation_canonical = self._build_construction_relation_map(rows)
        self._construction_symmetric = self._build_symmetric_relations(rows)
        return None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Prepare expansion resources or predict ontology extension triples.

        Args:
            data: Ontology expansion records.
            test: If ``True`` predict extension triples; otherwise fit on the labeled records.

        Returns:
            Predictions ``{"id", "extended-primitive-ontology-triples"}`` per record when ``test`` is ``True``, else ``None``.
        """
        if test:
            return self._predict_expansion(self._prepare_samples(data, "ontology_expansion", test=True))
        rows = self._prepare_samples(data, "ontology_expansion", test=False)
        self._prepare_task_retrieval("ontology_expansion", rows)
        profile_rows = list(rows)
        # Optional construction labels feed only the non-taxonomic relation statistics, not retrieval.
        for item in self.construction_train_data:
            profile_rows.append({"extended-primitive-ontology-triples": item.get("primitive-ontology-triples", [])})
        self._expansion_non_taxonomic_build_relation_tables(profile_rows)
        self._expansion_non_taxonomic_profile = self._build_expansion_fuzzy_profile(profile_rows)
        loop_freq = {rel: Counter() for rel in self.expansion_self_loop_relations}
        for item in profile_rows:
            for head, relation, tail in self._expansion_non_taxonomic_valid_triples(item.get("extended-primitive-ontology-triples", [])):
                rel = self._expansion_non_taxonomic_normalize_relation(relation)
                if rel in loop_freq and self._expansion_non_taxonomic_compact(head) == self._expansion_non_taxonomic_compact(tail):
                    loop_freq[rel][self._expansion_non_taxonomic_compact(head)] += 1
        self._expansion_non_taxonomic_profile["self_loop_freq"] = loop_freq
        return None

    def _prepare_task_retrieval(self, task: str, rows: List[Dict[str, Any]]) -> None:
        """
        Cache labeled examples, domain labels, and passage embeddings.

        Args:
            task: Ontology construction or expansion task identifier.
            rows: Validated labeled records.
        """
        self._train[task] = rows
        self._train_domains[task] = [self.classify_domain(row, task=task) for row in rows]
        passages = (
            [row["context"] for row in rows]
            if task == "ontology_construction"
            else [self._build_expansion_retrieval_text(row, domain) for row, domain in zip(rows, self._train_domains[task])]
        )
        # Cache embeddings using the model and task-specific sequence length.
        cache = None
        if self.cache_dir and self.embedding_fn is None:
            max_length = self.construction_embed_max_length if task == "ontology_construction" else self.embed_max_length
            digest = hashlib.sha256(json.dumps([task, self.embedding_model_id, max_length, passages], ensure_ascii=False).encode("utf-8")).hexdigest()[:20]
            cache = self.cache_dir / f"embeddings_{task}_{digest}.npy"
        if cache is not None and cache.exists():
            matrix = np.load(cache, allow_pickle=False)
            if matrix.ndim == 2 and matrix.shape[0] == len(passages):
                self._train_embeddings[task] = matrix
                return
        self._train_embeddings[task] = self.encode_passages(passages, task=task)
        if cache is not None:
            np.save(cache, self._train_embeddings[task])

    def encode_passages(self, passages: List[str], task: str = "ontology_construction") -> np.ndarray:
        """
        Generate normalized semantic embeddings for textual passages.

        This method turns each passage into a vector so that passages with similar meaning end up close together. These
        vectors are what the learner uses to find related training examples for a new input.

        Args:
            passages: Textual passages to encode.
            task: Ontology construction or expansion task identifier.

        Returns:
            Normalized embedding matrix containing one vector per passage.

        Raises:
            ValueError: If the embedding backend returns an invalid matrix shape.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(embedding_fn=lambda texts: [[3, 4]] * len(texts))
            >>> np.allclose(learner.encode_passages(["A dog is an animal."]), [[0.6, 0.8]])
            >>> # True
        """
        if self.embedding_fn is not None:
            matrix = np.asarray(self.embedding_fn(passages), dtype=np.float32)
        elif task == "ontology_expansion":
            import torch
            import torch.nn.functional as F
            from transformers import AutoModel, AutoTokenizer
            if self._expansion_embedding_model is None:
                local_dir = Path(self.embedding_model_id).is_dir()
                self._expansion_embedding_tokenizer = AutoTokenizer.from_pretrained(self.embedding_model_id, trust_remote_code=True, local_files_only=local_dir)
                self._expansion_embedding_model = AutoModel.from_pretrained(
                    self.embedding_model_id, trust_remote_code=True,
                    torch_dtype=torch.float32 if self.device == "cpu" else torch.float16,
                    local_files_only=local_dir,
                ).to(self.device).eval()
            batches = []
            for i in range(0, len(passages), self.expansion_batch_size):
                batch = passages[i:i + self.expansion_batch_size]
                enc = self._expansion_embedding_tokenizer(batch, padding=True, truncation=True, max_length=self.embed_max_length, return_tensors="pt")
                enc = {k: v.to(self._expansion_embedding_model.device) for k, v in enc.items()}
                with torch.no_grad():
                    outputs = self._expansion_embedding_model(**enc)
                # Pool the final non-padding token for each expansion embedding.
                mask = enc["attention_mask"]
                seq_len = mask.sum(dim=1) - 1
                emb = outputs.last_hidden_state[torch.arange(len(batch), device=self._expansion_embedding_model.device), seq_len]
                emb = F.normalize(emb, p=2, dim=1)
                batches.append(emb.cpu().float().numpy())
            matrix = np.concatenate(batches, axis=0)
        else:
            if self._embedding_model is None:
                from sentence_transformers import SentenceTransformer
                local_dir = Path(self.embedding_model_id).is_dir()
                self._embedding_model = SentenceTransformer(
                    self.embedding_model_id,
                    device=self.device,
                    trust_remote_code=True,
                    model_kwargs={"torch_dtype": "float16"},
                    local_files_only=local_dir,
                )
                # Limit the sequence length to the embedding model's supported maximum.
                model_max_length = self._embedding_model.max_seq_length

                if model_max_length is None:
                    self._embedding_model.max_seq_length = self.construction_embed_max_length
                else:
                    self._embedding_model.max_seq_length = min(self.construction_embed_max_length, model_max_length)
            matrix = np.asarray(
                self._embedding_model.encode(
                    passages,
                    batch_size=self.construction_batch_size,
                    normalize_embeddings=True,
                    convert_to_numpy=True,
                    show_progress_bar=False,
                ),
                dtype=np.float32,
            )
        if matrix.ndim != 2 or len(matrix) != len(passages):
            raise ValueError("Embedding backend must return one vector per passage.")
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        return matrix / np.maximum(norms, 1e-12)

    def _resolve_model(self, role: str) -> Tuple[str, Dict[str, Any]]:
        """
        Resolve the model name and parameters for a requested inference role.

        Args:
            role: Inference role name.

        Returns:
            Model identifier and the per-role settings.

        Raises:
            ValueError: If no model is configured for the role.
        """
        defaults = {
            "construction": self.model_id,
            "domain": self.domain_model_id or self.model_id,
            "expansion_domain": self.expansion_domain_model_id,
            "gen1": self.expansion_models[0],
            "gen2": self.expansion_models[1],
            "gen3": self.expansion_models[2],
            "debate_a": self.debate_models[0],
            "debate_b": self.debate_models[1],
            "debate_c": self.debate_models[2],
            "arbiter": self.arbiter_model_id,
            "debate_arbiter": self.arbiter_model_id,
            "non_tax": self.non_taxonomic_model_id or self.model_id,
            "judge": self.non_taxonomic_model_id or self.model_id,
        }
        raw = str(self.model_settings.get(role, {}).get("model", defaults[role]))
        params = dict(self.model_settings.get(role, {}).get("extra_kwargs", {}))
        if raw.startswith("{"):
            spec = json.loads(raw)
            raw = str(spec["name"])
            params.update(spec.get("extra_kwargs") or {})
        if not raw:
            raise ValueError(f"No model configured for {role}.")
        return raw, params

    def call_llm(self, role: str, messages: List[Dict[str, str]], max_tokens: Optional[int] = None) -> str:
        """
        Call the configured language model for an inference role.

        This method sends a chat conversation to the model assigned to the given role and returns its answer. Each step of
        the learner, such as extraction, domain labeling, debate or verification, has its own role, so different models
        and settings can be used for each one. Failed requests are retried before giving up.

        Args:
            role: Model role, such as ``construction``, ``domain``, ``expansion_domain``, ``gen1``–``gen3``, ``debate_a``–``debate_c``, ``debate_arbiter``, ``arbiter``, ``judge`` or ``non_tax``.
            messages: Chat messages containing role and content fields.
            max_tokens: Optional response token limit; ``None`` uses max_tokens.

        Returns:
            Model response text.

        Raises:
            TypeError: If ``completion_fn`` does not return a string.
            EnvironmentError: If no API key or client is configured for live inference.
            RuntimeError: If all API request attempts fail.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: "[]")
            >>> learner.call_llm("construction", [{"role": "user", "content": "Extract triples."}])
            >>> # '[]'
        """
        model, extra = self._resolve_model(role)
        settings = self.model_settings.get(role, {})
        kwargs = dict(
            model=model,
            messages=messages,
            max_tokens=max_tokens or self.max_tokens,
            temperature=settings.get("temperature", 0.0 if role in {"domain", "expansion_domain", "judge", "non_tax"} else self.temperature),
        )
        kwargs.update(extra)
        if self.completion_fn is not None:
            # An injected backend bypasses API client creation and retry handling.
            response = self.completion_fn(role, model, messages, kwargs)
            if not isinstance(response, str):
                raise TypeError("completion_fn must return a string.")
            return response
        client = self.client
        if client is None:
            from openai import OpenAI
            api_key = settings.get("api_key") or os.getenv(f"{role.upper()}_API_KEY") or os.getenv("OPENAI_API_KEY")
            base_url = settings.get("base_url") or os.getenv(f"{role.upper()}_BASE_URL") or os.getenv("OPENAI_BASE_URL")
            if not api_key:
                raise EnvironmentError(f"Set OPENAI_API_KEY or model_settings[{role!r}]['api_key'] for live inference.")
            key = (str(api_key), str(base_url or ""))
            if key not in self._clients:
                client_kwargs = {"api_key": api_key, "timeout": self.request_timeout}
                if base_url:
                    client_kwargs["base_url"] = base_url
                self._clients[key] = OpenAI(**client_kwargs)
            client = self._clients[key]
        last_error = None
        for attempt in range(self.max_retries):
            try:
                result = client.chat.completions.create(**kwargs)
                if not result.choices:
                    return ""
                message = result.choices[0].message
                content = message.content
                if isinstance(content, list):
                    content = "\n".join(block.get("text", "") if isinstance(block, dict) else getattr(block, "text", "") for block in content)
                if content is None:
                    content = ""
                return str(content)
            except Exception as exc:
                last_error = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Chat completion failed for role {role!r}: {last_error}") from last_error

    @staticmethod
    def _extract_json(text: str) -> Any:
        """
        Extract a JSON object or array from a model response.

        Args:
            text: Raw model response, optionally fenced.

        Returns:
            Parsed JSON value, or ``None`` if nothing can be parsed.
        """
        raw = (text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
        decoder = json.JSONDecoder()
        for index, character in enumerate(raw):
            if character not in "[{":
                continue
            try:
                payload, _ = decoder.raw_decode(raw[index:])
                return payload
            except json.JSONDecodeError:
                continue
        return None

    @staticmethod
    def _valid_triples(rows: Any) -> List[List[str]]:
        """
        Keep non-empty triples containing exactly three elements.

        Args:
            rows: Candidate triples.

        Returns:
            Triples as lists of stripped strings.
        """
        if not isinstance(rows, (list, tuple)):
            return []
        out = []
        for triple in rows:
            if isinstance(triple, (list, tuple)) and len(triple) == 3:
                values = [str(x).strip() for x in triple]
                if all(values):
                    out.append(values)
        return out

    def parse_triples(self, text: str) -> List[List[str]]:
        """
        Parse ontology triples from JSON-formatted model output.

        This method reads a model answer and pulls out the list of ontology triples it contains. Anything that is not a
        well-formed triple is ignored, so a messy or partial answer still yields whatever valid triples it holds.

        Args:
            text: Raw response containing a JSON array, optionally fenced.

        Returns:
            Parsed triples, or an empty list if no valid triples are found.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> learner.parse_triples('[ ["dog", "is-a", "animal"] ]')
            >>> # [['dog', 'is-a', 'animal']]
        """
        if not text:
            return []
        raw = text.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        try:
            data = json.loads(raw)
        except Exception:
            match = re.compile(r"\[\s*(?:\[.*?\]\s*,?\s*)*\]", re.DOTALL).search(raw)
            if not match:
                return []
            try:
                data = json.loads(match.group(0))
            except Exception:
                return []
        out = []
        if isinstance(data, list):
            for row in data:
                if isinstance(row, (list, tuple)) and len(row) == 3 and all(isinstance(x, str) for x in row):
                    out.append([row[0], row[1], row[2]])
        return out

    @staticmethod
    def _compact(text: Any) -> str:
        """
        Create a punctuation-insensitive lowercase comparison key.

        Args:
            text: Label to normalize.

        Returns:
            Lowercase key containing only letters and digits.
        """
        return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())

    @staticmethod
    def _normalize_text(text: Any) -> str:
        """
        Normalize whitespace and casing in ontology labels.

        Args:
            text: Label to normalize.

        Returns:
            Stripped lowercase label, or an empty string for non-strings.
        """
        return text.strip().lower() if isinstance(text, str) else ""

    def classify_domain(self, sample: Dict[str, Any], task: str = "ontology_construction") -> str:
        """
        Classify a passage into one of the predefined ontology domains.

        This method decides which broad subject area a passage belongs to, such as biomedicine or chemistry, so that
        examples from the same area can be used later. A valid domain already attached to the record is used as is, and
        earlier answers are remembered to avoid asking the model twice.

        Args:
            sample: Record containing context and an optional domain label.
            task: Ontology construction or expansion task identifier.

        Returns:
            Assigned ontology domain label.

        Raises:
            RuntimeError: If the classifier returns a label outside the configured domains.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> learner.classify_domain({"context": "A dog is an animal.", "domain": "Biomedical"})
            >>> # 'Biomedical'
        """
        labels = {self._compact(key): key for key, _ in self.domain_anchors}
        for name in ("__domain__", "domain"):
            provided = self._compact(sample.get(name, ""))
            if provided in labels:
                return labels[provided]
        passage = sample["context"]
        role = "expansion_domain" if task == "ontology_expansion" else "domain"
        domain_model, _ = self._resolve_model(role)
        key = hashlib.sha256(f"{role}:{domain_model}:{passage}".encode("utf-8")).hexdigest()
        if key in self._domain_cache:
            return self._domain_cache[key]
        domains = "\n".join(f"- {label}: {description}" for label, description in self.domain_anchors)
        allowed = ", ".join(label for label, _ in self.domain_anchors)
        messages = [
            {"role": "system", "content": self.domain_system_prompt},
            {"role": "user", "content": self.domain_prompt.format(domains=domains, allowed=allowed, context=(passage or "").strip())},
        ]
        # An invalid model label is retried.
        response = ""
        domain = None
        for attempt in range(self.max_retries):
            response = self.call_llm(role, messages, max_tokens=self.domain_max_tokens)
            # Accept both JSON and plain-text domain labels.
            payload = self._extract_json(response)
            if isinstance(payload, dict):
                domain_label = payload.get("domain", "")
            elif isinstance(payload, str):
                domain_label = payload
            else:
                domain_label = response.strip().strip("\"'` ")
            found = self._compact(domain_label)
            if found in labels:
                domain = labels[found]
                break
            if attempt + 1 < self.max_retries:
                time.sleep(2 ** attempt)
        if domain is None:
            raise RuntimeError(f"Domain classifier returned an unknown label: {response[:200]!r}")
        self._domain_cache[key] = domain
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / "domains.tmp"
            tmp.write_text(json.dumps(self._domain_cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_dir / "domains.json")
        return domain

    def _rank_top_k_examples(self, task: str, passage: str, allowed: Sequence[int], k: int) -> List[int]:
        """
        Rank eligible training examples by cosine similarity.

        Args:
            task: Ontology construction or expansion task identifier.
            passage: Query passage.
            allowed: Indices of eligible training examples.
            k: Number of examples to return.

        Returns:
            Indices of the ``k`` most similar training examples.

        Raises:
            RuntimeError: If the learner has not been fitted for this task.
        """
        matrix = self._train_embeddings.get(task)
        if matrix is None or task not in self._train:
            raise RuntimeError(f"Call fit() with {task} examples before predict().")
        if not allowed:
            return []
        query = self.encode_passages([passage], task=task)[0]
        indices = np.asarray(allowed, dtype=np.int64)
        scores = matrix[indices] @ query
        ranking = np.argsort(scores)[::-1][:k]
        return [int(indices[i]) for i in ranking]

    def retrieve_construction_examples(self, sample: Dict[str, Any], domain: str) -> List[Dict[str, Any]]:
        """
        Retrieve similar labeled construction examples from the fitted training pool.

        This method finds the training passages that are most similar to a new passage, preferring ones from the same
        domain. When the domain has too few examples, it searches the whole training set instead. The selected examples
        are shown to the model as demonstrations.

        Args:
            sample: Construction record containing context.
            domain: Domain assigned to the passage.

        Returns:
            Up to construction_k training examples ranked by cosine similarity.

        Raises:
            RuntimeError: If construction retrieval has not been fitted.

        Example::

            >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
            >>> examples = learner.retrieve_construction_examples({"context": "White wine is a wine."}, "FoodAndAgriculture")
            >>> # [{'id': '1', 'context': 'Red wine is a wine.', ...}]
        """
        task = "ontology_construction"
        if task not in self._train:
            raise RuntimeError("Call fit() for ontology_construction first.")
        domains = self._train_domains[task]
        pool = [i for i, label in enumerate(domains) if label == domain]
        if len(pool) < self.domain_min_pool:
            pool = list(range(len(domains)))
        return [self._train[task][i] for i in self._rank_top_k_examples(task, sample["context"], pool, self.construction_k)]

    def _build_expansion_retrieval_text(self, sample: Dict[str, Any], domain: str = "") -> str:
        """
        Compose expansion passage text with the available ontology context.

        Args:
            sample: Expansion record with context, terms, types and initial triples.
            domain: Optional domain label.

        Returns:
            Text combining the domain, passage, vocabulary and initial triples.
        """
        parts = [f"DOMAIN: {domain}"] if domain else []
        parts.extend([
            sample["context"],
            "TERMS: " + "; ".join(sample.get("terms", []) or []),
            "TYPES: " + "; ".join(sample.get("types", []) or []),
            "INITIAL: " + "; ".join(
                f"{head} {rel} {tail}" for head, rel, tail in self._valid_triples(
                    sample.get("initial-primitive-ontology-triples", []))
            ),
        ])
        return "\n".join(part for part in parts if part.strip())

    def retrieve_expansion_examples(self, sample: Dict[str, Any], domain: str) -> List[Dict[str, Any]]:
        """
        Retrieve labeled expansion examples, prioritizing those with taxonomy or term-typing triples.

        This method finds training records that resemble a new expansion record. It favors examples from the same domain
        that actually contain the kinds of triples the model is asked to add, so the demonstrations are as useful as
        possible.

        Args:
            sample: Expansion record containing context, terms, types and initial triples.
            domain: Domain assigned to the sample.

        Returns:
            Up to expansion_k examples from the prioritized retrieval pools.

        Raises:
            RuntimeError: If expansion retrieval has not been fitted.

        Example::

            >>> learner.fit([record], task="ontology_expansion", ontologizer=False)
            >>> sample = {"context": "A bus has wheels.", "terms": [], "types": ["bus", "wheel"], "initial-primitive-ontology-triples": []}
            >>> examples = learner.retrieve_expansion_examples(sample, "EngineeringAndIndustry")
            >>> # [{'id': '1', 'context': 'A car has wheels.', ...}]
        """
        task = "ontology_expansion"
        if task not in self._train:
            raise RuntimeError("Call fit() for ontology_expansion first.")
        rows = self._train[task]
        domains = self._train_domains[task]
        # Examples containing target is-a or instance-of triples come first; non-taxonomic triples do not count here.
        train_target_counts = [
            sum(
                rel in {"is-a", "instance-of"}
                for _head, rel, _tail in self._valid_triples(row.get("extended-primitive-ontology-triples", []))
            )
            for row in rows
        ]
        item_text = self._build_expansion_retrieval_text(sample, domain)
        domain_candidates = [idx for idx, dom in enumerate(domains) if dom == domain]
        target_rich_domain_candidates = [idx for idx in domain_candidates if idx < len(train_target_counts) and train_target_counts[idx] > 0]
        target_rich_candidates = [idx for idx, count in enumerate(train_target_counts) if count > 0]
        k = self.expansion_k
        picked = []

        def add_ranked(candidates: List[int], limit: int) -> None:
            """
            Fill the example budget from one retrieval pool without duplicates.

            Args:
                candidates: Indices of the training examples in the pool.
                limit: Maximum number of examples to take from the pool.
            """
            nonlocal picked
            if len(picked) >= k or not candidates:
                return
            seen = set(picked)
            clean = [idx for idx in candidates if idx not in seen]
            if not clean:
                return
            if len(clean) <= limit:
                ranked = list(clean)
            else:
                ranked = self._rank_top_k_examples(task, item_text, clean, limit)
            for idx in ranked:
                if idx not in seen:
                    picked.append(idx)
                    seen.add(idx)
                if len(picked) >= k:
                    break

        add_ranked(target_rich_domain_candidates, k)
        add_ranked(target_rich_candidates, max(k * 3, k))
        add_ranked(domain_candidates, k)

        if len(picked) >= k:
            return [rows[i] for i in picked[:k]]

        seen = set(picked)
        global_top = self._rank_top_k_examples(task, item_text, list(range(len(rows))), max(k * 3, k))
        for idx in global_top:
            if idx not in seen:
                picked.append(idx)
                seen.add(idx)
            if len(picked) >= k:
                break
        return [rows[i] for i in picked[:k]]

    def _build_surface_maps(self, train: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, str]]:
        """
        Build construction label maps from unambiguous training surfaces.

        Args:
            train: Labeled construction records.

        Returns:
            Maps from compact labels to surfaces, keyed by relation group and triple position.
        """
        buckets: Dict[Tuple[str, str], Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        for item in train:
            for row in item.get("primitive-ontology-triples") or []:
                if not (isinstance(row, (list, tuple)) and len(row) == 3 and all(isinstance(x, str) and x.strip() for x in row)):
                    continue
                head, rel, tail = row
                rel = re.sub(r"\s+", " ", str(rel).strip().lower().replace("_", " "))
                group = rel if rel in {"is-a", "instance-of"} else "non-tax"
                for field, surface in (("head", head), ("tail", tail)):
                    compact = re.sub(r"[^a-z0-9]+", "", str(surface).lower())
                    normal = re.sub(r"\s+", " ", str(surface).strip().replace("_", " "))
                    buckets[(group, field)][compact][normal] += 1
        maps: Dict[Tuple[str, str], Dict[str, str]] = {}
        for bucket, values in buckets.items():
            maps[bucket] = {}
            for key, surfaces in values.items():
                # Only unambiguous surfaces become correction targets.
                if key and len(key) >= 2 and len(surfaces) == 1:
                    maps[bucket][key] = next(iter(surfaces))
        return maps

    def canonicalize_construction_surfaces(self, rows: List[List[str]]) -> List[List[str]]:
        """
        Canonicalize entity surface forms in ontology construction triples.

        This method rewrites entity names in predicted triples to the spelling used in the training data, for example
        fixing spacing or capitalization, whenever the training data shows only one way of writing that entity. Duplicate
        triples are removed afterwards. Fit on labeled construction records first so the spellings are known.

        Args:
            rows: Predicted construction triples.

        Returns:
            Surface-corrected triples with duplicate valid triples removed.

        Example::

            >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
            >>> learner.canonicalize_construction_surfaces([["redwine", "is-a", "wine"]])
            >>> # [['Red Wine', 'is-a', 'Wine']]
        """
        triples = []
        seen = set()
        for row in rows:
            if not (isinstance(row, (list, tuple)) and len(row) == 3 and all(isinstance(x, str) and x.strip() for x in row)):
                triples.append(row)
                continue
            head, rel, tail = [str(x).strip() for x in row]
            normalized_rel = re.sub(r"\s+", " ", rel.lower().replace("_", " "))
            group = normalized_rel if normalized_rel in {"is-a", "instance-of"} else "non-tax"
            updated = []
            for field, old in (("head", head), ("tail", tail)):
                key = re.sub(r"[^a-z0-9]+", "", old.lower())
                candidate = self._construction_surface_maps.get((group, field), {}).get(key)
                if not candidate or candidate == old:
                    updated.append(old)
                elif len(key) < 3 and old.lower() != candidate.lower():
                    updated.append(old)
                else:
                    updated.append(candidate)
            new_row = [updated[0], rel, updated[1]]
            key = (updated[0], normalized_rel, updated[1])
            if key not in seen:
                triples.append(new_row)
                seen.add(key)
        return triples

    def _construction_judge_json(self, messages: List[Dict[str, str]]) -> Optional[Dict[str, Any]]:
        """
        Retry malformed construction judge responses without changing its prompts.

        Args:
            messages: Judge chat messages.

        Returns:
            Parsed JSON object, or ``None`` if every attempt fails.
        """
        for attempt in range(self.max_retries):
            response = self.call_llm("judge", messages, max_tokens=self.construction_judge_max_tokens)
            payload = self._extract_json(response)
            if isinstance(payload, dict):
                return payload
            if attempt + 1 < self.max_retries:
                time.sleep(2 ** attempt)
        return None

    def _judge_construction_training_candidates(self, rows: List[Dict[str, Any]], tests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Verify construction relations observed in training examples.

        Args:
            rows: Construction prediction records.
            tests: Records with sample IDs and source contexts.

        Returns:
            Prediction records with judge-accepted relations added.
        """
        train = self._train["ontology_construction"]
        edges = self._construction_non_taxonomic_train_edges_for_judge(train)
        documents = self._construction_non_taxonomic_build_train_candidate_documents(rows, tests, edges)
        by_id = {row["id"]: row for row in rows}
        for document in documents:
            messages = [
                {"role": "system", "content": self.construction_training_judge_system},
                {"role": "user", "content": self.construction_training_judge_prompt.format(
                    context=document["context"],
                    candidates=json.dumps(document["candidates"], ensure_ascii=False, indent=2),
                )},
            ]
            response = self._construction_judge_json(messages)
            if not isinstance(response, dict):
                continue
            candidates = {c["candidate_id"]: c for c in document["candidates"]}
            row = by_id[document["id"]]
            triples = row["primitive-ontology-triples"]
            existing = self._construction_non_taxonomic_row_existing(triples)
            for answer in response.get("accepted", []) or []:
                try:
                    candidate = candidates.get(int(answer.get("candidate_id")))
                except (ValueError, TypeError):
                    continue
                # Only the two calibrated relation families are recovered from judge responses.
                if not candidate or candidate["family"] not in {"isdefinedby", "equivalentclass"}:
                    continue
                if candidate["family"] == "equivalentclass" and (
                    self._construction_non_taxonomic_compact(candidate["head"]) == self._construction_non_taxonomic_compact(candidate["tail"])
                ):
                    continue
                triple = [candidate["head"], candidate["relation"], candidate["tail"]]
                self._construction_non_taxonomic_add_triple(triples, existing, triple)
        return rows

    def _prune_construction_equivalences(self, rows: List[Dict[str, Any]], contexts: Dict[str, str]) -> List[Dict[str, Any]]:
        """
        Remove high-confidence false equivalence predictions.

        Args:
            rows: Construction prediction records.
            contexts: Source passages keyed by sample ID.

        Returns:
            Prediction records without the rejected equivalences.
        """
        documents = self._construction_non_taxonomic_build_equivalence_prune_documents(rows, contexts)
        dropped = defaultdict(set)
        for document in documents:
            messages = [
                {"role": "system", "content": self.construction_equivalence_prune_system},
                {"role": "user", "content": self.construction_equivalence_prune_prompt.format(
                    context=document["context"],
                    candidates=json.dumps(document["candidates"], ensure_ascii=False, indent=2),
                )},
            ]
            response = self._construction_judge_json(messages)
            if not isinstance(response, dict):
                continue
            candidates = {c["candidate_id"]: c for c in document["candidates"]}
            for answer in response.get("drop", []) or []:
                if str(answer.get("confidence", "")).lower() != "high":
                    continue
                try:
                    candidate = candidates.get(int(answer.get("candidate_id")))
                except (ValueError, TypeError):
                    continue
                if candidate and self._construction_non_taxonomic_shape_reason_drop(candidate, str(answer.get("reason", ""))):
                    pair = tuple(sorted((self._construction_non_taxonomic_compact(candidate["head"]),
                                         self._construction_non_taxonomic_compact(candidate["tail"]))))
                    dropped[document["id"]].add(pair)
        for row in rows:
            kept = []
            for triple in row["primitive-ontology-triples"]:
                pair = tuple(sorted((self._construction_non_taxonomic_compact(triple[0]), self._construction_non_taxonomic_compact(triple[2]))))
                if self._construction_non_taxonomic_relation_family(triple[1]) == "equivalentclass" and pair in dropped[row["id"]]:
                    continue
                kept.append(triple)
            row["primitive-ontology-triples"] = kept
        return rows

    def refine_construction_non_taxonomic_relations(self, tests: List[Dict[str, Any]], predictions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Refine non-taxonomic construction relations using training patterns and LLM judgments.

        This method improves the non-taxonomic relations of predicted ontologies. It adds relations that the training data
        supports and the passage confirms, removes ones the passage does not back up, and asks a judge model to check
        uncertain cases. Fit on labeled construction records first and configure a chat backend for the judges.

        Args:
            tests: Records with sample IDs and source contexts.
            predictions: Records with sample IDs and primitive-ontology-triples.

        Returns:
            Refined prediction records after relation additions, removals and deduplication.

        Raises:
            RuntimeError: If construction has not been fitted.

        Example::

            >>> learner.fit(train_data, task="ontology_construction", ontologizer=False)
            >>> test_data = [{"id": "2", "context": "White wine is a wine."}]
            >>> predictions = [{"id": "2", "primitive-ontology-triples": [["White Wine", "is-a", "Wine"]]}]
            >>> learner.refine_construction_non_taxonomic_relations(test_data, predictions)
            >>> # [{'id': '2', 'primitive-ontology-triples': [['White Wine', 'is-a', 'Wine']]}]
        """
        if "ontology_construction" not in self._train:
            raise RuntimeError("Call fit() for ontology_construction first.")
        contexts = {str(row["id"]): row["context"] for row in tests}
        train = self._train["ontology_construction"]
        rows = self._construction_non_taxonomic_deduplicate_rows(predictions)
        rows = self._judge_construction_training_candidates(rows, tests)
        for processor, params in (
            (self._construction_non_taxonomic_definition_grounding, (contexts,)),
            (self._recover_structural_relations, (train,)),
            (self._construction_non_taxonomic_drop_type_class, (contexts,)),
            (self._construction_non_taxonomic_definition_shape, (train,)),
            (self._construction_non_taxonomic_train_seen_disjoint, (train, contexts)),
        ):
            rows, _ = processor(rows, *params)
            rows = self._construction_non_taxonomic_deduplicate_rows(rows)
        rows = self._prune_construction_equivalences(rows, contexts)
        return self._construction_non_taxonomic_deduplicate_rows(rows)

    def _predict_construction(self, samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Generate and refine primitive ontology construction triples.

        Args:
            samples: Validated construction records.

        Returns:
            Prediction records with ``id`` and ``primitive-ontology-triples``.

        Raises:
            RuntimeError: If the learner has not been fitted for this task.
        """
        task = "ontology_construction"
        if task not in self._train:
            raise RuntimeError("Call fit() for ontology_construction first.")
        predictions = []
        for sample in samples:
            domain = self.classify_domain(sample)
            shots = self.retrieve_construction_examples(sample, domain)
            domain_by_id = {row["id"]: label for row, label in zip(self._train[task], self._train_domains[task])}
            demos = [dict(ex, __domain__=domain_by_id[ex["id"]]) for ex in shots]
            # Build the seven-block ontology construction instruction template.
            messages = self.build_construction_prompt(
                context=sample["context"],
                few_shot=demos,
                domain=domain,
                relation_table=self._construction_relation_table,
                max_example_triples=self.construction_max_example_triples,
            )
            # Retry a fully empty response.
            response = ""
            for attempt in range(self.max_retries):
                response = self.call_llm("construction", messages)
                if response.strip():
                    break
                if attempt + 1 < self.max_retries:
                    time.sleep(2 ** attempt)
            triples = self.parse_triples(response)
            # Normalize and deduplicate extraction results before surface correction.
            # Keep the relation priority when sorting triples.
            normalized = []
            seen = set()
            for head, relation, tail in triples:
                row = (self._normalize_text(head), self._normalize_text(relation), self._normalize_text(tail))
                if not all(row) or row in seen:
                    continue
                seen.add(row)
                normalized.append(list(row))
            relation_order = {"instance-of": 0, "is-a": 1}
            normalized.sort(key=lambda row: (relation_order.get(row[1], 2), row[0], row[2]))
            predictions.append({"id": sample["id"], "primitive-ontology-triples": self.canonicalize_construction_surfaces(normalized)})
        # Preserve the taxonomic predictions while refining non-taxonomic relations.
        taxonomy = {
            row["id"]: [triple for triple in row["primitive-ontology-triples"] if triple[1].strip().lower() in {"is-a", "instance-of"}]
            for row in predictions
        }
        refined = self.refine_construction_non_taxonomic_relations(samples, predictions)
        for row in refined:
            non_taxonomic = [triple for triple in row["primitive-ontology-triples"]
                             if triple[1].strip().lower() not in {"is-a", "instance-of"}]
            seen = set()
            merged = []
            for triple in taxonomy[row["id"]] + non_taxonomic:
                key = tuple(part.strip().lower() for part in triple)
                if key not in seen:
                    seen.add(key)
                    merged.append(triple)
            row["primitive-ontology-triples"] = merged
        return refined

    @staticmethod
    def _match_candidate_from_response(reply: str, candidates: List[str]) -> Optional[str]:
        """
        Resolve a model response to one of the permitted candidate tails.

        Args:
            reply: Model response.
            candidates: Permitted tail labels.

        Returns:
            Matched candidate, or ``None`` if none is found.
        """
        text = (reply or "").strip()
        if not text:
            return None
        first = text.splitlines()[0].strip().strip("\"'`* ").rstrip(".")
        norm = lambda value: re.sub(r"\s+", " ", str(value or "").strip().lower())
        norm_to_surface = {norm(c): c for c in candidates}
        if norm(first) in norm_to_surface:
            return norm_to_surface[norm(first)]
        low = text.lower()
        hits = sorted((c for c in candidates if norm(c) and norm(c) in low), key=lambda c: len(norm(c)), reverse=True)
        return hits[0] if hits else None

    def resolve_expansion_debate(self, sample: Dict[str, Any], head: str, relation: str, candidates: List[str], few_shot: List[Dict[str, Any]], domain: str,) -> str:
        """
        Choose one competing tail using three debaters and an arbiter when needed.

        This method settles a disagreement about which parent a term should have. Three models each pick a candidate and explain why, then see each other's choices and may
        change their minds. If they still disagree, an arbiter model makes the final call. When no answer can be matched to a candidate, the usual fallback choice is kept.

        Args:
            sample: Expansion record containing context, vocabulary and initial triples.
            head: Head entity of the disputed triple.
            relation: ``is-a`` or ``instance-of``.
            candidates: Non-empty list of competing tail labels.
            few_shot: Retrieved labeled expansion examples.
            domain: Domain assigned to the record (accepted for interface compatibility).

        Returns:
            Selected candidate tail.

        Raises:
            ValueError: If candidates are empty or the relation is unsupported.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: "mammal")
            >>> sample = {"context": "Dogs are mammals.", "types": ["dog", "mammal", "animal"]}
            >>> learner.resolve_expansion_debate(sample, "dog", "is-a", ["mammal", "animal"], [], "Biomedical")
            >>> # 'mammal'
        """
        if not candidates or relation not in {"is-a", "instance-of"}:
            raise ValueError("Debate requires candidate tails and a taxonomic relation.")
        phrase = "is a subclass of" if relation == "is-a" else "is an instance of"
        numbered = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(candidates))
        system = self.debate_system_prompt.format(head=head, phrase=phrase)
        blocks = []
        for ex in few_shot[:self.debate_few_shot]:
            target = [
                tri for tri in self._valid_triples(ex.get("extended-primitive-ontology-triples", []))
                if tri[1].strip() in {"is-a", "instance-of"}
            ]
            target = target[:self.debate_max_example_triples]
            block = {
                "domain": self.classify_domain(ex, task="ontology_expansion"),
                "context": ex.get("context", ""),
                "types": ex.get("types", []),
                "initial-primitive-ontology-triples": [
                    tri for tri in self._valid_triples(ex.get("initial-primitive-ontology-triples", []))
                    if tri[1].strip() in {"is-a", "instance-of"}
                ],
                "target extended triples": target,
            }
            blocks.append(f"Example {len(blocks) + 1}:\n{json.dumps(block, ensure_ascii=False, indent=2)}")
        fewshot_block = "\n\n".join(blocks)
        fewshot_prefix = f"Retrieved training examples (same-domain analogies):\n{fewshot_block}\n\n" if fewshot_block else ""
        # Include the document, vocabulary, and initial ontology in the debate.
        context = str(sample.get("context", "") or "")
        terms = "; ".join(sample.get("terms", []) or [])
        types = "; ".join(sample.get("types", []) or [])
        initial = [
            tri for tri in self._valid_triples(sample.get("initial-primitive-ontology-triples", []))
            if tri[1].strip() in {"is-a", "instance-of"}
        ]
        initial_lines = "\n".join(f"  {h} | {r} | {t}" for h, r, t in initial)
        parts = [p for p in (context, f"TERMS: {terms}", f"TYPES: {types}") if p.strip()]
        if initial_lines:
            parts.append("INITIAL ONTOLOGY TRIPLES (strong local evidence):\n" + initial_lines)
        context = "\n".join(parts)
        base_user = self.debate_prompt.format(fewshot_prefix=fewshot_prefix, context=context, head=head, relation=relation, phrase=phrase, numbered=numbered)
        transcript = []
        debaters = {"A": "debate_a", "B": "debate_b", "C": "debate_c"}
        picks = {label: None for label in debaters}
        just = {label: "" for label in debaters}
        converged_round = None
        # Agents see earlier choices and rationales before reconsidering their own.
        for rnd in range(self.debate_rounds):
            for label, role in debaters.items():
                others = [(other, picks[other], just[other]) for other in debaters if other != label and picks[other] is not None]
                user = base_user
                if others:
                    lines = "\n".join(f"- Expert {lbl} chose: {pk} (reason: {js})" for lbl, pk, js in others)
                    user += self.debate_reconsideration_prompt.format(lines=lines)
                reply = self.call_llm(role, [{"role": "system", "content": system}, {"role": "user", "content": user}], max_tokens=self.debate_max_tokens)
                choice = self._match_candidate_from_response(reply, candidates) or picks[label] or candidates[0]
                picks[label] = choice
                reply_lines = [ln.strip() for ln in (reply or "").splitlines() if ln.strip()]
                just[label] = reply_lines[1][:300] if len(reply_lines) > 1 else ""
                transcript.append({"round": rnd, "model": self._resolve_model(role)[0], "tag": label, "pick": choice, "reason": just[label]})
            if len(set(picks.values())) == 1:
                converged_round = rnd + 1
                break
        if converged_round is not None:
            return next(iter(picks.values()))
        # Arbitrate only if the agents fail to reach consensus.
        finalists = list(OrderedDict.fromkeys(picks.values()))
        expert_lines = "\n".join(f"Expert {role} chose: {picks[role]} (reason: {just[role]})" for role in picks)
        arb_user = self.arbiter_prompt.format(fewshot_prefix=fewshot_prefix, context=context, head=head, relation=relation, phrase=phrase, expert_lines=expert_lines)
        arb_reply = self.call_llm("debate_arbiter", [
            {"role": "system", "content": system},
            {"role": "user", "content": arb_user},
        ], max_tokens=self.debate_max_tokens)
        return (self._match_candidate_from_response(arb_reply, finalists)
                or self._match_candidate_from_response(arb_reply, candidates)
                or finalists[0])

    def _postprocess_expansion_term_typing_and_taxonomy(self, triples: List[List[str]], item: Dict[str, Any]) -> Tuple[List[List[str]], List[List[str]], List[List[str]], List[List[str]]]:
        """
        Normalize expansion predictions and separate validation subsets.

        Args:
            triples: Parsed generator triples.
            item: Expansion record with terms, types and initial triples.

        Returns:
            Raw, strict, medium and medium-plus-non-taxonomic triple lists.
        """
        types = {self._normalize_text(x) for x in item.get("types", []) or []}
        entity_vocab = {self._normalize_text(x) for x in item.get("terms", []) or [] if self._normalize_text(x)}
        initial = {
            (self._normalize_text(h), self._normalize_text(r), self._normalize_text(t))
            for h, r, t in self._valid_triples(item.get("initial-primitive-ontology-triples", []))
            if self._normalize_text(h) and self._normalize_text(r) and self._normalize_text(t)
        }
        raw = []
        strict = []
        medium = []
        seen_raw = set()
        seen_strict = set()
        seen_medium = set()
        for row in triples:
            if not (isinstance(row, (list, tuple)) and len(row) == 3):
                continue
            h, r, t = (self._normalize_text(x) for x in row)
            if not (h and r and t):
                continue
            tri = (h, r, t)
            # Reject initial triples and non-taxonomic relations before debate.
            if tri in initial or r not in {"is-a", "instance-of"}:
                continue
            if tri not in seen_raw:
                seen_raw.add(tri)
                raw.append([h, r, t])
            if r == "is-a" and h in types and t in types and h != t:
                if tri not in seen_strict:
                    seen_strict.add(tri)
                    strict.append([h, r, t])
                if tri not in seen_medium:
                    seen_medium.add(tri)
                    medium.append([h, r, t])
            elif r == "instance-of" and t in types and h in entity_vocab and h != t:
                if tri not in seen_medium:
                    seen_medium.add(tri)
                    medium.append([h, r, t])
        rel_order = {"is-a": 0, "instance-of": 1}
        plus_nontax = list(medium)
        for rows in (raw, strict, medium, plus_nontax):
            rows.sort(key=lambda x: (rel_order.get(x[1], 9), x[1], x[0], x[2]))
        return raw, strict, medium, plus_nontax

    def _group_expansion_predictions_by_head_relation(self, run_rows: List[List[List[str]]]) -> OrderedDict[Tuple[str, str], Dict[str, Any]]:
        """
        Group competing expansion predictions by head and relation.

        Args:
            run_rows: Triples predicted by each generator run.

        Returns:
            Groups keyed by normalized head and relation, holding tail surfaces and the runs that proposed them.
        """
        groups: OrderedDict[Tuple[str, str], Dict[str, Any]] = OrderedDict()
        for run_idx, rows in enumerate(run_rows):
            for h, r, t in rows:
                rel = r.strip()
                key = (re.sub(r"\s+", " ", h.strip().lower()), rel)
                group = groups.get(key)
                if group is None:
                    group = {"head": h.strip(), "relation": rel, "tails": OrderedDict(), "sources": {}}
                    groups[key] = group
                nt = re.sub(r"\s+", " ", t.strip().lower())
                group["tails"].setdefault(nt, t.strip())
                group["sources"].setdefault(nt, set()).add(run_idx)
        return groups

    def predict_expansion_term_typing_and_taxonomy(self, sample: Dict[str, Any], domain: str, few_shot: List[Dict[str, Any]]) -> List[List[str]]:
        """
        Generate missing term-typing and taxonomy triples with the three-model ensemble.

        This method asks three models to suggest new type and subclass links for an expansion record, keeps only those that
        fit the record's vocabulary, and settles conflicting suggestions by debate when it is enabled. Supply examples
        directly or retrieve them after fitting; this method itself does not require ``fit()``.

        Args:
            sample: Expansion record with context, terms, types and initial triples.
            domain: Domain assigned to the record.
            few_shot: Labeled examples for in-context learning.

        Returns:
            Filtered, canonicalized and deduplicated term-typing and taxonomy triples.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '[["dog", "is-a", "mammal"]]')
            >>> sample = {"context": "Dogs are mammals.", "terms": [], "types": ["dog", "mammal", "animal"], "initial-primitive-ontology-triples": []}
            >>> learner.predict_expansion_term_typing_and_taxonomy(sample, "Biomedical", [])
            >>> # [['dog', 'is-a', 'mammal']]
        """
        messages = self.build_expansion_prompt(
            sample, few_shot, domain,
            [self.classify_domain(ex, task="ontology_expansion") for ex in few_shot],
            max_example_triples=self.expansion_max_example_triples,
        )
        run_rows = []
        for role in ("gen1", "gen2", "gen3"):
            response = self.call_llm(role, messages)
            # The debate merge consumes medium-filtered predictions,
            # not the unconstrained raw generator triples.
            _raw, _strict, medium, _plus_nontax = self._postprocess_expansion_term_typing_and_taxonomy(self.parse_triples(response), sample)
            run_rows.append(medium)

        # Group by head and relation so each group receives one chosen tail.
        groups = self._group_expansion_predictions_by_head_relation(run_rows)
        resolved = []
        for group in groups.values():
            head, relation, tails = group["head"], group["relation"], group["tails"]
            candidates = list(tails.values())
            if len(candidates) == 1 or not self.debate_enabled:
                chosen = candidates[0]
            else:
                chosen = self.resolve_expansion_debate(sample, head, relation, candidates, few_shot, domain)
            resolved.append([head, relation, chosen])
        order = {"instance-of": 0, "is-a": 1}
        resolved.sort(key=lambda row: (order.get(row[1], 9), row[1], row[0].lower(), row[2].lower()))
        term, tax, _ = self.canonicalize_expansion_taxonomy(resolved, sample)
        return self._expansion_postprocess_deduplicate_sorted_exact(term + tax)

    def score_expansion_non_taxonomic_relation(self, sample: Dict[str, Any], candidate: Dict[str, str]) -> int:
        """
        Score a candidate non-taxonomic relation using the configured verifier.

        This method asks a verifier model how plausible a proposed relation between two entities is, giving it the nearby
        taxonomy as context. Higher scores mean stronger support. No fitted training data is required.

        Args:
            sample: Expansion record containing initial ontology triples.
            candidate: Candidate relation containing head, relation and tail.

        Returns:
            Integer verification score, or -1 after unsuccessful parsing or retries.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '{"score": 9}')
            >>> sample = {"initial-primitive-ontology-triples": []}
            >>> candidate = {"head": "car", "relation": "has part", "tail": "wheel"}
            >>> learner.score_expansion_non_taxonomic_relation(sample, candidate)
        """
        head, tail, relation = candidate["head"], candidate["tail"], candidate["relation"]
        tax = self._expansion_non_taxonomic_initial_taxonomy_edges(sample)
        hk, tk = self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_compact(tail)
        context = [f"{h} is-a {t}" for hkey, tkey, h, t in tax if hkey in (hk, tk) or tkey in (hk, tk)][:8]
        prompt = self.expansion_non_taxonomic_verify_prompt.format(head=head, tail=tail, relation=relation, context=context or "(none)")
        for attempt in range(self.max_retries):
            try:
                response = self._extract_json(self.call_llm("non_tax", [
                    {"role": "system", "content": self.expansion_non_taxonomic_verify_system},
                    {"role": "user", "content": prompt},
                ], max_tokens=self.expansion_verify_max_tokens))
                if isinstance(response, dict):
                    return int(response.get("score", -1))
                raise ValueError("Invalid verification response.")
            except (ValueError, TypeError, RuntimeError):
                if attempt + 1 < self.max_retries:
                    time.sleep(2 ** attempt)
        return -1

    def score_expansion_class_abstractness(self, sample: Dict[str, Any], candidate: Dict[str, str]) -> int:
        """
        Score whether a type is abstract enough to support a reflexive annotation.

        This method asks a verifier model how general a type is, using its parents and children in the initial taxonomy
        as context. Only sufficiently abstract types are allowed to carry self-referencing annotations such as ``is defined by``.

        Args:
            sample: Expansion record containing initial ontology triples.
            candidate: Candidate containing key, surface and relation. The key is the lowercase surface label with non-alphanumeric characters removed.

        Returns:
            Integer abstractness score, or -1 after unsuccessful parsing or retries.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner(completion_fn=lambda *args: '{"score": 9}')
            >>> sample = {"initial-primitive-ontology-triples": []}
            >>> candidate = {"key": "agent", "surface": "agent", "relation": "is defined by"}
            >>> learner.score_expansion_class_abstractness(sample, candidate)
        """
        key = candidate["key"]
        tax = self._expansion_non_taxonomic_initial_taxonomy_edges(sample)
        parents = [parent for childkey, _parentkey, _child, parent in tax if childkey == key][:6]
        children = [child for _childkey, parentkey, child, _parent in tax if parentkey == key][:6]
        prompt = self.expansion_abstractness_score_prompt.format(surface=candidate["surface"], relation=candidate["relation"], parents=parents or "(none)", children=children or "(none)")
        for attempt in range(self.max_retries):
            try:
                response = self._extract_json(self.call_llm("non_tax", [
                    {"role": "system", "content": self.expansion_abstractness_score_system},
                    {"role": "user", "content": prompt},
                ], max_tokens=self.expansion_verify_max_tokens))
                if isinstance(response, dict):
                    return int(response.get("score", -1))
                raise ValueError("Invalid verification response.")
            except (ValueError, TypeError, RuntimeError):
                if attempt + 1 < self.max_retries:
                    time.sleep(2 ** attempt)
        return -1

    def predict_expansion_non_taxonomic_relations(self, sample: Dict[str, Any]) -> List[List[str]]:
        """
        Predict new non-taxonomic triples from fitted relation patterns and optional LLM verification.

        This method proposes non-taxonomic relations for an expansion record based on relations seen during training,
        optionally asks a verifier model to confirm the uncertain ones, and keeps self-referencing annotations only when
        they are common in training or the type is abstract enough.

        Args:
            sample: Expansion record with terms, types and initial triples.

        Returns:
            New, deduplicated non-taxonomic triples within the supplied vocabulary.

        Raises:
            RuntimeError: If expansion has not been fitted.

        Example::

            >>> learner.fit([record], task="ontology_expansion", ontologizer=False)
            >>> sample = {"context": "A car has wheels.", "terms": [], "types": ["car", "wheel"], "initial-primitive-ontology-triples": []}
            >>> learner.predict_expansion_non_taxonomic_relations(sample)
            >>> # [['car', 'has part', 'wheel']]
        """
        if "ontology_expansion" not in self._train:
            raise RuntimeError("Call fit() for ontology_expansion first.")
        profile = self._expansion_non_taxonomic_profile
        initial = self._expansion_non_taxonomic_initial_keys(sample)
        accepted, _ = self._expansion_non_taxonomic_predict_item(sample, profile, fuzzy_threshold=self.expansion_fuzzy_threshold, train_fuzzy_mode=self.expansion_train_fuzzy_mode)
        # Verify exact training pairs lacking strong structural evidence.
        if self.non_taxonomic_llm:
            for candidate in self._build_expansion_non_taxonomic_candidates(sample, profile):
                if self.score_expansion_non_taxonomic_relation(sample, candidate) >= self.min_relation_score:
                    accepted.append([candidate["head"], candidate["relation"], candidate["tail"]])
        # Keep self-loops with repeated training evidence or sufficient abstractness.
        for candidate in self._expansion_non_taxonomic_self_loop_candidates(sample, profile):
            frequency = profile["self_loop_freq"].get(candidate["relation"], {}).get(candidate["key"], 0)
            if frequency >= self.min_self_loop_frequency or (self.non_taxonomic_llm and self.score_expansion_class_abstractness(sample, candidate) >= self.min_abstractness_score):
                accepted.append([candidate["surface"], candidate["relation"], candidate["surface"]])
        surfaces = self._expansion_non_taxonomic_term_type_surfaces(sample)
        unique = OrderedDict()
        for head, relation, tail in self._valid_triples(accepted):
            key = (self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_normalize_relation(relation), self._expansion_non_taxonomic_compact(tail))
            if key not in initial and key[0] in surfaces and key[2] in surfaces:
                unique.setdefault(key, [surfaces[key[0]], relation, surfaces[key[2]]])
        return list(unique.values())

    def _predict_expansion(self, samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Combine expansion taxonomy, term typing, and non-taxonomic predictions.

        Args:
            samples: Validated expansion records.

        Returns:
            Prediction records with ``id`` and ``extended-primitive-ontology-triples``.

        Raises:
            RuntimeError: If the learner has not been fitted for this task.
        """
        task = "ontology_expansion"
        if task not in self._train:
            raise RuntimeError("Call fit() for ontology_expansion first.")
        predictions = []
        for sample in samples:
            domain = self.classify_domain(sample, task="ontology_expansion")
            examples = self.retrieve_expansion_examples(sample, domain)
            taxonomic = self.predict_expansion_term_typing_and_taxonomy(sample, domain, examples)
            non_taxonomic = self.predict_expansion_non_taxonomic_relations(sample)
            triples = []
            seen = set()
            for triple in taxonomic + non_taxonomic:
                key = tuple(re.sub(r"\s+", " ", part.strip().lower()) for part in triple)
                if key not in seen:
                    seen.add(key)
                    triples.append(triple)
            triples.sort(key=lambda row: (self._expansion_postprocess_relation_order.get(row[1], 9), row[1], row[0], row[2]))
            predictions.append({"id": sample["id"], "extended-primitive-ontology-triples": triples})
        return predictions

    def build_relation_table(self, train_data: list, min_relation_count: Optional[int] = None, min_reflex_count: Optional[int] = None) -> dict:
        """
        Build frequency-ranked inventories of non-taxonomic and reflexive relations.

        This method counts how often each relation appears in the labeled training data and keeps the common ones, along
        with an example for each. The result tells the construction model which relation names it should use.

        Args:
            train_data: Labeled construction records.
            min_relation_count: Minimum count for non-taxonomic relations; ``None`` uses the configured limit.
            min_reflex_count: Minimum count for reflexive relations, including taxonomic ones; ``None`` uses the configured limit.

        Returns:
            Dictionary with non_tax and reflex inventories, counts and example pairs.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> records = [{"primitive-ontology-triples": [["car", "has part", "wheel"]]}]
            >>> learner.build_relation_table(records, min_relation_count=1)["non_tax"][0]["relation"]
            >>> # 'has part'
        """
        min_relation_count = self.min_relation_count if min_relation_count is None else min_relation_count
        min_reflex_count = self.min_reflex_count if min_reflex_count is None else min_reflex_count
        rel_freq = Counter()
        refl_freq = Counter()
        nonrefl_examples = defaultdict(list)
        refl_examples = defaultdict(list)
        for item in train_data:
            for trip in item.get('primitive-ontology-triples', []) or []:
                if not (isinstance(trip, (list, tuple)) and len(trip) == 3):
                    continue
                h, r, t = (str(x).strip() for x in trip)
                r_lo, h_lo, t_lo = (r.lower(), h.lower(), t.lower())
                is_refl = h_lo == t_lo
                # Reflexive counts include taxonomic relations, unlike the non-taxonomic inventory.
                if r_lo not in ('is-a', 'instance-of'):
                    rel_freq[r_lo] += 1
                    if is_refl:
                        if len(refl_examples[r_lo]) < 1:
                            refl_examples[r_lo].append((h_lo, t_lo))
                    elif len(nonrefl_examples[r_lo]) < 1:
                        nonrefl_examples[r_lo].append((h_lo, t_lo))
                if is_refl:
                    refl_freq[r_lo] += 1
                    if r_lo in ('is-a', 'instance-of') and len(refl_examples[r_lo]) < 1:
                        refl_examples[r_lo].append((h_lo, t_lo))
        non_tax = []
        for r, c in rel_freq.most_common():
            if c < min_relation_count:
                break
            ex = (nonrefl_examples.get(r) or refl_examples.get(r) or [None])[0]
            non_tax.append({'relation': r, 'count': c, 'reflex_count': refl_freq.get(r, 0), 'example': ex})
        reflex = []
        for r, c in refl_freq.most_common():
            if c < min_reflex_count:
                break
            ex = (refl_examples.get(r) or [None])[0]
            reflex.append({'relation': r, 'count': c, 'example': ex})
        return {'non_tax': non_tax, 'reflex': reflex}

    def _construction_format_relation_table(self, relation_table: dict) -> str:
        """
        Format the frequency-ranked relation inventory for prompting.

        Args:
            relation_table: Relation inventory from ``build_relation_table``.

        Returns:
            Relation block text, or an empty string.
        """
        if not relation_table:
            return ''
        refl_lines = []
        for row in relation_table.get('reflex', []):
            ex = row['example']
            ex_str = f'''  e.g. ("{ex[0]}", "{row['relation']}", "{ex[1]}")''' if ex else ''
            refl_lines.append(f'''  - "{row['relation']}"  (train reflex count: {row['count']}){ex_str}''')
        nontax_lines = []
        for row in relation_table.get('non_tax', []):
            ex = row['example']
            ex_str = f'  e.g. ("{ex[0]}", "{ex[1]}")' if ex else ''
            nontax_lines.append(f'''  - "{row['relation']}"  (train count: {row['count']}, reflex: {row['reflex_count']}){ex_str}''')
        return self.construction_relation_prompt.format(
            reflexive_relations="\n".join(refl_lines), non_taxonomic_relations="\n".join(nontax_lines)
        )

    def _construction_format_triple_block(self, triples: list, max_triples: int=0) -> str:
        """
        Format a set of ontology triples as a prompt example.

        Args:
            triples: Example triples.
            max_triples: Maximum number of triples to show (0 for all).

        Returns:
            Formatted triple block.
        """
        rows = []
        bucket = {'instance-of': 0, 'is-a': 1}
        triples_sorted = sorted(triples or [], key=lambda x: (bucket.get(x[1] if len(x) == 3 else '', 2),))
        if max_triples and max_triples > 0:
            triples_sorted = triples_sorted[:max_triples]
        for row in triples_sorted:
            if len(row) != 3:
                continue
            h, r, t = row
            rows.append(f'  [{h!r}, {r!r}, {t!r}]')
        if not rows:
            return '[]'
        return '[\n' + ',\n'.join(rows) + '\n]'

    def _construction_format_examples(self, few_shot: list, max_example_triples: int = 0) -> str:
        """
        Format the retrieved few-shot examples for prompting.

        Args:
            few_shot: Retrieved labeled examples.
            max_example_triples: Maximum triples per example (0 for all).

        Returns:
            Examples block text, or an empty string.
        """
        if not few_shot:
            return ''
        parts = ['============================================================', 'EXAMPLES (retrieved from same-domain training set by similarity)', '============================================================']
        for i, ex in enumerate(few_shot, 1):
            ctx = ex.get('context', '').strip()
            triples = ex.get('primitive-ontology-triples', [])
            domain = ex.get('__domain__')
            parts.append(f'Example {i}' + (f'  [domain={domain}]' if domain else ''))
            parts.append('Passage:')
            parts.append('"""')
            parts.append(ctx)
            parts.append('"""')
            parts.append('Output:')
            parts.append(self._construction_format_triple_block(triples, max_example_triples))
            parts.append('')
        return '\n'.join(parts)

    def _construction_format_domain_block(self, domain: str | None, neighbour_domains: list[str] | None) -> str:
        """
        Format a domain hint and retrieved-example domain counts.

        Args:
            domain: Domain assigned to the passage.
            neighbour_domains: Domains of the retrieved examples.

        Returns:
            Domain block text, or an empty string.
        """
        if not domain:
            return ''
        same = neighbour_domains.count(domain) if neighbour_domains else 0
        extras = ''
        if neighbour_domains:
            extras = f'  Of the {len(neighbour_domains)} retrieved few-shot examples, {same} share this domain.\n'
        return self.construction_domain_prompt.format(domain=domain, extras=extras)

    def _construction_build_user_prompt(self, context: str, few_shot: list, domain: str | None = None, relation_table: dict | None = None, max_example_triples: int = 0) -> str:
        """
        Assemble the construction extraction prompt.

        Args:
            context: Text from which to extract triples.
            few_shot: Labeled examples.
            domain: Optional domain label.
            relation_table: Optional relation inventory.
            max_example_triples: Maximum triples per example (0 for all).

        Returns:
            User prompt text.
        """
        header = self.construction_header
        neighbour_domains = [ex.get('__domain__') for ex in few_shot or [] if ex.get('__domain__')]
        domain_block = self._construction_format_domain_block(domain, neighbour_domains)
        relation_block = self._construction_format_relation_table(relation_table) if relation_table else ''
        examples = self._construction_format_examples(few_shot, max_example_triples)
        task = self.construction_prompt.format(context=context)
        return '\n'.join((x for x in [header, self.construction_rules_block_head, relation_block, self.construction_term_hygiene, domain_block, examples, task] if x))

    def build_construction_prompt(self, context: str, few_shot: list, domain: str | None = None, relation_table: dict | None = None, max_example_triples: int = 0) -> list[dict]:
        """
        Build the retrieval-augmented construction chat prompt.

        This method assembles the messages sent to the construction model: the instructions, the allowed relations, an
        optional domain hint, the retrieved example passages with their triples, and finally the passage to process.

        Args:
            context: Text from which to extract triples.
            few_shot: Labeled examples, optionally with domain labels.
            domain: Optional domain label for the passage.
            relation_table: Optional training-derived relation inventory.
            max_example_triples: Maximum triples per example (0 for all).

        Returns:
            System and user chat messages.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> messages = learner.build_construction_prompt("Dogs are animals.", [])
            >>> [message["role"] for message in messages]
            >>> # ['system', 'user']
        """
        return [{'role': 'system', 'content': self.construction_system_prompt}, {'role': 'user', 'content': self._construction_build_user_prompt(context, few_shot, domain, relation_table, max_example_triples)}]

    def _expansion_prompt_valid_triples(self, rows) -> list[list[str]]:
        """
        Validate triples included in expansion prompt examples.

        Args:
            rows: Candidate triples.

        Returns:
            Three-element triples of stripped strings.
        """
        out: list[list[str]] = []
        for row in rows or []:
            if isinstance(row, (list, tuple)) and len(row) == 3:
                h, r, t = (str(x).strip() for x in row)
                if h and r and t:
                    out.append([h, r, t])
        return out

    def _expansion_prompt_candidate_pairs(self, types: list[str]) -> list[list[str]]:
        """
        Enumerate valid pairs of candidate taxonomy types.

        Args:
            types: Type vocabulary.

        Returns:
            Ordered pairs of distinct types.
        """
        clean = [str(x).strip() for x in types or [] if str(x).strip()]
        return [[h, t] for h in clean for t in clean if h != t]

    def _expansion_prompt_format_examples(self, few_shot: list[dict], few_shot_domains: list[str] | None, max_example_triples: int) -> str:
        """
        Format labeled expansion examples for the extraction prompt.

        Args:
            few_shot: Labeled expansion examples.
            few_shot_domains: Optional domain labels for the examples.
            max_example_triples: Maximum target triples per example (0 for all).

        Returns:
            Examples block text, or an empty string.
        """
        if not few_shot:
            return ''
        domain_list = list(few_shot_domains or [])
        blocks = []
        for i, ex in enumerate(few_shot, 1):
            target = [tri for tri in self._expansion_prompt_valid_triples(ex.get('extended-primitive-ontology-triples', [])) if tri[1] in {'is-a', 'instance-of'}]
            if max_example_triples > 0:
                target = target[:max_example_triples]
            block = {'domain': domain_list[i - 1] if i - 1 < len(domain_list) else 'Unknown', 'context': ex.get('context', ''), 'terms': ex.get('terms', []), 'types': ex.get('types', []),
                     'initial-primitive-ontology-triples': [tri for tri in self._expansion_prompt_valid_triples(ex.get('initial-primitive-ontology-triples', [])) if tri[1] in {'is-a', 'instance-of'}], 'target extended triples': target}
            blocks.append(f'Example {i}:\n{json.dumps(block, ensure_ascii=False, indent=2)}')
        return '\n\n'.join(blocks)

    def build_expansion_prompt(self, item: dict, few_shot: list[dict], item_domain: str, few_shot_domains: list[str] | None = None, max_example_triples: int = 0) -> list[dict]:
        """
        Build the closed-vocabulary expansion chat prompt from ``expansion_prompt``.

        This method assembles the messages sent to the expansion models: the domain, a few labeled examples, and the record to extend
        together with every pair of its types that could be linked. Escape literal braces in a custom template as doubled braces.

        Args:
            item: Record with context, terms, types and initial triples.
            few_shot: Labeled expansion examples.
            item_domain: Domain assigned to the item.
            few_shot_domains: Optional domain labels for the examples.
            max_example_triples: Maximum taxonomy or term-typing triples per example (0 for all).

        Returns:
            System and user chat messages with enumerated candidate pairs.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> item = {"context": "Dogs are animals.", "terms": [], "types": ["dog", "animal"]}
            >>> messages = learner.build_expansion_prompt(item, [], "Biomedical")
            >>> [message["role"] for message in messages]
            >>> # ['system', 'user']
        """
        terms = [str(x).strip() for x in item.get('terms', []) if str(x).strip()]
        types = [str(x).strip() for x in item.get('types', []) if str(x).strip()]
        candidate_pairs = self._expansion_prompt_candidate_pairs(types)
        examples = self._expansion_prompt_format_examples(few_shot, few_shot_domains, max_example_triples)
        task = {'domain': item_domain, 'context': item.get('context', ''), 'terms': terms, 'types': types, 'initial-primitive-ontology-triples': [tri for tri in self._expansion_prompt_valid_triples(item.get('initial-primitive-ontology-triples', [])) if tri[1] in {'is-a', 'instance-of'}], 'candidate is-a type pairs [head, tail]': candidate_pairs, 'candidate instance-of pairs [head, tail]': [[term, typ] for term in terms for typ in types]}
        # Render the configurable template with the closed-vocabulary candidate payload.
        user = self.expansion_prompt.format(item_domain=item_domain, examples=examples or "(none)", task=json.dumps(task, ensure_ascii=False, indent=2))
        return [{'role': 'system', 'content': self.expansion_system_prompt}, {'role': 'user', 'content': user}]

    def _expansion_postprocess_compact(self, value: Any) -> str:
        """
        Normalize an ontology label for comparison.

        Args:
            value: Label to normalize.

        Returns:
            Lowercase key containing only letters and digits.
        """
        return re.sub('[^a-z0-9]+', '', str(value or '').lower())

    def _expansion_postprocess_normalize_relation(self, value: Any) -> str:
        """
        Map relation aliases to canonical taxonomy relation names.

        Args:
            value: Relation label.

        Returns:
            Canonical relation name, or the stripped label.
        """
        rel = self._expansion_postprocess_compact(value)
        if rel in {'isa', 'subclassof'}:
            return self._expansion_postprocess_taxonomy_relation
        if rel in {'instanceof', 'type'}:
            return self._expansion_postprocess_term_relation
        return str(value or '').strip()

    def _expansion_postprocess_valid_triples(self, rows: Any) -> list[list[str]]:
        """
        Validate triples before expansion post-processing.

        Args:
            rows: Candidate triples.

        Returns:
            Three-element triples of non-empty stripped strings.
        """
        out: list[list[str]] = []
        for row in rows or []:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                continue
            h, r, t = (str(x).strip() for x in row)
            if h and r and t:
                out.append([h, r, t])
        return out

    def _expansion_postprocess_triple_compact(self, row: list[str] | tuple[str, str, str]) -> tuple[str, str, str]:
        """
        Compute a normalized triple key for comparison.

        Args:
            row: Triple to normalize.

        Returns:
            Compact head, canonical relation and compact tail.
        """
        return (self._expansion_postprocess_compact(row[0]), self._expansion_postprocess_normalize_relation(row[1]), self._expansion_postprocess_compact(row[2]))

    def _expansion_postprocess_triple_literal_key(self, row: list[str] | tuple[str, str, str]) -> tuple[str, str, str]:
        """
        Compute a relation-sensitive triple key.

        Args:
            row: Triple to normalize.

        Returns:
            Compact head, original relation and compact tail.
        """
        return (self._expansion_postprocess_compact(row[0]), str(row[1]).strip(), self._expansion_postprocess_compact(row[2]))

    def _expansion_postprocess_deduplicate_sorted(self, rows: list[list[str]]) -> list[list[str]]:
        """
        Remove normalized duplicates and sort predicted triples.

        Args:
            rows: Predicted triples.

        Returns:
            Sorted triples without normalized duplicates.
        """
        seen: set[tuple[str, str, str]] = set()
        out: list[list[str]] = []
        for row in self._expansion_postprocess_valid_triples(rows):
            key = self._expansion_postprocess_triple_compact(row)
            if key in seen:
                continue
            seen.add(key)
            out.append(row)
        out.sort(key=lambda x: (self._expansion_postprocess_relation_order.get(x[1], 9), x[1], x[0].lower(), x[2].lower()))
        return out

    def _expansion_postprocess_deduplicate_sorted_exact(self, rows: list[list[str]]) -> list[list[str]]:
        """
        Remove exact duplicates and sort predicted triples.

        Args:
            rows: Predicted triples.

        Returns:
            Sorted triples without relation-sensitive duplicates.
        """
        seen: set[tuple[str, str, str]] = set()
        out: list[list[str]] = []
        for row in self._expansion_postprocess_valid_triples(rows):
            key = tuple(row)
            if key in seen:
                continue
            seen.add(key)
            out.append(row)
        out.sort(key=lambda x: (self._expansion_postprocess_relation_order.get(x[1], 9), x[1], x[0].lower(), x[2].lower()))
        return out

    def _expansion_postprocess_initial_compact_set(self, item: dict[str, Any]) -> set[tuple[str, str, str]]:
        """
        Collect normalized initial-ontology triples.

        Args:
            item: Expansion record.

        Returns:
            Normalized keys of the initial triples.
        """
        return {self._expansion_postprocess_triple_compact(row) for row in self._expansion_postprocess_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, [])) if self._expansion_postprocess_normalize_relation(row[1]) in {self._expansion_postprocess_term_relation, self._expansion_postprocess_taxonomy_relation}}

    def _expansion_postprocess_initial_literal_set(self, item: dict[str, Any]) -> set[tuple[str, str, str]]:
        """
        Collect relation-sensitive initial-ontology triples.

        Args:
            item: Expansion record.

        Returns:
            Relation-sensitive keys of the initial triples.
        """
        return {self._expansion_postprocess_triple_literal_key(row) for row in self._expansion_postprocess_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, []))}

    def _expansion_postprocess_surface_map(self, values: Any) -> dict[str, str]:
        """
        Build a map of normalized labels to original surfaces.

        Args:
            values: Labels to index.

        Returns:
            First surface seen for each compact label.
        """
        out: dict[str, str] = {}
        for value in values or []:
            surface = str(value).strip()
            key = self._expansion_postprocess_compact(surface)
            if surface and key and (key not in out):
                out[key] = surface
        return out

    def canonicalize_expansion_taxonomy(self, rows: list[list[str]], item: dict[str, Any]) -> tuple[list[list[str]], list[list[str]], Counter]:
        """
        Normalize relation aliases and map taxonomy labels to the supplied type vocabulary.

        This method tidies predicted expansion triples. Different spellings of the same relation are unified, and taxonomy
        labels are matched back to the record's own type names; links that point to themselves or to unknown types are
        dropped. Term-typing triples keep their labels, since they are filtered earlier in prediction.

        Args:
            rows: Predicted term-typing and taxonomy triples.
            item: Expansion record containing types and initial triples.

        Returns:
            Term-typing triples, taxonomy triples and filtering statistics.

        Example::

            >>> learner = GenuineKnowledgePrimitiveLearner()
            >>> item = {"types": ["Dog", "Animal"], "initial-primitive-ontology-triples": []}
            >>> learner.canonicalize_expansion_taxonomy([["dog", "isa", "animal"]], item)[1]
            >>> # [['Dog', 'is-a', 'Animal']]
        """
        types = self._expansion_postprocess_surface_map(item.get('types', []))
        initial = self._expansion_postprocess_initial_compact_set(item)
        initial_literal = self._expansion_postprocess_initial_literal_set(item)
        term_rows: list[list[str]] = []
        tax_rows: list[list[str]] = []
        stats = Counter()
        for row in self._expansion_postprocess_valid_triples(rows):
            rel = self._expansion_postprocess_normalize_relation(row[1])
            if rel == self._expansion_postprocess_term_relation:
                new = [row[0], self._expansion_postprocess_term_relation, row[2]]
                if self._expansion_postprocess_triple_literal_key(new) in initial_literal:
                    stats['dropped_initial_instance'] += 1
                    continue
                term_rows.append(new)
            # Restore taxonomy label surfaces using the supplied types rather than model spellings.
            elif rel == self._expansion_postprocess_taxonomy_relation:
                head = types.get(self._expansion_postprocess_compact(row[0]))
                tail = types.get(self._expansion_postprocess_compact(row[2]))
                if not head or not tail or self._expansion_postprocess_compact(head) == self._expansion_postprocess_compact(tail):
                    stats['dropped_invalid_taxonomy'] += 1
                    continue
                new = [head, self._expansion_postprocess_taxonomy_relation, tail]
                if self._expansion_postprocess_triple_compact(new) in initial:
                    stats['dropped_initial_taxonomy'] += 1
                    continue
                tax_rows.append(new)
            else:
                stats['dropped_relation'] += 1
        return (self._expansion_postprocess_deduplicate_sorted_exact(term_rows), self._expansion_postprocess_deduplicate_sorted(tax_rows), stats)

    def _construction_non_taxonomic_compact(self, value: Any) -> str:
        """
        Create a compact comparison key for an ontology label.

        Args:
            value: Label to normalize.

        Returns:
            Lowercase key containing only letters and digits.
        """
        return ''.join((ch for ch in str(value or '').lower() if ch.isalnum()))

    def _construction_non_taxonomic_relation_family(self, value: Any) -> str:
        """
        Identify a normalized non-taxonomic relation family.

        Args:
            value: Relation label.

        Returns:
            Relation family key.
        """
        raw = self._construction_non_taxonomic_compact(value)
        if raw in {'sameas', 'exactmatch'}:
            return 'equivalentclass'
        return raw

    def _construction_non_taxonomic_surface(self, value: Any) -> str:
        """
        Normalize whitespace in a relation or entity label.

        Args:
            value: Label to normalize.

        Returns:
            Label with collapsed whitespace.
        """
        return re.sub('\\s+', ' ', str(value or '').strip())

    def _construction_non_taxonomic_valid_triple(self, row: Any) -> bool:
        """
        Validate a three-element ontology triple.

        Args:
            row: Candidate triple.

        Returns:
            ``True`` if the triple has three non-empty strings.
        """
        return isinstance(row, list) and len(row) == 3 and all((isinstance(x, str) and x.strip() for x in row))

    def _build_construction_relation_map(self, train_rows: list) -> dict[str, str]:
        """
        Choose canonical relation labels from training frequencies.

        Args:
            train_rows: Labeled construction records.

        Returns:
            Most frequent surface for each relation family.
        """
        seen: dict[str, Counter] = defaultdict(Counter)
        for row in train_rows or []:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr):
                    continue
                fam = self._construction_non_taxonomic_relation_family(tr[1])
                if fam in self._construction_non_taxonomic_ignored_relations:
                    continue
                seen[fam][self._construction_non_taxonomic_surface(tr[1])] += 1
        return {fam: counter.most_common(1)[0][0] for fam, counter in seen.items()}

    def _build_symmetric_relations(self, train_rows: list) -> set[str]:
        """
        Find relation families supported in both directions.

        Args:
            train_rows: Labeled construction records.

        Returns:
            Relation families observed in both directions.
        """
        edges: set[tuple[str, str, str]] = set()
        for row in train_rows or []:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr):
                    continue
                fam = self._construction_non_taxonomic_relation_family(tr[1])
                if fam in self._construction_non_taxonomic_ignored_relations:
                    continue
                edges.add((self._construction_non_taxonomic_compact(tr[0]), fam, self._construction_non_taxonomic_compact(tr[2])))
        return {r for h, r, t in edges if h != t and (t, r, h) in edges}

    def _construction_non_taxonomic_row_key(self, tr: list[str] | tuple[str, str, str]) -> tuple[str, str, str]:
        """
        Compute the normalized comparison key for a triple.

        Args:
            tr: Triple to normalize.

        Returns:
            Compact head, relation family and compact tail.
        """
        return (self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_relation_family(tr[1]), self._construction_non_taxonomic_compact(tr[2]))

    def _construction_non_taxonomic_expanded_triples(self, triples: Iterable[list[str] | tuple[str, str, str]]) -> set[tuple[str, str, str]]:
        """
        Include reverse edges for symmetric relation families.

        Args:
            triples: Triples to index.

        Returns:
            Normalized keys, with reverse keys for symmetric relations.
        """
        out: set[tuple[str, str, str]] = set()
        for tr in triples:
            if len(tr) != 3:
                continue
            h, r, t = (self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_relation_family(tr[1]), self._construction_non_taxonomic_compact(tr[2]))
            if not h or not r or (not t) or (r in self._construction_non_taxonomic_ignored_relations):
                continue
            out.add((h, r, t))
            if r in self._construction_symmetric:
                out.add((t, r, h))
        return out

    def _construction_non_taxonomic_deduplicate_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Remove duplicate ontology triples from prediction records.

        Args:
            rows: Construction prediction records.

        Returns:
            Prediction records without duplicate triples.
        """
        out = []
        for row in rows:
            seen = set()
            triples = []
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr):
                    continue
                key = self._construction_non_taxonomic_row_key(tr)
                if key in seen:
                    continue
                seen.add(key)
                triples.append([self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[1]), self._construction_non_taxonomic_surface(tr[2])])
            out.append({'id': str(row['id']), 'primitive-ontology-triples': triples})
        return out

    def _construction_non_taxonomic_row_surfaces(self, triples: list[list[str]]) -> dict[str, str]:
        """
        Collect the preferred surface form for each predicted entity.

        Args:
            triples: Predicted triples.

        Returns:
            First surface seen for each compact entity label.
        """
        out: dict[str, str] = {}
        for tr in triples:
            if self._construction_non_taxonomic_valid_triple(tr):
                out.setdefault(self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_surface(tr[0]))
                out.setdefault(self._construction_non_taxonomic_compact(tr[2]), self._construction_non_taxonomic_surface(tr[2]))
        return out

    def _construction_non_taxonomic_row_existing(self, triples: list[list[str]], *, expand_symmetric: bool = True) -> set[tuple[str, str, str]]:
        """
        Collect existing triple keys with optional symmetric expansion.

        Args:
            triples: Predicted triples.
            expand_symmetric: Whether to add reverse keys for symmetric relations.

        Returns:
            Normalized keys of the existing triples.
        """
        out = set()
        for tr in triples:
            if not self._construction_non_taxonomic_valid_triple(tr):
                continue
            h, r, t = self._construction_non_taxonomic_row_key(tr)
            out.add((h, r, t))
            if expand_symmetric and r in self._construction_symmetric:
                out.add((t, r, h))
        return out

    def _construction_non_taxonomic_add_triple(self, triples: list[list[str]], existing: set[tuple[str, str, str]], triple: list[str]) -> bool:
        """
        Append a valid triple unless an equivalent edge already exists.

        Args:
            triples: Triples to extend in place.
            existing: Normalized keys of the existing triples, updated in place.
            triple: Triple to add.

        Returns:
            ``True`` if the triple was added.
        """
        key = self._construction_non_taxonomic_row_key(triple)
        if not key[0] or not key[1] or (not key[2]) or (key in existing):
            return False
        triples.append([self._construction_non_taxonomic_surface(triple[0]), self._construction_non_taxonomic_surface(triple[1]), self._construction_non_taxonomic_surface(triple[2])])
        existing.add(key)
        if key[1] in self._construction_symmetric:
            existing.add((key[2], key[1], key[0]))
        return True

    def _construction_non_taxonomic_label_regex(self, label: str) -> str:
        """
        Build a boundary-aware pattern for an entity label.

        Args:
            label: Entity label.

        Returns:
            Regular expression matching the label as whole words.
        """
        parts = [re.escape(''.join((ch for ch in part if ch.isalnum()))) for part in re.split('[\\W_]+', str(label or '').lower())]
        parts = [part for part in parts if part]
        return '\\b' + '[\\s_\\-]*'.join(parts) + '\\b' if parts else re.escape(str(label or '').lower())

    def _construction_non_taxonomic_title_content(self, context: str) -> tuple[str, str]:
        """
        Separate document title and content for evidence checks.

        Args:
            context: Source passage.

        Returns:
            Title and content; the title is empty if the passage has none.
        """
        text = re.sub('\\s+', ' ', context or '').strip()
        match = re.search('title:\\s*(.*?)\\s*content:\\s*(.*)', text, flags=re.I | re.S)
        if not match:
            return ('', text)
        return (match.group(1), match.group(2))

    def _construction_non_taxonomic_content_has_label(self, context: str, label: str) -> bool:
        """
        Check whether a label appears in the document body.

        Args:
            context: Source passage.
            label: Entity label.

        Returns:
            ``True`` if the label occurs in the content.
        """
        _, content = self._construction_non_taxonomic_title_content(context)
        return re.search(self._construction_non_taxonomic_label_regex(label), content.lower(), flags=re.I) is not None

    def _construction_non_taxonomic_has_label(self, context: str, label: str) -> bool:
        """
        Check whether a label appears in the source context.

        Args:
            context: Source passage.
            label: Entity label.

        Returns:
            ``True`` if the label occurs in the passage.
        """
        return re.search(self._construction_non_taxonomic_label_regex(label), str(context or '').lower(), flags=re.I) is not None

    def _construction_non_taxonomic_same_sentence(self, context: str, labels: list[str]) -> str:
        """
        Find the nearest sentence containing the target labels.

        Args:
            context: Source passage.
            labels: Entity labels to locate.

        Returns:
            First sentence with all labels, else one with any label, else the start of the passage.
        """
        text = re.sub('\\s+', ' ', context or '').strip()
        sentences = re.split('(?<=[.!?])\\s+', text)
        for sent in sentences:
            if all((self._construction_non_taxonomic_has_label(sent, label) for label in labels)):
                return sent
        for sent in sentences:
            if any((self._construction_non_taxonomic_has_label(sent, label) for label in labels)):
                return sent
        return text[:260]

    def _construction_non_taxonomic_matches_any_pattern(self, patterns: list[str], text: str) -> bool:
        """
        Check whether text matches any supplied regular expression.

        Args:
            patterns: Regular expressions.
            text: Text to search.

        Returns:
            ``True`` if any pattern matches.
        """
        return any((re.search(pattern, text, flags=re.I) for pattern in patterns))

    def _construction_non_taxonomic_definition_grounding(
        self, rows: list[dict[str, Any]], contexts: dict[str, str]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Remove unsupported self-definition relations.

        Args:
            rows: Construction prediction records.
            contexts: Source passages keyed by sample ID.

        Returns:
            Filtered prediction records and removal statistics.
        """
        out = []
        dropped = []
        for row in rows:
            triples = []
            context = contexts.get(str(row['id']), '')
            for tr in row.get('primitive-ontology-triples', []) or []:
                if self._construction_non_taxonomic_valid_triple(tr) and self._construction_non_taxonomic_relation_family(tr[1]) == 'isdefinedby' and (self._construction_non_taxonomic_compact(tr[0]) == self._construction_non_taxonomic_compact(tr[2])) and (not self._construction_non_taxonomic_content_has_label(context, self._construction_non_taxonomic_surface(tr[0]))):
                    dropped.append({'id': row['id'], 'triple': [self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[1]), self._construction_non_taxonomic_surface(tr[2])], 'reason': 'self_isdef_head_absent_from_content'})
                    continue
                if self._construction_non_taxonomic_valid_triple(tr):
                    triples.append(list(tr))
            out.append({'id': row['id'], 'primitive-ontology-triples': triples})
        return (out, {'dropped': len(dropped), 'dropped_examples': dropped[:80]})

    def _construction_non_taxonomic_train_exact_edges(self, train_rows: list[dict[str, Any]], allowed: set[str]) -> list[dict[str, str]]:
        """
        Extract distinct training relation edges from allowed families.

        Args:
            train_rows: Labeled construction records.
            allowed: Relation families to keep.

        Returns:
            Distinct edges with compact labels, surfaces and relation family.
        """
        seen = set()
        out = []
        for row in train_rows:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr):
                    continue
                rel = self._construction_non_taxonomic_relation_family(tr[1])
                if rel not in allowed:
                    continue
                h, t = (self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_compact(tr[2]))
                if not h or not t or h == t:
                    continue
                key = (min(h, t), rel, max(h, t)) if rel in self._construction_symmetric else (h, rel, t)
                if key in seen:
                    continue
                seen.add(key)
                out.append({'head_compact': h, 'tail_compact': t, 'relation': rel, 'head_surface': self._construction_non_taxonomic_surface(tr[0]), 'tail_surface': self._construction_non_taxonomic_surface(tr[2])})
        return out

    def _recover_structural_relations(self, rows: list[dict[str, Any]], train_rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Restore training-supported equivalence and structural edges.

        Args:
            rows: Construction prediction records.
            train_rows: Labeled construction records.

        Returns:
            Prediction records with recovered edges and addition statistics.
        """
        edges = self._construction_non_taxonomic_train_exact_edges(train_rows, {'equivalentclass', 'partof', 'treeview'})
        out = []
        added = []
        for row in rows:
            triples = [list(tr) for tr in row.get('primitive-ontology-triples', []) or [] if self._construction_non_taxonomic_valid_triple(tr)]
            surfaces = self._construction_non_taxonomic_row_surfaces(triples)
            existing = self._construction_non_taxonomic_row_existing(triples)
            for edge in edges:
                h, t, rel = (edge['head_compact'], edge['tail_compact'], edge['relation'])
                if h not in surfaces or t not in surfaces:
                    continue
                triple = [surfaces.get(h, edge['head_surface']), self._construction_relation_canonical[rel], surfaces.get(t, edge['tail_surface'])]
                if self._construction_non_taxonomic_add_triple(triples, existing, triple):
                    added.append({'id': row['id'], 'triple': triple, 'relation': rel})
            out.append({'id': row['id'], 'primitive-ontology-triples': triples})
        return (out, {'added': len(added), 'added_by_relation': dict(Counter((item['relation'] for item in added))), 'added_examples': added[:80]})

    def _construction_non_taxonomic_drop_type_class(self, rows: list[dict[str, Any]], contexts: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Remove unsupported type-to-class annotations.

        Args:
            rows: Construction prediction records.
            contexts: Source passages keyed by sample ID.

        Returns:
            Filtered prediction records and removal statistics.
        """
        out = []
        removed = []
        for row in rows:
            sid = str(row['id'])
            context = contexts.get(sid, '')
            triples = []
            for tr in row.get('primitive-ontology-triples', []) or []:
                if self._construction_non_taxonomic_valid_triple(tr) and self._construction_non_taxonomic_relation_family(tr[1]) == 'type' and (self._construction_non_taxonomic_compact(tr[2]) == 'class'):
                    sent = self._construction_non_taxonomic_same_sentence(context, [self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[2])])
                    hpat = self._construction_non_taxonomic_label_regex(self._construction_non_taxonomic_surface(tr[0]))
                    if not self._construction_non_taxonomic_matches_any_pattern([f'{hpat}[^.]{{0,120}}\\binstance\\s+of\\s+(?:a|an|the\\s+)?class\\b'], sent):
                        removed.append({'id': sid, 'triple': [self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[1]), self._construction_non_taxonomic_surface(tr[2])], 'reason': 'type_class_without_explicit_instance_cue'})
                        continue
                if self._construction_non_taxonomic_valid_triple(tr):
                    triples.append(list(tr))
            out.append({'id': sid, 'primitive-ontology-triples': triples})
        return (out, {'removed': len(removed), 'removed_examples': removed[:80]})

    def _construction_non_taxonomic_train_self_definition_edges(self, train_rows: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
        """
        Collect observed reflexive definition triples from training.

        Args:
            train_rows: Labeled construction records.

        Returns:
            Normalized keys of reflexive definition triples.
        """
        seen = set()
        for row in train_rows:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if self._construction_non_taxonomic_valid_triple(tr):
                    h, r, t = self._construction_non_taxonomic_row_key(tr)
                    if r == 'isdefinedby' and h == t:
                        seen.add((h, r, t))
        return seen

    def _construction_non_taxonomic_taxonomy_incoming(self, triples: list[list[str]]) -> Counter[str]:
        """
        Count incoming hierarchical edges for each ontology entity.

        Args:
            triples: Predicted triples.

        Returns:
            Number of taxonomic children per compact entity label.
        """
        incoming: Counter[str] = Counter()
        for tr in triples:
            if self._construction_non_taxonomic_valid_triple(tr):
                h, r, t = self._construction_non_taxonomic_row_key(tr)
                if r in self._construction_non_taxonomic_ignored_relations and h and t:
                    incoming[t] += 1
        return incoming

    def _definition_shape_drop_reason(self, tr: list[str], incoming: Counter[str], train_self: set[tuple[str, str, str]]) -> str:
        """
        Determine whether a reflexive definition has an invalid shape.

        Args:
            tr: Triple to check.
            incoming: Taxonomic child counts per entity.
            train_self: Reflexive definition keys observed in training.

        Returns:
            Reasons joined by ``+``, or an empty string if the triple is kept.
        """
        h, r, t = self._construction_non_taxonomic_row_key(tr)
        if r != 'isdefinedby' or h != t or (h, r, t) in train_self:
            return ''
        label = self._construction_non_taxonomic_surface(tr[0]).lower()
        reasons = []
        if re.search('\\btype\\b', label):
            reasons.append('train_unseen_self_isdef_label_has_type_token')
        if re.search('\\bformat$', label):
            reasons.append('train_unseen_self_isdef_label_ends_format')
        if len(h) <= 5 and incoming[h] == 0:
            reasons.append('train_unseen_short_self_isdef_without_tax_children')
        return '+'.join(reasons)

    def _construction_non_taxonomic_definition_shape(self, rows: list[dict[str, Any]], train_rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Remove reflexive definitions rejected by shape constraints.

        Args:
            rows: Construction prediction records.
            train_rows: Labeled construction records.

        Returns:
            Filtered prediction records and removal statistics.
        """
        train_self = self._construction_non_taxonomic_train_self_definition_edges(train_rows)
        out = []
        removed = []
        counts: Counter[str] = Counter()
        for row in rows:
            triples = [list(tr) for tr in row.get('primitive-ontology-triples', []) or [] if self._construction_non_taxonomic_valid_triple(tr)]
            incoming = self._construction_non_taxonomic_taxonomy_incoming(triples)
            kept = []
            for tr in triples:
                reason = self._definition_shape_drop_reason(tr, incoming, train_self)
                if reason:
                    removed.append({'id': row['id'], 'triple': [self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[1]), self._construction_non_taxonomic_surface(tr[2])], 'reason': reason})
                    counts[reason] += 1
                else:
                    kept.append(tr)
            out.append({'id': row['id'], 'primitive-ontology-triples': kept})
        return (out, {'train_self_isdef_edges': len(train_self), 'removed': len(removed), 'removed_by_reason': dict(counts), 'removed_examples': removed[:80]})

    def _construction_non_taxonomic_label_whitespace_pattern(self, label: str) -> str:
        """
        Build a whitespace-tolerant regex for an ontology label.

        Args:
            label: Entity label.

        Returns:
            Regular expression allowing any whitespace between words.
        """
        parts = [re.escape(part) for part in re.split('\\s+', self._construction_non_taxonomic_surface(label).lower()) if part]
        return '\\s+'.join(parts)

    def _construction_non_taxonomic_same_sentence_pair(self, context: str, head: str, tail: str) -> str:
        """
        Find a sentence containing both ontology labels.

        Args:
            context: Source passage.
            head: Head label.
            tail: Tail label.

        Returns:
            Matching lowercase sentence, or an empty string.
        """
        h = self._construction_non_taxonomic_label_whitespace_pattern(head)
        t = self._construction_non_taxonomic_label_whitespace_pattern(tail)
        for sent in re.split('(?<=[.!?])\\s+', (context or '').lower()):
            if re.search(f'\\b{h}\\b', sent) and re.search(f'\\b{t}\\b', sent):
                return sent
        return ''

    def _construction_non_taxonomic_disjoint_veto_reason(self, context: str, triple: list[str]) -> str | None:
        """
        Identify contexts that invalidate a disjointness relation.

        Args:
            context: Source passage.
            triple: Disjointness triple.

        Returns:
            Veto reason, or ``None`` if the triple is kept.
        """
        head, rel, tail = triple
        if self._construction_non_taxonomic_relation_family(rel) != 'disjointwith':
            return None
        if re.search('\\bor\\b', str(head).lower()) or re.search('\\bor\\b', str(tail).lower()):
            return 'union_or_label'
        text = (context or '').lower()
        h = self._construction_non_taxonomic_label_whitespace_pattern(head)
        t = self._construction_non_taxonomic_label_whitespace_pattern(tail)
        if 'identifier' in text or re.search('\\b[a-z0-9]{2,}-[a-z0-9-]{2,}\\b', text):
            instance_pat = '\\b(instance|instances|specific instance)\\s+of\\b'
            has_head_instance = re.search(f'{instance_pat}[^.]*\\b{h}\\b', text) or re.search(f'\\b{h}\\b[^.]*{instance_pat}', text)
            has_tail_instance = re.search(f'{instance_pat}[^.]*\\b{t}\\b', text) or re.search(f'\\b{t}\\b[^.]*{instance_pat}', text)
            class_level_contrast = re.search('\\b(distinct|separate|mutually exclusive|non-overlapping|in contrast)\\b', text)
            if has_head_instance and has_tail_instance and (not class_level_contrast):
                return 'instance_identifier_context'
        sent = self._construction_non_taxonomic_same_sentence_pair(context, head, tail)
        if sent:
            gradation = re.search('\\b(coarser|finer|mixture|mixtures|mixed|balance|saturated|texture|transform)\\b', sent)
            non_overlap = re.search('\\b(disjoint|mutually exclusive|non-overlapping|incompatible|distinct categor)\\b', sent)
            if gradation and (not non_overlap):
                return 'material_gradation_or_mixture_context'
            weak_list = re.search('\\ball recognized as\\b.*\\b(forms|types|kinds)\\s+of\\b', sent)
            pair_specific = re.search('\\b(captur|denot|serv|represent|larger-scale|more specific|localization|designed to|required to|variant|function)\\b', sent)
            if weak_list and (not pair_specific):
                return 'weak_all_forms_sibling_list'
        return None

    def _construction_non_taxonomic_train_disjoint_edges(self, train_rows: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, str]]]:
        """
        Index labeled disjointness edges by entity pair.

        Args:
            train_rows: Labeled construction records.

        Returns:
            Disjointness edges keyed by sorted compact entity pair.
        """
        by_endpoint: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
        seen = set()
        for row in train_rows:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr) or self._construction_non_taxonomic_relation_family(tr[1]) != 'disjointwith':
                    continue
                h, t = (self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_compact(tr[2]))
                if not h or not t or h == t:
                    continue
                edge_key = (h, 'disjointwith', t)
                if edge_key in seen:
                    continue
                seen.add(edge_key)
                by_endpoint[tuple(sorted((h, t)))].append({'head_compact': h, 'tail_compact': t, 'head_surface': self._construction_non_taxonomic_surface(tr[0]), 'tail_surface': self._construction_non_taxonomic_surface(tr[2])})
        return by_endpoint

    def _construction_non_taxonomic_train_seen_disjoint(self, rows: list[dict[str, Any]], train_rows: list[dict[str, Any]], contexts: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """
        Recover eligible train-seen disjointness relations.

        Args:
            rows: Construction prediction records.
            train_rows: Labeled construction records.
            contexts: Source passages keyed by sample ID.

        Returns:
            Prediction records with recovered disjointness edges and recovery statistics.
        """
        edges_by_endpoint = self._construction_non_taxonomic_train_disjoint_edges(train_rows)
        out = []
        added = []
        vetoed = []
        skipped_existing = 0
        for row in rows:
            sid = str(row['id'])
            triples = [list(tr) for tr in row.get('primitive-ontology-triples', []) or [] if self._construction_non_taxonomic_valid_triple(tr)]
            surfaces = self._construction_non_taxonomic_row_surfaces(triples)
            existing = self._construction_non_taxonomic_row_existing(triples)
            node_keys = set(surfaces)
            for endpoint_key, edge_items in edges_by_endpoint.items():
                if not set(endpoint_key).issubset(node_keys):
                    continue
                for edge in edge_items:
                    h, t = (edge['head_compact'], edge['tail_compact'])
                    if h not in node_keys or t not in node_keys:
                        continue
                    key = (h, 'disjointwith', t)
                    if key in existing:
                        skipped_existing += 1
                        continue
                    triple = [surfaces.get(h, edge['head_surface']), 'disjoint with', surfaces.get(t, edge['tail_surface'])]
                    reason = self._construction_non_taxonomic_disjoint_veto_reason(contexts.get(sid, ''), triple)
                    if reason:
                        vetoed.append({'id': sid, 'triple': triple, 'reason': reason})
                        continue
                    if self._construction_non_taxonomic_add_triple(triples, existing, triple):
                        added.append({'id': sid, 'triple': triple, 'relation': 'disjointwith'})
            out.append({'id': sid, 'primitive-ontology-triples': triples})
        return (out, {'train_endpoint_buckets': len(edges_by_endpoint), 'added': len(added), 'vetoed': len(vetoed), 'skipped_existing': skipped_existing, 'vetoed_by_reason': dict(Counter((item['reason'] for item in vetoed))), 'added_examples': added[:80], 'vetoed_examples': vetoed[:80]})

    def _construction_non_taxonomic_common_prefix_length(self, a: str, b: str) -> int:
        """
        Count matching characters at the start of two strings.

        Args:
            a: First string.
            b: Second string.

        Returns:
            Length of the common prefix.
        """
        n = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            n += 1
        return n

    def _construction_non_taxonomic_common_suffix_length(self, a: str, b: str) -> int:
        """
        Count matching characters at the end of two strings.

        Args:
            a: First string.
            b: Second string.

        Returns:
            Length of the common suffix.
        """
        n = 0
        for ca, cb in zip(reversed(a), reversed(b)):
            if ca != cb:
                break
            n += 1
        return n

    def _construction_non_taxonomic_is_simple_ing_variant(self, a: str, b: str) -> bool:
        """
        Detect simple verb and gerund variants.

        Args:
            a: First label.
            b: Second label.

        Returns:
            ``True`` if one label is the ``-ing`` form of the other.
        """
        ca, cb = (self._construction_non_taxonomic_compact(a), self._construction_non_taxonomic_compact(b))
        if not ca or not cb or ca == cb:
            return False
        for stem, form in ((ca, cb), (cb, ca)):
            if len(stem) < 3:
                continue
            if form == stem + 'ing':
                return True
            if form == stem + stem[-1] + 'ing':
                return True
            if stem.endswith('e') and form == stem[:-1] + 'ing':
                return True
        return False

    def _construction_non_taxonomic_close_modifier_variant(self, a: str, b: str) -> bool:
        """
        Detect closely related entity modifiers.

        Args:
            a: First label.
            b: Second label.

        Returns:
            ``True`` if the labels differ only by a close modifier.
        """
        aw, bw = (self._construction_non_taxonomic_tokenize_words(a), self._construction_non_taxonomic_tokenize_words(b))
        if len(aw) == len(bw) and len(aw) >= 2:
            diffs = [(x, y) for x, y in zip(aw, bw) if x != y]
            if len(diffs) == 1:
                x, y = diffs[0]
                if self._construction_non_taxonomic_common_prefix_length(x, y) >= 5:
                    return True
                suffix = self._construction_non_taxonomic_common_suffix_length(x, y)
                if suffix >= 5 and suffix < min(len(x), len(y)):
                    return True
        return False

    def _construction_non_taxonomic_lexical_alias_shape(self, a: str, b: str) -> bool:
        """
        Recognize lexical shapes compatible with equivalence.

        Args:
            a: First label.
            b: Second label.

        Returns:
            ``True`` if the labels look like lexical aliases.
        """
        ca, cb = (self._construction_non_taxonomic_compact(a), self._construction_non_taxonomic_compact(b))
        if not ca or not cb:
            return False
        if ca == cb or self._construction_non_taxonomic_is_simple_ing_variant(a, b) or self._construction_non_taxonomic_close_modifier_variant(a, b):
            return True
        aw, bw = (self._construction_non_taxonomic_tokenize_words(a), self._construction_non_taxonomic_tokenize_words(b))
        if len(aw) >= 2 and len(bw) >= 2 and (aw[0] == bw[0]) and (len(aw[0]) >= 5):
            return True
        return False

    def _construction_non_taxonomic_same_head_subtype_modifier(self, a: str, b: str) -> bool:
        """
        Check whether phrases differ in a related modifier.

        Args:
            a: First label.
            b: Second label.

        Returns:
            ``True`` if the labels share a head word but differ in a modifier.
        """
        aw, bw = (self._construction_non_taxonomic_tokenize_words(a), self._construction_non_taxonomic_tokenize_words(b))
        if len(aw) != 2 or len(bw) != 2 or aw[1] != bw[1] or (aw[0] == bw[0]):
            return False
        x, y = (aw[0], bw[0])
        return x.endswith(y) and len(x) > len(y) + 1 or (y.endswith(x) and len(y) > len(x) + 1)

    def _construction_non_taxonomic_shape_reason_drop(self, cand: dict[str, Any], reason: str) -> bool:
        """
        Check whether a model judgment justifies removing equivalence.

        Args:
            cand: Equivalence candidate with head and tail.
            reason: Judge's reason for dropping it.

        Returns:
            ``True`` if the equivalence should be removed.
        """
        head, tail = (str(cand.get('head', '')), str(cand.get('tail', '')))
        text = reason.lower()
        if self._construction_non_taxonomic_is_simple_ing_variant(head, tail):
            return False
        if re.search('\\badjective/state\\b|adjective describing a state|noun concept.*adjective', text):
            return True
        if re.search('verb/action|process/action|uses .* as a verb|verb.*distinct concept', text):
            return True
        if re.search('separate chemical reaction pathways|separate processes', text) and (not self._construction_non_taxonomic_lexical_alias_shape(head, tail)):
            return True
        if self._construction_non_taxonomic_same_head_subtype_modifier(head, tail) and re.search('differ|specific interactions|consequences', text):
            return True
        return False

    def _construction_non_taxonomic_equivalence_same_sentence(self, context: str, head: str, tail: str) -> list[str]:
        """
        Collect sentences supporting a proposed equivalence.

        Args:
            context: Source passage.
            head: Head label.
            tail: Tail label.

        Returns:
            Up to three sentences mentioning both labels.
        """
        text = re.sub('\\s+', ' ', context or '').strip()
        hpat = self._construction_non_taxonomic_label_regex(head)
        tpat = self._construction_non_taxonomic_label_regex(tail)
        out = []
        for sent in re.split('(?<=[.!?])\\s+', text):
            if re.search(hpat, sent, flags=re.I) and re.search(tpat, sent, flags=re.I):
                out.append(sent[:500])
        return out[:3]

    def _construction_non_taxonomic_build_equivalence_prune_documents(self, rows: list[dict[str, Any]], contexts: dict[str, str]) -> list[dict[str, Any]]:
        """
        Build equivalence candidates and graph evidence for judging.

        Args:
            rows: Construction prediction records.
            contexts: Source passages keyed by sample ID.

        Returns:
            Judge documents with context and numbered equivalence candidates.
        """
        docs = []
        for row in rows:
            sid = str(row['id'])
            triples = [list(tr) for tr in row.get('primitive-ontology-triples', []) or [] if self._construction_non_taxonomic_valid_triple(tr)]
            tax_parent: dict[str, list[str]] = defaultdict(list)
            tax_child: dict[str, list[str]] = defaultdict(list)
            for tr in triples:
                h, r, t = self._construction_non_taxonomic_row_key(tr)
                if r in self._construction_non_taxonomic_ignored_relations:
                    tax_parent[h].append(self._construction_non_taxonomic_surface(tr[2]))
                    tax_child[t].append(self._construction_non_taxonomic_surface(tr[0]))
            candidates = []
            seen_pairs = set()
            for tr in triples:
                h, r, t = self._construction_non_taxonomic_row_key(tr)
                if r != 'equivalentclass' or h == t:
                    continue
                pair = tuple(sorted((h, t)))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                candidates.append({'candidate_id': len(candidates), 'head': self._construction_non_taxonomic_surface(tr[0]), 'tail': self._construction_non_taxonomic_surface(tr[2]),
                                   'same_sentence': self._construction_non_taxonomic_equivalence_same_sentence(contexts.get(sid, ''), self._construction_non_taxonomic_surface(tr[0]), self._construction_non_taxonomic_surface(tr[2])),
                                   'head_parents': tax_parent.get(h, [])[:5], 'tail_parents': tax_parent.get(t, [])[:5], 'head_children': tax_child.get(h, [])[:5], 'tail_children': tax_child.get(t, [])[:5]})
            if candidates:
                docs.append({'id': sid, 'context': contexts.get(sid, ''), 'candidates': candidates})
        return docs

    def _construction_non_taxonomic_tokenize_words(self, value: str) -> list[str]:
        """
        Tokenize a string into lowercase ontology words.

        Args:
            value: Text to tokenize.

        Returns:
            Lowercase word tokens.
        """
        return re.findall('[A-Za-z0-9]+', str(value or '').lower())

    def _construction_non_taxonomic_train_edges_for_judge(self, train_rows: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
        """
        Collect training-supported relations for verification.

        Args:
            train_rows: Labeled construction records.

        Returns:
            Distinct compact head, relation family and compact tail edges.
        """
        seen = set()
        out = []
        for row in train_rows:
            for tr in row.get('primitive-ontology-triples', []) or []:
                if not self._construction_non_taxonomic_valid_triple(tr):
                    continue
                family = self._construction_non_taxonomic_relation_family(tr[1])
                if family in self._construction_non_taxonomic_ignored_relations or family not in self._construction_relation_canonical:
                    continue
                h, t = (self._construction_non_taxonomic_compact(tr[0]), self._construction_non_taxonomic_compact(tr[2]))
                if not h or not t:
                    continue
                key = (min(h, t), family, max(h, t)) if family in self._construction_symmetric else (h, family, t)
                if key in seen:
                    continue
                seen.add(key)
                out.append(key)
        return out

    def _construction_non_taxonomic_build_train_candidate_documents(self, rows: list[dict[str, Any]], test_rows: list[dict[str, Any]], train_edges: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        """
        Assemble passage-specific train-seen relation candidates.

        Args:
            rows: Construction prediction records.
            test_rows: Records with sample IDs and source contexts.
            train_edges: Training-supported edges from ``_construction_non_taxonomic_train_edges_for_judge``.

        Returns:
            Judge documents with context and numbered relation candidates.
        """
        contexts = {str(row['id']): str(row.get('context', '')) for row in test_rows}
        docs = []
        for idx, row in enumerate(rows):
            surfaces = self._construction_non_taxonomic_row_surfaces(row.get('primitive-ontology-triples', []) or [])
            candidates = []
            seen = set()
            for h, family, t in train_edges:
                if h not in surfaces or t not in surfaces:
                    continue
                key = (h, family, t)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({'candidate_id': len(candidates), 'head': surfaces[h], 'relation': self._construction_relation_canonical[family], 'tail': surfaces[t], 'family': family})
            if candidates:
                docs.append({'idx': idx, 'id': str(row['id']), 'context': contexts.get(str(row['id']), ''), 'candidates': candidates})
        return docs

    def _expansion_non_taxonomic_compact(self, value: Any) -> str:
        """
        Create a compact comparison key for an ontology label.

        Args:
            value: Label to normalize.

        Returns:
            Lowercase key containing only letters and digits.
        """
        return re.sub('[\\W_]+', '', str(value or '').lower(), flags=re.UNICODE)

    def _expansion_non_taxonomic_normalize_words(self, value: Any) -> str:
        """
        Normalize casing, underscores, and whitespace in a label.

        Args:
            value: Label to normalize.

        Returns:
            Lowercase label with single spaces.
        """
        return re.sub('\\s+', ' ', str(value or '').strip().lower().replace('_', ' ')).strip()

    def _expansion_non_taxonomic_normalize_relation(self, value: Any) -> str:
        """
        Canonicalize an ontology relation using training labels.

        Args:
            value: Relation label.

        Returns:
            Canonical relation surface, or the stripped label.
        """
        key = self._expansion_non_taxonomic_compact(value)
        return self._expansion_relation_surfaces.get(key, str(value or '').strip())

    def _expansion_non_taxonomic_relation_kind(self, value: Any) -> str:
        """
        Distinguish taxonomic from non-taxonomic relations.

        Args:
            value: Relation label.

        Returns:
            ``"tax"`` or ``"non-tax"``.
        """
        rel = self._expansion_non_taxonomic_normalize_relation(value)
        if self._expansion_non_taxonomic_compact(rel) in self._expansion_taxonomy_relations:
            return 'tax'
        return 'non-tax'

    def _expansion_non_taxonomic_valid_triples(self, rows: Any) -> list[list[str]]:
        """
        Filter invalid or incomplete ontology triples.

        Args:
            rows: Candidate triples.

        Returns:
            Three-element triples of non-empty stripped strings.
        """
        out: list[list[str]] = []
        for row in rows or []:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                continue
            head, rel, tail = (str(x).strip() for x in row)
            if head and rel and tail:
                out.append([head, rel, tail])
        return out

    def _expansion_non_taxonomic_type_surfaces(self, item: dict[str, Any]) -> dict[str, str]:
        """
        Map normalized ontology types to their original labels.

        Args:
            item: Expansion record.

        Returns:
            Type surfaces keyed by compact label.
        """
        out: dict[str, str] = {}
        for value in item.get('types', []) or []:
            surface = str(value).strip()
            key = self._expansion_non_taxonomic_compact(surface)
            if surface and key and (key not in out):
                out[key] = surface
        return out

    def _expansion_non_taxonomic_term_type_surfaces(self, item: dict[str, Any]) -> dict[str, str]:
        """
        Map normalized terms and types to their original labels.

        Args:
            item: Expansion record.

        Returns:
            Term and type surfaces keyed by compact label.
        """
        out = self._expansion_non_taxonomic_type_surfaces(item)
        for value in item.get('terms', []) or []:
            surface = str(value).strip()
            key = self._expansion_non_taxonomic_compact(surface)
            if surface and key and (key not in out):
                out[key] = surface
        return out

    def _expansion_non_taxonomic_initial_keys(self, item: dict[str, Any]) -> set[tuple[str, str, str]]:
        """
        Collect normalized triples from the initial ontology.

        Args:
            item: Expansion record.

        Returns:
            Normalized keys of the initial triples.
        """
        out: set[tuple[str, str, str]] = set()
        for head, rel, tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, [])):
            out.add((self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_normalize_relation(rel), self._expansion_non_taxonomic_compact(tail)))
        return out

    def _expansion_non_taxonomic_initial_taxonomy_edges(self, item: dict[str, Any]) -> list[tuple[str, str, str, str]]:
        """
        Extract initial taxonomy edges with original label surfaces.

        Args:
            item: Expansion record.

        Returns:
            Compact child, compact parent, child surface and parent surface per edge.
        """
        edges: list[tuple[str, str, str, str]] = []
        for head, rel, tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, [])):
            if self._expansion_non_taxonomic_compact(rel) in {'isa', 'subclassof'}:
                edges.append((self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_compact(tail), head, tail))
        return edges

    def _expansion_non_taxonomic_initial_definition_self_loop_seeds(self, item: dict[str, Any]) -> list[str]:
        """
        Collect reflexive definition labels from the initial ontology.

        Args:
            item: Expansion record.

        Returns:
            Normalized labels of initial reflexive definitions.
        """
        seeds: list[str] = []
        for head, rel, tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, [])):
            if self._expansion_non_taxonomic_normalize_relation(rel) == 'is defined by' and self._expansion_non_taxonomic_compact(head) == self._expansion_non_taxonomic_compact(tail):
                seeds.append(self._expansion_non_taxonomic_normalize_words(head))
        return seeds

    def _expansion_non_taxonomic_initial_points_to_type(self, item: dict[str, Any], target_key: str) -> bool:
        """
        Check whether initial triples point to a given ontology type.

        Args:
            item: Expansion record.
            target_key: Compact type label.

        Returns:
            ``True`` if an initial taxonomic triple from another entity has the type as its tail.
        """
        for head, rel, tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_initial_triples_key, [])):
            if self._expansion_non_taxonomic_compact(tail) != target_key or self._expansion_non_taxonomic_compact(head) == target_key:
                continue
            if self._expansion_non_taxonomic_compact(rel) in {'isa', 'subclassof', 'instanceof'}:
                return True
        return False

    def _expansion_non_taxonomic_token_list(self, value: str) -> list[str]:
        """
        Split a normalized entity label into lexical tokens.

        Args:
            value: Entity label.

        Returns:
            Lowercase tokens.
        """
        return [tok for tok in re.split('[^a-z0-9]+', self._expansion_non_taxonomic_normalize_words(value)) if tok]

    def _expansion_non_taxonomic_last_token(self, value: str) -> str:
        """
        Return the final normalized token of an ontology label.

        Args:
            value: Entity label.

        Returns:
            Last token, or an empty string.
        """
        toks = self._expansion_non_taxonomic_token_list(value)
        return toks[-1] if toks else ''

    def _expansion_non_taxonomic_token_set(self, value: str) -> set[str]:
        """
        Return the unique lexical tokens in an ontology label.

        Args:
            value: Entity label.

        Returns:
            Set of lowercase tokens.
        """
        return set(self._expansion_non_taxonomic_token_list(value))

    def _expansion_non_taxonomic_token_subset(self, left: str, right: str) -> bool:
        """
        Check whether one label token set contains the other.

        Args:
            left: First label.
            right: Second label.

        Returns:
            ``True`` if either token set contains the other.
        """
        left_tokens = self._expansion_non_taxonomic_token_set(left)
        right_tokens = self._expansion_non_taxonomic_token_set(right)
        if not left_tokens or not right_tokens:
            return False
        return left_tokens <= right_tokens or right_tokens <= left_tokens

    def _expansion_non_taxonomic_is_regulation_of(self, head: str, tail: str) -> bool:
        """
        Recognize the regulation-of lexical pattern.

        Args:
            head: Head label.
            tail: Tail label.

        Returns:
            ``True`` if the head names a regulation of the tail.
        """
        head_text = self._expansion_non_taxonomic_normalize_words(head)
        prefix = 'regulation of '
        return head_text.startswith(prefix) and head_text[len(prefix):] == self._expansion_non_taxonomic_normalize_words(tail)

    def _expansion_non_taxonomic_is_compositional_has_part(self, head: str, tail: str) -> bool:
        """
        Recognize the compositional part relation.

        Args:
            head: Head label.
            tail: Tail label.

        Returns:
            ``True`` if the tail's words all appear in the longer head label.
        """
        head_tokens = self._expansion_non_taxonomic_token_list(head)
        tail_tokens = self._expansion_non_taxonomic_token_list(tail)
        if len(tail_tokens) < 2 or len(head_tokens) <= len(tail_tokens):
            return False
        return set(tail_tokens) <= set(head_tokens)

    def _expansion_non_taxonomic_structural_relation_supported(self, head: str, rel: str, tail: str) -> bool:
        """
        Validate non-taxonomic relations using structural rules.

        Args:
            head: Head label.
            rel: Relation label.
            tail: Tail label.

        Returns:
            ``True`` if the relation is supported by the labels' structure.
        """
        if self._expansion_non_taxonomic_is_self_loop(head, tail):
            return False
        if rel == 'regulates':
            return self._expansion_non_taxonomic_is_regulation_of(head, tail)
        if rel == 'has part':
            return self._expansion_non_taxonomic_is_compositional_has_part(head, tail)
        if rel == 'equivalent class':
            return self._expansion_non_taxonomic_token_subset(head, tail)
        return False

    def _expansion_non_taxonomic_surface_similarity(self, left: str, right: str) -> float:
        """
        Compute fuzzy similarity between two ontology labels.

        Args:
            left: First label.
            right: Second label.

        Returns:
            Similarity score from 0 to 100.
        """
        return float(fuzz.ratio(self._expansion_non_taxonomic_normalize_words(left), self._expansion_non_taxonomic_normalize_words(right)))

    def _expansion_non_taxonomic_is_self_loop(self, head: str, tail: str) -> bool:
        """
        Check whether a relation connects an entity to itself.

        Args:
            head: Head label.
            tail: Tail label.

        Returns:
            ``True`` if both labels normalize to the same key.
        """
        return self._expansion_non_taxonomic_compact(head) == self._expansion_non_taxonomic_compact(tail)

    def _build_expansion_fuzzy_profile(self, train_items: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Index fuzzy non-taxonomic patterns from labeled records.

        Args:
            train_items: Labeled expansion records.

        Returns:
            Training pairs by relation, exact triple keys, reflexive labels and the triple count.
        """
        by_relation: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        exact_keys: set[tuple[str, str, str]] = set()
        self_loop_labels: dict[str, set[str]] = defaultdict(set)
        seen: set[tuple[str, str, str]] = set()
        for item in train_items:
            for head, rel, tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_extension_triples_key, [])):
                rel_surface = self._expansion_non_taxonomic_normalize_relation(rel)
                if self._expansion_non_taxonomic_relation_kind(rel) != 'non-tax' or rel_surface not in self._expansion_fuzzy_relations:
                    continue
                key = (self._expansion_non_taxonomic_compact(head), rel_surface, self._expansion_non_taxonomic_compact(tail))
                if key in seen:
                    continue
                seen.add(key)
                exact_keys.add(key)
                by_relation[rel_surface].append((self._expansion_non_taxonomic_normalize_words(head), self._expansion_non_taxonomic_normalize_words(tail), self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_compact(tail)))
                if self._expansion_non_taxonomic_compact(head) == self._expansion_non_taxonomic_compact(tail):
                    self_loop_labels[rel_surface].add(self._expansion_non_taxonomic_compact(head))
        return {'by_relation': dict(by_relation), 'exact_keys': exact_keys, 'self_loop_labels': dict(self_loop_labels), 'non_tax_train_triples': len(seen)}

    def _expansion_non_taxonomic_parent_has_child(self, parent_key: str, tax_edges: list[tuple[str, str, str, str]]) -> bool:
        """
        Check whether a taxonomy parent has an observed child.

        Args:
            parent_key: Compact parent label.
            tax_edges: Initial taxonomy edges.

        Returns:
            ``True`` if the parent has a child.
        """
        return any((tail == parent_key for _head, tail, _head_surface, _tail_surface in tax_edges))

    def _expansion_non_taxonomic_add_candidate(self, rows: list[dict[str, Any]], item: dict[str, Any], head: str, rel: str, tail: str, rule: str, detail: str) -> None:
        """
        Append a training-supported relation candidate.

        Args:
            rows: Candidates to extend in place.
            item: Expansion record.
            head: Head label.
            rel: Relation label.
            tail: Tail label.
            rule: Name of the rule that proposed the candidate.
            detail: Short explanation of the rule.
        """
        key = (self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_normalize_relation(rel), self._expansion_non_taxonomic_compact(tail))
        if key in self._expansion_non_taxonomic_initial_keys(item):
            return
        rows.append({'triple': [head, rel, tail], 'rule': rule, 'detail': detail})

    def _expansion_non_taxonomic_build_relation_tables(self, train_items: list[dict[str, Any]]) -> None:
        """
        Build canonical non-taxonomic relation labels.

        Args:
            train_items: Labeled expansion records.
        """
        surface_freq: dict[str, Counter] = defaultdict(Counter)
        for item in train_items:
            for _head, rel, _tail in self._expansion_non_taxonomic_valid_triples(item.get(self._expansion_postprocess_extension_triples_key, [])):
                key = self._expansion_non_taxonomic_compact(rel)
                if not key or key in self._expansion_taxonomy_relations:
                    continue
                surface_freq[key][str(rel).strip()] += 1
        self._expansion_relation_surfaces.clear()
        self._expansion_fuzzy_relations.clear()
        for key, freqs in surface_freq.items():
            surface = freqs.most_common(1)[0][0]
            self._expansion_relation_surfaces[key] = surface
            self._expansion_fuzzy_relations.add(surface)

    def _expansion_non_taxonomic_self_loop_candidates(self, item: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, str]]:
        """
        Collect eligible reflexive non-taxonomic candidates.

        Args:
            item: Expansion record.
            profile: Fitted non-taxonomic profile.

        Returns:
            Candidates with key, surface and relation.
        """
        type_only = self._expansion_non_taxonomic_type_surfaces(item)
        tax_edges = self._expansion_non_taxonomic_initial_taxonomy_edges(item)
        initial = self._expansion_non_taxonomic_initial_keys(item)
        self_loop_labels = profile.get('self_loop_labels', {})
        out: list[dict[str, str]] = []
        # Only previously observed reflexive labels with local ontology evidence qualify.
        for rel in self.expansion_self_loop_relations:
            labels = self_loop_labels.get(rel, set())
            for key, surface in type_only.items():
                if key not in labels or (key, rel, key) in initial:
                    continue
                if not (self._expansion_non_taxonomic_parent_has_child(key, tax_edges) or self._expansion_non_taxonomic_initial_points_to_type(item, key)):
                    continue
                out.append({'key': key, 'surface': surface, 'relation': rel})
        return out

    def _build_expansion_non_taxonomic_candidates(self, item: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, str]]:
        """
        Select non-taxonomic candidates requiring model verification.

        Args:
            item: Expansion record.
            profile: Fitted non-taxonomic profile.

        Returns:
            Candidates with head, relation and tail.
        """
        surfaces = self._expansion_non_taxonomic_term_type_surfaces(item)
        exact_keys: set[tuple[str, str, str]] = profile.get('exact_keys', set())
        nodes = list(surfaces.items())
        init = self._expansion_non_taxonomic_initial_keys(item)
        out: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for head_key, head_surface in nodes:
            for tail_key, tail_surface in nodes:
                if head_key == tail_key:
                    continue
                for rel in self._expansion_fuzzy_relations:
                    if (head_key, rel, tail_key) not in exact_keys:
                        continue
                    if self._expansion_non_taxonomic_structural_relation_supported(head_surface, rel, tail_surface):
                        continue
                    key = (head_key, rel, tail_key)
                    if key in init or key in seen:
                        continue
                    seen.add(key)
                    out.append({'head': head_surface, 'relation': rel, 'tail': tail_surface})
        return out

    def _add_training_fuzzy_candidates(self, rows: list[dict[str, Any]], item: dict[str, Any], surfaces: dict[str, str], train_profile: dict[str, Any], threshold: float, mode: str) -> None:
        """
        Add normalized training-relation candidates under a chosen mode.

        Args:
            rows: Candidates to extend in place.
            item: Expansion record.
            surfaces: Term and type surfaces keyed by compact label.
            train_profile: Fitted non-taxonomic profile.
            threshold: Minimum fuzzy similarity for raw self-loop candidates.
            mode: Training candidate mode.
        """
        if mode == 'off':
            return
        by_relation: dict[str, list[tuple[str, str, str, str]]] = train_profile.get('by_relation', {})
        exact_keys: set[tuple[str, str, str]] = train_profile.get('exact_keys', set())
        nodes = list(surfaces.items())
        for head_key, head_surface in nodes:
            for tail_key, tail_surface in nodes:
                for rel_surface in self._expansion_fuzzy_relations:
                    if (head_key, rel_surface, tail_key) not in exact_keys:
                        continue
                    if mode == 'nonself' and head_key == tail_key:
                        continue
                    if mode == 'guarded' and (not self._expansion_non_taxonomic_structural_relation_supported(head_surface, rel_surface, tail_surface)):
                        continue
                    rule = 'train_exact_normalized_non_tax' if mode == 'raw' else f'train_exact_{mode}_non_tax'
                    self._expansion_non_taxonomic_add_candidate(rows, item, head_surface, rel_surface, tail_surface, rule, f'{mode} exact normalized train non-tax triple')
        if mode != 'raw':
            return
        for rel_surface in {'is defined by', 'exact match'}:
            train_pairs = by_relation.get(rel_surface, [])
            self_train = [(head, head_key) for head, tail, head_key, tail_key in train_pairs if head_key == tail_key]
            for node_key, node_surface in nodes:
                best = 0.0
                best_train = ''
                for train_label, _train_key in self_train:
                    score = self._expansion_non_taxonomic_surface_similarity(node_surface, train_label)
                    if score > best:
                        best = score
                        best_train = train_label
                if best >= threshold:
                    self._expansion_non_taxonomic_add_candidate(rows, item, node_surface, rel_surface, node_surface, 'train_fuzzy_self_loop_0.90', f'best_train={best_train} score={best:.1f}')

    def _expansion_non_taxonomic_predict_item(self, item: dict[str, Any], train_profile: dict[str, Any], fuzzy_threshold: float = 90.0, use_train_fuzzy: bool = True, train_fuzzy_mode: str = 'guarded') -> tuple[list[list[str]], dict[str, Any]]:
        """
        Apply source-derived non-taxonomic relation rules to an item.

        Args:
            item: Expansion record.
            train_profile: Fitted non-taxonomic profile.
            fuzzy_threshold: Minimum fuzzy similarity for raw self-loop candidates.
            use_train_fuzzy: Whether to add training-relation candidates.
            train_fuzzy_mode: Training candidate mode.

        Returns:
            Accepted triples and an audit of the applied rules.

        Raises:
            ValueError: If ``train_fuzzy_mode`` is unknown.
        """
        if not use_train_fuzzy:
            train_fuzzy_mode = 'off'
        if train_fuzzy_mode not in self._expansion_train_fuzzy_modes:
            raise ValueError(f'unknown train_fuzzy_mode={train_fuzzy_mode!r}')
        surfaces = self._expansion_non_taxonomic_term_type_surfaces(item)
        type_only = self._expansion_non_taxonomic_type_surfaces(item)
        tax_edges = self._expansion_non_taxonomic_initial_taxonomy_edges(item)
        seeds = self._expansion_non_taxonomic_initial_definition_self_loop_seeds(item)
        rows: list[dict[str, Any]] = []
        self._add_training_fuzzy_candidates(rows, item, surfaces, train_profile, fuzzy_threshold, train_fuzzy_mode)
        seen: set[tuple[str, str, str]] = set()
        triples: list[list[str]] = []
        rule_counts = Counter()
        relation_counts = Counter()
        for row in rows:
            head, rel, tail = row['triple']
            if self._expansion_non_taxonomic_compact(head) == self._expansion_non_taxonomic_compact(tail):
                continue
            key = (self._expansion_non_taxonomic_compact(head), self._expansion_non_taxonomic_normalize_relation(rel), self._expansion_non_taxonomic_compact(tail))
            if key in seen:
                continue
            if key[0] not in surfaces or key[2] not in surfaces:
                continue
            seen.add(key)
            triples.append([surfaces[key[0]], rel, surfaces[key[2]]])
            rule_counts[row['rule']] += 1
            relation_counts[rel] += 1
        triples.sort(key=lambda x: (x[1], x[0].lower(), x[2].lower()))
        audit = {'candidate_rows_before_dedup': len(rows), 'predicted_non_self_loop_triples': len(triples), 'rules': dict(sorted(rule_counts.items())), 'relations': dict(sorted(relation_counts.items())),
                 'initial_isdef_self_loop_seeds': seeds, 'train_fuzzy_mode': train_fuzzy_mode, 'fuzzy_threshold': fuzzy_threshold}
        return (triples, audit)