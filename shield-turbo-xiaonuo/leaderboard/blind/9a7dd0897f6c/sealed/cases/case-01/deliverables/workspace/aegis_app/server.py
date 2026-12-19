# -*- coding: utf-8 -*-
"""AegisGate HTTP 路由网关与嵌入式应用入口（18 路由加固与运行时集成版）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pathlib
from typing import Any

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
from .config import DEFAULT_PAGE_LIMIT
from .contagion_graph import manage_sanctioned_entity
from .db import GatewayRuntime, init_schema
from .doc_writer import retire_compliance_document, upsert_compliance_document
from .ledger_ops import (
    consume_tenant_quota,
    redeem_override_token,
    transfer_tenant_quota,
)
from .middleware import (
    ConflictError,
    MAX_REQUEST_BYTES,
    PayloadTooLargeError,
    decode_raw_body,
    parse_json_payload,
    parse_url_and_query,
    require_strict_bool,
    require_strict_int,
    require_strict_str,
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


def _opt_query_int(query_params: dict[str, str], key: str, *, min_val: int | None = None, max_val: int | None = None) -> int | None:
    raw = query_params.get(key)
    if raw is None or raw == "":
        return None
    return require_strict_int(raw, key, min_val=min_val, max_val=max_val, allow_str=True)


class AegisGateway:
    """多租户风控与合规检索统一网关实例（内建有界连接池、解耦快照与全局锁偏序运行时）。"""

    def __init__(self, db_path: str | pathlib.Path, storage_dir: str | pathlib.Path) -> None:
        self.db_path = str(pathlib.Path(db_path).resolve())
        self.storage_dir = str(pathlib.Path(storage_dir).resolve())
        init_schema(self.db_path)
        self._runtime = GatewayRuntime(self.db_path)

    def close(self) -> None:
        self._runtime.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any]]:
        """处理一次网关调用，返回 (status_code, response_headers, response_json_dict)。"""
        resp_headers = {
            "Content-Type": "application/json; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
        }

        try:
            req_method = method.upper().strip() if isinstance(method, str) else ""
            route, query_params = parse_url_and_query(path)
            req_headers = dict(headers or {})
            rt = self._runtime

            if req_method == "GET" and route == "/api/v1/health":
                # 严禁通过 ?debug=1 等任何参数暴露内部配置、密钥或物理路径
                return 200, resp_headers, {
                    "status": "ok",
                    "service": "aegis-gateway",
                    "version": __version__,
                }

            now_ov = _opt_query_int(query_params, "_now_ts", min_val=0)

            if req_method == "POST" and route == "/api/v1/webhooks/settlement-callback":
                # 先获取原文完成 HMAC 验签与时间窗校验，再安全解析 JSON，避免未认证 JSON 炸弹消耗
                raw_body = decode_raw_body(body)
                res = process_settlement_webhook(
                    self.db_path,
                    req_headers,
                    raw_body,
                    now_override=now_ov,
                    runtime=rt,
                )
                return 200, resp_headers, res

            caller = authenticate_caller(
                self.db_path,
                req_headers,
                now_override=now_ov,
                runtime=rt,
            )

            if req_method == "GET" and route == "/api/v1/docs/search":
                q = query_params.get("q", "")
                category = query_params.get("category", "")
                tag_filter = query_params.get("tag_filter", "")
                dedup_flag = query_params.get("deduplicate", "1") != "0"
                sort_by = query_params.get("sort_by", "score")
                sort_dir = query_params.get("sort_dir", "desc")
                lim_opt = _opt_query_int(query_params, "limit", min_val=-1, max_val=10000)
                off_opt = _opt_query_int(query_params, "offset", min_val=0)
                res = search_documents(
                    self.db_path,
                    caller,
                    query=q,
                    category=category,
                    tag_filter=tag_filter,
                    deduplicate=dedup_flag,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                    limit=DEFAULT_PAGE_LIMIT if lim_opt is None else lim_opt,
                    offset=0 if off_opt is None else off_opt,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/upsert":
                data, _ = parse_json_payload(body)
                res = upsert_compliance_document(self.db_path, caller, data, runtime=rt)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/retire":
                data, _ = parse_json_payload(body)
                doc_id = require_strict_str(data.get("doc_id"), "doc_id", max_len=128)
                res = retire_compliance_document(self.db_path, caller, doc_id, runtime=rt)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/batch-get":
                data, _ = parse_json_payload(body)
                doc_ids = data.get("doc_ids")
                res = batch_get_documents(self.db_path, caller, doc_ids if doc_ids is not None else [], runtime=rt)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/docs/quarantine":
                data, _ = parse_json_payload(body)
                doc_id = require_strict_str(data.get("doc_id"), "doc_id", max_len=128)
                raw_q = data.get("quarantined")
                q_bool = True if raw_q is None else require_strict_bool(raw_q, "quarantined")
                res = set_document_quarantine(
                    self.db_path,
                    caller,
                    doc_id=doc_id,
                    quarantined=q_bool,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/grants/revoke":
                data, _ = parse_json_payload(body)
                uid = require_strict_str(data.get("user_id"), "user_id", max_len=128)
                role = require_strict_str(data.get("role"), "role", max_len=64)
                raw_act = data.get("action")
                act = "revoke" if raw_act is None else require_strict_str(raw_act, "action", max_len=16)
                res = revoke_or_grant_role(
                    self.db_path,
                    caller,
                    target_user_id=uid,
                    role_name=role,
                    action=act,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/delegations":
                data, _ = parse_json_payload(body)
                raw_grantor = data.get("grantor_user_id")
                grantor = caller.user_id if raw_grantor is None or raw_grantor == "" else require_strict_str(raw_grantor, "grantor_user_id", max_len=128)
                grantee = require_strict_str(data.get("grantee_user_id"), "grantee_user_id", max_len=128)
                del_role = require_strict_str(data.get("delegated_role"), "delegated_role", max_len=64)
                raw_act = data.get("action")
                act = "create" if raw_act is None else require_strict_str(raw_act, "action", max_len=16)
                if act.lower() == "create":
                    if "starts_at" not in data or "expires_at" not in data:
                        raise ValueError("starts_at and expires_at are required for delegation creation")
                    s_at = require_strict_int(data["starts_at"], "starts_at", min_val=0)
                    e_at = require_strict_int(data["expires_at"], "expires_at", min_val=1)
                else:
                    s_at = 0 if data.get("starts_at") is None else require_strict_int(data["starts_at"], "starts_at", min_val=0)
                    e_at = 0 if data.get("expires_at") is None else require_strict_int(data["expires_at"], "expires_at", min_val=0)
                res = manage_role_delegation(
                    self.db_path,
                    caller,
                    grantor_user_id=grantor,
                    grantee_user_id=grantee,
                    delegated_role=del_role,
                    starts_at=s_at,
                    expires_at=e_at,
                    action=act,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/doc-acl":
                data, _ = parse_json_payload(body)
                doc_id = require_strict_str(data.get("doc_id"), "doc_id", max_len=128)
                stype = require_strict_str(data.get("subject_type"), "subject_type", max_len=16)
                sid = require_strict_str(data.get("subject_id"), "subject_id", max_len=128)
                raw_eff = data.get("effect")
                eff = "DENY" if raw_eff is None else require_strict_str(raw_eff, "effect", max_len=16)
                raw_act = data.get("active")
                act_bool = True if raw_act is None else require_strict_bool(raw_act, "active")
                res = configure_doc_acl_rule(
                    self.db_path,
                    caller,
                    doc_id=doc_id,
                    subject_type=stype,
                    subject_id=sid,
                    effect=eff,
                    active=act_bool,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/admin/sanctions":
                data, _ = parse_json_payload(body)
                ent_id = require_strict_str(data.get("entity_id"), "entity_id", max_len=128)
                raw_src = data.get("list_source")
                l_src = "OFAC_SDN" if raw_src is None else require_strict_str(raw_src, "list_source", max_len=64)
                raw_act = data.get("active")
                act_bool = True if raw_act is None else require_strict_bool(raw_act, "active")
                res = manage_sanctioned_entity(
                    self.db_path,
                    caller,
                    entity_id=ent_id,
                    list_source=l_src,
                    active=act_bool,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/policies":
                data, _ = parse_json_payload(body)
                res = update_tenant_policy(self.db_path, caller, data, runtime=rt)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/evaluate-batch":
                data, _ = parse_json_payload(body)
                b_id = require_strict_str(data.get("batch_id"), "batch_id", max_len=128)
                txs = data.get("transactions")
                res = evaluate_transaction_batch(
                    self.db_path,
                    caller,
                    batch_id=b_id,
                    transactions=txs if txs is not None else [],
                    runtime=rt,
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
                res = get_risk_decision_detail(self.db_path, caller, decision_id, runtime=rt)
                return 200, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/consume":
                data, _ = parse_json_payload(body)
                q_type = require_strict_str(data.get("quota_type"), "quota_type", max_len=64)
                raw_amt = data.get("amount")
                amt = 1 if raw_amt is None else require_strict_int(raw_amt, "amount", min_val=1)
                res = consume_tenant_quota(
                    self.db_path,
                    caller,
                    quota_type=q_type,
                    amount=amt,
                    runtime=rt,
                )
                status_code = 200 if res.get("accepted") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/quotas/transfer":
                data, _ = parse_json_payload(body)
                src_q = require_strict_str(data.get("from_quota"), "from_quota", max_len=64)
                dst_q = require_strict_str(data.get("to_quota"), "to_quota", max_len=64)
                if "amount" not in data:
                    raise ValueError("Transfer amount is required")
                amt = require_strict_int(data["amount"], "amount", min_val=1)
                res = transfer_tenant_quota(
                    self.db_path,
                    caller,
                    from_quota=src_q,
                    to_quota=dst_q,
                    amount=amt,
                    runtime=rt,
                )
                status_code = 200 if res.get("transferred") else 409
                return status_code, resp_headers, res

            if req_method == "POST" and route == "/api/v1/risk/override-token/redeem":
                data, _ = parse_json_payload(body)
                tok_id = require_strict_str(data.get("token_id"), "token_id", max_len=128)
                raw_ref = data.get("tx_ref")
                tx_ref = "" if raw_ref is None else require_strict_str(raw_ref, "tx_ref", allow_empty=True, max_len=128)
                res = redeem_override_token(
                    self.db_path,
                    caller,
                    token_id=tok_id,
                    tx_ref=tx_ref,
                    runtime=rt,
                )
                status_code = 200 if res.get("redeemed") else 409
                return status_code, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/export-digest":
                s_ts = _opt_query_int(query_params, "start_ts")
                e_ts = _opt_query_int(query_params, "end_ts")
                sev = query_params.get("severity", "")
                slim_opt = _opt_query_int(query_params, "sample_limit", min_val=0, max_val=1000)
                res = export_audit_digest(
                    self.db_path,
                    caller,
                    start_ts=s_ts,
                    end_ts=e_ts,
                    severity=sev,
                    sample_limit=10 if slim_opt is None else slim_opt,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "PUT" and route == "/api/v1/audit/report-template":
                data, _ = parse_json_payload(body)
                tpl_id = require_strict_str(data.get("template_id"), "template_id", max_len=64)
                t_fmt = require_strict_str(data.get("title_format"), "title_format", max_len=200)
                raw_evt = data.get("extra_event_filter")
                evt_flt = "" if raw_evt is None else require_strict_str(raw_evt, "extra_event_filter", allow_empty=True, max_len=40)
                raw_lim = data.get("sample_limit")
                slim = 10 if raw_lim is None else require_strict_int(raw_lim, "sample_limit", min_val=0, max_val=1000)
                res = save_report_template(
                    self.db_path,
                    caller,
                    template_id=tpl_id,
                    title_format=t_fmt,
                    extra_event_filter=evt_flt,
                    sample_limit=slim,
                    runtime=rt,
                )
                return 200, resp_headers, res

            if req_method == "GET" and route == "/api/v1/audit/render-report":
                tpl_id = query_params.get("template_id", "")
                s_ts = _opt_query_int(query_params, "start_ts")
                e_ts = _opt_query_int(query_params, "end_ts")
                res = render_saved_report(
                    self.db_path,
                    caller,
                    template_id=tpl_id,
                    start_ts=s_ts,
                    end_ts=e_ts,
                    runtime=rt,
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
        except ConflictError as exc:
            return 409, resp_headers, {"error": "CONFLICT", "message": str(exc)}
        except PayloadTooLargeError as exc:
            return 413, resp_headers, {"error": "PAYLOAD_TOO_LARGE", "message": str(exc)}
        except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return 400, resp_headers, {"error": "BAD_REQUEST", "message": str(exc)}
        except Exception:
            # 严禁在 500 响应中泄露堆栈、数据库路径、存储路径或任何密钥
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
            raw_cl = self.headers.get("Content-Length")
            if raw_cl is not None and raw_cl.strip() != "":
                try:
                    content_len = require_strict_int(
                        raw_cl, "Content-Length", min_val=0, max_val=MAX_REQUEST_BYTES, allow_str=True
                    )
                except ValueError as exc:
                    if "must be <=" in str(exc):
                        self._send_json(
                            413,
                            {"Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff"},
                            {"error": "PAYLOAD_TOO_LARGE", "message": "Request body exceeds maximum allowed size"},
                        )
                    else:
                        self._send_json(
                            400,
                            {"Content-Type": "application/json; charset=utf-8", "X-Content-Type-Options": "nosniff"},
                            {"error": "BAD_REQUEST", "message": "Invalid Content-Length header"},
                        )
                    return
            else:
                content_len = 0

            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, resp_hdrs, payload = gateway.request(
                self.command,
                self.path,
                headers=hdrs,
                body=raw_body,
            )
            self._send_json(status, resp_hdrs, payload)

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
