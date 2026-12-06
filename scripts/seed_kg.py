"""Load the KG (every catalog/kg/*.yaml) into Neo4j. Validates it against the catalog first.

    python scripts/seed_kg.py              validate, then wipe + reload in one transaction
    python scripts/seed_kg.py --check      validate only, no Neo4j needed (CI runs this)
    python scripts/seed_kg.py --wait [S]   retry the connection for up to S seconds (default 300)
                                           before loading (kg-seeder sidecar in the neo4j pod)
"""
import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import catalog  # noqa: E402
from config import CATALOG_DIR  # noqa: E402

# bottom to top: hardware -> hypervisor (Proxmox host) -> node (VM) -> kubernetes -> container -> application
LAYERS = ("hardware", "hypervisor", "node", "kubernetes", "container", "application")
GATE_OPS = (">", "<")
# wait_event_type values of pg_stat_activity (PG16 monitoring-stats, wait event tables)
WAIT_EVENT_TYPES = ("Activity", "BufferPin", "Client", "Extension", "IO", "IPC", "Lock", "LWLock", "Timeout")
# refs to the PostgreSQL manual must match the server version (postgres:16)
PG_DOCS = "https://www.postgresql.org/docs/16/"
_ERRCODE_RE = re.compile(r"^([0-9A-Z]{5})\s+([EWS])\s+(\S+)(?:\s+(\S+))?\s*$")


def load_nodes() -> list[dict]:
    """All nodes of every catalog/kg/*.yaml (ontology.yaml: postgres on k8s, infra.yaml: Proxmox/hardware)."""
    nodes = []
    for path in sorted((CATALOG_DIR / "kg").glob("*.yaml")):
        nodes += yaml.safe_load(path.read_text()).get("nodes") or []
    return nodes


def load_errcodes() -> dict[str, dict]:
    """SQLSTATE -> {name, class, class_name} from catalog/pg/errcodes.txt (PostgreSQL 16)."""
    codes, class_name = {}, ""
    for line in (CATALOG_DIR / "pg" / "errcodes.txt").read_text().splitlines():
        if line.startswith("Section:"):
            # "Section: Class 53 - Insufficient Resources"
            class_name = line.split(" - ", 1)[-1].strip()
            continue
        m = _ERRCODE_RE.match(line)
        if m and m.group(1) not in codes:  # later lines without a spec name are aliases
            code = m.group(1)
            codes[code] = {"name": m.group(4) or m.group(3).removeprefix("ERRCODE_").lower(),
                           "class": code[:2], "class_name": class_name, "kind": m.group(2)}
    return codes


def _threshold_errors(where: str, t: dict) -> list[str]:
    if t.get("op") not in GATE_OPS:
        return [f"{where}: op must be one of {GATE_OPS}, got {t.get('op')!r}"]
    warn, anomaly = t.get("warn"), t.get("anomaly")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (warn, anomaly)):
        return [f"{where}: warn and anomaly must be numbers"]
    # anomaly must be at least as far past the threshold as warn
    if (t["op"] == ">" and warn > anomaly) or (t["op"] == "<" and warn < anomaly):
        return [f"{where}: warn {warn} is past anomaly {anomaly} for op {t['op']!r}"]
    return []


