"""Semantic Observability MCP server (read-only RCA tools; fault injection tools behind ENABLE_FAULT_TOOLS)."""
import argparse
import asyncio
import json
import logging
from typing import Literal

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse

import access
import catalog
import config
import faults
import health
import loki_client
import neo4j_client
import prom_client

INSTRUCTIONS = """\
Root-cause analysis for a PostgreSQL app on Kubernetes, across layers
hardware -> hypervisor (Proxmox host) -> node (VM) -> kubernetes -> container -> application.
Follow this order strictly:

STEP 1  check_health  — narrow down which layer/probe is abnormal. Read the
        worst-first `attention` list; each row names an `enters_node`.
STEP 2  get_diagnosis — for EVERY attention row, call get_diagnosis(node_id=<enters_node>)
        and walk the causal knowledge graph (Neo4j). Follow `branches` (symptom -> cause)
        using each branch's `_next_step`, and look at `parents` for upstream effects.
        Build a causal hypothesis from the graph, not from intuition.
STEP 3  query_promql / query_logql — pull ONLY the metric_id/query_id the graph pointed to
        (pass diagnosis_node=<node you came from>). Results are raw time series: judge
        yourself whether there is a spike, sustained level or trend change (the node's
        `gate` is only a reference value). Descend while the evidence holds; stop at a
        terminal node.

Do not diagnose from scores or raw data alone: the KG provides the causal evidence.
Final answer: root-cause layer, root-cause node, the causal chain walked, and the
metric/log values that confirmed each hop. Use list_* tools to discover valid ids.
hypervisor/hardware nodes have no metrics (nothing scrapes the Proxmox hosts): reach them
only through VM-side evidence (steal, disk latency, memory/IO pressure, node NotReady),
report them as the likely root cause, and give the host-side check from their `action`.
run_promql/run_logql are for ad-hoc confirmation only.
Postgres log lines carry a SQLSTATE after the PID ("[123] 53300 FATAL: ..."; query_logql('pg_sqlstate_errors')
lists them) and pg_backends_by_wait_event names what backends wait on: get_diagnosis(sqlstate=...) or
get_diagnosis(wait_event=...) turns either into the KG node to start from. Cite a node's `refs`
(PostgreSQL 16 manual) when you explain a postgres cause.
"""

FAULT_INSTRUCTIONS = """
FAULT TOOLS (controlled experiments only): inject_fault / clear_faults / fault_status act on
the live postgres workload. Call inject_fault only when the user explicitly asks for an
experiment; it refuses unless confirm=true. inject_fault/clear_faults only run through the
Cloudflare Access endpoint (Cf-Access-Jwt-Assertion header). After clear_faults, wait
~5 minutes before diagnosing: the default 5m window still holds the previous fault's signals.
"""
if config.ENABLE_FAULT_TOOLS:
    INSTRUCTIONS += FAULT_INSTRUCTIONS

mcp = FastMCP("semantic-observability", instructions=INSTRUCTIONS)


@mcp.custom_route("/health", methods=["GET"])
async def health_endpoint(request: Request) -> PlainTextResponse:
    return PlainTextResponse("OK")


# ---------- STEP 1 ----------

@mcp.tool
async def check_health(window: str = "5m", namespace: str | None = None, pod: str | None = None) -> dict:
    """STEP 1. Run every fixed health probe (per layer) and judge ok|warn|anomaly against thresholds.
    Returns per-layer probes plus a worst-first `attention` list; each row has `enters_node`
    (the KG node to start get_diagnosis from). No scores."""
    return await asyncio.to_thread(health.check_health, window, namespace, pod)


# ---------- STEP 2 ----------

def _node(props: dict) -> dict:
    n = dict(props)
    if isinstance(n.get("gate"), str):
        n["gate"] = json.loads(n["gate"])
    return n


def _next_step(from_id: str, target: dict) -> str:
    gate = target.get("gate") or {}
    if "metric" in gate:
        q = f"query_promql(metric_id='{gate['metric']}', diagnosis_node='{from_id}')"
    elif "log" in gate:
        q = f"query_logql(query_id='{gate['log']}')"
    else:
        return f"get_diagnosis(node_id='{target['id']}')"
    return (f"{q} -> judge the series (reference gate {gate['op']} {gate['anomaly']}); "
            f"if abnormal -> get_diagnosis(node_id='{target['id']}')")


