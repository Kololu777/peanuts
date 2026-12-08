--------------------------- MODULE CanbanWorkflow ---------------------------
EXTENDS Integers, Sequences, FiniteSets, TLC

\* Formal TLA+ specification of multi-card `peanuts canban` board workflow invariants:
\*   - Multiple cards across configurable stages
\*   - Directed `AllowedTransitions` graph (`allowAnyTransition = FALSE`)
\*   - Per-stage `WIPLimit` enforcement (counting ONLY active non-archived cards)
\*   - `CreateCard`, `MoveCard` (with no-op same-stage detection), `ArchiveCard`,
\*     `UnarchiveCard` (re-enforcing WIP limits)
\*   - Dynamic Zero-Orphan `MigrateConfig`:
\*       * Valid `renamed_from` stage rename (migrating active + archived cards atomically)
\*       * Removal of an unused stage (0 cards -> accepted)
\*       * Removal of a stage that still holds active or archived cards -> REJECTED atomically
\*   - Monotonic `eventLog` with full `EventReplayConsistency`

CONSTANTS
    Cards,          \* e.g., {"c1", "c2", "c3"}
    MaxOps          \* e.g., 6 (bounds event/action depth for fast exhaustive TLC checking)

NONE == "NONE"

AllStageIds == {"waiting", "doing", "doing_v2", "review", "done"}

\* Default review preset configuration (`allow_any_transition = FALSE`)
InitStages == {"waiting", "doing", "review", "done"}

InitWipLimit ==
    [s \in AllStageIds |->
        IF s = "doing" \/ s = "doing_v2" THEN 2
        ELSE IF s = "review" THEN 1
        ELSE 0]

InitAllowed ==
    [s \in AllStageIds |->
        IF s = "waiting" THEN {"doing"}
        ELSE IF s = "doing" THEN {"review"}
        ELSE IF s = "review" THEN {"doing", "done"}
        ELSE {}]

\* Config after renaming "doing" -> "doing_v2" (`renamed_from = ["doing"]`)
RenamedStages == {"waiting", "doing_v2", "review", "done"}
RenamedAllowed ==
    [s \in AllStageIds |->
        IF s = "waiting" THEN {"doing_v2"}
        ELSE IF s = "doing_v2" THEN {"review"}
        ELSE IF s = "review" THEN {"doing_v2", "done"}
        ELSE {}]

\* Config attempting to remove "review" WITHOUT `renamed_from`
RemovedReviewStages(currStages) == currStages \ {"review"}
RemovedReviewAllowed(currStages) ==
    LET doingId == IF "doing_v2" \in currStages THEN "doing_v2" ELSE "doing"
    IN [s \in AllStageIds |->
            IF s = "waiting" THEN {doingId}
            ELSE IF s = doingId THEN {"done"}
            ELSE {}]

VARIABLES
    activeStages,       \* Subset of AllStageIds
    wipLimit,           \* [AllStageIds -> Nat] (0 = unlimited)
    allowedTransitions, \* [AllStageIds -> SUBSET AllStageIds]
    allowAnyTransition, \* BOOLEAN (FALSE to strictly enforce transition graph)
    allocated,          \* [Cards -> BOOLEAN]
    stage,              \* [Cards -> AllStageIds \cup {NONE}]
    archived,           \* [Cards -> BOOLEAN]
    envelopeRev,        \* [Cards -> Nat]
    eventLog,           \* Seq of committed board events
    opsCount,           \* 0..MaxOps
    migratedRename,     \* BOOLEAN (at most one rename migration per trace)
    removedReview,      \* BOOLEAN (whether "review" was successfully removed)
    rejectedMigrations, \* Nat (ghost counter confirming orphan-rejection path is reachable)
    lastStepWasMigration \* BOOLEAN (distinguishes admin MigrateConfig from normal transitions)

vars == <<
    activeStages, wipLimit, allowedTransitions, allowAnyTransition,
    allocated, stage, archived, envelopeRev, eventLog,
    opsCount, migratedRename, removedReview, rejectedMigrations, lastStepWasMigration
