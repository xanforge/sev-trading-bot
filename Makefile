test:
	PYTHONPATH=src python3 -m unittest discover -s tests -v
demo:
	./sev-trading-bot demo
build:
	python3 scripts/build_zipapp.py
