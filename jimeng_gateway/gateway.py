"""Single-writer Jimeng channel gateway coordinating OAuth, refresh, video generation, and sample promotion."""
from __future__ import annotations

import base64
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid
from typing import Any

from . import __version__
from .cli import DreaminaCLI, ProviderError, classify_error, validate_proxy_url
from .metadata import CHANNEL_ID, MODEL_SPECS, load_channel_metadata
from .store import JimengStore, utcnow


class GatewayError(RuntimeError):
    def __init__(self, code: str, status: int = 400, *, field: str | None = None):
        self.field = field
        self.code = code
        self.status = status
        super().__init__(code)


class JimengGateway:
    def __init__(
        self,
        *,
        root: Path,
        organization_id: str,
        cli: DreaminaCLI | None = None,
        channel_yaml: Path | None = None,
        first_validation_json: str = "",
        canvas_name: str = "VerdantFlare-Channel",
    ):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.organization_id = organization_id
        self.canvas_name = canvas_name
        self.store = JimengStore(self.root / "jimeng.db")
        self.store.ensure_account(organization_id)
        self.metadata = load_channel_metadata(channel_yaml)
        self.first_validation = self._parse_first_validation(first_validation_json)
        self._lock = threading.RLock()
        self._oauth_wait_thread: threading.Thread | None = None
        self._oauth_wait_state: dict[str, Any] = {"status": "idle"}
        self.accepting = True
        self.cli = cli or DreaminaCLI(
            Path(os.environ.get("DREAMINA_CANVAS_BIN", "/usr/local/bin/dreamina-canvas")),
            self.root / "cli",
            proxy_resolver=self._current_proxy_url,
        )

    @staticmethod
    def _parse_first_validation(raw: str) -> dict[str, Any] | None:
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return obj if isinstance(obj, dict) else None

    def _current_proxy_url(self) -> str | None:
        acct = self.store.get_account()
        return acct["proxy_url"] if acct else None

    def capabilities_document(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "channel_id": CHANNEL_ID,
            "channel_name": self.metadata["channel_name"],
            "version": __version__,
            "capabilities": self.metadata["capabilities"],
        }

    def _capability_entry(self, model_id: str, operation: str) -> dict[str, Any] | None:
        for cap in self.metadata["capabilities"]:
            if cap["model_id"] == model_id and cap["operation"] == operation:
                return cap
        return None

    def _check_execution_admission(self, capability: dict[str, Any], project_id: str) -> bool:
        state = capability["execution_state"]
        if state == "enabled":
            return False
        raise GatewayError("capability_not_supported", 403)

    # ---- Account & OAuth Management ----

    def get_account(self) -> dict[str, Any]:
        return self.store.ensure_account(self.organization_id)

    def patch_account(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        expected = payload.get("expected_revision")
        if type(expected) is not int:
            raise GatewayError("invalid_revision", 422)
        status = payload.get("status")
        if status is not None and status not in {"active", "disabled"}:
            raise GatewayError("invalid_status", 422)
        update_proxy = "proxy_url" in payload or "proxy_id" in payload
        proxy_url = None
        if update_proxy:
            try:
                proxy_url = validate_proxy_url(payload.get("proxy_url"))
            except ValueError:
                raise GatewayError("invalid_proxy_url", 422) from None
        try:
            return self.store.update_account_patch(
                account_id,
                expected_revision=expected,
                display_name=payload.get("display_name"),
                status=status,
                proxy_id=payload.get("proxy_id"),
                proxy_url=proxy_url,
                update_proxy=update_proxy,
            )
        except KeyError:
            raise GatewayError("account_not_found", 404) from None
        except ValueError:
            raise GatewayError("revision_conflict", 409) from None

    def refresh_account(self, account_id: str = "jimeng-main") -> dict[str, Any]:
        with self._lock:
            try:
                resp = self.cli.run_json(["auth", "account"], timeout=30)
            except ProviderError as exc:
                if exc.code == "authorization_required":
                    self.store.save_account_observation(account_id, authorized=False, last_refresh_error=exc.code)
                    raise GatewayError("authorization_required", 409) from None
                raise GatewayError("channel_unavailable", 503) from None
            data = resp.get("data") or {}
            credits_obj = data.get("credits") or {}
            return self.store.save_account_observation(
                account_id,
                authorized=True,
                upstream_user_id=str(data.get("userId") or "") or None,
                upstream_display_name=str(data.get("displayName") or "") or None,
                vip_level=str(data.get("vipLevel") or "") or None,
                vip_expires_at=str(data.get("vipLevelExpiresAt") or "") or None,
                available_credits=str(data.get("availableCredits") or credits_obj.get("available") or ""),
                credits_details=credits_obj.get("details") if isinstance(credits_obj.get("details"), list) else [],
                last_account_obs_at=utcnow(),
                clear_refresh_error=True,
            )

    def refresh_oauth_token(self, account_id: str = "jimeng-main") -> dict[str, Any]:
        with self._lock:
            try:
                resp = self.cli.run_json(["auth", "refresh"], timeout=45)
            except ProviderError as exc:
                self.store.save_account_observation(account_id, last_refresh_error=exc.code)
                raise GatewayError(exc.code, 503 if exc.code != "authorization_required" else 409) from None
            data = resp.get("data") or {}
            state_obj = data.get("state") or {}
            return self.store.save_account_observation(
                account_id,
                authorized=True,
                token_expires_at=str(state_obj.get("expiresAt") or data.get("expiresAt") or "") or None,
                last_refresh_at=utcnow(),
                clear_refresh_error=True,
            )

    def _ensure_canvas_locked(self, account_id: str = "jimeng-main") -> str:
        acct = self.store.ensure_account(self.organization_id, account_id)
        if acct.get("canvas_project_id"):
            return str(acct["canvas_project_id"])
        resp = self.cli.run_json(["canvas", "create", self.canvas_name, "--use"], timeout=45)
        project = (resp.get("data") or {}).get("project") or {}
        project_id = str(project.get("projectId") or "")
        if not project_id:
            raise GatewayError("channel_unavailable", 503)
        self.store.save_account_observation(
            account_id,
            canvas_project_id=project_id,
            canvas_web_url=str(project.get("webUrl") or "") or None,
        )
        return project_id

    def start_oauth_login(self, *, wait_async: bool = True) -> dict[str, Any]:
        with self._lock:
            try:
                resp = self.cli.run_json(["auth", "login", "--no-browser"], timeout=30)
            except ProviderError as exc:
                raise GatewayError(exc.code, 503) from None
            data = resp.get("data") or {}
            status = data.get("status")
            if status in {"logged_in", "reused"}:
                state_obj = data.get("state") or {}
                self.store.save_account_observation(
                    "jimeng-main",
                    authorized=True,
                    token_expires_at=str(state_obj.get("expiresAt") or "") or None,
                    last_refresh_at=utcnow(),
                    clear_refresh_error=True,
                )
                self._oauth_wait_state = {"status": "logged_in", "updated_at": utcnow()}
                return {"status": status, "challenge": None}
            challenge = data.get("challenge") or {}
            device_code = str(challenge.get("deviceCode") or "")
            if not device_code:
                raise GatewayError("channel_unavailable", 503)
            self._oauth_wait_state = {
                "status": "waiting",
                "expires_at": challenge.get("expiresAt"),
                "updated_at": utcnow(),
            }
            if wait_async:
                t = threading.Thread(
                    target=self._wait_oauth_worker,
                    args=(device_code,),
                    daemon=True,
                    name="jimeng-oauth-wait",
                )
                self._oauth_wait_thread = t
                t.start()
            return {
                "status": "authorization_required",
                "verification_uri": challenge.get("verificationUriComplete") or challenge.get("verificationUri"),
                "expires_at": challenge.get("expiresAt"),
            }

    def _wait_oauth_worker(self, device_code: str) -> None:
        try:
            resp = self.cli.run_json(["auth", "wait", "--device-code", device_code, "--timeout", "5m"], timeout=315)
            data = resp.get("data") or {}
            state_obj = data.get("state") or {}
            with self._lock:
                self.store.save_account_observation(
                    "jimeng-main",
                    authorized=True,
                    token_expires_at=str(state_obj.get("expiresAt") or "") or None,
                    last_refresh_at=utcnow(),
                    clear_refresh_error=True,
                )
                try:
                    self.refresh_account("jimeng-main")
                    self._ensure_canvas_locked("jimeng-main")
                except GatewayError:
                    pass
                self._oauth_wait_state = {"status": "logged_in", "updated_at": utcnow()}
        except ProviderError as exc:
            self._oauth_wait_state = {"status": "failed", "reason": exc.code, "updated_at": utcnow()}

    def oauth_status(self) -> dict[str, Any]:
        acct = self.get_account()
        return {
            "authorized": acct["authorized"],
            "token_expires_at": acct["token_expires_at"],
            "last_refresh_at": acct["last_refresh_at"],
            "last_refresh_error": acct["last_refresh_error"],
            "wait_state": dict(self._oauth_wait_state),
        }

    # ---- Execution Calls ----

    @staticmethod
    def _mode_to_cli(mode: str) -> str:
        mapping = {
            "text_to_video": "t2v",
            "image_to_video": "first_last_frame",
            "first_last_frame_to_video": "first_last_frame",
            "reference_to_video": "m2v",
        }
        if mode not in mapping:
            raise GatewayError("unsupported_mode", 422)
        return mapping[mode]

    def _upload_references(self, canvas_id: str, references: dict[str, Any]) -> list[str]:
        uploaded: list[str] = []
        with tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
            idx = 0
            for kind, ext in (("images", ".png"), ("videos", ".mp4"), ("audios", ".wav")):
                for item in references.get(kind) or []:
                    idx += 1
                    b64 = item.get("data_base64")
                    if not isinstance(b64, str) or not b64:
                        raise GatewayError("invalid_reference_payload", 422)
                    raw = base64.b64decode(b64, validate=True)
                    fname = Path(tmpdir) / f"ref_{idx}{ext}"
                    fname.write_bytes(raw)
                    res = self.cli.run_json(
                        ["resource", "upload", "--file", str(fname), "--project-id", canvas_id],
                        timeout=120,
                    )
                    rid = str((res.get("data") or {}).get("resourceId") or "")
                    if not rid:
                        raise GatewayError("reference_upload_failed", 502)
                    uploaded.append(rid)
        return uploaded

    def budget(self, org_id, request):
        if not org_id or org_id != self.organization_id:
            raise GatewayError("forbidden", 403)
        if not isinstance(request, dict) or request.get("action") not in ("list", "quote"):
            raise GatewayError("invalid_argument", 422, field="action")
        listing = request["action"] == "list"
        fields = ["action", "operation"]
        if not listing:
            fields.extend(["model_id", "count", "spec"])
        if set(request).difference(fields):
            raise GatewayError("unsupported_parameter", 422, field="request")
        for key in fields:
            if key not in request:
                raise GatewayError("invalid_argument", 422, field=key)
        operation = request["operation"]
        if operation not in ("video.generate", "video.promote_sample"):
            raise GatewayError("capability_not_supported", 422)
        rows = []
        for model, definition in MODEL_SPECS.items():
            cap = self._capability_entry(model, operation)
            if not cap or cap["execution_state"] != "enabled" or definition.operation != operation:
                continue
            row = dict(model_id=model, operation=operation, unit="credits",
                       resolution=list(definition.resolutions), mode=list(definition.modes))
            if operation == "video.generate":
                row.update(duration_seconds=list(range(definition.min_duration, definition.max_duration + 1)),
                           aspect_ratio=list(definition.ratios))
            rows.append(row)
        if listing:
            return dict(source=CHANNEL_ID, models=rows)
        model, count, spec = request["model_id"], request["count"], request["spec"]
        row = next((r for r in rows if r["model_id"] == model), None)
        if not row:
            raise GatewayError("capability_not_supported", 422)
        if type(count) is not int or count < 1:
            raise GatewayError("invalid_argument", 422, field="count")
        if not isinstance(spec, dict):
            raise GatewayError("invalid_argument", 422, field="spec")
        dimensions = {k: v for k, v in row.items() if isinstance(v, list)}
        if set(spec).difference(dimensions):
            raise GatewayError("unsupported_parameter", 422, field="spec")
        for key, choices in dimensions.items():
            if type(spec.get(key)) is not type(choices[0]) or spec[key] not in choices:
                raise GatewayError("invalid_argument", 422, field="spec." + key)
        # The CLI only reports a quote after submission. Balance and maxima are not prices.
        return dict(source=CHANNEL_ID, model_id=model, operation=operation, count=count,
                    unit="credits", status="unknown", amount=None, reason="rate_unknown")

    def create_call(self, payload: dict[str, Any]) -> dict[str, Any]:
        removed = ("budget_limit", "budget_unit", "price_ceiling", "credit_ceiling",
                   "budget_per_call", "total_budget", "points", "platform_points",
                   "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved")
        params = payload.get("parameters", {})
        if not isinstance(params, dict):
            raise GatewayError("invalid_request", 422)
        for field in removed:
            if field in payload or field in params:
                raise GatewayError("unsupported_parameter", 422, field=field)
        if not self.accepting:
            raise GatewayError("channel_unavailable", 503)
        org_id = str(payload.get("organization_id") or "")
        project_id = str(payload.get("project_id") or "")
        user_id = str(payload.get("user_id") or "")
        domain_task_id = str(payload.get("domain_task_id") or "")
        idem_key = str(payload.get("idempotency_key") or "")
        model_id = str(payload.get("model_id") or "")
        operation = str(payload.get("operation") or "")
        params = payload.get("parameters") or {}
        if not (org_id and project_id and user_id and domain_task_id and idem_key and model_id and operation):
            raise GatewayError("invalid_request", 422)
        if org_id != self.organization_id:
            raise GatewayError("forbidden", 403)
        if model_id not in MODEL_SPECS or MODEL_SPECS[model_id].operation != operation:
            raise GatewayError("capability_not_supported", 422)
        cap = self._capability_entry(model_id, operation)
        if cap is None:
            raise GatewayError("capability_not_supported", 422)
        validation_run = self._check_execution_admission(cap, project_id)

        acct = self.get_account()
        if acct["status"] != "active":
            raise GatewayError("account_disabled", 403)
        if not acct["authorized"]:
            raise GatewayError("authorization_required", 409)

        spec = MODEL_SPECS[model_id]
        source_call_id = None
        source_node_id = None
        source_canvas_id = None
        if operation == "video.promote_sample":
            source_call_id = str(params.get("source_call_id") or "")
            if not source_call_id:
                raise GatewayError("source_call_required", 422)
            source = self.store.get_call(source_call_id, organization_id=org_id)
            if (
                source is None
                or source["project_id"] != project_id
                or source["model_id"] != "kling_4_5_preview_draft"
                or source["state"] != "succeeded"
                or not source.get("node_id")
            ):
                raise GatewayError("invalid_source_sample", 422)
            source_node_id = str(source["node_id"])
            source_canvas_id = str(source["canvas_project_id"] or "")

        def fingerprint(data):
            raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()

        inputs = dict(organization_id=org_id, project_id=project_id, model_id=model_id,
                      operation=operation, parameters=params)
        digest = fingerprint(inputs)
        legacy_digest = fingerprint(dict(inputs, budget_limit=None))

        now = utcnow()
        call_id = f"jm_{uuid.uuid4().hex[:16]}"
        submit_id = str(uuid.uuid4())

        with self._lock:
            canvas_id = source_canvas_id or self._ensure_canvas_locked(acct["account_id"])
            try:
                call, created = self.store.create_call_intent(
                    {
                        "call_id": call_id,
                        "organization_id": org_id,
                        "project_id": project_id,
                        "user_id": user_id,
                        "domain_task_id": domain_task_id,
                        "idempotency_key": idem_key,
                        "request_digest": digest,
                        "account_id": acct["account_id"],
                        "capability_id": cap["capability_id"],
                        "model_id": model_id,
                        "operation": operation,
                        "upstream_model": spec.upstream_model,
                        "submit_id": submit_id,
                        "canvas_project_id": canvas_id,
                        "source_call_id": source_call_id,
                        "budget_credits": None,
                        "legacy_digest": legacy_digest,
                        "validation_run": int(validation_run),
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            except ValueError:
                raise GatewayError("idempotency_conflict", 409) from None
            if not created:
                return call

            try:
                if operation == "video.promote_sample":
                    res_val = str(params.get("resolution") or "1080p").lower()
                    if res_val not in spec.resolution_cli_map:
                        raise GatewayError("unsupported_resolution", 422)
                    args = [
                        "node",
                        "promote",
                        "video-sample",
                        "--project-id",
                        canvas_id,
                        "--node-id",
                        source_node_id,
                        "--resolution",
                        spec.resolution_cli_map[res_val],
                        "--submit-id",
                        submit_id,
                    ]
                else:
                    mode = str(params.get("mode") or "text_to_video")
                    if mode not in spec.modes:
                        raise GatewayError("unsupported_mode", 422)
                    res_val = str(params.get("resolution") or spec.resolutions[0]).lower()
                    if res_val not in spec.resolution_cli_map:
                        raise GatewayError("unsupported_resolution", 422)
                    ratio = str(params.get("aspect_ratio") or "16:9")
                    if ratio not in spec.ratios:
                        raise GatewayError("unsupported_ratio", 422)
                    duration = int(params.get("duration_seconds") or spec.min_duration)
                    if not spec.min_duration <= duration <= spec.max_duration:
                        raise GatewayError("unsupported_duration", 422)
                    prompt = str(params.get("prompt") or "").strip()
                    if mode == "text_to_video" and not prompt:
                        raise GatewayError("invalid_prompt", 422)

                    ref_ids = self._upload_references(canvas_id, payload.get("references") or {})
                    args = [
                        "node",
                        "create",
                        "video",
                        "--project-id",
                        canvas_id,
                        "--mode",
                        self._mode_to_cli(mode),
                        "--model",
                        spec.upstream_model,
                        "--ratio",
                        ratio,
                        "--resolution",
                        spec.resolution_cli_map[res_val],
                        "--duration",
                        str(duration),
                        "--count",
                        "1",
                        "--submit-id",
                        submit_id,
                        "--run",
                    ]
                    if prompt:
                        args.extend(["--prompt", prompt])
                    for rid in ref_ids:
                        args.extend(["--ref", f"res:{rid}"])

                # Both create and promote require confirmation in non-interactive mode.
                args.append("--yes")
                resp = self.cli.run_json(args, timeout=120)
                data = resp.get("data") or {}
                if not isinstance(data, dict):
                    raise ProviderError("acceptance_unknown")
                submission = data.get("submission") or {}
                if not isinstance(submission, dict):
                    raise ProviderError("acceptance_unknown")
                returned_submit = data.get("submitId") or submission.get("submitId")
                if operation == "video.promote_sample":
                    # Promotion returns a top-level submitId. Never switch to a
                    # different operation or count a quote alone as acceptance.
                    if returned_submit != submit_id:
                        raise ProviderError("acceptance_unknown")
                    if str(data.get("state") or "").lower() in {"awaiting_confirmation", "unconfirmed"}:
                        raise ProviderError("acceptance_unknown")
                node_id = str((data.get("node") or {}).get("nodeId") or data.get("nodeId") or "") or None
                sample_exp = str(data.get("sampleExpiresAt") or submission.get("sampleExpiresAt") or "") or None
                quoted = submission.get("quotedCredits")
                if quoted is None:
                    quoted = data.get("quotedCredits")
                return self.store.update_call(
                    call["call_id"],
                    submit_id=str(returned_submit or submit_id),
                    node_id=node_id,
                    sample_expires_at=sample_exp,
                    budget_credits=str(quoted) if quoted is not None else None,
                    accepted=1,
                    state="accepted",
                    reason_code=None,
                )
            except GatewayError as exc:
                return self.store.update_call(
                    call["call_id"],
                    accepted=0,
                    state="rejected",
                    reason_code=exc.code,
                )
            except ProviderError as exc:
                if exc.code in {
                    "invalid_request", "quota_exhausted", "cost_unknown",
                    "sample_expired", "provider_rejected", "authorization_required",
                }:
                    return self.store.update_call(
                        call["call_id"],
                        accepted=0,
                        state="rejected",
                        reason_code=exc.code,
                    )
                # Timeout / transport loss / unknown -> accepted=None, never auto-resubmit.
                return self.store.update_call(
                    call["call_id"],
                    accepted=None,
                    state="acceptance_unknown",
                    reason_code=exc.code,
                )

    def get_call(self, call_id: str, *, organization_id: str, poll: bool = True) -> dict[str, Any]:
        call = self.store.get_call(call_id, organization_id=organization_id)
        if call is None:
            raise GatewayError("call_not_found", 404)
        if not poll or call["state"] in {"succeeded", "failed", "rejected"}:
            return call
        with self._lock:
            try:
                resp = self.cli.run_json(
                    ["operation", "status", call["submit_id"], "--project-id", call["canvas_project_id"] or ""],
                    timeout=45,
                )
            except ProviderError:
                # Query error never overwrites accepted/unknown status into rejected.
                return call
            data = resp.get("data") or {}
            if data.get("operationRef") and data["operationRef"] != call["submit_id"]:
                return call
            op_state = str(data.get("state") or "").lower()
            resources = data.get("resources") or []
            # A failed status query is not a failed submission. Only an explicit
            # negative outcome for the original write can resolve it as rejected.
            outcome = str(data.get("submissionOutcome") or "").lower()
            if outcome == "rejected":
                if (call["accepted"] is not None or resources or data.get("operationRef") != call["submit_id"]
                        or op_state not in {"", "rejected", "failed"}):
                    return call
                error = data.get("submissionError")
                reason = classify_error(error) if isinstance(error, dict) else "provider_rejected"
                return self.store.update_call(
                    call_id, accepted=0, state="rejected",
                    reason_code="provider_rejected" if reason == "acceptance_unknown" else reason,
                )
            if call["accepted"] is None and not resources and outcome and outcome != "accepted":
                return call
            first_res = resources[0] if resources and isinstance(resources[0], dict) else {}
            res_id = str(first_res.get("resourceId") or call.get("resource_id") or "") or None
            res_state = str(first_res.get("state") or "").lower()
            sample_exp = str(first_res.get("sampleExpiresAt") or call.get("sample_expires_at") or "") or None
            settled = data.get("settledCredits") or first_res.get("settledCredits")

            if op_state in {"succeeded", "completed"} or res_state == "succeeded":
                return self.store.update_call(
                    call["call_id"],
                    accepted=1,
                    state="succeeded",
                    resource_id=res_id,
                    sample_expires_at=sample_exp,
                    settlement_credits=str(settled) if settled is not None else call.get("settlement_credits"),
                    reason_code=None,
                )
            if op_state == "failed" or res_state == "failed":
                return self.store.update_call(
                    call["call_id"],
                    accepted=1,
                    state="failed",
                    resource_id=res_id,
                    reason_code=str(data.get("serviceCode") or first_res.get("serviceCode") or "generation_failed"),
                )
            if op_state in {"pending", "running", "in_progress"}:
                return self.store.update_call(
                    call["call_id"],
                    accepted=1,
                    state="running",
                    resource_id=res_id,
                    reason_code=None,
                )
            return call

    def get_call_result_bytes(self, call_id: str, *, organization_id: str) -> tuple[bytes, str, dict[str, Any]]:
        call = self.get_call(call_id, organization_id=organization_id, poll=True)
        if call["state"] != "succeeded" or not call.get("resource_id"):
            raise GatewayError("result_not_ready", 409)
        result_file = Path(call["result_path"]) if call.get("result_path") else None
        if result_file and result_file.is_file():
            return result_file.read_bytes(), "video/mp4", call
        out_dir = self.root / "results"
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = out_dir / f"{call['call_id']}.mp4"
        with self._lock:
            try:
                self.cli.run_json(
                    [
                        "resource",
                        "download",
                        call["resource_id"],
                        "--project-id",
                        call["canvas_project_id"] or "",
                        "--output",
                        str(target),
                    ],
                    timeout=180,
                )
            except ProviderError as exc:
                raise GatewayError(exc.code, 502) from None
            if not target.is_file() or target.stat().st_size == 0:
                raise GatewayError("result_download_empty", 502)
            updated = self.store.update_call(call["call_id"], result_path=str(target))
            return target.read_bytes(), "video/mp4", updated

    def activity_summary(self) -> dict[str, Any]:
        active, submitted = self.store.activity_counts()
        return {
            "schema_version": 1,
            "scope": "installation",
            "active_count": active,
            "submitted_count": submitted,
        }
