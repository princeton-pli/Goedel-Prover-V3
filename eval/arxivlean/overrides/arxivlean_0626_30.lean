theorem jacobian_component_dichotomy (n k : ℕ) (hn : 0 < n) (hk : 0 < k) :
    let V := {F : Fin n → MvPolynomial (Fin n) ℂ //
      (∀ i, (F i).totalDegree ≤ k) ∧
        Matrix.det (fun i j : Fin n => MvPolynomial.pderiv j (F i)) = 1}
    let coeffIndex := Sigma fun _ : Fin n => {m : Fin n →₀ ℕ // m.sum (fun _ e => e) ≤ k}
    let coeff : V → (coeffIndex → ℂ) := fun F a => (F.1 a.1).coeff a.2.1
    letI : TopologicalSpace V :=
      TopologicalSpace.induced coeff
        (TopologicalSpace.generateFrom
          {U : Set (coeffIndex → ℂ) | ∃ p : MvPolynomial coeffIndex ℂ, U = {x | MvPolynomial.eval x p ≠ 0}})
    ∀ Ω : Set V, Ω ∈ irreducibleComponents V →
      (∀ F ∈ Ω,
        ∃ G : Fin n → MvPolynomial (Fin n) ℂ,
          (∀ i, (F.1 i).bind₁ G = MvPolynomial.X i) ∧
          (∀ i, (G i).bind₁ F.1 = MvPolynomial.X i)) ∨
        ∃ U : Set {F : V // F ∈ Ω},
          U.Nonempty ∧ IsOpen U ∧
            ∀ F ∈ U,
              ¬ ∃ G : Fin n → MvPolynomial (Fin n) ℂ,
                (∀ i, (F.1.1 i).bind₁ G = MvPolynomial.X i) ∧
                (∀ i, (G i).bind₁ F.1.1 = MvPolynomial.X i) := by
  sorry
