#!/usr/bin/env python3
"""Verify the central Windows Authenticode signing artifact and stage its bytes.

The Windows CLI is signed by the central reusable service
(miyako/4d-windows-signing) inside the same Publish run. This script
verifies the exact returned artifact against this run, the immutable
central workflow revision and the fixed publisher profile before the
signed executable may replace the CI-built bytes. The pre-sign assembly
manifest is never rewritten; the signed transformation is bound by the
shipped central evidence and build/windows-signing-status.json.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.request

from build_provenance import commit, sha256, source_digest
from ci_config import ROOT, TARGETS, load_config
from package_component import validate_resources

OWNER_ID = "1725068"
REPOSITORY_ID = "1445137052"
CALLER_WORKFLOW = "miyako/spooler-monitor/.github/workflows/publish.yml@refs/heads/main"
CENTRAL_WORKFLOW = (
    "miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
    "@003744db9d8edced2730d79ad3282e450ecf9b38"
)
CENTRAL_POLICY = "miyako/4d-windows-signing@refs/heads/main"
PUBLISHER_SUBJECT = (
    "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
    "L=渋谷区, S=Tokyo-to, C=JP"
)
PROFILE_EKU = "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369"
SIGNER_ROOT_SHA256 = "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270"
TIMESTAMP_ROOT_SHA256 = SIGNER_ROOT_SHA256


def _fail(message):
    raise ValueError(message)


def _normalize_digest(value):
    match = re.fullmatch(r"(?:sha256:)?([0-9a-fA-F]{64})", str(value or ""))
    if match is None:
        _fail("SHA-256 digest is missing or malformed")
    return match.group(1).lower()


def _get_json(api_url, token, endpoint):
    request = urllib.request.Request(
        api_url.rstrip("/") + endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def is_pe(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    optional_magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and optional_magic == 0x20B


def windows_binary(root, config):
    return (Path(root) / "component" / config["repository"] / "Resources" / "bin"
            / "Windows" / (config["cli"] + ".exe"))


def evidence_target(root, config):
    return windows_binary(root, config).with_suffix(".exe.signing-evidence.json")


def validate_evidence(evidence, config):
    """Structural validation of the central evidence document (no GitHub access)."""
    if not isinstance(evidence, dict) or not isinstance(evidence.get("source"), dict):
        _fail("Central evidence source metadata is malformed")
    repository = "miyako/" + config["repository"]
    source = evidence["source"]
    if (
        evidence.get("schema_version") != 1
        or source.get("repository") != repository
        or str(source.get("repository_id")) != REPOSITORY_ID
        or str(source.get("owner_id")) != OWNER_ID
        or source.get("workflow_ref") != CALLER_WORKFLOW
        or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
        or source.get("ref") != "refs/heads/main"
        or source.get("event") != "workflow_dispatch"
        or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("commit", "")))
        or not re.fullmatch(r"[1-9][0-9]*", str(source.get("run_id", "")))
        or not re.fullmatch(r"[1-9][0-9]*", str(source.get("run_attempt", "")))
        or not re.fullmatch(r"[1-9][0-9]*", str(source.get("artifact_id", "")))
        or source.get("policy_ref") != CENTRAL_POLICY
        or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))
    ):
        _fail("Central evidence does not bind the expected caller, run or policy")
    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        _fail("Central evidence does not contain exactly one approved PE file")
    item = files[0]
    if not isinstance(item, dict) or not isinstance(item.get("signature"), dict):
        _fail("Central PE signature evidence is malformed")
    if item.get("path") != config["cli"] + ".exe":
        _fail("Central evidence names an unexpected executable")
    signature = item["signature"]
    if (
        not _normalize_digest(item.get("original_sha256"))
        or not _normalize_digest(item.get("signed_sha256"))
        or item["original_sha256"].lower() == item["signed_sha256"].lower()
        or signature.get("valid") is not True
        or signature.get("timestamped") is not True
        or signature.get("subject") != PUBLISHER_SUBJECT
        or signature.get("profile_eku") != PROFILE_EKU
        or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
        or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256
    ):
        _fail("Central Authenticode evidence failed verification")
    return item


def _verify_run(run, expected):
    if not isinstance(run, dict) or not isinstance(run.get("repository"), dict):
        _fail("GitHub run metadata is malformed")
    if (
        str(run.get("id")) != expected["run_id"]
        or run.get("run_attempt") != int(expected["run_attempt"])
        or run.get("event") != "workflow_dispatch"
        or run.get("path") != ".github/workflows/publish.yml"
        or run.get("head_branch") != "main"
        or run.get("head_sha") != expected["head_sha"]
        or str((run.get("repository") or {}).get("id")) != REPOSITORY_ID
    ):
        _fail("Current run is not the expected manual main Publish run")


def _verify_artifact_metadata(artifact, expected, name, artifact_id, digest):
    if not isinstance(artifact, dict) or not isinstance(artifact.get("workflow_run"), dict):
        _fail("GitHub artifact metadata is malformed")
    workflow_run = artifact.get("workflow_run") or {}
    if (
        str(artifact.get("id")) != artifact_id
        or artifact.get("expired")
        or artifact.get("name") != name
        or _normalize_digest(artifact.get("digest")) != _normalize_digest(digest)
        or str(workflow_run.get("id")) != expected["run_id"]
        or workflow_run.get("head_sha") != expected["head_sha"]
        or str(workflow_run.get("repository_id")) != REPOSITORY_ID
    ):
        _fail("Artifact metadata does not match this run and reusable-workflow output")


def _verify_artifact_files(root, expected, config):
    root = Path(root)
    executable = config["cli"] + ".exe"
    if not root.is_dir():
        _fail("Signed artifact download directory is missing")
    if any(path.is_symlink() for path in root.rglob("*")):
        _fail("Signed artifact contains a symbolic link")
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != {"evidence.json", f"original/{executable}", f"signed/{executable}"}:
        _fail(f"Signed artifact has an unexpected file layout: {sorted(actual)}")
    evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
    source = evidence.get("source") or {}
    if (
        evidence.get("schema_version") != 1
        or source.get("repository") != "miyako/" + config["repository"]
        or str(source.get("repository_id")) != REPOSITORY_ID
        or str(source.get("owner_id")) != OWNER_ID
        or source.get("workflow_ref") != expected["workflow_ref"]
        or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
        or source.get("ref") != "refs/heads/main"
        or source.get("event") != "workflow_dispatch"
        or source.get("commit") != expected["head_sha"]
        or str(source.get("run_id")) != expected["run_id"]
        or str(source.get("run_attempt")) != expected["run_attempt"]
        or str(source.get("artifact_id")) != expected["unsigned_artifact_id"]
        or _normalize_digest(source.get("artifact_sha256"))
        != _normalize_digest(expected["unsigned_artifact_digest"])
        or source.get("policy_ref") != CENTRAL_POLICY
        or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))
    ):
        _fail("Central evidence does not bind the expected caller, run, policy or unsigned artifact")
    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        _fail("Central evidence does not contain exactly one approved PE file")
    item = files[0]
    if not isinstance(item, dict) or not isinstance(item.get("signature"), dict):
        _fail("Central PE signature evidence is malformed")
    if item.get("path") != executable:
        _fail("Central evidence names an unexpected executable")
    original = (root / "original" / executable).read_bytes()
    signed = (root / "signed" / executable).read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    signed_hash = hashlib.sha256(signed).hexdigest()
    signature = item["signature"]
    if (
        not is_pe(original)
        or not is_pe(signed)
        or _normalize_digest(item.get("original_sha256")) != original_hash
        or _normalize_digest(item.get("signed_sha256")) != signed_hash
        or original_hash == signed_hash
        or signature.get("valid") is not True
        or signature.get("timestamped") is not True
        or signature.get("subject") != PUBLISHER_SUBJECT
        or signature.get("profile_eku") != PROFILE_EKU
        or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
        or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256
    ):
        _fail("Signed executable bytes or central Authenticode evidence failed verification")
    return evidence, original, signed, original_hash, signed_hash


def expected_context(config):
    required = ("GITHUB_REPOSITORY", "GITHUB_API_URL", "GH_TOKEN", "GITHUB_RUN_ID",
                "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "GITHUB_WORKFLOW_REF",
                "UNSIGNED_ARTIFACT_ID", "UNSIGNED_ARTIFACT_DIGEST",
                "SIGNED_ARTIFACT_ID", "SIGNED_ARTIFACT_DIGEST")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        _fail("missing signing verification environment: " + ", ".join(missing))
    if os.environ["GITHUB_REPOSITORY"] != "miyako/" + config["repository"]:
        _fail("Workflow is running in an unexpected repository")
    if os.environ["GITHUB_WORKFLOW_REF"] != CALLER_WORKFLOW:
        _fail("Workflow is not running from the allowlisted Publish workflow")
    return {
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "head_sha": os.environ["GITHUB_SHA"],
        "workflow_ref": os.environ["GITHUB_WORKFLOW_REF"],
        "unsigned_artifact_id": os.environ["UNSIGNED_ARTIFACT_ID"],
        "unsigned_artifact_digest": os.environ["UNSIGNED_ARTIFACT_DIGEST"],
        "signed_artifact_id": os.environ["SIGNED_ARTIFACT_ID"],
        "signed_artifact_digest": os.environ["SIGNED_ARTIFACT_DIGEST"],
    }


def verify_staged_inputs(root, config):
    """Fail before upload unless the staged Windows bytes are exactly CI-built."""
    root = Path(root)
    component = root / "component" / config["repository"]
    mac, windows = validate_resources(component, config["cli"])
    base = component / "Resources" / "bin"
    status = json.loads((base / "assembly-manifest.json").read_text(encoding="utf-8"))
    if (status.get("schema") != 1 or status.get("phase") != "pre-sign"
            or status.get("commit") != commit(root)
            or status.get("source_sha256") != source_digest(root)):
        _fail("stale pre-sign assembly provenance")
    if status.get("resources") != {path.relative_to(base).as_posix(): sha256(path)
                                   for path in (mac, windows)}:
        _fail("pre-sign resource hashes mismatch")
    native = status.get("native", {})
    if set(native) != set(TARGETS):
        _fail("all native pre-sign manifests are required")
    for target in TARGETS:
        item = native.get(target, {})
        if (item.get("target") != target or item.get("commit") != commit(root)
                or item.get("source_sha256") != source_digest(root)
                or item.get("execution") != "passed"
                or not re.fullmatch(r"[a-f0-9]{64}", item.get("binary_sha256", ""))):
            _fail("native execution/provenance missing: " + target)
    if native["windows-x64"]["binary_sha256"] != sha256(windows):
        _fail("staged Windows executable does not match its native build manifest")
    return mac, windows, status


def stage(root, artifact_dir):
    root = Path(root).resolve()
    config = load_config(root, initialized=True,
                         repository=os.environ.get("GITHUB_REPOSITORY"))
    expected = expected_context(config)
    verify_staged_inputs(root, config)
    run = _get_json(os.environ["GITHUB_API_URL"], os.environ["GH_TOKEN"],
                    f"/repos/miyako/{config['repository']}/actions/runs/{expected['run_id']}")
    _verify_run(run, expected)
    unsigned = _get_json(os.environ["GITHUB_API_URL"], os.environ["GH_TOKEN"],
                         f"/repos/miyako/{config['repository']}/actions/artifacts/"
                         f"{expected['unsigned_artifact_id']}")
    _verify_artifact_metadata(unsigned, expected,
                              f"windows-unsigned-{expected['run_id']}-{expected['run_attempt']}",
                              expected["unsigned_artifact_id"], expected["unsigned_artifact_digest"])
    signed = _get_json(os.environ["GITHUB_API_URL"], os.environ["GH_TOKEN"],
                       f"/repos/miyako/{config['repository']}/actions/artifacts/"
                       f"{expected['signed_artifact_id']}")
    _verify_artifact_metadata(signed, expected,
                              f"windows-signed-{expected['run_id']}-{expected['run_attempt']}",
                              expected["signed_artifact_id"], expected["signed_artifact_digest"])
    evidence, original, signed_bytes, original_hash, signed_hash = _verify_artifact_files(
        artifact_dir, expected, config)
    staged = windows_binary(root, config)
    if sha256(staged) != original_hash or staged.read_bytes() != original:
        _fail("staged Windows executable is not the exact CI bytes sent to the signer")
    evidence_bytes = (Path(artifact_dir) / "evidence.json").read_bytes()
    signed_hash = hashlib.sha256(signed_bytes).hexdigest()
    item = validate_evidence(evidence, config)
    if _normalize_digest(item["signed_sha256"]) != signed_hash:
        _fail("signed executable differs from the evidence document")
    staged.write_bytes(signed_bytes)
    staged.chmod(0o755)
    target = evidence_target(root, config)
    target.write_bytes(evidence_bytes)
    target.chmod(0o644)
    status = {
        "schema": 1, "result": "passed", "repository": config["repository"],
        "cli": config["cli"], "commit": commit(root),
        "dispatch_commit": expected["head_sha"], "run_id": expected["run_id"],
        "run_attempt": expected["run_attempt"],
        "caller_workflow_ref": CALLER_WORKFLOW,
        "service_workflow_ref": CENTRAL_WORKFLOW, "policy_ref": CENTRAL_POLICY,
        "policy_sha": evidence["source"]["policy_sha"],
        "unsigned": {"artifact_id": expected["unsigned_artifact_id"],
                     "artifact_sha256": _normalize_digest(expected["unsigned_artifact_digest"]),
                     "binary_sha256": original_hash},
        "signed": {"artifact_id": expected["signed_artifact_id"],
                   "artifact_sha256": _normalize_digest(expected["signed_artifact_digest"]),
                   "binary_sha256": signed_hash},
        "evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
        "signature": {key: item["signature"][key] for key in
                      ("valid", "timestamped", "subject", "profile_eku",
                       "signer_root_sha256", "timestamp_root_sha256")},
    }
    status_path = root / "build" / "windows-signing-status.json"
    if any(path.is_symlink() for path in (status_path, *status_path.parents)):
        _fail("Windows signing status path must not traverse symlinks")
    status_path.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    print("Staged centrally signed Windows executable:", signed_hash, flush=True)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--artifact-dir", type=Path,
                        help="downloaded central signed artifact (evidence.json, original/, signed/)")
    parser.add_argument("--verify-unsigned", action="store_true",
                        help="validate pre-sign staged provenance before uploading the unsigned exe")
    args = parser.parse_args()
    try:
        if args.verify_unsigned:
            config = load_config(args.root, initialized=True,
                                 repository=os.environ.get("GITHUB_REPOSITORY"))
            verify_staged_inputs(args.root, config)
            print("pre-sign Windows provenance verified", flush=True)
        elif args.artifact_dir:
            stage(args.root, args.artifact_dir)
        else:
            _fail("--artifact-dir or --verify-unsigned is required")
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError,
            urllib.error.URLError) as error:
        parser.exit(1, f"windows signing failed: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
