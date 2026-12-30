"""Unit tests for per-class placement threshold derivation and persistence."""

from __future__ import annotations

import json

import pytest

from kcaa.eval.placement_thresholds import (
    DEFAULT_METRIC_SPECS,
    FORBIDDEN_FIXTURE_PATH,
    ForbiddenCalibrationReferenceError,
    NonReproducibleRecordError,
    ThresholdAdoptionError,
    derive_metric_threshold,
    derive_thresholds,
    evaluate_adoption,
    persist_threshold_set,
)
from kcaa.eval.placement_truth import build_corpus_version
from kcaa.utils.version_manager import list_project_versions, restore_project_version


def _cv() -> dict:
    return {"snapshot": {"testset_sha256": "t", "manifest_sha256": "m"}, "boards": []}


def _author_record(
    class_label: str,
    family: str,
    board_file: str,
    *,
    peak_density: float | None = 0.5,
    decap_proximity_mm: float | None = 1.0,
    hpwl_weighted_mm: float | None = 100.0,
    drc_error: int | None = 0,
    drc_warning: int | None = 0,
    unrouted_nets: int | None = 0,
    unconnected_count: int | None = 0,
    fully_routed: bool | None = True,
    via_count: int | None = 10,
    length_mm: float | None = 100.0,
    copper_length_mm: float | None = 110.0,
    skew_mm: float | None = None,
    uncoupled_mm: float | None = None,
    tier: str = "routed-reference",
    board_state: str = "author",
    stopped_reason: str = "converged",
    placement_stopped_reason: str | None = None,
    commit: str = "a" * 40,
    sha256: str = "b" * 64,
    kcaa_commit: str = "d" * 40,
    legacy_zone_fill_warning: bool = False,
    corpus_snapshot: dict | None = None,
) -> dict:
    placement_placed_reason = (
        placement_stopped_reason if placement_stopped_reason is not None else stopped_reason
    )
    return {
        "schema_version": "b2-ground-truth-v1",
        "corpus_identity": {
            "board_file": f"boards-current/{board_file}"
            if not board_file.startswith("boards")
            else board_file,
            "class": class_label,
            "family": family,
            "tier": tier,
            "sha256": sha256,
            "source_sha256": "c" * 64,
            "repository": "owner/repo",
            "commit": commit,
            "licence": "MIT",
            "conversion_status": "upgraded",
            "legacy_zone_fill_warning": legacy_zone_fill_warning,
        },
        "run_identity": {
            "kcaa_commit": kcaa_commit,
            "python": "3.10.20",
            "kicad_cli": "10.0.6",
            "pipeline_version": "b2-placement-truth-v1",
            "board_state": board_state,
        },
        "placement": {
            "callable": "plan_placement(refine=True)",
            "config": {},
            "positions_hash": "h",
            "rotations_hash": "r",
            "objective_before": None,
            "objective_after": None,
            "stopped_reason": placement_placed_reason,
        },
        "panel": {
            "callable": "score_placement(include_indicators=True)",
            "applicability": board_state,
            "score_placement": {
                "hpwl_mm": hpwl_weighted_mm,
                "hpwl_weighted_mm": hpwl_weighted_mm,
                "congestion": {"peak_density": peak_density},
                "decap_proximity_mm": decap_proximity_mm,
                "indicators": {},
            },
        },
        "legality": {
            "gate_passed": True,
            "violation_count": 0,
            "violations": [],
            "edge_clearance_mm": 0.5,
            "outline_mode": "polygon",
        },
        "drc": {
            "pre_route": None,
            "post_route": {
                "success": True,
                "error_count": drc_error,
                "warning_count": drc_warning,
                "exclusion_count": 0,
                "violations": [],
                "refill_applied": True,
                "board_written": False,
                "kicad_version": "10.0.6",
            },
        },
        "routing": {
            "options": {},
            "total_overflow": 0.0,
            "subnets_total": 1,
            "subnets_done": 1,
            "per_subnet": [],
            "ratsnest": {
                "unconnected_count": unconnected_count,
                "fully_routed": fully_routed,
            },
        },
        "copper": {
            "totals": {
                "length_mm": length_mm,
                "copper_length_mm": copper_length_mm,
                "delay_ps": 0.0,
                "routed_nets": 1,
                "unrouted_nets": unrouted_nets,
            },
            "per_net": [],
            "track_length_mm": length_mm,
            "arc_length_mm": 0.0,
            "via_length_mm": 0.0,
            "via_count": via_count,
            "zones": {
                "count": 1,
                "copper_pour_count": 1,
                "keepout_count": 0,
                "per_zone": [],
            },
            "board_info": {"segment_count": 1, "via_count": via_count},
            "pairs": {
                "applicability": "no_pairs"
                if skew_mm is None and uncoupled_mm is None
                else "measured",
                "skew_mm": skew_mm,
                "uncoupled_mm": uncoupled_mm,
            },
            "copper_area_mm2": None,
        },
        "preparation": {
            "author_copper_removed": board_state == "auto-placed",
            "removed": {"segments": 0, "arcs": 0, "vias": 0, "zones": 0},
            "method": "test",
        },
        "gaps": [],
        "stopped_reason": stopped_reason,
        "reproducible": stopped_reason != "time_limit",
        **({"corpus_snapshot": corpus_snapshot} if corpus_snapshot is not None else {}),
    }


