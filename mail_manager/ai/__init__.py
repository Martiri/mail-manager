"""AI Categorization, Summarization, and Emerging Pattern Discovery."""

from mail_manager.ai.classifier import CategorizationEngine
from mail_manager.ai.discovery import (
    ApprovedCategoriesRegistry,
    ApprovedCategory,
    CategoryApprovalRequest,
    CategoryDiscoveryTracker,
    ClusterStatus,
    EmergingCluster,
)
from mail_manager.ai.heuristic import HeuristicEmailClassifier
from mail_manager.ai.models import (
    BatchEmailClassificationResult,
    EmailClassificationResult,
    EmergingPatternProposal,
    PrimaryCategory,
)

__all__ = [
    "PrimaryCategory",
    "EmergingPatternProposal",
    "EmailClassificationResult",
    "BatchEmailClassificationResult",
    "HeuristicEmailClassifier",
    "CategorizationEngine",
    "ClusterStatus",
    "EmergingCluster",
    "ApprovedCategory",
    "CategoryApprovalRequest",
    "ApprovedCategoriesRegistry",
    "CategoryDiscoveryTracker",
]
