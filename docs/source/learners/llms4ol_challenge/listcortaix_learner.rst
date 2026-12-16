LIST-CortAIx Learner
====================

.. sidebar:: LIST-CortAIx Learner Examples

   * Ontology Construction: `llm_learner_listcortaix_construction.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/primitive/llm_learner_listcortaix_construction.py>`_
   * Fine-Tuned Construction: `llm_learner_listcortaix_ft_construction.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/primitive/llm_learner_listcortaix_ft_construction.py>`_
   * Text2Onto: `llm_learner_listcortaix_text2onto.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/llm_learner_listcortaix_text2onto.py>`_
   * Term Typing: `llm_learner_listcortaix_term_typing.py <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/llm_learner_listcortaix_term_typing.py>`_

The **LIST-CortAIx** team participated in the LLMs4OL 2026 Challenge, addressing **Ontology Construction** (Flagship Task A). Their stage-wise approach builds primitive ontologies from documents by combining retrieval-augmented few-shot prompting, term and relation abstention gates, vocabulary grounding, and candidate verification. The main pipeline uses ``Qwen3.5-27B`` with ``all-MiniLM-L6-v2`` embeddings; an alternative version fine-tunes ``Qwen3-14B`` with QLoRA for non-taxonomic relation extraction. The integrated implementation also provides standalone Text2Onto and Term Typing learners.

.. note::

   Read more about the methodology in `LIST-CortAIx at LLMs4OL 2026 Task Flagship: Stage-wise Design and Evaluation of a Modular LLM Pipeline for Ontology Construction <https://www.tib-op.org/ojs/index.php/ocp/article/view/3658>`_.

.. hint::

   * The original implementation is available in the `LIST-CortAIx GitHub repository <https://github.com/LIST-CortAIx/LLMs4OL-2026-Flagship-Task>`_.
   * The OntoLearner-integrated implementations are ``LISTCortAIxPrimitiveLearner``, ``LISTCortAIxFTPrimitiveLearner``, ``LISTCortAIxText2OntoLearner``, and ``LISTCortAIxTermTypingLearner``. See the `primitive learners source <https://github.com/sciknoworg/OntoLearner/blob/dev/ontolearner/learner/primitive/listcortaix.py>`_, `Text2Onto learner source <https://github.com/sciknoworg/OntoLearner/blob/dev/ontolearner/learner/text2onto/listcortaix.py>`_, and `term typing learner source <https://github.com/sciknoworg/OntoLearner/blob/dev/ontolearner/learner/term_typing/listcortaix.py>`_.

Overview
--------

.. raw:: html

   <div align="center">
     <img src="https://raw.githubusercontent.com/sciknoworg/OntoLearner/dev/docs/source/learners/images/listcortaix-learner.png" alt="LIST-CortAIx Learner" width="100%"/>
   </div>
   <br>

