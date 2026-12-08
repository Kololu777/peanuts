/-
  CanbanRank.lean — Mechanically verified Lexicographic Fractional Indexing
  and Multi-Stage Board Ordering / Conservation for `peanuts canban`.

  Standalone Lean 4.35.0 specification (zero external dependencies, zero `sorry`,
  zero `axiom`).
-/

namespace CanbanRank

/-! ## 1. Valid Rank Keys (Parameterized Base `B ≥ 2`, with Base-62 Specialization) -/

/-- A valid base-`B` fractional rank key:
    1. Non-empty list of digits,
    2. Every digit is strictly less than `B`,
    3. No trailing zero digit (`last ≠ 0`). -/
structure ValidKey (B : Nat) (k : List Nat) : Prop where
  nonEmpty : k ≠ []
  digitsBound : ∀ d ∈ k, d < B
  noTrailingZero : k.getLast nonEmpty ≠ 0

theorem ValidKey.singleton {B d : Nat} (hd0 : 0 < d) (hdB : d < B) :
    ValidKey B [d] :=
  { nonEmpty := List.cons_ne_nil d []
    digitsBound := by
      intro x hx
      simp only [List.mem_singleton] at hx
      subst hx
      exact hdB
    noTrailingZero := by
      simp only [List.getLast_singleton]
      exact Nat.ne_of_gt hd0 }

theorem ValidKey.cons {B d : Nat} {ds : List Nat} (hd : d < B) (hds : ValidKey B ds) :
    ValidKey B (d :: ds) :=
  { nonEmpty := List.cons_ne_nil d ds
    digitsBound := by
      intro x hx
      simp only [List.mem_cons] at hx
      rcases hx with rfl | hx
      · exact hd
      · exact hds.digitsBound x hx
    noTrailingZero := by
      rw [List.getLast_cons hds.nonEmpty]
      exact hds.noTrailingZero }

theorem ValidKey.tail {B d : Nat} {ds : List Nat}
    (h : ValidKey B (d :: ds)) (hne : ds ≠ []) :
    ValidKey B ds :=
  { nonEmpty := hne
    digitsBound := fun x hx => h.digitsBound x (List.mem_cons_of_mem d hx)
    noTrailingZero := by
      have hlast := h.noTrailingZero
      rw [List.getLast_cons hne] at hlast
      exact hlast }

theorem ValidKey.head_lt {B d : Nat} {ds : List Nat} (h : ValidKey B (d :: ds)) : d < B :=
  h.digitsBound d (List.mem_cons_self ..)

theorem ValidKey.tail_ne_nil_of_head_zero {B : Nat} {ds : List Nat}
    (h : ValidKey B (0 :: ds)) : ds ≠ [] := by
  intro hnil
  subst hnil
  exact h.noTrailingZero rfl

/-! ## 2. Strict Lexicographic Order and Equivalence with `List.lt` -/

/-- Strict lexicographic order on lists of digits (identical to ASCII string `<`
    when digits map monotonically to sorted ASCII characters). -/
inductive LexLt : List Nat → List Nat → Prop where
  | nil_cons (b : Nat) (bs : List Nat) : LexLt [] (b :: bs)
  | head_lt {a b : Nat} (as bs : List Nat) (h : a < b) : LexLt (a :: as) (b :: bs)
  | tail_lt (a : Nat) {as bs : List Nat} (h : LexLt as bs) : LexLt (a :: as) (a :: bs)

theorem lexLt_iff_list_lt (a b : List Nat) : LexLt a b ↔ a < b := by
  constructor
  · intro h
    induction h with
    | nil_cons b bs => exact List.Lex.nil
    | head_lt _ _ hab => exact List.Lex.rel hab
    | tail_lt _ _ ih => exact List.Lex.cons ih
  · intro h
    induction h with
    | nil => exact LexLt.nil_cons _ _
    | rel hab => exact LexLt.head_lt _ _ hab
    | cons _ ih => exact LexLt.tail_lt _ ih

