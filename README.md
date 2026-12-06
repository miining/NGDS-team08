# NGDS-team08 — Semantic Observability RCA

차세대 분산 시스템(NGDS, 차분시) 8팀 프로젝트.
Kubernetes 위의 PostgreSQL 하나를 대상으로 삼아, node → kubernetes → container → application 계층의 메트릭과 로그를 본다.
KG는 그 아래 Proxmox 호스트(hypervisor)와 하드웨어 계층의 원인까지 담고, postgres 원인은 PostgreSQL 16 공식 문서(SQLSTATE, wait event, 설정)에 근거한다.
MCP 서버는 **Neo4j에 저장된 인과 지식 그래프(KG)를 Cypher로 탐색**하고, LLM은 이를 따라 장애의 근본 원인을 찾는다.
MAPE-K 관점에서 Knowledge는 그래프로 외부화하고, Analyze는 LLM과 MCP가 맡는다.

## 홈랩 배포 구조

![아키텍처](docs/architecture.png)
원본: `docs/architecture.drawio` (생성기 `docs/generators/architecture.py`)

| 네임스페이스 | Pod Security | 내용 | 배포 주체 | 팀원 권한 |
|---|---|---|---|---|
| `ngds` | restricted | postgres(+exporter 사이드카), neo4j, mcp — `charts/ngds` | main 머지 → `deploy.yml` → 앱 러너(LXC 112, 라벨 `ngds`) | 배포·exec·port-forward·부하 파드 생성 |
| `ngds-monitoring` | privileged | Prometheus, Loki, promtail, node-exporter, kube-state-metrics — `charts/ngds-monitoring` | main 머지 → `monitoring.yml` → **관리자 승인** 후 앱 러너 | 조회·로그, Prometheus·Loki Service 프록시 GET만 (port-forward 없음) |

- **두 네임스페이스로 나눈 이유:** 수집기는 hostPath, hostNetwork, ClusterRole이 필요하다. 그 네임스페이스에 파드를 만들 수 있으면 노드 root를 잡을 수 있다. 그래서 팀원과 앱 러너는 restricted인 `ngds`에서만 파드를 만든다.
- **`charts/ngds-monitoring`을 바꾸려면:** 이 레포에서 PR을 머지하면 `monitoring.yml`이 GitHub Environment `monitoring`에서 관리자 승인을 기다린다. 승인하면 배포된다.
  - 배포용 kubeconfig(그룹 `ngds-monitoring-ci`)는 러너 디스크가 아니라 Environment secret에만 있다. 이 secret은 main 브랜치 job에만 전달된다. 그래서 브랜치에 워크플로를 push해도 privileged 권한을 얻을 수 없다.
  - ClusterRole은 차트에 넣지 않는다. 관리자가 `make cluster-init`으로 만든다.
- **MCP의 수집기 주소:** `prometheus.ngds-monitoring:9090`, `loki.ngds-monitoring:3100`.
- **Prometheus가 kubelet/cAdvisor를 긁는 방법:** API 서버 프록시(`nodes/proxy`, kubelet exec까지 열리는 권한)는 쓰지 않는다. 노드 `:10250`에 직접 붙고 `nodes/metrics` 권한만 쓴다.
- **kube-state-metrics 권한:** 수집하는 리소스만 읽는다(Secret 제외).
- **PVC:** 기본 StorageClass(`proxmox-zfs`, Proxmox CSI)로 만들어진다. 크기가 정해진 실제 디스크라 디스크 장애 시나리오를 그대로 돌릴 수 있다.
- **이미지:** `ghcr.io/sh1220/ngds-team08-mcp`(public). 이미지에 코드가 들어가므로 비밀값을 넣지 않는다.

### CI/CD
| 워크플로 | 트리거 | 러너 | 내용 |
|---|---|---|---|
| `ci.yml` | PR → main | GitHub 호스팅 | py_compile, `bash -n`, KG 검증(`seed_kg.py --check`), 단위 테스트, 두 차트 lint/template, docker build |
| `deploy.yml` | main push(`src/`, `catalog/`, `charts/ngds/`, `Dockerfile`, 의존성), 수동 | 호스팅(빌드·GHCR push) → 앱 러너(배포) | `helm upgrade --install ngds charts/ngds`, 태그 = 커밋 7자리 |
| `monitoring.yml` | main push(`charts/ngds-monitoring/`), 수동 | 앱 러너 + Environment `monitoring`(main만, 관리자 승인) | `helm upgrade --install ngds-monitoring`. kubeconfig는 job 동안만 임시 파일 |

