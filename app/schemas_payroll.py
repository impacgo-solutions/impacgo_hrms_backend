"""Request / response schemas of the payroll redesign (pay-run workspace)
endpoints -- app/routers/payroll_workspace.py, logic in
app/payroll_workspace.py. Kept apart from schemas.py only for size; same
BaseModel (blank optional values are treated as not sent)."""

from __future__ import annotations

import datetime
import uuid

from pydantic import Field, model_validator

from .schemas import BaseModel, PayrollRunOut, SalaryStructureLineIn


# ── shared bits ───────────────────────────────────────────────────────────────

class EmployeeRef(BaseModel):
    id: uuid.UUID
    name: str
    code: str | None = None


class ActionLink(BaseModel):
    label: str
    route: str


class Reason(BaseModel):
    code: str
    label: str
    severity: str  # info | warning | critical


# ── readiness ────────────────────────────────────────────────────────────────

class ReadinessEmployee(BaseModel):
    id: uuid.UUID
    name: str
    code: str | None = None
    reason: str
    detail: str | None = None
    paid_days: float | None = None
    working_days: float | None = None


class ReadinessCheck(BaseModel):
    key: str
    level: str  # blocker | warning | info | ok
    title: str
    detail: str
    count: int = 0
    employees: list[ReadinessEmployee] = []
    employees_truncated: bool = False
    action: ActionLink | None = None


class ReadinessPeriod(BaseModel):
    year: int
    month: int
    label: str
    from_date: datetime.date
    to_date: datetime.date
    days_in_month: int
    working_days: int
    pay_day: datetime.date
    pay_day_source: str  # default_last_day (no pay-day setting exists yet)
    inputs_cutoff: datetime.date | None = None
    employees_in_scope: int
    salaried: int
    rate_paid: int


class ReadinessOut(BaseModel):
    period: ReadinessPeriod
    run: dict | None = None  # {id, status, run_no} when a run exists for the period
    checks: list[ReadinessCheck]
    blockers: int
    warnings: int
    can_start: bool


# ── generate ─────────────────────────────────────────────────────────────────

class SkippedEmployee(BaseModel):
    employee_id: uuid.UUID
    employee_name: str
    employee_code: str | None = None
    reason: str
    label: str
    detail: str


class PayrollGenerateResultV2Out(BaseModel):
    """Same keys as schemas.PayrollGenerateResultOut plus why anyone in scope
    got no payslip."""

    run: PayrollRunOut
    slips_generated: int
    flagged_slips: int = 0
    skipped_count: int = 0
    skipped: list[SkippedEmployee] = []
    approval_voided: bool = False


# ── run actions ──────────────────────────────────────────────────────────────

class RunSubmitIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)
    approver_user_id: uuid.UUID | None = None


class RunSendBackIn(BaseModel):
    comment: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _not_blank(self):
        if not self.comment.strip():
            raise ValueError("A comment is required when sending a run back.")
        return self


class RunPublishIn(BaseModel):
    confirm: bool = False


class HeldSalary(BaseModel):
    employee: EmployeeRef
    slip_id: uuid.UUID
    amount: float
    reason: str
    source: str


class PublishResultOut(BaseModel):
    run: PayrollRunOut
    period_label: str
    payslips_published: int
    visible_to_employees: bool
    net_total: float
    payable_total: float
    held: list[HeldSalary]
    auto_held: int
    loan_recoveries_applied: int


class ApproverOut(BaseModel):
    user_id: uuid.UUID
    name: str
    email: str | None = None


# ── summary / register / compare ─────────────────────────────────────────────

class BridgeItem(BaseModel):
    key: str  # previous_net | new_joiners | exits | revisions_arrears | one_time_pay | lop | other | current_net
    label: str
    amount: float
    count: int = 0
    employees: list[str] = []


class RunTotals(BaseModel):
    payslips: int
    gross: float
    deductions: float
    net: float
    employer_contributions: float
    employer_cost: float
    reimbursements: float


class RunSummaryOut(BaseModel):
    run: PayrollRunOut
    period_label: str
    counts: dict  # payslips, held, not_paid, flagged, new_joiners, exits, changed
    totals: RunTotals
    previous: dict | None = None  # {run_id, period_label, status, totals}
    change_pct: dict  # gross / deductions / net / employer_cost -> % (None without a previous run)
    change_amount: dict
    bridge: list[BridgeItem]
    held_net: float


