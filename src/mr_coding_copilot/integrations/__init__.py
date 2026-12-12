"""External-system integration clients (HIS, ICD dictionary, MR page DB).

Each submodule exposes a thin async client with explicit error types so that
the rest of the application can pattern-match on transport vs. business
failures. Credentials are always read from :class:`mr_coding_copilot.config.AppConfig`
and never embedded in code.
"""

from __future__ import annotations

from .audit_log import (
    DEFAULT_DB_PATH as AUDIT_DEFAULT_DB_PATH,
    AuditLog,
    AuditLogError,
    AuditLogSchemaError,
)
from .dict_client import (
    DictClient,
    DictClientError,
    DictFormatError,
    DictUnauthorizedError,
    DictUnavailableError,
    DictVersionMeta,
)
from .his_client import (
    HisClient,
    HisClientError,
    HisEncodingError,
    HisFieldError,
    HisUnauthorizedError,
    HisUnavailableError,
)
from .mr_page_client import (
    MrPageClient,
    MrPageClientError,
    MrPageSubmitError,
    MrPageUnauthorizedError,
    MrPageUnavailableError,
)

__all__ = [
    "AuditLog",
    "AuditLogError",
    "AuditLogSchemaError",
    "AUDIT_DEFAULT_DB_PATH",
    "DictClient",
    "DictClientError",
    "DictFormatError",
    "DictUnauthorizedError",
    "DictUnavailableError",
    "DictVersionMeta",
    "HisClient",
    "HisClientError",
    "HisFieldError",
    "HisUnauthorizedError",
    "HisUnavailableError",
    "MrPageClient",
    "MrPageClientError",
    "MrPageSubmitError",
    "MrPageUnauthorizedError",
    "MrPageUnavailableError",
]
