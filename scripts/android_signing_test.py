"""Synthetic client data and fake keystore bytes only; no real keys are used."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import android_signing as signing


class SigningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-signing-fixture-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source"
        app = self.source / "mobile/android/app"
        app.mkdir(parents=True)
        self.config_path = app / "google-services.json"
        (app.parent / "gradlew").write_text("synthetic Gradle, never executed")
        self.key = "AIza" + "S" * 35
        self.config = {"configuration_version": "1", "project_info": {"project_id": "chat-krista", "project_number": "365354093562"},
                       "client": [{"client_info": {"mobilesdk_app_id": "1:365354093562:android:d61fa019921e44ed6bb243",
                                                   "android_client_info": {"package_name": "ru.exzvps.chat.mobile.preview"}},
                                   "api_key": [{"current_key": self.key}]}]}
        self.env = {"ANDROID_KEYSTORE_BASE64": base64.b64encode(b"SYNTHETIC TEST BYTES: NOT A KEYSTORE").decode(),
                    "ANDROID_KEYSTORE_PASSWORD": "synthetic-store-password", "ANDROID_KEY_PASSWORD": "synthetic-key-password",
                    "ANDROID_SIGNING_CERT_SHA256": "ab" * 32, "ANDROID_SIGNING_CERT_SHA1": "bc" * 20,
                    "ANDROID_FIREBASE_GOOGLE_SERVICES_JSON": json.dumps(self.config),
                    "ANDROID_VERSION_CODE": "42", "ANDROID_VERSION_NAME": "1.0.0-preview.3", "PATH": os.defpath,
                    "GITLAB_READ_TOKEN": "synthetic-private", "EXTRA_SECRET": "synthetic-private"}
        self.apk = self.root / "unsigned.apk"
        self.apk.write_bytes(b"synthetic not an APK")
        (self.root / "apksigner").write_text("synthetic apksigner, never executed")

    def test_unsigned_build_only_exposes_projected_client_data_and_public_pin(self):
        client = self.config["client"][0]
        extra = {**self.config, "project_info": {**self.config["project_info"], "storage_bucket": "unused-bucket"},
                 "client": [{**client, "oauth_client": [{"client_id": "unused"}]}]}
        def run(command, *, cwd, env):
            self.assertEqual(command, ["./gradlew", "--no-daemon", "--console=plain", ":app:testReleaseUnitTest", ":app:lintRelease", ":app:assembleRelease"])
            self.assertEqual(cwd, self.source / "mobile/android")
            self.assertEqual(set(env), {"PATH", "ANDROID_UNSIGNED_RELEASE_PREPARATION", "ANDROID_SIGNING_CERT_SHA256",
                                        "ANDROID_VERSION_CODE", "ANDROID_VERSION_NAME", "GRADLE_USER_HOME"})
            self.assertEqual(env["ANDROID_UNSIGNED_RELEASE_PREPARATION"], "true")
            self.assertEqual(json.loads(self.config_path.read_bytes()), self.config)
            self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        runner = mock.Mock(side_effect=run)
        signing.unsigned_build(self.source, env={**self.env, "ANDROID_FIREBASE_GOOGLE_SERVICES_JSON": json.dumps(extra)}, run=runner)
        runner.assert_called_once()
        self.assertFalse(self.config_path.exists())
        with self.assertRaises(RuntimeError):
            signing.unsigned_build(self.source, env=self.env, run=mock.Mock(side_effect=RuntimeError))
        self.assertFalse(self.config_path.exists())

    def test_missing_wrong_or_ambiguous_firebase_never_invokes_gradle(self):
        name = "ANDROID_FIREBASE_GOOGLE_SERVICES_JSON"
        raw = self.env[name]
        wrong = ["", "not json", '{"type":"service_account","private_key":"synthetic"}',
                 raw.replace("chat-krista", "wrong-project"), raw.replace("365354093562", "555000000000"),
                 raw.replace("d61fa019921e44ed6bb243", "another-app"), raw.replace("ru.exzvps.chat.mobile.preview", "wrong.app"),
                 raw.replace("AIza", "bad-"), json.dumps({**self.config, "client": self.config["client"] * 2}),
                 raw.replace('"project_id":', '"project_id": "ignored", "project_id":'),
                 json.dumps({**self.config, "project_info": {**self.config["project_info"], "private_key": "synthetic"}})]
        for index, value in enumerate(wrong):
            with self.subTest(case=index):
                runner = mock.Mock()
                with self.assertRaises(signing.SigningError):
                    signing.unsigned_build(self.source, env={**self.env, name: value}, run=runner)
                runner.assert_not_called()
                self.assertFalse(self.config_path.exists())

    def test_source_firebase_override_is_not_replaced(self):
        override = self.config_path.parent / "src/release/google-services.json"
        override.parent.mkdir(parents=True)
        override.write_text("synthetic unrelated source input")
        runner = mock.Mock()
        with self.assertRaises(signing.SigningError):
            signing.unsigned_build(self.source, env=self.env, run=runner)
        self.assertEqual(override.read_text(), "synthetic unrelated source input")
        runner.assert_not_called()

    def test_signer_only_receives_password_references_and_private_temporary_key(self):
        stage = self.root / "android-release-signing"
        def run(command, *, cwd, env):
            self.assertEqual(command[:2], [str(self.root / "apksigner"), "sign"])
            self.assertEqual(command[-1], str(self.apk))
            self.assertEqual(cwd, self.root)
            self.assertEqual(set(env), {"PATH", "ANDROID_KEYSTORE_PASSWORD", "ANDROID_KEY_PASSWORD"})
            self.assertIn("env:ANDROID_KEYSTORE_PASSWORD", command)
            self.assertIn("env:ANDROID_KEY_PASSWORD", command)
            self.assertNotIn(self.env["ANDROID_KEYSTORE_PASSWORD"], command)
            key = stage / "signing.p12"
            self.assertEqual(key.read_bytes(), b"SYNTHETIC TEST BYTES: NOT A KEYSTORE")
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        runner = mock.Mock(side_effect=run)
        signing.sign_apk(self.apk, self.root / "signed.apk", self.root, self.root, env=self.env, run=runner)
        runner.assert_called_once()
        self.assertFalse(stage.exists())
        with self.assertRaisesRegex(signing.SigningError, "diagnostics withheld") as error:
            signing.sign_apk(self.apk, self.root / "signed.apk", self.root, self.root, env=self.env,
                             run=mock.Mock(side_effect=RuntimeError(self.env["ANDROID_KEYSTORE_PASSWORD"])))
        self.assertNotIn(self.env["ANDROID_KEYSTORE_PASSWORD"], str(error.exception))
        self.assertFalse(stage.exists())

    def test_invalid_key_or_fingerprints_never_execute_signer(self):
        for name, values in {"ANDROID_SIGNING_CERT_SHA1": ["", "BC" * 20, "bc"],
                             "ANDROID_SIGNING_CERT_SHA256": ["", "AB" * 32], "ANDROID_KEYSTORE_PASSWORD": ["", "invalid\0"],
                             "ANDROID_KEY_PASSWORD": [""], "ANDROID_KEYSTORE_BASE64": ["", "not-base64!", "YQ==\n", "YQ"]}.items():
            for value in values:
                runner = mock.Mock()
                with self.assertRaises(signing.SigningError):
                    signing.sign_apk(self.apk, self.root / "signed.apk", self.root, self.root, env={**self.env, name: value}, run=runner)
                runner.assert_not_called()
                self.assertFalse((self.root / "android-release-signing").exists())

    def test_child_logs_are_withheld_and_cleanup_is_idempotent(self):
        for code, accepted in [("print('synthetic-private-child-output')", True),
                               ("import sys; print('synthetic-private-child-output', file=sys.stderr); sys.exit(7)", False),
                               ("print('x' * (17 * 1024 * 1024))", False)]:
            with self.subTest(accepted=accepted), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                if accepted:
                    signing.run_gradle([sys.executable, "-c", code], cwd=self.root, env={"PATH": os.defpath})
                else:
                    with self.assertRaises(signing.SigningError) as caught:
                        signing.run_gradle([sys.executable, "-c", code], cwd=self.root, env={"PATH": os.defpath})
                    self.assertNotIn("synthetic-private", str(caught.exception))
                self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
        self.assertEqual(signing.main(["--cleanup", "--runner-temp", str(self.root)]), 0)

    def test_existing_or_symlink_key_stage_is_preserved(self):
        stage = self.root / "android-release-signing"
        stage.symlink_to(self.source, target_is_directory=True)
        runner = mock.Mock()
        with self.assertRaises(signing.SigningError):
            signing.sign_apk(self.apk, self.root / "signed.apk", self.root, self.root, env=self.env, run=runner)
        runner.assert_not_called()
        with self.assertRaises(signing.SigningError):
            signing.cleanup_signing(self.root)
        self.assertTrue(stage.is_symlink())


if __name__ == "__main__":
    unittest.main()
