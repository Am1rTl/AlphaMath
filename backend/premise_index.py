"""Small in-memory index for searching Mathlib declarations without embeddings."""
from array import array
from collections import defaultdict
from heapq import nsmallest
from math import log1p
import re


def terms(text):
    # Split Lean names at namespace and underscore boundaries. One-letter local
    # variables and punctuation are ubiquitous and carry little retrieval signal.
    return set(re.findall(r"[^\W_]{2,}", text.casefold()))


class PremiseIndex:
    def __init__(self, documents):
        self.documents = documents
        self.postings = defaultdict(lambda: array("I"))
        for index, doc in enumerate(documents):
            for term in terms(doc.get("name", "") + " " + doc.get("statement", "")):
                self.postings[term].append(index)

    def search(self, query, limit):
        scores = defaultdict(float)
        for term in sorted(terms(query)):
            matches = self.postings.get(term)
            if matches is None:
                continue
            weight = log1p(len(self.documents) / len(matches))
            for index in matches:
                scores[index] += weight
        ranked = nsmallest(limit, scores, key=lambda index: (-scores[index], index))
        return [self.documents[index] for index in ranked]
