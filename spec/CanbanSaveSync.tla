-------------------------- MODULE CanbanSaveSync --------------------------
EXTENDS Integers, Sequences, FiniteSets, TLC

\* Formal TLA+ specification of the `peanuts canban` Save-Timing & Client-Server
\* Synchronization Protocol across:
\*   - SQLite WAL server state (`envelope_rev`, `content_rev`, `payload_key_revs`
\*     with delete tombstones, `applied_ops` idempotency table, monotonic `events[seq]`)
\*   - Client 1 UI + Router-external `CanbanSyncStore`:
\*       * Linear-style `board <-> detail` page navigation at ANY time
\*       * Single-Flight Coalescing Move Queue (solving `scope/model/KanbanSave.tla`'s
\*         out-of-order overwrite bug)
\*       * Draft WAL with Flush-on-Navigate and monotonic rev projection
\*   - Concurrent Actor 2 (second browser tab / CLI / Agent) issuing competing
\*     moves, disjoint-key patches, or same-key conflicting patches
\*   - Asynchronous reordering & retransmitting network + WebSocket `after_seq` catch-up

CONSTANTS
    Stages,         \* e.g., {"waiting", "doing", "done"}
    InitStage,      \* e.g., "waiting"
    Keys,           \* e.g., {"k1", "k2"}
    Values,         \* e.g., {"v0", "v1", "v2"}
    InitVal,        \* e.g., "v0"
    MaxC1Clicks,    \* e.g., 2 (rapid clicks s1 -> s2 while Op1 is in flight)
    MaxC1Edits,     \* e.g., 1
    MaxC2Ops,       \* e.g., 1 (competing Actor 2 move OR disjoint/conflicting patch)
    MaxUserOps,     \* e.g., 3 (bounds combined concurrent user/actor mutations per trace)
    MaxNavs,        \* e.g., 2 (detail -> board -> detail navigation round-trip)
    MaxRetries      \* e.g., 1 (duplicate op_id network retransmission)

NONE  == "NONE"
UNSET == "UNSET"
CLEAN == "CLEAN"

PayloadVals == Values \cup {UNSET}
DraftVals   == PayloadVals \cup {CLEAN}
Pages       == {"board", "detail"}

MaxEvents == MaxUserOps

