from openai import OpenAI

# Import ontology loader/manager and Text2Onto utilities
from ontolearner.ontology import OM
from ontolearner.text2onto import SyntheticGenerator, SyntheticDataSplitter

# Import the pipeline orchestrator and the LISTCortAIx learner for Text2Onto
from ontolearner import LearnerPipeline
from ontolearner.learner.text2onto import LISTCortAIxText2OntoLearner

hf_token = ""  # Hugging Face token, if the model needs one

# ---- Synthetic generation configuration ----
# Instantiate the generator that turns ontology structures into pseudo-text samples
text2onto_synthetic_generator = SyntheticGenerator(
    model_id="Qwen/Qwen2.5-1.5B-Instruct",
    token=hf_token,
    device="auto",
    batch_size=10,
    max_new_tokens=2000,
)

# ---- Load ontology and extract structured data ----
# OM loads the ontology configured in your OntoLearner setup and exposes its domain metadata.
ontology = OM()
ontology.load()
ontological_data = ontology.extract()  # structured: term typings, taxonomies, relations, etc.

# ---- Generate synthetic Text2Onto samples ----
# Uses the ontology's extracted structures + domain/topic to create synthetic training examples.
synthetic_data = text2onto_synthetic_generator.generate(
    ontological_data=ontological_data,
    topic=ontology.domain,
)

# ---- Split into train/val/test ----
# Wrap the synthetic dataset with a splitter utility for reproducible partitioning.
splitter = SyntheticDataSplitter(
    synthetic_data=synthetic_data,
    onto_name=ontology.ontology_id,  # used to tag/identify outputs for this ontology
)

# val=0.0 keeps the API consistent while skipping validation split in this run.
train_data, val_data, test_data = splitter.train_test_val_split(
    train=0.8,
    val=0.0,
    test=0.2,
)

# ---- Configure the Qwen endpoint ----
qwen_client = OpenAI(
    api_key="",   # Your API key (any non-empty value if your server has none)
    base_url="",  # Your OpenAI-compatible endpoint serving Qwen/Qwen3.5-27B
)

# ---- Configure the LISTCortAIx learner for Text2Onto ----
# Term and type extraction with retrieved few-shot examples (help(LISTCortAIxText2OntoLearner) lists all settings)
text2ontolearner = LISTCortAIxText2OntoLearner(
    model_id="Qwen/Qwen3.5-27B",
    client=qwen_client,
    k_term_examples=10,  # similar training documents with terms per prompt
    k_type_examples=20,  # similar training documents with types per prompt
)

# Build pipeline and run
pipeline = LearnerPipeline(
    llm=text2ontolearner,
    llm_id="Qwen/Qwen3.5-27B",
    ontologizer_data=False,
)

# Run the full learning pipeline on the Text2Onto task
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="text2onto",
    evaluate=True,
    ontologizer_data=False,
)

# Display the evaluation results
print("Metrics:", outputs.get("metrics"))

# Display total elapsed time for learning + prediction + evaluation
print("Elapsed time:", outputs.get("elapsed_time"))