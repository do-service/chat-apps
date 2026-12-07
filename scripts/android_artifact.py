#!/usr/bin/env python3
"""Verify a CI-built debug APK and stage exactly three public artifacts.

Usage: python3 scripts/android_artifact.py --source ROOT --apk APK --output NEWDIR
       --source-commit SHA40 --workflow-commit SHA40 --build-tools SDK/build-tools/36.0.0

Only Android SDK apksigner/aapt may establish signature/package acceptance. Unit tests
mock them; ZIP/DEX/source checks alone are not real APK, device or IdP acceptance.
Provenance is deliberately unsigned metadata, not an attestation. No upload/signing,
credential access, package installation or source extraction is performed.
"""
import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib

APP_ID = "ru.exzvps.chat.mobile.preview"
VERSION = "0.1.0-preview.1"
CAPACITOR = "8.6.0"
BUILD_TOOLS = "36.0.0"
APK_NAME = "chat-mobile-preview-debug.apk"
OUTPUT_NAMES = {APK_NAME, "SHA256SUMS.txt", "provenance.json"}
MAX_APK = 256 * 1024 * 1024
MAX_MEMBER = 64 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_ENTRIES = 20000
MAX_WWW = 128 * 1024 * 1024
CSP = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' chat-resource: wss://chat.krista.ru/livekit wss://chat.krista.ru/livekit/ https://chat.krista.ru/livekit https://chat.krista.ru/livekit/; img-src 'self' data: blob: chat-resource: https:; media-src 'self' blob: chat-resource: https://chat.krista.ru/media/stickers/; font-src 'self' data:; worker-src 'self' blob:; frame-src 'none'; child-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"
FIREBASE_PROJECT = "chat-krista"
FIREBASE_SENDER = "365354093562"
FIREBASE_APP_ID = "1:365354093562:android:d61fa019921e44ed6bb243"
FIREBASE_API_KEY = re.compile(r"AIza[A-Za-z0-9_-]{35}")
REQUIRED_CLASSES = {"Lru/exzvps/chat/mobile/preview/" + name + ";" for name in ("ChatMobilePlugin", "GuardedMessageHandler", "ChatRuntime")}
RELEASE_CLASSES = REQUIRED_CLASSES | {"Lru/exzvps/chat/mobile/preview/" + name + ";" for name in (
    "NativeUpdater", "PublicUpdateFeed", "UpdatePolicy", "UpdateInstallReceiver", "UpdateCache",
    "NativePush", "ChatMessagingService", "PushEnvelope", "ChatPolicy", "ShareIntent", "ShareInbox")}
# Verified installed @capacitor/cli8.6.0 cordova.js136-139,218-230: no-plugin
# copy creates ONLY these two EMPTY public files, never arbitrary plugin JS.
EMPTY_CORDOVA = {"assets/public/cordova.js", "assets/public/cordova_plugins.js"}
# Exact OkHttp Android5.5.1 / Firebase Messaging26.0.1 AAR bytes confirmed in
# real APKs by CI43210511930 / CI43214785778; no extension/prefix allowances.
# AndroidX annotation-jvm1.10.0 LICENSE: official JAR expected bytes below;
# CI43223171982 matched path/size only. Actual APK body must still match this pin.
# transport-runtime5.0.0 schema: official AAR expected bytes; CI43226724501
# matched path/size only. Actual APK body must still match this pin.
# framework14.0.1 public SDK test HTML, outside assets/public: official JAR
# expected bytes; CI43229953100/43240596120 matched paths/sizes, not body SHAs.
VERIFIED_SDK_MEMBERS = {"assets/PublicSuffixDatabase.list": (132737, "c75ab827afd7ffff59a51b14729c25dbfc3b45237eb40ccf02bec7b7d44304a4"),
                        "messaging_event.proto": (2381, "0b134a9ffe21416fe225f374f44f6eca58b47519feae4c90b82e25677e8d56ce"),
                        "messaging_event_extension.proto": (883, "1b9c7669ea81fa9233cce0ca5e4b5f0478071c34fb40deea40d703c4565c42c6"),
                        "META-INF/androidx/annotation/annotation/LICENSE.txt": (10175, "809fa1ed21450f59827d1e9aec720bbc4b687434fa22283c6cb5dd82a47ab9c0"),
                        "client_analytics.proto": (2982, "0c76732776772b260528558f9b675a49529cad785c421ca11b487179b8162610"),
                        "org/apache/cordova/allowlist/index.html": (2109, "5540004eb5fba60d58e9ecc4da04652841d4fac98c2a9ecae594ca5afccf080b"),
                        "org/apache/cordova/allowlist/index2.html": (1683, "479c0823d6d57965d0903fa682ca4e5f8d287c4a8737dd0ff637495987e5fc57")}
# Exact AAPT anonymous launcher XML path/size from CI43220267458; format gate,
# not a vendor content hash or a general allowance for dollar-named resources.
COMPILED_ICON_XML_PATH = "res/drawable-v24/$ic_launcher_foreground__0.xml"
COMPILED_ICON_XML_SIZE = 788
# AGP's release path for res/raw/zxing_beep.ogg from the official
# com.journeyapps:zxing-android-embedded:4.3.0 AAR. No other audio is allowed.
ZXING_RELEASE_AUDIO = {"res/E5.ogg": (6401, "9bd6f5856d9162d4a41c016976edc4bfc2dfbbff9d98f05a362a50fa678dd5bc")}
# The pinned release toolchain packages a compiled ART baseline profile and its metadata.
RELEASE_PROFILES = {"assets/dexopt/baseline.prof": b"pro\x00010\x00", "assets/dexopt/baseline.profm": b"prm\x00002\x00"}
MAX_PROFILE = 256 * 1024
# Fixed candidate IDs: only resources not currently VERIFIED are diagnosed.
REJECTED_SDK_DIAGNOSTICS = {"messaging_event.proto": "firebase-messaging-event-proto",
                            "messaging_event_extension.proto": "firebase-messaging-event-extension-proto"}
