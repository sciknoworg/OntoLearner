# Import core modules from the OntoLearner library
from ontolearner import train_test_split, LearnerPipeline
from ontolearner.ontology import FOAF

# Import ELLMo's zero-shot prompting learner
from ontolearner.learner.taxonomy_discovery import ELLMoZSLearner


# Fill in your key directly here, and do not commit it
api_key = ""  # OpenAI API key

# 1) Load the FOAF ontology (11 is-a links) and split them into train and test sets
ontology = FOAF()
ontology.load()
data = ontology.extract()
# 2) Configure the learner: the LLM gets all test types and lists the is-a links among them
llm_learner = ELLMoZSLearner(
    model_id="gpt-4o-mini",  # the team: google/gemma-4-31B-it on vLLM (base_url=...)
    api_key=api_key,
    ask_for_triples=True,  # answer with triples instead of an N x N matrix (much shorter for many types)
    max_new_tokens=16384,  # the longest answer gpt-4o-mini allows
)

# 3) Build the pipeline (there is nothing to train; fit does nothing)
pipeline = LearnerPipeline(llm=llm_learner, llm_id=llm_learner.model_id, ontologizer_data=True)

# 4) Predict and evaluate
outputs = pipeline(
    train_data=data,
    test_data=data,
    task="taxonomy-discovery",
    evaluate=True,
    ontologizer_data=True,
)

print("Metrics:", outputs.get("metrics"))
print("Elapsed time:", outputs["elapsed_time"])
print(outputs)
