GenuineKnowledge-KEOL Learner
=============================

.. sidebar:: GenuineKnowledge-KEOL Learner Examples

   * Ontology Construction: `llm_learner_genuineknowledge_construction.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/primitive/llm_learner_genuineknowledge_construction.py>`_
   * Ontology Expansion: `llm_learner_genuineknowledge_expansion.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/primitive/llm_learner_genuineknowledge_expansion.py>`_
   * Single-Shot Taxonomy Discovery: `llm_learner_genuineknowledge_single_shot_taxonomy_discovery.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/llm_learner_genuineknowledge_single_shot_taxonomy_discovery.py>`_
   * Hybrid Taxonomy Discovery: `llm_learner_genuineknowledge_hybrid_taxonomy_discovery.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/llm_learner_genuineknowledge_hybrid_taxonomy_discovery.py>`_

The **GenuineKnowledge-KEOL** team participated in the LLMs4OL 2026 Challenge, addressing three ontology learning tasks: **Ontology Construction** (Flagship Task A), **Ontology Expansion** (Reuse Task B), and **Taxonomy Discovery** (Task C). Their training-free approach combines language-model prompting, semantic retrieval, and rule-based post-processing. Ontology Construction uses domain-aware few-shot extraction; Ontology Expansion resolves candidate relations through multi-model debate and verification; and Taxonomy Discovery uses single-shot or hybrid induction according to the size of the type inventory.

.. note::

   Read more about the methodology in `Genuineknowledge-KEOL at LLMs4OL 2026 Tasks Flagship, Reuse, and Taxonomy: Hybrid Training-Free Pipelines for Ontology and Taxonomy Discovery <https://www.tib-op.org/ojs/index.php/ocp/article/view/3661>`_.

.. hint::

   * The original implementation is available in the `GenuineKnowledge GitHub repository <https://github.com/genuineknowledge/LLMs4OL2026>`_.
   * The OntoLearner-integrated implementations are ``GenuineKnowledgePrimitiveLearner``, ``GenuineKnowledgeSingleShotLearner``, and ``GenuineKnowledgeHybridLearner``. See the `primitive learner source <https://github.com/sciknoworg/OntoLearner/blob/dev/ontolearner/learner/primitive/genuineknowledge.py>`_ and `taxonomy learner source <https://github.com/sciknoworg/OntoLearner/blob/dev/ontolearner/learner/taxonomy_discovery/genuineknowledge.py>`_.

Overview
--------


