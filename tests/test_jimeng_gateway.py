"""Unit tests for verdantflare-app-jimeng gateway, CLI wrapper, sample promotion, and dashboard bundler."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from jimeng_gateway.cli import DreaminaCLI, ProviderError, validate_proxy_url
from jimeng_gateway.dashboard import DashboardAssets, build as build_dashboard
from jimeng_gateway.gateway import GatewayError, JimengGateway
from jimeng_gateway.metadata import MODEL_SPECS, load_channel_metadata
from jimeng_gateway.server import create_execution_app, create_management_app


class FakeCLI:
    def __init__(self, *, fail_submit: str | None = None):
        self.calls: list[list[str]] = []
        self.fail_submit = fail_submit

    def run_json(self, args: list[str], *, timeout: int = 90):
        self.calls.append(list(args))
        head = tuple(args[:2])
        if head == ("auth", "login"):
            return {
                "ok": True,
                "data": {
                    "status": "authorization_required",
                    "challenge": {
                        "deviceCode": "dev-123",
                        "verificationUriComplete": "https://jimeng.jianying.com/ai-tool/cli-auth?user_code=abc",
                        "expiresAt": "2026-12-22T20:00:00+08:00",
                    },
                },
            }
        if head == ("auth", "account"):
            return {
                "ok": True,
                "data": {
                    "userId": 1302300532162030,
                    "displayName": "hydra",
                    "vipLevel": "maestro",
                    "vipLevelExpiresAt": "2027-03-21T17:24:42Z",
                    "availableCredits": "27760",
                    "credits": {
                        "available": "27760",
                        "details": [{"available": "40"}, {"available": "27720"}],
                    },
                },
            }
        if head == ("auth", "refresh"):
            return {
                "ok": True,
                "data": {"state": {"loggedIn": True, "expiresAt": "2026-12-23T02:00:00+08:00"}},
            }
        if head == ("canvas", "create"):
            return {
                "ok": True,
                "data": {"project": {"projectId": "canvas_vf_001", "webUrl": "https://jimeng.jianying.com/c/1"}},
            }
        if head == ("node", "create"):
            if self.fail_submit:
                raise ProviderError(self.fail_submit)
            return {
                "ok": True,
                "data": {
                    "node": {"nodeId": "node_sample_01"},
                    "submission": {
                        "submitId": "sub_001",
                        "quotedCredits": 30,
                        "sampleExpiresAt": "2026-12-25T14:00:00+08:00",
                    },
                },
            }
        if head == ("node", "promote"):
            if self.fail_submit:
                raise ProviderError(self.fail_submit)
            return {
                "ok": True,
                "data": {
                    "nodeId": "node_promoted_01",
                    "submitId": args[args.index("--submit-id") + 1],
                    "totalMaxCredits": 180,
                },
            }
        if head == ("operation", "status"):
            return {
                "ok": True,
                "data": {
                    "state": "succeeded",
                    "settledCredits": 30,
                    "resources": [{"resourceId": "res_mp4_01", "state": "succeeded"}],
                },
            }
        if head == ("resource", "download"):
            out_idx = args.index("--output") + 1
            Path(args[out_idx]).write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")
            return {"ok": True, "data": {"downloaded": True}}
        raise AssertionError(f"unexpected cli args: {args}")


class JimengGatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fv = json.dumps(
            {
                "capabilities": [f"{s.operation}.{s.model_id}" for s in MODEL_SPECS.values()],
                "projects": ["proj-1"],
                "max_calls_per_capability": 5,
                "expires_at": "2027-01-01T00:00:00Z",
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_metadata_and_proxy_validation(self):
        meta = load_channel_metadata(None)
        self.assertEqual(meta["channel_id"], "jimeng")
        self.assertEqual(len(meta["capabilities"]), 6)
        names = {cap["model_id"]: cap["display_name"] for cap in meta["capabilities"]}
        self.assertEqual(names["kling_4_5_preview"], "Kling 4.5 Preview")
        self.assertEqual(names["kling_4_5_preview_draft"], "Kling 4.5 Preview Draft")
        self.assertIsNone(validate_proxy_url(""))
        self.assertEqual(validate_proxy_url("http://proxy.local:1081"), "http://proxy.local:1081")
        with self.assertRaises(ValueError):
            validate_proxy_url("ftp://bad:21")
        cli = DreaminaCLI(Path("/bin/false"), self.root / "c")
        with self.assertRaises(ProviderError):
            cli.run_json(["rm", "-rf", "/"])

    def test_oauth_refresh_and_account_patch(self):
        cli = FakeCLI()
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=cli, first_validation_json=self.fv)
        login = gw.start_oauth_login(wait_async=False)
        self.assertEqual(login["status"], "authorization_required")
        self.assertIn("cli-auth", login["verification_uri"])

        acct = gw.refresh_account()
        self.assertTrue(acct["authorized"])
        self.assertEqual(acct["available_credits"], "27760")
        self.assertEqual(acct["vip_level"], "maestro")

        refreshed = gw.refresh_oauth_token()
        self.assertEqual(refreshed["token_expires_at"], "2026-12-23T02:00:00+08:00")

        updated = gw.patch_account("jimeng-main", {"expected_revision": acct["revision"], "status": "disabled"})
        self.assertEqual(updated["status"], "disabled")
        with self.assertRaises(GatewayError) as ctx:
            gw.patch_account("jimeng-main", {"expected_revision": acct["revision"], "status": "active"})
        self.assertEqual(ctx.exception.code, "revision_conflict")

    def test_sample_generate_then_promote_and_download(self):
        cli = FakeCLI()
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=cli, first_validation_json=self.fv)
        gw.refresh_account()

        # 1. Generate 480p sample
        sample = gw.create_call(
            {
                "organization_id": "org-1",
                "project_id": "proj-1",
                "user_id": "u-1",
                "domain_task_id": "vt-1",
                "idempotency_key": "idem-sample-1",
                "model_id": "kling_4_5_preview_draft",
                "operation": "video.generate",
                "parameters": {"prompt": "rainy bamboo", "mode": "text_to_video", "resolution": "480p", "duration_seconds": 8},
            }
        )
        self.assertTrue(sample["accepted"])
        self.assertEqual(sample["node_id"], "node_sample_01")
        self.assertFalse(sample["validation_run"])

        # Idempotent replay returns same call without re-invoking CLI
        before_count = len(cli.calls)
        replay = gw.create_call(
            {
                "organization_id": "org-1",
                "project_id": "proj-1",
                "user_id": "u-1",
                "domain_task_id": "vt-1",
                "idempotency_key": "idem-sample-1",
                "model_id": "kling_4_5_preview_draft",
                "operation": "video.generate",
                "parameters": {"prompt": "rainy bamboo", "mode": "text_to_video", "resolution": "480p", "duration_seconds": 8},
            }
        )
        self.assertEqual(replay["call_id"], sample["call_id"])
        self.assertEqual(len(cli.calls), before_count)

        # Poll to succeeded
        polled = gw.get_call(sample["call_id"], organization_id="org-1", poll=True)
        self.assertEqual(polled["state"], "succeeded")

        # 2. Promote sample to 1080p
        promoted = gw.create_call(
            {
                "organization_id": "org-1",
                "project_id": "proj-1",
                "user_id": "u-1",
                "domain_task_id": "vt-2",
                "idempotency_key": "idem-promote-1",
                "model_id": "kling_4_5_preview_promote",
                "operation": "video.promote_sample",
                "parameters": {"source_call_id": sample["call_id"], "resolution": "1080p"},
            }
        )
        self.assertTrue(promoted["accepted"])
        self.assertEqual(promoted["source_call_id"], sample["call_id"])
        self.assertEqual(promoted["node_id"], "node_promoted_01")
        self.assertIsNone(promoted["budget_credits"])
        self.assertEqual(cli.calls[-1].count("--yes"), 1)
        self.assertNotIn("--run", cli.calls[-1])
        self.assertNotIn("--credit-ceiling", cli.calls[-1])
        self.assertEqual(cli.calls[-1][cli.calls[-1].index("--node-id") + 1], sample["node_id"])
        self.assertEqual(cli.calls[-1][cli.calls[-1].index("--submit-id") + 1], promoted["submit_id"])

        # 3. Download result bytes
        data, mime, _ = gw.get_call_result_bytes(promoted["call_id"], organization_id="org-1")
        self.assertEqual(mime, "video/mp4")
        self.assertTrue(data.startswith(b"\x00\x00\x00\x18ftyp"))

    def promotion_fixture(self):
        cli = FakeCLI()
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=cli, first_validation_json=self.fv)
        gw.refresh_account()
        base = dict(organization_id="org-1", project_id="proj-1", user_id="u-1")
        sample = gw.create_call(dict(
            base, domain_task_id="draft", idempotency_key="draft", model_id="kling_4_5_preview_draft",
            operation="video.generate", parameters={"prompt": "test", "resolution": "480p"},
        ))
        gw.get_call(sample["call_id"], organization_id="org-1")
        payload = dict(
            base, domain_task_id="promote", idempotency_key="promote", model_id="kling_4_5_preview_promote",
            operation="video.promote_sample", parameters={"source_call_id": sample["call_id"]},
        )
        return cli, gw, payload

    def test_retired_fields_explain_upgrade_before_cli(self):
        cli, gw, payload = self.promotion_fixture()
        before = len(cli.calls)
        token = "test-" + "x" * 32
        with TestClient(create_execution_app(gw, token)) as client:
            for field in ("budget_limit", "budget_unit", "price_ceiling", "credit_ceiling",
                          "budget_per_call", "total_budget", "points", "platform_points",
                          "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"):
                for extra in ({field: 0}, {"parameters": {field: None}}):
                    response = client.post("/v1/calls", json={**payload, **extra},
                                           headers={"Authorization": "Bearer " + token})
                    self.assertEqual(response.status_code, 422)
                    data = response.json()
                    self.assertEqual(data["code"], "UNSUPPORTED_PARAMETER")
                    self.assertEqual(data["error"], "unsupported_parameter")
                    self.assertEqual(data["field"], field)
                    self.assertFalse(data["accepted"])
                    self.assertIn("Update", data["message"])
        self.assertEqual(len(cli.calls), before)

    def test_promotion_limits_and_rejections(self):
        cli, gw, payload = self.promotion_fixture()
        before = len(cli.calls)
        for value in ["", "0", "00", "-1", "2.5"]:
            with self.assertRaises(GatewayError) as error:
                gw.create_call(dict(payload, idempotency_key="budget-" + value, budget_limit=value))
            self.assertEqual(error.exception.code, "unsupported_parameter")
        self.assertEqual(len(cli.calls), before)
        for reason in ("invalid_request", "sample_expired", "cost_unknown", "quota_exhausted",
                       "authorization_required", "provider_rejected"):
            cli.fail_submit = reason
            failed = gw.create_call(dict(payload, idempotency_key=reason))
            self.assertEqual(failed["state"], "rejected")
            self.assertIs(failed["accepted"], False)
            self.assertEqual(failed["reason_code"], reason)
            self.assertEqual(cli.calls[-1][-1], "--yes")
            self.assertNotIn("--credit-ceiling", cli.calls[-1])
        self.assertEqual(gw.activity_summary()["active_count"], 0)

    def test_incomplete_or_mismatched_promotion_receipt_retains_original_id(self):
        cli, gw, payload = self.promotion_fixture()
        for state in ("missing", "mismatched", "awaiting_confirmation"):
            def incomplete(args, **kwargs):
                submit_id = args[args.index("--submit-id") + 1]
                data = {"submitId": submit_id, "state": state}
                if state == "missing":
                    data.pop("submitId")
                elif state == "mismatched":
                    data["submitId"] = "another-operation"
                return {"ok": True, "data": data}

            with patch.object(cli, "run_json", side_effect=incomplete) as submit:
                call = gw.create_call(dict(payload, idempotency_key=state))
                args = submit.call_args.args[0]
                self.assertEqual(call["submit_id"], args[args.index("--submit-id") + 1])
                self.assertIsNone(call["accepted"])

    def test_unknown_promotion_replayed_and_recovered_without_new_write(self):
        cli, gw, payload = self.promotion_fixture()
        cli.fail_submit = "provider_failed"
        original = gw.create_call(payload)
        self.assertIsNone(original["accepted"])
        self.assertEqual(original["state"], "acceptance_unknown")
        # Reopen the existing ledger as after a gateway restart.
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=cli, first_validation_json=self.fv)
        with patch.object(cli, "run_json", side_effect=ProviderError("invalid_request")) as status:
            self.assertEqual(gw.create_call(payload)["call_id"], original["call_id"])
            result = gw.get_call(original["call_id"], organization_id="org-1")
            status.assert_called_once_with(
                ["operation", "status", original["submit_id"], "--project-id", original["canvas_project_id"]],
                timeout=45,
            )
        self.assertIsNone(result["accepted"])
        self.assertEqual(result["reason_code"], "provider_failed")
        result = gw.get_call(original["call_id"], organization_id="org-1")
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(sum(c[:2] == ["node", "promote"] for c in cli.calls), 1)

    def test_only_matching_explicit_submission_rejection_closes_unknown(self):
        cli, gw, payload = self.promotion_fixture()
        cli.fail_submit = "provider_failed"
        call = gw.create_call(payload)
        error = {"code": 2, "message": "The request parameters are invalid."}
        rejected = dict(state="failed", submissionOutcome="REJECTED", submissionError=error,
                        operationRef=call["submit_id"])
        for data in (dict(rejected, operationRef="different"), dict(rejected, submissionOutcome="UNKNOWN"),
                     dict(rejected, state="running"), dict(rejected, resources=[{"resourceId": "conflict"}])):
            with patch.object(cli, "run_json", return_value={"ok": True, "data": data}):
                self.assertIsNone(gw.get_call(call["call_id"], organization_id="org-1")["accepted"])
        with patch.object(cli, "run_json", return_value={"ok": True, "data": rejected}):
            result = gw.get_call(call["call_id"], organization_id="org-1")
        self.assertEqual(result["state"], "rejected")
        self.assertIs(result["accepted"], False)
        self.assertEqual(result["reason_code"], "invalid_request")
        self.assertEqual(gw.activity_summary()["active_count"], 0)

    def test_timeout_keeps_acceptance_unknown_and_blocks_activity_upgrade(self):
        cli = FakeCLI(fail_submit="provider_timeout")
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=cli, first_validation_json=self.fv)
        gw.refresh_account()
        call = gw.create_call(
            {
                "organization_id": "org-1",
                "project_id": "proj-1",
                "user_id": "u-1",
                "domain_task_id": "vt-3",
                "idempotency_key": "idem-timeout-1",
                "model_id": "seedance_2_6",
                "operation": "video.generate",
                "parameters": {"prompt": "test", "mode": "text_to_video", "resolution": "1080p", "duration_seconds": 5},
            }
        )
        self.assertIsNone(call["accepted"])
        self.assertEqual(call["state"], "acceptance_unknown")
        self.assertEqual(gw.activity_summary()["active_count"], 1)

    def test_budget_rejects_ambiguous_requests(self):
        gw = JimengGateway(root=self.root, organization_id="org-1", cli=FakeCLI(), first_validation_json=self.fv)
        token = "exec-secret-token-1234567890123456"
        headers = [("Authorization", "Bearer " + token), ("X-VF-Organization-Id", "org-1")]
        listing = {"action": "list", "operation": "video.generate"}
        row = gw.budget("org-1", listing)["models"][0]
        dims = {k: v[0] for k, v in row.items() if isinstance(v, list)}
        spec = dict(listing, action="quote", model_id=row["model_id"], count=1, spec=dims)
        before = list(gw.cli.calls)
        with TestClient(create_execution_app(gw, token)) as client:
            for body in (listing, spec):
                for header, status in [(("Authorization", "Bearer other"), 401),
                                       (("X-VF-Organization-Id", "other"), 403)]:
                    with self.subTest(action=body["action"], header=header[0]):
                        r = client.post("/v1/budget", headers=headers + [header], json=body)
                        self.assertEqual(r.status_code, status)
                        self.assertNotIn("models", r.json())
            for raw in ('{"action":"quote",' + json.dumps(listing)[1:],
                        '{"count":3,' + json.dumps(spec)[1:],
                        json.dumps(spec).replace('"spec": {', '"spec": {' + json.dumps(next(iter(dims))) + ':null,')):
                with self.subTest(raw=raw):
                    r = client.post("/v1/budget", headers=headers, content=raw)
                    self.assertEqual(r.status_code, 422)
                    self.assertEqual(r.json()["error"]["field"], "request")
            self.assertEqual(client.post("/v1/budget?action=quote", headers=headers, json=listing).status_code, 422)
        self.assertEqual(gw.cli.calls, before)

    def test_http_listeners_and_dashboard_bundle(self):
        src = self.root / "dash-src"
        out = self.root / "dash-out"
        src.mkdir()
        (src / "index.html").write_text("<html><body>jimeng</body></html>", encoding="utf-8")
        decl = build_dashboard(src, out, "0.1.0")
        self.assertEqual(decl["appId"], "jimeng")
        assets = DashboardAssets(out, version="0.1.0")

        gw = JimengGateway(root=self.root, organization_id="org-1", cli=FakeCLI(), first_validation_json=self.fv)
        exec_client = TestClient(create_execution_app(gw, "exec-secret-token-1234567890123456"))
        mgmt_client = TestClient(create_management_app(gw, management_token="mgmt-secret-token-1234567890123456", assets=assets))

        self.assertEqual(exec_client.get("/v1/capabilities").status_code, 401)
        caps = exec_client.get("/v1/capabilities", headers={"Authorization": "Bearer exec-secret-token-1234567890123456"})
        self.assertEqual(caps.status_code, 200)
        self.assertEqual(len(caps.json()["capabilities"]), 6)
        before = list(gw.cli.calls)
        headers = {"Authorization": "Bearer exec-secret-token-1234567890123456", "X-VF-Organization-Id": "org-1"}
        for cap in caps.json()["capabilities"]:
            listing = dict(action="list", operation=cap["operation"])
            data = exec_client.post("/v1/budget", json=listing, headers=headers).json()
            self.assertEqual(data["source"], "jimeng")
            row = next(r for r in data["models"] if r["model_id"] == cap["model_id"])
            dims = {k: v[0] for k, v in row.items() if isinstance(v, list)}
            spec = dict(listing, action="quote", model_id=cap["model_id"], count=2, spec=dims)
            result = exec_client.post("/v1/budget", json=spec, headers=headers)
            self.assertEqual(result.json(), dict(source="jimeng", model_id=cap["model_id"],
                operation=cap["operation"], count=2, status="unknown", unit="credits", amount=None, reason="rate_unknown"))
            for change in (dict(count=True), dict(spec=dict(dims, source_call_id="private")),
                           dict(spec=dict(dims, resolution="invalid")), dict(prompt="private")):
                self.assertEqual(exec_client.post("/v1/budget", json=spec | change, headers=headers).status_code, 422)
        gw.metadata["capabilities"][0]["execution_state"] = "disabled"
        rows = gw.budget("org-1", dict(action="list", operation="video.generate"))["models"]
        self.assertNotIn(gw.metadata["capabilities"][0]["model_id"], [r["model_id"] for r in rows])
        self.assertEqual(exec_client.post("/v1/budget", json=spec).status_code, 401)
        self.assertEqual(exec_client.post("/v1/budget", json=spec,
                         headers=headers | {"X-VF-Organization-Id": "other"}).status_code, 403)
        self.assertEqual(gw.cli.calls, before)

        act = mgmt_client.get("/v1/activity", headers={"Authorization": "Bearer mgmt-secret-token-1234567890123456"})
        self.assertEqual(act.status_code, 200)
        self.assertEqual(act.json()["active_count"], 0)

        idx = mgmt_client.get("/internal/dashboard/index.html", headers={"Authorization": "Bearer mgmt-secret-token-1234567890123456"})
        self.assertEqual(idx.status_code, 200)
        self.assertIn("jimeng", idx.text)


if __name__ == "__main__":
    unittest.main()
