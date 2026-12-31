// Tests for lib/findings.ts: the Findings page's sorting, filtering, counts and buttons.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/findings.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const findings = compiled.exports;

const APX = { id: 'p1', apex_id: 'SAAS-001', key: 'APX', name: 'APEX' };
const GGD = { id: 'p2', apex_id: 'CONT-001', key: 'GGD', name: 'GearGame Daily' };
const NOKEY = { id: 'p3', apex_id: 'PROD-002', key: null, name: 'No key' };

const at = (n) => new Date(Date.UTC(2026, 11, 1, 0, 0, n)).toISOString();

const finding = (n, extra = {}) => ({
  id: `f-${n}`,
  project_id: (extra.project ?? APX).id,
  generated_at: at(n),
  type: 'bug-fix',
  severity: 'medium',
  title: `finding ${n}`,
  rationale: `why ${n}`,
  supporting_signals: null,
  estimated_effort: null,
  expected_benefit: null,
  suggested_action: null,
  status: 'new',
  reviewed_at: null,
  created_at: at(n),
  updated_at: null,
  project: APX,
  ...extra,
});

// The API's statuses, read from src/api/schemas.py, so the page cannot drift from them
const schemas = readFileSync(fileURLToPath(new URL('../../api/schemas.py', import.meta.url)), 'utf8');
const pyStrings = (name) => {
  const match = schemas.match(new RegExp(`^${name}\\s*=\\s*\\(([^)]*)\\)`, 'm'));
  assert.ok(match, `${name} not found in src/api/schemas.py`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map(m => m[1]);
};

describe('statuses', () => {
  test('match FINDING_STATUSES and FINDING_CLOSED_STATUSES in src/api/schemas.py', () => {
    assert.deepEqual(findings.STATUSES, pyStrings('FINDING_STATUSES'));
    assert.deepEqual(findings.CLOSED_STATUSES, pyStrings('FINDING_CLOSED_STATUSES'));
  });

  test('a finding with no status is new and open', () => {
    assert.equal(findings.statusOf({ status: null }), 'new');
    assert.equal(findings.isClosed({ status: null }), false);
    assert.equal(findings.isClosed({ status: 'done' }), true);
    assert.equal(findings.isClosed({ status: 'rejected' }), true);
    assert.equal(findings.isClosed({ status: 'someday' }), false);
  });
});

describe('sortFindings', () => {
  test('most severe first, then newest, unknown severities last', () => {
    const list = [
      finding(1, { severity: 'low' }),
      finding(2, { severity: 'high' }),
      finding(3, { severity: 'someday' }),
      finding(4, { severity: 'high' }),
      finding(5, { severity: 'critical' }),
    ];
    assert.deepEqual(findings.sortFindings(list).map(f => f.id), ['f-5', 'f-4', 'f-2', 'f-1', 'f-3']);
  });

  test('an undated finding sorts after dated ones, then by when it was stored', () => {
    const list = [
      finding(1, { generated_at: null, created_at: at(9) }),
      finding(2),
      finding(3, { generated_at: null, created_at: at(1) }),
    ];
    assert.deepEqual(findings.sortFindings(list).map(f => f.id), ['f-2', 'f-1', 'f-3']);
  });

  test('ties are settled by id and the input is left alone', () => {
    const list = [finding(1, { id: 'b' }), finding(1, { id: 'a' })];
    assert.deepEqual(findings.sortFindings(list).map(f => f.id), ['a', 'b']);
    assert.deepEqual(list.map(f => f.id), ['b', 'a']);
  });
});

describe('filterFindings', () => {
  const list = [
    finding(1, { title: 'Slow search', suggested_action: 'add an index', supporting_signals: ['p95 up 40%'] }),
    finding(2, { project: GGD, severity: 'high', type: 'cost-reduction', title: 'Cheaper host' }),
    finding(3, { project: NOKEY, title: 'Docs gap', type: 'doc-fix' }),
  ];
  const ids = (filter) => findings.filterFindings(list, filter).map(f => f.id);

  test('by project label, keyless projects by their APEX id', () => {
    assert.deepEqual(ids({ project: 'GGD' }), ['f-2']);
    assert.deepEqual(ids({ project: 'PROD-002' }), ['f-3']);
    assert.deepEqual(ids({ project: 'all' }), ['f-1', 'f-2', 'f-3']);
  });

  test('by severity and type', () => {
    assert.deepEqual(ids({ severity: 'high' }), ['f-2']);
    assert.deepEqual(ids({ type: 'doc-fix' }), ['f-3']);
    assert.deepEqual(ids({ severity: 'all', type: 'all' }), ['f-1', 'f-2', 'f-3']);
  });

  test('search needs every word, in the title, rationale, action or signals', () => {
    assert.deepEqual(ids({ search: 'index' }), ['f-1']);
    assert.deepEqual(ids({ search: 'P95 slow' }), ['f-1']);
    assert.deepEqual(ids({ search: 'why' }), ['f-1', 'f-2', 'f-3']);
    assert.deepEqual(ids({ search: 'index cheaper' }), []);
    assert.deepEqual(ids({ search: '   ' }), ['f-1', 'f-2', 'f-3']);
  });
});

describe('countFindings', () => {
  test('counts open, new, critical or high, and closed', () => {
    const counts = findings.countFindings([
      finding(1),
      finding(2, { status: null, severity: 'critical' }),
      finding(3, { status: 'accepted', severity: 'high' }),
      finding(4, { status: 'done', severity: 'critical' }),
      finding(5, { status: 'rejected' }),
    ]);
    assert.deepEqual(counts, { total: 5, open: 3, new: 2, urgent: 2, closed: 2 });
  });

  test('an empty list counts nothing', () => {
    assert.deepEqual(findings.countFindings([]), { total: 0, open: 0, new: 0, urgent: 0, closed: 0 });
  });
});

describe('markActions', () => {
  const statuses = (status) => findings.markActions({ status }).map(a => a.status);

  test('each status offers the next steps', () => {
    assert.deepEqual(statuses('new'), ['accepted', 'rejected', 'reviewed']);
    assert.deepEqual(statuses(null), ['accepted', 'rejected', 'reviewed']);
    // Every finding that is not new can be marked new again
    assert.deepEqual(statuses('reviewed'), ['accepted', 'rejected', 'new']);
    assert.deepEqual(statuses('accepted'), ['in-progress', 'done', 'rejected', 'new']);
    assert.deepEqual(statuses('in-progress'), ['done', 'new']);
    assert.deepEqual(statuses('done'), ['reviewed', 'new']);
    assert.deepEqual(statuses('rejected'), ['reviewed', 'new']);
  });

  test('an unknown status can still be accepted or rejected', () => {
    assert.deepEqual(statuses('someday'), ['accepted', 'rejected', 'new']);
  });

  test('every button sets a status the API takes, and never the one it already has', () => {
    for (const status of [...findings.STATUSES, null, 'someday']) {
      for (const a of findings.markActions({ status })) {
        assert.ok(findings.STATUSES.includes(a.status), a.status);
        assert.notEqual(a.status, findings.statusOf({ status }));
        assert.ok(a.label.length > 0);
      }
    }
  });
});

describe('options', () => {
  test('projectChoices: one per label, sorted, keyless ones by APEX id', () => {
    assert.deepEqual(findings.projectChoices([
      { key: 'GGD', apex_id: 'CONT-001' }, { key: null, apex_id: 'PROD-002' },
      { key: 'APX', apex_id: 'SAAS-001' }, { key: 'APX', apex_id: 'SAAS-009' },
    ]), [
      { label: 'APX', key: 'APX' }, { label: 'GGD', key: 'GGD' }, { label: 'PROD-002', key: null },
    ]);
  });

  test('projectOptions comes from the findings', () => {
    assert.deepEqual(findings.projectOptions([finding(1, { project: GGD }), finding(2), finding(3)]), ['APX', 'GGD']);
  });

  test('severityOptions: the known four first, then others', () => {
    assert.deepEqual(findings.severityOptions([]), ['critical', 'high', 'medium', 'low']);
    assert.deepEqual(findings.severityOptions([finding(1, { severity: 'odd' })]),
      ['critical', 'high', 'medium', 'low', 'odd']);
  });

  test('typeOptions: present types in the schema order, unknown ones after', () => {
    assert.deepEqual(findings.typeOptions([
      finding(1, { type: 'security' }), finding(2, { type: 'zzz' }), finding(3, { type: 'bug-fix' }),
      finding(4, { type: 'aaa' }), finding(5, { type: 'security' }),
    ]), ['bug-fix', 'security', 'aaa', 'zzz']);
    assert.deepEqual(findings.typeOptions([]), []);
  });
});

describe('findingQuery and markPath', () => {
  test('leaves out what is not set', () => {
    assert.equal(findings.findingQuery({}), '');
    assert.equal(findings.findingQuery({ project: 'all', severity: 'all' }), '');
  });

  test('sets what is', () => {
    assert.equal(findings.findingQuery({ includeClosed: true, project: 'APX', severity: 'high', limit: 500 }),
      '?include_closed=true&project=APX&severity=high&limit=500');
  });

  test('parked projects are asked for only when wanted, and marked among the choices', () => {
    assert.equal(findings.findingQuery({ includeParked: true, limit: 50 }), '?include_parked=true&limit=50');
    assert.equal(findings.findingQuery({ includeParked: false }), '');
    assert.deepEqual(findings.projectChoices([
      { key: 'BAT', apex_id: 'GOV-001', stage: 'parked' }, { key: 'APX', apex_id: 'INFRA-001', stage: 'live' },
    ]), [{ label: 'APX', key: 'APX' }, { label: 'BAT', key: 'BAT', parked: true }]);
  });

  test('markPath escapes the id', () => {
    assert.equal(findings.markPath({ id: 'abc' }), '/api/findings/abc');
    assert.equal(findings.markPath({ id: '../x?y' }), '/api/findings/..%2Fx%3Fy');
  });

  test('markError says when the finding is gone', () => {
    assert.match(findings.markError('Slow search', 404), /no longer there/);
    assert.equal(findings.markError('Slow search', 500), 'Could not update "Slow search".');
    assert.equal(findings.markError('Slow search', null), 'Could not update "Slow search".');
  });
});

describe('ago', () => {
  const now = Date.parse('2026-12-21T12:00:00Z');
  test('in the largest whole unit', () => {
    assert.equal(findings.ago('2026-12-21T11:59:40Z', now), 'just now');
    assert.equal(findings.ago('2026-12-21T11:45:00Z', now), '15 min ago');
    assert.equal(findings.ago('2026-12-21T09:00:00Z', now), '3 h ago');
    assert.equal(findings.ago('2026-12-18T12:00:00Z', now), '3 d ago');
  });

  test('no date or a bad one says so', () => {
    assert.equal(findings.ago(null, now), 'date unknown');
    assert.equal(findings.ago('not a date', now), 'date unknown');
  });

  test('a date in the future counts as just now', () => {
    assert.equal(findings.ago('2026-12-22T12:00:00Z', now), 'just now');
  });
});

describe('checkLines', () => {
  const NOW = Date.UTC(2026, 11, 28, 21, 0); // 3:00 PM in Chicago
  const base = {
    enabled: true, last_run: new Date(Date.UTC(2026, 11, 28, 20, 20)).toISOString(), last_result: 'ok',
    next_run: new Date(Date.UTC(2026, 11, 28, 21, 20)).toISOString(),
    sentry: { on: true, count: 3 }, plausible: { on: true, count: 2 },
  };
  const lines = (extra) => findings.checkLines({ ...base, ...extra }, NOW, 'America/Chicago');

  test('a run that went well says nothing new to report, with its time and the next one', () => {
    const [first, second] = lines({});
    assert.equal(first, 'Last checked 2:20 PM (40 min ago): nothing new to report. Next check 3:20 PM.');
    assert.match(second, /^It reads Sentry \(3 projects, errors in the last 24 hours\) and Plausible \(2 sites,/);
  });

  test('a failed, missed or interrupted run never says nothing new to report', () => {
    for (const result of ['failed', 'missed', 'interrupted', 'running', 'skipped']) {
      const [first] = lines({ last_result: result });
      assert.doesNotMatch(first, /nothing new to report/);
    }
    assert.match(lines({ last_result: 'failed' })[0], /^The last check failed 2:20 PM \(40 min ago\)\./);
  });

  test('a check long past its time says the scheduler may be stopped, and warns', () => {
    const late = { next_run: new Date(Date.UTC(2026, 11, 28, 20, 40)).toISOString() }; // 2:40 PM
    assert.equal(lines(late)[0],
      'The check due 2:40 PM has not run, so the scheduler may be stopped. The last one ended 2:20 PM (40 min ago).');
    assert.match(findings.checkProblem({ ...base, ...late }, NOW, 'America/Chicago'), /^The check due 2:40 PM has not run/);
    // A "running" record left behind by a run that was never written down counts too
    assert.match(findings.checkProblem({ ...base, ...late, last_result: 'running' }, NOW, 'America/Chicago'),
      /scheduler may be stopped/);
    // A few minutes late is not overdue
    const soon = { next_run: new Date(Date.UTC(2026, 11, 28, 20, 50)).toISOString() };
    assert.equal(findings.checkProblem({ ...base, ...soon }, NOW, 'America/Chicago'), null);
  });

  test('a skipped run says nothing was checked', () => {
    assert.equal(lines({ last_result: 'skipped' })[0],
      'The last run read nothing because no source was set up then, so nothing has been checked since. Next check 3:20 PM.');
  });

  test('never ran, off, and nothing set up', () => {
    assert.match(lines({ last_result: null, last_run: null })[0], /^The hourly check has not run yet\./);
    assert.deepEqual(lines({ enabled: false }), ['The hourly findings check is off (FINDINGS_INGEST=false).']);
    assert.deepEqual(lines({ sentry: { on: false, count: 0 }, plausible: { on: false, count: 2 } }),
      ['Sentry, Plausible and PostHog are not set up yet, so nothing is checked.']);
  });

  test('PostHog alone is a source the check reads, and three sources read as a list', () => {
    const posthog = { on: true, count: 1 };
    const [, second] = lines({ sentry: { on: false, count: 0 }, plausible: { on: false, count: 0 }, posthog });
    assert.match(second, /^It reads PostHog \(1 project, the app funnel/);
    assert.match(lines({ posthog })[1], /^It reads Sentry \(3 projects, [^)]*\), Plausible \(2 sites, [^)]*\) and PostHog \(1 project, /);
  });

  test('only the sources that are on are named, and other days show their date', () => {
    const [first, second] = lines({ plausible: { on: false, count: 0 }, last_run: new Date(Date.UTC(2026, 11, 26, 20, 20)).toISOString() });
    assert.match(first, /^Last checked Dec 26, 2:20 PM \(2 d ago\)/);
    assert.equal(second, 'It reads Sentry (3 projects, errors in the last 24 hours).');
  });
});

describe('checkProblem', () => {
  const NOW = Date.UTC(2026, 11, 28, 21, 0);
  const base = {
    enabled: true, last_run: new Date(Date.UTC(2026, 11, 28, 20, 20)).toISOString(), last_result: 'ok',
    next_run: null, sentry: { on: true, count: 3 }, plausible: { on: false, count: 0 },
  };
  const problem = (extra) => findings.checkProblem(extra === null ? null : { ...base, ...extra }, NOW, 'America/Chicago');

  test('a check that did not finish warns above the list', () => {
    for (const result of ['failed', 'missed', 'interrupted']) {
      assert.match(problem({ last_result: result }), /findings may be missing/);
    }
    assert.match(problem({ last_result: 'failed' }), /^The last check failed 2:20 PM/);
    // With PostHog the only source set up, a failed run still warns
    assert.match(problem({ sentry: { on: false, count: 0 }, posthog: { on: true, count: 1 }, last_result: 'failed' }),
      /^The last check failed 2:20 PM/);
  });

  test('a run going after a failed one keeps the warning until it ends', () => {
    assert.match(problem({ last_result: 'running', previous_result: 'failed' }),
      /^Checking now\. The one before failed 2:20 PM \(40 min ago\); findings may be missing/);
    assert.equal(problem({ last_result: 'running', previous_result: 'ok' }), null);
    assert.match(problem({ last_result: 'running', last_run: null, previous_result: 'missed' }),
      /^Checking now\. The one before was missed;/);
    assert.match(problem({ last_result: 'skipped' }), /^The last run read nothing/);
    for (const previous of ['missed', 'interrupted']) {
      assert.match(problem({ last_result: 'running', previous_result: previous }),
        new RegExp(`^Checking now\\. The one before was ${previous}; findings may be missing until this one ends\\.`));
    }
  });

  test('a good, running or unknown check, or one that is off, says nothing', () => {
    for (const extra of [{}, { last_result: 'running' }, { last_result: null }, { enabled: false, last_result: 'failed' },
      { sentry: { on: false, count: 0 }, last_result: 'failed' }]) {
      assert.equal(problem(extra), null);
    }
    assert.equal(problem(null), null);
  });
});

describe('the daily list', () => {
  const now = Date.UTC(2026, 11, 31, 18, 0);
  const list = { day: '2026-12-31', written_at: '2026-12-31T12:31:00Z', skipped: [
    { source: 'GitHub', why: 'last read Dec 28', projects: ['GGD', 'DCL'], set_up: true },
    { source: 'Credit watchdog', why: 'its last run failed', projects: [], set_up: true },
    { source: 'GA4', why: 'not set up', projects: ['DCL'], set_up: false }] };

  test("is today's only on the day it was written, in the viewer's time zone", () => {
    assert.equal(findings.dailyTitle(list, now, 'America/Chicago'), "Today's findings");
    assert.equal(findings.dailyTitle(list, now + 86_400_000, 'America/Chicago'), 'Findings of Dec 31');
    assert.equal(findings.dailyTitle({ ...list, written_at: 'soon' }, now, 'America/Chicago'), 'Findings of Dec 31');
  });

  test('says how old each piece of evidence is', () => {
    assert.equal(findings.proofLabel({ source: 'GA4', text: 'x', at: '2026-12-31T15:00:00Z' }, now), 'GA4, read 3 h ago');
    assert.equal(findings.proofLabel({ source: 'Tasks', text: 'x', at: null }, now), 'Tasks');
  });

  test('tells what could not be read from what is not set up', () => {
    assert.deepEqual(findings.dailySkipped(list), {
      unread: ['GitHub for GGD, DCL: last read Dec 28', 'Credit watchdog: its last run failed'],
      notSetUp: ['GA4 for DCL: not set up'] });
  });
});
