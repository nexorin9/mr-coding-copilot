"""4-Agent pipeline for 病案首页协同审核工作台.

Exports the BaseAgent + the four product agents (analyse / locate /
verify / assign). The pipeline order is:

    CaseNote -> AnalyseAgent -> CandidatePhrase list
              -> LocateAgent  -> CandidateICD list
              -> VerifyAgent  -> VerificationIssue list
              -> AssignAgent  -> AuditLogEntry (manual commit + rollback)
"""

from .analyse import AnalyseAgent
from .assign import (
    COMMIT_AGENT_ATTRIBUTION,
    ROLLBACK_REASON,
    AssignAgent,
    AssignAgentError,
    AssignRollbackError,
    AssignValidationError,
)
from .base import BaseAgent
from .locate import LocateAgent
from .verify import (
    RULE_INJURY_CODE,
    RULE_OP_DX_CONSISTENCY,
    RULE_PATH_DX,
    RULE_PRIMARY_OP_UNIQUE,
    RULE_PRIMARY_UNIQUE,
    VerifyAgent,
    _icd_chapter_letter,
    _icd_chapter_name,
    _is_injury_related,
    _is_tumor_chapter,
    _op_letter_for_op,
)

__all__ = [
    "BaseAgent",
    "AnalyseAgent",
    "LocateAgent",
    "VerifyAgent",
    "AssignAgent",
    "AssignAgentError",
    "AssignValidationError",
    "AssignRollbackError",
    "ROLLBACK_REASON",
    "COMMIT_AGENT_ATTRIBUTION",
    "RULE_PRIMARY_UNIQUE",
    "RULE_PRIMARY_OP_UNIQUE",
    "RULE_OP_DX_CONSISTENCY",
    "RULE_INJURY_CODE",
    "RULE_PATH_DX",
    "_icd_chapter_letter",
    "_icd_chapter_name",
    "_op_letter_for_op",
    "_is_tumor_chapter",
    "_is_injury_related",
]
