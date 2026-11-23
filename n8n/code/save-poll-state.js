// Commit the presses that reached this node: their Sheets writes are done (or none were
// needed), so they are added to `handled`, and the offset moves over the contiguous run of
// this tick's updates that are ours and committed. A press whose write failed never gets
// here, so the next tick polls it again; whether or not n8n saves static data of a failed
// run, no press is lost. This node can run once per branch (write, record, reply); each run
// commits only its own items. Items pass through to Answer button and Close card.
const HANDLED_RETENTION_S = 3600;
const state = $getWorkflowStaticData('global');
const now = Math.floor(Date.now() / 1000);
const handled = state.handled || {};
for (const { json } of $input.all()) handled[json.update_id] = now;
const { updates } = $('Pick n8n decisions').first().json.poll;
let offset = state.offset || 0;
for (const u of updates) {
  if (!u.ours || (u.decision && !handled[u.id])) break;
  offset = u.id + 1;
}
for (const id of Object.keys(handled)) {
  if (Number(id) < offset || now - handled[id] > HANDLED_RETENTION_S) delete handled[id];
}
state.offset = offset;
state.handled = handled;
return $input.all();
