#!/usr/bin/env python3
"""
list_ous.py — READ-ONLY. Lista TODOS os caminhos de OU do domínio (não só os que
têm Plus), com contagem de usuários e de detentores de Plus por OU.

Também grava caches em disco pra reuso rápido nos próximos passos:
  - users_cache.json : { email: orgUnitPath }
  - plus_cache.json  : [ email, ... ]  (detentores da SKU Education Plus)

Uso:
    ./venv/bin/python list_ous.py --admin rodrigo.marangon@ufjf.br
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parent.parent
SECRETS_DIR = ROOT / "secrets"
DATA_DIR = ROOT / "data"
KEY_FILE = next(SECRETS_DIR.glob("*.json"), SECRETS_DIR / "service-account.json")

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass
SCOPES = [
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
    "https://www.googleapis.com/auth/apps.licensing",
]
PRODUCT_ID = "101031"
SKU_PLUS = "1010310008"
CUSTOMER_DOMAIN = "ufjf.br"

USERS_CACHE = DATA_DIR / "users_cache.json"
PLUS_CACHE = DATA_DIR / "plus_cache.json"


def get_services(admin_email: str):
    creds = service_account.Credentials.from_service_account_file(
        KEY_FILE, scopes=SCOPES, subject=admin_email
    )
    directory = build("admin", "directory_v1", credentials=creds, cache_discovery=False)
    licensing = build("licensing", "v1", credentials=creds, cache_discovery=False)
    return directory, licensing


def all_plus_holders(licensing) -> set[str]:
    holders: set[str] = set()
    page_token = None
    while True:
        resp = (
            licensing.licenseAssignments()
            .listForProductAndSku(
                productId=PRODUCT_ID,
                skuId=SKU_PLUS,
                customerId=CUSTOMER_DOMAIN,
                maxResults=1000,
                pageToken=page_token,
            )
            .execute()
        )
        for a in resp.get("items", []):
            holders.add(a.get("userId", "").lower())
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return holders


def all_users_ou_map(directory) -> dict[str, str]:
    email_to_ou: dict[str, str] = {}
    page_token = None
    n = 0
    while True:
        resp = (
            directory.users()
            .list(
                customer="my_customer",
                maxResults=500,
                orderBy="email",
                projection="basic",
                pageToken=page_token,
            )
            .execute()
        )
        for u in resp.get("users", []):
            email = u.get("primaryEmail", "").lower()
            if email:
                email_to_ou[email] = u.get("orgUnitPath", "(sem OU)")
        n += len(resp.get("users", []))
        print(f"\r  ...usuários lidos: {n}", end="", file=sys.stderr, flush=True)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    print("", file=sys.stderr)
    return email_to_ou


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--admin",
        default=os.environ.get("ADMIN_EMAIL"),
        help="E-mail do super admin (ou ADMIN_EMAIL no .env)",
    )
    args = p.parse_args()

    if not args.admin:
        print("Informe o admin via --admin ou ADMIN_EMAIL no .env.", file=sys.stderr)
        return 1

    try:
        directory, licensing = get_services(args.admin)
        print("Baixando detentores de Education Plus...", file=sys.stderr)
        plus = all_plus_holders(licensing)
        print(f"  total com Plus: {len(plus)}", file=sys.stderr)
        print("Baixando mapa usuário->OU...", file=sys.stderr)
        email_to_ou = all_users_ou_map(directory)
        print(f"  total de usuários: {len(email_to_ou)}", file=sys.stderr)
    except HttpError as e:
        print(f"\n[ERRO HTTP] {e}", file=sys.stderr)
        return 1

    json.dump(email_to_ou, open(USERS_CACHE, "w"))
    json.dump(sorted(plus), open(PLUS_CACHE, "w"))
    print(f"Caches gravados: {USERS_CACHE}, {PLUS_CACHE}", file=sys.stderr)

    total_por_ou: dict[str, int] = defaultdict(int)
    plus_por_ou: dict[str, int] = defaultdict(int)
    for email, ou in email_to_ou.items():
        total_por_ou[ou] += 1
        if email in plus:
            plus_por_ou[ou] += 1

    print("\n=== TODAS as OUs (ordenado por caminho) ===")
    print(f"{'OU':50s} {'usuarios':>9s} {'com_Plus':>9s}")
    print("-" * 72)
    for ou in sorted(total_por_ou):
        print(f"{ou:50s} {total_por_ou[ou]:>9d} {plus_por_ou[ou]:>9d}")
    print("-" * 72)
    print(
        f"OUs distintas: {len(total_por_ou)} | usuários: {sum(total_por_ou.values())} "
        f"| com Plus: {sum(plus_por_ou.values())}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