>>

\* ---------------------------------------------------------------------------
\* Helper Operators
\* ---------------------------------------------------------------------------

AllocatedCards == {c \in Cards : allocated[c]}
ActiveCards    == {c \in Cards : allocated[c] /\ ~archived[c]}
ArchivedCards  == {c \in Cards : allocated[c] /\ archived[c]}
ActiveCardsIn(s) == {c \in Cards : allocated[c] /\ ~archived[c] /\ stage[c] = s}

WipAllows(s) == wipLimit[s] = 0 \/ Cardinality(ActiveCardsIn(s)) < wipLimit[s]

MakeEvent(seqNum, kind, c, fromStg, toStg, newRev, migMap) ==
    [seq |-> seqNum, kind |-> kind, card |-> c,
     from |-> fromStg, to |-> toStg, envRev |-> newRev, migMap |-> migMap]

\* ---------------------------------------------------------------------------
\* Initial State
\* ---------------------------------------------------------------------------

Init ==
    /\ activeStages = InitStages
    /\ wipLimit = InitWipLimit
    /\ allowedTransitions = InitAllowed
    /\ allowAnyTransition = FALSE
    /\ allocated = [c \in Cards |-> FALSE]
    /\ stage = [c \in Cards |-> NONE]
    /\ archived = [c \in Cards |-> FALSE]
    /\ envelopeRev = [c \in Cards |-> 0]
    /\ eventLog = <<>>
    /\ opsCount = 0
    /\ migratedRename = FALSE
    /\ removedReview = FALSE
    /\ rejectedMigrations = 0
    /\ lastStepWasMigration = FALSE

\* ---------------------------------------------------------------------------
\* Board Actions
\* ---------------------------------------------------------------------------

\* 1. CreateCard: allocate an unused card into an active stage respecting WIP limit.
CreateCard(c, s) ==
    /\ opsCount < MaxOps
    /\ c \in Cards
    /\ ~allocated[c]
    /\ s \in activeStages
    /\ WipAllows(s)
    /\ allocated' = [allocated EXCEPT ![c] = TRUE]
    /\ stage' = [stage EXCEPT ![c] = s]
    /\ archived' = [archived EXCEPT ![c] = FALSE]
    /\ envelopeRev' = [envelopeRev EXCEPT ![c] = 1]
    /\ eventLog' = Append(eventLog,
                          MakeEvent(Len(eventLog) + 1, "card_created", c, NONE, s, 1, NONE))
    /\ opsCount' = opsCount + 1
    /\ lastStepWasMigration' = FALSE
    /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                   migratedRename, removedReview, rejectedMigrations>>

\* 2a. MoveCard (no-op same-stage move): does NOT bump envelopeRev or append noise event!
MoveCardNoop(c) ==
    /\ opsCount < MaxOps
    /\ c \in ActiveCards
    /\ opsCount' = opsCount + 1
    /\ lastStepWasMigration' = FALSE
    /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                   allocated, stage, archived, envelopeRev, eventLog,
                   migratedRename, removedReview, rejectedMigrations>>

\* 2b. MoveCard (cross-stage): enforces AllowedTransitions and target WIPLimit.
MoveCard(c, target) ==
    /\ opsCount < MaxOps
    /\ c \in ActiveCards
    /\ target \in activeStages
    /\ target # stage[c]
    /\ (allowAnyTransition \/ target \in allowedTransitions[stage[c]])
    /\ WipAllows(target)
    /\ LET newRev == envelopeRev[c] + 1
       IN /\ stage' = [stage EXCEPT ![c] = target]
          /\ envelopeRev' = [envelopeRev EXCEPT ![c] = newRev]
          /\ eventLog' = Append(eventLog,
                                MakeEvent(Len(eventLog) + 1, "card_moved", c,
                                          stage[c], target, newRev, NONE))
    /\ opsCount' = opsCount + 1
    /\ lastStepWasMigration' = FALSE
    /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                   allocated, archived, migratedRename, removedReview, rejectedMigrations>>

