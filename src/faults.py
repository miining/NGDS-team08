"""Fault injection over the Kubernetes API — same behavior as scripts/faults/*.sh.

Registered as MCP tools only when ENABLE_FAULT_TOOLS=true (server.py). Runs as the pod's
ServiceAccount `mcp` (Role ngds-mcp-faults in cluster/namespace-rbac.yaml). Instead of helm it
patches the postgres StatefulSet directly, so the server never needs helm release Secrets.
"""
import threading
import time
from functools import cache

from kubernetes import client
from kubernetes import config as kube_config
from kubernetes.client import ApiException
from kubernetes.stream import stream

import config

NS = config.TARGET_NAMESPACE
STS, PG_POD, PG = "postgres", "postgres-0", "postgres"  # statefulset, pod, container
PG_IMAGE = "postgres:16"
PG_ENV = {"PGHOST": "postgres", "PGUSER": "postgres", "PGPASSWORD": "postgres", "PGDATABASE": "app"}
DATA = "/var/lib/postgresql/data"
MAX_FILL_GB = 5
DEFAULT_LIMITS = {"cpu": config.PG_DEFAULT_CPU_LIMIT, "memory": config.PG_DEFAULT_MEM_LIMIT}
_busy = threading.Lock()  # one inject/clear at a time

LOCK_SQL = r"""\set a random(1, 4)
\set b random(1, 4)
BEGIN;
UPDATE pgbench_accounts SET abalance = abalance + 1 WHERE aid = :a;
SELECT pg_sleep(0.5);
UPDATE pgbench_accounts SET abalance = abalance - 1 WHERE aid = :b;
END;"""

FAULTS = {
    "oom": {
        "plan": "set the postgres container memory limit to 256Mi (postgres-0 restarts), then start load pod "
                "pgload-oom running memory-heavy sorts (work_mem 1GB)",
        "limits": {"memory": "256Mi"},
        "pods": {"pgload-oom": """
for i in 1 2 3; do
  echo "== memory-heavy sort round $i"
  psql -c "SET work_mem = '1GB'; SELECT count(*) FROM (SELECT g, md5(g::text) m FROM generate_series(1, 6000000) g ORDER BY m) s;" || true
  sleep 40
  until pg_isready -q; do sleep 2; done
done
echo done; sleep 3600"""},
        "expect": "Expect: OOMKilled + restarts within ~1 min. Root cause: container memory limit.",
    },
    "cpu": {
        "plan": "set the postgres CPU limit to 100m (postgres-0 restarts), then start load pod pgload-cpu "
                "running 8 concurrent CPU-heavy pgbench clients",
        "limits": {"cpu": "100m"},
        "pods": {"pgload-cpu": """
cat > /tmp/cpu.sql <<SQL
SELECT count(*) FROM generate_series(1, 300000) g WHERE md5(g::text) LIKE 'a%';
SQL
pgbench -n -c 8 -j 2 -T 1800 -f /tmp/cpu.sql -P 30"""},
        "expect": "Expect: throttle ratio > 0.25, active backends on CPU, long queries within ~2 min. "
                  "Root cause: container CPU limit.",
    },
    "disk": {
        "plan": "fill the postgres data volume (PVC) from inside the container ({mode}; refuses if it has more "
                f"than {MAX_FILL_GB}GB free), then start write load pod pgload-disk",
        "pods": {"pgload-disk": """
until pgbench -n -c 4 -j 2 -T 1800 -P 30; do sleep 5; until pg_isready -q; do sleep 2; done; done"""},
        "expect": "Expect: write failures (No space left on device), possibly PANIC/restart. Root cause: storage ({mode}).",
    },
    "lock": {
        "plan": "start load pod pgload-lock-holder (long transaction holding a hot row) and pgload-lock "
                "(10 pgbench clients updating hot rows in random order)",
        "pods": {
            "pgload-lock-holder": 'psql -c "BEGIN; UPDATE pgbench_accounts SET abalance = abalance WHERE aid = 1; '
                                  'SELECT pg_sleep(1800); COMMIT;"',
            "pgload-lock": f"""
cat > /tmp/lock.sql <<SQL
{LOCK_SQL}
SQL
pgbench -n -c 10 -j 2 -T 1800 -f /tmp/lock.sql --max-tries=100 -P 30""",
        },
        "expect": "Expect: blocked backends, lock-wait + deadlock logs within ~1 min. "
                  "Root cause: application lock contention.",
    },
}

