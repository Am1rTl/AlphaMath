-- ...existing code...
theorem and_commutative (p q : Prop) : p ∧ q → q ∧ p := by
  intro hpq
  constructor
  · exact hpq.right
  · exact hpq.left

def main : IO Unit := do
  IO.println "LeanMath.lean typechecked"
