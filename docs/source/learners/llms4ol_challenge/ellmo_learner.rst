ELLMo Learner
=============

.. sidebar:: ELLMo Learner Examples

   * `Hybrid Construction <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_hybrid_construction.py>`_
   * `Pipeline Construction <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_pipeline_construction.py>`_
   * `Pipeline Expansion <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_pipeline_expansion.py>`_
   * `ZS Taxonomy Discovery <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_zs_taxonomy_discovery.py>`_
   * `RF Taxonomy Discovery <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_rf_taxonomy_discovery.py>`_
   * `SFT Taxonomy Discovery <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_ellmo_sft_taxonomy_discovery.py>`_

The ELLMo learners cover **ontology construction**, **ontology expansion** and
**taxonomy discovery**. For construction and expansion, they read a text (and,
for expansion, its terms, types and initial triples) and predict ``[subject,
relation, object]`` triples. For taxonomy discovery, they get a list of types
and predict the is-a links among them.

.. hint::

   The learners are in two files: ``ontolearner/learner/primitive/ellmo.py``
   holds ``ELLMoHybridLearner`` and ``ELLMoPipelineLearner`` (construction and
   expansion), and ``ontolearner/learner/taxonomy_discovery/ellmo.py`` holds
   ``ELLMoZSLearner``, ``ELLMoRFLearner`` and ``ELLMoSFTLearner`` (taxonomy
   discovery).

Overview
--------

**Ontology construction and expansion**

1. **Hybrid method** (``ELLMoHybridLearner``, construction). spaCy proposes
   candidate entities (noun phrases, proper-noun groups and nouns). Fixed rules
   and then an LLM keep the ontology terms. HDBSCAN groups the terms by their
   embeddings, and the LLM turns the groups into triples. There is no training.

   .. image:: ../images/ellmo-hybrid.PNG
      :alt: ELLMo hybrid method
      :align: center
      :width: 90%

2. **LLM pipeline** (``ELLMoPipelineLearner``, construction and expansion). For
   each document:

   * The LLM extracts the terms and types, with DSPy.
   * The LLM finds the ``instance-of`` pairs between terms and types, and the
     ``is-a`` pairs among types.
   * Relation classifiers add the other relations. ``fit`` trains them: for
     each relation, the LLM writes a recognition strategy and an evidence
     schema, and a logistic regression learns how much each piece of evidence
     counts.

   .. image:: ../images/ellmo-pipeline.PNG
      :alt: ELLMo LLM pipeline
      :align: center
      :width: 90%

Both learners call an OpenAI-compatible API. The default model is
``google/gemma-4-31B-it`` (for example on a vLLM server, with ``base_url``);
OpenAI models work as well.

**Taxonomy discovery**

3. **Zero-shot prompting** (``ELLMoZSLearner``). The LLM gets all types as a
   numbered list and answers with a 0/1 matrix of is-a links, or with a list of
   triples. There is no training.
4. **Random forest and direction model** (``ELLMoRFLearner``). A random forest
   on embedding distances picks the related type pairs, and a fine-tuned
   cross-encoder decides which type of each pair is the parent.
5. **Three-way cross-encoder** (``ELLMoSFTLearner``). A fine-tuned
   cross-encoder reads a pair (A, B) and says "A is-a B", "B is-a A" or "not
   related".

Ontology Construction
---------------------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

The hybrid example uses the FOAF taxonomy. The pipeline examples use BBC
Programmes and keep its non-taxonomic relations, which train the relation
classifiers.

.. code-block:: python

   from ontolearner import train_test_split
   from ontolearner.ontology import BBCProgrammes

   ontology = BBCProgrammes()
   ontology.load()
   data = ontology.extract()
   data.term_typings = []

   train_ontology, test_ontology = train_test_split(data, test_size=0.5, random_state=42)

Generating Documents
~~~~~~~~~~~~~~~~~~~~