CY_SUMMARY = """
MATCH (n:DiagNode)
OPTIONAL MATCH (n)-[b:BRANCHES_TO]->()
RETURN n.id AS id, n.title AS title, n.layer AS layer, n.gate AS gate,
       n.entry AS entry, n.terminal AS terminal, count(b) AS branches
ORDER BY n.entry DESC, n.layer, n.id"""

CY_BY_SYMPTOM = """
MATCH (n:DiagNode {entry: true})
WHERE toLower(n.title) CONTAINS toLower($s) OR toLower(n.id) CONTAINS toLower($s)
   OR any(x IN n.symptoms WHERE toLower(x) CONTAINS toLower($s))
RETURN n {.id, .title, .layer, .gate, .symptoms} AS node"""

CY_BY_METRIC = """
OPTIONAL MATCH (:Metric {id: $m})-[:ENTERS]->(e:DiagNode)
WITH collect(e {.id, .title, .layer, .gate}) AS entries
OPTIONAL MATCH (c:DiagNode) WHERE $m IN c.metrics OR $m IN c.logs
RETURN entries, collect(c {.id, .title, .layer, .gate}) AS checked_by"""

CY_NODE = """
MATCH (n:DiagNode {id: $id})
OPTIONAL MATCH (n)-[b:BRANCHES_TO]->(c:DiagNode)
WITH n, collect(CASE WHEN c IS NULL THEN NULL ELSE
     {when: b.when, node: c {.id, .title, .layer, .gate, .metrics, .logs, .terminal}} END) AS branches
OPTIONAL MATCH (p:DiagNode)-[pb:BRANCHES_TO]->(n)
WITH n, branches, collect(CASE WHEN p IS NULL THEN NULL ELSE
     {when: pb.when, node: p {.id, .title, .layer}} END) AS parents
OPTIONAL MATCH path = (n)-[:BRANCHES_TO*1..6]->(r:DiagNode {terminal: true})
RETURN n {.*} AS node, branches, parents,
       collect(DISTINCT [x IN nodes(path) | x.id]) AS paths_to_root_causes"""


CY_BY_SQLSTATE = """
MATCH (e:ErrorCode {id: $code})
OPTIONAL MATCH (e)-[:INDICATES]->(n:DiagNode)
WITH e, collect(n {.id, .title, .layer, .gate}) AS entry_nodes
OPTIONAL MATCH (c:ErrorCode {class: e.class})-[:INDICATES]->(m:DiagNode)
RETURN e {.*} AS code, entry_nodes, collect(DISTINCT m {.id, .title, .layer, .gate, code: c.id}) AS same_class_nodes"""

CY_BY_WAIT_EVENT = """
MATCH (w:WaitEvent)-[:INDICATES]->(n:DiagNode)
WHERE w.id = $ev OR toLower(w.name) = toLower($ev)
RETURN w.id AS wait_event, collect(n {.id, .title, .layer, .gate}) AS entry_nodes"""

CY_BY_WAIT_TYPE = """
MATCH (w:WaitEvent {type: $type})-[:INDICATES]->(n:DiagNode)
WITH n, collect(w.id) AS evs
RETURN collect(n {.id, .title, .layer, .gate, wait_events: evs}) AS nodes"""


def _by_sqlstate(code: str) -> dict:
    rows = neo4j_client.read(CY_BY_SQLSTATE, code=code.strip().upper())
    if not rows:
        return {"error": f"unknown SQLSTATE {code!r} (5 characters, e.g. 53300)"}
    r = rows[0]
    out = {"sqlstate": r["code"], "entry_nodes": [_node(n) for n in r["entry_nodes"]], "_cypher": CY_BY_SQLSTATE.strip()}
    if not out["entry_nodes"]:
        # no node for this exact code: offer the nodes of the same SQLSTATE class (first two characters)
        out["same_class_nodes"] = [_node(n) for n in r["same_class_nodes"]]
        out["_hint"] = ("The KG has no node for this exact code; same_class_nodes share its class "
                        f"({r['code'].get('class_name')})." if out["same_class_nodes"] else
                        f"No KG node for this code or its class ({r['code'].get('class_name')}): usually an "
                        "error in the client's SQL or data, not an infrastructure fault. Say so, and diagnose "
                        "the other symptoms with check_health.")
    return out


