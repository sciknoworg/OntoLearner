# Copyright (c) 2025 SciKnowOrg
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      https://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from abc import ABC
from typing import Any, List, Optional, Dict
from transformers import AutoModelForCausalLM, AutoTokenizer
import torch
import torch.nn.functional as F
from sentence_transformers import SentenceTransformer
from collections import defaultdict
import copy
import inspect

class AutoLearner(ABC):
    """
    Abstract base class for ontology learning models.

    This class defines the standard interface for all learning models in OntoLearner,
    including retrieval-based, LLM-based, and hybrid approaches. All concrete learner
    implementations must inherit from this class and implement the required methods.
    """

    def __init__(self, **kwargs: Any):
        """
        Initialize the learner with optional configuration parameters.

        Args:
            **kwargs: Arbitrary keyword arguments for learner configuration.
                     Specific parameters depend on the concrete implementation.
        """
        pass

    def get_config(self, verbose: bool = True) -> Dict[str, Any]:
        """
        Return the default configuration of the learner.

        This method retrieves the current values of constructor parameters,
        excluding the API key and parameters without corresponding instance attributes.

        Args:
            verbose: Whether to display the configuration.

        Returns:
            Dictionary mapping constructor parameter names to their current values.
        """
        config = {
            name: copy.deepcopy(getattr(self, name))
            for name, param in inspect.signature(type(self).__init__).parameters.items()
            if name not in ("self", "api_key")
               and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
               and hasattr(self, name)
        }

        if verbose:
            print(f"\n{type(self).__name__} configuration:\n")
            for name, value in config.items():
                separator = "\n" if isinstance(value, str) and "\n" in value else " "
                print(f"{name}:{separator}{value}")

        return config

    def load(self, **kwargs: Any):
        """
        Load pre-trained models, embeddings, or other required components.

        This method should initialize all necessary components for the learner,
        such as loading pre-trained language models, embedding models, or
        other resources required for the specific learning approach.

        Args:
            **kwargs: Configuration parameters for loading components.
                     Common parameters include model_id, token, device, etc.

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        pass

    def fit(self, train_data: Any, task: str, ontologizer: bool=True):
        """
        Train the learner on the provided training data for a specific task.

        This method adapts the learner to the training data, which may involve
        indexing examples for retrieval, fine-tuning models, or preparing
        task-specific components.

        Args:
            train_data: Training data containing ontological information.
                       Format depends on the specific task and implementation.
            task: The ontology learning task to train for. Supported tasks:
                 - "term-typing": Predict semantic types for terms
                 - "taxonomy-discovery": Identify hierarchical relationships
                 - "non-taxonomy-discovery": Identify non-hierarchical relationships
                 - "text2onto" : Extract ontology terms and their semantic types from documents

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        train_data = self.tasks_data_former(data=train_data, task=task, test=False) if ontologizer else train_data
        if task == 'term-typing':
            self._term_typing(train_data, test=False)
        elif task == 'taxonomy-discovery':
            self._taxonomy_discovery(train_data, test=False)
        elif task == 'non-taxonomic-re':
            self._non_taxonomic_re(train_data, test=False)
        elif task == 'text2onto':
            self._text2onto(train_data, test=False)
        else:
            raise ValueError(f"{task} is not a valid task.")


    def predict(self, eval_data: Any, task: str, ontologizer: bool=True) -> Any:
        """
        Make predictions on evaluation data for a specific task.

        This method applies the trained learner to new data and returns
        predictions in a format appropriate for the specified task.

        Args:
            eval_data: Evaluation data to make predictions on.
                      Format depends on the specific task and implementation.
            task: The ontology learning task to perform predictions for.
                 Must match the task used during training.

        Returns:
            Predictions in a format appropriate for the task:
            - term-typing: List of predicted types for each term
            - taxonomy-discovery: Boolean predictions for relationships
            - non-taxonomy-discovery: Predicted relation types
            - text2onto : Extract ontology terms and their semantic types from documents

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        eval_data = self.tasks_data_former(data=eval_data, task=task, test=True) if ontologizer else eval_data

        if task == 'term-typing':
            return self._term_typing(eval_data, test=True)
        elif task == 'taxonomy-discovery':
            return self._taxonomy_discovery(eval_data, test=True)
        elif task == 'non-taxonomic-re':
            return self._non_taxonomic_re(eval_data, test=True)
        elif task == 'text2onto':
            return self._text2onto(eval_data, test=True)
        else:
            raise ValueError(f"{task} is not a valid task.")

    def fit_predict(self, train_data: Any, eval_data: Any, task: str) -> Any:
        """
        Train the learner and make predictions in a single step.

        This convenience method combines the fit and predict operations,
        which is useful for workflows that don't require separate training
        and prediction phases.

        Args:
            train_data: Training data for the learner.
            eval_data: Evaluation data to make predictions on.
            task: The ontology learning task to perform.

        Returns:
            Predictions from the predict method.
        """
        self.fit(train_data, task)
        predictions = self.predict(eval_data, task)
        return predictions

    def _term_typing(self, data: Any, test: bool = False) -> Optional[Any]:
        pass

    def _taxonomy_discovery(self, data: Any, test: bool = False) -> Optional[Any]:
        pass

    def _non_taxonomic_re(self, data: Any, test: bool = False) -> Optional[Any]:
        pass

    def _text2onto(self, data: Any, test: bool = False) -> Optional[Any]:
        pass

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> List[str | Dict[str, str]]:
        formatted_data = []
        if task == "term-typing":
            for typing in data.term_typings:
                if test:
                    formatted_data.append(typing.term)
                else:
                    formatted_data += typing.types
            formatted_data = list(set(formatted_data))
        if task == "taxonomy-discovery":
            for taxonomic_pairs in data.type_taxonomies.taxonomies:
                formatted_data.append(taxonomic_pairs.parent)
                formatted_data.append(taxonomic_pairs.child)
            formatted_data = list(set(formatted_data))
        if task == "non-taxonomic-re":
            non_taxonomic_types = []
            non_taxonomic_res = []
            for non_taxonomic_triplets in data.type_non_taxonomic_relations.non_taxonomies:
                non_taxonomic_types.append(non_taxonomic_triplets.head)
                non_taxonomic_types.append(non_taxonomic_triplets.tail)
                non_taxonomic_res.append(non_taxonomic_triplets.relation)
            non_taxonomic_types = list(set(non_taxonomic_types))
            non_taxonomic_res = list(set(non_taxonomic_res))
            formatted_data = {"types": non_taxonomic_types, "relations": non_taxonomic_res}

        return formatted_data

    def tasks_ground_truth_former(self, data: Any, task: str) -> List[Dict[str, str]]:
        formatted_data = []
        if task == "term-typing":
            for typing in data.term_typings:
                formatted_data.append({"term": typing.term, "types": typing.types})
        if task == "taxonomy-discovery":
            for taxonomic_pairs in data.type_taxonomies.taxonomies:
                formatted_data.append({"parent": taxonomic_pairs.parent, "child": taxonomic_pairs.child})
        if task == "non-taxonomic-re":
            for non_taxonomic_triplets in data.type_non_taxonomic_relations.non_taxonomies:
                formatted_data.append({"head": non_taxonomic_triplets.head,
                                       "tail": non_taxonomic_triplets.tail,
                                       "relation": non_taxonomic_triplets.relation})
        if task == "text2onto":
            terms2docs = data.get("terms2docs", {}) or {}
            terms2types = data.get("terms2types", {}) or {}

            # gold doc→terms
            gold_terms = []
            for term, doc_ids in terms2docs.items():
                for doc_id in doc_ids or []:
                    gold_terms.append({"doc_id": doc_id, "term": term})

            # gold doc→types derived via doc→terms + term→types
            doc2types = defaultdict(set)
            for term, doc_ids in terms2docs.items():
                for doc_id in doc_ids or []:
                    for ty in (terms2types.get(term, []) or []):
                        if isinstance(ty, str) and ty.strip():
                            doc2types[doc_id].add(ty.strip())
            gold_types = [{"doc_id": doc_id, "type": ty} for doc_id, tys in doc2types.items() for ty in tys]
            return {"terms": gold_terms, "types": gold_types}

        return formatted_data

class PrimitiveOntologyLearner(AutoLearner):
    """
    Base class for primitive ontology construction and expansion.

    This class extends AutoLearner to support constructing ontologies from
    textual documents and expanding existing ontologies with new triples.
    Concrete learners implement the corresponding task-specific methods.
    """

    def fit(self, train_data: Any, task: str, ontologizer: bool=True):
        """
        Train the learner on the provided data for a specific task.

        This may involve fine-tuning a model, indexing examples, or preparing
        the information required for ontology learning.

        Args:
            train_data: Training data containing documents and ontology information.
            task: The ontology learning task to train for. Supported tasks:
                 - "ontology_construction": Construct an ontology from documents
                 - "ontology_expansion": Extend an existing primitive ontology

        Raises:
            ValueError: If the task is not supported.
        """
        train_data = self.tasks_data_former(data=train_data, task=task, test=False) if ontologizer else train_data

        if task == 'ontology_construction':
            self._ontology_construction(train_data, test=False)
        elif task == 'ontology_expansion':
            self._ontology_expansion(train_data, test=False)
        else:
            raise ValueError(f"{task} is not a valid task.")

    def predict(self, eval_data: Any, task: str, ontologizer: bool=True) -> Any:
        """
        Make predictions on evaluation data for a specific task.

        This method uses the provided documents and available ontology
        information to predict triples for construction or expansion.

        Args:
            eval_data: Evaluation data containing documents and ontology information.
            task: The ontology learning task to perform predictions for.

        Returns:
            Predicted ontology triples for the selected task.

        Raises:
            ValueError: If the task is not supported.
        """

        eval_data = self.tasks_data_former(data=eval_data, task=task, test=True) if ontologizer else eval_data

        if task == 'ontology_construction':
            return self._ontology_construction(eval_data, test=True)
        elif task == 'ontology_expansion':
            return self._ontology_expansion(eval_data, test=True)
        else:
            raise ValueError(f"{task} is not a valid task.")

    def _ontology_construction(self, data: Any, test: bool = False) -> Optional[Any]:
        raise NotImplementedError("Ontology construction must be implemented by the learner.")

    def _ontology_expansion(self, data: Any, test: bool = False) -> Optional[Any]:
        raise NotImplementedError("Ontology expansion must be implemented by the learner.")

    def tasks_data_former(self, data: Any, task: str, test: bool = False) -> List[Dict[str, Any]]:
        """
        Format the data for primitive ontology learning tasks.

        Training samples retain their annotations, while evaluation samples
        contain only the inputs required for prediction.

        Args:
            data: A sample dictionary or a list of sample dictionaries.
            task: The primitive ontology learning task.
            test: Whether to prepare the data for prediction.

        Returns:
            List of formatted samples.
        """
        formatted_data = []

        if isinstance(data, dict):
            data = [data]

        if task in ("ontology_construction", "ontology_expansion"):
            input_fields = (
                "id",
                "documents",
                "context",
                "initial-primitive-ontology-triples",
                "terms",
                "types",
            )

            for sample in data:
                if test:
                    formatted_data.append({
                        field: sample[field] for field in input_fields if field in sample
                    })
                else:
                    formatted_data.append(dict(sample))

        return formatted_data

    def tasks_ground_truth_former(self, data: Any, task: str) -> List[Dict[str, Any]]:
        """
        Extract ground-truth triples for primitive ontology learning tasks.

        Args:
            data: Evaluation samples containing ground-truth triples.
            task: The primitive ontology learning task.

        Returns:
            List of sample identifiers and their reference triples.
        """
        formatted_data = []

        if isinstance(data, dict):
            data = [data]

        if task == "ontology_construction":
            for sample in data:
                formatted_data.append({
                    "id": sample["id"],
                    "primitive-ontology-triples": sample["primitive-ontology-triples"],
                })

        if task == "ontology_expansion":
            for sample in data:
                formatted_data.append({
                    "id": sample["id"],
                    "extended-primitive-ontology-triples": sample["extended-primitive-ontology-triples"],
                })

        return formatted_data


class AutoLLM(ABC):
    """
    Abstract base class for Large Language Model components.

    This class defines the interface for LLM components used in ontology learning.
    It provides a standardized way to load and interact with various language models
    from different providers (Hugging Face, OpenAI, etc.).

    Attributes:
        model: The loaded language model instance.
        tokenizer: The tokenizer associated with the model.
    """

    def __init__(self, label_mapper: Any, device: str='cpu', token: str="", max_length: int = 512) -> None:
        """
        Initialize the LLM component.

        Sets up the basic structure with model and tokenizer attributes
        that will be populated when load() is called.
        """
        self.token = token
        self.label_mapper = label_mapper
        self.device=device
        self.model: Optional[Any] = None
        self.tokenizer: Optional[Any] = None
        self.max_length = max_length


    def load(self, model_id: str) -> None:
        """
        Load a language model and its associated tokenizer.

        This method should initialize the model and tokenizer from the specified
        model identifier, handling authentication, device placement, and other
        configuration as needed.

        Args:
            model_id: Identifier for the model to load (e.g., Hugging Face model ID).
            **kwargs: Additional configuration parameters such as:
                     - token: Authentication token for gated models
                     - device: Target device for model placement
                     - torch_dtype: Data type for model weights

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        self.tokenizer = AutoTokenizer.from_pretrained(model_id, padding_side='left', token=self.token)
        self.tokenizer.pad_token = self.tokenizer.eos_token
        if self.device == "cpu":
            self.model = AutoModelForCausalLM.from_pretrained(
                model_id,
                torch_dtype=torch.bfloat16,
                token=self.token
            )
        else:
            device_map = "balanced"
            self.model = AutoModelForCausalLM.from_pretrained(
                model_id,
                device_map=device_map,
                token=self.token,
                trust_remote_code=True,
            )
        self.label_mapper.fit()

    @torch.no_grad()
    def generate(self, inputs: List[str], max_new_tokens: int = 50) -> List[str]:
        """
        Generate text responses for the given input prompts.

        This method processes a batch of input prompts and generates corresponding
        text responses using the loaded language model. It uses optimized settings
        for consistent, high-quality generation suitable for ontology learning tasks.

        Generation Settings:
        - Temperature: 0.1 (low randomness for consistent outputs)
        - Padding: Automatic handling for batch processing
        - Device placement: Automatic GPU/CPU selection

        Args:
            inputs: List of input prompts to generate responses for.
                   Each prompt should be a complete, well-formatted string.
            max_new_tokens: Maximum number of new tokens to generate per input.
                          Shorter values encourage concise responses.

        Returns:
            List of generated text responses, one for each input prompt.
            Responses include the original input plus generated continuation.
        """
        encoded_inputs = self.tokenizer(inputs,
                                        return_tensors="pt",
                                        max_length=self.max_length,
                                        truncation=True,
                                        padding=True).to(self.model.device)
        input_ids = encoded_inputs["input_ids"]
        input_length = input_ids.shape[1]
        outputs = self.model.generate(
            **encoded_inputs,
            max_new_tokens=max_new_tokens,
            pad_token_id=self.tokenizer.eos_token_id,
            eos_token_id=self.tokenizer.eos_token_id
        )
        generated_tokens = outputs[:, input_length:]
        decoded_outputs = [self.tokenizer.decode(g, skip_special_tokens=True).strip() for g in generated_tokens]
        return self.label_mapper.predict(decoded_outputs)

