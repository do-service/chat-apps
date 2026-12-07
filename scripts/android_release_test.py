"""Synthetic APK/SDK fixtures only: no real key, APK signing, SDK or network use."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest import mock
import android_artifact_test as fixtures
import android_release as release_cli

artifact = fixtures.artifact
TEST_API_KEY = "AIza" + "S" * 35
TEST_SHA1 = "bc" * 20


def google_services():
    return {"project_info": {"project_id": "chat-krista", "project_number": "365354093562"},
            "client": [{"client_info": {"mobilesdk_app_id": "1:365354093562:android:d61fa019921e44ed6bb243",
                                        "android_client_info": {"package_name": artifact.APP_ID}},
                        "api_key": [{"current_key": TEST_API_KEY}]}], "configuration_version": "1"}


def firebase_resources():
    fields = {"google_app_id": "1:365354093562:android:d61fa019921e44ed6bb243", "project_id": "chat-krista",
              "gcm_defaultSenderId": "365354093562", "google_api_key": TEST_API_KEY}
    return "    config (default):\n" + "".join(
        f'      resource 0x7f12000{index} {artifact.APP_ID}:string/{name}: t=0x03 d=0x0000caa9 (s=0x0008 r=0x00)\n'
        f'        (string8) "{value}"\n' for index, (name, value) in enumerate(fields.items()))


RELEASE_CLASSES = {
    "Lru/exzvps/chat/mobile/preview/ChatMobilePlugin;",
    "Lru/exzvps/chat/mobile/preview/GuardedMessageHandler;",
    "Lru/exzvps/chat/mobile/preview/ChatRuntime;",
    "Lru/exzvps/chat/mobile/preview/NativeUpdater;",
    "Lru/exzvps/chat/mobile/preview/PublicUpdateFeed;",
    "Lru/exzvps/chat/mobile/preview/UpdatePolicy;",
    "Lru/exzvps/chat/mobile/preview/UpdateInstallReceiver;",
    "Lru/exzvps/chat/mobile/preview/UpdateCache;",
    "Lru/exzvps/chat/mobile/preview/NativePush;",
    "Lru/exzvps/chat/mobile/preview/ChatMessagingService;",
    "Lru/exzvps/chat/mobile/preview/PushEnvelope;",
    "Lru/exzvps/chat/mobile/preview/ChatPolicy;",
    "Lru/exzvps/chat/mobile/preview/ShareIntent;",
    "Lru/exzvps/chat/mobile/preview/ShareInbox;",
}


class ReleaseArtifactTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ArtifactTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.release = {"version_name": "1.0.0-preview.3", "version_code": 42, "certificate_sha256": "ab" * 32,
                        "certificate_sha1": TEST_SHA1}
        self.fixture.resources = firebase_resources()
        self.fixture.badging = fixtures.BADGING.replace("versionCode='1'", "versionCode='42'").replace("versionName='0.1.0-preview.1'", "versionName='1.0.0-preview.3'").replace("application-debuggable\n", "")
        self.fixture.cert = fixtures.CERT.replace("CN=Android Debug, O=Android, C=US", "CN=Synthetic Release Fixture, O=Tests, C=US")
        self.fixture.cert += f"Signer #1 certificate SHA-1 digest: {TEST_SHA1}\n"
        self.xmltree = ('E: manifest (line=1)\n'
                        '  E: uses-permission (line=2)\n    A: android:name(0x01010003)="android.permission.INTERNET" (Raw: "android.permission.INTERNET")\n'
                        '  E: uses-permission (line=3)\n    A: android:name(0x01010003)="android.permission.POST_NOTIFICATIONS" (Raw: "android.permission.POST_NOTIFICATIONS")\n'
                        '  E: uses-permission (line=4)\n    A: android:name(0x01010003)="android.permission.REQUEST_INSTALL_PACKAGES" (Raw: "android.permission.REQUEST_INSTALL_PACKAGES")\n'
                        '  E: application (line=5)\n    E: receiver (line=6)\n'
                        '      A: android:name(0x01010003)="ru.exzvps.chat.mobile.preview.UpdateInstallReceiver" (Raw: "ru.exzvps.chat.mobile.preview.UpdateInstallReceiver")\n'
                        '      A: android:exported(0x01010010)=(type 0x12)0x0\n'
                        '    E: provider (line=7)\n'
                        '      A: android:name(0x01010003)="com.google.firebase.provider.FirebaseInitProvider"\n'
                        '      A: android:exported(0x01010010)=(type 0x12)0x0\n'
                        '    E: service (line=8)\n'
                        '      A: android:name(0x01010003)="ru.exzvps.chat.mobile.preview.ChatMessagingService"\n'
                        '      A: android:exported(0x01010010)=(type 0x12)0x0\n'
                        '      E: intent-filter (line=9)\n'
                        '        E: action (line=10)\n'
                        '          A: android:name(0x01010003)="com.google.firebase.MESSAGING_EVENT"\n'
                        '    E: meta-data (line=11)\n'
                        '      A: android:name(0x01010003)="firebase_messaging_auto_init_enabled"\n'
                        '      A: android:value(0x01010024)=(type 0x12)0x0\n'
                        '    E: meta-data (line=12)\n'
                        '      A: android:name(0x01010003)="firebase_analytics_collection_enabled"\n'
                        '      A: android:value(0x01010024)=(type 0x12)0x0\n')
        original_sdk = self.fixture.sdk
        def sdk(command, **options):
            if command[1:3] == ["dump", "xmltree"]:
                return self.xmltree
            if command[1:4] == ["dump", "--values", "resources"]:
                return self.fixture.resources
            return original_sdk(command, **options)
        self.fixture.sdk_calls.side_effect = sdk
        self.entries = lambda: [(name, fixtures.dex_fixture(sorted(RELEASE_CLASSES)) if name == "classes.dex" else data) for name, data in self.fixture.entries()]
        self.fixture.make_apk(self.entries())

    def prepare(self, **options):
        return self.fixture.prepare(release=self.release, firebase_api_key=TEST_API_KEY, **options)

    def rejected(self):
        with self.assertRaises(artifact.VerificationError):
            self.prepare()
        self.assertFalse(self.fixture.output.exists())

    def test_verified_release_exact_metadata_and_four_outputs(self):
        provenance = self.prepare()
        name = "chat-mobile-preview-42.apk"
        root = self.fixture.output
        self.assertEqual({p.name for p in root.iterdir()}, {name, "android-update.json", "SHA256SUMS.txt", "provenance.json"})
        metadata = json.loads((root / "android-update.json").read_text())
        self.assertEqual(metadata, {"schemaVersion": 1, "platform": "android", "channel": "preview", "packageId": artifact.APP_ID,
                                   "versionName": "1.0.0-preview.3", "versionCode": 42, "assetName": name,
                                   "size": self.fixture.apk.stat().st_size, "sha256": hashlib.sha256(self.fixture.apk.read_bytes()).hexdigest(),
                                   "certificateSha256": "ab" * 32, "minSdk": 24})
        self.assertFalse(provenance["package"]["debuggable"])
        self.assertTrue(provenance["signing"]["trusted_release_identity"])
        self.assertNotIn("debug_subject", provenance["signing"])
        for file in (root / "provenance.json", root / "android-update.json"):
            for value in (TEST_API_KEY, "chat-krista", "365354093562", TEST_SHA1):
                self.assertNotIn(value, file.read_text())
        for line in (root / "SHA256SUMS.txt").read_text().splitlines():
            digest, filename = line.split("  ")
            self.assertEqual(digest, hashlib.sha256((root / filename).read_bytes()).hexdigest())
        self.assertEqual(len((root / "SHA256SUMS.txt").read_text().splitlines()), 3)

    def test_release_requires_expected_certificate_not_just_a_non_debug_subject(self):
        self.release["certificate_sha256"] = "cd" * 32
        self.rejected()

    def test_release_checks_sha1_independently_of_sha256(self):
        original = self.fixture.cert
        for output in (original.replace(TEST_SHA1, "cd" * 20), original.split("Signer #1 certificate SHA-1")[0],
                       original + f"Signer #1 certificate SHA-1 digest: {TEST_SHA1}\n"):
            self.fixture.cert = output
            self.rejected()

    def test_release_requires_exact_compiled_firebase_values(self):
        for text in ("", firebase_resources().replace("chat-krista", "wrong-project"),
                     firebase_resources().replace("365354093562", "555000000000"),
                     firebase_resources().replace(TEST_API_KEY, "AIza" + "X" * 35),
                     firebase_resources().replace("(default)", "en"), firebase_resources() * 2):
            self.fixture.resources = text
            self.rejected()

    def test_debug_subject_or_debuggable_never_becomes_release(self):
        self.fixture.cert = fixtures.CERT
        self.rejected()
        self.fixture.cert = fixtures.CERT.replace("CN=Android Debug, O=Android, C=US", "CN=Synthetic Release Fixture")
        self.fixture.badging += "application-debuggable\n"
        self.rejected()

    def test_release_rejects_wrong_version_package_sdk_or_signature(self):
        for old, new in [("versionCode='42'", "versionCode='41'"), ("versionName='1.0.0-preview.3'", "versionName='other'"),
                         (artifact.APP_ID, "invalid.package"), ("sdkVersion:'24'", "sdkVersion:'23'"), ("targetSdkVersion:'36'", "targetSdkVersion:'35'")]:
            with self.subTest(old=old):
                original = self.fixture.badging
                self.fixture.badging = original.replace(old, new)
                self.rejected()
                self.fixture.badging = original
        self.fixture.cert = self.fixture.cert.replace("Number of signers: 1", "Number of signers: 2")
        self.rejected()

    def test_release_inputs_are_exact_and_validated_before_sdk(self):
        for field, values in {"version_code": [True, 0, -1, 2100000001, "42"], "version_name": ["../secret", "1\nsecret", "1" * 65, None], "certificate_sha256": ["AB" * 32, "ab", None]}.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    original = self.release[field]
                    self.release[field] = value
                    self.rejected()
                    self.release[field] = original
        self.release["extra"] = "synthetic secret"
        self.rejected()
        self.assertEqual(self.fixture.sdk_calls.call_count, 0)

    def test_release_keeps_source_asset_and_sdk_pins_fail_closed(self):
        entries = self.fixture.entries() + [("assets/private.key", b"synthetic forbidden bytes")]
        self.fixture.make_apk(entries)
        self.rejected()
        self.fixture.make_apk(self.fixture.entries() + [("messaging_event.proto", b"changed SDK pin")])
        self.rejected()

    def test_release_accepts_only_the_pinned_zxing_audio(self):
        name = "res/E5.ogg"
        production_pin = (6401, "9bd6f5856d9162d4a41c016976edc4bfc2dfbbff9d98f05a362a50fa678dd5bc")
        self.assertEqual(artifact.ZXING_RELEASE_AUDIO, {name: production_pin})
        fixture = b"OggS synthetic audio fixture"
        pin = (len(fixture), hashlib.sha256(fixture).hexdigest())
        with mock.patch.object(artifact, "ZXING_RELEASE_AUDIO", {name: pin}):
            self.fixture.make_apk(self.entries() + [(name, fixture)])
            with mock.patch.object(artifact, "stage_output"):
                self.assertEqual(self.prepare()["package"]["version_code"], 42)
            for path, data in [("res/e5.ogg", fixture), ("res/E6.ogg", fixture),
                               (name, fixture[:-1]), (name, fixture[:-1] + b"X")]:
                with self.subTest(path=path, length=len(data)):
                    self.fixture.make_apk(self.entries() + [(path, data)])
                    self.rejected()
            self.fixture.make_apk(self.fixture.entries() + [(name, fixture)])
            self.fixture.rejected()

    def test_release_requires_installer_class_definitions(self):
        self.assertEqual(artifact.RELEASE_CLASSES, RELEASE_CLASSES)
        self.fixture.make_apk()
        self.rejected()
        without_cache = RELEASE_CLASSES - {"Lru/exzvps/chat/mobile/preview/UpdateCache;"}
        entries = [(name, fixtures.dex_fixture(sorted(without_cache)) if name == "classes.dex" else data) for name, data in self.entries()]
        self.fixture.make_apk(entries)
        self.rejected()

    def test_release_requires_private_explicit_installer_and_no_general_provider(self):
        for before, after in [('0x12)0x0', '0x12)0xffffffff'), ('UpdateInstallReceiver', 'OtherReceiver'),
                              ('REQUEST_INSTALL_PACKAGES', 'INSTALL_PACKAGES')]:
            with self.subTest(before=before):
                original = self.xmltree
                self.xmltree = original.replace(before, after)
                self.rejected()
                self.xmltree = original
        for extra in ['      E: intent-filter (line=7)\n', '    E: provider (line=7)\n      A: android:name(0x01010003)="androidx.core.content.FileProvider"\n']:
            original = self.xmltree
            self.xmltree = original.replace('    E: provider (line=7)\n', extra + '    E: provider (line=7)\n', 1)
            self.rejected()
            self.xmltree = original

    def test_release_requires_firebase_manifest_components(self):
        original = self.xmltree
        for name in ("FirebaseInitProvider", "ChatMessagingService", "com.google.firebase.MESSAGING_EVENT",
                     "firebase_messaging_auto_init_enabled", "firebase_analytics_collection_enabled"):
            with self.subTest(name=name):
                self.xmltree = original.replace(name, "Missing")
                self.rejected()

    def test_split_cli_verifies_handoff_before_key_use_then_reverifies_final_apk(self):
        common = ["--source-commit", "a" * 40, "--workflow-commit", "b" * 40, "--build-tools", str(self.fixture.tools)]
        base = self.fixture.temporary
        handoff, output = base / "handoff", base / "github-output"
        build_env = {"ANDROID_VERSION_CODE": "42", "ANDROID_VERSION_NAME": "1.0.0-preview.3", "ANDROID_SIGNING_CERT_SHA256": "ab" * 32,
                     "ANDROID_FIREBASE_GOOGLE_SERVICES_JSON": json.dumps(google_services())}
        with mock.patch.dict(os.environ, build_env, clear=True):
            self.assertEqual(release_cli.main(common + ["--source", str(self.fixture.source), "--apk", str(self.fixture.apk), "--output", str(handoff)]), 0)
        receipt = handoff / "build-inputs.json"
        original = receipt.read_bytes()
        self.assertNotIn(TEST_API_KEY.encode(), original)
        self.assertEqual({p.name for p in handoff.iterdir()}, release_cli.HANDOFF)
        (self.fixture.tools / "zipalign").write_text("synthetic")
        previous_sdk = self.fixture.sdk_calls.side_effect
        def sdk(command, **options):
            if Path(command[0]).name == "zipalign":
                if "-f" in command:
                    shutil.copyfile(command[-2], command[-1])
                return ""
            return previous_sdk(command, **options)
        self.fixture.sdk_calls.side_effect = sdk
        signer = mock.Mock(side_effect=lambda candidate, signed, *_args, **_kwargs: shutil.copyfile(candidate, signed))
        sign_args = common + ["--handoff", str(handoff), "--runner-temp", str(base), "--output", str(self.fixture.output)]
        with mock.patch.dict(os.environ, {**build_env, "ANDROID_SIGNING_CERT_SHA1": TEST_SHA1, "GITHUB_OUTPUT": str(output)}, clear=True), \
                mock.patch.object(release_cli, "sign_apk", signer), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            receipt.write_bytes(original.replace(b'"' + b'a' * 40 + b'"', b'"' + b'c' * 40 + b'"'))
            self.assertEqual(release_cli.main(sign_args), 1)
            signer.assert_not_called()
            self.assertFalse(self.fixture.output.exists())
            receipt.write_bytes(original)
            self.assertEqual(release_cli.main(sign_args), 0)
            signer.assert_called_once()
        names = ["chat-mobile-preview-42.apk", "android-update.json", "SHA256SUMS.txt", "provenance.json"]
        self.assertEqual(json.loads(stdout.getvalue()), {"files": names})
        self.assertEqual(output.read_text(), "paths<<ANDROID_RELEASE_ARTIFACT_PATHS\n" + "\n".join(str(self.fixture.output / name) for name in names) + "\nANDROID_RELEASE_ARTIFACT_PATHS\n")

    def test_optimized_release_res_case_collisions_do_not_allow_asset_collisions(self):
        entries = self.entries() + [("res/9N.9.png", b"fixture"), ("res/9n.9.png", b"fixture")]
        self.fixture.make_apk(entries + [("assets/public/Index.html", b"case alias")])
        self.rejected()
        self.fixture.make_apk(entries)
        self.prepare()

    def test_only_bounded_compiled_baseline_profile_pair_is_admitted(self):
        profile = ("assets/dexopt/baseline.prof", b"pro\x00010\x00fixture")
        profile_meta = ("assets/dexopt/baseline.profm", b"prm\x00002\x00fixture")
        for additions in ([profile], [profile, (profile_meta[0], b"not compiled")],
                          [profile, profile_meta, ("assets/dexopt/other.prof", profile[1])]):
            self.fixture.make_apk(self.entries() + additions)
            self.rejected()
        self.fixture.make_apk(self.entries() + [profile, profile_meta])
        self.prepare()

    def test_unsigned_candidate_rejects_jar_signature_entries(self):
        self.fixture.make_apk(self.entries() + [("META-INF/SIGNER.RSA", b"synthetic signature")])
        with self.assertRaises(artifact.VerificationError):
            release_cli.check_unsigned(self.fixture.apk)

    def test_release_manifest_parser_rejects_duplicate_or_unscoped_attributes(self):
        for text in ["", 'A: android:name="private"\n', self.xmltree + '      A: android:value(0x01010024)=(type 0x12)0x0\n']:
            with self.subTest(text=text), self.assertRaises(artifact.VerificationError):
                artifact.release_manifest(text)

    def test_release_failure_is_secret_safe_without_output(self):
        self.release["version_name"] = "secret-password\n"
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(artifact.VerificationError):
                self.prepare()
        self.assertNotIn("secret-password", stdout.getvalue() + stderr.getvalue())
        self.assertFalse(self.fixture.output.exists())


if __name__ == "__main__":
    unittest.main()
