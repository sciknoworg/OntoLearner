from openai import OpenAI
from ontolearner import AgrO, train_test_split, LearnerPipeline
from ontolearner.learner.term_typing import LISTCortAIxTermTypingLearner

# Load ontology and split
ontology = AgrO()
ontology.load()

# Extract labeled items and split into train/test sets for evaluation
train_data, test_data = train_test_split(
    ontology.extract(), test_size=0.2, random_state=42
)

# Configure the Ollama endpoint (run: ollama pull qwen2.5:3b)
ollama_client = OpenAI(
    api_key="ollama",                      # Ollama ignores the key, but the client needs one
    base_url="http://localhost:11434/v1",  # Ollama's OpenAI-compatible endpoint
)

# Configure the LISTCortAIx term typing learner (help(LISTCortAIxTermTypingLearner) lists all settings)
llm_learner = LISTCortAIxTermTypingLearner(
    model_id="qwen2.5:3b",
    client=ollama_client,
    llm_profile="openai",
    k_examples=10,
    frequent_types=10,
    max_tokens=4096,
    workers=2,
)

# Build pipeline and run
pipeline = LearnerPipeline(
    llm=llm_learner,
    llm_id="qwen2.5:3b",
    ontologizer_data=True,
)

# Run the full learning pipeline on the Term-Typing task
outputs = pipeline(
    train_data=train_data,
    test_data=test_data,
    task="term-typing",
    evaluate=True,
    ontologizer_data=True,
)

# Display the evaluation results & time
print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs.get("elapsed_time"))
