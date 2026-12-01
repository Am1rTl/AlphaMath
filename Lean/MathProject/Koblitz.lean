import Mathlib.Data.Nat.Prime.Defs
import Mathlib.SetTheory.Cardinal.Finite

namespace Koblitz

def discriminant (a b : ℤ) : ℤ :=
  4 * a^3 + 27 * b^2

def GoodPrime (a b : ℤ) (p : ℕ) : Prop :=
  p.Prime ∧ 3 < p ∧ ¬ ((p : ℤ) ∣ discriminant a b)

noncomputable def pointCount (a b : ℤ) (p : ℕ) : ℕ :=
  1 + Nat.card {
    xy : ZMod p × ZMod p //
    xy.2 ^ 2 = xy.1 ^ 3 + (a : ZMod p) * xy.1 + (b : ZMod p)
  }

def NoCongruenceObstruction (a b : ℤ) : Prop :=
  ∀ m : ℕ, 2 ≤ m →
    ∀ B : ℕ, ∃ p : ℕ,
      B < p ∧ GoodPrime a b p ∧ Nat.Coprime (pointCount a b p) m

end Koblitz
