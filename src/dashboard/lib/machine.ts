// The Machine page's data and the pure helpers it uses (tested in tests/machine.test.mjs).
// The data is /api/machine (src/api/routers/machine.py: now, history, alerts, rules) and
// GET /api/gpu (src/api/routers/gpu.py, the GPU broker). Sensor names: src/machine/sensors.py.

export type MachineReading = {
  sensor: string;
  value: number;
  unit: string;
  source: string;
  taken_at: string;
};

export type MachineSource = {
  source: string; // nvidia, linux or windows
  last_seen: string | null;
  connected: boolean;
};

export type MachineAlert = {
  id: string;
  rule: string;
  sensor: string;
  severity: string;
  threshold: number;
  value: number;
  peak: number;
  started_at: string;
  ended_at: string | null;
  ended_why: 'clear' | 'stale' | null;
};

export type MachineNow = {
  sensors: MachineReading[];
  sources: MachineSource[];
  alerts: MachineAlert[]; // the open ones
  unused_fans?: string[]; // of the sensors: fan plugs that never turned, so nothing is on them
};

export type MachinePoint = { start: string; avg: number; min: number; max: number };

export type MachineSeries = { sensor: string; unit: string; points: MachinePoint[] };

export type MachineHistory = {
  hours: number;
  step_seconds: number;
  resolution: 'readings' | 'hourly';
  series: MachineSeries[];
};

export type MachineRule = {
  id: string;
  sensors: string; // * stands for one part of the name
  label: string; // {} is what * stood for
  over: number;
  clear: number;
  minutes: number;
  severity: string;
  unit: string;
};

export type GpuHold = { source: string; level: string; reason: string | null; until: string; set_by: string | null };
export type GpuJob = { name: string; model: string; kind: string; seconds: number; waiting_for?: string | null };
export type GpuStatus = {
  enabled: boolean;
  slots: number;
  hold: GpuHold | null;
  holds: GpuHold[];
  running: GpuJob[];
  waiting: GpuJob[];
  memory: { free_gb: number | null; total_gb: number | null; loaded: Record<string, number>; read_at: string } | null;
};

// GET /api/machine/modes (src/machine/modes.py) and POST /api/machine/mode
// steps: what a switch runs now. extras: the mode's fan and light steps, and whether Morpheus's
// settings list them (null while it isn't answering): each runs with the mode only once listed
export type ModeExtra = { action: string; value: string | number | null; set_up: boolean | null };
export type MachineMode = { name: string; label: string; about: string; steps: { action: string; value: string | number | null }[]; extras: ModeExtra[] };
export type ModeRequest = { mode: string; label: string; key: string; status: string; at: string | null };
export type MachineModes = { modes: MachineMode[]; agent_reachable: boolean; current: ModeRequest | null; waiting: ModeRequest | null };

// GET /api/machine/agent: whether APEX reaches Morpheus, and the values its settings allow
export type AgentStatus = {
  configured: boolean;
  reachable: boolean;
  version: string | null;
  actions: Record<string, string>;
  choices: Record<string, unknown> | null;
  error: string | null;
};

// The Fan Control configs and OpenRGB profiles Morpheus may switch to, by its own settings
export function fanLightChoices(agent: AgentStatus | null): { fans: string[]; lights: string[] } {
  const list = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []);
  if (!agent?.reachable || !agent.choices) return { fans: [], lights: [] };
  return { fans: list(agent.choices.fan_config), lights: list(agent.choices.rgb_profile) };
}

// The line under a mode about its fans and lights: which aren't set up on Windows yet, or ''
export function extrasNote(mode: MachineMode): string {
  const words = (e: ModeExtra) => `${e.action === 'fan_config' ? 'fans' : 'lights'} (${e.value})`;
  if (!mode.extras?.length) return '';
  const missing = mode.extras.filter(e => e.set_up === false);
  if (!missing.length) return '';
  return `Not set up on Windows yet, so left out: ${missing.map(words).join(', ')}.`;
}

// The line shown after asking Morpheus for one fan config or light profile
export function actionFiledNote(what: string, filed: ModeFiled): string {
  if (filed.status === 'approved') {
    if (filed.outcome === 'ok') return `Done: ${what} (${filed.key}).`;
    if (filed.outcome === 'failed') return `It failed: ${what} (${filed.key}). Austin sent you Morpheus's reason.`;
    return `${filed.key} approved: ${what} runs within a minute.`;
  }
  if (filed.level === 'L1') return `${filed.key} is only a suggestion (L1): single Morpheus actions dropped to L1 after a failure, so APEX won't do it. /promote machine.control in Austin lets it act again.`;
  return `Asked for ${what}: ${filed.key} waits for your OK on the Approvals page or with /approve ${filed.key} in Austin. It runs within a minute of the OK.`;
}
export type ModeFiled = { key: string; level: string; status: string; outcome: string | null };

// What a mode's step does, in a few words
export function stepLabel(step: MachineMode['steps'][number]): string {
  if (step.action === 'power_plan') return `${String(step.value).replace(/_/g, ' ')} power plan`;
  if (step.action === 'display_timeout') return step.value === 0 ? 'display never off' : `display off after ${step.value} min`;
  if (step.action === 'fan_config') return `fans: ${step.value}`;
  if (step.action === 'rgb_profile') return `lights: ${step.value}`;
  return step.action;
}

