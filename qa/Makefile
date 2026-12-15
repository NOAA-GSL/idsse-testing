# -----------------------------------------------------------------------------------------------
# Repeatable test / cleanup loop for the GSL QA environment (microk8s on wids-idsse-2)
#
# Typical cycle (run each step yourself):
#   make reset CONFIRM=yes                     start from a clean slate (keeps the DAS cache)
#   make status                                baseline: pods, queue depths, data in each store
#   make watch                                 in a 2nd terminal, BEFORE seeding. It only follows
#                                              pods that exist when it starts, so restart it after
#                                              every reset
#   make seed COUNT=10 REGION=CONUS LEVELS=2   create test profiles through the DSD API
#   or make time COUNT=10 REGION=CONUS ...     the same profiles, but timed until they show in the UI
#                                              (accepted -> visible -> done, per status, optional CSV)
#   or make diagnose COUNT=20 REGION=CONUS     the same profiles, then explain every failure from the
#                                              service logs (writes a report directory)
#   or make hunt BATCH=10 FAILURES=5           repeat batches until FAILURES backend failures are
#                                              collected (or MAX_BATCHES / MAX_TIME), then explain
#                                              them once into report.md
#   make explain HUNT=<dir>/hunt_profiles.json re-explain a finished or interrupted hunt
#   make explain SINCE=2h                      explain failures of test profiles already in DSD
#   make ui                                    print the URLs to inspect by hand
#   make status                                profiles reached the proxy store and EPM, queues drained
#   make clean                                 delete the generated test profiles (light reset),
#   or make reset CONFIRM=yes                  or a hard reset; then repeat with new parameters
#
#   make help                                  list targets and seed options
#
# Assumptions still to confirm on QA (see the notes on `clean` and `reset` below):
#   - `clean` deletes profiles through the DSD API. It hasn't been confirmed that DSD passes those
#     deletes on to the NWSC gateway / EPM, so EPM portfolios may remain. Compare `make status`
#     before and after a `clean`; if EPM's doc_count doesn't drop, use `reset` for a clean slate.
#   - `reset` assumes all test state lives in the CouchDB idss database (EPM), the NWSC proxy's
#     /share_data/profiles, and the RabbitMQ idss queues; RP and the gateway are restarted but have
#     no store of their own cleared. It also assumes EPM works with a freshly recreated idss database.
#
# Every target that touches the cluster runs `guard` first, which refuses to continue unless the
# kubeconfig/context below points at the QA VM. Your default ~/.kube/config is NOT used.
# -----------------------------------------------------------------------------------------------

# --- cluster access (QA only) -------------------------------------------------------------------
KUBECONFIG ?= $(HOME)/.kube/wids-idsse-2.kubeconfig
CONTEXT    ?= microk8s
QA_SERVER  ?= https://137.75.165.20:16443
NS         ?= idsse
K           = kubectl --kubeconfig $(KUBECONFIG) --context $(CONTEXT) -n $(NS)

# --- profile generator --------------------------------------------------------------------------
PY     ?= $(HOME)/repos/idss-engine/.venv/bin/python
GEN     = $(PY) $(CURDIR)/../python/idsse/testing/utils/random_profile_generator.py
HOST   ?= wids-idsse-2
API    ?= https://$(HOST)/idss/dsd/api
OFFICE ?= GSL
COUNT  ?=
REGION ?=
LEVELS ?= 1
# CONUS_BOUNDS: outline (default; lower 48 only) or grid (the whole NBM CONUS grid)
CONUS_BOUNDS ?= outline
# SCHEDULED: profiles that start after the end of the NBM forecast, so they are SCHEDULED (default 1)
SCHEDULED ?= 1

# --- `time` options -----------------------------------------------------------------------------
# INTERVAL: seconds between polls of /eventportfolios. TIMEOUT: give up after this many seconds.
# DONE: portfolio statuses that count as done. CSV: e.g. CSV=run1.csv to keep per-profile timings.
INTERVAL ?= 5
TIMEOUT  ?= 1800
DONE     ?= COMPLETE,SCHEDULED,FAILED
CSV      ?=