SDK_PROPERTIES = {name + ".properties" for name in (
    "firebase-annotations", "firebase-appcheck-interop", "firebase-common", "firebase-common-ktx",
    "firebase-components", "firebase-datatransport", "firebase-encoders", "firebase-encoders-json",
    "firebase-encoders-proto", "firebase-iid-interop", "firebase-installations", "firebase-installations-interop",
    "firebase-measurement-connector", "firebase-messaging", "play-services-base", "play-services-basement",
    "play-services-cloud-messaging", "play-services-stats", "play-services-tasks", "transport-api",
    "transport-backend-cct", "transport-runtime", "protolite-well-known-types")}
RAW_SUFFIXES = {".java", ".kt", ".kts", ".ts", ".tsx", ".map", ".go", ".sql", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".env", ".yaml", ".yml", ".sh", ".class",
                ".py", ".pyc", ".c", ".cc", ".cpp", ".h", ".rs", ".swift", ".p8", ".mobileprovision",
                ".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".7z", ".rar", ".apk", ".aab", ".jar", ".aar"}
PRIVATE_PARTS = {".git", ".github", "backend", "frontend", "node_modules", "src", "secrets", "credentials"}


class VerificationError(Exception):
    """A deliberately public-safe validation error; never attach SDK output."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def secure_path(value, directory=False, missing=False):
    path = Path(os.path.abspath(os.fspath(value)))
    for current in (path, *path.parents):
        require(not current.is_symlink(), "symlink path rejected")
    if missing:
        require(not os.path.lexists(path), "output already exists")
        require(path.parent.is_dir(), "output parent missing")
    else:
        require(path.is_dir() if directory else path.is_file(), "required regular path missing")
    return path


def read_small(path, limit=1024 * 1024):
    path = secure_path(path)
    require(path.stat().st_size <= limit, "metadata size limit")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, "metadata size limit")
    return data


def strict_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise VerificationError("invalid JSON metadata") from error


def canonical_name(name, directory=False):
    require(isinstance(name, str) and 0 < len(name) <= 512, "invalid ZIP path")
    require(re.fullmatch(r"[A-Za-z0-9_.$@+/-]+", name) is not None, "noncanonical ZIP path")
    parts = name[:-1].split("/") if directory and name.endswith("/") else name.split("/")
    require(all(part not in ("", ".", "..") for part in parts), "ZIP traversal rejected")
    require(not any(part.lower() in PRIVATE_PARTS for part in parts), "private source path rejected")
    basename = parts[-1].lower()
    require(Path(basename).suffix not in RAW_SUFFIXES, "raw source or key rejected")
    require(not re.search(r"(?:google-services|service[-_]account|credential|secret|private[-_]key|password|^\.env)", basename), "credential configuration rejected")
    return "/".join(parts)


class BundleHTML(HTMLParser):
    # This accepts the known generated shell, not the HTML5 tree-builder's error
    # recovery. Inert/foreign containers and implicit head closes fail closed.
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    HEAD_CHILDREN = {"meta", "link", "script", "title", "style"}
    INERT_OR_FOREIGN = {"template", "noscript", "svg", "math", "foreignobject", "iframe", "object", "xmp", "plaintext", "textarea", "noframes"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.position = 0
        self.heads = 0
        self.csp = []
        self.scripts = []
        self.stack = []
        self.html_seen = False
        self.head_closed = False
        self.body_seen = False

    def handle_starttag(self, tag, attrs):
        self.position += 1
        require(len({key for key, _ in attrs}) == len(attrs), "duplicate HTML attribute")
        values = dict(attrs)
        require(not any(key.startswith("on") for key in values), "inline HTML handler rejected")
        require(tag not in self.INERT_OR_FOREIGN, "inert or foreign HTML context rejected")
        if tag == "html":
            require(not self.stack and not self.html_seen, "unexpected HTML root")
            self.html_seen = True
        elif tag == "head":
            require(self.stack == ["html"] and not self.heads and not self.body_seen, "unexpected HTML head")
            self.heads += 1
        elif tag == "body":
            require(self.stack == ["html"] and self.head_closed and not self.body_seen, "unexpected HTML body")
            self.body_seen = True
        else:
            if self.stack == ["html", "head"]:
                require(tag in self.HEAD_CHILDREN, "implicit HTML head close rejected")
            else:
                require(self.stack[:2] == ["html", "body"], "nested head content rejected")
            if tag in self.HEAD_CHILDREN:
                require(self.stack == ["html", "head"], "critical HTML tag must be active direct head child")
        if tag == "meta" and str(values.get("http-equiv", "")).lower() == "content-security-policy":
            self.csp.append((self.position, values.get("content")))
        if tag == "script":
            src = values.get("src", "")
            require(isinstance(src, str) and re.fullmatch(r"/[A-Za-z0-9_./@-]+\.m?js", src), "nonlocal script rejected")
            canonical_name(src[1:])
            self.scripts.append((self.position, values))
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        require(tag in self.VOID, "self-closing nonvoid HTML tag rejected")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        require(tag not in self.VOID and self.stack and self.stack[-1] == tag, "unbalanced HTML shell rejected")
        self.stack.pop()
        if tag == "head":
            self.head_closed = True

    def handle_data(self, data):
        parent = self.stack[-1] if self.stack else None
        if parent == "script":
            require(not data.strip(), "inline script rejected")
        elif parent not in {"title", "style"} and ("head" in self.stack or parent in {None, "html"}):
            require(not data.strip(" \t\n\r\f"), "implicit HTML head/body content rejected")

    def validate(self):
        require(self.html_seen and self.head_closed and not self.stack, "incomplete HTML shell rejected")
        require(self.heads == 1 and len(self.csp) == 1 and self.csp[0][1] == CSP, "bundled CSP mismatch")
        bootstrap = [(position, attrs) for position, attrs in self.scripts if attrs.get("src") == "/mobile-bootstrap.js"]
        modules = [position for position, attrs in self.scripts if attrs.get("type") == "module"]
        require(len(bootstrap) == 1 and bootstrap[0][1] == {"src": "/mobile-bootstrap.js"}, "bootstrap is not blocking classic script")
        require(modules and self.csp[0][0] < bootstrap[0][0] < min(modules), "bootstrap/module ordering mismatch")


def check_config(data):
    config = strict_json(data)
    require(isinstance(config, dict) and set(config) <= {"appId", "appName", "webDir", "server", "plugins"}, "native config keys rejected")
    require((config.get("appId"), config.get("appName"), config.get("webDir")) == (APP_ID, "Chat", "www"), "native config identity mismatch")
    server = config.get("server", {})
    require(isinstance(server, dict) and set(server) <= {"hostname", "androidScheme", "iosScheme", "cleartext"}, "remote native UI rejected")
    require(server.get("hostname") == "krista.localhost" and server.get("androidScheme") == "https" and server.get("cleartext") is False, "native local origin mismatch")
    require(server.get("iosScheme", "capacitor") == "capacitor", "native scheme mismatch")
    require(config.get("plugins") == {"CapacitorHttp": {"enabled": False}, "CapacitorCookies": {"enabled": False}}, "generic native transport rejected")


def source_bundle(source):
    mobile = source / "mobile"
    require(not os.path.lexists(mobile / "android/app/google-services.json"), "Firebase app configuration rejected")
    package = strict_json(read_small(mobile / "package.json"))
    require(isinstance(package, dict), "invalid mobile package metadata")
    require(isinstance(package.get("dependencies", {}), dict) and isinstance(package.get("devDependencies", {}), dict), "invalid dependency metadata")
    dependencies = {**package.get("dependencies", {}), **package.get("devDependencies", {})}
    for name in ("@capacitor/core", "@capacitor/android", "@capacitor/cli"):
        require(dependencies.get(name) == CAPACITOR, "Capacitor version mismatch")
    require(not any(name.startswith("cordova-") for name in dependencies), "Cordova plugin dependency rejected")
    for name in ("android", "cli"):
        installed = strict_json(read_small(mobile / f"node_modules/@capacitor/{name}/package.json"))
        require(isinstance(installed, dict) and installed.get("version") == CAPACITOR, "installed Capacitor version mismatch")
    www = secure_path(mobile / "www", directory=True)
    files = {}
    total = 0
    for path in sorted(www.rglob("*")):
        require(not path.is_symlink(), "bundle symlink rejected")
        if path.is_dir():
            continue
        require(path.is_file(), "nonregular bundle entry")
        name = canonical_name(path.relative_to(www).as_posix())
        require(len(files) < 4096 and path.stat().st_size <= 32 * 1024 * 1024, "bundle size limit")
        data = read_small(path, 32 * 1024 * 1024)
        require(name not in {"cordova.js", "cordova_plugins.js"} and not name.startswith("plugins/"), "generated SDK path in original WWW rejected")
        total += len(data)
        require(total <= MAX_WWW, "bundle total size limit")
        files[name] = (len(data), hashlib.sha256(data).hexdigest())
    require({"index.html", "mobile-bootstrap.js", "mobile-native.css"} <= files.keys(), "bundled UI incomplete")
    parser = BundleHTML()
    try:
        parser.feed(read_small(www / "index.html").decode("utf-8"))
        parser.close()
    except (UnicodeError, ValueError) as error:
        raise VerificationError("invalid bundled HTML") from error
    parser.validate()
    for _, attrs in parser.scripts:
        require(attrs["src"][1:] in files, "bundled script missing")
    native = mobile / "android/app/src/main/assets"
    config = read_small(native / "capacitor.config.json")
    check_config(config)
    require(strict_json(read_small(native / "capacitor.plugins.json")) == [], "unexpected native plugins")
    bridge = read_small(mobile / "node_modules/@capacitor/android/capacitor/src/main/assets/native-bridge.js", MAX_MEMBER)
    native_assets = {"assets/native-bridge.js": (len(bridge), hashlib.sha256(bridge).hexdigest())}
    lines = "".join(digest + "  " + name + "\n" for name, (_, digest) in sorted(files.items()))
    return files, native_assets, {"files": len(files), "bytes": total, "tree_sha256": hashlib.sha256(lines.encode()).hexdigest()}


def run_sdk(command, *, max_output=256 * 1024, timeout=60):
    """Bound stdout+stderr while running only our child process group, never a shell."""
    env = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8", "LC_ALL": "C"}
    if os.environ.get("JAVA_HOME"):
        env["JAVA_HOME"] = os.environ["JAVA_HOME"]
    process = None
    completed = False
    try:
        process = subprocess.Popen([str(part) for part in command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
        output = bytearray()
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                require(remaining > 0, "SDK command timeout")
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    require(len(output) + len(chunk) <= max_output, "SDK output limit")
                    output.extend(chunk)
        remaining = deadline - time.monotonic()
        require(remaining > 0, "SDK command timeout")
        require(process.wait(timeout=remaining) == 0, "SDK command failed")
        text = output.decode("utf-8", errors="strict")
        completed = True
        return text
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise VerificationError("SDK command failed") from error
    finally:
        if process is not None:
            # The wrapper may exit while its Java child still holds stdout. Kill our
            # entire group on failure even if the immediate parent has already exited.
            if not completed or process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


def release_inputs(value, *, unsigned=False):
    expected = {"version_name", "version_code", "certificate_sha256"} | (set() if unsigned else {"certificate_sha1"})
    require(isinstance(value, dict) and set(value) == expected, "invalid release inputs")
    require(type(value["version_code"]) is int and 0 < value["version_code"] <= 2100000000, "invalid release version code")
    require(isinstance(value["version_name"], str) and re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,63}", value["version_name"]), "invalid release version name")
    sizes = {"certificate_sha256": 64} if unsigned else {"certificate_sha256": 64, "certificate_sha1": 40}
    for name, size in sizes.items():
        fingerprint = value[name]
        require(isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]+", fingerprint) and len(fingerprint) == size,
                "invalid release certificate fingerprint")
    return dict(value)


def verify_firebase_resources(text, api_key):
    expected = {"google_app_id": FIREBASE_APP_ID, "gcm_defaultSenderId": FIREBASE_SENDER,
                "project_id": FIREBASE_PROJECT, "google_api_key": api_key}
    config = None
    found = set()
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith("config "):
            config = line.strip()
        resource = re.match(r"\s+resource 0x[0-9a-f]{8} ([^: ]+):string/(\w+):", line)
        if not resource or resource[2] not in expected:
            continue
        name = resource[2]
        require(resource[1] == APP_ID and config == "config (default):" and name not in found,
                "unexpected Firebase resource scope")
        value = re.fullmatch(r'\s+\(string(?:8|16)\) "([^"\\]+)"', lines[index + 1]) if index + 1 < len(lines) else None
        require(value and value[1] == expected[name], "compiled Firebase resource mismatch")
        found.add(name)
    require(found == set(expected), "required compiled Firebase resources missing")


def release_manifest(text):
    nodes, stack = [], []
    for line in text.splitlines():
        element = re.fullmatch(r"( *)E: ([A-Za-z0-9_-]+)(?: .*|)", line)
        if element:
            indent, tag = len(element[1]), element[2]
            while stack and stack[-1]["indent"] >= indent:
                stack.pop()
            node = {"tag": tag, "indent": indent, "attributes": {}, "children": []}
            if stack:
                stack[-1]["children"].append(node)
            nodes.append(node)
            require(len(nodes) <= 2048, "compiled manifest limit")
            stack.append(node)
        else:
            attribute = re.fullmatch(r"( *)A: android:([A-Za-z0-9_]+)(?:\(0x[0-9a-f]+\))?=(.*)", line)
            if attribute:
                require(stack and len(attribute[1]) > stack[-1]["indent"], "invalid compiled manifest scope")
                values = stack[-1]["attributes"]
                require(attribute[2] not in values, "duplicate compiled manifest attribute")
                values[attribute[2]] = attribute[3]
    def name(node):
        match = re.match(r'"([A-Za-z0-9_.]+)"(?: |$)', node["attributes"].get("name", ""))
        return match[1] if match else None
    require(nodes and nodes[0]["tag"] == "manifest", "compiled manifest missing")
    permissions = [name(node) for node in nodes if node["tag"] == "uses-permission"]
    expected = {"android.permission.INTERNET", "android.permission.POST_NOTIFICATIONS", "android.permission.REQUEST_INSTALL_PACKAGES"}
    require(expected <= set(permissions) and len(permissions) == len(set(permissions)) and None not in permissions, "installer permission mismatch")
    require(not set(permissions) & {"android.permission.INSTALL_PACKAGES", "android.permission.MANAGE_EXTERNAL_STORAGE", "android.permission.REQUEST_DELETE_PACKAGES"}, "unexpected privileged installer permission")
    receivers = [node for node in nodes if node["tag"] == "receiver" and name(node) in {".UpdateInstallReceiver", APP_ID + ".UpdateInstallReceiver"}]
    require(len(receivers) == 1 and not receivers[0]["children"] and receivers[0]["attributes"].get("exported") == "(type 0x12)0x0", "installer receiver must be private and explicit")
    apps = [node for node in nodes[0]["children"] if node["tag"] == "application"]
    require(len(apps) == 1, "compiled application manifest missing")
    components = apps[0]["children"]
    for option in ("firebase_messaging_auto_init_enabled", "firebase_analytics_collection_enabled"):
        flags = [node["attributes"].get("value") for node in components if node["tag"] == "meta-data" and name(node) == option]
        require(flags == ["(type 0x12)0x0"], "Firebase must stay explicit opt-in")
    provider_name = "com.google.firebase.provider.FirebaseInitProvider"
    providers = [node for node in components if node["tag"] == "provider"]
    require(sum(name(node) == provider_name for node in providers) == 1, "Firebase initializer missing")
    for node in providers:
        require(name(node) in {provider_name, "androidx.startup.InitializationProvider"}
                and node["attributes"].get("exported") == "(type 0x12)0x0", "general content provider rejected")
    services = [node for node in components if node["tag"] == "service" and name(node) in {".ChatMessagingService", APP_ID + ".ChatMessagingService"}]
    require(len(services) == 1 and services[0]["attributes"].get("exported") == "(type 0x12)0x0", "private FCM service missing")
    actions = [name(action) for child in services[0]["children"] if child["tag"] == "intent-filter"
               for action in child["children"] if action["tag"] == "action"]
    require(actions == ["com.google.firebase.MESSAGING_EVENT"], "FCM service action mismatch")


def tool_metadata(build_tools, candidate, release=None, firebase_api_key=None, *, unsigned=False):
    tools = secure_path(build_tools, directory=True)
    properties = read_small(tools / "source.properties", 65536).decode("utf-8")
    require(re.findall(r"(?m)^Pkg\.Revision\s*=\s*([^\r\n]+)\s*$", properties) == [BUILD_TOOLS], "SDK build-tools revision mismatch")
    signer = secure_path(tools / "apksigner")
    aapt = secure_path(tools / "aapt")
    require(os.access(signer, os.X_OK) and os.access(aapt, os.X_OK), "SDK tools not executable")
    signer_version = run_sdk([signer, "version"], max_output=4096).strip()
    aapt_version = run_sdk([aapt, "version"], max_output=4096).strip()
    require(re.fullmatch(r"[0-9][0-9A-Za-z._+-]{0,63}", signer_version), "unrecognized apksigner version")
    require(re.fullmatch(r"Android Asset Packaging Tool, v[0-9A-Za-z._+-]{1,96}", aapt_version), "unrecognized aapt version")
    certificate = "" if unsigned else verify_signature(signer, candidate, release)
    badging = run_sdk([aapt, "dump", "badging", candidate])
    packages = re.findall(r"(?m)^package: ([^\r\n]+)", badging)
    require(len(packages) == 1, "missing package metadata")
    fields = dict(re.findall(r"([A-Za-z][A-Za-z0-9]*)='([^']*)'", packages[0]))
    expected_version = (VERSION, "1") if release is None else (release["version_name"], str(release["version_code"]))
    require((fields.get("name"), fields.get("versionName"), fields.get("versionCode")) == (APP_ID, *expected_version), "APK package/version mismatch")
    require(re.findall(r"(?m)^sdkVersion:'([0-9]+)'\s*$", badging) == ["24"], "APK min SDK mismatch")
    require(re.findall(r"(?m)^targetSdkVersion:'([0-9]+)'\s*$", badging) == ["36"], "APK target SDK mismatch")
    debuggable = re.search(r"(?m)^application-debuggable\s*$", badging) is not None
    require(debuggable if release is None else not debuggable, "APK debug/release mode mismatch")
    require(re.search(r"(?m)^application-label:'Chat'\s*$", badging), "APK display name mismatch")
    if release is not None:
        release_manifest(run_sdk([aapt, "dump", "xmltree", candidate, "AndroidManifest.xml"], max_output=1024 * 1024))
        resources = run_sdk([aapt, "dump", "--values", "resources", candidate], max_output=8 * 1024 * 1024)
        verify_firebase_resources(resources, firebase_api_key)
    else:
        resources = run_sdk([aapt, "dump", "resources", candidate], max_output=8 * 1024 * 1024)
        require(not re.search(r":string/(?:google_app_id|gcm_defaultSenderId|google_api_key|google_crash_reporting_api_key|default_web_client_id|firebase_database_url|google_storage_bucket)\b", resources), "compiled Firebase configuration rejected")
    return {"build_tools": BUILD_TOOLS, "apksigner": signer_version, "aapt": aapt_version, "python": platform.python_version()}, certificate


def verify_signature(signer, candidate, release):
    verified = run_sdk([signer, "verify", "--verbose", "--print-certs", candidate])
    require(re.search(r"(?m)^Verifies\s*$", verified), "APK signature not verified")
    require(re.findall(r"(?m)^Number of signers: ([0-9]+)\s*$", verified) == ["1"], "unexpected APK signers")
    require(re.search(r"(?m)^Verified using v2 scheme \(APK Signature Scheme v2\): true\s*$", verified), "APK v2 signature required")
    subjects = re.findall(r"(?m)^Signer #1 certificate DN: ([^\r\n]+)", verified)
    digests = re.findall(r"(?m)^Signer #1 certificate SHA-256 digest: ([0-9a-fA-F]{64})\s*$", verified)
    require(len(subjects) == len(digests) == 1, "missing APK certificate metadata")
    if release is None:
        require(sorted(part.strip() for part in subjects[0].split(",")) == ["C=US", "CN=Android Debug", "O=Android"], "non-debug signing identity rejected")
    else:
        require(not re.search(r"(?:^|,)\s*CN\s*=\s*Android Debug\s*(?:,|$)", subjects[0], re.I), "debug signing identity rejected")
        sha1 = re.findall(r"(?m)^Signer #1 certificate SHA-1 digest: ([0-9a-fA-F]{40})[ \t]*$", verified)
        require(digests[0].lower() == release["certificate_sha256"] and [value.lower() for value in sha1] == [release["certificate_sha1"]],
                "release signing certificate mismatch")
    return digests[0].lower()


def dex_classes(data, required_classes=REQUIRED_CLASSES):
    require(len(data) >= 112 and data[:8] in {b"dex\n" + version + b"\0" for version in (b"035", b"037", b"038", b"039", b"040")}, "unsupported DEX header")
    integer = lambda offset: struct.unpack_from("<I", data, offset)[0]
    require((integer(32), integer(36), integer(40)) == (len(data), 112, 0x12345678), "invalid DEX bounds")
    require(hashlib.sha1(data[32:]).digest() == data[12:32] and zlib.adler32(data[12:]) & 0xFFFFFFFF == integer(8), "invalid DEX integrity")
    strings, string_offset = integer(56), integer(60)
    types, type_offset = integer(64), integer(68)
    classes, class_offset = integer(96), integer(100)
    require(strings <= 2000000 and types <= 65535 and classes <= 65535, "DEX table limit")
    for count, offset, width in [(strings, string_offset, 4), (types, type_offset, 4), (classes, class_offset, 32)]:
        require(offset >= 112 and offset + count * width <= len(data), "invalid DEX table bounds")
    result = set()
    for index in range(classes):
        type_index = integer(class_offset + index * 32)
        require(type_index < types, "invalid DEX class index")
        string_index = integer(type_offset + type_index * 4)
        require(string_index < strings, "invalid DEX string index")
        offset = integer(string_offset + string_index * 4)
        require(112 <= offset < len(data), "invalid DEX string offset")
        for _ in range(5):
            require(offset < len(data), "invalid DEX string length")
            byte = data[offset]
            offset += 1
            if byte < 128:
                break
        else:
            raise VerificationError("invalid DEX string length")
        end = data.find(b"\0", offset, min(offset + 8192, len(data)))
        require(end >= offset, "invalid DEX descriptor")
        descriptor = data[offset:end].decode("ascii", errors="replace")
        if descriptor in required_classes:
            result.add(descriptor)
    return result


def package_member(name):
    if name in {"AndroidManifest.xml", "resources.arsc", "DebugProbesKt.bin"} or re.fullmatch(r"classes(?:[2-9]|[1-9][0-9]+)?\.dex", name):
        return True
    if name in SDK_PROPERTIES:
        return True
    if re.fullmatch(r"res/[a-z0-9_-]+/[A-Za-z0-9_.-]+\.(?:xml|png|webp|jpg|jpeg|gif|ttf|otf)", name):
        return True
    if re.fullmatch(r"lib/(?:arm64-v8a|armeabi-v7a|x86|x86_64)/lib[A-Za-z0-9_.-]+\.so", name):
        return True
    if re.fullmatch(r"kotlin/[A-Za-z0-9_/-]+\.kotlin_builtins", name):
        return True
    return re.fullmatch(r"META-INF/(?:MANIFEST\.MF|[A-Z0-9_-]{1,32}\.(?:SF|RSA|DSA|EC)|[A-Za-z0-9_.-]+\.(?:version|kotlin_module)|(?:LICENSE|NOTICE)(?:\.[A-Za-z0-9_.-]+)?|com/android/build/gradle/app-metadata\.properties|services/[A-Za-z0-9_.$-]+)", name) is not None


def diagnose_rejected_sdk_member(archive, info):
    identifier = REJECTED_SDK_DIAGNOSTICS.get(info.filename)
    if identifier is None:
        return
    prefix = "android-artifact: rejected-sdk-candidate id=" + identifier
    limit = 1024 * 1024
    if info.file_size > limit:
        print(prefix + " metadata=over-limit", file=sys.stderr)
        return
    try:
        with archive.open(info) as stream:
            data = stream.read(limit + 1)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error):
        print(prefix + " metadata=unavailable", file=sys.stderr)
        return
    if len(data) > limit or len(data) != info.file_size:
        print(prefix + " metadata=unavailable", file=sys.stderr)
        return
    print(f"{prefix} bytes={len(data)} sha256={hashlib.sha256(data).hexdigest()}", file=sys.stderr)


def optimized_release_resource(name):
    # AGP's release resource path optimizer emits short, case-sensitive ZIP names.
    # They are read by Android as an archive, never extracted to the runner filesystem.
    return re.fullmatch(r"res/[A-Za-z0-9_-]{2,3}(?:\.9)?\.(?:xml|png)", name) is not None


def inspect_apk(candidate, source_files, native_assets, required_classes=REQUIRED_CLASSES):
    seen, folded, found, total = set(), {}, set(), 0
    release = required_classes == RELEASE_CLASSES
    payload = {}
    with zipfile.ZipFile(candidate) as archive:
        require(not archive.comment and len(archive.infolist()) <= MAX_ENTRIES, "APK ZIP metadata limit")
        files = {}
        for info in archive.infolist():
            name = canonical_name(info.filename, info.is_dir())
            require(info.orig_filename == info.filename and name not in seen, "duplicate or truncated ZIP path")
            seen.add(name)
            mode = info.external_attr >> 16
            require(stat.S_IFMT(mode) in (0, stat.S_IFREG, stat.S_IFDIR) and not stat.S_ISLNK(mode), "nonregular ZIP entry")
            optimized = release and optimized_release_resource(name)
            if optimized:
                require(not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG) and not info.external_attr & 0x10,
                        "optimized resource must be regular")
            require(name.casefold() not in folded or (optimized and folded[name.casefold()]), "case-colliding ZIP path")
            folded[name.casefold()] = optimized
            require(not info.comment and not info.flag_bits & 1 and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), "unsupported ZIP encoding")
            require(info.file_size <= MAX_MEMBER and info.file_size <= max(info.compress_size, 1) * 500, "APK member size/compression limit")
            total += info.file_size
            require(total <= MAX_TOTAL, "APK total size limit")
            if release and name in RELEASE_PROFILES:
                require(not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG) and not info.external_attr & 0x10
                        and 8 < info.file_size <= MAX_PROFILE, "invalid release baseline profile entry")
            if name in VERIFIED_SDK_MEMBERS or name == COMPILED_ICON_XML_PATH or (release and name in ZXING_RELEASE_AUDIO):
                require(not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG) and not info.external_attr & 0x10, "SDK resource must be a regular file")
            if name == COMPILED_ICON_XML_PATH:
                require(info.file_size == COMPILED_ICON_XML_SIZE, "compiled icon XML size mismatch")
            if info.is_dir():
                require(name.split("/", 1)[0] in {"assets", "res", "META-INF", "kotlin", "lib"} and info.file_size == 0, "unexpected ZIP directory")
            else:
                files[name] = info
        for name in files:
            require(not any("/".join(name.split("/")[:i]) in files for i in range(1, len(name.split("/")))), "ZIP file/directory collision")
        required = {"AndroidManifest.xml", "resources.arsc", "classes.dex", "assets/capacitor.config.json", "assets/capacitor.plugins.json", "assets/native-bridge.js"}
        expected = {"assets/public/" + name: value for name, value in source_files.items()}
        expected.update(native_assets)
        require(required | expected.keys() <= files.keys(), "APK assets/package incomplete")
        if release and RELEASE_PROFILES.keys() & files.keys():
            require(RELEASE_PROFILES.keys() <= files.keys(), "incomplete release baseline profile pair")
        for name, info in files.items():
            profile = release and name in RELEASE_PROFILES
            zxing_audio = ZXING_RELEASE_AUDIO.get(name) if release else None
            if not (name in expected or name in VERIFIED_SDK_MEMBERS or name == COMPILED_ICON_XML_PATH or name in EMPTY_CORDOVA or name in {"assets/capacitor.config.json", "assets/capacitor.plugins.json"} or package_member(name) or profile or zxing_audio or (release and optimized_release_resource(name))):
                namespace = name.split("/", 1)[0] if "/" in name else ""
                namespace = namespace if namespace in {"assets", "res", "META-INF", "kotlin", "lib"} else ("root" if not namespace else "other")
                shape = "generated-xml" if namespace == "res" and "$" in name.rsplit("/", 1)[-1] and name.endswith(".xml") else "other"
                print(f"android-artifact: rejected-member namespace={namespace} path-sha256={hashlib.sha256(name.encode()).hexdigest()} bytes={info.file_size} shape={shape}", file=sys.stderr)
                for diagnostic_name in REJECTED_SDK_DIAGNOSTICS:
                    if diagnostic_name in files and diagnostic_name not in VERIFIED_SDK_MEMBERS:
                        diagnose_rejected_sdk_member(archive, files[diagnostic_name])
                raise VerificationError("unexpected APK member")
            if name in EMPTY_CORDOVA and name not in expected:
                require(info.file_size == 0, "nonempty Cordova generated extra")
            digest = hashlib.sha256()
            length = 0
            keep = profile or name.endswith(".dex") or name == COMPILED_ICON_XML_PATH or name in {"assets/capacitor.config.json", "assets/capacitor.plugins.json"} or name in SDK_PROPERTIES
            collected = bytearray()
            with archive.open(info) as stream:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    length += len(chunk)
                    require(length <= MAX_MEMBER and length <= info.file_size, "APK inflated member limit")
                    digest.update(chunk)
                    if keep:
                        collected.extend(chunk)
            require(length == info.file_size, "APK member length mismatch")
            payload[name] = (length, digest.hexdigest())
            if name in expected:
                require((length, digest.hexdigest()) == expected[name], "APK bundled asset mismatch")
            if name in VERIFIED_SDK_MEMBERS:
                require((length, digest.hexdigest()) == VERIFIED_SDK_MEMBERS[name], "APK pinned SDK resource mismatch")
            if zxing_audio:
                require((length, digest.hexdigest()) == zxing_audio, "APK pinned ZXing audio mismatch")
            if name.endswith(".dex"):
                found.update(dex_classes(bytes(collected), required_classes))
            elif profile:
                require(collected.startswith(RELEASE_PROFILES[name]), "baseline profile format mismatch")
            elif name == COMPILED_ICON_XML_PATH:
                require(len(collected) == COMPILED_ICON_XML_SIZE and struct.unpack_from("<HHI", collected) == (3, 8, len(collected)), "compiled icon binary XML header mismatch")
            elif name == "assets/capacitor.config.json":
                check_config(bytes(collected))
            elif name == "assets/capacitor.plugins.json":
                require(strict_json(bytes(collected)) == [], "APK native plugins rejected")
            elif name in SDK_PROPERTIES:
                require(length <= 16384 and re.fullmatch(rb"[A-Za-z0-9_.=+\- \r\n]*", collected), "unexpected SDK property content")
        require(found == required_classes, "native ChatMobile class definitions missing")
    return payload


def checked_cleanup(root, expected_parent, allowed):
    require(root.resolve() == root and root.parent == expected_parent and not root.is_symlink(), "unsafe temporary cleanup path")
    for path in root.iterdir():
        require(path.name in allowed and path.is_file() and not path.is_symlink(), "unexpected cleanup entry")
    for path in root.iterdir():
        path.unlink()
    root.rmdir()


def stage_output(output, candidate, provenance, metadata=None):
    name = provenance["apk"]["name"]
    allowed = {name, "provenance.json", "SHA256SUMS.txt"} | ({"android-update.json"} if metadata is not None else set())
    output.mkdir(mode=0o700)
    try:
        with (output / name).open("xb") as destination, candidate.open("rb") as source:
            shutil.copyfileobj(source, destination, 65536)
        encoded = (json.dumps(provenance, sort_keys=True, indent=2) + "\n").encode()
        with (output / "provenance.json").open("xb") as destination:
            destination.write(encoded)
        sums = provenance["apk"]["sha256"] + "  " + name + "\n" + hashlib.sha256(encoded).hexdigest() + "  provenance.json\n"
        if metadata is not None:
            data = (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode()
            with (output / "android-update.json").open("xb") as destination:
                destination.write(data)
            sums += hashlib.sha256(data).hexdigest() + "  android-update.json\n"
        with (output / "SHA256SUMS.txt").open("x", encoding="utf-8") as destination:
            destination.write(sums)
        require({path.name for path in output.iterdir()} == allowed, "unexpected output artifact")
    except Exception:
        checked_cleanup(output, output.parent, allowed)
        raise


def prepare(*, apk, output, source_commit, workflow_commit, build_tools, source=None, release=None,
            firebase_api_key=None, bundle_inputs=None, expected_payload=None):
    release = release_inputs(release) if release is not None else None
    if release is not None:
        require(isinstance(firebase_api_key, str) and FIREBASE_API_KEY.fullmatch(firebase_api_key), "invalid Firebase verification input")
    require(re.fullmatch(r"[0-9a-f]{40}", source_commit) and re.fullmatch(r"[0-9a-f]{40}", workflow_commit), "commit must be exact lowercase SHA40")
    apk = secure_path(apk)
    output = secure_path(output, missing=True)
    size = apk.stat().st_size
    require(0 < size <= MAX_APK, "APK file size limit")
    if bundle_inputs is None:
        source = secure_path(source, directory=True)
        require(not output.is_relative_to(source), "artifact output must be outside private export")
        bundle_inputs = source_bundle(source)
    else:
        require(release is not None and source is None, "detached verification is release only")
    source_files, native_assets, bundle = bundle_inputs
    print("android-artifact: phase=source-bundle-ok", file=sys.stderr)
    temporary = Path(tempfile.mkdtemp(prefix="chat-android-verify-")).resolve()
    parent = Path(tempfile.gettempdir()).resolve()
    require(temporary.parent == parent and temporary.name.startswith("chat-android-verify-"), "unsafe temporary directory")
    try:
        candidate = temporary / "candidate.apk"
        digest = hashlib.sha256()
        copied = 0
        with apk.open("rb") as source_stream, candidate.open("xb") as destination:
            while True:
                chunk = source_stream.read(65536)
                if not chunk:
                    break
                copied += len(chunk)
                require(copied <= MAX_APK, "APK copy size limit")
                digest.update(chunk)
                destination.write(chunk)
        require(copied == size, "APK changed during snapshot")
        candidate.chmod(0o400)
        payload = inspect_apk(candidate, source_files, native_assets, RELEASE_CLASSES if release is not None else REQUIRED_CLASSES)
        if expected_payload is not None:
            require(release is not None and payload == expected_payload, "APK payload changed while aligning or signing")
        print("android-artifact: phase=apk-inspection-ok", file=sys.stderr)
        tools, certificate = tool_metadata(build_tools, candidate, release, firebase_api_key)
        print("android-artifact: phase=sdk-verification-ok", file=sys.stderr)
        require(hashlib.sha256(candidate.read_bytes()).hexdigest() == digest.hexdigest(), "verified APK snapshot changed")
        provenance = {"schema_version": 1, "provenance_signed": False, "statement": "Unsigned build metadata; not an attestation or Android/device acceptance.",
                      "source_commit": source_commit, "workflow_commit": workflow_commit, "capacitor_version": CAPACITOR,
                      "package": {"application_id": APP_ID, "version_name": VERSION, "version_code": 1, "min_sdk": 24, "target_sdk": 36, "debuggable": True},
                      "signing": {"apk_signature_verified": True, "certificate_sha256": certificate, "debug_subject": "CN=Android Debug, O=Android, C=US", "trusted_release_identity": False},
                      "apk": {"name": APK_NAME, "bytes": copied, "sha256": digest.hexdigest()}, "tools": tools, "bundle": bundle,
                      "acceptance": {"android_device": False, "idp": False, "fcm_delivery": False, "play_release": False}}
        metadata = None
        if release is not None:
            name = f"chat-mobile-preview-{release['version_code']}.apk"
            provenance["package"].update(version_name=release["version_name"], version_code=release["version_code"], debuggable=False)
            provenance["signing"] = {"apk_signature_verified": True, "certificate_sha256": certificate, "trusted_release_identity": True}
            provenance["apk"]["name"] = name
            metadata = {"schemaVersion": 1, "platform": "android", "channel": "preview", "packageId": APP_ID,
                        "versionName": release["version_name"], "versionCode": release["version_code"], "assetName": name,
                        "size": copied, "sha256": digest.hexdigest(), "certificateSha256": certificate, "minSdk": 24}
        if metadata is None:
            stage_output(output, candidate, provenance)
        else:
            stage_output(output, candidate, provenance, metadata)
        return provenance
    except VerificationError:
        raise
    except (OSError, ValueError, TypeError, KeyError, struct.error, zipfile.BadZipFile, RuntimeError) as error:
        raise VerificationError("APK artifact verification failed") from error
    finally:
        checked_cleanup(temporary, parent, {"candidate.apk"})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("source", "apk", "output", "source-commit", "workflow-commit", "build-tools"):
        parser.add_argument("--" + option, required=True)
    args = parser.parse_args(argv)
    try:
        prepare(**vars(args))
        print(json.dumps({"files": sorted(OUTPUT_NAMES)}, separators=(",", ":")))
        return 0
    except VerificationError as error:
        print("android-artifact: reason-sha256=" + hashlib.sha256(str(error).encode()).hexdigest(), file=sys.stderr)
        print("android-artifact: verification failed; no public artifact was accepted", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError):
        print("android-artifact: verification failed; no public artifact was accepted", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
