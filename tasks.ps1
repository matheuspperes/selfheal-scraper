<#
.SYNOPSIS
  Equivalente do Makefile para Windows (PowerShell 5.1+ ou 7+). Uso:  .\tasks.ps1 <tarefa>
  Tarefas: help, install-dev, up, down, logs, schemas, schemas-check, build-lambda, test, test-contracts,
           test-lambda, test-demo, test-worker, test-worker-browser, test-client, test-client-browser, test-examples, test-examples-browser, scenario-rotate, scenario-real, scenario-auth, test-live-llm, bench-pruning, test-integration,
           test-integration-localstack, integration, demo, demo-offline, demo-record, worker-up, worker-down, worker-logs, seed, test-go, cli-tidy, cli-build, cli-build-all, cli-test, cli-lint, lint, fmt, tf-fmt, tf-validate, tf-local-init, tf-local-apply,
           tf-local-destroy, tf-aws-init, tf-aws-plan, tf-aws-apply
#>
[CmdletBinding()]
param([Parameter(Position = 0)][string]$Task = "help")

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
Set-Location $Root

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
$TfLocal = "infra/terraform/envs/localstack"
$TfAws = "infra/terraform/envs/aws"

function Get-Py {
    if (Test-Path $VenvPython) { return $VenvPython }
    return "python"
}

# Runs a native program and fails the task if the exit code is != 0.
function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments, [string]$WorkDir = $Root)
    Push-Location $WorkDir
    try {
        & $Exe @Arguments
        if ($LASTEXITCODE -ne 0) { throw "Falhou (código $LASTEXITCODE): $Exe $($Arguments -join ' ')" }
    }
    finally { Pop-Location }
}

function Invoke-Py {
    param([string[]]$Arguments, [string]$WorkDir = $Root)
    Invoke-Native -Exe (Get-Py) -Arguments $Arguments -WorkDir $WorkDir
}

function Install-Dev {
    if (-not (Test-Path $VenvPython)) {
        Write-Host "Criando .venv (Python 3.12)..."
        if (Get-Command py -ErrorAction SilentlyContinue) { Invoke-Native "py" @("-3.12", "-m", "venv", ".venv") }
        else { Invoke-Native "python" @("-m", "venv", ".venv") }
    }
    Invoke-Py @("-c", "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)")
    Invoke-Py @("-m", "pip", "install", "--upgrade", "pip")
    Invoke-Py @("-m", "pip", "install",
        "-r", "services/ingest_lambda/requirements-dev.txt",
        "-r", "services/demo_target/requirements-dev.txt",
        "-r", "services/worker/requirements-dev.txt",
        "-r", "packages/contracts/python/requirements-dev.txt",
        "-r", "packages/client/requirements-dev.txt", "ruff")
}

function Test-Contracts {
    Invoke-Py @("-m", "selfheal_contracts.generate", "--check") "packages/contracts/python"
    Invoke-Py @("-m", "pytest", "-q") "packages/contracts/python"
}
function Test-Examples {
    Invoke-Py @("-m", "pytest", "-q") "examples/real_scenario"
    Invoke-Py @("-m", "pytest", "-q") "examples/authenticated_workflow"
}
function Test-Client { Invoke-Py @("-m", "pytest", "-q") "packages/client" }
function Invoke-Scenario {
    param([string[]]$Arguments)
    Invoke-Py (@("examples/real_scenario/run.py") + $Arguments + @("--interval-s", "60"))
}
function Test-Lambda { Invoke-Py @("-m", "pytest", "-q") "services/ingest_lambda" }
function Test-Demo { Invoke-Py @("-m", "pytest", "-q") "services/demo_target" }
function Test-Worker { Invoke-Py @("-m", "pytest", "-q") "services/worker" }
function Test-WorkerBrowser { Invoke-Py @("-m", "pytest", "-q", "-m", "browser", "--no-cov") "services/worker" }
function Test-ClientBrowser { Invoke-Py @("-m", "pytest", "-q", "-m", "browser", "--no-cov") "packages/client" }
function Test-ExamplesBrowser { Invoke-Py @("-m", "pytest", "-q", "-m", "browser", "--no-cov") "examples/authenticated_workflow" }
function Test-LiveLlm {
    if (Test-Path ".env") {   # loads .env into this process (keys never go into the code)
        Get-Content ".env" | Where-Object { $_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*?)\s*(#.*)?$' } | ForEach-Object {
            $null = $_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*?)\s*(#.*)?$'
            Set-Item -Path "Env:$($Matches[1])" -Value $Matches[2].Trim()
        }
    }
    Invoke-Py @("-m", "pytest", "tests/integration/test_live_llm.py", "-m", "live_llm", "-q", "--no-cov", "-rs") "services/worker"
}
function Test-BenchPruning { Invoke-Py @("scripts/bench_pruning.py", "--min-reduction", "0.85") "services/worker" }
function Test-Integration { Invoke-Py @("-m", "pytest", "tests/integration", "-q", "--no-cov") "services/worker" }
function Test-IntegrationLocalstack {
    docker compose --profile worker stop worker 2>$null   # the compose worker would compete for the messages
    $port = if ($env:DEMO_TARGET_PORT) { $env:DEMO_TARGET_PORT } else { "8080" }
    $vars = @{
        INTEGRATION_MODE = "localstack"; AWS_ENDPOINT_URL = "http://localhost:4566"; AWS_ACCESS_KEY_ID = "test"
        AWS_SECRET_ACCESS_KEY = "test"; AWS_DEFAULT_REGION = "us-east-1"; DEMO_TARGET_URL = "http://localhost:$port"
    }
    $saved = @{}
    foreach ($k in $vars.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); Set-Item "env:$k" $vars[$k] }
    try { Invoke-Py @("-m", "pytest", "tests/integration", "-q", "--no-cov") "services/worker" }
    finally { foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) } }
}
function Test-Go {
    Invoke-Native "go" @("vet", "./...") "packages/contracts/go"
    Invoke-Native "go" @("test", "./...") "packages/contracts/go"
}

