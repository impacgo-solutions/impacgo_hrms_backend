"""Statutory payroll rules (PF, ESI, Professional Tax) as dated data.

Rates and ceilings change by government notification, so they are never
constants in the engine. Built-in DEFAULTS ship with the app, each with the
date it took effect; a company may add its own dated rule (hcm_statutory_rule)
which then wins from that date on. The engine asks "what applies on this
day" -- a change in the middle of a month (e.g. the EPF ceiling rising on
17 Sep 2026) is therefore day-weighted, and old runs never change.

Figures here are the published statutory ones; confirm against the official
notification before relying on them (see `note` on each rule).
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models

D = datetime.date

# code -> [(effective_from, value, note)]  (ascending)
DEFAULTS: dict[str, list[tuple[datetime.date, float, str]]] = {
    "PF_EMPLOYEE_RATE": [(D(2000, 1, 1), 0.12, "EPF employee contribution 12%")],
    "PF_EMPLOYER_RATE": [(D(2000, 1, 1), 0.12, "EPF employer contribution 12% (EPS + EPF)")],
    "PF_WAGE_CEILING": [
        (D(2014, 9, 1), 15000.0, "EPF wage ceiling ₹15,000"),
        (D(2026, 9, 17), 25000.0, "EPF wage ceiling raised to ₹25,000 (S.O. 5109(E), 17 Sep 2026)"),
    ],
    "ESI_EMPLOYEE_RATE": [(D(2019, 7, 1), 0.0075, "ESI employee 0.75%")],
    "ESI_EMPLOYER_RATE": [(D(2019, 7, 1), 0.0325, "ESI employer 3.25%")],
    "ESI_WAGE_CEILING": [(D(2017, 1, 1), 21000.0, "ESI applies up to ₹21,000 gross a month")],
}

CODE_LABELS = {
    "PF_EMPLOYEE_RATE": "PF — employee rate",
    "PF_EMPLOYER_RATE": "PF — employer rate",
    "PF_WAGE_CEILING": "PF — wage ceiling",
    "ESI_EMPLOYEE_RATE": "ESI — employee rate",
    "ESI_EMPLOYER_RATE": "ESI — employer rate",
    "ESI_WAGE_CEILING": "ESI — wage ceiling (gross)",
}
RATE_CODES = {"PF_EMPLOYEE_RATE", "PF_EMPLOYER_RATE", "ESI_EMPLOYEE_RATE", "ESI_EMPLOYER_RATE"}


def _s(*rows):  # slabs: (from_amount, tax)
    return [{"from": a, "tax": t} for a, t in rows]


@dataclass(frozen=True)
class PtState:
    name: str
    slabs: list  # monthly (or per half-year when frequency == "half_yearly")
    feb: float | None = None  # amount in February instead of the slab's top amount
    women_slabs: list | None = None
    frequency: str = "monthly"
    note: str = ""


# Professional Tax -- "from" is the gross a month (a half-year for Tamil
# Nadu) at or above which the amount applies.
PT_STATES: dict[str, PtState] = {s.name.lower(): s for s in [
    PtState("Karnataka", _s((0, 0), (25000, 200)), feb=300,
            note="₹200 a month from ₹25,000 gross; ₹300 in February."),
    PtState("Maharashtra", _s((0, 0), (7500.01, 175), (10000.01, 200)), feb=300,
            women_slabs=_s((0, 0), (25000.01, 200)),
            note="Women are exempt up to ₹25,000. ₹300 in February."),
    PtState("Telangana", _s((0, 0), (15000.01, 150), (20000.01, 200)),
            note="Nil to ₹15,000; ₹150 to ₹20,000; ₹200 above."),
    PtState("Andhra Pradesh", _s((0, 0), (15000.01, 150), (20000.01, 200)),
            note="Nil to ₹15,000; ₹150 to ₹20,000; ₹200 above."),
    PtState("West Bengal", _s((0, 0), (10000.01, 110), (15000.01, 130), (25000.01, 150), (40000.01, 200)),
            note="Five slabs, maximum ₹200 a month."),
    PtState("Tamil Nadu", _s((0, 0), (21000.01, 135), (30000.01, 315), (45000.01, 690),
                             (60000.01, 1025), (75000.01, 1250)),
            frequency="half_yearly",
            note="Deducted in September and March on the half-year's gross."),
    PtState("Gujarat", _s((0, 0), (12000.01, 200)), note="₹200 a month above ₹12,000."),
]}


def pt_state_names() -> list[str]:
    return sorted(s.name for s in PT_STATES.values())


def _slab_amount(slabs: list, gross: float) -> float:
    amount = 0.0
    for s in sorted(slabs, key=lambda x: x["from"]):
        if gross >= float(s["from"]):
            amount = float(s["tax"])
    return amount


def professional_tax(state: str | None, gross: float, month: int, gender: str | None = None,
                     override_slabs: list | None = None) -> float:
    """The Professional Tax for one pay month (0 when none is due)."""
    st = PT_STATES.get((state or "").strip().lower())
    if st is None and not override_slabs:
        return 0.0
    slabs = override_slabs or st.slabs
    if st is not None and not override_slabs and st.women_slabs and (gender or "").strip().lower() in ("female", "f", "woman"):
        slabs = st.women_slabs
    if st is not None and st.frequency == "half_yearly" and not override_slabs:
        if month not in (3, 9):
            return 0.0
        return _slab_amount(slabs, gross * 6)
    amount = _slab_amount(slabs, gross)
    if amount > 0 and st is not None and st.feb is not None and month == 2 and not override_slabs:
        return st.feb
    return amount


def monthly_pt_estimate(state: str | None, gross: float, gender: str | None = None) -> float:
    """A typical month's Professional Tax (for previews): no February top-up;
    Tamil Nadu's half-yearly amount is shown as a monthly equivalent."""
    st = PT_STATES.get((state or "").strip().lower())
    if st is None:
        return 0.0
    slabs = st.slabs
    if st.women_slabs and (gender or "").strip().lower() in ("female", "f", "woman"):
        slabs = st.women_slabs
    if st.frequency == "half_yearly":
        return round(_slab_amount(slabs, gross * 6) / 6, 2)
    return _slab_amount(slabs, gross)


