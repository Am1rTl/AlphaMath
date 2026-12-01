import MathProject.Koblitz
import Mathlib.Data.Nat.Prime.Basic
import Mathlib.Data.Nat.Prime.Infinite
import Mathlib.Tactic.Linarith

/-!
# Formal partial progress on the qualitative Koblitz conjecture

These lemmas record consequences of the admissibility hypothesis and a precise
additional size bound that would turn fixed small-prime avoidance into primality.
They do not prove `Koblitz.refined_koblitz_conjecture`.

The prime-square example at the end concerns an arbitrary sequence indexed by
primes. It demonstrates why admissibility alone is insufficient for an arbitrary
sequence; it is not a counterexample for elliptic-curve point counts.
-/

namespace Koblitz

/-- Admissibility excludes all prime factors below any fixed cutoff, simultaneously. -/
theorem NoCongruenceObstruction.exists_coprime_factorial
    {a b : ℤ} (h : NoCongruenceObstruction a b) (R B : ℕ) :
    ∃ p : ℕ, B < p ∧ GoodPrime a b p ∧
      Nat.Coprime (pointCount a b p) (Nat.factorial (R + 2)) := by
  apply h (Nat.factorial (R + 2))
  have htwo : 2 ≤ R + 2 := by omega
  simpa using Nat.factorial_le htwo

/-- Coprimality to `R!` forces every prime divisor to be larger than `R`. -/
theorem prime_gt_of_coprime_factorial
    {n R q : ℕ} (hcop : Nat.Coprime n (Nat.factorial R))
    (hq : q.Prime) (hqn : q ∣ n) : R < q := by
  by_contra h
  have hqR : q ≤ R := by omega
  have hqfactorial : q ∣ Nat.factorial R := Nat.dvd_factorial hq.pos hqR
  have hqgcd : q ∣ Nat.gcd n (Nat.factorial R) := Nat.dvd_gcd hqn hqfactorial
  have hgcd : Nat.gcd n (Nat.factorial R) = 1 := hcop
  rw [hgcd] at hqgcd
  exact hq.ne_one (Nat.dvd_one.mp hqgcd)

/-- The cutoff is fixed before the witness prime is selected. No size bound on the
witness, or on its point count, is asserted here. -/
theorem NoCongruenceObstruction.exists_large_prime_factors
    {a b : ℤ} (h : NoCongruenceObstruction a b) (R B : ℕ) :
    ∃ p : ℕ, B < p ∧ GoodPrime a b p ∧
      ∀ q : ℕ, q.Prime → q ∣ pointCount a b p → R < q := by
  obtain ⟨p, hpB, hpGood, hcop⟩ := h.exists_coprime_factorial R B
  refine ⟨p, hpB, hpGood, ?_⟩
  intro q hq hqN
  have hlarge := prime_gt_of_coprime_factorial hcop hq hqN
  omega

/-- The missing quantitative bridge: avoiding prime factors at most `R` implies
primality when the integer is at least two and at most `R²`. -/
theorem prime_of_coprime_factorial_of_le_square
    {n R : ℕ} (hn : 2 ≤ n) (hcop : Nat.Coprime n (Nat.factorial R))
    (hbound : n ≤ R ^ 2) : n.Prime := by
  by_contra hnotprime
  have hminprime : n.minFac.Prime := Nat.minFac_prime (by omega)
  have hlarge : R < n.minFac :=
    prime_gt_of_coprime_factorial hcop hminprime (Nat.minFac_dvd n)
  have hsmall : n.minFac ^ 2 ≤ n := Nat.minFac_sq_le_self (by omega) hnotprime
  nlinarith

/-- An arbitrary prime-indexed sequence can avoid every fixed modulus at
arbitrarily large prime indices while none of its values is prime. -/
theorem prime_squares_avoid_each_modulus (m B : ℕ) (hm : 2 ≤ m) :
    ∃ p : ℕ, B < p ∧ p.Prime ∧ Nat.Coprime (p ^ 2) m := by
  obtain ⟨p, hpbound, hp⟩ := Nat.exists_infinite_primes (max m B + 1)
  have hpm : m < p := by omega
  have hpB : B < p := by omega
  have hcop : Nat.Coprime p m := hp.coprime_iff_not_dvd.mpr
    (Nat.not_dvd_of_pos_of_lt (by omega) hpm)
  exact ⟨p, hpB, hp, hcop.pow_left 2⟩

/-- Every square is non-prime; at prime indices these are nontrivial squares. -/
theorem prime_squares_not_prime (p : ℕ) : ¬ (p ^ 2).Prime := by
  exact Nat.Prime.not_prime_pow (by decide)

end Koblitz
