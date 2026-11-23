// Run one n8n Code node source outside n8n with fake globals. Reads a JSON case on stdin:
// { file, input: [json...], nodes: { "Node name": [json...] }, staticData, today, env,
//   executionId } and prints { result, staticData } or { error }.
const fs = require('fs');

const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(spec.file, 'utf8');
const state = spec.staticData || {};
const wrap = (items) => items.map((json) => ({ json }));
const $ = (name) => {
  if (!(name in (spec.nodes || {}))) throw new Error(`test case has no node "${name}"`);
  const items = wrap(spec.nodes[name]);
  return { all: () => items, first: () => items[0], item: items[0] };
};
const inputItems = wrap(spec.input || []);
const $input = { all: () => inputItems, first: () => inputItems[0], item: inputItems[0] };
const $now = { setZone: () => ({ toISODate: () => spec.today }) };
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const fn = new AsyncFunction('$', '$input', '$json', '$now', '$getWorkflowStaticData',
  '$execution', '$env', 'require', code);
fn($, $input, inputItems[0] && inputItems[0].json, $now, () => state,
  { id: String(spec.executionId || '42') }, spec.env || {}, require)
  .then((result) => console.log(JSON.stringify({ result, staticData: state })))
  .catch((err) => console.log(JSON.stringify({ error: String(err.message || err) })));
