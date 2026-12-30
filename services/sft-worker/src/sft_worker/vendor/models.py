# =============================================================================
# SHARED MODELS
# =============================================================================
# models.py
# =============================================================================

from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any
from enum import Enum
from datetime import datetime


class Decision(str, Enum):
    PROCEED = "proceed_to_instruction"
    CAUTION = "proceed_with_caution"
    REJECT = "reject"


class TaskType(str, Enum):
    EXPLANATION = "explanation"
    QA = "qa"
    SUMMARIZATION = "summarization"
    COMPARISON = "comparison"
    EXTRACTION = "extraction"
    HOW_TO = "how_to"
    ANALYSIS = "analysis"
    APPLICATION = "application"
    REWRITE = "rewrite"  # Legacy, kept for backwards compatibility
    # Source-grounded, supervisor-distinct Persian post-training skills.
    GROUNDED_QA = "grounded_qa"
    ARGUMENT_RECONSTRUCTION = "argument_reconstruction"
    COMPARATIVE_ANALYSIS = "comparative_analysis"
    FAITHFUL_REWRITING = "faithful_rewriting"
    STRUCTURED_EXTRACTION = "structured_extraction"
    CLAIM_VERIFICATION = "claim_verification"
    GROUNDED_INFERENCE = "grounded_inference"
    GROUNDED_COMPOSITION = "grounded_composition"


@dataclass
class DocumentChunk:
    chunk_id: str
    source_file: str
    content: str
    chunk_index: int = 0
    total_chunks: int = 1
    word_count: int = 0
    char_count: int = 0
    metadata: Dict = field(default_factory=dict)


@dataclass
class Layer2Scores:
    information_density: float = 0.0
    conceptual_richness: float = 0.0
    explanatory_potential: float = 0.0
    factual_groundedness: float = 0.0
    task_suitability: float = 0.0
    
    @property
    def average(self) -> float:
        return sum([
            self.information_density,
            self.conceptual_richness,
            self.explanatory_potential,
            self.factual_groundedness,
            self.task_suitability
        ]) / 5.0


@dataclass
class AssessmentResult:
    chunk_id: str
    decision: Decision
    confidence: str = "medium"
    layer1_passed: bool = False
    layer1_checks: Dict = field(default_factory=dict)
    layer2_scores: Optional[Layer2Scores] = None
    suggested_tasks: List[str] = field(default_factory=list)
    reasoning: str = ""
    processed_at: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class InstructionPair:
    pair_id: str
    source_chunk_id: str
    task_type: str
    instruction: str
    response: str
    source_text: str = ""          # ← NEW: store chunk content here
    model_name: str = "gemma-4-31b-it"
    generation_config: Dict = field(default_factory=dict)
    metadata: Dict = field(default_factory=dict)
    
    def to_dict(self) -> Dict:
        return {
            "pair_id": self.pair_id,
            "source_chunk_id": self.source_chunk_id,
            "task_type": self.task_type,
            "instruction": self.instruction,
            "response": self.response,
            "model_name": self.model_name,
            "generation_config": self.generation_config,
            "metadata": self.metadata
        }
    
    def to_alpaca(self) -> Dict:
        """Export a trainable instruction/input/output record.

        Summarization is a transformation and MUST see the actual passage at
        training time. Ordinary QA, explanation and analysis remain standalone;
        the source is still stored internally for provenance and evaluation.
        Never truncate a philosophical argument halfway through export.
        """
        requires_passage = self.task_type in {TaskType.SUMMARIZATION.value, TaskType.FAITHFUL_REWRITING.value}
        return {
            "instruction": self.instruction,
            "input": self.source_text if requires_passage else "",
            "output": self.response,
            "metadata": {
                "pair_id": self.pair_id,
                "source_chunk_id": self.source_chunk_id,
                "task_type": self.task_type,
                "model": self.model_name,
                "task_input_mode": "source_passage" if requires_passage else "standalone",
            },
        }


@dataclass
class FilteredRecord:
    pair: InstructionPair
    judge_scores: Dict[str, float]
    final_score: float
    decision: str
    layer_rejections: List[str] = field(default_factory=list)
    metrics: Dict = field(default_factory=dict)

@dataclass
class OpenOrcaItem:
    id: str
    question: str
    response: str
    system_prompt: str = ""
    subject_category: str = "General Knowledge"
    task_category: str = "Question Answering"

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "system_prompt": self.system_prompt,
            "question": self.question,
            "response": self.response,
            "subject_category": self.subject_category,
            "task_category": self.task_category,
        }


@dataclass
class EvaluationResult:
    llm_scores: Dict[str, Optional[float]]
    llm_summary: str
    llm_error_tags: List[str]
    llm_weighted_score: float
    final_score: float
    final_decision: str
    mode: str

    def to_dict(self) -> Dict:
        return {
            "llm_scores": self.llm_scores,
            "llm_summary": self.llm_summary,
            "llm_error_tags": self.llm_error_tags,
            "llm_weighted_score": self.llm_weighted_score,
            "final_score": self.final_score,
            "final_decision": self.final_decision,
            "mode": self.mode,
        }