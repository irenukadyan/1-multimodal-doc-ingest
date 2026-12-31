"""Typed identity domain models (PartyIdentity & namespaced/scoped Identifier)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Identifier:
    type: str                  # mrn | lab_patient_id | account_number | member_id | encounter | accession
    namespace: str             # provider.mrn | lab.patient | provider.billing_account | payer.member ...
    value: str                 # normalized uppercase alphanumeric
    scope: Optional[str] = None  # facility / lab org / payer scope; distinct scopes never collide

    def key(self) -> tuple[str, str, str]:
        return (self.namespace, (self.scope or "").upper(), self.value)


@dataclass
class PartyIdentity:
    role: str                  # patient | guarantor | insured
    name: Optional[str] = None
    dob: Optional[str] = None  # ISO yyyy-mm-dd after normalization
    facility: Optional[str] = None
    postal_code: Optional[str] = None
    identifiers: list[Identifier] = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    field_confidence: dict = field(default_factory=dict)

    def ids(self, type_: str | None = None) -> list[Identifier]:
        return [i for i in self.identifiers if type_ is None or i.type == type_]

    def to_dict(self) -> dict:
        return asdict(self)
