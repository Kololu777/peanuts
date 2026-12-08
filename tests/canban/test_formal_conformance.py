"""Conformance tests bridging TLA+ / Lean 4 invariants directly to the SQLite backend."""

from __future__ import annotations

import random
from pathlib import Path

from canban.backend.config import init_save_path
from canban.backend.errors import (
    CanbanError,
    ContentKeyConflictError,
    EnvelopeRevisionConflictError,
    InvalidOperationError,
    TransitionNotAllowedError,
    WIPLimitExceededError,
)
from canban.backend.kernel import (
    ArchiveCardOp,
    CardRecord,
    CreateCardOp,
    MoveCardOp,
    Operation,
    PatchContentOp,
    UnarchiveCardOp,
)
from canban.backend.rank import is_valid_rank_key
from canban.backend.store import CanbanStore


def _assert_global_invariants(store: CanbanStore, expected_total_cards: int) -> None:
    snap = store.board(include_archived=True)
    active_snap = store.board(include_archived=False)

    # 1. CardConservation: exact cardinality & unique IDs/keys across board
    assert len(snap.cards) == expected_total_cards
    assert len({c.id for c in snap.cards}) == expected_total_cards
    assert len({c.key for c in snap.cards}) == expected_total_cards
    active_ids = {c.id for c in snap.cards if not c.archived}
    assert {c.id for c in active_snap.cards} == active_ids

    stage_ids = {s.id for s in snap.config.stages}
    for card in snap.cards:
        # 2. ZeroOrphanInvariant
        assert card.stage_id in stage_ids
        # 3. ValidKey (CanbanRank.lean)
        assert is_valid_rank_key(card.rank_key)
        # 4. CardRevInvariant (CanbanKernel.lean)
        assert card.envelope_rev >= 1
        assert card.content_rev >= 1
        assert 1 <= card.title_rev <= card.content_rev
        assert all(1 <= rev <= card.content_rev for rev in card.payload_key_revs.values())
        assert all(k in card.payload_key_revs for k in card.payload)

    # 5. StrictlyRanked per stage & WIPLimitInvariant
    for stage in snap.stages:
        lane = [c for c in active_snap.cards if c.stage_id == stage.id]
        assert len(lane) == stage.active_count
        if stage.wip_limit > 0:
            assert stage.active_count <= stage.wip_limit
        ranks = [c.rank_key for c in lane]
        assert ranks == sorted(set(ranks)), f"Stage {stage.id} active rank keys must be strictly increasing"

    # 6. EventReplayEquivalence (WS after_seq=0 projection reproduces SQLite disk state)
    events = store.list_events(after_seq=0, limit=100_000)
    assert [e.seq for e in events] == list(range(1, snap.latest_seq + 1))
    projected: dict[str, CardRecord] = {}
    for ev in events:
        projected[ev.card.id] = ev.card
    assert projected == {c.id: c for c in snap.cards}


def test_single_flight_queue_prevents_out_of_order_save_regression(tmp_path: Path) -> None:
    """Conforms to CanbanSaveSync.tla (LastMoveIntentSaved + OrthogonalMoveAndEdit + IdempotentRetry)."""
    init_save_path(tmp_path, preset="design")
    rng = random.Random(20261208)

    with CanbanStore(tmp_path) as store:
        stages = [s.id for s in store.config.stages]
        card = store.apply_op(CreateCardOp("init", "Design Card", payload={"code": "v0", "due": "2026-12-10"})).card

        for trial in range(80):
            current = store.get_card(card.id)
            known_env_rev = current.envelope_rev
            base_content_rev = current.content_rev

            # User rapidly clicks 2..5 stages before network ACKs arrive.
            clicks = [rng.choice(stages) for _ in range(rng.randint(2, 5))]
            shown_stage = clicks[-1]

            # Meanwhile, a stale/delayed packet from an earlier turn (with old rev) arrives out-of-order,
            # AND a content edit on a top-level JSON key arrives concurrently!
            in_flight_stage = clicks[0]
            queued_stage: str | None = clicks[-1] if len(clicks) > 1 else None

            op1_id = f"sf-{trial}-1"
            res1 = store.apply_op(MoveCardOp(op1_id, card.id, known_env_rev, in_flight_stage))
            # Duplicate retry of op1_id must be an idempotent no-op
            retry1 = store.apply_op(MoveCardOp(op1_id, card.id, known_env_rev, in_flight_stage))
            assert retry1.deduplicated and retry1.card == res1.card

            # Concurrent content edit on top-level key "code" using base_content_rev captured BEFORE move!
            note_val = f"snippet-{trial}"
            patch_res = store.apply_op(
                PatchContentOp(f"patch-{trial}", card.id, base_content_rev, set_keys={"code": note_val})
            )
            assert patch_res.card.payload["code"] == note_val

            # If a delayed network packet with stale expected_envelope_rev arrives late (when res1 wasn't a noop),
            # CAS deterministically rejects it instead of reverting stage (Scope KanbanSave.tla bug).
            if not res1.noop and known_env_rev < res1.card.envelope_rev:
                stale_target = rng.choice([s for s in stages if s != res1.card.stage_id])
                try:
                    store.apply_op(MoveCardOp(f"stale-{trial}", card.id, known_env_rev, stale_target))
                    raise AssertionError("Stale expected_envelope_rev must be rejected")
                except EnvelopeRevisionConflictError:
                    pass

            known_env_rev = res1.card.envelope_rev
            if queued_stage is not None:
                res2 = store.apply_op(MoveCardOp(f"sf-{trial}-2", card.id, known_env_rev, queued_stage))
                known_env_rev = res2.card.envelope_rev

            settled = store.get_card(card.id)
            assert settled.stage_id == shown_stage
            assert settled.payload["code"] == note_val
            assert settled.payload["due"] == "2026-12-10"

        _assert_global_invariants(store, expected_total_cards=1)


