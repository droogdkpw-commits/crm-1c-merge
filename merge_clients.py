"""Merge CRM leads and 1C clients into unique clients (OOBS test task).

Usage:
    python merge_clients.py --out result.json
Environment:
    OOBS_TOKEN  API token (default: ooobs-task-2026)
"""
from __future__ import annotations

import argparse
import json
import re
import ssl
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://test.ooobs.ru/api/v3"
DEFAULT_TOKEN = "ooobs-task-2026"
SOURCE_CRM = "crm"
SOURCE_ERP = "erp"


# ---------------------------------------------------------------- transport
def _context(verify: bool) -> ssl.SSLContext:
    if verify:
        return ssl.create_default_context()
    return ssl._create_unverified_context()


def fetch_all(kind: str, token: str, verify: bool = False) -> list[dict]:
    """Fetch every page of one source."""
    page = 1
    items: list[dict] = []
    while True:
        url = f"{BASE}/{kind}?page={page}"
        req = urllib.request.Request(
            url,
            headers={"X-Auth-Token": token, "User-Agent": "crm-merge/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30, context=_context(verify)) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{kind}: HTTP {exc.code}: {exc.read()[:200]!r}") from exc
        items.extend(data.get("items", []))
        total_pages = int(data.get("total_pages", 1))
        if page >= total_pages:
            break
        page += 1
    return items


# ---------------------------------------------------------------- normalisation
def normalize_phone(raw: object) -> str | None:
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    if len(digits) != 11 or not digits.startswith("7"):
        return None
    return "+" + digits


def normalize_email(raw: object) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", value):
        return value
    return None


def name_key(raw: object) -> frozenset[str]:
    """Name as a token set: 'Петров Иван' == 'Иван Петров'; brackets are ignored."""
    value = str(raw or "").lower()
    value = re.sub(r"\([^)]*\)", " ", value)
    value = re.sub(r"[^0-9a-zа-яё]+", " ", value)
    return frozenset(value.split())


def parse_date(raw: object) -> datetime:
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)
    value = str(raw).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------- model
class Record:
    def __init__(self, source: str, raw_id: str, name: str, phones: list[str],
                 emails: list[str], amount: float, changed: datetime, status: str):
        self.source = source
        self.raw_id = raw_id
        self.name = name
        self.phones = phones
        self.emails = emails
        self.amount = amount
        self.changed = changed
        self.status = status

    @property
    def contacts(self) -> set[str]:
        return set(self.phones) | set(self.emails)


def to_records(crm: list[dict], erp: list[dict]) -> list[Record]:
    records: list[Record] = []
    for item in crm:
        phone = normalize_phone(item.get("phone"))
        email = normalize_email(item.get("email"))
        records.append(Record(
            SOURCE_CRM, str(item.get("id", "")), str(item.get("name", "")),
            [phone] if phone else [], [email] if email else [],
            float(item.get("amount") or 0), parse_date(item.get("updated_at")),
            str(item.get("status", "")).lower(),
        ))
    for item in erp:
        contacts = item.get("contacts") or {}
        phones = [p for p in (normalize_phone(x) for x in contacts.get("phones", [])) if p]
        emails = [e for e in (normalize_email(x) for x in contacts.get("emails", [])) if e]
        records.append(Record(
            SOURCE_ERP, str(item.get("code", "")), str(item.get("full_name", "")),
            phones, emails, float(item.get("balance") or 0),
            parse_date(item.get("changed")), "active",
        ))
    return records


def keep_record(record: Record) -> bool:
    if record.status == "spam":
        return False
    return bool(record.phones or record.emails)


def find_shared_contacts(records: list[Record]) -> set[str]:
    """A contact is a service contact if it links 3+ records with 3+ different names."""
    counts = Counter()
    names: dict[str, set[frozenset[str]]] = defaultdict(set)
    for record in records:
        for contact in record.contacts:
            counts[contact] += 1
            names[contact].add(name_key(record.name))
    return {
        contact for contact, count in counts.items()
        if count >= 3 and len(names[contact]) >= 3
    }


class DSU:
    def __init__(self, size: int):
        self.parent = list(range(size))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def merge(crm: list[dict], erp: list[dict]) -> dict:
    records = to_records(crm, erp)
    valid = [r for r in records if keep_record(r)]
    shared = find_shared_contacts(valid)

    dsu = DSU(len(valid))
    owners: dict[str, int] = {}
    for index, record in enumerate(valid):
        for contact in record.contacts:
            if contact in shared:
                continue
            if contact in owners:
                dsu.union(owners[contact], index)
            else:
                owners[contact] = index

    groups: dict[int, list[Record]] = defaultdict(list)
    for index, record in enumerate(valid):
        groups[dsu.find(index)].append(record)

    clients = []
    for group in groups.values():
        freshest = max(group, key=lambda r: r.changed)
        phones = sorted({phone for record in group for phone in record.phones if phone not in shared})
        emails = sorted({email for record in group for email in record.emails if email not in shared})
        amount = sum(record.amount for record in group)
        if float(amount).is_integer():
            amount = int(amount)
        sources = []
        if any(record.source == SOURCE_CRM for record in group):
            sources.append(SOURCE_CRM)
        if any(record.source == SOURCE_ERP for record in group):
            sources.append(SOURCE_ERP)
        clients.append({
            "name": freshest.name,
            "phones": phones,
            "emails": emails,
            "amount": amount,
            "sources": sources,
        })

    result = {
        "clients": clients,
        "stats": {
            "crm_fetched": len(crm),
            "erp_fetched": len(erp),
            "records_dropped": len(records) - len(valid),
            "duplicates_merged": len(valid) - len(clients),
            "unique_clients": len(clients),
        },
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", default=DEFAULT_TOKEN)
    parser.add_argument("--out", default="result.json")
    parser.add_argument("--verify-ssl", action="store_true")
    args = parser.parse_args()

    crm = fetch_all(SOURCE_CRM, args.token, args.verify_ssl)
    erp = fetch_all(SOURCE_ERP, args.token, args.verify_ssl)
    result = merge(crm, erp)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["stats"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