\* 3. ArchiveCard: marks active card archived, freeing its WIP slot.
ArchiveCard(c) ==
    /\ opsCount < MaxOps
    /\ c \in ActiveCards
    /\ LET newRev == envelopeRev[c] + 1
       IN /\ archived' = [archived EXCEPT ![c] = TRUE]
          /\ envelopeRev' = [envelopeRev EXCEPT ![c] = newRev]
          /\ eventLog' = Append(eventLog,
                                MakeEvent(Len(eventLog) + 1, "card_archived", c,
                                          stage[c], stage[c], newRev, NONE))
    /\ opsCount' = opsCount + 1
    /\ lastStepWasMigration' = FALSE
    /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                   allocated, stage, migratedRename, removedReview, rejectedMigrations>>

\* 4. UnarchiveCard: restores archived card into its stage (checking WIP limit!).
UnarchiveCard(c) ==
    /\ opsCount < MaxOps
    /\ c \in ArchivedCards
    /\ stage[c] \in activeStages
    /\ WipAllows(stage[c])
    /\ LET newRev == envelopeRev[c] + 1
       IN /\ archived' = [archived EXCEPT ![c] = FALSE]
          /\ envelopeRev' = [envelopeRev EXCEPT ![c] = newRev]
          /\ eventLog' = Append(eventLog,
                                MakeEvent(Len(eventLog) + 1, "card_unarchived", c,
                                          stage[c], stage[c], newRev, NONE))
    /\ opsCount' = opsCount + 1
    /\ lastStepWasMigration' = FALSE
    /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                   allocated, stage, migratedRename, removedReview, rejectedMigrations>>

\* 5a. MigrateConfig (Valid `renamed_from` migration: "doing" -> "doing_v2"):
\*     Atomically remaps ALL cards (both active and archived!) from "doing" to "doing_v2",
\*     bumping envelopeRev on migrated cards and recording a stage_migrated event.
MigrateRenameDoing ==
    /\ opsCount < MaxOps
    /\ ~migratedRename
    /\ "doing" \in activeStages
    /\ LET newStages == IF removedReview THEN RenamedStages \ {"review"} ELSE RenamedStages
           newAllowed == IF removedReview
                         THEN RemovedReviewAllowed(newStages)
                         ELSE RenamedAllowed
           migratedStage == [c \in Cards |->
                                IF allocated[c] /\ stage[c] = "doing"
                                THEN "doing_v2"
                                ELSE stage[c]]
           orphans == {c \in AllocatedCards : migratedStage[c] \notin newStages}
       IN /\ orphans = {}
          /\ activeStages' = newStages
          /\ allowedTransitions' = newAllowed
          /\ stage' = migratedStage
          /\ envelopeRev' = [c \in Cards |->
                                IF allocated[c] /\ stage[c] = "doing"
                                THEN envelopeRev[c] + 1
                                ELSE envelopeRev[c]]
          /\ eventLog' = Append(eventLog,
                                MakeEvent(Len(eventLog) + 1, "stage_migrated", NONE,
                                          "doing", "doing_v2", 0, "doing->doing_v2"))
          /\ migratedRename' = TRUE
          /\ opsCount' = opsCount + 1
          /\ lastStepWasMigration' = TRUE
          /\ UNCHANGED <<wipLimit, allowAnyTransition, allocated, archived,
                         removedReview, rejectedMigrations>>

