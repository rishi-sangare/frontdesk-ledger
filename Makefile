PY = uv run -q --python 3.12 --with pytest --with 'psycopg[binary,pool]' --with pyyaml --with fastapi --with httpx
TEST_DB = postgresql://postgres:test@127.0.0.1:55432/fdl_test

.PHONY: backfill up down logs migrate tenant workflows sim test test-db test-live agent-dry agent-deploy ship tunnel host funnel gate evals page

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

workflows:     ## load n8n/workflows into n8n, create its credentials, switch the workflows on
	@./scripts/n8n_setup.sh

sim:           ## play a scripted call, signed like Retell: make sim [FAULT=lost_booking] [BASE=https://...]
	@uv run -q --python 3.12 python scripts/sim_call.py $(BASE) --fault=$(FAULT) --tenant=$(TENANT)

gate:          ## play every scripted call and fault, fail if any verdict is not the expected one
	@cd scripts && uv run -q --python 3.12 python gate.py $(BASE)

page:          ## build web/public/index.html from the three files in web/src
	@python3 web/src/build.py

evals:         ## play the difficult callers against the deployed script (costs money, it says how much): make evals [RUNS=3] [ONLY=a,b] [YES=1]
	@set -a; . ./.env; set +a; $(PY) python scripts/evals.py --runs $(or $(RUNS),3) $(if $(ONLY),--only $(ONLY),) $(if $(YES),--yes,)

backfill:      ## fetch a finished call from Retell and replay its events: make backfill CALL=call_...
	@cd scripts && uv run -q --python 3.12 python backfill_call.py $(CALL) $(BASE)

test-db:       ## a throwaway Postgres for the tests
	@docker rm -f fdl-test-pg >/dev/null 2>&1 || true
	docker run -d --name fdl-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=fdl_test -p 127.0.0.1:55432:5432 postgres:17-alpine
	@until docker exec fdl-test-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done; sleep 1

test:          ## run the tests (needs `make test-db` once)
	TEST_DATABASE_URL=$(TEST_DB) $(PY) pytest -q tests --ignore=tests/live

test-live:     ## the real workflows over HTTP (needs `make up` and `make workflows`)
	$(PY) pytest -q tests/live

agent-dry:     ## show what would be sent to Retell, send nothing
	@$(PY) python scripts/deploy_agent.py --dry-run

agent-deploy:  ## create or update the Retell agent (needs RETELL_API_KEY and WEBHOOK_BASE_URL)
	set -a; . ./.env; set +a; $(PY) python scripts/deploy_agent.py
	@docker compose up -d ledger >/dev/null 2>&1 || true   # picks up the agent id

ship:          ## copy the project to the server: make ship HOST=ubuntu@1.2.3.4 [KEY=~/.ssh/frontdesk_oracle]
	@test -n "$(HOST)" || (echo "usage: make ship HOST=ubuntu@<server ip>"; exit 1)
	rsync -az --delete -e "ssh $(if $(KEY),-i $(KEY),)" --exclude .git --exclude .env --exclude '.env.*' --exclude __pycache__ --exclude .pytest_cache --exclude agent/.deployed.json ./ $(HOST):frontdesk-ledger/

funnel:        ## fixed public https address through Tailscale Funnel (free account, no card, nothing to install)
	@./scripts/funnel.sh

host:          ## like `make tunnel`, and opens a new address by itself after the computer sleeps
	@./scripts/host.sh

tunnel:        ## free public https address for the stack on this computer (no account, no card)
	@./scripts/tunnel.sh
