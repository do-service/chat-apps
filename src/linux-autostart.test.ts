import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import test, { type TestContext } from "node:test";
import { APP_ID } from "./contract";
import { createLinuxAutostart } from "./linux-desktop-entry";

const linuxTest = process.platform === "win32" ? test.skip : test;
function fixture(t: TestContext) {
  const root = realpathSync(tmpdir());
  const dir = mkdtempSync(join(root, "chat-autostart-"));
  t.after(() => {
    assert.equal(dirname(realpathSync(dir)), root);
    assert.ok(basename(dir).startsWith("chat-autostart-"));
    rmSync(dir, { recursive: true });
  });
  const options = { homeDirectory: dir, xdgConfigHome: join(dir, "config"), appImage: join(dir, 'Chat $100 "ok" \\`.AppImage') };
  writeFileSync(options.appImage, "AppImage fixture", { mode: 0o700 });
  return { options, path: join(options.xdgConfigHome, "autostart", `${APP_ID}-autostart.desktop`) };
}

linuxTest("autostart is opt-in, stable across instances and separate from desktop integration", (t) => {
  const { options, path } = fixture(t);
  const startup = createLinuxAutostart(options);
  assert.equal(startup.read(), false);
  startup.write(false);
  assert.equal(existsSync(options.xdgConfigHome), false);
  startup.write(true);
  assert.equal(createLinuxAutostart(options).read(), true);
  const entry = readFileSync(path, "utf8");
  const encoded = options.appImage.replace(/[\\"$`]/gu, (c) => `\\${c}`).replaceAll("\\", "\\\\");
  assert.ok(entry.split("\n").includes(`Exec="${encoded}"`));
  assert.ok(entry.split("\n").includes(`TryExec=${options.appImage.replaceAll("\\", "\\\\").replaceAll(" ", "\\s")}`));
  assert.equal(existsSync(join(options.xdgConfigHome, "applications")), false);
  startup.write(false);
  assert.match(readFileSync(path, "utf8"), /^Hidden=true$/m);
  assert.equal(createLinuxAutostart(options).read(), false);
});

linuxTest("a moved AppImage can replace a stale registration but not register a missing or non-executable file", (t) => {
  const { options, path } = fixture(t);
  const startup = createLinuxAutostart(options);
  startup.write(true);
  const moved = join(options.homeDirectory, "Moved.AppImage");
  renameSync(options.appImage, moved);
  assert.equal(startup.read(), false);
  assert.throws(() => startup.write(true));
  startup.write(false);
  assert.match(readFileSync(path, "utf8"), /^Hidden=true$/m);
  const relocated = createLinuxAutostart({ ...options, appImage: moved });
  chmodSync(moved, 0o600);
  assert.throws(() => relocated.write(true));
  chmodSync(moved, 0o700);
  relocated.write(true);
  assert.equal(relocated.read(), true);
  assert.match(readFileSync(path, "utf8"), /Moved\.AppImage/);
});

linuxTest("relative XDG configuration falls back to ~/.config", (t) => {
  const { options } = fixture(t);
  const startup = createLinuxAutostart({ ...options, xdgConfigHome: "relative/path" });
  startup.write(true);
  assert.equal(existsSync(join(options.homeDirectory, ".config", "autostart", `${APP_ID}-autostart.desktop`)), true);
});

linuxTest("a percent sign in the executable path is rejected rather than advertising a broken startup entry", (t) => {
  const { options, path } = fixture(t);
  const appImage = join(options.homeDirectory, "Chat 100%.AppImage");
  renameSync(options.appImage, appImage);
  assert.throws(() => createLinuxAutostart({ ...options, appImage }).write(true), /executable path/);
  assert.equal(existsSync(path), false);
});

linuxTest("desktop settings can reorder the entry and toggle or remove Hidden", (t) => {
  const { options, path } = fixture(t);
  const startup = createLinuxAutostart(options);
  startup.write(true);
  const [header, ...fields] = readFileSync(path, "utf8").trimEnd().split("\n");
  const sorted = fields.filter((line) => !line.startsWith("Hidden=")).sort();
  writeFileSync(path, `${header}\n${sorted.join("\n")}\n`);
  assert.equal(startup.read(), true);
  writeFileSync(path, `${header}\nHidden=true\n${sorted.join("\n")}\n`);
  assert.equal(startup.read(), false);
  writeFileSync(path, `${header}\nX-GNOME-Autostart-enabled=false\n${sorted.join("\n")}\n`);
  assert.equal(startup.read(), false);
  startup.write(true);
  assert.equal(startup.read(), true);
  writeFileSync(path, `${header}\n${sorted.join("\n")}\nDBusActivatable=true\n`);
  assert.throws(() => startup.write(false));
});

linuxTest("foreign files and symlinks are never read as our registration or changed", (t) => {
  const { options, path } = fixture(t);
  const startup = createLinuxAutostart(options);
  mkdirSync(dirname(path), { recursive: true });
  const foreign = "[Desktop Entry]\nName=Foreign\nExec=foreign\n";
  writeFileSync(path, foreign);
  assert.throws(() => startup.read());
  assert.throws(() => startup.write(true));
  assert.throws(() => startup.write(false));
  assert.equal(readFileSync(path, "utf8"), foreign);
  const target = join(options.homeDirectory, "foreign");
  renameSync(path, target);
  symlinkSync(target, path);
  assert.throws(() => startup.read());
  assert.throws(() => startup.write(true));
  assert.equal(readFileSync(target, "utf8"), foreign);
});
