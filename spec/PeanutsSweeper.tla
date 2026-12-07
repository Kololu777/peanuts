---- MODULE PeanutsSweeper ----
EXTENDS Naturals, Sequences, FiniteSets

CONSTANT Checks

ASSUME IsFiniteSet(Checks) /\ Checks # {}

VARIABLES
    opt,            \* [Checks -> BOOLEAN] : optional = true
    existsMatch,    \* [Checks -> BOOLEAN] : when_exists matched (and cwd valid)
    binPresent,     \* [Checks -> BOOLEAN] : binary discovered by resolve_binary
    failOn,         \* {"never", "info", "warning", "error"}
    failFast,       \* BOOLEAN : --fail-fast
    explicitFilter, \* BOOLEAN : -l, --check, or --require-executed passed
    phase,          \* {"RUNNING", "DONE"}
    cursor,         \* 1..(Len(order) + 1)
    aborted,        \* BOOLEAN : aborted early due to --fail-fast
    runStatus,      \* [Checks -> CheckStatuses]
    runReason,      \* [Checks -> CheckReasons]
    maxSev,         \* [Checks -> 0..3] (0=none, 1=info, 2=warning, 3=error)
    obs,            \* [Checks -> ObsSet] : raw execution observation per check
    overallStatus,  \* {"pending", "passed", "failed", "error", "skipped"}
    exitCode        \* {0, 1, 2}

vars == <<
    opt, existsMatch, binPresent, failOn, failFast, explicitFilter,
    phase, cursor, aborted, runStatus, runReason, maxSev, obs,
    overallStatus, exitCode
>>

-----------------------------------------------------------------------------
\* Deterministic ordering over Checks

RECURSIVE SetToSeq(_)
SetToSeq(S) ==
    IF S = {}
    THEN <<>>
    ELSE LET chosen == CHOOSE c \in S : TRUE
         IN <<chosen>> \o SetToSeq(S \ {chosen})

order == SetToSeq(Checks)

-----------------------------------------------------------------------------
\* Domains & Pure Classification Operators

CheckStatuses == {
    "pending", "skipped", "missing", "passed", "failed", "error"
}

CheckReasons == {
    "none",
    "when_exists_unmatched",
    "not_installed",
    "launch_failed",
    "unexpected_exit",
    "exit_mismatch",
    "parse_error",
    "timeout",
    "fail_fast_aborted"
}

FailOnLevels == {"never", "info", "warning", "error"}

OverallStatuses == {"pending", "passed", "failed", "error", "skipped"}

Phases == {"RUNNING", "DONE"}

\* Raw observation produced by launching and parsing a subprocess.
\* rawFindings and scopedFindings abstract 0 vs >0 as {0, 1} with scopedFindings <= rawFindings.
ObsSet == [
    ran            : BOOLEAN,
    launchOk       : BOOLEAN,
    timedOut       : BOOLEAN,
    exitOk         : BOOLEAN,
    exitZero       : BOOLEAN,
    parseOk        : BOOLEAN,
    rawFindings    : {0, 1},
    scopedFindings : {0, 1},
    scopedMaxSev   : 0..3
]

NoObs == [
    ran            |-> FALSE,
    launchOk       |-> FALSE,
    timedOut       |-> FALSE,
    exitOk         |-> FALSE,
    exitZero       |-> FALSE,
    parseOk        |-> FALSE,
    rawFindings    |-> 0,
    scopedFindings |-> 0,
    scopedMaxSev   |-> 0
]

