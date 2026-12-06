"""Fault tools without a cluster: uv run python -m unittest discover -s tests"""
import asyncio
import importlib
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import access  # noqa: E402
import faults  # noqa: E402

FAULT_TOOLS = {"inject_fault", "clear_faults", "fault_status"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWKS = {"keys": [{**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "test"}]}


def load_server(enabled: bool):
    with mock.patch.dict(os.environ, {"ENABLE_FAULT_TOOLS": "true" if enabled else "false"}):
        import config
        importlib.reload(config)
        import server
        return importlib.reload(server)


def tool_names(server) -> set[str]:
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


AUD = "test-aud-tag"


def token(key=KEY, **claims) -> str:
    """Cloudflare Access-shaped JWT; pass claim=None to drop a claim."""
    claims = {"iss": access.TEAM, "exp": int(time.time()) + 300, "aud": [AUD], "email": "a@example.com", **claims}
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256",
                      headers={"kid": "test"})


class FaultToolsTest(unittest.TestCase):
    def test_disabled_flag_hides_tools(self):
        names = tool_names(load_server(False))
        self.assertEqual(len(names), 9)
        self.assertFalse(FAULT_TOOLS & names)
        self.assertTrue(FAULT_TOOLS <= tool_names(load_server(True)))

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
        # must pass the ValidatingAdmissionPolicy ngds-mcp-load-pods (cluster/namespace-rbac.yaml)
        self.assertTrue(pod.metadata.name.startswith("pgload-"))
        self.assertEqual(pod.metadata.labels, {"fault": "load"})
        self.assertEqual([c.image for c in pod.spec.containers], ["postgres:16"])
        self.assertIs(pod.spec.automount_service_account_token, False)
        self.assertIsNone(pod.spec.volumes)
        self.assertTrue(pod.spec.security_context.run_as_non_root)
        self.assertEqual(pod.spec.containers[0].security_context.capabilities.drop, ["ALL"])
        self.assertIn("OOMKilled", r["expect"])


class AccessJwtTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server(True)

    def call(self, tool: str, headers: dict, aud: str = AUD) -> dict:
        with mock.patch.object(access._jwks, "fetch_data", return_value=JWKS), \
                mock.patch.object(access.config, "CF_ACCESS_AUD", aud), \
                mock.patch.object(self.server, "get_http_headers", return_value=headers), \
                mock.patch.object(faults, "_api", side_effect=AssertionError("k8s called")):
            return asyncio.run(getattr(self.server, tool)(*(["oom"] if tool == "inject_fault" else [])))

    def test_missing_header_refused(self):
        with mock.patch.object(access.config, "CF_ACCESS_AUD", AUD), \
                mock.patch.object(faults, "_api", side_effect=AssertionError("k8s called")):
            r = asyncio.run(self.server.clear_faults())  # no HTTP request at all (stdio)
        self.assertIn("Cf-Access-Jwt-Assertion", r["error"])
        self.assertIn("Cf-Access-Jwt-Assertion", self.call("inject_fault", {})["error"])

    def test_empty_aud_refuses_everything(self):
        for tool in ("inject_fault", "clear_faults"):
            r = self.call(tool, {access.HEADER: token()}, aud="")
            self.assertIn("CF_ACCESS_AUD not configured", r["error"])

    def test_bad_signature_refused(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        r = self.call("inject_fault", {access.HEADER: token(other)})
        self.assertIn("invalid Cloudflare Access JWT", r["error"])

    def test_wrong_or_missing_aud_refused(self):
        for aud in (["another-app"], None):
            r = self.call("inject_fault", {access.HEADER: token(aud=aud)})
            self.assertIn("invalid Cloudflare Access JWT", r["error"])

    def test_token_without_email_refused(self):
        r = self.call("clear_faults", {access.HEADER: token(email=None)})
        self.assertIn("no email claim", r["error"])

    def test_valid_token_allowed(self):
        r = self.call("inject_fault", {access.HEADER: token()})
        self.assertNotIn("error", r)
        self.assertIn("would_do", r)  # got past the JWT check to the confirm=false refusal


if __name__ == "__main__":
    unittest.main()
