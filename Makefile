.PHONY: subir testar smoke compose

# Sobe todos os serviços localmente (sem Docker), portas 8100-8104.
subir:
	python3 scripts/subir_tudo.py

# Roda a suíte completa de testes.
testar:
	python3 -m unittest discover -s tests -v

# Smoke test HTTP real (requer os serviços no ar: make subir em outro terminal).
smoke:
	python3 scripts/smoke_test.py

# Sobe via Docker Compose.
compose:
	docker compose up --build
