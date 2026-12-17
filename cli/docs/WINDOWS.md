# Guia para Windows (passo a passo)

Você tem **duas rotas**. A rota A é a recomendada: roda exatamente como no CI e no Linux.

| | Rota A — WSL2 (recomendada) | Rota B — PowerShell nativo |
|---|---|---|
| Comandos | `make ...` | `.\tasks.ps1 ...` |
| Risco de diferença com o CI | mínimo | pequeno (scripts equivalentes) |
| Esforço de setup | 1 comando + instalar ferramentas dentro do Linux | `winget` para tudo |

Para as duas: **Docker Desktop** com backend WSL2 e modo de contêineres **Linux**.

---

## 0. Pré-requisitos comuns

Abra o **PowerShell** como usuário normal:

```powershell
winget install -e --id Docker.DockerDesktop
winget install -e --id Git.Git
git config --global core.autocrlf false
git config --global core.longpaths true
```

Reinicie se o instalador pedir. Abra o Docker Desktop, aguarde "Engine running" e confira em
*Settings → General → Use the WSL 2 based engine* (marcado).

> Clone/extraia o projeto em um caminho **curto e fora do OneDrive**, ex.: `C:\dev\selfheal`.

---

## Rota A — WSL2 (recomendada)

```powershell
wsl --install -d Ubuntu-24.04      # reinicie o PC se solicitado e crie usuário/senha do Linux
```

Em *Docker Desktop → Settings → Resources → WSL integration*, ative a integração com **Ubuntu-24.04**.

Dentro do Ubuntu (`wsl`), instale as ferramentas **e copie o projeto para o disco do Linux** (muito mais rápido que `/mnt/c`):

```bash
sudo apt update && sudo apt install -y make unzip curl python3.12 python3.12-venv python3-pip golang-go
# Terraform (repositório oficial HashiCorp)
wget -O- https://apt.releases.hashicorp.com/gpg | sudo gpg --dearmor -o /usr/share/keyrings/hashicorp.gpg
echo "deb [signed-by=/usr/share/keyrings/hashicorp.gpg] https://apt.releases.hashicorp.com $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
sudo apt update && sudo apt install -y terraform

mkdir -p ~/dev && cd ~/dev
tar xzf /mnt/c/Users/<seu-usuario>/Downloads/selfheal-sprint1.tar.gz
cd selfheal
python3.12 -m venv .venv && source .venv/bin/activate
make install-dev
```

> Se o Ubuntu não tiver `python3.12`/Go ≥ 1.22 nos repositórios, use `sudo add-apt-repository ppa:deadsnakes/ppa` (Python) e `sudo snap install go --classic` (Go).

Depois siga o **"Passo a passo de uso"** abaixo usando `make` (e `curl` do Linux, como no README).

---

## Rota B — PowerShell nativo

### B1. Instalar ferramentas

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id GoLang.Go
winget install -e --id Hashicorp.Terraform
```

**Feche e reabra o PowerShell** (para o PATH atualizar) e confira:

```powershell
py -3.12 --version ; go version ; terraform version ; docker version ; git --version
```

### B2. Liberar a execução do script (uma vez)

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

(ou, sem alterar a política: `powershell -ExecutionPolicy Bypass -File .\tasks.ps1 test`)

### B3. Instalar dependências

```powershell
cd C:\dev\selfheal
.\tasks.ps1 install-dev      # cria .venv e instala tudo
```

### B4. Provar que está tudo certo

```powershell
.\tasks.ps1 test             # contratos + Lambda + demo-target + Go
.\tasks.ps1 lint
.\tasks.ps1 tf-fmt           # formata o Terraform (execute 1x e commite o resultado)
.\tasks.ps1 tf-validate      # primeira validação real do Terraform
```

Esperado: 66 + 55 + 15 testes passando e `Success! The configuration is valid.` nos dois ambientes.

---

## Passo a passo de uso (ambos)

Equivalência: `make X` ⇄ `.\tasks.ps1 X`.

1. **Subir LocalStack + demo-target**
   `make up` ⇄ `.\tasks.ps1 up` — o primeiro build baixa imagens (alguns minutos).
   Confira: `http://localhost:8080/product/1` abre a loja v1 e `http://localhost:4566/_localstack/health` lista os serviços.
