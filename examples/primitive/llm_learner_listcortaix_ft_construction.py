from openai import OpenAI
from ontolearner import LearnerPipeline, train_test_split
from ontolearner.ontology import BBCProgrammes
from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor
from ontolearner.learner.primitive import LISTCortAIxFTPrimitiveLearner

# Your keys (do not commit them)
api_key = ""  # OpenAI API key
hf_token = ""  # Hugging Face token, if the model needs one
qwen_api_key = ""  # API key for Qwen inference (any non-empty value if your server has none)
qwen_base_url = ""  # OpenAI-compatible endpoint serving Qwen/Qwen3.5-27B
relation_base_url = ""  # OpenAI-compatible endpoint serving the fine-tuned adapter
adapter_path = None  # Trained adapter served at relation_base_url; None fine-tunes one first

if not api_key or not qwen_api_key or not qwen_base_url:
    raise ValueError("Set the required API keys and endpoint at the top of this script.")

# 1) Load & split (BBC Programmes: its non-taxonomic relations are what the adapter learns)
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

# 3) Turn the documents into construction records
preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_construction", random_state=42)
train_data = preprocessor.preprocess(train_synthetic, train_ontology)
test_data = preprocessor.preprocess(test_synthetic, test_ontology)

# 4) Configure the fine-tuned LISTCortAIx learner (help(LISTCortAIxFTPrimitiveLearner) lists all settings)
# Without adapter_path, fit trains a LoRA adapter on Qwen/Qwen3-14B for non-taxonomic relations (needs a GPU).
learner = LISTCortAIxFTPrimitiveLearner(
    model_id="Qwen/Qwen3.5-27B",
    relation_model_id="relation-ft",  # name the adapter is served under
    adapter_path=adapter_path,  # a trained adapter skips fine-tuning
    output_dir="./results/listcortaix_relation_adapter",  # the adapter is saved here
    client=OpenAI(api_key=qwen_api_key, base_url=qwen_base_url),
    relation_client=OpenAI(api_key=qwen_api_key, base_url=relation_base_url),
)

# 5) Train and serve the relation adapter (two runs of this script)
# First run (adapter_path = None): fit trains the LoRA adapter on Qwen/Qwen3-14B and saves it to output_dir, then the script stops.
# Next, serve the saved adapter behind an OpenAI-compatible endpoint, for example with vLLM:
#     vllm serve Qwen/Qwen3-14B --enable-lora --max-lora-rank 16 --lora-modules relation-ft=./results/listcortaix_relation_adapter
# Second run: set adapter_path to the saved adapter folder and relation_base_url to that server (e.g. "http://localhost:8000/v1"), then run the script again.
# Fine-tuning is skipped and the relation step calls the served "relation-ft" model.
if adapter_path is None:
    learner.load()
    learner.fit(train_data, task="ontology_construction", ontologizer=False)
    raise SystemExit(f"Adapter saved to {learner.adapter_path}; serve it and run again with adapter_path set.")

# 6) Build pipeline
pipeline = LearnerPipeline(
    llm=learner,
    llm_id="Qwen/Qwen3.5-27B",  # label for bookkeeping
    ontologizer_data=False,  # records go to the learner as they are
)

# 7) Train + predict + evaluate
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="ontology_construction",
    evaluate=True,
    ontologizer_data=False,
)

print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs["elapsed_time"])