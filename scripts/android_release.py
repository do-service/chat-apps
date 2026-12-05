#!/usr/bin/env python3
"""Verify the unsigned handoff, sign on a clean runner, and reverify the final APK."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile
import android_artifact as artifact
from android_signing import firebase_client_config, public_release_inputs, sign_apk

HANDOFF = {"candidate-unsigned.apk", "build-inputs.json"}
RECEIPT_LIMIT = 3 * 1024 * 1024


def apk_sha256(path):
    artifact.require(0 < path.stat().st_size <= artifact.MAX_APK, "invalid APK size")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_unsigned(path):
    with zipfile.ZipFile(path) as apk, path.open("rb") as stream:
        artifact.require(not any(re.fullmatch(r"META-INF/(?:MANIFEST\.MF|[^/]+\.(?:SF|RSA|DSA|EC)|SIG-[^/]+)", name, re.I)
                                 for name in apk.namelist()), "unexpected JAR signature")
        artifact.require(apk.start_dir >= 16, "invalid ZIP central directory")
        stream.seek(apk.start_dir - 16)
        artifact.require(stream.read(16) != b"APK Sig Block 42", "unexpected APK signing block")


def verify_unsigned(path, bundle_inputs, tools, release, api_key):
    check_unsigned(path)
    files, native, _ = bundle_inputs
    payload = artifact.inspect_apk(path, files, native, artifact.RELEASE_CLASSES)
    artifact.tool_metadata(tools, path, release, api_key, unsigned=True)
    with zipfile.ZipFile(path) as apk:
        parser = artifact.BundleHTML()
        with apk.open("assets/public/index.html") as stream:
            html = stream.read(1024 * 1024 + 1)
        artifact.require(len(html) <= 1024 * 1024, "bundled index size limit")
        parser.feed(html.decode("utf-8"))
        parser.close()
        parser.validate()
        artifact.require(all(attrs["src"][1:] in files for _, attrs in parser.scripts), "bundled script missing")
    return payload


def receipt_identity(args, release):
    return {"source_commit": args.source_commit, "workflow_commit": args.workflow_commit,
            **{key: release[key] for key in ("certificate_sha256", "version_code", "version_name")}}


def stage_unsigned(args, release, api_key):
    source = artifact.secure_path(args.source, directory=True)
    candidate = artifact.secure_path(args.apk)
    output = artifact.secure_path(args.output, missing=True)
    artifact.require(not output.is_relative_to(source), "handoff must be outside the private source tree")
    checksum = apk_sha256(candidate)
    bundle_inputs = artifact.source_bundle(source)
    verify_unsigned(candidate, bundle_inputs, args.build_tools, release, api_key)
    files, native, _ = bundle_inputs
    receipt = {"identity": receipt_identity(args, release), "sha256": checksum, "files": files, "native": native}
    payload = json.dumps(receipt, separators=(",", ":"), sort_keys=True).encode()
    artifact.require(len(payload) <= RECEIPT_LIMIT, "handoff receipt size limit")
    output.mkdir(mode=0o700)
    verified = output / "candidate-unsigned.apk"
    with candidate.open("rb") as source, verified.open("xb") as destination:
        shutil.copyfileobj(source, destination)
    artifact.require(apk_sha256(verified) == checksum, "unsigned candidate changed during handoff")
    with (output / "build-inputs.json").open("xb") as stream:
        stream.write(payload)


def parse_receipt(data, args, release, candidate):
    receipt = artifact.strict_json(data)
    artifact.require(isinstance(receipt, dict) and set(receipt) == {"identity", "sha256", "files", "native"}, "invalid handoff receipt")
    artifact.require(receipt["identity"] == receipt_identity(args, release) and receipt["sha256"] == apk_sha256(candidate),
                     "handoff identity or digest mismatch")
    files, native = receipt["files"], receipt["native"]
    artifact.require(isinstance(files, dict) and 3 <= len(files) <= 4096 and {"index.html", "mobile-bootstrap.js", "mobile-native.css"} <= files.keys(),
                     "invalid bundle receipt")
    artifact.require(isinstance(native, dict) and native.keys() == {"assets/native-bridge.js"}, "invalid native receipt")
    for name, pair in (*files.items(), *native.items()):
        artifact.canonical_name(name)
        artifact.require(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and 0 <= pair[0] <= artifact.MAX_MEMBER
                         and isinstance(pair[1], str) and re.fullmatch(r"[0-9a-f]{64}", pair[1]), "invalid member digest receipt")
    total = sum(length for length, _ in files.values())
    artifact.require(total <= artifact.MAX_WWW, "bundle receipt size limit")
    tree = "".join(f"{digest}  {name}\n" for name, (_, digest) in sorted(files.items()))
    bundle = {"files": len(files), "bytes": total, "tree_sha256": hashlib.sha256(tree.encode()).hexdigest()}
    return ({name: tuple(pair) for name, pair in files.items()}, {name: tuple(pair) for name, pair in native.items()}, bundle)


def sign_handoff(args, release, api_key, *, env):
    root = artifact.secure_path(args.handoff, directory=True)
    output = artifact.secure_path(args.output, missing=True)
    base = artifact.secure_path(args.runner_temp, directory=True)
    artifact.require(not output.is_relative_to(root) and {path.name for path in root.iterdir()} == HANDOFF,
                     "unexpected handoff contents")
    candidate = artifact.secure_path(root / "candidate-unsigned.apk")
    bundle_inputs = parse_receipt(artifact.read_small(root / "build-inputs.json", RECEIPT_LIMIT), args, release, candidate)
    payload = verify_unsigned(candidate, bundle_inputs, args.build_tools, release, api_key)
    zipalign = artifact.secure_path(artifact.secure_path(args.build_tools, directory=True) / "zipalign")
    with tempfile.TemporaryDirectory(prefix="chat-android-sign-", dir=base) as temp:
        aligned = Path(temp) / "unsigned-aligned.apk"
        signed = Path(temp) / "signed.apk"
        artifact.run_sdk([zipalign, "-P", "16", "-f", "4", candidate, aligned])
        check_unsigned(aligned)
        sign_apk(aligned, signed, base, args.build_tools, env=env)
        artifact.run_sdk([zipalign, "-c", "-P", "16", "4", signed])
        return artifact.prepare(apk=signed, output=output, source_commit=args.source_commit, workflow_commit=args.workflow_commit,
                                build_tools=args.build_tools, release=release, firebase_api_key=api_key, bundle_inputs=bundle_inputs,
                                expected_payload=payload)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("output", "source-commit", "workflow-commit", "build-tools"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--source")
    parser.add_argument("--apk")
    parser.add_argument("--handoff")
    parser.add_argument("--runner-temp")
    args = parser.parse_args(argv)
    try:
        staging = args.source and args.apk and not args.handoff and not args.runner_temp
        artifact.require(staging or (args.handoff and args.runner_temp and not args.source and not args.apk), "invalid invocation")
        artifact.require(all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (args.source_commit, args.workflow_commit)), "invalid commit")
        release = public_release_inputs(os.environ, unsigned=bool(staging))
        _, api_key = firebase_client_config(os.environ)
        if staging:
            stage_unsigned(args, release, api_key)
            return 0
        result = sign_handoff(args, release, api_key, env=os.environ)
        names = [result["apk"]["name"], "android-update.json", "SHA256SUMS.txt", "provenance.json"]
        if os.environ.get("GITHUB_OUTPUT"):
            paths = [str(Path(args.output).absolute() / name) for name in names]
            artifact.require(all("\n" not in path and "\r" not in path for path in paths), "invalid output paths")
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("paths<<ANDROID_RELEASE_ARTIFACT_PATHS\n" + "\n".join(paths) + "\nANDROID_RELEASE_ARTIFACT_PATHS\n")
        print(json.dumps({"files": names}, separators=(",", ":")))
        return 0
    except artifact.VerificationError as error:
        # VerificationError messages are fixed diagnostics, never input or SDK output.
        print(f"android-release: verification failed ({error}); no public artifact was accepted", file=sys.stderr)
        return 1
    except Exception:
        print("android-release: verification failed; no public artifact was accepted", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
