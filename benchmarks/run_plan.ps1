# Chạy benchmark SGP theo 3 tầng trên bộ 66 instance của bài nguồn.
#
# Giao thức đã công bố (paper/main.tex, Sec. 4.1, và các file .meta.json):
#   - 64 instance active, 1 thread, ngân sách 60 giây TOÀN PHẦN mỗi run (--run-budget 60).
#   - CSV không có cột sb, nên mỗi chế độ SB ghi vào một file riêng:
#       none -> benchmarks/results.csv
#       sb1  -> benchmarks/results_sb1.csv
#       full -> benchmarks/results_sb_full.csv
#   - Hai instance lớn chạy riêng bằng CP-SAT với 60 giây giới hạn SOLVER (--timeout 60)
#       -> benchmarks/results_giant_cp.csv
#
# Lưu ý: --resume kiểm tra .meta.json cạnh CSV. Nếu đổi ngân sách/thời gian
# hoặc số thread thì phải ghi ra file mới, nếu không run_all sẽ báo lỗi.
#
# Ví dụ:
#   powershell -ExecutionPolicy Bypass -File benchmarks\run_plan.ps1 -Tier tier1
#   powershell -ExecutionPolicy Bypass -File benchmarks\run_plan.ps1 -Tier tier2 -DryRun
#   powershell -ExecutionPolicy Bypass -File benchmarks\run_plan.ps1 -Tier all -BudgetHours 8
#   powershell -ExecutionPolicy Bypass -File benchmarks\run_plan.ps1 -Tier tier1 -Limit 1 `
#       -Output .scratch/trial/none.csv -OutputSb1 .scratch/trial/sb1.csv `
#       -OutputSbFull .scratch/trial/full.csv -OutputGiant .scratch/trial/giant.csv   # smoke test

