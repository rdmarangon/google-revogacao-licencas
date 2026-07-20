#!/usr/bin/env python3
"""
reconcile_licencas.py

Reconciliação de licenças Google Workspace for Education Plus por OU (whitelist).
Revoga a SKU Education Plus (1010310008) de todo usuário que a possui mas está
FORA das OUs autorizadas. Fundamentals (base) e Plus(Staff) NÃO são tocadas.

Segurança:
    - Padrão é DRY-RUN: nada é alterado sem --apply.
    - --apply exige --yes explícito (guardrail contra revogação acidental).
    - Trava de Fundamentals: só revoga a Plus de quem TEM a base Fundamentals;
      quem não tiver é pulado (revogar o deixaria sem licença). Ver README.

Uso:
    ./venv/bin/python src/reconcile_licencas.py --admin rodrigo.marangon@ufjf.br
        (dry-run — mostra o plano, não altera nada)

    ./venv/bin/python src/reconcile_licencas.py --admin ... --apply --yes --limit 5
        (revoga de verdade, mas só nos 5 primeiros — teste de lote pequeno)

    ./venv/bin/python src/reconcile_licencas.py --admin ... --apply --yes
        (revoga de todos os alvos)

    --use-cache   usa users_cache.json/plus_cache.json em vez de bater na API
                  (rápido para testar o cálculo; NÃO usar no cron de produção)

Exit codes:
    0 = sucesso   1 = erro de config/auth   3 = erro de API   4 = falha parcial
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# --------------------------------------------------------------------------
# Caminhos (resolvidos relativos à raiz do projeto — funciona de qualquer cwd)
# --------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent
SECRETS_DIR = ROOT / "secrets"
DATA_DIR = ROOT / "data"
KEY_FILE = next(SECRETS_DIR.glob("*.json"), SECRETS_DIR / "service-account.json")

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")  # opcional; fornece ADMIN_EMAIL se não vier por --admin
except ImportError:
    pass

# --------------------------------------------------------------------------
# Configuração fixa do domínio (ver README.md)
# --------------------------------------------------------------------------
SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
    "https://www.googleapis.com/auth/apps.licensing",
]
CUSTOMER_DOMAIN = "ufjf.br"

PRODUCT_PLUS = "101031"
SKU_PLUS = "1010310008"  # Education Plus — ÚNICA SKU que este script REVOGA

# Fundamentals é a licença-base. Antes de revogar a Plus de alguém, confirmamos que
# ele TEM Fundamentals — senão revogar o deixaria sem licença nenhuma (perde e-mail).
# Neste domínio a Fundamentals vive sob o produto "Google-Apps" (não 101031).
PRODUCT_FUND = "Google-Apps"
SKU_FUND = "1010070001"

# OUs cujos usuários PODEM manter Education Plus. Match por prefixo (inclui sub-OUs).
WHITELIST = [
    "/Discentes/Ativos",
    "/Discentes/Bolsistas PU",
    "/Docentes/Ativos",
    "/TAEs/Ativos",
    "/Terceirizados/Ativos",
    "/Outros Funcionarios/Ativos",
    "/Admins",
    "/Emails Organizacionais",
    "/CEAD",
]

USERS_CACHE = DATA_DIR / "users_cache.json"
PLUS_CACHE = DATA_DIR / "plus_cache.json"

log = logging.getLogger("reconcile_licencas")


def setup_logging(verbose: bool) -> None:
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"
        )
    )
    log.addHandler(h)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)


def ou_allowed(ou: str) -> bool:
    return any(ou == w or ou.startswith(w + "/") for w in WHITELIST)


# --------------------------------------------------------------------------
# Coleta de dados
# --------------------------------------------------------------------------
def get_services(admin_email: str):
    creds = service_account.Credentials.from_service_account_file(
        KEY_FILE, scopes=SCOPES, subject=admin_email
    )
    directory = build("admin", "directory_v1", credentials=creds, cache_discovery=False)
    licensing = build("licensing", "v1", credentials=creds, cache_discovery=False)
    return directory, licensing


def fetch_plus_holders(licensing) -> set[str]:
    holders: set[str] = set()
    tok = None
    while True:
        r = (
            licensing.licenseAssignments()
            .listForProductAndSku(
                productId=PRODUCT_PLUS,
                skuId=SKU_PLUS,
                customerId=CUSTOMER_DOMAIN,
                maxResults=1000,
                pageToken=tok,
            )
            .execute()
        )
        for a in r.get("items", []):
            holders.add(a.get("userId", "").lower())
        tok = r.get("nextPageToken")
        if not tok:
            break
    return holders


def fetch_fundamentals_holders(licensing) -> set[str]:
    """Detentores da licença-base Fundamentals (produto Google-Apps)."""
    holders: set[str] = set()
    tok = None
    while True:
        r = (
            licensing.licenseAssignments()
            .listForProductAndSku(
                productId=PRODUCT_FUND,
                skuId=SKU_FUND,
                customerId=CUSTOMER_DOMAIN,
                maxResults=1000,
                pageToken=tok,
            )
            .execute()
        )
        for a in r.get("items", []):
            holders.add(a.get("userId", "").lower())
        tok = r.get("nextPageToken")
        if not tok:
            break
    return holders


def fetch_user_ou_map(directory) -> dict[str, str]:
    email_to_ou: dict[str, str] = {}
    tok = None
    while True:
        r = (
            directory.users()
            .list(
                customer="my_customer",
                maxResults=500,
                orderBy="email",
                projection="basic",
                pageToken=tok,
            )
            .execute()
        )
        for u in r.get("users", []):
            e = u.get("primaryEmail", "").lower()
            if e:
                email_to_ou[e] = u.get("orgUnitPath", "(sem OU)")
        tok = r.get("nextPageToken")
        if not tok:
            break
    return email_to_ou


def load_from_cache() -> tuple[set[str], dict[str, str]]:
    plus = set(json.load(open(PLUS_CACHE)))
    email_to_ou = json.load(open(USERS_CACHE))
    return plus, email_to_ou


# --------------------------------------------------------------------------
# Reconciliação
# --------------------------------------------------------------------------
def compute_targets(
    plus: set[str], email_to_ou: dict[str, str]
) -> list[tuple[str, str]]:
    """Retorna [(email, ou)] dos que têm Plus e estão FORA da whitelist."""
    targets = []
    for email in plus:
        ou = email_to_ou.get(email)
        if ou is None:
            # detentor de Plus que não aparece na lista de usuários (suspenso/apagado?)
            targets.append((email, "(usuário não encontrado no Directory)"))
        elif not ou_allowed(ou):
            targets.append((email, ou))
    return sorted(targets, key=lambda t: (t[1], t[0]))


def print_plan(targets: list[tuple[str, str]]) -> None:
    from collections import Counter

    por_ou = Counter(ou for _, ou in targets)
    log.info("=== Plano de revogação (Plus a remover por OU) ===")
    for ou, n in por_ou.most_common():
        log.info("  %-45s %6d", ou, n)
    log.info("  %-45s %6d", "TOTAL", len(targets))


def revoke(licensing, email: str) -> bool:
    try:
        licensing.licenseAssignments().delete(
            productId=PRODUCT_PLUS,
            skuId=SKU_PLUS,
            userId=email,
        ).execute()
        return True
    except HttpError as e:
        log.error("Falha ao revogar Plus de %s: %s", email, e)
        return False


def main() -> int:
    p = argparse.ArgumentParser(
        description="Reconciliação de licenças Education Plus por OU (whitelist)."
    )
    p.add_argument(
        "--admin",
        default=os.environ.get("ADMIN_EMAIL"),
        help="E-mail do super admin a personificar (ou defina ADMIN_EMAIL no .env).",
    )
    p.add_argument(
        "--apply", action="store_true", help="Revoga de verdade. Sem isso, é dry-run."
    )
    p.add_argument(
        "--yes",
        action="store_true",
        help="OBRIGATÓRIO junto com --apply. Confirma que você quer revogar de verdade.",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Revoga só os N primeiros alvos (0 = todos).",
    )
    p.add_argument(
        "--use-cache",
        action="store_true",
        help="Usa caches locais em vez da API (só p/ teste).",
    )
    p.add_argument("--verbose", action="store_true")
    args = p.parse_args()

    setup_logging(args.verbose)
    dry_run = not args.apply

    # GUARDRAIL: --apply nunca revoga sozinho. Exige --yes explícito.
    if args.apply and not args.yes:
        log.error("--apply exige --yes explícito. Abortando (nada foi alterado).")
        return 1

    precisa_admin = not (
        args.use_cache and dry_run
    )  # offline (cache+dry-run) dispensa auth
    if precisa_admin and not args.admin:
        log.error("Informe o admin via --admin ou ADMIN_EMAIL no .env.")
        return 1
    t0 = time.monotonic()

    try:
        if args.use_cache:
            log.info(
                "Carregando dados dos caches locais (%s, %s)...",
                PLUS_CACHE,
                USERS_CACHE,
            )
            plus, email_to_ou = load_from_cache()
            licensing = None
            if args.apply:
                _, licensing = get_services(
                    args.admin
                )  # ainda precisa de auth p/ revogar
        else:
            directory, licensing = get_services(args.admin)
            log.info(
                "Baixando detentores de Plus e mapa usuário->OU (pode levar ~3 min)..."
            )
            plus = fetch_plus_holders(licensing)
            email_to_ou = fetch_user_ou_map(directory)
    except FileNotFoundError as e:
        log.error("Cache ausente: %s. Rode sem --use-cache ou gere via list_ous.py.", e)
        return 1
    except HttpError as e:
        log.error("Erro de API na coleta: %s", e)
        return 3
    except Exception as e:  # noqa: BLE001
        log.error("Erro de auth/config: %s", e)
        return 1

    log.info("Plus no domínio: %d | usuários mapeados: %d", len(plus), len(email_to_ou))

    # Trava de segurança: baixa quem tem Fundamentals (base). Só revogamos a Plus de
    # quem TAMBÉM tem Fundamentals — senão a revogação deixaria a pessoa sem licença.
    fund = None
    if licensing is not None:
        try:
            log.info("Baixando detentores de Fundamentals (trava de segurança)...")
            fund = fetch_fundamentals_holders(licensing)
            log.info("Fundamentals no domínio: %d", len(fund))
        except HttpError as e:
            log.error("Erro ao baixar Fundamentals: %s", e)
            return 3

    targets = compute_targets(plus, email_to_ou)

    if fund is not None:
        safe, skipped = [], []
        for e, ou in targets:
            (safe if e in fund else skipped).append((e, ou))
        targets = safe
        if skipped:
            log.warning(
                "TRAVA: %d alvo(s) SEM Fundamentals serão PULADOS "
                "(revogar os deixaria sem licença):",
                len(skipped),
            )
            for e, ou in skipped[:20]:
                log.warning("  PULAR %s (%s)", e, ou)
            if len(skipped) > 20:
                log.warning("  ... (+%d)", len(skipped) - 20)
    elif not dry_run:
        log.error(
            "Sem dados de Fundamentals para a trava. Abortando (não revogo às cegas)."
        )
        return 1
    else:
        log.warning(
            "Modo offline (cache dry-run): trava de Fundamentals NÃO verificada. "
            "Rode sem --use-cache antes de revogar de verdade."
        )

    print_plan(targets)

    if args.limit:
        targets = targets[: args.limit]
        log.info(
            "--limit=%d: processando só os primeiros %d alvo(s).",
            args.limit,
            len(targets),
        )

    if dry_run:
        log.info("[DRY-RUN] Nada foi alterado. Use --apply para revogar.")
        for email, ou in targets[:20]:
            log.info("  [dry-run] revogaria Plus de %s (%s)", email, ou)
        if len(targets) > 20:
            log.info("  ... (+%d)", len(targets) - 20)
        return 0

    # --apply
    ok, fail = 0, 0
    for i, (email, ou) in enumerate(targets, 1):
        if revoke(licensing, email):
            ok += 1
            log.info("[%d/%d] revogada Plus de %s (%s)", i, len(targets), email, ou)
        else:
            fail += 1
    log.info(
        "--- Fim (%.1fs) — revogadas=%d falhas=%d ---", time.monotonic() - t0, ok, fail
    )
    return 4 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
