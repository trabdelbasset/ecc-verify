"""L3 adversarial micro-RTL suite (global scope, fast): catches silent synthesis/parser edge-case bugs.

Covers:
  - onehot_multihot: multi-hot constant comparison (Yosys `onehot` pass bug, ecc#349 / #586)
  - escaped_bus_collision: escaped scalar `\\data[0] ` alongside bus `data[0]` (ecc-tools#400 / #566)
  - io_feedthrough_latch: direct IO-to-IO feedthrough + clocked latch (ecc-tools#389 / #390)
  - clockless_comb: pure combinational block with `flow.no_clock = true` (ecc#569 / #584)
"""
from __future__ import annotations

import gzip
import json
import re
import shutil
from pathlib import Path

from ecc_verify import config, util
from ecc_verify.model import Layer, Result
from ecc_verify.registry import check
from ecc_verify.util import run

MICRO_RTL_CASES: dict[str, dict] = {
    "onehot_multihot": {
        "top": "onehot_multihot",
        "clock": "clk",
        "no_clock": False,
        "rtl": """\
module onehot_multihot (
    input  wire       clk,
    input  wire [2:0] sel,
    output reg        hit
);
    // Multi-hot constant comparison: 3'b011 has two bits set, so when sel is
    // one-hot (or zero) it must NEVER equal 3'b011, and when sel == 3'b011 it
    // must output 1. Upstream Yosys `onehot` miscompiles multi-hot compares.
    wire [2:0] oh = (sel == 3'b001) ? 3'b001 :
                    (sel == 3'b010) ? 3'b010 :
                    (sel == 3'b100) ? 3'b100 : 3'b000;
    always @(posedge clk) begin
        hit <= (oh == 3'b011);
    end
endmodule
""",
    },
    "escaped_bus_collision": {
        "top": "escaped_bus_collision",
        "clock": "clk",
        "no_clock": False,
        "rtl": """\
module escaped_bus_collision (
    input  wire       clk,
    input  wire [1:0] data,
    input  wire       \\data[0] ,
    output reg  [1:0] q_bus,
    output reg        q_esc
);
    always @(posedge clk) begin
        q_bus <= data;
        q_esc <= \\data[0] ;
    end
endmodule
""",
    },
    "io_feedthrough_latch": {
        "top": "io_feedthrough_latch",
        "clock": "clk",
        "no_clock": False,
        "rtl": """\
module io_feedthrough_latch (
    input  wire clk,
    input  wire in_ft,
    input  wire d_in,
    output wire out_ft,
    output reg  q_latch
);
    assign out_ft = in_ft;
    always @(*) begin
        if (clk) q_latch = d_in;
    end
endmodule
""",
    },
    "clockless_comb": {
        "top": "clockless_comb",
        "clock": None,
        "no_clock": True,
        "rtl": """\
module clockless_comb (
    input  wire [3:0] a,
    input  wire [3:0] b,
    output wire [3:0] y
);
    assign y = (a ^ b) + (a & b);
endmodule
""",
    },
}


def read_netlist_text(path: Path) -> str:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    return path.read_text(encoding="utf-8", errors="replace")


def find_synth_netlist(proj: Path) -> Path | None:
    for pat in (
        "*synthesis*/output/*_synthesis.v.gz",
        "*synthesis*/output/*_synthesis.v",
        "*synthesis*/result/*.v.gz",
        "*synthesis*/result/*.v",
    ):
        hits = sorted((proj / "default").glob(pat))
        if hits:
            return hits[0]
    return None


def _check_onehot_equivalence(netlist_text: str) -> str | None:
    """For onehot_multihot, `oh` is strictly one-hot/zero so `hit <= (oh == 3'b011)` is always 0.
    If Yosys's `onehot` pass miscompiled it to constant 1, `hit` is tied to TIEHI / 1'b1."""
    if re.search(r"\bTIEHI\w*\b", netlist_text) and not re.search(r"\bTIELO\w*\b", netlist_text):
        return "hit appears tied to TIEHI (1'b1) instead of constant 0 — likely Yosys onehot miscompilation"
    if re.search(r"\.D\s*\(\s*1'b1\s*\)", netlist_text):
        return "FF D pin tied to 1'b1 instead of 1'b0 — Yosys onehot miscompilation"
    return None


