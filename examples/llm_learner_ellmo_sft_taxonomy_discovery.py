# Import core modules from the OntoLearner library
from ontolearner import GeoNames, train_test_split, LearnerPipeline

# Import ELLMo's fine-tuned three-way cross-encoder learner
from ontolearner.learner.taxonomy_discovery import ELLMoSFTLearner

# 1) Load the GeoNames ontology and split its is-a links into train and test sets
ontology = GeoNames()
ontology.load()
data = ontology.extract()
train_data, test_data = train_test_split(data, test_size=0.2, random_state=42)

# 2) Configure the learner: one model reads a pair (A, B) and says "A is-a B", "B is-a A" or "not related"
learner = ELLMoSFTLearner(
    model_id="sentence-transformers/all-MiniLM-L6-v2",  # small model (22M parameters); the team used ModernBERT-large
    epochs=3,  # training passes; the best one on the validation pairs is kept
    validation_fraction=0.1,  # share of the training links kept out for that choice
    device="cpu",  # a small model trains fast enough on a CPU
    work_dir="./results/ellmo_sft_small/",  # where the trained model is saved
)

# 3) Build the pipeline
pipeline = LearnerPipeline(llm=learner, llm_id=learner.model_id, ontologizer_data=True)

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