배포는 `helm upgrade`로 차트 기본값을 다시 적용한다. 그래서 장애 주입으로 바꾼 limit 같은 값은 배포할 때마다 원복된다.

### 팀원 시작하기
1. 관리자에게 `kubeconfig-<이름>.yaml`을 받아 `export KUBECONFIG=...`로 지정한다. `ngds` 네임스페이스 전용이고 90일 동안 유효하다.
2. 새 클러스터가 올라오면 한 번 `make seed`를 실행한다. pgbench 테이블을 만든다. KG는 neo4j 파드의 `kg-seeder` 사이드카가 파드가 뜰 때마다 자동으로 넣으므로 따로 할 일이 없다.
3. 다른 터미널에서 `make pf`를 실행한다. neo4j 7687/7474, mcp 8000 포트 포워딩과 Prometheus·Loki용 `kubectl proxy :8001`이 열린다. 주소는 `.env.example` 참고.
4. 장애 주입: `make fault-*`, 원복: `make fault-clear`. 아래 표 참고.

### 밖에서 조회하기 (kubeconfig, 그룹 `ngds-viewers`)
팀원은 집 LAN 밖에 있으므로 Cloudflare Access TCP(`k8s.sh1220.com`)를 거쳐 API 서버에 붙는다. 권한은 **조회 전용**이다.
- 허용: 두 네임스페이스(`ngds`, `ngds-monitoring`) 똑같이 파드, 로그, 이벤트, Service, ConfigMap, PVC, Deployment·StatefulSet·ReplicaSet·DaemonSet, Job 조회. 그리고 Prometheus·Loki 프록시 GET
- 불가: Secret, exec, port-forward, 수정·삭제, 다른 네임스페이스

```bash
brew install cloudflared kubectl        # 한 번만
cloudflared access tcp --hostname k8s.sh1220.com --url 127.0.0.1:16443 &   # 처음엔 브라우저에서 메일 인증
export KUBECONFIG=~/kubeconfig-<이름>.yaml   # 관리자에게 받은 파일 (90일)
kubectl get pods                         # 기본 네임스페이스 ngds
kubectl logs deploy/mcp
kubectl -n ngds-monitoring get pods
```
Access 정책에 등록된 이메일만 터널을 통과한다.

### 관리자
```bash
make cluster-init                                  # 네임스페이스 2개·권한 (재적용 가능)
GROUP=ngds-viewers cluster/issue-kubeconfig.sh <이름> https://127.0.0.1:16443   # 조회 전용 팀원 kubeconfig (90일)
cluster/issue-kubeconfig.sh <팀원이름> [API 주소]   # 배포·exec 가능 팀원 kubeconfig (그룹 ngds-devs, 90일, 현재 미발급)
cluster/runner-setup.sh                            # 앱 러너 등록 + Environment monitoring·secret (90일마다 재실행해 kubeconfig 갱신)
```
- 프로젝트를 끝낼 때: `helm uninstall ngds-monitoring -n ngds-monitoring` 후 `kubectl delete ns ngds ngds-monitoring`, ClusterRole `ngds-prometheus`·`ngds-kube-state-metrics` 삭제.
- **경계 규칙:** 앱 러너와 팀원은 `ngds` 안의 것만 직접 설치한다. privileged인 `ngds-monitoring`은 관리자 승인을 거친 `monitoring.yml`만 배포한다. 클러스터 전역 리소스(ClusterRole, CRD 등)는 관리자만 만든다(권한상으로도 막혀 있다).

## 동작 흐름

