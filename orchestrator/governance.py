"""Who may approve a gate: roles, and separation of duties.

workflow:
  people:
    ana:  {roles: [architect], emails: [ana@example.com], github: ana-gh}
stages:
  - id: release_readiness
    approval:
      roles: [release-manager]       # each approver must hold one of these
      min_approvers: 2               # distinct people
      separate_from: [requester, implementation]

`separate_from` names whose involvement disqualifies an approver:
- author: anyone who committed to this stage's output (the version being approved);
- requester: anyone who wrote or changed the run's request;
- <stage id>: anyone who committed to that stage's output, or approved it.

A stage with `approval` can only be approved by someone listed in `people`: an
unknown approver can't be checked for conflicts, so they're refused.
"""
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

APPROVAL_KEYS = ("roles", "min_approvers", "separate_from")
PERSON_KEYS = ("roles", "emails", "github")
SPECIAL_PARTIES = ("author", "requester")

_EMAIL_RE = re.compile(r"<([^>]+)>\s*$")
# The address GitHub gives an account for commits: "<id>+<login>@..." (or just the login).
_NOREPLY_RE = re.compile(r"^(?:\d+\+)?([^@+]+)@users\.noreply\.github\.com$")


def normalize(identity: str) -> str:
    """'Name <a@b.c>' -> 'a@b.c'; logins and emails compare case-insensitively."""
    identity = (identity or "").strip()
    match = _EMAIL_RE.search(identity)
    return (match.group(1) if match else identity).strip().lower()


@dataclass
class Person:
    id: str
    roles: Set[str] = field(default_factory=set)
    emails: Set[str] = field(default_factory=set)
    logins: Set[str] = field(default_factory=set)


class People:
    """The workflow's `people:`, and how an identity (id, email, login) maps to one."""

    def __init__(self, people: Optional[Dict[str, Person]] = None):
        self.people = people or {}
        self._index: Dict[str, Person] = {}
        self._by_login = {normalize(login): p for p in self.people.values() for login in p.logins}
        for person in self.people.values():
            for name in {person.id, *person.emails, *person.logins}:
                key = normalize(name)
                other = self._index.get(key)
                if other and other is not person:
                    raise ValueError(f"workflow.people: '{name}' belongs to both {other.id} and {person.id}")
                self._index[key] = person

    @classmethod
    def from_yaml(cls, raw: dict) -> "People":
        cfg = (raw.get("workflow") or {}).get("people") or {}
        if not isinstance(cfg, dict):
            raise ValueError("workflow.people must map each person's id to their roles, emails and github login")
        people = {}
        for pid, item in cfg.items():
            item = item or {}
            unknown = sorted(set(item) - set(PERSON_KEYS))
            if unknown:
                raise ValueError(f"workflow.people.{pid}: unknown settings {unknown}; use {list(PERSON_KEYS)}")
            logins = item.get("github") or []
            people[str(pid)] = Person(
                id=str(pid),
                roles=set(_str_list(item.get("roles"), f"workflow.people.{pid}.roles")),
                emails={e.lower() for e in _str_list(item.get("emails"), f"workflow.people.{pid}.emails")},
                logins={l.lower() for l in _str_list(logins if isinstance(logins, list) else [logins],
                                                     f"workflow.people.{pid}.github")},
            )
        return cls(people)

    @property
    def roles(self) -> Set[str]:
        return {r for p in self.people.values() for r in p.roles}

    def resolve(self, identity: str) -> Optional[Person]:
        name = normalize(identity)
        noreply = _NOREPLY_RE.match(name)
        return self._index.get(name) or (self._by_login.get(noreply[1]) if noreply else None)

    def key(self, identity: str) -> str:
        """The person's id if they're listed, else the identity itself (normalized)."""
        person = self.resolve(identity)
        return person.id if person else normalize(identity)


@dataclass
class ApprovalPolicy:
    roles: List[str] = field(default_factory=list)
    min_approvers: int = 1
    separate_from: List[str] = field(default_factory=list)

    def describe(self) -> str:
        parts = [f"{self.min_approvers} approver{'s' if self.min_approvers > 1 else ''}"]
        if self.roles:
            parts.append("role " + " or ".join(self.roles))
        if self.separate_from:
            parts.append("not " + ", ".join(self.separate_from))
        return "; ".join(parts)


def parse_approval(nid: str, cfg, people: People, stage_ids: Set[str]) -> ApprovalPolicy:
    where = f"Stage '{nid}' approval"
    if not isinstance(cfg, dict):
        raise ValueError(f"{where} must be a mapping with {list(APPROVAL_KEYS)}")
    unknown = sorted(set(cfg) - set(APPROVAL_KEYS))
    if unknown:
        raise ValueError(f"{where}: unknown settings {unknown}; use {list(APPROVAL_KEYS)}")
    roles = _str_list(cfg.get("roles"), f"{where}.roles")
    missing = [r for r in roles if r not in people.roles]
    if missing:
        raise ValueError(f"{where}: nobody in workflow.people has role {missing}, so the gate could never pass")
    count = cfg.get("min_approvers", 1)
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ValueError(f"{where}.min_approvers must be a positive integer")
    parties = _str_list(cfg.get("separate_from"), f"{where}.separate_from")
    bad = [p for p in parties if p not in SPECIAL_PARTIES and p not in stage_ids]
    if bad:
        raise ValueError(f"{where}.separate_from: {bad} are not 'author', 'requester' or a stage id")
    if nid in parties:
        raise ValueError(f"{where}.separate_from: use 'author', not the stage's own id")
    if not people.people:
        raise ValueError(f"{where} needs workflow.people: approvers must be listed to be checked")
    return ApprovalPolicy(roles, count, parties)


def _str_list(value, where: str) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{where} must be a list of names")
    return list(value)
