"""A hash chain over the action ledger's stage log, so that an entry changed, removed or
added afterwards shows.

The stage log, ``hg_action_events``, is append-only: database triggers refuse to change or
delete an entry. Anyone allowed to drop a trigger can still rewrite history, and nothing
would show it. With a chain, every stage entry also gets a link in ``hg_ledger_chain``: a
hash of the entry and of the link before it, one chain per tenant. :meth:`Ledger.verify`
(and ``honeyguide ledger verify``) walks the chain and reports an entry that was changed,
one that was removed other than by a prune, one that was added by hand, and a link that was
changed or removed.

A chain made with a key (HMAC-SHA256, the key kept outside the database) cannot be rebuilt
by someone who can only reach the database. Without a key, anyone who can write to the
database can recompute the hashes after an edit: keep the heads that :meth:`Ledger.heads`
(``honeyguide ledger head``) gives somewhere the database's administrators cannot change,
and verify against them. Heads kept outside also show a chain that was cut short, with or
without a key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from collections.abc import Mapping, Sequence
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Context, Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import from_json
from honeyguide.core.db import Database, Row
from honeyguide.core.errors import ConfigurationError

__all__ = [
    "CHAIN_VARIABLE",
    "KEY_VARIABLE",
    "ChainHead",
    "ChainProblem",
    "ChainReport",
    "LedgerChain",
    "chain_text",
]

KEY_VARIABLE = "HONEYGUIDE_LEDGER_KEY"
"""The environment variable that holds the chain's key. Setting it turns the chain on."""

CHAIN_VARIABLE = "HONEYGUIDE_LEDGER_CHAIN"
"""``on`` turns the chain on without a key."""

MIN_KEY_BYTES = 16

_EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN)


class LedgerChain:
    """How the stage log is chained: with a key (HMAC-SHA256) or without one (SHA-256).

    Give the same chain to every process that writes actions: the worker, the server and
    the commands that prune. :meth:`from_environment` builds it from
    ``HONEYGUIDE_LEDGER_KEY`` or ``HONEYGUIDE_LEDGER_CHAIN=on``, which is what
    :class:`ActionPlane` does when it is given none.
    """

    def __init__(self, key: str | bytes | None = None) -> None:
        if isinstance(key, str):
            key = key.encode("utf-8")
        if key is not None and len(key) < MIN_KEY_BYTES:
            raise ConfigurationError(
                f"the ledger key must be at least {MIN_KEY_BYTES} bytes; make one with "
                "python -c 'import secrets; print(secrets.token_hex(32))'"
            )
        self._key = key
        self.key_id = (
            hmac.new(key, b"honeyguide ledger key id", hashlib.sha256).hexdigest()[:16] if key else ""
        )
        """A short name for the key, kept with every link so that a link made with another
        key is told apart from a changed one. Empty without a key. It does not reveal the key."""

    @property
    def keyed(self) -> bool:
        return self._key is not None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> LedgerChain | None:
        """The chain ``HONEYGUIDE_LEDGER_KEY`` or ``HONEYGUIDE_LEDGER_CHAIN`` ask for, or ``None``."""
        env = os.environ if environ is None else environ
        key = env.get(KEY_VARIABLE, "")
        switch = env.get(CHAIN_VARIABLE, "").strip().lower()
        if switch not in ("", "on", "off"):
            raise ConfigurationError(f"{CHAIN_VARIABLE} must be on or off, not {switch!r}")
        if switch == "off":
            if key:
                raise ConfigurationError(
                    f"{CHAIN_VARIABLE} is off but {KEY_VARIABLE} is set: unset one of them"
                )
            return None
        if key:
            return cls(key)
        return cls() if switch == "on" else None

    def link(self, previous: str, fields: Mapping[str, Any]) -> str:
        """The hash of a link: the link before it and this link's fields."""
        text = f"{previous}\n{chain_text(fields)}".encode("utf-8", "surrogatepass")
        if self._key is None:
            return hashlib.sha256(text).hexdigest()
        return hmac.new(self._key, text, hashlib.sha256).hexdigest()

    def describe(self) -> str:
        return f"key {self.key_id}" if self.keyed else "no key"

    def __repr__(self) -> str:
        return f"LedgerChain(keyed={self.keyed}, key_id={self.key_id!r})"


def describe_key(key_id: str) -> str:
    return f"key {key_id}" if key_id else "no key"


def digest(value: Any) -> str:
    """SHA-256 of :func:`chain_text`."""
    return hashlib.sha256(chain_text(value).encode("utf-8", "surrogatepass")).hexdigest()