# --- `diagnose` / `explain` options -------------------------------------------------------------
# WAIT: how long `diagnose` waits for portfolios. SINCE: how far back `explain` reads logs.
# OUT: report directory (default diagnose-<UTC time>, created in the current directory).
WAIT  ?= 15m
SINCE ?= 2h
OUT   ?=

# --- `hunt` options -----------------------------------------------------------------------------
# BATCH profiles per round until FAILURES failures (outcomes in COUNT_AS) are collected, or
# MAX_BATCHES rounds / MAX_TIME. HUNT_SCHEDULED: scheduled profiles per batch (0: they don't exercise
# the backend). DELETE_OK=1 deletes each batch's successful profiles (only ones the hunt created).
# No report is written while hunting; when it stops it runs the explain step once (report.md in the
# hunt's directory). NO_EXPLAIN=1 skips that; run `make explain HUNT=<dir>/hunt_profiles.json` later.
# HUNT: for `explain`, a hunt_profiles.json to explain (logs are read back to the start of that hunt).
BATCH          ?= 10
FAILURES       ?= 5
MAX_BATCHES    ?= 20
MAX_TIME       ?= 3h
COUNT_AS       ?= submit,no_portfolio,failed
HUNT_SCHEDULED ?= 0
DELETE_OK      ?=

# --- UIs ----------------------------------------------------------------------------------------
# ArgoCD has no ingress in QA; argocd-server is exposed as a NodePort (443 -> 32339)
ARGOCD_PORT ?= 32339

# --- services the hard reset restarts (they hold profile / criteria / portfolio state) ---------
STATEFUL_DEPLOYS = ep-manager-deployment ep-webservice-deployment \
	nwsc-gateway-webserver-deployment nwsc-gateway-newdata-consumer-service-deployment \
	risk-processor-deployment input-risk-processor-deployment nwsc-proxy-deployment

# --- RabbitMQ queues the hard reset purges (shell `case` patterns, separated by |) --------------
# The queues that carry test profiles, criteria and portfolios, plus their temporary reply queues.
# DAS's own queues (data_request, data_preload_queue) are deliberately not listed.
PURGE_QUEUES = criteria_data|input_criteria_data|event_port_queue|new_data|_criteria_data_*

# --- services `watch` follows (app labels) ------------------------------------------------------
WATCH_APPS = dsd,nwsc-proxy,nwsc-gateway-web,nwsc-gateway-newdata,ep-manager,ep-webservice,risk-processor,input-risk-processor,data-access,data-access-web

.PHONY: help guard status seed time diagnose hunt explain clean reset watch ui

help: ## list targets
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-8s %s\n", $$1, $$2}'
	@echo ""
	@echo "  seed options: OFFICE=$(OFFICE) COUNT=<n> REGION=<CONUS|ALASKA|...> LEVELS=<1-4> CONUS_BOUNDS=<outline|grid> SCHEDULED=<n>"

guard: ## check that the kubeconfig points at the QA VM before touching anything
	@test -f "$(KUBECONFIG)" || { echo "guard: $(KUBECONFIG) not found"; exit 1; }
	@server=$$(kubectl config view --kubeconfig "$(KUBECONFIG)" --context "$(CONTEXT)" --minify \
	  -o jsonpath='{.clusters[0].cluster.server}'); \
	 if [ "$$server" != "$(QA_SERVER)" ]; then \
	   echo "guard: context $(CONTEXT) points at '$$server', expected $(QA_SERVER). Refusing."; exit 1; \
	 fi
	@$(K) get ns $(NS) >/dev/null || { echo "guard: namespace $(NS) not reachable"; exit 1; }

