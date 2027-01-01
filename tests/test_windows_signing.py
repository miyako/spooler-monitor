"""Central Windows Authenticode signing contracts; GitHub access is mocked."""
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sign_release as signing
import windows_signing as central
import test_delivery
from build_provenance import commit, sha256, source_digest
from test_delivery import synthetic_pe

REPOSITORY_ID = "1445137052"
RUN_ID = "1234567890"
ATTEMPT = "1"
SHA = "c" * 40
POLICY_SHA = "e" * 40
UNSIGNED_ARTIFACT_ID = "1001"
SIGNED_ARTIFACT_ID = "2002"
UNSIGNED_DIGEST = "d" * 64
SIGNED_DIGEST = "f" * 64


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def evidence_document(config, original, signed, *, workflow_ref=central.CALLER_WORKFLOW,
                      commit=SHA, run_id=RUN_ID, run_attempt=ATTEMPT,
                      unsigned_artifact_id=UNSIGNED_ARTIFACT_ID,
                      unsigned_digest=UNSIGNED_DIGEST, policy_sha=POLICY_SHA):
    return {
        "schema_version": 1,
        "source": {
            "repository": "miyako/" + config["repository"],
            "repository_id": REPOSITORY_ID,
            "owner_id": central.OWNER_ID,
            "workflow_ref": workflow_ref,
            "service_workflow_ref": central.CENTRAL_WORKFLOW,
            "ref": "refs/heads/main",
            "event": "workflow_dispatch",
            "commit": commit,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "artifact_id": unsigned_artifact_id,
            "artifact_sha256": unsigned_digest,
            "policy_ref": central.CENTRAL_POLICY,
            "policy_sha": policy_sha,
        },
        "files": [{
            "path": config["cli"] + ".exe",
            "original_sha256": original,
            "signed_sha256": signed,
            "signature": {
                "valid": True, "timestamped": True, "subject": central.PUBLISHER_SUBJECT,
                "profile_eku": central.PROFILE_EKU,
                "signer_root_sha256": central.SIGNER_ROOT_SHA256,
                "timestamp_root_sha256": central.TIMESTAMP_ROOT_SHA256,
            },
        }],
    }


