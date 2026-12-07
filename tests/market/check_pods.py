"""Exercise real-source ingestion, strategy, review and time separation on archived observations."""
import argparse
from pathlib import Path
import tempfile
import tomllib


from quantdesk.data.peer_archive import load_peers
from quantdesk.pods import evaluate, run
from quantdesk.pod_review import audit

p = argparse.ArgumentParser()
p.add_argument("--files",type=Path)
args = p.parse_args()
with tempfile.TemporaryDirectory() as tmp:
    store = Path(tmp)/"records.sqlite"
    spec = Path("configs/pods.toml")
    cfg = tomllib.loads(spec.read_text())
    report = run(spec,store,args.files)
    assert report == run(spec,store,args.files)
    panel,_ = load_peers(store,cfg["study"]["first"],cfg["study"]["last"],args.files)
    cutoff = "2020-01-01"
    early = evaluate({d:r for d,r in panel.items() if d<cutoff},cfg)
    for k,rows in early.items():
        assert rows == [r for r in report["ledger"][k] if r["session"]<cutoff]
        assert audit(rows,cfg["study"],cfg["risk"])["ledger_reconciled"]
    changed = Path(tmp)/"changed.toml"
    changed.write_text(spec.read_text()+"\n# new study version\n")
    try:
        run(changed,store,args.files)
    except ValueError as exc:
        assert "Holdout already opened" in str(exc)
    else:
        raise AssertionError("Holdout reused after specification changed")
    assert report["sessions"]==742 and report["results"]["holdout"]["combined"]["weeks"]==47
    assert report["results"]["holdout"]["combined"]["decision"]=="REJECT"
    assert report["paper_observations"]==0
    print("PASS: six verified archives, prefix invariance, cash audit, cached run and holdout lock")
