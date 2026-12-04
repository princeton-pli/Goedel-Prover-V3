import Mathlib
import Aesop
set_option maxHeartbeats 0

/-- If `p` is a prime greater than 3, then 24 divides `p ^ 2 - 1`. -/
theorem prime_sq_sub_one (p : ℕ) (hp : p.Prime) (h3 : 3 < p) : 24 ∣ p ^ 2 - 1 := by
  sorry