def validate(nodes: list[dict]) -> list[str]:
    """Return every problem found in the ontology (empty list = ok)."""
    errors = []
    metrics, logs = catalog.metrics(), catalog.log_queries()
    probes = catalog.health_probes()
    errcodes = load_errcodes()

    counts = Counter(n.get("id") for n in nodes)
    errors += [f"duplicate node id {i!r}" for i, c in counts.items() if c > 1]
    ids = {i for i in counts if i}

    for n in nodes:
        nid = n.get("id") or "<node without id>"
        for field in ("id", "title", "layer"):
            if not n.get(field):
                errors.append(f"{nid}: missing {field}")
        if n.get("layer") and n["layer"] not in LAYERS:
            errors.append(f"{nid}: unknown layer {n['layer']!r} (one of {LAYERS})")

        gate = n.get("gate") or {}
        if gate:
            if ("metric" in gate) == ("log" in gate):
                errors.append(f"{nid}: gate needs exactly one of metric or log")
            errors += _threshold_errors(f"{nid}: gate", gate)
        for m in n.get("metrics", []) + ([gate["metric"]] if "metric" in gate else []):
            if m not in metrics:
                errors.append(f"{nid}: unknown metric {m}")
        for q in n.get("logs", []) + ([gate["log"]] if "log" in gate else []):
            if q not in logs:
                errors.append(f"{nid}: unknown log query {q}")

        for code in n.get("sqlstates", []):
            if code not in errcodes:
                errors.append(f"{nid}: unknown SQLSTATE {code!r} (not in catalog/pg/errcodes.txt)")
        for ev in n.get("wait_events", []):
            etype, _, ename = str(ev).partition(":")
            if etype not in WAIT_EVENT_TYPES or not ename:
                errors.append(f"{nid}: wait event {ev!r} must be 'Type:Name' with Type one of {WAIT_EVENT_TYPES}")
        for ref in n.get("refs", []):
            if not str(ref).startswith("https://"):
                errors.append(f"{nid}: ref {ref!r} is not an https URL")
            elif "postgresql.org/docs/" in ref and not ref.startswith(PG_DOCS):
                errors.append(f"{nid}: ref {ref!r} must point at the version-16 manual ({PG_DOCS})")

        branches = n.get("branches", [])
        if n.get("terminal") and branches:
            errors.append(f"{nid}: terminal (root cause) node must not branch")
        if not n.get("terminal") and not branches:
            errors.append(f"{nid}: dead end (not terminal and no branches)")
        for b in branches:
            if b.get("to") not in ids:
                errors.append(f"{nid}: branch to unknown node {b.get('to')}")
            if not b.get("when"):
                errors.append(f"{nid}: branch to {b.get('to')} has no 'when'")

    for p in probes:
        pid = f"probe {p.get('id')}"
        if p.get("enters_node") not in ids:
            errors.append(f"{pid}: enters unknown node {p.get('enters_node')}")
        if p.get("layer") not in LAYERS:
            errors.append(f"{pid}: unknown layer {p.get('layer')!r}")
        if ("metric" in p) == ("log" in p):
            errors.append(f"{pid}: needs exactly one of metric or log")
        elif p.get("metric", p.get("log")) not in (metrics if "metric" in p else logs):
            errors.append(f"{pid}: unknown signal {p.get('metric', p.get('log'))}")
        errors += _threshold_errors(f"{pid}: threshold", p.get("threshold") or {})

    # every node must be reachable from an entry point, and every node must lead to a root cause
    children = {n.get("id"): [b.get("to") for b in n.get("branches", [])] for n in nodes}
    entries = {n.get("id") for n in nodes if n.get("entry")} | {p.get("enters_node") for p in probes}
    targets = {t for ts in children.values() for t in ts}
    for i in sorted(ids - entries - targets):
        errors.append(f"{i}: unreachable (not an entry point and no branch leads here)")
    reaches_root = {n.get("id") for n in nodes if n.get("terminal")}
    changed = True
    while changed:
        changed = False
        for i, ts in children.items():
            if i not in reaches_root and any(t in reaches_root for t in ts):
                reaches_root.add(i)
                changed = True
    for i in sorted(ids - reaches_root):
        errors.append(f"{i}: no path to a terminal (root cause) node")
    return errors


def graph_rows(nodes: list[dict]) -> dict:
    """Rows for the Cypher UNWINDs: DiagNode properties, BRANCHES_TO edges, Metric -[:ENTERS]-> edges,
    every SQLSTATE as ErrorCode, and the ErrorCode/WaitEvent -[:INDICATES]-> DiagNode edges."""
    metrics, logs = catalog.metrics(), catalog.log_queries()
    diag = [{
        "id": n["id"], "title": n["title"], "layer": n["layer"],
        "gate": json.dumps(n["gate"]) if n.get("gate") else None,
        "metrics": n.get("metrics", []), "logs": n.get("logs", []), "action": n.get("action"),
        "terminal": bool(n.get("terminal")), "note": (n.get("note") or "").strip(),
        "entry": bool(n.get("entry")), "symptoms": n.get("symptoms", []),
        "sqlstates": n.get("sqlstates", []), "wait_events": n.get("wait_events", []), "refs": n.get("refs", []),
    } for n in nodes]
    branches = [{"a": n["id"], "b": b["to"], "when": b["when"]} for n in nodes for b in n.get("branches", [])]

    # metric -> entry index: every signal an entry node checks, plus every health probe's signal
    enters = set()
    for n in nodes:
        if n.get("entry"):
            gate = n.get("gate", {})
            for sig in n.get("metrics", []) + n.get("logs", []) + [gate.get("metric"), gate.get("log")]:
                if sig:
                    enters.add((sig, n["id"]))
    for p in catalog.health_probes():
        enters.add((p.get("metric") or p["log"], p["enters_node"]))
    enter_rows = [{"sig": sig, "node": node_id,
                   "layer": (metrics.get(sig) or logs[sig])["layer"],
                   "kind": "metric" if sig in metrics else "log"} for sig, node_id in sorted(enters)]
    errcodes = [{"id": code, **meta} for code, meta in load_errcodes().items()]
    code_edges = [{"code": c, "node": n["id"]} for n in nodes for c in n.get("sqlstates", [])]
    wait_edges = [{"id": ev, "type": ev.split(":", 1)[0], "name": ev.split(":", 1)[1], "node": n["id"]}
                  for n in nodes for ev in n.get("wait_events", [])]
    return {"diag": diag, "branches": branches, "enters": enter_rows,
            "errcodes": errcodes, "code_edges": code_edges, "wait_edges": wait_edges}


