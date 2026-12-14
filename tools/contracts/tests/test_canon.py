"""mqc canon validation & compiler regression tests."""
from __future__ import annotations

import yaml

import mqc.cli as cli


def _run_check(root, monkeypatch, capsys):
    monkeypatch.setattr(cli, "find_root", lambda start=None: root)
    code = cli.main(["check"])
    return code, capsys.readouterr()


def test_canon_re2_gate_rejects_python_lookbehind(sandbox, monkeypatch, capsys):
    path = sandbox / "contracts/canon/orgs.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["patterns"]["glued_clause_pattern"] = r"(?<=项目)编号[:：].*$"
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, out = _run_check(sandbox, monkeypatch, capsys)
    assert code == 1 and "C1 " in out.err


def test_canon_taxonomy_contradiction_gate_rejects_yaopin_under_medical_equipment(sandbox, monkeypatch, capsys):
    path = sandbox / "contracts/canon/taxonomy.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    med = next(s for s in doc["subject_categories"] if s["code"] == "medical_equipment")
    med["query_aliases"].append("药品")
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, out = _run_check(sandbox, monkeypatch, capsys)
    assert code == 1 and "C3 " in out.err


def test_canon_brand_collision_gate_rejects_region_or_duplicate_alias(sandbox, monkeypatch, capsys):
    path = sandbox / "contracts/canon/brands.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["tier_a_brands"][0]["aliases"].append("合肥")
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, out = _run_check(sandbox, monkeypatch, capsys)
    assert code == 1 and "C2 " in out.err

    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["tier_a_brands"][1]["aliases"].append("华为云")
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, out = _run_check(sandbox, monkeypatch, capsys)
    assert code == 1 and "C2 " in out.err


def test_canon_complexity_caps_c6_rejects_excessive_keywords(sandbox, monkeypatch, capsys):
    path = sandbox / "contracts/canon/taxonomy.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    disq = doc.setdefault("disqualification_rules", {})
    hard = list(disq.get("hard_cues") or [])
    hard.extend([f"synthetic_cap_cue_{i}" for i in range(601)])
    disq["hard_cues"] = hard
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    code, out = _run_check(sandbox, monkeypatch, capsys)
    assert code == 1 and "C6 " in out.err
