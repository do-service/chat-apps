#!/usr/bin/env python3
"""CI-only signing adapter. Keys exist only in a private runner temporary directory.

Never logs signing inputs, decoded bytes, subprocess output or exception text.
No key generation, upload, SDK installation or environment configuration occurs.
"""
import argparse
import base64
from contextlib import contextmanager
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from android_artifact import (APP_ID, FIREBASE_API_KEY, FIREBASE_APP_ID, FIREBASE_PROJECT, FIREBASE_SENDER,
                              VerificationError, secure_path, release_inputs, strict_json)


class SigningError(Exception):
    """Public-safe CI signing failure."""


def public_release_inputs(env, *, unsigned=False):
    code = env.get("ANDROID_VERSION_CODE", "")
    if not isinstance(code, str) or re.fullmatch(r"[1-9][0-9]{0,9}", code) is None:
        raise SigningError("release inputs unavailable or invalid")
    try:
        value = {"version_name": env.get("ANDROID_VERSION_NAME"), "version_code": int(code),
                 "certificate_sha256": env.get("ANDROID_SIGNING_CERT_SHA256")}
        if not unsigned:
            value["certificate_sha1"] = env.get("ANDROID_SIGNING_CERT_SHA1")
        value = release_inputs(value, unsigned=unsigned)
        if value["version_code"] <= 1:
            raise SigningError("release version must exceed bootstrap debug version")
        return value
    except Exception:
        raise SigningError("release inputs unavailable or invalid") from None


def firebase_client_config(env):
    try:
        text = env.get("ANDROID_FIREBASE_GOOGLE_SERVICES_JSON", "")
        if not isinstance(text, str) or not 0 < len(text) <= 49152:
            raise ValueError
        raw = text.encode("utf-8")
        if len(raw) > 49152:
            raise ValueError
        doc = strict_json(raw)
        if not isinstance(doc, dict) or set(doc) != {"project_info", "client", "configuration_version"} or doc["configuration_version"] != "1":
            raise ValueError
        project = doc["project_info"]
        if (project["project_id"], project["project_number"]) != (FIREBASE_PROJECT, FIREBASE_SENDER):
            raise ValueError
        clients = [client for client in doc["client"]
                   if client["client_info"]["android_client_info"]["package_name"] == APP_ID]
        if len(clients) != 1 or clients[0]["client_info"]["mobilesdk_app_id"] != FIREBASE_APP_ID:
            raise ValueError
        keys = clients[0]["api_key"]
        if not isinstance(keys, list) or len(keys) != 1 or not FIREBASE_API_KEY.fullmatch(keys[0]["current_key"]):
            raise ValueError
        # Reject service-account-shaped fields even in an otherwise valid client config.
        def reject_credentials(value):
            if isinstance(value, dict):
                if value.keys() & {"private_key", "private_key_id", "client_secret", "client_email", "type"}:
                    raise ValueError
                for child in value.values():
                    reject_credentials(child)
            elif isinstance(value, list):
                for child in value:
                    reject_credentials(child)
        reject_credentials(doc)
        api_key = keys[0]["current_key"]
        client = {"client_info": {"mobilesdk_app_id": FIREBASE_APP_ID, "android_client_info": {"package_name": APP_ID}},
                  "api_key": [{"current_key": api_key}]}
        minimal = {"project_info": {"project_id": FIREBASE_PROJECT, "project_number": FIREBASE_SENDER},
                   "client": [client], "configuration_version": "1"}
        return json.dumps(minimal, separators=(",", ":")).encode(), api_key
    except (KeyError, TypeError, ValueError, RecursionError, VerificationError):
        raise SigningError("Firebase Android client configuration unavailable or invalid") from None


