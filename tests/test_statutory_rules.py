import datetime
from app import statutory_rules as sr

D = datetime.date


def test_pf_ceiling_follows_dates():
    r = sr.Rules()
    assert r.value("PF_WAGE_CEILING", D(2026, 8, 31)) == 15000
    assert r.value("PF_WAGE_CEILING", D(2026, 9, 17)) == 25000


def test_pf_september_is_day_weighted():
    r = sr.Rules()
    pf = r.pf_employee(40000, D(2026, 9, 1), D(2026, 9, 30))
    assert round(pf, 2) == round(0.12 * (16 / 30 * 15000 + 14 / 30 * 25000), 2)
    assert round(r.pf_employee(40000, D(2026, 12, 1), D(2026, 12, 31)), 2) == 3000.0
    assert round(r.pf_employee(10000, D(2026, 12, 1), D(2026, 12, 31)), 2) == 1200.0


def test_pf_actual_basic_and_company_ceiling():
    r = sr.Rules()
    assert round(r.pf_employee(40000, D(2026, 12, 1), D(2026, 12, 31), on_actual_basic=True), 2) == 4800.0
    assert round(r.pf_employee(40000, D(2026, 12, 1), D(2026, 12, 31), company_ceiling=20000), 2) == 2400.0


def test_esi_ceiling_and_rounding():
    r = sr.Rules()
    assert r.esi_employee(15000, 15000, D(2026, 12, 31)) == 113.0  # 112.5 rounded up
    assert r.esi_employee(25000, 25000, D(2026, 12, 31)) == 0.0


def test_professional_tax_states():
    assert sr.professional_tax("Karnataka", 30000, 12) == 200
    assert sr.professional_tax("Karnataka", 30000, 2) == 300
    assert sr.professional_tax("Karnataka", 20000, 12) == 0
    assert sr.professional_tax("Maharashtra", 9000, 12) == 175
    assert sr.professional_tax("Maharashtra", 20000, 12, "Female") == 0
    assert sr.professional_tax("Telangana", 18000, 12) == 150
    assert sr.professional_tax("Tamil Nadu", 20000, 12) == 0
    assert sr.professional_tax("Tamil Nadu", 20000, 9) == 1250
    assert sr.professional_tax("Tamil Nadu", 4000, 3) == 135
    assert sr.professional_tax("Delhi", 90000, 12) == 0
    assert sr.professional_tax(None, 90000, 12) == 0
