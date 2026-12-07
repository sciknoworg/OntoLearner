from openai import OpenAI
from ontolearner import AgrO, train_test_split, evaluation_report
from ontolearner.learner.taxonomy_discovery import GenuineKnowledgeHybridLearner

# 1) Load & split
ontology = AgrO()
ontology.load()
data = ontology.extract()

train_data, test_data = train_test_split(
    data, test_size=0.2, random_state=42
)

# Configure the Claude-compatible endpoint
claude_client = OpenAI(
    api_key="",   # Your Claude API key
    base_url="",  # Your OpenAI-compatible Claude endpoint
)

# 2) Configure the GenuineKnowledge hybrid rule + LLM taxonomy learner
# It induces surface patterns, applies rules, extracts edges from embedding clusters, and verifies every candidate edge with the LLM.
hybrid_learner = GenuineKnowledgeHybridLearner(
    model_id="claude-opus-4-7",
    domain_hint="Agronomy concepts from the Agronomy Ontology (AgrO), such as agronomic practices, crop management, field experiments, plant and soil traits, treatments, inputs and measurement variables.",
    embedding_model_id="sentence-transformers/all-MiniLM-L6-v2",
    device="cpu",
    batch_size=300,
    max_workers=16,
    client=claude_client,
    cache_dir="./results/genuineknowledge_hybrid",
)

hybrid_learner.load()

# 3) Train + predict
# The learner is training-free, so fit() only checks the task.
hybrid_learner.fit(
    train_data,
    task="taxonomy-discovery",
    ontologizer=True,
)

predictions = hybrid_learner.predict(
    test_data,
    task="taxonomy-discovery",
    ontologizer=True,
)

# 4) Evaluate
ground_truth = hybrid_learner.tasks_ground_truth_former(
    data=test_data,
    task="taxonomy-discovery"
)

metrics = evaluation_report(
    y_true=ground_truth,
    y_pred=predictions,
    task="taxonomy-discovery"
)

print("Metrics:", metrics)
print("Predictions:", predictions)
