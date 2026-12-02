"""Giải SGP bằng IBM ILOG CPLEX MIP (cplex Python API)."""

from __future__ import annotations

import argparse
from itertools import combinations
import json
import math
import numbers
import sys
import time
from typing import Any

from .io_utils import VALID_SB_MODES, check_partner_bound, configure_safe_stdio, safe_print, write_csv_v1_row
from .verifier import verify_schedule

try:
    import cplex
    from cplex.exceptions import CplexError, CplexSolverError
except (ImportError, OSError) as exc:
    cplex = None
    CplexError = Exception
    CplexSolverError = Exception
    _CPLEX_IMPORT_ERROR = str(exc)
else:
    _CPLEX_IMPORT_ERROR = None

_CONSTRAINT_CHUNK_SIZE = 50_000


def _silence_cplex(cpx: Any) -> None:
    """Tắt toàn bộ log/output stream của CPLEX."""
    cpx.set_log_stream(None)
    cpx.set_results_stream(None)
    cpx.set_warning_stream(None)
    cpx.set_error_stream(None)


def _cplex_failure(exc: Exception, phase: str) -> dict[str, Any]:
    """Phân loại lỗi CPLEX thành UNAVAILABLE hoặc ERROR."""
    code = exc.args[2] if len(getattr(exc, "args", ())) > 2 and isinstance(exc.args[2], int) else None
    msg = str(exc)
    unavailable_codes = {1016, 1018, 32201}
    is_unavailable = (
        code in unavailable_codes
        or "Community Edition" in msg
        or "size limits" in msg
        or "license" in msg.lower()
    )
    return {
        "status": "UNAVAILABLE" if is_unavailable else "ERROR",
        "error": f"CPLEX {phase} failed: {msg}",
    }


def prepare_cplex_mip() -> dict[str, Any] | None:
    """Kiểm tra thư viện cplex và khả năng khởi tạo trước khi đo."""
    if cplex is None:
        return {"status": "UNAVAILABLE", "error": f"CPLEX unavailable: {_CPLEX_IMPORT_ERROR}"}
    cpx = None
    try:
        cpx = cplex.Cplex()
        _silence_cplex(cpx)
    except Exception as exc:
        return _cplex_failure(exc, "initialization")
    finally:
        if cpx is not None:
            try:
                cpx.end()
            except Exception:
                pass
    return None