The GenuineKnowledge-KEOL workflow uses separate pipelines for the three tasks. Ontology Construction retrieves domain-matched examples, extracts primitive ontology triples, and refines their surface forms and non-taxonomic relations. Ontology Expansion uses the initial ontology and retrieved examples to generate candidate extensions, resolves conflicting predictions through debate, and verifies non-taxonomic relations. Taxonomy Discovery uses single-shot induction for small type lists and a hybrid rule, clustering, and verification pipeline for larger type lists. The resulting predictions are normalized and returned in the task-specific output format [#GenuineKnowledgeKEOL]_.

Methodological Summary:

1. **Domain-Aware Retrieval and Construction.** For Ontology Construction, ``Qwen3-Embedding-4B`` retrieves similar labeled passages within a predicted domain. ``Claude Opus 4.6`` generates term-typing, taxonomy, and non-taxonomic triples using few-shot prompting. Surface-form correction and relation-specific rules refine the extracted graph.

2. **Debate-Based Ontology Expansion.** For Ontology Expansion, retrieval favors examples containing extension triples. ``DeepSeek-V4-flash``, ``Claude Opus 4.6``, and ``Claude Opus 4.7`` independently predict term-typing and taxonomy extensions. Conflicting candidates are resolved through up to two debate rounds and, when needed, arbitration by ``Claude Opus 4.7``. Training-derived patterns and LLM verification handle non-taxonomic relations separately.

3. **Size-Adaptive Taxonomy Discovery.** For Taxonomy Discovery, ``Claude Opus 4.7`` induces direct ``is-a`` relations. The single-shot learner predicts all parent-child relations from the complete type list in one call and is used for small inventories (Archeon and Hylex in the paper). The hybrid learner is used for large inventories (Phyra and Biora): the LLM induces surface patterns from a term sample, deterministic head-noun, anchor, substitution and qualifier rules propose candidates, ``all-MiniLM-L6-v2`` embeddings with KMeans group the terms into batches of up to 300 for LLM extraction, and every candidate edge is verified with a yes/no LLM check. Both learners restrict predicted endpoints to the supplied type inventory and remove cycles during post-processing.


Data Preparation
----------------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

The examples use the FOAF ontology as a running example. Its taxonomic relations are split into training and test sets before generating synthetic documents.

.. code-block:: python

   from ontolearner import train_test_split
   from ontolearner.ontology import FOAF

   # Load FOAF and extract its ontology data
   ontology = FOAF()
   ontology.load()
   ontological_data = ontology.extract()

   # Use taxonomic relations for synthetic document generation
   ontological_data.term_typings = []
   ontological_data.type_non_taxonomic_relations.non_taxonomies = []

   # Split the ontology into training and test sets
   train_ontology, test_ontology = train_test_split(
       ontological_data,
       test_size=0.5,
       random_state=42,
   )

Generating Documents
~~~~~~~~~~~~~~~~~~~~

Use ``SyntheticGenerator`` for the two ontology partitions. In this example, synthetic-data extraction uses ``gpt-4o-mini`` through an API, while GenuineKnowledge uses separate language models and embeddings for ontology learning. Fill in your keys directly in the script, and do not commit them.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor

   # Configure the synthetic document generator
   api_key = ""   # OpenAI API key
   hf_token = ""  # Hugging Face token, if the model needs one

   generator = SyntheticGenerator(
       model_id="Qwen/Qwen2.5-0.5B-Instruct",
       token=hf_token,
       extraction_method="openai",
       openai_api_key=api_key,
       openai_model="gpt-4o-mini",
       batch_size=5,
       generation_batch_size=2,
       min_pseudo_sentences=1,
       max_input_length=2000,
       max_new_tokens=2000,
   )

   # Generate documents from each ontology partition
   train_synthetic = generator.generate(ontological_data=train_ontology, topic=ontology.domain)
   test_synthetic = generator.generate(ontological_data=test_ontology, topic=ontology.domain)

Preprocessing
~~~~~~~~~~~~~

The selected task determines the dataset schema. Ontology Construction predicts ``primitive-ontology-triples``, while Ontology Expansion predicts ``extended-primitive-ontology-triples`` given ``initial-primitive-ontology-triples``. These are alternative task settings, so rerun preprocessing when switching tasks. See `Text2Onto <https://ontolearner.readthedocs.io/learning_tasks/text2onto.html>`_ for details.

.. code-block:: python

   # Select the primitive ontology learning task
   task = "ontology_construction"  # Change to "ontology_expansion" for expansion

   preprocessor = SyntheticDataPreprocessor(
       client=OpenAI(api_key=api_key),
       task=task,
       random_state=42,
   )

   # Prepare training and test samples
   train_data = preprocessor.preprocess(train_synthetic, train_ontology)
   test_data = preprocessor.preprocess(test_synthetic, test_ontology)

   print("Train samples:", len(train_data))
   print("Test samples:", len(test_data))

.. note::

   See the `Text2Onto Construction Example <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/text2onto_construction.py>`_ and `Text2Onto Expansion Example <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/text2onto_expansion.py>`_ for complete data preparation workflows.

Ontology Construction
---------------------

Initialize Learner
~~~~~~~~~~~~~~~~~~

Choose ``task="ontology_construction"`` in preprocessing. The learner retrieves domain-matched examples and predicts primitive ontology triples, followed by surface-form and non-taxonomic relation refinement.

.. code-block:: python

   from ontolearner.learner.primitive import GenuineKnowledgePrimitiveLearner

   task = "ontology_construction"

   # Configure the Claude-compatible endpoint
   claude_client = OpenAI(
       api_key="",   # Your Claude API key
       base_url="",  # Your OpenAI-compatible Claude endpoint
   )

   # Initialize the GenuineKnowledge learner
   learner = GenuineKnowledgePrimitiveLearner(
       model_id="claude-opus-4-6",
       embedding_model_id="Qwen/Qwen3-Embedding-4B",
       device="cuda",
       construction_k=8,
       client=claude_client,
   )
   learner.load()

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Prepare domain labels, training examples, and retrieval embeddings
   learner.fit(train_data, task=task, ontologizer=False)

   # Predict primitive ontology triples
   predicts = learner.predict(test_data, task=task, ontologizer=False)

   print(predicts)

The predictions contain the sample ``id`` and generated ``primitive-ontology-triples`` for each input document.

.. note::

   Ensure sufficient memory for ``Qwen3-Embedding-4B`` and configure a working OpenAI-compatible Claude endpoint before inference.

Ontology Expansion
------------------

Initialize Learner
~~~~~~~~~~~~~~~~~~

For Ontology Expansion, **first rerun the preprocessing section** with ``task="ontology_expansion"``. The same learner class then receives the seed ontology and predicts only additional relations.

.. code-block:: python

   from ontolearner.learner.primitive import GenuineKnowledgePrimitiveLearner

   task = "ontology_expansion"

   # Configure the model providers used by the expansion stages
   claude_settings = {
       "api_key": "",   # Your Claude API key
       "base_url": "",  # Your OpenAI-compatible Claude endpoint
   }
   deepseek_settings = {
       "api_key": "",   # Your DeepSeek API key
       "base_url": "",  # Your OpenAI-compatible DeepSeek endpoint
   }

   # Initialize the three-model expansion and debate workflow
   learner = GenuineKnowledgePrimitiveLearner(
    embedding_model_id="Qwen/Qwen3-Embedding-4B",
    expansion_models=("deepseek-v4-flash", "claude-opus-4-6", "claude-opus-4-7"),
    arbiter_model_id="claude-opus-4-7",
    device="cuda",
    expansion_k=5,
    debate_rounds=2,
    model_settings={
        "expansion_domain": deepseek_settings,
        "gen1": deepseek_settings,
        "gen2": claude_settings,
        "gen3": claude_settings,
        "debate_a": deepseek_settings,
        "debate_b": claude_settings,
        "debate_c": claude_settings,
        "debate_arbiter": claude_settings,
        "non_tax": claude_settings,
    },
    )
   learner.load()

.. note::

   Configure valid API keys and OpenAI-compatible endpoints for Claude and DeepSeek. The endpoints must support the model IDs specified in ``expansion_models`` and ``arbiter_model_id``.


Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Prepare retrieval examples and non-taxonomic relation patterns
   learner.fit(train_data, task=task, ontologizer=False)

   # Predict new ontology extension triples
   predicts = learner.predict(test_data, task=task, ontologizer=False)

   print(predicts)

The predictions contain the sample ``id`` and generated ``extended-primitive-ontology-triples`` for each input document.

Taxonomy Discovery
------------------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

For taxonomy discovery, we use AgrO as a demonstration ontology, following the integrated examples. Both learners are training-free: they read only the type labels of the test split, and its taxonomy relations are used for evaluation.

.. code-block:: python

   from ontolearner import AgrO, train_test_split

   # Load AgrO and extract taxonomy data
   ontology = AgrO()
   ontology.load()
   ontological_data = ontology.extract()

   # Split the taxonomy relations into training and test sets
   train_data, test_data = train_test_split(
       ontological_data,
       test_size=0.2,
       random_state=42,
   )

Initialize Single-Shot Learner
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``GenuineKnowledgeSingleShotLearner`` extends OntoLearner's ``AutoLearner`` interface and predicts direct ``is-a`` relations in a single model call over the full type list. The default model is ``claude-opus-4-7``, called through an OpenAI-compatible client.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.learner.taxonomy_discovery import GenuineKnowledgeSingleShotLearner

   task = "taxonomy-discovery"

   # Configure the Claude-compatible endpoint
   claude_client = OpenAI(
       api_key="",   # Your Claude API key
       base_url="",  # Your OpenAI-compatible Claude endpoint
   )

   # Initialize the single-shot taxonomy learner
   learner = GenuineKnowledgeSingleShotLearner(
       model_id="claude-opus-4-7",
       domain_hint="Agronomy concepts from the Agronomy Ontology (AgrO), such as agronomic practices, crop management, field experiments, plant and soil traits, treatments, inputs and measurement variables.",
       edge_count_range=(150, 250),
       max_tokens=16000,
       client=claude_client,
       cache_dir="./results/genuineknowledge_single_shot",
   )
   learner.load()

Initialize Hybrid Learner
~~~~~~~~~~~~~~~~~~~~~~~~~

The ``GenuineKnowledgeHybridLearner`` combines LLM-induced surface patterns, deterministic rules, clustered batch extraction and per-edge LLM verification. It uses the same default model and endpoint settings as the single-shot learner.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.learner.taxonomy_discovery import GenuineKnowledgeHybridLearner

   task = "taxonomy-discovery"

   # Configure the Claude-compatible endpoint
   claude_client = OpenAI(
       api_key="",   # Your Claude API key
       base_url="",  # Your OpenAI-compatible Claude endpoint
   )

   # Initialize the hybrid taxonomy learner
   learner = GenuineKnowledgeHybridLearner(
       model_id="claude-opus-4-7",
       domain_hint="Agronomy concepts from the Agronomy Ontology (AgrO), such as agronomic practices, crop management, field experiments, plant and soil traits, treatments, inputs and measurement variables.",
       embedding_model_id="sentence-transformers/all-MiniLM-L6-v2",
       device="cpu",
       batch_size=300,
       max_workers=16,
       client=claude_client,
       cache_dir="./results/genuineknowledge_hybrid",
   )
   learner.load()

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   from ontolearner import evaluation_report

   # The learner is training-free, so fitting only checks the task
   learner.fit(train_data, task=task)

   # Predict parent-child relations
   predicts = learner.predict(test_data, task=task)

   # Extract ground truth and evaluate predictions
   ground_truth = learner.tasks_ground_truth_former(data=test_data, task=task)
   metrics = evaluation_report(y_true=ground_truth, y_pred=predicts, task=task)

   print("Predictions:", predicts)
   print("Metrics:", metrics)

Both taxonomy learners return predicted relations with ``parent`` and ``child`` fields.


.. note::

   * Set ``target_domain`` to Archeon, Hylex, Biora, or Phyra to use the corresponding domain presets. You can customize them using ``domain_hint``, ``edge_count_range``, or ``include_seed_edges``.
   * The hybrid learner verifies candidate edges through individual LLM requests. Reduce ``max_workers`` when using a local model server.

Pipeline Usage
--------------

Alternatively, use ``LearnerPipeline`` to fit, predict, and evaluate the selected ontology learning task in a single call. Initialize the learner as shown in the respective task section and use its corresponding training and test data.

.. code-block:: python

   from ontolearner import LearnerPipeline

   task = "ontology_construction"  # Or "ontology_expansion" ; "taxonomy-discovery"

   # Initialize the pipeline
   pipeline = LearnerPipeline(
       llm=learner,
       llm_id=learner.model_id,
   )

   # Train, predict, and evaluate
   outputs = pipeline(
       train_data=train_data,
       test_data=test_data,
       task=task,
       evaluate=True,
   )

   print("Predictions:", outputs["predictions"])
   print("Metrics:", outputs["metrics"])

References
----------

.. [#GenuineKnowledgeKEOL] Liu, L., Luo, Y., Qi, J., Zheng, C., Zhong, C., & Zhou, Y. (2026). Genuineknowledge-KEOL at LLMs4OL 2026 Tasks Flagship, Reuse, and Taxonomy: Hybrid Training-Free Pipelines for Ontology and Taxonomy Discovery. Open Conference Proceedings, 11. Available at: https://doi.org/10.52825/ocp.v11i.3661

.. hint::

   For additional methods and configuration options, see :class:`~ontolearner.learner.primitive.genuineknowledge.GenuineKnowledgePrimitiveLearner`, :class:`~ontolearner.learner.taxonomy_discovery.genuineknowledge.GenuineKnowledgeSingleShotLearner`, and :class:`~ontolearner.learner.taxonomy_discovery.genuineknowledge.GenuineKnowledgeHybridLearner` in the Package Reference.