2. **Provisionar a infraestrutura**
   `make tf-local-init` e depois `make tf-local-apply` (⇄ `.\tasks.ps1 tf-local-init` / `tf-local-apply`).
   Ao final imprime `SELFHEAL_API_URL=...`.
3. **Chamar a API (PowerShell nativo)** — no PowerShell, `curl` é um alias de outro comando, então use `Invoke-RestMethod`:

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
Invoke-RestMethod -Method Post "$api/jobs" -Headers $h -ContentType "application/json" -Body $body          # repetição: mesmo job_id
Invoke-RestMethod "$api/jobs/$($job.job_id)" -Headers $h
Invoke-RestMethod "$api/jobs/$($job.job_id)/events" -Headers $h
Invoke-RestMethod "$api/metrics/summary" -Headers $h
```

4. **Quebrar o layout / provocar 503**

```powershell
Invoke-RestMethod -Method Post http://localhost:8080/admin/layout -ContentType application/json -Body '{"version":"v2"}'
Invoke-RestMethod -Method Post http://localhost:8080/admin/chaos  -ContentType application/json -Body '{"enabled":true,"every_n":3}'
```

5. **Encerrar:** `make tf-local-destroy` e `make down` (⇄ `.\tasks.ps1 tf-local-destroy` / `down`).

---

## Problemas comuns no Windows

| Sintoma | Causa / solução |
|---|---|
| `make` não encontrado (rota B) | Use `.\tasks.ps1`. (Alternativa: `winget install ezwinports.make` e `make PY=python ...`.) |
| `.ps1 cannot be loaded ... execution policy` | Passo B2. |
| `python` abre a Microsoft Store | Desative o alias em *Configurações → Aplicativos → Aliases de execução de aplicativo* ou use `py -3.12`. |
| `docker compose up` falha com `pipe/dockerDesktopLinuxEngine` | Docker Desktop fechado ou em modo Windows containers; abra-o e use contêineres Linux. |
| Lambda no LocalStack não executa | Confirme que o Docker Desktop expõe `/var/run/docker.sock` (padrão com WSL2) e que `LAMBDA_DOCKER_NETWORK=selfheal` está no compose. Veja `docker logs selfheal-localstack`. |
| `function_url` (`*.localhost.localstack.cloud`) não resolve | Alguns roteadores/DNS corporativos bloqueiam respostas para 127.0.0.1. Use outro DNS (ex.: 1.1.1.1) ou chame `http://localhost:4566` com header `Host:` igual ao host da URL. |
| `terraform fmt -check` falha | Rode `tf-fmt` uma vez e commite (os `.tf` foram escritos sem passar pelo `fmt`). |
| Porta 4566 ou 8080 ocupada | Pare o processo que a usa ou mude `DEMO_TARGET_PORT` no `.env`. |
| `make integration` / `.\tasks.ps1 integration` | Faz `up` + `terraform apply` + testes no LocalStack. Para validar o worker **sem Docker**: `make test-integration` (ou `.\tasks.ps1 test-integration`). |
| `make seed` falha com "queue/table does not exist" | Rode antes `make tf-local-apply` (ele cria as tabelas e a fila). |
| Imagem do worker demora no primeiro build | Ela baixa o Chromium (~150 MB) e as bibliotecas de sistema; as próximas builds usam cache. |
| `.\tasks.ps1 test-worker-browser` falha | Rode uma vez `python -m playwright install chromium` dentro da `.venv`. |
| Testes lentos / `mypy` demorado em `/mnt/c` | Na rota A, trabalhe dentro de `~/dev` (disco do Linux), não em `/mnt/c`. |