// What a waiting mode request waits for, by its status
export function waitingWords(status: string): string {
  if (status === 'pending') return 'waits for your OK';
  if (status === 'awaiting_confirm') return 'waits for your confirm code';
  return 'is being switched to';
}

// The line shown after asking for a mode, from the API's answer
export function modeFiledNote(label: string, filed: ModeFiled): string {
  if (filed.status === 'approved') {
    if (filed.outcome === 'ok') return `Switched to ${label} (${filed.key}).`;
    if (filed.outcome === 'failed') return `The switch to ${label} failed (${filed.key}).`;
    return `${filed.key} approved: ${label} runs within a minute.`;
  }
  // After a failure the type drops to L1, where APEX only suggests and never switches
  if (filed.level === 'L1') return `${filed.key} is only a suggestion (L1): mode switches dropped to L1 after a failure, so APEX won't switch to ${label}. /promote machine.mode in Austin lets it switch again.`;
  return `Asked for ${label}: ${filed.key} waits for your OK on the Approvals page or with /approve ${filed.key} in Austin. It runs within a minute of the OK.`;
}

// POST /api/machine/power: shut the PC down or restart it (machine.shutdown, machine.reboot: L3)
export const POWER_ACTIONS = [
  { action: 'shutdown', label: 'Shut down', what: 'shut the PC down', kind: 'machine.shutdown' },
  { action: 'reboot', label: 'Restart', what: 'restart the PC', kind: 'machine.reboot' },
] as const;
export type PowerAction = (typeof POWER_ACTIONS)[number];

// The line shown after asking for a shutdown or restart, from the API's answer
export function powerFiledNote(power: PowerAction, filed: ModeFiled): string {
  // After a failure the type drops to L1, where APEX only suggests. Only Hunter brings it back,
  // to L3 and never higher (approval_rules.BACK_FROM_L1)
  if (filed.level === 'L1') return `${filed.key} is only a suggestion (L1): ${power.kind} dropped to L1 after a failure, so APEX won't ${power.what}. Do it at the PC yourself, or bring it back to L3 with /promote ${power.kind} in Austin and ask again.`;
  return `Asked to ${power.what}: ${filed.key} waits for your OK and then your confirm code, on the Approvals page or with /approve ${filed.key} in Austin. APEX then sends it to Morpheus at a once-a-minute round, after any older approved request. If APEX hasn't sent it 5 minutes after the confirm, it drops it. Windows gives its notice before it goes.`;
}

// GET /api/machine/fans (src/machine/fan_check.py): how each Fan Control profile does, and the
// changes APEX suggests to its curves. The texts are the ones Austin sends
export type FanHeat = {
  part: string; label: string; target_c: number; limit_c: number;
  idle_c: number | null; idle_minutes: number; load_c: number | null; load_minutes: number; hot_minutes: number;
};
export type FanProfile = { name: string; label: string; verdict: string; summary: string; since: string | null; heat: FanHeat[] };
export type FanAdvice = {
  id: string; profile: string; label: string; state: string; state_words: string; at: string; closed_at: string | null;
  why: string[]; changes: string[]; after: string | null; checking: boolean;
};
export type FanOverview = {
  enabled: boolean; looked_at: string | null; problem: string | null;
  active: { profile: string | null; label: string | null; at: string } | null;
  profiles: FanProfile[]; advice: FanAdvice[];
};

// One part's temperatures in a profile: "CPU 71°C under load, 42°C idle (wanted 83°C or less)"
export function fanHeatLine(h: FanHeat): string {
  const load = h.load_c === null ? 'heavy load not seen yet' : `${fmtValue(h.load_c, '°C')} under load`;
  const idle = h.idle_c === null ? '' : `, ${fmtValue(h.idle_c, '°C')} idle`;
  return `${h.label}: ${load}${idle} (wanted ${h.target_c}°C or less)`;
}

// Whether that temperature is over what the profile should keep
export function fanHeatOver(h: FanHeat): boolean {
  return h.load_c !== null && h.load_c > h.target_c;
}

// How a change he made turned out, or that it is still being measured; '' for one he didn't make
export function fanResult(a: FanAdvice): string {
  if (a.after) return `${a.after}.`;
  return a.checking ? 'Checking: the result comes once the PC has been under load again.' : '';
}

export const FAN_VERDICT: Record<string, { label: string; color: string }> = {
  change: { label: 'Change to make', color: 'var(--warning)' },
  good: { label: 'Looks good', color: 'var(--success)' },
  watching: { label: 'Still watching', color: 'var(--text-muted)' },
  skipped: { label: 'Skipped', color: 'var(--text-muted)' },
  unsaved: { label: 'Not saved yet', color: 'var(--warning)' },
};

// ── What waits for Hunter: the lines at the top of the page, or null ──

export function modeNeeds(modes: MachineModes): string | null {
  const { waiting } = modes;
  // One he already approved is on its way, and waits for nothing from him
  if (!waiting || !['pending', 'awaiting_confirm'].includes(waiting.status)) return null;
  return `The switch to ${waiting.label} ${waitingWords(waiting.status)} (${waiting.key}).`;
}

export function fanNeeds(fans: FanOverview): string | null {
  const open = fans.enabled ? fans.advice.filter(a => a.state === 'open') : [];
  if (!open.length) return null;
  return `Fan curves to change: ${open.map(a => a.label).join(', ')}.`;
}