def event_digest(event_id: int, action_id: str, ts: float, stage: str, data: Any) -> str:
    """The hash of one stage entry, as written and as read back from either database."""
    return digest({"action_id": action_id, "data": data, "id": event_id, "stage": stage, "ts": ts})


def link_fields(
    *,
    tenant_id: str,
    seq: int,
    kind: str,
    ts: float,
    event_id: int | None,
    action_id: str | None,
    entry_hash: str,
    key_id: str,
) -> dict[str, Any]:
    """What a link's hash covers, besides the link before it."""
    return {
        "action_id": action_id,
        "entry_hash": entry_hash,
        "event_id": event_id,
        "key_id": key_id,
        "kind": kind,
        "seq": seq,
        "tenant_id": tenant_id,
        "ts": ts,
    }


def chain_text(value: Any) -> str:
    """Canonical JSON for hashing: sorted keys, no spaces, and every number in one form.

    Postgres keeps JSON numbers as decimals and prints them its own way (``1e+20`` comes
    back as ``100000000000000000000``), so a number is written as its shortest exact
    decimal, the same whether it was read as an int or a float.
    """
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int | float):
        return _number(value)
    if isinstance(value, Mapping):
        items = sorted(((str(key), item) for key, item in value.items()), key=lambda pair: pair[0])
        return (
            "{"
            + ",".join(f"{json.dumps(key, ensure_ascii=False)}:{chain_text(item)}" for key, item in items)
            + "}"
        )
    if isinstance(value, list | tuple):
        return "[" + ",".join(chain_text(item) for item in value) + "]"
    raise TypeError(f"cannot hash a {type(value).__name__} in the ledger chain")


def _number(value: int | float) -> str:
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        number = Decimal(repr(value))
    else:
        number = Decimal(value)
    if not number:
        return "0"
    return str(_EXACT.normalize(number))


class ChainHead(BaseModel):
    """Where a tenant's chain ends: keep it outside the database to check the chain later."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    seq: int
    """How many links the chain has."""
    chain_hash: str
    """The hash of the last link, which covers every link before it."""
    ts: float = 0.0
    """When the last link was made."""


class ChainProblem(BaseModel):
    """One thing :meth:`Ledger.verify` found wrong."""

    model_config = ConfigDict(frozen=True)

    problem: str
    seq: int | None = None
    """The link it concerns, when there is one."""
    event_id: int | None = None
    """The stage entry it concerns, when there is one."""
    action_id: str | None = None


class ChainReport(BaseModel):
    """What :meth:`Ledger.verify` found in one tenant's chain."""

    tenant_id: str
    key: str = ""
    """``key <id>`` or ``no key``: how the chain was made."""
    links: int = 0
    """Links checked."""
    events: int = 0
    """Stage entries checked against their link."""
    pruned: int = 0
    """Links whose stage entry a prune removed, as the chain records."""
    before_chain: int = 0
    """Stage entries from before the chain started, which it does not cover."""
    head: ChainHead | None = None
    problems: list[ChainProblem] = Field(default_factory=list)
    more_problems: int = 0
    """Problems found beyond the ones listed."""

    @property
    def ok(self) -> bool:
        return not self.problems and not self.more_problems


# -- verifying -------------------------------------------------------------------------------------

_BATCH = 1000

_LINKS = """
SELECT c.seq, c.kind, c.ts, c.event_id, c.action_id, c.entry_hash, c.chain_hash, c.key_id, c.detail,
       e.id AS e_id, e.action_id AS e_action_id, e.ts AS e_ts, e.stage AS e_stage, e.data AS e_data
FROM hg_ledger_chain c
LEFT JOIN hg_action_events e ON e.id = c.event_id
WHERE c.tenant_id = :tenant_id AND c.seq > :after AND c.seq <= :end
ORDER BY c.seq
LIMIT :limit
"""

_UNCHAINED = """
FROM hg_action_events e
JOIN hg_actions a ON a.action_id = e.action_id
WHERE a.tenant_id = :tenant_id AND e.id >= :covers_from
  AND NOT EXISTS (
    SELECT 1 FROM hg_ledger_chain c WHERE c.event_id = e.id AND c.tenant_id = a.tenant_id
  )
"""


async def read_heads(db: Database, tenant_id: str | None = None) -> list[ChainHead]:
    """Where each tenant's chain ends, or only ``tenant_id``'s."""
    where, params = ("WHERE tenant_id = :tenant_id", {"tenant_id": tenant_id}) if tenant_id else ("", {})
    rows = await db.fetch_all(
        f"SELECT tenant_id, seq, chain_hash, updated_at FROM hg_ledger_heads {where} ORDER BY tenant_id",  # noqa: S608
        params,
    )
    return [_head(row) for row in rows]