def artifact_directory(root, config, original, signed, evidence):
    """Reproduce the exact central artifact layout the reusable workflow uploads."""
    directory = Path(root) / "build" / "windows-signed"
    if directory.exists():
        for path in sorted(directory.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
    executable = config["cli"] + ".exe"
    (directory / "original").mkdir(parents=True)
    (directory / "signed").mkdir()
    (directory / "original" / executable).write_bytes(original)
    (directory / "signed" / executable).write_bytes(signed)
    (directory / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n",
                                             encoding="utf-8")
    return directory


def signing_status(config, root, *, original_hash, signed_hash, evidence_bytes):
    return {
        "schema": 1, "result": "passed", "repository": config["repository"],
        "cli": config["cli"], "commit": commit(root), "dispatch_commit": SHA,
        "run_id": RUN_ID, "run_attempt": ATTEMPT,
        "caller_workflow_ref": central.CALLER_WORKFLOW,
        "service_workflow_ref": central.CENTRAL_WORKFLOW,
        "policy_ref": central.CENTRAL_POLICY, "policy_sha": POLICY_SHA,
        "unsigned": {"artifact_id": UNSIGNED_ARTIFACT_ID,
                     "artifact_sha256": UNSIGNED_DIGEST, "binary_sha256": original_hash},
        "signed": {"artifact_id": SIGNED_ARTIFACT_ID,
                   "artifact_sha256": SIGNED_DIGEST, "binary_sha256": signed_hash},
        "evidence_sha256": digest_bytes(evidence_bytes),
        "signature": dict(evidence_document(config, original_hash, signed_hash)
                          ["files"][0]["signature"]),
    }


def stage_signed(fixture, config, *, signed_bytes=None):
    """Replace the fixture's Windows executable with centrally signed bytes."""
    unsigned = fixture.windows.read_bytes()
    original_hash = sha256(fixture.windows)
    signed = synthetic_pe() + b"authenticode" if signed_bytes is None else signed_bytes
    signed_hash = digest_bytes(signed)
    evidence = evidence_document(config, original_hash, signed_hash)
    evidence_bytes = (json.dumps(evidence, indent=2) + "\n").encode("utf-8")
    artifact_directory(fixture.root, config, unsigned, signed, evidence)
    fixture.windows.write_bytes(signed)
    fixture.windows.chmod(0o755)
    target = central.evidence_target(fixture.root, config)
    target.write_bytes(evidence_bytes)
    target.chmod(0o644)
    (fixture.root / "build" / "windows-signing-status.json").write_text(
        json.dumps(signing_status(config, fixture.root,
                                  original_hash=original_hash,
                                  signed_hash=signed_hash,
                                  evidence_bytes=evidence_bytes), indent=2) + "\n",
        encoding="utf-8")
    return {"evidence": evidence, "original": unsigned, "signed": signed,
            "original_hash": original_hash, "signed_hash": signed_hash}


def workflow_metadata(name, artifact_id, artifact_digest):
    return {"id": int(artifact_id), "expired": False, "name": name,
            "digest": "sha256:" + artifact_digest,
            "workflow_run": {"id": int(RUN_ID), "head_sha": SHA,
                             "repository_id": int(REPOSITORY_ID)}}


class StageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_delivery.DeliveryTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.config = self.fixture.config
        digest = source_digest(self.fixture.root)
        self.provenance = {
            "schema": 1, "phase": "pre-sign", "commit": commit(self.fixture.root),
            "source_sha256": digest,
            "resources": {"macOS/" + self.config["cli"]: sha256(self.fixture.mac),
                          "Windows/" + self.config["cli"] + ".exe":
                              sha256(self.fixture.windows)},
            "native": {target: {"target": target, "commit": commit(self.fixture.root),
                                "source_sha256": digest, "execution": "passed",
                                "binary_sha256": "a" * 64}
                       for target in signing.TARGETS}}
        self.provenance["native"]["windows-x64"]["binary_sha256"] = \
            self.provenance["resources"]["Windows/" + self.config["cli"] + ".exe"]
        (self.fixture.component / "Resources/bin/assembly-manifest.json").write_text(
            json.dumps(self.provenance), encoding="utf-8")

    def stage(self, *, original_bytes=None):
        unsigned = self.fixture.windows.read_bytes() if original_bytes is None \
            else original_bytes
        signed = synthetic_pe() + b"authenticode"
        evidence = evidence_document(self.config, digest_bytes(unsigned),
                                     digest_bytes(signed))
        artifact_directory(self.fixture.root, self.config, unsigned, signed, evidence)
        environment = {
            "GITHUB_REPOSITORY": "miyako/" + self.config["repository"],
            "GITHUB_API_URL": "https://api.github.com", "GH_TOKEN": "token",
            "GITHUB_RUN_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": ATTEMPT, "GITHUB_SHA": SHA,
            "GITHUB_WORKFLOW_REF": central.CALLER_WORKFLOW,
            "UNSIGNED_ARTIFACT_ID": UNSIGNED_ARTIFACT_ID,
            "UNSIGNED_ARTIFACT_DIGEST": UNSIGNED_DIGEST,
            "SIGNED_ARTIFACT_ID": SIGNED_ARTIFACT_ID,
            "SIGNED_ARTIFACT_DIGEST": SIGNED_DIGEST,
        }

        def api(api_url, token, endpoint):
            self.assertEqual(api_url, "https://api.github.com")
            self.assertEqual(token, "token")
            if "/actions/runs/" in endpoint:
                return {"id": int(RUN_ID), "run_attempt": 1, "event": "workflow_dispatch",
                        "path": ".github/workflows/publish.yml", "head_branch": "main",
                        "head_sha": SHA, "repository": {"id": int(REPOSITORY_ID)}}
            if UNSIGNED_ARTIFACT_ID in endpoint:
                return workflow_metadata(
                    f"windows-unsigned-{RUN_ID}-{ATTEMPT}",
                    UNSIGNED_ARTIFACT_ID, UNSIGNED_DIGEST)
            return workflow_metadata(
                f"windows-signed-{RUN_ID}-{ATTEMPT}", SIGNED_ARTIFACT_ID, SIGNED_DIGEST)

        with patch.dict(os.environ, environment, clear=True), \
                patch.object(central, "_get_json", side_effect=api):
            return central.stage(self.fixture.root,
                                 self.fixture.root / "build" / "windows-signed")

    def test_stage_replaces_bytes_and_writes_evidence_and_status(self):
        unsigned_hash = sha256(self.fixture.windows)
        result = self.stage()
        signed_hash = sha256(self.fixture.windows)
        self.assertNotEqual(signed_hash, unsigned_hash)
        self.assertTrue(central.is_pe(self.fixture.windows.read_bytes()))
        evidence = json.loads(central.evidence_target(self.fixture.root, self.config)
                              .read_text(encoding="utf-8"))
        self.assertEqual(evidence["files"][0]["signed_sha256"], signed_hash)
        self.assertEqual(result["unsigned"]["binary_sha256"], unsigned_hash)
        self.assertEqual(result["signed"]["binary_sha256"], signed_hash)
        status = json.loads((self.fixture.root / "build" /
                             "windows-signing-status.json").read_text(encoding="utf-8"))
        self.assertEqual(status, result)
        summary = signing.verify_windows_signature(self.fixture.root,
                                                   self.fixture.component, self.config)
        self.assertEqual(summary["signed"]["binary_sha256"], signed_hash)
        self.assertEqual(summary["unsigned"]["binary_sha256"], unsigned_hash)

    def test_stage_rejects_environment_and_mutation_before_writing(self):
        before = self.fixture.windows.read_bytes()
        environment = {
            "GITHUB_REPOSITORY": "miyako/" + self.config["repository"],
            "GITHUB_API_URL": "https://api.github.com", "GH_TOKEN": "token",
            "GITHUB_RUN_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": ATTEMPT, "GITHUB_SHA": SHA,
            "GITHUB_WORKFLOW_REF": central.CALLER_WORKFLOW,
            "UNSIGNED_ARTIFACT_ID": UNSIGNED_ARTIFACT_ID,
            "UNSIGNED_ARTIFACT_DIGEST": UNSIGNED_DIGEST,
            "SIGNED_ARTIFACT_ID": SIGNED_ARTIFACT_ID,
            "SIGNED_ARTIFACT_DIGEST": SIGNED_DIGEST,
        }
        for mutate in ("UNSIGNED_ARTIFACT_DIGEST", "SIGNED_ARTIFACT_ID",
                       "GITHUB_WORKFLOW_REF", "GH_TOKEN"):
            with self.subTest(env=mutate), \
                    patch.dict(os.environ, {key: value for key, value
                                            in environment.items() if key != mutate},
                               clear=True), \
                    patch.object(central, "_get_json", side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    central.stage(self.fixture.root,
                                  self.fixture.root / "build" / "windows-signed")
        self.assertEqual(self.fixture.windows.read_bytes(), before)
        self.assertFalse(central.evidence_target(self.fixture.root, self.config).exists())
        self.assertFalse((self.fixture.root / "build" /
                          "windows-signing-status.json").exists())

    def test_stage_rejects_staged_bytes_that_differ_from_the_original(self):
        pristine = self.fixture.windows.read_bytes()
        tampered = pristine + b"tampered"
        self.fixture.windows.write_bytes(tampered)
        manifest = (self.fixture.component / "Resources" / "bin" /
                    "assembly-manifest.json")
        stale = {**self.provenance,
                 "resources": {**self.provenance["resources"],
                               "Windows/" + self.config["cli"] + ".exe":
                                   digest_bytes(tampered)}}
        stale["native"]["windows-x64"] = {**stale["native"]["windows-x64"],
                                          "binary_sha256": digest_bytes(tampered)}
        manifest.write_text(json.dumps(stale), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "exact CI bytes"):
            self.stage(original_bytes=pristine)
        self.assertEqual(self.fixture.windows.read_bytes(), tampered)

    def test_verify_evidence_structure_fails_closed(self):
        document = evidence_document(self.config, "a" * 64, "b" * 64)
        self.assertEqual(central.validate_evidence(document, self.config)["path"],
                         self.config["cli"] + ".exe")
        mutations = (
            lambda d: {**d, "schema_version": 2},
            lambda d: {**d, "source": {**d["source"], "repository": "miyako/other"}},
            lambda d: {**d, "source": {**d["source"], "repository_id": "1"}},
            lambda d: {**d, "source": {**d["source"], "owner_id": "2"}},
            lambda d: {**d, "source": {**d["source"], "workflow_ref": "other"}},
            lambda d: {**d, "source": {**d["source"],
                                       "service_workflow_ref": "other"}},
            lambda d: {**d, "source": {**d["source"], "ref": "refs/heads/dev"}},
            lambda d: {**d, "source": {**d["source"], "event": "push"}},
            lambda d: {**d, "source": {**d["source"], "commit": "short"}},
            lambda d: {**d, "source": {**d["source"], "policy_sha": "short"}},
            lambda d: {**d, "source": {**d["source"], "policy_ref": "other"}},
            lambda d: {**d, "files": []},
            lambda d: {**d, "files": [{**d["files"][0], "path": "other.exe"}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "valid": False}}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "timestamped": False}}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "subject": "CN=Other"}}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "profile_eku": "1.2.3"}}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "signer_root_sha256": "0" * 64}}]},
            lambda d: {**d, "files": [{**d["files"][0],
                                       "signature": {**d["files"][0]["signature"],
                                                     "timestamp_root_sha256": "0" * 64}}]},
            lambda d: {**d, "files": [{**d["files"][0], "original_sha256": "b" * 64}]},
            lambda d: {**d, "files": [{**d["files"][0], "signed_sha256": "a" * 64}]},
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index), self.assertRaises(ValueError):
                central.validate_evidence(mutate(document), self.config)

    def test_verify_unsigned_accepts_and_rejects_pre_sign_provenance(self):
        central.verify_staged_inputs(self.fixture.root, self.config)
        manifest = (self.fixture.component / "Resources" / "bin" /
                    "assembly-manifest.json")
        original = manifest.read_text(encoding="utf-8")
        for mutate in (
                lambda d: {**d, "phase": "post-sign"},
                lambda d: {**d, "commit": "unknown"},
                lambda d: {**d, "source_sha256": "unknown"},
                lambda d: {**d, "resources": {**d["resources"],
                                              "Windows/" + self.config["cli"] + ".exe":
                                                  "0" * 64}},
                lambda d: {**d, "native": {key: value for key, value in d["native"].items()
                                           if key != "windows-x64"}},
                lambda d: {**d, "native": {**d["native"], "windows-x64":
                                           {**d["native"]["windows-x64"],
                                            "binary_sha256": "0" * 64}}},
                lambda d: {**d, "native": {**d["native"], "windows-x64":
                                           {**d["native"]["windows-x64"],
                                            "execution": "not_run"}}},
        ):
            manifest.write_text(json.dumps(mutate(self.provenance)), encoding="utf-8")
            with self.subTest(), self.assertRaises(ValueError):
                central.verify_staged_inputs(self.fixture.root, self.config)
        manifest.write_text(original, encoding="utf-8")
        central.verify_staged_inputs(self.fixture.root, self.config)

    def test_central_publisher_profile_is_fixed(self):
        self.assertRegex(central.CENTRAL_WORKFLOW, r"^miyako/4d-windows-signing/"
                         r"\.github/workflows/sign-windows\.yml@[0-9a-f]{40}$")
        self.assertEqual(central.OWNER_ID, "1725068")
        self.assertEqual(central.REPOSITORY_ID, "1445137052")
        self.assertEqual(central.CALLER_WORKFLOW,
                         "miyako/spooler-monitor/.github/workflows/"
                         "publish.yml@refs/heads/main")
        self.assertEqual(central.CENTRAL_POLICY, "miyako/4d-windows-signing@refs/heads/main")
        self.assertEqual(central.PUBLISHER_SUBJECT,
                         "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
                         "L=渋谷区, S=Tokyo-to, C=JP")
        self.assertEqual(central.PROFILE_EKU,
                         "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369")
        self.assertEqual(central.SIGNER_ROOT_SHA256,
                         "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270")
        self.assertEqual(central.TIMESTAMP_ROOT_SHA256, central.SIGNER_ROOT_SHA256)

    def test_shipped_evidence_travels_through_the_package(self):
        stage_signed(self.fixture, self.config)
        self.fixture.write_status()
        archive = self.fixture.package()
        component = signing.unpack_for_test(self.fixture.root, archive)
        target = central.evidence_target(self.fixture.root, self.config)
        shipped = component / "Contents/Resources/bin/Windows" / target.name
        self.assertEqual(sha256(shipped), sha256(target))


if __name__ == "__main__":
    unittest.main()