```
STEP1 check_health   ── 고정 probe 실행 → 이상 probe를 worst-first로 (각 probe에 진입할 KG 노드 표시)
STEP2 get_diagnosis  ── Neo4j Cypher로 KG 탐색: 증상 노드 → BRANCHES_TO → 원인 노드
                        (로그의 SQLSTATE나 backend의 wait event로도 진입: sqlstate=53300, wait_event=Lock:relation)
STEP3 query_promql / query_logql ── KG가 가리킨 메트릭·로그만 원시 시계열로 조회, LLM이 이상 여부 판단
```
이 순서는 FastMCP `instructions`에 박혀 있어 클라이언트 LLM이 따르게 된다.

## 설계 결정

- **임계값은 check_health에만 있다.** 임계값은 "어디부터 볼지" 고르는 용도(ok/warn/anomaly, 점수 없음)로만
  쓴다. `query_promql`은 원시 시계열만 돌려주고, 스파이크·추세 판단은 LLM이 한다.
  KG 노드의 `gate`는 판단 기준이 아니라 참고값이다.
- **KG는 Neo4j에 있다.** `catalog/kg/*.yaml`(postgres는 `ontology.yaml`, Proxmox·하드웨어는 `infra.yaml`)이 단일 소스이고, neo4j 파드의 `kg-seeder` 사이드카가
  파드가 뜰 때마다 적재한다(`scripts/seed_kg.py --wait`). 사이드카는 mcp 이미지를 쓰므로 배포할 때마다 neo4j 파드도
  새로 떠서 바뀐 ontology가 들어간다. 적재가 끝나야 파드가 Ready가 되어 mcp가 빈 KG를 읽지 않는다.
  Neo4j는 YAML에서 언제든 다시 만들 수 있는 사본이라 emptyDir를 쓴다.
  서버는 Neo4j만 읽는다. 엣지 방향은 증상 → 원인이다.
- **4개 체인이 `app_query_latency` 노드를 공유한다.** 지연의 원인을 backend의 wait 유형으로
  감별한다: Lock이면 앱 lock 경합, CPU면 컨테이너 throttling, IO면 스토리지.
  CPU인데 throttling이 없으면 VM의 CPU steal(호스트 CPU 경쟁), steal도 없으면 호스트 CPU 열 스로틀링을 본다.
- **Proxmox·하드웨어 노드는 메트릭이 없다.** 아직 Proxmox 호스트를 수집하지 않는다. 그래서 VM 안에서 보이는
  증상(steal, 디스크 지연, PSI, 노드 NotReady)으로만 그 노드에 도달하고, 근본 원인은 "가능성 높음"으로 보고한다.
  확인 방법(호스트에서 칠 명령)은 각 노드의 `action`에 있다. 호스트 exporter를 붙이면 gate를 채운다.
- **postgres 지식은 문서의 식별자에 묶는다.** 노드마다 `sqlstates`(에러 코드), `wait_events`(`Type:Name`),
  `refs`(PG16 문서 링크)를 단다. 문서 본문을 넣는 대신 로그·메트릭에 실제로 찍히는 코드와 이름으로 노드를 찾게 한다.
  `log_line_prefix = '%m [%p] %e '`라서 로그 줄마다 SQLSTATE가 있다(`... [123] 53300 FATAL: ...`).
  `catalog/pg/errcodes.txt`(PG16 원본)의 코드 261개는 전부 `(:ErrorCode)`로 적재되어, KG에 노드가 없는 코드도 이름과 클래스를 알려 주고
  같은 클래스(앞 두 자리)의 노드를 제안한다. 코드·wait event 형식·문서 버전은 `seed_kg.py --check`가 검사한다.
- **exporter 연결에 `lock_timeout=1s`를 건다.** DDL이 ACCESS EXCLUSIVE를 기다리면 같은 테이블의 모든 쿼리가 그 뒤에 서는데,
  exporter의 `pg_stat_user_tables` 수집도 예외가 아니어서 스크레이프 전체가 타임아웃되고 pg 메트릭이 전부 사라졌다(로컬 재현).
  timeout을 걸면 그 수집기만 55P03으로 실패하고 `pg_up`과 락 대기 메트릭은 계속 나온다.