// A part's line for the top, when its last load failed too: what it said before may be over by now, and
// saying nothing would read as all is well
export function saidAtTop(line: string | null, error: string | null): string | null {
  if (!error) return line;
  return line ? `${line} This is what it said last: it could not be loaded again.` : error;
}

// The time spans the history charts offer. The API takes 1 hour to 180 days (store.HOURLY_DAYS)
export const RANGES: { hours: number; label: string }[] = [
  { hours: 1, label: '1 hour' },
  { hours: 6, label: '6 hours' },
  { hours: 24, label: '24 hours' },
  { hours: 24 * 7, label: '7 days' },
  { hours: 24 * 30, label: '30 days' },
  { hours: 24 * 180, label: '180 days' },
];

// The API takes at most this many sensors in one history request (MAX_SENSORS in machine.py)
export const MAX_HISTORY_SENSORS = 20;
// A chart draws at most this many lines, so each keeps a colour of its own
export const MAX_LINES = 4;

// The same sources as SOURCES in src/machine/sensors.py
export const SOURCE_LABELS: Record<string, { name: string; what: string }> = {
  nvidia: { name: 'GPU', what: 'nvidia-smi in WSL' },
  linux: { name: 'WSL', what: "WSL's CPU, memory and disks" },
  windows: { name: 'Morpheus', what: 'the Windows agent, with LibreHardwareMonitor: CPU, board, drive and fan sensors' },
};

// ── Sensor names ──────────────────────────────────────────────────

// A disk's path from its part of the sensor name: slug() in src/machine/sensors.py makes "/" root
// and "/mnt/f" mnt_f. Only a guess for a path that had other characters in it
function diskLabel(part: string): string {
  return part === 'root' ? '/' : `/${part.replace(/_/g, '/')}`;
}

function words(part: string): string {
  return part.replace(/_/g, ' ');
}

export type SensorGroup = 'gpu' | 'cpu' | 'memory' | 'disks' | 'temps' | 'fans' | 'ups' | 'sleep' | 'other';

export const GROUP_LABELS: Record<SensorGroup, string> = {
  gpu: 'GPU',
  cpu: 'CPU',
  memory: 'Memory',
  disks: 'Disks',
  temps: 'Temperatures',
  fans: 'Fans',
  ups: 'UPS',
  sleep: 'Sleep timers on wall power',
  other: 'Other readings',
};

export const GROUP_ORDER: SensorGroup[] = ['gpu', 'cpu', 'memory', 'disks', 'temps', 'fans', 'ups', 'sleep', 'other'];

// What a GPU's own readings are called (gpu0.<this>)
const GPU_PARTS: Record<string, string> = {
  util_pct: 'use',
  vram_used_pct: 'VRAM used',
  vram_used_mb: 'VRAM used',
  vram_total_mb: 'VRAM total',
  temp_c: 'temperature',
  hotspot_c: 'hot spot',
  fan_pct: 'fan',
  'fan.rpm': 'fan speed',
  power_w: 'power',
};

const NAMED: Record<string, { group: SensorGroup; label: string }> = {
  'cpu.util_pct': { group: 'cpu', label: 'WSL CPU use' },
  'host.cpu.util_pct': { group: 'cpu', label: 'PC CPU use' },
  'cpu.load_1m': { group: 'cpu', label: 'WSL load (1 min)' },
  'cpu.power_w': { group: 'cpu', label: 'CPU package power' },
  'cpu.temp_c': { group: 'temps', label: 'CPU package' },
  'board.temp_c': { group: 'temps', label: 'Motherboard' },
  'mem.used_pct': { group: 'memory', label: 'WSL memory used' },
  'mem.used_mb': { group: 'memory', label: 'WSL memory used' },
  'mem.total_mb': { group: 'memory', label: 'WSL memory total' },
  'swap.used_pct': { group: 'memory', label: 'WSL swap used' },
  'host.mem.used_pct': { group: 'memory', label: 'PC memory used' },
  // From the Windows agent: the UPS shows up in Windows as a battery
  'ups.on_battery': { group: 'ups', label: 'On battery (1 = yes)' },
  'ups.charge_pct': { group: 'ups', label: 'Battery charge' },
  'ups.runtime_min': { group: 'ups', label: 'Battery runtime (minutes)' },
};

// Which group a sensor belongs to on the page, and what it is called there
// Own keys only: a sensor may be named anything that fits the pattern, "constructor" included
const own = (table: object, key: string) => Object.prototype.hasOwnProperty.call(table, key);