async def verify_chains(
    db: Database,
    chain: LedgerChain | None,
    *,
    tenant_id: str | None = None,
    heads: Sequence[ChainHead] = (),
    limit: int = 100,
) -> list[ChainReport]:
    """Check every tenant's chain, or only ``tenant_id``'s, against the stage log.

    ``chain`` gives the key; without one, only chains made without a key can be checked.
    ``heads`` are heads kept outside the database earlier: each must still be in its chain.
    At most ``limit`` problems are listed per tenant; the rest are counted.
    """
    checker = chain or LedgerChain()
    if tenant_id is not None:
        tenants = {tenant_id}
    else:
        rows = await db.fetch_all(
            "SELECT tenant_id FROM hg_ledger_heads UNION SELECT DISTINCT tenant_id FROM hg_ledger_chain"
        )
        tenants = {str(row["tenant_id"]) for row in rows} | {head.tenant_id for head in heads}
    return [
        await _verify_tenant(
            db, checker, tenant, [head for head in heads if head.tenant_id == tenant], max(limit, 1)
        )
        for tenant in sorted(tenants)
    ]


class _Found:
    """Collects a report's problems, listing the first ``limit``."""

    def __init__(self, report: ChainReport, limit: int) -> None:
        self.report = report
        self.limit = limit

    def add(self, problem: str, **where: Any) -> None:
        if len(self.report.problems) < self.limit:
            self.report.problems.append(ChainProblem(problem=problem, **where))
        else:
            self.report.more_problems += 1

    def room(self) -> int:
        return max(self.limit - len(self.report.problems), 0)


def _head(row: Row) -> ChainHead:
    return ChainHead(
        tenant_id=str(row["tenant_id"]),
        seq=int(row["seq"]),
        chain_hash=str(row["chain_hash"]),
        ts=float(row["updated_at"] or 0.0),
    )


def _span(first: int, last: int) -> str:
    return f"link {first} is" if first == last else f"links {first} to {last} are"