def _by_wait_event(ev: str) -> dict:
    rows = neo4j_client.read(CY_BY_WAIT_EVENT, ev=ev.strip())
    rows = [r for r in rows if r["wait_event"]]
    if rows:
        return {"wait_events": [{"wait_event": r["wait_event"], "entry_nodes": [_node(n) for n in r["entry_nodes"]]}
                                for r in rows], "_cypher": CY_BY_WAIT_EVENT.strip()}
    # unknown name: fall back to its type ("IO:DataFileExtend" -> nodes for other IO events)
    etype = ev.split(":", 1)[0].strip() if ":" in ev else ev.strip()
    nodes = neo4j_client.read(CY_BY_WAIT_TYPE, type=etype)[0]["nodes"]
    if nodes:
        return {"wait_event": ev, "same_type_nodes": [_node(n) for n in nodes],
                "_hint": f"No node for this exact event; these nodes cover other {etype} waits.",
                "_cypher": CY_BY_WAIT_TYPE.strip()}
    return {"error": f"no KG node for wait event {ev!r}; use 'Type:Name' as in pg_backends_by_wait_event, "
                     "e.g. Lock:relation or IO:WALSync"}


def _diagnosis(node_id: str | None, symptom: str | None, metric_id: str | None,
               sqlstate: str | None = None, wait_event: str | None = None) -> dict:
    if sqlstate:
        return _by_sqlstate(sqlstate)
    if wait_event:
        return _by_wait_event(wait_event)
    if node_id:
        rows = neo4j_client.read(CY_NODE, id=node_id)
        if not rows:
            return {"error": f"unknown node_id {node_id!r}; call list_diagnostic_nodes()"}
        r = rows[0]
        node = _node(r["node"])
        branches = []
        for b in r["branches"]:
            target = _node(b["node"])
            branches.append({"when": b["when"], "to": target, "_next_step": _next_step(node_id, target)})
        return {
            "node": node,
            "branches": branches,
            "parents": r["parents"],
            "paths_to_root_causes": [p for p in r["paths_to_root_causes"] if p],
            "_hint": "Terminal node: this is a root cause; confirm with its metrics and report."
            if node.get("terminal") else "Follow each branch's _next_step; descend into the abnormal ones.",
            "_cypher": CY_NODE.strip(),
        }
    if symptom:
        rows = neo4j_client.read(CY_BY_SYMPTOM, s=symptom)
        return {"symptom": symptom, "entry_nodes": [_node(r["node"]) for r in rows], "_cypher": CY_BY_SYMPTOM.strip()}
    if metric_id:
        r = neo4j_client.read(CY_BY_METRIC, m=metric_id)[0]
        return {"metric_id": metric_id,
                "entry_nodes": [_node(n) for n in r["entries"]],
                "checked_by": [_node(n) for n in r["checked_by"]],
                "_cypher": CY_BY_METRIC.strip()}
    rows = neo4j_client.read(CY_SUMMARY)
    for row in rows:
        row["gate"] = json.loads(row["gate"]) if row["gate"] else None
    return {"entry_nodes": [r["id"] for r in rows if r["entry"]], "nodes": rows, "_cypher": CY_SUMMARY.strip()}


@mcp.tool
async def get_diagnosis(node_id: str | None = None, symptom: str | None = None, metric_id: str | None = None,
                        sqlstate: str | None = None, wait_event: str | None = None) -> dict:
    """STEP 2. Traverse the causal knowledge graph in Neo4j (Cypher).
    - no args: entry nodes + summary of all nodes
    - symptom=... or metric_id=...: entry nodes that symptom/metric leads into
    - sqlstate=... (e.g. '53300', from a postgres log line) or wait_event=... (e.g. 'Lock:relation',
      from pg_backends_by_wait_event): the code's meaning and the nodes it points at
    - node_id=...: full node (gate, note, action, terminal, refs to the PostgreSQL 16 manual) + branches
      (symptom->cause edges, each with `_next_step`: which metric to query and which gate to compare) + parents."""
    return await asyncio.to_thread(_diagnosis, node_id, symptom, metric_id, sqlstate, wait_event)


# ---------- STEP 3 ----------

def _query_promql(metric_id, window, namespace, pod, diagnosis_node):
    m = catalog.metrics().get(metric_id)
    if not m:
        return {"error": f"unknown metric_id {metric_id!r}; call list_metrics()"}
    expr = catalog.render(m["promql"], namespace, pod, window)
    series = prom_client.query_range(expr, window)
    return {"metric_id": metric_id, "name": m["name"], "layer": m["layer"], "unit": m.get("unit"),
            "diagnosis_node": diagnosis_node, "promql": expr,
            "series": series, "note": None if series else "no series returned"}


@mcp.tool
async def query_promql(metric_id: str, window: str = "5m", namespace: str | None = None,
                       pod: str | None = None, diagnosis_node: str | None = None) -> dict:
    """STEP 3. Run a catalog PromQL template (placeholders filled) as a range query.
    Returns the PromQL used and the raw series; judge spikes/trends yourself."""
    return await asyncio.to_thread(_query_promql, metric_id, window, namespace, pod, diagnosis_node)