export function describeSensor(sensor: string): { group: SensorGroup; label: string } {
  if (own(NAMED, sensor)) return NAMED[sensor];
  let m = sensor.match(/^gpu(\d+)\.(.+)$/);
  if (m) return { group: 'gpu', label: `GPU ${m[1]} ${own(GPU_PARTS, m[2]) ? GPU_PARTS[m[2]] : words(m[2])}` };
  m = sensor.match(/^disk\.(.+)\.(used_pct|free_gb)$/);
  if (m) return { group: 'disks', label: `${diskLabel(m[1])} ${m[2] === 'used_pct' ? 'used' : 'free'}` };
  m = sensor.match(/^fan\.(.+)\.rpm$/);
  if (m) return { group: 'fans', label: words(m[1]) };
  m = sensor.match(/^drive\.(.+)\.temp_c$/);
  if (m) return { group: 'temps', label: `Drive ${m[1].toUpperCase()}` };
  // The never-sleep guard: each power plan's timers on wall power (sleep_timers.py on Windows)
  m = sensor.match(/^power\.plan\.(.+)\.(sleep|hibernate)_ac_min$/);
  if (m) return { group: 'sleep', label: `${words(m[1])}: ${m[2] === 'sleep' ? 'sleep' : 'hibernate'} after` };
  if (sensor === 'fan_control.running') return { group: 'fans', label: 'Fan Control running (1 = yes)' };
  if (sensor === 'fan_control.speeds') return { group: 'fans', label: 'Fan Control gives its speeds (1 = yes)' };
  if (sensor === 'power.guard.unseen') return { group: 'sleep', label: "Timers the guard can't see" };
  return { group: 'other', label: sensor };
}

// Within a group: the figures a reader looks for first, then by name
const SENSOR_ORDER = [
  /^gpu\d+\.util_pct$/, /^gpu\d+\.vram_used_pct$/, /^gpu\d+\.vram_used_mb$/, /^gpu\d+\.vram_total_mb$/,
  /^gpu\d+\.temp_c$/, /^gpu\d+\.hotspot_c$/, /^gpu\d+\.power_w$/, /^gpu\d+\.fan/,
  /^host\.cpu\.util_pct$/, /^cpu\.util_pct$/, /^cpu\.load_1m$/, /^cpu\.power_w$/,
  /^cpu\.temp_c$/, /^board\.temp_c$/, /^drive\./,
  /^host\.mem\.used_pct$/, /^mem\.used_pct$/, /^mem\.used_mb$/, /^mem\.total_mb$/, /^swap\./,
  /^disk\.root\./, /^disk\./,
];

function rank(sensor: string): number {
  const i = SENSOR_ORDER.findIndex(re => re.test(sensor));
  return i === -1 ? SENSOR_ORDER.length : i;
}

export function compareSensors(a: string, b: string): number {
  return rank(a) - rank(b) || (a < b ? -1 : a > b ? 1 : 0);
}

// The readings the page shows: without the plugs on the motherboard that have no fan on them
export function shownReadings(now: MachineNow): MachineReading[] {
  const unused = new Set(now.unused_fans ?? []);
  return now.sensors.filter(r => !unused.has(r.sensor));
}

// The line under the readings that says which were left out, so a fan that never worked is still named
export function unusedNote(now: MachineNow): string {
  const names = (now.unused_fans ?? []).map(s => describeSensor(s).label);
  return names.length ? `Fan plugs left out, because nothing on them ever turned: ${names.join(', ')}.` : '';
}

// True when a reading shows inside its percentage's detail line (detailOf) rather than on its own:
// an amount in use or free, with its percentage there; a total only with the amount in use too,
// since the detail line shows the total only beside it
function shownAsDetail(sensor: string, names: Set<string>): boolean {
  let m = sensor.match(/^(gpu\d+\.vram_|mem\.)(used|total)_mb$/);
  if (m) return names.has(`${m[1]}used_pct`) && names.has(`${m[1]}used_mb`);
  m = sensor.match(/^(disk\..+)\.free_gb$/);
  return Boolean(m && names.has(`${m[1]}.used_pct`));
}

// A reading the standing watch works out (src/machine/fan_watch.py), 0 while all is well: it is
// there for its alert, and says nothing as a figure among the others
export function isWatch(sensor: string): boolean {
  return sensor.startsWith('watch.');
}

// The line under a percentage on the Now cards: "13.0 GB of 16.0 GB", "580 GB free"
export function detailOf(sensor: string, readings: MachineReading[]): string | null {
  const value = (name: string) => readings.find(r => r.sensor === name);
  // gpu0.vram_used_pct with gpu0.vram_used_mb, mem.used_pct with mem.used_mb
  let m = sensor.match(/^(gpu\d+\.vram_|mem\.)used_pct$/);
  if (m) {
    const used = value(`${m[1]}used_mb`);
    const total = value(`${m[1]}total_mb`);
    if (used && total) return `${fmtValue(used.value, 'MB')} of ${fmtValue(total.value, 'MB')}`;
    if (used) return `${fmtValue(used.value, 'MB')} in use`;
    return null;
  }
  m = sensor.match(/^(disk\..+)\.used_pct$/);
  if (m) {
    const free = value(`${m[1]}.free_gb`);
    return free ? `${fmtValue(free.value, 'GB')} free` : null;
  }
  return null;
}

// The readings of /api/machine/now in groups, in the page's order. Empty groups are left out, and
// so is a detail reading whose percentage is there (it shows under the percentage instead)
export function groupReadings(readings: MachineReading[]): { group: SensorGroup; readings: MachineReading[] }[] {
  const by = new Map<SensorGroup, MachineReading[]>();
  const names = new Set(readings.map(r => r.sensor));
  for (const r of readings) {
    if (isWatch(r.sensor) || shownAsDetail(r.sensor, names)) continue;
    const { group } = describeSensor(r.sensor);
    by.set(group, [...(by.get(group) ?? []), r]);
  }
  return GROUP_ORDER.filter(g => by.has(g)).map(g => ({
    group: g,
    readings: [...by.get(g)!].sort((a, b) => compareSensors(a.sensor, b.sensor)),
  }));
}