- **네트워크·스토리지 연결(CSI) 장애는 VM과 k8s에서 보이는 증상으로 들어간다.** TCP 재전송·인터페이스 오류·conntrack(VM)과
  Pending/ContainerCreating(k8s)에서 conntrack 포화, MTU, Proxmox 브리지 포화, NIC 고장, 볼륨 zone 충돌, CSI attach 실패로 내려간다.
  파드 이벤트(FailedAttachVolume 등)는 Prometheus에 없어서 `kubectl describe`가 `action`에 있다.
- **클러스터는 만들지 않는다.** 현재 kubeconfig context의 클러스터에 `helm install`만 한다.
- **옵저버빌리티 스택은 서브차트 없이 평이한 매니페스트로 둔다.** 전부 단일 replica다.
- **postgres_exporter는 사이드카다.** 그래서 앱 메트릭에 `pod=postgres-0` 라벨이 붙어 다른 계층과 같은 키로 조회된다.
- **kubelet/cAdvisor는 노드 :10250에 직접 붙어 scrape한다.** `nodes/metrics` 권한만 쓴다. API 서버 프록시(`nodes/proxy`)는 kubelet exec까지 열려서 쓰지 않는다.
- **MCP tool은 전부 read-only다.**

## 다른 클러스터에 설치할 때
홈랩에서는 이미 맞춰져 있다(amd64, GHCR public, 기본 StorageClass가 CSI, 네임스페이스와 권한은 `make cluster-init`).
다른 클러스터에서는 다음을 확인한다.
- 노드 아키텍처
- 기본 StorageClass
- ClusterRole 생성 권한(수집기 차트)
- Pod Security: `ngds-monitoring`은 privileged여야 한다
- 기존 node-exporter와의 9100 포트 충돌. 충돌하면 `nodeExporter.enabled=false`

## 사용법

```bash
make image    # (직접 테스트할 때) amd64 빌드 + GHCR push. 평소에는 main 머지 시 CI가 한다
make up       # helm upgrade --install ngds (KG는 사이드카가 적재) + pgbench 테이블 생성
make pf       # (별도 터미널) neo4j 7687/7474, mcp 8000, kubectl proxy 8001(Prometheus·Loki)
```
MCP 클라이언트 연결:
- HTTP(클러스터 안 서버): `http://localhost:8000/mcp`
- stdio(로컬 서버, `make pf` 필요): `cp .env.example .env` 후
  `claude mcp add semantic-obs -- uv --directory <repo> run python src/server.py`

그 외 타깃:
- `make mcp-dev [TRANSPORT=http]`: 로컬 서버 실행
- `make status`: 파드 상태 확인
- `make down`: 릴리스와 PVC 삭제
- `make kg-check`: ontology 검증 (Neo4j 불필요, CI와 같은 검사)
- `make kg-reseed`: 배포 없이 KG 다시 적재 (neo4j 파드 재생성)
- `uv run python -m unittest discover -s tests`: 단위 테스트. KG 검증기(`test_kg.py`), 장애 주입 tool(`test_faults.py`, 클러스터 없이 k8s 클라이언트를 mock)

## 장애 주입 (`eval/scenarios.md` 참고)

| 명령 | 하는 일 | 기대 근본 원인 |
|---|---|---|
| `make fault-oom` | memory limit 256Mi로 축소 + `work_mem` 큰 정렬 | container: 메모리 limit |
| `make fault-cpu` | CPU limit 100m + CPU 쿼리 8개 동시 실행 | container: CPU throttling |
| `make fault-disk [MODE=inodes]` | PVC를 컨테이너 안에서 가득 채움 + 쓰기 부하 | node/storage: 공간 또는 inode 부족 |
| `make fault-lock` | 긴 트랜잭션 1개 + 핫 row 경합 클라이언트 10개 | application: lock 경합 |
| `make fault-clear` | 부하 파드 삭제, 채운 파일 삭제, 차트 기본값 복원 | |

다음 시나리오 전에 5분 이상 기다린다. 기본 window가 5m이라 이전 장애 신호가 남는다.

### MCP tool로 장애 주입

MCP 클라이언트에서도 같은 장애를 넣고 뺄 수 있다. 통제된 실험용이다.

