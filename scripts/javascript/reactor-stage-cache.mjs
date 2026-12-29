// Used only by the local reactor. Standalone/CI gates continue to execute every stage.
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

// Without a readable configuration every stage runs, since a cache is an optional shortcut.
const uncached = { observe() {}, reuse: () => false, save() {} };

export function stageCache(environment = process.env, { timeoutMs = 60_000 } = {}) {
  const path = environment.CEDAR_TASK_CACHE_CONFIG;
  if (!path) return uncached;
  let config;
  try {
    config = JSON.parse(readFileSync(path, 'utf8'));
    if (typeof config?.python !== 'string' || typeof config?.engine !== 'string')
      throw new Error('it names no cache engine');
  } catch (error) {
    console.warn(`[gate] cache unavailable: cannot use ${path}: ${error.message}`);
    return uncached;
  }
  const logs = new Map();
  const misses = new Set();
  const probe = stage => JSON.stringify([stage.name, stage.script, stage.env ?? {}]);
  function call(operation, stage) {
    const result = spawnSync(config.python,
      ['-I', config.engine, operation, path, stage.name,
        JSON.stringify({ script: stage.script, environment: stage.env ?? {} })],
      { encoding: 'utf8', input: operation === 'save' ? logs.get(stage.name) ?? '' : '',
        // Cache I/O is optional. A blocked writer must not hold a completed test gate forever.
        timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 });
    if (result.status !== 0) {
      console.warn(`[gate] cache ${stage.name}: ${result.stderr || result.error || 'unavailable'}`);
      return null;
    }
    try { return JSON.parse(result.stdout); } catch { return null; }
  }
  return {
    observe(stage, data) {
      logs.set(stage.name, (logs.get(stage.name) ?? '') + data.toString());
    },
    reuse(stage) {
      // Dependencies have completed before the gate probes. A miss need not spawn Python
      // again on every worker-pool poll; a concurrent cache fill can safely be missed.
      if (misses.has(probe(stage))) return false;
      const saved = call('reuse', stage);
      if (!saved) { misses.add(probe(stage)); return false; }
      console.log(`[gate] reuse ${stage.name} (${saved.key.slice(0, 12)}, passed ${saved.passedAt})`);
      return true;
    },
    save(stage) { call('save', stage); logs.delete(stage.name); misses.delete(probe(stage)); },
  };
}
