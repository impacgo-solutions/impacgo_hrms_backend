# Soft-delete sweep (phase 4)

Rule: a deletion a user performs on a business record is a soft delete (`deleted_at`, `deleted_by`, `delete_reason`,
hidden from reads, trash + restore, audit, partial unique indexes). Line numbers are app/ paths from the grep before
this sweep (edited files shifted a few lines). Phases 1-3 already converted the entities listed under "Already soft".

## Converted in this sweep

| Site | Entity | Before | After |
|---|---|---|---|
| routers/work.py `DELETE /timesheets/{id}` | pm_timesheets | `db.delete(timesheet)` | `mark_deleted` + `?reason=`; audit `soft_delete`; trash `GET /api/soft-delete/timesheets/deleted`, restore `POST .../timesheets/{id}/restore` (own timesheets only; 409 if the week got a new timesheet). Model is in `HISTORY_MODELS`, so soft-deleted work entries still resolve their timesheet. The "has work entries" check already counts deleted entries. |
| routers/form_config.py `DELETE /options/{id}` (admin-added option) | hcm_form_field_options | `db.delete(row)` | `mark_deleted` + `?reason=`; audit `soft_delete`; trash `/api/soft-delete/form-options/deleted` + restore (409 on unique clash). Built-in options keep the existing "hide" (`is_active=false`, audit now `update`). |
| routers/form_config.py `DELETE /custom-fields/{id}` (db.delete of its options) | hcm_form_field_options | options hard deleted, restore brought the field back WITHOUT options | options soft deleted with the SAME stamp (`soft_delete.mark_children_deleted`); `restore` of `custom-fields` restores the options with that stamp -> complete restore |
| recruitment_workflow.py:285 (Recruitment Settings "Candidate sources" save removes an admin-added option) | hcm_form_field_options | `ctx.db.delete(r)` | `mark_deleted(..., "removed from the source list")` |
| routers/assets.py:196 `DELETE /asset-inventory/{id}/images/{image_id}` | hcm_asset_images | `db.delete(img)` + `delete_uploaded_file` | `mark_deleted` + `?reason=`; stored file NOT removed; audit `soft_delete`; trash `/api/soft-delete/asset-images/deleted` + restore. Image rows stay untouched when the asset itself is soft deleted, so the asset restores complete. |
| routers/worktrack.py:1185 (table `activities`, op delete, admin only) | pm_wt_activities (raw SQL table) | `delete from pm_wt_activities` | `update ... set deleted_at, deleted_by, delete_reason`; `_activity_rows` filters `deleted_at is null`. Columns added to the `CREATE TABLE` in `WT_DDL` and to the migration. No trash/restore endpoint: it is a feed log, data is kept for a DB-level restore. |

Plumbing: `models.py` (3 models got `SoftDeleteMixin`), `soft_delete.py` (`SOFT_DELETE_TABLES`, `_ALL_FILTERED`,
`HISTORY_MODELS`, new `mark_children_deleted`), `routers/soft_delete.py` (3 new entities, custom-field child restore,
`_label_of` knows `file_name` / `week_start`), `db/2026_11_30_soft_delete.sql` (4 tables added to `full_tables`).

## Already soft (earlier phases, verified, not touched)

Branches / business units / departments (+sub-departments), bands, roles, shifts, holidays, leave types, benefit
categories + items, expense claim types, salary structures, assignments + overrides, asset items, policy documents,
payslip / offer / intern-offer / exit-letter / email / agreement / appointment templates, custom fields / modules /
module records, employee documents, attachments (project / travel / expense), project allocations, work entries,
travel requests, expense reports, learning documents + folders, job openings / candidates / applications, users.

## Left hard on purpose