def _load(tx, rows: dict) -> None:
    tx.run("MATCH (n) WHERE n:DiagNode OR n:Metric OR n:ErrorCode OR n:WaitEvent DETACH DELETE n")
    tx.run("UNWIND $rows AS r CREATE (d:DiagNode) SET d = r", rows=rows["diag"])
    tx.run("""UNWIND $rows AS r
              MATCH (a:DiagNode {id: r.a}), (b:DiagNode {id: r.b})
              CREATE (a)-[:BRANCHES_TO {when: r.when}]->(b)""", rows=rows["branches"])
    # entry flag follows the index so probe targets are always entry points
    tx.run("""UNWIND $rows AS r
              MERGE (m:Metric {id: r.sig}) SET m.layer = r.layer, m.kind = r.kind
              WITH m, r MATCH (n:DiagNode {id: r.node})
              MERGE (m)-[:ENTERS]->(n) SET n.entry = true""", rows=rows["enters"])
    # every SQLSTATE of PostgreSQL 16, so any code in a log line can be looked up; INDICATES only where the KG says so
    tx.run("UNWIND $rows AS r CREATE (e:ErrorCode) SET e = r", rows=rows["errcodes"])
    tx.run("""UNWIND $rows AS r
              MATCH (e:ErrorCode {id: r.code}), (n:DiagNode {id: r.node})
              MERGE (e)-[:INDICATES]->(n)""", rows=rows["code_edges"])
    tx.run("""UNWIND $rows AS r
              MERGE (w:WaitEvent {id: r.id}) SET w.type = r.type, w.name = r.name
              WITH w, r MATCH (n:DiagNode {id: r.node})
              MERGE (w)-[:INDICATES]->(n)""", rows=rows["wait_edges"])


def connect(wait_s: int):
    from neo4j import exceptions
    from neo4j_client import driver

    d = driver()
    deadline = time.monotonic() + wait_s
    while True:
        try:
            # no driver-side retries here (execute_query would retry and log each attempt);
            # the writes below use managed transactions, which retry transient errors themselves
            d.verify_connectivity()
            return d
        except (exceptions.ServiceUnavailable, exceptions.SessionExpired, exceptions.TransientError, OSError) as e:
            if time.monotonic() >= deadline:
                raise
            print(f"waiting for neo4j ({type(e).__name__})", file=sys.stderr, flush=True)
            time.sleep(3)


def seed(nodes: list[dict], wait_s: int = 0) -> dict:
    rows = graph_rows(nodes)
    d = connect(wait_s)
    # schema changes cannot share a transaction with data writes
    d.execute_query("CREATE CONSTRAINT diag_id IF NOT EXISTS FOR (n:DiagNode) REQUIRE n.id IS UNIQUE")
    d.execute_query("CREATE CONSTRAINT metric_id IF NOT EXISTS FOR (m:Metric) REQUIRE m.id IS UNIQUE")
    d.execute_query("CREATE CONSTRAINT errcode_id IF NOT EXISTS FOR (e:ErrorCode) REQUIRE e.id IS UNIQUE")
    d.execute_query("CREATE CONSTRAINT wait_event_id IF NOT EXISTS FOR (w:WaitEvent) REQUIRE w.id IS UNIQUE")
    # wipe + reload in one transaction: readers see either the old KG or the new one, never an empty one
    with d.session() as s:
        s.execute_write(_load, rows)
    records, _, _ = d.execute_query(
        "RETURN COUNT { (:DiagNode) } AS nodes, COUNT { ()-[:BRANCHES_TO]->() } AS branches, "
        "COUNT { ()-[:ENTERS]->() } AS enters, COUNT { (:ErrorCode) } AS error_codes, "
        "COUNT { ()-[:INDICATES]->() } AS indicates")
    return records[0].data()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="validate only")
    ap.add_argument("--wait", nargs="?", type=int, const=300, default=0, metavar="SECONDS",
                    help="wait for neo4j up to SECONDS (default 300)")
    args = ap.parse_args()

    nodes = load_nodes()
    errors = validate(nodes)
    if errors:
        sys.exit("ontology validation failed:\n  " + "\n  ".join(errors))
    if args.check:
        print(f"ontology ok: {len(nodes)} nodes")
        return
    print("seeded:", seed(nodes, args.wait), flush=True)


if __name__ == "__main__":
    main()