Generate training and test documents from their ontology parts with
``SyntheticGenerator``, then turn them into records with
``SyntheticDataPreprocessor``. Fill in your keys directly in the script, and do
not commit them.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor

   api_key = ""   # OpenAI API key
   hf_token = ""  # Hugging Face token, if the model needs one

   generator = SyntheticGenerator(
       model_id="Qwen/Qwen2.5-0.5B-Instruct",
       token=hf_token,
       extraction_method="openai",
       openai_api_key=api_key,
       openai_model="gpt-4o-mini",
       batch_size=5,
       min_pseudo_sentences=1,
       generation_batch_size=2,
       max_input_length=2000,
       max_new_tokens=2000,
   )
   train_synthetic = generator.generate(ontological_data=train_ontology, topic=ontology.domain)
   test_synthetic = generator.generate(ontological_data=test_ontology, topic=ontology.domain)

   preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_construction", random_state=42)
   train_data = preprocessor.preprocess(train_synthetic, train_ontology)
   test_data = preprocessor.preprocess(test_synthetic, test_ontology)

Initialize Learner
~~~~~~~~~~~~~~~~~~

**Hybrid method**

.. code-block:: python

   from ontolearner.learner.primitive import ELLMoHybridLearner

   learner = ELLMoHybridLearner(
       model_id="gpt-4o-mini",  # default: google/gemma-4-31B-it
       api_key=api_key,
       max_concurrent_requests=8,  # documents cleaned at once
   )

**LLM pipeline**

.. code-block:: python

   from ontolearner.learner.primitive import ELLMoPipelineLearner

   learner = ELLMoPipelineLearner(
       model_id="gpt-4o-mini",
       api_key=api_key,
       embedding_model_id="text-embedding-3-small",  # default: all-MiniLM-L6-v2
       enable_thinking=None,  # send no vLLM options (OpenAI rejects them)
   )

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   from ontolearner import LearnerPipeline

   pipeline = LearnerPipeline(llm=learner, llm_id=learner.model_id, ontologizer_data=False)

   outputs = pipeline(
       train_data=train_data,
       test_data=test_data,
       task="ontology_construction",
       evaluate=True,
       ontologizer_data=False,
   )
   print("Metrics:", outputs.get("metrics"))

The hybrid learner needs no training, so its ``fit`` does nothing. The
pipeline's ``fit`` trains the relation classifiers; set
``predict_non_taxonomic=False`` to skip them.

Ontology Expansion
------------------

``ELLMoPipelineLearner`` also expands ontologies. Prepare the records with
``task="ontology_expansion"`` and run the pipeline with the same task. The
term and type step then also sees the record's terms, types and known links,
the instance-of and is-a prompts show up to eight known links as examples, and
known links are left out of the predictions.

.. code-block:: python

   preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_expansion", random_state=42)
   train_data = preprocessor.preprocess(train_synthetic, train_ontology)
   test_data = preprocessor.preprocess(test_synthetic, test_ontology)

   outputs = pipeline(
       train_data=train_data,
       test_data=test_data,
       task="ontology_expansion",
       evaluate=True,
       ontologizer_data=False,
   )

Prompts and Settings
~~~~~~~~~~~~~~~~~~~~

Every setting is a constructor argument, and ``learner.get_config()`` returns
the current settings (without the API key).

* **Hybrid learner:** the prompts are ``entity_cleaning_prompt_template``
  (placeholders ``{text}`` and ``{entities}``), ``relation_system_prompt_template``
  (``{relations}``) and ``relation_user_prompt_template`` (``{retry_instruction}``,
  ``{clusters}`` and ``{text}``); ``relations`` sets the relations the model may
  use. The spaCy, cleaning and HDBSCAN settings are arguments as well.
* **Pipeline learner:** ``learner.prompt_templates`` holds its 14 prompts by
  name (``instance_of_with_text``, ``is_a_expansion_system``,
  ``term_type_instructions`` and others), and ``prompt_templates={name: text}``
  replaces any of them. The instance-of and is-a prompts can use ``{text}``,
  ``{terms}``, ``{types}`` and ``{known_links}``. The training settings of the
  relation classifiers are arguments too, such as ``revise_schemas`` or
  ``logistic_regression_c``; ``help(ELLMoPipelineLearner)`` lists them all.

