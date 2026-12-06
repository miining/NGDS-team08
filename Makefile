# 현재 kubeconfig context의 클러스터에 설치한다 (팀원은 관리자에게 받은 kubeconfig-<이름>.yaml).
# 앱은 ngds(restricted), 수집기(charts/ngds-monitoring)는 monitoring.yml이 관리자 승인 후 배포한다.
NS        ?= ngds
MON_NS    ?= ngds-monitoring
RELEASE   ?= ngds
CHART     ?= charts/ngds
# 홈랩 노드는 amd64. 평소엔 main 머지 시 CI가 빌드·배포하고, 이건 내 컴퓨터에서 직접 테스트할 때
IMAGE     ?= ghcr.io/sh1220/ngds-team08-mcp:$(shell git rev-parse --short HEAD)
TRANSPORT ?= stdio
MCP_DEV_PORT ?= 8001

export NS RELEASE CHART

.PHONY: image deploy seed kg-check kg-reseed up pf mcp-dev fault-oom fault-cpu fault-disk fault-lock fault-clear status down cluster-init

image:
	docker build --platform linux/amd64 -t $(IMAGE) .
	docker push $(IMAGE)

deploy:
	helm upgrade --install $(RELEASE) $(CHART) -n $(NS) --reset-values \
	  --set mcp.image=$(IMAGE) --wait --timeout 10m

# KG는 neo4j 파드의 kg-seeder 사이드카가 넣는다. 여기선 적재 완료(neo4j 파드 Ready)를 기다리고 pgbench 테이블을 만든다
seed:
	kubectl -n $(NS) rollout status sts/neo4j --timeout=5m
	./scripts/faults/_common.sh ensure_pgbench

# ontology 검증 (Neo4j 불필요, CI와 같은 검사)
kg-check:
	uv run python scripts/seed_kg.py --check

# 배포 없이 KG를 다시 넣기: neo4j 파드를 새로 띄우면 kg-seeder가 다시 적재한다
kg-reseed:
	kubectl -n $(NS) rollout restart sts/neo4j
	kubectl -n $(NS) rollout status sts/neo4j --timeout=5m

up: deploy seed

pf:
	@echo "neo4j:7687,7474 mcp:8000 port-forward, prometheus·loki는 kubectl proxy :8001 경유 (.env.example 참고, Ctrl-C to stop)"
	@trap 'kill 0' INT TERM; \
	  kubectl proxy --port 8001 & \
	  kubectl -n $(NS) port-forward svc/neo4j 7687:7687 7474:7474 & \
	  kubectl -n $(NS) port-forward svc/mcp 8000:8000 & \
	  wait

# run the server locally against `make pf` backends: make mcp-dev [TRANSPORT=http]
mcp-dev:
	uv run python src/server.py --transport $(TRANSPORT) --port $(MCP_DEV_PORT)

fault-oom:
	./scripts/faults/oom.sh
fault-cpu:
	./scripts/faults/cpu_throttle.sh
fault-disk:
	./scripts/faults/disk_pressure.sh $(MODE)
fault-lock:
	./scripts/faults/lock_contention.sh
fault-clear:
	./scripts/faults/clear.sh

status:
	kubectl -n $(NS) get pods -o wide
	kubectl -n $(MON_NS) get pods -o wide

down:
	helm uninstall $(RELEASE) -n $(NS)
	kubectl -n $(NS) delete pvc -l app.kubernetes.io/name=postgres --ignore-not-found

cluster-init:  ## (관리자) 네임스페이스·권한
	kubectl apply -f cluster/namespace-rbac.yaml