| tool | 하는 일 |
|---|---|
| `inject_fault(kind, confirm, disk_mode)` | `kind`: `oom`·`cpu`·`disk`·`lock` (위 `make fault-*`와 동작이 같다). `confirm=true`가 아니면 할 일만 설명하고 거부한다. `disk_mode`: `bytes`(기본)·`inodes`, 볼륨 여유가 5GB를 넘으면 거부 |
| `clear_faults()` | 부하 파드(`fault=load`) 삭제, 채운 파일 삭제, postgres limit을 차트 기본값으로 복원, postgres-0 Ready 대기, 남은 클라이언트 연결 종료 |
| `fault_status()` | 현재 postgres limit과 기본값 비교, 부하 파드, 채운 파일 유무 |

- 켜고 끄기: `mcp.faultTools` (기본 `true`). `false`면 tool이 등록되지 않고, mcp 파드는 기본 SA에 토큰도 마운트하지 않는다.
- 인증: `inject_fault`·`clear_faults`는 요청에 유효한 Cloudflare Access JWT(`Cf-Access-Jwt-Assertion` 헤더)가 있을 때만 돈다. 즉 `https://mcp.sh1220.com/mcp`를 거친 호출만 된다. `https://sh1220.cloudflareaccess.com/cdn-cgi/access/certs`의 키로 RS256 서명을 검증하고 `iss`·`exp`·`aud`(= `mcp.accessAud`, mcp.sh1220.com Access 앱의 AUD 태그)와 `email` 클레임을 본다. `accessAud`가 비면 inject/clear는 전부 거부한다. `mcp.faultAllowedEmails`(쉼표 목록, 선택)를 넣으면 그 이메일만 허용한다. 호출자는 mcp 파드 로그에 남는다. `fault_status`와 조회 tool 9개는 헤더 없이 된다(stdio, port-forward도 가능).
- helm을 쓰지 않는다. SA `mcp`로 postgres StatefulSet의 컨테이너 limit만 strategic merge patch하고 rollout을 기다린다. 복원값은 차트가 넣는 `PG_DEFAULT_CPU_LIMIT`·`PG_DEFAULT_MEM_LIMIT`(= `postgres.resources.limits`)이다.
- SA·Role은 차트가 만들지 않는다(앱 러너 `ngds-ci`는 RBAC를 못 만든다). `faultTools: true`로 배포하기 전에 관리자가 `make cluster-init`로 `cluster/namespace-rbac.yaml`의 SA `mcp`·Role `ngds-mcp-faults`를 먼저 적용해야 한다. SA가 없으면 mcp 파드가 생성되지 않는다.
- 같은 `make cluster-init`가 ValidatingAdmissionPolicy `ngds-mcp-load-pods`(k8s 1.30+)도 적용한다. SA `mcp`는 이름 `pgload-*`, 라벨 `fault=load`, `postgres:16` 컨테이너 하나, 볼륨 없음, `automountServiceAccountToken: false`, host 네임스페이스 없음, Secret 참조 env 없음인 파드만 만들 수 있다.
- `make fault-*`로 넣은 장애는 `make fault-clear`로 뺀다. 스크립트는 helm 값을 바꾸므로 mcp 파드의 `PG_DEFAULT_*`도 같이 바뀐다.

## 파일 설명

### 루트
| 파일 | 용도 |
|---|---|
| `Makefile` | `image`, `deploy`, `seed`, `kg-check`, `kg-reseed`, `up`, `pf`, `mcp-dev`, `fault-*`, `status`, `down` |
| `pyproject.toml`, `uv.lock` | Python 의존성(fastmcp, neo4j, httpx, pyyaml, python-dotenv, kubernetes, pyjwt). lock으로 이미지 빌드를 재현 |
| `Dockerfile` | python:3.13-slim + uv, 비루트 유저, `/health` HEALTHCHECK. `python src/server.py`로 직접 실행 |
| `.env.example` | 로컬 실행용 백엔드 주소와 대상 namespace/pod/mountpoint |

