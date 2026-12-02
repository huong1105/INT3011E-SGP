"""Giải SGP bằng IBM ILOG CPLEX CP Optimizer (docplex.cp)."""

from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version
from itertools import combinations
import json
import math
import numbers
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

from .io_utils import VALID_SB_MODES, check_partner_bound, configure_safe_stdio, safe_print, write_csv_v1_row
from .verifier import verify_schedule

try:
    from docplex.cp.config import context as _cpo_context
    from docplex.cp.model import CpoModel
except (ImportError, OSError) as exc:
    _cpo_context = None
    CpoModel = None
    _DOCPLEX_CP_IMPORT_ERROR = str(exc)
else:
    _DOCPLEX_CP_IMPORT_ERROR = None


def _validate_positive_int(name: str, value: Any) -> None:
    """Kiểm tra tham số nguyên dương."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


def _validate_timeout(timeout_seconds: Any) -> float | None:
    """Kiểm tra timeout hợp lệ."""
    if timeout_seconds is None:
        return None
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, numbers.Real):
        raise ValueError("timeout_seconds must be a finite positive number or None")
    value = float(timeout_seconds)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_seconds must be a finite positive number or None")
    return value


def _get_docplex_version() -> str | None:
    """Lấy phiên bản docplex đã cài đặt."""
    try:
        return version("docplex")
    except PackageNotFoundError:
        return None


def _resolve_cpoptimizer_execfile() -> str | None:
    """Tìm đường dẫn thực thi cpoptimizer.exe trên hệ thống hoặc trong virtualenv."""
    if _cpo_context is not None:
        configured = getattr(getattr(getattr(_cpo_context, "solver", None), "local", None), "execfile", None)
        if configured:
            cfg_path = Path(str(configured))
            if cfg_path.is_file():
                return str(cfg_path)
            sibling = Path(sys.executable).resolve().parent / str(configured)
            if sibling.is_file():
                return str(sibling)
            found = shutil.which(str(configured))
            if found:
                return found

    exe_name = "cpoptimizer.exe" if os.name == "nt" else "cpoptimizer"
    sibling_exe = Path(sys.executable).resolve().parent / exe_name
    if sibling_exe.is_file():
        return str(sibling_exe)

    which_exe = shutil.which(exe_name)
    if which_exe:
        return which_exe

    roots: list[Path] = []
    for env_key in ("CPLEX_STUDIO_DIR222", "CPLEX_STUDIO_DIR221"):
        val = os.environ.get(env_key)
        if val:
            roots.append(Path(val))
    binaries_env = os.environ.get("CPLEX_STUDIO_BINARIES222", "")
    for entry in binaries_env.split(os.pathsep):
        entry = entry.strip()
        if entry:
            candidate = Path(entry) / exe_name
            if candidate.is_file():
                return str(candidate)
    if os.name == "nt":
        roots.append(Path(r"D:\IBM"))

    subpaths = (
        Path("cpoptimizer") / "bin" / "x64_win64" / exe_name,
        Path("CPLEX") / "cpoptimizer" / "bin" / "x64_win64" / exe_name,
    )
    for root in roots:
        for rel in subpaths:
            candidate = root / rel
            if candidate.is_file():
                return str(candidate)
    return None


def prepare_cplex_cp() -> dict[str, Any] | None:
    """Kiểm tra docplex.cp và binary cpoptimizer trước khi đo thời gian."""
    if CpoModel is None:
        return {
            "status": "UNAVAILABLE",
            "error": f"docplex.cp unavailable: {_DOCPLEX_CP_IMPORT_ERROR}",
        }
    if _resolve_cpoptimizer_execfile() is None:
        return {
            "status": "UNAVAILABLE",
            "error": "IBM CP Optimizer executable (cpoptimizer) not found",
        }
    return None


def build_cplex_cp_model(
    w: int,
    g: int,
    s: int,
    sb: str = "none",
) -> tuple[Any, dict[tuple[int, int, int], Any], dict[str, int]]:
    """Xây dựng mô hình CP Optimizer cho SGP."""
    if CpoModel is None:
        raise RuntimeError(f"docplex.cp unavailable: {_DOCPLEX_CP_IMPORT_ERROR}")

    _validate_positive_int("w", w)
    _validate_positive_int("g", g)
    _validate_positive_int("s", s)
    if sb not in VALID_SB_MODES:
        raise ValueError(f"sb must be one of {VALID_SB_MODES}, got {sb!r}")

    n = g * s
    model = CpoModel(name="sgp")

    slot: dict[tuple[int, int, int], Any] = {}
    group_of: dict[tuple[int, int], Any] = {}
    num_int_vars = 0
    num_constraints = 0

    for k in range(w):
        flat_slots = []
        for j in range(g):
            for c in range(s):
                var = model.integer_var(min=0, max=n - 1, name=f"slot_w{k}_g{j}_c{c}")
                slot[(k, j, c)] = var
                flat_slots.append(var)
                num_int_vars += 1
            for c in range(s - 1):
                model.add(slot[(k, j, c)] < slot[(k, j, c + 1)])
                num_constraints += 1

        model.add(model.all_diff(flat_slots))
        num_constraints += 1

        pos_vars = [model.integer_var(min=0, max=n - 1, name=f"pos_w{k}_p{i}") for i in range(n)]
        num_int_vars += n
        model.add(model.inverse(flat_slots, pos_vars))
        num_constraints += 1

        if s == 1:
            for i in range(n):
                group_of[(k, i)] = pos_vars[i]
        else:
            for i in range(n):
                grp_var = model.integer_var(min=0, max=g - 1, name=f"grp_w{k}_p{i}")
                model.add(grp_var == model.int_div(pos_vars[i], s))
                group_of[(k, i)] = grp_var
                num_int_vars += 1
                num_constraints += 1

    if w > 1 and s > 1:
        for i1, i2 in combinations(range(n), 2):
            model.add(model.sum(group_of[(k, i1)] == group_of[(k, i2)] for k in range(w)) <= 1)
            num_constraints += 1

    if sb in ("sb1", "full"):
        for j in range(g):
            for c in range(s):
                model.add(slot[(0, j, c)] == j * s + c)
                num_constraints += 1

    if sb == "full" and w > 1:
        limit = min(g, s)
        for k in range(1, w):
            for i in range(limit):
                model.add(group_of[(k, i)] == i)
                num_constraints += 1

    try:
        cpo_stats = model.get_statistics()
        num_total_vars = int(cpo_stats.get_number_of_variables())
        total_constraints = int(cpo_stats.get_number_of_constraints())
    except Exception:
        num_total_vars = num_int_vars
        total_constraints = num_constraints

    model_stats = {
        "n": n,
        "g": g,
        "s": s,
        "w": w,
        "num_int_vars": num_int_vars,
        "num_bool_vars": 0,
        "num_total_vars": num_total_vars,
        "num_constraints": total_constraints,
    }
    return model, slot, model_stats


def _extract_cplex_cp_schedule(
    sol: Any,
    slot: dict[tuple[int, int, int], Any],
    w: int,
    g: int,
    s: int,
) -> dict[int, dict[int, list[int]]]:
    """Trích xuất lịch từ nghiệm CPLEX CP Optimizer."""
    schedule: dict[int, dict[int, list[int]]] = {}
    for k in range(w):
        schedule[k] = {}
        for j in range(g):
            members = [int(sol[slot[(k, j, c)]]) for c in range(s)]
            schedule[k][j] = sorted(members)
    return schedule


def solve_sgp_cplex_cp(
    w: int,
    g: int,
    s: int,
    timeout_seconds: float | None = None,
    sb: str = "none",
    num_workers: int | None = None,
) -> dict[str, Any]:
    """Giải SGP bằng IBM CPLEX CP Optimizer và kiểm chứng nghiệm."""
    _validate_positive_int("w", w)
    _validate_positive_int("g", g)
    _validate_positive_int("s", s)
    timeout_seconds = _validate_timeout(timeout_seconds)
    if sb not in VALID_SB_MODES:
        raise ValueError(f"sb must be one of {VALID_SB_MODES}, got {sb!r}")
    if num_workers is not None:
        _validate_positive_int("num_workers", num_workers)

    total_start = time.perf_counter()
    n = g * s

    base_result: dict[str, Any] = {
        "status": "ERROR",
        "method": "cp",
        "solver": "cplex-cp",
        "backend": "cplex-cp-optimizer",
        "backend_type": "docplex-cp",
        "solver_version": _get_docplex_version(),
        "solver_status": None,
        "w": w,
        "g": g,
        "s": s,
        "n": n,
        "sb": sb,
        "num_workers": num_workers,
        "encode_time_seconds": None,
        "model_build_time_seconds": None,
        "solver_wall_time_seconds": None,
        "wall_time_seconds": 0.0,
        "cpu_time_seconds": None,
        "total_time_seconds": 0.0,
        "num_vars": None,
        "num_constraints": None,
        "conflicts": None,
        "branches": None,
        "stats": None,
        "schedule": None,
        "verified": False,
        "verification_errors": [],
        "error": None,
    }

    feasible_bound, w_max, unsat_reason = check_partner_bound(w, g, s)
    if not feasible_bound:
        elapsed = time.perf_counter() - total_start
        base_result.update(
            status="UNSAT",
            backend="theoretical-bound",
            backend_type="precheck",
            solver_wall_time_seconds=None,
            wall_time_seconds=elapsed,
            total_time_seconds=elapsed,
            stats={
                "n": n,
                "g": g,
                "s": s,
                "w": w,
                "w_max": w_max,
                "precheck_unsat": True,
                "unsat_reason": unsat_reason,
            },
        )
        return base_result

    prep_error = prepare_cplex_cp()
    if prep_error is not None:
        elapsed = time.perf_counter() - total_start
        base_result.update(prep_error)
        base_result["wall_time_seconds"] = elapsed
        base_result["total_time_seconds"] = elapsed
        return base_result

    execfile = _resolve_cpoptimizer_execfile()

    try:
        build_start = time.perf_counter()
        model, slot, model_stats = build_cplex_cp_model(w, g, s, sb=sb)
        build_time = time.perf_counter() - build_start
        model_stats["w_max"] = w_max
        model_stats["precheck_unsat"] = False
        model_stats["unsat_reason"] = None
        base_result["encode_time_seconds"] = build_time
        base_result["model_build_time_seconds"] = build_time
        base_result["num_vars"] = model_stats["num_total_vars"]
        base_result["num_constraints"] = model_stats["num_constraints"]
        base_result["stats"] = model_stats

        solve_kwargs: dict[str, Any] = {"LogVerbosity": "Quiet"}
        if execfile:
            solve_kwargs["execfile"] = execfile
        if timeout_seconds is not None:
            solve_kwargs["TimeLimit"] = timeout_seconds
        if num_workers is not None:
            solve_kwargs["Workers"] = num_workers

        solve_cpu_start = time.process_time()
        solve_start = time.perf_counter()
        sol = model.solve(**solve_kwargs)
        solve_outer_wall = time.perf_counter() - solve_start
        solve_cpu = time.process_time() - solve_cpu_start

        solve_status = sol.get_solve_status() if sol is not None else None
        base_result["solver_status"] = solve_status

        try:
            solver_wall = sol.get_solve_time() if sol is not None else None
        except Exception:
            solver_wall = None
        base_result["solver_wall_time_seconds"] = (
            float(solver_wall)
            if isinstance(solver_wall, (int, float)) and math.isfinite(solver_wall)
            else solve_outer_wall
        )
        base_result["wall_time_seconds"] = solve_outer_wall

        if math.isfinite(solve_cpu) and solve_cpu >= 0.0:
            base_result["cpu_time_seconds"] = float(solve_cpu)

        infos: dict[str, Any] = {}
        try:
            raw_infos = sol.get_solver_infos() if sol is not None else None
            if isinstance(raw_infos, dict):
                infos = raw_infos
        except Exception:
            infos = {}

        engine_version = None
        try:
            engine_version = sol.get_solver_version() if sol is not None else None
        except Exception:
            engine_version = None
        if not engine_version:
            engine_version = infos.get("EngineVersion")
        if engine_version:
            base_result["solver_version"] = str(engine_version)

        if isinstance(infos.get("NumberOfFails"), (int, float)):
            base_result["conflicts"] = int(infos["NumberOfFails"])
        if isinstance(infos.get("NumberOfBranches"), (int, float)):
            base_result["branches"] = int(infos["NumberOfBranches"])

        fail_status = str(infos.get("FailStatus") or "")

        if sol is not None and sol.is_solution():
            schedule = _extract_cplex_cp_schedule(sol, slot, w, g, s)
            valid, errors = verify_schedule(schedule, w, g, s)
            if valid:
                base_result.update(
                    status="SAT",
                    schedule=schedule,
                    verified=True,
                    verification_errors=[],
                )
            else:
                base_result.update(
                    status="ERROR",
                    schedule=None,
                    verified=False,
                    verification_errors=errors,
                    error="CPLEX CP model decoded to an invalid SGP schedule",
                )
        elif solve_status == "Infeasible":
            base_result["status"] = "UNSAT"
        elif (
            solve_status in ("Unknown", "JobAborted")
            or fail_status == "SearchStoppedByLimit"
        ):
            if timeout_seconds is not None:
                base_result.update(
                    status="TIMEOUT",
                    error=f"CPLEX CP exceeded {timeout_seconds:g} seconds",
                )
            else:
                base_result.update(
                    status="ERROR",
                    error=f"CPLEX CP returned {solve_status} status without timeout",
                )
        else:
            base_result.update(
                status="ERROR",
                error=f"CPLEX CP returned status {solve_status}",
            )
    except Exception as exc:
        msg = str(exc)
        is_unavailable = "Community Edition" in msg or "size limits" in msg or "not found" in msg.lower()
        base_result.update(
            status="UNAVAILABLE" if is_unavailable else "ERROR",
            error=f"CPLEX CP failed: {msg}",
        )

    base_result["total_time_seconds"] = time.perf_counter() - total_start
    return base_result


def main(argv: list[str] | None = None) -> int:
    """Chạy CLI cho CPLEX CP Optimizer solver."""
    from .display import print_result

    configure_safe_stdio()
    parser = argparse.ArgumentParser(description="Standalone IBM CPLEX CP Optimizer solver for SGP")
    parser.add_argument("-w", type=int, required=True, help="number of weeks")
    parser.add_argument("-g", type=int, required=True, help="groups per week")
    parser.add_argument("-s", type=int, required=True, help="players per group")
    parser.add_argument("--sb", default="none", choices=VALID_SB_MODES, help="symmetry breaking mode")
    parser.add_argument("--timeout", type=float, default=60.0, help="wall-time limit in seconds")
    parser.add_argument("--workers", type=int, default=None, help="CP Optimizer workers")
    parser.add_argument("--zero-based", action="store_true", help="display 0-based player indices")
    parser.add_argument("--json", action="store_true", help="print complete JSON result")
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="output path for a benchmark CSV v1 row",
    )
    args = parser.parse_args(argv)

    workers = 1 if args.csv and args.workers is None else args.workers
    try:
        result = solve_sgp_cplex_cp(
            args.w,
            args.g,
            args.s,
            timeout_seconds=args.timeout,
            sb=args.sb,
            num_workers=workers,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.csv:
        try:
            csv_path = write_csv_v1_row(
                result,
                args.csv,
                config={
                    "sb": args.sb,
                    "timeout_seconds": args.timeout,
                    "timeout_scope": "solver",
                    "num_threads": workers or 1,
                },
            )
        except (OSError, ValueError) as exc:
            safe_print(f"[Error] Could not write CSV {args.csv}: {exc}", stream=sys.stderr)
            return 1
        if not args.json:
            safe_print(f"Saved benchmark CSV v1 row to: {csv_path}")

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=True))
    else:
        print_result(result, one_based=not args.zero_based)

    return 0 if result["status"] in ("SAT", "UNSAT", "TIMEOUT") else 1


if __name__ == "__main__":
    sys.exit(main())
