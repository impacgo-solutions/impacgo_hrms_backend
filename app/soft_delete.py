"""Soft delete for HRMS master data and draft records.

REQUIRES db/2026_11_30_soft_delete.sql to be applied first (adds deleted_at /
deleted_by / delete_reason to every table listed in `ENTITIES` below, in each
HRMS tenant schema). New tenants: provision_tenant._clone_template_schema
applies the same columns right after cloning (apply_to_schema), so the shared
`_template` schema is left untouched.

Convention (same in every ERP app): a row is live while deleted_at IS NULL.
DELETE endpoints call `mark_deleted` (UPDATE of the three columns, only when
deleted_at IS NULL); GET /api/soft-delete/{entity}/deleted lists the trash and
POST /api/soft-delete/{entity}/{id}/restore (routers/soft_delete.py) brings a row back (409 when its
code/name is meanwhile taken -- the partial unique index rejects it).

Reads: one `do_orm_execute` hook adds `deleted_at IS NULL` (with_loader_criteria)
to every ORM SELECT on a FILTERED model -- queries, counts, joins, subqueries,
dropdowns -- so no call site needs editing. Opt out for trash / restore /
historical reads with `.execution_options(include_deleted=True)`.
  * Relationship LOADS (lazy / selectin) of HISTORY_MODELS (things other rows
    keep pointing at after deletion) are not filtered, so an old record still
    shows the name of its (since deleted) shift / band / leave type.
  * Branch / BusinessUnit / Department / SubDepartment are not filtered
    centrally: they already drop out of every list through their existing
    is_active flag (the delete sets it too) and must stay resolvable for
    former employees and closed projects.
  * Raw text() SQL is not touched by the hook: none of the in-scope tables is
    read through text() in this codebase (only to_regclass probes).
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import event, text
from sqlalchemy.orm import Session, with_loader_criteria

from . import models

# Tables (and their models) that carry the soft-delete columns. Used by the
# migration docs and by apply_to_schema() for new tenants.
SOFT_DELETE_TABLES = [
    "core_branches", "core_business_units", "core_departments", "core_sub_departments",
    "core_bands", "core_roles", "core_custom_modules",
    "hcm_shifts", "hcm_holidays", "hcm_leave_types",
    "hcm_benefit_categories", "hcm_benefit_category_items", "hcm_expense_claim_types",
    "hcm_salary_structures", "hcm_asset_inventory", "hcm_policy_documents",
    "hcm_payslip_html_templates", "hcm_offer_letter_html_templates",
    "hcm_intern_offer_letter_html_templates", "hcm_exit_letter_html_templates",
    "hcm_email_templates", "hcm_agreement_templates", "hcm_appointment_letter_templates",
    "hcm_custom_fields", "hcm_travel_requests", "hcm_expense_claims",
    # phase 2: business records that used to be hard deleted
    "hcm_document_records", "hcm_salary_structure_assignments", "hcm_salary_structure_assignment_overrides",
    "pm_resource_allocations", "pm_time_entries", "core_custom_module_records", "core_attachments",
    # phase 4 (sweep): timesheets, admin-added dropdown options, asset images / documents
    "pm_timesheets", "hcm_form_field_options", "hcm_asset_images",
    "pm_wt_activities",  # WorkTrack activity feed (raw SQL table, no ORM model)
]
# Tables that already had deleted_at: only deleted_by / delete_reason are added.
EXTRA_ONLY_TABLES = ["hcm_job_openings", "hcm_candidates", "hcm_job_applications"]
# Learning documents / folders keep their legacy is_deleted / deleted_at / deleted_by_user_id; only delete_reason is added.
LEARNING_TABLES = ["hcm_learning_documents", "hcm_learning_folders"]

_NOT_FILTERED = (models.Branch, models.BusinessUnit, models.Department, models.SubDepartment)
HISTORY_MODELS = (
    models.Band, models.Shift, models.LeaveType, models.SalaryStructure,
    models.AssetInventoryItem, models.ExpenseClaimType,
    # Users (phase 3): a soft-deleted user's name keeps showing on old records (relationship loads unfiltered).
    models.User,
    # Phase 4: a soft-deleted timesheet stays resolvable from the (soft-deleted) work entries pointing at it.
    models.Timesheet,
)
_ALL_FILTERED = tuple(
    m for m in (
        models.Band, models.Role, models.CustomModule, models.Shift, models.Holiday, models.LeaveType,
        models.BenefitCategory, models.BenefitCategoryItem, models.ExpenseClaimType, models.SalaryStructure,
        models.AssetInventoryItem, models.PolicyDocument, models.PayslipHtmlTemplate,
        models.OfferLetterHtmlTemplate, models.InternOfferLetterHtmlTemplate, models.ExitLetterHtmlTemplate,
        models.EmailHtmlTemplate, models.AgreementTemplate, models.AppointmentLetterTemplate,
        models.CustomFieldDef, models.TravelRequestModel, models.ExpenseClaim,
        models.DocumentRecord, models.SalaryStructureAssignment, models.SalaryStructureAssignmentOverride,
        models.ProjectAllocation, models.WorkEntry, models.CustomModuleRecord, models.Attachment,
        # Phase 3 soft delete of USERS (core_users, public.admin_users, public.users): every ORM SELECT hides
        # deleted logins; user_soft_delete.py / restore read them with include_deleted=True.
        models.User, models.AdminUser, models.PublicUser,
        # Phase 4 (sweep)
        models.Timesheet, models.FormFieldOption, models.AssetImage,
    )
)


def _criteria(models_):
    return [
        with_loader_criteria(m, lambda cls: cls.deleted_at.is_(None), include_aliases=True)
        for m in models_
    ]


_CRIT_ALL = _criteria(_ALL_FILTERED)
_CRIT_RELATIONSHIP = _criteria([m for m in _ALL_FILTERED if m not in HISTORY_MODELS])


@event.listens_for(Session, "do_orm_execute")
def _exclude_soft_deleted(state):
    if not state.is_select or state.is_column_load or state.execution_options.get("include_deleted"):
        return
    state.statement = state.statement.options(
        *(_CRIT_RELATIONSHIP if state.is_relationship_load else _CRIT_ALL)
    )


def mark_deleted(db: Session, obj, reason: str | None = None, user_id: uuid.UUID | None = None) -> bool:
    """UPDATE deleted_at / deleted_by / delete_reason, only while the row is live."""
    if getattr(obj, "deleted_at", None) is not None:
        return False
    obj.deleted_at = datetime.datetime.now(datetime.timezone.utc)
    obj.deleted_by = user_id or db.info.get("current_user_id")
    obj.delete_reason = (reason or "").strip()[:500] or None
    db.flush()
    return True


def mark_children_deleted(db: Session, children, parent) -> int:
    """Soft-deletes live child rows together with `parent`, with the SAME deleted_at stamp, so restoring the
    parent can bring back exactly the children that went with it (not ones deleted earlier on their own)."""
    n = 0
    for child in children:
        if getattr(child, "deleted_at", None) is None:
            child.deleted_at = parent.deleted_at
            child.deleted_by = parent.deleted_by
            child.delete_reason = parent.delete_reason
            n += 1
    if n:
        db.flush()
    return n


def apply_to_schema(conn, schema: str) -> None:
    """Adds the soft-delete columns / indexes to one (new) tenant schema.
    Mirrors db/2026_11_30_soft_delete.sql for the column part; used by
    provision_tenant right after the schema is cloned from `_template`."""
    for table in LEARNING_TABLES:
        if conn.execute(text("SELECT to_regclass(:n)"), {"n": f'"{schema}"."{table}"'}).scalar() is not None:
            conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS delete_reason text NULL'))
    for table in SOFT_DELETE_TABLES + EXTRA_ONLY_TABLES:
        exists = conn.execute(text("SELECT to_regclass(:n)"), {"n": f'"{schema}"."{table}"'}).scalar()
        if exists is None:
            continue
        t = f'"{schema}"."{table}"'
        if table not in EXTRA_ONLY_TABLES:
            conn.execute(text(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS deleted_at timestamptz NULL"))
        conn.execute(text(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS deleted_by uuid NULL"))
        conn.execute(text(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS delete_reason text NULL"))
        conn.execute(text(
            f'CREATE INDEX IF NOT EXISTS "ix_{table}_deleted_at" ON {t} (deleted_at) WHERE deleted_at IS NOT NULL'))


def make_uniques_partial(conn, schema: str) -> None:
    """Python twin of the unique-index part of db/2026_11_30_soft_delete.sql for
    one schema: every non-primary unique index / constraint of an in-scope table
    gets "AND deleted_at IS NULL". Run by provision_tenant AFTER its
    template-shape verification (which compares against the untouched _template)."""
    for table in SOFT_DELETE_TABLES:
        regclass = conn.execute(text("SELECT to_regclass(:n)"), {"n": f'"{schema}"."{table}"'}).scalar()
        if regclass is None:
            continue
        for name, definition in conn.execute(text("""
            SELECT k.conname, pg_get_constraintdef(k.oid) FROM pg_constraint k
             WHERE k.conrelid = CAST(:r AS regclass) AND k.contype = 'u'
               AND NOT EXISTS (SELECT 1 FROM pg_constraint f WHERE f.contype = 'f' AND f.conindid = k.conindid)
        """), {"r": f'"{schema}"."{table}"'}).all():
            conn.execute(text(f'ALTER TABLE "{schema}"."{table}" DROP CONSTRAINT "{name}"'))
            cols = definition.removeprefix("UNIQUE ").removeprefix("NULLS NOT DISTINCT ")
            conn.execute(text(f'CREATE UNIQUE INDEX "{name}" ON "{schema}"."{table}" {cols} WHERE deleted_at IS NULL'))
        for name, definition in conn.execute(text("""
            SELECT ix.indexname, ix.indexdef FROM pg_indexes ix
              JOIN pg_class c ON c.relname = ix.indexname
               AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = :s)
              JOIN pg_index i ON i.indexrelid = c.oid
             WHERE ix.schemaname = :s AND ix.tablename = :t AND i.indisunique AND NOT i.indisprimary
               AND ix.indexdef NOT ILIKE '%deleted_at%'
               AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = c.oid)
        """), {"s": schema, "t": table}).all():
            conn.execute(text(f'DROP INDEX "{schema}"."{name}"'))
            tail = " AND (deleted_at IS NULL)" if " WHERE " in definition else " WHERE (deleted_at IS NULL)"
            conn.execute(text(definition.replace(":", r"\:") + tail))
