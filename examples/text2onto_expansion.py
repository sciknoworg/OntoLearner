import json

from openai import OpenAI
from ontolearner import train_test_split
from ontolearner.ontology import FOAF
from ontolearner.text2onto import SyntheticGenerator, SyntheticDataPreprocessor

# Your keys (do not commit them)
api_key = ""   # OpenAI API key
hf_token = ""  # Hugging Face token, if the model needs one
if not api_key:
    raise ValueError("Set api_key at the top of this script.")

# 1) Load & split (FOAF taxonomy only: its typings and most other relations just say "is a Class")
ontology = FOAF()
ontology.load()
data = ontology.extract()
data.term_typings = []
data.type_non_taxonomic_relations.non_taxonomies = []
train_ontology, test_ontology = train_test_split(data, test_size=0.5, random_state=42)  # different relations per part

# 2) Generate synthetic documents from each part
generator = SyntheticGenerator(
    model_id="Qwen/Qwen2.5-0.5B-Instruct",  # writes the documents
    token=hf_token,
    extraction_method="openai",  # OpenAI parses the model's output
    openai_api_key=api_key,
    openai_model="gpt-4o-mini",
    batch_size=5,  # relations per document
    generation_batch_size=2,
    min_pseudo_sentences=1,
    max_input_length=2000,
    max_new_tokens=2000,
)
train_synthetic = generator.generate(ontological_data=train_ontology, topic=ontology.domain)
test_synthetic = generator.generate(ontological_data=test_ontology, topic=ontology.domain)

# 3) Clean the documents (an LLM judge drops those that don't match their relations) and turn them into
#    expansion records: each record's triples split into an initial ontology and the triples that extend it
#    (records with nothing to extend are dropped)
preprocessor = SyntheticDataPreprocessor(client=OpenAI(api_key=api_key), task="ontology_expansion", random_state=42)
train_data = preprocessor.preprocess(train_synthetic, train_ontology)
test_data = preprocessor.preprocess(test_synthetic, test_ontology)

print("Train records:", len(train_data), "| Test records:", len(test_data))
if train_data:
    print(json.dumps(train_data[0], indent=2, ensure_ascii=False)[:1500])  # one record, shortened