\* All physically coherent subprocess observations when a discovered binary is invoked.
ValidExecObs == {
    o \in ObsSet :
        /\ o.ran = TRUE
        /\ (~o.launchOk =>
               /\ ~o.timedOut /\ ~o.exitOk /\ ~o.exitZero /\ ~o.parseOk
               /\ o.rawFindings = 0 /\ o.scopedFindings = 0 /\ o.scopedMaxSev = 0)
        /\ (o.timedOut =>
               /\ o.launchOk /\ ~o.exitOk /\ ~o.exitZero /\ ~o.parseOk
               /\ o.rawFindings = 0 /\ o.scopedFindings = 0 /\ o.scopedMaxSev = 0)
        /\ (o.exitZero => o.exitOk)
        /\ (~o.exitOk =>
               /\ ~o.parseOk /\ o.rawFindings = 0 /\ o.scopedFindings = 0 /\ o.scopedMaxSev = 0)
        /\ (~o.parseOk =>
               /\ o.rawFindings = 0 /\ o.scopedFindings = 0 /\ o.scopedMaxSev = 0)
        /\ o.scopedFindings <= o.rawFindings
        /\ (o.scopedFindings = 0 <=> o.scopedMaxSev = 0)
}

\* Pure check-outcome classifier corresponding directly to runner.py:run_single_check.
ClassifyStatus(o) ==
    IF ~o.launchOk THEN "error"
    ELSE IF o.timedOut THEN "error"
    ELSE IF ~o.exitOk THEN "error"
    ELSE IF ~o.parseOk THEN "error"
    ELSE IF ~o.exitZero /\ o.rawFindings = 0 THEN "error"
    ELSE IF o.scopedFindings > 0 THEN "failed"
    ELSE "passed"

ClassifyReason(o) ==
    IF ~o.launchOk THEN "launch_failed"
    ELSE IF o.timedOut THEN "timeout"
    ELSE IF ~o.exitOk THEN "unexpected_exit"
    ELSE IF ~o.parseOk THEN "parse_error"
    ELSE IF ~o.exitZero /\ o.rawFindings = 0 THEN "exit_mismatch"
    ELSE "none"

ClassifyMaxSev(o) ==
    IF ClassifyStatus(o) = "failed" THEN o.scopedMaxSev ELSE 0

SevThreshold(fo) ==
    CASE fo = "info"    -> 1
      [] fo = "warning" -> 2
      [] fo = "error"   -> 3
      [] OTHER          -> 99

IsFatalCheck(st, isOpt) ==
    \/ st = "error"
    \/ (st = "missing" /\ ~isOpt)

HasFatalAnomaly(stFn) ==
    \E c \in Checks : IsFatalCheck(stFn[c], opt[c])

ExecutedChecks(stFn) ==
    { c \in Checks : stFn[c] \in {"passed", "failed"} }

ThresholdExceeded(sevFn) ==
    /\ failOn # "never"
    /\ \E c \in Checks : sevFn[c] >= SevThreshold(failOn)

DecideOverallStatus(stFn, sevFn) ==
    IF HasFatalAnomaly(stFn) THEN "error"
    ELSE IF ExecutedChecks(stFn) = {} THEN
        IF explicitFilter THEN "error" ELSE "skipped"
    ELSE IF ThresholdExceeded(sevFn) THEN "failed"
    ELSE "passed"

DecideExitCode(stFn, sevFn) ==
    IF HasFatalAnomaly(stFn) THEN 2
    ELSE IF ExecutedChecks(stFn) = {} THEN
        IF explicitFilter THEN 2 ELSE 0
    ELSE IF ThresholdExceeded(sevFn) THEN 1
    ELSE 0

-----------------------------------------------------------------------------
\* Initial State & Transitions

Init ==
    /\ opt \in [Checks -> BOOLEAN]
    /\ existsMatch \in [Checks -> BOOLEAN]
    /\ binPresent \in [Checks -> BOOLEAN]
    /\ failOn \in FailOnLevels
    /\ failFast \in BOOLEAN
    /\ explicitFilter \in BOOLEAN
    /\ phase = "RUNNING"
    /\ cursor = 1
    /\ aborted = FALSE
    /\ runStatus = [c \in Checks |-> "pending"]
    /\ runReason = [c \in Checks |-> "none"]
    /\ maxSev = [c \in Checks |-> 0]
    /\ obs = [c \in Checks |-> NoObs]
    /\ overallStatus = "pending"
    /\ exitCode = 0

