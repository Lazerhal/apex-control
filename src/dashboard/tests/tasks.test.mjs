// Tests for lib/tasks.ts: the Tasks page's sorting, filtering and counts.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/tasks.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const tasks = compiled.exports;

const APX = { id: 'p1', apex_id: 'SAAS-001', key: 'APX', name: 'APEX' };
const GGD = { id: 'p2', apex_id: 'CONT-001', key: 'GGD', name: 'GearGame Daily' };
const NOKEY = { id: 'p3', apex_id: 'PROD-002', key: null, name: 'No key' };

const task = (n, extra = {}) => ({
  id: `t-${n}`,
  project_id: (extra.project ?? APX).id,
  apex_task_id: `T-00${n}`,
  title: `task ${n}`,
  description: null,
  priority: 'medium',
  type: 'feature',
  estimated_effort: null,
  assigned_to: null,
  status: 'open',
  created_at: new Date(Date.UTC(2026, 11, 1, 0, 0, n)).toISOString(),
  parent_task_id: null,
  blocked_by: null,
  completed_at: null,
  updated_at: null,
  project: APX,
  ...extra,
});

describe('sortTasks', () => {
  test('puts the most urgent first, then the newest', () => {
    const list = [
      task(1, { priority: 'low' }),
      task(2, { priority: 'high' }),
      task(3, { priority: 'critical' }),
      task(4, { priority: 'high' }),
      task(5),
    ];
    assert.deepEqual(tasks.sortTasks(list).map((t) => t.id), ['t-3', 't-4', 't-2', 't-5', 't-1']);
  });
  test('puts priorities it does not know after low', () => {
    const list = [task(1, { priority: 'backlog' }), task(2, { priority: 'low' })];
    assert.deepEqual(tasks.sortTasks(list).map((t) => t.id), ['t-2', 't-1']);
  });
  test('settles ties by id and leaves the input alone', () => {
    const same = task(1).created_at;
    const list = [task(2, { created_at: same }), task(1)];
    assert.deepEqual(tasks.sortTasks(list).map((t) => t.id), ['t-1', 't-2']);
    assert.deepEqual(list.map((t) => t.id), ['t-2', 't-1']);
  });
});

describe('isBlocked and isFinished', () => {
  test('a blocked status or a named blocker counts as blocked', () => {
    assert.equal(tasks.isBlocked(task(1, { status: 'blocked' })), true);
    assert.equal(tasks.isBlocked(task(1, { blocked_by: ['T-002'] })), true);
    assert.equal(tasks.isBlocked(task(1, { blocked_by: [] })), false);
    assert.equal(tasks.isBlocked(task(1)), false);
  });
  test('a finished task is never blocked', () => {
    assert.equal(tasks.isBlocked(task(1, { status: 'done', blocked_by: ['x'] })), false);
  });
  test('done and cancelled are finished', () => {
    assert.equal(tasks.isFinished(task(1, { status: 'done' })), true);
    assert.equal(tasks.isFinished(task(1, { status: 'cancelled' })), true);
    assert.equal(tasks.isFinished(task(1, { status: 'blocked' })), false);
  });
});

describe('filterTasks', () => {
  const list = [
    task(1, { title: 'Fix login', priority: 'high' }),
    task(2, { title: 'Write docs', project: GGD, project_id: GGD.id }),
    task(3, { title: 'Ship page', description: 'Login screen polish', project: NOKEY, project_id: NOKEY.id }),
  ];
  test('by project label, using the APEX id when there is no key', () => {
    assert.deepEqual(tasks.filterTasks(list, { project: 'GGD' }).map((t) => t.id), ['t-2']);
    assert.deepEqual(tasks.filterTasks(list, { project: 'PROD-002' }).map((t) => t.id), ['t-3']);
    assert.equal(tasks.filterTasks(list, { project: 'all' }).length, 3);
  });
  test('by priority', () => {
    assert.deepEqual(tasks.filterTasks(list, { priority: 'high' }).map((t) => t.id), ['t-1']);
  });
  test('search matches every word in the title, id or description, any case', () => {
    assert.deepEqual(tasks.filterTasks(list, { search: 'LOGIN' }).map((t) => t.id), ['t-1', 't-3']);
    assert.deepEqual(tasks.filterTasks(list, { search: 'login polish' }).map((t) => t.id), ['t-3']);
    assert.deepEqual(tasks.filterTasks(list, { search: 'T-002' }).map((t) => t.id), ['t-2']);
    assert.equal(tasks.filterTasks(list, { search: '   ' }).length, 3);
  });
});