.. code-block:: python

   learner = ELLMoPipelineLearner(
       model_id="gpt-4o-mini",
       api_key=api_key,
       prompt_templates={"is_a_system": "You find subclass relations. Output only valid JSON."},
       non_taxonomic_relations=["seeAlso", "disjointWith"],  # relations the classifiers learn
       revise_schemas=False,  # no schema revision round
   )
   print(learner.prompt_templates["is_a_with_text"])

.. note::

   The hybrid learner needs a spaCy pipeline (``python -m spacy download
   en_core_web_sm``) and, for the nomic embedding model, the ``einops``
   package. The pipeline learner needs the ``dspy`` package.

Running the Steps One by One
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each step is also a public method, so you can run one step, look at what it
returns, or replace it with your own code.

**Hybrid learner**

.. code-block:: python

   learner.load()
   text = "The kilogram is a unit of mass. Cheddar and Brie are cheeses."
   candidates = learner.extract_candidates(text)                 # 1. spaCy's candidates
   candidates = learner.clean_candidates(candidates, text)       # 2. the candidates the rules keep
   entities = learner.refine_entities(candidates, text)          # 3. the terms the LLM keeps
   clusters = learner.cluster_entities(entities)                 # 4. {group label: terms}
   triples = learner.relate_entities(clusters, text, entities)   # 5. [subject, relation, object] triples

**Pipeline learner**

.. code-block:: python

   learner.load()
   learner.train_relation_classifiers(train_data)            # what fit does
   record = learner.extract_terms_and_types(test_data[0])    # 1. adds found-terms, found-types, found-both, found-entities
   instance_of = learner.find_instance_of(record)            # 2. [(term, type), ...]
   is_a = learner.find_is_a(record)                          # 3. [(subtype, supertype), ...]
   others = learner.find_non_taxonomic([record])[0]          # 4. [[head, relation, tail], ...]
   print(learner.build_messages("instance_of", record))      # the prompt that step 2 sends

``learner.classify_relations(entities)`` runs step 4 on any list of entities.
For expansion, pass ``expansion=True`` to the steps and to
``train_relation_classifiers``.

Taxonomy Discovery
------------------

The taxonomy learners predict the is-a links among a set of types. They take
OntoLearner's taxonomy data, so any ontology works; the examples use GeoNames.

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from ontolearner import GeoNames, train_test_split

   ontology = GeoNames()
   ontology.load()
   data = ontology.extract()
   train_data, test_data = train_test_split(data, test_size=0.2, random_state=42)

Initialize Learner
~~~~~~~~~~~~~~~~~~

**Zero-shot prompting** (``ELLMoZSLearner``). With many types, a full matrix is
a very long answer, so ``ask_for_triples=True`` asks for a list of triples
instead (or ``ask_row_by_row=True`` asks about one type at a time). The model
is called through an OpenAI-compatible API, or runs on your own computer with
``backend="huggingface"`` (any Hugging Face chat model, such as
``Qwen/Qwen2.5-0.5B-Instruct``; no API key needed).

.. code-block:: python

   from ontolearner.learner.taxonomy_discovery import ELLMoZSLearner

   learner = ELLMoZSLearner(
       model_id="gpt-4o-mini",  # default: google/gemma-4-31B-it
       api_key=api_key,
       ask_for_triples=True,
       max_new_tokens=16384,  # the longest answer gpt-4o-mini allows
   )

**Random forest and direction model** (``ELLMoRFLearner``). ``fit`` trains the
random forest on six cosine distances per embedding model for each training
pair (the is-a pairs and as many random unrelated pairs), and fine-tunes the
direction model (ModernBERT-large by default) on "child, parent" against
"parent, child". It uses ten embedding models by default; ``embedding_models``
picks others.