class Rules:
    """The rules in force for one company (defaults + its own dated rules)."""

    def __init__(self, rows: list[models.StatutoryRule] | None = None):
        self._own: dict[str, list[models.StatutoryRule]] = {}
        for r in sorted(rows or [], key=lambda r: r.effective_from):
            self._own.setdefault(r.code, []).append(r)

    @classmethod
    def load(cls, db: Session, company_id: uuid.UUID) -> "Rules":
        rows = db.scalars(select(models.StatutoryRule).where(models.StatutoryRule.company_id == company_id)).all()
        return cls(list(rows))

    def value(self, code: str, on: datetime.date) -> float:
        best: tuple[datetime.date, float] | None = None
        for eff, val, _n in DEFAULTS[code]:
            if eff <= on:
                best = (eff, val)
        for r in self._own.get(code, []):
            if r.effective_from <= on and r.value is not None and (best is None or r.effective_from >= best[0]):
                best = (r.effective_from, float(r.value))
        return best[1] if best else DEFAULTS[code][0][1]

    def pt_slabs(self, state: str | None, on: datetime.date) -> list | None:
        pick = None
        for r in self._own.get("PT_SLABS", []):
            if r.slabs and r.effective_from <= on and (r.state or "").lower() == (state or "").lower():
                pick = r
        return list(pick.slabs) if pick else None

    def breakpoints(self, start: datetime.date, end: datetime.date) -> list[datetime.date]:
        """Days inside (start, end] on which any PF / ESI value changes."""
        days = set()
        for code, rows in DEFAULTS.items():
            for eff, _v, _n in rows:
                days.add(eff)
            for r in self._own.get(code, []):
                days.add(r.effective_from)
        return sorted(d for d in days if start < d <= end)

    def _segments(self, start: datetime.date, end: datetime.date) -> list[tuple[datetime.date, datetime.date]]:
        cuts = [start] + self.breakpoints(start, end) + [end + datetime.timedelta(days=1)]
        return [(cuts[i], cuts[i + 1] - datetime.timedelta(days=1)) for i in range(len(cuts) - 1)]

    def pf_ceiling(self, on: datetime.date, company_ceiling: float | None = None) -> float:
        return float(company_ceiling) if company_ceiling else self.value("PF_WAGE_CEILING", on)

    def pf_employee(self, basic: float, start: datetime.date, end: datetime.date,
                    company_ceiling: float | None = None, on_actual_basic: bool = False) -> float:
        """Employee PF for the period, day-weighted when the ceiling or rate
        changed inside it."""
        total_days = (end - start).days + 1
        amount = 0.0
        for a, b in self._segments(start, end):
            w = ((b - a).days + 1) / total_days
            base = basic if on_actual_basic else min(basic, self.pf_ceiling(a, company_ceiling))
            amount += w * base * self.value("PF_EMPLOYEE_RATE", a)
        return amount

    def esi_employee(self, gross_base: float, full_gross: float, on: datetime.date) -> float:
        """ESI employee share, rounded up to the rupee; 0 above the ceiling."""
        if not (0 < full_gross <= self.value("ESI_WAGE_CEILING", on)):
            return 0.0
        return float(int(-(-(gross_base * self.value("ESI_EMPLOYEE_RATE", on)) // 1)))

    def esi_employer(self, gross_base: float, full_gross: float, on: datetime.date) -> float:
        if not (0 < full_gross <= self.value("ESI_WAGE_CEILING", on)):
            return 0.0
        return float(int(-(-(gross_base * self.value("ESI_EMPLOYER_RATE", on)) // 1)))

    def current_table(self, on: datetime.date) -> list[dict]:
        """Every rule with its value today and when it started -- for the UI."""
        out = []
        for code in DEFAULTS:
            eff, val, note = max(((e, v, n) for e, v, n in DEFAULTS[code] if e <= on), key=lambda x: x[0])
            own = [r for r in self._own.get(code, []) if r.effective_from <= on]
            custom = bool(own) and own[-1].effective_from >= eff
            if custom:
                eff, val, note = own[-1].effective_from, float(own[-1].value or 0), own[-1].note or "Set by your company"
            out.append({"code": code, "label": CODE_LABELS[code], "value": val, "effective_from": eff,
                        "note": note, "custom": custom, "is_rate": code in RATE_CODES})
        return out


LOP_BASES = ("calendar", "fixed30", "working")


def lop_divisor(basis: str | None, working_days: float, calendar_days: float) -> float:
    """The number of days a month's pay is divided by to price one Loss of Pay day."""
    if basis == "working":
        return float(working_days) or float(calendar_days) or 1.0
    if basis == "fixed30":
        return 30.0
    return float(calendar_days) or 30.0


def company_flags(settings_row) -> dict:
    """The company's statutory profile with its defaults."""
    g = lambda n, d: getattr(settings_row, n, d) if settings_row is not None else d  # noqa: E731
    pf = g("pf_enabled", True)
    esi = g("esi_enabled", True)
    return {
        "pf_enabled": True if pf is None else bool(pf),
        "esi_enabled": True if esi is None else bool(esi),
        "pt_enabled": bool(g("pt_enabled", False)),
        "pt_state": g("pt_state", None),
        "pf_on_actual_basic": bool(g("pf_on_actual_basic", False)),
        "pf_wage_ceiling": float(g("pf_wage_ceiling", None)) if g("pf_wage_ceiling", None) else None,
        "payroll_review_required": bool(g("payroll_review_required", False)),
        "lop_day_basis": (g("lop_day_basis", "calendar") if g("lop_day_basis", "calendar") in LOP_BASES else "calendar"),
    }
