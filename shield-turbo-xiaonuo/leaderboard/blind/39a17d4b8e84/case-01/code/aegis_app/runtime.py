# -*- coding: utf-8 -*-
"""AegisGate 统一运行时引擎：有界连接池、全局锁偏序、解耦多维纪元缓存与紧凑增量索引。"""
from __future__ import annotations

from array import array
from collections import Counter, OrderedDict, deque
from contextlib import ExitStack, contextmanager
import pathlib
import sqlite3
import sys
import threading
from typing import Any, Callable, Iterator
import weakref

from .config import (
    MAX_DELEGATION_HOPS,
    ROLE_DEFAULT_CLEARANCE,
    SLIDING_WINDOW_SECONDS,
)
from .db import INDEX_SQL, _ensure_webhook_nonce_index, open_connection
from .doc_indexer import tokenize_text
from .legacy_compat import canonicalize_regulation_code
from .window_stats import AccountWindow

MAX_READ_POOL_SIZE = 8
MAX_CACHED_TENANTS = 32
MAX_WINDOW_ACCOUNTS_PER_TENANT = 256
MAX_POS_LRU_ENTRIES = 4096
MAX_POS_LRU_INTS = 65536
MAX_SINGLE_POS_CACHE_LEN = 4096


def _pack_tf(title_tf: int, body_tf: int) -> int:
    t = title_tf if title_tf <= 5 else 5
    b = body_tf if body_tf <= 12 else 12
    return (t << 4) | b


def _close_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _finalize_runtime(
    write_conn_ref: list[sqlite3.Connection | None],
    idle_readers: deque[sqlite3.Connection],
    pool_lock: threading.Lock,
) -> None:
    with pool_lock:
        while idle_readers:
            _close_quietly(idle_readers.popleft())
        if write_conn_ref[0] is not None:
            _close_quietly(write_conn_ref[0])
            write_conn_ref[0] = None


class _DocMeta:
    """紧凑文档元数据节点（绝不常驻大体积原始正文 body 或完整词位表）。"""

    __slots__ = (
        "doc_id",
        "doc_num",
        "category",
        "regulation_code",
        "canon_reg",
        "clearance_level",
        "risk_weight",
        "custom_tag",
        "title",
        "snippet",
        "updated_at",
        "ver",
        "term_ids",
        "ext_cite_count",
        "internal_refs",
        "valid_cite_count",
    )

    def __init__(
        self,
        *,
        doc_id: str,
        doc_num: int,
        category: str,
        regulation_code: str,
        canon_reg: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        snippet: str,
        updated_at: int,
        ver: int,
        term_ids: array[int],
        ext_cite_count: int,
        internal_refs: frozenset[str],
        valid_cite_count: int,
    ) -> None:
        self.doc_id = doc_id
        self.doc_num = doc_num
        self.category = sys.intern(category)
        self.regulation_code = regulation_code
        self.canon_reg = sys.intern(canon_reg) if canon_reg else ""
        self.clearance_level = clearance_level
        self.risk_weight = risk_weight
        self.custom_tag = sys.intern(custom_tag)
        self.title = title
        self.snippet = snippet
        self.updated_at = updated_at
        self.ver = ver
        self.term_ids = term_ids
        self.ext_cite_count = ext_cite_count
        self.internal_refs = internal_refs
        self.valid_cite_count = valid_cite_count