function Initialize-Cli { if (-not (Test-Path (Join-Path $Root "cli/go.sum"))) { Invoke-Native "go" @("mod", "tidy") "cli" } }
function Get-CliVersion {
    $v = "dev"
    try { $d = (& git describe --tags --always --dirty 2>$null); if ($LASTEXITCODE -eq 0 -and $d) { $v = $d } } catch { }
    return $v
}
function Get-CliLdflags {
    $m = "github.com/selfheal/cli/internal/version"
    return "-s -w -X $m.Version=$(Get-CliVersion) -X $m.Date=$([DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ'))"
}
function Build-Cli {
    Initialize-Cli
    New-Item -ItemType Directory -Force -Path (Join-Path $Root "cli/dist") | Out-Null
    $env:CGO_ENABLED = "0"
    Invoke-Native "go" @("build", "-trimpath", "-ldflags", (Get-CliLdflags), "-o", "dist/selfheal.exe", ".") "cli"
}
function Build-CliAll {
    Initialize-Cli
    New-Item -ItemType Directory -Force -Path (Join-Path $Root "cli/dist") | Out-Null
    $env:CGO_ENABLED = "0"
    foreach ($os in "linux", "darwin", "windows") {
        foreach ($arch in "amd64", "arm64") {
            $ext = if ($os -eq "windows") { ".exe" } else { "" }
            $env:GOOS = $os; $env:GOARCH = $arch
            try { Invoke-Native "go" @("build", "-trimpath", "-ldflags", (Get-CliLdflags), "-o", "dist/selfheal_${os}_${arch}$ext", ".") "cli" }
            finally { Remove-Item Env:GOOS, Env:GOARCH -ErrorAction SilentlyContinue }
        }
    }
}
function Test-Cli { Initialize-Cli; Invoke-Native "go" @("vet", "./...") "cli"; Invoke-Native "go" @("test", "-race", "-count=1", "./...") "cli" }
function Lint-Cli { Initialize-Cli; Invoke-Native "golangci-lint" @("run", "./...") "cli" }

function Build-Lambda { Invoke-Py @("services/ingest_lambda/scripts/build_package.py") }

function Show-Help {
    Get-Content $PSCommandPath -TotalCount 8 | ForEach-Object { Write-Host $_ }
}

