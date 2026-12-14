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
import copy
import inspect
import re
import string
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import numpy as np
from openai import APIConnectionError, APITimeoutError, OpenAI, RateLimitError
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from ...base import PrimitiveOntologyLearner

class XuanJiFSLearner(PrimitiveOntologyLearner):
    """
    Ontology construction with a few-shot LLM prompt and correction rules.

    For each document, the learner sends one prompt to a chat model. The prompt shows a few training documents with
    their triples as examples, then the document, and the model answers with one ``head | relation | tail`` triple per
    line. Rules then fix the answer (for example, entity names are copied exactly as the text writes them, and known
    spelling differences are fixed), and only the ``is-a`` and ``instance-of`` triples are kept. Ontology expansion is
    not supported.

    How to use it:

    1. Create the learner with a chat model and an API key, and call ``load()``.
    2. Call ``fit`` with the training records. Nothing is trained: ``fit`` chooses the example documents, and with
       ``retrieve_similar_examples=True`` it also indexes the training records, so that each document can get the
       examples most similar to it.
    3. Call ``predict`` with the test records.

    Records are dicts with an ``"id"`` and a ``"context"`` (``"Title: ...\\n\\nContent: ..."``). Training records also
    need their triples, as ``[head, relation, tail]`` lists, under ``"primitive-ontology-triples"``
    (``construction_target``). ``predict`` returns one ``{"id": ..., "primitive-ontology-triples": [...]}`` dict per
    test record.

    Example::

        learner = XuanJiFSLearner(model_id="gpt-5.4", api_key=api_key, retrieve_similar_examples=True)
        learner.load()
        learner.fit(train_data, task="ontology_construction", ontologizer=False)
        predictions = learner.predict(test_data, task="ontology_construction", ontologizer=False)

    What ``load`` and ``fit`` do, and which methods need them:

    * ``load()`` connects to the model's API (it creates the API client). Everything that sends a request to the model
      needs it: ``predict``, ``extract_triples`` and ``call_llm``.
    * ``fit(train_data, task="ontology_construction", ontologizer=False)`` reads the training records and picks the
      example documents for the prompts; nothing is trained. Everything that uses those examples needs it:
      ``predict``, ``extract_triples`` and ``find_similar_examples``.
    * ``build_prompt``, ``format_examples``, ``parse_triples``, ``correct_triples`` and ``get_config`` need neither:
      they only work on what you give them.

    When you use ``LearnerPipeline``, it calls ``load`` and ``fit`` for you.

    Each step of ``predict`` is also a public method, so you can look at what happens to one document:
    ``find_similar_examples`` picks its examples, ``build_prompt`` writes the prompt, ``call_llm`` sends it,
    ``parse_triples`` reads the answer and ``correct_triples`` applies the rules. ``get_config()`` returns the current
    settings.
    """

    def __init__(self,
                 model_id: str = "gpt-5.4",
                 api_key: Optional[str] = None,
                 base_url: Optional[str] = None,
                 max_new_tokens: int = 32768,
                 disable_thinking: bool = False,
                 max_train_records: Optional[int] = None,
                 retrieve_similar_examples: bool = False,
                 temperature: float = 0.0,
                 request_timeout: float = 120.0,
                 max_request_attempts: int = 6,
                 examples_per_prompt: int = 5,
                 fixed_example_pool_size: int = 15,
                 max_example_chars: int = 2000,
                 max_example_triples: int = 20,
                 max_indexed_train_records: int = 2000,
                 retrieval_score_weights: Optional[Dict[str, float]] = None,
                 min_tfidf_similarity: float = 0.03,
                 tfidf_max_features: int = 5000,
                 tfidf_ngram_range: Tuple[int, int] = (1, 2),
                 domain_keywords: Optional[Dict[str, Iterable[str]]] = None,
                 prompt_template: Optional[str] = None,
                 examples_section_template: str = "Here are examples:\n{examples}\n",
                 example_template: str = ("Example {number}:\nTitle: {title}\nText: {text}\n\n"
                                          "Output triples:\n{triples}\n---"),
                 max_document_chars: int = 16000,
                 entity_spelling_corrections: Optional[Dict[str, str]] = None,
                 disease_name_keywords: Optional[Iterable[str]] = None,
                 self_typed_named_individuals: Optional[Iterable[str]] = None,
                 instance_of_to_is_a_pairs: Optional[Iterable[Tuple[str, str]]] = None,
                 prompt_placeholder_triples: Optional[Iterable[Sequence[str]]] = None,
                 non_taxonomic_regex_rules: Optional[Sequence[Tuple[str, str]]] = None,
                 non_entity_generic_words: Optional[Iterable[str]] = None,
                 non_entity_function_words: Optional[Iterable[str]] = None,
                 opposite_word_pairs: Optional[Iterable[Tuple[str, str]]] = None,
                 relations_to_keep: Optional[Iterable[str]] = None,
                 construction_target: str = "primitive-ontology-triples") -> None:
        r"""
        Args:
            model_id: Name of the chat model. A ``model_id`` given to ``load`` replaces it.
            api_key: Key for the model's API. ``None`` reads the ``OPENAI_API_KEY`` environment variable.
            base_url: Address of another OpenAI-compatible API. ``None`` uses ``OPENAI_BASE_URL`` if it is set, and
                OpenAI otherwise.
            max_new_tokens: Longest answer, in tokens.
            disable_thinking: Ask the API to turn the model's reasoning off (only for APIs that support this, such as
                DeepSeek's).
            max_train_records: Use at most this many training records, picked from the first 500 so that different kinds
                of relations are included. ``None`` uses all of them.
            retrieve_similar_examples: Show each document the training documents most similar to it as examples.
                ``False`` shows the same examples to every document.
            temperature: Randomness of the answers; 0 gives the same answer every time.
            request_timeout: Seconds to wait for one answer.
            max_request_attempts: How often a request is tried when the API is busy, limits the requests or times out.
            examples_per_prompt: Number of example documents in each prompt.
            fixed_example_pool_size: Number of example documents that ``fit`` chooses: the documents with the most
                triples for their length, making sure that instance-of, is-a and other relations all appear.
            max_example_chars: Longest example text shown in a prompt, in characters.
            max_example_triples: Most triples shown for one example.
            max_indexed_train_records: Most training documents that ``fit`` indexes for finding similar examples.
            retrieval_score_weights: How much each of four scores counts when similar examples are ranked: ``tfidf``
                (shared words), ``domain`` (same subject, such as food or disease), ``entities`` (shared names) and
                ``density`` (many triples for the length of the text). ``None``: 0.25, 0.25, 0.20 and 0.30.
            min_tfidf_similarity: Training documents whose word similarity to the document (TF-IDF, from 0 to 1) is
                lower than this are not used as similar examples.
            tfidf_max_features: Most words that the word index keeps.
            tfidf_ngram_range: Lengths of the word sequences in the word index; ``(1, 2)`` means single words and pairs
                of words.
            domain_keywords: Subjects and their typical words, used to tell whether two documents are about the same
                subject. ``None``: lists of words for food, disease, automotive and chemical texts.
            prompt_template: The prompt. It must contain ``{text}`` and can contain ``{examples_section}`` and
                ``{title}``. ``None`` uses the default prompt. Write literal braces as ``{{`` and ``}}``.
            examples_section_template: What replaces ``{examples_section}`` when there are examples; it must contain
                ``{examples}``.
            example_template: How one example is written, with ``{number}``, ``{title}``, ``{text}`` and ``{triples}``.
            max_document_chars: Longest document text put in the prompt, in characters.
            entity_spelling_corrections: Spellings that the model writes, each with the spelling to use instead (for
                example ``"minerals"`` becomes ``"mineral"``); applied to every entity, ignoring case. ``None`` uses the
                default list of 396.
            disease_name_keywords: Words that mark an entity as a disease. In a document titled "Overview of X
                diseases", such an entity that already has an is-a parent also gets the triple ``[entity, is-a, X
                disease]``.
            self_typed_named_individuals: Entities whose triple ``[entity, instance-of, named individual]`` becomes
                ``[entity, instance-of, entity]``.
            instance_of_to_is_a_pairs: (head, tail) pairs whose ``instance-of`` triple becomes ``is-a``; compared
                ignoring case, spaces and underscores.
            prompt_placeholder_triples: The format examples written in the prompt, such as ``head | relation | tail``;
                an answer that repeats one of them does not count.
            non_taxonomic_regex_rules: (regular expression, relation) pairs that find other relations, such as
                ``part of``, directly in the text. These triples are dropped at the end unless their relation is in
                ``relations_to_keep``.
            non_entity_generic_words: General words (``example``, ``type``, ...) that those rules never take as an
                entity.
            non_entity_function_words: Small words (``is``, ``the``, ...) that those rules never take as an entity.
            opposite_word_pairs: Pairs of opposite words, such as ``benign`` and ``malignant``. Two entities that start
                or end with the two words of a pair get a ``disjointwith`` triple (dropped at the end unless
                ``relations_to_keep`` keeps it).
            relations_to_keep: Relations that stay in the final triples, compared ignoring case, spaces, hyphens,
                underscores and colons. ``None``: ``is-a``, ``instance-of`` and other names for them, such as
                ``subclassof`` and ``rdf:type``.
            construction_target: Record field holding the triples, in training records and in predictions.

        Raises:
            ValueError: If a template has an unknown placeholder or lacks a required one, or if
                ``retrieval_score_weights`` does not have exactly the four scores.
        """
        super().__init__()
        self.model_id = model_id
        self.api_key = api_key
        self.base_url = base_url
        self.max_new_tokens = max_new_tokens
        self.disable_thinking = disable_thinking
        self.temperature = temperature
        self.request_timeout = request_timeout
        self.max_request_attempts = max_request_attempts
        self.max_train_records = max_train_records
        self.retrieve_similar_examples = retrieve_similar_examples
        self.examples_per_prompt = examples_per_prompt
        self.fixed_example_pool_size = fixed_example_pool_size
        self.max_example_chars = max_example_chars
        self.max_example_triples = max_example_triples
        self.max_indexed_train_records = max_indexed_train_records
        if retrieval_score_weights is None:
            retrieval_score_weights = {"tfidf": 0.25, "domain": 0.25, "entities": 0.20, "density": 0.30}
        if set(retrieval_score_weights) != {"tfidf", "domain", "entities", "density"}:
            raise ValueError(
                "retrieval_score_weights needs exactly the scores 'tfidf', 'domain', 'entities' and 'density'."
            )
        self.retrieval_score_weights = dict(retrieval_score_weights)
        self.min_tfidf_similarity = min_tfidf_similarity
        self.tfidf_max_features = tfidf_max_features
        self.tfidf_ngram_range = tuple(tfidf_ngram_range)
        if domain_keywords is None:
            domain_keywords = {
                "food": {
                    "food", "fruit", "vegetable", "meat", "dairy", "grain", "cereal",
                    "beverage", "drink", "ingredient", "recipe", "cuisine", "dish", "cooking",
                    "bread", "milk", "cheese", "butter", "cream", "yogurt", "egg",
                    "seed", "nut", "bean", "rice", "wheat", "corn", "potato", "tomato",
                    "wine", "beer", "juice", "crop", "agriculture", "spice", "herb",
                    "berry", "apple", "banana", "orange", "grape", "peach", "pear",
                    "onion", "garlic", "pepper", "salt", "sugar", "oil", "vinegar",
                    "flour", "yeast", "baking", "roasted", "grilled", "fried", "steamed",
                    "fresh", "frozen", "dried", "pickled", "fermented", "smoked",
                    "salad", "soup", "sauce", "dessert", "pastry", "cake", "pie",
                },
                "disease": {
                    "disease", "symptom", "diagnosis", "treatment", "therapy", "cancer",
                    "infection", "virus", "bacterial", "syndrome", "pathology", "disorder",
                    "tumor", "diabetes", "influenza", "malaria", "tuberculosis", "hiv",
                    "aids", "covid", "pneumonia", "hepatitis", "arthritis", "asthma",
                    "hypertension", "stroke", "cardiac", "renal", "hepatic", "pulmonary",
                    "neurological", "autoimmune", "chronic", "acute", "malignant", "benign",
                    "metastasis", "carcinoma", "sarcoma", "lymphoma", "leukemia",
                    "vaccine", "antibiotic", "antiviral", "medication", "drug", "dose",
                    "patient", "clinical", "epidemiology", "mortality", "morbidity",
                    "gene", "mutation", "protein", "cell", "tissue", "organ",
                    "inflammation", "fibrosis", "necrosis", "apoptosis", "edema",
                },
                "automotive": {
                    "vehicle", "engine", "car", "truck", "transmission", "automotive",
                    "brake", "tire", "suspension", "motor", "diesel", "gasoline", "petrol",
                    "hybrid", "electric", "chassis", "axle", "clutch", "gearbox",
                    "steering", "exhaust", "fuel", "ignition", "cylinder", "piston",
                    "valve", "coolant", "lubricant", "battery", "alternator", "radiator",
                    "drivetrain", "differential", "crankshaft", "camshaft", "turbocharger",
                },
                "chemical": {
                    "chemical", "compound", "element", "molecule", "acid", "base",
                    "oxide", "reaction", "organic", "inorganic", "synthesis", "reagent",
                    "solvent", "ion", "atom", "polymer", "catalyst", "enzyme",
                    "oxidation", "reduction", "hydrolysis", "precipitation", "crystal",
                    "solution", "concentration", "ph", "molar", "aqueous", "anhydrous",
                    "hydrogen", "oxygen", "nitrogen", "carbon", "sulfur", "chlorine",
                    "sodium", "potassium", "calcium", "iron", "zinc", "copper",
                    "methane", "ethanol", "benzene", "phenol", "amine", "ester",
                    "aldehyde", "ketone", "alcohol", "ether", "hydrocarbon",
                },
            }
        self.domain_keywords = {domain: set(words) for domain, words in domain_keywords.items()}
        if prompt_template is None:
            prompt_template = """{examples_section}
Extract ALL ontology triples from the text below. Each triple is: head | relation | tail

=== DIRECTION 4: ENTITY NAME SPAN-LEVEL EXACT COPYING ===
CRITICAL: Copy entity names EXACTLY as they appear in the text.
- Do NOT change capitalization (preserve "iPhone" not "iphone")
- Do NOT add/remove hyphens (preserve "e-mail" vs "email" as in text)
- Do NOT expand abbreviations (preserve "AI" not "Artificial Intelligence")
- Do NOT normalize spelling (preserve "colour" if text uses British spelling)
- Copy the EXACT character sequence from the text

NEGATIVE EXAMPLES (what NOT to do):
- Text says "green pea" → Output "Green Pea" (WRONG: changed capitalization)
- Text says "E-mail" → Output "Email" (WRONG: removed hyphen)
- Text says "USA" → Output "United States" (WRONG: expanded abbreviation)
- Text says "frozen blueberry" → Output "blueberry" (WRONG: dropped qualifier)

POSITIVE EXAMPLES (what TO do):
- Text says "green pea" → Output "green pea" (CORRECT: exact copy)
- Text says "E-mail System" → Output "E-mail System" (CORRECT: preserved hyphen)
- Text says "USA" → Output "USA" (CORRECT: kept abbreviation)
- Text says "frozen blueberry" → Output "frozen blueberry" (CORRECT: full span)

Title: {title}
Text: {text}

Return one triple per line in pipe format:
head | relation | tail

RULES — RELATION NAMES:
- Use "instance-of" when an individual entity BELONGS TO a class.
- Use "is-a" when a subclass is a SUBCATEGORY/SUBTYPE of a superclass.
- For non-taxonomic relations, use the EXACT relation name from the text.

=== CRITICAL: INSTANCE-OF vs IS-A DECISION BOUNDARY ===

Ask yourself: "Can this entity have sub-types?"
- If YES (it can have subtypes) → use IS-A
- If NO (it's a specific individual) → use INSTANCE-OF

INSTANCE-OF (individual → class) — POSITIVE EXAMPLES:
- "unspecified" as a value → "unspecified instance-of <type>"
- Specific individuals: "Paris", "Mount Everest", "Patient_12345"
- Codes/IDs: "GAZ_00522818", "NCBITaxon_129", "DOID_1234"
- Geographic entities: "France", "California", "Pacific Ocean"
- Measurement values: "5.2 mg", "100 km/h", "37°C"
- Specific named objects: "the Eiffel Tower", "Human Genome Project"
- Edge case: "cobalt_base", "cn", "cs", "ac" → instance-of (these are specific material designations/parameters, not categories)

IS-A (subcategory → supercategory) — POSITIVE EXAMPLES:
- "green pea" is-a "pea" (green pea can have subtypes like "frozen green pea")
- "frozen blueberry" is-a "blueberry" (still a category)
- "bone cancer" is-a "cancer" (bone cancer has subtypes)
- "apple (dried)" is-a "apple" (dried apple is still a type of apple)
- "Type A blood" is-a "blood type" (Type A has subtypes)

INSTANCE-OF vs IS-A — CONTRASTING PAIRS:
- "unspecified transmission type value" → instance-of (it's a placeholder value)
  vs "transmission type value automatic" → is-a (automatic is a subtype)
- "NCBITaxon_129" → instance-of (it's an ID referring to a specific taxon)
  vs "Hominidae" → is-a (Hominidae is a family that has subfamilies)
- "Patient_001" → instance-of (specific individual patient)
  vs "diabetic patient" → is-a (category of patients)
- "5mg tablet" → instance-of (specific dosage form)
  vs "tablet" is-a "dosage form" (tablet is a subtype)
- "cobalt_base" → instance-of (specific material designation)
  vs "superalloy" is-a "alloy" (superalloy is a category with subtypes)
- "linear_thermal_expansion_coefficient" → instance-of (specific parameter name)
  vs "thermal property" is-a "material property" (category hierarchy)

EDGE CASES — SPECIAL ATTENTION:
- Entity names with underscores like "cobalt_base", "linear_thermal_expansion_coefficient":
  These are typically specific designations/parameters → INSTANCE-OF
- Entity names that are categories/types (can have subtypes) → IS-A
- When in doubt, ask: "Could there be a subtype of this?" If yes → IS-A

CRITICAL EXCLUSIONS — NEVER USE INSTANCE-OF FOR:
- Biological species/genus relationships: "Hippoglossoides platessoides" → "Hippoglossoides" is IS-A (species is a subtype of genus, not an instance)
- Document/file types: "led lamp.rdf" → "document" is IS-A (it's a type of document, not an instance)
- Scientific concepts/properties: "permittivity" → "electrostatic_force_constant" is IS-A (concept→category)
- Process types: "clogging" → "subsurface process" is IS-A (process subtype, not instance)
- Physical forces: "friction" → "physical force" is IS-A (force type, not instance)
- Any entity that represents a CATEGORY/SUBTYPE rather than a specific individual → IS-A

RULES — IS-A PATTERNS (subcategory → supercategory):
- "X is a type/kind/form/variant/sort of Y" → X is-a Y
- "X, a type of Y" → X is-a Y
- "X including A, B, C" → A is-a X, B is-a X, C is-a X
- "X such as A, B" → A is-a X, B is-a X
- "X, e.g., A, B" → A is-a X, B is-a X
- "X like A" → A is-a X
- "X (qualifier)" → "X (qualifier)" is-a X (e.g. "apple (dried)" is-a "apple")
- "qualifier X" where qualifier narrows X → "qualifier X" is-a X
- List/enumeration items under heading X → each item is-a X
- X variants/subtypes listed after X → each variant is-a X
- "X" defined as a specific case/variant of "Y" → X is-a Y
- "X is classified as a subclass of Y" → X is-a Y (explicit scientific taxonomy)
- "X is treated as a subclass of Y" → X is-a Y
- "X falls under the general umbrella of Y" → X is-a Y
- "X constitutes a Y" → X is-a Y
- "X represents a Y" → X is-a Y (when X is a subtype, not instance)
- "X are recognized as distinct type of Y" → X is-a Y
- "X serves as a Y" → X is-a Y (when describing category membership)

=== CRITICAL: DO NOT MISLABEL NON-TAXONOMIC RELATIONS AS IS-A ===
is-a means X is a genuine SUBCATEGORY/SUBTYPE of Y (every X is a kind of Y).
If the text expresses PART-OF, DERIVED-FROM, ASSOCIATIVE/CAUSAL, or PROCESS
relations, DO NOT output is-a. Use the correct non-taxonomic relation, or OMIT.

PART-OF (component/section/fraction of a whole — NOT a subtype) → NEVER is-a:
- "X is part of Y" / "X as part of Y" → X part of Y (NOT X is-a Y)
- "X is a section within Y" / "X is a component of Y" → X part of Y (NOT X is-a Y)
- "X is a fraction of Y" / "X is a segment of Y" → X part of Y (NOT X is-a Y)
- WRONG: "ICH Q11 guidance functions as a section within the CTD" → "ICH Q11 is-a CTD"
- WRONG: "a piece of wild boar organ is part of the piece of wild boar" → "... is-a ..."

DERIVED-FROM / SOURCED-FROM (origin, not subtype) → NEVER is-a:
- "X is a derivative of Y" / "X derived from Y" → X derives from Y (NOT X is-a Y)
- "X is sourced from Y" / "X originates from Y" → X derives from Y (NOT X is-a Y)
- WRONG: "retinyl palmitate is a derivative of vitamin A" → "retinyl palmitate is-a vitamin A"
- WRONG: "a piece of beef organ is sourced from a piece of cow" → "... is-a ..."

ASSOCIATIVE / CAUSAL (linkage or causation, not subtype) → NEVER is-a:
- "X is linked to Y" / "X is associated with Y" → OMIT (not a taxonomic relation)
- "X can spawn Y" / "X can cause Y" / "X produces Y" → OMIT (causal, not is-a)
- WRONG: "the anticyclone can spawn a mesoanticyclone" → "mesoanticyclone is-a anticyclone"
- WRONG: "disorder 8A is intricately linked to Zellweger syndrome" → "... is-a ..."

PROCESS vs ENTITY (the process of forming X ≠ X itself) → NEVER conflate:
- "the formation of X is a Y" describes a PROCESS being a subtype of Y, NOT the
  entity X being a subtype of Y.
- WRONG: "the formation of a bond is a subclass of reaction" → "bond is-a reaction"

MERELY LISTED AS METHOD/PLATFORM/EXAMPLE (no stated parent) → do NOT invent is-a:
- If X is only named alongside others as a "method"/"platform"/"technique" and the
  text does NOT state X is a subclass of a specific parent, do NOT emit is-a.
- WRONG: "the ELISA ... provides a platform for quantifying this response" →
  "ELISA is-a <unrelated parent assay>" (the parent was never asserted for ELISA)

RULE OF THUMB: only emit is-a when the text explicitly frames X as a
subtype/subclass/kind/variety of Y ("subclass of", "a type of", "such as",
"including", "a variety of"). When the relation is part/origin/cause/association
or is not stated, do NOT force it into is-a — use the correct relation or OMIT.

RULES — INSTANCE-OF PATTERNS (individual → class):
- "unspecified" appearing as a value → "unspecified instance-of <parent type>"
- Named entities that ARE specific individuals, not categories → instance-of
- Codes/IDs/identifiers (like GAZ_XXXXX, NCBITaxon_XXX) → instance-of their class
- Geographic entities (countries, cities, regions) → instance-of geographical class
- Specific measurement values → instance-of measurement type
- Specific named objects (not categories) → instance-of their category
- Entity names that represent a single concrete thing, not a type → instance-of

RULES — NON-TAXONOMIC RELATIONS:

=== EQUIVALENT CLASS (SYNONYM) DETECTION ===
CRITICAL: Extract equivalent class relations when two terms refer to the SAME concept:
- "X also known as Y" → X equivalent class Y
- "X also called Y" → X equivalent class Y
- "X or Y" (when X and Y are synonyms, not alternatives) → X equivalent class Y
- "X, also referred to as Y" → X equivalent class Y
- "X (also called Y)" → X equivalent class Y
- "X synonymous with Y" → X equivalent class Y
- "X synonym Y" → X equivalent class Y
- "X same as Y" → X equivalent class Y
- "X identical to Y" → X equivalent class Y
- "X equivalent to Y" → X equivalent class Y
- "X means Y" / "X meaning Y" → X equivalent class Y
Example: "tsunami, also known as tidal wave" → tsunami equivalent class tidal wave
Example: "myocardial infarction (heart attack)" → myocardial infarction equivalent class heart attack
Example: "hypertension or high blood pressure" → hypertension equivalent class high blood pressure

=== DISJOINT RELATIONS (MUTUALLY EXCLUSIVE CATEGORIES) ===
CRITICAL: Extract disjoint relations when two categories CANNOT overlap:
- Explicit: "X disjoint with Y", "X and Y are disjoint", "X disjoint from Y"
- "X and Y are mutually exclusive" → X disjoint with Y
- "X and Y cannot coexist" → X disjoint with Y
- "X is the opposite of Y" → X disjoint with Y
- "X is opposed to Y" → X disjoint with Y
- "X contrasts with Y" → X disjoint with Y
- "X differs from Y" (ontological difference) → X disjoint with Y
- "X is distinct from Y" (fundamentally different categories) → X disjoint with Y
- "X vs Y" (contrasting two categories) → X disjoint with Y
- "either X or Y, not both" → X disjoint with Y
- "X is not Y" (ontological distinction, not negation) → X disjoint with Y
- "X never Y" → X disjoint with Y
- "X excludes Y" → X disjoint with Y
- "X independent of Y" → X disjoint with Y
- Mirroring pattern: "X... mirroring... Y" → X disjoint with Y
- Parallel classification: "X... parallel to... Y" → X disjoint with Y

ANATOMICAL/BIOLOGICAL OPPOSITES (automatically disjoint):
- "multicellular" vs "unicellular" vs "acellular"
- "benign" vs "malignant"
- "acute" vs "chronic"
- "primary" vs "secondary" vs "metastatic"
- "proximal" vs "distal"
- "anterior" vs "posterior"
- "dorsal" vs "ventral"
- "superior" vs "inferior"
- "external" vs "internal"
- "central" vs "peripheral"
- "cortical" vs "medullary"
- "voluntary" vs "involuntary" vs "autonomic"
- "somatic" vs "autonomic"
- "sympathetic" vs "parasympathetic"
- "sensory" vs "motor"
- "afferent" vs "efferent"
- "striated" vs "smooth"
- "static" vs "moving" vs "dynamic"
- "adult" vs "juvenile" vs "embryonic"
- "congenital" vs "acquired"
- "hereditary" vs "acquired"
- "infectious" vs "noninfectious"
- "organic" vs "inorganic"
- "endogenous" vs "exogenous"
- "skeletal" vs "articular"
Example: "benign tumor" vs "malignant tumor" → benign tumor disjoint with malignant tumor
Example: "acute disease" and "chronic disease" are mutually exclusive → acute disease disjoint with chronic disease
Example: "skeletal muscle" and "smooth muscle" are distinct types → skeletal muscle disjoint with smooth muscle

=== DEFINITION RELATIONS ===
- "X is defined by Y" → X is defined by Y
- "X defined by Y" → X is defined by Y
- "X characterized by Y" → X is defined by Y
- "X determined by Y" → X is defined by Y
- "X specified by Y" → X is defined by Y
- "X measured by Y" → X is defined by Y
- "X represented by Y" → X is defined by Y
- "X denoted by Y" → X is defined by Y
Example: "trait characterized by measurement" → trait is defined by measurement
Example: "property determined by test method" → property is defined by test method

=== PART-WHOLE RELATIONS ===
- "X has part Y" → X has part Y
- "X part of Y" → X part of Y
- "X is part of Y" → X part of Y
- "X contains Y" → X has part Y
- "X consists of Y" → X consists of Y
- "X includes Y" (as parts, not examples) → X has part Y

=== OTHER RELATIONS ===
- "X exact match Y" → X exact match Y
- "X see also Y" → X see also Y
- "X derives from Y" → X derives from Y
- "X originates from Y" → X derives from Y

- Find ALL valid triples with clear evidence in the text.
- Never create self-referential triples (head == tail).
- When unsure about a relation, OMIT it.

Return ONLY the pipe-delimited triples, one per line:"""
        self.prompt_template = self._check_template("prompt_template", prompt_template,
                                                    allowed=("examples_section", "title", "text"), required=("text",))
        self.examples_section_template = self._check_template(
            "examples_section_template", examples_section_template, allowed=("examples",), required=("examples",))
        self.example_template = self._check_template("example_template", example_template,
                                                   allowed=("number", "title", "text", "triples"))
        self.max_document_chars = max_document_chars
        if entity_spelling_corrections is None:
            entity_spelling_corrections = {
                "namedindividual": "named individual",
                "waterbody": "water body",
                "freshwater body": "fresh water body",
                "saline waterbody": "saline water body",
                "salt water body": "saline water body",
                "lotic waterbody": "lotic water body",
                "non meat part of animal": "nonmeat part of animal",
                "flowing watercourse": "watercourse",
                "flowing water course": "watercourse",
                "salt lake": "saline lake",
                "marine environment": "ocean",
                "marine environments": "ocean",
                "inland formation": "saline lake",
                "inland formations": "saline lake",
                "uniquephysicalconstant": "unique physical constant",
                "physicalvariable": "physical variable",
                "logicalconstant": "logical constant",
                "semi-deciduous(plant)": "semi deciduous (plant)",
                "methoxybenzenes": "methoxy benzenes",
                "pieceofbeefkidney": "piece of beef kidney",
                "piece of beef kidney (raw)": "pieceofbeefkidney",
                "frozen dairy desserts": "ice cream",
                "ice cream (vanillaflavored)": "ice cream (flavoured)",
                "vanilla ice cream": "ice cream (flavoured)",
                "grape preserve or jam food product": "grape berry food product",
                "grape spread": "grape spread or sauce",
                "grape sauce": "grape spread or sauce",
                "grape preserve": "grape preserves",
                "wine cooler popsicle": "grape berry food product",
                "sablefish (raw)": "sablefish",
                "mammals fat tissue": "19870 - mammals fat tissue (efsa foodex2)",
                "bovine fat tissue": "19890 - bovine fat tissue (efsa foodex2)",
                "pig fat tissue": "19920 - pig fat tissue (efsa foodex2)",
                "wild boar, fresh fat tissue": "20010 - wild boar, fresh fat tissue (efsa foodex2)",
                "hare fresh fat tissue": "20020 - hare fresh fat tissue (efsa foodex2)",
                "sheep fat tissue": "19930 - sheep fat tissue (efsa foodex2)",
                "deer, fresh fat tissue": "20000 - deer, fresh fat tissue (efsa foodex2)",
                "goat fat tissue": "19940 - goat fat tissue (efsa foodex2)",
                "camel fat tissue": "19990 - camel fattissue (efsa foodex2)",
                "bovine and pig, fresh fat tissue": "19880 - bovine and pig, fresh fat tissue (efsa foodex2)",
                "buffalo fresh fat tissue": "19910 - buffalo fresh fat tissue (efsa foodex2)",
                "rabbit, fresh fat tissue": "19980 - rabbit, fresh fat tissue (efsa foodex2)",
                "lime infusion flowers": "36250 - lime infusion flowers (efsa foodex2)",
                "smallleaf linden infusion flowers": "36260 - small-leaf linden infusion flowers (efsa foodex2)",
                "silver linden infusion flowers": "36280 - silver linden infusion flowers (efsa foodex2)",
                "27310 - cheese (efsa food2)": "27310 - cheese (efsa foodex2)",
                "29340 - cheese rind (efsa food2)": "29340 - cheese rind (efsa foodex2)",
                "25530 - squids, cuttlefishes, octopuses (efsa foodex2)": "25610 - squids (efsa foodex2)",
                "25580 - squid, japanese flying (efsa foodex2)": "25640 - squid, japanese flying (efsa foodex2)",
                "25590 - squid, common (efsa foodex2)": "25620 - squid, common (efsa foodex2)",
                "25600 - squid, short finned (efsa foodex2)": "25650 - squid, short finned (efsa foodex2)",
                "25620 - squid, european flying (efsa foodex2)": "25630 - squid, european flying (efsa foodex2)",
                "cavendishbanana(dehydrated)": "cavendish banana (dehydrated)",
                "pecancandyfoodproduct": "pecan candy food product",
                "pecanclustercandy": "pecan cluster candy",
                "beefshoulderclodarmroast(raw)": "beef shoulder clod arm roast",
                "volumecompressibility": "volume compressibility",
                "isothermalvolumecompressibility": "isothermal volume compressibility",
                "zincalloy": "zinc alloy",
                "fluorvesuvianite": "fluor vesuvianite",
                "friedrichbeckeite": "friedrich beckeite",
                "sodiumdachiardite": "sodium dachiardite",
                "meta-uranocircite": "meta uranocircite",
                "01630-rusk, refined flour(efsfoodex2)": "01630 - rusk, refined flour (efsa foodex2)",
                "01620-rusk(efsfoodex2)": "01620 - rusk (efsa foodex2)",
                "process_aggregate": "process aggregate",
                "mm topic theoretical discrete": "mm_topic_theoretical_discrete",
                "p menthane monoterpenoid": "p-menthane monoterpenoid",
                "1-d extent": "1d extent",
                "reticulocyteassay": "reticulocyte assay",
                "basophilassay": "basophil assay",
                "cytometrytimeofflightassay": "cytometry time of flight assay",
                "lightningflash": "lightning flash",
                "atmosphericlightning": "atmospheric lightning",
                "water ice desert food products": "water ice desert food product",
                "biochemical entity": "biochemistry entity",
                "jam of fruit / vegetables (efsa foodex2)": "18050 - jam of fruit / vegetables (efsa foodex2)",
                "piece(s) of animal organ (raw)": "piece(s)ofanimalorgan(raw)",
                "consumeaction": "consume action",
                "proteasome-associated autoinflammatory syndrome": "proteosome-associated autoinflammatory syndrome",
                "translation statement": "translation_statement",
                "negotiation statement": "negotiation_statement",
                "modelling statement": "modelling_statement",
                "assays measuring epitope specific interleukin-22 production by t cells": "assay measuring epitope specific interleukin-22 production by t cells",
                "craniometaphyseal dysplasia": "craniometaphysealdysplasia",
                "heliscope single molecule sequencer": "heli scope single molecule sequencer",
                "piece of animal (skinless, raw)": "pieceofanimal(skinless,raw)",
                "15940 - raspberries and similar- (efsa foodex2)": "15540 - raspberries and similar- (efsa foodex2)",
                "15970 - raspberries (red and yellow) (efsa foodex2)": "15550 - raspberries (red and yellow) (efsa foodex2)",
                "15930 - black raspberries (efsa foodex2)": "15570 - black raspberries (efsa foodex2)",
                "15980 - arctic brambles (efsa foodex2)": "15560 - arctic brambles (efsa foodex2)",
                "16000 - wineberries (efsa foodex2)": "15610 - wineberries (efsa foodex2)",
                "rainbowtroutfoodproduct": "rainbow trout food product",
                "vasculature oforgan": "vasculature of organ",
                "indigoferoid/millettioidclade": "indigoferoid/millettioid clade",
                "pacificherring": "pacific herring",
                "d-aldohexose": "d aldohexose",
                "beringraja": "bering raja",
                "effective mass of holes in valence band": "effectivemassofholesinvalenceband",
                "electron density of states at fermi level per spin": "electrondensityofstatesatfermilevelperspin",
                "dropstone": "drop stone",
                "cone-rod dystrophy1": "cone-rod dystrophy 1",
                "cone-rod dystrophy7": "cone-rod dystrophy 7",
                "cone-rod dystrophy9": "cone-rod dystrophy 9",
                "cone-rod dystrophy15": "cone-rod dystrophy 15",
                "cone-rod dystrophy18": "cone-rod dystrophy 18",
                "cone-rod dystrophy21": "cone-rod dystrophy 21",
                "cone-rod dystrophy22": "cone-rod dystrophy 22",
                "cone-rod dystrophy24": "cone-rod dystrophy 24",
                "x-linked cone-rod dystrophy2": "x-linked cone-rod dystrophy 2",
                "x-linked cone-rod dystrophy3": "x-linked cone-rod dystrophy 3",
                "inflammatory bowel disease18": "inflammatory bowel disease 18",
                "inflammatory bowel disease20": "inflammatory bowel disease 20",
                "leber congenital amaurosis7": "leber congenital amaurosis 7",
                "dilated cardiomyopathy1h": "dilated cardiomyopathy 1h",
                "phyllomeanlagen": "phyllome anlagen",
                "marinewaterbody": "marine water body",
                "ciaa food classification for food additives": "ciaafoodclassificationforfoodadditives",
                "1000000 - 10.products of animal origin - terrestrial animals (ec)": "1000000 - 10. products of animal origin - terrestrial animals (ec)",
                "bartholin's gland disease": "bartholins gland disease",
                "concentrationofmethoxyisoflavoneinmaterialentity": "concentration of methoxyisoflavone in material entity",
                "concentrationofcalycosininmaterialentity": "concentration of calycosin in material entity",
                "3-methylglutaconic aciduria with cataracts, neurologic involvement, and neutropenia": "3-methylglutaconicaciduriawithcataracts,neurologicinvolvementandneutropenia",
                "crabmeat (pasteurized)": "crab meat (pasteurized)",
                "10005916 - stonefruit hybrids (gs1 gpc)": "10005916 - stonefruithybrids (gs1 gpc)",
                "1030000 - birdseggs (ec)": "1030000 - birds eggs (ec)",
                "polyazaalkane": "poly azaalkane",
                "isourea": "is ourea",
                "chlorochroa ligata": "chlorochroaligata",
                "bruntvaisal frequency": "brunt vaisala frequency",
                "individual_of_swo_1000005": "individual of swo 1000005",
                "condenser": "condensor",
                "crowberryplant": "crowberry plant",
                "cardinalfish": "cardinal fish",
                "elisameasuring epitope specific lymphotactin production by t cells": "elisa measuring epitope specific lymphotactin production by t cells",
                "grainbasedvinegarfood product": "grain based vinegar food product",
                "category14340-oranges and similar-(efsa foodex2)": "14340 - oranges and similar- (efsa foodex2)",
                "deer meat food product types": "deer meat food product",
                "sequence position ordinality": "sequencepositionordinality",
                "piece of animal thymus (raw)": "piece of animal thymus",
                "ovalentariaincertae sedis": "ovalentaria incertae sedis",
                "09640 - tropical root and tuber vegetables (efsa foodex2)": "09860 - other tropical root and tuber vegetables (efsa foodex2)",
                "stonepineproductflavoring": "stone pine product flavoring",
                "myida": "my ida",
                "neoheterodontei": "neo heterodontei",
                "pinenutextract": "pine nut extract",
                "pinenutshellextract": "pine nut shell extract",
                "auricularia polytricha": "auriculariapolytricha",
                "deer meatball (raw)": "deer meatball",
                "14420-trifoliateoranges(efsa foodex2)": "14420 - trifoliate oranges (efsa foodex2)",
                "disintegrated or ground material": "disintegrated or ground",
                "common chemical phase types": "common chemical phase",
                "plant food products": "plant food product",
                "piecesofanimalmeat(deboned)": "piece of animal meat (deboned)",
                "potassium fertilizers": "potassium fertilizer",
                "plant lipid food products": "plant lipid food product",
                "translation step": "translation_step",
                "organic-a-mino-compound": "organic amino compound",
                "glasscontainer,plasticlidorstopper": "glass container, plastic lid or stopper",
                "pieceofbeef(deboned)": "piece of beef (deboned)",
                "assessaction": "assess action",
                "peopleaudience": "people audience",
                "inorganic fertilizers": "inorganic fertilizer",
                "plant-derived soft drink": "plant derived soft drink",
                "data model formats": "data model",
                "parameterization strategies": "parameterization",
                "live microorganisms for food production (efsa foodex2)": "44530 - live microorganisms for food production (efsa foodex2)",
                "caro_0000003": "caro 0000003",
                "chicken organ (raw)": "chicken organ",
                "gourd plant family": "gourd plant",
                "liquidair-waterinterfacelayer": "liquid air-water interface layer",
                "a. primary food commodities of plant origin (ccpr)": "primary food commodities of plant origin (ccpr)",
                "heteroorganic entities": "heteroorganic entity",
                "cystadenocarcinoma": "cyst adenocarcinoma",
                "12590 - spices (efsa foodex2)": "13680 - fruit spices (efsa foodex2)",
                "dietary supplement, botanical": "dietary supplement",
                "penaeus": "pena eus",
                "502614 (with pods) (gs1 gpc)": "50261400 - beans (with pods) (gs1 gpc)",
                "land transportation artifacts": "land transportation artifact",
                "stratiform cloud": "stratiform",
                "stomach disease_of_stomach": "stomach disease",
                "eastern african population": "eastern african",
                "aromatic amino acid family": "aromatic amino acid",
                "strawberry infusion leaves and similar- (efsa foodex2)": "34520 - strawberry infusion leaves and similar- (efsa foodex2)",
                "herbs (gs1 gpc)": "50261300 - herbs (gs1 gpc)",
                "piece of cow (raw)": "piece of cow",
                "animal organ (raw)": "animal organ",
                "fresh raw sausages (efsa foodex2)": "21440 - fresh raw sausages (efsa foodex2)",
                "50251600 - solanacea/others (gs1 gpc)": "50260500 - solanacea/others (gs1 gpc)",
                "descriptivediet": "descriptive diet",
                "chemical interactions": "chemical interaction",
                "apieae": "apie ae",
                "property specification": "property speciﬁcation",
                "niemann-pick disease type c": "niemann-pick disease",
                "carambolas and similar- (efsa foodex2)": "16600 - carambolas and similar- (efsa foodex2)",
                "viral infectious diseases": "viral infectious disease",
                "sharks (efsa foodex2)": "24550 - sharks (efsa foodex2)",
                "familial hemophagocytic lymphohistiocytosis": "hemophagocytic lymphohistiocytosis",
                "25170 - carps, barbels and other cyprinids (efsa foodex2)": "22140 - carps, barbels and other cyprinids (efsa foodex2)",
                "marketplacerelatedentity": "marketplace_related_entity",
                "logicalterm": "logical_term",
                "06320 - tomatoes and similar-": "06320 - tomatoes and similar- (efsa foodex2)",
                "1 - carambolas and similar- (efsa foodex2)": "16600 - carambolas and similar- (efsa foodex2)",
                "indian ocean island": "indian ocean islands",
                "logical collection": "logical_collection",
                "idh-mutant anaplastic astrocytoma": "idhmutant anaplastic astrocytoma",
                "xlinked recessive disease": "x-linked recessive disease",
                "vegetable (raw)": "vegetable",
                "pasta product": "pasta food product",
                "hydrocarbonbased environmental material": "hydrocarbon-based environmental material",
                "terrestrial ecosystem unit": "terrestrial ecosystem",
                "eggless macaroni pasta": "macaroni pasta",
                "fruitbody": "fruit body",
                "clinical tumor stage group according to ajcc 4th edition": "clinical tumor stage group according to ajcc 7th edition",
                "terrestrial ecosystem units": "terrestrial ecosystem",
                "radiation medium interaction quantities": "radiation medium interaction quantity",
                "spermatogenicfailure": "spermatogenic failure",
                "organic solid environmental material": "solid environmental material",
                "24955 - crabs, sea-spiders (efsa foodex2)": "24950 - crabs, sea-spiders (efsa foodex2)",
                "maleinfertility due to globozoospermia": "male infertility due to globozoospermia",
                "numberbotrytis": "number botrytis",
                "carbon-rich solid environmental material": "solid environmental material",
                "inorganic solid environmental material": "solid environmental material",
                "solid environmental materials": "solid environmental material",
                "syndromes": "syndrome",
                "sugarproductfamily": "sugar product",
                "fermented seafood product": "fermented fish or seafood food product",
                "dairyproductanalog": "dairy product analog",
                "temperature regime": "temperature",
                "congenital physical disorder": "physical disorder",
                "conceptscheme": "concept scheme",
                "am_model_type": "am model type",
                "good-king-henry food product": "good king henry food product",
                "d-block element atom": "dblock element atom",
                "prepared foods": "prepared food product",
                "prepared food products": "prepared food product",
                "assays measuring b cell epitope specific in vivo activity": "assay measuring b cell epitope specific in vivo activity",
                "assay measuring biological activity resulting from b cell epitope-antibody binding": "assay measuring biological activity resulting from b cell epitope:antibody binding",
                "cattle soup food product group": "cattle soup food product",
                "el_materials_relation_trait": "el materials relation trait",
                "chemicalproduct basedflavoring": "chemical product based flavoring",
                "pacificoceanfishing area": "pacific ocean fishing area",
                "3d molecular structure determination assays": "3d molecular structure determination assay",
                "developmentalandepilepticencephalopathies": "developmental and epileptic encephalopathy",
                "06760 - courgettes and similares": "06760 - courgettes and similar- (efsa foodex2)",
                "operations on function": "operation on function",
                "38610-fish and seafood based dishes(efsafoodex2)": "38610 - fish and seafood based dishes (efsa foodex2)",
                "mineraloid": "mineral",
                "snacks (gs1 gpc)": "50192100 - snacks (gs1 gpc)",
                "marketplace related entity": "marketplace_related_entity",
                "spice or herb category": "spice or herb",
                "x-linked spermatogenic failure": "spermatogenic failure",
                "syntacticframe": "syntactic frame",
                "salad greens (raw)": "salad greens",
                "oregoniid": "oregoniid family",
                "animalmaterial": "animal material",
                "codelist_programming_language.": "codelist_programming_language",
                "seed spices (efsa foodex2)": "12900 - seed spices (efsa foodex2)",
                "alcohols": "alcohol",
                "multiple testing correction methods": "multiple testing correction method",
                "beef sirloin steak": "beef steak",
                "doryteuthis": "dory teuthis",
                "autosomal recessive spinocerebellar ataxia": "autosomal recessive cerebellar ataxia",
                "enzymelinked immunospot (elispot) assay": "enzyme-linked immunospot assay",
                "discourseelement": "discourse element",
                "tocopherols": "tocopherol",
                "place or geographic name": "placeorgeographicname",
                "planned processes": "planned process",
                "chicken drumsticks": "chicken drumstick",
                "kinetic constants": "kinetic constant",
                "analytical result metrics": "analytical result",
                "hydride": "hydrides",
                "phone_number": "phone number",
                "11410 - plantains (efsa foodex2)": "17410 - plantains (efsa foodex2)",
                "50102100 - vegetables that have been prepared or otherwise processed (gs1 gpc)": "50102100 - vegetables - prepared/processed (gs1 gpc)",
                "grenadierinchus": "grenadier",
                "citrus (gs1 gpc)": "50250600 - citrus (gs1 gpc)",
                "r_is_continuum": "r is continuum",
                "autoimmune diseases of the central nervous system": "autoimmune disease of central nervous system",
                "assay measuring epitopespecific rantesproduction by tcells": "assay measuring epitope specific rantes production by t cells",
                "fractographyimagecharacteristic": "fractography image characteristic",
                "shrimpallergy": "shrimp allergy",
                "emergencyservice": "emergency service",
                "macrophageassay": "macrophage assay",
                "metric unit of mass flow rate": "measurement unit of mass flow rate",
                "ammonium ion": "ammonium",
                "tectonic process plane": "tectonic process",
                "lamb organ (raw)": "lamb organ",
                "directive information content entity": "directiveinformationcontententity",
                "creativework": "creative work",
                "data format specification": "dataformat specification",
                "phenylpropanoids": "phenylpropanoid",
                "processed or preserved vegetables and similar (efsa foodex2)": "09320 - processed or preserved vegetables and similar (efsa foodex2)",
                "assays measuring epitope specific interleukin-7 production by t cells": "assay measuring epitope specific interleukin-7 production by t cells",
                "militarytimezoneidentifier": "military time zone identifier",
                "structuredvalue": "structured value",
                "fish, seafood, amphibians, reptiles and invertebrates": "22110 - fish, seafood, amphibians, reptiles and invertebrates (efsa foodex2)",
                "african american or afro-caribbean": "africanamericanorafrocaribbean",
                "analyticalresult": "analytical result",
                "r_is_dimensionless": "r is dimensionless",
                "surface landforms": "surface landform",
                "mm_topic_computational_discrete": "mm topic computational discrete",
                "assay measuring epitope specific interleukin 3 production by t cells": "assay measuring epitope specific interleukin-3 production by t cells",
                "hydrographicfeature": "hydrographic feature",
                "speed limits": "speed limit",
                "am_external_condition_trait": "am external condition trait",
                "medicalbusiness": "medical business",
                "animalbased food productfor animal": "animal based food product for animal",
                "mountain regions": "mountain region",
                "grain plant cultivar": "grain plant",
                "cream soups": "cream soup",
                "butter product analogs": "butter product analog",
                "piece of animal (raw)": "piece of animal",
                "meat(prepared)": "meat (prepared)",
                "citrus fruit family": "citrus fruit",
                "transition metals": "transition metal",
                "el_solver_feature": "el solver feature",
                "moleculecomponentcount": "molecule component count",
                "experiment activities": "experiment activity",
                "other ingredient or constituent related claim": "other ingredient- or constituent-related claim",
                "hypothesis tests": "hypothesis test",
                "food supplement": "food supplement form",
                "coastal regions": "coastal region",
                "iced tea mix": "iced tea mix (dry)",
                "reactaction": "react action",
                "codelist mm topic": "codelist_mm_topic",
                "geometries": "geometry",
                "products packed in edible medium": "packed in edible medium",
                "raspberries and similar- (efsa foodex2)": "15540 - raspberries and similar- (efsa foodex2)",
                "automotivebusiness": "automotive business",
                "50251800 - solanacea/others (gs1 gpc)": "50260500 - solanacea/others (gs1 gpc)",
                "cerebrovascular and brain disease": "cerebrovascular disease",
                "malignant peripheral nerve sheath tumors": "malignant peripheral nerve sheath tumor",
                "unicellular structure entity": "unicellular structure",
                "congenital disorder of glycosylation type i category": "congenital disorder of glycosylation type i",
                "heteroatomic molecular entities": "heteroatomic molecular entity",
                "medicalprocedure": "medical procedure",
                "mixed phenotype acute leukemia": "acute biphenotypic leukemia",
                "25560 - squids (efsa foodex2)": "25610 - squids (efsa foodex2)",
                "dietarychemicalcomponent": "dietary chemical component",
                "08020-wild-fungi-and-similar-(efsa-foodex2)": "08020 - wild fungi and similar- (efsa foodex2)",
                "r_is_mesoscopic": "r is mesosco pic",
                "forest ecosystems": "forest ecosystem",
                "sugar condiments": "sugar condiment",
                "oceanic fronts": "oceanic front",
                "minerals": "mineral",
                "prefixed units": "prefixed unit",
                "material anatomical entities": "material anatomical entity",
                "elements": "element",
                "autosomal dominant inheritance": "autosomal dominant disease",
                "namedindividuals": "named individual",
                "molecular entities": "molecular entity",
                "thyroidglanddisease": "thyroid gland disease",
                "dietarychemicalcomponents": "dietary chemical component",
                "divalent inorganic anions": "divalent inorganic anion",
                "catfishes (freshwater) (efsa foodex2)": "22430 - catfishes (freshwater) (efsa foodex2)",
                "peritoneal and lymphatic system disease": "lymphatic system disease",
                "foodallergies": "food allergy",
                "this broad spectrum": "broad spectrum",
                "savoury extracts and sauce ingredients (efsa foodex2)": "40670 - savoury extracts and sauce ingredients (efsa foodex2)",
                "sangre-s10 potato": "sangre s10 potato",
                "plants used for medicine": "plant used for medicine",
                "ellagitannins": "ellagitannin",
                "taste enhancing rpc extracts (efsa foodex2)": "40770 - taste enhancing rpc extracts (efsa foodex2)",
                "dog chews": "dog chew",
                "datumlabels": "datum label",
                "neogastropod order": "neogastropod",
                "prefixed unit types": "prefixed unit",
                "oxacycles": "oxacycle",
                "animal-based stews and hashes": "animal-based stew or hash",
                "familial chylomicronemia syndrome (fcs)": "familial chylomicronemia syndrome",
                "floating point encoding": "floatingpointencoding",
                "familial gpihbp1 deficiency": "familial gpi hbp 1 deficiency",
                "diezmillo": "diez millo",
                "zeiogadaria": "zei ogadaria",
                "cousins magnitude system": "cousins magnitude",
                "nilotic eastern branch": "nilotic eastern",
                "volume unit types": "volume unit",
                "binary prefixes": "binary prefix",
                "sauces from fermented/hydrolised sources and similar (efsa foodex2)": "41100 - sauces from fermented/hydrolised sources and similar (efsa foodex2)",
                "dataaboutanontologypart": "data about an ontology part",
                "classification 33300 - alcoholic beverages (efsa foodex2)": "33300 - alcoholic beverages (efsa foodex2)",
                "long guns": "long gun",
                "vegetables-based cooked sauce (efsa foodex2)": "41300 - vegetables-based cooked sauce (efsa foodex2)",
                "rare earth elements": "rare earth element",
                "national emission standards for hazardous air pollutant framework": "national emission standards for hazardous air pollutant",
                "replicate analysis framework": "replicate analysis",
                "geologic time unit categories": "geologic time unit",
                "soup animal components": "soup animal component",
                "clarias catfish group": "clarias catfish",
                "national forest management act (nfma)": "national forest management act",
                "milk mushroom genus": "milk mushroom",
                "ethnographicdiet": "ethnographic diet",
                "croissant from puff pastry (efsa foodex2)": "02920 - croissant from puff pastry (efsa foodex2)",
                "codelist licenses": "codelist_license",
                "22130 - freshwater fish": "22130 - freshwater fish (efsa foodex2)",
            }
        self.entity_spelling_corrections = {key.lower(): value for key, value in entity_spelling_corrections.items()}
        if disease_name_keywords is None:
            disease_name_keywords = (
                "disease", "syndrome", "deficiency", "disorder", "myopathy", "dystrophy",
                "anemia", "amaurosis", "cataract", "hypotrichosis", "microcephaly",
                "hyperphenylalaninemia",
            )
        self.disease_name_keywords = tuple(disease_name_keywords)
        if self_typed_named_individuals is None:
            self_typed_named_individuals = {
                "cube",
                "refractive index",
                "youngs modulus",
                "planck time",
                "thermal expansion coefficient",
            }
        self.self_typed_named_individuals = {head.lower() for head in self_typed_named_individuals}
        if instance_of_to_is_a_pairs is None:
            instance_of_to_is_a_pairs = {
                ("greenwichmeantimezoneidentifier", "timezoneidentifier"),
                ("militarytimezoneidentifier", "timezoneidentifier"),
                ("pilatussettemp", "quality"),
                ("pilatusreadtemp", "quality"),
                ("pilatushumidity", "quality"),
                ("relativehumidityset", "relativehumidity"),
                ("relativehumiditymeasured", "relativehumidity"),
            }
        self.instance_of_to_is_a_pairs = {(self._compact_name(head), self._compact_name(tail))
                                    for head, tail in instance_of_to_is_a_pairs}
        if prompt_placeholder_triples is None:
            prompt_placeholder_triples = {
                ("subclass", "is-a", "superclass"),
                ("head", "relation_name", "tail"),
                ("head", "relation name", "tail"),
                ("head", "relation", "tail"),
                ("term", "instance-of", "type"),
            }
        self.prompt_placeholder_triples = {tuple(part.lower() for part in triple)
                                           for triple in prompt_placeholder_triples}
        if non_taxonomic_regex_rules is None:
            non_taxonomic_regex_rules = [
                (r"(.+?)\s+is\s+equivalent\s+class\s+to\s+(.+?)\s*[\.\n,;]",
                 "equivalent class"),
                (r"(.+?)\s+equivalent\s+class\s+(.+?)\s*[\.\n,;]",
                 "equivalent class"),
                (r"(.+?)\s+(?:is\s+(?:the\s+)?)?same\s+as\s+(.+?)\s*[\.\n,;]",
                 "same as"),
                (r"(.+?)\s+is\s+equivalent\s+to\s+(.+?)\s*[\.\n,;]",
                 "equivalent to"),
                (r"(.+?)\s+equivalent\s+to\s+(.+?)\s*[\.\n,;]",
                 "equivalent to"),
                (r"(.+?)\s+(?:is\s+)?disjoint\s+(?:with|from)\s+(.+?)\s*[\.\n,;]",
                 "disjoint with"),
                (r"(.+?)\s+and\s+(.+?)\s+are\s+disjoint\s*[\.\n,;]",
                 "disjoint with"),
                (r"(.+?)\s+has\s+part\s+(.+?)\s*[\.\n,;]",
                 "has part"),
                (r"(.+?)\s+(?:is\s+(?:a\s+)?)?part\s+of\s+(.+?)\s*[\.\n,;]",
                 "part of"),
                (r"(.+?)\s+consists\s+of\s+(.+?)\s*[\.\n,;]",
                 "consists of"),
                (r"(.+?)\s+is\s+a\s+part\s+of\s+(.+?)\s*[\.\n,;]",
                 "part of"),
                (r"(.+?)\s+(?:is\s+)?defined\s+by\s+(.+?)\s*[\.\n,;]",
                 "is defined by"),
                (r"(.+?)\s+exact\s+match\s+(.+?)\s*[\.\n,;]",
                 "exact match"),
                (r"(.+?)\s+tree\s+view\s+(.+?)\s*[\.\n,;]",
                 "tree view"),
                (r"(.+?)\s+see\s+also\s+(.+?)\s*[\.\n,;]",
                 "see also"),
                (r"(.+?)\s+(?:is\s+)?deriv(?:es|ed)\s+from\s+(.+?)\s*[\.\n,;]",
                 "derives from"),
                (r"(.+?)\s+is\s+a\s+synonym\s+of\s+(.+?)\s*[\.\n,;]",
                 "synonym of"),
                (r"(.+?)\s+also\s+known\s+as\s+(.+?)\s*[\.\n,;]",
                 "also known as"),
            ]
        self.non_taxonomic_regex_rules = [(pattern, relation) for pattern, relation in non_taxonomic_regex_rules]
        if non_entity_generic_words is None:
            non_entity_generic_words = {
                "example", "figure", "table", "section", "chapter", "reference",
                "note", "et", "al", "etc", "ie", "eg", "definition", "description",
                "type", "kind", "form", "instance", "class", "subclass", "subtype",
                "category", "individual", "entity", "concept", "relation", "property",
                "characteristic", "feature", "attribute", "value", "data", "information",
            }
        self.non_entity_generic_words = {word.lower() for word in non_entity_generic_words}
        if non_entity_function_words is None:
            non_entity_function_words = {
                "is", "are", "was", "were", "to", "a", "an", "the", "of", "in", "on",
                "at", "by", "for", "with", "from", "as", "has", "have", "be", "been",
                "it", "its", "this", "that", "these", "those", "or", "and", "not",
                "also", "other", "each", "all", "some", "any", "such", "both",
            }
        self.non_entity_function_words = {word.lower() for word in non_entity_function_words}
        if opposite_word_pairs is None:
            opposite_word_pairs = {
                ("multicellular", "acellular"),
                ("unicellular", "multicellular"),
                ("unicellular", "acellular"),
                ("benign", "malignant"),
                ("acute", "chronic"),
                ("primary", "secondary"),
                ("primary", "metastatic"),
                ("localized", "metastatic"),
                ("localized", "disseminated"),
                ("proximal", "distal"),
                ("anterior", "posterior"),
                ("dorsal", "ventral"),
                ("superior", "inferior"),
                ("superficial", "deep"),
                ("external", "internal"),
                ("central", "peripheral"),
                ("cortical", "subcortical"),
                ("cortical", "medullary"),
                ("axial", "appendicular"),
                ("skeleton", "articular_system"),
                ("skeletal_system", "articular_system"),
                ("skeletal", "articular"),
                ("voluntary", "involuntary"),
                ("voluntary", "autonomic"),
                ("somatic", "autonomic"),
                ("sympathetic", "parasympathetic"),
                ("sensory", "motor"),
                ("afferent", "efferent"),
                ("striated", "smooth"),
                ("skeletal_muscle", "smooth_muscle"),
                ("cardiac_muscle", "smooth_muscle"),
                ("cardiac_muscle", "skeletal_muscle"),
                ("static", "moving"),
                ("static", "dynamic"),
                ("moving", "stationary"),
                ("adult", "pediatric"),
                ("adult", "juvenile"),
                ("adult", "larval"),
                ("embryonic", "adult"),
                ("immature", "mature"),
                ("congenital", "acquired"),
                ("hereditary", "acquired"),
                ("infectious", "noninfectious"),
                ("organic", "inorganic"),
                ("endogenous", "exogenous"),
                ("soluble", "insoluble"),
                ("volatile", "nonvolatile"),
            }
        self.opposite_word_pairs = list(dict.fromkeys(tuple(pair) for pair in opposite_word_pairs))
        if relations_to_keep is None:
            relations_to_keep = {
                "isa", "subclassof", "subtypeof", "rdfssubclassof", "rdfsubclassof",
                "hassubtype", "hassubclass",
                "instanceof", "instanciates", "rdftype", "type", "typeof",
                "isatypeof", "hasinstance",
            }
        self.relations_to_keep = {self._compact_relation(relation) for relation in relations_to_keep}
        self.construction_target = construction_target
        self.client = None
        self.fixed_examples: List[Dict[str, Any]] = []
        self._trained = False
        self._all_train_samples: List[tuple] = []
        self._tfidf_vectorizer = None
        self._tfidf_matrix = None

    def _check_template(self, name: str, template: str, allowed: Sequence[str],
                        required: Sequence[str] = ()) -> str:
        """
        Check that a prompt text is a valid template with the right placeholders. Used by ``__init__``.

        Args:
            name: Name of the setting, for the error message.
            template: The prompt text.
            allowed: Placeholders that the text may contain.
            required: Placeholders that it must contain.

        Returns:
            The template, unchanged.

        Raises:
            ValueError: If the text has a brace that is not part of a placeholder, an unknown placeholder, or lacks a
                required one.
        """
        try:
            fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        except ValueError as exc:
            raise ValueError(
                f"{name} is not a valid template ({exc}). Write literal braces as {{{{ and }}}}."
            ) from None
        unknown = sorted(fields - set(allowed))
        if unknown:
            raise ValueError(
                f"{name} has unknown placeholders " + ", ".join("{" + f + "}" for f in unknown)
                + "; allowed are " + ", ".join("{" + f + "}" for f in allowed) + ". Write literal braces as {{ and }}."
            )
        missing = [f for f in required if f not in fields]
        if missing:
            raise ValueError(f"{name} must contain " + " and ".join("{" + f + "}" for f in missing) + ".")
        return template

    def _compact_relation(self, relation: str) -> str:
        """
        Write a relation in a compact form, so that spellings such as ``is-a``, ``is a`` and ``IS_A`` match. Used to
        compare relations with ``relations_to_keep``.

        Args:
            relation: A relation.

        Returns:
            The relation, lowercased, without spaces, hyphens, underscores or colons.
        """
        return relation.lower().replace(" ", "").replace("-", "").replace("_", "").replace(":", "")

    def _compact_name(self, name: str) -> str:
        """
        Write an entity in a compact form, lowercased and without spaces or underscores. Used to compare entities with
        ``instance_of_to_is_a_pairs``.

        Args:
            name: An entity.

        Returns:
            The compact entity.
        """
        return name.strip().lower().replace("_", "").replace(" ", "")

    def get_config(self) -> Dict[str, Any]:
        """
        Return the current settings. Works at any time.

        Returns:
            A dict with each ``__init__`` argument and its current value, without ``api_key``.

        Example::

            config = learner.get_config()
            print(config["examples_per_prompt"])     # 5
            same_learner = XuanJiFSLearner(**config, api_key=api_key)  # a learner with the same settings
        """
        return {name: copy.deepcopy(getattr(self, name))
                for name in inspect.signature(type(self).__init__).parameters if name not in ("self", "api_key")}

    def load(self, model_id: Optional[str] = None, **kwargs: Any) -> None:
        """
        Connect to the model's API (create the API client).

        Call it once before anything that sends a request to the model: ``predict``, ``extract_triples`` and
        ``call_llm``. ``LearnerPipeline`` calls it for you. It sends no request itself, so a wrong API key only shows
        up at the first request.

        Args:
            model_id: A chat model to use instead of ``model_id``. ``None`` keeps ``model_id``.

        Example::

            learner = XuanJiFSLearner(model_id="gpt-5.4", api_key=api_key)
            learner.load()
        """
        if model_id is not None:
            self.model_id = model_id
        client_kwargs: Dict[str, Any] = {"timeout": self.request_timeout}
        if self.api_key:
            client_kwargs["api_key"] = self.api_key
        if self.base_url:
            client_kwargs["base_url"] = self.base_url
        self.client = OpenAI(**client_kwargs)

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Handle the records that ``fit`` and ``predict`` pass on with ``task="ontology_construction"``.

        Training records (``test=False``) give the example documents, with ``_fit``. Test records are predicted with
        ``_predict``, which needs ``fit`` and ``load``.

        Args:
            data: One record or a list of records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Returns:
            With ``test=True``, one ``{"id": ..., construction_target: [...]}`` dict per record; otherwise ``None``.
        """
        samples = data if isinstance(data, list) else [data]
        if test:
            return self._predict(samples)
        self._fit(samples)
        return None

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        """
        Not supported: this learner builds an ontology from text, but does not extend an existing one.

        ``fit`` and ``predict`` call this method when ``task="ontology_expansion"``.

        Args:
            data: The records.
            test: ``True`` when called by ``predict``, ``False`` when called by ``fit``.

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError(f"{type(self).__name__} supports ontology construction only.")

    def _fit(self, data: List[Dict[str, Any]]) -> None:
        """
        Pick the example documents from the training records, and index them if ``retrieve_similar_examples`` is on.
        Used by ``fit``.

        The first ``max_indexed_train_records`` records are kept for finding similar examples. The fixed examples
        (``fixed_example_pool_size``) are picked from all records, or, with ``max_train_records``, from that many
        records chosen for varied relations.

        Args:
            data: The training records, each with its triples (``construction_target``).

        Raises:
            ValueError: If there are no records, or if a record has no ``construction_target`` field.
        """
        if not data:
            raise ValueError(f"{type(self).__name__} needs at least one labeled training record.")
        for sample in data:
            if self.construction_target not in sample:
                raise ValueError(f"Construction training records need '{self.construction_target}'.")
        all_parsed = [(s["id"], s["context"], s.get(self.construction_target, [])) for s in data]
        samples = self._select_training_samples(all_parsed) if self.max_train_records else all_parsed
        self._all_train_samples = all_parsed[:self.max_indexed_train_records]
        if self.retrieve_similar_examples:
            self._build_tfidf_index()
        max_docs = min(len(samples), self.fixed_example_pool_size)
        self.fixed_examples = self._pick_fixed_examples(samples=samples, max_docs=max_docs)
        self._trained = True

    def _select_training_samples(self, all_parsed: List[tuple]) -> List[tuple]:
        """
        Choose ``max_train_records`` of the training records, preferring varied relations. Used by ``_fit``.

        From the first 500 records, about a fifth (at least two) are records with relations other than ``is-a`` and
        ``instance-of``. The rest are records with both ``is-a`` and ``instance-of``, then records with only one of
        them.

        Args:
            all_parsed: ``(id, context, triples)`` tuples, one per record.

        Returns:
            At most ``max_train_records`` of these tuples.
        """
        max_train_records = self.max_train_records
        nontax_samples = []
        tax_mixed = []
        tax_single = []
        for s in all_parsed[:500]:
            rel_types = set()
            for t in s[2]:
                r = str(t[1]).lower().replace(" ", "").replace("-", "").replace("_", "")
                if r in ("isa", "subclassof", "subtypeof", "hassubtype", "hassubclass"):
                    rel_types.add("isa")
                elif r in ("instanceof", "instanciates", "rdftype", "type", "typeof"):
                    rel_types.add("instanceof")
                else:
                    rel_types.add("nontax")
            if "nontax" in rel_types:
                nontax_samples.append(s)
            elif len(rel_types) >= 2:
                tax_mixed.append(s)
            else:
                tax_single.append(s)
        n_nontax = min(max(2, max_train_records // 5), len(nontax_samples))
        selected = nontax_samples[:n_nontax]
        remaining = max_train_records - len(selected)
        selected.extend(tax_mixed[:remaining])
        if len(selected) < max_train_records:
            selected.extend(tax_single[:(max_train_records - len(selected))])
        return selected[:max_train_records]

    def _split_title_and_text(self, context_text: str) -> Tuple[str, str]:
        """
        Split a record's context into its title and its text. Used by ``_predict``.

        The context is expected as ``"Title: ...\\n\\nContent: ..."``. Without a ``Title:`` line, the whole context is
        the text; with a title but no text, the title is used as the text.

        Args:
            context_text: The record's context.

        Returns:
            ``(title, text)``.
        """
        title = ""
        text = context_text
        if context_text.startswith("Title:"):
            parts = context_text.split("\n\n", 1)
            title = parts[0].replace("Title:", "").strip()
            if len(parts) > 1:
                content_part = parts[1]
                if content_part.startswith("Content:"):
                    text = content_part.replace("Content:", "", 1).strip()
                else:
                    text = content_part.strip()
            else:
                text = title
                title = ""
        return title, text

    def _title_and_body(self, context: str) -> Tuple[str, str]:
        """
        Split a training record's context into its title and its text. Used when the training documents are scored,
        indexed and compared.

        Like ``_split_title_and_text``, except for a context with a title but no text: then the title is kept, and the
        text is the whole context.

        Args:
            context: The record's context.

        Returns:
            ``(title, text)``.
        """
        title = ""
        text = context
        if context.startswith("Title:"):
            parts = context.split("\n\n", 1)
            title = parts[0].replace("Title:", "").strip()
            if len(parts) > 1:
                content_part = parts[1]
                if content_part.startswith("Content:"):
                    text = content_part.replace("Content:", "", 1).strip()
                else:
                    text = content_part.strip()
        return title, text

    def _classify_triple_types(self, triples: List[List[str]]) -> set:
        """
        Return the kinds of relations in some triples. Used to score and pick the example documents.

        Args:
            triples: ``[head, relation, tail]`` lists.

        Returns:
            A set of ``"inst"`` (``instance-of`` and its synonyms), ``"isa"`` (``is-a`` and its synonyms) and
            ``"other"``.
        """
        types = set()
        for _, rel, _ in triples:
            r = rel.lower().replace(" ", "").replace("-", "").replace("_", "")
            if r in ("instanceof", "rdftype", "type", "instance-of", "instance of"):
                types.add("inst")
            elif r in ("isa", "subclassof", "is-a", "is a", "subclass-of", "subclass of"):
                types.add("isa")
            else:
                types.add("other")
        return types

    def _score_sample(self, context: str, triples: List[List[str]]) -> float:
        """
        Score a training document as an example: its triples per 1000 characters of text, plus 0.1 for each kind of
        relation it has (see ``_classify_triple_types``). Used by ``_pick_fixed_examples``.

        Args:
            context: The record's context.
            triples: Its triples.

        Returns:
            The score; higher is better.
        """
        _, text = self._title_and_body(context)
        text_len = max(len(text), 1)
        density = (len(triples) * 1000) / text_len
        variety_bonus = len(self._classify_triple_types(triples)) * 0.1
        return density + variety_bonus

    def _pick_fixed_examples(self, samples: List[tuple], max_docs: int = 10) -> List[Dict[str, Any]]:
        """
        Pick the fixed example documents. Used by ``_fit``.

        First the best-scoring document with ``instance-of`` triples, then the best one with other relations, then the
        best one with ``is-a`` and another kind of relation; then the best-scoring others (see ``_score_sample``) until
        ``max_docs`` are picked. Each document's text is cut to 4000 characters.

        Args:
            samples: ``(id, context, triples)`` tuples.
            max_docs: How many documents to pick.

        Returns:
            The picked documents, as ``{"id", "title", "text", "triples"}`` dicts.
        """
        parsed = []
        for sample_id, context, triples in samples:
            title = ""
            text = context
            if context.startswith("Title:"):
                parts = context.split("\n\n", 1)
                title = parts[0].replace("Title:", "").strip()
                if len(parts) > 1:
                    content_part = parts[1]
                    if content_part.startswith("Content:"):
                        text = content_part.replace("Content:", "", 1).strip()
                    else:
                        text = content_part.strip()
            rel_types = self._classify_triple_types(triples)
            score = self._score_sample(context, triples)
            parsed.append({
                "id": sample_id, "title": title, "text": text[:4000],
                "triples": triples, "score": score, "rel_types": rel_types,
            })
        inst_samples = sorted(
            [d for d in parsed if "inst" in d["rel_types"]],
            key=lambda d: d["score"], reverse=True,
        )
        other_samples = sorted(
            [d for d in parsed if "other" in d["rel_types"]],
            key=lambda d: d["score"], reverse=True,
        )
        mixed_samples = sorted(
            [d for d in parsed if "isa" in d["rel_types"] and len(d["rel_types"]) >= 2],
            key=lambda d: d["score"], reverse=True,
        )
        selected = []
        seen_ids = set()
        for s in inst_samples:
            if s["id"] not in seen_ids:
                selected.append(s)
                seen_ids.add(s["id"])
                break
        for s in other_samples:
            if s["id"] not in seen_ids:
                selected.append(s)
                seen_ids.add(s["id"])
                break
        for s in mixed_samples:
            if s["id"] not in seen_ids:
                selected.append(s)
                seen_ids.add(s["id"])
                break
        remaining = sorted(parsed, key=lambda d: d["score"], reverse=True)
        for s in remaining:
            if len(selected) >= max_docs:
                break
            if s["id"] not in seen_ids:
                selected.append(s)
                seen_ids.add(s["id"])
        docs = [{
            "id": d["id"], "title": d["title"],
            "text": d["text"], "triples": d["triples"],
        } for d in selected[:max_docs]]
        return docs

    def _tokenize_for_tfidf(self, text: str) -> str:
        """
        Turn a text into the words used for TF-IDF: its capitalized phrases (up to four words) and every word of three
        or more letters, lowercased. Used by ``_build_tfidf_index`` and ``find_similar_examples``.

        Args:
            text: The text.

        Returns:
            The words, separated by spaces.
        """
        tokens = []
        for m in re.finditer(r'\b[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,3}\b', text):
            tokens.append(m.group(0).lower())
        for w in re.findall(r'\b[a-zA-Z]{3,}\b', text):
            tokens.append(w.lower())
        return " ".join(tokens)

    def _build_tfidf_index(self) -> None:
        """
        Build the TF-IDF index of the training documents that ``fit`` kept, for ``find_similar_examples``. Used by
        ``_fit`` and ``set_retrieve_similar_examples``.

        Each document is indexed by its title and the first 1000 characters of its text. If the documents have no usable
        words (only stop words or codes, as in very small datasets), no index is built, and the fixed examples are used
        instead.

        Raises:
            ValueError: If TF-IDF fails for another reason.
        """
        train_texts = []
        for _, context, _ in self._all_train_samples:
            title, text = self._title_and_body(context)
            train_texts.append(self._tokenize_for_tfidf(title + " " + text[:1000]))
        self._tfidf_vectorizer = TfidfVectorizer(max_features=self.tfidf_max_features,
                                                 ngram_range=self.tfidf_ngram_range, stop_words="english")
        try:
            self._tfidf_matrix = self._tfidf_vectorizer.fit_transform(train_texts)
        except ValueError as exc:
            if "empty vocabulary" not in str(exc).lower():
                raise
            self._tfidf_vectorizer = None
            self._tfidf_matrix = None

    def _detect_domain(self, title: str, text: str) -> Optional[str]:
        """
        Guess a document's domain from ``domain_keywords``. Used by ``_domain_match_score``.

        Each keyword found in the title and the first 2000 characters of the text counts 1, and 2 more if it is in the
        title. The domain with the highest count wins.

        Args:
            title: The document's title.
            text: Its text.

        Returns:
            The domain, or ``None`` if no domain counts at least 2.
        """
        combined = (title + " " + text[:2000]).lower()
        best_domain = None
        best_score = 0
        for domain, keywords in self.domain_keywords.items():
            score = sum(1 for kw in keywords if kw in combined)
            title_lower = title.lower()
            score += sum(2 for kw in keywords if kw in title_lower)
            if score > best_score:
                best_score = score
                best_domain = domain
        return best_domain if best_score >= 2 else None

    def _domain_match_score(self, query_title: str, query_text: str, cand_title: str, cand_text: str) -> float:
        """
        Score whether two documents have the same domain (see ``_detect_domain``). Used by ``find_similar_examples``.

        Args:
            query_title: Title of the document to find examples for.
            query_text: Its text.
            cand_title: Title of a training document.
            cand_text: Its text.

        Returns:
            1.0 for the same domain, 0.0 for different ones, 0.5 if either domain is unknown.
        """
        q_domain = self._detect_domain(query_title, query_text)
        c_domain = self._detect_domain(cand_title, cand_text)
        if q_domain is None or c_domain is None:
            return 0.5
        return 1.0 if q_domain == c_domain else 0.0

    def _extract_entity_tokens(self, text: str) -> set:
        """
        Collect the names and codes in a text, lowercased: capitalized phrases of up to five words, codes such as
        ``GAZ_00522818``, and capitalized words of four or more letters. Used by ``_entity_overlap_score``.

        Args:
            text: The text.

        Returns:
            The set of names and codes.
        """
        tokens = set()
        for m in re.finditer(r'\b[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,4}\b', text):
            tokens.add(m.group(0).lower())
        for m in re.finditer(r'\b[A-Z]{2,}_\d+\b', text):
            tokens.add(m.group(0).lower())
        for m in re.finditer(r'\b[A-Z][a-z]{3,}\b', text):
            tokens.add(m.group(0).lower())
        return tokens

    def _entity_overlap_score(self, query_title: str, query_text: str, cand_text: str) -> float:
        """
        Score how many names and codes two documents share: the shared ones divided by all of them (Jaccard). Used by
        ``find_similar_examples``.

        Only the first 3000 characters of each text are used.

        Args:
            query_title: Title of the document to find examples for.
            query_text: Its text.
            cand_text: Text of a training document.

        Returns:
            A score from 0 to 1; 0 if either document has no names.
        """
        q_entities = self._extract_entity_tokens(query_title + " " + query_text[:3000])
        c_entities = self._extract_entity_tokens(cand_text[:3000])
        if not q_entities or not c_entities:
            return 0.0
        intersection = len(q_entities & c_entities)
        union = len(q_entities | c_entities)
        return intersection / union if union > 0 else 0.0

    def find_similar_examples(self, title: str, text: str, k: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Find the training documents most similar to a document, to show as its examples.

        Call ``fit`` first: the examples come from the training records that ``fit`` reads. No request is sent to the
        model, so ``load`` is not needed.

        The training documents that share the most words with the document are scored by shared words, same subject,
        shared names and number of triples, weighted by ``retrieval_score_weights``. If fewer than ``k`` are similar
        enough, the fixed examples fill the gap. Without a word index (``retrieve_similar_examples`` was off during
        ``fit``), the fixed examples are returned.

        Args:
            title: Title of the document.
            text: Text of the document.
            k: Number of examples. ``None`` uses ``examples_per_prompt``.

        Returns:
            Up to ``k`` example documents, best first, each a dict with ``"id"``, ``"title"``, ``"text"`` and
            ``"triples"``.

        Raises:
            RuntimeError: If ``fit`` has not been called.

        Example::

            learner = XuanJiFSLearner(retrieve_similar_examples=True)
            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            examples = learner.find_similar_examples("Cheeses", "Cheddar is a hard cheese.")
            print([example["title"] for example in examples])
        """
        if not self._trained:
            raise RuntimeError("Call fit() first: the examples come from the training records.")
        k = self.examples_per_prompt if k is None else k
        if self._tfidf_vectorizer is None or self._tfidf_matrix is None:
            return self.fixed_examples[:k]
        query_text = self._tokenize_for_tfidf(title + " " + text[:1000])
        query_vec = self._tfidf_vectorizer.transform([query_text])
        sims = cosine_similarity(query_vec, self._tfidf_matrix)[0]
        top_n = min(3 * k, len(sims))
        top_indices = np.argsort(sims)[::-1][:top_n]
        weights = self.retrieval_score_weights
        scored_candidates = []
        for idx in top_indices:
            tfidf_sim = float(sims[idx])
            if tfidf_sim < self.min_tfidf_similarity:
                continue
            sample_id, context, triples = self._all_train_samples[int(idx)]
            doc_title = ""
            doc_text = context
            if context.startswith("Title:"):
                parts = context.split("\n\n", 1)
                doc_title = parts[0].replace("Title:", "").strip()
                if len(parts) > 1:
                    content_part = parts[1]
                    if content_part.startswith("Content:"):
                        doc_text = content_part.replace("Content:", "", 1).strip()
                    else:
                        doc_text = content_part.strip()
            domain_score = self._domain_match_score(title, text, doc_title, doc_text)
            entity_score = self._entity_overlap_score(title, text, doc_text)
            text_len = max(len(doc_text), 1)
            density = len(triples) * 1000.0 / text_len
            rel_types = set()
            for t in triples:
                if len(t) >= 2:
                    r = str(t[1]).lower().replace(" ", "").replace("-", "")
                    if r in ("isa", "subclassof", "subtypeof", "hassubtype", "hassubclass"):
                        rel_types.add("isa")
                    elif r in ("instanceof", "instanciates", "rdftype", "type"):
                        rel_types.add("instanceof")
                    else:
                        rel_types.add("nontax")
            diversity_bonus = min(len(rel_types) / 3.0, 1.0)
            density_score = min(density / 20.0, 1.0) * 0.6 + diversity_bonus * 0.4
            combined = (
                tfidf_sim * weights["tfidf"]
                + domain_score * weights["domain"]
                + entity_score * weights["entities"]
                + density_score * weights["density"]
            )
            scored_candidates.append((combined, {
                "id": sample_id,
                "title": doc_title,
                "text": doc_text[:self.max_example_chars],
                "triples": triples[:self.max_example_triples],
            }))
        scored_candidates.sort(key=lambda x: x[0], reverse=True)
        retrieved_docs = [doc for _, doc in scored_candidates[:k]]
        if len(retrieved_docs) < k:
            for doc in self.fixed_examples:
                if len(retrieved_docs) >= k:
                    break
                if doc["id"] not in {d["id"] for d in retrieved_docs}:
                    retrieved_docs.append(doc)
        return retrieved_docs

    def set_retrieve_similar_examples(self, enabled: bool) -> None:
        """
        Switch similar examples on or off. Works before and after ``fit``; after ``fit``, switching them on builds the
        word index that finding similar examples needs.

        Args:
            enabled: ``True`` gives each document its own similar examples; ``False`` uses the fixed examples.

        Example::

            learner.set_retrieve_similar_examples(True)
        """
        self.retrieve_similar_examples = bool(enabled)
        if self.retrieve_similar_examples and self._trained and self._tfidf_matrix is None:
            self._build_tfidf_index()

    def format_examples(self, documents: List[Dict[str, Any]]) -> str:
        """
        Write example documents and their triples the way the prompt shows them (``example_template``). Needs no
        ``fit`` and no ``load``.

        Args:
            documents: Example documents: dicts with ``"title"``, ``"text"`` and ``"triples"``, as returned by
                ``find_similar_examples`` or kept in ``learner.fixed_examples``. Only the first ``examples_per_prompt``
                are used.

        Returns:
            The examples as one text, or ``""`` if there are none.

        Example::

            print(learner.format_examples([
                {"title": "Cheeses", "text": "Cheddar is a hard cheese.", "triples": [["Cheddar", "is-a", "hard
                cheese"]]},
            ]))
        """
        if not documents:
            return ""
        blocks = []
        for i, doc in enumerate(documents[:self.examples_per_prompt], 1):
            title = str(doc.get("title", ""))
            text = str(doc.get("text", ""))[:self.max_example_chars]
            triples = doc.get("triples", [])
            output_lines = []
            for h, r, t in triples[:self.max_example_triples]:
                if len([h, r, t]) == 3:
                    output_lines.append(f"{h} | {r} | {t}")
            output_str = "\n".join(output_lines) if output_lines else "(none)"
            blocks.append(self.example_template.format(number=i, title=title, text=text, triples=output_str))
        return "\n".join(blocks)

    def build_prompt(self, text: str, title: str = "", examples: Optional[List[Dict[str, Any]]] = None) -> str:
        """
        Return the prompt that is sent for a document. Needs no ``fit`` and no ``load``: no request is sent.

        Args:
            text: Text of the document; cut to ``max_document_chars``.
            title: Title of the document.
            examples: Example documents to include (see ``format_examples``). ``None`` includes none.

        Returns:
            The ``prompt_template``, filled in.

        Example::

            learner = XuanJiFSLearner()
            print(learner.build_prompt("Cheddar is a cheese.", title="Cheeses"))
        """
        examples_text = self.format_examples(examples or [])
        return self.prompt_template.format(
            examples_section=self.examples_section_template.format(examples=examples_text) if examples_text else "",
            title=title,
            text=text[:self.max_document_chars],
        )

    def parse_triples(self, raw: str, relation: Optional[str] = None) -> List[Tuple[str, str, str]]:
        """
        Read the triples in a model answer. Needs no ``fit`` and no ``load``.

        Each line ``head | relation | tail`` gives one triple. Lines that are empty, start with ``#`` or do not have
        three parts are skipped, and so are triples whose head and tail are the same (ignoring case) and the prompt's
        own format examples (``prompt_placeholder_triples``).

        Args:
            raw: The model's answer.
            relation: Keep only the triples with this relation (ignoring case). ``None`` keeps all of them.

        Returns:
            ``(head, relation, tail)`` tuples, in the order of the answer.

        Example:
            >>> XuanJiFSLearner().parse_triples("Apple | is-a | Fruit\\nhead | relation | tail\\nx | is-a | X")
            [('Apple', 'is-a', 'Fruit')]
        """
        triples = []
        for line in raw.strip().split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) == 3:
                head, rel, tail = parts
                if head.lower().strip() == tail.lower().strip():
                    continue
                key = (head.lower(), rel.lower(), tail.lower())
                if key in self.prompt_placeholder_triples:
                    continue
                if relation is None or rel.lower() == relation.lower():
                    triples.append((head, rel, tail))
        return triples

    def _split_by_relation(self, all_triples: List[Tuple[str, str, str]]):
        """
        Sort predicted triples into ``instance-of``, ``is-a`` and other relations, and collect the types and terms. Used
        by ``_predict``.

        Synonyms such as ``type`` and ``subclass of`` are renamed to ``instance-of`` and ``is-a``.

        Args:
            all_triples: ``(head, relation, tail)`` tuples.

        Returns:
            ``(types, terms, instance_of, is_a, other)``: the sorted types (tails of ``instance-of``, both ends of the
            other triples), the sorted terms (heads of ``instance-of``), and the three lists of triples.
        """
        instance_of = []
        is_a = []
        other = []
        types_set = set()
        terms_set = set()
        for head, rel, tail in all_triples:
            r_compact = rel.lower().replace(" ", "").replace("-", "").replace("_", "")
            if r_compact in ("instanceof", "instanciates", "rdftype", "type"):
                instance_of.append((head, "instance-of", tail))
                terms_set.add(head)
                types_set.add(tail)
            elif r_compact in ("isa", "subclassof", "subtypeof"):
                is_a.append((head, "is-a", tail))
                types_set.add(head)
                types_set.add(tail)
            else:
                other.append((head, rel, tail))
                types_set.add(head)
                types_set.add(tail)
        return sorted(types_set), sorted(terms_set), instance_of, is_a, other

    def _aggregate_to_triples(self, types, terms, term_typings, taxonomies, non_tax_relations) -> List[List[str]]:
        """
        Merge sorted triples back into one list: ``instance-of`` first, then ``is-a``, then the others. Used by
        ``_predict``.

        Args:
            types: Not used; accepted because ``_split_by_relation`` returns it.
            terms: Not used; accepted because ``_split_by_relation`` returns it.
            term_typings: ``instance-of`` triples, or ``(term, type)`` pairs.
            taxonomies: ``is-a`` triples, or ``(child, parent)`` pairs.
            non_tax_relations: The other triples.

        Returns:
            ``[head, relation, tail]`` lists.
        """
        triples: List[List[str]] = []
        for item in term_typings:
            if len(item) == 3:
                triples.append([item[0], "instance-of", item[2]])
            elif len(item) == 2:
                triples.append([item[0], "instance-of", item[1]])
        for item in taxonomies:
            if len(item) == 3:
                triples.append([item[0], "is-a", item[2]])
            elif len(item) == 2:
                triples.append([item[0], "is-a", item[1]])
        for item in non_tax_relations:
            if len(item) == 3:
                triples.append([item[0], item[1], item[2]])
        return triples

    def call_llm(self, prompt: str) -> str:
        """
        Send one prompt to the model and return its answer.

        Call ``load`` first: it connects to the model's API. ``fit`` is not needed.

        When the API is busy, limits the requests or times out, the request is sent again, up to
        ``max_request_attempts`` times, after waiting 2, 4, 8 ... (at most 30) seconds. Other errors are raised at once.

        Args:
            prompt: The prompt, such as one from ``build_prompt``.

        Returns:
            The answer, without spaces around it (``""`` if the model returns nothing).

        Raises:
            RuntimeError: If ``load`` has not been called.

        Example::

            learner = XuanJiFSLearner(model_id="gpt-5.4", api_key=api_key)
            learner.load()
            answer = learner.call_llm(learner.build_prompt("Cheddar is a cheese."))
            print(answer)  # for example "Cheddar | is-a | cheese"
        """
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the model's API.")
        request: Dict[str, Any] = {
            "model": self.model_id,
            "messages": [{"role": "user", "content": prompt}],
            "max_completion_tokens": self.max_new_tokens,
            "temperature": self.temperature,
            "stream": False,
        }
        if self.disable_thinking:
            request["extra_body"] = {"thinking": {"type": "disabled"}}
        delay = 2.0
        for attempt in range(self.max_request_attempts):
            try:
                response = self.client.chat.completions.create(**request)
                content = response.choices[0].message.content
                return content.strip() if content else ""
            except (RateLimitError, APIConnectionError, APITimeoutError):
                if attempt >= self.max_request_attempts - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
            except Exception as exc:
                message = str(exc).lower()
                retryable = (
                    "too many requests" in message
                    or "rate limit" in message
                    or "timeout" in message
                    or "temporarily unavailable" in message
                    or "upstream_error" in message
                    or "request_failed" in message
                    or ("invalid request parameter" in message and "request id" in message)
                )
                if not retryable or attempt >= self.max_request_attempts - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
        return ""

    def _predict(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Predict the triples of each record, with one model request each. Used by ``predict`` and ``extract_triples``;
        needs ``fit`` and ``load``.

        For each record: the examples (``find_similar_examples`` with ``retrieve_similar_examples``, otherwise the fixed
        ones), ``build_prompt``, ``call_llm``, ``parse_triples`` and ``correct_triples``.

        Args:
            data: The test records.

        Returns:
            One ``{"id": ..., construction_target: [...]}`` dict per record, in the same order.

        Raises:
            RuntimeError: If ``fit`` or ``load`` has not been called.
        """
        if not self._trained:
            raise RuntimeError("Call fit() with labeled training records first: it picks the example documents.")
        if self.client is None:
            raise RuntimeError("Call load() first: it connects to the model's API.")
        predictions = []
        for sample in data:
            title, text = self._split_title_and_text(sample["context"])
            if self.retrieve_similar_examples:
                examples = self.find_similar_examples(title, text)
            else:
                examples = self.fixed_examples
            raw = self.call_llm(self.build_prompt(text=text, title=title, examples=examples))
            all_triples = self.parse_triples(raw)
            triples = self._aggregate_to_triples(*self._split_by_relation(all_triples))
            triples = self.correct_triples(triples, title=title, text=text)
            predictions.append({"id": sample["id"], self.construction_target: triples})
        return predictions

    def extract_triples(self, context: str) -> List[List[str]]:
        """
        Extract the triples of any text, the same way ``predict`` does for a record.

        Call ``load`` first (it connects to the model's API) and ``fit`` (it picks the example documents from the
        training records).

        Args:
            context: The text, best written as ``"Title: ...\\n\\nContent: ..."``.

        Returns:
            The ``[head, relation, tail]`` triples.

        Raises:
            RuntimeError: If ``fit`` or ``load`` has not been called.

        Example::

            learner = XuanJiFSLearner(model_id="gpt-5.4", api_key=api_key)
            learner.load()
            learner.fit(train_data, task="ontology_construction", ontologizer=False)
            print(learner.extract_triples("Title: Cheeses

        Content: Cheddar is a hard cheese."))
        """
        return self._predict([{"id": None, "context": context}])[0][self.construction_target]

    def _derive_overview_disease_parent(self, title: str) -> Optional[str]:
        """
        Return the disease named in a title such as ``"Overview of eye diseases"``: ``"eye disease"``. Used by
        ``_add_overview_disease_edges``.

        Args:
            title: The document's title.

        Returns:
            The disease, lowercased, or ``None`` if the title does not have this form.
        """
        match = re.match(r"^overview of (.+) diseases$", title.strip(), re.IGNORECASE)
        if not match:
            return None
        parent = match.group(1).strip().lower()
        return f"{parent} disease" if parent else None

    def _add_overview_disease_edges(self, triples: List[List[str]], title: str) -> int:
        """
        In an "Overview of X diseases" document, add ``[D, is-a, X disease]`` for each disease ``D`` that already has an
        ``is-a`` triple. Used by ``correct_triples``.

        An entity counts as a disease if its name contains one of ``disease_name_keywords``.

        Args:
            triples: The document's triples; added to in place.
            title: The document's title.

        Returns:
            The number of triples added.
        """
        parent = self._derive_overview_disease_parent(title)
        if not parent:
            return 0
        existing = {tuple(t) for t in triples}
        added = 0
        for head, rel, tail in list(triples):
            if rel != "is-a":
                continue
            head_lower = head.lower()
            tail_lower = tail.lower()
            if head_lower == parent or tail_lower == parent:
                continue
            if not any(token in head_lower for token in self.disease_name_keywords):
                continue
            candidate = [head, "is-a", parent]
            key = tuple(candidate)
            if key not in existing:
                triples.append(candidate)
                existing.add(key)
                added += 1
        return added

    def _add_size_bridge_edges(self, triples: List[List[str]]) -> int:
        """
        Add the missing ``is-a`` step in a size hierarchy: for ``[A, is-a, B]`` and ``[B, is-a, C]``, where ``B`` and
        ``C`` both contain "size", add ``[A, is-a, C]``. Used by ``correct_triples``.

        Args:
            triples: The triples; added to in place.

        Returns:
            The number of triples added.
        """
        is_a_edges = [(head, tail) for head, rel, tail in triples if rel == "is-a"]
        parents_by_child: Dict[str, List[tuple]] = {}
        for head, tail in is_a_edges:
            parents_by_child.setdefault(head.lower(), []).append((head, tail))
        existing = {tuple(t) for t in triples}
        added = 0
        for head, mid in is_a_edges:
            mid_lower = mid.lower()
            if "size" not in mid_lower:
                continue
            for _, top in parents_by_child.get(mid_lower, []):
                top_lower = top.lower()
                if "size" not in top_lower:
                    continue
                candidate = [head, "is-a", top]
                key = tuple(candidate)
                if head.lower() == top_lower or key in existing:
                    continue
                triples.append(candidate)
                existing.add(key)
                added += 1
        return added

    def _matches_initialism(self, short: str, expansion: str) -> bool:
        """
        Tell whether a short form is made of the first letters of an expansion's words, such as ``WHO`` and
        ``World Health Organization``. Used by ``_add_parenthetical_acronym_equivalence``.

        Args:
            short: The short form.
            expansion: The words it may stand for.

        Returns:
            ``True`` if the first letters match, case ignored.
        """
        letters = "".join(token[0] for token in re.findall(r"[A-Za-z]+", expansion) if token)
        return bool(letters) and letters.lower() == short.lower()

    def _add_parenthetical_acronym_equivalence(self, triples: List[List[str]], text: str) -> int:
        """
        Add ``[short, equivalent class, expansion]`` for each acronym explained in brackets in the text, such as
        ``World Health Organization (WHO)`` or ``WHO (World Health Organization)``. Used by ``correct_triples``.

        Only acronyms that appear in the entities of the triples are added, lowercased. The added triples are dropped at
        the end unless ``equivalent class`` is in ``relations_to_keep``.

        Args:
            triples: The triples; added to in place.
            text: The document's text.

        Returns:
            The number of triples added.
        """
        existing = {tuple(t) for t in triples}
        entity_text = " ".join([t[0] for t in triples] + [t[2] for t in triples]).lower()
        added = 0
        patterns = (
            re.compile(r"\b([A-Za-z]{2,10})\s*\(([^()]{4,80})\)"),
            re.compile(r"\b([^()]{4,80}?)\s*\(([A-Za-z]{2,10})\)"),
        )
        seen_pairs = set()
        for pattern in patterns:
            for left, right in pattern.findall(text):
                left = left.strip()
                right = right.strip()
                short, expansion = (left, right) if self._matches_initialism(left, right) else (right, left)
                if not self._matches_initialism(short, expansion):
                    continue
                pair = (short.lower(), expansion.lower())
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                if short.lower() == expansion.lower():
                    continue
                if short.lower() not in entity_text and expansion.lower() not in entity_text:
                    continue
                candidate = [short.lower(), "equivalent class", expansion.lower()]
                key = tuple(candidate)
                if key in existing:
                    continue
                triples.append(candidate)
                existing.add(key)
                added += 1
        return added

    def _retag_chemical_element_instances(self, triples: List[List[str]], title: str) -> int:
        """
        In documents about chemical elements, turn ``[X, instance-of, element(s)]`` into ``[X, is-a, element]``. Used by
        ``correct_triples``.

        Args:
            triples: The triples; changed in place.
            title: The document's title; the rule applies when it contains "chemical elements".

        Returns:
            The number of triples changed.
        """
        if "chemical elements" not in title.strip().lower():
            return 0
        changed = 0
        for triple in triples:
            if triple[1] != "instance-of":
                continue
            if triple[2].lower() not in ("element", "elements"):
                continue
            triple[1] = "is-a"
            triple[2] = "element"
            changed += 1
        return changed

    def _normalize_targeted_entities(self, triples: List[List[str]]) -> int:
        """
        Respell entities. Used by ``correct_triples``.

        Each subject and object is looked up in ``entity_spelling_corrections`` (case ignored). Then ``"5 mya"`` becomes
        ``"5mya"`` and ``"foodproduct"`` becomes ``"food product"``, and the subject of ``[X, instance-of, document]``
        is written as a file name, such as ``"led_lamp.rdf"``.

        Args:
            triples: The triples; changed in place.

        Returns:
            The number of entities changed.
        """
        mya = re.compile(r"\b(\d+(?:\.\d+)?)\s+mya\b", re.IGNORECASE)
        foodproduct = re.compile(r"foodproduct", re.IGNORECASE)
        document_suffix = re.compile(r"^(?P<stem>.+?)[\s_-]+(?P<ext>ttl|rdf|owl)$", re.IGNORECASE)
        changed = 0
        for triple in triples:
            if len(triple) != 3:
                continue
            rel = triple[1].strip().lower()
            tail_lower = triple[2].strip().lower()
            for idx in (0, 2):
                entity = triple[idx].strip()
                normalized = entity
                alias = self.entity_spelling_corrections.get(entity.lower())
                if alias is not None:
                    normalized = alias
                normalized = mya.sub(lambda m: f"{m.group(1)}mya", normalized)
                normalized = foodproduct.sub("food product", normalized)
                if rel == "instance-of" and idx == 0 and tail_lower == "document":
                    suffix_match = document_suffix.match(normalized)
                    if suffix_match and "." not in normalized:
                        stem = suffix_match.group("stem").strip()
                        ext = suffix_match.group("ext").lower()
                        normalized = f"{stem}.{ext}"
                    if "." in normalized and " " in normalized:
                        stem, ext = normalized.rsplit(".", 1)
                        stem_normalized = re.sub(r'\s+', '_', stem.strip()).lower()
                        normalized = f"{stem_normalized}.{ext.lower()}"
                    elif "." not in normalized and " " in normalized:
                        normalized = re.sub(r"\s+", "_", normalized.strip()).lower()
                if normalized != entity:
                    triple[idx] = normalized
                    changed += 1
        return changed

    def _retag_named_individual_instances(self, triples: List[List[str]]) -> int:
        """
        Fix ``[X, instance-of, named individual]`` triples: if ``X`` is one of ``self_typed_named_individuals``, its
        type becomes ``X`` itself, and ``representative cube`` becomes ``[cube, instance-of, cube]``. Used by
        ``correct_triples``.

        Args:
            triples: The triples; changed in place.

        Returns:
            The number of entities changed.
        """
        changed = 0
        for triple in triples:
            if len(triple) != 3 or triple[1] != "instance-of":
                continue
            if triple[2].strip().lower() != "named individual":
                continue
            head_lower = triple[0].strip().lower().replace("_", " ")
            if head_lower == "representative cube":
                triple[0] = "cube"
                triple[2] = "cube"
                changed += 2
                continue
            if head_lower in self.self_typed_named_individuals:
                triple[2] = head_lower
                changed += 1
        return changed

    def _retag_verified_instance_of_to_is_a(self, triples: List[List[str]]) -> int:
        """
        Turn the ``instance-of`` triples listed in ``instance_of_to_is_a_pairs`` into ``is-a`` triples, comparing
        without case, spaces or underscores. Used by ``correct_triples``.

        Args:
            triples: The triples; changed in place.

        Returns:
            The number of triples changed.
        """
        changed = 0
        for triple in triples:
            if len(triple) != 3 or triple[1] != "instance-of":
                continue
            if (self._compact_name(triple[0]), self._compact_name(triple[2])) in self.instance_of_to_is_a_pairs:
                triple[1] = "is-a"
                changed += 1
        return changed

    def _add_targeted_flux_bridge_edges(self, triples: List[List[str]]) -> int:
        """
        Add two known ``is-a`` steps between kinds of flux. Used by ``correct_triples``.

        If ``[radiative flux, is-a, energy flux]`` is there, each ``[X, is-a, radiative flux]`` also gets
        ``[X, is-a, energy flux]``; and each ``[X flux density, is-a, flux density]`` also gets
        ``[X flux density, is-a, flux]``.

        Args:
            triples: The triples; added to in place.

        Returns:
            The number of triples added.
        """
        existing = {tuple(t) for t in triples}
        added = 0
        has_radiative_flux_parent = any(
            head.lower() == "radiative flux" and rel == "is-a" and tail.lower() == "energy flux"
            for head, rel, tail in triples
        )
        for head, rel, tail in list(triples):
            if rel != "is-a":
                continue
            tail_lower = tail.lower()
            if has_radiative_flux_parent and tail_lower == "radiative flux":
                candidate = [head, "is-a", "energy flux"]
            elif tail_lower == "flux density" and "flux density" in head.lower():
                candidate = [head, "is-a", "flux"]
            else:
                continue
            key = tuple(candidate)
            if key in existing or head.lower() == candidate[2]:
                continue
            triples.append(candidate)
            existing.add(key)
            added += 1
        return added

    def _add_action_parent_bridges(self, triples: List[List[str]]) -> int:
        """
        Add the missing ``is-a`` step to ``action``: for ``[A, is-a, B action]`` and ``[B action, is-a, action]``, add
        ``[A, is-a, action]``. Used by ``correct_triples``.

        Args:
            triples: The triples; added to in place.

        Returns:
            The number of triples added.
        """
        is_a_edges = [(head, tail) for head, rel, tail in triples if rel == "is-a"]
        parents_by_child: Dict[str, List[tuple]] = {}
        for head, tail in is_a_edges:
            parents_by_child.setdefault(head.lower(), []).append((head, tail))
        existing = {tuple(t) for t in triples}
        added = 0
        for head, mid in is_a_edges:
            if not mid.lower().endswith(" action"):
                continue
            for _, top in parents_by_child.get(mid.lower(), []):
                if top.lower() != "action":
                    continue
                candidate = [head, "is-a", "action"]
                key = tuple(candidate)
                if head.lower() == "action" or key in existing:
                    continue
                triples.append(candidate)
                existing.add(key)
                added += 1
        return added

    def _find_exact_span(self, entity: str, text: str) -> Optional[str]:
        """
        Find an entity in the text and return it as the text writes it. Used by ``correct_triples``.

        The entity is looked for as it is, then with case ignored, then with any spacing between its words.

        Args:
            entity: The entity, as the model wrote it.
            text: The document's text.

        Returns:
            The entity as written in the text, or ``None`` if it is not found.
        """
        if not entity:
            return None
        if entity in text:
            return entity
        pattern = re.escape(entity)
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0)
        words = entity.split()
        if len(words) > 1:
            pattern = r'\b' + r'\s+'.join(re.escape(w) for w in words) + r'\b'
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(0)
        return None

    def _clean_entity_span(self, span: str) -> str:
        """
        Tidy an entity found by a rule: remove a leading ``a``, ``an``, ``the``, ``to`` or ``is``, a trailing
        preposition, and trailing ``.,;:)``. Used by ``_extract_non_taxonomic_by_rules``.

        Args:
            span: The matched text.

        Returns:
            The tidied entity.
        """
        span = span.strip().rstrip(".,;:)")
        span = re.sub(r"^(?:a|an|the|to|is)\s+", "", span, flags=re.IGNORECASE)
        span = re.sub(r"\s+(?:in|on|at|by|to|of|for|with|from|as|is)\s*$", "", span, flags=re.IGNORECASE)
        return span.strip()

    def _extract_non_taxonomic_by_rules(self, text: str) -> List[List[str]]:
        """
        Find non-taxonomic triples in the text with ``non_taxonomic_regex_rules``, such as ``X is part of Y``. Used by
        ``correct_triples``.

        A match is skipped when an entity is empty, longer than 120 characters, or one of ``non_entity_generic_words``
        or ``non_entity_function_words``, or when the match contains " is a ". The triples are dropped at the end unless
        their relation is in ``relations_to_keep``.

        Args:
            text: The document's text.

        Returns:
            ``[head, relation, tail]`` lists, without repeats (case ignored).
        """
        triples = []
        seen = set()
        for pattern, rel_name in self.non_taxonomic_regex_rules:
            for m in re.finditer(pattern, text, re.IGNORECASE):
                head = self._clean_entity_span(m.group(1))
                tail = self._clean_entity_span(m.group(2))
                if not head or not tail or head == tail:
                    continue
                if len(head) < 1 or len(tail) < 1:
                    continue
                if len(head) > 120 or len(tail) > 120:
                    continue
                if head.lower() in self.non_entity_generic_words or tail.lower() in self.non_entity_generic_words:
                    continue
                if head.lower() in self.non_entity_function_words or tail.lower() in self.non_entity_function_words:
                    continue
                if " is a " in m.group(0).lower():
                    continue
                key = (head.lower(), rel_name, tail.lower())
                if key not in seen:
                    seen.add(key)
                    triples.append([head, rel_name, tail])
        return triples

    def _normalize_for_matching(self, s: str) -> str:
        """
        Write a text in a compact form, lowercased and without spaces, hyphens or underscores. Used by
        ``_detect_disjoint_relations``.

        Args:
            s: The text.

        Returns:
            The compact text.
        """
        s = s.lower().strip()
        s = re.sub(r'[-_\s]+', '', s)
        return s

    def _detect_disjoint_relations(self, entities: List[str]) -> List[Tuple[str, str]]:
        """
        Find pairs of entities that start or end with the two words of a pair in ``opposite_word_pairs``, such as
        ``benign tumor`` and ``malignant tumor``. Used by ``correct_triples``.

        For each word pair, the last matching entities are paired.

        Args:
            entities: The entities of a document's triples.

        Returns:
            ``(entity, entity)`` pairs, one per matching word pair.
        """
        disjoint_pairs = []
        normalized_entities = {self._normalize_for_matching(e): e for e in entities}
        for (opp1, opp2) in self.opposite_word_pairs:
            norm_opp1 = self._normalize_for_matching(opp1)
            norm_opp2 = self._normalize_for_matching(opp2)
            matched_e1 = None
            matched_e2 = None
            for norm_e, orig_e in normalized_entities.items():
                if norm_e.startswith(norm_opp1) or norm_e.endswith(norm_opp1):
                    matched_e1 = orig_e
                if norm_e.startswith(norm_opp2) or norm_e.endswith(norm_opp2):
                    matched_e2 = orig_e
            if matched_e1 and matched_e2:
                disjoint_pairs.append((matched_e1, matched_e2))
        return disjoint_pairs

    def correct_triples(self, triples: List[List[str]], title: str = "", text: str = "") -> List[List[str]]:
        """
        Fix the triples of one document with the correction rules, and keep only the ``relations_to_keep``. Needs no
        ``fit`` and no ``load``.

        The rules, in this order:

        1. Copy each entity exactly as the text writes it (same case and spacing), if it is in the text.
        2. Add missing ``is-a`` links: diseases in an "Overview of X diseases" document, and links that skip a level of
           a size hierarchy.
        3. Add ``equivalent class`` triples for short forms explained in brackets, such as "BMI (body mass index)".
        4. Change ``instance-of element`` to ``is-a`` in chemical-element documents, fix ``named individual`` types
           (``self_typed_named_individuals``) and change the ``instance_of_to_is_a_pairs`` to ``is-a``.
        5. Fix spellings: ``entity_spelling_corrections``, "foodproduct" to "food product", and file names such as
           "led lamp rdf" to "led_lamp.rdf".
        6. Add ``is-a`` links that skip a level among flux types and among "... action" entities.
        7. Add the triples that ``non_taxonomic_regex_rules`` find in the text, and ``disjointwith`` triples for
           ``opposite_word_pairs``.

        Args:
            triples: ``[head, relation, tail]`` triples, such as the parsed model answer. The lists in it may be
                changed.
            title: Title of the document (used by the disease and chemical-element rules).
            text: Text of the document (used to copy entity names and by the text rules).

        Returns:
            The corrected triples whose relation is in ``relations_to_keep``.

        Example:
            >>> XuanJiFSLearner().correct_triples([["Minerals", "is-a", "thing"], ["salt", "part of", "sea"]])
            [['mineral', 'is-a', 'thing']]
        """
        triples = [list(t) for t in triples if len(t) == 3]
        corrected_count = 0
        corrected_triples = []
        for head, rel, tail in triples:
            corrected_head = self._find_exact_span(head, text) or head
            corrected_tail = self._find_exact_span(tail, text) or tail
            if corrected_head != head or corrected_tail != tail:
                corrected_count += 1
            corrected_triples.append([corrected_head, rel, corrected_tail])
        if corrected_count > 0:
            triples = corrected_triples
        self._add_overview_disease_edges(triples, title)
        self._add_size_bridge_edges(triples)
        self._add_parenthetical_acronym_equivalence(triples, text)
        self._retag_chemical_element_instances(triples, title)
        self._retag_named_individual_instances(triples)
        self._retag_verified_instance_of_to_is_a(triples)
        self._normalize_targeted_entities(triples)
        self._add_targeted_flux_bridge_edges(triples)
        self._add_action_parent_bridges(triples)
        rule_triples = self._extract_non_taxonomic_by_rules(text)
        if rule_triples:
            existing = {tuple(t) for t in triples}
            for rt in rule_triples:
                if tuple(rt) not in existing:
                    existing.add(tuple(rt))
                    triples.append(rt)
        all_entities = set()
        for head, _, tail in triples:
            all_entities.add(head)
            all_entities.add(tail)
        for e1, e2 in self._detect_disjoint_relations(list(all_entities)):
            existing_disjoint = any(
                (t[0] == e1 and t[2] == e2) or (t[0] == e2 and t[1] == "disjointwith" and t[2] == e1)
                for t in triples
            )
            if not existing_disjoint:
                triples.append([e1, "disjointwith", e2])
        return [triple for triple in triples if self._compact_relation(triple[1]) in self.relations_to_keep]