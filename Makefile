.PHONY: up down logs migrate seed test lint

up:
	docker compose up --build -d

down:
	docker compose down -v

logs:
	docker compose logs -f gateway

migrate:
	docker compose exec gateway alembic upgrade head

seed:
	docker compose exec gateway python -m app.db.seed

test:
	pytest -v

lint:
	python -m compileall -q app tests