### `src/` — MCP 서버
| 파일 | 용도 |
|---|---|
| `server.py` | FastMCP 인스턴스, `instructions`(STEP 순서), 조회 tool 9개 + 장애 주입 tool 3개(`ENABLE_FAULT_TOOLS=true`일 때만), `/health`. `get_diagnosis`의 Cypher도 여기 있다 |
| `faults.py` | 장애 주입 구현. Kubernetes API(in-cluster SA)로 StatefulSet 패치, postgres-0 exec, 부하 파드 생성·삭제 |
| `access.py` | 장애 주입 tool의 Cloudflare Access JWT 검증(JWKS 캐시, `iss`·`exp`·`aud`·`email` 필수, 선택적 이메일 허용 목록) |
| `health.py` | `check_health` 구현. probe를 병렬 실행하고 임계값으로 ok/warn/anomaly 판정, 이상 probe 정렬 |
| `catalog.py` | catalog YAML 로드, 플레이스홀더(`{namespace}{pod}{container}{window}{mountpoint}`) 치환 |
| `prom_client.py` | Prometheus instant / range 쿼리 |
| `loki_client.py` | Loki 로그 조회와 라인 수 집계 |
| `neo4j_client.py` | Neo4j 드라이버와 읽기 쿼리 |
| `config.py` | 환경변수 로딩 |

### `catalog/` — 쿼리와 지식 (코드와 분리)
| 파일 | 용도 |
|---|---|
| `metrics/node.yaml` | node-exporter: 파일시스템 여유 공간·inode, 노드 CPU. postgres가 올라간 VM만(`kube_pod_info` 조인, `node` 라벨): CPU steal, 디스크 쓰기 지연, 메모리, PSI(CPU·IO·메모리 압박), TCP 재전송률, NIC 오류·drop, conntrack 사용률 |
| `metrics/kubernetes.yaml` | kube-state-metrics: 재시작, OOMKilled, NotReady, Pending, 컨테이너 waiting 사유, postgres 노드 NotReady·Unknown, DiskPressure, MemoryPressure. kubelet: PVC 여유 공간·inode |
| `metrics/container.yaml` | cAdvisor: 메모리/limit 비율, CFS throttle 비율, CPU 사용량·limit |
| `metrics/application.yaml` | postgres_exporter: up, active·blocked backend, wait 유형·이벤트별 backend, 최장 쿼리·트랜잭션, deadlock, 모드별 락 대기(ACCESS EXCLUSIVE), TPS, 연결 사용률·idle·idle in transaction, checkpoint 요청, pg_wal 크기, 아카이브 실패, 비활성 slot·prepared xact, temp 파일, dead row 비율, autovacuum, XID age·oldest xmin |
| `logs/application.yaml` | LogQL: crash, 연결 끊김, No space, I/O error, checkpoint, deadlock, lock wait, slow query, ERROR, SQLSTATE가 붙은 ERROR/FATAL/PANIC, 연결 슬롯 고갈(53300), ACCESS EXCLUSIVE 대기, temp 파일, wraparound |
| `health_probes.yaml` | check_health가 돌리는 probe 목록: 참조하는 metric/log, 임계값, 진입할 KG 노드 |
| `kg/ontology.yaml` | KG: postgres on k8s. 노드(gate, 확인할 metric/log, note, action, terminal, sqlstates, wait_events, refs)와 branches(증상→원인). PG 체인: 연결 슬롯 고갈(idle in transaction, 연결 누수), DDL 락 큐, WAL(max_wal_size, slot·아카이브로 쌓인 WAL), temp 파일, bloat·autovacuum·wraparound |
| `kg/infra.yaml` | KG: VM 아래 계층. VM 안 증상(steal, 디스크 지연, 메모리 압박, 노드 NotReady)에서 Proxmox 호스트(CPU 경쟁, ZFS 풀 혼잡·가득 참, 메모리 오버커밋, VM 정지)와 하드웨어(열 스로틀링, 디스크 고장, 호스트 다운) 원인으로. 네트워크(conntrack, MTU, 브리지 포화, NIC)와 스토리지 연결(볼륨 zone 충돌, Proxmox CSI attach 실패) |
| `pg/errcodes.txt` | PostgreSQL 16(REL_16_STABLE) `src/backend/utils/errcodes.txt` 원본. SQLSTATE 검증과 `(:ErrorCode)` 적재에 쓴다 |