theorem lexLt_irrefl (a : List Nat) : ¬ LexLt a a := by
  induction a with
  | nil => intro h; cases h
  | cons x xs ih =>
    intro h
    cases h with
    | head_lt _ _ hlt => exact Nat.lt_irrefl x hlt
    | tail_lt _ htail => exact ih htail

theorem lexLt_trans {a b c : List Nat} (hab : LexLt a b) (hbc : LexLt b c) : LexLt a c := by
  induction hab generalizing c with
  | nil_cons _ _ =>
    cases hbc with
    | head_lt _ _ _ => exact LexLt.nil_cons _ _
    | tail_lt _ _ => exact LexLt.nil_cons _ _
  | head_lt _ _ hlt =>
    cases hbc with
    | head_lt _ _ hlt2 => exact LexLt.head_lt _ _ (Nat.lt_trans hlt hlt2)
    | tail_lt _ _ => exact LexLt.head_lt _ _ hlt
  | tail_lt x _ ih =>
    cases hbc with
    | head_lt _ _ hlt2 => exact LexLt.head_lt _ _ hlt2
    | tail_lt _ htail => exact LexLt.tail_lt x (ih htail)

theorem not_lexLt_nil (a : List Nat) : ¬ LexLt a [] := by
  intro h
  cases h

theorem lexLt_nil_of_ne_nil {b : List Nat} (hne : b ≠ []) : LexLt [] b := by
  cases b with
  | nil => exact absurd rfl hne
  | cons x xs => exact LexLt.nil_cons x xs

/-- Any strictly monotone digit-to-codepoint encoding preserves `List.Lex (· < ·)`.
    Applied to the Base-62 ASCII alphabet `"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"`,
    this lifts `LexLt` directly to standard byte/codepoint string comparison. -/
theorem lexLt_map_monotone {f : Nat → Nat}
    (hmono : ∀ x y, x < y → f x < f y) {a b : List Nat} (h : LexLt a b) :
    List.Lex (· < ·) (a.map f) (b.map f) := by
  induction h with
  | nil_cons x xs => exact List.Lex.nil
  | head_lt _ _ hlt => exact List.Lex.rel (hmono _ _ hlt)
  | tail_lt _ _ ih => exact List.Lex.cons ih

/-- Exact ASCII codepoint encoding for Base-62 (`0-9`, `A-Z`, `a-z`). -/
def base62AsciiCode (d : Nat) : Nat :=
  if d < 10 then 48 + d
  else if d < 36 then 65 + (d - 10)
  else 97 + (d - 36)

theorem base62AsciiCode_strictMono {x y : Nat} (hxy : x < y) :
    base62AsciiCode x < base62AsciiCode y := by
  by_cases hx1 : x < 10 <;> by_cases hx2 : x < 36 <;>
    by_cases hy1 : y < 10 <;> by_cases hy2 : y < 36 <;>
    simp [base62AsciiCode, hx1, hx2, hy1, hy2] <;> omega

theorem lexLt_implies_base62_ascii_lt {a b : List Nat} (h : LexLt a b) :
    List.Lex (· < ·) (a.map base62AsciiCode) (b.map base62AsciiCode) :=
  lexLt_map_monotone (fun _ _ hxy => base62AsciiCode_strictMono hxy) h

/-! ## 3. Exact 3-Branch `between` Algorithm (Section 2.2) -/

/-- Termination measure for `betweenCore`: `lo.length + hiLen`. -/
def betweenMeasure (lo : List Nat) (hi : Option (List Nat)) : Nat :=
  lo.length + match hi with | none => 0 | some hs => hs.length

