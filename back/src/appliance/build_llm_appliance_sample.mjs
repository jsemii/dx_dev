import fs from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import crypto from 'node:crypto';
import path from 'node:path';
import { createRequire } from 'node:module';

const nodeModules = process.env.CODEX_ARTIFACT_MODULES;
if (!nodeModules) {
  throw new Error('Set CODEX_ARTIFACT_MODULES to the bundled node_modules path');
}
const runtimeRequire = createRequire(path.resolve(nodeModules, '..', 'artifact-loader.cjs'));
const { Workbook } = runtimeRequire('@oai/artifact-tool');

const zipPath = process.argv[2];
const outDir = process.argv[3];
if (!zipPath || !outDir) {
  throw new Error('Usage: node build_llm_appliance_sample.mjs TL.zip output_dir');
}

const HOME = 'demo_solo_house009';
const TARGET_DATE = '2023-10-07';
const HEADERS = [
  'home_id', 'appliance', 'action', 'event_time', 'episode_id',
  'phase', 'data_status', 'evidence', 'source_file', 'source_anchor',
  'scenario_note', 'volume_ml',
];
const METRIC_HEADERS = [
  'home_id', 'date', 'subject_type', 'subject', 'metric_code',
  'value', 'unit', 'baseline_value', 'delta_value', 'baseline_days',
  'data_status', 'evidence',
];
const fileNames = execFileSync('unzip', ['-Z1', zipPath], {
  encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
})
  .split('\n').filter(Boolean);
const needed = fileNames.filter((name) =>
  /^house_009\/ch(02|21)\/H009_ch(02|21)_\d{8}\.json$/.test(name));
const byDate = new Map();
for (const fileName of needed) {
  const obj = JSON.parse(execFileSync('unzip', ['-p', zipPath, fileName], { encoding: 'utf8' }));
  const day = obj.meta.date.replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3');
  if (!byDate.has(day)) byDate.set(day, {});
  byDate.get(day)[obj.meta.name] = {
    intervals: obj.labels.active_inactive,
    fileName: fileName.split('/').at(-1),
  };
}
const days = [...byDate.keys()].sort().slice(0, 15);
if (days.length !== 15 || days.at(-1) !== TARGET_DATE) {
  throw new Error('Unexpected 15-day sample window');
}
const rows = [];
function deterministicInt(key, min, max) {
  const hex = crypto.createHash('sha256').update(key).digest('hex').slice(0, 8);
  return min + (parseInt(hex, 16) % (max - min + 1));
}
function secondsOfDay(timestamp) {
  const hh = Number(timestamp.slice(11, 13));
  const mm = Number(timestamp.slice(14, 16));
  const ss = Number(timestamp.slice(17, 19));
  return hh * 3600 + mm * 60 + ss;
}
function localTime(day, seconds) {
  const [year, month, date] = day.split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, date, 0, 0, seconds))
    .toISOString().slice(0, 23).replace('T', ' ');
}
function addPair(day, device, start, end, number, options) {
  if (end <= start) throw new Error(`Nonpositive event duration: ${day} ${device}`);
  const episode = `${HOME}_${day.replaceAll('-', '')}_${device}_${number}`;
  const actions = device === '냉장고' ? ['문 열림', '문 닫힘']
    : device === 'TV' ? ['켜짐', '꺼짐'] : ['출수 시작', '출수 종료'];
  for (const [index, action] of actions.entries()) {
    rows.push({
      home_id: HOME, appliance: device, action,
      event_time: index === 0 ? start : end,
      episode_id: episode, phase: day === TARGET_DATE ? 'report_day' : 'baseline',
      data_status: options.dataStatus, evidence: options.evidence,
      source_file: options.sourceFile ?? '', source_anchor: options.sourceAnchor ?? '',
      scenario_note: options.scenarioNote ?? '',
      volume_ml: device === '정수기' && index === 1 ? options.volumeMl : '',
    });
  }
}

