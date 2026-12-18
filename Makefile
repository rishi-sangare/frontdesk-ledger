PY = uv run -q --python 3.12 --with pytest --with 'psycopg[binary,pool]' --with pyyaml --with fastapi --with httpx
TEST_DB = postgresql://postgres:test@127.0.0.1:55432/fdl_test

.PHONY: up down logs migrate tenant test test-db agent-dry agent-deploy ship tunnel

up:            ## start everything
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=100

migrate:       ## create or update the database and set the two service passwords
	docker compose run --rm tools scripts/migrate.py --roles

tenant:        ## load every tenant file
	@for f in tenants/*.yaml; do docker compose run --rm tools scripts/load_tenant.py $$f; done

test-db:       ## a throwaway Postgres for the tests
	@docker rm -f fdl-test-pg >/dev/null 2>&1 || true
	docker run -d --name fdl-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=fdl_test -p 127.0.0.1:55432:5432 postgres:17-alpine
	@until docker exec fdl-test-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done; sleep 1

test:          ## run the tests (needs `make test-db` once)
	TEST_DATABASE_URL=$(TEST_DB) $(PY) pytest -q tests

agent-dry:     ## show what would be sent to Retell, send nothing
	@$(PY) python scripts/deploy_agent.py --dry-run

agent-deploy:  ## create or update the Retell agent (needs RETELL_API_KEY and WEBHOOK_BASE_URL)
	set -a; . ./.env; set +a; $(PY) python scripts/deploy_agent.py

ship:          ## copy the project to the server: make ship HOST=ubuntu@1.2.3.4 [KEY=~/.ssh/frontdesk_oracle]
	@test -n "$(HOST)" || (echo "usage: make ship HOST=ubuntu@<server ip>"; exit 1)
	rsync -az --delete -e "ssh $(if $(KEY),-i $(KEY),)" --exclude .git --exclude .env --exclude '.env.*' --exclude __pycache__ --exclude .pytest_cache --exclude agent/.deployed.json ./ $(HOST):frontdesk-ledger/

tunnel:        ## free public https address for the stack on this computer (no account, no card)
	@./scripts/tunnel.sh
