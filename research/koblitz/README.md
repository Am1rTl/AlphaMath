# Qualitative Koblitz conjecture over ℚ, t = 1

**Status: the original conjecture is open. This directory contains six checked
elementary partial lemmas and a finite replay experiment, not a proof of the
conjecture.** Research status was checked on 1 December 2026.

## The exact target

The target is the supplied specialization of David Zywina's **Conjecture 2.2**:
for an elliptic curve over ℚ, absence of every congruence obstruction is conjectured
to imply infinitely many prime-order reductions. The original paper treats number
fields and positive integers `t`; this project fixes ℚ and `t = 1`.

`Lean/MathProject/Koblitz.lean` defines:

- `discriminant a b = 4*a^3 + 27*b^2`;
- good primes: `p.Prime`, `3 < p`, and `p ∤ discriminant a b`;
- `pointCount`: the number of affine solutions over `ZMod p`, plus one point at infinity;
- `NoCongruenceObstruction`: for each fixed `m ≥ 2`, unbounded good primes with point count coprime to `m`.

The exact original header remains in [`statement.lean.in`](statement.lean.in).
It ends at `:= by`, has no proof, and is deliberately not a compiled theorem.
None of the partial lemmas below assumes or proves this target.

## What has been proved in Lean

[`KoblitzProgress.lean`](../../Lean/MathProject/KoblitzProgress.lean) contains:

| Declaration in namespace `Koblitz` | Checked statement |
| --- | --- |
| `NoCongruenceObstruction.exists_coprime_factorial` | For any `R, B`, admissibility gives a good `p > B` with `gcd(N_E(p), (R+2)!) = 1`. The shift makes the modulus at least two for every natural `R`. |
| `prime_gt_of_coprime_factorial` | Every prime divisor of an integer coprime to `R!` is greater than `R`. |
| `NoCongruenceObstruction.exists_large_prime_factors` | For each fixed `R, B`, some good `p > B` has every prime divisor of `N_E(p)` greater than `R`. |
| `prime_of_coprime_factorial_of_le_square` | If `2 ≤ n`, `gcd(n, R!) = 1`, and `n ≤ R²`, then `n` is prime. |
| `prime_squares_avoid_each_modulus` | For each `m ≥ 2, B`, some prime `p > B` satisfies `gcd(p², m) = 1`. |
| `prime_squares_not_prime` | No square `p²` is prime. At prime indices these values are composite. |

These are standard elementary consequences and examples, not new results on the
open conjecture. All six compile with the repository's pinned Lean and Mathlib.
Their axiom reports contain only subsets of `propext`, `Classical.choice`, and
`Quot.sound`; no `sorry`, custom axiom, or conjectural elliptic-curve theorem is used.

## The remaining mathematical gap

For a fixed cutoff `R ≥ 2`, apply admissibility with `m = R!`. If a prime `q ≤ R`
divided `N_E(p)`, it would divide both `N_E(p)` and `R!`, a contradiction. This
excludes every prime divisor up to `R`, but does not control the size of the witness.

The primality criterion above follows because a composite `n ≥ 2` has a prime
divisor at most `√n`. A bound `n ≤ R²` would therefore contradict the exclusion of
all prime divisors up to `R`.

**Admissibility supplies no such upper bound.** It asserts

```text
for every fixed R and B, there exists a suitable p > B.
```

It does not assert that this witness has `N_E(p) ≤ R²`. Choosing `R` after seeing
the witness changes the modulus, and admissibility can then return a different,
much larger witness.

For mathematical context, Hasse's bound gives `N_E(p) ≤ (√p + 1)²` for good `p`.
Thus a witness with `B < p ≤ (R − 1)²` would be sufficient. This upper bound is
**not established here**. Hasse's theorem is mentioned for explanation and is
not formalized in this contribution; the Lean primality criterion keeps its
numeric hypotheses explicit.

The prime-indexed sequence `F(p) = p²` illustrates why the quantifiers alone do
not suffice: take a prime `p > max(m, B)` to avoid any fixed modulus, yet `F(p)`
is always composite. This is a counterexample for arbitrary sequences, **not**
for elliptic-curve point counts.

## Reproduce the checks without an API key

Use the pinned toolchain in `Lean/lean-toolchain` and the exact revisions in
`Lean/lake-manifest.json`. With `lean` and `lake` on `PATH`:

```sh
cd Lean
lake exe cache get Mathlib.Data.Nat.Prime.Basic Mathlib.Data.Nat.Prime.Infinite Mathlib.SetTheory.Cardinal.Finite Mathlib.Tactic.Linarith
lake build MathProject.KoblitzProgress
cd ..
python research/koblitz/replay.py --output /tmp/koblitz-replay
```

The replay also requires the project's Python runtime dependencies and a Linux
host supporting the production Bubblewrap sandbox. The dedicated
[`Koblitz research checks` workflow](../../.github/workflows/koblitz.yml) installs
them and saves the JSON report and exact audited sources as an Actions artifact.
If the sandbox cannot start, the script reports a blocked check and exits nonzero;
it has no unsandboxed fallback.

[`agent_proposals.json`](agent_proposals.json) is a finite list of explicit
agent-written steps. [`replay.py`](replay.py) passes these through the actual
`SearchManager._expand_node` path, `LeanServerProcess.verify`, and the final axiom
audit, with an active `max_calls = 0` budget. It does not supply a model key,
call a provider, mock Lean, or replace the verifier. The partial-result sessions
apply the separately compiled lemmas under fresh declaration names; the audit
also checks the axioms of their dependencies.

Expected results:

- **Original conjecture: `open`.** The exact input header is read directly from
  `statement.lean.in`. The recorded structural step selects an admissible witness
  for `m = 2` and leaves `Nat.Prime (Koblitz.pointCount a b p)` as an open goal.
  No proof artifact is published for this session.
- **Six partial results: `verified`.** Each has its own exact statement, complete
  Lean source, SHA-256 digest, and axiom report.
- **Provider calls: zero** in every session. Optional model explanations are
  unavailable; the verified sources are retained independently.

This small replay checks the formalization, valid partial steps, and result
separation. It is not an exhaustive search and its failure to finish the original
goal is not evidence of unprovability. A green workflow means these stated
expectations were met, not that the Koblitz conjecture was solved.

## Sources and current research status

1. David Zywina, [*A refinement of Koblitz's conjecture*](https://davidzywina.github.io/papers/KoblitzConj.pdf),
   Conjecture 2.2, page 4; §2.1 for congruence densities and the conjectural constant.
2. Sung Min Lee, Jacob Mayle, Rakvi,
   [*Congruence obstructions in the refined Koblitz conjecture*](https://arxiv.org/abs/2609.30573),
   submitted 24 September 2026. Conjecture 2 is the qualitative implication above;
   page 4 explicitly states that it remains open. Corollary 5 detects all congruence
   obstructions for non-CM curves at level 210. Theorem 6, under GRH, gives infinitely
   many good `p` whose least prime divisor of `N_E(p)` exceeds `κ log p` for every
   `0 < κ < 1/8`. Neither result proves prime values.

The user's unbounded-witness formulation is consistent with Zywina's original
one. In the original condition, a witness must also satisfy `p ∤ M`. Given `m, B`,
choosing `M = m * |D| * (B+3)!` forces `p > B`, `p > 3`, and `p ∤ D`; coprimality
with `M` implies coprimality with `m`. Conversely, the unbounded formulation with
`B ≥ m` gives `p > m`, hence `p ∤ m`. The extra quantifier over `B` does not turn
the open implication into an elementary theorem.
