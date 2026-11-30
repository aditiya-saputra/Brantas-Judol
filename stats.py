"""Generate stats.json from ct.db and domain.txt."""
import argparse, json, os, sqlite3

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", default="ct.db")
    p.add_argument("--domains", default="domain.txt")
    p.add_argument("--state", default="grab-state.json")
    p.add_argument("--out", default="stats.json")
    a = p.parse_args()

    con = sqlite3.connect(a.db)
    ct_logs, last_updated = con.execute(
        "SELECT COUNT(*), COALESCE(MAX(updated_at),0) FROM cursors"
    ).fetchone()
    con.close()

    with open(a.domains) as f:
        domains_listed = sum(1 for _ in f)

    # Entri asli yang dibaca grab.py, ditulis ke grab-state.json oleh run grab.
    # ponytail: sum(tail_index) bukan cakupan -- re-anchor melompat ke ujung
    # tree. Ganti perkiraan ini hanya jika grab berhenti menulis state.
    ct_entries = 0
    if os.path.exists(a.state):
        try:
            with open(a.state) as f:
                ct_entries = int(json.load(f).get("entries", 0))
        except (OSError, ValueError, TypeError):
            ct_entries = 0

    with open(a.out, "w") as f:
        json.dump({
            "ct_entries_scanned": ct_entries,
            "domains_listed": domains_listed,
            "ct_logs_monitored": ct_logs,
            "last_updated": last_updated,
        }, f, indent=2)
    print(f"stats.json: {ct_entries} entries, {domains_listed} domains, {ct_logs} logs")

if __name__ == "__main__":
    main()