for (const day of days) {
  const record = byDate.get(day);
  if (!record?.TV || !record?.['일반 냉장고']) {
    throw new Error(`Missing TV or fridge labels on ${day}`);
  }
  // TV uses actual power-active label times; on/off is a proxy, not observed viewing.
  record.TV.intervals.forEach(([start, end], index) => {
    if (end <= start) return;
    addPair(day, 'TV', start, end, index + 1, {
      dataStatus: 'source_based_inference', evidence: 'AIHub_TV_power_active_proxy',
      sourceFile: record.TV.fileName,
    });
  });

  // Fridge power transitions supply only candidate clock anchors, never door truth.
  const fridge = record['일반 냉장고'];
  const anchors = fridge.intervals.flat().filter((stamp) => {
    const seconds = secondsOfDay(stamp);
    return seconds >= 6 * 3600 && seconds <= 22 * 3600;
  });
  const used = new Set();
  const slots = day === TARGET_DATE
    ? [8 * 3600, 12 * 3600 + 30 * 60, 18 * 3600 + 30 * 60, 21 * 3600]
    : [8 * 3600, 12 * 3600 + 30 * 60, 18 * 3600 + 30 * 60];
  slots.forEach((slot, index) => {
    let nearestIndex = -1;
    let nearestDistance = Infinity;
    anchors.forEach((stamp, anchorIndex) => {
      if (used.has(anchorIndex)) return;
      const distance = Math.abs(secondsOfDay(stamp) - slot);
      if (distance < nearestDistance) {
        nearestDistance = distance;
        nearestIndex = anchorIndex;
      }
    });
    const hasAnchor = nearestIndex >= 0 && nearestDistance <= 2 * 3600;
    // Do not invent an unanchored refrigerator event for the demo sample.
    if (!hasAnchor) return;
    used.add(nearestIndex);
    const minuteShift = deterministicInt(`${day}:door:${index}`, 40, 220);
    const startSeconds = secondsOfDay(anchors[nearestIndex]) + minuteShift;
    const isLongOpen = day === TARGET_DATE && index === 3;
    const duration = isLongOpen ? 360 : deterministicInt(`${day}:door:duration:${index}`, 12, 42);
    addPair(day, '냉장고', localTime(day, startSeconds), localTime(day, startSeconds + duration),
      index + 1, {
        dataStatus: 'synthetic_scenario',
        evidence: 'synthetic_door_power_time_anchor',
        sourceFile: fridge.fileName,
        sourceAnchor: anchors[nearestIndex],
        scenarioNote: isLongOpen ? 'six_minute_open_demo_not_observed' : '',
      });
  });

  const purifierSlots = day === TARGET_DATE
    ? [8 * 3600 + 40 * 60, 11 * 3600 + 10 * 60, 14 * 3600 + 50 * 60]
    : [8 * 3600 + 40 * 60, 13 * 3600 + 15 * 60, 19 * 3600 + 15 * 60];
  purifierSlots.forEach((slot, index) => {
    const startSeconds = slot + deterministicInt(`${day}:purifier:${index}`, -600, 600);
    const volumeMl = day === TARGET_DATE ? [400, 300, 500][index]
      : deterministicInt(`${day}:purifier:volume:${index}`, 3, 9) * 50;
    const duration = Math.round(volumeMl / 20)
      + deterministicInt(`${day}:purifier:duration:${index}`, 0, 3);
    addPair(day, '정수기', localTime(day, startSeconds), localTime(day, startSeconds + duration),
      index + 1, {
        dataStatus: 'synthetic_scenario', evidence: 'synthetic_purifier_draw_rule',
        scenarioNote: day === TARGET_DATE ? 'three_draws_total_1200ml_demo' : '',
        volumeMl,
      });
  });
}

rows.sort((a, b) => a.event_time.localeCompare(b.event_time)
  || a.appliance.localeCompare(b.appliance) || a.action.localeCompare(b.action));
const episodes = new Map();
for (const row of rows) {
  if (!episodes.has(row.episode_id)) episodes.set(row.episode_id, []);
  episodes.get(row.episode_id).push(row);
}
for (const [id, pair] of episodes) {
  pair.sort((a, b) => a.event_time.localeCompare(b.event_time));
  if (pair.length !== 2 || pair[0].event_time >= pair[1].event_time) {
    throw new Error(`Invalid event pair: ${id}`);
  }
  if (pair[0].appliance === '정수기'
      && (!Number.isInteger(pair[1].volume_ml) || pair[0].volume_ml !== '')) {
    throw new Error(`Purifier volume must be on the end row only: ${id}`);
  }
}

