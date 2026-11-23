// Non-consuming poll. The bot is shared with the code-first build, and Telegram confirms
// (deletes) every update below the offset a getUpdates call passes, for every poller. So the
// offset only advances over a contiguous run of updates this workflow owns (callback data
// `n8n:...`); the first code-first callback stops it, and that press stays queued for the
// code-first poller, which does the same for ours. An unconfirmed callback_query expires
// about 150 s after the press (per the Bot API server source), so a stuck offset clears.
//
// A press is committed (added to `handled`, offset moved past it) only by Save poll state,
// after its Sheets writes succeeded; until then it is polled again on the next tick. Updates
// that need no write (other chats, malformed data) are committed here at once. Ids lower than
// the saved offset (Telegram may renumber after a quiet week) are taken as they come.
const HANDLED_RETENTION_S = 3600; // far longer than any update can be sent again
const state = $getWorkflowStaticData('global');
const settings = $('Poll state').first().json;
const resp = $json;
// Telegram or the network is down. HTTP errors come back as a normal response (neverError)
// and network errors continue as regular output (onError), so the execution does not fail
// and, like every successful poller run, is not stored. Skip this tick; the next one retries
// from the same offset.
if (resp.ok !== true) return [];

const now = Math.floor(Date.now() / 1000);
const handled = state.handled || {};
const approvers = new Set(String(settings.approver_user_ids || '').split(',').map((s) => s.trim()).filter(Boolean));
const updates = [];
const decisions = [];
for (const u of resp.result || []) {
  const q = u.callback_query;
  const data = q ? String(q.data || '') : '';
  const ours = !q || data.startsWith('n8n:');
  const m = /^n8n:(approve|reject):([0-9a-f]{16})$/.exec(data);
  const chat = q ? String(q.message?.chat?.id ?? '') : '';
  const decision = Boolean(ours && q && m && chat === settings.chat_id && !handled[u.update_id]);
  updates.push({ id: u.update_id, ours, decision });
  if (!ours || handled[u.update_id]) continue;
  if (!decision) { handled[u.update_id] = now; continue; } // malformed or another chat
  const fromId = String(q.from?.id ?? '');
  decisions.push({
    json: {
      update_id: u.update_id,
      query_id: q.id,
      approve: m[1] === 'approve',
      approval_id: m[2],
      not_approver: approvers.size > 0 && !approvers.has(fromId),
      actor: `telegram:${q.from?.username || q.from?.id || 'unknown'}`,
      message_id: q.message?.message_id ?? null,
      message_text: String(q.message?.text || ''),
    },
  });
}
const poll = { updates };
if (!decisions.length) {
  // Nothing to write: commit the tick now.
  let offset = state.offset || 0;
  for (const u of updates) { if (!u.ours) break; offset = u.id + 1; }
  for (const id of Object.keys(handled)) {
    if (Number(id) < offset || now - handled[id] > HANDLED_RETENTION_S) delete handled[id];
  }
  state.offset = offset;
  state.handled = handled;
  return [];
}
state.handled = handled;
return decisions.map((d) => ({ json: { ...d.json, poll } }));
