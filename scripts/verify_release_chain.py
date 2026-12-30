"""Cross-check all receipts from one protected-main Space publication, offline."""
import json
import re
import sys
from pathlib import Path

if __package__:
    from .verify_hf_release_evidence import validate_publication_files
else:
    from verify_hf_release_evidence import validate_publication_files

TARGET = "SZLHOLDINGS/llm-router-live"
REPO = "szl-holdings/szl-router"


def _valid_revision(value):
    return isinstance(value, str) and value != "0" * 40 and re.fullmatch("[0-9a-f]{40}", value) is not None


def verify(source, upload, convergence, parity):
    pub = upload["published_revision"]
    obs = convergence["observation"]
    release = parity["publication"]
    live = parity["runtime"]
    identities = (
        upload["observed_revision"], obs["publication_revision"], obs["runtime_revision"],
        release["revision"], parity["deployment"]["runtime_revision"], live["attested_hf_revision"],
    )
    if not _valid_revision(pub) or any(r != pub for r in identities):
        raise ValueError("Hub upload, convergence, parity and attestation must share a revision")
    revisions = (
        upload["source_revision"], parity["source"]["revision"],
        parity["source"]["checkout_revision"], live["attested_source_revision"],
    )
    if not _valid_revision(source) or any(r != source for r in revisions):
        raise ValueError("Source changed during publication")
    if not (
        upload["schema"] == "szl.router-flagship-publication/v1"
        and convergence["schema"] == "szl.hf-runtime-convergence/v1"
        and parity["schema"] == "szl.hf-publication-runtime-parity/v1"
        and upload["repo_id"] == convergence["repo_id"] == release["space"] == TARGET
        and upload["source_repository"] == parity["source"]["repository"] == REPO
        and upload["private"] is False
        and convergence["status"] == "CONVERGED" and obs["stage"] == "RUNNING"
        and parity["verdict"] == "ACCEPTED" and release["revision_state"] == "EXACT_STABLE"
        and live["readiness_http_status"] == 200
    ):
        raise ValueError("Publication receipt target or status mismatch")
    if upload.get("restart_requested") is not True:
        raise ValueError("Publisher must confirm it requested a restart")
    validate_publication_files(release)
    # The parity file list covers source blobs. Its total also includes the
    # generated binding, whose exact bytes the producer verifies separately.
    verified = upload.get("verified_files")
    if (type(verified) is not int or verified != release["expected_files"] or release["files_checked"] < 1
            or release.get("source_binding_state") != "ALIGNED" or release.get("bytes_state") != "ALIGNED"
            or release.get("output_set_state") != "EXACT"):
        raise ValueError("Publisher and parity must verify the same complete Space release")
    return {"source_revision": source, "published_revision": pub, "repo_id": TARGET,
            "schema": "szl.router-release-chain/v1", "verdict": "ACCEPTED"}


if __name__ == "__main__":
    paths = ("router-flagship-publication.json", "hf-runtime-convergence.json",
             "hf-space-parity-evidence.json")
    receipts = [json.loads(Path(p).read_bytes()) for p in paths]
    print(json.dumps(verify(sys.argv[1], *receipts), sort_keys=True))
