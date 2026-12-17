PYTHON ?= python3

.PHONY: check
check:
	$(PYTHON) -B -c 'import ast; from pathlib import Path; paths = [Path("guru_tabi.py"), *Path("tests").glob("test_*.py")]; [ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in paths]'
	$(PYTHON) -B -m unittest discover -s tests -v