class AutoRetriever(ABC):
    """
    Abstract base class for retrieval components.

    This class defines the interface for retrieval components used in ontology learning.
    Retrievers are responsible for finding semantically similar examples from training
    data to provide context for language models or to make direct predictions.
    """

    def __init__(self) -> None:
        """
        Initialize the retriever component.

        Sets up the basic structure with a model attribute that will be
        populated when load() is called.
        """
        self.embedding_model = None
        self.documents = []
        self.embeddings = None

    def load(self, model_id: str) -> None:
        """
        Load a retrieval/embedding model.

        This method should initialize the embedding model from the specified
        model identifier, preparing it for encoding and similarity computation.

        Args:
            model_id: Identifier for the model to load (e.g., sentence-transformers model ID).
            **kwargs: Additional configuration parameters such as:
                     - device: Target device for model placement
                     - cache_folder: Directory for caching model files

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        self.embedding_model = SentenceTransformer(model_id, trust_remote_code=True)

    def index(self, inputs: List[str]):
        """
        Index the provided inputs for efficient retrieval.

        This method processes and indexes the training examples to enable
        fast similarity search during retrieval operations.

        Args:
            inputs: List of examples to index. Format depends on the specific
                   retrieval implementation and task requirements.

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        self.documents = inputs
        self.embeddings = self.embedding_model.encode(inputs, convert_to_tensor=True)

    def retrieve(self, query: List[str], top_k: int = 5, batch_size: int = -1) -> List[List[str]]:
        """
        Retrieve the top-k most similar examples for each query in a list of queries.

        Args:
            query: List of query examples.
            top_k: Number of most similar examples to retrieve per query.

        Returns:
            A list of lists, where each sublist contains the top-k most similar examples for the corresponding query.
        """
        if self.embeddings is None:
            raise RuntimeError("Retriever model must index documents before prediction.")
        query_embeddings = self.embedding_model.encode(query, convert_to_tensor=True)  # shape: [num_queries, dim]
        if query_embeddings.shape[-1] != self.embeddings.shape[-1]:
            raise ValueError(
                f"Embedding dimension mismatch: query embedding dim={query_embeddings.shape[-1]}, "
                f"document embedding dim={self.embeddings.shape[-1]}"
            )
        doc_norm = F.normalize(self.embeddings, p=2, dim=1)
        if batch_size == -1:
            results = self._retrieve(query_embeddings=query_embeddings, doc_norm=doc_norm, top_k=top_k)
        else:
            results = self._batch_retrieve(query_embeddings=query_embeddings, doc_norm=doc_norm, top_k=top_k, batch_size=batch_size)
        return results


    def _retrieve(self, query_embeddings, doc_norm, top_k: int = 5) -> List[List[str]]:
        query_norm = F.normalize(query_embeddings, p=2, dim=1)
        similarity_matrix = torch.matmul(query_norm, doc_norm.T)
        current_top_k = min(top_k, len(self.documents))
        topk_similarities, topk_indices = torch.topk(similarity_matrix, k=current_top_k, dim=1)
        results = [[self.documents[i] for i in indices] for indices in topk_indices]
        return results


    def _batch_retrieve(self, query_embeddings, doc_norm, top_k: int = 5, batch_size: int = 1024) -> List[List[str]]:
        results = []
        for i in range(0, query_embeddings.size(0), batch_size):
            batch_queries = query_embeddings[i:i + batch_size]
            batch_results = self._retrieve(batch_queries, doc_norm, top_k=top_k)
            results.extend(batch_results)
        return results

