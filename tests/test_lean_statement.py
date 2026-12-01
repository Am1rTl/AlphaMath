import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from lean_statement import (StatementValidationError, looks_like_lean_statement,
                            parse_lean_statement)


class TestLeanStatement(unittest.TestCase):
    def test_multiline_qualified_unicode_name_and_imports(self):
        source = """-- The import is part of the selected context.
import Mathlib
import Std

theorem Algebra.α₁' (n : ℕ)
    (h : n = 0) :
    n + 0 = n := by"""
        statement = parse_lean_statement("\n" + source + "\n")
        self.assertEqual(statement.source, source)
        self.assertTrue(statement.has_imports)
        self.assertEqual(statement.name, "Algebra.α₁'")
        self.assertEqual(statement.reference, "Algebra.α₁'")

    def test_koblitz_research_statement_remains_supported(self):
        statement = parse_lean_statement((ROOT / "research/koblitz/statement.lean.in").read_text())
        self.assertEqual(statement.name, "Koblitz.refined_koblitz_conjecture")
        self.assertTrue(statement.has_imports)

    def test_comments_and_strings_cannot_select_a_different_declaration(self):
        source = '''/-
theorem decoy : True := by
  trivial
/- Nested comment: axiom bad : False -/
-/
theorem selected : "theorem fake := by" = "theorem fake := by" := by
-- The proof is appended after this comment.'''
        statement = parse_lean_statement(source)
        self.assertEqual(statement.name, "selected")
        self.assertEqual(source[statement.declaration_start:statement.declaration_end], "theorem")

    def test_anonymous_example_and_nested_term_syntax(self):
        sources = [
            "example (n : Nat) : n + 0 = n := by",
            'example : "axiom \\\" #check -- /-" = "axiom \\\" #check -- /-" := by',
            "example : '(' = '(' := by",
            "example : '\\n' = '\\n' := by",
            "example : '\\u0041' = 'A' := by",
            "example : (let n := 1; n = 1) := by",
            "example : (#[1, 2] : Array Nat).size = 2 := by",
            "example («axiom» : Nat) : «axiom» = «axiom» := by",
            "example ⦃n : Nat⦄ : (⟨n, n⟩ : Nat × Nat).1 = n := by",
        ]
        for source in sources:
            with self.subTest(source=source):
                statement = parse_lean_statement(source)
                self.assertEqual(statement.kind, "example")
                self.assertIsNone(statement.name)

    def test_named_lemma_and_root_qualified_name(self):
        statement = parse_lean_statement("lemma _root_.Identity.reflexive (n : Nat) : n = n := by")
        self.assertEqual(statement.kind, "lemma")
        self.assertEqual(statement.name, "Identity.reflexive")
        self.assertEqual(statement.reference, "_root_.Identity.reflexive")

    def test_rejects_decoy_theorem_and_unreviewed_axiom(self):
        source = """theorem decoy : True := by
  trivial
axiom bad : False
theorem target : False := by"""
        with self.assertRaises(StatementValidationError):
            parse_lean_statement(source)

    def test_rejects_commands_and_multiple_declarations(self):
        for command in [
            "axiom bad : False", "def hidden := True", "namespace Hidden", "end Hidden",
            "#eval IO.println 1", "set_option debug.skipKernelTC true",
            "macro \"fake\" : tactic => `(tactic| trivial)",
            "open Classical", "variable (h : False)", "theorem extra : True := by trivial",
        ]:
            with self.subTest(command=command):
                source = f"theorem selected (h : True) :\n{command}\nTrue := by"
                with self.assertRaises(StatementValidationError):
                    parse_lean_statement(source)

    def test_rejects_body_or_missing_type(self):
        for source in [
            "theorem t : True := by trivial", "theorem t := by", "example := by",
            "theorem t : True := by trivial\nexample : True := by",
            "theorem t : by exact True := by", "theorem t : True",
            "theorem t : True := by\n  skip",
        ]:
            with self.subTest(source=source), self.assertRaises(StatementValidationError):
                parse_lean_statement(source)

    def test_rejects_unterminated_tokens_and_unbalanced_delimiters(self):
        for source in [
            "theorem t : True := by /-", 'theorem t : "unterminated := by',
            "theorem t : «unterminated := by", "theorem t (n : Nat : n = n := by",
            "theorem t (n : Nat] : n = n := by", "example : '(' = ' := by",
            "theorem t : `term := by",
        ]:
            with self.subTest(source=source), self.assertRaises(StatementValidationError):
                parse_lean_statement(source)

    def test_quoted_target_name_is_rejected_explicitly(self):
        with self.assertRaisesRegex(StatementValidationError, "ordinary Lean identifier"):
            parse_lean_statement("theorem «target with spaces» : True := by")

    def test_routing_hint_does_not_accept_natural_language_as_lean(self):
        for source in ["Prove that n + 0 = n", "Докажи теорему", "This theorem is true."]:
            self.assertFalse(looks_like_lean_statement(source), source)
        for source in ["/- review -/\nimport Mathlib", "theorem t", "axiom bad : False",
                       "#eval 1", "namespace X", "/- unclosed"]:
            self.assertTrue(looks_like_lean_statement(source), source)


if __name__ == "__main__":
    unittest.main()
