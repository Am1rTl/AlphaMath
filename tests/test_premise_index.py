import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from premise_index import PremiseIndex


class PremiseRetrievalTests(unittest.TestCase):
    def test_namespace_and_compound_names_match_without_repeated_variables(self):
        docs = [{"name": "unrelated", "statement": "∀ n : Nat, n = n"},
                {"name": "coprime_factorial", "statement": "Nat.Prime p"}]
        index = PremiseIndex(docs)
        self.assertEqual(index.search("⊢ Nat.Coprime p (Nat.factorial B)", 1), [docs[1]])
        self.assertEqual(index.search("⊢ x = x", 2), [])
        self.assertEqual(index.search("Nat", 2), docs)
