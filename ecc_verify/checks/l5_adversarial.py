"""L5 adversarial & negative-oracle checks: synthesis netlist validation, negative LVS mutation, and stale-upstream ledger poison.

Catches bug classes that happy-path + report-tampering checks miss:
  - L5.adv.synthesis_empty_netlist (global): empty 20-byte .v.gz / missing-top netlist must be rejected (ecc#350 / #587)
  - L5.adv.lvs_negative_mutation (global): mutating one net connection in the reference netlist MUST cause iLVS to fail (ecc-tools#401)
  - L5.adv.stale_upstream_poison (slow): failed upstream re-run must not allow downstream steps to consume stale artifacts (ecc#589)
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


def _relocate_project(proj: Path) -> None:
    pj = proj / "project.json"
    if not pj.is_file():
        return
    try:
        d = json.loads(pj.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    old = d.get("root_path")
    if old and old != str(proj):
        pj.write_text(pj.read_text(encoding="utf-8").replace(old, str(proj)), encoding="utf-8")


def _pick_target_workspace(ctx):
    if not ctx.workspaces:
        return None
    for preferred in ("xtea", "gcd_icg", "Fstage-scpu"):
        for w in ctx.workspaces:
            if w.name == preferred:
                return w
    return ctx.workspaces[0]


def write_empty_gzip(path: Path) -> None:
    """Write a valid 20-byte empty gzip stream (reproduces Yosys >2 GiB gzip_ostream overflow)."""
    with gzip.open(path, "wb") as fh:
        fh.write(b"")


def mutate_first_cell_pin_net(verilog_text: str) -> tuple[str, str] | None:
    """Swap two distinct signal nets on a cell instance pin to inject a real LVS connectivity mismatch."""
    # Find all `.PORT(net)` connections inside module body (skipping power/ground/clock-like nets)
    skip = {"VDD", "VSS", "VPWR", "VGND", "clk", "clock", "rst", "rst_n", "reset", "reset_n"}
    matches = list(re.finditer(r"\.([A-Za-z0-9_]+)\s*\(\s*([A-Za-z_\\][A-Za-z0-9_\[\]\\$]*)\s*\)", verilog_text))
    candidates = [m for m in matches if m.group(2) not in skip and not m.group(2).startswith("1'b")]
    if len(candidates) < 2:
        return None
    first = candidates[0]
    other_net = next((m.group(2) for m in candidates[1:] if m.group(2) != first.group(2)), None)
    if other_net is None:
        return None
    start, end = first.span(2)
    mutated = verilog_text[:start] + other_net + verilog_text[end:]
    desc = f"pin .{first.group(1)}({first.group(2)} -> {other_net})"
    return mutated, desc


@check(
    "L5.adv.synthesis_empty_netlist",
    Layer.L5,
    steps=("Synthesis", "preFloorplan"),
    category="fault",
    severity="critical",
    scope="global",
    title="Corrupt/empty 20-byte .v.gz synthesis netlist is rejected by downstream flow (ecc#587)",
)
def synthesis_empty_netlist(ctx) -> Result:
    ws = _pick_target_workspace(ctx)
    if ws is None:
        return Result.skip("no workspace")

    env = config.current().tool_env()
    scratch = util.VERIFY_RUNS / "adv_empty_netlist"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    details: dict = {}
    failures: list[str] = []

    try:
        for mode in ("empty_20b_gz", "missing_top_module"):
            dst = scratch / mode
            shutil.copytree(ws.project_dir, dst, symlinks=True)
            _relocate_project(dst)
            netlists = (
                sorted((dst / "default").glob("*synthesis*/output/*_synthesis.v.gz"))
                + sorted((dst / "default").glob("*synthesis*/output/*_synthesis.v"))
                + sorted((dst / "default").glob("*synthesis*/result/*.v.gz"))
                + sorted((dst / "default").glob("*synthesis*/result/*.v"))
            )
            if not netlists:
                return Result.skip("no synthesis netlist found in workspace")
            target = netlists[0]
            if mode == "empty_20b_gz":
                if target.suffix == ".gz":
                    write_empty_gzip(target)
                else:
                    target.write_text("", encoding="utf-8")
            else:
                dummy = "module unrelated_dummy(input a, output y); assign y = a; endmodule\n"
                if target.suffix == ".gz":
                    with gzip.open(target, "wt", encoding="utf-8") as fh:
                        fh.write(dummy)
                else:
                    target.write_text(dummy, encoding="utf-8")

            rc, out, err = run(
                [ctx.ecc, "run", "--project", str(dst), "--workspace", "default",
                 "--from", "pre_floorplan", "--to", "pre_floorplan", "--plain"],
                cwd=dst, env=env, timeout=180,
            )
            has_tb = "Traceback" in out or "Traceback" in err
            details[mode] = {"rc": rc, "traceback": has_tb, "tail": (err or out)[-240:]}
            if rc == 0 or has_tb:
                failures.append(f"{mode}: rc={rc}, traceback={has_tb}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if failures:
        return Result.fail(
            f"empty/missing-top synthesis netlist not cleanly rejected: {'; '.join(failures)}",
            measured=len(failures),
            expected=0,
            details=details,
        )
    return Result.ok("downstream flow cleanly rejected empty 20-byte .v.gz and missing-top netlist", measured=0, expected=0, details=details)


@check(
    "L5.adv.lvs_negative_mutation",
    Layer.L5,
    steps=("lvs",),
    category="fault",
    severity="critical",
    scope="global",
    title="Negative LVS oracle: mutating one net connection MUST cause iLVS to report a mismatch (ecc-tools#401)",
)
def lvs_negative_mutation(ctx) -> Result:
    ws = _pick_target_workspace(ctx)
    if ws is None:
        return Result.skip("no workspace")

    env = config.current().tool_env()
    scratch = util.VERIFY_RUNS / "adv_lvs_negative"
    if scratch.exists():
        shutil.rmtree(scratch)
    shutil.copytree(ws.project_dir, scratch, symlinks=True)
    _relocate_project(scratch)

    try:
        # Locate reference netlist consumed by LVS (filler or routing or synthesis output netlist)
        candidates = []
        for pat in (
            "*filler*/output/*_filler.v.gz", "*filler*/output/*_filler.v",
            "*routing*/output/*_routing.v.gz", "*routing*/output/*_routing.v",
            "*synthesis*/output/*_synthesis.v.gz", "*synthesis*/output/*_synthesis.v",
            "*filler*/result/*.v.gz", "*filler*/result/*.v",
        ):
            candidates.extend(sorted((scratch / "default").glob(pat)))
        if not candidates:
            return Result.skip("no Verilog netlist found to mutate for LVS negative test")

        mutated_any = []
        for net_path in candidates:
            if net_path.suffix == ".gz":
                with gzip.open(net_path, "rt", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            else:
                text = net_path.read_text(encoding="utf-8", errors="replace")
            res = mutate_first_cell_pin_net(text)
            if res is None:
                continue
            new_text, desc = res
            if net_path.suffix == ".gz":
                with gzip.open(net_path, "wt", encoding="utf-8") as fh:
                    fh.write(new_text)
            else:
                net_path.write_text(new_text, encoding="utf-8")
            mutated_any.append(f"{net_path.relative_to(scratch)}: {desc}")

        if not mutated_any:
            return Result.skip("could not find 2 distinct signal pins to swap in netlist")

        rc, out, err = run(
            [ctx.ecc, "run", "--project", str(scratch), "--workspace", "default",
             "--from", "lvs", "--to", "lvs", "--plain"],
            cwd=scratch, env=env, timeout=180,
        )
        # Check LVS step metrics/feature for violations > 0 OR nonzero rc
        lvs_viol = None
        for mp in sorted((scratch / "default").glob("*lvs*/analysis/qor_metrics.json")):
            try:
                d = json.loads(mp.read_text(encoding="utf-8"))
                for m in d.get("metrics", []):
                    if m.get("id") == "lvs_count" or m.get("name") == "lvs_count":
                        lvs_viol = m.get("value")
            except Exception:  # noqa: BLE001
                pass

        details = {"mutated": mutated_any, "rc": rc, "lvs_count": lvs_viol, "tail": (err or out)[-300:]}
        detected = (rc != 0) or (isinstance(lvs_viol, (int, float)) and lvs_viol > 0)
        if not detected:
            return Result.fail(
                f"VACUOUS LVS: mutated netlist ({mutated_any[0]}) still passed LVS (rc={rc}, lvs_count={lvs_viol})",
                measured={"rc": rc, "lvs_count": lvs_viol},
                expected="rc != 0 or lvs_count > 0",
                details=details,
            )
        return Result.ok(f"iLVS detected injected netlist mismatch (rc={rc}, lvs_count={lvs_viol})", measured=lvs_viol, details=details)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


@check(
    "L5.adv.stale_upstream_poison",
    Layer.L5,
    steps=("workspace", "Synthesis", "preFloorplan"),
    category="fault",
    severity="critical",
    scope="slow",
    title="Failed upstream re-run must not allow downstream steps to consume stale artifacts (ecc#589)",
)
def stale_upstream_poison(ctx) -> Result:
    cfg = config.current()
    pdk_root = str(cfg.pdk_root) if cfg.pdk_root else ""
    if not pdk_root or not Path(pdk_root).is_dir():
        return Result.skip("PDK root not configured")

    scratch = util.VERIFY_RUNS / "adv_stale_poison"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    env = cfg.tool_env()

    try:
        rtl = scratch / "tiny.v"
        rtl.write_text("module tiny(input clk, input a, output reg y); always @(posedge clk) y <= ~a; endmodule\n", encoding="utf-8")
        fl = scratch / "tiny.f"
        fl.write_text(f"{rtl}\n", encoding="utf-8")
        proj = scratch / "tiny"
        run([ctx.ecc, "init", "tiny", "--design-name", "tiny", "--plain"], cwd=scratch, env=env, timeout=60)
        run([ctx.ecc, "pdk", "set-root", pdk_root, "--plain"], cwd=proj, env=env, timeout=60)
        (proj / "timing_constraints_template.tcl").write_text(
            'primary_clocks = """\ncreate_clock -name CLK_clk -period 20 [get_ports clk]\n"""\n'
            'generated_clocks = ""\nclock_groups = ""\nio_constraints = ""\ntiming_exceptions = ""\n',
            encoding="utf-8",
        )
        run([ctx.ecc, "rtl", "import", "--filelist", str(fl), "--plain"], cwd=proj, env=env, timeout=60)
        run([ctx.ecc, "param", "set", "flow.run_analysis", "false", "--plain"], cwd=proj, env=env, timeout=60)

        # 1. Clean synthesis run (leaves valid synthesis artifacts on disk)
        rc1, out1, err1 = run(
            [ctx.ecc, "run", "--project", str(proj), "--workspace", "default", "--from", "synthesis", "--to", "synthesis", "--plain"],
            cwd=proj, env=env, timeout=180,
        )
        if rc1 != 0:
            return Result.skip(f"initial synthesis failed (rc={rc1}): {(err1 or out1)[-160:]}")

        # 2. Poison imported RTL so a second synthesis run fails while old artifacts remain on disk
        for imported_v in (proj / "default" / "origin").rglob("*.v"):
            imported_v.write_text("module tiny( SYNTAX ERROR !!!\n", encoding="utf-8")
        rc2, out2, err2 = run(
            [ctx.ecc, "run", "--project", str(proj), "--workspace", "default", "--from", "synthesis", "--to", "synthesis", "--plain"],
            cwd=proj, env=env, timeout=180,
        )
        if rc2 == 0:
            return Result.skip("poisoned synthesis unexpectedly succeeded; cannot test stale propagation")

        # 3. Downstream step MUST refuse to consume stale synthesis outputs from run #1
        rc3, out3, err3 = run(
            [ctx.ecc, "run", "--project", str(proj), "--workspace", "default", "--from", "pre_floorplan", "--to", "pre_floorplan", "--plain"],
            cwd=proj, env=env, timeout=180,
        )
        details = {"syn1_rc": rc1, "syn2_rc": rc2, "downstream_rc": rc3, "tail": (err3 or out3)[-300:]}
        if rc3 == 0:
            return Result.fail(
                "STALE ARTIFACT LEAK: downstream pre_floorplan succeeded after upstream synthesis failed",
                measured=rc3,
                expected="nonzero rc (refuse unclaimed/failed upstream)",
                details=details,
            )
        return Result.ok("downstream pre_floorplan refused stale artifacts after failed upstream synthesis", measured=rc3, details=details)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
