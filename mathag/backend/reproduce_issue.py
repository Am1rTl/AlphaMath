import time
from pathlib import Path
from lean_server import LeanServerProcess

def test_done_probe():
    lean_root = Path("/home/amir/Documents/AlphaMath/mathag")
    server = LeanServerProcess(lean_root)
    
    # Wait for initialization
    time.sleep(10)
    
    print("Starting 'done' probe test...")
    
    # Case 1: Incomplete proof
    print("\n--- Case 1: Incomplete Proof (intro h) ---")
    code_incomplete = """
theorem test_thm (p q : Prop) : p -> q -> p := by
  intro hp
"""
    success, msg, goal = server.verify(code_incomplete, timeout=15.0)
    print(f"Success: {success}")
    print(f"Message: {msg}")
    print(f"Goal State: '{goal}'")
    
    if success and goal.strip():
        print("[PASS] Correctly identified as incomplete (goals present).")
    elif success and not goal.strip():
        print("[FAIL] Incorrectly identified as complete (empty goal).")
    else:
        print("[?] Verification failed.")

    # Case 2: Complete proof
    print("\n--- Case 2: Complete Proof (intro hp; intro hq; exact hp) ---")
    code_complete = """
theorem test_thm (p q : Prop) : p -> q -> p := by
  intro hp
  intro hq
  exact hp
"""
    success, msg, goal = server.verify(code_complete, timeout=15.0)
    print(f"Success: {success}")
    print(f"Message: {msg}")
    print(f"Goal State: '{goal}'")
    
    if success and not goal.strip():
        print("[PASS] Correctly identified as complete (empty goal).")
    elif success and goal.strip():
        print(f"[FAIL] Incorrectly identified as incomplete. Goal: {goal}")
    else:
        print("[?] Verification failed.")

    server.shutdown()

if __name__ == "__main__":
    test_done_probe()
