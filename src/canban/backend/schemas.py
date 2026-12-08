"""HTTP input and output contracts."""

from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from canban.backend.kernel import (
    ArchiveCardOp,
    CardRecord,
    CreateCardOp,
    EventRecord,
    MoveCardOp,
    Operation,
    PatchContentOp,
    UnarchiveCardOp,
)


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    op_id: str = Field(default_factory=lambda: uuid4().hex, min_length=1)


class CreateBody(RequestBody):
    title: str
    stage_id: str | None = None
    card_type: str = "markdown"
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    before_card_ref: str | None = None
    after_card_ref: str | None = None


class MoveBody(RequestBody):
    expected_envelope_rev: int
    target_stage_id: str
    before_card_ref: str | None = None
    after_card_ref: str | None = None


class PatchBody(RequestBody):
    base_content_rev: int
    title: str | None = None
    card_type: str | None = None
    set_keys: dict[str, JsonValue] = Field(default_factory=dict)
    unset_keys: list[str] = Field(default_factory=list)


class ArchiveBody(RequestBody):
    expected_envelope_rev: int


class UnarchiveBody(ArchiveBody):
    target_stage_id: str | None = None


class CreateRequest(CreateBody):
    op: Literal["create_card"]
    op_id: str = Field(min_length=1)


class MoveRequest(MoveBody):
    op: Literal["move_card"]
    op_id: str = Field(min_length=1)
    card_ref: str


class PatchRequest(PatchBody):
    op: Literal["patch_content"]
    op_id: str = Field(min_length=1)
    card_ref: str


class ArchiveRequest(ArchiveBody):
    op: Literal["archive_card"]
    op_id: str = Field(min_length=1)
    card_ref: str


class UnarchiveRequest(UnarchiveBody):
    op: Literal["unarchive_card"]
    op_id: str = Field(min_length=1)
    card_ref: str


OpRequest = Annotated[
    CreateRequest | MoveRequest | PatchRequest | ArchiveRequest | UnarchiveRequest, Field(discriminator="op")
]


def operation(
    body: CreateBody | MoveBody | PatchBody | ArchiveBody | UnarchiveBody, card_ref: str | None = None
) -> Operation:
    fields: dict[str, Any] = body.model_dump(exclude={"op"})
    if card_ref is not None:
        fields["card_ref"] = card_ref
    if isinstance(body, CreateBody):
        return CreateCardOp(**fields)
    if isinstance(body, MoveBody):
        return MoveCardOp(**fields)
    if isinstance(body, PatchBody):
        return PatchContentOp(**fields)
    if isinstance(body, UnarchiveBody):
        return UnarchiveCardOp(**fields)
    return ArchiveCardOp(**fields)


class OpResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    card: CardRecord
    event: EventRecord | None
    noop: bool
    deduplicated: bool
    latest_seq: int