// True when a card of sleep timers has nothing to say but Never: there are timers, and every one is a
// fresh 0, the guard's own count of timers it can't see included
export function allNever(readings: MachineReading[], now: number = Date.now()): boolean {
  return readings.some(r => isSleepTimer(r.sensor)) && readings.every(r =>
    describeSensor(r.sensor).group === 'sleep' && r.value === 0 && !isStale(r.taken_at, now));
}

// ── Values ────────────────────────────────────────────────────────

// True for a sleep or hibernate timer, where 0 means the plan never does it
export function isSleepTimer(sensor: string): boolean {
  return /^power\.plan\..+\.(sleep|hibernate)_ac_min$/.test(sensor);
}

// A reading's value on the page: a sleep timer at 0 is "Never", and what the watch only marks as so
// or not is a yes or no. Anything else as fmtValue writes it
export function fmtReading(sensor: string, value: number | null | undefined, unit: string): string {
  if (value === 0 && isSleepTimer(sensor)) return 'Never';
  if (typeof value === 'number' && /^watch\..+\.(closed|wrong)$/.test(sensor)) return value ? 'yes' : 'no';
  return fmtValue(value, unit);
}

// An alert's limit, or a rule's: the watch's 0 stands for all is well, and is no limit to show
export function fmtLimit(sensor: string, limit: number, unit: string): string {
  return isWatch(sensor) ? '—' : fmtReading(sensor, limit, unit);
}

// A value as Austin's alerts write it (fmt in src/machine/alerts.py): 61.5°C, 97%, 980 rpm
export function fmtValue(value: number | null | undefined, unit: string): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  let number = Math.abs(value) >= 100 || value === Math.trunc(value) ? value.toFixed(0) : value.toFixed(1);
  if (Number(number) === 0) number = number.replace('-', '');
  if (unit === 'MB' && Math.abs(value) >= 1024) return `${(value / 1024).toFixed(1)} GB`;
  return unit === '%' || unit === '°C' || unit === '' ? `${number}${unit}` : `${number} ${unit}`;
}

// ── Alert rules ───────────────────────────────────────────────────

