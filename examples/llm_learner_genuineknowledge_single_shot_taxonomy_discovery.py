from openai import OpenAI
from ontolearner import AgrO, train_test_split, evaluation_report
from ontolearner.learner.taxonomy_discovery import GenuineKnowledgeSingleShotLearner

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

# 2) Configure the GenuineKnowledge single-shot taxonomy learner
single_shot_learner = GenuineKnowledgeSingleShotLearner(
    model_id="claude-opus-4-7",
    domain_hint="Agronomy concepts from the Agronomy Ontology (AgrO), such as agronomic practices, crop management, field experiments, plant and soil traits, treatments, inputs and measurement variables.",
    edge_count_range=(150, 250),
    max_tokens=16000,
    client=claude_client,
    cache_dir="./results/genuineknowledge_single_shot",
)

single_shot_learner.load()

# 3) Train + predict
# The learner is training-free, so fit() only checks the task.
single_shot_learner.fit(
    train_data,
    task="taxonomy-discovery",
    ontologizer=True,
)

predictions = single_shot_learner.predict(
    test_data,
    task="taxonomy-discovery",
    ontologizer=True,
)

# 4) Evaluate
ground_truth = single_shot_learner.tasks_ground_truth_former(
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