### `scripts/`
| 파일 | 용도 |
|---|---|
| `seed_kg.py` | ontology 검증(없는 id 참조, 중복 id, 필수 필드·layer, gate 형식, 막다른 노드, 도달 불가 노드, 근본 원인까지 경로) , SQLSTATE·wait event·문서 링크(PG16) 검증 후 Neo4j를 비우고 다시 적재(DiagNode, Metric, ErrorCode, WaitEvent). 한 트랜잭션이라 읽는 쪽은 빈 KG를 보지 않는다. `--check`는 검증만(Neo4j 불필요), `--wait [초]`는 연결될 때까지 재시도 |
| `faults/_common.sh` | 공통 함수: psql/exec, pgbench 초기화, helm 값 패치, 부하 파드 생성 |
| `faults/oom.sh`, `cpu_throttle.sh`, `disk_pressure.sh`, `lock_contention.sh` | 장애 4종 주입 |
| `faults/clear.sh` | 장애 원복 |

### `charts/ngds/` (앱, `ngds`)
| 파일 | 용도 |
|---|---|
| `Chart.yaml`, `values.yaml` | 차트 정의. 이미지, 접속정보, 비밀번호, retention, 리소스 limit, PVC 크기 |
| `templates/postgres.yaml` | postgres StatefulSet(PVC, uid 999로 실행) + exporter 사이드카(`lock_timeout` 1초), Service, ConfigMap(로그 설정·SQLSTATE prefix, exporter 커스텀 쿼리). ConfigMap이 바뀌면 checksum으로 파드가 다시 뜬다 |
| `templates/neo4j.yaml` | Neo4j Community 단일 파드 + `kg-seeder` 사이드카(mcp 이미지, uid 10001). 파드가 뜰 때마다 KG를 적재하고, 끝나야 Ready. 그래서 emptyDir를 쓴다 |
| `templates/mcp.yaml` | MCP 서버 Deployment + Service |

### `charts/ngds-monitoring/` (수집기, `ngds-monitoring`)
| 파일 | 용도 |
|---|---|
| `values.yaml` | `targetNamespace`(수집 대상 앱 네임스페이스), 이미지, retention |
| `templates/prometheus.yaml` | Prometheus + ClusterRole(조회 전용). 두 네임스페이스의 annotation 파드, kubelet, cAdvisor(노드 :10250 직접)를 scrape |
| `templates/loki.yaml` | Loki single-binary, filesystem 스토리지 |
| `templates/promtail.yaml` | promtail DaemonSet. `/var/log/pods/ngds_*`를 tail하고 경로에서 라벨을 뽑는다 |
| `templates/exporters.yaml` | node-exporter, kube-state-metrics (on/off 가능) |

### `cluster/` (관리자)
| 파일 | 용도 |
|---|---|
| `namespace-rbac.yaml` | 네임스페이스 2개(PSA 라벨), 팀원(`ngds-devs`)·앱 러너(`ngds-ci`) Role, MCP 장애 주입용 SA `mcp`·Role `ngds-mcp-faults`·ValidatingAdmissionPolicy `ngds-mcp-load-pods` |
| `issue-kubeconfig.sh` | CSR API로 90일 kubeconfig 발급 |
| `runner-setup.sh` | 앱 러너 LXC 112 등록·kubeconfig 갱신 |

### `eval/`
| 파일 | 용도 |
|---|---|
| `scenarios.md` | 장애별 주입 명령, 기대 근본 원인 계층·KG 경로·근거 지표, 수동 확인 절차 |

### `tests/`
| 파일 | 용도 |
|---|---|
| `test_kg.py` | KG 검증기 테스트: 실제 ontology가 통과하는지, 일부러 망가뜨린 ontology(오타 id, 중복, 막다른 노드, 고립 노드, 순환, 없는 SQLSTATE, 잘못된 wait event·문서 버전)를 잡는지, errcodes 파싱 |
| `test_faults.py` | 장애 주입 tool 테스트 (k8s 클라이언트 mock) |