describe('countTasks', () => {
  test('counts open, blocked, critical and finished', () => {
    const counts = tasks.countTasks([
      task(1, { priority: 'critical' }),
      task(2, { status: 'blocked', priority: 'critical' }),
      task(3, { status: 'done', priority: 'critical' }),
      task(4, { blocked_by: ['parts'] }),
      task(5, { status: 'cancelled' }),
    ]);
    assert.deepEqual(counts, { total: 5, open: 3, blocked: 2, critical: 2, finished: 2 });
  });
});

describe('options and query', () => {
  const list = [
    task(1, { priority: 'low' }),
    task(2, { priority: 'critical', project: GGD }),
    task(3, { priority: 'someday', project: NOKEY }),
    task(4, { priority: 'critical' }),
  ];
  test('project options are unique and sorted', () => {
    assert.deepEqual(tasks.projectOptions(list), ['APX', 'GGD', 'PROD-002']);
  });
  test('priority options run most urgent first', () => {
    assert.deepEqual(tasks.priorityOptions(list), ['critical', 'low', 'someday']);
  });
  test('the query asks for finished tasks only when wanted', () => {
    assert.equal(tasks.taskQuery({}), '');
    assert.equal(tasks.taskQuery({ includeFinished: true, limit: 500 }), '?include_finished=true&limit=500');
    assert.equal(tasks.taskQuery({ limit: 50 }), '?limit=50');
  });
  test('the query sends the project key and priority unless they are all', () => {
    assert.equal(tasks.taskQuery({ project: 'APX', priority: 'high', limit: 10 }),
      '?project=APX&priority=high&limit=10');
    assert.equal(tasks.taskQuery({ project: 'all', priority: 'all' }), '');
    assert.equal(tasks.taskQuery({ project: null }), '');
  });
  test('parked projects are asked for only when wanted, and marked among the choices', () => {
    assert.equal(tasks.taskQuery({ includeParked: true, limit: 50 }), '?include_parked=true&limit=50');
    assert.equal(tasks.taskQuery({ includeParked: false }), '');
    assert.deepEqual(tasks.projectChoices([
      { key: 'BAT', apex_id: 'GOV-001', stage: 'parked' }, { key: 'APX', apex_id: 'INFRA-001', stage: 'live' },
    ]), [{ label: 'APX', key: 'APX' }, { label: 'BAT', key: 'BAT', parked: true }]);
  });
  test('project choices come from the projects list, keyed where a key exists', () => {
    const choices = tasks.projectChoices([
      { key: 'GGD', apex_id: 'CONT-001' },
      { key: null, apex_id: 'PROD-002' },
      { key: 'APX', apex_id: 'SAAS-001' },
      { apex_id: 'INFRA-001' },
    ]);
    assert.deepEqual(choices, [
      { label: 'APX', key: 'APX' },
      { label: 'GGD', key: 'GGD' },
      { label: 'INFRA-001', key: null },
      { label: 'PROD-002', key: null },
    ]);
  });
});

describe('a task with no status', () => {
  test('is unfinished and not blocked', () => {
    assert.equal(tasks.isFinished(task(1, { status: null })), false);
    assert.equal(tasks.isBlocked(task(1, { status: null })), false);
    assert.equal(tasks.countTasks([task(1, { status: null })]).open, 1);
  });
});
