"""KG ontology checks without Neo4j: uv run python -m unittest discover -s tests"""
import copy
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import catalog  # noqa: E402

_spec = importlib.util.spec_from_file_location("seed_kg", ROOT / "scripts" / "seed_kg.py")
seed_kg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_kg)

NODES = seed_kg.load_nodes()


def mutated(change) -> list[str]:
    """Validate a copy of the real ontology after `change(nodes_by_id, nodes)`."""
    nodes = copy.deepcopy(NODES)
    change({n["id"]: n for n in nodes}, nodes)
    return seed_kg.validate(nodes)


class OntologyTest(unittest.TestCase):
    def test_shipped_ontology_is_valid(self):
        self.assertEqual(seed_kg.validate(NODES), [])

    def test_duplicate_id(self):
        errors = mutated(lambda by_id, nodes: nodes.append(copy.deepcopy(by_id["app_deadlocks"])))
        self.assertIn("duplicate node id 'app_deadlocks'", errors)

    def test_unknown_metric_and_log(self):
        def change(by_id, _):
            by_id["app_query_latency"]["metrics"].append("pg_actve_backends")
            by_id["app_query_latency"]["logs"].append("pg_no_such_log")
        errors = mutated(change)
        self.assertIn("app_query_latency: unknown metric pg_actve_backends", errors)
        self.assertIn("app_query_latency: unknown log query pg_no_such_log", errors)

    def test_branch_to_unknown_node(self):
        errors = mutated(lambda by_id, _: by_id["k8s_oomkilled"]["branches"].append(
            {"to": "ctr_mem_nera_limit", "when": "typo"}))
        self.assertIn("k8s_oomkilled: branch to unknown node ctr_mem_nera_limit", errors)

    def test_missing_fields_and_bad_layer(self):
        def change(by_id, _):
            del by_id["app_deadlocks"]["title"]
            by_id["app_io_wait"]["layer"] = "contianer"
        errors = mutated(change)
        self.assertIn("app_deadlocks: missing title", errors)
        self.assertTrue(any(e.startswith("app_io_wait: unknown layer 'contianer'") for e in errors))

    def test_bad_gate(self):
        def change(by_id, _):
            by_id["app_deadlocks"]["gate"]["op"] = ">="
            by_id["node_fs_bytes_low"]["gate"].update(warn=0.01, anomaly=0.5)  # '<' needs warn >= anomaly
            by_id["app_io_wait"]["gate"]["log"] = "pg_no_space"                # metric and log both set
        errors = mutated(change)
        self.assertTrue(any(e.startswith("app_deadlocks: gate: op must be") for e in errors))
        self.assertTrue(any(e.startswith("node_fs_bytes_low: gate: warn 0.01 is past anomaly") for e in errors))
        self.assertIn("app_io_wait: gate needs exactly one of metric or log", errors)

    def test_dead_end_and_terminal_with_branches(self):
        def change(by_id, _):
            by_id["app_checkpoint_pressure"]["branches"] = []
            by_id["ctr_cpu_throttling"]["branches"] = [{"to": "node_fs_bytes_low", "when": "x"}]
        errors = mutated(change)
        self.assertIn("app_checkpoint_pressure: dead end (not terminal and no branches)", errors)
        self.assertIn("ctr_cpu_throttling: terminal (root cause) node must not branch", errors)

    def test_unreachable_node(self):
        def change(_, nodes):
            nodes.append({"id": "orphan", "title": "Orphan", "layer": "node", "terminal": True})
        self.assertIn("orphan: unreachable (not an entry point and no branch leads here)", mutated(change))

    def test_cycle_without_root_cause(self):
        def change(_, nodes):
            nodes += [
                {"id": "loop_a", "title": "A", "layer": "node", "entry": True,
                 "branches": [{"to": "loop_b", "when": "x"}]},
                {"id": "loop_b", "title": "B", "layer": "node", "branches": [{"to": "loop_a", "when": "x"}]},
            ]
        errors = mutated(change)
        self.assertIn("loop_a: no path to a terminal (root cause) node", errors)
        self.assertIn("loop_b: no path to a terminal (root cause) node", errors)


    def test_sqlstate_wait_event_and_refs(self):
        def change(by_id, _):
            by_id["app_deadlocks"]["sqlstates"] = ["40P01", "40P99"]
            by_id["app_lock_contention"]["wait_events"] = ["Lock:tuple", "Locks:tuple", "IO"]
            by_id["app_write_errors"]["refs"] = ["https://www.postgresql.org/docs/15/disk-full.html", "disk-full.html"]
        errors = mutated(change)
        self.assertIn("app_deadlocks: unknown SQLSTATE '40P99' (not in catalog/pg/errcodes.txt)", errors)
        self.assertEqual(len([e for e in errors if e.startswith("app_lock_contention: wait event")]), 2)
        self.assertTrue(any("must point at the version-16 manual" in e for e in errors))
        self.assertIn("app_write_errors: ref 'disk-full.html' is not an https URL", errors)


class ErrcodesTest(unittest.TestCase):
    def test_errcodes_parsed_with_classes(self):
        codes = seed_kg.load_errcodes()
        self.assertEqual(codes["53300"], {"name": "too_many_connections", "class": "53",
                                          "class_name": "Insufficient Resources", "kind": "E"})
        self.assertEqual(codes["40P01"]["name"], "deadlock_detected")
        # alias lines without a spec name must not overwrite the first entry
        self.assertEqual(codes["3D000"]["name"], "invalid_catalog_name")


class GraphRowsTest(unittest.TestCase):
    def test_rows_cover_ontology_and_probes(self):
        rows = seed_kg.graph_rows(NODES)
        self.assertEqual({r["id"] for r in rows["diag"]}, {n["id"] for n in NODES})
        self.assertEqual(len(rows["branches"]), sum(len(n.get("branches", [])) for n in NODES))
        enters = {(r["sig"], r["node"]) for r in rows["enters"]}
        for p in catalog.health_probes():
            self.assertIn((p.get("metric") or p["log"], p["enters_node"]), enters)
        code_edges = {(r["code"], r["node"]) for r in rows["code_edges"]}
        self.assertIn(("53300", "app_conn_exhausted"), code_edges)
        self.assertIn({"id": "Lock:relation", "type": "Lock", "name": "relation", "node": "app_ddl_lock_queue"},
                      rows["wait_edges"])
        self.assertEqual(len({r["id"] for r in rows["errcodes"]}), len(rows["errcodes"]))


if __name__ == "__main__":
    unittest.main()
