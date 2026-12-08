"""Data models and JSON schemas for `skills.polisher` (stdlib only)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

CategoryKind = Literal["inline_helper", "idiom_simplify", "control_flow", "local_cleanup"]
RiskKind = Literal["obvious", "moderate"]
DecisionKind = Literal["auto_fix", "escalate"]
ApplyStatusKind = Literal["applied", "rolled_back", "skipped_conflict", "dry_run"]

VALID_CATEGORIES: frozenset[str] = frozenset({"inline_helper", "idiom_simplify", "control_flow", "local_cleanup"})
VALID_RISKS: frozenset[str] = frozenset({"obvious", "moderate"})

SCOUT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "category": {
                        "type": "string",
                        "enum": ["inline_helper", "idiom_simplify", "control_flow", "local_cleanup"],
                    },
                    "title": {"type": "string"},
                    "original_code": {"type": "string"},
                    "replacement_code": {"type": "string"},
                    "equivalence_note": {"type": "string"},
                    "risk": {"type": "string", "enum": ["obvious", "moderate"]},
                },
                "required": [
                    "file",
                    "start_line",
                    "end_line",
                    "category",
                    "title",
                    "original_code",
                    "replacement_code",
                    "equivalence_note",
                    "risk",
                ],
            },
        }
    },
    "required": ["candidates"],
}


@dataclass(slots=True)
class SymbolFact:
    """AST-derived symbol metadata and cross-repository reference status."""

    name: str
    kind: str
    start_line: int
    end_line: int
    line_count: int
    is_private: bool
    decorators: list[str] = field(default_factory=list)
    intra_file_callers: list[str] = field(default_factory=list)
    intra_file_ref_count: int = 0
    external_ref_files: list[str] = field(default_factory=list)
    test_ref_files: list[str] = field(default_factory=list)
    in_dunder_all: bool = False
    is_entrypoint: bool = False
    branch_score: int = 0
    max_nesting: int = 0
    auto_inline_safe: bool = False
    lock_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SymbolFact:
        return cls(
            name=str(raw["name"]),
            kind=str(raw["kind"]),
            start_line=int(raw["start_line"]),
            end_line=int(raw["end_line"]),
            line_count=int(raw["line_count"]),
            is_private=bool(raw["is_private"]),
            decorators=[str(x) for x in raw.get("decorators", [])],
            intra_file_callers=[str(x) for x in raw.get("intra_file_callers", [])],
            intra_file_ref_count=int(raw.get("intra_file_ref_count", 0)),
            external_ref_files=[str(x) for x in raw.get("external_ref_files", [])],
            test_ref_files=[str(x) for x in raw.get("test_ref_files", [])],
            in_dunder_all=bool(raw.get("in_dunder_all", False)),
            is_entrypoint=bool(raw.get("is_entrypoint", False)),
            branch_score=int(raw.get("branch_score", 0)),
            max_nesting=int(raw.get("max_nesting", 0)),
            auto_inline_safe=bool(raw.get("auto_inline_safe", False)),
            lock_reason=str(raw["lock_reason"]) if raw.get("lock_reason") is not None else None,
        )


@dataclass(slots=True)
class AstHint:
    """Deterministic local code-roughness anchor to focus lightweight scout models."""

    kind: str
    line: int
    end_line: int
    symbol: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AstHint:
        return cls(
            kind=str(raw["kind"]),
            line=int(raw["line"]),
            end_line=int(raw["end_line"]),
            symbol=str(raw["symbol"]),
            detail=str(raw["detail"]),
        )


@dataclass(slots=True)
class FileInspection:
    """Complete static inspection result for one Python file."""

    path: str
    total_lines: int
    has_main: bool
    is_init_file: bool
    symbols: list[SymbolFact] = field(default_factory=list)
    hints: list[AstHint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "total_lines": self.total_lines,
            "has_main": self.has_main,
            "is_init_file": self.is_init_file,
            "symbols": [s.to_dict() for s in self.symbols],
            "hints": [h.to_dict() for h in self.hints],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FileInspection:
        return cls(
            path=str(raw["path"]),
            total_lines=int(raw["total_lines"]),
            has_main=bool(raw.get("has_main", False)),
            is_init_file=bool(raw.get("is_init_file", False)),
            symbols=[SymbolFact.from_dict(x) for x in raw.get("symbols", [])],
            hints=[AstHint.from_dict(x) for x in raw.get("hints", [])],
        )


@dataclass(slots=True)
class ScoutCandidate:
    """Single refactoring proposal returned by a read-only scout model."""

    file: str
    start_line: int
    end_line: int
    category: CategoryKind
    title: str
    original_code: str
    replacement_code: str
    equivalence_note: str
    risk: RiskKind
    scout_id: str = ""
    model: str = ""
    lens: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        *,
        default_file: str = "",
        scout_id: str = "",
        model: str = "",
        lens: str = "",
    ) -> ScoutCandidate | None:
        file_val = str(raw.get("file") or default_file).strip()
        orig = str(raw.get("original_code") or "")
        repl = str(raw.get("replacement_code") or "")
        if not file_val or not orig.strip():
            return None
        cat_raw = str(raw.get("category") or "local_cleanup").strip()
        category: CategoryKind = (
            "inline_helper"
            if cat_raw == "inline_helper"
            else "idiom_simplify"
            if cat_raw == "idiom_simplify"
            else "control_flow"
            if cat_raw == "control_flow"
            else "local_cleanup"
        )
        risk_raw = str(raw.get("risk") or "moderate").strip()
        risk: RiskKind = "obvious" if risk_raw == "obvious" else "moderate"
        try:
            start_line = max(1, int(raw.get("start_line", 1)))
            end_line = max(start_line, int(raw.get("end_line", start_line)))
        except (TypeError, ValueError):
            return None
        return cls(
            file=file_val,
            start_line=start_line,
            end_line=end_line,
            category=category,
            title=str(raw.get("title") or "Local simplification").strip(),
            original_code=orig,
            replacement_code=repl,
            equivalence_note=str(raw.get("equivalence_note") or "").strip(),
            risk=risk,
            scout_id=str(raw.get("scout_id") or scout_id),
            model=str(raw.get("model") or model),
            lens=str(raw.get("lens") or lens),
        )


@dataclass(slots=True)
class TriagedItem:
    """Deduplicated, safety-checked refactoring item classified as `auto_fix` or `escalate`."""

    item_id: str
    decision: DecisionKind
    decision_reason: str
    file: str
    start_line: int
    end_line: int
    category: CategoryKind
    title: str
    original_code: str
    replacement_code: str
    equivalence_note: str
    consensus_count: int = 1
    found_by: list[str] = field(default_factory=list)
    trap_warnings: list[str] = field(default_factory=list)
    touched_symbols: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TriagedItem:
        cat_raw = str(raw.get("category") or "local_cleanup")
        category: CategoryKind = (
            "inline_helper"
            if cat_raw == "inline_helper"
            else "idiom_simplify"
            if cat_raw == "idiom_simplify"
            else "control_flow"
            if cat_raw == "control_flow"
            else "local_cleanup"
        )
        dec_raw = str(raw.get("decision") or "escalate")
        decision: DecisionKind = "auto_fix" if dec_raw == "auto_fix" else "escalate"
        return cls(
            item_id=str(raw["item_id"]),
            decision=decision,
            decision_reason=str(raw.get("decision_reason") or ""),
            file=str(raw["file"]),
            start_line=int(raw["start_line"]),
            end_line=int(raw["end_line"]),
            category=category,
            title=str(raw["title"]),
            original_code=str(raw["original_code"]),
            replacement_code=str(raw["replacement_code"]),
            equivalence_note=str(raw.get("equivalence_note") or ""),
            consensus_count=int(raw.get("consensus_count", 1)),
            found_by=[str(x) for x in raw.get("found_by", [])],
            trap_warnings=[str(x) for x in raw.get("trap_warnings", [])],
            touched_symbols=[str(x) for x in raw.get("touched_symbols", [])],
        )


@dataclass(slots=True)
class AppliedRecord:
    """Execution outcome for a single `auto_fix` hunk during `apply`."""

    item_id: str
    file: str
    status: ApplyStatusKind
    title: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