@contextmanager
def private_firebase_config(android, raw):
    app = secure_path(android / "app", directory=True)
    if any(app.rglob("google-services.json")):
        raise SigningError("exported Firebase configuration rejected")
    path = secure_path(app / "google-services.json", missing=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
        yield
    finally:
        secure_path(path).unlink()


def run_gradle(command, *, cwd, env):
    process = None
    completed = False
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        deadline = time.monotonic() + 1800
        length = 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SigningError("signed release build failed")
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    length += len(chunk)
                    if length > 16 * 1024 * 1024:
                        raise SigningError("signed release build failed")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise SigningError("signed release build failed")
        completed = True
    except Exception:
        raise SigningError("signed release build failed") from None
    finally:
        if process is not None:
            if not completed or process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


def cleanup_signing(runner_temp):
    base = secure_path(runner_temp, directory=True)
    stage = base / "android-release-signing"
    if not os.path.lexists(stage):
        return
    # The exact fixed path and sole allowed file are checked before any deletion.
    if stage.is_symlink() or not stage.is_dir() or stage.resolve() != base / "android-release-signing":
        raise SigningError("private signing cleanup failed")
    files = list(stage.iterdir())
    if any(file.name != "signing.p12" or not file.is_file() or file.is_symlink() for file in files):
        raise SigningError("private signing cleanup failed")
    for file in files:
        file.unlink()
    stage.rmdir()


def unsigned_build(source, *, env, run=None):
    public_release_inputs(env, unsigned=True)
    config, _ = firebase_client_config(env)
    source = secure_path(source, directory=True)
    android = secure_path(source / "mobile/android", directory=True)
    secure_path(android / "gradlew")
    child_env = {name: env[name] for name in ["PATH", "HOME", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "LANG", "LC_ALL", "CI",
                                             "ANDROID_SIGNING_CERT_SHA256", "ANDROID_VERSION_CODE", "ANDROID_VERSION_NAME"] if name in env}
    child_env["ANDROID_UNSIGNED_RELEASE_PREPARATION"] = "true"
    child_env["GRADLE_USER_HOME"] = str(source / ".gradle-release-home")
    with private_firebase_config(android, config):
        (run or run_gradle)(["./gradlew", "--no-daemon", "--console=plain", ":app:testReleaseUnitTest", ":app:lintRelease", ":app:assembleRelease"],
                            cwd=android, env=child_env)


def sign_apk(candidate, destination, runner_temp, build_tools, *, env, run=None):
    owned = False
    try:
        public_release_inputs(env)
        names = ["ANDROID_KEYSTORE_PASSWORD", "ANDROID_KEY_PASSWORD"]
        for name in names:
            value = env.get(name)
            if not isinstance(value, str) or not 0 < len(value) <= 4096 or "\0" in value:
                raise SigningError("signing inputs unavailable or invalid")
        encoded = env.get("ANDROID_KEYSTORE_BASE64", "")
        if not isinstance(encoded, str) or not 0 < len(encoded) <= 49152:
            raise SigningError("signing inputs unavailable or invalid")
        decoded = base64.b64decode(encoded, validate=True)
        if not 0 < len(decoded) <= 32768 or base64.b64encode(decoded).decode("ascii") != encoded:
            raise SigningError("signing inputs unavailable or invalid")
        base = secure_path(runner_temp, directory=True)
        signer = secure_path(secure_path(build_tools, directory=True) / "apksigner")
        candidate = secure_path(candidate)
        destination = secure_path(destination, missing=True)
        stage = secure_path(base / "android-release-signing", missing=True)
        stage.mkdir(mode=0o700)
        owned = True
        key = stage / "signing.p12"
        descriptor = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(decoded)
        del decoded
        child_env = {name: env[name] for name in ["PATH", "HOME", "JAVA_HOME", "LANG", "LC_ALL", *names] if name in env}
        (run or run_gradle)([str(signer), "sign", "--ks", str(key), "--ks-type", "PKCS12",
                            "--ks-pass", "env:ANDROID_KEYSTORE_PASSWORD", "--key-pass", "env:ANDROID_KEY_PASSWORD",
                            "--v1-signing-enabled", "false", "--v2-signing-enabled", "true", "--v4-signing-enabled", "false",
                            "--out", str(destination), str(candidate)], cwd=base, env=child_env)
    except Exception:
        raise SigningError("signed release build failed; signing inputs and diagnostics withheld") from None
    finally:
        if owned:
            try:
                cleanup_signing(base)
            except Exception:
                raise SigningError("private signing cleanup failed; do not publish this run") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source")
    parser.add_argument("--runner-temp")
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cleanup and args.runner_temp and not args.source:
            cleanup_signing(args.runner_temp)
        elif args.source and not args.cleanup and not args.runner_temp:
            unsigned_build(args.source, env=os.environ)
        else:
            raise SigningError("source required")
        return 0
    except Exception:
        print("android-signing: operation failed; private diagnostics withheld", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
