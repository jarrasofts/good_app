# =============================================================================
# Developer entry points.
#
# The rule this Makefile follows: every target here runs the SAME command CI
# runs. If `make lint` passes locally and CI fails on linting, this file is
# wrong, not CI.
#
#   make help     list every target
#   make up       start the whole stack
#   make check    everything CI will run
# =============================================================================

.DEFAULT_GOAL := help
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

COMPOSE := docker compose -f docker/docker-compose.yml
BACKEND := cd backend &&
FRONTEND := cd frontend &&

# `.PHONY` on everything: none of these targets produce a file with their own
# name, and without it a directory called `test` would silently break `make test`.
.PHONY: help up down restart logs ps clean \
        backend-install backend-lint backend-format backend-typecheck backend-test backend-test-unit backend-audit \
        frontend-install frontend-lint frontend-format frontend-typecheck frontend-test frontend-build \
        migrate migration shell-backend shell-db shell-redis \
        smoke load-test check ci helm-lint helm-template tf-fmt tf-validate

# -----------------------------------------------------------------------------
help: ## Show this help
	@echo "URL Shortener — available targets"
	@echo ""
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'
	@echo ""

# =============================================================================
# Stack
# =============================================================================
up: ## Start the full stack (http://localhost:8080)
	@test -f .env || (echo "Creating .env from .env.example"; cp .env.example .env)
	$(COMPOSE) up --build -d
	@echo ""
	@echo "  App ........ http://localhost:8080"
	@echo "  API docs ... http://localhost:8000/docs"
	@echo ""
	@echo "  Follow the logs with: make logs"

up-obs: ## Start EVERYTHING: the app plus Jaeger, Prometheus, Grafana and Flower
	@# One command, on purpose. This is the target the local runbook points at,
	@# and needing to remember a .env copy, a second profile and an environment
	@# variable to get a working observability stack is three chances to get it
	@# wrong before seeing anything.
	@test -f .env || (echo "Creating .env from .env.example"; cp .env.example .env)
	@# Both profiles: `observability` carries the collector, Jaeger, Prometheus
	@# and Grafana; Flower lives under `tools`. Starting one without the other
	@# leaves a dead port behind a documented URL.
	@#
	@# OTEL_ENABLED defaults to false because the exporter otherwise retries
	@# against a collector that does not exist in the plain `make up` stack. This
	@# is the target that starts the collector, so it is the one that turns
	@# tracing on -- without it Jaeger comes up with no services and looks broken.
	OTEL_ENABLED=true $(COMPOSE) --profile observability --profile tools up --build -d
	@echo ""
	@echo "  App .......... http://localhost:8080"
	@echo "  Analytics .... http://localhost:8080/analytics  (key: see ADMIN_API_KEY in .env)"
	@echo "  API docs ..... http://localhost:8000/docs"
	@echo "  Grafana ...... http://localhost:3000   (admin/admin)"
	@echo "  Prometheus ... http://localhost:9090"
	@echo "  Jaeger ....... http://localhost:16686"
	@echo "  Flower ....... http://localhost:5555   (admin/admin)"
	@echo ""
	@echo "  Next: make traffic   (fills the dashboards)   |   make smoke   (verifies it)"

down: ## Stop the stack (volumes are preserved)
	$(COMPOSE) down

clean: ## Stop the stack AND delete the data volumes
	$(COMPOSE) down --volumes --remove-orphans

restart: ## Restart the API and the worker
	$(COMPOSE) restart backend celery_worker

logs: ## Follow the application logs
	$(COMPOSE) logs -f backend celery_worker

ps: ## Show container status
	$(COMPOSE) ps

# =============================================================================
# Backend
# =============================================================================
backend-install: ## Install the backend dependencies
	$(BACKEND) poetry install

backend-lint: ## ruff check + format --check (exactly what CI runs)
	$(BACKEND) poetry run ruff check .
	$(BACKEND) poetry run ruff format --check .

backend-format: ## Fix formatting and auto-fixable lint errors
	$(BACKEND) poetry run ruff check --fix .
	$(BACKEND) poetry run ruff format .

backend-typecheck: ## mypy --strict
	$(BACKEND) poetry run mypy app

backend-test: ## Full test suite (needs Docker for testcontainers)
	$(BACKEND) poetry run pytest -v

backend-test-unit: ## Unit tests only — no Docker required
	$(BACKEND) poetry run pytest -v -m "not integration"

backend-audit: ## Scan dependencies for known CVEs
	$(BACKEND) poetry run pip-audit --strict --desc

# =============================================================================
# Frontend
# =============================================================================
frontend-install: ## Install the frontend dependencies
	$(FRONTEND) npm install

