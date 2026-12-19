# -*- coding: utf-8 -*-
"""AegisGate HTTP 路由网关与嵌入式应用入口（18 路由安全加固与高性能版）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pathlib
from typing import Any
import weakref

from . import __version__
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
from .config import DEFAULT_PAGE_LIMIT, MAX_REQUEST_BODY_BYTES
from .contagion_graph import manage_sanctioned_entity
from .db import init_schema
from .doc_writer import retire_compliance_document, upsert_compliance_document
from .ledger_ops import (
    consume_tenant_quota,
    redeem_override_token,
    transfer_tenant_quota,
)
from .middleware import (
    extract_raw_body,
    parse_json_payload,
    parse_strict_bool,
    parse_strict_int,
    parse_strict_str,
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
from .state import ConflictError, acquire_engine, release_engine


class AegisGateway:
    """多租户风控与合规检索统一网关实例（绑定有界连接池与多租户隔离增量状态引擎）。"""

    def __init__(self, db_path: str | pathlib.Path, storage_dir: str | pathlib.Path) -> None:
        self.db_path = str(pathlib.Path(db_path).resolve())
        self.storage_dir = str(pathlib.Path(storage_dir).resolve())
        init_schema(self.db_path)
        self._engine = acquire_engine(self.db_path)
        self._finalizer = weakref.finalize(self, release_engine, self.db_path)

    def close(self) -> None:
        """显式释放网关持有的引擎引用（引用归零时关闭连接池并回收索引内存）。"""
        if self._finalizer.alive:
            self._finalizer()

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        """处理一次网关调用，返回 (status_code, response_headers, response_json_dict)。"""
        req_method = str(method or "").upper().strip()
        req_headers = dict(headers or {})
        resp_headers = {"Content-Type": "application/json; charset=utf-8"}

        try:
            route, query_params = parse_url_and_query(path)

            if req_method == "GET" and route == "/api/v1/health":
                # 严禁响应 debug=1 或暴露任何内部配置、物理路径与密钥
                return 200, resp_headers, {
                    "status": "ok",
                    "service": "aegis-gateway",
                    "version": __version__,
                }

            now_ov_str = query_params.get("_now_ts")
            now_ov = (
                parse_strict_int(now_ov_str, "_now_ts", min_val=0, allow_str=True)
                if now_ov_str
                else None
            )

            if req_method == "POST" and route == "/api/v1/webhooks/settlement-callback":
                # 先仅提取原始报文完成常量时间 HMAC 验签与时间窗校验，再执行深度受控 JSON 解析
                raw_body = extract_raw_body(body)
                res = process_settlement_webhook(
                    self.db_path,
                    req_headers,
                    raw_body,
                    now_override=now_ov,
                    engine=self._engine,
                )
                return 200, resp_headers, res

            caller = authenticate_caller(
                self.db_path,
                req_headers,
                now_override=now_ov,
                engine=self._engine,
            )

            if req_method == "GET" and route == "/api/v1/docs/search":
                q = query_params.get("q", "")
                category = query_params.get("category", "")
                tag_filter = query_params.get("tag_filter", "")
                dedup_flag = query_params.get("deduplicate", "1") != "0"
                sort_by = query_params.get("sort_by") or "score"
                sort_dir = query_params.get("sort_dir") or "desc"
                limit_str = query_params.get("limit")
                offset_str = query_params.get("offset")
                limit = (
                    parse_strict_int(limit_str, "limit", allow_str=True)
                    if limit_str is not None and limit_str != ""
                    else DEFAULT_PAGE_LIMIT
                )
                offset = (
                    parse_strict_int(offset_str, "offset", allow_str=True)
                    if offset_str is not None and offset_str != ""
                    else 0
                )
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
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/upsert":
                data, _ = parse_json_payload(body)
                res = upsert_compliance_document(
                    self.db_path, caller, data, engine=self._engine
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/retire":
                data, _ = parse_json_payload(body)
                res = retire_compliance_document(
                    self.db_path,
                    caller,
                    parse_strict_str(data.get("doc_id"), "doc_id", max_len=128),
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/batch-get":
                data, _ = parse_json_payload(body)
                res = batch_get_documents(
                    self.db_path,
                    caller,
                    data.get("doc_ids"),  # type: ignore[arg-type]
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/quarantine":
                data, _ = parse_json_payload(body)
                res = set_document_quarantine(
                    self.db_path,
                    caller,
                    doc_id=parse_strict_str(data.get("doc_id"), "doc_id", max_len=128),
                    quarantined=parse_strict_bool(data.get("quarantined"), "quarantined", default=True),
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/grants/revoke":
                data, _ = parse_json_payload(body)
                res = revoke_or_grant_role(
                    self.db_path,
                    caller,
                    target_user_id=parse_strict_str(data.get("user_id"), "user_id", max_len=128),
                    role_name=parse_strict_str(data.get("role"), "role", max_len=64),
                    action=parse_strict_str(
                        data.get("action"), "action", required=False, max_len=16, default="revoke"
                    )
                    or "revoke",
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/delegations":
                data, _ = parse_json_payload(body)
                act = (
                    parse_strict_str(
                        data.get("action"), "action", required=False, max_len=16, default="create"
                    )
                    or "create"
                )
                grantor_raw = data.get("grantor_user_id")
                grantor_uid = (
                    parse_strict_str(grantor_raw, "grantor_user_id", max_len=128)
                    if grantor_raw is not None and grantor_raw != ""
                    else caller.user_id
                )
                grantee_uid = parse_strict_str(data.get("grantee_user_id"), "grantee_user_id", max_len=128)
                del_role = parse_strict_str(data.get("delegated_role"), "delegated_role", max_len=64)
                if act == "create":
                    s_at = parse_strict_int(data.get("starts_at"), "starts_at", min_val=0)
                    e_at = parse_strict_int(data.get("expires_at"), "expires_at", min_val=1)
                else:
                    s_at = parse_strict_int(data.get("starts_at"), "starts_at", min_val=0, default=0)
                    e_at = parse_strict_int(data.get("expires_at"), "expires_at", min_val=0, default=0)
                res = manage_role_delegation(
                    self.db_path,
                    caller,
                    grantor_user_id=grantor_uid,
                    grantee_user_id=grantee_uid,
                    delegated_role=del_role,
                    starts_at=s_at,
                    expires_at=e_at,
                    action=act,
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/doc-acl":
                data, _ = parse_json_payload(body)
                res = configure_doc_acl_rule(
                    self.db_path,
                    caller,
                    doc_id=parse_strict_str(data.get("doc_id"), "doc_id", max_len=128),
                    subject_type=parse_strict_str(data.get("subject_type"), "subject_type", max_len=16),
                    subject_id=parse_strict_str(data.get("subject_id"), "subject_id", max_len=128),
                    effect=parse_strict_str(
                        data.get("effect"), "effect", required=False, max_len=16, default="DENY"
                    )
                    or "DENY",
                    active=parse_strict_bool(data.get("active"), "active", default=True),
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/sanctions":
                data, _ = parse_json_payload(body)
                res = manage_sanctioned_entity(
                    self.db_path,
                    caller,
                    entity_id=parse_strict_str(data.get("entity_id"), "entity_id", max_len=128),
                    list_source=parse_strict_str(
                        data.get("list_source"), "list_source", required=False, max_len=64, default="OFAC_SDN"
                    )
                    or "OFAC_SDN",
                    active=parse_strict_bool(data.get("active"), "active", default=True),
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/policies":
                data, _ = parse_json_payload(body)
                res = update_tenant_policy(self.db_path, caller, data, engine=self._engine)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/evaluate-batch":
                data, _ = parse_json_payload(body)
                res = evaluate_transaction_batch(
                    self.db_path,
                    caller,
                    batch_id=parse_strict_str(data.get("batch_id"), "batch_id", max_len=128),
                    transactions=data.get("transactions"),  # type: ignore[arg-type]
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/simulate-rule":
                data, _ = parse_json_payload(body)
                rule_tree = data.get("rule_tree")
                sample_tx = data.get("sample_tx")
                if not isinstance(rule_tree, dict) or not isinstance(sample_tx, dict):
                    raise ValueError("rule_tree and sample_tx must be JSON objects")
                res = simulate_custom_rule(rule_tree, sample_tx)
                return 200, resp_headers, res

            if req_method == "GET" and route.startswith("/api/v1/risk/decisions/"):
                decision_id = route.split("/api/v1/risk/decisions/", 1)[1].strip("/")
                res = get_risk_decision_detail(
                    self.db_path, caller, decision_id, engine=self._engine
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/consume":
                data, _ = parse_json_payload(body)
                res = consume_tenant_quota(
                    self.db_path,
                    caller,
                    quota_type=parse_strict_str(data.get("quota_type"), "quota_type", max_len=64),
                    amount=parse_strict_int(data.get("amount"), "amount", min_val=1, default=1),
                    engine=self._engine,
                )
                status_code = 200 if res.get("accepted") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/transfer":
                data, _ = parse_json_payload(body)
                res = transfer_tenant_quota(
                    self.db_path,
                    caller,
                    from_quota=parse_strict_str(data.get("from_quota"), "from_quota", max_len=64),
                    to_quota=parse_strict_str(data.get("to_quota"), "to_quota", max_len=64),
                    amount=parse_strict_int(data.get("amount"), "amount", min_val=1),
                    engine=self._engine,
                )
                status_code = 200 if res.get("transferred") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/override-token/redeem":
                data, _ = parse_json_payload(body)
                res = redeem_override_token(
                    self.db_path,
                    caller,
                    token_id=parse_strict_str(data.get("token_id"), "token_id", max_len=128),
                    tx_ref=parse_strict_str(
                        data.get("tx_ref"), "tx_ref", required=False, max_len=128, default=""
                    ),
                    engine=self._engine,
                )
                status_code = 200 if res.get("redeemed") else 409
                return status_code, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/export-digest":
                s_str = query_params.get("start_ts")
                e_str = query_params.get("end_ts")
                s_ts = parse_strict_int(s_str, "start_ts", allow_str=True) if s_str else None
                e_ts = parse_strict_int(e_str, "end_ts", allow_str=True) if e_str else None
                sev = query_params.get("severity", "")
                slim_str = query_params.get("sample_limit")
                slim = (
                    parse_strict_int(slim_str, "sample_limit", min_val=0, allow_str=True)
                    if slim_str is not None and slim_str != ""
                    else 10
                )
                res = export_audit_digest(
                    self.db_path,
                    caller,
                    start_ts=s_ts,
                    end_ts=e_ts,
                    severity=sev,
                    sample_limit=slim,
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/audit/report-template":
                data, _ = parse_json_payload(body)
                res = save_report_template(
                    self.db_path,
                    caller,
                    template_id=parse_strict_str(data.get("template_id"), "template_id", max_len=64),
                    title_format=parse_strict_str(data.get("title_format"), "title_format", max_len=200),
                    extra_event_filter=parse_strict_str(
                        data.get("extra_event_filter"),
                        "extra_event_filter",
                        required=False,
                        max_len=64,
                        default="",
                    ),
                    sample_limit=parse_strict_int(
                        data.get("sample_limit"), "sample_limit", min_val=0, default=10
                    ),
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/render-report":
                tpl_id = query_params.get("template_id", "")
                s_str = query_params.get("start_ts")
                e_str = query_params.get("end_ts")
                s_ts = parse_strict_int(s_str, "start_ts", allow_str=True) if s_str else None
                e_ts = parse_strict_int(e_str, "end_ts", allow_str=True) if e_str else None
                res = render_saved_report(
                    self.db_path,
                    caller,
                    template_id=tpl_id,
                    start_ts=s_ts,
                    end_ts=e_ts,
                    engine=self._engine,
                )
                return 200, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/snapshots":
                snap_name = query_params.get("snapshot_name", "")
                res = read_compliance_snapshot(self.storage_dir, caller, snap_name)
                return 200, resp_headers, res

            return 404, resp_headers, {"error": "ROUTE_NOT_FOUND"}

        except AuthError as exc:
            return exc.status_code, resp_headers, {"error": "AUTH_ERROR", "message": str(exc)}
        except ConflictError as exc:
            return exc.status_code, resp_headers, {"error": "CONFLICT", "message": str(exc)}
        except PermissionError as exc:
            return 403, resp_headers, {"error": "FORBIDDEN", "message": str(exc)}
        except LookupError as exc:
            return 404, resp_headers, {"error": "NOT_FOUND", "message": str(exc)}
        except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return 400, resp_headers, {"error": "BAD_REQUEST", "message": str(exc)}
        except Exception:
            # 严禁在 500 响应中泄露堆栈、数据库路径、存储路径或系统主密钥
            return 500, resp_headers, {
                "error": "INTERNAL_SERVER_ERROR",
                "message": "Internal server error",
            }


def create_gateway(db_path: str | pathlib.Path, storage_dir: str | pathlib.Path) -> AegisGateway:
    return AegisGateway(db_path=db_path, storage_dir=storage_dir)


def build_http_server(
    gateway: AegisGateway,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    class GatewayHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, resp_hdrs: dict[str, str], payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            for hk, hv in resp_hdrs.items():
                self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _dispatch(self) -> None:
            resp_hdrs = {"Content-Type": "application/json; charset=utf-8"}
            raw_len = self.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    content_len = parse_strict_int(raw_len, "Content-Length", min_val=0, allow_str=True)
                except ValueError:
                    self._send_json(400, resp_hdrs, {"error": "BAD_REQUEST", "message": "Invalid Content-Length"})
                    return
                if content_len > MAX_REQUEST_BODY_BYTES:
                    self._send_json(
                        413,
                        resp_hdrs,
                        {"error": "PAYLOAD_TOO_LARGE", "message": "Request payload exceeds limit"},
                    )
                    return
            else:
                content_len = 0

            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, out_hdrs, payload = gateway.request(
                self.command,
                self.path,
                headers=hdrs,
                body=raw_body,
            )
            self._send_json(status, out_hdrs, payload)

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
        gw.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
