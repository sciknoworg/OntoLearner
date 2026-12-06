from openai import OpenAI
from ontolearner import LearnerPipeline, train_test_split
from ontolearner.ontology import BBCCoreConcepts
from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor
from ontolearner.learner.primitive import HybridAISquaredSFTLearner

# Your keys (do not commit them)
api_key = ""   # OpenAI API key
hf_token = ""  # Hugging Face token, if the model needs one
if not api_key:
    raise ValueError("Set api_key at the top of this script.")

# 1) Load & split (BBC Core Concepts taxonomy: 25 is-a relations; FOAF's 11 give too few records to fine-tune on)
ontology = BBCCoreConcepts()
ontology.load()
data = ontology.extract()
data.term_typings = []
data.type_non_taxonomic_relations.non_taxonomies = []
train_ontology, test_ontology = train_test_split(data, test_size=0.3, random_state=42)  # 70% for training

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

# 3) Turn the documents into expansion records
preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_expansion", random_state=42)
train_data = preprocessor.preprocess(train_synthetic, train_ontology)
test_data = preprocessor.preprocess(test_synthetic, test_ontology)

# 4) Configure the fine-tuned learner: fit trains a LoRA adapter (help(HybridAISquaredSFTLearner) lists all settings)
learner = HybridAISquaredSFTLearner(
    model_id="Qwen/Qwen3-0.6B",  # small base model for CPU; the submission fine-tuned Qwen/Qwen3-14B
    device="cpu",  # "cuda" trains in 4-bit, as in the submission
    output_dir="./results/hybridaisquared",  # the adapter is saved here; pass adapter_path= to reuse it
    max_new_tokens=512,  # the submission: 20000, with reasoning
    temperature=0.0,
    enable_thinking=False,  # no Qwen3 reasoning, to keep the CPU run short
)

# 5) Build pipeline
pipeline = LearnerPipeline(
    llm=learner,
    llm_id=learner.model_id,  # the pipeline loads this model
    ontologizer_data=False,  # records go to the learner as they are
)

# 6) Fine-tune + predict + evaluate
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="ontology_expansion",
    evaluate=True,
    ontologizer_data=False,
)

print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs["elapsed_time"])