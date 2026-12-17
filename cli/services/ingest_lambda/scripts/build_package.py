"""Monta services/ingest_lambda/build/package (multiplataforma: Windows, macOS, Linux).

Instala as dependências já para linux/x86_64 + Python 3.12 (alvo da Lambda), qualquer que seja o seu SO.
Variáveis opcionais: LAMBDA_PIP_PLATFORM (padrão manylinux2014_x86_64; arm64 -> manylinux2014_aarch64).
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SERVICE = ROOT / "services" / "ingest_lambda"
OUT = SERVICE / "build" / "package"
PLATFORM = os.environ.get("LAMBDA_PIP_PLATFORM", "manylinux2014_x86_64")
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    subprocess.run(  # noqa: S603 - argumentos fixos, sem entrada externa
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--upgrade",
            "--target",
            str(OUT),
            "--platform",
            PLATFORM,
            "--implementation",
            "cp",
            "--python-version",
            "3.12",
            "--only-binary=:all:",
            "-r",
            str(SERVICE / "requirements.txt"),
        ],
        check=True,
    )

    shutil.copytree(SERVICE / "app", OUT / "app", ignore=IGNORE)
    contracts = ROOT / "packages" / "contracts" / "python" / "selfheal_contracts"
    shutil.copytree(contracts, OUT / "selfheal_contracts", ignore=IGNORE)
    for dist_info in OUT.glob("*.dist-info"):
        shutil.rmtree(dist_info)

    size_mb = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file()) / 1_048_576
    print(f"pacote montado em {OUT} ({size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