FILL = {  # leave ~4MB so the next WAL segment (16MB) / relation extension fails
    "bytes": "dd if=/dev/zero of={data}/_fault_fill bs=1M count={mb} status=none; df -h {data}",
    "inodes": "mkdir -p {data}/_fault_inodes && cd {data}/_fault_inodes && "
              "(seq 1 2000000 | xargs touch 2>/dev/null || true); df -i {data}",
}


@cache
def _api():
    try:
        kube_config.load_incluster_config()
    except kube_config.ConfigException:
        kube_config.load_kube_config()  # local `make mcp-dev`: current kubeconfig context
    return client.CoreV1Api(), client.AppsV1Api()


def _exec(*cmd: str, timeout: int = 900) -> str:
    """kubectl exec postgres-0 -c postgres -- cmd; returns stdout, raises on non-zero exit."""
    _api()
    # own CoreV1Api: stream() swaps the transport of the client it is given
    ws = stream(client.CoreV1Api().connect_get_namespaced_pod_exec, PG_POD, NS, container=PG,
                command=list(cmd), stdout=True, stderr=True, stdin=False, tty=False, _preload_content=False)
    ws.run_forever(timeout=timeout)
    if ws.is_open():
        ws.close()
        raise TimeoutError(f"exec {cmd} timed out after {timeout}s")
    out, err, rc = ws.read_stdout().strip(), ws.read_stderr().strip(), ws.returncode
    if rc != 0:
        raise RuntimeError(f"exec {cmd} failed (rc={rc}): {err or out}")
    return out


def _psql(sql: str) -> str:
    return _exec("psql", "-U", PG_ENV["PGUSER"], "-d", PG_ENV["PGDATABASE"], "-tAc", sql)


def _wait(check, what: str, timeout: int = 180) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(2)


def _pod(name: str):
    try:
        return _api()[0].read_namespaced_pod(name, NS)
    except ApiException as e:
        if e.status == 404:
            return None
        raise


def _pg_ready() -> bool:
    pod = _pod(PG_POD)
    return bool(pod and any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or []))


def _rolled_out() -> bool:  # same checks as `kubectl rollout status sts/postgres`
    s = _api()[1].read_namespaced_stateful_set(STS, NS)
    st = s.status
    return ((st.observed_generation or 0) >= s.metadata.generation
            and (st.ready_replicas or 0) >= s.spec.replicas
            and st.update_revision == st.current_revision)


def _set_limits(limits: dict) -> None:
    """Strategic-merge patch of the postgres container limits; postgres-0 is recreated."""
    body = {"spec": {"template": {"spec": {"containers": [{"name": PG, "resources": {"limits": limits}}]}}}}
    _api()[1].patch_namespaced_stateful_set(STS, NS, body, _content_type="application/strategic-merge-patch+json")
    _wait(_rolled_out, "sts/postgres rollout")
    _wait(_pg_ready, "postgres-0 Ready")


def _ensure_pgbench() -> None:
    _wait(_pg_ready, "postgres-0 Ready")
    if not _psql("select to_regclass('pgbench_accounts')"):
        _exec("pgbench", "-U", PG_ENV["PGUSER"], "-i", "-s", "5", "-q", PG_ENV["PGDATABASE"])


def _delete_pods(names: list[str]) -> None:
    for n in names:
        try:
            _api()[0].delete_namespaced_pod(n, NS)
        except ApiException as e:
            if e.status != 404:
                raise
    for n in names:
        _wait(lambda n=n: _pod(n) is None, f"pod {n} deleted")


