# Import core modules from the OntoLearner library
from ontolearner import GeoNames, train_test_split, LearnerPipeline

# Import ELLMo's random forest learner
from ontolearner.learner.taxonomy_discovery import ELLMoRFLearner

# 1) Load the GeoNames ontology and split its is-a links into train and test sets
ontology = GeoNames()
ontology.load()
data = ontology.extract()
train_data, test_data = train_test_split(data, test_size=0.2, random_state=42)

# 2) Configure the learner: embeddings + a random forest pick related pairs, a cross-encoder sets the direction
learner = ELLMoRFLearner(
    direction_model_id="sentence-transformers/all-MiniLM-L6-v2",  # small model (22M parameters); the team used ModernBERT-large
    # The team used ten large embedding models (the default); two small ones keep the download small here
    embedding_models={
        "minilm-l6-v2": {"hf_name": "sentence-transformers/all-MiniLM-L6-v2", "prefix": "",
                         "feature_prefix": "minilm_l6_v2"},
        "mpnet": {"hf_name": "sentence-transformers/all-mpnet-base-v2", "prefix": "", "feature_prefix": "mpnet"},
    },
    device="cpu",  # small models run fine on a CPU
    work_dir="./results/ellmo_rf_small/",  # where the random forest and the direction model are saved
)

# 3) Build the pipeline
pipeline = LearnerPipeline(llm=learner, llm_id=learner.direction_model_id, ontologizer_data=True)

# 4) Train, predict and evaluate
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="taxonomy-discovery",
    evaluate=True,
    ontologizer_data=True,
)

print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs["elapsed_time"])
print(outputs)