def _query_logql(query_id, window, namespace, pod, limit):
    q = catalog.log_queries().get(query_id)
    if not q:
        return {"error": f"unknown query_id {query_id!r}; call list_log_queries()"}
    expr = catalog.render(q["logql"], namespace, pod, window)
    lines = loki_client.query_range(expr, window, limit)
    return {"query_id": query_id, "name": q["name"], "logql": expr, "count": len(lines), "lines": lines}


@mcp.tool
async def query_logql(query_id: str, window: str = "5m", namespace: str | None = None,
                      pod: str | None = None, limit: int = 100) -> dict:
    """STEP 3. Run a catalog LogQL template against Loki. Returns the LogQL used and matching lines (newest first)."""
    return await asyncio.to_thread(_query_logql, query_id, window, namespace, pod, limit)


@mcp.tool
async def run_promql(expr: str, window: str | None = None) -> dict:
    """Ad-hoc read-only PromQL. Instant query, or range query over `window` (e.g. '5m') if given."""
    if window:
        return {"promql": expr, "series": await asyncio.to_thread(prom_client.query_range, expr, window)}
    return {"promql": expr, "result": await asyncio.to_thread(prom_client.query, expr)}


@mcp.tool
async def run_logql(expr: str, window: str = "5m", limit: int = 100) -> dict:
    """Ad-hoc read-only LogQL log query over the last `window`."""
    return {"logql": expr, "lines": await asyncio.to_thread(loki_client.query_range, expr, window, limit)}


# ---------- discovery ----------

@mcp.tool
def list_metrics() -> list[dict]:
    """Catalog metric ids (for query_promql) with layer and unit."""
    return [{k: m.get(k) for k in ("id", "layer", "name", "unit")} for m in catalog.metrics().values()]


@mcp.tool
def list_log_queries() -> list[dict]:
    """Catalog log query ids (for query_logql)."""
    return [{"id": q["id"], "layer": q["layer"], "name": q["name"]} for q in catalog.log_queries().values()]


@mcp.tool
async def list_diagnostic_nodes() -> list[dict]:
    """All KG diagnostic node ids (for get_diagnosis) with layer, entry and terminal flags."""
    rows = await asyncio.to_thread(neo4j_client.read, CY_SUMMARY)
    return [{k: r[k] for k in ("id", "title", "layer", "entry", "terminal")} for r in rows]


# ---------- fault injection (registered only with ENABLE_FAULT_TOOLS=true) ----------

async def _access_denied(tool: str) -> dict | None:
    """None if the request carries a valid Cloudflare Access JWT, else the refusal to return."""
    token = get_http_headers(include={access.HEADER}).get(access.HEADER)
    try:
        who = await asyncio.to_thread(access.verify, token)
    except access.Denied as e:
        return {"refused": True, "error": str(e)}
    logging.getLogger("faults").warning("%s called by %s", tool, who)  # audit trail in pod logs (Loki)
    return None


if config.ENABLE_FAULT_TOOLS:
    @mcp.tool
    async def inject_fault(kind: Literal["oom", "cpu", "disk", "lock"], confirm: bool = False,
                           disk_mode: Literal["bytes", "inodes"] = "bytes") -> dict:
        """Controlled experiment: inject one fault into the postgres workload (same as `make fault-*`).
        oom: memory limit 256Mi + memory-heavy sorts. cpu: CPU limit 100m + CPU-heavy pgbench.
        disk: fill the data PVC (disk_mode bytes|inodes) + write load. lock: lock holder + contention.
        Without confirm=true it only describes what it would do. Requires a Cloudflare Access JWT."""
        if denied := await _access_denied("inject_fault"):
            return denied
        return await asyncio.to_thread(faults.inject, kind, confirm, disk_mode)

    @mcp.tool
    async def clear_faults() -> dict:
        """Revert all faults: delete fault=load pods, remove fill files, restore postgres limits to the
        chart defaults, wait for postgres-0 Ready, terminate leftover client backends.
        Requires a Cloudflare Access JWT."""
        if denied := await _access_denied("clear_faults"):
            return denied
        return await asyncio.to_thread(faults.clear)

    @mcp.tool
    async def fault_status() -> dict:
        """Current postgres limits vs chart defaults, running fault=load pods, and fill files on the PVC."""
        return await asyncio.to_thread(faults.status)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="http", host=args.host, port=args.port)