class RegisterRow(BaseModel):
    employee: EmployeeRef
    department: str | None = None
    designation: str | None = None
    slip_id: uuid.UUID | None = None
    gross: float | None = None
    deductions: float | None = None
    prev_net: float | None = None
    net: float | None = None
    change_amount: float | None = None
    change_pct: float | None = None
    reasons: list[Reason]
    status: str  # ready | held | paid | excluded
    paid_days: float | None = None
    working_days: float | None = None
    lop_days: float | None = None
    days_in_month: int
    hold_reason: str | None = None


class RegisterOut(BaseModel):
    items: list[RegisterRow]
    next_cursor: str | None = None
    counts: dict  # all, attention, changed, new, held, excluded
    threshold_pct: float
    previous_run: dict | None = None


class CompareLine(BaseModel):
    component_id: uuid.UUID | None = None
    name: str
    code: str | None = None
    component_type: str
    previous: float | None = None
    current: float | None = None
    change: float


class CompareOut(BaseModel):
    slip_id: uuid.UUID
    employee: EmployeeRef
    period_label: str
    previous_slip_id: uuid.UUID | None = None
    previous_period_label: str | None = None
    lines: list[CompareLine]
    totals: dict  # {gross|deductions|net: {previous, current, change}}
    change_pct: float | None = None
    reasons: list[Reason]
    why: str


# ── activity / holds / statutory ─────────────────────────────────────────────

class ActivityEvent(BaseModel):
    id: uuid.UUID
    type: str
    label: str
    at: datetime.datetime
    actor_id: uuid.UUID | None = None
    actor_name: str | None = None
    note: str | None = None
    details: dict = {}


class SalaryHoldIn(BaseModel):
    reason: str = Field(min_length=1, max_length=300)


class SalaryReleaseIn(BaseModel):
    note: str | None = Field(default=None, max_length=300)


class SalaryHoldOut(BaseModel):
    id: uuid.UUID
    slip_id: uuid.UUID
    payroll_run_id: uuid.UUID
    employee: EmployeeRef
    reason: str
    source: str
    held_at: datetime.datetime
    held_by_name: str | None = None
    released_at: datetime.datetime | None = None
    released_by_name: str | None = None
    active: bool


class StatutoryItem(BaseModel):
    kind: str  # tds | pf | esi | pt
    label: str
    form: str
    due_date: datetime.date
    due_rule: str
    amount: float
    employee_share: float
    employer_share: float
    applicable: bool
    status: str  # filed | due | overdue | not_applicable
    filed_on: datetime.date | None = None
    reference: str | None = None
    filed_by_name: str | None = None


class StatutoryOut(BaseModel):
    run_id: uuid.UUID
    period_label: str
    items: list[StatutoryItem]
    notes: list[str]


class StatutorySettingsIn(BaseModel):
    pf_enabled: bool | None = None
    esi_enabled: bool | None = None
    pt_enabled: bool | None = None
    pt_state: str | None = Field(default=None, max_length=80)
    pf_on_actual_basic: bool | None = None
    # Send null to go back to the government ceiling.
    pf_wage_ceiling: float | None = Field(default=None, gt=0, le=10_000_000)
    payroll_review_required: bool | None = None
    # Loss of Pay: deduct pay (and PF / ESI) for approved unpaid leave.
    lop_deduction_enabled: bool | None = None
    lop_day_basis: str | None = Field(default=None, pattern="^(calendar|fixed30|working)$")