\* 5b. MigrateConfig (Attempt removing "review" WITHOUT `renamed_from`):
\*     - If ANY allocated card (active OR archived!) is in "review", REJECT atomically
\*       (OrphanedStageError), leaving activeStages, cards, and eventLog completely untouched!
\*     - If ZERO cards are in "review", ACCEPT and remove "review" from activeStages.
AttemptRemoveReview ==
    /\ opsCount < MaxOps
    /\ ~removedReview
    /\ "review" \in activeStages
    /\ LET newStages == RemovedReviewStages(activeStages)
           orphans == {c \in AllocatedCards : stage[c] \notin newStages}
       IN IF orphans # {}
          THEN \* Atomic rejection: DB and activeStages strictly untouched!
               /\ rejectedMigrations' = rejectedMigrations + 1
               /\ opsCount' = opsCount + 1
               /\ lastStepWasMigration' = FALSE
               /\ UNCHANGED <<activeStages, wipLimit, allowedTransitions, allowAnyTransition,
                              allocated, stage, archived, envelopeRev, eventLog,
                              migratedRename, removedReview>>
          ELSE \* Zero orphans: safe removal accepted!
               /\ activeStages' = newStages
               /\ allowedTransitions' = RemovedReviewAllowed(newStages)
               /\ removedReview' = TRUE
               /\ opsCount' = opsCount + 1
               /\ lastStepWasMigration' = TRUE
               /\ UNCHANGED <<wipLimit, allowAnyTransition, allocated, stage, archived,
                              envelopeRev, eventLog, migratedRename, rejectedMigrations>>

\* Terminal stuttering once MaxOps is reached (no spurious TLC deadlock).
Done ==
    /\ opsCount = MaxOps
    /\ UNCHANGED vars

\* ---------------------------------------------------------------------------
\* Next-State Relation
\* ---------------------------------------------------------------------------

Next ==
    \/ \E c \in Cards, s \in activeStages : CreateCard(c, s)
    \/ \E c \in Cards : MoveCardNoop(c)
    \/ \E c \in Cards, s \in activeStages : MoveCard(c, s)
    \/ \E c \in Cards : ArchiveCard(c)
    \/ \E c \in Cards : UnarchiveCard(c)
    \/ MigrateRenameDoing
    \/ AttemptRemoveReview
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Event Replay Functional Reconstruction (for EventReplayConsistency)
\* ---------------------------------------------------------------------------

EmptyReplayState ==
    [alloc |-> [c \in Cards |-> FALSE],
     stg   |-> [c \in Cards |-> NONE],
     arch  |-> [c \in Cards |-> FALSE],
     rev   |-> [c \in Cards |-> 0]]

ApplyEvent(st, ev) ==
    IF ev.kind = "card_created" THEN
        [alloc |-> [st.alloc EXCEPT ![ev.card] = TRUE],
         stg   |-> [st.stg   EXCEPT ![ev.card] = ev.to],
         arch  |-> [st.arch  EXCEPT ![ev.card] = FALSE],
         rev   |-> [st.rev   EXCEPT ![ev.card] = 1]]
    ELSE IF ev.kind = "card_moved" THEN
        [st EXCEPT !.stg[ev.card] = ev.to,
                   !.rev[ev.card] = @ + 1]
    ELSE IF ev.kind = "card_archived" THEN
        [st EXCEPT !.arch[ev.card] = TRUE,
                   !.rev[ev.card] = @ + 1]
    ELSE IF ev.kind = "card_unarchived" THEN
        [st EXCEPT !.arch[ev.card] = FALSE,
                   !.rev[ev.card] = @ + 1]
    ELSE IF ev.kind = "stage_migrated" THEN
        [alloc |-> st.alloc,
         stg   |-> [c \in Cards |->
                      IF st.alloc[c] /\ st.stg[c] = ev.from THEN ev.to ELSE st.stg[c]],
         arch  |-> st.arch,
         rev   |-> [c \in Cards |->
                      IF st.alloc[c] /\ st.stg[c] = ev.from THEN st.rev[c] + 1 ELSE st.rev[c]]]
    ELSE st

RECURSIVE ReplayFrom(_, _)
ReplayFrom(i, st) ==
    IF i > Len(eventLog) THEN st
    ELSE ReplayFrom(i + 1, ApplyEvent(st, eventLog[i]))