VARIABLES
    \* --- Server / SQLite WAL disk state ---
    diskStage,          \* \in Stages
    diskEnvelopeRev,    \* \in Nat (starts at 1)
    diskPayload,        \* [Keys -> PayloadVals]
    diskContentRev,     \* \in Nat (starts at 1)
    diskKeyRevs,        \* [Keys -> Nat] (includes tombstone revs on UNSET)
    appliedOps,         \* [opId -> ResponseRecord] (idempotency table)
    eventLog,           \* Seq of committed events (1..Len(eventLog))

    \* --- Asynchronous reordering & retransmitting network ---
    netReqs,            \* Set of in-flight RequestRecords
    netResps,           \* Set of in-flight HTTP ResponseRecords for Client 1
    sentHistory,        \* Set of all ever-sent RequestRecords (for Retransmit & invariants)
    retryCount,         \* 0..MaxRetries

    \* --- Client 1 UI + Router-external CanbanSyncStore ---
    c1Page,             \* \in Pages ("board" | "detail")
    c1NavCount,         \* 0..MaxNavs
    c1SyncedSeq,        \* 0..MaxEvents (WebSocket after_seq cursor)
    c1SyncedStage,      \* \in Stages
    c1KnownEnvRev,      \* \in Nat
    c1SyncedPayload,    \* [Keys -> PayloadVals]
    c1KnownContentRev,  \* \in Nat
    c1InFlightMove,     \* NoReq or RequestRecord
    c1QueuedStage,      \* NONE or Stage
    c1Draft,            \* [Keys -> DraftVals] (dirty local edits)
    c1DraftBaseRev,     \* 0 or Nat (captured baseContentRev for dirty draft)
    c1InFlightPatch,    \* NoReq or RequestRecord
    c1MoveClicks,       \* 0..MaxC1Clicks
    c1MovesSent,        \* 0..MaxC1Clicks
    c1LastClickedStage, \* NONE or Stage
    c1EditCount,        \* 0..MaxC1Edits
    c1EditedVal,        \* NONE or PayloadVal (ghost record of C1's k1 edit intent)
    c1PatchSettled,     \* BOOLEAN (whether C1's k1 edit has received HTTP response)

    \* --- Concurrent Actor 2 (second tab / CLI / Agent) ---
    c2SyncedSeq,        \* 0..MaxEvents (WebSocket after_seq cursor)
    c2KnownEnvRev,      \* \in Nat
    c2KnownContentRev,  \* \in Nat
    c2MovesSent,        \* 0..MaxC2Ops
    c2PatchesSent       \* 0..MaxC2Ops

vars == <<
    diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
    appliedOps, eventLog,
    netReqs, netResps, sentHistory, retryCount,
    c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
    c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft, c1DraftBaseRev,
    c1InFlightPatch, c1MoveClicks, c1MovesSent, c1LastClickedStage, c1EditCount,
    c1EditedVal, c1PatchSettled,
    c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent
>>

\* ---------------------------------------------------------------------------
\* Helper Operators
\* ---------------------------------------------------------------------------

MakeMoveReq(opId, actor, targetStage, expEnvRev) ==
    [opId |-> opId, actor |-> actor, kind |-> "move",
     stage |-> targetStage, expectedEnvRev |-> expEnvRev,
     key |-> NONE, val |-> NONE, baseContentRev |-> 0]

MakePatchReq(opId, actor, k, v, baseRev) ==
    [opId |-> opId, actor |-> actor, kind |-> "patch",
     stage |-> NONE, expectedEnvRev |-> 0,
     key |-> k, val |-> v, baseContentRev |-> baseRev]

NoReq ==
    [opId |-> NONE, actor |-> NONE, kind |-> NONE,
     stage |-> NONE, expectedEnvRev |-> 0,
     key |-> NONE, val |-> NONE, baseContentRev |-> 0]

MakeResp(opId, actor, kind, status, stg, envRev, pay, contRev) ==
    [opId |-> opId, actor |-> actor, kind |-> kind, status |-> status,
     stage |-> stg, envRev |-> envRev, payload |-> pay, contentRev |-> contRev]

C1MoveOpId(n) == IF n = 1 THEN "c1m1" ELSE IF n = 2 THEN "c1m2" ELSE "c1m3"

\* What the Client 1 UI displays (Router-external store projection)
C1ShownStage ==
    IF c1QueuedStage # NONE THEN c1QueuedStage
    ELSE IF c1InFlightMove # NoReq THEN c1InFlightMove.stage
    ELSE c1SyncedStage

C1ShownPayload(k) ==
    IF c1Draft[k] # CLEAN THEN c1Draft[k]
    ELSE IF c1InFlightPatch # NoReq /\ c1InFlightPatch.key = k THEN c1InFlightPatch.val
    ELSE c1SyncedPayload[k]

C1HasDirtyDraft == \E k \in Keys : c1Draft[k] # CLEAN

TotalUserOps == c1MoveClicks + c1EditCount + c2MovesSent + c2PatchesSent

\* ---------------------------------------------------------------------------
\* Initial State
\* ---------------------------------------------------------------------------

Init ==
    /\ diskStage = InitStage
    /\ diskEnvelopeRev = 1
    /\ diskPayload = [k \in Keys |-> InitVal]
    /\ diskContentRev = 1
    /\ diskKeyRevs = [k \in Keys |-> 1]
    /\ appliedOps = [x \in {} |-> NONE]
    /\ eventLog = <<>>
    /\ netReqs = {}
    /\ netResps = {}
    /\ sentHistory = {}
    /\ retryCount = 0
    /\ c1Page = "detail"
    /\ c1NavCount = 0
    /\ c1SyncedSeq = 0
    /\ c1SyncedStage = InitStage
    /\ c1KnownEnvRev = 1
    /\ c1SyncedPayload = [k \in Keys |-> InitVal]
    /\ c1KnownContentRev = 1
    /\ c1InFlightMove = NoReq
    /\ c1QueuedStage = NONE
    /\ c1Draft = [k \in Keys |-> CLEAN]
    /\ c1DraftBaseRev = 0
    /\ c1InFlightPatch = NoReq
    /\ c1MoveClicks = 0
    /\ c1MovesSent = 0
    /\ c1LastClickedStage = NONE
    /\ c1EditCount = 0
    /\ c1EditedVal = NONE
    /\ c1PatchSettled = FALSE
    /\ c2SyncedSeq = 0
    /\ c2KnownEnvRev = 1
    /\ c2KnownContentRev = 1
    /\ c2MovesSent = 0
    /\ c2PatchesSent = 0

\* ---------------------------------------------------------------------------
\* Client 1 Actions (Single-Flight Coalescing Move Queue + Draft WAL + Navigation)
\* ---------------------------------------------------------------------------

\* 1. User clicks a new stage (works from either board or detail view!).
\*    - If no move is in flight, immediately dispatch MoveCard with c1KnownEnvRev.
\*    - If a move IS already in flight, coalesce into c1QueuedStage (single-flight!).
C1ClickStage(s) ==
    /\ s \in Stages
    /\ c1MoveClicks < MaxC1Clicks
    /\ TotalUserOps < MaxUserOps
    /\ (c1MoveClicks = 0 => s = "doing")
    /\ s # C1ShownStage
    /\ c1MoveClicks' = c1MoveClicks + 1
    /\ c1LastClickedStage' = s
    /\ IF c1InFlightMove = NoReq
       THEN LET nextN == c1MovesSent + 1
                req   == MakeMoveReq(C1MoveOpId(nextN), "c1", s, c1KnownEnvRev)
            IN /\ c1InFlightMove' = req
               /\ c1QueuedStage' = NONE
               /\ c1MovesSent' = nextN
               /\ netReqs' = netReqs \cup {req}
               /\ sentHistory' = sentHistory \cup {req}
       ELSE /\ c1QueuedStage' = s
            /\ UNCHANGED <<c1InFlightMove, c1MovesSent, netReqs, sentHistory>>
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1Draft, c1DraftBaseRev, c1InFlightPatch,
                   c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 2. User edits payload key "k1" on DetailView to "v1" or deletes it (UNSET tombstone).
C1EditDraft(v) ==
    /\ c1Page = "detail"
    /\ c1EditCount < MaxC1Edits
    /\ TotalUserOps < MaxUserOps
    /\ v \in {"v1", UNSET}
    /\ c1Draft["k1"] = CLEAN
    /\ c1InFlightPatch = NoReq
    /\ c1EditCount' = c1EditCount + 1
    /\ c1Draft' = [c1Draft EXCEPT !["k1"] = v]
    /\ c1DraftBaseRev' = c1KnownContentRev
    /\ c1EditedVal' = v
    /\ c1PatchSettled' = FALSE
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netReqs, netResps, sentHistory, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1InFlightPatch,
                   c1MoveClicks, c1MovesSent, c1LastClickedStage,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 3. Flush dirty draft to server (autosave / blur / explicit save; works on either page!).
C1FlushPatch ==
    /\ c1Draft["k1"] # CLEAN
    /\ c1InFlightPatch = NoReq
    /\ LET req == MakePatchReq("c1p1", "c1", "k1", c1Draft["k1"], c1DraftBaseRev)
       IN /\ c1InFlightPatch' = req
          /\ c1Draft' = [c1Draft EXCEPT !["k1"] = CLEAN]
          /\ c1DraftBaseRev' = 0
          /\ netReqs' = netReqs \cup {req}
          /\ sentHistory' = sentHistory \cup {req}
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage,
                   c1MoveClicks, c1MovesSent, c1LastClickedStage, c1EditCount,
                   c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 4a. Linear-style navigation Detail -> Board (with Flush-on-Navigate!).
\*     Dirty draft is NEVER dropped: if idle, immediately flushed into c1InFlightPatch;
\*     otherwise kept safely in Router-external CanbanSyncStore.
NavigateToBoard ==
    /\ c1Page = "detail"
    /\ c1NavCount < MaxNavs
    /\ (c1EditCount > 0 \/ c1MoveClicks > 0)
    /\ c1Page' = "board"
    /\ c1NavCount' = c1NavCount + 1
    /\ IF c1Draft["k1"] # CLEAN /\ c1InFlightPatch = NoReq
       THEN LET req == MakePatchReq("c1p1", "c1", "k1", c1Draft["k1"], c1DraftBaseRev)
            IN /\ c1InFlightPatch' = req
               /\ c1Draft' = [c1Draft EXCEPT !["k1"] = CLEAN]
               /\ c1DraftBaseRev' = 0
               /\ netReqs' = netReqs \cup {req}
               /\ sentHistory' = sentHistory \cup {req}
       ELSE UNCHANGED <<c1InFlightPatch, c1Draft, c1DraftBaseRev, netReqs, sentHistory>>
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, retryCount,
                   c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage,
                   c1MoveClicks, c1MovesSent, c1LastClickedStage, c1EditCount,
                   c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 4b. Linear-style navigation Board -> Detail (store state preserved intact).
NavigateToDetail ==
    /\ c1Page = "board"
    /\ c1NavCount < MaxNavs
    /\ c1Page' = "detail"
    /\ c1NavCount' = c1NavCount + 1
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netReqs, netResps, sentHistory, retryCount,
                   c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch,
                   c1MoveClicks, c1MovesSent, c1LastClickedStage, c1EditCount,
                   c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 5. Client 1 receives an HTTP response from the server.
\*    - Monotonic rev projection prevents stale HTTP responses from regressing WS state.
\*    - If a single-flight move settled and c1QueuedStage is pending, immediately dispatch
\*      the coalesced target stage using the server's latest envelopeRev!
C1ReceiveResp(r) ==
    /\ r \in netResps
    /\ r.actor = "c1"
    /\ netResps' = netResps \ {r}
    /\ IF r.kind = "move"
       THEN LET newEnvRev == IF r.envRev > c1KnownEnvRev THEN r.envRev ELSE c1KnownEnvRev
                newStage  == IF r.envRev > c1KnownEnvRev THEN r.stage ELSE c1SyncedStage
                isCurrent == (c1InFlightMove # NoReq /\ c1InFlightMove.opId = r.opId)
            IN /\ c1KnownEnvRev' = newEnvRev
               /\ c1SyncedStage' = newStage
               /\ IF isCurrent
                  THEN IF r.status # "conflict" /\ c1QueuedStage # NONE /\ c1QueuedStage # newStage
                       THEN LET nextN == c1MovesSent + 1
                                req   == MakeMoveReq(C1MoveOpId(nextN), "c1", c1QueuedStage, newEnvRev)
                            IN /\ c1InFlightMove' = req
                               /\ c1QueuedStage' = NONE
                               /\ c1MovesSent' = nextN
                               /\ netReqs' = netReqs \cup {req}
                               /\ sentHistory' = sentHistory \cup {req}
                       ELSE /\ c1InFlightMove' = NoReq
                            /\ c1QueuedStage' = NONE
                            /\ UNCHANGED <<c1MovesSent, netReqs, sentHistory>>
                  ELSE UNCHANGED <<c1InFlightMove, c1QueuedStage, c1MovesSent, netReqs, sentHistory>>
               /\ UNCHANGED <<c1SyncedPayload, c1KnownContentRev, c1InFlightPatch, c1PatchSettled>>
       ELSE \* r.kind = "patch"
            LET newContRev == IF r.contentRev > c1KnownContentRev THEN r.contentRev ELSE c1KnownContentRev
                newPay     == IF r.contentRev > c1KnownContentRev THEN r.payload ELSE c1SyncedPayload
                isCurrent  == (c1InFlightPatch # NoReq /\ c1InFlightPatch.opId = r.opId)
            IN /\ c1KnownContentRev' = newContRev
               /\ c1SyncedPayload' = newPay
               /\ IF isCurrent
                  THEN /\ c1InFlightPatch' = NoReq
                       /\ c1PatchSettled' = TRUE
                  ELSE UNCHANGED <<c1InFlightPatch, c1PatchSettled>>
               /\ UNCHANGED <<c1SyncedStage, c1KnownEnvRev, c1InFlightMove, c1QueuedStage,
                              c1MovesSent, netReqs, sentHistory>>
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1Draft, c1DraftBaseRev,
                   c1MoveClicks, c1LastClickedStage, c1EditCount, c1EditedVal,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* ---------------------------------------------------------------------------
\* Actor 2 Actions (Concurrent Second Tab / CLI / Agent)
\* ---------------------------------------------------------------------------

\* 6. Actor 2 concurrently moves the card using its known envelopeRev.
C2SendMove ==
    /\ c2MovesSent + c2PatchesSent < MaxC2Ops
    /\ TotalUserOps < MaxUserOps
    /\ LET req == MakeMoveReq("c2m1", "c2", "done", c2KnownEnvRev)
       IN /\ c2MovesSent' = c2MovesSent + 1
          /\ netReqs' = netReqs \cup {req}
          /\ sentHistory' = sentHistory \cup {req}
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch, c1MoveClicks, c1MovesSent,
                   c1LastClickedStage, c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2PatchesSent>>

\* 7. Actor 2 concurrently patches either disjoint key "k2" or overlapping key "k1" to "v2".
C2SendPatch(k) ==
    /\ k \in Keys
    /\ c2MovesSent + c2PatchesSent < MaxC2Ops
    /\ TotalUserOps < MaxUserOps
    /\ LET req == MakePatchReq("c2p1", "c2", k, "v2", c2KnownContentRev)
       IN /\ c2PatchesSent' = c2PatchesSent + 1
          /\ netReqs' = netReqs \cup {req}
          /\ sentHistory' = sentHistory \cup {req}
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch, c1MoveClicks, c1MovesSent,
                   c1LastClickedStage, c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent>>

\* ---------------------------------------------------------------------------
\* Server / SQLite WAL Actions (Exact Section 2.3 Semantics + op_id Idempotency)
\* ---------------------------------------------------------------------------

\* 8. Server receives any in-flight request (out-of-order!) and executes inside BEGIN IMMEDIATE.
ServerReceiveReq(m) ==
    /\ m \in netReqs
    /\ netReqs' = netReqs \ {m}
    /\ IF m.opId \in DOMAIN appliedOps
       THEN \* Idempotent retry: ZERO state mutation, ZERO rev/seq bump!
            /\ netResps' = IF m.actor = "c1" THEN netResps \cup {appliedOps[m.opId]} ELSE netResps
            /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev,
                           diskKeyRevs, appliedOps, eventLog>>
       ELSE IF m.kind = "move"
       THEN \* Orthogonal MoveCard: checks ONLY expectedEnvRev, NEVER contentRev!
            IF m.expectedEnvRev # diskEnvelopeRev
            THEN LET resp == MakeResp(m.opId, m.actor, "move", "conflict",
                                      diskStage, diskEnvelopeRev, diskPayload, diskContentRev)
                 IN /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                    /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev,
                                   diskKeyRevs, eventLog>>
            ELSE IF m.stage = diskStage
            THEN \* No-op move: do NOT bump envelopeRev or append noise event!
                 LET resp == MakeResp(m.opId, m.actor, "move", "noop",
                                      diskStage, diskEnvelopeRev, diskPayload, diskContentRev)
                 IN /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                    /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev,
                                   diskKeyRevs, eventLog>>
            ELSE LET newEnvRev == diskEnvelopeRev + 1
                     ev == [seq |-> Len(eventLog) + 1, opId |-> m.opId, kind |-> "move",
                            stage |-> m.stage, envRev |-> newEnvRev,
                            key |-> NONE, val |-> NONE, contentRev |-> diskContentRev]
                     resp == MakeResp(m.opId, m.actor, "move", "ok",
                                      m.stage, newEnvRev, diskPayload, diskContentRev)
                 IN /\ diskStage' = m.stage
                    /\ diskEnvelopeRev' = newEnvRev
                    /\ eventLog' = Append(eventLog, ev)
                    /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                    /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                    /\ UNCHANGED <<diskPayload, diskContentRev, diskKeyRevs>>
       ELSE \* Orthogonal PatchContent: checks ONLY baseContentRev & diskKeyRevs[k] (tombstones!)
            LET k  == m.key
                v  == m.val
                kr == diskKeyRevs[k]
                hasConflict ==
                    \/ m.baseContentRev < 1
                    \/ m.baseContentRev > diskContentRev
                    \/ (kr > m.baseContentRev /\
                        IF v = UNSET THEN diskPayload[k] # UNSET
                        ELSE diskPayload[k] # v)
            IN IF hasConflict
               THEN LET resp == MakeResp(m.opId, m.actor, "patch", "conflict",
                                         diskStage, diskEnvelopeRev, diskPayload, diskContentRev)
                    IN /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                       /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                       /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev,
                                      diskKeyRevs, eventLog>>
               ELSE IF diskPayload[k] = v
               THEN \* No-op patch: do NOT bump contentRev or append event!
                    LET resp == MakeResp(m.opId, m.actor, "patch", "noop",
                                         diskStage, diskEnvelopeRev, diskPayload, diskContentRev)
                    IN /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                       /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                       /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev,
                                      diskKeyRevs, eventLog>>
               ELSE LET newContRev == diskContentRev + 1
                        newPay     == [diskPayload EXCEPT ![k] = v]
                        newKeyRevs == [diskKeyRevs EXCEPT ![k] = newContRev]
                        ev == [seq |-> Len(eventLog) + 1, opId |-> m.opId, kind |-> "patch",
                               stage |-> diskStage, envRev |-> diskEnvelopeRev,
                               key |-> k, val |-> v, contentRev |-> newContRev]
                        resp == MakeResp(m.opId, m.actor, "patch", "ok",
                                         diskStage, diskEnvelopeRev, newPay, newContRev)
                    IN /\ diskPayload' = newPay
                       /\ diskContentRev' = newContRev
                       /\ diskKeyRevs' = newKeyRevs
                       /\ eventLog' = Append(eventLog, ev)
                       /\ appliedOps' = (m.opId :> resp) @@ appliedOps
                       /\ netResps' = IF m.actor = "c1" THEN netResps \cup {resp} ELSE netResps
                       /\ UNCHANGED <<diskStage, diskEnvelopeRev>>
    /\ UNCHANGED <<sentHistory, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch, c1MoveClicks, c1MovesSent,
                   c1LastClickedStage, c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* 9. Network / client retries an already-sent request (duplicate op_id delivery!)
Retransmit(m) ==
    /\ retryCount < MaxRetries
    /\ m \in sentHistory
    /\ m \notin netReqs
    /\ retryCount' = retryCount + 1
    /\ netReqs' = netReqs \cup {m}
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netResps, sentHistory,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch, c1MoveClicks, c1MovesSent,
                   c1LastClickedStage, c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* ---------------------------------------------------------------------------
\* WebSocket `after_seq` Catch-Up Projection (Ordered & Monotonic)
\* ---------------------------------------------------------------------------

\* Client 1 consumes committed events in strict seq order via WebSocket `after_seq`.
C1WsCatchUp ==
    /\ c1SyncedSeq < Len(eventLog)
    /\ LET ev == eventLog[c1SyncedSeq + 1]
       IN /\ c1SyncedSeq' = c1SyncedSeq + 1
          /\ IF ev.kind = "move"
             THEN /\ IF ev.envRev > c1KnownEnvRev
                     THEN /\ c1KnownEnvRev' = ev.envRev
                          /\ c1SyncedStage' = ev.stage
                     ELSE UNCHANGED <<c1KnownEnvRev, c1SyncedStage>>
                  /\ UNCHANGED <<c1SyncedPayload, c1KnownContentRev>>
             ELSE /\ IF ev.contentRev > c1KnownContentRev
                     THEN /\ c1KnownContentRev' = ev.contentRev
                          /\ c1SyncedPayload' = [c1SyncedPayload EXCEPT ![ev.key] = ev.val]
                     ELSE UNCHANGED <<c1KnownContentRev, c1SyncedPayload>>
                  /\ UNCHANGED <<c1SyncedStage, c1KnownEnvRev>>
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netReqs, netResps, sentHistory, retryCount,
                   c1Page, c1NavCount, c1InFlightMove, c1QueuedStage, c1Draft, c1DraftBaseRev,
                   c1InFlightPatch, c1MoveClicks, c1MovesSent, c1LastClickedStage,
                   c1EditCount, c1EditedVal, c1PatchSettled,
                   c2SyncedSeq, c2KnownEnvRev, c2KnownContentRev, c2MovesSent, c2PatchesSent>>

\* Actor 2 catches up via WebSocket `after_seq` batch sync (getting latest revisions).
C2WsCatchUp ==
    /\ c2SyncedSeq < Len(eventLog)
    /\ c2SyncedSeq' = Len(eventLog)
    /\ c2KnownEnvRev' = diskEnvelopeRev
    /\ c2KnownContentRev' = diskContentRev
    /\ UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload, diskContentRev, diskKeyRevs,
                   appliedOps, eventLog, netReqs, netResps, sentHistory, retryCount,
                   c1Page, c1NavCount, c1SyncedSeq, c1SyncedStage, c1KnownEnvRev, c1SyncedPayload,
                   c1KnownContentRev, c1InFlightMove, c1QueuedStage, c1Draft,
                   c1DraftBaseRev, c1InFlightPatch, c1MoveClicks, c1MovesSent,
                   c1LastClickedStage, c1EditCount, c1EditedVal, c1PatchSettled,
                   c2MovesSent, c2PatchesSent>>

\* Terminal quiescent stuttering once all pending ops and WS catch-up have drained.
AllQuiescent ==
    /\ netReqs = {}
    /\ netResps = {}
    /\ c1InFlightMove = NoReq
    /\ c1QueuedStage = NONE
    /\ c1InFlightPatch = NoReq
    /\ ~C1HasDirtyDraft
    /\ c1SyncedSeq = Len(eventLog)
    /\ c2SyncedSeq = Len(eventLog)

QuiescentDone ==
    /\ AllQuiescent
    /\ UNCHANGED vars

\* ---------------------------------------------------------------------------
\* Next-State Relation & Weak Fairness
\* ---------------------------------------------------------------------------

Next ==
    \/ \E s \in Stages : C1ClickStage(s)
    \/ \E v \in {"v1", UNSET} : C1EditDraft(v)
    \/ C1FlushPatch
    \/ NavigateToBoard
    \/ NavigateToDetail
    \/ \E r \in netResps : C1ReceiveResp(r)
    \/ C2SendMove
    \/ \E k \in Keys : C2SendPatch(k)
    \/ \E m \in netReqs : ServerReceiveReq(m)
    \/ \E m \in sentHistory : Retransmit(m)
    \/ C1WsCatchUp
    \/ C2WsCatchUp
    \/ QuiescentDone

DeliverSomeReq == \E m \in netReqs : ServerReceiveReq(m)
DeliverC1Resp  == \E r \in netResps : C1ReceiveResp(r)

Fairness ==
    /\ WF_vars(DeliverSomeReq)
    /\ WF_vars(DeliverC1Resp)
    /\ WF_vars(C1FlushPatch)
    /\ WF_vars(C1WsCatchUp)
    /\ WF_vars(C2WsCatchUp)

Spec == Init /\ [][Next]_vars /\ Fairness

\* ---------------------------------------------------------------------------
\* Safety Invariants
\* ---------------------------------------------------------------------------

TypeOK ==
    /\ diskStage \in Stages
    /\ diskEnvelopeRev \in 1..(1 + MaxEvents)
    /\ diskPayload \in [Keys -> PayloadVals]
    /\ diskContentRev \in 1..(1 + MaxEvents)
    /\ diskKeyRevs \in [Keys -> 0..(1 + MaxEvents)]
    /\ \A k \in Keys : diskKeyRevs[k] <= diskContentRev
    /\ Len(eventLog) <= MaxEvents
    /\ retryCount \in 0..MaxRetries
    /\ c1Page \in Pages
    /\ c1NavCount \in 0..MaxNavs
    /\ c1SyncedSeq \in 0..Len(eventLog)
    /\ c1SyncedStage \in Stages
    /\ c1KnownEnvRev \in 1..diskEnvelopeRev
    /\ c1SyncedPayload \in [Keys -> PayloadVals]
    /\ c1KnownContentRev \in 1..diskContentRev
    /\ c1QueuedStage \in Stages \cup {NONE}
    /\ c1Draft \in [Keys -> DraftVals]
    /\ c1MoveClicks \in 0..MaxC1Clicks
    /\ c1MovesSent \in 0..MaxC1Clicks
    /\ c1LastClickedStage \in Stages \cup {NONE}
    /\ c1EditCount \in 0..MaxC1Edits
    /\ c1EditedVal \in PayloadVals \cup {NONE}
    /\ c1PatchSettled \in BOOLEAN
    /\ c2SyncedSeq \in 0..Len(eventLog)
    /\ c2KnownEnvRev \in 1..diskEnvelopeRev
    /\ c2KnownContentRev \in 1..diskContentRev
    /\ c2MovesSent + c2PatchesSent <= MaxC2Ops

\* 1. Orthogonal Move & Edit:
\*    - Envelope rev increments ONLY on committed move events; content rev ONLY on patch events.
\*    - With no competing Actor 2 moves, NO Client 1 move is ever rejected (even with concurrent edits).
\*    - With no overlapping key patch, NO patch is ever rejected (even with concurrent moves).
OrthogonalMoveAndEdit ==
    /\ diskEnvelopeRev = 1 + Cardinality({i \in 1..Len(eventLog) : eventLog[i].kind = "move"})
    /\ diskContentRev  = 1 + Cardinality({i \in 1..Len(eventLog) : eventLog[i].kind = "patch"})
    /\ (c2MovesSent = 0) =>
        \A id \in DOMAIN appliedOps :
            (appliedOps[id].actor = "c1" /\ appliedOps[id].kind = "move") =>
                appliedOps[id].status \in {"ok", "noop"}
    /\ (\A r2 \in sentHistory : r2.opId = "c2p1" => r2.key # "k1") =>
        \A id \in DOMAIN appliedOps :
            appliedOps[id].kind = "patch" => appliedOps[id].status \in {"ok", "noop"}

\* 2. Idempotent Retry Safety:
\*    - Every applied "ok" op_id produces strictly 1 committed event; duplicate deliveries
\*      never bump rev or append duplicate events.
IdempotentRetrySafety ==
    /\ Len(eventLog) = Cardinality({id \in DOMAIN appliedOps : appliedOps[id].status = "ok"})
    /\ \A i, j \in 1..Len(eventLog) : i # j => eventLog[i].opId # eventLog[j].opId
    /\ \A i \in 1..Len(eventLog) : eventLog[i].seq = i

\* 3. Disjoint Key Merge Preserves Both:
\*    - When Client 1 patches "k1" and Actor 2 patches "k2" (disjoint keys!) from the same
\*      baseContentRev, neither is rejected and once both are applied, BOTH edits are in diskPayload.
DisjointKeyMergePreservesBoth ==
    \A r1, r2 \in sentHistory :
        (r1.opId = "c1p1" /\ r2.opId = "c2p1" /\ r1.key # r2.key /\
         r1.baseContentRev = r2.baseContentRev /\
         r1.opId \in DOMAIN appliedOps /\ r2.opId \in DOMAIN appliedOps) =>
            /\ appliedOps[r1.opId].status \in {"ok", "noop"}
            /\ appliedOps[r2.opId].status \in {"ok", "noop"}
            /\ diskPayload[r1.key] = r1.val
            /\ diskPayload[r2.key] = r2.val

\* 4. Same-Key Conflict Prevented (including delete tombstone protection!):
\*    - When Client 1 and Actor 2 concurrently patch the SAME key "k1" to distinct values
\*      from the same baseContentRev, the second to arrive is rejected with "conflict" and
\*      NEVER silently overwrites the first committed value (or resurrects a deleted tombstone).
SameKeyConflictPrevented ==
    \A r1, r2 \in sentHistory :
        (r1.opId = "c1p1" /\ r2.opId = "c2p1" /\ r1.key = r2.key /\ r1.val # r2.val /\
         r1.baseContentRev = r2.baseContentRev /\
         r1.opId \in DOMAIN appliedOps /\ r2.opId \in DOMAIN appliedOps) =>
            /\ ~(appliedOps[r1.opId].status = "ok" /\ appliedOps[r2.opId].status = "ok")
            /\ (appliedOps[r1.opId].status = "ok" =>
                    appliedOps[r2.opId].status = "conflict" /\ diskPayload[r1.key] = r1.val)
            /\ (appliedOps[r2.opId].status = "ok" =>
                    appliedOps[r1.opId].status = "conflict" /\ diskPayload[r2.key] = r2.val)

\* 5. Navigation Preserves Draft:
\*    - Navigating detail <-> board NEVER drops an uncommitted draft or reverts C1ShownPayload
\*      to stale diskPayload while dirty or in-flight.
NavigationPreservesDraft ==
    /\ (c1EditedVal # NONE /\ ~c1PatchSettled) =>
        /\ (c1Draft["k1"] = c1EditedVal \/
            (c1InFlightPatch # NoReq /\ c1InFlightPatch.key = "k1" /\ c1InFlightPatch.val = c1EditedVal))
        /\ C1ShownPayload("k1") = c1EditedVal
    /\ (c1Page = "board" /\ c1InFlightPatch = NoReq) => c1Draft["k1"] = CLEAN

\* 6. Last Move Intent Saved (solves scope/model/KanbanSave.tla's out-of-order overwrite bug!):
\*    - Once Client 1's single-flight move queue settles (and Actor 2 did not move the card),
\*      diskStage ALWAYS equals Client 1's last clicked stage, even with out-of-order retries!
LastMoveIntentSaved ==
    (c2MovesSent = 0 /\ c1LastClickedStage # NONE /\
     c1InFlightMove = NoReq /\ c1QueuedStage = NONE) =>
        diskStage = c1LastClickedStage

\* ---------------------------------------------------------------------------
\* Temporal Properties (Action Safety + Quiescent Liveness Convergence)
\* ---------------------------------------------------------------------------

\* Action property: moves never mutate content, patches never mutate envelope,
\* and duplicate delivery of an already-applied op_id is strictly a server state no-op.
OrthogonalStepSafety ==
    [][ /\ (diskEnvelopeRev' # diskEnvelopeRev =>
                UNCHANGED <<diskPayload, diskContentRev, diskKeyRevs>>)
        /\ (diskContentRev' # diskContentRev =>
                UNCHANGED <<diskStage, diskEnvelopeRev>>)
        /\ (\E m \in netReqs : m \notin netReqs' /\ m.opId \in DOMAIN appliedOps) =>
                UNCHANGED <<diskStage, diskEnvelopeRev, diskPayload,
                            diskContentRev, diskKeyRevs, eventLog>> ]_vars

\* Liveness: under WF of delivery, queue drain, flush, and WS catch-up, all pending
\* operations eventually settle and both clients converge to server disk state.
QuiescentConvergence ==
    <>[] ( /\ netReqs = {}
           /\ netResps = {}
           /\ c1InFlightMove = NoReq
           /\ c1QueuedStage = NONE
           /\ c1InFlightPatch = NoReq
           /\ ~C1HasDirtyDraft
           /\ c1SyncedSeq = Len(eventLog)
           /\ c1SyncedStage = diskStage
           /\ c1SyncedPayload = diskPayload
           /\ c1KnownEnvRev = diskEnvelopeRev
           /\ c1KnownContentRev = diskContentRev
           /\ C1ShownStage = diskStage
           /\ (\A k \in Keys : C1ShownPayload(k) = diskPayload[k])
           /\ c2SyncedSeq = Len(eventLog)
           /\ c2KnownEnvRev = diskEnvelopeRev
           /\ c2KnownContentRev = diskContentRev )

=============================================================================
