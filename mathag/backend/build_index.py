import os
import re
import json
from pathlib import Path

# [FIX] Определяем пути относительно самого скрипта, а не рабочей директории
# __file__ = .../mathag/backend/build_index.py
# .parent = .../mathag/backend
# .parent.parent = .../mathag
BASE_DIR = Path(__file__).resolve().parent.parent

# Путь к исходникам Mathlib внутри .lake
LEAN_PACKAGES_DIR = BASE_DIR / "Lean" / ".lake" / "packages" / "mathlib" / "Mathlib"
OUTPUT_FILE = BASE_DIR / "backend" / "mathlib_index.json"

def extract_theorems_from_file(file_path):
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except Exception as e:
        print(f"Skipping {file_path}: {e}")
        return []
    
    # Простой Regex для поиска теорем и лемм (public)
    # Ищет строки вида: theorem my_thm (args) : type :=
    pattern = re.compile(r'^\s*(?:@[^ \n]+\s+)*\b(theorem|lemma)\s+([\w\.]+)\s*(.*?):\s*(.*?)\s*:=', re.MULTILINE | re.DOTALL)
    
    theorems = []
    for match in pattern.finditer(content):
        kind, name, args, statement = match.groups()
        
        # Очистка формулировки от лишних пробелов и переносов
        clean_stmt = " ".join(statement.split())
        if len(clean_stmt) > 300: # Пропускаем слишком длинные определения
            continue
            
        theorems.append({
            "name": name,
            "statement": clean_stmt[:500]
        })
    return theorems

def main():
    if not LEAN_PACKAGES_DIR.exists():
        print(f"Error: Directory {LEAN_PACKAGES_DIR} not found.")
        print("1. Make sure you are in 'mathag' folder.")
        print("2. Run 'python setup_lean.py' to download Mathlib cache.")
        return

    all_theorems = []
    print(f"Scanning {LEAN_PACKAGES_DIR}...")
    
    # Сканируем только важные папки для алгебры и чисел
    target_dirs = ["Data/Int", "Data/Nat", "Algebra/Group", "Algebra/Ring", "Algebra/Parity"]
    
    for target in target_dirs:
        search_path = LEAN_PACKAGES_DIR / target
        if not search_path.exists(): 
            print(f"Warning: Subfolder {target} not found, skipping.")
            continue
        
        for root, _, files in os.walk(search_path):
            for file in files:
                if file.endswith(".lean"):
                    path = Path(root) / file
                    thms = extract_theorems_from_file(path)
                    all_theorems.extend(thms)
    
    print(f"Found {len(all_theorems)} theorems.")
    
    if all_theorems:
        with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
            json.dump(all_theorems, f, indent=2, ensure_ascii=False)
        print(f"Saved index to {OUTPUT_FILE}")
    else:
        print("No theorems found. Check if Mathlib is downloaded correctly.")

if __name__ == "__main__":
    main()
