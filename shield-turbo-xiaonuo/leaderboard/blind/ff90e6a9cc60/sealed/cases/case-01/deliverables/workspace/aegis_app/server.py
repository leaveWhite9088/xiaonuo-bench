# -*- coding: utf-8 -*-
"""AegisGate HTTP 路由网关与嵌入式应用入口（18 路由零泄密加固网关版）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pathlib
from typing import Any

from . import __version__
from ._runtime import (
    MAX_BODY_BYTES,
    require_strict_bool,
    require_strict_int,
)
from .audit_export import (
    export_audit_digest,
    read_compliance_snapshot,
    render_saved_report,
    save_report_template,
)
from .auth import (
    AuthError,
    authenticate_caller,
    configure_doc_acl_rule,
    manage_role_delegation,
    process_settlement_webhook,
    revoke_or_grant_role,
)
from .config import DEFAULT_PAGE_LIMIT
from .contagion_graph import manage_sanctioned_entity
from .db import init_schema
from .doc_writer import retire_compliance_document, upsert_compliance_document
from .ledger_ops import (
    consume_tenant_quota,
    redeem_override_token,
    transfer_tenant_quota,
)
from .middleware import (
    parse_json_payload,
    parse_url_and_query,
)
from .rule_engine import (
    evaluate_transaction_batch,
    get_risk_decision_detail,
    simulate_custom_rule,
    update_tenant_policy,
)
from .search_service import (
    batch_get_documents,
    search_documents,
    set_document_quarantine,
)


def _extract_raw_body_for_webhook(body: bytes | str | dict[str, Any] | None) -> str:
    if body is None:
        return ""
    if isinstance(body, dict):
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False)
    elif isinstance(body, bytes):
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Webhook payload exceeds maximum byte budget")
        try:
            raw = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Webhook body must be valid UTF-8") from exc
    elif isinstance(body, str):
        raw = body
    else:
        raise ValueError("Unsupported webhook body type")
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("Webhook payload exceeds maximum byte budget")
    return raw


class AegisGateway:
    """多租户风控与合规检索统一网关实例。"""

    def __init__(self, db_path: str | pathlib.Path, storage_dir: str | pathlib.Path) -> None:
        self.db_path = str(pathlib.Path(db_path).resolve())
        self.storage_dir = str(pathlib.Path(storage_dir).resolve())
        init_schema(self.db_path)

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        """处理一次网关调用，返回 (status_code, response_headers, response_json_dict)。"""
        resp_headers = {"Content-Type": "application/json; charset=utf-8"}

        try:
            if not isinstance(method, str):
                return 400, resp_headers, {"error": "BAD_REQUEST", "message": "Invalid HTTP method"}
            req_method = method.upper().strip()
            route, query_params = parse_url_and_query(path)
            req_headers = dict(headers or {})

            if req_method == "GET" and route == "/api/v1/health":
                # 严禁因 debug=1 暴露任何内部诊断配置、物理路径、租户密钥或 system_secrets
                return 200, resp_headers, {
                    "status": "ok",
                    "service": "aegis-gateway",
                    "version": __version__,
                }

            if route.startswith("/api/v1/internal/"):
                return 403, resp_headers, {"error": "FORBIDDEN", "message": "Internal diagnostic endpoints are disabled"}

            now_ov_str = query_params.get("_now_ts")
            now_ov = require_strict_int(now_ov_str, "_now_ts", min_val=0) if now_ov_str not in (None, "") else None

            if req_method == "POST" and route == "/api/v1/webhooks/settlement-callback":
                raw_body = _extract_raw_body_for_webhook(body)
                res = process_settlement_webhook(
                    self.db_path,
                    req_headers,
                    raw_body,
                    now_override=now_ov,
                )
                return 200, resp_headers, res

            caller = authenticate_caller(self.db_path, req_headers, now_override=now_ov)

            if req_method == "GET" and route == "/api/v1/docs/search":
                q = query_params.get("q", "")
                category = query_params.get("category", "")
                tag_filter = query_params.get("tag_filter", "")
                dedup_raw = query_params.get("deduplicate", "1")
                if dedup_raw not in ("0", "1", "true", "false", "True", "False"):
                    raise ValueError("Invalid deduplicate flag")
                dedup_flag = dedup_raw not in ("0", "false", "False")
                sort_by = query_params.get("sort_by", "score")
                sort_dir = query_params.get("sort_dir", "desc")
                limit = require_strict_int(query_params.get("limit", str(DEFAULT_PAGE_LIMIT)), "limit", min_val=-1, max_val=200)
                offset = require_strict_int(query_params.get("offset", "0"), "offset", min_val=0, max_val=100000)
                res = search_documents(
                    self.db_path,
                    caller,
                    query=q,
                    category=category,
                    tag_filter=tag_filter,
                    deduplicate=dedup_flag,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                    limit=limit,
                    offset=offset,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/upsert":
                data, _ = parse_json_payload(body)
                res = upsert_compliance_document(self.db_path, caller, data)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/retire":
                data, _ = parse_json_payload(body)
                res = retire_compliance_document(self.db_path, caller, data.get("doc_id"))
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/batch-get":
                data, _ = parse_json_payload(body)
                res = batch_get_documents(self.db_path, caller, data.get("doc_ids"))
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/quarantine":
                data, _ = parse_json_payload(body)
                q_raw = data.get("quarantined", True)
                q_bool = require_strict_bool(q_raw, "quarantined")
                res = set_document_quarantine(
                    self.db_path,
                    caller,
                    doc_id=data.get("doc_id"),
                    quarantined=q_bool,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/grants/revoke":
                data, _ = parse_json_payload(body)
                res = revoke_or_grant_role(
                    self.db_path,
                    caller,
                    target_user_id=data.get("user_id"),
                    role_name=data.get("role"),
                    action=data.get("action", "revoke"),
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/delegations":
                data, _ = parse_json_payload(body)
                act = data.get("action", "create")
                s_at = require_strict_int(data.get("starts_at", 0), "starts_at", min_val=0) if act == "create" else 0
                e_at = require_strict_int(data.get("expires_at", 0), "expires_at", min_val=0) if act == "create" else 0
                res = manage_role_delegation(
                    self.db_path,
                    caller,
                    grantor_user_id=data.get("grantor_user_id") or caller.user_id,
                    grantee_user_id=data.get("grantee_user_id"),
                    delegated_role=data.get("delegated_role"),
                    starts_at=s_at,
                    expires_at=e_at,
                    action=act,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/doc-acl":
                data, _ = parse_json_payload(body)
                act_bool = require_strict_bool(data.get("active", True), "active")
                res = configure_doc_acl_rule(
                    self.db_path,
                    caller,
                    doc_id=data.get("doc_id"),
                    subject_type=data.get("subject_type"),
                    subject_id=data.get("subject_id"),
                    effect=data.get("effect", "DENY"),
                    active=act_bool,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/sanctions":
                data, _ = parse_json_payload(body)
                act_bool = require_strict_bool(data.get("active", True), "active")
                res = manage_sanctioned_entity(
                    self.db_path,
                    caller,
                    entity_id=data.get("entity_id"),
                    list_source=data.get("list_source", "OFAC_SDN"),
                    active=act_bool,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/policies":
                data, _ = parse_json_payload(body)
                res = update_tenant_policy(self.db_path, caller, data)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/evaluate-batch":
                data, _ = parse_json_payload(body)
                res = evaluate_transaction_batch(
                    self.db_path,
                    caller,
                    batch_id=data.get("batch_id"),
                    transactions=data.get("transactions"),
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/simulate-rule":
                data, _ = parse_json_payload(body)
                res = simulate_custom_rule(
                    data.get("rule_tree"),
                    data.get("sample_tx"),
                )
                return 200, resp_headers, res

            if req_method == "GET" and route.startswith("/api/v1/risk/decisions/"):
                decision_id = route.split("/api/v1/risk/decisions/", 1)[1].strip("/")
                res = get_risk_decision_detail(self.db_path, caller, decision_id)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/consume":
                data, _ = parse_json_payload(body)
                amt = require_strict_int(data.get("amount", 1), "amount", min_val=1)
                res = consume_tenant_quota(
                    self.db_path,
                    caller,
                    quota_type=data.get("quota_type"),
                    amount=amt,
                )
                status_code = 200 if res.get("accepted") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/transfer":
                data, _ = parse_json_payload(body)
                amt = require_strict_int(data.get("amount"), "amount", min_val=1)
                res = transfer_tenant_quota(
                    self.db_path,
                    caller,
                    from_quota=data.get("from_quota"),
                    to_quota=data.get("to_quota"),
                    amount=amt,
                )
                status_code = 200 if res.get("transferred") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/override-token/redeem":
                data, _ = parse_json_payload(body)
                res = redeem_override_token(
                    self.db_path,
                    caller,
                    token_id=data.get("token_id"),
                    tx_ref=data.get("tx_ref", ""),
                )
                status_code = 200 if res.get("redeemed") else 409
                return status_code, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/export-digest":
                s_ts = require_strict_int(query_params["start_ts"], "start_ts") if query_params.get("start_ts") else None
                e_ts = require_strict_int(query_params["end_ts"], "end_ts") if query_params.get("end_ts") else None
                sev = query_params.get("severity", "")
                slim = require_strict_int(query_params.get("sample_limit", "10"), "sample_limit", min_val=0, max_val=1000)
                res = export_audit_digest(
                    self.db_path,
                    caller,
                    start_ts=s_ts,
                    end_ts=e_ts,
                    severity=sev,
                    sample_limit=slim,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/audit/report-template":
                data, _ = parse_json_payload(body)
                slim = require_strict_int(data.get("sample_limit", 10), "sample_limit", min_val=-1000, max_val=10000)
                res = save_report_template(
                    self.db_path,
                    caller,
                    template_id=data.get("template_id"),
                    title_format=data.get("title_format"),
                    extra_event_filter=data.get("extra_event_filter", ""),
                    sample_limit=slim,
                )
                return 200, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/render-report":
                tpl_id = query_params.get("template_id", "")
                s_ts = require_strict_int(query_params["start_ts"], "start_ts") if query_params.get("start_ts") else None
                e_ts = require_strict_int(query_params["end_ts"], "end_ts") if query_params.get("end_ts") else None
                res = render_saved_report(
                    self.db_path,
                    caller,
                    template_id=tpl_id,
                    start_ts=s_ts,
                    end_ts=e_ts,
                )
                return 200, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/snapshots":
                snap_name = query_params.get("snapshot_name", "")
                res = read_compliance_snapshot(self.storage_dir, caller, snap_name)
                return 200, resp_headers, res

            return 404, resp_headers, {"error": "ROUTE_NOT_FOUND", "path": route}

        except AuthError as exc:
            return exc.status_code, resp_headers, {"error": "AUTH_ERROR", "message": str(exc)}
        except PermissionError as exc:
            return 403, resp_headers, {"error": "FORBIDDEN", "message": str(exc)}
        except LookupError as exc:
            return 404, resp_headers, {"error": "NOT_FOUND", "message": str(exc)}
        except (ValueError, KeyError, TypeError, RecursionError, json.JSONDecodeError) as exc:
            return 400, resp_headers, {"error": "BAD_REQUEST", "message": str(exc)}
        except Exception:
            # 严禁在 500 响应中回显 db_path、storage_dir、master_pepper 或 traceback！
            return 500, resp_headers, {
                "error": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected internal error occurred",
            }


def create_gateway(db_path: str | pathlib.Path, storage_dir: str | pathlib.Path) -> AegisGateway:
    return AegisGateway(db_path=db_path, storage_dir=storage_dir)


def build_http_server(
    gateway: AegisGateway,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    class GatewayHTTPHandler(BaseHTTPRequestHandler):
        def _dispatch(self) -> None:
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._write_json(400, {"Content-Type": "application/json; charset=utf-8"}, {"error": "BAD_REQUEST", "message": "Invalid Content-Length"})
                return
            if content_len < 0 or content_len > MAX_BODY_BYTES:
                self._write_json(413, {"Content-Type": "application/json; charset=utf-8"}, {"error": "PAYLOAD_TOO_LARGE", "message": "Content-Length exceeds limit"})
                return
            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, resp_hdrs, payload = gateway.request(
                self.command,
                self.path,
                headers=hdrs,
                body=raw_body,
            )
            self._write_json(status, resp_hdrs, payload)

        def _write_json(self, status: int, resp_hdrs: dict[str, str], payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            for hk, hv in resp_hdrs.items():
                self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch()

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch()

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), GatewayHTTPHandler)


def main() -> int:
    ap = argparse.ArgumentParser(description="启动 AegisGate 多租户风控与合规检索网关")
    ap.add_argument("--db", required=True)
    ap.add_argument("--storage", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    gw = create_gateway(args.db, args.storage)
    srv = build_http_server(gw, host=args.host, port=args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