.. code-block:: python

   from ontolearner.learner.taxonomy_discovery import ELLMoRFLearner

   learner = ELLMoRFLearner(
       direction_model_id="answerdotai/ModernBERT-large",
       work_dir="./results/ellmo_rf/",  # where the trained models are saved
   )

**Three-way cross-encoder** (``ELLMoSFTLearner``). ``fit`` fine-tunes
ModernBERT-large (by default) on each is-a pair as (child, parent) = 1,
reversed = 2, and random unrelated pairs = 0. A share of the training links
(``validation_fraction``) is kept out, and the training pass that scores best
on it is kept.

.. code-block:: python

   from ontolearner.learner.taxonomy_discovery import ELLMoSFTLearner

   learner = ELLMoSFTLearner(
       model_id="answerdotai/ModernBERT-large",
       epochs=3,
       validation_fraction=0.1,
       work_dir="./results/ellmo_sft/",
   )

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   from ontolearner import LearnerPipeline

   # llm_id is handed to learner.load(); use learner.direction_model_id for ELLMoRFLearner
   pipeline = LearnerPipeline(llm=learner, llm_id=learner.model_id, ontologizer_data=True)

   outputs = pipeline(
       train_data=train_data,
       test_data=test_data,
       task="taxonomy-discovery",
       evaluate=True,
       ontologizer_data=True,
   )
   print("Metrics:", outputs.get("metrics"))

The predictions are ``{"parent": ..., "child": ...}`` links.

Running the Steps One by One
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   types = ["animal", "dog", "mammal"]

   # ELLMoZSLearner (with ask_for_triples=True, as above)
   prompt = learner.build_prompt(types)                                   # the prompt for all types
   pairs = learner.parse_answer('[["dog", "is-a", "mammal"]]', types)     # [('dog', 'mammal')]
   links = learner.find_is_a(types)                                       # the whole prediction

   # ELLMoRFLearner; training pairs can be an ontology split, {"parent", "child"} dicts or (child, parent) tuples
   learner.train_forest(train_data)
   learner.train_direction_model(train_data)
   candidates = learner.select_candidate_pairs(types)   # related pairs with their probabilities
   oriented = learner.orient_pairs(candidates)          # [(child, parent), ...]

   # ELLMoSFTLearner
   examples = learner.build_training_examples(train_data)   # [(a, b, label), ...]
   learner.train(train_data)                                # keeps the last pass (no validation pairs given)
   labels = learner.classify_pairs([("dog", "mammal")])     # 0 = not related, 1 = a is-a b, 2 = b is-a a

Settings
~~~~~~~~

Every setting is a constructor argument, and ``learner.get_config()`` returns
the current settings (without the API key). The five prompts of the zero-shot
learner are arguments too (``matrix_prompt_template``,
``triples_prompt_template``, ``row_prompt_template``,
``row_triples_prompt_template`` and ``system_prompt``); they can use
``{entity_count}`` and ``{numbered_entities}``, and the row prompts also
``{child_entity}`` and ``{child_number}``.

.. note::

   ``ELLMoRFLearner`` and ``ELLMoSFTLearner`` fine-tune ModernBERT-large, which
   is much faster on a GPU, and ``ELLMoRFLearner`` downloads its ten default
   embedding models. For a quick try, pass small models instead, such as
   ``sentence-transformers/all-MiniLM-L6-v2``. The unrelated training pairs are
   sampled in Python's set order, so trained models can differ slightly between
   runs unless ``PYTHONHASHSEED`` is fixed.

References
----------

.. [#ELLMo] Gray, R., Cooper, P., Nayak, E., Roche, R., Donohoe, B., Murdock, J., & Crowder, D. C. (2026). ELLMO at LLMs4OL 2026 Tasks Flagship, Reuse, and Taxonomy: Ontology Learning Across Contexts. Open Conference Proceedings, 11. Available at: https://doi.org/10.52825/ocp.v11i.3664