/-- Recursive implementation of the exact 3-branch fractional midpoint algorithm:
    - `loDigit` = head of `lo` (or `0` if empty),
    - `hiDigit` = head of `hi` (or `B` if `none` or `some []`),
    - `diff = hiDigit - loDigit`:
      - Branch 1 (`diff = 0`): emit `loDigit`, advance both `lo` and `hi`,
      - Branch 2 (`diff = 1`): emit `loDigit`, advance `lo`, relax upper bound to `none`,
      - Branch 3 (`diff ≥ 2`): emit `(loDigit + hiDigit) / 2` and stop. -/
def betweenCore (B : Nat) (hB : B ≥ 2) (lo : List Nat) (hi : Option (List Nat)) : List Nat :=
  match hi with
  | none =>
    match lo with
    | [] => [B / 2]
    | d :: ds =>
      let diff := B - d
      if diff ≥ 2 then
        [(d + B) / 2]
      else
        d :: betweenCore B hB ds none
  | some [] =>
    match lo with
    | [] => [B / 2]
    | d :: ds =>
      let diff := B - d
      if diff ≥ 2 then
        [(d + B) / 2]
      else
        d :: betweenCore B hB ds none
  | some (h :: hs) =>
    let loDigit := match lo with | [] => 0 | d :: _ => d
    let loTail  := lo.tail
    let diff    := h - loDigit
    if diff = 0 then
      loDigit :: betweenCore B hB loTail (some hs)
    else if diff = 1 then
      loDigit :: betweenCore B hB loTail none
    else
      [(loDigit + h) / 2]
termination_by betweenMeasure lo hi
decreasing_by
  all_goals
    simp only [betweenMeasure, List.length_cons, List.length_nil, List.length_tail]
    omega

/-- Top-level `between` matching `between(lo: str | None, hi: str | None) -> str`. -/
def between (B : Nat) (hB : B ≥ 2) (lo hi : Option (List Nat)) : List Nat :=
  betweenCore B hB (lo.getD []) hi

/-! ### Sanity Checks Matching Section 2.2 Examples (`B = 62`) -/

example : between 62 (by decide) none none = [31] := by
  simp [between, betweenCore]
example : between 62 (by decide) none (some [1]) = [0, 31] := by
  simp [between, betweenCore]
example : between 62 (by decide) (some [0, 31]) (some [1]) = [0, 46] := by
  simp [between, betweenCore]
example : between 62 (by decide) (some [31]) (some [32]) = [31, 31] := by
  simp [between, betweenCore]

/-! ## 4. Main Fractional Indexing Theorems -/

private theorem betweenCore_none_spec (B : Nat) (hB : B ≥ 2) (lo : List Nat)
    (hlo : ∀ d ∈ lo, d < B) :
    ValidKey B (betweenCore B hB lo none) ∧ LexLt lo (betweenCore B hB lo none) := by
  induction lo with
  | nil =>
    rw [betweenCore]
    refine ⟨ValidKey.singleton (by omega) (by omega), LexLt.nil_cons _ _⟩
  | cons d ds ih =>
    have hd : d < B := hlo d (List.mem_cons_self ..)
    have hds : ∀ x ∈ ds, x < B := fun x hx => hlo x (List.mem_cons_of_mem d hx)
    rw [betweenCore]
    split
    · rename_i hdiff
      refine ⟨ValidKey.singleton (by omega) (by omega), LexLt.head_lt _ _ (by omega)⟩
    · have ⟨hval, hlt⟩ := ih hds
      exact ⟨ValidKey.cons hd hval, LexLt.tail_lt d hlt⟩