def _load_pod(name: str, script: str) -> str:
    """Client load in its own pod (label fault=load), restricted-PSA compliant like _common.sh."""
    _delete_pods([name])
    _api()[0].create_namespaced_pod(NS, client.V1Pod.from_dict({
        "metadata": {"name": name, "labels": {"fault": "load"}},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 999, "runAsGroup": 999,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": name,
                "image": PG_IMAGE,
                "command": ["sh", "-c", f"until pg_isready -q; do sleep 2; done; {script}"],
                "env": [{"name": k, "value": v} for k, v in PG_ENV.items()],
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
            }],
        },
    }))
    return f"load pod {name} started (logs: kubectl -n {NS} logs -f {name})"


def inject(kind: str, confirm: bool = False, disk_mode: str = "bytes") -> dict:
    f = FAULTS[kind]
    if disk_mode not in FILL:
        return {"error": f"disk_mode must be one of {list(FILL)}"}
    plan = f["plan"].format(mode=disk_mode)
    if not confirm:
        return {"refused": True, "kind": kind, "would_do": plan,
                "hint": "This changes the live cluster. Call again with confirm=true to proceed."}
    if not _busy.acquire(blocking=False):
        return {"error": "another inject_fault/clear_faults call is still running"}
    try:
        _ensure_pgbench()
        done = []
        if "limits" in f:
            _set_limits(f["limits"])
            done.append(f"postgres limits patched {f['limits']}; postgres-0 restarted and Ready")
        if kind == "disk":
            avail_kb = int(_exec("sh", "-c", f"df -k --output=avail {DATA} | tail -1"))
            if avail_kb > MAX_FILL_GB * 1024 * 1024:
                return {"refused": True, "kind": kind,
                        "reason": f"data volume has {avail_kb // 1024 // 1024}GB free (> {MAX_FILL_GB}GB), "
                                  "probably the node's disk. Use a storage class with a real sized volume."}
            done.append(_exec("sh", "-c", FILL[disk_mode].format(data=DATA, mb=avail_kb // 1024 - 4)))
        done += [_load_pod(name, script) for name, script in f["pods"].items()]
        return {"kind": kind, "done": done, "expect": f["expect"].format(mode=disk_mode),
                "next": "Call clear_faults when the experiment is over."}
    finally:
        _busy.release()


def clear() -> dict:
    if not _busy.acquire(blocking=False):
        return {"error": "another inject_fault/clear_faults call is still running"}
    try:
        names = [p.metadata.name for p in _api()[0].list_namespaced_pod(NS, label_selector="fault=load").items]
        _delete_pods(names)
        done = [f"deleted load pods: {names or 'none'}"]
        try:  # like clear.sh: `|| true`
            _exec("rm", "-rf", f"{DATA}/_fault_fill", f"{DATA}/_fault_inodes")
            done.append("removed _fault_fill/_fault_inodes")
        except Exception as e:
            done.append(f"fill file removal failed (ignored): {e}")
        _set_limits(DEFAULT_LIMITS)
        done.append(f"postgres limits restored to chart defaults {DEFAULT_LIMITS}; postgres-0 Ready")
        try:
            _psql("select pg_terminate_backend(pid) from pg_stat_activity "
                  "where backend_type='client backend' and pid <> pg_backend_pid()")
            done.append("terminated leftover client backends")
        except Exception as e:
            done.append(f"terminating client backends failed (ignored): {e}")
        return {"cleared": True, "done": done,
                "next": "Wait ~5 minutes before diagnosing: the default 5m window still holds the previous fault."}
    finally:
        _busy.release()


def status() -> dict:
    core, apps = _api()
    sts = apps.read_namespaced_stateful_set(STS, NS)
    c = next(c for c in sts.spec.template.spec.containers if c.name == PG)
    limits = dict((c.resources and c.resources.limits) or {})
    pods = core.list_namespaced_pod(NS, label_selector="fault=load").items
    try:
        fill = _exec("sh", "-c", f"ls -d {DATA}/_fault_fill {DATA}/_fault_inodes 2>/dev/null || true").split()
    except Exception as e:
        fill = f"unknown ({e})"
    modified = any(limits.get(k) != v for k, v in DEFAULT_LIMITS.items())
    return {"fault_active": bool(modified or pods or fill),
            "postgres_limits": limits, "chart_defaults": DEFAULT_LIMITS, "limits_modified": modified,
            "load_pods": [{"name": p.metadata.name, "phase": p.status.phase} for p in pods],
            "fill_files": fill}