class StatutoryRuleIn(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    value: float
    effective_from: datetime.date
    note: str | None = Field(default=None, max_length=300)


class StatutoryFiledIn(BaseModel):
    filed: bool = True
    reference: str | None = Field(default=None, max_length=100)
    filed_on: datetime.date | None = None


# ── salary setup previews ────────────────────────────────────────────────────

class StructurePreviewIn(BaseModel):
    lines: list[SalaryStructureLineIn] = []
    # Preview a saved structure instead of (unsaved) lines.
    structure_id: uuid.UUID | None = None
    ctc_samples: list[float] = Field(default_factory=lambda: [600_000.0, 1_200_000.0, 2_400_000.0],
                                     min_length=1, max_length=10)
    regime: str = Field(default="new", pattern="^(new|old)$")

    @model_validator(mode="after")
    def _check(self):
        if not self.lines and self.structure_id is None:
            raise ValueError("Send the structure lines (or a structure_id) to preview.")
        for c in self.ctc_samples:
            if not (0 < c <= 1_000_000_000):
                raise ValueError("Each sample CTC must be greater than 0 and at most 100 crore.")
        return self


class PreviewCheck(BaseModel):
    key: str
    ok: bool
    level: str  # ok | info | warning | error
    message: str


class BreakupComponent(BaseModel):
    component_id: uuid.UUID | None = None
    name: str
    code: str | None = None
    component_type: str
    rule: str
    monthly: float
    yearly: float
    is_balance: bool = False
    is_statutory: bool = False


class Breakup(BaseModel):
    annual_ctc: float
    monthly_ctc: float
    components: list[BreakupComponent]
    gross_monthly: float
    gross_yearly: float
    variable_annual: float
    deductions: dict  # employee_pf, employee_esi, professional_tax, tds, other, total (monthly)
    tds_estimate_monthly: float
    tds_applied_in_payroll: bool
    regime: str
    take_home_monthly: float
    take_home_yearly: float
    employer_contributions: list[dict]  # {name, monthly, yearly}
    employer_contributions_monthly: float
    cost_to_company_monthly: float
    checks: list[PreviewCheck]


class StructurePreviewOut(BaseModel):
    samples: list[Breakup]
    ok: bool
    assumptions: list[str]


class AssignmentRowIn(BaseModel):
    employee_id: uuid.UUID
    structure_id: uuid.UUID | None = None  # None = the recommended structure
    annual_ctc: float | None = Field(default=None, gt=0, le=1_000_000_000)
    from_date: datetime.date | None = None  # None = today (company timezone)


class AssignmentBatchIn(BaseModel):
    rows: list[AssignmentRowIn] = Field(min_length=1, max_length=500)


class ArrearsMonth(BaseModel):
    run_id: uuid.UUID
    period_label: str
    amount: float


class AssignmentRowOut(BaseModel):
    index: int
    employee_id: uuid.UUID
    employee: EmployeeRef | None = None
    department: str | None = None
    designation: str | None = None
    employment_type: str | None = None
    date_of_joining: datetime.date | None = None
    structure_id: uuid.UUID | None = None
    structure_name: str | None = None
    recommended_structure_id: uuid.UUID | None = None
    recommended_structure_name: str | None = None
    annual_ctc: float | None = None
    from_date: datetime.date | None = None
    status: str  # ready | error | not_needed | saved | skipped
    message: str | None = None
    warnings: list[str] = []
    gross_monthly: float | None = None
    take_home_monthly: float | None = None
    breakup: Breakup | None = None
    first_month: dict | None = None  # {period_label, paid_days, working_days}
    arrears: list[ArrearsMonth] = []
    arrears_total: float = 0
    current: dict | None = None  # {structure_name, annual_ctc, from_date} -- a revision
    assignment_id: uuid.UUID | None = None


class AssignmentBatchOut(BaseModel):
    rows: list[AssignmentRowOut]
    ready: int
    errors: int
    not_needed: int
    saved: int = 0


# ── employee self-service ───────────────────────────────────────────────────

class MyPayOut(BaseModel):
    employee: EmployeeRef
    fy: dict  # {start_year, label, from_date, to_date}
    financial_years: list[dict]
    latest: dict | None = None
    ctc: dict | None = None
    ytd: dict
    payslips: list[dict]
    todos: list[dict]
    empty_state: dict | None = None
    pending_run: dict | None = None


# ── payslip templates ───────────────────────────────────────────────────────

class PayslipPreviewOptions(BaseModel):
    show_logo: bool = True
    show_paid_days: bool = True
    show_ytd: bool = True
    show_employer_contributions: bool = True
    show_leave_balance: bool = False
    pan_password: bool = False


class PayslipTemplatePreviewV2In(BaseModel):
    employee_id: uuid.UUID
    slip_id: uuid.UUID | None = None
    template_id: uuid.UUID | None = None
    layout_key: str | None = Field(default=None, max_length=40)
    html_body: str | None = None
    css_styles: str | None = None
    options: PayslipPreviewOptions = Field(default_factory=PayslipPreviewOptions)


class FormVCheck(BaseModel):
    ok: bool
    missing: list[dict]  # {key, label}
    data_warnings: list[str]
    message: str


class PayslipTemplatePreviewV2Out(BaseModel):
    rendered_html: str
    source: dict  # {kind: html|template|layout|active|default, template_id, layout_key}
    data_source: str  # payslip | structure | ctc | none
    form_v: FormVCheck
    pdf_password: dict  # {enabled, hint}