private theorem betweenCore_some_spec (B : Nat) (hB : B ≥ 2) (hi : List Nat) :
    ∀ lo : List Nat,
      (∀ d ∈ lo, d < B) →
      ValidKey B hi →
      LexLt lo hi →
      ValidKey B (betweenCore B hB lo (some hi)) ∧
      LexLt lo (betweenCore B hB lo (some hi)) ∧
      LexLt (betweenCore B hB lo (some hi)) hi := by
  induction hi with
  | nil =>
    intro _ _ hhi _
    exact absurd rfl hhi.nonEmpty
  | cons h hs ih =>
    intro lo hlo hhi hlt
    have hh : h < B := hhi.head_lt
    cases lo with
    | nil =>
      rw [betweenCore]
      by_cases h0 : h - 0 = 0
      · have hh0 : h = 0 := by omega
        subst hh0
        simp only [Nat.sub_zero, ↓reduceIte]
        have hsne : hs ≠ [] := hhi.tail_ne_nil_of_head_zero
        have hhsValid : ValidKey B hs := hhi.tail hsne
        have hhsLt : LexLt [] hs := lexLt_nil_of_ne_nil hsne
        have ⟨hval, _, hltHi⟩ := ih [] (by simp) hhsValid hhsLt
        exact ⟨ValidKey.cons (by omega) hval, LexLt.nil_cons _ _, LexLt.tail_lt 0 hltHi⟩
      · by_cases h1 : h - 0 = 1
        · have hh1 : h = 1 := by omega
          subst hh1
          simp only [Nat.sub_zero, show (1 : Nat) ≠ 0 by decide, ↓reduceIte]
          have ⟨hval, _⟩ := betweenCore_none_spec B hB [] (by simp)
          exact ⟨ValidKey.cons (by omega) hval,
                 LexLt.nil_cons _ _,
                 LexLt.head_lt _ _ (by omega)⟩
        · simp only [h0, h1, ↓reduceIte]
          have hge2 : h ≥ 2 := by omega
          exact ⟨ValidKey.singleton (by omega) (by omega),
                 LexLt.nil_cons _ _,
                 LexLt.head_lt _ _ (by omega)⟩
    | cons d ds =>
      have hd : d < B := hlo d (List.mem_cons_self ..)
      have hds : ∀ x ∈ ds, x < B := fun x hx => hlo x (List.mem_cons_of_mem d hx)
      rw [betweenCore]
      cases hlt with
      | head_lt _ _ hdh =>
        have hdiff0 : h - d ≠ 0 := by omega
        by_cases hdiff1 : h - d = 1
        · simp only [hdiff1, ↓reduceIte]
          have ⟨hval, hltLo⟩ := betweenCore_none_spec B hB ds hds
          exact ⟨ValidKey.cons hd hval,
                 LexLt.tail_lt d hltLo,
                 LexLt.head_lt _ _ hdh⟩
        · simp only [hdiff0, hdiff1, ↓reduceIte]
          have hge2 : h - d ≥ 2 := by omega
          exact ⟨ValidKey.singleton (by omega) (by omega),
                 LexLt.head_lt _ _ (by omega),
                 LexLt.head_lt _ _ (by omega)⟩
      | tail_lt _ hltTail =>
        simp only [Nat.sub_self, ↓reduceIte]
        have hsne : hs ≠ [] := by
          intro hnil
          subst hnil
          exact not_lexLt_nil ds hltTail
        have hhsValid : ValidKey B hs := hhi.tail hsne
        have ⟨hval, hltLo, hltHi⟩ := ih ds hds hhsValid hltTail
        exact ⟨ValidKey.cons hd hval,
               LexLt.tail_lt h hltLo,
               LexLt.tail_lt h hltHi⟩

/-- Theorem 1: `between none none` always produces a valid rank key. -/
theorem between_none_none_valid (B : Nat) (hB : B ≥ 2) :
    ValidKey B (between B hB none none) :=
  (betweenCore_none_spec B hB [] (by simp)).1

/-- Theorem 2: `between none (some hi)` produces a valid key strictly less than `hi`. -/
theorem between_none_some_spec (B : Nat) (hB : B ≥ 2) {hi : List Nat}
    (hhi : ValidKey B hi) :
    ValidKey B (between B hB none (some hi)) ∧
    LexLt (between B hB none (some hi)) hi := by
  have ⟨hval, _, hltHi⟩ :=
    betweenCore_some_spec B hB hi [] (by simp) hhi (lexLt_nil_of_ne_nil hhi.nonEmpty)
  exact ⟨hval, hltHi⟩