param(
    [ValidateSet("tier1", "tier2", "tier3", "all")]
    [string]$Tier = "tier1",

    [string]$Instances = "benchmarks/benchmark_instances.csv",
    [string]$Output = "benchmarks/results.csv",
    [string]$OutputSb1 = "benchmarks/results_sb1.csv",
    [string]$OutputSbFull = "benchmarks/results_sb_full.csv",
    [string]$OutputGiant = "benchmarks/results_giant_cp.csv",

    # 60 = giao thức đã công bố cho cả bốn file kết quả.
    [double]$RunBudget = 60,
    [double]$GiantSolverTimeout = 60,
    [double]$BudgetHours = 8,

    # 0 = chạy toàn bộ instance; >0 chỉ chạy N instance đầu tiên (dùng để smoke test).
    [int]$Limit = 0,

    [switch]$SkipIlp,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$logDir = Join-Path $root "benchmarks/logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$budget = [string]([int]($BudgetHours * 3600))
$script:failed = $false
$script:summaryFiles = @()

function Get-SbOutput {
    param([string]$SbMode)
    switch ($SbMode) {
        "none" { return $Output }
        "sb1" { return $OutputSb1 }
        "full" { return $OutputSbFull }
        default { throw "SB mode không hợp lệ: $SbMode" }
    }
}

function Invoke-Run {
    param([string]$Name, [string[]]$Arguments)

    $effective = @($Arguments)
    if ($DryRun) {
        $effective += @("--dry-run")
        if ($effective -notcontains "--limit") { $effective += @("--limit", "1") }
    }

    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $log = Join-Path $logDir "$stamp-$Name.log"
    Write-Host ""
    Write-Host ("==> {0}" -f $Name) -ForegroundColor Cyan
    Write-Host ("    python -m benchmarks.run_all {0}" -f ($effective -join " "))
    & python -m benchmarks.run_all @effective 2>&1 | Tee-Object -FilePath $log
    if ($LASTEXITCODE -ne 0) {
        $script:failed = $true
        Write-Warning ("{0} kết thúc với exit code {1} (xem {2})" -f $Name, $LASTEXITCODE, $log)
    }
}

function Invoke-SbRun {
    param(
        [string]$Name,
        [string]$SbMode,
        [string[]]$Extra,
        [string]$TargetInstances = $Instances,
        [string]$TargetOutput = ""
    )

    if ([string]::IsNullOrEmpty($TargetOutput)) {
        $TargetOutput = Get-SbOutput $SbMode
    }
    $arguments = @(
        "--instances", $TargetInstances,
        "--output", $TargetOutput,
        "--resume",
        "--sb", $SbMode,
        "--threads", "1"
    ) + $Extra

    if ($Limit -gt 0) {
        $arguments += @("--limit", ([string]$Limit))
    }

    Invoke-Run $Name $arguments
    if (-not $DryRun -and ($script:summaryFiles -notcontains $TargetOutput)) {
        $script:summaryFiles += $TargetOutput
    }
}

function Show-Summary {
    param([string]$Path)

    if (-not (Test-Path $Path)) { return }
    $rows = Import-Csv $Path
    if (-not $rows) { return }

    Write-Host ""
    Write-Host ("==> Tổng kết {0}: {1} dòng" -f $Path, $rows.Count) -ForegroundColor Cyan
    $rows | Group-Object method, status | Sort-Object Name | ForEach-Object {
        Write-Host ("    {0,-28} {1}" -f $_.Name, $_.Count)
    }

    $bad = $rows | Where-Object { $_.status -in @("ERROR", "UNAVAILABLE") }
    if ($bad) {
        Write-Warning ("Có {0} dòng ERROR/UNAVAILABLE trong {1}:" -f @($bad).Count, $Path)
        $bad | Select-Object instance, method, encoding, solver, status |
            Format-Table -AutoSize | Out-String | Write-Host
    }
}

if ($Tier -in @("tier1", "all")) {
    # 1a. SAT: một cấu hình đại diện, phủ toàn bộ instance (SB=none).
    Invoke-SbRun "t1-sat" "none" @(
        "--methods", "sat",
        "--encodings", "nsc",
        "--solvers", "cadical",
        "--run-budget", ([string]$RunBudget),
        "--budget-seconds", $budget)

    # 1b. CP: phủ toàn bộ instance (SB=none).
    Invoke-SbRun "t1-cp" "none" @(
        "--methods", "cp",
        "--run-budget", ([string]$RunBudget),
        "--budget-seconds", $budget)

    # 1c. ILP: license size-limited nên phần lớn instance trả UNAVAILABLE (ghi trung thực).
    if (-not $SkipIlp) {
        Invoke-SbRun "t1-ilp" "none" @(
            "--methods", "ilp",
            "--run-budget", ([string]$RunBudget),
            "--budget-seconds", $budget)
    }
}

if ($Tier -in @("tier2", "all")) {
    # 2a. SAT: 4 encoding C2 x 2 solver, tách riêng từng chế độ SB.
    foreach ($mode in @("none", "sb1", "full")) {
        Invoke-SbRun ("t2-sat-" + $mode) $mode @(
            "--methods", "sat",
            "--encodings", "nsc,seqcounter,totalizer,cardnetwrk",
            "--solvers", "cadical,glucose",
            "--run-budget", ([string]$RunBudget),
            "--budget-seconds", $budget)
    }

    # 2b. Order Encoding: 2 solver, cả ba chế độ SB (SB2 được hỗ trợ từ 2026-12).
    foreach ($mode in @("none", "sb1", "full")) {
        Invoke-SbRun ("t2-order-" + $mode) $mode @(
            "--methods", "order",
            "--solvers", "cadical,glucose",
            "--run-budget", ([string]$RunBudget),
            "--budget-seconds", $budget)
    }

    # 2c. CP-SAT: cả ba chế độ SB.
    foreach ($mode in @("none", "sb1", "full")) {
        Invoke-SbRun ("t2-cp-" + $mode) $mode @(
            "--methods", "cp",
            "--run-budget", ([string]$RunBudget),
            "--budget-seconds", $budget)
    }
}

if ($Tier -in @("tier3", "all")) {
    # 3. Hai instance lớn nhất: chỉ CP-SAT, SB=full, 60 giây giới hạn SOLVER.
    foreach ($label in @("11-11-12", "13-13-14")) {
        Invoke-SbRun ("t3-" + $label) "full" @(
            "--methods", "cp",
            "--timeout", ([string]$GiantSolverTimeout)
        ) -TargetInstances ("data/giant_{0}.csv" -f $label) -TargetOutput $OutputGiant
    }
}

if ($DryRun) {
    $toSummarize = @($Output, $OutputSb1, $OutputSbFull, $OutputGiant)
} else {
    $toSummarize = $script:summaryFiles
}
foreach ($path in $toSummarize) {
    Show-Summary -Path $path
}

Write-Host ""
Write-Host "Log: $logDir" -ForegroundColor DarkGray
if ($script:failed) { exit 1 }