def test_family_collapse_counts_once_but_one_value_per_reference_board():
    records = [
        _author_record("A", "fam-1", "fam-1-rev-a.kicad_pcb", peak_density=2.0),
        _author_record("A", "fam-1", "fam-1-rev-b.kicad_pcb", peak_density=5.0),
        _author_record("A", "fam-2", "fam-2.kicad_pcb", peak_density=4.0),
    ]
    payload = derive_thresholds(
        records,
        margin_fraction=0.2,
        margin_floor=0.1,
        corpus_version={"snapshot": {"testset_sha256": "t"}, "boards": []},
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["reference_n"] == {"families": 2, "boards": 3}
    assert cls["reference_families"] == ["fam-1", "fam-2"]
    assert len(cls["reference_boards"]) == 3
    assert cls["provisional"] is True
    peak = cls["metrics"]["peak_density"]
    assert peak["statistic_value"] == 5.0
    assert peak["n_measured"] == 3
    assert peak["threshold"] == pytest.approx(5.0 + max(0.1, 0.2 * 5.0))


def test_lower_is_better_max_plus_margin_and_zero_and_unavailable():
    positive = derive_metric_threshold(
        [2.0, 5.0],
        direction="lower_is_better",
        margin_fraction=0.2,
        margin_floor=0.1,
    )
    assert positive["status"] == "derived"
    assert positive["statistic"] == "max"
    assert positive["threshold"] == pytest.approx(6.0)

    zero = derive_metric_threshold(
        [0.0, 0.0],
        direction="lower_is_better",
        margin_fraction=0.2,
        margin_floor=0.3,
    )
    assert zero["status"] == "derived"
    assert zero["threshold"] == pytest.approx(0.3)
    assert zero["reason"] == "max_ref_zero_uses_margin_floor"

    empty = derive_metric_threshold(
        [None, None],
        direction="lower_is_better",
        margin_fraction=0.2,
        margin_floor=0.3,
    )
    assert empty["status"] == "unavailable"
    assert empty["threshold"] is None
    assert empty["reason"] == "no_measured_values"
    assert empty["n_null"] == 2


def test_higher_is_better_positive_and_non_discriminative():
    derived = derive_metric_threshold(
        [10.0, 20.0],
        direction="higher_is_better",
        margin_fraction=0.1,
        margin_floor=0.5,
    )
    assert derived["status"] == "derived"
    assert derived["statistic"] == "min"
    assert derived["threshold"] == pytest.approx(9.0)

    zero_min = derive_metric_threshold(
        [0.0, 20.0],
        direction="higher_is_better",
        margin_fraction=0.1,
        margin_floor=0.5,
    )
    assert zero_min["status"] == "non_discriminative"
    assert zero_min["threshold"] is None
    assert zero_min["reason"] == "min_ref_not_positive"

    negative_min = derive_metric_threshold(
        [-5.0, 20.0],
        direction="higher_is_better",
        margin_fraction=0.1,
        margin_floor=0.5,
    )
    assert negative_min["status"] == "non_discriminative"
    assert negative_min["threshold"] is None


def test_small_sample_provisional_flag_uses_family_count():
    records = [
        _author_record("A", f"a-{i}", f"a-{i}.kicad_pcb", peak_density=0.5) for i in range(3)
    ]
    records += [
        _author_record("D", f"d-{i}", f"d-{i}.kicad_pcb", peak_density=0.5) for i in range(6)
    ]
    payload = derive_thresholds(
        records,
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    assert payload["derivation_report"]["classes"]["A"]["provisional"] is True
    assert payload["derivation_report"]["classes"]["D"]["provisional"] is False


def test_null_values_are_recorded_not_coerced_to_zero():
    records = [
        _author_record("A", "f1", "b1.kicad_pcb", decap_proximity_mm=None),
        _author_record("A", "f2", "b2.kicad_pcb", decap_proximity_mm=2.0),
    ]
    payload = derive_thresholds(
        records,
        margin_fraction=0.1,
        margin_floor=0.5,
        corpus_version=_cv(),
    )
    decap = payload["derivation_report"]["classes"]["A"]["metrics"]["decap_proximity_mm"]
    assert decap["n_measured"] == 1
    assert decap["n_null"] == 1
    assert decap["applicability"] == "partial"
    assert decap["threshold"] == pytest.approx(2.0 + max(0.5, 0.2))

    all_null = derive_thresholds(
        [_author_record("A", "f1", "b1.kicad_pcb", decap_proximity_mm=None)],
        margin_fraction=0.1,
        margin_floor=0.5,
        corpus_version=_cv(),
    )
    null_metric = all_null["derivation_report"]["classes"]["A"]["metrics"]["decap_proximity_mm"]
    assert null_metric["threshold"] is None
    assert null_metric["status"] == "unavailable"
    assert null_metric["reason"] == "no_measured_values"


def test_board_mozc_dial_fixture_refused_but_real_corpus_board_accepted():
    fixture_record = _author_record(
        "A",
        "mozc-dial",
        "tests/unit/placement/fixtures/board_mozc_dial.kicad_pcb",
    )
    with pytest.raises(ForbiddenCalibrationReferenceError):
        derive_thresholds(
            [fixture_record],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version=_cv(),
        )

    basename_record = _author_record("A", "mozc-dial", "board_mozc_dial.kicad_pcb")
    with pytest.raises(ForbiddenCalibrationReferenceError):
        derive_thresholds(
            [basename_record],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version=_cv(),
        )

    real_corpus = _author_record(
        "A",
        "mozc-dial",
        "boards-current/google__mozc-devices__mozc-dial__board__main__main.kicad_pcb",
    )
    payload = derive_thresholds(
        [real_corpus],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["reference_n"] == {"families": 1, "boards": 1}
    assert cls["reference_families"] == ["mozc-dial"]
    assert (
        cls["reference_boards"][0]
        == "boards-current/google__mozc-devices__mozc-dial__board__main__main.kicad_pcb"
    )
    assert FORBIDDEN_FIXTURE_PATH in "tests/unit/placement/fixtures/board_mozc_dial.kicad_pcb"


def test_time_limit_records_are_excluded_or_rejected():
    good = _author_record("A", "f1", "good.kicad_pcb", peak_density=0.5)
    timed = _author_record(
        "A",
        "f2",
        "timed.kicad_pcb",
        peak_density=50.0,
        stopped_reason="time_limit",
        placement_stopped_reason="time_limit",
    )
    payload = derive_thresholds(
        [good, timed],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["reference_n"]["boards"] == 1
    assert cls["metrics"]["peak_density"]["statistic_value"] == pytest.approx(0.5)
    excluded = payload["derivation_report"]["excluded_non_reproducible"]
    assert len(excluded) == 1
    assert excluded[0]["reason"] == "non_reproducible_time_limit"

    with pytest.raises(NonReproducibleRecordError):
        derive_thresholds(
            [good, timed],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version=_cv(),
            strict_reproducibility=True,
        )

    placement_timed = _author_record(
        "A",
        "f3",
        "placement-timed.kicad_pcb",
        stopped_reason="converged",
        placement_stopped_reason="time_limit",
    )
    with pytest.raises(NonReproducibleRecordError):
        derive_thresholds(
            [placement_timed],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version=_cv(),
            strict_reproducibility=True,
        )


def test_adoption_hook_requires_all_three_verdicts_and_determinism():
    none = evaluate_adoption(None)
    assert none["status"] == "draft"
    assert set(none["missing"]) == {
        "downstream_truth_agreement",
        "author_layouts_pass",
        "mutation_negative_control",
    }

    two = evaluate_adoption(
        {
            "downstream_truth_agreement": {"passed": True},
            "author_layouts_pass": {"passed": True},
        }
    )
    assert two["status"] == "draft"
    assert two["missing"] == ["mutation_negative_control"]

    failed = evaluate_adoption(
        {
            "downstream_truth_agreement": True,
            "author_layouts_pass": True,
            "mutation_negative_control": False,
        }
    )
    assert failed["status"] == "draft"
    assert "mutation_negative_control" in failed["failed"]

    adopted = evaluate_adoption(
        {
            "downstream_truth_agreement": {"passed": True},
            "author_layouts_pass": {"passed": True},
            "mutation_negative_control": {"passed": True},
        }
    )
    assert adopted["status"] == "adopted"

    determinism_failed = evaluate_adoption(
        {
            "downstream_truth_agreement": True,
            "author_layouts_pass": True,
            "mutation_negative_control": True,
        },
        determinism={"identical": False},
    )
    assert determinism_failed["status"] == "draft"
    assert "determinism" in determinism_failed["failed"]

    with pytest.raises(ThresholdAdoptionError):
        derive_thresholds(
            [_author_record("A", "f1", "b.kicad_pcb")],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version=_cv(),
            adopt_requested=True,
        )

    adopted_payload = derive_thresholds(
        [_author_record("A", "f1", "b.kicad_pcb")],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
        calibration_verdicts={
            "downstream_truth_agreement": {"passed": True},
            "author_layouts_pass": {"passed": True},
            "mutation_negative_control": {"passed": True},
        },
    )
    assert adopted_payload["status"] == "adopted"
    assert adopted_payload["threshold_record"]["status"] == "adopted"


def test_derivation_report_records_required_fields_and_corpus_version():
    records = [
        _author_record(
            "A", "f1", "a1.kicad_pcb", peak_density=0.4, commit="1" * 40, sha256="2" * 64
        ),
        _author_record(
            "A", "f2", "a2.kicad_pcb", peak_density=0.8, commit="3" * 40, sha256="4" * 64
        ),
    ]
    corpus_version = {
        "snapshot": {"testset_sha256": "snap"},
        "boards": [{"board_file": "boards-current/a1.kicad_pcb", "commit": "1" * 40}],
    }
    payload = derive_thresholds(
        records,
        margin_fraction=0.25,
        margin_floor=0.5,
        corpus_version=corpus_version,
    )
    report = payload["derivation_report"]
    record = payload["threshold_record"]
    expected_version = build_corpus_version(corpus_version["snapshot"], corpus_version["boards"])
    assert report["margin_fraction"] == 0.25
    assert report["margin_floor"] == 0.5
    assert report["status"] == "draft"
    assert report["corpus_version"] == expected_version
    assert record["corpus_version"] == expected_version
    assert set(report["metrics"]) == {spec.name for spec in DEFAULT_METRIC_SPECS}
    assert "peak_density" in report["metrics"]
    cls = report["classes"]["A"]
    assert cls["reference_n"] == {"families": 2, "boards": 2}
    peak = cls["metrics"]["peak_density"]
    assert peak["threshold"] == pytest.approx(0.8 + max(0.5, 0.25 * 0.8))
    assert peak["status"] == "derived"
    # Unavailable pair metric is null with an explicit reason, never 0.
    skew = cls["metrics"]["skew_mm"]
    assert skew["threshold"] is None
    assert skew["reason"] == "no_measured_values"
    assert cls["metrics"]["fully_routed"]["threshold"] is True
    # Corpus version carries per-board commit + sha256 and snapshot ids.
    assert report["corpus_version"]["snapshot"]["testset_sha256"] == "snap"
    assert record["project_commit"] == "d" * 40


def test_auto_placed_records_do_not_enter_reference_population():
    author = _author_record("A", "f1", "author.kicad_pcb", peak_density=0.5)
    auto = _author_record(
        "A",
        "f2",
        "auto.kicad_pcb",
        peak_density=9.9,
        board_state="auto-placed",
    )
    payload = derive_thresholds(
        [author, auto],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["reference_n"]["boards"] == 1
    assert cls["metrics"]["peak_density"]["statistic_value"] == pytest.approx(0.5)


def test_project_version_persistence_round_trip(tmp_path):
    project = tmp_path / "board.kicad_pro"
    project.write_text(json.dumps({"meta": {"filename": "board.kicad_pro"}}), encoding="utf-8")
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb (version 20260206))\n", encoding="utf-8")
    sch = tmp_path / "board.kicad_sch"
    sch.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")

    payload = derive_thresholds(
        [_author_record("A", "f1", "a.kicad_pcb")],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    persisted = persist_threshold_set(
        str(project),
        payload["threshold_record"],
        payload["derivation_report"],
    )
    version_id = persisted["project_version_id"]
    assert persisted["threshold_record"]["project_version_id"] == version_id
    assert persisted["derivation_report"]["project_version_id"] == version_id
    assert persisted["files"] == [
        "placement-thresholds.json",
        "placement-derivation-report.json",
    ]

    versions = list_project_versions(str(project))
    assert version_id in {entry["id"] for entry in versions}
    listed = next(entry for entry in versions if entry["id"] == version_id)
    assert set(persisted["files"]) <= set(listed["files"])
    assert {".versions"} == {p.name for p in tmp_path.iterdir() if p.name == ".versions"}

    pcb.write_text("changed pcb\n", encoding="utf-8")
    (tmp_path / "placement-thresholds.json").write_text("{}", encoding="utf-8")
    restored = restore_project_version(str(project), version_id)
    assert restored["restored_from"] == version_id
    assert set(persisted["files"]) <= set(restored["files"])
    assert pcb.read_text(encoding="utf-8") == "(kicad_pcb (version 20260206))\n"
    restored_record = json.loads(
        (tmp_path / "placement-thresholds.json").read_text(encoding="utf-8")
    )
    assert restored_record["project_version_id"] == version_id
    restored_report = json.loads(
        (tmp_path / "placement-derivation-report.json").read_text(encoding="utf-8")
    )
    assert restored_report["project_version_id"] == version_id


def test_binary_metric_partial_applicability_with_null():
    partial = derive_metric_threshold(
        [True, None],
        direction="binary",
        margin_fraction=0.1,
        margin_floor=0.1,
    )
    assert partial["threshold"] is True
    assert partial["applicability"] == "partial"
    assert partial["n_measured"] == 1
    assert partial["n_null"] == 1

    complete = derive_metric_threshold(
        [True, True],
        direction="binary",
        margin_fraction=0.1,
        margin_floor=0.1,
    )
    assert complete["threshold"] is True
    assert complete["applicability"] == "measured"
    assert complete["n_null"] == 0

    non_discriminative = derive_metric_threshold(
        [True, False],
        direction="binary",
        margin_fraction=0.1,
        margin_floor=0.1,
    )
    assert non_discriminative["status"] == "non_discriminative"
    assert non_discriminative["threshold"] is None


def test_derivation_reports_every_product_class_including_empty_classes():
    payload = derive_thresholds(
        [_author_record("A", "f1", "a.kicad_pcb")],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    classes = payload["derivation_report"]["classes"]
    assert set(classes) == {"A", "B", "C", "D", "E"}
    for cls in ("B", "C", "D", "E"):
        assert classes[cls]["reference_n"] == {"families": 0, "boards": 0}
        assert classes[cls]["reason"] == "no_eligible_reference_records"
    assert classes["A"]["reason"] is None


def test_legacy_fill_caveat_propagates_to_derivation_report():
    records = [
        _author_record(
            "A",
            "f1",
            "legacy.kicad_pcb",
            legacy_zone_fill_warning=True,
        ),
        _author_record("A", "f2", "clean.kicad_pcb", legacy_zone_fill_warning=False),
    ]
    payload = derive_thresholds(
        records,
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["legacy_zone_fill_boards"] == ["boards-current/legacy.kicad_pcb"]
    assert cls["metrics"]["post_route_drc_error_count"]["legacy_fill_reverification"] is True
    assert cls["metrics"]["length_mm"]["legacy_fill_reverification"] is True
    assert cls["metrics"]["peak_density"]["legacy_fill_reverification"] is False


def test_corpus_version_requires_snapshot_or_embedded_records():
    record = _author_record("A", "f1", "a.kicad_pcb")
    with pytest.raises(ValueError, match="snapshot"):
        derive_thresholds(
            [record],
            margin_fraction=0.1,
            margin_floor=0.1,
        )
    with pytest.raises(ValueError, match="snapshot"):
        derive_thresholds(
            [record],
            margin_fraction=0.1,
            margin_floor=0.1,
            corpus_version={"snapshot": None, "boards": []},
        )
    embedded = _author_record(
        "A",
        "f1",
        "a.kicad_pcb",
        corpus_snapshot={"testset_sha256": "embedded", "manifest_sha256": "m"},
    )
    payload = derive_thresholds(
        [embedded],
        margin_fraction=0.1,
        margin_floor=0.1,
    )
    version = payload["derivation_report"]["corpus_version"]
    assert version["snapshot"]["testset_sha256"] == "embedded"
    assert version["boards"][0]["board_file"] == "boards-current/a.kicad_pcb"


def test_mixed_project_commits_reported_and_block_adoption_and_persistence(tmp_path):
    records = [
        _author_record("A", "f1", "a1.kicad_pcb", kcaa_commit="1" * 40),
        _author_record("A", "f2", "a2.kicad_pcb", kcaa_commit="2" * 40),
    ]
    verdicts = {
        "downstream_truth_agreement": {"passed": True},
        "author_layouts_pass": {"passed": True},
        "mutation_negative_control": {"passed": True},
    }
    payload = derive_thresholds(
        records,
        margin_fraction=0.1,
        margin_floor=0.1,
        calibration_verdicts=verdicts,
        corpus_version=_cv(),
    )
    report = payload["derivation_report"]
    assert report["project_commit"] is None
    assert report["project_commit_mixed"] is True
    assert report["project_commits"] == ["1" * 40, "2" * 40]
    assert payload["status"] == "draft"
    assert "mixed_project_commit" in report["adoption"]["failed"]
    with pytest.raises(ThresholdAdoptionError):
        derive_thresholds(
            records,
            margin_fraction=0.1,
            margin_floor=0.1,
            calibration_verdicts=verdicts,
            corpus_version=_cv(),
            adopt_requested=True,
        )
    project = tmp_path / "board.kicad_pro"
    project.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="mixed-project-commit"):
        persist_threshold_set(
            str(project),
            payload["threshold_record"],
            payload["derivation_report"],
        )


def test_conversion_gap_records_are_skipped_by_derivation():
    good = _author_record("A", "f1", "a.kicad_pcb")
    gap = _author_record(
        "A",
        "f2",
        "gap.kicad_pcb",
        stopped_reason="conversion_gap",
    )
    gap["placement"]["stopped_reason"] = None
    payload = derive_thresholds(
        [good, gap],
        margin_fraction=0.1,
        margin_floor=0.1,
        corpus_version=_cv(),
    )
    cls = payload["derivation_report"]["classes"]["A"]
    assert cls["reference_n"] == {"families": 1, "boards": 1}
    assert cls["reference_boards"] == ["boards-current/a.kicad_pcb"]
