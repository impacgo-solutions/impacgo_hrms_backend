"""Trash + restore endpoints for the soft-deletable entities (see ../soft_delete.py).
GET /api/soft-delete/{entity}/deleted and POST /api/soft-delete/{entity}/{id}/restore,
each guarded by the same RBAC permission as the entity's own delete endpoint."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import crud, models
from ..database import get_db
from ..deps import (get_current_user, require_hr_documents, require_people_access, require_permission,
                    require_permission_or_action)
from ..soft_delete import _NOT_FILTERED


router = APIRouter(prefix="/api/soft-delete", tags=["soft-delete"])

_PAYROLL = require_permission_or_action("payroll_process", "payroll", "edit")


def _own_draft(m):
    return lambda user: m.employee_id == user.employee_id


def _label_of(row) -> str:
    for attr in ("name", "label", "item", "asset_tag", "request_no", "claim_no", "title", "file_name", "week_start"):
        v = getattr(row, attr, None)
        if v:
            return str(v)
    return str(row.id)


def _entities():
    from .attendance import require_attendance_admin
    from .leave import require_leave_admin

    org = require_permission("org_structure_config")
    rbac = require_permission("system_settings_rbac")
    benefits = require_permission("benefits_admin")
    recruit = require_permission("recruitment")
    # slug: (model, label, permission dependency, extra scope(user) -> clause | None)
    return {
        "branches": (models.Branch, "branch", org, None),
        "business-units": (models.BusinessUnit, "business_unit", org, None),
        "departments": (models.Department, "department", org, None),
        "bands": (models.Band, "band", org, None),
        "roles": (models.Role, "role", rbac, None),
        "shifts": (models.Shift, "shift", require_attendance_admin, None),
        "holidays": (models.Holiday, "holiday", require_attendance_admin, None),
        "leave-types": (models.LeaveType, "leave_type", require_leave_admin, None),
        "benefit-categories": (models.BenefitCategory, "benefit_category", benefits, None),
        "benefit-category-items": (models.BenefitCategoryItem, "benefit_category_item", benefits, None),
        "expense-claim-types": (models.ExpenseClaimType, "expense_claim_type",
                                require_permission("travel_expense_approval"), None),
        "salary-structures": (models.SalaryStructure, "salary_structure", _PAYROLL, None),
        "asset-inventory": (models.AssetInventoryItem, "asset_inventory_item",
                            require_permission("asset_management"), None),
        "document-templates": (models.PolicyDocument, "document_template", benefits, None),
        "payslip-templates": (models.PayslipHtmlTemplate, "payslip_html_template", _PAYROLL, None),
        "offer-letter-templates": (models.OfferLetterHtmlTemplate, "offer_letter_html_template", recruit, None),
        "intern-offer-letter-templates": (models.InternOfferLetterHtmlTemplate,
                                          "intern_offer_letter_template", recruit, None),
        "exit-letter-templates": (models.ExitLetterHtmlTemplate, "exit_letter_template", require_hr_documents, None),
        "email-templates": (models.EmailHtmlTemplate, "email_template", require_hr_documents, None),
        "agreement-templates": (models.AgreementTemplate, "agreement_template", require_hr_documents, None),
        "appointment-letter-templates": (models.AppointmentLetterTemplate,
                                         "appointment_letter_template", require_hr_documents, None),
        "custom-modules": (models.CustomModule, "custom_module", rbac, None),
        "custom-fields": (models.CustomFieldDef, "custom_field", rbac, None),
        "custom-module-records": (models.CustomModuleRecord, "custom_module_record", rbac, None),
        "employee-documents": (models.DocumentRecord, "employee_document", require_people_access("edit"), None),
        "salary-structure-assignments": (models.SalaryStructureAssignment, "salary_structure_assignment",
                                         _PAYROLL, None),
        "salary-structure-assignment-overrides": (models.SalaryStructureAssignmentOverride,
                                                  "salary_structure_assignment_override", _PAYROLL, None),
        "project-allocations": (models.ProjectAllocation, "project_allocation",
                                require_permission_or_action("projects_access", "projects", "assign"), None),
        # Work entries are the employee's own.
        "work-entries": (models.WorkEntry, "work_entry", get_current_user,
                         lambda user: models.WorkEntry.timesheet_id.in_(
                             select(models.Timesheet.id).where(models.Timesheet.employee_id == user.employee_id))),
        # Drafts are the employee's own.
        "travel-requests": (models.TravelRequestModel, "travel_request", get_current_user,
                            _own_draft(models.TravelRequestModel)),
        "expense-reports": (models.ExpenseClaim, "expense_report", get_current_user,
                            _own_draft(models.ExpenseClaim)),
        # Phase 4 (sweep). Timesheets are the employee's own.
        "timesheets": (models.Timesheet, "timesheet", get_current_user, _own_draft(models.Timesheet)),
        "form-options": (models.FormFieldOption, "form_option", require_permission("system_settings_rbac"), None),
        "asset-images": (models.AssetImage, "asset_image", require_permission("asset_management"), None),
    }


_EMP = lambda user: select(models.Employee.id).where(models.Employee.company_id == user.company_id)  # noqa: E731


def _scope(model, user, extra):
    if model in (models.DocumentRecord, models.SalaryStructureAssignment, models.ProjectAllocation):
        clauses = [model.employee_id.in_(_EMP(user))]
    elif model is models.SalaryStructureAssignmentOverride:
        clauses = [model.assignment_id.in_(select(models.SalaryStructureAssignment.id).where(
            models.SalaryStructureAssignment.employee_id.in_(_EMP(user))).execution_options(include_deleted=True))]
    elif model is models.WorkEntry:
        clauses = []
    elif model is models.BenefitCategoryItem:
        clauses = [models.BenefitCategoryItem.category_id.in_(
            select(models.BenefitCategory.id).where(models.BenefitCategory.company_id == user.company_id))]
    else:
        clauses = [model.company_id == user.company_id]
    if extra is not None:
        clauses.append(extra(user))
    return clauses


def _register(slug, model, audit_type, dep, extra):
    @router.get(f"/{slug}/deleted", name=f"list_deleted_{slug}")
    def list_deleted(db: Session = Depends(get_db), user: models.User = Depends(dep)):
        rows = db.scalars(
            select(model).where(*_scope(model, user, extra), model.deleted_at.is_not(None))
            .order_by(model.deleted_at.desc()).execution_options(include_deleted=True)
        ).all()
        return [
            {"id": r.id, "name": _label_of(r), "deleted_at": r.deleted_at,
             "deleted_by": r.deleted_by, "delete_reason": r.delete_reason}
            for r in rows
        ]

    @router.post(f"/{slug}/{{row_id}}/restore", name=f"restore_{slug}")
    def restore(row_id: uuid.UUID, db: Session = Depends(get_db), user: models.User = Depends(dep)):
        row = db.scalar(
            select(model).where(model.id == row_id, *_scope(model, user, extra), model.deleted_at.is_not(None))
            .with_for_update().execution_options(include_deleted=True)
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Deleted record not found")
        stamp = row.deleted_at
        row.deleted_at = row.deleted_by = row.delete_reason = None
        if model in _NOT_FILTERED and hasattr(row, "is_active"):
            row.is_active = True  # their delete also deactivated them
        if model is models.SalaryStructureAssignment:
            for ov in db.scalars(select(models.SalaryStructureAssignmentOverride).where(
                    models.SalaryStructureAssignmentOverride.assignment_id == row.id,
                    models.SalaryStructureAssignmentOverride.deleted_at == stamp).execution_options(include_deleted=True)):
                ov.deleted_at = ov.deleted_by = ov.delete_reason = None
        if model is models.CustomFieldDef:  # its dropdown options went with it (same stamp)
            for opt in db.scalars(select(models.FormFieldOption).where(
                    models.FormFieldOption.company_id == row.company_id,
                    models.FormFieldOption.field_key == f"custom.{row.id}",
                    models.FormFieldOption.deleted_at == stamp).execution_options(include_deleted=True)):
                opt.deleted_at = opt.deleted_by = opt.delete_reason = None
        if model is models.Department:
            for sub in db.scalars(select(models.SubDepartment).where(
                    models.SubDepartment.department_id == row.id,
                    models.SubDepartment.deleted_at == stamp).execution_options(include_deleted=True)):
                sub.deleted_at = sub.deleted_by = sub.delete_reason = None
                sub.is_active = True
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Can't restore: another record now uses the same code or name. Rename or delete it first.",
            ) from exc
        crud.create_audit_log(db, user.company_id, user.id, "restore", audit_type, row.id)
        db.commit()
        return {"id": row.id, "name": _label_of(row), "restored": True}


for _slug, (_m, _t, _dep, _extra) in _entities().items():
    _register(_slug, _m, _t, _dep, _extra)