/-- Theorem 3: `between (some lo) none` produces a valid key strictly greater than `lo`. -/
theorem between_some_none_spec (B : Nat) (hB : B ≥ 2) {lo : List Nat}
    (hlo : ValidKey B lo) :
    ValidKey B (between B hB (some lo) none) ∧
    LexLt lo (between B hB (some lo) none) :=
  betweenCore_none_spec B hB lo hlo.digitsBound

/-- Theorem 4: `between (some lo) (some hi)` produces a valid key strictly between `lo` and `hi`. -/
theorem between_some_some_spec (B : Nat) (hB : B ≥ 2) {lo hi : List Nat}
    (hlo : ValidKey B lo) (hhi : ValidKey B hi) (hlt : LexLt lo hi) :
    ValidKey B (between B hB (some lo) (some hi)) ∧
    LexLt lo (between B hB (some lo) (some hi)) ∧
    LexLt (between B hB (some lo) (some hi)) hi :=
  betweenCore_some_spec B hB hi lo hlo.digitsBound hhi hlt

/-- Concrete Base-62 specialization (`B = 62`) combining validity, `List.lt`, and ASCII `<`. -/
def between62 (lo hi : Option (List Nat)) : List Nat :=
  between 62 (by decide) lo hi

theorem between62_some_some_spec {lo hi : List Nat}
    (hlo : ValidKey 62 lo) (hhi : ValidKey 62 hi) (hlt : lo < hi) :
    ValidKey 62 (between62 (some lo) (some hi)) ∧
    lo < between62 (some lo) (some hi) ∧
    between62 (some lo) (some hi) < hi ∧
    List.Lex (· < ·) (lo.map base62AsciiCode) ((between62 (some lo) (some hi)).map base62AsciiCode) ∧
    List.Lex (· < ·) ((between62 (some lo) (some hi)).map base62AsciiCode) (hi.map base62AsciiCode) := by
  have hlex : LexLt lo hi := (lexLt_iff_list_lt lo hi).2 hlt
  have ⟨hval, h1, h2⟩ := between_some_some_spec 62 (by decide) hlo hhi hlex
  refine ⟨hval, (lexLt_iff_list_lt _ _).1 h1, (lexLt_iff_list_lt _ _).1 h2,
          lexLt_implies_base62_ascii_lt h1, lexLt_implies_base62_ascii_lt h2⟩

/-! ## 5. Lane Placement, Sibling Order Preservation, and Multi-Stage Board Bijection -/

section BoardOrdering

variable {S C : Type} [DecidableEq S] [DecidableEq C]

/-- Insert card `id` immediately before `anchor`, or append at tail if `anchor` is `none`/missing. -/
def insertBefore (id : C) (anchor : Option C) : List C → List C
  | [] => [id]
  | x :: xs => if some x = anchor then id :: x :: xs else x :: insertBefore id anchor xs

/-- Place card `id` in a single lane before `anchor` (self-anchor is a no-op). -/
def placeInLane (id : C) (anchor : Option C) (lane : List C) : List C :=
  if some id = anchor then lane else insertBefore id anchor (lane.filter (· != id))

private theorem filter_insertBefore (id : C) (anchor : Option C) (lane : List C) :
    (insertBefore id anchor lane).filter (· != id) = lane.filter (· != id) := by
  induction lane with
  | nil => simp [insertBefore]
  | cons x xs ih =>
    by_cases h : some x = anchor
    · simp [insertBefore, h, List.filter_cons]
    · simp [insertBefore, h, List.filter_cons, ih]

/-- Sibling order preservation within a single lane of arbitrary length `N`. -/
theorem sibling_order_preserved (id : C) (anchor : Option C) (lane : List C) :
    (placeInLane id anchor lane).filter (· != id) = lane.filter (· != id) := by
  unfold placeInLane
  split
  · rfl
  · rw [filter_insertBefore, List.filter_filter]
    congr 1
    funext x
    cases (x != id) <;> rfl

