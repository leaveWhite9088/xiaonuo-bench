# -*- coding: utf-8 -*-
"""租户运行时状态：读写锁、增量文档倒排索引、引用反向传播与多维缓存。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from contextlib import contextmanager
import threading
from typing import Any, Iterator

from .config import DEDUP_JACCARD_THRESHOLD
from .db import db_conn
from .doc_indexer import build_doc_postings
from .legacy_compat import canonicalize_regulation_code


class RWLock:
    __slots__ = ("_cond", "_readers", "_writer", "_waiting_writers")

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def read(self) -> Iterator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


class DocNode:
    __slots__ = (
        "doc_id",
        "tenant_id",
        "category",
        "regulation_code",
        "canon_reg",
        "clearance_level",
        "risk_weight",
        "custom_tag",
        "title",
        "snippet",
        "updated_at",
        "status",
        "quarantined",
        "uniq_tokens",
    )

    def __init__(
        self,
        *,
        doc_id: str,
        tenant_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        body: str,
        status: str,
        quarantined: int,
        updated_at: int,
    ) -> None:
        self.doc_id = doc_id
        self.tenant_id = tenant_id
        self.category = category
        self.regulation_code = regulation_code
        self.canon_reg = canonicalize_regulation_code(regulation_code)
        self.clearance_level = int(clearance_level)
        self.risk_weight = int(risk_weight)
        self.custom_tag = custom_tag
        self.title = title
        self.snippet = body[:140]
        self.updated_at = int(updated_at)
        self.status = status
        self.quarantined = int(quarantined)
        self.uniq_tokens: set[str] = set()


class TenantRuntime:
    """单个租户的懒加载缓存与读写锁；所有缓存变更都在写锁与事务提交后执行。"""

    def __init__(self, gateway_state: "GatewayState", tenant_id: str) -> None:
        self.gateway = gateway_state
        self.tenant_id = tenant_id
        self.rwlock = RWLock()

        # core auth / delegation / org cache
        self.core_loaded = False
        self.users: dict[str, dict[str, Any]] = {}
        self.org_nodes: dict[str, tuple[str | None, str | None]] = {}
        self.user_grants: dict[str, set[str]] = {}
        self.delegations: list[list[Any]] = []  # [grantor, grantee, role, starts, expires]

        # ACL cache
        self.acl_loaded = False
        self.acl_rules: dict[str, dict[tuple[str, str], set[str]]] = {}

        # document / citation / inverted index cache
        self.docs_loaded = False
        self.docs: dict[str, DocNode] = {}
        self.inverted: dict[str, dict[str, tuple[int, int, Any]]] = {}
        self.token_pool: dict[str, str] = {}
        self.citation_refs: dict[str, set[str]] = {}
        self.reverse_dependents: dict[str, set[str]] = {}
        self.citation_count: dict[str, int] = {}

        # policy / sanctions / transaction graph caches
        self.policy_loaded = False
        self.policy: dict[str, Any] | None = None
        self.sanctions_loaded = False
        self.sanctions: set[str] = set()
        self.graph_loaded = False
        self.adj: dict[str, list[tuple[int, int, str]]] = {}
        self.next_edge_seq = 1

    # ---------- lazy loaders ----------
    def ensure_core(self) -> None:
        if self.core_loaded:
            return
        with self.rwlock.write():
            if self.core_loaded:
                return
            with db_conn(self.gateway.db_path) as conn:
                u_rows = conn.execute(
                    "SELECT user_id, username, org_node_id, base_role, api_token_hash, active "
                    "FROM users WHERE tenant_id = ?",
                    (self.tenant_id,),
                ).fetchall()
                users: dict[str, dict[str, Any]] = {}
                for r in u_rows:
                    users[r["user_id"]] = {
                        "user_id": r["user_id"],
                        "username": r["username"],
                        "org_node_id": r["org_node_id"],
                        "base_role": r["base_role"],
                        "api_token_hash": r["api_token_hash"],
                        "active": int(r["active"]),
                    }
                n_rows = conn.execute(
                    "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
                    (self.tenant_id,),
                ).fetchall()
                org_nodes = {
                    r["node_id"]: (r["parent_node_id"], r["inherited_role"]) for r in n_rows
                }
                g_rows = conn.execute(
                    "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
                    (self.tenant_id,),
                ).fetchall()
                grants: dict[str, set[str]] = {}
                for r in g_rows:
                    grants.setdefault(r["user_id"], set()).add(r["granted_role"])
                d_rows = conn.execute(
                    "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
                    "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
                    (self.tenant_id,),
                ).fetchall()
                delegations = [
                    [
                        r["grantor_user_id"],
                        r["grantee_user_id"],
                        r["delegated_role"],
                        int(r["starts_at"]),
                        int(r["expires_at"]),
                    ]
                    for r in d_rows
                ]
            self.users = users
            self.org_nodes = org_nodes
            self.user_grants = grants
            self.delegations = delegations
            self.core_loaded = True

    def ensure_acl(self) -> None:
        if self.acl_loaded:
            return
        with self.rwlock.write():
            if self.acl_loaded:
                return
            with db_conn(self.gateway.db_path) as conn:
                rows = conn.execute(
                    "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
                    "WHERE tenant_id = ? AND active = 1",
                    (self.tenant_id,),
                ).fetchall()
            rules: dict[str, dict[tuple[str, str], set[str]]] = {}
            for r in rows:
                doc_id = r["doc_id"]
                st = str(r["subject_type"]).upper()
                sid = r["subject_id"]
                eff = str(r["effect"]).upper()
                rules.setdefault(doc_id, {}).setdefault((st, sid), set()).add(eff)
            self.acl_rules = rules
            self.acl_loaded = True

    def ensure_docs(self) -> None:
        if self.docs_loaded:
            return
        with self.rwlock.write():
            if self.docs_loaded:
                return
            docs: dict[str, DocNode] = {}
            self.inverted = {}
            self.token_pool = {}
            with db_conn(self.gateway.db_path) as conn:
                cur = conn.execute(
                    "SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
                    "risk_weight, custom_tag, title, body, status, quarantined, updated_at "
                    "FROM compliance_docs WHERE tenant_id = ?",
                    (self.tenant_id,),
                )
                for r in cur:
                    node = DocNode(
                        doc_id=r["doc_id"],
                        tenant_id=r["tenant_id"],
                        category=r["category"],
                        regulation_code=r["regulation_code"],
                        clearance_level=int(r["clearance_level"]),
                        risk_weight=int(r["risk_weight"]),
                        custom_tag=r["custom_tag"],
                        title=r["title"],
                        body=r["body"],
                        status=r["status"],
                        quarantined=int(r["quarantined"]),
                        updated_at=int(r["updated_at"]),
                    )
                    docs[node.doc_id] = node
                    self._add_doc_node(node, r["body"])

                citation_refs: dict[str, set[str]] = {}
                for r in conn.execute(
                    "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
                    (self.tenant_id,),
                ):
                    target = r["doc_id"]
                    ref = str(r["cited_by_ref"] or "").strip()
                    if not ref or ref == target:
                        continue
                    citation_refs.setdefault(target, set()).add(ref)

            reverse_dependents: dict[str, set[str]] = {}
            citation_count: dict[str, int] = {}
            for target, refs in citation_refs.items():
                cnt = 0
                for ref in refs:
                    if ref.startswith("doc_"):
                        reverse_dependents.setdefault(ref, set()).add(target)
                        src = docs.get(ref)
                        if (
                            src is not None
                            and src.tenant_id == self.tenant_id
                            and src.status == "ACTIVE"
                            and src.quarantined == 0
                        ):
                            cnt += 1
                    else:
                        cnt += 1
                if cnt:
                    citation_count[target] = cnt
            self.docs = docs
            self.citation_refs = citation_refs
            self.reverse_dependents = reverse_dependents
            self.citation_count = citation_count
            self.docs_loaded = True

    def ensure_policy(self) -> dict[str, Any]:
        if self.policy_loaded and self.policy is not None:
            return self.policy
        with self.rwlock.write():
            if self.policy_loaded and self.policy is not None:
                return self.policy
            import json

            with db_conn(self.gateway.db_path) as conn:
                row = conn.execute(
                    "SELECT tenant_id, policy_version, high_amount_cents, velocity_tx_limit, "
                    "velocity_amount_cents, counterparty_fanout_limit, review_threshold, "
                    "reject_threshold, custom_rules_json, updated_at "
                    "FROM tenant_policies WHERE tenant_id = ?",
                    (self.tenant_id,),
                ).fetchone()
            if not row:
                raise LookupError(f"Policy configuration missing for {self.tenant_id}")
            policy = dict(row)
            policy["custom_rules"] = json.loads(policy["custom_rules_json"])
            from .validators import validate_rule_tree
            if policy["custom_rules"]:
                validate_rule_tree(policy["custom_rules"])
            self.policy = policy
            self.policy_loaded = True
            return policy

    def ensure_sanctions(self) -> set[str]:
        if self.sanctions_loaded:
            return self.sanctions
        with self.rwlock.write():
            if self.sanctions_loaded:
                return self.sanctions
            with db_conn(self.gateway.db_path) as conn:
                rows = conn.execute(
                    "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                    (self.tenant_id,),
                ).fetchall()
            self.sanctions = {r["entity_id"] for r in rows}
            self.sanctions_loaded = True
            return self.sanctions

    def ensure_graph(self) -> None:
        if self.graph_loaded:
            return
        with self.rwlock.write():
            if self.graph_loaded:
                return
            adj: dict[str, list[tuple[int, int, str]]] = {}
            seq = 1
            with db_conn(self.gateway.db_path) as conn:
                for r in conn.execute(
                    "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ?",
                    (self.tenant_id,),
                ):
                    ts = int(r["ts"])
                    u = r["account_id"]
                    v = r["counterparty_id"]
                    adj.setdefault(u, []).append((ts, seq, v))
                    seq += 1
                    adj.setdefault(v, []).append((ts, seq, u))
                    seq += 1
            for lst in adj.values():
                lst.sort()
            self.adj = adj
            self.next_edge_seq = seq
            self.graph_loaded = True

    # ---------- document cache mutations (call under tenant write lock) ----------
    def _remove_doc_postings(self, doc_id: str, uniq_tokens: set[str]) -> None:
        for tok in uniq_tokens:
            postings = self.inverted.get(tok)
            if postings is not None:
                postings.pop(doc_id, None)
                if not postings:
                    del self.inverted[tok]
                    self.token_pool.pop(tok, None)

    def _add_doc_node(self, node: DocNode, body: str) -> None:
        postings, _ = build_doc_postings(node.title, body)
        canon_set: set[str] = set()
        pool = self.token_pool
        inv = self.inverted
        for tok, payload in postings.items():
            canon = pool.get(tok)
            if canon is None:
                canon = tok
                pool[tok] = canon
            target = inv.get(canon)
            if target is None:
                target = {}
                inv[canon] = target
            target[node.doc_id] = payload
            canon_set.add(canon)
        node.uniq_tokens = canon_set

    def _source_active(self, doc_id: str) -> bool:
        node = self.docs.get(doc_id)
        return bool(
            node is not None
            and node.tenant_id == self.tenant_id
            and node.status == "ACTIVE"
            and node.quarantined == 0
        )

    def _propagate_source_state(self, doc_id: str, was_active: bool, now_active: bool) -> None:
        if was_active == now_active:
            return
        targets = self.reverse_dependents.get(doc_id)
        if not targets:
            return
        delta = 1 if now_active else -1
        counts = self.citation_count
        for target in targets:
            new_val = counts.get(target, 0) + delta
            if new_val > 0:
                counts[target] = new_val
            else:
                counts.pop(target, None)

    def cache_upsert_doc(
        self,
        *,
        doc_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        body: str,
        updated_at: int,
        quarantined: int,
        citations: list[str],
    ) -> None:
        if not self.docs_loaded:
            return
        old_node = self.docs.get(doc_id)
        was_active = bool(
            old_node is not None
            and old_node.tenant_id == self.tenant_id
            and old_node.status == "ACTIVE"
            and old_node.quarantined == 0
        )
        if old_node is not None:
            self._remove_doc_postings(doc_id, old_node.uniq_tokens)
        node = DocNode(
            doc_id=doc_id,
            tenant_id=self.tenant_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            body=body,
            status="ACTIVE",
            quarantined=quarantined,
            updated_at=updated_at,
        )
        self._add_doc_node(node, body)
        self.docs[doc_id] = node

        now_active = bool(node.status == "ACTIVE" and node.quarantined == 0)
        self._propagate_source_state(doc_id, was_active, now_active)

        refs = self.citation_refs.setdefault(doc_id, set())
        counts = self.citation_count
        for raw_ref in citations:
            ref = str(raw_ref or "").strip()
            if not ref or ref == doc_id or ref in refs:
                continue
            refs.add(ref)
            if ref.startswith("doc_"):
                self.reverse_dependents.setdefault(ref, set()).add(doc_id)
                if self._source_active(ref):
                    counts[doc_id] = counts.get(doc_id, 0) + 1
            else:
                counts[doc_id] = counts.get(doc_id, 0) + 1

    def cache_set_doc_state(
        self,
        doc_id: str,
        *,
        new_status: str | None = None,
        new_quarantined: int | None = None,
        updated_at: int | None = None,
    ) -> None:
        if not self.docs_loaded:
            return
        node = self.docs.get(doc_id)
        if node is None or node.tenant_id != self.tenant_id:
            return
        was_active = node.status == "ACTIVE" and node.quarantined == 0
        if new_status is not None:
            node.status = new_status
        if new_quarantined is not None:
            node.quarantined = int(new_quarantined)
        if updated_at is not None:
            node.updated_at = int(updated_at)
        now_active = node.status == "ACTIVE" and node.quarantined == 0
        self._propagate_source_state(doc_id, was_active, now_active)

    # ---------- ACL cache mutations / checks ----------
    def cache_acl_upsert(self, doc_id: str, subject_type: str, subject_id: str, effect: str, active: bool) -> None:
        if not self.acl_loaded:
            return
        st = str(subject_type).upper()
        eff = str(effect).upper()
        doc_rules = self.acl_rules.get(doc_id)
        if active:
            if doc_rules is None:
                doc_rules = {}
                self.acl_rules[doc_id] = doc_rules
            doc_rules.setdefault((st, subject_id), set()).add(eff)
        else:
            if doc_rules is not None:
                effs = doc_rules.get((st, subject_id))
                if effs is not None:
                    effs.discard(eff)
                    if not effs:
                        doc_rules.pop((st, subject_id), None)
                if not doc_rules:
                    self.acl_rules.pop(doc_id, None)

    def lineage_for_user(self, user_id: str) -> list[str]:
        user = self.users.get(user_id)
        if not user:
            return []
        lineage: list[str] = []
        visited: set[str] = set()
        curr = user["org_node_id"]
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            node = self.org_nodes.get(curr)
            if node is None:
                break
            curr = node[0]
        return lineage

    def is_doc_blocked(self, user_id: str, doc_id: str) -> bool:
        if not self.acl_loaded:
            self.ensure_acl()
        doc_rules = self.acl_rules.get(doc_id)
        if not doc_rules:
            return False
        user_effects = doc_rules.get(("USER", user_id))
        if user_effects:
            if "ALLOW" in user_effects:
                return False
            if "DENY" in user_effects:
                return True
        org_map: dict[str, set[str]] = {}
        for (st, sid), effs in doc_rules.items():
            if st == "ORG_NODE":
                org_map[sid] = effs
        if not org_map:
            return False
        for node_id in self.lineage_for_user(user_id):
            effs = org_map.get(node_id)
            if effs:
                if "DENY" in effs:
                    return True
                if "ALLOW" in effs:
                    return False
        return False

    # ---------- transaction graph helpers ----------
    def graph_insert_edges(self, account_id: str, counterparty_id: str, ts: int) -> list[tuple[str, tuple[int, int, str]]]:
        undo: list[tuple[str, tuple[int, int, str]]] = []
        for u, v in ((account_id, counterparty_id), (counterparty_id, account_id)):
            seq = self.next_edge_seq
            self.next_edge_seq += 1
            entry = (ts, seq, v)
            lst = self.adj.setdefault(u, [])
            insort(lst, entry)
            undo.append((u, entry))
        return undo

    def graph_undo_edges(self, undo: list[tuple[str, tuple[int, int, str]]]) -> None:
        for u, entry in reversed(undo):
            lst = self.adj.get(u)
            if not lst:
                continue
            idx = bisect_left(lst, entry)
            if idx < len(lst) and lst[idx] == entry:
                lst.pop(idx)

    def graph_neighbors(self, node_id: str, lo: int, hi: int) -> list[str]:
        lst = self.adj.get(node_id)
        if not lst:
            return []
        left = bisect_left(lst, (lo, -10**30, ""))
        right = bisect_right(lst, (hi, 10**30, "\U0010ffff"))
        return [entry[2] for entry in lst[left:right]]


class GatewayState:
    __slots__ = ("db_path", "_lock", "_tenants_loaded", "tenants", "_runtimes")

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._tenants_loaded = False
        self.tenants: dict[str, dict[str, Any]] = {}
        self._runtimes: dict[str, TenantRuntime] = {}

    def ensure_tenants(self) -> None:
        if self._tenants_loaded:
            return
        with self._lock:
            if self._tenants_loaded:
                return
            with db_conn(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT tenant_id, status, webhook_secret FROM tenants"
                ).fetchall()
            self.tenants = {
                r["tenant_id"]: {
                    "tenant_id": r["tenant_id"],
                    "status": r["status"],
                    "webhook_secret": r["webhook_secret"],
                }
                for r in rows
            }
            self._tenants_loaded = True

    def get_tenant(self, tenant_id: str) -> dict[str, Any] | None:
        self.ensure_tenants()
        return self.tenants.get(tenant_id)

    def runtime(self, tenant_id: str) -> TenantRuntime:
        rt = self._runtimes.get(tenant_id)
        if rt is not None:
            return rt
        with self._lock:
            rt = self._runtimes.get(tenant_id)
            if rt is None:
                rt = TenantRuntime(self, tenant_id)
                self._runtimes[tenant_id] = rt
            return rt


def state_from_caller(db_path: str, caller: Any) -> GatewayState:
    st = getattr(caller, "state", None)
    if isinstance(st, GatewayState):
        return st
    # Direct module invocation outside a gateway request: fresh, consistent snapshot state.
    return GatewayState(db_path)


_EPHEMERAL_STATES: dict[str, GatewayState] = {}
_EPHEMERAL_LOCK = threading.Lock()


def ephemeral_state(db_path: str) -> GatewayState:
    """用于无 CallerContext 的底层公开函数调用的瞬时状态（避免跨调用脏缓存）。"""
    return GatewayState(db_path)
