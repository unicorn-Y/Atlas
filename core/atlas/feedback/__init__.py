"""Local feedback tickets (issue-style records, not per-message ratings).

``atlas.api.feedback_router`` records a like/dislike on one message. A feedback
ticket is different: it is a standalone report with a title, body, category and
an explicit lifecycle, and it lives in its own SQLite database under
``DATA_ROOT/data/feedback-tickets.db``. Attachments are path references to
files that already exist inside ``DATA_ROOT`` -- nothing is copied or uploaded.
"""

from atlas.feedback.tickets import (
    CATEGORIES,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    STATUSES,
    TRANSITIONS,
    InvalidAttachmentError,
    InvalidTicketFieldError,
    InvalidTicketTransitionError,
    TicketNotFoundError,
    TicketStore,
    default_database_path,
)

__all__ = [
    "CATEGORIES",
    "MAX_ATTACHMENT_BYTES",
    "MAX_ATTACHMENTS",
    "STATUSES",
    "TRANSITIONS",
    "InvalidAttachmentError",
    "InvalidTicketFieldError",
    "InvalidTicketTransitionError",
    "TicketNotFoundError",
    "TicketStore",
    "default_database_path",
]
