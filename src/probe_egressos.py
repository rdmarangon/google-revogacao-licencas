#!/usr/bin/env python3
"""
probe_egressos.py — teste READ-ONLY de conectividade com o Google Workspace.

Objetivo desta fase: validar a service account + domain-wide delegation e
DESCOBRIR o caminho exato da OU dos egressos, sem alterar nada.

Uso:
    ./venv/bin/python probe_egressos.py --admin admin@ufjf.br
    ./venv/bin/python probe_egressos.py --admin admin@ufjf.br --ou /Discentes/Egressos

Sem --ou: lista toda a árvore de OUs (pra acharmos o caminho do Egressos).
Com  --ou: lista os usuários daquela OU e conta quantos têm a SKU Education Plus.

Não revoga nada. Só GET/list.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parent.parent
KEY_FILE = next(
    (ROOT / "secrets").glob("*.json"), ROOT / "secrets" / "service-account.json"
)

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
    "https://www.googleapis.com/auth/apps.licensing",
]

DEFAULT_OU = "/Discentes/Egressos"  # palpite do contexto; confirmamos pela contagem

# SKUs confirmados (ver README.md)
PRODUCT_ID = "101031"
SKU_PLUS = "1010310008"  # Education Plus  -> egressos NÃO deveriam ter
SKU_FUNDAMENTALS = "1010070001"  # Education Fundamentals -> egressos mantêm


def get_services(admin_email: str):
    creds = service_account.Credentials.from_service_account_file(
        KEY_FILE, scopes=SCOPES, subject=admin_email
    )
    directory = build("admin", "directory_v1", credentials=creds, cache_discovery=False)
    licensing = build("licensing", "v1", credentials=creds, cache_discovery=False)
    return directory, licensing


def list_org_units(directory) -> None:
    print("=== Árvore de OUs (todas) ===")
    resp = directory.orgunits().list(customerId="my_customer", type="all").execute()
    ous = resp.get("organizationUnits", [])
    if not ous:
        print("  (nenhuma OU retornada)")
        return
    for ou in sorted(ous, key=lambda o: o.get("orgUnitPath", "")):
        path = ou.get("orgUnitPath", "?")
        name = ou.get("name", "?")
        print(f"  {path}    (nome: {name})")
    print(f"\nTotal: {len(ous)} OU(s).")
    print("Ache o caminho do Egressos acima e rode de novo com --ou <caminho>.")


def list_users_in_ou(directory, licensing, ou_path: str) -> None:
    print(f"=== Usuários na OU '{ou_path}' ===")
    users = []
    page_token = None
    while True:
        resp = (
            directory.users()
            .list(
                customer="my_customer",
                query=f"orgUnitPath='{ou_path}'",
                maxResults=500,
                orderBy="email",
                pageToken=page_token,
                projection="basic",
            )
            .execute()
        )
        users.extend(resp.get("users", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    print(f"Total de usuários na OU: {len(users)}")

    if not users:
        print(f"\n[!] Nenhum usuário em '{ou_path}'. O caminho pode estar errado.")
        print(
            "    Procurando OUs reais que contenham 'egress' (amostra dos usuários)..."
        )
        found = set()
        resp = (
            directory.users()
            .list(
                customer="my_customer",
                maxResults=500,
                orderBy="email",
                projection="basic",
            )
            .execute()
        )
        for u in resp.get("users", []):
            path = u.get("orgUnitPath", "")
            if "egress" in path.lower() or "discente" in path.lower():
                found.add(path)
        if found:
            print("    Caminhos candidatos encontrados:")
            for p_ in sorted(found):
                print(f"      {p_}")
            print("    Rode de novo com --ou <caminho-correto>.")
        else:
            print("    Nada óbvio na amostra. Me diga o caminho e eu rodo com --ou.")
        return

    # Quem tem a SKU Education Plus? (listForProductAndSku é mais barato:
    # devolve todos os assignments daquela SKU no domínio de uma vez.)
    plus_holders = set()
    page_token = None
    while True:
        resp = (
            licensing.licenseAssignments()
            .listForProductAndSku(
                productId=PRODUCT_ID,
                skuId=SKU_PLUS,
                customerId="ufjf.br",  # ajustar se o domínio primário for outro
                maxResults=1000,
                pageToken=page_token,
            )
            .execute()
        )
        for a in resp.get("items", []):
            plus_holders.add(a.get("userId", "").lower())
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    ou_emails = {u.get("primaryEmail", "").lower() for u in users}
    com_plus = sorted(ou_emails & plus_holders)
    print(f"Usuários da OU COM Education Plus (a revogar): {len(com_plus)}")
    for e in com_plus[:30]:
        print(f"  {e}")
    if len(com_plus) > 30:
        print(f"  ... (+{len(com_plus) - 30})")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--admin",
        default=os.environ.get("ADMIN_EMAIL"),
        help="E-mail do super admin a personificar (ou ADMIN_EMAIL no .env)",
    )
    p.add_argument(
        "--ou", default=DEFAULT_OU, help=f"Caminho da OU (padrão: {DEFAULT_OU})."
    )
    args = p.parse_args()

    if not args.admin:
        print("Informe o admin via --admin ou ADMIN_EMAIL no .env.", file=sys.stderr)
        return 1

    try:
        directory, licensing = get_services(args.admin)
        list_users_in_ou(directory, licensing, args.ou)
    except HttpError as e:
        print(f"\n[ERRO HTTP] {e}", file=sys.stderr)
        print(
            "Dicas: 403 = escopo/delegação não autorizada ou admin sem permissão; "
            "401 = subject inválido; 400 = customerId/domínio errado.",
            file=sys.stderr,
        )
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"\n[ERRO] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
