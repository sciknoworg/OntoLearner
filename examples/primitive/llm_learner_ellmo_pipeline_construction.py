import gc

from openai import OpenAI
from ontolearner import LearnerPipeline, train_test_split
from ontolearner.ontology import BBCProgrammes
from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor
from ontolearner.learner.primitive import ELLMoPipelineLearner

# Your keys (do not commit them)
api_key = ""
hf_token = ""  # Hugging Face token, if the model needs one
if not api_key:
    raise ValueError("Set api_key at the top of this script.")

# 1) Load & split (BBC Programmes: its non-taxonomic relations train the relation classifiers)
ontology = BBCProgrammes()
ontology.load()
data = ontology.extract()
data.term_typings = []
train_ontology, test_ontology = train_test_split(data, test_size=0.5, random_state=42)

# 2) Generate synthetic documents from each part
generator = SyntheticGenerator(
    model_id="Qwen/Qwen2.5-0.5B-Instruct",  # writes the documents
    token=hf_token,
    extraction_method="openai",  # OpenAI parses the model's output
    openai_api_key=api_key,
    openai_model="gpt-4o-mini",
    batch_size=5,  # relations per document
    min_pseudo_sentences=1,
    generation_batch_size=2,
    max_input_length=2000,
    max_new_tokens=2000,
)
train_synthetic = generator.generate(ontological_data=train_ontology, topic=ontology.domain)
test_synthetic = generator.generate(ontological_data=test_ontology, topic=ontology.domain)
del generator  # free the model's memory
gc.collect()

# 3) Turn the documents into construction records
preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_construction", random_state=42)
train_data = preprocessor.preprocess(train_synthetic, train_ontology)
test_data = preprocessor.preprocess(test_synthetic, test_ontology)

# 4) Configure the ELLMo pipeline learner (help(ELLMoPipelineLearner) lists all settings)
learner = ELLMoPipelineLearner(
    model_id="gpt-4o-mini",  # the submission: google/gemma-4-31B-it, with base_url set to its vLLM server
    api_key=api_key,
    embedding_model_id="text-embedding-3-small",  # the submission: all-MiniLM-L6-v2 on the same server
    enable_thinking=None,  # send no vLLM options (OpenAI rejects them)
)

# 5) Build pipeline
pipeline = LearnerPipeline(
    llm=learner,
    llm_id=learner.model_id,  # the pipeline loads this model
    ontologizer_data=False,  # records go to the learner as they are
)

# 6) Train the relation classifiers + predict + evaluate
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="ontology_construction",
    evaluate=True,
    ontologizer_data=False,
)

print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs["elapsed_time"])
