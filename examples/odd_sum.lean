import Mathlib
import Aesop
set_option maxHeartbeats 0

/-- The sum of the first `n` odd numbers. -/
def oddSum (n : ℕ) : ℕ := ∑ i ∈ Finset.range n, (2 * i + 1)

/-- The sum of the first `n` odd numbers is `n ^ 2`. -/
theorem oddSum_eq_sq (n : ℕ) : oddSum n = n ^ 2 := by
  sorry
