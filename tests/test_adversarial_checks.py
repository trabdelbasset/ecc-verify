"""Unit tests for upgraded adversarial checks and fault-injection fixes."""
from __future__ import annotations

import gzip
from pathlib import Path

from ecc_verify.checks.l3_adversarial_rtl import MICRO_RTL_CASES, _check_onehot_equivalence
from ecc_verify.checks.l5_adversarial import mutate_first_cell_pin_net, write_empty_gzip
from ecc_verify.registry import REGISTRY, load_all_checks
from ecc_verify.vendor import fault_inject as fi


def test_adversarial_checks_registered():
    load_all_checks()
    for cid in (
        "L3.adv.micro_rtl",
        "L5.adv.synthesis_empty_netlist",
        "L5.adv.lvs_negative_mutation",
        "L5.adv.stale_upstream_poison",
    ):
        assert cid in REGISTRY


def test_fault_inject_step_dir_supports_numbered_and_unnumbered(tmp_path: Path):
    (tmp_path / "18_sta_ecc").mkdir()
    (tmp_path / "13_lvs_ecc").mkdir()
    (tmp_path / "drc_ecc").mkdir()
    assert fi.step_dir(tmp_path, "sta") == tmp_path / "18_sta_ecc"
    assert fi.step_dir(tmp_path, "lvs") == tmp_path / "13_lvs_ecc"
    assert fi.step_dir(tmp_path, "drc") == tmp_path / "drc_ecc"


def test_fault_inject_clean_rejection_oracle():
    base = fi.Outcome(rc=0, stdout="", stderr="", report=None, plain={"gate_status": "PASS", "overall_score": 85.0})
    clean_err = fi.Outcome(rc=1, stdout="kind=error error=invalid_workspace", stderr="", report=None)
    tb_crash = fi.Outcome(rc=1, stdout="", stderr="Traceback (most recent call last):\nValueError: boom", report=None)
    silent_pass = fi.Outcome(rc=0, stdout="", stderr="", report=None, plain={"gate_status": "PASS"})
    not_rated = fi.Outcome(rc=0, stdout="", stderr="", report=None, plain={"gate_status": "NOT_VERIFIED"})

    assert fi.clean_rejection(base, clean_err) is True
    assert fi.clean_rejection(base, not_rated) is True
    assert fi.clean_rejection(base, tb_crash) is False
    assert fi.clean_rejection(base, silent_pass) is False


def test_onehot_equivalence_helper():
    assert _check_onehot_equivalence("TIEHIX1 u0 (.Z(n1)); DFF u1 (.D(n1));") is not None
    assert _check_onehot_equivalence("DFF u1 (.D(1'b1), .Q(hit));") is not None
    assert _check_onehot_equivalence("TIELOX1 u0 (.ZN(n1)); DFF u1 (.D(n1));") is None
    assert set(MICRO_RTL_CASES) == {
        "onehot_multihot",
        "escaped_bus_collision",
        "io_feedthrough_latch",
        "clockless_comb",
    }


def test_empty_gzip_and_netlist_mutation_helpers(tmp_path: Path):
    gz = tmp_path / "empty.v.gz"
    write_empty_gzip(gz)
    assert gz.stat().st_size > 0
    with gzip.open(gz, "rt", encoding="utf-8") as fh:
        assert fh.read() == ""

    sample = (
        "module top(input clk, input a, input b, output y);\n"
        "  AND2 u1 (.A(a), .B(b), .Y(n1));\n"
        "  DFF  u2 (.CK(clk), .D(n1), .Q(y));\n"
        "endmodule\n"
    )
    res = mutate_first_cell_pin_net(sample)
    assert res is not None
    mutated, desc = res
    assert ".A(b)" in mutated
    assert "a -> b" in desc