switch ($Task) {
    "help"             { Show-Help }
    "install-dev"      { Install-Dev }
    "up"               { Invoke-Native "docker" @("compose", "up", "-d", "--build", "--wait") }
    "down"             { Invoke-Native "docker" @("compose", "down", "-v", "--remove-orphans") }
    "logs"             { Invoke-Native "docker" @("compose", "logs", "-f", "--tail=100") }
    "schemas"          { Invoke-Py @("-m", "selfheal_contracts.generate") "packages/contracts/python" }
    "schemas-check"    { Invoke-Py @("-m", "selfheal_contracts.generate", "--check") "packages/contracts/python" }
    "build-lambda"     { Build-Lambda }
    "test-contracts"   { Test-Contracts }
    "test-lambda"      { Test-Lambda }
    "test-demo"        { Test-Demo }
    "test-go"          { Test-Go }
    "cli-tidy"         { Invoke-Native "go" @("mod", "tidy") "cli" }
    "cli-build"        { Build-Cli }
    "cli-build-all"    { Build-CliAll }
    "cli-test"         { Test-Cli }
    "cli-lint"         { Lint-Cli }
    "test-worker"      { Test-Worker }
    "test-client"      { Test-Client }
    "test-examples"    { Test-Examples }
    "test-examples-browser" { Test-ExamplesBrowser }
    "test-client-browser" { Test-ClientBrowser }
    "scenario-rotate" {
        $every = if ($env:ROTATE_EVERY_S) { $env:ROTATE_EVERY_S } else { "300" }
        Invoke-Scenario @("--scenario", "rotate", "--rotate-every-s", $every)
    }
    "scenario-real"    { Invoke-Scenario @("--scenario", "real") }
    "scenario-auth"    { Invoke-Py @("examples/authenticated_workflow/run.py") }
    "test-worker-browser" { Test-WorkerBrowser }
    "test-live-llm" { Test-LiveLlm }
    "bench-pruning" { Test-BenchPruning }
    "test-integration" { Test-Integration }
    "test-integration-localstack" { Test-IntegrationLocalstack }
    "worker-up"        { Invoke-Native "docker" @("compose", "--profile", "worker", "up", "-d", "--build", "worker") }
    "worker-down"      { Invoke-Native "docker" @("compose", "--profile", "worker", "stop", "worker") }
    "worker-logs"      { Invoke-Native "docker" @("compose", "--profile", "worker", "logs", "-f", "--tail=100", "worker") }
    "demo"             { Invoke-Native "bash" @("scripts/demo.sh") }
    "demo-offline"     { Invoke-Native "bash" @("scripts/demo.sh", "--offline") }
    "demo-record"      { Invoke-Native "bash" @("scripts/record_demo.sh") }
    "seed"             { Invoke-Native "docker" @("compose", "--profile", "worker", "run", "--rm", "--no-deps", "--entrypoint", "python", "worker", "-m", "worker.seed") }
    "integration" {
        Invoke-Native "docker" @("compose", "up", "-d", "--build", "--wait")
        Build-Lambda
        Invoke-Native "terraform" @("-chdir=$TfLocal", "apply", "-auto-approve", "-input=false")
        Test-IntegrationLocalstack
    }
    "test"             { Test-Contracts; Test-Lambda; Test-Demo; Test-Worker; Test-Client; Test-Examples; Test-Go; Test-Cli }
    "lint" {
        Invoke-Py @("-m", "ruff", "check", ".")
        Invoke-Py @("-m", "ruff", "format", "--check", ".")
        Invoke-Py @("-m", "mypy", "app") "services/ingest_lambda"
        Invoke-Py @("-m", "mypy", "src", "tests") "services/worker"
        $env:MYPYPATH = "../../packages/contracts/python"
        try { Invoke-Py @("-m", "mypy", "--strict", "run.py", "tests") "examples/real_scenario" }
        finally { Remove-Item Env:MYPYPATH -ErrorAction SilentlyContinue }
        $env:MYPYPATH = "../contracts/python"
        try { Invoke-Py @("-m", "mypy", "--strict", "selfheal_client", "tests") "packages/client" }
        finally { Remove-Item Env:MYPYPATH -ErrorAction SilentlyContinue }
        Invoke-Py @("-m", "mypy", "run.py", "tests") "examples/authenticated_workflow"
        Invoke-Native "go" @("vet", "./...") "packages/contracts/go"
    }
    "fmt" {
        Invoke-Py @("-m", "ruff", "check", "--fix", ".")
        Invoke-Py @("-m", "ruff", "format", ".")
        Invoke-Native "gofmt" @("-w", "packages/contracts/go")
    }
    "tf-fmt"           { Invoke-Native "terraform" @("fmt", "-recursive", "infra/terraform") }
    "tf-validate" {
        Invoke-Native "terraform" @("fmt", "-check", "-recursive", "infra/terraform")
        foreach ($envDir in @($TfLocal, $TfAws)) {
            Write-Host "==> validate $envDir"
            Invoke-Native "terraform" @("-chdir=$envDir", "init", "-backend=false", "-input=false")
            Invoke-Native "terraform" @("-chdir=$envDir", "validate")
        }
    }
    "tf-local-init"    { Invoke-Native "terraform" @("-chdir=$TfLocal", "init", "-input=false", "-upgrade") }
    "tf-local-apply" {
        Build-Lambda
        Invoke-Native "terraform" @("-chdir=$TfLocal", "apply", "-auto-approve", "-input=false")
        $url = & terraform "-chdir=$TfLocal" output -raw function_url
        Write-Host "`nSELFHEAL_API_URL=$url"
    }
    "tf-local-destroy" { Invoke-Native "terraform" @("-chdir=$TfLocal", "destroy", "-auto-approve", "-input=false") }
    "tf-aws-init"      { Invoke-Native "terraform" @("-chdir=$TfAws", "init", "-input=false") }
    "tf-aws-plan"      { Build-Lambda; Invoke-Native "terraform" @("-chdir=$TfAws", "plan", "-input=false") }
    "tf-aws-apply"     { Build-Lambda; Invoke-Native "terraform" @("-chdir=$TfAws", "apply", "-input=false") }
    default            { throw "Tarefa desconhecida: '$Task'. Rode .\tasks.ps1 help" }
}