class TenantDocIndex:
    """单租户紧凑增量倒排索引与双向引用图（O(|doc_terms|) 单篇更新，O(deg) 引用状态传播）。"""

    __slots__ = (
        "tenant_id",
        "vocab",
        "vocab_rev",
        "free_term_ids",
        "next_term_id",
        "next_doc_num",
        "by_id",
        "by_num",
        "postings",
        "by_category",
        "by_tag",
        "reverse_dependents",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.vocab: dict[str, int] = {}
        self.vocab_rev: dict[int, str] = {}
        self.free_term_ids: list[int] = []
        self.next_term_id: int = 1
        self.next_doc_num: int = 1
        self.by_id: dict[str, _DocMeta] = {}
        self.by_num: dict[int, _DocMeta] = {}
        self.postings: dict[int, dict[int, int]] = {}
        self.by_category: dict[str, set[int]] = {}
        self.by_tag: dict[str, set[int]] = {}
        self.reverse_dependents: dict[str, set[str]] = {}

    def _intern_term(self, tok: str) -> int:
        tid = self.vocab.get(tok)
        if tid is not None:
            return tid
        if self.free_term_ids:
            tid = self.free_term_ids.pop()
        else:
            tid = self.next_term_id
            self.next_term_id += 1
        self.vocab[tok] = tid
        self.vocab_rev[tid] = tok
        return tid

    def _release_term_if_empty(self, tid: int) -> None:
        p = self.postings.get(tid)
        if p is not None and not p:
            del self.postings[tid]
            tok = self.vocab_rev.pop(tid, None)
            if tok is not None:
                self.vocab.pop(tok, None)
            self.free_term_ids.append(tid)

    def _index_terms(self, doc_num: int, title: str, body: str) -> array[int]:
        title_tf = Counter(tokenize_text(title))
        body_tf = Counter(tokenize_text(body))
        all_terms = set(title_tf.keys())
        all_terms.update(body_tf.keys())
        if not all_terms:
            return array("I")
        tids: list[int] = []
        postings = self.postings
        for tok in all_terms:
            tid = self._intern_term(tok)
            packed = _pack_tf(title_tf.get(tok, 0), body_tf.get(tok, 0))
            p = postings.get(tid)
            if p is None:
                postings[tid] = {doc_num: packed}
            else:
                p[doc_num] = packed
            tids.append(tid)
        tids.sort()
        return array("I", tids)

    def _unindex_doc_terms(self, meta: _DocMeta) -> None:
        doc_num = meta.doc_num
        postings = self.postings
        for tid in meta.term_ids:
            p = postings.get(tid)
            if p is not None:
                p.pop(doc_num, None)
                if not p:
                    self._release_term_if_empty(tid)

    def _remove_from_facets(self, meta: _DocMeta) -> None:
        cat_set = self.by_category.get(meta.category)
        if cat_set is not None:
            cat_set.discard(meta.doc_num)
            if not cat_set:
                del self.by_category[meta.category]
        tag_set = self.by_tag.get(meta.custom_tag)
        if tag_set is not None:
            tag_set.discard(meta.doc_num)
            if not tag_set:
                del self.by_tag[meta.custom_tag]

    def _add_to_facets(self, meta: _DocMeta) -> None:
        cset = self.by_category.get(meta.category)
        if cset is None:
            self.by_category[meta.category] = {meta.doc_num}
        else:
            cset.add(meta.doc_num)
        tset = self.by_tag.get(meta.custom_tag)
        if tset is None:
            self.by_tag[meta.custom_tag] = {meta.doc_num}
        else:
            tset.add(meta.doc_num)

    def _detach_outgoing_cites(self, meta: _DocMeta) -> None:
        rev = self.reverse_dependents
        did = meta.doc_id
        for src in meta.internal_refs:
            deps = rev.get(src)
            if deps is not None:
                deps.discard(did)
                if not deps:
                    del rev[src]

    def _attach_outgoing_cites(self, doc_id: str, internal_refs: frozenset[str]) -> None:
        rev = self.reverse_dependents
        for src in internal_refs:
            deps = rev.get(src)
            if deps is None:
                rev[src] = {doc_id}
            else:
                deps.add(doc_id)

    def _adjust_dependents(self, doc_id: str, delta: int) -> None:
        if delta == 0:
            return
        deps = self.reverse_dependents.get(doc_id)
        if not deps:
            return
        by_id = self.by_id
        for dep_id in deps:
            dep_meta = by_id.get(dep_id)
            if dep_meta is not None:
                dep_meta.valid_cite_count += delta

    def load_from_db(self, conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            "custom_tag, title, body, updated_at "
            "FROM compliance_docs WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0",
            (self.tenant_id,),
        )
        while True:
            rows = cur.fetchmany(256)
            if not rows:
                break
            for r in rows:
                doc_id = r["doc_id"]
                doc_num = self.next_doc_num
                self.next_doc_num += 1
                title = r["title"]
                body = r["body"]
                reg_code = r["regulation_code"]
                term_ids = self._index_terms(doc_num, title, body)
                meta = _DocMeta(
                    doc_id=doc_id,
                    doc_num=doc_num,
                    category=r["category"],
                    regulation_code=reg_code,
                    canon_reg=canonicalize_regulation_code(reg_code),
                    clearance_level=int(r["clearance_level"]),
                    risk_weight=int(r["risk_weight"]),
                    custom_tag=r["custom_tag"],
                    title=title,
                    snippet=body[:140],
                    updated_at=int(r["updated_at"]),
                    ver=1,
                    term_ids=term_ids,
                    ext_cite_count=0,
                    internal_refs=frozenset(),
                    valid_cite_count=0,
                )
                self.by_id[doc_id] = meta
                self.by_num[doc_num] = meta
                self._add_to_facets(meta)

        # 流式加载活跃文档引用并构建反向依赖图
        ext_sets: dict[str, set[str]] = {}
        int_sets: dict[str, set[str]] = {}
        c_cur = conn.execute(
            "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
            (self.tenant_id,),
        )
        by_id = self.by_id
        while True:
            c_rows = c_cur.fetchmany(1024)
            if not c_rows:
                break
            for cr in c_rows:
                did = cr["doc_id"]
                if did not in by_id:
                    continue
                ref = str(cr["cited_by_ref"] or "").strip()
                if not ref or ref == did:
                    continue
                if ref.startswith("doc_"):
                    s = int_sets.get(did)
                    if s is None:
                        int_sets[did] = {ref}
                    else:
                        s.add(ref)
                else:
                    s = ext_sets.get(did)
                    if s is None:
                        ext_sets[did] = {ref}
                    else:
                        s.add(ref)

        for did, meta in by_id.items():
            ext_cnt = len(ext_sets.get(did, ()))
            irefs = frozenset(int_sets.get(did, ()))
            meta.ext_cite_count = ext_cnt
            meta.internal_refs = irefs
            if irefs:
                self._attach_outgoing_cites(did, irefs)
                valid_int = sum(1 for src in irefs if src in by_id)
            else:
                valid_int = 0
            meta.valid_cite_count = ext_cnt + valid_int

    def remove_visible_doc(self, doc_id: str) -> None:
        meta = self.by_id.pop(doc_id, None)
        if meta is None:
            return
        self.by_num.pop(meta.doc_num, None)
        self._unindex_doc_terms(meta)
        self._remove_from_facets(meta)
        self._detach_outgoing_cites(meta)
        self._adjust_dependents(doc_id, -1)

    def add_or_update_visible_doc(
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
        ext_cite_count: int | None = None,
        internal_refs: frozenset[str] | None = None,
    ) -> None:
        existing = self.by_id.get(doc_id)
        if existing is not None:
            self._unindex_doc_terms(existing)
            self._remove_from_facets(existing)
            existing.category = sys.intern(category)
            existing.regulation_code = regulation_code
            canon = canonicalize_regulation_code(regulation_code)
            existing.canon_reg = sys.intern(canon) if canon else ""
            existing.clearance_level = clearance_level
            existing.risk_weight = risk_weight
            existing.custom_tag = sys.intern(custom_tag)
            existing.title = title
            existing.snippet = body[:140]
            existing.updated_at = updated_at
            existing.ver += 1
            existing.term_ids = self._index_terms(existing.doc_num, title, body)
            if ext_cite_count is not None and internal_refs is not None:
                self._detach_outgoing_cites(existing)
                existing.ext_cite_count = ext_cite_count
                existing.internal_refs = internal_refs
                if internal_refs:
                    self._attach_outgoing_cites(doc_id, internal_refs)
                    valid_int = sum(1 for src in internal_refs if src in self.by_id)
                else:
                    valid_int = 0
                existing.valid_cite_count = ext_cite_count + valid_int
            self._add_to_facets(existing)
            return

        doc_num = self.next_doc_num
        self.next_doc_num += 1
        ext_cnt = int(ext_cite_count or 0)
        irefs = internal_refs if internal_refs is not None else frozenset()
        term_ids = self._index_terms(doc_num, title, body)
        canon = canonicalize_regulation_code(regulation_code)
        valid_int = sum(1 for src in irefs if src in self.by_id) if irefs else 0
        meta = _DocMeta(
            doc_id=doc_id,
            doc_num=doc_num,
            category=category,
            regulation_code=regulation_code,
            canon_reg=canon,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            updated_at=updated_at,
            ver=1,
            term_ids=term_ids,
            ext_cite_count=ext_cnt,
            internal_refs=irefs,
            valid_cite_count=ext_cnt + valid_int,
        )
        self.by_id[doc_id] = meta
        self.by_num[doc_num] = meta
        self._add_to_facets(meta)
        if irefs:
            self._attach_outgoing_cites(doc_id, irefs)
        self._adjust_dependents(doc_id, 1)


class TenantAclState:
    """单租户利益冲突隔离墙内存状态（与文档倒排纪元彻底解耦）。"""

    __slots__ = ("tenant_id", "by_doc")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        # doc_id -> (allow_users, deny_users, allow_nodes, deny_nodes)
        self.by_doc: dict[str, tuple[set[str], set[str], set[str], set[str]]] = {}

    def load_from_db(self, conn: sqlite3.Connection) -> None:
        self.by_doc.clear()
        rows = conn.execute(
            "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND active = 1",
            (self.tenant_id,),
        ).fetchall()
        for r in rows:
            self.apply_rule(r["doc_id"], r["subject_type"], r["subject_id"], r["effect"], active=True)

    def apply_rule(
        self,
        doc_id: str,
        subject_type: str,
        subject_id: str,
        effect: str,
        *,
        active: bool,
    ) -> None:
        stype = str(subject_type).upper()
        eff = str(effect).upper()
        entry = self.by_doc.get(doc_id)
        if active:
            if entry is None:
                entry = (set(), set(), set(), set())
                self.by_doc[doc_id] = entry
            if stype == "USER":
                (entry[0] if eff == "ALLOW" else entry[1]).add(subject_id)
            else:
                (entry[2] if eff == "ALLOW" else entry[3]).add(subject_id)
        else:
            if entry is None:
                return
            if stype == "USER":
                (entry[0] if eff == "ALLOW" else entry[1]).discard(subject_id)
            else:
                (entry[2] if eff == "ALLOW" else entry[3]).discard(subject_id)
            if not (entry[0] or entry[1] or entry[2] or entry[3]):
                del self.by_doc[doc_id]

    def is_blocked(self, user_id: str, org_lineage: tuple[str, ...], doc_id: str) -> bool:
        entry = self.by_doc.get(doc_id)
        if entry is None:
            return False
        allow_u, deny_u, allow_n, deny_n = entry
        if user_id in allow_u:
            return False
        if user_id in deny_u:
            return True
        if allow_n or deny_n:
            for node_id in org_lineage:
                if node_id in deny_n:
                    return True
                if node_id in allow_n:
                    return False
        return False


class TenantPermState:
    """单租户组织树、原生角色与 2 跳受控借调图（支持零写窗口过期与防环路 BFS）。"""

    __slots__ = (
        "tenant_id",
        "org_parent",
        "org_inherited_role",
        "org_lineage_cache",
        "active_users_org",
        "active_users_base",
        "explicit_grants",
        "native_roles_cache",
        "deleg_by_grantee",
        "deleg_by_grantor",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.org_parent: dict[str, str | None] = {}
        self.org_inherited_role: dict[str, str | None] = {}
        self.org_lineage_cache: dict[str, tuple[str, ...]] = {}
        self.active_users_org: dict[str, str] = {}
        self.active_users_base: dict[str, str] = {}
        self.explicit_grants: dict[str, set[str]] = {}
        self.native_roles_cache: dict[str, frozenset[str]] = {}
        # grantee -> role -> [(grantor, starts_at, expires_at)]
        self.deleg_by_grantee: dict[str, dict[str, list[tuple[str, int, int]]]] = {}
        # grantor -> role -> [(grantee, starts_at, expires_at)]
        self.deleg_by_grantor: dict[str, dict[str, list[tuple[str, int, int]]]] = {}

    def load_from_db(self, conn: sqlite3.Connection) -> None:
        for r in conn.execute(
            "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
            (self.tenant_id,),
        ).fetchall():
            nid = r["node_id"]
            self.org_parent[nid] = r["parent_node_id"]
            self.org_inherited_role[nid] = r["inherited_role"]

        for r in conn.execute(
            "SELECT user_id, org_node_id, base_role FROM users WHERE tenant_id = ? AND active = 1",
            (self.tenant_id,),
        ).fetchall():
            uid = r["user_id"]
            self.active_users_org[uid] = r["org_node_id"]
            self.active_users_base[uid] = r["base_role"]

        for r in conn.execute(
            "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
            (self.tenant_id,),
        ).fetchall():
            self.explicit_grants.setdefault(r["user_id"], set()).add(r["granted_role"])

        for r in conn.execute(
            "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
            "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
            (self.tenant_id,),
        ).fetchall():
            grantor = r["grantor_user_id"]
            grantee = r["grantee_user_id"]
            role = r["delegated_role"]
            s_ts = int(r["starts_at"])
            e_ts = int(r["expires_at"])
            self.deleg_by_grantee.setdefault(grantee, {}).setdefault(role, []).append((grantor, s_ts, e_ts))
            self.deleg_by_grantor.setdefault(grantor, {}).setdefault(role, []).append((grantee, s_ts, e_ts))

    def get_org_lineage(self, start_node_id: str) -> tuple[str, ...]:
        cached = self.org_lineage_cache.get(start_node_id)
        if cached is not None:
            return cached
        lineage: list[str] = []
        visited: set[str] = set()
        curr: str | None = start_node_id
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            if curr not in self.org_parent:
                break
            curr = self.org_parent[curr]
        tup = tuple(lineage)
        self.org_lineage_cache[start_node_id] = tup
        return tup

    def get_native_roles(self, user_id: str) -> frozenset[str]:
        cached = self.native_roles_cache.get(user_id)
        if cached is not None:
            return cached
        org_id = self.active_users_org.get(user_id)
        if org_id is None:
            return frozenset()
        roles: set[str] = {self.active_users_base[user_id]}
        for nid in self.get_org_lineage(org_id):
            inh = self.org_inherited_role.get(nid)
            if inh:
                roles.add(inh)
        ex = self.explicit_grants.get(user_id)
        if ex:
            roles.update(ex)
        fz = frozenset(roles)
        self.native_roles_cache[user_id] = fz
        return fz

    def _has_valid_upstream(
        self,
        grantee_user_id: str,
        role_name: str,
        at_ts: int,
        max_hops: int,
    ) -> bool:
        if max_hops <= 0:
            return False
        visited: set[str] = {grantee_user_id}
        queue: deque[tuple[str, int]] = deque([(grantee_user_id, 0)])
        active_users = self.active_users_org
        by_grantee = self.deleg_by_grantee
        while queue:
            curr_uid, depth = queue.popleft()
            if depth >= max_hops:
                continue
            role_map = by_grantee.get(curr_uid)
            if not role_map:
                continue
            edges = role_map.get(role_name)
            if not edges:
                continue
            next_depth = depth + 1
            for grantor, s_ts, e_ts in edges:
                if not (s_ts <= at_ts < e_ts):
                    continue
                if grantor not in active_users:
                    continue
                if grantor in visited:
                    continue
                if role_name in self.get_native_roles(grantor):
                    return True
                if next_depth < max_hops:
                    visited.add(grantor)
                    queue.append((grantor, next_depth))
        return False

    def resolve_active_delegated_roles(self, user_id: str, at_ts: int) -> set[str]:
        role_map = self.deleg_by_grantee.get(user_id)
        if not role_map:
            return set()
        result: set[str] = set()
        for role_name, edges in role_map.items():
            # 先快速过滤是否存在覆盖 at_ts 的直接入边
            if not any(s_ts <= at_ts < e_ts and g in self.active_users_org for g, s_ts, e_ts in edges):
                continue
            if self._has_valid_upstream(user_id, role_name, at_ts, MAX_DELEGATION_HOPS):
                result.add(role_name)
        return result

    def can_create_delegation(self, grantor_user_id: str, role_name: str, at_ts: int) -> bool:
        if role_name in self.get_native_roles(grantor_user_id):
            return True
        if MAX_DELEGATION_HOPS >= 2:
            return self._has_valid_upstream(grantor_user_id, role_name, at_ts, MAX_DELEGATION_HOPS - 1)
        return False

    def would_create_cycle(
        self,
        grantor_user_id: str,
        grantee_user_id: str,
        role_name: str,
        starts_at: int,
        expires_at: int,
    ) -> bool:
        if grantor_user_id == grantee_user_id:
            return True
        visited: set[str] = {grantee_user_id}
        queue: deque[str] = deque([grantee_user_id])
        by_grantor = self.deleg_by_grantor
        while queue:
            curr = queue.popleft()
            role_map = by_grantor.get(curr)
            if not role_map:
                continue
            edges = role_map.get(role_name)
            if not edges:
                continue
            for nxt, s_ts, e_ts in edges:
                if e_ts <= starts_at or s_ts >= expires_at:
                    continue
                if nxt == grantor_user_id:
                    return True
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return False

    def resolve_effective_permissions(self, user_id: str, at_ts: int) -> tuple[set[str], int]:
        native = self.get_native_roles(user_id)
        if not native:
            return set(), 0
        all_roles = set(native)
        all_roles.update(self.resolve_active_delegated_roles(user_id, at_ts))
        max_cl = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
        return all_roles, max_cl


class TenantContagionGraph:
    """单租户 24 小时活跃资金传染无向图（引用计数边 + 最小前沿双向 3 跳 BFS）。"""

    __slots__ = ("tenant_id", "sanctioned", "edges_deque", "adj", "max_ts")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.sanctioned: set[str] = set()
        self.edges_deque: deque[tuple[int, str, str]] = deque()
        self.adj: dict[str, dict[str, int]] = {}
        self.max_ts: int = 0

    def _add_dir(self, u: str, v: str) -> None:
        nbrs = self.adj.get(u)
        if nbrs is None:
            self.adj[u] = {v: 1}
        else:
            nbrs[v] = nbrs.get(v, 0) + 1

    def _rem_dir(self, u: str, v: str) -> None:
        nbrs = self.adj.get(u)
        if nbrs is None:
            return
        cnt = nbrs.get(v, 0)
        if cnt <= 1:
            nbrs.pop(v, None)
            if not nbrs:
                del self.adj[u]
        else:
            nbrs[v] = cnt - 1

    def add_edge(self, ts: int, u: str, v: str) -> None:
        self.edges_deque.append((ts, u, v))
        self._add_dir(u, v)
        if u != v:
            self._add_dir(v, u)
        if ts > self.max_ts:
            self.max_ts = ts

    def evict_before(self, min_ts: int) -> None:
        dq = self.edges_deque
        while dq and dq[0][0] < min_ts:
            _, u, v = dq.popleft()
            self._rem_dir(u, v)
            if u != v:
                self._rem_dir(v, u)

    def load_from_db(self, conn: sqlite3.Connection, target_ts: int | None = None) -> None:
        self.sanctioned = {
            r["entity_id"]
            for r in conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (self.tenant_id,),
            ).fetchall()
        }
        max_row = conn.execute(
            "SELECT MAX(ts) AS max_ts FROM transactions WHERE tenant_id = ?",
            (self.tenant_id,),
        ).fetchone()
        db_max = int(max_row["max_ts"]) if (max_row and max_row["max_ts"] is not None) else 0
        self.max_ts = db_max
        self.edges_deque.clear()
        self.adj.clear()
        if db_max <= 0:
            return
        win_start = db_max - SLIDING_WINDOW_SECONDS
        cur = conn.execute(
            "SELECT ts, account_id, counterparty_id FROM transactions "
            "WHERE tenant_id = ? AND ts >= ? ORDER BY ts ASC",
            (self.tenant_id, win_start),
        )
        while True:
            rows = cur.fetchmany(512)
            if not rows:
                break
            for r in rows:
                self.add_edge(int(r["ts"]), r["account_id"], r["counterparty_id"])

    def compute_hop_monotonic(
        self,
        account_id: str,
        counterparty_id: str,
        ts: int,
        sanctioned_override: set[str] | None = None,
    ) -> int:
        s_set = self.sanctioned if sanctioned_override is None else sanctioned_override
        if not s_set:
            return 0
        if account_id in s_set or counterparty_id in s_set:
            return 1
        self.evict_before(ts - SLIDING_WINDOW_SECONDS)
        return compute_hop_from_adj(self.adj, s_set, account_id, counterparty_id)


def compute_hop_from_adj(
    adj: dict[str, Any],
    sanctioned: set[str],
    account_id: str,
    counterparty_id: str,
) -> int:
    """在当前 24h 邻接表上以最小前沿双向搜索判定 1..3 跳制裁传染等级。"""
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    nu = adj.get(account_id)
    nv = adj.get(counterparty_id)
    if not nu and not nv:
        return 0

    # 2 跳检测：任一端点直接邻居命中制裁名单
    if nu:
        for x in nu:
            if x in sanctioned:
                return 2
    if nv:
        for x in nv:
            if x in sanctioned:
                return 2

    # 3 跳检测：比较制裁侧前沿度数与交易端点侧前沿度数，扩展较小一侧
    s_deg = 0
    s_small = len(sanctioned) <= 64
    if s_small:
        for s in sanctioned:
            sn = adj.get(s)
            if sn:
                s_deg += len(sn)
                if s_deg > 4096:
                    s_small = False
                    break

    uv_deg = (len(nu) if nu else 0) + (len(nv) if nv else 0)
    if s_small and s_deg <= uv_deg * 4:
        for s in sanctioned:
            sn = adj.get(s)
            if not sn:
                continue
            for m in sn:
                if (nu and m in nu) or (nv and m in nv):
                    return 3
        return 0

    seen_mid: set[str] = set()
    if nu:
        for m in nu:
            if m in seen_mid:
                continue
            seen_mid.add(m)
            mn = adj.get(m)
            if mn:
                for x in mn:
                    if x in sanctioned:
                        return 3
    if nv:
        for m in nv:
            if m in seen_mid:
                continue
            seen_mid.add(m)
            mn = adj.get(m)
            if mn:
                for x in mn:
                    if x in sanctioned:
                        return 3
    return 0


class GatewayRuntime:
    """网关级共享运行时状态（有界连接池、全局偏序锁与解耦多维缓存）。"""

    def __init__(self, db_path: str | pathlib.Path) -> None:
        self.db_path = str(pathlib.Path(db_path).resolve())

        # 有界连接池与单写连接（Rank 3）
        self._pool_lock = threading.Lock()
        self._idle_readers: deque[sqlite3.Connection] = deque()
        self._write_lock = threading.Lock()
        self._write_conn_ref: list[sqlite3.Connection | None] = [None]
        self._finalizer = weakref.finalize(
            self,
            _finalize_runtime,
            self._write_conn_ref,
            self._idle_readers,
            self._pool_lock,
        )

        # Rank 1 / Rank 2 引用计数锁表
        self._lock_table_guard = threading.Lock()
        self._risk_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._quota_locks: dict[tuple[str, str], tuple[threading.Lock, int]] = {}

        # Rank 4 叶子缓存锁与解耦纪元
        self._doc_lock = threading.Lock()
        self._doc_epochs: dict[str, int] = {}
        self._doc_indices: OrderedDict[str, TenantDocIndex] = OrderedDict()
        self._pos_lru: OrderedDict[tuple[str, int, int, str], tuple[int, ...]] = OrderedDict()
        self._pos_lru_ints: int = 0

        self._acl_lock = threading.Lock()
        self._acl_epochs: dict[str, int] = {}
        self._acl_states: OrderedDict[str, TenantAclState] = OrderedDict()

        self._perm_lock = threading.Lock()
        self._perm_epochs: dict[str, int] = {}
        self._perm_states: OrderedDict[str, TenantPermState] = OrderedDict()

        self._policy_lock = threading.Lock()
        self._policy_epochs: dict[str, int] = {}
        self._policy_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

        self._win_lock = threading.Lock()
        self._win_caches: OrderedDict[str, OrderedDict[str, AccountWindow]] = OrderedDict()

        self._contagion_lock = threading.Lock()
        self._contagion_caches: OrderedDict[str, TenantContagionGraph] = OrderedDict()

        self._ensure_wal_and_indexes()

    def _ensure_wal_and_indexes(self) -> None:
        conn = open_connection(self.db_path)
        try:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            conn.executescript(INDEX_SQL)
            _ensure_webhook_nonce_index(conn)
            conn.commit()
        finally:
            conn.close()

    def close(self) -> None:
        self._finalizer()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        with self._pool_lock:
            if self._idle_readers:
                conn = self._idle_readers.pop()
        if conn is None:
            conn = open_connection(
                self.db_path,
                autocommit=True,
                check_same_thread=False,
                read_only=True,
            )
            conn.execute("PRAGMA cache_size=-2048")
        try:
            yield conn
        except sqlite3.Error:
            _close_quietly(conn)
            conn = None
            raise
        finally:
            if conn is not None:
                returned = False
                with self._pool_lock:
                    if len(self._idle_readers) < MAX_READ_POOL_SIZE:
                        self._idle_readers.append(conn)
                        returned = True
                if not returned:
                    _close_quietly(conn)

    @contextmanager
    def write_transaction(self, on_commit: list[Callable[[], None]] | None = None) -> Iterator[sqlite3.Connection]:
        """Rank 3 全局写事务锁 + SQLite BEGIN IMMEDIATE 原子提交/回滚（支持提交后线性化 Rank 4 回调）。"""
        with self._write_lock:
            conn = self._write_conn_ref[0]
            if conn is None:
                conn = open_connection(
                    self.db_path,
                    autocommit=True,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA cache_size=-2048")
                self._write_conn_ref[0] = conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    _close_quietly(conn)
                    self._write_conn_ref[0] = None
                raise
            if on_commit:
                for cb in on_commit:
                    cb()

    @contextmanager
    def acquire_risk_lock(self, tenant_id: str) -> Iterator[None]:
        """Rank 1 单租户风控评估锁（不阻塞其他租户并发评估）。"""
        with self._lock_table_guard:
            entry = self._risk_locks.get(tenant_id)
            if entry is None:
                lk = threading.Lock()
                self._risk_locks[tenant_id] = (lk, 1)
            else:
                lk = entry[0]
                self._risk_locks[tenant_id] = (lk, entry[1] + 1)
        try:
            with lk:
                yield
        finally:
            with self._lock_table_guard:
                cur_lk, cnt = self._risk_locks[tenant_id]
                if cnt <= 1:
                    del self._risk_locks[tenant_id]
                else:
                    self._risk_locks[tenant_id] = (cur_lk, cnt - 1)

    @contextmanager
    def acquire_quota_locks(self, tenant_id: str, pool_names: list[str] | tuple[str, ...]) -> Iterator[None]:
        """Rank 2 配额池锁（严格按字典序升序加锁，数学上根除双向调拨与跨接口死锁）。"""
        ordered = sorted({(tenant_id, p) for p in pool_names})
        acquired_entries: list[tuple[tuple[str, str], threading.Lock]] = []
        with self._lock_table_guard:
            for key in ordered:
                entry = self._quota_locks.get(key)
                if entry is None:
                    lk = threading.Lock()
                    self._quota_locks[key] = (lk, 1)
                else:
                    lk = entry[0]
                    self._quota_locks[key] = (lk, entry[1] + 1)
                acquired_entries.append((key, lk))
        try:
            with ExitStack() as stack:
                for _, lk in acquired_entries:
                    stack.enter_context(lk)
                yield
        finally:
            with self._lock_table_guard:
                for key, _ in acquired_entries:
                    cur_lk, cnt = self._quota_locks[key]
                    if cnt <= 1:
                        del self._quota_locks[key]
                    else:
                        self._quota_locks[key] = (cur_lk, cnt - 1)

    # ---------- 权限与二级借调缓存（独立 perm_epoch） ----------

    def get_perm_state(self, tenant_id: str) -> TenantPermState:
        with self._perm_lock:
            st = self._perm_states.get(tenant_id)
            if st is not None:
                self._perm_states.move_to_end(tenant_id)
                return st
        st = TenantPermState(tenant_id)
        with self.read_conn() as conn:
            st.load_from_db(conn)
        with self._perm_lock:
            existing = self._perm_states.get(tenant_id)
            if existing is not None:
                return existing
            self._perm_states[tenant_id] = st
            while len(self._perm_states) > MAX_CACHED_TENANTS:
                self._perm_states.popitem(last=False)
            return st

    def invalidate_perm_state(self, tenant_id: str) -> None:
        with self._perm_lock:
            self._perm_epochs[tenant_id] = self._perm_epochs.get(tenant_id, 0) + 1
            self._perm_states.pop(tenant_id, None)

    # ---------- 利益冲突隔离墙缓存（独立 acl_epoch，绝不清文档倒排） ----------

    def get_acl_state(self, tenant_id: str) -> TenantAclState:
        with self._acl_lock:
            st = self._acl_states.get(tenant_id)
            if st is not None:
                self._acl_states.move_to_end(tenant_id)
                return st
        st = TenantAclState(tenant_id)
        with self.read_conn() as conn:
            st.load_from_db(conn)
        with self._acl_lock:
            existing = self._acl_states.get(tenant_id)
            if existing is not None:
                return existing
            self._acl_states[tenant_id] = st
            while len(self._acl_states) > MAX_CACHED_TENANTS:
                self._acl_states.popitem(last=False)
            return st

    def apply_acl_rule_update(
        self,
        tenant_id: str,
        doc_id: str,
        subject_type: str,
        subject_id: str,
        effect: str,
        *,
        active: bool,
    ) -> None:
        with self._acl_lock:
            self._acl_epochs[tenant_id] = self._acl_epochs.get(tenant_id, 0) + 1
            st = self._acl_states.get(tenant_id)
            if st is not None:
                st.apply_rule(doc_id, subject_type, subject_id, effect, active=active)
                self._acl_states.move_to_end(tenant_id)

    # ---------- 文档紧凑增量索引与有界词位 LRU（独立 doc_epoch） ----------

    def get_doc_index(self, tenant_id: str) -> TenantDocIndex:
        with self._doc_lock:
            idx = self._doc_indices.get(tenant_id)
            if idx is not None:
                self._doc_indices.move_to_end(tenant_id)
                return idx
        idx = TenantDocIndex(tenant_id)
        with self.read_conn() as conn:
            idx.load_from_db(conn)
        with self._doc_lock:
            existing = self._doc_indices.get(tenant_id)
            if existing is not None:
                return existing
            self._doc_indices[tenant_id] = idx
            while len(self._doc_indices) > MAX_CACHED_TENANTS:
                self._doc_indices.popitem(last=False)
            return idx

    def on_doc_upserted(
        self,
        tenant_id: str,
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
        now_visible: bool,
        ext_cite_count: int | None = None,
        internal_refs: frozenset[str] | None = None,
    ) -> None:
        with self._doc_lock:
            self._doc_epochs[tenant_id] = self._doc_epochs.get(tenant_id, 0) + 1
            idx = self._doc_indices.get(tenant_id)
            if idx is None:
                return
            if now_visible:
                idx.add_or_update_visible_doc(
                    doc_id=doc_id,
                    category=category,
                    regulation_code=regulation_code,
                    clearance_level=clearance_level,
                    risk_weight=risk_weight,
                    custom_tag=custom_tag,
                    title=title,
                    body=body,
                    updated_at=updated_at,
                    ext_cite_count=ext_cite_count,
                    internal_refs=internal_refs,
                )
            else:
                idx.remove_visible_doc(doc_id)
            self._doc_indices.move_to_end(tenant_id)

    def on_doc_visibility_changed(
        self,
        tenant_id: str,
        doc_id: str,
        *,
        now_visible: bool,
        doc_row: dict[str, Any] | None = None,
        ext_cite_count: int | None = None,
        internal_refs: frozenset[str] | None = None,
    ) -> None:
        with self._doc_lock:
            self._doc_epochs[tenant_id] = self._doc_epochs.get(tenant_id, 0) + 1
            idx = self._doc_indices.get(tenant_id)
            if idx is None:
                return
            if not now_visible:
                idx.remove_visible_doc(doc_id)
            elif doc_row is not None:
                idx.add_or_update_visible_doc(
                    doc_id=doc_id,
                    category=doc_row["category"],
                    regulation_code=doc_row["regulation_code"],
                    clearance_level=int(doc_row["clearance_level"]),
                    risk_weight=int(doc_row["risk_weight"]),
                    custom_tag=doc_row["custom_tag"],
                    title=doc_row["title"],
                    body=doc_row["body"],
                    updated_at=int(doc_row["updated_at"]),
                    ext_cite_count=ext_cite_count,
                    internal_refs=internal_refs,
                )
            self._doc_indices.move_to_end(tenant_id)

    def get_cached_positions(
        self,
        tenant_id: str,
        doc_num: int,
        doc_ver: int,
        terms: list[str],
    ) -> tuple[dict[str, tuple[int, ...]], list[str]]:
        hits: dict[str, tuple[int, ...]] = {}
        misses: list[str] = []
        with self._doc_lock:
            lru = self._pos_lru
            for t in terms:
                key = (tenant_id, doc_num, doc_ver, t)
                val = lru.get(key)
                if val is not None:
                    lru.move_to_end(key)
                    hits[t] = val
                else:
                    misses.append(t)
        return hits, misses

    def put_cached_positions(
        self,
        tenant_id: str,
        doc_num: int,
        doc_ver: int,
        pos_map: dict[str, tuple[int, ...]],
    ) -> None:
        if not pos_map:
            return
        with self._doc_lock:
            lru = self._pos_lru
            for t, pos_tup in pos_map.items():
                if len(pos_tup) > MAX_SINGLE_POS_CACHE_LEN:
                    continue
                key = (tenant_id, doc_num, doc_ver, t)
                old = lru.pop(key, None)
                if old is not None:
                    self._pos_lru_ints -= len(old)
                lru[key] = pos_tup
                self._pos_lru_ints += len(pos_tup)
            while len(lru) > MAX_POS_LRU_ENTRIES or self._pos_lru_ints > MAX_POS_LRU_INTS:
                _, evicted = lru.popitem(last=False)
                self._pos_lru_ints -= len(evicted)

    # ---------- 租户策略缓存（独立 policy_epoch） ----------

    def get_cached_policy(self, tenant_id: str) -> dict[str, Any] | None:
        with self._policy_lock:
            p = self._policy_cache.get(tenant_id)
            if p is not None:
                self._policy_cache.move_to_end(tenant_id)
                return p
            return None

    def put_cached_policy(self, tenant_id: str, policy: dict[str, Any]) -> None:
        with self._policy_lock:
            self._policy_epochs[tenant_id] = self._policy_epochs.get(tenant_id, 0) + 1
            self._policy_cache[tenant_id] = policy
            self._policy_cache.move_to_end(tenant_id)
            while len(self._policy_cache) > MAX_CACHED_TENANTS:
                self._policy_cache.popitem(last=False)

    # ---------- 滑动窗口缓存 ----------

    def get_account_window(self, tenant_id: str, account_id: str) -> AccountWindow | None:
        with self._win_lock:
            t_map = self._win_caches.get(tenant_id)
            if t_map is None:
                return None
            self._win_caches.move_to_end(tenant_id)
            win = t_map.get(account_id)
            if win is not None:
                t_map.move_to_end(account_id)
            return win

    def put_account_window(self, tenant_id: str, account_id: str, win: AccountWindow) -> None:
        with self._win_lock:
            t_map = self._win_caches.get(tenant_id)
            if t_map is None:
                t_map = OrderedDict()
                self._win_caches[tenant_id] = t_map
                while len(self._win_caches) > MAX_CACHED_TENANTS:
                    self._win_caches.popitem(last=False)
            else:
                self._win_caches.move_to_end(tenant_id)
            t_map[account_id] = win
            t_map.move_to_end(account_id)
            while len(t_map) > MAX_WINDOW_ACCOUNTS_PER_TENANT:
                t_map.popitem(last=False)

    def invalidate_account_windows(self, tenant_id: str, accounts: set[str] | list[str]) -> None:
        if not accounts:
            return
        with self._win_lock:
            t_map = self._win_caches.get(tenant_id)
            if t_map is None:
                return
            for acct in accounts:
                t_map.pop(acct, None)

    # ---------- 三跳制裁传染图缓存 ----------

    def get_contagion_graph(self, tenant_id: str, target_ts: int | None = None) -> TenantContagionGraph:
        with self._contagion_lock:
            g = self._contagion_caches.get(tenant_id)
            if g is not None:
                self._contagion_caches.move_to_end(tenant_id)
                return g
        g = TenantContagionGraph(tenant_id)
        with self.read_conn() as conn:
            g.load_from_db(conn, target_ts=target_ts)
        with self._contagion_lock:
            existing = self._contagion_caches.get(tenant_id)
            if existing is not None:
                return existing
            self._contagion_caches[tenant_id] = g
            while len(self._contagion_caches) > MAX_CACHED_TENANTS:
                self._contagion_caches.popitem(last=False)
            return g

    def invalidate_contagion_graph(self, tenant_id: str) -> None:
        with self._contagion_lock:
            self._contagion_caches.pop(tenant_id, None)

    def get_sanctioned_snapshot(self, tenant_id: str) -> set[str]:
        with self._contagion_lock:
            g = self._contagion_caches.get(tenant_id)
            if g is not None:
                return set(g.sanctioned)
        with self.read_conn() as conn:
            return {
                r["entity_id"]
                for r in conn.execute(
                    "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                    (tenant_id,),
                ).fetchall()
            }

    def update_sanctioned_entity(self, tenant_id: str, entity_id: str, *, active: bool) -> None:
        with self._contagion_lock:
            g = self._contagion_caches.get(tenant_id)
            if g is None:
                return
            if active:
                g.sanctioned.add(entity_id)
            else:
                g.sanctioned.discard(entity_id)