ReplayedState == ReplayFrom(1, EmptyReplayState)

\* ---------------------------------------------------------------------------
\* Safety Invariants & Action Properties
\* ---------------------------------------------------------------------------

TypeOK ==
    /\ activeStages \subseteq AllStageIds
    /\ activeStages # {}
    /\ wipLimit \in [AllStageIds -> 0..2]
    /\ allowAnyTransition \in BOOLEAN
    /\ allocated \in [Cards -> BOOLEAN]
    /\ stage \in [Cards -> AllStageIds \cup {NONE}]
    /\ archived \in [Cards -> BOOLEAN]
    /\ envelopeRev \in [Cards -> 0..(MaxOps + 1)]
    /\ opsCount \in 0..MaxOps
    /\ migratedRename \in BOOLEAN
    /\ removedReview \in BOOLEAN
    /\ rejectedMigrations \in 0..MaxOps
    /\ lastStepWasMigration \in BOOLEAN

\* 1. Card Conservation:
\*    - Active and archived cards form a disjoint partition of AllocatedCards.
\*    - Every allocated card belongs to exactly one active stage; unallocated cards have NONE.
\*    - ActiveCards equals the union of ActiveCardsIn(s) over activeStages.
CardConservation ==
    /\ ActiveCards \cap ArchivedCards = {}
    /\ ActiveCards \cup ArchivedCards = AllocatedCards
    /\ Cardinality(ActiveCards) + Cardinality(ArchivedCards) = Cardinality(AllocatedCards)
    /\ (UNION {ActiveCardsIn(s) : s \in activeStages}) = ActiveCards
    /\ \A s1, s2 \in activeStages : s1 # s2 => ActiveCardsIn(s1) \cap ActiveCardsIn(s2) = {}
    /\ \A c \in Cards : (~allocated[c]) => (stage[c] = NONE /\ ~archived[c] /\ envelopeRev[c] = 0)
    /\ \A c \in AllocatedCards : envelopeRev[c] >= 1

\* 2. WIP Limit Invariant:
\*    - For every active stage with wipLimit[s] > 0, active (non-archived) count <= wipLimit[s].
WIPLimitInvariant ==
    \A s \in activeStages :
        wipLimit[s] > 0 => Cardinality(ActiveCardsIn(s)) <= wipLimit[s]

\* 3. Zero-Orphan Invariant:
\*    - Every allocated card (active OR archived!) ALWAYS resides in an active stage.
\*    - Every allowed transition target also stays inside activeStages.
ZeroOrphanInvariant ==
    /\ \A c \in AllocatedCards : stage[c] \in activeStages
    /\ \A s \in activeStages : allowedTransitions[s] \subseteq activeStages

\* 4. Event Replay Consistency & Monotonic Event Sequence:
\*    - Event seq numbers are strictly 1..Len(eventLog).
\*    - Replaying eventLog from the empty board reproduces the exact state of every card!
EventReplayConsistency ==
    /\ \A i \in 1..Len(eventLog) : eventLog[i].seq = i
    /\ ReplayedState.alloc = allocated
    /\ ReplayedState.stg = stage
    /\ ReplayedState.arch = archived
    /\ ReplayedState.rev = envelopeRev

\* 5. Transition Graph Action Property:
\*    - Every non-migration stage change of an already-allocated card MUST follow
\*      allowedTransitions (when allowAnyTransition = FALSE).
\*    - Any rejected migration leaves activeStages and all card state untouched.
TransitionGraphInvariant ==
    [][ /\ \A c \in Cards :
            (allocated[c] /\ stage'[c] # stage[c] /\ ~lastStepWasMigration') =>
                (allowAnyTransition \/ stage'[c] \in allowedTransitions[stage[c]])
        /\ (rejectedMigrations' > rejectedMigrations) =>
            UNCHANGED <<activeStages, wipLimit, allowedTransitions,
                        allocated, stage, archived, envelopeRev, eventLog>> ]_vars

=============================================================================