/-- Multi-stage board mapping each stage ID to its ordered list of cards. -/
abbrev Board (S C : Type) := S → List C

/-- Move card `id` from `src` to `dst` at `anchor` across a multi-stage board. -/
def moveBoard (b : Board S C) (id : C) (src dst : S) (anchor : Option C) : Board S C :=
  fun s =>
    if src = dst then
      if s = dst then placeInLane id anchor (b s) else b s
    else
      if s = dst then placeInLane id anchor (b s)
      else if s = src then (b s).filter (· != id)
      else b s

/-- Relative order of all cards other than `id` is preserved in EVERY stage on the board. -/
theorem move_board_sibling_order_preserved (b : Board S C) (id : C) (src dst : S)
    (anchor : Option C) (s : S) :
    (moveBoard b id src dst anchor s).filter (· != id) = (b s).filter (· != id) := by
  unfold moveBoard
  split
  · split
    · exact sibling_order_preserved id anchor (b s)
    · rfl
  · split
    · exact sibling_order_preserved id anchor (b s)
    · split
      · rw [List.filter_filter]
        congr 1
        funext x
        cases (x != id) <;> rfl
      · rfl

private theorem count_insertBefore (id c : C) (anchor : Option C) (lane : List C) :
    (insertBefore id anchor lane).count c = lane.count c + (if id = c then 1 else 0) := by
  induction lane with
  | nil =>
    simp only [insertBefore, List.count_cons, List.count_nil, Nat.zero_add]
    by_cases h : id = c <;> simp [h]
  | cons x xs ih =>
    by_cases h : some x = anchor
    · simp only [insertBefore, h, ↓reduceIte, List.count_cons]
      by_cases hic : id = c <;> by_cases hxc : x = c <;> simp [hic, hxc] <;> omega
    · simp only [insertBefore, h, ↓reduceIte, List.count_cons, ih]
      by_cases hic : id = c <;> by_cases hxc : x = c <;> simp [hic, hxc] <;> omega

private theorem count_filter_ne (id c : C) (lane : List C) :
    (lane.filter (· != id)).count c = if c = id then 0 else lane.count c := by
  induction lane with
  | nil => simp
  | cons x xs ih =>
    by_cases hxi : x = id
    · subst hxi
      simp only [List.filter_cons, bne_self_eq_false, Bool.false_eq_true, ↓reduceIte, ih,
                 List.count_cons]
      by_cases hci : c = x
      · subst hci; simp
      · have hxc : (x == c) = false := beq_false_of_ne (Ne.symm hci)
        simp [hci, hxc]
    · have hbne : (x != id) = true := bne_iff_ne.mpr hxi
      simp only [List.filter_cons, hbne, ↓reduceIte, List.count_cons, ih]
      by_cases hci : c = id
      · subst hci
        have hxc : (x == c) = false := beq_false_of_ne hxi
        simp [hxc]
      · simp [hci]

private theorem count_placeInLane_present (id c : C) (anchor : Option C) (lane : List C)
    (hcount : lane.count id = 1) :
    (placeInLane id anchor lane).count c = lane.count c := by
  unfold placeInLane
  split
  · rfl
  · rw [count_insertBefore, count_filter_ne]
    by_cases h : c = id
    · subst h; simp [hcount]
    · have hne : id ≠ c := Ne.symm h
      simp [h, hne]

private theorem count_placeInLane_absent (id c : C) (anchor : Option C) (lane : List C)
    (hcount : lane.count id = 0) :
    (placeInLane id anchor lane).count c =
      if c = id then
        if some id = anchor then 0 else 1
      else
        lane.count c := by
  unfold placeInLane
  split
  · by_cases h : c = id
    · subst h; simp [hcount]
    · simp [h]
  · rw [count_insertBefore, count_filter_ne]
    by_cases h : c = id
    · subst h; simp
    · have hne : id ≠ c := Ne.symm h
      simp [h, hne]