def _positive_int(name: str, value: Any) -> None:
    """Kiểm tra tham số nguyên dương."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")


def _timeout_seconds(timeout_seconds: Any) -> float | None:
    """Kiểm tra và chuẩn hóa giới hạn thời gian."""
    if timeout_seconds is None:
        return None
    error = "timeout_seconds must be a finite positive number or None"
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, numbers.Real):
        raise ValueError(error)
    try:
        value = float(timeout_seconds)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(error) from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(error)
    return value


def _flush_constraints(
    cpx: Any,
    lin_expr: list[tuple[list[int], list[float]]],
    senses: list[str],
    rhs: list[float],
) -> None:
    """Đẩy batch ràng buộc vào model CPLEX và làm rỗng bộ đệm."""
    if not lin_expr:
        return
    cpx.linear_constraints.add(lin_expr=lin_expr, senses="".join(senses), rhs=rhs)
    lin_expr.clear()
    senses.clear()
    rhs.clear()


def build_cplex_mip_model(
    w: int,
    g: int,
    s: int,
    sb: str = "none",
) -> tuple[Any, dict[str, int]]:
    """Dựng model MIP trên IBM CPLEX tương đương formulation Gurobi."""
    if cplex is None:
        raise RuntimeError(f"CPLEX unavailable: {_CPLEX_IMPORT_ERROR}")

    _positive_int("w", w)
    _positive_int("g", g)
    _positive_int("s", s)
    if sb not in VALID_SB_MODES:
        raise ValueError(f"sb must be one of {VALID_SB_MODES}, got {sb!r}")

    n = g * s
    pairs = list(combinations(range(n), 2))

    cpx = cplex.Cplex()
    try:
        _silence_cplex(cpx)
        cpx.parameters.clocktype.set(2)
        cpx.parameters.preprocessing.dual.set(-1)

        num_x = n * g * w
        num_y = len(pairs) * g * w

        cpx.variables.add(
            lb=[0.0] * num_x,
            ub=[1.0] * num_x,
            types="B" * num_x,
        )
        if num_y > 0:
            cpx.variables.add(
                lb=[0.0] * num_y,
                ub=[1.0] * num_y,
                types="C" * num_y,
            )

        def x_idx(i: int, j: int, k: int) -> int:
            return (i * g + j) * w + k

        def y_idx(p_idx: int, j: int, k: int) -> int:
            return num_x + (p_idx * g + j) * w + k

        lin_expr: list[tuple[list[int], list[float]]] = []
        senses: list[str] = []
        rhs: list[float] = []

        def add_row(indices: list[int], coeffs: list[float], sense: str, rhs_val: float) -> None:
            lin_expr.append((indices, coeffs))
            senses.append(sense)
            rhs.append(rhs_val)
            if len(lin_expr) >= _CONSTRAINT_CHUNK_SIZE:
                _flush_constraints(cpx, lin_expr, senses, rhs)

        ones_g = [1.0] * g
        for i in range(n):
            for k in range(w):
                add_row([x_idx(i, j, k) for j in range(g)], ones_g, "E", 1.0)

        ones_n = [1.0] * n
        s_rhs = float(s)
        for j in range(g):
            for k in range(w):
                add_row([x_idx(i, j, k) for i in range(n)], ones_n, "E", s_rhs)

        ones_gw = [1.0] * (g * w)
        mc_tri = [1.0, -1.0, -1.0]
        mc_pair = [1.0, -1.0]
        for p_idx, (a, b) in enumerate(pairs):
            meet_vars: list[int] = []
            for j in range(g):
                for k in range(w):
                    yid = y_idx(p_idx, j, k)
                    xa = x_idx(a, j, k)
                    xb = x_idx(b, j, k)
                    meet_vars.append(yid)
                    add_row([yid, xa, xb], mc_tri, "G", -1.0)
                    add_row([yid, xa], mc_pair, "L", 0.0)
                    add_row([yid, xb], mc_pair, "L", 0.0)
            add_row(meet_vars, ones_gw, "L", 1.0)

        if sb in ("sb1", "full"):
            for j in range(g):
                for c in range(s):
                    add_row([x_idx(j * s + c, j, 0)], [1.0], "E", 1.0)

        if sb == "full" and w > 1:
            for k in range(1, w):
                for i in range(min(g, s)):
                    add_row([x_idx(i, i, k)], [1.0], "E", 1.0)

        _flush_constraints(cpx, lin_expr, senses, rhs)
    except Exception:
        try:
            cpx.end()
        except Exception:
            pass
        raise

    stats = {"n": n, "num_binary": num_x, "num_continuous": num_y}
    return cpx, stats


def _extract_schedule(cpx: Any, w: int, g: int, s: int) -> dict[int, dict[int, list[int]]]:
    """Giải mã nghiệm CPLEX MIP thành schedule[week][group] 0-based."""
    n = g * s
    num_x = n * g * w
    vals = cpx.solution.get_values(0, num_x - 1)
    schedule: dict[int, dict[int, list[int]]] = {k: {j: [] for j in range(g)} for k in range(w)}
    for i in range(n):
        base_i = i * g * w
        for j in range(g):
            base_ij = base_i + j * w
            for k in range(w):
                if vals[base_ij + k] > 0.5:
                    schedule[k][j].append(i)
    for k in range(w):
        for j in range(g):
            schedule[k][j].sort()
    return schedule


def solve_sgp_cplex_mip(
    w: int,
    g: int,
    s: int,
    timeout_seconds: float | None = None,
    sb: str = "none",
    *,
    num_threads: int | None = None,
) -> dict[str, Any]:
    """Giải SGP bằng IBM CPLEX MIP và kiểm chứng nghiệm."""
    _positive_int("w", w)
    _positive_int("g", g)
    _positive_int("s", s)
    timeout_seconds = _timeout_seconds(timeout_seconds)
    if sb not in VALID_SB_MODES:
        raise ValueError(f"sb must be one of {VALID_SB_MODES}, got {sb!r}")
    if num_threads is not None:
        _positive_int("num_threads", num_threads)

    started = time.perf_counter()
    n = g * s
    result: dict[str, Any] = {
        "status": "ERROR",
        "method": "ilp",
        "solver": "cplex-mip",
        "backend": "cplex-mip",
        "backend_type": "cplex",
        "solver_version": None,
        "w": w,
        "g": g,
        "s": s,
        "n": n,
        "sb": sb,
        "num_threads": num_threads,
        "encode_time_seconds": None,
        "model_build_time_seconds": None,
        "solver_wall_time_seconds": None,
        "wall_time_seconds": 0.0,
        "cpu_time_seconds": None,
        "total_time_seconds": 0.0,
        "num_vars": None,
        "num_constraints": None,
        "num_binary_vars": None,
        "stats": None,
        "schedule": None,
        "verified": False,
        "verification_errors": [],
        "error": None,
        "solver_status": None,
    }

    feasible_bound, w_max, unsat_reason = check_partner_bound(w, g, s)
    if not feasible_bound:
        elapsed = time.perf_counter() - started
        result.update(
            status="UNSAT",
            backend="theoretical-bound",
            backend_type="precheck",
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
        return result

    preparation_error = prepare_cplex_mip()
    if preparation_error is not None:
        elapsed = time.perf_counter() - started
        result.update(preparation_error)
        result["wall_time_seconds"] = elapsed
        result["total_time_seconds"] = elapsed
        return result

    cpx = None
    try:
        try:
            build_start = time.perf_counter()
            cpx, stats = build_cplex_mip_model(w, g, s, sb=sb)
            build_time = time.perf_counter() - build_start
            stats["w_max"] = w_max
            stats["precheck_unsat"] = False
            stats["unsat_reason"] = None
            result["encode_time_seconds"] = build_time
            result["model_build_time_seconds"] = build_time
            result["solver_version"] = str(cpx.get_version())
            result.update(
                stats=stats,
                num_vars=cpx.variables.get_num(),
                num_constraints=cpx.linear_constraints.get_num(),
                num_binary_vars=stats["num_binary"],
            )
            if timeout_seconds is not None:
                cpx.parameters.timelimit.set(timeout_seconds)
            if num_threads is not None:
                cpx.parameters.threads.set(num_threads)
        except CplexError as exc:
            result.update(_cplex_failure(exc, "model setup"))
            result["total_time_seconds"] = time.perf_counter() - started
            return result

        cpu_start = time.process_time()
        wall_start = time.perf_counter()
        cpx_start = cpx.get_time()
        try:
            cpx.solve()
        except CplexError as exc:
            result.update(_cplex_failure(exc, "optimization"))
            result["wall_time_seconds"] = time.perf_counter() - wall_start
            result["cpu_time_seconds"] = time.process_time() - cpu_start
            result["total_time_seconds"] = time.perf_counter() - started
            return result

        cpx_elapsed = cpx.get_time() - cpx_start
        outer_wall = time.perf_counter() - wall_start
        result["cpu_time_seconds"] = time.process_time() - cpu_start
        result["wall_time_seconds"] = outer_wall
        result["solver_wall_time_seconds"] = (
            float(cpx_elapsed)
            if isinstance(cpx_elapsed, (int, float)) and math.isfinite(cpx_elapsed) and cpx_elapsed >= 0.0
            else outer_wall
        )

        status_code = cpx.solution.get_status()
        status_str = cpx.solution.get_status_string()
        result["solver_status"] = f"{status_code}:{status_str}"

        sol_status = cpx.solution.status
        feasible_codes = {
            sol_status.MIP_optimal,
            sol_status.optimal_tolerance,
            sol_status.MIP_feasible,
            sol_status.MIP_time_limit_feasible,
            sol_status.solution_limit,
        }
        infeasible_codes = {
            sol_status.MIP_infeasible,
            sol_status.MIP_infeasible_or_unbounded,
        }
        timeout_codes = {
            sol_status.MIP_time_limit_infeasible,
        }

        has_feasible = status_code in feasible_codes
        if not has_feasible:
            try:
                has_feasible = bool(cpx.solution.is_primal_feasible())
            except Exception:
                has_feasible = False

        if has_feasible:
            schedule = _extract_schedule(cpx, w, g, s)
            valid, errors = verify_schedule(schedule, w, g, s)
            result["verification_errors"] = errors
            if valid:
                extra_err = None
                if status_code == sol_status.MIP_time_limit_feasible and timeout_seconds is not None:
                    extra_err = f"CPLEX MIP TIME_LIMIT at {timeout_seconds:g}s; verified incumbent kept"
                result.update(status="SAT", schedule=schedule, verified=True)
                if extra_err:
                    result["error"] = extra_err
            else:
                result.update(
                    status="ERROR",
                    error="CPLEX MIP solution decoded to an invalid schedule",
                )
        elif status_code in infeasible_codes:
            result["status"] = "UNSAT"
        elif status_code in timeout_codes or (
            timeout_seconds is not None and "time limit" in status_str.lower()
        ):
            limit_note = f" at {timeout_seconds:g}s" if timeout_seconds is not None else ""
            result.update(status="TIMEOUT", error=f"CPLEX MIP TIME_LIMIT{limit_note}")
        else:
            result.update(
                status="ERROR",
                error=f"CPLEX MIP status {status_code} ({status_str})",
            )
    finally:
        if cpx is not None:
            try:
                cpx.end()
            except Exception:
                pass

    result["total_time_seconds"] = time.perf_counter() - started
    return result


def main(argv: list[str] | None = None) -> int:
    """CLI độc lập để chạy và debug CPLEX MIP solver."""
    from .display import print_result

    configure_safe_stdio()
    parser = argparse.ArgumentParser(description="Standalone IBM CPLEX MIP solver for SGP")
    parser.add_argument("-w", type=int, required=True)
    parser.add_argument("-g", type=int, required=True)
    parser.add_argument("-s", type=int, required=True)
    parser.add_argument("--sb", default="none", choices=VALID_SB_MODES)
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="CPLEX MIP optimization time limit in seconds",
    )
    parser.add_argument("--threads", type=int, default=None, help="CPLEX MIP threads")
    parser.add_argument("--zero-based", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="output path for a benchmark CSV v1 row",
    )
    args = parser.parse_args(argv)

    threads = 1 if args.csv and args.threads is None else args.threads
    try:
        result = solve_sgp_cplex_mip(
            args.w,
            args.g,
            args.s,
            timeout_seconds=args.timeout,
            sb=args.sb,
            num_threads=threads,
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
                    "num_threads": threads or 1,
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
