/**
 * Preloaded by `npm test` (node --import): the TypeScript tests start PICO tools as child processes, and those
 * fall back to the real `~/.local/state` and `~/.config` when no directory is named. Give the whole run
 * throwaway XDG directories instead. PI_ORCHESTRATOR_STATE_DIR is left alone: tests of the unset default
 * (provenance next to the installation) and tests that set their own location are unaffected.
 */
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

if (!process.env.PICO_TEST_STATE_ROOT) {
  const root = mkdtempSync(join(tmpdir(), "pico-test-state-"));
  process.env.PICO_TEST_STATE_ROOT = root;
  process.env.XDG_STATE_HOME = join(root, "xdg-state");
  process.env.XDG_CONFIG_HOME = join(root, "xdg-config");
  delete process.env.PICO_DISPATCHER_CONFIG;
}
