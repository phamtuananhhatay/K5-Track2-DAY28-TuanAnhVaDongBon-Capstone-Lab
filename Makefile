# Gateway and observability commands. Full lab startup is integrated separately.
PYTHON ?= python
GATEWAY = $(PYTHON) infra/litellm/gateway.py

.PHONY: obs-init obs-up obs-up-full obs-status obs-stop obs-validate obs-credentials \
        up gateway-up gateway-init gateway-test gateway-verify gateway-lab \
        gateway-lab-stop gateway-stop gateway-status obs-prepare obs-up-local obs-verify obs-smoke \
        gateway-verify-local gateway-agent-check obs-alert-test obs-pipeline-alert-test obs-build-targets

obs-init:
	$(PYTHON) scripts/observability.py init

obs-up:
	$(PYTHON) scripts/observability.py up

obs-up-full:
	$(PYTHON) scripts/observability.py up --full

obs-prepare:
	$(PYTHON) scripts/observability.py prepare

obs-up-local:
	$(PYTHON) scripts/observability.py up --full --with-dependencies

obs-verify:
	$(PYTHON) scripts/observability.py verify

obs-smoke:
	$(PYTHON) scripts/observability.py smoke

obs-alert-test:
	$(PYTHON) scripts/observability.py alert-test

obs-pipeline-alert-test:
	$(PYTHON) scripts/observability.py pipeline-alert-test

obs-build-targets:
	$(PYTHON) scripts/build_observability_targets.py

obs-status:
	$(PYTHON) scripts/observability.py status

obs-stop:
	$(PYTHON) scripts/observability.py stop

obs-validate:
	$(PYTHON) scripts/observability.py validate

obs-credentials:
	$(PYTHON) scripts/observability.py credentials

# Retain the gateway branch's alias; this starts only the AI Gateway.
up: gateway-up

gateway-up:
	$(GATEWAY) up

gateway-init:
	$(GATEWAY) init

gateway-test:
	$(PYTHON) -m unittest discover -s tests/gateway -v

gateway-verify:
	$(GATEWAY) verify

gateway-verify-local:
	$(GATEWAY) verify-local

gateway-agent-check:
	$(PYTHON) infra/litellm/check_agent.py

gateway-lab:
	$(GATEWAY) lab

gateway-lab-stop:
	$(GATEWAY) lab-stop

gateway-stop:
	$(GATEWAY) stop

gateway-status:
	$(GATEWAY) status