omit [DecidableEq S] in
private theorem count_flatMap (l : List S) (f : S → List C) (c : C) :
    (l.flatMap f).count c = (l.map (fun s => (f s).count c)).sum := by
  induction l with
  | nil => simp
  | cons x xs ih => simp [List.flatMap_cons, List.count_append, ih]

private theorem sum_map_update_one {α : Type} [DecidableEq α] (l : List α)
    (hnodup : l.Nodup) (f g : α → Nat) (a : α) (ha : a ∈ l)
    (hother : ∀ x ∈ l, x ≠ a → g x = f x) :
    (l.map g).sum + f a = (l.map f).sum + g a := by
  induction l with
  | nil => cases ha
  | cons x xs ih =>
    rw [List.nodup_cons] at hnodup
    rcases hnodup with ⟨hxnotin, hxsNodup⟩
    simp only [List.mem_cons] at ha
    rcases ha with rfl | hmem
    · have heq : xs.map g = xs.map f := List.map_congr_left fun y hy =>
        hother y (List.mem_cons_of_mem a hy) (fun h => hxnotin (h ▸ hy))
      simp [heq]; omega
    · have hxa : x ≠ a := fun h => hxnotin (h ▸ hmem)
      have hgx : g x = f x := hother x (List.mem_cons_self ..) hxa
      have ih' := ih hxsNodup hmem (fun y hy hya => hother y (List.mem_cons_of_mem x hy) hya)
      simp only [List.map_cons, List.sum_cons, hgx]
      omega

private theorem sum_map_update_two {α : Type} [DecidableEq α] (l : List α)
    (hnodup : l.Nodup) (f g : α → Nat) (a b : α) (hab : a ≠ b) (ha : a ∈ l) (hb : b ∈ l)
    (hother : ∀ x ∈ l, x ≠ a → x ≠ b → g x = f x) :
    (l.map g).sum + f a + f b = (l.map f).sum + g a + g b := by
  let h : α → Nat := fun x => if x = a then g a else f x
  have h1 : (l.map h).sum + f a = (l.map f).sum + g a := by
    have := sum_map_update_one l hnodup f h a ha (fun x _ hxa => by simp [h, hxa])
    simpa [h] using this
  have h2 : (l.map g).sum + h b = (l.map h).sum + g b := by
    refine sum_map_update_one l hnodup h g b hb (fun x hx hxb => ?_)
    by_cases hxa : x = a
    · subst hxa; simp [h]
    · simp [h, hxa, hother x hx hxa hxb]
  have hhb : h b = f b := by simp [h, Ne.symm hab]
  omega

/-- Multi-stage board card conservation (exact permutation / bijection):
    Moving a card `id` that occurs once in `src` and nowhere else across a board
    of distinct stages `stages` (with `src, dst ∈ stages` and non-self anchor when `src ≠ dst`)
    produces an exact permutation of all cards on the board. -/
