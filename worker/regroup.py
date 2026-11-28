"""Release unlabeled face clusters so the worker regroups them with current settings."""
import argparse
import json
from pathlib import Path

from contracts import connect, data_root, transaction

from .models import FACE_VERSION


def regroup(db):
    # Keep reviewed cluster identities and corrected faces intact.
    with transaction(db):
        released = db.execute(
            """UPDATE faces SET cluster_id=NULL WHERE model_version=? AND cluster_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM cluster_person cp WHERE cp.cluster_id=faces.cluster_id)
               AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews r WHERE r.cluster_id=faces.cluster_id)
               AND NOT EXISTS (SELECT 1 FROM face_suggestion_undo u WHERE u.cluster_id=faces.cluster_id)
               AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=faces.id)""",
            (FACE_VERSION,)).rowcount
        removed = db.execute(
            """DELETE FROM face_clusters WHERE NOT EXISTS (SELECT 1 FROM faces f WHERE f.cluster_id=face_clusters.id)
               AND NOT EXISTS (SELECT 1 FROM cluster_person cp WHERE cp.cluster_id=face_clusters.id)
               AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews r WHERE r.cluster_id=face_clusters.id)
               AND NOT EXISTS (SELECT 1 FROM face_suggestion_undo u WHERE u.cluster_id=face_clusters.id)""").rowcount
    return {"faces_released": released, "clusters_removed": removed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=data_root())
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    db = connect("worker", args.db or args.root / "db" / "photos.sqlite")
    try:
        print(json.dumps(regroup(db)))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
