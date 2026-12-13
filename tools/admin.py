#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3>=1.44"]
# ///
"""Manage the auth secret for the site.

  admin.py set-credentials     prompt for passphrase + grid pattern, store hashes
                               (--passphrase-only when grid_code = false)
  admin.py push-key PEM        store the CloudFront signing private key
  admin.py show-pattern        print the stored pattern on a grid (to recall it)
  admin.py practice            offline drill: shows a grid, checks your code
  admin.py unlock              clear the failed-login lockout

The secret's ARN and the table name are read from `terraform output` unless
--secret / --table are given. Use your admin profile (AWS_PROFILE), not the sync
role.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import secrets
import subprocess
import sys
import unicodedata
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
TF_DIR = ROOT / "terraform"
SIZE = 5
COLS = "ABCDE"

# Must match auth/lib.mjs (it reads N/r/p from the stored record, so these can be
# raised later without a code change).
SCRYPT = dict(N=2**15, r=8, p=1)
MIN_PASSPHRASE = 12
PATTERN_LEN = (4, 8)


def tf_output(name: str) -> str:
    try:
        return subprocess.check_output(
            ["terraform", f"-chdir={TF_DIR}", "output", "-raw", name], text=True
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        sys.exit(f"cannot read terraform output {name!r}; pass it explicitly")


def scrypt_record(passphrase: str) -> dict:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(
        unicodedata.normalize("NFC", passphrase).encode(),
        salt=salt,
        dklen=32,
        maxmem=256 * 1024 * 1024,
        n=SCRYPT["N"],
        r=SCRYPT["r"],
        p=SCRYPT["p"],
    )
    return {
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(h).decode(),
        **SCRYPT,
    }


def parse_pattern(text: str) -> list[int]:
    cells = []
    for tok in text.replace(",", " ").split():
        tok = tok.strip().upper()
        if len(tok) != 2 or tok[0] not in COLS or tok[1] not in "12345":
            raise ValueError(f"bad cell {tok!r}: use A1..E5 (column letter, row number)")
        cells.append((int(tok[1]) - 1) * SIZE + COLS.index(tok[0]))
    lo, hi = PATTERN_LEN
    if not lo <= len(cells) <= hi:
        raise ValueError(f"pattern must have {lo}-{hi} cells")
    return cells


def cell_name(i: int) -> str:
    return f"{COLS[i % SIZE]}{i // SIZE + 1}"


def render(grid: str | None = None, pattern: list[int] | None = None) -> str:
    lines = ["    " + "   ".join(COLS)]
    for r in range(SIZE):
        row = []
        for c in range(SIZE):
            i = r * SIZE + c
            if pattern is not None:
                row.append(str(pattern.index(i) + 1) if i in pattern else "·")
            else:
                row.append(grid[i])
        lines.append(f"{r + 1}   " + "   ".join(row))
    return "\n".join(lines)


def make_grid() -> str:
    digits = [d for d in range(10) for _ in range(2)]
    extra = list(range(10))
    secrets.SystemRandom().shuffle(extra)
    digits += extra[: SIZE * SIZE - 20]
    secrets.SystemRandom().shuffle(digits)
    return "".join(map(str, digits))


class Secret:
    def __init__(self, arn: str):
        self.arn = arn
        self.sm = boto3.client("secretsmanager")

    def get(self) -> dict:
        try:
            return json.loads(self.sm.get_secret_value(SecretId=self.arn)["SecretString"])
        except self.sm.exceptions.ResourceNotFoundException:
            return {}  # secret exists but has no value yet

    def merge(self, **fields) -> None:
        value = self.get() | fields
        self.sm.put_secret_value(SecretId=self.arn, SecretString=json.dumps(value))


def cmd_set_credentials(args) -> None:
    s = Secret(args.secret or tf_output("auth_secret_arn"))
    if args.pattern_only and args.passphrase_only:
        sys.exit("--pattern-only and --passphrase-only are exclusive")
    if not args.pattern_only:
        p1 = getpass.getpass("New passphrase: ")
        if len(p1) < MIN_PASSPHRASE:
            sys.exit(f"passphrase must be at least {MIN_PASSPHRASE} characters")
        if getpass.getpass("Repeat: ") != p1:
            sys.exit("passphrases differ")
    if args.passphrase_only:
        s.merge(passphrase=scrypt_record(p1))
        print("Stored. The Lambda picks it up within 5 minutes (or on its next cold start).")
        return
    print(
        "\nGrid pattern: an ORDERED list of 4-8 cells, e.g. 'A1 E1 E5 A5 C3'.\n"
        "Columns A-E left to right, rows 1-5 top to bottom. Cells may repeat.\n"
        "Pick a shape you can recall without writing it down; avoid a full row/column.\n"
    )
    print(render(grid="·" * 25))
    # getpass so the pattern doesn't end up in terminal scrollback.
    try:
        pattern = parse_pattern(getpass.getpass("\nPattern (hidden): "))
    except ValueError as e:
        sys.exit(str(e))
    print("\nYour pattern (numbers = order):\n")
    print(render(pattern=pattern))
    if input("\nStore this? [y/N] ").strip().lower() != "y":
        sys.exit("aborted")
    fields = {"pattern": pattern}
    if not args.pattern_only:
        fields["passphrase"] = scrypt_record(p1)
    s.merge(**fields)
    print("Stored. The Lambda picks it up within 5 minutes (or on its next cold start).")


def cmd_push_key(args) -> None:
    pem = Path(args.pem).read_text()
    if "PRIVATE KEY" not in pem:
        sys.exit("not a private key PEM")
    Secret(args.secret or tf_output("auth_secret_arn")).merge(cf_private_key_pem=pem)
    print("Signing key stored.")
    if args.shred:
        Path(args.pem).unlink()
        print(f"Deleted {args.pem}.")
    else:
        print(f"Consider deleting {args.pem}; the secret is now the only copy needed.")


def cmd_show_pattern(args) -> None:
    value = Secret(args.secret or tf_output("auth_secret_arn")).get()
    if "pattern" not in value:
        sys.exit("no pattern stored")
    print(render(pattern=value["pattern"]))
    print("\n" + " ".join(cell_name(i) for i in value["pattern"]))


def cmd_practice(args) -> None:
    value = Secret(args.secret or tf_output("auth_secret_arn")).get()
    pattern = value.get("pattern") or sys.exit("no pattern stored")
    while True:
        grid = make_grid()
        print("\n" + render(grid=grid))
        got = input("\nCode (empty to quit): ").strip().replace(" ", "")
        if not got:
            return
        want = "".join(grid[i] for i in pattern)
        print("✓ correct" if got == want else f"✗ expected {want}")


def cmd_unlock(args) -> None:
    table = args.table or tf_output("auth_table")
    boto3.client("dynamodb").delete_item(TableName=table, Key={"pk": {"S": "lock"}})
    print("Lockout cleared.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--secret", help="auth secret ARN (default: terraform output)")
    ap.add_argument("--table", help="auth table name (default: terraform output)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("set-credentials")
    p.add_argument("--pattern-only", action="store_true", help="change the grid pattern, keep the passphrase")
    p.add_argument("--passphrase-only", action="store_true", help="change the passphrase, keep (or skip) the pattern")
    p.set_defaults(fn=cmd_set_credentials)

    p = sub.add_parser("push-key")
    p.add_argument("pem")
    p.add_argument("--shred", action="store_true", help="delete the local PEM after upload")
    p.set_defaults(fn=cmd_push_key)

    sub.add_parser("show-pattern").set_defaults(fn=cmd_show_pattern)
    sub.add_parser("practice").set_defaults(fn=cmd_practice)
    sub.add_parser("unlock").set_defaults(fn=cmd_unlock)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
