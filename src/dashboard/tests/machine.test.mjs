// Tests for lib/machine.ts: the Machine page's sensor names, values, alert rules and charts.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const modulePath = fileURLToPath(new URL('../lib/machine.ts', import.meta.url));
const require = createRequire(modulePath);
const ts = require('typescript');
const { outputText } = ts.transpileModule(readFileSync(modulePath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const compiled = { exports: {} };
new Function('require', 'module', 'exports', outputText)(require, compiled, compiled.exports);
const m = compiled.exports;

// The API's own figures, read from its source, so the page cannot drift from them
const py = path => readFileSync(fileURLToPath(new URL(`../../${path}`, import.meta.url)), 'utf8');
const router = py('api/routers/machine.py');
const store = py('machine/store.py');
const sensorsPy = py('machine/sensors.py');
const alertsPy = py('machine/alerts.py');
const windowsPy = py('machine/windows.py');

// The alert rules as GET /api/machine/rules gives them (rules_summary in alerts.py)
const unitOf = sensor => {
  const last = sensor.split('.').pop();
  for (const [end, unit] of [['_pct', '%'], ['_c', '°C'], ['_mb', 'MB'], ['_gb', 'GB'], ['_w', 'W'], ['_rpm', 'rpm'], ['_min', 'min']]) {
    if (last.endsWith(end) || last === end.slice(1)) return unit;
  }
  return '';
};
const RULES = [...alertsPy.matchAll(/Rule\("([^"]+)", "([^"]+)", "([^"]+)", over=([\d.]+), clear=([\d.]+),\s+minutes=(\d+)/g)]
  .map(([, id, sensors, label, over, clear, minutes]) => ({
    id, sensors, label, over: Number(over), clear: Number(clear), minutes: Number(minutes), severity: 'warning', unit: unitOf(sensors),
  }));

// Dates and times as Intl writes them, with the parts that differ between ICU versions evened
// out: the narrow or no-break space before AM/PM, and a comma after the weekday
const plain = s => s.replace(/[\u202f\u00a0]/g, ' ').replace(/^(\w{3}),/, '$1');

const point = (iso, avg, extra = {}) => ({ start: iso, avg, min: avg, max: avg, ...extra });
const at = minutes => new Date(Date.UTC(2026, 11, 21, 12, 0) + minutes * 60_000).toISOString();

describe('the API it reads', () => {
  test('ranges stay inside what the history API takes', () => {
    const days = Number(store.match(/^HOURLY_DAYS = (\d+)/m)[1]);
    assert.match(router, /^MAX_HOURS = store\.HOURLY_DAYS \* 24$/m);
    for (const r of m.RANGES) {
      assert.ok(r.hours >= 1 && r.hours <= days * 24, `${r.label} is outside 1 to ${days * 24} hours`);
    }
    assert.equal(Math.max(...m.RANGES.map(r => r.hours)), days * 24);
  });
  test('asks for no more sensors at once than the API takes', () => {
    assert.equal(m.MAX_HISTORY_SENSORS, Number(router.match(/^MAX_SENSORS = (\d+)/m)[1]));
    const many = Array.from({ length: 30 }, (_, i) => `fan.f${i}.rpm`);
    const q = new URLSearchParams(m.historyQuery(many, 24).slice(1));
    assert.equal(q.getAll('sensor').length, m.MAX_HISTORY_SENSORS);
    assert.equal(q.get('hours'), '24');
  });
  test('names every source the API reports', () => {
    const sources = [...sensorsPy.match(/^SOURCES = \(([^)]*)\)/m)[1].matchAll(/"([^"]+)"/g)].map(x => x[1]);
    assert.deepEqual(Object.keys(m.SOURCE_LABELS).sort(), sources.sort());
  });
  test('read every alert rule', () => {
    const count = (alertsPy.match(/^\s+Rule\(/gm) || []).length;
    assert.ok(count > 0);
    assert.equal(RULES.length, count);
  });
});

describe('sensor names', () => {
  test('gives each of APEX\'s own sensors a group and a name', () => {
    for (const [sensor, group, label] of [
      ['gpu0.util_pct', 'gpu', 'GPU 0 use'],
      ['gpu0.vram_used_pct', 'gpu', 'GPU 0 VRAM used'],
      ['gpu1.temp_c', 'gpu', 'GPU 1 temperature'],
      ['cpu.util_pct', 'cpu', 'WSL CPU use'],
      ['mem.used_pct', 'memory', 'WSL memory used'],
      ['swap.used_pct', 'memory', 'WSL swap used'],
      ['disk.root.used_pct', 'disks', '/ used'],
      ['disk.mnt_f.free_gb', 'disks', '/mnt/f free'],
    ]) assert.deepEqual(m.describeSensor(sensor), { group, label }, sensor);
  });
  test('has a place for every sensor the Windows agent will send', () => {
    const block = windowsPy.match(/^EXPECTED = \{([\s\S]*?)^\}/m);
    assert.ok(block, 'EXPECTED not found in src/machine/windows.py');
    const names = [...block[1].matchAll(/^\s+"([^"]+)":/gm)].map(x => x[1].replace('<name>', 'cpu_fan_1').replace('<letter>', 'c').replace('<plan>', 'power_saver'));
    assert.ok(names.length >= 5);
    for (const name of names) assert.notEqual(m.describeSensor(name).group, 'other', name);
    assert.deepEqual(m.describeSensor('fan.cpu_fan_1.rpm'), { group: 'fans', label: 'cpu fan 1' });
    assert.deepEqual(m.describeSensor('drive.c.temp_c'), { group: 'temps', label: 'Drive C' });
    assert.equal(m.describeSensor('gpu0.fan.rpm').label, 'GPU 0 fan speed');
    assert.deepEqual(m.describeSensor('ups.charge_pct'), { group: 'ups', label: 'Battery charge' });
    assert.deepEqual(m.describeSensor('power.plan.power_saver.sleep_ac_min'), { group: 'sleep', label: 'power saver: sleep after' });
    assert.deepEqual(m.describeSensor('power.plan.balanced_2.hibernate_ac_min'), { group: 'sleep', label: 'balanced 2: hibernate after' });
  });
  test('shows a sleep timer at 0 as Never', () => {
    assert.equal(m.fmtReading('power.plan.balanced.sleep_ac_min', 0, 'min'), 'Never');
    assert.equal(m.fmtReading('power.plan.balanced.sleep_ac_min', 30, 'min'), '30 min');
    assert.equal(m.fmtReading('power.plan.balanced.hibernate_ac_min', 0, 'min'), 'Never');
    assert.equal(m.fmtReading('ups.runtime_min', 0, 'min'), '0 min');
    assert.equal(m.fmtReading('cpu.temp_c', 0, '°C'), '0°C');
    // A rule's pattern reads the same, so its limit shows as Never too
    assert.equal(m.fmtReading('power.plan.*.sleep_ac_min', 0, 'min'), 'Never');
    assert.deepEqual(m.describeSensor('power.guard.unseen'), { group: 'sleep', label: "Timers the guard can't see" });
    const rule = { id: 'plan_sleep', sensors: 'power.plan.*.sleep_ac_min', label: 'Power plan {}', over: 0, clear: 0, minutes: 2, severity: 'warning', unit: 'min' };
    assert.equal(m.levelOf(0, rule), 'ok');
    assert.equal(m.levelOf(15, rule), 'over');
    assert.equal(m.ruleName(rule, 'power.plan.power_saver.sleep_ac_min'), 'Power plan power saver');
  });
  test('keeps anything else as it came', () => {
    assert.deepEqual(m.describeSensor('psu.out_w'), { group: 'other', label: 'psu.out_w' });
    // Names that are also built-in object keys are just names
    assert.deepEqual(m.describeSensor('constructor'), { group: 'other', label: 'constructor' });
    assert.deepEqual(m.describeSensor('gpu0.constructor'), { group: 'gpu', label: 'GPU 0 constructor' });
    const r = { sensor: 'constructor', value: 1, unit: '', source: 'windows', taken_at: at(0) };
    assert.deepEqual(m.groupReadings([r]).map(g => g.group), ['other']);
  });
  test('shows amounts under their percentage, not on their own', () => {
    const r = (sensor, value) => ({ sensor, value, unit: '', source: 'linux', taken_at: at(0) });
    const all = [r('gpu0.vram_used_pct', 81), r('gpu0.vram_used_mb', 13312), r('gpu0.vram_total_mb', 16384),
      r('mem.used_pct', 70), r('mem.used_mb', 700), r('mem.total_mb', 1000), r('disk.root.used_pct', 41), r('disk.root.free_gb', 580)];
    const shown = m.groupReadings(all).flatMap(g => g.readings.map(x => x.sensor));
    assert.deepEqual(shown, ['gpu0.vram_used_pct', 'mem.used_pct', 'disk.root.used_pct']);
    assert.equal(m.detailOf('gpu0.vram_used_pct', all), '13.0 GB of 16.0 GB');
    assert.equal(m.detailOf('mem.used_pct', all), '700 MB of 1000 MB');
    assert.equal(m.detailOf('disk.root.used_pct', all), '580 GB free');
    assert.equal(m.detailOf('cpu.util_pct', all), null);
    // A total with no amount in use stays on its own: the detail line couldn't show it
    const noUsed = [r('gpu0.vram_used_pct', 81), r('gpu0.vram_total_mb', 16384)];
    assert.deepEqual(m.groupReadings(noUsed).flatMap(g => g.readings.map(x => x.sensor)), ['gpu0.vram_used_pct', 'gpu0.vram_total_mb']);
    assert.equal(m.detailOf('gpu0.vram_used_pct', noUsed), null);
    // With no percentage, the amount still shows on its own
    assert.deepEqual(m.groupReadings([r('gpu0.vram_used_mb', 1)]).flatMap(g => g.readings.map(x => x.sensor)), ['gpu0.vram_used_mb']);
  });
  test('groups readings in the page order, the main figures first', () => {
    const r = sensor => ({ sensor, value: 1, unit: '', source: 'linux', taken_at: at(0) });
    const groups = m.groupReadings([r('disk.root.used_pct'), r('mem.used_pct'), r('gpu0.temp_c'), r('gpu0.util_pct'), r('cpu.load_1m'), r('cpu.util_pct')]);
    assert.deepEqual(groups.map(g => g.group), ['gpu', 'cpu', 'memory', 'disks']);
    assert.deepEqual(groups[0].readings.map(x => x.sensor), ['gpu0.util_pct', 'gpu0.temp_c']);
    assert.deepEqual(groups[1].readings.map(x => x.sensor), ['cpu.util_pct', 'cpu.load_1m']);
  });
});

describe('values', () => {
  test('writes values as Austin\'s alerts do', () => {
    assert.equal(m.fmtValue(61.53, '°C'), '61.5°C');
    assert.equal(m.fmtValue(97, '%'), '97%');
    assert.equal(m.fmtValue(980, 'rpm'), '980 rpm');
    assert.equal(m.fmtValue(123.4, 'W'), '123 W');
    assert.equal(m.fmtValue(2.5, ''), '2.5');
    assert.equal(m.fmtValue(-0.02, '°C'), '0.0°C');
    assert.equal(m.fmtValue(-3, '°C'), '-3°C');
  });
  test('shows large MB figures in GB, and nothing as a dash', () => {
    assert.equal(m.fmtValue(16384, 'MB'), '16.0 GB');
    assert.equal(m.fmtValue(512, 'MB'), '512 MB');
    assert.equal(m.fmtValue(null, '%'), '—');
    assert.equal(m.fmtValue(NaN, '%'), '—');
  });
  test('says how long ago and how long', () => {
    const now = Date.parse(at(0));
    assert.equal(m.ago(null, now), 'never');
    assert.equal(m.ago(at(-0.5), now), 'just now');
    assert.equal(m.ago(at(-5), now), '5m ago');
    assert.equal(m.ago(at(-180), now), '3h ago');
    assert.equal(m.ago(at(-60 * 72), now), '3d ago');
    assert.equal(m.isStale(at(-5), now), false);
    assert.equal(m.isStale(at(-6), now), true);
    assert.equal(m.lasted(at(0), at(1)), '1 minute');
    assert.equal(m.lasted(at(0), at(12)), '12 minutes');
    assert.equal(m.lasted(at(0), at(210)), '3.5 hours');
    assert.equal(m.lasted(at(0), null, Date.parse(at(60 * 72))), '3.0 days');
  });
});

describe('alert rules', () => {
  test('finds the rule that watches a sensor, as alerts.py does', () => {
    assert.equal(m.ruleFor('gpu0.temp_c', RULES).id, 'gpu_temp');
    assert.equal(m.ruleFor('disk.mnt_f.used_pct', RULES).id, 'disk_full');
    assert.equal(m.ruleFor('disk.mnt.f.used_pct', RULES), null, '* is one name part');
    assert.equal(m.ruleFor('gpu0.util_pct', RULES), null);
  });
  test('names a rule for one sensor and for all it watches', () => {
    const gpu = RULES.find(r => r.id === 'gpu_temp');
    const disk = RULES.find(r => r.id === 'disk_full');
    assert.equal(m.ruleName(gpu, 'gpu0.temp_c'), 'GPU 0 temperature');
    assert.equal(m.ruleName(disk, 'disk.mnt_f.used_pct'), 'Disk mnt f');
    assert.equal(m.ruleTitle(gpu), 'GPU temperature');
    assert.equal(m.ruleTitle(disk), 'Disk');
    assert.equal(m.ruleTitle(RULES.find(r => r.id === 'cpu_temp')), 'CPU temperature');
  });
  test('tells over, near and fine apart', () => {
    const rule = RULES.find(r => r.id === 'gpu_temp'); // over 85, clear 78
    assert.equal(m.levelOf(86, rule), 'over');
    assert.equal(m.levelOf(85, rule), 'near');
    assert.equal(m.levelOf(79, rule), 'near');
    assert.equal(m.levelOf(78, rule), 'ok');
    assert.equal(m.levelOf(500, null), 'ok');
  });
  test('lists open alerts first, then newest', () => {
    const a = (id, started, ended = null, why = null) => ({ id, rule: 'gpu_temp', sensor: 'gpu0.temp_c', severity: 'warning', threshold: 85, value: 90, peak: 91, started_at: at(started), ended_at: ended === null ? null : at(ended), ended_why: why });
    const sorted = m.sortAlerts([a('old', -100, -90, 'clear'), a('open', -200), a('new', -10, -5, 'stale')]);
    assert.deepEqual(sorted.map(x => x.id), ['open', 'new', 'old']);
    assert.equal(m.alertState(sorted[0]), 'open');
    assert.equal(m.alertState(sorted[1]), 'ended: no readings');
    assert.equal(m.alertState(sorted[2]), 'ended: back under');
    assert.equal(m.alertTitle(sorted[0], RULES), 'GPU 0 temperature');
  });
});

describe('the fan curve check', () => {
  const heat = { part: 'cpu', label: 'CPU', target_c: 80, limit_c: 89, idle_c: 42, idle_minutes: 90, load_c: 74, load_minutes: 40, hot_minutes: 0 };
  const advice = { after: null, checking: false };
  test('a part in a line', () => {
    assert.equal(m.fanHeatLine(heat), `CPU: ${m.fmtValue(74, '°C')} under load, ${m.fmtValue(42, '°C')} idle (wanted 80°C or less)`);
    assert.equal(m.fanHeatLine({ ...heat, idle_c: null, load_c: null }), 'CPU: heavy load not seen yet (wanted 80°C or less)');
    assert.equal(m.fanHeatOver(heat), false);
    assert.equal(m.fanHeatOver({ ...heat, load_c: 81 }), true);
    assert.equal(m.fanHeatOver({ ...heat, load_c: null }), false);
  });
  test('what came of a change', () => {
    assert.equal(m.fanResult({ ...advice, after: 'The CPU is at 74°C' }), 'The CPU is at 74°C.');
    assert.match(m.fanResult({ ...advice, checking: true }), /^Checking/);
    assert.equal(m.fanResult(advice), '');
  });
  test('every verdict the API can give has its words', () => {
    const check = py('machine/fan_check.py');
    const said = new Set([...check.matchAll(/(?:\.state(?:, found\.changes)? = |Verdict\()"(\w+)"(?: if .* else "(\w+)")?/g)].flatMap(f => f.slice(1).filter(Boolean)));
    assert.deepEqual([...said].sort(), ['change', 'good', 'skipped', 'unsaved', 'watching']);
    assert.deepEqual(Object.keys(m.FAN_VERDICT).sort(), [...said].sort());
  });
  test('what the watch works out is in no card, and its alerts read as in Austin', () => {
    const r = sensor => ({ sensor, value: 0, unit: '', source: 'linux', taken_at: at(0) });
    const now = { sensors: [r('fan.cpu_fan.rpm'), r('fan.system_fan_1.rpm')], sources: [], alerts: [], unused_fans: ['fan.system_fan_1.rpm'] };
    assert.deepEqual(m.shownReadings(now).map(x => x.sensor), ['fan.cpu_fan.rpm']);
    assert.equal(m.unusedNote(now), 'Fan plugs left out, because nothing on them ever turned: system fan 1.');
    assert.equal(m.unusedNote({ ...now, unused_fans: [] }), '');
    assert.equal(m.shownReadings({ ...now, unused_fans: undefined }).length, 2); // an API from before this
    assert.deepEqual(m.groupReadings([r('watch.warm.cpu.at_c'), r('fan.cpu_fan.rpm')]).flatMap(g => g.readings.map(x => x.sensor)), ['fan.cpu_fan.rpm']);
    const named = (id, sensor) => m.ruleName(RULES.find(rule => rule.id === id), sensor);
    assert.equal(named('fans_warm', 'watch.warm.cpu.at_c'), 'Hotter than usual: CPU');
    assert.equal(named('fan_stopped', 'watch.stopped.gpu_fan.at_c'), 'Stopped fan: GPU fan');
    assert.equal(named('fan_profile', 'watch.profile.covert_sleep.wrong'), 'Wrong fan profile: covert');
    assert.equal(m.ruleTitle(RULES.find(rule => rule.id === 'fans_warm')), 'Hotter than usual');
    const words = alertsPy.match(/^PART_WORDS = \{(.*)\}/m)[1];
    for (const [, part, shown] of words.matchAll(/"(\w+)": "([^"]+)"/g)) {
      assert.equal(m.ruleName({ sensors: 'watch.stopped.*.at_c', label: '{}' }, `watch.stopped.${part}.at_c`), shown);
    }
    assert.equal(m.describeSensor('fan_control.running').group, 'fans');
    assert.equal(m.fmtReading('watch.fan_control.closed', 1, ''), 'yes');
    assert.equal(m.fmtReading('watch.stopped.cpu_fan.at_c', 71, '°C'), '71°C');
    assert.equal(m.fmtLimit('watch.stopped.cpu_fan.at_c', 0, '°C'), '—');
    assert.equal(m.fmtLimit('cpu.temp_c', 86, '°C'), '86°C');
  });
});

describe('charts', () => {
  test('makes a chart for each kind of sensor there is, and none for the rest', () => {
    const charts = m.chartsFor(['gpu0.util_pct', 'gpu0.vram_used_pct', 'gpu0.vram_used_mb', 'gpu0.temp_c', 'cpu.util_pct', 'cpu.load_1m', 'mem.used_pct', 'disk.root.used_pct', 'disk.root.free_gb']);
    assert.deepEqual(charts.map(c => c.id), ['gpu', 'temps', 'cpu', 'memory', 'disks']);
    assert.deepEqual(charts[0].sensors, ['gpu0.util_pct', 'gpu0.vram_used_pct']);
    const charted = charts.flatMap(c => c.sensors);
    for (const s of ['gpu0.vram_used_mb', 'cpu.load_1m', 'disk.root.free_gb']) assert.ok(!charted.includes(s), `${s} is charted`);
    assert.equal(new Set(charted).size, charted.length, 'a sensor is in two charts');
  });
  test('splits a chart with more lines than it has colours', () => {
    const fans = Array.from({ length: 6 }, (_, i) => `fan.f${i}.rpm`);
    const charts = m.chartsFor(fans);
    assert.deepEqual(charts.map(c => [c.id, c.title, c.sensors.length]), [['fans', 'Fans', 4], ['fans-2', 'Fans (2)', 2]]);
    assert.equal(m.LINE_COLORS.length, m.MAX_LINES);
  });
  test('puts the Windows agent\'s temperatures with the GPU\'s', () => {
    const charts = m.chartsFor(['gpu0.temp_c', 'cpu.temp_c', 'board.temp_c', 'gpu0.hotspot_c']);
    assert.deepEqual(charts.map(c => c.id), ['temps']);
    assert.deepEqual(charts[0].sensors, ['gpu0.temp_c', 'gpu0.hotspot_c', 'cpu.temp_c', 'board.temp_c']);
  });
  test('breaks a line where readings stopped', () => {
    const pts = [point(at(0), 1), point(at(1), 1), point(at(2), 1), point(at(30), 1), point(at(31), 1)];
    assert.deepEqual(m.runsOf(pts, 60).map(r => r.length), [3, 2]);
    assert.deepEqual(m.runsOf([], 60), []);
  });
  test('picks a y range from 0 to a round number, 0 to 100 for percentages', () => {
    const s = (vals) => [{ sensor: 'x', unit: '°C', points: vals.map((v, i) => point(at(i), v)) }];
    assert.deepEqual(m.yDomain(s([40, 72]), '%'), [0, 100]);
    assert.deepEqual(m.yDomain(s([40, 72]), '°C'), [0, 80]);
    assert.deepEqual(m.yDomain(s([40, 72]), '°C', [85]), [0, 100]);
    assert.deepEqual(m.yDomain(s([400, 980]), 'rpm'), [0, 1200]);
    assert.deepEqual(m.yDomain(s([-3, 5]), '°C'), [-3, 6]);
    assert.deepEqual(m.yDomain([], 'W'), [0, 1]);
    assert.equal(m.niceCeil(1029), 1200);
    assert.equal(m.niceCeil(210), 250);
    assert.equal(m.niceCeil(0.3), 0.3);
    assert.equal(m.niceCeil(0.7), 0.8);
  });
  test('marks the y axis at round steps, each label its line\'s exact value', () => {
    const t = (lo, hi, unit) => { const { values, step } = m.axisTicks(lo, hi); return values.map(v => m.fmtTick(v, step, unit)); };
    assert.deepEqual(t(0, 100, '%'), ['0%', '25%', '50%', '75%', '100%']);
    assert.deepEqual(t(-3, 6, '°C'), ['-2.5°C', '0.0°C', '2.5°C', '5.0°C']);
    assert.deepEqual(t(0, 80, '°C'), ['0°C', '20°C', '40°C', '60°C', '80°C']);
    assert.deepEqual(t(0, 1200, 'rpm'), ['0 rpm', '300 rpm', '600 rpm', '900 rpm', '1200 rpm']);
    assert.deepEqual(t(0, 1, 'W'), ['0.00 W', '0.25 W', '0.50 W', '0.75 W', '1.00 W']);
    assert.deepEqual(m.axisTicks(5, 5).values, [5]);
  });
  test('gives the y axis room for its longest label, so none loses its first figure', () => {
    const room = (lo, hi, unit) => { const { values, step } = m.axisTicks(lo, hi); return m.axisRoom(values.map(v => m.fmtTick(v, step, unit)), 48); };
    // Each letter is 6 wide, and the label ends 6 before the chart
    assert.ok(room(0, 2500, 'rpm') - 6 >= '2500 rpm'.length * 6);
    assert.ok(room(0, 12000, 'rpm') - 6 >= '12000 rpm'.length * 6);
    assert.ok(room(0, 1, 'rpm') - 6 >= '0.25 rpm'.length * 6);
    assert.ok(room(-150, 1000, '°C') - 6 >= '-250°C'.length * 6);
    for (const [hi, unit] of [[100, '%'], [80, '°C'], [300, 'W']]) assert.equal(room(0, hi, unit), 48); // as it was
    assert.equal(m.axisRoom([], 48), 48);
  });
  test('shows no parts of a turn on a chart whose fans all stand still', () => {
    const still = [{ sensor: 'fan.a.rpm', unit: 'rpm', points: [point(at(0), 0), point(at(1), 0)] }];
    const [lo, hi] = m.yDomain(still, 'rpm');
    const { values, step } = m.axisTicks(lo, hi);
    assert.deepEqual(values.map(v => m.fmtTick(v, step, 'rpm')), ['0 rpm', '250 rpm', '500 rpm', '750 rpm', '1000 rpm']);
  });
  test('finds the nearest point to a moment', () => {
    const pts = [point(at(0), 1), point(at(10), 2), point(at(20), 3)];
    assert.equal(m.nearestPoint(pts, Date.parse(at(4))).avg, 1);
    assert.equal(m.nearestPoint(pts, Date.parse(at(6))).avg, 2);
    assert.equal(m.nearestPoint(pts, Date.parse(at(99))).avg, 3);
    assert.equal(m.nearestPoint(pts, Date.parse(at(-99))).avg, 1);
    assert.equal(m.nearestPoint([pts[0]], Date.parse(at(5))).avg, 1);
    assert.equal(m.nearestPoint([], 0), null);
  });
  test('a hover shows one bucket, for every line that has a point in it', () => {
    const a = { points: [point(at(0), 1), point(at(1), 2), point(at(2), 3)] };
    const b = { points: [point(at(0), 10), point(at(2), 30)] }; // no point at minute 1
    let h = m.hoverPoints([a, b], Date.parse(at(1)), 150_000);
    assert.equal(h.start, Date.parse(at(1)));
    assert.deepEqual(h.hits.map(x => [x.index, x.point.avg]), [[0, 2]]);
    h = m.hoverPoints([a, b], Date.parse(at(1.9)), 150_000);
    assert.deepEqual(h.hits.map(x => [x.index, x.point.avg]), [[0, 3], [1, 30]]);
    // Only b reaches minute 2; a hover there leaves a out rather than mark it at another time
    h = m.hoverPoints([{ points: [point(at(0), 1)] }, b], Date.parse(at(2)), 150_000);
    assert.deepEqual(h.hits.map(x => x.index), [1]);
    assert.equal(m.hoverPoints([a], Date.parse(at(60)), 150_000), null);
    assert.equal(m.hoverPoints([{ points: [] }], 0, 150_000), null);
  });
  test('says the day a GPU hold ends when it is not today', () => {
    const now = Date.parse('2026-12-21T22:00:00Z'); // 4 PM in Chicago
    assert.equal(plain(m.untilLabel('2026-12-22T01:30:00Z', now, 'America/Chicago')), '7:30 PM');
    assert.equal(plain(m.untilLabel('2026-12-22T07:30:00Z', now, 'America/Chicago')), 'Tue 1:30 AM');
  });
  test('draws each alert limit once', () => {
    const limits = m.chartLimits(['gpu0.temp_c', 'gpu1.temp_c', 'cpu.temp_c', 'board.temp_c'], RULES);
    assert.deepEqual(limits.map(l => l.over), [85, 86]);
    assert.equal(limits[0].label, 'alert over 85°C');
  });
  test('sums up a series', () => {
    assert.deepEqual(m.summarize([point(at(0), 2, { min: 1, max: 3 }), point(at(1), 4, { min: 4, max: 9 })]), { min: 1, avg: 3, max: 9 });
    assert.equal(m.summarize([]), null);
  });
  test('labels time by the range', () => {
    const t = Date.parse('2026-12-21T18:30:00Z');
    assert.equal(plain(m.timeLabel(t, 24, 'America/Chicago')), '12:30 PM');
    assert.equal(plain(m.timeLabel(t, 168, 'America/Chicago')), 'Mon 12 PM');
    assert.equal(plain(m.timeLabel(t, 720, 'America/Chicago')), 'Dec 21');
    assert.deepEqual(m.timeTicks(0, 100, 4), [0, 25, 50, 75, 100]);
  });
});

describe('machine modes', () => {
  test('names each step', () => {
    assert.equal(m.stepLabel({ action: 'power_plan', value: 'high_performance' }), 'high performance power plan');
    assert.equal(m.stepLabel({ action: 'display_timeout', value: 10 }), 'display off after 10 min');
    assert.equal(m.stepLabel({ action: 'display_timeout', value: 0 }), 'display never off');
    assert.equal(m.stepLabel({ action: 'fan_config', value: 'Quiet' }), 'fans: Quiet');
    assert.equal(m.stepLabel({ action: 'rgb_profile', value: 'Off' }), 'lights: Off');
  });
  test('says what happened to a request', () => {
    const filed = { key: 'A-7', level: 'L2', status: 'pending', outcome: null };
    assert.match(m.modeFiledNote('Quiet Build', filed), /^Asked for Quiet Build: A-7 waits for your OK.*\/approve A-7/);
    assert.equal(m.modeFiledNote('Normal', { ...filed, status: 'approved', outcome: 'ok' }), 'Switched to Normal (A-7).');
    assert.equal(m.modeFiledNote('Normal', { ...filed, status: 'approved', outcome: 'failed' }), 'The switch to Normal failed (A-7).');
    assert.equal(m.modeFiledNote('Normal', { ...filed, status: 'approved' }), 'A-7 approved: Normal runs within a minute.');
    // At L1 nothing runs: no promise that it will
    const l1 = m.modeFiledNote('Normal', { ...filed, level: 'L1' });
    assert.match(l1, /only a suggestion \(L1\)/);
    assert.doesNotMatch(l1, /runs within/);
  });
  test('says what a waiting request waits for', () => {
    assert.equal(m.waitingWords('pending'), 'waits for your OK');
    assert.equal(m.waitingWords('awaiting_confirm'), 'waits for your confirm code');
    assert.equal(m.waitingWords('approved'), 'is being switched to');
  });
  test('has a label for every action a mode may use', () => {
    // The steps modes.py may build: never the raw action name on the page
    for (const action of ['power_plan', 'display_timeout', 'fan_config', 'rgb_profile']) {
      assert.ok(py('machine/modes.py').includes(`"${action}"`));
      assert.notEqual(m.stepLabel({ action, value: 1 }), action);
    }
  });
  test('says which fans and lights a mode leaves out', () => {
    const extras = [
      { action: 'fan_config', value: 'quiet_build', set_up: true },
      { action: 'rgb_profile', value: 'quiet_build', set_up: false },
    ];
    const mode = { name: 'quiet_build', label: 'Quiet Build', about: '', steps: [], extras };
    assert.equal(m.extrasNote(mode), 'Not set up on Windows yet, so left out: lights (quiet_build).');
    assert.equal(m.extrasNote({ ...mode, extras: extras.map(e => ({ ...e, set_up: true })) }), '');
    // null while Morpheus isn't answering: nothing is known to be missing
    assert.equal(m.extrasNote({ ...mode, extras: extras.map(e => ({ ...e, set_up: null })) }), '');
    // An API from before fans and lights: no extras, no line
    assert.equal(m.extrasNote({ ...mode, extras: undefined }), '');
    // The API's own field names
    assert.ok(router.includes('agent_reachable=state["reachable"]'));
    assert.ok(py('machine/modes.py').includes('"extras":'));
  });
  test('lists only the fan configs and light profiles Morpheus answers with', () => {
    const agent = { configured: true, reachable: true, version: '1.0.0', actions: {}, error: null,
      choices: { fan_config: ['quiet', 'loud'], rgb_profile: ['off', 7], power_plan: ['balanced'] } };
    assert.deepEqual(m.fanLightChoices(agent), { fans: ['quiet', 'loud'], lights: ['off'] });
    assert.deepEqual(m.fanLightChoices({ ...agent, reachable: false }), { fans: [], lights: [] });
    assert.deepEqual(m.fanLightChoices({ ...agent, choices: null }), { fans: [], lights: [] });
    assert.deepEqual(m.fanLightChoices(null), { fans: [], lights: [] });
  });
  test('says what happened to a fan or light request', () => {
    const filed = { key: 'A-9', level: 'L2', status: 'pending', outcome: null };
    assert.match(m.actionFiledNote('the quiet fan config', filed), /^Asked for the quiet fan config: A-9 waits for your OK/);
    assert.equal(m.actionFiledNote('the off light profile', { ...filed, status: 'approved', outcome: 'ok' }), 'Done: the off light profile (A-9).');
    assert.match(m.actionFiledNote('x', { ...filed, status: 'approved', outcome: 'failed' }), /^It failed/);
    const l1 = m.actionFiledNote('x', { ...filed, level: 'L1' });
    assert.match(l1, /\/promote machine\.control/);
    assert.doesNotMatch(l1, /runs within/);
  });
});

describe('shutdown and restart', () => {
  test('asks the API for exactly its actions and types', () => {
    // MachinePowerIn's Literal and morpheus.POWER, so the buttons cannot drift from the API
    assert.match(py('api/schemas.py'), /action: Literal\["shutdown", "reboot"\]/);
    // Each button's action with its own type, as a pair: swapped actions would fail here
    assert.deepEqual(m.POWER_ACTIONS.map(p => [p.action, p.kind, p.label]),
      [['shutdown', 'machine.shutdown', 'Shut down'], ['reboot', 'machine.reboot', 'Restart']]);
    const morpheusPy = py('machine/morpheus.py');
    assert.match(morpheusPy, /SHUTDOWN_KIND = "machine\.shutdown"/);
    assert.match(morpheusPy, /REBOOT_KIND = "machine\.reboot"/);
    assert.match(morpheusPy, /POWER = \{SHUTDOWN_KIND: "shutdown", REBOOT_KIND: "reboot"\}/);
  });
  test('says what the request waits for', () => {
    const [shutdown, reboot] = m.POWER_ACTIONS;
    const filed = { key: 'A-9', level: 'L3', status: 'pending', outcome: null };
    assert.match(m.powerFiledNote(shutdown, filed), /^Asked to shut the PC down: A-9 waits for your OK and then your confirm code.*\/approve A-9/);
    assert.match(m.powerFiledNote(reboot, filed), /^Asked to restart the PC: A-9/);
    // At L1 nothing runs: no promise that it will
    const l1 = m.powerFiledNote(shutdown, { ...filed, level: 'L1' });
    assert.match(l1, /only a suggestion \(L1\): machine\.shutdown dropped to L1/);
    assert.match(l1, /\/promote machine\.shutdown/);
    assert.doesNotMatch(l1, /runs within/);
  });
});

describe('the Power section', () => {
  const quiet = {
    source: 'morpheus', signal: true, on_battery: false, charge_pct: 100, runtime_min: 44.6, low_battery: false,
    read_at: '2026-12-22T00:59:50Z', outage_started_at: null, due_at: null, cancelled_by: null, cancelled_at: null,
    stage: null, stage_at: null, request_key: null, drill: false,
  };
  const settings = { source: 'morpheus', shutdown: true, cancel_minutes: 5, critical_charge_pct: 30, critical_runtime_min: 8, stop_projects: ['litellm'] };
  const status = n => ({ settings, now: { ...quiet, ...n }, events: [], stopped_containers: [] });
  const now = Date.parse('2026-12-22T01:00:00Z');

  test('has words for every kind of power event the log keeps', () => {
    const kinds = [...py('machine/power_rules.py').match(/EVENT_KINDS = \(([\s\S]*?)\n\)/)[1].matchAll(/"([a-z_]+)"/g)].map(k => k[1]);
    assert.ok(kinds.length >= 14);
    assert.deepEqual(Object.keys(m.POWER_EVENT_WORDS).sort(), [...kinds].sort());
    for (const kind of kinds) assert.notEqual(m.powerEventWords(kind), kind);
    assert.equal(m.powerEventTone('on_battery'), 'danger');
    assert.equal(m.powerEventTone('on_mains'), 'ok');
  });
  test('says how the UPS is', () => {
    assert.equal(m.upsLine(status({})), 'On mains power, 100% charged, about 45 minutes of runtime (morpheus).');
    assert.equal(m.upsLine(status({ on_battery: true, charge_pct: 61, runtime_min: 12, low_battery: true })),
      'On battery, 61% charged, about 12 minutes of runtime, battery low (morpheus).');
    assert.equal(m.upsLine(status({ signal: false })), "APEX can't read the UPS now (morpheus).");
    assert.equal(m.upsLine({ ...status({}), settings: { ...settings, source: 'off' } }), "The UPS isn't watched (UPS_SOURCE=off).");
  });
  test('says where an outage and its shutdown stand', () => {
    assert.equal(m.outageLine(quiet, now), null);
    const out = { ...quiet, on_battery: true, outage_started_at: '2026-12-22T00:58:00Z' };
    assert.equal(plain(m.outageLine({ ...out, due_at: '2026-12-22T01:03:00Z' }, now, 'America/Chicago')),
      'Power out since 6:58 PM. APEX shuts down safely at 7:03 PM.');
    assert.match(m.outageLine({ ...out, due_at: '2026-12-22T01:03:00Z', cancelled_at: '2026-12-22T00:59:00Z' }, now), /off for this outage, unless the battery gets low/);
    assert.match(m.outageLine({ ...out, stage: 'filed', request_key: 'A-9' }, now), /filed \(A-9\)/);
    assert.match(m.outageLine({ ...out, stage: 'running' }, now), /running/);
    assert.match(m.outageLine({ ...out, stage: 'done' }, now), /Windows was asked to shut down/);
    assert.match(m.outageLine(out, now), /only logs it/);
  });
  test('offers Cancel only while the shutdown can still be stopped', () => {
    const out = { ...quiet, on_battery: true, outage_started_at: '2026-12-22T00:58:00Z', due_at: '2026-12-22T01:03:00Z' };
    assert.equal(m.canCancel(quiet), false);
    assert.equal(m.canCancel(out), true);
    assert.equal(m.canCancel({ ...out, stage: 'filed' }), true);
    assert.equal(m.canCancel({ ...out, stage: 'running' }), false);
    assert.equal(m.canCancel({ ...out, cancelled_at: '2026-12-22T00:59:00Z' }), false);
    assert.equal(m.canCancel({ ...out, due_at: null }), false);
  });
});

describe('what is easy to miss', () => {
  const waiting = status => ({ modes: [], agent_reachable: true, current: null, waiting: { mode: 'covert_sleep', label: 'Covert', key: 'A-9', status, at: null } });
  test('a mode waits for him until he has approved it', () => {
    assert.equal(m.modeNeeds({ ...waiting('pending'), waiting: null }), null);
    assert.equal(m.modeNeeds(waiting('pending')), 'The switch to Covert waits for your OK (A-9).');
    assert.equal(m.modeNeeds(waiting('awaiting_confirm')), 'The switch to Covert waits for your confirm code (A-9).');
    assert.equal(m.modeNeeds(waiting('approved')), null);
  });
  test('open changes to the fan curves, not the ones he answered', () => {
    const fans = { enabled: true, advice: [{ label: 'Normal', state: 'open' }, { label: 'Covert', state: 'made' }, { label: 'Quiet Build', state: 'open' }] };
    assert.equal(m.fanNeeds(fans), 'Fan curves to change: Normal, Quiet Build.');
    assert.equal(m.fanNeeds({ ...fans, enabled: false }), null);
    assert.equal(m.fanNeeds({ ...fans, advice: fans.advice.slice(1, 2) }), null);
  });
  test('a part that could not be loaded says so, and marks what it said before', () => {
    assert.equal(m.saidAtTop(null, null), null);
    assert.equal(m.saidAtTop('Power out.', null), 'Power out.');
    assert.equal(m.saidAtTop(null, 'The UPS could not be loaded.'), 'The UPS could not be loaded.');
    assert.match(m.saidAtTop('Power out.', 'The UPS could not be loaded.'), /^Power out\. This is what it said last/);
  });
  test('sleep timers fold away only when each is a fresh Never', () => {
    const now = Date.parse('2026-12-22T01:00:00Z');
    const timer = (value = 0, extra = {}) => ({ sensor: 'power.plan.balanced.sleep_ac_min', value, unit: 'min', source: 'windows', taken_at: '2026-12-22T00:59:30Z', ...extra });
    assert.equal(m.allNever([timer(), timer(0, { sensor: 'power.guard.unseen' })], now), true);
    assert.equal(m.allNever([timer(), timer(30)], now), false);
    assert.equal(m.allNever([timer(), timer(1, { sensor: 'power.guard.unseen' })], now), false);
    assert.equal(m.allNever([timer(0, { taken_at: '2026-12-22T00:40:00Z' })], now), false);
    assert.equal(m.allNever([timer(0, { sensor: 'gpu0.util_pct' })], now), false);
    assert.equal(m.allNever([], now), false);
    // The guard's own count says nothing about a timer when none came
    assert.equal(m.allNever([timer(0, { sensor: 'power.guard.unseen' })], now), false);
  });
  test('a short list never hides an open alert', () => {
    const alerts = [...Array(12)].map((_, i) => ({ ended_at: i < 11 ? null : 'x' }));
    assert.equal(m.firstShown(alerts, 10), 11);
    assert.equal(m.firstShown(alerts.slice(9), 10), 10);
  });
  test('an alert that has been open for long stays in the list', () => {
    const [old, recent] = [{ id: 'old' }, { id: 'recent' }];
    assert.deepEqual(m.withOpen([recent], [recent, old]), [recent, old]);
    // As it is now, also when the list could not be loaded again
    assert.deepEqual(m.withOpen([{ id: 'old', peak: 88 }, recent], [{ id: 'old', peak: 93 }]), [{ id: 'old', peak: 93 }, recent]);
  });
  test('a narrow chart has fewer times under it', () => {
    assert.deepEqual([296, 400, 640].map(m.timeSteps), [2, 3, 4]);
  });
});