def test_stateful_random_workflow_and_merge_invariants(tmp_path: Path) -> None:
    """Randomized multi-actor interleaving verifying Lean 4 & TLA+ invariants after every step."""
    init_save_path(tmp_path, preset="design")
    cfg_path = tmp_path / "canban.toml"
    # Enable directed transition graph + WIP limits on active stages
    cfg_text = (
        cfg_path.read_text()
        .replace("allow_any_transition = true", "allow_any_transition = false")
        .replace(
            'id = "designing"\nlabel = "設計中"\ncategory = "active"\nwip_limit = 0',
            'id = "designing"\nlabel = "設計中"\ncategory = "active"\nwip_limit = 2',
        )
        .replace(
            'id = "implementing"\nlabel = "実装"\ncategory = "active"\nwip_limit = 0',
            'id = "implementing"\nlabel = "実装"\ncategory = "active"\nwip_limit = 2',
        )
    )
    cfg_path.write_text(cfg_text)

    rng = random.Random(424242)
    keys_pool = ["code", "diff", "calendar", "notes"]
    applied_history: list[Operation] = []

    with CanbanStore(tmp_path) as store:
        stages = [s.id for s in store.config.stages]
        created_count = 0
        for i in range(6):
            store.apply_op(CreateCardOp(f"seed-{i}", f"Card {i}", payload={"code": f"init-{i}"}))
            created_count += 1
        _assert_global_invariants(store, created_count)

        for step in range(250):
            all_cards = store.board(include_archived=True).cards
            action = rng.choice(["move", "move", "patch", "patch_concurrent", "archive_toggle", "retry", "create"])

            try:
                if action == "create" and created_count < 10:
                    op: Operation = CreateCardOp(
                        f"op-{step}",
                        f"Card {created_count}",
                        stage_id=rng.choice(stages),
                        payload={rng.choice(keys_pool): step},
                    )
                    store.apply_op(op)
                    created_count += 1
                    applied_history.append(op)

                elif action == "move":
                    card = rng.choice(all_cards)
                    target = rng.choice(stages)
                    env_rev = card.envelope_rev if rng.random() < 0.8 else max(1, card.envelope_rev - 1)
                    active_in_target = [c for c in all_cards if not c.archived and c.stage_id == target]
                    before_ref = rng.choice(active_in_target).id if active_in_target and rng.random() < 0.4 else None
                    op = MoveCardOp(f"op-{step}", card.id, env_rev, target, before_card_ref=before_ref)
                    store.apply_op(op)
                    applied_history.append(op)

                elif action == "patch":
                    card = rng.choice(all_cards)
                    base_rev = card.content_rev if rng.random() < 0.8 else rng.randint(1, card.content_rev)
                    k = rng.choice(keys_pool)
                    if rng.random() < 0.25:
                        op = PatchContentOp(f"op-{step}", card.id, base_rev, unset_keys=[k])
                    else:
                        title = f"Title-{step}" if rng.random() < 0.2 else None
                        op = PatchContentOp(f"op-{step}", card.id, base_rev, title=title, set_keys={k: {"v": step}})
                    store.apply_op(op)
                    applied_history.append(op)

                elif action == "patch_concurrent":
                    # Explicit disjoint-key concurrent merge check (CanbanKernel.lean Theorem 4)
                    card = rng.choice(all_cards)
                    base = card.content_rev
                    k1, k2 = rng.sample(keys_pool, 2)
                    r1 = store.apply_op(PatchContentOp(f"op-{step}-a", card.id, base, set_keys={k1: f"A-{step}"}))
                    r2 = store.apply_op(PatchContentOp(f"op-{step}-b", card.id, base, set_keys={k2: f"B-{step}"}))
                    assert r2.card.payload[k1] == f"A-{step}"
                    assert r2.card.payload[k2] == f"B-{step}"
                    assert r2.card.envelope_rev == r1.card.envelope_rev == card.envelope_rev

                elif action == "archive_toggle":
                    card = rng.choice(all_cards)
                    if card.archived:
                        op = UnarchiveCardOp(f"op-{step}", card.id, card.envelope_rev, rng.choice(stages))
                    else:
                        op = ArchiveCardOp(f"op-{step}", card.id, card.envelope_rev)
                    store.apply_op(op)
                    applied_history.append(op)

                elif action == "retry" and applied_history:
                    past_op = rng.choice(applied_history)
                    seq_before = store.latest_seq()
                    outcome = store.apply_op(past_op)
                    assert outcome.deduplicated
                    assert store.latest_seq() == seq_before

            except (
                EnvelopeRevisionConflictError,
                ContentKeyConflictError,
                TransitionNotAllowedError,
                WIPLimitExceededError,
                InvalidOperationError,
            ):
                pass
            except CanbanError as unexpected:
                raise AssertionError(f"Unexpected CanbanError at step {step}: {unexpected}") from unexpected

            _assert_global_invariants(store, created_count)
