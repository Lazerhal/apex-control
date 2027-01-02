// The Reuse and Machine pages as they are shown (tests/render.mjs): what comes first, what a long list
// keeps back, and what an empty, a loading and a failed page say.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { describe, test } from 'node:test';
import { ANSWERS, all, one, open, words } from './render.mjs';

// The API's made-up answers, with changes: an Error is thrown
const api = changes => async url => {
  const path = url.split('?')[0];
  const answer = path in changes ? changes[path] : ANSWERS[path];
  if (answer === undefined) throw new Error(`no answer for ${path}`);
  if (answer instanceof Error) throw answer;
  return structuredClone(answer);
};
const down = new Error('API error: 502');
const headings = tree => all(tree, n => n.type === 'h2').map(words);
const alerts = tree => all(tree, n => n.props.role === 'alert').map(words);
const has = (tree, name) => all(tree, n => n.type === 'button' && words(n) === name).length > 0;
const rows = (tree, part) => all(all(tree, n => n.props.id === part), n => n.type === 'tbody').slice(0, 1).flatMap(t => all(t, n => n.type === 'tr'));

// The Reuse page has a second Refresh, over the prompts
const pressFirst = (page, name) => { all(page.tree, n => n.type === 'button' && words(n) === name)[0].props.onClick(); return page.settle(); };

describe('the Reuse page', () => {
  const show = changes => open('app/dashboard/reuse/page.tsx', api(changes));
  const project = (id, key) => ({ id, apex_id: `SAAS-${id}`, key, name: key });
  const [APX, GGD] = [project('1', 'APX'), project('2', 'GGD')];
  const entry = (id, extra = {}) => ({
    ...ANSWERS['/api/reuse'].assets[0], id, name: `Entry ${id}`, type: 'code', description: `What ${id} does.`,
    source_project: APX, repo_path: `src/${id}.py`, repo_url: null, used_by: [], tags: ['login'], ...extra,
  });
  const suggestion = {
    id: 's1', title: 'GGD could use the login form', severity: 'medium', status: 'new', project: GGD, generated_at: null, created_at: null,
    rationale: 'It signs people in.\n\nThree open tasks are about it.', supporting_signals: ['Task: fix the login', 'Source: hidden'],
    suggested_action: 'Copy the form.', estimated_effort: 'small',
  };
  const full = { assets: [entry('a'), entry('b', { type: 'prompt', source_project: GGD, used_by: [APX] })], checks: [], suggestions: [suggestion] };

  test('opens with what waits for an answer, then the registry, then the prompts', async () => {
    const { tree } = await show({ '/api/reuse': full });
    assert.deepEqual(headings(tree), ['Suggestions 1', 'Registry', 'Prompts that worked']);
    assert.ok(words(tree).includes('2 entries · 1 used by another project'));
  });

  test('a suggestion says it in short, and the rest once it is open', async () => {
    const page = await show({ '/api/reuse': full });
    assert.ok(words(page.tree).includes('It signs people in.'));
    assert.ok(!words(page.tree).includes('Three open tasks'));
    const { tree } = await page.press('Details');
    for (const said of ['It signs people in.', 'Three open tasks are about it.', 'Task: fix the login', 'Copy the form.']) assert.ok(words(tree).includes(said), said);
    assert.ok(!words(tree).includes('hidden'));
  });

  test('an entry says what and where it is; tags, Edit and Delete come with the open one', async () => {
    const page = await show({ '/api/reuse': full });
    for (const said of ['What a does.', 'From APX · src/a.py', 'Used by APX']) assert.ok(words(page.tree).includes(said), said);
    assert.ok(!words(page.tree).includes('#login') && !has(page.tree, 'Edit') && !has(page.tree, 'Delete'));
    await page.press('Entry a');
    assert.ok(words(page.tree).includes('#login') && has(page.tree, 'Delete'));
    await page.press('Edit');
    const typed = all(page.tree, n => n.type === 'input' || n.type === 'textarea').map(n => n.props.value);
    assert.ok(typed.includes('Entry a') && typed.includes('What a does.'));
    await page.press('Cancel');
    await page.press('Delete');
    assert.ok(page.asked.some(([method, url]) => method === 'DELETE' && url === '/api/reuse/a'));
  });

  test('a form that was closed opens empty again', async () => {
    const page = await show({ '/api/reuse': full });
    const name = () => all(page.tree, n => n.type === 'input' && n.props.maxLength === 100)[0].props;
    await page.press('Add entry');
    name().onChange({ target: { value: 'Half typed' } });
    await page.settle();
    assert.equal(name().value, 'Half typed');
    await page.press('Cancel');
    await page.press('Add entry');
    assert.equal(name().value, '');
  });

  test('filters that fit nothing say so, and come off in one press', async () => {
    const page = await show({ '/api/reuse': full });
    const pick = async (label, value) => { one(page.tree, n => n.props['aria-label'] === label).props.onChange({ target: { value } }); await page.settle(); };
    await pick('Type', 'prompt');
    assert.ok(words(page.tree).includes('Entry b') && !words(page.tree).includes('Entry a'));
    await pick('Search the registry', 'nothing like it');
    assert.ok(words(page.tree).includes('Nothing in the registry matches.'));
    await page.press('Show all 2');
    assert.ok(words(page.tree).includes('Entry a') && words(page.tree).includes('Entry b'));
  });

  test('a filter never takes away the entry that is being edited', async () => {
    const page = await show({ '/api/reuse': full });
    await page.press('Entry a');
    await page.press('Edit');
    one(page.tree, n => n.props['aria-label'] === 'Type').props.onChange({ target: { value: 'prompt' } });
    await page.settle();
    assert.equal(all(page.tree, n => n.type === 'input' && n.props.maxLength === 100)[0].props.value, 'Entry a');
  });

  test('an empty registry has no filters and says how it fills; a failed load never looks empty', async () => {
    const empty = await show({ '/api/reuse': { assets: [], checks: [], suggestions: [] } });
    assert.ok(words(empty.tree).includes('The registry is empty.'));
    assert.equal(all(empty.tree, n => n.props['aria-label'] === 'Type').length, 0);
    const failed = await show({ '/api/reuse': down });
    assert.deepEqual(alerts(failed.tree), ['Could not load the registry and the suggestions. Refresh tries again.']);
    assert.ok(!words(failed.tree).includes('empty') && !words(failed.tree).includes('Loading the registry'));
  });
});