class AutoPrompt(ABC):
    """
    Abstract base class for prompt formatting components.

    This class defines the interface for prompt templates used in ontology learning
    tasks. Prompts are responsible for formatting input data and context into
    appropriate text prompts for language models.

    Attributes:
        prompt_template: The template string used for formatting prompts.
    """

    def __init__(self, prompt_template: str) -> None:
        """
        Initialize the prompt component with a template.

        Args:
            prompt_template: Template string with placeholders for dynamic content.
                           Should use Python string formatting syntax (e.g., {term}, {context}).
        """
        self.prompt_template = prompt_template

    def format(self, **kwargs: Any) -> str:
        """
        Format the prompt template with the provided arguments.

        This method takes the template and fills in the placeholders with
        the provided keyword arguments to create a complete prompt.

        Args:
            **kwargs: Keyword arguments to fill template placeholders.
                     Common arguments include:
                     - term: Term to predict types for
                     - context: Retrieved examples or additional context
                     - parent/child: Concepts for taxonomy discovery
                     - head/tail: Entities for relation discovery

        Returns:
            Formatted prompt string ready for language model input.

        Raises:
            NotImplementedError: If not implemented by concrete class.
        """
        try:
            return self.prompt_template.format(**kwargs)
        except KeyError as e:
            raise KeyError(f"{e} is not a valid keyword argument")
