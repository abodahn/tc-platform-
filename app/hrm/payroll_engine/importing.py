"""Controlled Excel import: staging, mapping, validation, exceptions (FR-006..008).

Every batch has a source, checksum/idempotency key and control totals. Valid
rows are accepted; invalid rows produce actionable, row-level errors routed to
the exception queue (never a silent default on a financial field). Duplicate
batches (same checksum) are rejected by the caller comparing `checksum`.
"""
from __future__ import annotations

import re

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


@dataclass
class MappingProfile:
    source_type: str                 # attendance | production | premium | loan ...
    columns: dict                    # excel_header -> canonical_field
    required: tuple = ()             # canonical fields that must be present & non-empty
    numeric: tuple = ()              # canonical fields parsed as Decimal (>= 0)
    owner_role: str = "PAYROLL_MAKER"


@dataclass
class RowError:
    row_no: int
    employee_code: str
    code: str
    message: str


@dataclass
class ImportResult:
    source_type: str
    checksum: str
    total_rows: int
    accepted: list = field(default_factory=list)      # list[dict] normalized
    rejected: list = field(default_factory=list)      # list[(row_no, dict, [RowError])]
    exceptions: list = field(default_factory=list)    # flat list[RowError] for the queue
    control_totals: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.rejected


def compute_checksum(rows: list[dict]) -> str:
    blob = json.dumps(rows, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def read_workbook(path: str, sheet=0) -> list[dict]:
    """Read an .xlsx sheet into a list of {header: value} dicts (openpyxl)."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[sheet] if isinstance(sheet, int) else wb[sheet]
    it = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(it)]
    out = []
    for row in it:
        if all(c is None for c in row):
            continue
        out.append({headers[i]: row[i] for i in range(len(headers))})
    return out


def _key(h) -> str:
    """A header reduced to what it MEANS: no case, no spaces, no separators.
    'Medical Cut', 'medical_cut' and 'medical cut' all reduce to 'medicalcut'."""
    return re.sub(r"[\s_\-./\\]+", "", str(h or "").strip().lower())


def _loose_get(raw: dict, header: str):
    """The row's value for `header`, matched case- and separator-insensitively."""
    want = _key(header)
    if not want:
        return None
    for k, v in raw.items():
        if _key(k) == want:
            return v
    return None


def unmapped_headers(raw_rows: list[dict], profile: MappingProfile) -> list[str]:
    """Columns present in the file that the profile does not consume.

    Returned so a caller can SHOW them. A column nobody mapped is the failure mode
    that hurts most: the upload succeeds, the total looks plausible, and a whole
    deduction is missing because the header was spelled differently.
    """
    if not raw_rows:
        return []
    known = {_key(h) for h in profile.columns}
    seen, out = set(), []
    for h in raw_rows[0]:
        k = _key(h)
        if k and k not in known and k not in seen:
            seen.add(k)
            out.append(str(h))
    return out


def process_batch(raw_rows: list[dict], profile: MappingProfile) -> ImportResult:
    checksum = compute_checksum(raw_rows)
    result = ImportResult(profile.source_type, checksum, len(raw_rows))
    numeric_sum = {f: Decimal(0) for f in profile.numeric}
    seen_codes: set[str] = set()

    for i, raw in enumerate(raw_rows, start=1):
        errors: list[RowError] = []
        norm: dict = {}
        # Map columns. Several headers may alias the same canonical field
        # (e.g. Emp_Code and EmpID both -> employee_code): the FIRST non-empty
        # one wins, and an absent alias must never overwrite a value already
        # found with None.
        for header, field_name in profile.columns.items():
            v = raw.get(header)
            if v is None or str(v).strip() == "":
                # Exact header not found. Try again ignoring case, spaces and
                # separators: a hand-made column arrives as "Medical Cut" or
                # "medical_cut" as readily as "medical cut", and an exact-only
                # match drops it in silence — the file loads, the column is gone,
                # and nobody finds out until someone checks a payslip.
                v = _loose_get(raw, header)
            if v is not None and str(v).strip() != "":
                if norm.get(field_name) in (None, ""):
                    norm[field_name] = v
            else:
                norm.setdefault(field_name, None)
        emp = str(norm.get("employee_code") or "").strip()

        # required
        for f in profile.required:
            v = norm.get(f)
            if v is None or str(v).strip() == "":
                errors.append(RowError(i, emp, "VR-REQ", f"missing required field '{f}'"))

        # BR-001 / VR-001: employee number unique before it reaches payroll.
        # Uniqueness across periods is the employees dict key + the DB constraint;
        # this catches the same code twice inside one batch.
        if emp and emp in seen_codes:
            errors.append(RowError(i, emp, "VR-DUP", f"duplicate employee '{emp}' in batch"))
        elif emp:
            seen_codes.add(emp)

        # numeric parse + non-negative
        for f in profile.numeric:
            v = norm.get(f)
            if v is None or str(v).strip() == "":
                continue
            try:
                dv = Decimal(str(v))
            except (InvalidOperation, ValueError):
                errors.append(RowError(i, emp, "VR-NUM", f"'{f}' is not numeric: {v!r}"))
                continue
            if dv < 0:
                errors.append(RowError(i, emp, "VR-005", f"'{f}' cannot be negative: {dv}"))
                continue
            norm[f] = dv
            numeric_sum[f] += dv

        if errors:
            result.rejected.append((i, norm, errors))
            result.exceptions.extend(errors)
        else:
            result.accepted.append(norm)

    result.control_totals = {
        "total_rows": result.total_rows,
        "accepted": len(result.accepted),
        "rejected": len(result.rejected),
        **{f"sum_{f}": str(numeric_sum[f]) for f in profile.numeric},
    }
    return result
