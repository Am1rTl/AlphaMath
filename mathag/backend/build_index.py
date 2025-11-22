import os
import re
import json
from pathlib import Path

# Опираемся на относительные пути от расположения скрипта
BASE_DIR = Path(__file__).resolve().parent.parent
LEAN_PACKAGES_DIR = BASE_DIR / "Lean" / ".lake" / "packages" / "mathlib" / "Mathlib"
OUTPUT_FILE = BASE_DIR / "backend" / "mathlib_index.json"

def extract_theorems_from_file(file_path):
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except Exception as e:
        return []
    
    # Ищем theorem, lemma, def, instance
    # Захватываем имя и тип (то, что после :)
    pattern = re.compile(r'^\s*(?:@[^ \n]+\s+)*\b(theorem|lemma|def|instance)\s+([\w\.]+)\s*(.*?):\s*(.*?)\s*:=', re.MULTILINE | re.DOTALL)
    
    items = []
    for match in pattern.finditer(content):
        kind, name, args, statement = match.groups()
        
        # Очистка от лишних пробелов
        clean_stmt = " ".join(statement.split())
        
        # Пропускаем слишком длинные/сложные определения, чтобы не засорять контекст
        if len(clean_stmt) > 400: 
            continue
            
        # Если имя относительное (начинается не с Mathlib), можно попробовать оставить как есть,
        # но лучше полагаться на RAG.
        
        items.append({
            "name": name,
            "statement": clean_stmt
        })
    return items

def main():
    if not LEAN_PACKAGES_DIR.exists():
        print(f"Error: Directory {LEAN_PACKAGES_DIR} not found.")
        return

    print(f"Scanning ENTIRE Mathlib at {LEAN_PACKAGES_DIR}...")
    print("This might take a minute...")

    all_items = []
    
    # Сканируем ВСЮ папку рекурсивно
    for root, dirs, files in os.walk(LEAN_PACKAGES_DIR):
        for file in files:
            if file.endswith(".lean"):
                path = Path(root) / file
                items = extract_theorems_from_file(path)
                all_items.extend(items)
    
    print(f"Success! Found {len(all_items)} definitions and theorems.")
    
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(all_items, f, indent=2, ensure_ascii=False)
    print(f"Saved to {OUTPUT_FILE}")

if __name__ == "__main__":
    main()
