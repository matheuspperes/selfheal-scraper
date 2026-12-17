# Windows guide (step by step)

You have **two routes**. Route A is the recommended one: it runs exactly as in CI and on Linux.

| | Route A — WSL2 (recommended) | Route B — native PowerShell |
|---|---|---|
| Commands | `make ...` | `.\tasks.ps1 ...` |
| Risk of differences from CI | minimal | small (equivalent scripts) |
| Setup effort | 1 command + install tools inside Linux | `winget` for everything |

For both: **Docker Desktop** with the WSL2 backend and **Linux** containers mode.

---

## 0. Common prerequisites

Open **PowerShell** as a normal user:

```powershell
winget install -e --id Docker.DockerDesktop
winget install -e --id Git.Git
git config --global core.autocrlf false
git config --global core.longpaths true
```

Restart if the installer asks. Open Docker Desktop, wait for "Engine running" and check
*Settings → General → Use the WSL 2 based engine* (checked).

> Clone/extract the project into a **short path outside OneDrive**, e.g. `C:\dev\selfheal`.

---

## Route A — WSL2 (recommended)

```powershell
wsl --install -d Ubuntu-24.04      # restart the PC if prompted and create the Linux user/password
```

In *Docker Desktop → Settings → Resources → WSL integration*, enable the integration with **Ubuntu-24.04**.

Inside Ubuntu (`wsl`), install the tools **and copy the project to the Linux disk** (much faster than `/mnt/c`):

```bash
sudo apt update && sudo apt install -y make unzip curl python3.12 python3.12-venv python3-pip golang-go
# Terraform (official HashiCorp repository)
wget -O- https://apt.releases.hashicorp.com/gpg | sudo gpg --dearmor -o /usr/share/keyrings/hashicorp.gpg
echo "deb [signed-by=/usr/share/keyrings/hashicorp.gpg] https://apt.releases.hashicorp.com $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
sudo apt update && sudo apt install -y terraform

mkdir -p ~/dev && cd ~/dev
tar xzf /mnt/c/Users/<your-user>/Downloads/selfheal-sprint1.tar.gz
cd selfheal
python3.12 -m venv .venv && source .venv/bin/activate
make install-dev
```

> If Ubuntu does not have `python3.12`/Go ≥ 1.22 in its repositories, use `sudo add-apt-repository ppa:deadsnakes/ppa` (Python) and `sudo snap install go --classic` (Go).

