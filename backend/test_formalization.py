#!/usr/bin/env python3
"""Test the formalize_problem_statement function"""

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from llm_prompts import formalize_problem_statement

# Test with a simple problem
problem = "Prove that 1 + 1 = 2"
print(f"Testing formalization with problem: {problem}")
print("-" * 60)

try:
    result = formalize_problem_statement(problem)
    print(f"Success! Generated {len(result)} theorem headers:")
    for i, theorem in enumerate(result, 1):
        print(f"\n{i}. {theorem}")
        # Check if it ends with := by
        if theorem.strip().endswith(":= by"):
            print("   ✓ Correctly ends with ':= by'")
        else:
            print("   ✗ WARNING: Does not end with ':= by'")
except Exception as e:
    print(f"Error: {e}")
    import traceback
    traceback.print_exc()