status: guard ## pods, queue depths, how much data each store holds
	@echo "== pods ($(NS))"
	@$(K) get pods
	@echo ""
	@echo "== RabbitMQ queues (vhost idss)"
	@# rabbitmqctl separates columns with single tabs; column -t aligns them (none of the fields are empty)
	@$(K) exec rmqserver-0 -c rabbitmq -- rabbitmqctl list_queues -p idss \
	  name messages messages_unacknowledged consumers --quiet | column -t
	@echo ""
	@echo "== CouchDB idss database (EPM)"
	@$(K) exec couchdb-couchdb-0 -c couchdb -- sh -c \
	  'curl -s -u "$$COUCHDB_USER:$$COUCHDB_PASSWORD" http://127.0.0.1:5984/idss' | grep -oE '"doc_count":[0-9]+' || echo "idss database missing"
	@echo ""
	@echo "== NWSC proxy profile store"
	@$(K) exec deploy/nwsc-proxy-deployment -- sh -c 'echo "files: $$(find /share_data/profiles -type f | wc -l)"'
	@echo ""
	@echo "== generated test profiles in the DSD API (office $(OFFICE))"
	@curl -sk "$(API)/vulnerabilities?officeId=$(OFFICE)" | $(PY) -c \
	  'import sys, json; v = json.load(sys.stdin); t = [p for p in v if "Regression Test" in p.get("name", "")]; print(f"{len(t)} test / {len(v)} total")'

seed: guard ## create test profiles through the DSD API: make seed COUNT=10 REGION=CONUS LEVELS=2
	$(GEN) --office $(OFFICE) --base_url $(API) --insecure \
	  $(if $(COUNT),--count $(COUNT)) $(if $(REGION),--region $(REGION)) \
	  --max_severity_levels $(LEVELS) --conus_bounds $(CONUS_BOUNDS) --scheduled_count $(SCHEDULED)

time: guard ## seed and time each stage until profiles show in the UI: make time COUNT=10 REGION=CONUS LEVELS=2
	$(PY) $(CURDIR)/time_seed.py --office $(OFFICE) --base_url $(API) --insecure \
	  $(if $(COUNT),--count $(COUNT)) $(if $(REGION),--region $(REGION)) \
	  --max_severity_levels $(LEVELS) --interval $(INTERVAL) --timeout $(TIMEOUT) \
	  --done_statuses $(DONE) --conus_bounds $(CONUS_BOUNDS) --scheduled_count $(SCHEDULED) $(if $(CSV),--csv $(CSV))

diagnose: guard ## submit COUNT profiles, wait, then explain every failure: make diagnose COUNT=20 REGION=CONUS
	$(PY) $(CURDIR)/diagnose_profiles.py --office $(OFFICE) --base_url $(API) --insecure --submit \
	  $(if $(COUNT),--count $(COUNT)) $(if $(REGION),--region $(REGION)) \
	  --max_severity_levels $(LEVELS) --conus_bounds $(CONUS_BOUNDS) --scheduled_count $(SCHEDULED) --wait $(WAIT) \
	  --kubeconfig $(KUBECONFIG) --context $(CONTEXT) --qa_server $(QA_SERVER) --namespace $(NS) \
	  $(if $(OUT),--out_dir $(OUT))

hunt: guard ## submit batches of BATCH profiles until FAILURES failures are found: make hunt BATCH=10 FAILURES=5
	$(PY) $(CURDIR)/hunt_failures.py --office $(OFFICE) --base_url $(API) --insecure \
	  --batch $(BATCH) --failures $(FAILURES) --max_batches $(MAX_BATCHES) --max_time $(MAX_TIME) \
	  --wait $(WAIT) --count_as $(COUNT_AS) --scheduled_count $(HUNT_SCHEDULED) \
	  $(if $(REGION),--region $(REGION)) --max_severity_levels $(LEVELS) --conus_bounds $(CONUS_BOUNDS) \
	  $(if $(DELETE_OK),--delete_ok) $(if $(NO_EXPLAIN),--no_explain) \
	  --kubeconfig $(KUBECONFIG) --context $(CONTEXT) --qa_server $(QA_SERVER) --namespace $(NS) \
	  $(if $(OUT),--out_dir $(OUT))