Then follow the **"Step-by-step usage"** below using `make` (and Linux's `curl`, as in the README).

---

## Route B — native PowerShell

### B1. Install tools

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id GoLang.Go
winget install -e --id Hashicorp.Terraform
```

**Close and reopen PowerShell** (so PATH updates) and check:

```powershell
py -3.12 --version ; go version ; terraform version ; docker version ; git --version
```

### B2. Allow script execution (once)

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

(or, without changing the policy: `powershell -ExecutionPolicy Bypass -File .\tasks.ps1 test`)

### B3. Install dependencies

```powershell
cd C:\dev\selfheal
.\tasks.ps1 install-dev      # creates .venv and installs everything
```

### B4. Prove everything works

```powershell
.\tasks.ps1 test             # contracts + Lambda + demo-target + Go
.\tasks.ps1 lint
.\tasks.ps1 tf-fmt           # formats Terraform (run once and commit the result)
.\tasks.ps1 tf-validate      # first real Terraform validation
```

Expected: 66 + 55 + 15 tests passing and `Success! The configuration is valid.` in both environments.

---

## Step-by-step usage (both)

Equivalence: `make X` ⇄ `.\tasks.ps1 X`.

1. **Bring up LocalStack + demo-target**
   `make up` ⇄ `.\tasks.ps1 up` — the first build downloads images (a few minutes).
   Check: `http://localhost:8080/product/1` opens the v1 store and `http://localhost:4566/_localstack/health` lists the services.
2. **Provision the infrastructure**
   `make tf-local-init` and then `make tf-local-apply` (⇄ `.\tasks.ps1 tf-local-init` / `tf-local-apply`).
   At the end it prints `SELFHEAL_API_URL=...`.
3. **Call the API (native PowerShell)** — in PowerShell, `curl` is an alias for another command, so use `Invoke-RestMethod`:

```powershell
$api = (terraform -chdir=infra/terraform/envs/localstack output -raw function_url).TrimEnd('/')
$h   = @{ "x-api-key" = "selfheal-local-dev-key" }

Invoke-RestMethod "$api/healthz"

$body = @{
  schema_version  = "1.0"
  idempotency_key = "demo-product-1-0000001"
  target          = @{ url = "http://demo-target:8080/product/1"; domain = "demo-target"; page_type = "product_detail"; render_mode = "http" }
  extraction_spec = @{ fields = @(@{ name = "title"; type = "string" }, @{ name = "price"; type = "decimal" }) }
} | ConvertTo-Json -Depth 6

$job = Invoke-RestMethod -Method Post "$api/jobs" -Headers $h -ContentType "application/json" -Body $body   # 202
$job.job_id
Invoke-RestMethod -Method Post "$api/jobs" -Headers $h -ContentType "application/json" -Body $body          # repeat: same job_id
Invoke-RestMethod "$api/jobs/$($job.job_id)" -Headers $h
Invoke-RestMethod "$api/jobs/$($job.job_id)/events" -Headers $h
Invoke-RestMethod "$api/metrics/summary" -Headers $h
```

4. **Break the layout / trigger 503s**

```powershell
Invoke-RestMethod -Method Post http://localhost:8080/admin/layout -ContentType application/json -Body '{"version":"v2"}'
Invoke-RestMethod -Method Post http://localhost:8080/admin/chaos  -ContentType application/json -Body '{"enabled":true,"every_n":3}'
```

5. **Shut down:** `make tf-local-destroy` and `make down` (⇄ `.\tasks.ps1 tf-local-destroy` / `down`).

---

## Common problems on Windows

| Symptom | Cause / fix |
|---|---|
| `make` not found (route B) | Use `.\tasks.ps1`. (Alternative: `winget install ezwinports.make` and `make PY=python ...`.) |
| `.ps1 cannot be loaded ... execution policy` | Step B2. |
| `python` opens the Microsoft Store | Disable the alias in *Settings → Apps → App execution aliases* or use `py -3.12`. |
| `docker compose up` fails with `pipe/dockerDesktopLinuxEngine` | Docker Desktop is closed or in Windows containers mode; open it and use Linux containers. |
| Lambda on LocalStack does not run | Confirm that Docker Desktop exposes `/var/run/docker.sock` (default with WSL2) and that `LAMBDA_DOCKER_NETWORK=selfheal` is in the compose file. See `docker logs selfheal-localstack`. |
| `function_url` (`*.localhost.localstack.cloud`) does not resolve | Some routers/corporate DNS block responses pointing to 127.0.0.1. Use another DNS (e.g. 1.1.1.1) or call `http://localhost:4566` with a `Host:` header equal to the URL's host. |
| `terraform fmt -check` fails | Run `tf-fmt` once and commit (the `.tf` files were written without running `fmt`). |
| Port 4566 or 8080 in use | Stop the process using it or change `DEMO_TARGET_PORT` in `.env`. |
| `make integration` / `.\tasks.ps1 integration` | Does `up` + `terraform apply` + tests on LocalStack. To validate the worker **without Docker**: `make test-integration` (or `.\tasks.ps1 test-integration`). |
| `make seed` fails with "queue/table does not exist" | Run `make tf-local-apply` first (it creates the tables and the queue). |
| Worker image is slow on the first build | It downloads Chromium (~150 MB) and system libraries; later builds use the cache. |
| `.\tasks.ps1 test-worker-browser` fails | Run `python -m playwright install chromium` once inside the `.venv`. |
| Slow tests / slow `mypy` on `/mnt/c` | On route A, work inside `~/dev` (the Linux disk), not `/mnt/c`. |