The LIST-CortAIx workflow combines ``LISTCortAIxText2OntoLearner`` for term and type extraction with ``LISTCortAIxTermTypingLearner`` for assigning types to extracted terms. The construction learner then identifies taxonomic parent-child relations and extracts non-taxonomic relations. The final primitive ontology combines the predicted ``instance-of``, ``is-a``, and non-taxonomic triples for each document [#LISTCortAIx]_.

Methodological Summary:

1. **Term Extraction.** The system retrieves similar labeled documents using ``all-MiniLM-L6-v2`` embeddings and prompts the model to extract terms. A TF-IDF classifier skips documents predicted to contain no terms.

2. **Type Extraction.** Retrieved examples and a structured extraction prompt identify reusable ontology classes in each document.

3. **Term Typing.** The learner retrieves labeled term-type pairs and uses document context, when available, to assign types. Predictions outside the extracted type vocabulary are mapped to the closest available type using embedding similarity.

4. **Taxonomy Discovery.** The learner generates candidate parent-child pairs from the extracted types. Retrieved positive and negative examples guide the model in distinguishing ``is-a`` relations from related or invalid pairs.

5. **Non-Taxonomic Relation Extraction.** Retrieved examples, document context, and type constraints guide relation extraction. The prompted variant uses the main model, while the fine-tuned variant uses a separately served QLoRA adapter. A TF-IDF gate can skip documents unlikely to contain non-taxonomic relations.


.. note::

   * LIST-CortAIx learners use an OpenAI-compatible endpoint for LLM inference. Ensure the required model is served before prediction.
   * Set ``base_url`` to the serving endpoint and ``model_id`` to the model name exposed by the server. Use any non-empty ``api_key`` if authentication is not required.
   * ``learner.load()`` loads the ``all-MiniLM-L6-v2`` embedding model locally, not the LLM. Use ``llm_profile="openai"`` for endpoints that do not support Qwen-specific vLLM options, such as Ollama.

Data Preparation
----------------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

The construction examples use the FOAF ontology as a running example. Its taxonomic relations are split into training and test sets before generating synthetic documents.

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

Use ``SyntheticGenerator`` for the two ontology partitions. In this example, synthetic-data extraction uses ``gpt-4o-mini`` through an API. Fill in your keys directly in the script, and do not commit them.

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

Convert the generated documents into records for ontology construction. The fine-tuned example below uses BBC Programmes instead of FOAF, so it also includes non-taxonomic training relations. See `Text2Onto <https://ontolearner.readthedocs.io/learning_tasks/text2onto.html>`_ for details.

.. code-block:: python

   task = "ontology_construction"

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

   See the `Text2Onto Construction Example <https://github.com/sciknoworg/OntoLearner/blob/dev/examples/text2onto_construction.py>`_ for complete data preparation workflow.

Ontology Construction
---------------------

Initialize Learner
~~~~~~~~~~~~~~~~~~

The ``LISTCortAIxPrimitiveLearner`` runs all five ontology construction stages using ``Qwen3.5-27B`` with retrieval-augmented prompting.

.. code-block:: python

   from ontolearner.learner.primitive import LISTCortAIxPrimitiveLearner

   task = "ontology_construction"

   # Configure the Qwen endpoint
   qwen_client = OpenAI(
       api_key="",   # Your API key (any non-empty value if your server has none)
       base_url="",  # Your OpenAI-compatible endpoint serving Qwen/Qwen3.5-27B
   )

   # Initialize the LISTCortAIx construction learner
   learner = LISTCortAIxPrimitiveLearner(
       model_id="Qwen/Qwen3.5-27B",
       taxonomy_batch_size=10,
       relation_gate_threshold=0.65,
       client=qwen_client,
   )
   learner.load()


.. note::

   Ensure the model is served at ``base_url`` before inference. The default ``llm_profile="qwen"`` uses Qwen-specific vLLM options; use ``llm_profile="openai"`` for servers that only accept standard OpenAI request parameters.

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Index the training documents and train the term and relation gates
   learner.fit(train_data, task=task, ontologizer=False)

   # Predict primitive ontology triples
   predicts = learner.predict(test_data, task=task, ontologizer=False)

   print(predicts)

The predictions contain the sample ``id`` and generated ``primitive-ontology-triples`` for each input document.

Ontology Construction (Fine-Tuning)
-----------------------------------

The ``LISTCortAIxFTPrimitiveLearner`` uses the same first four stages as the prompted learner but extracts non-taxonomic relations using a QLoRA adapter on ``Qwen/Qwen3-14B``. Use BBC Programmes ontology instead of FOAF for more training data, retaining its non-taxonomic relations, and **rerun** the document generation and preprocessing steps above.

Initialize Learner
~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from openai import OpenAI
   from ontolearner.learner.primitive import LISTCortAIxFTPrimitiveLearner

   task = "ontology_construction"
   adapter_path = None  # Set to the saved adapter path after fine-tuning

   # Configure the main Qwen endpoint
   qwen_client = OpenAI(
       api_key="",
       base_url="",  # Endpoint serving Qwen/Qwen3.5-27B
   )

   # Configure the fine-tuned adapter endpoint
   relation_client = OpenAI(
       api_key="",
       base_url="",  # Endpoint serving the adapter
   )

   # Initialize the fine-tuned construction learner
   learner = LISTCortAIxFTPrimitiveLearner(
       model_id="Qwen/Qwen3.5-27B",
       relation_model_id="relation-ft",
       adapter_path=adapter_path,
       output_dir="./results/listcortaix_relation_adapter",
       client=qwen_client,
       relation_client=relation_client,
   )
   learner.load()


Serve the Adapter
~~~~~~~~~~~~~~~~~

After fine-tuning, serve the saved adapter through an OpenAI-compatible server such as vLLM. Use the adapter path printed after fine-tuning in ``--lora-modules``.

.. code-block:: bash

   vllm serve Qwen/Qwen3-14B --enable-lora --max-lora-rank 16 --lora-modules relation-ft=./results/listcortaix_relation_adapter

Set ``adapter_path`` to the saved adapter directory and configure ``relation_client`` with the serving endpoint before running prediction again.

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Fit the learner on the training data
   learner.fit(train_data, task=task, ontologizer=False)

   # First run trains and saves the adapter
   if adapter_path is None:
       raise SystemExit(f"Adapter saved to: {learner.adapter_path}")

   # Predict primitive ontology triples
   predicts = learner.predict(test_data,task=task,ontologizer=False,)

   print(predicts)

.. note::

   * Fine-tuning requires a GPU and the ``torch``, ``transformers``, ``trl``, ``peft``, ``datasets``, and ``bitsandbytes`` packages.
   * The integration defaults to ``relation_gate=False`` and ``max_seq_length=4096`` as per submission. To match the paper's fine-tuned configuration, set ``relation_gate=True``, ``relation_gate_threshold=0.65``, and ``max_seq_length=8192``.

Text2Onto
---------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

``LISTCortAIxText2OntoLearner`` extracts ontology terms and types from textual documents using retrieval-augmented few-shot prompting. The example uses the OM ontology to generate synthetic documents for training and evaluation.

.. code-block:: python

   from ontolearner.ontology import OM

   # Load the OM ontology and extract ontological data
   ontology = OM()
   ontology.load()
   ontological_data = ontology.extract()

Generating Documents
~~~~~~~~~~~~~~~~~~~~

Use ``SyntheticGenerator`` to generate documents from the ontology and ``SyntheticDataSplitter`` to prepare the training and test sets.

.. code-block:: python

   from ontolearner.text2onto import SyntheticGenerator, SyntheticDataSplitter

   hf_token = ""  # Hugging Face token, if required

   # Configure the synthetic document generator
   generator = SyntheticGenerator(
       model_id="Qwen/Qwen2.5-1.5B-Instruct",
       token=hf_token,
       device="auto",
       batch_size=10,
       max_new_tokens=2000,
   )

   # Generate synthetic Text2Onto documents
   synthetic_data = generator.generate(
       ontological_data=ontological_data,
       topic=ontology.domain,
   )

   # Split the documents into training and test sets
   splitter = SyntheticDataSplitter(
       synthetic_data=synthetic_data,
       onto_name=ontology.ontology_id,
   )

   train_data, val_data, test_data = splitter.train_test_val_split(
       train=0.8,
       val=0.0,
       test=0.2,
   )

Initialize Learner
~~~~~~~~~~~~~~~~~~

The learner retrieves similar training documents for term and type extraction. A TF-IDF classifier identifies documents that do not require term extraction.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.learner.text2onto import LISTCortAIxText2OntoLearner

   task = "text2onto"

   # Configure the Qwen endpoint
   qwen_client = OpenAI(
       api_key="",   # Your API key (any non-empty value if your server has none)
       base_url="",  # OpenAI-compatible endpoint serving Qwen/Qwen3.5-27B
   )

   # Initialize the LISTCortAIx Text2Onto learner
   learner = LISTCortAIxText2OntoLearner(
       model_id="Qwen/Qwen3.5-27B",
       client=qwen_client,
       k_term_examples=10,
       k_type_examples=20,
   )

   # Load the sentence embedding model
   learner.load()

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Index the training documents and train the term gate
   learner.fit(train_data, task=task, ontologizer=False)

   # Predict terms and types for each document
   predicts = learner.predict(test_data, task=task, ontologizer=False)

   print("Predictions:", predicts)

The predictions contain ``terms`` with ``doc_id`` and ``term`` fields, and ``types`` with ``doc_id`` and ``type`` fields.


Term Typing
-----------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

``LISTCortAIxTermTypingLearner`` retrieves similar labeled term-type pairs to assign ontology types to new terms. The example uses the AgrO ontology and ``qwen2.5:3b`` served through Ollama.

.. code-block:: python

   from ontolearner import train_test_split
   from ontolearner.ontology import AgrO

   # Load the AgrO ontology and extract ontological data
   ontology = AgrO()
   ontology.load()
   ontological_data = ontology.extract()

   # Split the ontology into training and test sets
   train_data, test_data = train_test_split(
       ontological_data,
       test_size=0.2,
       random_state=42,
   )

Initialize Learner
~~~~~~~~~~~~~~~~~~

Install ``qwen2.5:3b`` in Ollama and ensure the local server is running before inference.

.. code-block:: python

   from openai import OpenAI
   from ontolearner.learner.term_typing import LISTCortAIxTermTypingLearner

   task = "term-typing"

   # Configure the Ollama endpoint
   ollama_client = OpenAI(
       api_key="ollama",
       base_url="http://localhost:11434/v1",
   )

   # Initialize the LISTCortAIx term typing learner
   learner = LISTCortAIxTermTypingLearner(
       model_id="qwen2.5:3b",
       client=ollama_client,
       llm_profile="openai",
       k_examples=10,
       frequent_types=10,
       max_tokens=4096,
       workers=2,
   )

   # Load the sentence embedding model
   learner.load()

Learn and Predict
~~~~~~~~~~~~~~~~~

.. code-block:: python

   # Index the training term-type pairs
   learner.fit(train_data, task=task)

   # Predict ontology types for the test terms
   predicts = learner.predict(test_data, task=task)

   print("Predictions:", predicts)

The predictions contain each ``term`` and its associated ``types``.

Pipeline Usage
--------------

Alternatively, use ``LearnerPipeline`` to fit, predict, and evaluate Ontology Construction in one call. The same pattern works for the other examples with their corresponding learner and data. For Text2Onto, use ``task="text2onto"`` and ``ontologizer_data=False``; for Term Typing, use ``task="term-typing"`` and ``ontologizer_data=True``.

.. code-block:: python

   from ontolearner import LearnerPipeline

   task = "ontology_construction"  # Or "text2onto" ; "term-typing"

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

.. [#LISTCortAIx] Bannour Souihi, S., & Kara, S. (2026). LIST-CortAIx at LLMs4OL 2026 Task Flagship: Stage-wise Design and Evaluation of a Modular LLM Pipeline for Ontology Construction. Open Conference Proceedings, 11. Available at: https://doi.org/10.52825/ocp.v11i.3658

.. hint::

   For additional methods and configuration options, see the following classes in the Package Reference:

   * **Base Classes:** :class:`~ontolearner.learner.primitive.listcortaix.LISTCortAIxBasePrimitiveLearner` and :class:`~ontolearner.learner.text2onto.listcortaix.LISTCortAIxBaseLearner`.
   * **Learners:** :class:`~ontolearner.learner.primitive.listcortaix.LISTCortAIxPrimitiveLearner`, :class:`~ontolearner.learner.primitive.listcortaix.LISTCortAIxFTPrimitiveLearner`, :class:`~ontolearner.learner.text2onto.listcortaix.LISTCortAIxText2OntoLearner`, and :class:`~ontolearner.learner.term_typing.listcortaix.LISTCortAIxTermTypingLearner`.
