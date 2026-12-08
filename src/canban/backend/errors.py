"""Domain errors shared by embedded, HTTP and CLI callers."""

from typing import Any


class CanbanError(Exception):
    code: str = "canban_error"
    status_code: int = 409

    def __init__(self, message: str, *, status_code: int | None = None, **details: Any) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = details
        if status_code is not None:
            self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "details": self.details}


class ConfigError(CanbanError):
    code = "config_error"
    status_code = 422


class OrphanedStageError(CanbanError):
    code = "orphaned_stages"

    def __init__(self, orphaned_counts: dict[str, int]) -> None:
        self.orphaned_counts = orphaned_counts
        super().__init__(
            f"Cards reference removed stages {orphaned_counts}. Add renamed_from to the destination stage "
            "or run canban migrate-stage --path <save_path> --from <old> --to <new>.",
            orphaned_counts=orphaned_counts,
        )


class CardNotFoundError(CanbanError):
    code = "card_not_found"
    status_code = 404


class StageNotFoundError(CanbanError):
    code = "stage_not_found"
    status_code = 404


class InvalidOperationError(CanbanError):
    code = "invalid_operation"
    status_code = 422


class IdempotencyConflictError(CanbanError):
    code = "idempotency_conflict"


class RevisionConflictError(CanbanError):
    def __init__(self, message: str, *, current_card: dict[str, Any], latest_seq: int, **details: Any) -> None:
        self.current_card = current_card
        self.latest_seq = latest_seq
        super().__init__(message, current_card=current_card, latest_seq=latest_seq, **details)


class EnvelopeRevisionConflictError(RevisionConflictError):
    code = "envelope_rev_conflict"


class ContentRevisionConflictError(RevisionConflictError):
    code = "content_rev_conflict"


class ContentKeyConflictError(RevisionConflictError):
    code = "content_key_conflict"

    def __init__(
        self, message: str, *, conflicting_keys: list[str], current_card: dict[str, Any], latest_seq: int
    ) -> None:
        self.conflicting_keys = conflicting_keys
        super().__init__(message, conflicting_keys=conflicting_keys, current_card=current_card, latest_seq=latest_seq)


class TransitionNotAllowedError(CanbanError):
    code = "transition_not_allowed"


class WIPLimitExceededError(CanbanError):
    code = "wip_limit_exceeded"
