from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jsonschema import validate


ROOT = Path(__file__).resolve().parents[1]


class BuildManifestTests(unittest.TestCase):
    def test_release_version_validation_fails_closed(self):
        path = ROOT / "release" / "validate_release_version.py"
        spec = importlib.util.spec_from_file_location("validate_release_version", path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        module.validate_release_version("0.2.0", ROOT)
        with self.assertRaises(ValueError):
            module.validate_release_version("0.2.1", ROOT)
        with self.assertRaises(ValueError):
            module.validate_release_version("0.2.0;echo-no", ROOT)

    def test_manifest_matches_schema_and_signature(self):
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            for name in (
                "DreamerOSAgentSetup.exe",
                "DreamerOSAgent.pkg",
                "dreameros-desktop-agent_0.2.0_amd64.deb",
                "dreameros-bootpack.zip",
                "source.md",
            ):
                (assets / name).write_bytes((name + "\n").encode("utf-8"))
            key = Ed25519PrivateKey.generate()
            raw_private = key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "release" / "build_manifest.py"),
                    "--asset-dir", str(assets),
                    "--version", "0.2.0",
                    "--tag", "desktop-v0.2.0",
                    "--repository", "gbude-sudo/dreameros-agent-plugin",
                    "--bootpack-source", str(assets / "source.md"),
                    "--key-id", "test-key",
                    "--private-key-env", "TEST_MANIFEST_PRIVATE_KEY_B64",
                    "--windows-subject", "DreamerOS Test",
                    "--linux-key-id", "test-linux-key",
                ],
                check=True,
                env={**os.environ, "TEST_MANIFEST_PRIVATE_KEY_B64": base64.b64encode(raw_private).decode("ascii")},
            )
            manifest_bytes = (assets / "release-manifest.json").read_bytes()
            manifest = json.loads(manifest_bytes)
            schema = json.loads((ROOT / "release" / "release-manifest.schema.json").read_text(encoding="utf-8"))
            validate(manifest, schema)
            signature = base64.b64decode((assets / "release-manifest.sig").read_text(encoding="ascii"), validate=True)
            key.public_key().verify(signature, manifest_bytes)

    def _build(self, assets: Path, names, extra):
        for name in (*names, "dreameros-bootpack.zip", "source.md"):
            (assets / name).write_bytes((name + "\n").encode("utf-8"))
        key = Ed25519PrivateKey.generate()
        raw_private = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "release" / "build_manifest.py"),
                "--asset-dir", str(assets),
                "--version", "0.2.0",
                "--tag", "desktop-v0.2.0",
                "--repository", "gbude-sudo/dreameros-live",
                "--bootpack-source", str(assets / "source.md"),
                "--key-id", "test-key",
                "--private-key-env", "TEST_MANIFEST_PRIVATE_KEY_B64",
                "--windows-subject", "DreamerOS Test",
                *extra,
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "TEST_MANIFEST_PRIVATE_KEY_B64": base64.b64encode(raw_private).decode("ascii")},
        )

    def test_windows_only_manifest_lists_only_windows(self):
        schema = json.loads((ROOT / "release" / "release-manifest.schema.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            done = self._build(assets, ["DreamerOSAgentSetup.exe"], ["--platforms", "windows"])
            self.assertEqual(done.returncode, 0, done.stderr)
            manifest = json.loads((assets / "release-manifest.json").read_bytes())
            validate(manifest, schema)
            self.assertEqual(list(manifest["agent"]["artifacts"]), ["windows-x86_64"])
            self.assertEqual(manifest["agent"]["artifacts"]["windows-x86_64"]["authenticode_subject"], "DreamerOS Test")

    def test_windows_only_refuses_another_platform_installer(self):
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            done = self._build(assets, ["DreamerOSAgentSetup.exe", "DreamerOSAgent.pkg"], ["--platforms", "windows"])
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse((assets / "release-manifest.json").exists())

    def test_full_release_still_needs_every_platform(self):
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            done = self._build(assets, ["DreamerOSAgentSetup.exe"], ["--linux-key-id", "test-linux-key"])
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse((assets / "release-manifest.json").exists())
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            names = ["DreamerOSAgentSetup.exe", "DreamerOSAgent.pkg", "dreameros-desktop-agent_0.2.0_amd64.deb"]
            done = self._build(assets, names, [])
            self.assertNotEqual(done.returncode, 0, "a full release with no Linux key id must fail")

    def test_schema_refuses_a_manifest_with_no_windows_installer(self):
        from jsonschema import ValidationError
        schema = json.loads((ROOT / "release" / "release-manifest.schema.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            self._build(assets, ["DreamerOSAgentSetup.exe"], ["--platforms", "windows"])
            manifest = json.loads((assets / "release-manifest.json").read_bytes())
        manifest["agent"]["artifacts"] = {"linux-x86_64": manifest["agent"]["artifacts"]["windows-x86_64"]}
        with self.assertRaises(ValidationError):
            validate(manifest, schema)

    @unittest.skipIf(os.name == "nt", "the gate step is a bash script; it runs on the Linux runner")
    def test_signing_gate_script_per_platform_choice(self):
        text = (ROOT / ".github" / "workflows" / "desktop-release.yml").read_text(encoding="utf-8")
        start = text.index("          missing=0\n")
        end = text.index('          exit "$missing"\n', start) + len('          exit "$missing"\n')
        script = "\n".join(line[10:] for line in text[start:end].splitlines())
        app = ["DESKTOP_ED25519_PRIVATE_KEY_B64", "DESKTOP_ED25519_KEY_ID", "DESKTOP_ED25519_PUBLIC_KEY_B64",
               "WINDOWS_CODESIGN_SUBJECT"]
        pfx = app + ["WINDOWS_CODESIGN_CERT_PFX_B64", "WINDOWS_CODESIGN_CERT_PASSWORD"]
        cloud = app + ["AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID",
                       "WINDOWS_ARTIFACT_SIGNING_ENDPOINT", "WINDOWS_ARTIFACT_SIGNING_ACCOUNT",
                       "WINDOWS_ARTIFACT_SIGNING_PROFILE"]

        def run(platforms, signer, names):
            env = {"PATH": os.environ["PATH"], "PLATFORMS": platforms, "WINDOWS_SIGNER": signer,
                   **{n: "x" for n in names}}
            return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

        self.assertEqual(run("windows", "pfx", pfx).returncode, 0)
        self.assertNotEqual(run("windows", "pfx", pfx[:-1]).returncode, 0)
        self.assertEqual(run("windows", "artifact-signing", cloud).returncode, 0)
        self.assertNotEqual(run("windows", "artifact-signing", cloud[:-1]).returncode, 0)
        # One signer's values do not satisfy the other signer.
        self.assertNotEqual(run("windows", "artifact-signing", pfx).returncode, 0)
        self.assertNotEqual(run("windows", "pfx", cloud).returncode, 0)
        short = run("all", "pfx", pfx)
        self.assertNotEqual(short.returncode, 0)
        self.assertEqual(short.stdout.count("Missing required secret name"), 12)
        self.assertNotEqual(run("", "pfx", pfx).returncode, 0)
        self.assertNotEqual(run("linux", "pfx", pfx).returncode, 0)
        self.assertNotEqual(run("windows", "", pfx).returncode, 0)
        self.assertNotEqual(run("windows", "other", pfx).returncode, 0)

if __name__ == "__main__":
    unittest.main()