frontend-lint: ## ESLint
	$(FRONTEND) npm run lint

frontend-format: ## Prettier (writes)
	$(FRONTEND) npm run format

frontend-typecheck: ## tsc --noEmit
	$(FRONTEND) npm run typecheck

frontend-test: ## Vitest
	$(FRONTEND) npm test

frontend-build: ## Production build
	$(FRONTEND) npm run build

# =============================================================================
# Database
# =============================================================================
migrate: ## Apply all migrations
	$(COMPOSE) run --rm migrate

migration: ## Create a migration: make migration m="add expires_at index"
	@test -n "$(m)" || (echo "Usage: make migration m=\"description\""; exit 1)
	$(BACKEND) poetry run alembic revision --autogenerate -m "$(m)"

shell-db: ## psql into the local database
	$(COMPOSE) exec postgres psql -U urlshortener -d urlshortener

shell-redis: ## redis-cli into the local cache (db 0)
	$(COMPOSE) exec redis redis-cli -n 0

shell-backend: ## Shell inside the API container
	$(COMPOSE) exec backend /bin/bash

# =============================================================================
# Verification
# =============================================================================
smoke: ## Smoke test the local stack
	./scripts/smoke-test.sh http://localhost:8080

traffic: ## Generate light traffic so the dashboards have something to show
	bash scripts/generate-traffic.sh $${BASE_URL:-http://localhost:8080} $${DURATION:-30}

load-test: ## k6 load test against the local stack (uses Docker if k6 is not installed)
	@# k6 is a separate install and most people following the local runbook will
	@# not have it. Falling back to the container means `make load-test` works
	@# out of the box instead of failing with "k6: command not found".
	@#
	@# BASE_URL differs between the two paths on purpose: a container cannot
	@# reach the host as `localhost`.
	@if command -v k6 >/dev/null 2>&1; then \
		k6 run -e BASE_URL=$${BASE_URL:-http://localhost:8080} scripts/load-test.js; \
	else \
		echo "k6 is not installed — running it in Docker instead"; \
		docker run --rm -i --add-host host.docker.internal:host-gateway \
			-e BASE_URL=$${BASE_URL:-http://host.docker.internal:8080} \
			grafana/k6 run - < scripts/load-test.js; \
	fi

KIND_CLUSTER ?= urlshortener
INGRESS_NGINX_VERSION ?= controller-v1.15.1

kind-up: ## Create a local kind cluster with an ingress controller
	kind create cluster --config k8s/kind/cluster.yaml --wait 120s
	kubectl apply -f https://raw.githubusercontent.com/kubernetes/ingress-nginx/$(INGRESS_NGINX_VERSION)/deploy/static/provider/kind/deploy.yaml
	kubectl wait -n ingress-nginx --for=condition=ready pod \
		--selector=app.kubernetes.io/component=controller --timeout=180s

kind-deploy: ## Build, side-load and deploy the chart onto the kind cluster
	bash scripts/kind-deploy.sh

kind-metrics: ## Install metrics-server so the HPAs report real numbers
	kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
	@# kind's kubelet serving certificates are self-signed for the node IP, so
	@# without this the scraper never becomes ready and every HPA reads <unknown>.
	kubectl -n kube-system patch deployment metrics-server --type=json \
		-p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
	kubectl -n kube-system rollout status deployment/metrics-server --timeout=180s

kind-down: ## Delete the kind cluster and everything in it
	kind delete cluster --name $(KIND_CLUSTER)

helm-lint: ## Lint the Helm chart against every values file
	helm lint k8s/helm/urlshortener --strict
	helm lint k8s/helm/urlshortener --strict --values k8s/helm/urlshortener/values-staging.yaml
	helm lint k8s/helm/urlshortener --strict --values k8s/helm/urlshortener/values-production.yaml
	helm lint k8s/helm/urlshortener --strict --values k8s/helm/urlshortener/values-kind.yaml

helm-template: ## Render the chart to stdout (for reviewing a change)
	helm template urlshortener k8s/helm/urlshortener \
		--values k8s/helm/urlshortener/values-staging.yaml

tf-fmt: ## Format the Terraform
	terraform -chdir=terraform fmt -recursive

tf-validate: ## Validate the Terraform (no credentials required)
	terraform -chdir=terraform init -backend=false
	terraform -chdir=terraform validate

check: backend-lint backend-typecheck backend-test frontend-lint frontend-typecheck frontend-test ## Everything CI runs
	@echo ""
	@echo "  All checks passed."

ci: check helm-lint ## check + Helm lint