theorem move_board_bijection
    (stages : List S) (hnodup : stages.Nodup)
    (b : Board S C) (id : C) (src dst : S) (anchor : Option C)
    (hsrc : src ∈ stages) (hdst : dst ∈ stages)
    (hsrcCount : (b src).count id = 1)
    (hotherZero : ∀ s ∈ stages, s ≠ src → (b s).count id = 0)
    (hanchor : src ≠ dst → anchor ≠ some id) :
    (stages.flatMap (moveBoard b id src dst anchor)).Perm (stages.flatMap b) := by
  rw [List.perm_iff_count]
  intro c
  rw [count_flatMap, count_flatMap]
  by_cases hsd : src = dst
  · subst hsd
    have hEq : stages.map (fun s => (moveBoard b id src src anchor s).count c) =
               stages.map (fun s => (b s).count c) := by
      refine List.map_congr_left fun s _ => ?_
      unfold moveBoard
      by_cases hs : s = src
      · subst hs
        simp only [↓reduceIte]
        exact count_placeInLane_present id c anchor (b s) hsrcCount
      · simp [hs]
    rw [hEq]
  · have hsum := sum_map_update_two stages hnodup
      (fun s => (b s).count c)
      (fun s => (moveBoard b id src dst anchor s).count c)
      src dst hsd hsrc hdst
      (fun s _ hss hsd' => by simp [moveBoard, hsd, hsd', hss])
    have hmsrc : (moveBoard b id src dst anchor src).count c =
        if c = id then 0 else (b src).count c := by
      simp only [moveBoard, hsd, ↓reduceIte]
      exact count_filter_ne id c (b src)
    have hdstZero : (b dst).count id = 0 := hotherZero dst hdst (Ne.symm hsd)
    have hneAnchor : some id ≠ anchor := Ne.symm (hanchor hsd)
    have hmdst : (moveBoard b id src dst anchor dst).count c =
        if c = id then 1 else (b dst).count c := by
      simp only [moveBoard, hsd, ↓reduceIte]
      rw [count_placeInLane_absent id c anchor (b dst) hdstZero]
      simp [hneAnchor]
    by_cases hci : c = id
    · subst hci
      rw [hmsrc, hmdst, hsrcCount, hdstZero] at hsum
      simp only [↓reduceIte] at hsum
      omega
    · rw [hmsrc, hmdst] at hsum
      simp only [hci, ↓reduceIte] at hsum
      omega

end BoardOrdering

/-! ## 6. Rank-Key Sorted Insertion Preserves Strict Lane Order -/

/-- A lane of cards is strictly sorted by `LexLt` on their fractional rank keys. -/
def StrictlyRanked : List (List Nat) → Prop
  | [] => True
  | [_] => True
  | r1 :: r2 :: rs => LexLt r1 r2 ∧ StrictlyRanked (r2 :: rs)

/-- Inserting `between B hB (some lo) (some hi)` between adjacent valid keys `lo` and `hi`
    preserves `StrictlyRanked` across the entire lane. -/
theorem insert_between_preserves_strictly_ranked (B : Nat) (hB : B ≥ 2)
    (lo hi : List Nat) (rest : List (List Nat))
    (hlo : ValidKey B lo) (hhi : ValidKey B hi)
    (hsorted : StrictlyRanked (lo :: hi :: rest)) :
    StrictlyRanked (lo :: between B hB (some lo) (some hi) :: hi :: rest) := by
  rcases hsorted with ⟨hlt, hrest⟩
  have ⟨_, hlt1, hlt2⟩ := between_some_some_spec B hB hlo hhi hlt
  exact ⟨hlt1, hlt2, hrest⟩

/-- Prepending `between B hB none (some hi)` at the head of a strictly ranked lane preserves order. -/
theorem prepend_between_preserves_strictly_ranked (B : Nat) (hB : B ≥ 2)
    (hi : List Nat) (rest : List (List Nat))
    (hhi : ValidKey B hi)
    (hsorted : StrictlyRanked (hi :: rest)) :
    StrictlyRanked (between B hB none (some hi) :: hi :: rest) := by
  have ⟨_, hlt⟩ := between_none_some_spec B hB hhi
  exact ⟨hlt, hsorted⟩

/-- Appending `between B hB (some lo) none` after the tail of a strictly ranked lane preserves order. -/
theorem append_between_preserves_strictly_ranked (B : Nat) (hB : B ≥ 2)
    (lo : List Nat) (hlo : ValidKey B lo) :
    StrictlyRanked [lo, between B hB (some lo) none] := by
  have ⟨_, hlt⟩ := between_some_none_spec B hB hlo
  exact ⟨hlt, trivial⟩

end CanbanRank
