/**
 * Preloaded by `npm test` (node --import): the TypeScript tests start PICO tools as child processes, and those
 * fall back to the real `~/.local/state` and `~/.config` when no directory is named. Give the whole run
 * throwaway XDG directories instead, and drop the variables that would point it at a live registry, dispatcher
 * or budget (the `pico` launcher exports PI_ORCHESTRATOR_STATE_DIR into every session it starts). Tests of the
 * unset default and tests that set their own location are unaffected.
 */
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

if (!process.env.PICO_TEST_STATE_ROOT) {
  const root = mkdtempSync(join(tmpdir(), "pico-test-state-"));
  process.env.PICO_TEST_STATE_ROOT = root;
  process.env.XDG_STATE_HOME = join(root, "xdg-state");
  process.env.XDG_CONFIG_HOME = join(root, "xdg-config");
  for (const name of ["PI_ORCHESTRATOR_STATE_DIR", "PICO_DISPATCHER_CONFIG", "PICO_AGGREGATE_BUDGET_LEDGER",
    "PICO_PROFILE", "PI_ORCHESTRATOR_AGY_IDENTITY", "PICO_PROVIDER_BUDGET_CONFIG"]) delete process.env[name];
  process.on("exit", () => { try { rmSync(root, { recursive: true, force: true }); } catch { /* best effort */ } });
}
