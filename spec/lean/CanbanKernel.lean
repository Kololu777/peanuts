/-
  CanbanKernel.lean — Mechanically verified Card State Machine, Orthogonal
  Versioning, Top-Level JSON Key Merge with Tombstone Revisions, and
  Zero-Orphan Stage Migration for `peanuts canban`.

  Standalone Lean 4.35.0 specification (zero external dependencies, zero `sorry`,
  zero `axiom`).
-/

namespace CanbanKernel

abbrev Key := String
abbrev StageId := String
abbrev RankKey := String

/-! ## 1. Finite Key-Value Association Maps (Executable & Extensional) -/

def lookup {α : Type} (k : Key) : List (Key × α) → Option α
  | [] => none
  | (k', v) :: rest => if k = k' then some v else lookup k rest

def setEntry {α : Type} (k : Key) (v : α) (m : List (Key × α)) : List (Key × α) :=
  (k, v) :: m.filter (fun p => p.1 != k)

def unsetEntry {α : Type} (k : Key) (m : List (Key × α)) : List (Key × α) :=
  m.filter (fun p => p.1 != k)

def lookupRev (k : Key) (m : List (Key × Nat)) : Nat :=
  (lookup k m).getD 0

theorem lookup_filter_ne {α : Type} (k k' : Key) (m : List (Key × α)) :
    lookup k' (m.filter (fun p => p.1 != k)) = if k' = k then none else lookup k' m := by
  induction m with
  | nil => simp [lookup]
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    by_cases hpk : pk = k
    · subst hpk
      simp only [List.filter_cons, bne_self_eq_false, Bool.false_eq_true, ↓reduceIte, ih, lookup]
      by_cases hk : k' = pk <;> simp [hk]
    · have hbne : (pk != k) = true := bne_iff_ne.mpr hpk
      simp only [List.filter_cons, hbne, ↓reduceIte, lookup, ih]
      by_cases hk1 : k' = pk
      · subst hk1
        simp [hpk]
      · simp [hk1]

theorem lookup_setEntry {α : Type} (k k' : Key) (v : α) (m : List (Key × α)) :
    lookup k' (setEntry k v m) = if k' = k then some v else lookup k' m := by
  unfold setEntry
  simp only [lookup]
  by_cases h : k' = k
  · simp [h]
  · simp [h, lookup_filter_ne]

theorem lookup_unsetEntry {α : Type} (k k' : Key) (m : List (Key × α)) :
    lookup k' (unsetEntry k m) = if k' = k then none else lookup k' m :=
  lookup_filter_ne k k' m

theorem lookupRev_setEntry (k k' : Key) (r : Nat) (m : List (Key × Nat)) :
    lookupRev k' (setEntry k r m) = if k' = k then r else lookupRev k' m := by
  unfold lookupRev
  rw [lookup_setEntry]
  split <;> rfl

theorem lookup_none_of_not_mem_keys {α : Type} {k : Key} {m : List (Key × α)}
    (h : k ∉ m.map Prod.fst) : lookup k m = none := by
  induction m with
  | nil => rfl
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    simp only [List.map_cons, List.mem_cons, not_or] at h
    simp only [lookup, h.1, ↓reduceIte]
    exact ih h.2

theorem lookup_eq_some_of_mem_nodup {α : Type} {k : Key} {v : α} {m : List (Key × α)}
    (hnodup : (m.map Prod.fst).Nodup) (hmem : (k, v) ∈ m) :
    lookup k m = some v := by
  induction m with
  | nil => cases hmem
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    rw [List.map_cons, List.nodup_cons] at hnodup
    simp only [List.mem_cons] at hmem
    rcases hmem with heq | hrest
    · cases heq
      simp [lookup]
    · have hne : k ≠ pk := fun h => by
        subst h
        exact hnodup.1 (List.mem_map.mpr ⟨(k, v), hrest, rfl⟩)
      simp only [lookup, hne, ↓reduceIte]
      exact ih hnodup.2 hrest

theorem mem_of_lookup_eq_some {α : Type} {k : Key} {v : α} {m : List (Key × α)}
    (h : lookup k m = some v) : (k, v) ∈ m := by
  induction m with
  | nil => simp [lookup] at h
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    simp only [lookup] at h
    split at h
    · rename_i heq
      cases h
      subst heq
      exact List.mem_cons_self ..
    · exact List.mem_cons_of_mem _ (ih h)

theorem mem_keys_of_lookup_eq_some {α : Type} {k : Key} {v : α} {m : List (Key × α)}
    (h : lookup k m = some v) : k ∈ m.map Prod.fst :=
  List.mem_map.mpr ⟨(k, v), mem_of_lookup_eq_some h, rfl⟩

/-! ## 2. Batch Set/Unset Updates -/

def applySets {α : Type} : List (Key × α) → List (Key × α) → List (Key × α)
  | [], m => m
  | (k, v) :: rest, m => applySets rest (setEntry k v m)

def applyUnsets {α : Type} : List Key → List (Key × α) → List (Key × α)
  | [], m => m
  | k :: rest, m => applyUnsets rest (unsetEntry k m)

def applySetRevs {α : Type} : List (Key × α) → Nat → List (Key × Nat) → List (Key × Nat)
  | [], _, m => m
  | (k, _) :: rest, rev, m => applySetRevs rest rev (setEntry k rev m)

def applyUnsetRevs : List Key → Nat → List (Key × Nat) → List (Key × Nat)
  | [], _, m => m
  | k :: rest, rev, m => applyUnsetRevs rest rev (setEntry k rev m)

theorem lookup_applySets_nodup {α : Type} (k : Key) (entries : List (Key × α))
    (m : List (Key × α)) (hnodup : (entries.map Prod.fst).Nodup) :
    lookup k (applySets entries m) =
      match lookup k entries with
      | some v => some v
      | none   => lookup k m := by
  induction entries generalizing m with
  | nil => rfl
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    rw [List.map_cons, List.nodup_cons] at hnodup
    simp only [applySets]
    rw [ih _ hnodup.2]
    by_cases hk : k = pk
    · subst hk
      have hnone : lookup k rest = none := lookup_none_of_not_mem_keys hnodup.1
      simp [lookup, hnone, lookup_setEntry]
    · simp only [lookup, hk, ↓reduceIte]
      cases lookup k rest with
      | some v => rfl
      | none => simp [lookup_setEntry, hk]

theorem lookup_applyUnsets {α : Type} (k : Key) (keys : List Key) (m : List (Key × α)) :
    lookup k (applyUnsets keys m) = if k ∈ keys then none else lookup k m := by
  induction keys generalizing m with
  | nil => simp [applyUnsets]
  | cons x xs ih =>
    simp only [applyUnsets]
    rw [ih]
    by_cases hmem : k ∈ xs
    · simp [hmem]
    · by_cases hkx : k = x
      · subst hkx
        simp [hmem, lookup_unsetEntry]
      · simp [hmem, hkx, lookup_unsetEntry]

theorem lookupRev_applySetRevs {α : Type} (k : Key) (entries : List (Key × α)) (rev : Nat)
    (m : List (Key × Nat)) :
    lookupRev k (applySetRevs entries rev m) =
      if k ∈ entries.map Prod.fst then rev else lookupRev k m := by
  induction entries generalizing m with
  | nil => simp [applySetRevs]
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    simp only [applySetRevs]
    rw [ih]
    by_cases hmem : k ∈ rest.map Prod.fst
    · simp [hmem]
    · by_cases hk : k = pk
      · subst hk
        simp [hmem, lookupRev_setEntry]
      · simp [hmem, hk, lookupRev_setEntry]

theorem lookupRev_applyUnsetRevs (k : Key) (keys : List Key) (rev : Nat) (m : List (Key × Nat)) :
    lookupRev k (applyUnsetRevs keys rev m) =
      if k ∈ keys then rev else lookupRev k m := by
  induction keys generalizing m with
  | nil => simp [applyUnsetRevs]
  | cons x xs ih =>
    simp only [applyUnsetRevs]
    rw [ih]
    by_cases hmem : k ∈ xs
    · simp [hmem]
    · by_cases hkx : k = x
      · subst hkx
        simp [hmem, lookupRev_setEntry]
      · simp [hmem, hkx, lookupRev_setEntry]

private theorem nodup_map_fst_filter {α : Type} {entries : List (Key × α)}
    (p : Key × α → Bool) (hnodup : (entries.map Prod.fst).Nodup) :
    ((entries.filter p).map Prod.fst).Nodup := by
  induction entries with
  | nil => simp
  | cons x xs ih =>
    rw [List.map_cons, List.nodup_cons] at hnodup
    by_cases hp : p x = true
    · simp only [List.filter_cons, hp, ↓reduceIte, List.map_cons, List.nodup_cons]
      refine ⟨fun hmem => ?_, ih hnodup.2⟩
      rw [List.mem_map] at hmem
      rcases hmem with ⟨y, hy, hyfst⟩
      rw [List.mem_filter] at hy
      exact hnodup.1 (hyfst ▸ List.mem_map.mpr ⟨y, hy.1, rfl⟩)
    · simp only [List.filter_cons, hp, Bool.false_eq_true, ↓reduceIte]
      exact ih hnodup.2

private theorem lookup_applySets_filtered {Val : Type} [DecidableEq Val]
    (k : Key) (entries : List (Key × Val)) (m : List (Key × Val))
    (hnodup : (entries.map Prod.fst).Nodup) :
    lookup k (applySets (entries.filter (fun p => lookup p.1 m != some p.2)) m) =
      match lookup k entries with
      | some v => some v
      | none   => lookup k m := by
  let filtered := entries.filter (fun p => lookup p.1 m != some p.2)
  have hfnodup : (filtered.map Prod.fst).Nodup := nodup_map_fst_filter _ hnodup
  rw [lookup_applySets_nodup k filtered m hfnodup]
  cases hlk : lookup k entries with
  | none =>
    have hnot : k ∉ entries.map Prod.fst := fun hm => by
      rw [List.mem_map] at hm
      rcases hm with ⟨⟨pk, pv⟩, hmem, hfst⟩
      simp only at hfst
      subst hfst
      have := lookup_eq_some_of_mem_nodup hnodup hmem
      rw [hlk] at this
      cases this
    have hnotF : k ∉ filtered.map Prod.fst := fun hm => by
      rw [List.mem_map] at hm
      rcases hm with ⟨y, hy, hfst⟩
      rw [List.mem_filter] at hy
      exact hnot (hfst ▸ List.mem_map.mpr ⟨y, hy.1, rfl⟩)
    rw [lookup_none_of_not_mem_keys hnotF]
  | some v =>
    have hmem : (k, v) ∈ entries := mem_of_lookup_eq_some hlk
    by_cases hsame : lookup k m = some v
    · have hnotF : k ∉ filtered.map Prod.fst := fun hm => by
        rw [List.mem_map] at hm
        rcases hm with ⟨⟨pk, pv⟩, hy, hfst⟩
        simp only at hfst
        subst hfst
        rw [List.mem_filter] at hy
        have hlk' := lookup_eq_some_of_mem_nodup hnodup hy.1
        rw [hlk] at hlk'
        cases hlk'
        simp [hsame] at hy
      rw [lookup_none_of_not_mem_keys hnotF, hsame]
    · have hmemF : (k, v) ∈ filtered := by
        rw [List.mem_filter]
        exact ⟨hmem, bne_iff_ne.mpr hsame⟩
      rw [lookup_eq_some_of_mem_nodup hfnodup hmemF]

private theorem lookup_applyUnsets_filtered {Val : Type}
    (k : Key) (keys : List Key) (orig m : List (Key × Val))
    (hsameOnKeys : ∀ x ∈ keys, lookup x m = lookup x orig) :
    lookup k (applyUnsets (keys.filter (fun x => (lookup x orig).isSome)) m) =
      if k ∈ keys then none else lookup k m := by
  rw [lookup_applyUnsets]
  by_cases hk : k ∈ keys
  · simp only [hk, ↓reduceIte]
    have hmo := hsameOnKeys k hk
    cases hlo : lookup k orig with
    | none =>
      have hnot : k ∉ keys.filter (fun x => (lookup x orig).isSome) := by
        simp [List.mem_filter, hlo]
      simp [hnot, hmo, hlo]
    | some v =>
      have hmem : k ∈ keys.filter (fun x => (lookup x orig).isSome) := by
        simp [List.mem_filter, hk, hlo]
      simp [hmem]
  · have hnot : k ∉ keys.filter (fun x => (lookup x orig).isSome) := by
      simp [List.mem_filter, hk]
    simp [hk, hnot]

/-! ## 3. Card State, Revision Invariant, and Operations -/

/-- Full persisted state of a single Canban card (Section 2.3). -/
structure CardState (Val : Type) where
  envelopeRev    : Nat
  stageId        : StageId
  rankKey        : RankKey
  archived       : Bool
  contentRev     : Nat
  title          : String
  cardType       : String
  titleRev       : Nat
  payload        : List (Key × Val)
  payloadKeyRevs : List (Key × Nat)
  deriving DecidableEq, Repr

/-- Revision monotonicity invariant maintained by every card in `canban.db`. -/
structure CardRevInvariant {Val : Type} (c : CardState Val) : Prop where
  envelopePos  : c.envelopeRev ≥ 1
  contentPos   : c.contentRev ≥ 1
  titleRevLe   : c.titleRev ≤ c.contentRev
  keyRevsLe    : ∀ k : Key, lookupRev k c.payloadKeyRevs ≤ c.contentRev

/-- Construct a freshly created card (Section 2.3: `envelopeRev = 1`, `contentRev = 1`,
    `titleRev = 1`, `payloadKeyRevs = {k: 1 for k in payload}`). -/
def createCard {Val : Type} (stageId : StageId) (rankKey : RankKey)
    (title cardType : String) (payload : List (Key × Val)) : CardState Val :=
  { envelopeRev    := 1
    stageId        := stageId
    rankKey        := rankKey
    archived       := false
    contentRev     := 1
    title          := title
    cardType       := cardType
    titleRev       := 1
    payload        := payload
    payloadKeyRevs := payload.map (fun p => (p.1, 1)) }

private theorem lookup_map_const_le {Val : Type} (k : Key) (payload : List (Key × Val)) :
    lookupRev k (payload.map (fun p => (p.1, 1))) ≤ 1 := by
  induction payload with
  | nil => simp [lookupRev, lookup]
  | cons p rest ih =>
    rcases p with ⟨pk, pv⟩
    simp only [List.map_cons, lookupRev, lookup]
    by_cases h : k = pk
    · simp [h]
    · simp [h]
      exact ih

theorem createCard_revInvariant {Val : Type} (stageId : StageId) (rankKey : RankKey)
    (title cardType : String) (payload : List (Key × Val)) :
    CardRevInvariant (createCard stageId rankKey title cardType payload) :=
  { envelopePos := Nat.le_refl 1
    contentPos  := Nat.le_refl 1
    titleRevLe  := Nat.le_refl 1
    keyRevsLe   := fun k => lookup_map_const_le k payload }

/-! ### 3.1 `moveCard` -/

inductive MoveError where
  | cardArchived
  | envelopeRevConflict (expected actual : Nat)
  | unknownStage (stageId : StageId)
  | transitionNotAllowed (fromStage toStage : StageId)
  | wipLimitExceeded (stageId : StageId)
  deriving DecidableEq, Repr

structure BoardRules where
  activeStages       : List StageId
  allowAnyTransition : Bool
  allowedTransitions : StageId → StageId → Bool
  wipAllows          : StageId → Bool

structure MoveRequest where
  expectedEnvelopeRev : Nat
  targetStageId       : StageId
  newRankKey          : RankKey
  positionUnchanged   : Bool
  deriving DecidableEq, Repr

/-- Exact `MoveCard` semantics (Section 2.3): checks `archived`, `expectedEnvelopeRev`,
    stage existence, no-op short-circuit, directed transition graph, and WIP limit.
    Never reads or modifies `contentRev`, `title`, `titleRev`, `payload`, or `payloadKeyRevs`. -/
def moveCard {Val : Type} (rules : BoardRules) (card : CardState Val) (req : MoveRequest) :
    Except MoveError (CardState Val) :=
  if card.archived then
    .error .cardArchived
  else if req.expectedEnvelopeRev != card.envelopeRev then
    .error (.envelopeRevConflict req.expectedEnvelopeRev card.envelopeRev)
  else if !(rules.activeStages.contains req.targetStageId) then
    .error (.unknownStage req.targetStageId)
  else if req.targetStageId == card.stageId &&
          (req.positionUnchanged || req.newRankKey == card.rankKey) then
    .ok card
  else if req.targetStageId != card.stageId &&
          !rules.allowAnyTransition &&
          !rules.allowedTransitions card.stageId req.targetStageId then
    .error (.transitionNotAllowed card.stageId req.targetStageId)
  else if req.targetStageId != card.stageId &&
          !rules.wipAllows req.targetStageId then
    .error (.wipLimitExceeded req.targetStageId)
  else
    .ok { card with
      stageId     := req.targetStageId
      rankKey     := req.newRankKey
      envelopeRev := card.envelopeRev + 1 }

/-! ### 3.2 `patchContent` (Top-Level JSON Key Merge with Tombstone Revisions) -/

inductive PatchError where
  | invalidPatchOverlap (keys : List Key)
  | invalidBaseRev (baseRev currentRev : Nat)
  | keyConflict (conflictingKeys : List Key)
  deriving DecidableEq, Repr

structure PatchRequest (Val : Type) where
  baseContentRev : Nat
  title          : Option String := none
  cardType       : Option String := none
  setKeys        : List (Key × Val) := []
  unsetKeys      : List Key := []
  deriving DecidableEq, Repr

/-- Well-formed patch request: unique keys in `setKeys` and disjoint `setKeys` / `unsetKeys`. -/
structure ValidPatch {Val : Type} (req : PatchRequest Val) : Prop where
  setKeysNodup : (req.setKeys.map Prod.fst).Nodup
  disjointSetUnset : ∀ k, k ∈ req.setKeys.map Prod.fst → k ∉ req.unsetKeys

def isTitleChanged {Val : Type} (card : CardState Val) (req : PatchRequest Val) : Bool :=
  match req.title with
  | some t => t != card.title
  | none => false

def isTypeChanged {Val : Type} (card : CardState Val) (req : PatchRequest Val) : Bool :=
  match req.cardType with
  | some ct => ct != card.cardType
  | none => false

def effectiveSetKeys {Val : Type} [DecidableEq Val]
    (card : CardState Val) (req : PatchRequest Val) : List (Key × Val) :=
  req.setKeys.filter (fun p => lookup p.1 card.payload != some p.2)

def effectiveUnsetKeys {Val : Type}
    (card : CardState Val) (req : PatchRequest Val) : List Key :=
  req.unsetKeys.filter (fun k => (lookup k card.payload).isSome)

def isNoopPatch {Val : Type} [DecidableEq Val]
    (card : CardState Val) (req : PatchRequest Val) : Bool :=
  !isTitleChanged card req &&
  !isTypeChanged card req &&
  (effectiveSetKeys card req).isEmpty &&
  (effectiveUnsetKeys card req).isEmpty

def patchOverlapKeys {Val : Type} (req : PatchRequest Val) : List Key :=
  req.unsetKeys.filter (fun k => (req.setKeys.map Prod.fst).contains k)

/-- Collect all fields/keys conflicting against `baseContentRev` (Section 2.3). -/
def collectConflicts {Val : Type} [DecidableEq Val]
    (card : CardState Val) (req : PatchRequest Val) : List Key :=
  let titleConflicts :=
    match req.title with
    | some t => if card.titleRev > req.baseContentRev && card.title != t then ["$title"] else []
    | none => []
  let setConflicts :=
    (req.setKeys.filter (fun p =>
      lookupRev p.1 card.payloadKeyRevs > req.baseContentRev &&
      lookup p.1 card.payload != some p.2)).map Prod.fst
  let unsetConflicts :=
    req.unsetKeys.filter (fun k =>
      lookupRev k card.payloadKeyRevs > req.baseContentRev &&
      (lookup k card.payload).isSome)
  titleConflicts ++ setConflicts ++ unsetConflicts

def applyEffectivePatch {Val : Type} [DecidableEq Val]
    (card : CardState Val) (req : PatchRequest Val) : CardState Val :=
  let newRev       := card.contentRev + 1
  let changedSet   := effectiveSetKeys card req
  let changedUnset := effectiveUnsetKeys card req
  let payload1     := applySets changedSet card.payload
  let newPayload   := applyUnsets changedUnset payload1
  let revs1        := applySetRevs changedSet newRev card.payloadKeyRevs
  let newKeyRevs   := applyUnsetRevs changedUnset newRev revs1
  { card with
    contentRev     := newRev
    title          := req.title.getD card.title
    cardType       := req.cardType.getD card.cardType
    titleRev       := if isTitleChanged card req then newRev else card.titleRev
    payload        := newPayload
    payloadKeyRevs := newKeyRevs }

/-- Exact `PatchContent` semantics (Section 2.3):
    1. Rejects overlapping `setKeys`/`unsetKeys`.
    2. Rejects `baseContentRev < 1` or `baseContentRev > card.contentRev`.
    3. Detects per-key conflicts using `titleRev` and `payloadKeyRevs` (including tombstones).
    4. Short-circuits no-op patches without bumping `contentRev`.
    5. Applies effective sets/unsets, records `newRev` in `payloadKeyRevs` (setting tombstones on delete),
       and never reads or alters envelope fields (`envelopeRev`, `stageId`, `rankKey`, `archived`). -/
def patchContent {Val : Type} [DecidableEq Val]
    (card : CardState Val) (req : PatchRequest Val) :
    Except PatchError (CardState Val) :=
  let overlap := patchOverlapKeys req
  if !overlap.isEmpty then
    .error (.invalidPatchOverlap overlap)
  else if req.baseContentRev < 1 || req.baseContentRev > card.contentRev then
    .error (.invalidBaseRev req.baseContentRev card.contentRev)
  else
    let conflicts := collectConflicts card req
    if !conflicts.isEmpty then
      .error (.keyConflict conflicts)
    else if isNoopPatch card req then
      .ok card
    else
      .ok (applyEffectivePatch card req)

/-! ### 3.3 `migrateStages` (Zero-Orphan Stage Migration) -/

inductive MigrateError where
  | orphanedStages (stageIds : List StageId)
  deriving DecidableEq, Repr

/-- Apply `renamedFrom` mapping (`(oldStageId, newStageId)`) to a single card. -/
def migrateCard {Val : Type} (renameMap : List (StageId × StageId))
    (card : CardState Val) : CardState Val :=
  match lookup card.stageId renameMap with
  | some newStage =>
    if newStage == card.stageId then card
    else { card with stageId := newStage, envelopeRev := card.envelopeRev + 1 }
  | none => card

/-- Exact Zero-Orphan stage migration (Section 2.1):
    1. Remap every card (active and archived) matching `renameMap`.
    2. Reject atomically if ANY card still has a `stageId` not in `activeStages`. -/
def migrateStages {Val : Type} (activeStages : List StageId)
    (renameMap : List (StageId × StageId)) (cards : List (CardState Val)) :
    Except MigrateError (List (CardState Val)) :=
  let migrated := cards.map (migrateCard renameMap)
  let orphans := (migrated.filter (fun c => !(activeStages.contains c.stageId))).map (·.stageId)
  if orphans.isEmpty then
    .ok migrated
  else
    .error (.orphanedStages orphans)

/-! ## 4. Main Correctness Theorems -/

section EnvelopeTheorems

variable {Val : Type}

/-- Theorem 1: `moveCard` leaves all content fields strictly unchanged. -/
theorem move_preserves_content (rules : BoardRules) (card card' : CardState Val)
    (req : MoveRequest) (hok : moveCard rules card req = .ok card') :
    card'.contentRev = card.contentRev ∧
    card'.title = card.title ∧
    card'.cardType = card.cardType ∧
    card'.titleRev = card.titleRev ∧
    card'.payload = card.payload ∧
    card'.payloadKeyRevs = card.payloadKeyRevs := by
  unfold moveCard at hok
  split at hok
  · cases hok
  · split at hok
    · cases hok
    · split at hok
      · cases hok
      · split at hok
        · cases hok; exact ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩
        · split at hok
          · cases hok
          · split at hok
            · cases hok
            · cases hok; exact ⟨rfl, rfl, rfl, rfl, rfl, rfl⟩

/-- `moveCard` preserves `CardRevInvariant`. -/
theorem move_preserves_revInvariant (rules : BoardRules) (card card' : CardState Val)
    (req : MoveRequest) (hinv : CardRevInvariant card)
    (hok : moveCard rules card req = .ok card') :
    CardRevInvariant card' := by
  have ⟨hcr, _, _, htr, _, hkr⟩ := move_preserves_content rules card card' req hok
  have henv : card'.envelopeRev ≥ 1 := by
    unfold moveCard at hok
    split at hok
    · cases hok
    · split at hok
      · cases hok
      · split at hok
        · cases hok
        · split at hok
          · cases hok; exact hinv.envelopePos
          · split at hok
            · cases hok
            · split at hok
              · cases hok
              · cases hok; dsimp only; have := hinv.envelopePos; omega
  exact {
    envelopePos := henv
    contentPos  := hcr ▸ hinv.contentPos
    titleRevLe  := hcr ▸ htr ▸ hinv.titleRevLe
    keyRevsLe   := fun k => hcr ▸ hkr ▸ hinv.keyRevsLe k
  }

/-- Theorem 3a: No-op `moveCard` returns the identical card without incrementing `envelopeRev`. -/
theorem noop_move_preserves_rev (rules : BoardRules) (card card' : CardState Val)
    (req : MoveRequest)
    (hsameStage : req.targetStageId = card.stageId)
    (hnoop : req.positionUnchanged = true ∨ req.newRankKey = card.rankKey)
    (hok : moveCard rules card req = .ok card') :
    card' = card ∧ card'.envelopeRev = card.envelopeRev := by
  unfold moveCard at hok
  split at hok
  · cases hok
  · split at hok
    · cases hok
    · split at hok
      · cases hok
      · have hcond : (req.targetStageId == card.stageId &&
                      (req.positionUnchanged || req.newRankKey == card.rankKey)) = true := by
          rcases hnoop with hpos | hrk
          · simp [hsameStage, hpos]
          · simp [hsameStage, hrk]
        simp only [hcond, ↓reduceIte, Except.ok.injEq] at hok
        subst hok
        exact ⟨rfl, rfl⟩

/-- Theorem 7 (Zero-Orphan Stage Migration):
    If `migrateStages activeStages renameMap cards = .ok cards'`, then:
    1. Exact card count conservation (`cards'.length = cards.length`),
    2. Zero orphans (`∀ c ∈ cards', c.stageId ∈ activeStages`). -/
theorem migrate_stages_zero_orphans
    (activeStages : List StageId) (renameMap : List (StageId × StageId))
    (cards cards' : List (CardState Val))
    (hok : migrateStages activeStages renameMap cards = .ok cards') :
    cards'.length = cards.length ∧ ∀ c ∈ cards', c.stageId ∈ activeStages := by
  unfold migrateStages at hok
  dsimp only at hok
  split at hok
  · rename_i hempty
    cases hok
    refine ⟨List.length_map .., ?_⟩
    intro c hc
    rw [List.isEmpty_iff, List.map_eq_nil_iff, List.filter_eq_nil_iff] at hempty
    have hnot := hempty c hc
    simpa using hnot
  · cases hok

/-- Bonus Theorem: `migrateStages` rejects atomically whenever any migrated card lands
    outside `activeStages`. -/
theorem migrate_stages_rejects_unmapped_orphan
    (activeStages : List StageId) (renameMap : List (StageId × StageId))
    (cards : List (CardState Val)) (c : CardState Val)
    (hmem : c ∈ cards) (horphan : (migrateCard renameMap c).stageId ∉ activeStages) :
    ∃ orphans, migrateStages activeStages renameMap cards = .error (.orphanedStages orphans) ∧
               (migrateCard renameMap c).stageId ∈ orphans := by
  unfold migrateStages
  dsimp only
  have hcmem : migrateCard renameMap c ∈ cards.map (migrateCard renameMap) :=
    List.mem_map_of_mem hmem
  have hinOrph : (migrateCard renameMap c).stageId ∈
      ((cards.map (migrateCard renameMap)).filter
        (fun x => !(activeStages.contains x.stageId))).map (·.stageId) := by
    rw [List.mem_map]
    refine ⟨migrateCard renameMap c, ?_, rfl⟩
    rw [List.mem_filter]
    exact ⟨hcmem, by simp [horphan]⟩
  have hne : (((cards.map (migrateCard renameMap)).filter
      (fun x => !(activeStages.contains x.stageId))).map (·.stageId)).isEmpty = false := by
    cases ho : (((cards.map (migrateCard renameMap)).filter
      (fun x => !(activeStages.contains x.stageId))).map (·.stageId)) with
    | nil => rw [ho] at hinOrph; cases hinOrph
    | cons _ _ => rfl
  simp only [hne, Bool.false_eq_true, ↓reduceIte]
  exact ⟨_, rfl, hinOrph⟩

/-- Bonus Theorem: `migrateCard` preserves all card content fields and `archived`/`rankKey`. -/
theorem migrateCard_preserves_content (renameMap : List (StageId × StageId))
    (c : CardState Val) :
    (migrateCard renameMap c).contentRev = c.contentRev ∧
    (migrateCard renameMap c).title = c.title ∧
    (migrateCard renameMap c).cardType = c.cardType ∧
    (migrateCard renameMap c).titleRev = c.titleRev ∧
    (migrateCard renameMap c).payload = c.payload ∧
    (migrateCard renameMap c).payloadKeyRevs = c.payloadKeyRevs ∧
    (migrateCard renameMap c).archived = c.archived ∧
    (migrateCard renameMap c).rankKey = c.rankKey := by
  unfold migrateCard
  cases lookup c.stageId renameMap with
  | none => exact ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩
  | some ns =>
    by_cases h : ns == c.stageId <;> simp [h]

end EnvelopeTheorems

section PatchTheorems

variable {Val : Type} [DecidableEq Val]

/-- Inversion lemma for any successful `patchContent`. -/
private theorem patchContent_ok_iff (card card' : CardState Val) (req : PatchRequest Val) :
    patchContent card req = .ok card' →
    (isNoopPatch card req = true ∧ card' = card) ∨
    (isNoopPatch card req = false ∧ card' = applyEffectivePatch card req) := by
  intro hok
  unfold patchContent at hok
  dsimp only at hok
  split at hok
  · cases hok
  · split at hok
    · cases hok
    · split at hok
      · cases hok
      · split at hok
        · rename_i hnoop
          cases hok
          exact Or.inl ⟨hnoop, rfl⟩
        · rename_i hnotnoop
          cases hok
          exact Or.inr ⟨Bool.eq_false_iff.mpr hnotnoop, rfl⟩

/-- Theorem 2: `patchContent` leaves all envelope fields strictly unchanged. -/
theorem patch_preserves_envelope (card card' : CardState Val) (req : PatchRequest Val)
    (hok : patchContent card req = .ok card') :
    card'.envelopeRev = card.envelopeRev ∧
    card'.stageId = card.stageId ∧
    card'.rankKey = card.rankKey ∧
    card'.archived = card.archived := by
  rcases patchContent_ok_iff card card' req hok with ⟨_, rfl⟩ | ⟨_, rfl⟩
  · exact ⟨rfl, rfl, rfl, rfl⟩
  · exact ⟨rfl, rfl, rfl, rfl⟩

/-- Theorem 3b: No-op `patchContent` returns the identical card without incrementing `contentRev`. -/
theorem noop_patch_preserves_rev (card card' : CardState Val) (req : PatchRequest Val)
    (htitle : ∀ t, req.title = some t → t = card.title)
    (htype  : ∀ ct, req.cardType = some ct → ct = card.cardType)
    (hset   : ∀ p ∈ req.setKeys, lookup p.1 card.payload = some p.2)
    (hunset : ∀ k ∈ req.unsetKeys, lookup k card.payload = none)
    (hok : patchContent card req = .ok card') :
    card' = card ∧ card'.contentRev = card.contentRev := by
  have hnoop : isNoopPatch card req = true := by
    unfold isNoopPatch isTitleChanged isTypeChanged effectiveSetKeys effectiveUnsetKeys
    have htc : (match req.title with | some t => t != card.title | none => false) = false := by
      cases ht : req.title with
      | none => rfl
      | some t => simp [htitle t ht]
    have htyc : (match req.cardType with | some ct => ct != card.cardType | none => false) = false := by
      cases hct : req.cardType with
      | none => rfl
      | some ct => simp [htype ct hct]
    have hcs : (req.setKeys.filter (fun p => lookup p.1 card.payload != some p.2)).isEmpty = true := by
      rw [List.isEmpty_iff, List.filter_eq_nil_iff]
      intro p hp
      simp [hset p hp]
    have hcu : (req.unsetKeys.filter (fun k => (lookup k card.payload).isSome)).isEmpty = true := by
      rw [List.isEmpty_iff, List.filter_eq_nil_iff]
      intro k hk
      simp [hunset k hk]
    simp [htc, htyc, hcs, hcu]
  rcases patchContent_ok_iff card card' req hok with ⟨_, rfl⟩ | ⟨hfalse, _⟩
  · exact ⟨rfl, rfl⟩
  · rw [hnoop] at hfalse; cases hfalse

/-- `patchContent` preserves `CardRevInvariant` and monotonically advances `contentRev`. -/
theorem patch_preserves_revInvariant (card card' : CardState Val) (req : PatchRequest Val)
    (hinv : CardRevInvariant card)
    (hok : patchContent card req = .ok card') :
    CardRevInvariant card' ∧ card.contentRev ≤ card'.contentRev := by
  rcases patchContent_ok_iff card card' req hok with ⟨_, rfl⟩ | ⟨_, rfl⟩
  · exact ⟨hinv, Nat.le_refl _⟩
  · refine ⟨{
      envelopePos := hinv.envelopePos
      contentPos  := by have := hinv.contentPos; dsimp only [applyEffectivePatch]; omega
      titleRevLe  := by
        dsimp only [applyEffectivePatch]
        split
        · omega
        · have := hinv.titleRevLe; omega
      keyRevsLe   := fun k => by
        dsimp only [applyEffectivePatch]
        rw [lookupRev_applyUnsetRevs, lookupRev_applySetRevs]
        split
        · omega
        · split
          · omega
          · have := hinv.keyRevsLe k; omega
    }, Nat.le_succ _⟩

omit [DecidableEq Val] in
private theorem overlap_empty_of_valid {req : PatchRequest Val} (hv : ValidPatch req) :
    (patchOverlapKeys req).isEmpty = true := by
  unfold patchOverlapKeys
  rw [List.isEmpty_iff, List.filter_eq_nil_iff]
  intro k hk hcont
  have hmem : k ∈ req.setKeys.map Prod.fst := List.contains_iff_mem.mp hcont
  exact hv.disjointSetUnset k hmem hk

/-- Exact payload lookup characterization after any successful `patchContent` (noop or non-noop). -/
theorem patchContent_lookup_payload (card card' : CardState Val) (req : PatchRequest Val)
    (hv : ValidPatch req) (hok : patchContent card req = .ok card') (k : Key) :
    lookup k card'.payload =
      if k ∈ req.unsetKeys then none
      else match lookup k req.setKeys with
           | some v => some v
           | none   => lookup k card.payload := by
  rcases patchContent_ok_iff card card' req hok with ⟨hnoop, rfl⟩ | ⟨_, rfl⟩
  · unfold isNoopPatch effectiveSetKeys effectiveUnsetKeys at hnoop
    simp only [Bool.and_eq_true, Bool.not_eq_true'] at hnoop
    rcases hnoop with ⟨⟨⟨_, _⟩, hcsEmpty⟩, hcuEmpty⟩
    rw [List.isEmpty_iff, List.filter_eq_nil_iff] at hcsEmpty hcuEmpty
    by_cases hu : k ∈ req.unsetKeys
    · simp only [hu, ↓reduceIte]
      have hnone := hcuEmpty k hu
      cases hl : lookup k card'.payload with
      | none => rfl
      | some v => simp [hl] at hnone
    · simp only [hu, ↓reduceIte]
      cases hlk : lookup k req.setKeys with
      | none => rfl
      | some v =>
        have hmem := mem_of_lookup_eq_some hlk
        have hsame := hcsEmpty (k, v) hmem
        simpa [bne_iff_ne] using hsame
  · dsimp only [applyEffectivePatch, effectiveSetKeys, effectiveUnsetKeys]
    have hsameOnUnset :
        ∀ x ∈ req.unsetKeys,
          lookup x (applySets (req.setKeys.filter (fun p => lookup p.1 card.payload != some p.2))
            card.payload) = lookup x card.payload := by
      intro x hx
      rw [lookup_applySets_filtered x req.setKeys card.payload hv.setKeysNodup]
      have hnot : x ∉ req.setKeys.map Prod.fst := fun hm => hv.disjointSetUnset x hm hx
      rw [lookup_none_of_not_mem_keys hnot]
    rw [lookup_applyUnsets_filtered k req.unsetKeys card.payload _ hsameOnUnset]
    by_cases hu : k ∈ req.unsetKeys
    · simp [hu]
    · simp only [hu, ↓reduceIte]
      exact lookup_applySets_filtered k req.setKeys card.payload hv.setKeysNodup

/-- Exact `title` and `cardType` after any successful `patchContent`. -/
theorem patchContent_title_cardType (card card' : CardState Val) (req : PatchRequest Val)
    (hok : patchContent card req = .ok card') :
    card'.title = req.title.getD card.title ∧
    card'.cardType = req.cardType.getD card.cardType := by
  rcases patchContent_ok_iff card card' req hok with ⟨hnoop, rfl⟩ | ⟨_, rfl⟩
  · unfold isNoopPatch isTitleChanged isTypeChanged at hnoop
    simp only [Bool.and_eq_true, Bool.not_eq_true'] at hnoop
    rcases hnoop with ⟨⟨⟨htc, htyc⟩, _⟩, _⟩
    constructor
    · cases ht : req.title with
      | none => rfl
      | some t =>
        simp only [ht, bne_eq_false_iff_eq] at htc
        simp [htc]
    · cases hct : req.cardType with
      | none => rfl
      | some ct =>
        simp only [hct, bne_eq_false_iff_eq] at htyc
        simp [htyc]
  · exact ⟨rfl, rfl⟩

/-- Any key untouched by `req` preserves its exact `payloadKeyRevs` entry. -/
theorem patchContent_untouched_keyRev (card card' : CardState Val) (req : PatchRequest Val)
    (hok : patchContent card req = .ok card') (k : Key)
    (hnotSet : k ∉ req.setKeys.map Prod.fst) (hnotUnset : k ∉ req.unsetKeys) :
    lookupRev k card'.payloadKeyRevs = lookupRev k card.payloadKeyRevs := by
  rcases patchContent_ok_iff card card' req hok with ⟨_, rfl⟩ | ⟨_, rfl⟩
  · rfl
  · dsimp only [applyEffectivePatch, effectiveSetKeys, effectiveUnsetKeys]
    rw [lookupRev_applyUnsetRevs, lookupRev_applySetRevs]
    have h1 : k ∉ req.unsetKeys.filter (fun x => (lookup x card.payload).isSome) := by
      simp [List.mem_filter, hnotUnset]
    have h2 : k ∉ (req.setKeys.filter (fun p => lookup p.1 card.payload != some p.2)).map Prod.fst := by
      intro hm
      rw [List.mem_map] at hm
      rcases hm with ⟨p, hp, hfst⟩
      rw [List.mem_filter] at hp
      exact hnotSet (hfst ▸ List.mem_map.mpr ⟨p, hp.1, rfl⟩)
    simp [h1, h2]

/-- If `req.title` is `none`, `titleRev` is strictly preserved. -/
theorem patchContent_titleRev_of_none (card card' : CardState Val) (req : PatchRequest Val)
    (hnone : req.title = none) (hok : patchContent card req = .ok card') :
    card'.titleRev = card.titleRev := by
  rcases patchContent_ok_iff card card' req hok with ⟨_, rfl⟩ | ⟨_, rfl⟩
  · rfl
  · simp [applyEffectivePatch, isTitleChanged, hnone]

private theorem collectConflicts_empty_when_clean
    (card : CardState Val) (req : PatchRequest Val)
    (htitleClean : ∀ t, req.title = some t → card.titleRev ≤ req.baseContentRev ∨ card.title = t)
    (hsetClean   : ∀ p ∈ req.setKeys, lookupRev p.1 card.payloadKeyRevs ≤ req.baseContentRev)
    (hunsetClean : ∀ k ∈ req.unsetKeys, lookupRev k card.payloadKeyRevs ≤ req.baseContentRev) :
    (collectConflicts card req).isEmpty = true := by
  unfold collectConflicts
  have h1 : (match req.title with
             | some t => if card.titleRev > req.baseContentRev && card.title != t then ["$title"] else []
             | none => []) = [] := by
    cases ht : req.title with
    | none => rfl
    | some t =>
      rcases htitleClean t ht with hle | heq
      · have hgt : (decide (card.titleRev > req.baseContentRev)) = false := by
          simp; omega
        simp [hgt]
      · simp [heq]
  have h2 : (req.setKeys.filter (fun p =>
              lookupRev p.1 card.payloadKeyRevs > req.baseContentRev &&
              lookup p.1 card.payload != some p.2)).map Prod.fst = [] := by
    rw [List.map_eq_nil_iff, List.filter_eq_nil_iff]
    intro p hp
    have hle := hsetClean p hp
    simp only [Bool.and_eq_true, decide_eq_true_eq, not_and]
    intro hgt
    omega
  have h3 : req.unsetKeys.filter (fun k =>
              lookupRev k card.payloadKeyRevs > req.baseContentRev &&
              (lookup k card.payload).isSome) = [] := by
    rw [List.filter_eq_nil_iff]
    intro k hk
    have hle := hunsetClean k hk
    simp only [Bool.and_eq_true, decide_eq_true_eq, not_and]
    intro hgt
    omega
  rw [h1, h2, h3]
  rfl

private theorem patchContent_succeeds_of_clean
    (card : CardState Val) (req : PatchRequest Val)
    (hv : ValidPatch req)
    (hbaseLo : req.baseContentRev ≥ 1)
    (hbaseHi : req.baseContentRev ≤ card.contentRev)
    (htitleClean : ∀ t, req.title = some t → card.titleRev ≤ req.baseContentRev ∨ card.title = t)
    (hsetClean   : ∀ p ∈ req.setKeys, lookupRev p.1 card.payloadKeyRevs ≤ req.baseContentRev)
    (hunsetClean : ∀ k ∈ req.unsetKeys, lookupRev k card.payloadKeyRevs ≤ req.baseContentRev) :
    ∃ card', patchContent card req = .ok card' := by
  unfold patchContent
  dsimp only
  have hov : (patchOverlapKeys req).isEmpty = true := overlap_empty_of_valid hv
  have hbase : (req.baseContentRev < 1 || req.baseContentRev > card.contentRev) = false := by
    simp only [Bool.or_eq_false_iff, decide_eq_false_iff_not]
    omega
  have hconf : (collectConflicts card req).isEmpty = true :=
    collectConflicts_empty_when_clean card req htitleClean hsetClean hunsetClean
  simp only [hov, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hbase, hconf]
  split
  · exact ⟨card, rfl⟩
  · exact ⟨applyEffectivePatch card req, rfl⟩

/-- All top-level payload keys touched by a `PatchRequest`. -/
def touchedKeys (req : PatchRequest Val) : List Key :=
  req.setKeys.map Prod.fst ++ req.unsetKeys

/-- Theorem 4 (Disjoint-Key Commutativity):
    If `p1` and `p2` share `baseContentRev = card.contentRev`, touch disjoint payload key sets,
    and do not set conflicting titles or card types, then applying `p1` then `p2` AND applying
    `p2` then `p1` BOTH succeed (`.ok`) and produce extensionally equal payloads, identical
    `title`, and identical `cardType`. -/
theorem disjoint_patches_commute
    (card : CardState Val) (p1 p2 : PatchRequest Val)
    (hinv : CardRevInvariant card)
    (hv1 : ValidPatch p1) (hv2 : ValidPatch p2)
    (hbase1 : p1.baseContentRev = card.contentRev)
    (hbase2 : p2.baseContentRev = card.contentRev)
    (hdisj : ∀ k, k ∈ touchedKeys p1 → k ∉ touchedKeys p2)
    (htitleCompat : p1.title = none ∨ p2.title = none ∨ p1.title = p2.title)
    (htypeCompat  : p1.cardType = none ∨ p2.cardType = none ∨ p1.cardType = p2.cardType) :
    ∃ c1 c12 c2 c21,
      patchContent card p1 = .ok c1 ∧
      patchContent c1 p2 = .ok c12 ∧
      patchContent card p2 = .ok c2 ∧
      patchContent c2 p1 = .ok c21 ∧
      (∀ k, lookup k c12.payload = lookup k c21.payload) ∧
      c12.title = c21.title ∧
      c12.cardType = c21.cardType := by
  have h1ok : ∃ c1, patchContent card p1 = .ok c1 :=
    patchContent_succeeds_of_clean card p1 hv1
      (hbase1 ▸ hinv.contentPos) (hbase1 ▸ Nat.le_refl _)
      (fun _ _ => Or.inl (hbase1 ▸ hinv.titleRevLe))
      (fun p _ => hbase1 ▸ hinv.keyRevsLe p.1)
      (fun k _ => hbase1 ▸ hinv.keyRevsLe k)
  rcases h1ok with ⟨c1, hc1⟩
  have ⟨_, hrev1⟩ := patch_preserves_revInvariant card c1 p1 hinv hc1
  have h2ok : ∃ c2, patchContent card p2 = .ok c2 :=
    patchContent_succeeds_of_clean card p2 hv2
      (hbase2 ▸ hinv.contentPos) (hbase2 ▸ Nat.le_refl _)
      (fun _ _ => Or.inl (hbase2 ▸ hinv.titleRevLe))
      (fun p _ => hbase2 ▸ hinv.keyRevsLe p.1)
      (fun k _ => hbase2 ▸ hinv.keyRevsLe k)
  rcases h2ok with ⟨c2, hc2⟩
  have ⟨_, hrev2⟩ := patch_preserves_revInvariant card c2 p2 hinv hc2
  have hnotInP1 : ∀ k, k ∈ touchedKeys p2 →
      k ∉ p1.setKeys.map Prod.fst ∧ k ∉ p1.unsetKeys := by
    intro k hk2
    have hnot : k ∉ touchedKeys p1 := fun hk1 => hdisj k hk1 hk2
    unfold touchedKeys at hnot
    simp only [List.mem_append, not_or] at hnot
    exact hnot
  have hnotInP2 : ∀ k, k ∈ touchedKeys p1 →
      k ∉ p2.setKeys.map Prod.fst ∧ k ∉ p2.unsetKeys := by
    intro k hk1
    have hnot := hdisj k hk1
    unfold touchedKeys at hnot
    simp only [List.mem_append, not_or] at hnot
    exact hnot
  have h12ok : ∃ c12, patchContent c1 p2 = .ok c12 := by
    refine patchContent_succeeds_of_clean c1 p2 hv2
      (hbase2 ▸ hinv.contentPos) (hbase2 ▸ hrev1) ?_ ?_ ?_
    · intro t ht2
      rcases htitleCompat with ht1 | ht2none | hteq
      · left
        rw [patchContent_titleRev_of_none card c1 p1 ht1 hc1, hbase2]
        exact hinv.titleRevLe
      · rw [ht2] at ht2none; cases ht2none
      · right
        have ⟨hc1t, _⟩ := patchContent_title_cardType card c1 p1 hc1
        rw [hc1t, hteq, ht2]
        rfl
    · intro p hp
      have hmem2 : p.1 ∈ touchedKeys p2 :=
        List.mem_append_left _ (List.mem_map.mpr ⟨p, hp, rfl⟩)
      have ⟨hns, hnu⟩ := hnotInP1 p.1 hmem2
      rw [patchContent_untouched_keyRev card c1 p1 hc1 p.1 hns hnu, hbase2]
      exact hinv.keyRevsLe p.1
    · intro k hk
      have hmem2 : k ∈ touchedKeys p2 := List.mem_append_right _ hk
      have ⟨hns, hnu⟩ := hnotInP1 k hmem2
      rw [patchContent_untouched_keyRev card c1 p1 hc1 k hns hnu, hbase2]
      exact hinv.keyRevsLe k
  rcases h12ok with ⟨c12, hc12⟩
  have h21ok : ∃ c21, patchContent c2 p1 = .ok c21 := by
    refine patchContent_succeeds_of_clean c2 p1 hv1
      (hbase1 ▸ hinv.contentPos) (hbase1 ▸ hrev2) ?_ ?_ ?_
    · intro t ht1
      rcases htitleCompat with ht1none | ht2 | hteq
      · rw [ht1] at ht1none; cases ht1none
      · left
        rw [patchContent_titleRev_of_none card c2 p2 ht2 hc2, hbase1]
        exact hinv.titleRevLe
      · right
        have ⟨hc2t, _⟩ := patchContent_title_cardType card c2 p2 hc2
        rw [hc2t, ← hteq, ht1]
        rfl
    · intro p hp
      have hmem1 : p.1 ∈ touchedKeys p1 :=
        List.mem_append_left _ (List.mem_map.mpr ⟨p, hp, rfl⟩)
      have ⟨hns, hnu⟩ := hnotInP2 p.1 hmem1
      rw [patchContent_untouched_keyRev card c2 p2 hc2 p.1 hns hnu, hbase1]
      exact hinv.keyRevsLe p.1
    · intro k hk
      have hmem1 : k ∈ touchedKeys p1 := List.mem_append_right _ hk
      have ⟨hns, hnu⟩ := hnotInP2 k hmem1
      rw [patchContent_untouched_keyRev card c2 p2 hc2 k hns hnu, hbase1]
      exact hinv.keyRevsLe k
  rcases h21ok with ⟨c21, hc21⟩
  refine ⟨c1, c12, c2, c21, hc1, hc12, hc2, hc21, ?_, ?_, ?_⟩
  · intro k
    rw [patchContent_lookup_payload c1 c12 p2 hv2 hc12 k,
        patchContent_lookup_payload card c1 p1 hv1 hc1 k,
        patchContent_lookup_payload c2 c21 p1 hv1 hc21 k,
        patchContent_lookup_payload card c2 p2 hv2 hc2 k]
    by_cases hu1 : k ∈ p1.unsetKeys
    · have ⟨hns2, hnu2⟩ := hnotInP2 k (List.mem_append_right _ hu1)
      have hlk2 : lookup k p2.setKeys = none := lookup_none_of_not_mem_keys hns2
      simp [hu1, hnu2, hlk2]
    · by_cases hu2 : k ∈ p2.unsetKeys
      · have ⟨hns1, _⟩ := hnotInP1 k (List.mem_append_right _ hu2)
        have hlk1 : lookup k p1.setKeys = none := lookup_none_of_not_mem_keys hns1
        simp [hu1, hu2, hlk1]
      · simp only [hu1, hu2, ↓reduceIte]
        cases hlk1 : lookup k p1.setKeys with
        | some v1 =>
          have hmem1 : k ∈ touchedKeys p1 :=
            List.mem_append_left _ (mem_keys_of_lookup_eq_some hlk1)
          have ⟨hns2, _⟩ := hnotInP2 k hmem1
          rw [lookup_none_of_not_mem_keys hns2]
        | none =>
          cases hlk2 : lookup k p2.setKeys with
          | some v2 => rfl
          | none => rfl
  · have ⟨ht1, _⟩ := patchContent_title_cardType card c1 p1 hc1
    have ⟨ht12, _⟩ := patchContent_title_cardType c1 c12 p2 hc12
    have ⟨ht2, _⟩ := patchContent_title_cardType card c2 p2 hc2
    have ⟨ht21, _⟩ := patchContent_title_cardType c2 c21 p1 hc21
    rw [ht12, ht1, ht21, ht2]
    rcases htitleCompat with h | h | h
    · simp [h]
    · simp [h]
    · cases hp1 : p1.title <;> simp [hp1] at h <;> simp [← h]
  · have ⟨_, hty1⟩ := patchContent_title_cardType card c1 p1 hc1
    have ⟨_, hty12⟩ := patchContent_title_cardType c1 c12 p2 hc12
    have ⟨_, hty2⟩ := patchContent_title_cardType card c2 p2 hc2
    have ⟨_, hty21⟩ := patchContent_title_cardType c2 c21 p1 hc21
    rw [hty12, hty1, hty21, hty2]
    rcases htypeCompat with h | h | h
    · simp [h]
    · simp [h]
    · cases hp1 : p1.cardType <;> simp [hp1] at h <;> simp [← h]

/-- Theorem 5 (Same-Key Conflict Rejection):
    If `p1` at `baseContentRev = card.contentRev` modifies key `k` to `v1` (actually changing
    `card.payload`), then `p1` succeeds with `c1.contentRev = card.contentRev + 1` and
    `lookupRev k c1.payloadKeyRevs = card.contentRev + 1`, and applying a concurrent stale `p2`
    at `baseContentRev = card.contentRev` setting `k` to `v2 ≠ v1` MUST return
    `.error (.keyConflict conflicts)` with `k ∈ conflicts`. -/
theorem same_key_conflict_rejected
    (card : CardState Val) (p1 p2 : PatchRequest Val)
    (k : Key) (v1 v2 : Val)
    (hinv : CardRevInvariant card)
    (hv1 : ValidPatch p1) (hv2 : ValidPatch p2)
    (hbase1 : p1.baseContentRev = card.contentRev)
    (hbase2 : p2.baseContentRev = card.contentRev)
    (hp1Set : (k, v1) ∈ p1.setKeys)
    (hchanged : lookup k card.payload ≠ some v1)
    (hp2Set : (k, v2) ∈ p2.setKeys)
    (hne : v2 ≠ v1) :
    ∃ c1 conflicts,
      patchContent card p1 = .ok c1 ∧
      c1.contentRev = card.contentRev + 1 ∧
      lookupRev k c1.payloadKeyRevs = card.contentRev + 1 ∧
      patchContent c1 p2 = .error (.keyConflict conflicts) ∧
      k ∈ conflicts := by
  have h1ok : ∃ c1, patchContent card p1 = .ok c1 :=
    patchContent_succeeds_of_clean card p1 hv1
      (hbase1 ▸ hinv.contentPos) (hbase1 ▸ Nat.le_refl _)
      (fun _ _ => Or.inl (hbase1 ▸ hinv.titleRevLe))
      (fun p _ => hbase1 ▸ hinv.keyRevsLe p.1)
      (fun x _ => hbase1 ▸ hinv.keyRevsLe x)
  rcases h1ok with ⟨c1, hc1⟩
  have hkNotUnset1 : k ∉ p1.unsetKeys :=
    hv1.disjointSetUnset k (List.mem_map.mpr ⟨(k, v1), hp1Set, rfl⟩)
  have hmemChanged : (k, v1) ∈ effectiveSetKeys card p1 := by
    unfold effectiveSetKeys
    rw [List.mem_filter]
    exact ⟨hp1Set, bne_iff_ne.mpr hchanged⟩
  have hcsNonEmpty : (effectiveSetKeys card p1).isEmpty = false := by
    cases hf : effectiveSetKeys card p1 with
    | nil => rw [hf] at hmemChanged; cases hmemChanged
    | cons _ _ => rfl
  have hnotNoop : isNoopPatch card p1 = false := by
    simp [isNoopPatch, hcsNonEmpty]
  have hc1Eq : c1 = applyEffectivePatch card p1 := by
    rcases patchContent_ok_iff card c1 p1 hc1 with ⟨hnoop, _⟩ | ⟨_, heq⟩
    · rw [hnotNoop] at hnoop; cases hnoop
    · exact heq
  have hc1Rev : c1.contentRev = card.contentRev + 1 := by
    rw [hc1Eq]; rfl
  have hc1KeyRev : lookupRev k c1.payloadKeyRevs = card.contentRev + 1 := by
    rw [hc1Eq]
    dsimp only [applyEffectivePatch]
    rw [lookupRev_applyUnsetRevs, lookupRev_applySetRevs]
    have hmemKey : k ∈ (effectiveSetKeys card p1).map Prod.fst :=
      List.mem_map.mpr ⟨(k, v1), hmemChanged, rfl⟩
    have hnotU : k ∉ effectiveUnsetKeys card p1 := by
      unfold effectiveUnsetKeys
      simp [List.mem_filter, hkNotUnset1]
    simp [hnotU, hmemKey]
  have hc1Lookup : lookup k c1.payload = some v1 := by
    rw [patchContent_lookup_payload card c1 p1 hv1 hc1 k]
    simp only [hkNotUnset1, ↓reduceIte]
    rw [lookup_eq_some_of_mem_nodup hv1.setKeysNodup hp1Set]
  have hkInConf : k ∈ collectConflicts c1 p2 := by
    unfold collectConflicts
    apply List.mem_append_left
    apply List.mem_append_right
    rw [List.mem_map]
    refine ⟨(k, v2), ?_, rfl⟩
    rw [List.mem_filter]
    refine ⟨hp2Set, ?_⟩
    simp only [Bool.and_eq_true, decide_eq_true_eq, bne_iff_ne]
    refine ⟨by omega, ?_⟩
    rw [hc1Lookup]
    intro h
    cases h
    exact hne rfl
  have hconfNonEmpty : (collectConflicts c1 p2).isEmpty = false := by
    cases hcf : collectConflicts c1 p2 with
    | nil => rw [hcf] at hkInConf; cases hkInConf
    | cons _ _ => rfl
  have hp2Err : patchContent c1 p2 = .error (.keyConflict (collectConflicts c1 p2)) := by
    unfold patchContent
    dsimp only
    have hov2 := overlap_empty_of_valid hv2
    have hbaseOk : (p2.baseContentRev < 1 || p2.baseContentRev > c1.contentRev) = false := by
      simp only [Bool.or_eq_false_iff, decide_eq_false_iff_not]
      have := hinv.contentPos
      omega
    simp only [hov2, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hbaseOk, hconfNonEmpty,
               Bool.not_false]
  exact ⟨c1, collectConflicts c1 p2, hc1, hc1Rev, hc1KeyRev, hp2Err, hkInConf⟩

/-- Theorem 6 (Tombstone Prevents Stale Resurrection):
    If `p1` at `baseContentRev = card.contentRev` deletes an existing key `k`, then `p1`
    succeeds with tombstone `lookupRev k c1.payloadKeyRevs = card.contentRev + 1`, and a
    concurrent stale `p2` at `baseContentRev = card.contentRev` setting `k` to ANY value `vNew`
    MUST return `.error (.keyConflict conflicts)` with `k ∈ conflicts`. -/
theorem tombstone_prevents_stale_resurrection
    (card : CardState Val) (p1 p2 : PatchRequest Val)
    (k : Key) (vOld vNew : Val)
    (hinv : CardRevInvariant card)
    (hv1 : ValidPatch p1) (hv2 : ValidPatch p2)
    (hbase1 : p1.baseContentRev = card.contentRev)
    (hbase2 : p2.baseContentRev = card.contentRev)
    (hexisted : lookup k card.payload = some vOld)
    (hp1Unset : k ∈ p1.unsetKeys)
    (hp2Set : (k, vNew) ∈ p2.setKeys) :
    ∃ c1 conflicts,
      patchContent card p1 = .ok c1 ∧
      c1.contentRev = card.contentRev + 1 ∧
      lookup k c1.payload = none ∧
      lookupRev k c1.payloadKeyRevs = card.contentRev + 1 ∧
      patchContent c1 p2 = .error (.keyConflict conflicts) ∧
      k ∈ conflicts := by
  have h1ok : ∃ c1, patchContent card p1 = .ok c1 :=
    patchContent_succeeds_of_clean card p1 hv1
      (hbase1 ▸ hinv.contentPos) (hbase1 ▸ Nat.le_refl _)
      (fun _ _ => Or.inl (hbase1 ▸ hinv.titleRevLe))
      (fun p _ => hbase1 ▸ hinv.keyRevsLe p.1)
      (fun x _ => hbase1 ▸ hinv.keyRevsLe x)
  rcases h1ok with ⟨c1, hc1⟩
  have hmemChanged : k ∈ effectiveUnsetKeys card p1 := by
    unfold effectiveUnsetKeys
    rw [List.mem_filter]
    simp [hp1Unset, hexisted]
  have hcuNonEmpty : (effectiveUnsetKeys card p1).isEmpty = false := by
    cases hf : effectiveUnsetKeys card p1 with
    | nil => rw [hf] at hmemChanged; cases hmemChanged
    | cons _ _ => rfl
  have hnotNoop : isNoopPatch card p1 = false := by
    simp [isNoopPatch, hcuNonEmpty]
  have hc1Eq : c1 = applyEffectivePatch card p1 := by
    rcases patchContent_ok_iff card c1 p1 hc1 with ⟨hnoop, _⟩ | ⟨_, heq⟩
    · rw [hnotNoop] at hnoop; cases hnoop
    · exact heq
  have hc1Rev : c1.contentRev = card.contentRev + 1 := by
    rw [hc1Eq]; rfl
  have hc1KeyRev : lookupRev k c1.payloadKeyRevs = card.contentRev + 1 := by
    rw [hc1Eq]
    dsimp only [applyEffectivePatch]
    rw [lookupRev_applyUnsetRevs]
    simp [hmemChanged]
  have hc1Lookup : lookup k c1.payload = none := by
    rw [patchContent_lookup_payload card c1 p1 hv1 hc1 k]
    simp [hp1Unset]
  have hkInConf : k ∈ collectConflicts c1 p2 := by
    unfold collectConflicts
    apply List.mem_append_left
    apply List.mem_append_right
    rw [List.mem_map]
    refine ⟨(k, vNew), ?_, rfl⟩
    rw [List.mem_filter]
    refine ⟨hp2Set, ?_⟩
    simp only [Bool.and_eq_true, decide_eq_true_eq, bne_iff_ne]
    refine ⟨by omega, ?_⟩
    rw [hc1Lookup]
    intro h
    cases h
  have hconfNonEmpty : (collectConflicts c1 p2).isEmpty = false := by
    cases hcf : collectConflicts c1 p2 with
    | nil => rw [hcf] at hkInConf; cases hkInConf
    | cons _ _ => rfl
  have hp2Err : patchContent c1 p2 = .error (.keyConflict (collectConflicts c1 p2)) := by
    unfold patchContent
    dsimp only
    have hov2 := overlap_empty_of_valid hv2
    have hbaseOk : (p2.baseContentRev < 1 || p2.baseContentRev > c1.contentRev) = false := by
      simp only [Bool.or_eq_false_iff, decide_eq_false_iff_not]
      have := hinv.contentPos
      omega
    simp only [hov2, Bool.not_true, Bool.false_eq_true, ↓reduceIte, hbaseOk, hconfNonEmpty,
               Bool.not_false]
  exact ⟨c1, collectConflicts c1 p2, hc1, hc1Rev, hc1Lookup, hc1KeyRev, hp2Err, hkInConf⟩

end PatchTheorems

end CanbanKernel