def _run_case(ecc: str, pdk_root: str, env: dict[str, str], scratch: Path, name: str, spec: dict) -> tuple[bool, str]:
    proj = scratch / name
    if proj.exists():
        shutil.rmtree(proj)
    rtl_path = scratch / f"{name}.v"
    rtl_path.write_text(spec["rtl"], encoding="utf-8")
    fl_path = scratch / f"{name}.f"
    fl_path.write_text(f"{rtl_path}\n", encoding="utf-8")

    rc, out, err = run([ecc, "init", name, "--design-name", spec["top"], "--plain"], cwd=scratch, env=env, timeout=60)
    if rc != 0:
        return False, f"init rc={rc}: {(err or out)[-160:]}"
    rc, out, err = run([ecc, "pdk", "set-root", pdk_root, "--plain"], cwd=proj, env=env, timeout=60)
    if rc != 0:
        return False, f"pdk set-root rc={rc}: {(err or out)[-160:]}"
    rc, out, err = run([ecc, "rtl", "import", "--filelist", str(fl_path), "--plain"], cwd=proj, env=env, timeout=60)
    if rc != 0:
        return False, f"rtl import rc={rc}: {(err or out)[-160:]}"
    if spec["no_clock"]:
        rc, out, err = run(
            [ecc, "project", "set", "flow.no_clock", "true", "--plain"],
            cwd=proj, env=env, timeout=60,
        )
        if rc != 0:
            return False, f"project set flow.no_clock rc={rc}: {(err or out)[-160:]}"
        rc, out, err = run(
            [ecc, "project", "unset", "design.sdc", "--plain"],
            cwd=proj, env=env, timeout=60,
        )
        if rc != 0:
            return False, f"project unset design.sdc rc={rc}: {(err or out)[-160:]}"
    else:
        clk = spec["clock"]
        (proj / "timing_constraints_template.tcl").write_text(
            f'primary_clocks = """\ncreate_clock -name CLK_{clk} -period 20 [get_ports {clk}]\n"""\n'
            'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n',
            encoding="utf-8",
        )
    run([ecc, "param", "set", "flow.run_analysis", "false", "--plain"], cwd=proj, env=env, timeout=60)
    rc, out, err = run([ecc, "run", "--preset", "syn_sta", "--overwrite", "--plain"], cwd=proj, env=env, timeout=180)
    if rc != 0:
        return False, f"syn_sta rc={rc}: {(err or out)[-200:]}"

    net_path = find_synth_netlist(proj)
    if net_path is None:
        return False, "no synthesis netlist emitted"
    text = read_netlist_text(net_path)
    if not text.strip() or f"module {spec['top']}" not in text:
        return False, f"netlist {net_path.name} is empty or missing module {spec['top']}"

    if name == "onehot_multihot":
        err_msg = _check_onehot_equivalence(text)
        if err_msg:
            return False, err_msg
    elif name == "escaped_bus_collision":
        if "\\data[0]" not in text:
            return False, "escaped scalar \\data[0] missing or merged with bus data[0] in synthesized netlist"
    elif name == "io_feedthrough_latch":
        if "out_ft" not in text or "in_ft" not in text:
            return False, "IO feedthrough ports in_ft/out_ft missing from synthesized netlist"
    return True, f"ok ({net_path.name}, {len(text)} B)"


@check(
    "L3.adv.micro_rtl",
    Layer.L3,
    steps=("Synthesis",),
    category="integrity",
    severity="critical",
    scope="global",
    title="Adversarial micro-RTL torture suite (onehot, escaped bus, feedthrough/latch, clockless)",
)
def adversarial_micro_rtl(ctx) -> Result:
    cfg = config.current()
    pdk_root = str(cfg.pdk_root) if cfg.pdk_root else ""
    if not pdk_root or not Path(pdk_root).is_dir():
        return Result.skip("PDK root not configured; pass --pdk-root to run L3.adv.micro_rtl")

    scratch = util.VERIFY_RUNS / "adv_micro_rtl"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    env = cfg.tool_env()

    outcomes: dict[str, str] = {}
    failed: list[str] = []
    try:
        for name, spec in MICRO_RTL_CASES.items():
            ok, detail = _run_case(ctx.ecc, pdk_root, env, scratch, name, spec)
            outcomes[name] = ("PASS: " if ok else "FAIL: ") + detail
            if not ok:
                failed.append(f"{name} ({detail})")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if failed:
        return Result.fail(
            f"{len(failed)}/{len(MICRO_RTL_CASES)} adversarial micro-RTL cases failed: {'; '.join(failed)}",
            measured=len(failed),
            expected=0,
            details=outcomes,
        )
    return Result.ok(f"all {len(MICRO_RTL_CASES)} adversarial micro-RTL cases passed", measured=0, expected=0, details=outcomes)