function round3(value) { return Math.round(value * 1000) / 1000; }
const metrics = [];
const priorValues = new Map();
const definitions = [
  ['냉장고', 'door_open_count', '회', 'synthetic_scenario', 'count_door_open_events'],
  ['TV', 'power_active_duration_hours', '시간', 'source_based_inference', 'sum_TV_power_active_intervals'],
  ['정수기', 'dispensed_volume_l', 'L', 'synthetic_scenario', 'sum_purifier_end_volume_ml'],
];
for (const day of days) {
  const dayPairs = [...episodes.values()].filter((pair) => pair[0].event_time.startsWith(day));
  const values = new Map([
    ['냉장고', dayPairs.filter((pair) => pair[0].appliance === '냉장고').length],
    ['TV', round3(dayPairs.filter((pair) => pair[0].appliance === 'TV')
      .reduce((sum, pair) => sum + (
        Date.parse(pair[1].event_time.replace(' ', 'T') + 'Z')
        - Date.parse(pair[0].event_time.replace(' ', 'T') + 'Z')
      ) / 3600000, 0))],
    ['정수기', round3(dayPairs.filter((pair) => pair[0].appliance === '정수기')
      .reduce((sum, pair) => sum + pair[1].volume_ml / 1000, 0))],
  ]);
  for (const [subject, metricCode, unit, dataStatus, evidence] of definitions) {
    const history = priorValues.get(metricCode) ?? [];
    const value = values.get(subject);
    const baseline = history.length
      ? round3(history.reduce((sum, prior) => sum + prior, 0) / history.length) : '';
    metrics.push({
      home_id: HOME, date: day, subject_type: 'appliance', subject,
      metric_code: metricCode, value, unit,
      baseline_value: baseline,
      delta_value: history.length ? round3(value - baseline) : '',
      baseline_days: history.length, data_status: dataStatus, evidence,
    });
    history.push(value);
    priorValues.set(metricCode, history);
  }
}

function csvCell(value) {
  const text = String(value ?? '');
  return /[",\n\r]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}
async function writeCsv(sheetName, headers, data, outputName) {
  const workbook = Workbook.create();
  const sheet = workbook.worksheets.add(sheetName);
  sheet.getRangeByIndexes(0, 0, data.length + 1, headers.length).values = [
    headers, ...data.map((row) => headers.map((key) => row[key])),
  ];
  sheet.getRange('A1:L1').format = {
    fill: '#243B53', font: { name: 'Arial', color: '#FFFFFF', bold: true },
  };
  const widths = sheetName === 'ApplianceEvents'
    ? [25, 14, 14, 25, 44, 16, 27]
    : [25, 16, 18, 16, 34, 12, 10];
  widths.forEach((width, index) => {
    sheet.getRangeByIndexes(0, index, data.length + 1, 1).format.columnWidth = width;
  });
  sheet.freezePanes.freezeRows(1);
  const inspect = await workbook.inspect({
    kind: 'table', range: `${sheetName}!A1:L5`, include: 'values',
    tableMaxRows: 5, tableMaxCols: 12, maxChars: 2500,
  });
  console.log(inspect.ndjson);
  const errors = await workbook.inspect({
    kind: 'match', searchTerm: '#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!',
    options: { useRegex: true, maxResults: 10 }, maxChars: 500,
  });
  console.log(errors.ndjson);
  const preview = await workbook.render({ sheetName, range: 'A1:G5', scale: 1, format: 'png' });
  if (process.env.CODEX_PREVIEW_DIR) {
    await fs.mkdir(process.env.CODEX_PREVIEW_DIR, { recursive: true });
    await fs.writeFile(
      path.join(process.env.CODEX_PREVIEW_DIR, `${sheetName}.png`),
      new Uint8Array(await preview.arrayBuffer()),
    );
  }
  const csv = sheet.getUsedRange().values
    .map((row) => row.map(csvCell).join(',')).join('\n') + '\n';
  await fs.writeFile(path.join(outDir, outputName), csv, 'utf8');
}
await fs.mkdir(outDir, { recursive: true });
await writeCsv('ApplianceEvents', HEADERS, rows, 'sample_fridge_tv_purifier_15days.csv');
await writeCsv('DailyMetrics', METRIC_HEADERS, metrics, 'sample_daily_metrics_15days.csv');
const counts = Object.fromEntries(['냉장고', 'TV', '정수기'].map((name) =>
  [name, rows.filter((row) => row.appliance === name).length]));
console.log(JSON.stringify({ days: days.length, baselineDays: 14, reportDate: TARGET_DATE,
  eventRows: rows.length, dailyMetricRows: metrics.length, byAppliance: counts,
  reportMetrics: metrics.filter((metric) => metric.date === TARGET_DATE), outDir }, null, 2));
