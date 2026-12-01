# Qualitative Koblitz conjecture over ℚ, t = 1

The search target is the implication in the supplied specialization of David Zywina's Conjecture 2.2. The paper treats arbitrary number fields and positive integers t and states an equivalence. [Source paper](https://davidzywina.github.io/papers/KoblitzConj.pdf)

The definitions in `Lean/MathProject/Koblitz.lean` fix the discriminant expression, good primes, point count including the point at infinity, and the unbounded coprimality condition. From the Lean project directory run `lake build MathProject.Koblitz` to prepare the imported module. Submit the contents of `statement.lean.in` to AlphaMath as an exact theorem header. The template ends at the beginning of the proof.

For an independently checked result, replay the entire completed source with the same definitions and toolchain, and run `#print axioms Koblitz.refined_koblitz_conjecture`. At search initialization Lean reports the universal prime-order statement as an open goal.