async def _verify_tenant(
    db: Database, chain: LedgerChain, tenant_id: str, kept: list[ChainHead], limit: int
) -> ChainReport:
    report = ChainReport(tenant_id=tenant_id)
    found = _Found(report, limit)
    params: dict[str, Any] = {"tenant_id": tenant_id}
    # The head first: links that come after it while this runs belong to the next check.
    head_row = await db.fetch_one(
        "SELECT tenant_id, seq, chain_hash, key_id, updated_at FROM hg_ledger_heads WHERE tenant_id = :tenant_id",
        params,
    )
    top = await db.fetch_val("SELECT MAX(seq) FROM hg_ledger_chain WHERE tenant_id = :tenant_id", params)
    if head_row is None and top is None:
        if kept:
            found.add(
                f"the chain is gone: it has no links, and a head was kept at link {max(h.seq for h in kept)}"
            )
        else:
            found.add("this tenant has no chain")
        return report
    if head_row is None:
        found.add("the chain has no head: its row in hg_ledger_heads was removed")
        end = int(top)
    else:
        report.head = _head(head_row)
        end = report.head.seq
    first = await db.fetch_one(
        "SELECT kind, key_id FROM hg_ledger_chain WHERE tenant_id = :tenant_id AND seq = 1", params
    )
    if first is not None:
        key_id = str(first["key_id"])
    else:
        key_id = str(head_row["key_id"]) if head_row is not None else ""
    report.key = describe_key(key_id)
    if key_id != chain.key_id:
        found.add(
            f"the chain was made with {describe_key(key_id)} and is being checked with {chain.describe()}: "
            f"check it with the key it was made with ({KEY_VARIABLE})"
        )
        return report

    pruned: set[str] = set()
    for row in await db.fetch_all(
        "SELECT detail FROM hg_ledger_chain WHERE tenant_id = :tenant_id AND kind = 'prune' AND seq <= :end",
        {**params, "end": end},
    ):
        detail = from_json(row["detail"])
        if isinstance(detail, dict) and isinstance(detail.get("actions"), list):
            pruned.update(str(action) for action in detail["actions"])

    previous = ""
    expected = 1
    unlinked = False
    covers_from: int | None = None
    while True:
        rows = await db.fetch_all(_LINKS, {**params, "after": expected - 1, "end": end, "limit": _BATCH})
        if not rows:
            break
        for row in rows:
            seq = int(row["seq"])
            if seq != expected:
                found.add(f"{_span(expected, seq - 1)} missing", seq=expected)
                unlinked = True
            report.links += 1
            kind = str(row["kind"])
            event_id = None if row["event_id"] is None else int(row["event_id"])
            action_id = None if row["action_id"] is None else str(row["action_id"])
            fields = link_fields(
                tenant_id=tenant_id,
                seq=seq,
                kind=kind,
                ts=float(row["ts"]),
                event_id=event_id,
                action_id=action_id,
                entry_hash=str(row["entry_hash"]),
                key_id=str(row["key_id"]),
            )
            if row["key_id"] != key_id:
                found.add(f"link {seq} was made with {describe_key(str(row['key_id']))}", seq=seq)
            elif not unlinked and chain.link(previous, fields) != row["chain_hash"]:
                found.add(f"link {seq} was changed after it was made", seq=seq)
            unlinked = False
            previous = str(row["chain_hash"])
            expected = seq + 1
            if kind == "event":
                if row["e_id"] is None:
                    if action_id in pruned:
                        report.pruned += 1
                    else:
                        found.add(
                            f"stage entry {event_id} of action {action_id} is gone, and no prune removed it",
                            seq=seq,
                            event_id=event_id,
                            action_id=action_id,
                        )
                    continue
                report.events += 1
                written = event_digest(
                    int(row["e_id"]),
                    str(row["e_action_id"]),
                    float(row["e_ts"]),
                    str(row["e_stage"]),
                    from_json(row["e_data"]),
                )
                if written != row["entry_hash"]:
                    found.add(
                        f"stage entry {event_id} of action {action_id} was changed after it was written",
                        seq=seq,
                        event_id=event_id,
                        action_id=action_id,
                    )
            elif kind in ("start", "prune"):
                detail = from_json(row["detail"])
                if digest(detail) != row["entry_hash"]:
                    found.add(f"link {seq}, the {kind} of the chain, was changed", seq=seq)
                elif kind == "start" and seq == 1 and isinstance(detail, dict):
                    start = detail.get("covers_from")
                    covers_from = start if isinstance(start, int) else None
                if kind == "start" and seq != 1:
                    found.add(f"link {seq} starts the chain again", seq=seq)
            else:
                found.add(f"link {seq} is of an unknown kind {kind!r}", seq=seq)

    last = expected - 1
    if last < end:
        found.add(f"{_span(last + 1, end)} missing: the chain was cut short", seq=last + 1)
    elif head_row is not None and previous != head_row["chain_hash"]:
        found.add(f"the head does not match link {end}", seq=end)
    if head_row is not None:
        # A head behind its chain was moved back: links after it are not checked, and new
        # links cannot be added.
        beyond = await db.fetch_val(
            "SELECT MAX(seq) FROM hg_ledger_chain WHERE tenant_id = :tenant_id", params
        )
        moved = await db.fetch_val("SELECT seq FROM hg_ledger_heads WHERE tenant_id = :tenant_id", params)
        if beyond is not None and moved is not None and int(beyond) > int(moved):
            found.add(
                f"the head is at link {moved}, behind link {beyond}: it was moved back", seq=int(beyond)
            )

    if covers_from is None:
        found.add(
            "the start of the chain is missing or changed, so stage entries added by hand cannot be found"
        )
    else:
        coverage = {**params, "covers_from": covers_from}
        report.before_chain = int(
            await db.fetch_val(
                "SELECT COUNT(*) FROM hg_action_events e JOIN hg_actions a ON a.action_id = e.action_id "
                "WHERE a.tenant_id = :tenant_id AND e.id < :covers_from",
                coverage,
            )
            or 0
        )
        unchained = int(await db.fetch_val(f"SELECT COUNT(*) {_UNCHAINED}", coverage) or 0)
        if unchained:
            rows = await db.fetch_all(
                f"SELECT e.id, e.action_id, e.stage {_UNCHAINED} ORDER BY e.id LIMIT :limit",
                {**coverage, "limit": max(found.room(), 1)},
            )
            for row in rows:
                found.add(
                    f"stage entry {row['id']} of action {row['action_id']} ({row['stage']}) has no link in the "
                    "chain: it was added by hand or by a process that runs without the chain, or its link was "
                    "removed",
                    event_id=int(row["id"]),
                    action_id=str(row["action_id"]),
                )
            report.more_problems += unchained - len(rows)

    for head in sorted(kept, key=lambda item: item.seq):
        link = await db.fetch_one(
            "SELECT chain_hash FROM hg_ledger_chain WHERE tenant_id = :tenant_id AND seq = :seq",
            {**params, "seq": head.seq},
        )
        if link is None:
            if head.seq > last:
                found.add(
                    f"the chain ends at link {last}, before the head kept at link {head.seq}: links were cut off",
                    seq=head.seq,
                )
            else:
                found.add(f"link {head.seq}, kept as a head, is missing", seq=head.seq)
        elif link["chain_hash"] != head.chain_hash:
            found.add(f"link {head.seq} is not the one kept as a head: the chain was rewritten", seq=head.seq)
    return report