ApplyCheckOutcome(c, newStatus, newReason, newSev, newObs) ==
    IF failFast /\ IsFatalCheck(newStatus, opt[c])
    THEN
        LET skippedAfter == { order[j] : j \in (cursor + 1)..Len(order) }
            nextStatus ==
                [ x \in Checks |->
                    IF x = c THEN newStatus
                    ELSE IF x \in skippedAfter THEN "skipped"
                    ELSE runStatus[x] ]
            nextReason ==
                [ x \in Checks |->
                    IF x = c THEN newReason
                    ELSE IF x \in skippedAfter THEN "fail_fast_aborted"
                    ELSE runReason[x] ]
            nextSev ==
                [ x \in Checks |->
                    IF x = c THEN newSev
                    ELSE IF x \in skippedAfter THEN 0
                    ELSE maxSev[x] ]
        IN  /\ runStatus' = nextStatus
            /\ runReason' = nextReason
            /\ maxSev' = nextSev
            /\ obs' = [obs EXCEPT ![c] = newObs]
            /\ aborted' = TRUE
            /\ cursor' = Len(order) + 1
            /\ phase' = "DONE"
            /\ overallStatus' = DecideOverallStatus(nextStatus, nextSev)
            /\ exitCode' = DecideExitCode(nextStatus, nextSev)
            /\ UNCHANGED <<opt, existsMatch, binPresent, failOn, failFast, explicitFilter>>
    ELSE
        /\ runStatus' = [runStatus EXCEPT ![c] = newStatus]
        /\ runReason' = [runReason EXCEPT ![c] = newReason]
        /\ maxSev' = [maxSev EXCEPT ![c] = newSev]
        /\ obs' = [obs EXCEPT ![c] = newObs]
        /\ aborted' = aborted
        /\ cursor' = cursor + 1
        /\ UNCHANGED <<phase, overallStatus, exitCode,
                       opt, existsMatch, binPresent, failOn, failFast, explicitFilter>>

SkipWhenExists(c) ==
    /\ ~existsMatch[c]
    /\ ApplyCheckOutcome(c, "skipped", "when_exists_unmatched", 0, NoObs)

MarkMissing(c) ==
    /\ existsMatch[c]
    /\ ~binPresent[c]
    /\ ApplyCheckOutcome(c, "missing", "not_installed", 0, NoObs)

ExecuteCheck(c) ==
    /\ existsMatch[c]
    /\ binPresent[c]
    /\ \E o \in ValidExecObs :
           ApplyCheckOutcome(c, ClassifyStatus(o), ClassifyReason(o), ClassifyMaxSev(o), o)

StepCheck ==
    /\ phase = "RUNNING"
    /\ cursor \in 1..Len(order)
    /\ LET c == order[cursor]
       IN  \/ SkipWhenExists(c)
           \/ MarkMissing(c)
           \/ ExecuteCheck(c)

Finalize ==
    /\ phase = "RUNNING"
    /\ cursor = Len(order) + 1
    /\ phase' = "DONE"
    /\ overallStatus' = DecideOverallStatus(runStatus, maxSev)
    /\ exitCode' = DecideExitCode(runStatus, maxSev)
    /\ UNCHANGED <<opt, existsMatch, binPresent, failOn, failFast, explicitFilter,
                   cursor, aborted, runStatus, runReason, maxSev, obs>>

Terminating ==
    /\ phase = "DONE"
    /\ UNCHANGED vars

Next ==
    \/ StepCheck
    \/ Finalize
    \/ Terminating

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)

-----------------------------------------------------------------------------
\* Safety Invariants & Temporal Properties

TypeOK ==
    /\ opt \in [Checks -> BOOLEAN]
    /\ existsMatch \in [Checks -> BOOLEAN]
    /\ binPresent \in [Checks -> BOOLEAN]
    /\ failOn \in FailOnLevels
    /\ failFast \in BOOLEAN
    /\ explicitFilter \in BOOLEAN
    /\ phase \in Phases
    /\ cursor \in 1..(Len(order) + 1)
    /\ aborted \in BOOLEAN
    /\ runStatus \in [Checks -> CheckStatuses]
    /\ runReason \in [Checks -> CheckReasons]
    /\ maxSev \in [Checks -> 0..3]
    /\ obs \in [Checks -> ObsSet]
    /\ overallStatus \in OverallStatuses
    /\ exitCode \in {0, 1, 2}
    /\ phase = "DONE" =>
        /\ overallStatus \in {"passed", "failed", "error", "skipped"}
        /\ \A c \in Checks : runStatus[c] # "pending"