function rulePattern(rule: Pick<MachineRule, 'sensors'>): RegExp {
  const escaped = rule.sensors.replace(/[.+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`^${escaped.replace(/\*/g, '([a-z0-9_-]+)')}$`);
}

// The rule that watches a sensor, if one does (the same match as Rule.pattern in alerts.py)
export function ruleFor(sensor: string, rules: MachineRule[]): MachineRule | null {
  return rules.find(rule => rulePattern(rule).test(sensor)) ?? null;
}

// PART_WORDS in alerts.py
const RULE_PARTS: Record<string, string> = { cpu: 'CPU', gpu: 'GPU', gpu_fan: 'GPU fan', covert_sleep: 'covert' };

// A rule's name for one sensor: "GPU 0 temperature", "Disk mnt f" (Rule.name_of in alerts.py)
export function ruleName(rule: Pick<MachineRule, 'sensors' | 'label'>, sensor: string): string {
  const found = sensor.match(rulePattern(rule));
  const found1 = found && found.length > 1 ? found[1] : '';
  const part = own(RULE_PARTS, found1) ? RULE_PARTS[found1] : found1;
  return rule.label.includes('{}') ? rule.label.replace('{}', part.replace(/_/g, ' ')) : rule.label;
}

// A rule's name for all it watches: "GPU temperature", "Disk"
export function ruleTitle(rule: Pick<MachineRule, 'label'>): string {
  return rule.label.replace(/:?\s*\{\}/g, '').trim();
}

export type Level = 'over' | 'near' | 'ok';

// How a reading stands against its rule: over the limit, past the clear level, or fine
export function levelOf(value: number, rule: MachineRule | null): Level {
  if (!rule) return 'ok';
  if (value > rule.over) return 'over';
  if (value > rule.clear) return 'near';
  return 'ok';
}

export const LEVEL_STYLE: Record<Level, { color: string; icon: string; label: string }> = {
  over: { color: 'var(--danger)', icon: '▲', label: 'over its limit' },
  near: { color: 'var(--warning)', icon: '●', label: 'near its limit' },
  ok: { color: 'var(--success)', icon: '', label: '' },
};

// What an alert is called and how it stands: open, back under its limit, or gone quiet
export function alertTitle(alert: MachineAlert, rules: MachineRule[]): string {
  const rule = rules.find(r => r.id === alert.rule) ?? ruleFor(alert.sensor, rules);
  return rule ? ruleName(rule, alert.sensor) : describeSensor(alert.sensor).label;
}

export function alertState(alert: MachineAlert): string {
  if (!alert.ended_at) return 'open';
  return alert.ended_why === 'stale' ? 'ended: no readings' : 'ended: back under';
}

// The newest alerts with every open one, as it is now: one that has been open for long may be older than
// the newest 50, and the newest may be from an older load than the open ones
export function withOpen(newest: MachineAlert[], open: MachineAlert[]): MachineAlert[] {
  const there = new Set(newest.map(a => a.id));
  const now = new Map(open.map(a => [a.id, a]));
  return [...newest.map(a => now.get(a.id) ?? a), ...open.filter(a => !there.has(a.id))];
}

// How many of a sorted list show before Show all: never fewer than are open
export function firstShown(alerts: MachineAlert[], few: number): number {
  return Math.max(few, alerts.filter(a => !a.ended_at).length);
}

// Open alerts first, then newest first
export function sortAlerts(alerts: MachineAlert[]): MachineAlert[] {
  return [...alerts].sort((a, b) =>
    Number(a.ended_at !== null) - Number(b.ended_at !== null)
    || Date.parse(b.started_at) - Date.parse(a.started_at)
    || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

// How long something lasted: "12 minutes", "3.5 hours", "2.0 days" (duration in alerts.py, plus days)
export function lasted(startIso: string, endIso: string | null, now: number = Date.now()): string {
  const end = endIso ? Date.parse(endIso) : now;
  const minutes = Math.max(1, Math.round((end - Date.parse(startIso)) / 60_000));
  if (minutes < 90) return minutes === 1 ? '1 minute' : `${minutes} minutes`;
  if (minutes < 48 * 60) return `${(minutes / 60).toFixed(1)} hours`;
  return `${(minutes / 1440).toFixed(1)} days`;
}

// A reading older than this is marked with its age: readings come once a minute, and a source
// counts as connected with one in the last 5 minutes (CONNECTED_WITHIN in machine.py)
export const STALE_MINUTES = 5;

export function isStale(takenAt: string, now: number = Date.now()): boolean {
  return now - Date.parse(takenAt) > STALE_MINUTES * 60_000;
}

export function ago(iso: string | null, now: number = Date.now()): string {
  if (!iso) return 'never';
  const seconds = Math.max(0, Math.floor((now - Date.parse(iso)) / 1000));
  if (seconds < 60) return 'just now';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

// ── History charts ────────────────────────────────────────────────

export type ChartSpec = { id: string; title: string; unit: string; match: RegExp };

// The charts, in the page's order. A chart shows only once one of its sensors has a reading, so
// the fan and drive charts (and the CPU and board lines) appear when the Windows agent sends them
export const CHART_SPECS: ChartSpec[] = [
  { id: 'gpu', title: 'GPU use and VRAM', unit: '%', match: /^gpu\d+\.(util_pct|vram_used_pct)$/ },
  { id: 'temps', title: 'Temperatures', unit: '°C', match: /^(gpu\d+\.(temp_c|hotspot_c)|cpu\.temp_c|board\.temp_c)$/ },
  { id: 'cpu', title: 'CPU use', unit: '%', match: /^(host\.)?cpu\.util_pct$/ },
  { id: 'memory', title: 'Memory', unit: '%', match: /^((host\.)?mem|swap)\.used_pct$/ },
  { id: 'disks', title: 'Disks used', unit: '%', match: /^disk\..+\.used_pct$/ },
  { id: 'power', title: 'Power', unit: 'W', match: /^(gpu\d+|cpu)\.power_w$/ },
  { id: 'fans', title: 'Fans', unit: 'rpm', match: /^(fan\..+|gpu\d+\.fan)\.rpm$/ },
  { id: 'drives', title: 'Drive temperatures', unit: '°C', match: /^drive\..+\.temp_c$/ },
];

export type Chart = { id: string; title: string; unit: string; sensors: string[] };

// The charts to draw for the sensors there are now. A chart with more than MAX_LINES sensors is
// split into "Fans", "Fans (2)" and so on, so each line keeps its own colour
export function chartsFor(sensors: string[]): Chart[] {
  const charts: Chart[] = [];
  const names = Array.from(new Set(sensors)).sort(compareSensors);
  for (const spec of CHART_SPECS) {
    const mine = names.filter(s => spec.match.test(s));
    for (let i = 0; i < mine.length; i += MAX_LINES) {
      const part = i / MAX_LINES;
      charts.push({
        id: part ? `${spec.id}-${part + 1}` : spec.id,
        title: part ? `${spec.title} (${part + 1})` : spec.title,
        unit: spec.unit,
        sensors: mine.slice(i, i + MAX_LINES),
      });
    }
  }
  return charts;
}

// The query for GET /api/machine/history
export function historyQuery(sensors: string[], hours: number): string {
  const q = new URLSearchParams();
  for (const s of sensors.slice(0, MAX_HISTORY_SENSORS)) q.append('sensor', s);
  q.set('hours', String(hours));
  return `?${q.toString()}`;
}

// The line colours, in a fixed order: dark-mode slots of the dataviz palette, checked for
// colour blindness on the page's surface. A sensor keeps its slot by its place in the chart
export const LINE_COLORS = ['#338ced', '#e76624', '#00a888', '#d28e05'];

// Points with no gap longer than about two steps between them; a gap (the PC asleep, APEX down)
// breaks the line rather than drawing across it
export function runsOf(points: MachinePoint[], stepSeconds: number): MachinePoint[][] {
  const runs: MachinePoint[][] = [];
  let run: MachinePoint[] = [];
  let last = -Infinity;
  for (const p of points) {
    const t = Date.parse(p.start);
    if (run.length && t - last > 2.5 * stepSeconds * 1000) {
      runs.push(run);
      run = [];
    }
    run.push(p);
    last = t;
  }
  if (run.length) runs.push(run);
  return runs;
}

// A round number at or above n, so an axis ends on one without much empty space above
const NICE_STEPS = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];
export function niceCeil(n: number): number {
  if (!(n > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(n));
  for (const step of NICE_STEPS) if (step * power >= n - 1e-9) return Number((step * power).toPrecision(6));
  return 10 * power;
}

// The y range of a chart: 0 to 100 for percentages, else from 0 (or the lowest value, when it is
// below 0) up to a round number above the highest value and any limit drawn on the chart
export function yDomain(series: MachineSeries[], unit: string, limits: number[] = []): [number, number] {
  if (unit === '%') return [0, 100];
  let low = 0;
  let high = 0;
  for (const s of series) for (const p of s.points) {
    low = Math.min(low, p.min);
    high = Math.max(high, p.max);
  }
  for (const l of limits) high = Math.max(high, l);
  if (unit === 'rpm' && high === 0) return [low, 1000]; // fans that all stand still: no quarters of a turn
  if (low < 0) low = -niceCeil(-low);
  return [low, niceCeil(high * 1.05)];
}

// What a hover over a chart shows: the bucket nearest the moment among all lines, and each line's
// point in that very bucket (a line with none there, in a gap, is left out), so the marks and the
// tooltip's time always agree. within: how far from the moment a bucket may be, in ms
export function hoverPoints<T extends { points: MachinePoint[] }>(series: T[], t: number, within: number):
  { start: number; hits: { index: number; point: MachinePoint }[] } | null {
  let best: number | null = null;
  for (const s of series) {
    const p = nearestPoint(s.points, t);
    if (!p) continue;
    const start = Date.parse(p.start);
    if (Math.abs(start - t) <= within && (best === null || Math.abs(start - t) < Math.abs(best - t))) best = start;
  }
  if (best === null) return null;
  const hits: { index: number; point: MachinePoint }[] = [];
  series.forEach((s, index) => {
    const point = s.points.find(p => Date.parse(p.start) === best);
    if (point) hits.push({ index, point });
  });
  return { start: best, hits };
}

// When a GPU hold ends: a time today, else with its day ("Tue 1:30 AM")
export function untilLabel(iso: string, now: number = Date.now(), timeZone?: string): string {
  const day = (ms: number) => new Date(ms).toLocaleDateString('en-US', { timeZone });
  const end = Date.parse(iso);
  const options: Intl.DateTimeFormatOptions = { hour: 'numeric', minute: '2-digit', timeZone };
  if (day(end) !== day(now)) options.weekday = 'short';
  return new Date(end).toLocaleString('en-US', options);
}

// The values marked on a chart's y axis: round steps (about four) from the bottom to the top of
// the range, so every label is the exact value of its grid line
export function axisTicks(low: number, high: number): { values: number[]; step: number } {
  if (!(high > low)) return { values: [low], step: 1 };
  const step = niceCeil((high - low) / 4);
  const values: number[] = [];
  for (let v = Math.ceil(low / step - 1e-9) * step; v <= high + step * 1e-9; v += step) {
    values.push(Number(v.toPrecision(12)));
  }
  return { values, step };
}

// The room the y axis needs for its labels, in the chart's own units: the page draws them 10 high in
// a font whose letters are all 0.6 as wide, with 6 between them and the chart
export function axisRoom(labels: string[], least: number): number {
  return Math.max(least, Math.ceil(Math.max(0, ...labels.map(l => l.length)) * 6.02) + 6 + 2);
}

// An axis label: as many decimals as the step has (2.5 → 1, 0.25 → 2, 20 → 0)
export function fmtTick(value: number, step: number, unit: string): string {
  const decimals = Math.min(6, (String(Number(step.toPrecision(6))).split('.')[1] ?? '').length);
  let number = value.toFixed(decimals);
  if (Number(number) === 0) number = number.replace('-', '');
  return unit === '%' || unit === '°C' || unit === '' ? `${number}${unit}` : `${number} ${unit}`;
}

// The point nearest a moment, in points sorted by start (null when there are none)
export function nearestPoint(points: MachinePoint[], t: number): MachinePoint | null {
  if (!points.length) return null;
  let lo = 0;
  let hi = points.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (Date.parse(points[mid].start) <= t) lo = mid;
    else hi = mid;
  }
  return Math.abs(Date.parse(points[lo].start) - t) <= Math.abs(Date.parse(points[hi].start) - t) ? points[lo] : points[hi];
}

// The limits worth a dashed line on a chart: each rule that watches one of its sensors, once
export function chartLimits(sensors: string[], rules: MachineRule[]): { over: number; label: string }[] {
  const seen = new Set<number>();
  const out: { over: number; label: string }[] = [];
  for (const s of sensors) {
    const rule = ruleFor(s, rules);
    if (rule && !seen.has(rule.over)) {
      seen.add(rule.over);
      out.push({ over: rule.over, label: `alert over ${fmtValue(rule.over, rule.unit)}` });
    }
  }
  return out;
}

// The lowest, average and highest of a series over the whole range, for its summary row
export function summarize(points: MachinePoint[]): { min: number; avg: number; max: number } | null {
  if (!points.length) return null;
  return {
    min: Math.min(...points.map(p => p.min)),
    avg: points.reduce((sum, p) => sum + p.avg, 0) / points.length,
    max: Math.max(...points.map(p => p.max)),
  };
}

// How many steps the time axis of a chart this wide has room for
export function timeSteps(width: number): number {
  return width < 360 ? 2 : width < 480 ? 3 : 4;
}

// Times along a chart's x axis: count + 1 evenly spaced moments from start to end
export function timeTicks(startMs: number, endMs: number, count = 4): number[] {
  if (!(endMs > startMs) || count < 1) return [startMs];
  return Array.from({ length: count + 1 }, (_, i) => startMs + ((endMs - startMs) * i) / count);
}

// How a moment reads on a chart of this many hours: a time of day within a day, else a date
export function timeLabel(ms: number, hours: number, timeZone?: string): string {
  const d = new Date(ms);
  if (hours <= 24) return d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', timeZone });
  if (hours <= 24 * 7) return d.toLocaleString('en-US', { weekday: 'short', hour: 'numeric', timeZone });
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone });
}

// ── The UPS watch and its power event log (GET /api/machine/power) ──

export type PowerEvent = {
  id: number; at: string; kind: string; source: string; on_battery: boolean | null;
  charge_pct: number | null; runtime_min: number | null; detail: string | null; drill: boolean;
};
export type PowerNow = {
  source: string | null; signal: boolean; on_battery: boolean | null; charge_pct: number | null;
  runtime_min: number | null; low_battery: boolean; read_at: string | null;
  outage_started_at: string | null; due_at: string | null; cancelled_by: string | null;
  cancelled_at: string | null; stage: string | null; stage_at: string | null;
  request_key: string | null; drill: boolean;
};
export type PowerStatus = {
  settings: { source: string; shutdown: boolean; cancel_minutes: number; critical_charge_pct: number; critical_runtime_min: number; stop_projects: string[] };
  now: PowerNow;
  events: PowerEvent[];
  stopped_containers: string[];
};

// Each entry of the log in a few words, by its kind (EVENT_KINDS in src/machine/power_rules.py)
export const POWER_EVENT_WORDS: Record<string, string> = {
  signal_found: 'UPS read',
  signal_lost: 'UPS signal lost',
  on_battery: 'Power lost',
  battery_low: 'Battery low',
  on_mains: 'Power back',
  shutdown_scheduled: 'Shutdown scheduled',
  shutdown_cancelled: 'Shutdown cancelled',
  shutdown_filed: 'Shutdown filed',
  shutdown_started: 'Shutdown started',
  step_ok: 'Step done',
  step_failed: 'Step failed',
  shutdown_done: 'Windows shutting down',
  shutdown_failed: 'Shutdown failed',
  containers_started: 'Containers started',
};

export function powerEventWords(kind: string): string {
  return POWER_EVENT_WORDS[kind] ?? kind;
}

// The kinds worth a warning color in the log
export function powerEventTone(kind: string): 'danger' | 'warning' | 'ok' | 'muted' {
  if (['on_battery', 'battery_low', 'step_failed', 'shutdown_failed', 'signal_lost'].includes(kind)) return 'danger';
  if (['shutdown_scheduled', 'shutdown_filed', 'shutdown_started', 'shutdown_done'].includes(kind)) return 'warning';
  if (['on_mains', 'signal_found', 'containers_started', 'step_ok'].includes(kind)) return 'ok';
  return 'muted';
}

// The UPS's state in one line
export function upsLine(status: PowerStatus): string {
  const { settings, now } = status;
  if (settings.source === 'off') return "The UPS isn't watched (UPS_SOURCE=off).";
  if (!now.signal) return `APEX can't read the UPS now (${settings.source}).`;
  const parts = [now.on_battery ? 'On battery' : now.on_battery === false ? 'On mains power' : 'Power source unknown'];
  if (now.charge_pct !== null) parts.push(`${Math.round(now.charge_pct)}% charged`);
  if (now.runtime_min !== null) parts.push(`about ${Math.round(now.runtime_min)} minutes of runtime`);
  if (now.low_battery) parts.push('battery low');
  return `${parts.join(', ')} (${settings.source}).`;
}

// Where the outage and the safe shutdown stand, or null when there is no outage
export function outageLine(now: PowerNow, at: number = Date.now(), timeZone?: string): string | null {
  if (!now.outage_started_at) return null;
  const since = `Power out since ${untilLabel(now.outage_started_at, at, timeZone)}.`;
  if (now.stage === 'running') return `${since} The safe shutdown is running.`;
  if (now.stage === 'done') return `${since} Windows was asked to shut down.`;
  if (now.stage === 'failed') return `${since} The safe shutdown didn't finish: APEX is likely paused.`;
  if (now.stage === 'filed') return `${since} The safe shutdown is filed${now.request_key ? ` (${now.request_key})` : ''}.`;
  if (now.cancelled_at || now.stage === 'cancelled') return `${since} The safe shutdown is off for this outage, unless the battery gets low.`;
  if (now.due_at) return `${since} APEX shuts down safely at ${untilLabel(now.due_at, at, timeZone)}.`;
  return `${since} Automatic shutdown is off, so APEX only logs it.`;
}

// Whether Hunter can still cancel: a countdown, or a request waiting, not cancelled already
export function canCancel(now: PowerNow): boolean {
  return Boolean(now.outage_started_at && now.due_at && !now.cancelled_at
    && (now.stage === null || now.stage === 'filed'));
}
