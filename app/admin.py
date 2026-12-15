"""Local operator commands. Run inside the deployment's trusted terminal."""

import argparse

from .store import create, db, grant, init


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["invite", "list", "reissue", "disable", "erase"])
    parser.add_argument("account", nargs="?")
    args = parser.parse_args()
    init()
    with db() as conn:
        if args.operation == "list":
            for row in conn.execute("SELECT id,active FROM account WHERE demo=0 ORDER BY created"):
                print(row["id"], "active" if row["active"] else "disabled")
            return
        if args.operation == "invite":
            uid = create(conn)
            print("Account", uid)
        else:
            uid = args.account
            if not conn.execute("SELECT 1 FROM account WHERE id=? AND demo=0", (uid,)).fetchone():
                parser.error("A valid non-demo account is required")
            conn.execute("DELETE FROM grant_key WHERE account=?", (uid,))
            if args.operation == "disable":
                conn.execute("UPDATE account SET active=0 WHERE id=?", (uid,))
                return
            if args.operation == "erase":
                conn.execute("DELETE FROM account WHERE id=?", (uid,))
                return
            conn.execute("UPDATE account SET active=1 WHERE id=?", (uid,))
        print("Single-use invitation (15 min)", grant(conn, uid, "invite", 900))


if __name__ == "__main__":
    main()