| Site | What | Why |
|---|---|---|
| attendance_rules.py:196,270,367 | auto-generated absence rows | derived data, recomputed by the rules engine |
| cleanup_extra_projects.py:162,203,200; import_worktrack_entries.py:206,209,279; sync_projects_from_excel.py:227,249; upsert/renumber scripts | CLI data fixes / imports | one-off maintenance scripts, not a user delete path (operator runs them; import_worktrack_entries removes rows it just imported itself) |
| crud.py:467 | hierarchy role binding unset | config link, replaced on save |
| crud.py:656 `remove_user_role`, 2672 | user-role join row | join table; audited; token version bumped. Soft-deleted users keep their roles (user row is soft) |
| crud.py:928 | denied-permission rows replaced on save | permission config rows |
| crud.py:3628 | department HR representatives replaced on save | join / config |
| crud.py:6132 | attendance sessions rebuilt from the record | derived child lines |
| crud.py:8397, 8405, routers/notifications.py | user dismisses own notifications | transient inbox items |
| crud.py:16943, routers/super_admin.py:413 | platform notifications | transient |
| crud.py:8690 | salary structure lines replaced on save | child lines; parent soft delete keeps them, so restore is complete |
| crud.py:12238 | benefit plan assignments replaced on save | join rows |
| crud.py:15709, 15720, 15767, 15805 | education / experience / skills / certifications replaced on profile save | child lines replaced on save |
| routers/employees.py:984 | future shift assignment dropped when the shift is cleared in the same edit | not-yet-started schedule row, replaced on save |
| routers/employee_permissions.py:204, 275, 308 (`DELETE /{employee_id}`) | per-employee permission overrides ("reset") | access config; before/after is in the audit entry |
| routers/module_access.py:258, 294 | access grants | config link; audited with employee and resource |
| routers/custom_modules.py:171 | module field definitions replaced on save | child config; module soft delete keeps them |
| form_config.py:410 (CustomFieldValue replaced on save) | saved custom values | replaced on save; kept when the parent record is soft deleted |
| payroll_period.py:848-878 | loan recoveries / arrears / slip lines / duplicate and stale DRAFT slips on regenerate | derived data of an unprocessed run, rebuilt by the generator |
| tasks.py:369 | task assignees replaced on save | join rows |
| routers/recruitment_workflow.py:578 | interviewer removal | already soft in the engine (`removed_at`, `removed_by`); no row delete |
| finance_link.py:974 `DELETE /settings` | Finance link settings (encrypted API key) | credential: a disconnect must destroy the secret; audited |
| tenant_email/admin.py:207, routers/email_settings.py:91,160 | tenant mail settings (credentials) | credentials / config: removal must destroy the secret |
| routers/employees.py:1588, appointment_letters.py:298, exit_letters.py:345, organization.py:342 | clear a single field (profile photo, template seal / signature, company logo) and delete the old file | field clear, not a row delete; the previous file is removed by the existing replace-on-save behaviour. Risk: not recoverable (see below) |
| routers/super_admin.py:248 | delete tenant | already refuses (400) - block / unblock is used |
| storage.py:91,144 | file helpers | only called for the field clears above and for failed-upload clean-up |
| generate_rbac_template_actions_sql.py:81 | prints SQL for the RBAC template | generator script output |
| routers/notifications.py:97 | clear read notifications | transient |

No `session.query().delete()`, TRUNCATE or other `DELETE FROM` against business tables exists in the backend.

## Migration the parent must apply

`python db/run_hrms_migration.py db/2026_11_30_soft_delete.sql` (idempotent; the existing file now also covers
`pm_timesheets`, `hcm_form_field_options`, `hcm_asset_images`, `pm_wt_activities`). Per table it only takes an
ALTER / CREATE INDEX lock when a column or index is missing, adds the 3 columns, the partial index on `deleted_at`
and turns every non-primary unique constraint / index into a partial one (`WHERE deleted_at IS NULL`). New tenants:
`soft_delete.apply_to_schema` / `make_uniques_partial` already iterate `SOFT_DELETE_TABLES`. Must be applied BEFORE
deploying this code (every ORM select on the 3 models now names `deleted_at`; `_activity_rows` names it too). Tenants
where `pm_wt_activities` was never created get the columns from `WT_DDL` on first use.

## Tests

`tests/test_soft_delete_sweep.py` (run: `python -m unittest tests.test_soft_delete_sweep -v`, against the test DB after
the migration): form option delete / trash / reuse / restore, custom field delete keeps and restores its options,
timesheet delete / trash / restore, asset image soft delete keeps the file and restores. Not run (no DB allowed);
all changed `.py` files pass `py_compile`.

## Risks

- Unique constraint on `hcm_form_field_options` / `pm_timesheets` becomes partial only through the migration; if a tenant
  has an unusual non-constraint index, the generic loop handles plain unique indexes too.
- Existing UI callers of `DELETE /options/{id}` get the same `{"deleted": true}` body.
- Single-field image clears (photo / seal / signature / logo) remain irreversible; converting them needs a separate
  history table and is out of the "row delete" scope.
- `pm_wt_activities` delete takes the optional reason from `values.reason` of the generic query API.
