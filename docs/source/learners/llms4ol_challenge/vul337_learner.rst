VUL337 Learner
==============

.. sidebar:: VUL337 Learner Examples

   * `FS Construction <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_vul337_fs_construction.py>`_
   * `ZS Expansion <https://github.com/sciknoworg/OntoLearner/blob/main/examples/llm_learner_vul337_zs_expansion.py>`_

The VUL337 learners cover **ontology construction** and **ontology
expansion** with large language models. They read a text (and, for expansion,
its terms, types and initial triples) and predict ``[subject, relation,
object]`` triples.

.. hint::

   Both learners are in one file, ``ontolearner/learner/primitive/vul337.py``:
   ``VUL337FSLearner`` for construction and ``VUL337ZSLearner`` for expansion.

Overview
--------

.. image:: ../images/vlu337ol.PNG
   :alt: VUL337 learner
   :align: center
   :width: 90%

1. **Four-step construction** (``VUL337FSLearner``). It builds each
   document's ontology from ``is-a`` and ``instance-of`` triples, in four
   steps. Each step asks a chat model:

   * **Endpoint discovery**: find the passages of the text that hold evidence,
     extract candidate entities, match them to labels seen in training, and
     keep a ranked set of entities.
   * **Pair proposal**: build and rank (subject, parent) pairs of those
     entities.
   * **Parent selection**: for each subject, choose its parents among its
     pairs. This gives a first graph.
   * **Graph revision**: check and correct that graph, with similar training
     documents as examples.

   It is few-shot: ``fit`` keeps the training records, which the steps use as
   examples; nothing is trained. The default model is DeepSeek V4 Pro.
2. **Parent choice** (``VUL337ZSLearner``). For each record, the new
   terms are its terms and types that are not yet in its initial ontology. One
   request gives every new term one parent, chosen among the parents of the
   initial ontology, and one relation. It is zero-shot: ``fit`` does nothing.
   The default model is Xiaomi's ``mimo-v2.5-pro``.

Both learners call an OpenAI-compatible API (``base_url``); OpenAI models work
as well.

Ontology Construction
---------------------

Loading Ontological Data
~~~~~~~~~~~~~~~~~~~~~~~~

The construction example uses the FOAF taxonomy.

.. code-block:: python

   from ontolearner import train_test_split
   from ontolearner.ontology import FOAF

   ontology = FOAF()
   ontology.load()
   data = ontology.extract()
   data.term_typings = []
   data.type_non_taxonomic_relations.non_taxonomies = []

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

.. code-block:: python

   from ontolearner.learner.primitive import VUL337FSLearner

   learner = VUL337FSLearner(
       model_id="gpt-4o-mini",  # default: DeepSeek-V4-Pro
       api_key=api_key,
       base_url="https://api.openai.com/v1",  # default: DeepSeek's API
       thinking_type=None,  # send no "thinking" field (OpenAI does not know it)
       max_parallel_requests=4,  # documents sent at the same time
   )

With ``cache_dir="./results/vul337"``, the model's answers are saved there, so
a repeated run does not send the same request again.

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

Settings and Prompts
~~~~~~~~~~~~~~~~~~~~

The model settings that all four steps share are arguments: ``model_id``,
``base_url``, ``temperature``, ``thinking_type``, ``max_tokens_field``,
``max_retries``, ``empty_answer_retries`` and ``max_parallel_requests``. The
other settings of each step (budgets, thresholds, timeouts) are one dict per
step: ``endpoint_discovery_settings``, ``pair_proposal_settings``,
``parent_selection_settings`` and ``graph_revision_settings``. A dict given
here changes only the settings it names; the others keep their defaults.
``system_prompts`` holds the instructions sent with each of the 12 kinds of
request, by name (``endpoint_extraction``, ``pair_proposal``,
``parent_subject_group``, ``graph_revision`` and others), and changes them the
same way. ``learner.get_config()`` returns all current settings (without the
API key).

.. code-block:: python

   learner = VUL337FSLearner(
       model_id="gpt-4o-mini",
       api_key=api_key,
       base_url="https://api.openai.com/v1",
       thinking_type=None,
       graph_revision_settings={"max_verified_triples_per_doc": 30},  # keep at most 30 triples per document
       system_prompts={"graph_revision": "You are a careful ontology graph auditor. Return strict JSON only."},
   )
   print(learner.pair_proposal_settings["max_pairs_per_doc"])  # a default value: 220
   print(learner.system_prompts["parent_edge_critic"])

Running the Steps One by One
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each step is also a public method. Each one takes what the step before it
returned and adds its own result, so you can look at the result of any step.

.. code-block:: python

   learner.fit(train_data, task="ontology_construction", ontologizer=False)  # keeps the examples
   work = learner.discover_endpoints(test_data)   # 1. adds candidates, candidate_pairs, evidence_windows
   work = learner.propose_pairs(work)             # 2. adds pairs
   work = learner.select_parents(work)            # 3. adds base_graph
   work = learner.revise_graph(work)              # 4. adds graph
   print(work["graph"][0]["primitive_ontology_triples"])

Ontology Expansion
------------------

``VUL337ZSLearner`` expands ontologies. Prepare the records
with ``task="ontology_expansion"``; the example uses BBC Programmes.

.. code-block:: python

   from ontolearner.ontology import BBCProgrammes
   from ontolearner.learner.primitive import VUL337ZSLearner

   ontology = BBCProgrammes()
   ontology.load()
   data = ontology.extract()
   data.term_typings = []
   train_ontology, test_ontology = train_test_split(data, test_size=0.5, random_state=42)

   # ... generate the documents as above, then:
   preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_expansion", random_state=42)
   train_data = preprocessor.preprocess(train_synthetic, train_ontology)
   test_data = preprocessor.preprocess(test_synthetic, test_ontology)

   learner = VUL337ZSLearner(
       model_id="gpt-4o-mini",  # default: mimo-v2.5-pro
       api_key=api_key,
       base_url="https://api.openai.com/v1",  # default: Xiaomi MiMo's API
       thinking_type=None,  # send no "thinking" field (OpenAI rejects it)
   )
   pipeline = LearnerPipeline(llm=learner, llm_id=learner.model_id, ontologizer_data=False)
   outputs = pipeline(
       train_data=train_data,
       test_data=test_data,
       task="ontology_expansion",
       evaluate=True,
       ontologizer_data=False,
   )

The prompts are arguments: ``system_prompt``, ``user_prompt_template``
(placeholders ``{context}``, ``{triples}``, ``{parents}``, ``{relations}`` and
``{terms}``) and ``relations``, the relations the model may use after those of
the record's initial ontology. ``learner.expand_record(record)`` predicts one
record.

References
----------

.. [#VUL337] Deng, C., Fan, Y., Zeng, C., & Zhang, C. (2026). VUL337-OL at LLMs4OL 2026 Tasks Flagship and Reuse: Task-Native Constraints for Ontology Construction and Extension. Open Conference Proceedings, 11. Available at: https://doi.org/10.52825/ocp.v11i.3665
