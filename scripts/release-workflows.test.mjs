import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { load, JSON_SCHEMA } from 'js-yaml';

const workflow = await readFile(new URL('../.github/workflows/android-release.yml', import.meta.url), 'utf8');
const MAIN_ONLY = "github.repository == 'do-service/chat-apps' && github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'";
const KEY_SECRETS = /secrets\.ANDROID_(?:KEYSTORE_BASE64|KEYSTORE_PASSWORD|KEY_PASSWORD|KEY_ALIAS)/;
const SOURCE_SECRETS = /secrets\.GITLAB_READ_/;
const FIREBASE = 'ANDROID_FIREBASE_GOOGLE_SERVICES_JSON';
const SHA256 = 'ANDROID_SIGNING_CERT_SHA256';
const SHA1 = 'ANDROID_SIGNING_CERT_SHA1';
const from = (context, name) => '${{ ' + context + '.' + name + ' }}';

function assertPolicy(text) {
  const doc = load(text, { schema: JSON_SCHEMA });
  assert.deepEqual(Object.keys(doc.on), ['workflow_dispatch']);
  assert.deepEqual(doc.permissions, { contents: 'read' });
  assert.deepEqual(Object.keys(doc.jobs), ['build', 'sign']);
  const { build, sign } = doc.jobs;
  assert.equal(build.environment, 'android-release-build');
  assert.equal(sign.environment, 'android-release-sign');
  assert.equal(sign.needs, 'build');
  for (const job of [build, sign]) {
    assert.equal(job.if, MAIN_ONLY);
    assert.equal(job['runs-on'], 'ubuntu-24.04');
    assert.equal(job.permissions, undefined);
    for (const step of job.steps) {
      if (step.uses) assert.match(step.uses, /^actions\/(?:checkout|setup-node|setup-java|upload-artifact|download-artifact)@[0-9a-f]{40}$/);
      if (step.run) assert.doesNotMatch(step.run, /\$\{\{\s*(?:inputs|secrets|vars)\./);
      if (step.uses?.startsWith('actions/checkout@')) assert.equal(step.with['persist-credentials'], false);
    }
  }
  assert.doesNotMatch(text, /gh release|contents: write|id-token: write|pull_request_target:|set -x|--stacktrace|--debug|--info|actions\/cache@|GITHUB_ENV/);
  assert.doesNotMatch(JSON.stringify(doc.env), /(?:secrets|vars)\./);
  assert.doesNotMatch(JSON.stringify(build), KEY_SECRETS);
  assert.doesNotMatch(JSON.stringify(sign), /(?:npm |gradlew|sdkmanager|android-source\.mjs|--source ")/);
  assert.doesNotMatch(JSON.stringify(sign), SOURCE_SECRETS);
  const rootDependencies = build.steps.findIndex(step => step.run === 'npm ci --ignore-scripts');
  const helperTests = build.steps.findIndex(step => step.run?.includes('scripts/release-workflows.test.mjs'));
  const exportIndex = build.steps.findIndex(step => step.run?.includes('scripts/android-source.mjs'));
  assert.ok(rootDependencies >= 0 && rootDependencies < helperTests && helperTests < exportIndex);
  const bundle = build.steps.findIndex(step => step.run === 'npm run build && npm run bundle -- --android');
  const sync = build.steps.findIndex(step => step.run?.includes('cap sync android'));
  const unsigned = build.steps.findIndex(step => step.run?.includes('app-release-unsigned.apk'));
  assert.ok(bundle > exportIndex && sync > bundle && unsigned > sync);
  assert.equal(build.steps[sync].env.CHAT_MOBILE_PLATFORM, 'android');
  assert.deepEqual(build.steps[unsigned].env, { [FIREBASE]: from('secrets', FIREBASE), [SHA256]: from('vars', SHA256) });
  assert.match(build.steps[unsigned].run, /android_signing\.py --source/);
  const uploadInput = build.steps.findIndex(step => step.id === 'handoff');
  const buildCleanup = build.steps.findIndex(step => step.name.startsWith('Remove private source'));
  const handoff = build.steps[uploadInput];
  assert.ok(buildCleanup > unsigned && uploadInput > buildCleanup);
  assert.equal(build.steps[buildCleanup].if, 'always()');
  assert.equal(handoff.if, 'success()');
  assert.match(handoff.uses, /^actions\/upload-artifact@/);
  assert.deepEqual(handoff.with.path.trim().split('\n'), [
    '${{ runner.temp }}/android-release-handoff/candidate-unsigned.apk',
    '${{ runner.temp }}/android-release-handoff/build-inputs.json',
  ]);
  assert.equal(build.outputs.handoff_id, '${{ steps.handoff.outputs.artifact-id }}');
  const download = sign.steps.findIndex(step => step.uses?.startsWith('actions/download-artifact@'));
  assert.deepEqual(sign.steps[download].with, { 'artifact-ids': '${{ needs.build.outputs.handoff_id }}',
    path: '${{ runner.temp }}/android-release-handoff', 'merge-multiple': true });
  const verifyIndex = sign.steps.findIndex(step => step.id === 'verify');
  const verify = sign.steps[verifyIndex];
  assert.ok(download >= 0 && verifyIndex > download);
  assert.match(verify.run, /scripts\/android_release\.py/);
  assert.match(verify.run, /--handoff "\$RUNNER_TEMP\/android-release-handoff"/);
  assert.deepEqual(verify.env, { [FIREBASE]: from('secrets', FIREBASE), [SHA256]: from('vars', SHA256), [SHA1]: from('vars', SHA1),
    ANDROID_KEYSTORE_BASE64: from('secrets', 'ANDROID_KEYSTORE_BASE64'),
    ANDROID_KEYSTORE_PASSWORD: from('secrets', 'ANDROID_KEYSTORE_PASSWORD'), ANDROID_KEY_PASSWORD: from('secrets', 'ANDROID_KEY_PASSWORD') });
  for (const [job, allowed] of [[build, build.steps[unsigned]], [sign, verify]]) {
    assert.doesNotMatch(JSON.stringify(job.env ?? {}), /(?:secrets|vars)\./);
    for (const step of job.steps.filter(step => step !== allowed)) {
      assert.doesNotMatch(JSON.stringify(step), KEY_SECRETS);
      assert.doesNotMatch(JSON.stringify(step), /secrets\.ANDROID_FIREBASE|vars\.ANDROID_SIGNING_CERT/);
      if (step !== build.steps[exportIndex]) assert.doesNotMatch(JSON.stringify(step), SOURCE_SECRETS);
    }
  }
  const cleanup = sign.steps.findIndex(step => step.run?.includes('android_signing.py --cleanup'));
  const upload = sign.steps.findIndex(step => step.uses?.startsWith('actions/upload-artifact@'));
  assert.ok(cleanup > verifyIndex && upload > cleanup);
  assert.equal(sign.steps[cleanup].if, 'always()');
  assert.equal(sign.steps[upload].if, 'success()');
  assert.equal(sign.steps[upload].with.path, '${{ steps.verify.outputs.paths }}');
  for (const step of [handoff, sign.steps[upload]]) {
    assert.equal(step.with['include-hidden-files'], false);
    assert.equal(step.with['if-no-files-found'], 'error');
  }
}

test('Android release builds unsigned, signs on a clean protected job and uploads only verified outputs', () => assertPolicy(workflow));
for (const [name, before, after] of [
  ['auto trigger', '  workflow_dispatch:', '  push:'],
  ['write token', 'contents: read', 'contents: write'],
  ['missing signing environment', '    environment: android-release-sign\n', ''],
  ['missing Android CSP build', 'npm run build && npm run bundle -- --android', 'npm run build'],
  ['untrusted branch', "github.ref == 'refs/heads/main'", "github.ref != ''"],
  ['non-exact download', 'artifact-ids: ${{ needs.build.outputs.handoff_id }}', 'pattern: android-unsigned-*'],
  ['broad upload', 'path: ${{ steps.verify.outputs.paths }}', "path: '**'"],
  ['failure upload', 'if: success()', 'if: always()'],
  ['source code in signing job', '      - name: Require pinned preinstalled verification and signing tools', '      - run: npm ci\n      - name: Require pinned preinstalled verification and signing tools'],
  ['private key in build job', `        env:\n          ${SHA256}:`, `        env:\n          BAD: ${from('secrets', 'ANDROID_KEYSTORE_BASE64')}\n          ${SHA256}:`],
]) test(`Android release rejects ${name}`, () => {
  assert.ok(workflow.includes(before));
  assert.throws(() => assertPolicy(workflow.replace(before, after)));
});
