"""Register the ``brain keystore`` verbs (host-only: not in ``VM_ALLOWED``)."""

from __future__ import annotations


def add_parser(sub) -> None:
    sp = sub.add_parser(
        "keystore",
        help="HOST: where each key lives (status), and the attended move into the key files (migrate), ADR-0017. Never prints key material",
    )
    verbs = sp.add_subparsers(dest="keystore_cmd", required=True)
    status = verbs.add_parser("status", help="read-only: source, key file and permissions per key")
    migrate = verbs.add_parser(
        "migrate", help="import both keys into their key files and check them; deletes nothing")
    for verb in (status, migrate):
        verb.add_argument("--json", action="store_true")
        verb.add_argument("--manifest", action="append", default=[], metavar="PATH",
                          help="a backup manifest to account for (repeatable)")
    migrate.add_argument("--audit-log", action="append", default=[], metavar="VAULT=PATH",
                         help="confirm a registered vault's audit log (repeatable)")