explain: guard ## explain test profiles already in DSD (SINCE=2h), or a hunt's profiles (HUNT=<dir>/hunt_profiles.json)
	$(PY) $(CURDIR)/diagnose_profiles.py --office $(OFFICE) --base_url $(API) --insecure \
	  $(if $(HUNT),--from_hunt $(HUNT) $(if $(filter command line,$(origin SINCE)),--since $(SINCE)),--since $(SINCE)) \
	  --kubeconfig $(KUBECONFIG) --context $(CONTEXT) --qa_server $(QA_SERVER) --namespace $(NS) \
	  $(if $(OUT),--out_dir $(OUT))

clean: guard ## delete the generated test profiles for OFFICE (light reset, through the DSD API; may not reach EPM)
	$(GEN) --office $(OFFICE) --base_url $(API) --insecure --delete_all

reset: guard ## hard reset: EPM CouchDB data, proxy profiles, RabbitMQ queues; keeps the DAS cache. Needs CONFIRM=yes
	@if [ "$(CONFIRM)" != "yes" ]; then \
	   echo "reset deletes ALL EPM documents, proxy profiles and queued messages in QA."; \
	   echo "Run again with: make reset CONFIRM=yes"; exit 1; \
	 fi
	@echo "== recreating the CouchDB idss database"
	$(K) exec couchdb-couchdb-0 -c couchdb -- sh -c \
	  'curl -s -u "$$COUCHDB_USER:$$COUCHDB_PASSWORD" -X DELETE http://127.0.0.1:5984/idss; \
	   curl -s -u "$$COUCHDB_USER:$$COUCHDB_PASSWORD" -X PUT http://127.0.0.1:5984/idss'
	@echo "== clearing the NWSC proxy profile store"
	$(K) exec deploy/nwsc-proxy-deployment -- sh -c 'rm -rf /share_data/profiles/*'
	@echo "== purging the profile-path RabbitMQ queues (vhost idss); DAS queues are left alone"
	@# Only queues that carry test profiles / criteria / portfolios are purged. DAS's own queues
	@# (data_request, data_preload_queue) are kept: reset doesn't touch DAS, and purging them can drop
	@# a preload that has nothing to do with the test. Temporary reply queues (_criteria_data_<uuid>)
	@# can be exclusive to another connection and refuse a purge; those are reported, not fatal.
	$(K) exec rmqserver-0 -c rabbitmq -- sh -c \
	  'for q in $$(rabbitmqctl list_queues -p idss name --quiet --no-table-headers); do \
	     case "$$q" in \
	       $(PURGE_QUEUES)) \
	         if rabbitmqctl purge_queue -p idss "$$q" --quiet; then printf "  %-55s purged\n" "$$q"; \
	         else printf "  %-55s skipped (could not purge)\n" "$$q"; fi ;; \
	       *) printf "  %-55s kept\n" "$$q" ;; \
	     esac; \
	   done'
	@echo "== restarting the services that hold profile / criteria / portfolio state"
	$(K) rollout restart deployment $(STATEFUL_DEPLOYS)
	$(K) rollout status deployment $(STATEFUL_DEPLOYS) --timeout=5m

watch: guard ## follow backend service logs; start before seeding, restart after a reset
	$(K) logs -f --prefix --timestamps --since=1m --max-log-requests 20 -l 'app in ($(WATCH_APPS))'

ui: ## print the URLs to inspect by hand
	@echo "DSD        https://$(HOST)/idss/dsd/"
	@echo "Fauxton    https://$(HOST)/fauxton/_utils/   (CouchDB UI; the ingress strips /fauxton)"
	@echo "RabbitMQ   https://$(HOST)/rmq/              (management UI)"
	@echo "ArgoCD     https://$(HOST):$(ARGOCD_PORT)/   (NodePort; no ingress in QA)"
