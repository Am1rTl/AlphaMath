import os
import subprocess
import sys
import shutil
from pathlib import Path

def run_command(command, cwd=None, description=None):
    """Запускает команду оболочки и обрабатывает ошибки."""
    if description:
        print(f"--- {description} ---")
    
    print(f"Running: {' '.join(command)}")
    try:
        # shell=False безопаснее и работает кроссплатформенно, если 'lake' в PATH
        subprocess.run(command, check=True, cwd=cwd, shell=False)
    except subprocess.CalledProcessError as e:
        print(f"Ошибка при выполнении команды: {e}")
        print("Убедитесь, что у вас установлен Elan/Lean и он доступен в PATH.")
        sys.exit(1)
    except FileNotFoundError:
        print(f"Команда '{command[0]}' не найдена. Установите Elan/Lean (https://leanprover-community.github.io/get_started.html).")
        sys.exit(1)

def main():
    # Определяем путь к корневой папке (где лежит этот скрипт)
    base_dir = Path(__file__).resolve().parent
    lean_dir = base_dir / "Lean"

    print(f"Рабочая директория: {base_dir}")
    print(f"Целевая директория Lean: {lean_dir}")

    # Шаг 1: Проверка и создание проекта
    if not lean_dir.exists():
        print("\n[1/3] Папка 'Lean' не найдена. Создаем новый проект с поддержкой Mathlib...")
        # 'lake new Lean math' создаст папку 'Lean' с шаблоном 'math'
        run_command(["lake", "new", "Lean", "math"], cwd=base_dir, description="Инициализация проекта")
    else:
        print("\n[1/3] Папка 'Lean' уже существует. Пропускаем создание.")
        
        # Проверка целостности (есть ли lakefile)
        if not (lean_dir / "lakefile.lean").exists() and not (lean_dir / "lakefile.toml").exists():
            print("ОШИБКА: Папка 'Lean' существует, но в ней нет lakefile. Удалите папку и запустите скрипт заново.")
            sys.exit(1)

    # Шаг 2: Скачивание кэша Mathlib
    # Это критический шаг, без него компиляция займет часы
    print("\n[2/3] Загрузка бинарного кэша Mathlib (это может занять время)...")
    run_command(["lake", "exe", "cache", "get"], cwd=lean_dir, description="Скачивание кэша")

    # Шаг 3: Сборка проекта
    print("\n[3/3] Сборка проекта и зависимостей...")
    run_command(["lake", "build"], cwd=lean_dir, description="Компиляция")

    print("\n" + "="*50)
    print("ГОТОВО! Окружение Lean успешно настроено.")
    print("Теперь вы можете запустить сервер:")
    print("python backend/app.py")
    print("="*50)

if __name__ == "__main__":
    main()
