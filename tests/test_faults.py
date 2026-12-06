"""Fault tools without a cluster: uv run python -m unittest discover -s tests"""
import asyncio
import importlib
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import faults  # noqa: E402

FAULT_TOOLS = {"inject_fault", "clear_faults", "fault_status"}


def tool_names(enabled: bool) -> set[str]:
    with mock.patch.dict(os.environ, {"ENABLE_FAULT_TOOLS": "true" if enabled else "false"}):
        import config
        importlib.reload(config)
        import server
        server = importlib.reload(server)
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


class FaultToolsTest(unittest.TestCase):
    def test_disabled_flag_hides_tools(self):
        names = tool_names(False)
        self.assertEqual(len(names), 9)
        self.assertFalse(FAULT_TOOLS & names)
        self.assertTrue(FAULT_TOOLS <= tool_names(True))

    def test_confirm_false_refuses_without_touching_cluster(self):
        with mock.patch.object(faults, "_api", side_effect=AssertionError("k8s called")):
            for kind in faults.FAULTS:
                r = faults.inject(kind)
                self.assertTrue(r["refused"])
                self.assertIn("confirm=true", r["hint"])

    def test_oom_patches_limits_and_starts_restricted_load_pod(self):
        core, apps = mock.Mock(), mock.Mock()
        with mock.patch.object(faults, "_api", return_value=(core, apps)), \
                mock.patch.object(faults, "_ensure_pgbench"), mock.patch.object(faults, "_wait"):
            r = faults.inject("oom", confirm=True)
        body = apps.patch_namespaced_stateful_set.call_args.args[2]
        self.assertEqual(body["spec"]["template"]["spec"]["containers"][0],
                         {"name": "postgres", "resources": {"limits": {"memory": "256Mi"}}})
        self.assertEqual(apps.patch_namespaced_stateful_set.call_args.kwargs["_content_type"],
                         "application/strategic-merge-patch+json")
        pod = core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(pod.metadata.labels, {"fault": "load"})
        self.assertTrue(pod.spec.security_context.run_as_non_root)
        self.assertEqual(pod.spec.containers[0].security_context.capabilities.drop, ["ALL"])
        self.assertIn("OOMKilled", r["expect"])


if __name__ == "__main__":
    unittest.main()
