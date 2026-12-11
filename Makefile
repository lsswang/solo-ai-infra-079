PY ?= python3

.PHONY: test gates bench serve demo clean

test:
	$(PY) -m pytest tests/ -q

gates:
	$(PY) scripts/verify_gates.py all

gate1:
	$(PY) scripts/verify_gates.py gate1

gate2:
	$(PY) scripts/verify_gates.py gate2

gate3:
	$(PY) scripts/verify_gates.py gate3

demo:
	$(PY) scripts/make_demo_data.py

bench:
	$(PY) -m fishguard.cli bench --n 40000 --out run

serve:
	$(PY) -m fishguard.cli serve --db run/gate2/station.db \
		--upstream run/gate2/upstream --port 8080

clean:
	rm -rf run .pytest_cache fishguard/__pycache__ tests/__pycache__