NoFalseGreenOnZeroExecuted ==
    (phase = "DONE" /\ ExecutedChecks(runStatus) = {}) =>
        /\ overallStatus # "passed"
        /\ (explicitFilter => (overallStatus = "error" /\ exitCode = 2))
        /\ ((~explicitFilter /\ ~HasFatalAnomaly(runStatus)) =>
                (overallStatus = "skipped" /\ exitCode = 0))

NoFalseGreenOnExitMismatch ==
    /\ \A c \in Checks :
        (obs[c].ran /\ obs[c].launchOk /\ ~obs[c].timedOut
         /\ obs[c].exitOk /\ ~obs[c].exitZero /\ obs[c].parseOk
         /\ obs[c].rawFindings = 0) =>
            (runStatus[c] = "error" /\ runReason[c] = "exit_mismatch")
    /\ (phase = "DONE" /\ \E c \in Checks : runReason[c] = "exit_mismatch") =>
            (overallStatus = "error" /\ exitCode = 2)

ScopedPassNoFalseExitMismatch ==
    \A c \in Checks :
        (obs[c].ran /\ obs[c].launchOk /\ ~obs[c].timedOut
         /\ obs[c].exitOk /\ obs[c].parseOk
         /\ obs[c].rawFindings = 1 /\ obs[c].scopedFindings = 0) =>
            (runStatus[c] = "passed" /\ runReason[c] = "none" /\ maxSev[c] = 0)

LaunchFailureIsFatalEvenIfOptional ==
    /\ \A c \in Checks :
        (obs[c].ran /\ ~obs[c].launchOk) =>
            (runStatus[c] = "error" /\ runReason[c] = "launch_failed")
    /\ (phase = "DONE" /\ \E c \in Checks : runReason[c] = "launch_failed") =>
            (overallStatus = "error" /\ exitCode = 2)

ErrorDominatesAll ==
    (phase = "DONE" /\ HasFatalAnomaly(runStatus)) =>
        (overallStatus = "error" /\ exitCode = 2)

FailOnNeverNeverExitsOne ==
    failOn = "never" =>
        /\ exitCode # 1
        /\ overallStatus # "failed"

OptionalMissingDoesNotError ==
    /\ \A c \in Checks :
        (opt[c] /\ existsMatch[c] /\ ~binPresent[c]
         /\ runStatus[c] \notin {"pending", "skipped"}) =>
            (runStatus[c] = "missing" /\ runReason[c] = "not_installed" /\ maxSev[c] = 0)
    /\ (\A c \in Checks : runStatus[c] # "error" /\ (runStatus[c] = "missing" => opt[c])) =>
        /\ ~aborted
        /\ ((phase = "DONE" /\ ~(ExecutedChecks(runStatus) = {} /\ explicitFilter)) =>
                (overallStatus # "error" /\ exitCode # 2))

FailFastNoRunAfterFatal ==
    /\ failFast =>
        \A i \in 1..Len(order) :
            IsFatalCheck(runStatus[order[i]], opt[order[i]]) =>
                /\ aborted
                /\ \A j \in (i + 1)..Len(order) :
                    /\ ~obs[order[j]].ran
                    /\ runStatus[order[j]] = "skipped"
                    /\ runReason[order[j]] = "fail_fast_aborted"
                    /\ maxSev[order[j]] = 0
    /\ \A c \in Checks :
        runReason[c] = "fail_fast_aborted" => (failFast /\ aborted /\ ~obs[c].ran)

ExitCodeConsistentWithStatus ==
    phase = "DONE" =>
        /\ (overallStatus \in {"passed", "skipped"} <=> exitCode = 0)
        /\ (overallStatus = "failed" <=> exitCode = 1)
        /\ (overallStatus = "error" <=> exitCode = 2)

EventuallyTerminates ==
    <>(phase = "DONE")

====