describe('the Machine page', () => {
  const at = minutes => new Date(Date.now() - minutes * 60_000).toISOString();
  const nowWith = extra => ({ ...ANSWERS['/api/machine/now'], ...extra });
  const alert = (id, ended = true) => ({
    id: `a${id}`, rule: 'gpu_temp', sensor: 'gpu0.temp_c', severity: 'warning', threshold: 85, value: 88, peak: 90,
    started_at: at(id + 10), ended_at: ended ? at(id) : null, ended_why: ended ? 'clear' : null,
  });
  const noFans = { enabled: true, looked_at: null, problem: null, active: null, profiles: [], advice: [] };
  const show = (changes, hash) => open('app/dashboard/machine/page.tsx', api({ '/api/machine/fans': noFans, ...changes }), hash);
  const waiting = tree => all(tree, n => n.props.role === 'status').map(words).filter(said => /Approvals page|Power$|Fan curves$|Mode$/.test(said));
  const power = (now, events = []) => ({ ...ANSWERS['/api/machine/power'], now: { ...ANSWERS['/api/machine/power'].now, ...now }, events });

  test('every link at the top goes to a part, in the order of the page', async () => {
    const { tree } = await show({});
    const links = all(one(tree, n => n.type === 'nav'), n => n.type === 'a').map(a => a.props.href);
    assert.deepEqual(links, all(tree, n => n.type === 'section').map(n => `#${n.props.id}`));
    assert.equal(headings(tree).at(-1), 'Shut down and restart');
  });

  test('an address that names a part goes there once the part is on the page', async () => {
    assert.deepEqual((await show({}, '#alerts')).scrolled, ['alerts']);
    assert.deepEqual((await show({ '/api/machine/now': down }, '#alerts')).scrolled, []);
    assert.deepEqual((await show({}, '#no-such-part')).scrolled, []);
    assert.deepEqual((await show({})).scrolled, []);
  });

  test('it stays with that part while the parts over it grow, until he moves himself', async () => {
    const page = await show({}, '#alerts');
    page.grow();
    assert.deepEqual(page.scrolled, ['alerts', 'alerts']);
    page.move('touchstart');
    page.grow();
    assert.deepEqual(page.scrolled, ['alerts', 'alerts']);
  });

  test('so it does after a press on a link at the top', async () => {
    const page = await show({});
    const link = name => one(one(page.tree, n => n.type === 'nav'), n => n.type === 'a' && words(n) === name);
    link('Alerts').props.onClick();
    page.grow();
    assert.deepEqual(page.scrolled, ['alerts', 'alerts']);
    link('Mode').props.onClick();
    page.grow();
    assert.deepEqual(page.scrolled.slice(2), ['mode', 'mode']);
    page.move('wheel');
    page.grow();
    assert.equal(page.scrolled.length, 4);
  });

  test('says at the top what waits for him, and nothing when nothing does', async () => {
    assert.deepEqual(waiting((await show({})).tree), []);
    const { tree } = await show({
      '/api/machine/power': power({ on_battery: true, outage_started_at: at(1), due_at: at(-4) }),
      '/api/machine/modes': { ...ANSWERS['/api/machine/modes'], waiting: { mode: 'covert_sleep', label: 'Covert', key: 'A-9', status: 'pending', at: null } },
      '/api/machine/fans': { ...noFans, advice: [{ id: 'f', profile: 'normal', label: 'Normal', state: 'open', state_words: '', at: at(5), closed_at: null, why: [], changes: [], after: null, checking: false }] },
    });
    const [said] = waiting(tree);
    assert.match(said, /^Power out since .* APEX shuts down safely at .* Power.*The switch to Covert waits for your OK \(A-9\)\. Approvals page.*Fan curves to change: Normal\. Fan curves$/);
    assert.ok(words(tree).indexOf('Power out since') < words(tree).indexOf('The newest reading of each sensor'));
  });

  test('a drill is never told as a real outage, and a part that failed is never told as fine', async () => {
    const drill = await show({ '/api/machine/power': power({ on_battery: true, outage_started_at: at(1), due_at: at(-4), drill: true }) });
    assert.match(waiting(drill.tree)[0], /^Drill: Power out since/);
    const failed = await show({ '/api/machine/power': down });
    assert.equal(waiting(failed.tree)[0], 'The UPS could not be loaded. Power');
    // Nothing is known to wait for approval then, so it goes to the part and not to the Approvals page
    const modes = await show({ '/api/machine/modes': down });
    assert.equal(waiting(modes.tree)[0], 'The machine modes could not be loaded. Mode');
  });

  test('a power outage and its Cancel are there while the charts still load', async () => {
    const answer = api({ '/api/machine/fans': noFans, '/api/machine/power': power({ on_battery: true, outage_started_at: at(1), due_at: at(-4) }) });
    const { tree } = await open('app/dashboard/machine/page.tsx', async url => (url.startsWith('/api/machine/history') ? new Promise(() => {}) : answer(url)));
    assert.match(waiting(tree)[0], /^Power out since/);
    assert.ok(has(tree, 'Cancel shutdown'));
    assert.match(words(one(tree, n => n.props.id === 'history')), /Loading\.\.\./);
    assert.doesNotMatch(words(tree), /could not be loaded/);
  });

  test('readings that come after a failed first load take its error away, before the charts are there', async () => {
    let asked = 0;
    const answer = api({ '/api/machine/now': down, '/api/machine/fans': noFans });
    const page = await open('app/dashboard/machine/page.tsx', async url => {
      if (url.startsWith('/api/machine/history')) return new Promise(() => {});
      return url === '/api/machine/now' && ++asked > 1 ? structuredClone(ANSWERS[url]) : answer(url);
    });
    assert.equal(alerts(page.tree).length, 1);
    await page.tick();
    assert.deepEqual(alerts(page.tree), []);
    assert.ok(headings(page.tree).includes('Now'));
  });

  test('a Refresh that fails while the first charts load leaves none of them loading for ever', async () => {
    let asked = 0;
    const answer = api({ '/api/machine/fans': noFans });
    const page = await open('app/dashboard/machine/page.tsx', async url => {
      if (url.startsWith('/api/machine/history')) return new Promise(() => {});
      if (url === '/api/machine/now' && ++asked > 1) throw down;
      return answer(url);
    });
    const history = () => words(one(page.tree, n => n.props.id === 'history'));
    assert.match(history(), /Loading\.\.\./);
    await page.press('Refresh');
    assert.match(history(), /This chart could not be loaded\./);
    assert.doesNotMatch(history(), /Loading\.\.\./);
  });

  test('Refresh after a first load that failed shows that it loads', async () => {
    for (const [name, path, loading] of [['machine', '/api/machine/now', 'Loading the newest readings...'], ['reuse', '/api/reuse', 'Loading the registry and the suggestions...']]) {
      let asked = 0;
      const answer = api({ [path]: down, '/api/machine/fans': noFans });
      const page = await open(`app/dashboard/${name}/page.tsx`, async url => (url === path && ++asked > 1 ? new Promise(() => {}) : answer(url)));
      assert.equal(alerts(page.tree).length, 1);
      await (name === 'reuse' ? pressFirst(page, 'Refresh') : page.press('Refresh'));
      assert.deepEqual(alerts(page.tree), []);
      assert.ok(words(page.tree).includes(loading));
    }
  });

  test('a long list keeps its older rows back, never an open alert', async () => {
    const event = id => ({ id, at: at(id), kind: 'on_mains', source: 'morpheus', on_battery: false, charge_pct: 100, runtime_min: null, detail: null, drill: false });
    const page = await show({
      '/api/machine/alerts': [...Array(30)].map((_, i) => alert(i, i >= 12)),
      '/api/machine/power': power({}, [...Array(8)].map((_, i) => event(i + 1))),
    });
    assert.equal(rows(page.tree, 'alerts').length, 12);
    assert.equal(rows(page.tree, 'power').length, 5);
    await page.press('Show all 30');
    assert.equal(rows(page.tree, 'alerts').length, 30);
    assert.equal(rows(page.tree, 'power').length, 5);
    await page.press('Show fewer');
    assert.equal(rows(page.tree, 'alerts').length, 12);
  });

  test('says why no mode can be switched to, once', async () => {
    const off = await show({});
    const why = 'Morpheus can\'t be reached, so no mode can be switched to now.';
    assert.equal(words(off.tree).split(why).length, 2);
    assert.ok(all(off.tree, n => n.type === 'button' && words(n) === 'Switch').every(b => b.props.disabled));
    const on = await show({ '/api/machine/modes': { ...ANSWERS['/api/machine/modes'], agent_reachable: true } });
    assert.ok(!words(on.tree).includes(why));
  });

  test('sleep timers that are all Never take one line', async () => {
    const timer = (plan, value) => ({ sensor: `power.plan.${plan}.sleep_ac_min`, value, unit: 'min', source: 'windows', taken_at: at(0) });
    const folded = async sensors => words((await show({ '/api/machine/now': nowWith({ sensors }) })).tree).includes('All set to Never');
    assert.equal(await folded([timer('balanced', 0), timer('power_saver', 0)]), true);
    assert.equal(await folded([timer('balanced', 0), timer('power_saver', 30)]), false);
  });

  test('a first load that failed says so, and shows no part that looks like no readings', async () => {
    const { tree } = await show({ '/api/machine/now': down });
    assert.deepEqual(alerts(tree), ['Could not load the machine readings.']);
    assert.ok(words(tree).includes('The page tries again every minute, or press Refresh.'));
    assert.deepEqual(headings(tree), []);
  });

  test('a row on a phone names each figure it shows', () => {
    // The columns' names are hidden there, so a cell with only a figure in it carries its own
    const source = readFileSync(new URL('../app/dashboard/machine/page.tsx', import.meta.url), 'utf8');
    for (const [cell] of source.matchAll(/<td[^>]*style=\{(?:num|\{ \.\.\.num)[^>]*>/g)) assert.match(cell, /data-label="/);
    assert.equal(source.match(/<table /g).length, source.match(/<table role="table" className="phone-rows"/g).length);
    // Its rows are blocks there, so each part says what it is to a screen reader
    for (const [part] of source.matchAll(/<(?:thead|tbody|tr|th|td)\b[^>]*/g)) assert.match(part, / role="/);
  });
});
