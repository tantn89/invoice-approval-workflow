// Non-consuming poll. The bot is shared with the code-first build, and Telegram confirms
// (deletes) every update below the offset a getUpdates call passes, for every poller. So the
// offset only advances over a contiguous run of updates this workflow owns (callback data
// `n8n:...`); the first code-first callback stops it, and that press stays queued for the
// code-first poller, which does the same for ours. n8n presses behind it are remembered by
// update_id in static data so they are applied once. Telegram drops an unconfirmed
// callback_query about 150 s after the press, so a stuck offset clears itself.
const HANDLED_RETENTION_S = 3600; // far longer than any update can be sent again
const state = $getWorkflowStaticData('global');
const settings = $('Poll state').first().json;
const resp = $json;
// Telegram or the network is down (the request node never errors, so the token-bearing URL
// cannot land in an error record): skip this tick; the next one retries from the same offset.
if (resp.ok !== true) return [];

const now = Math.floor(Date.now() / 1000);
const handled = state.handled || {};
let offset = state.offset || 0;
let contiguous = true;
const decisions = [];
for (const u of resp.result || []) {
  const q = u.callback_query;
  const data = q ? String(q.data || '') : '';
  const ours = !q || data.startsWith('n8n:');
  if (!ours) { contiguous = false; continue; }
  if (contiguous) offset = u.update_id + 1;
  if (!q || handled[u.update_id]) continue;
  handled[u.update_id] = now;
  const m = /^n8n:(approve|reject):([0-9a-f]{16})$/.exec(data);
  const chat = String(q.message?.chat?.id ?? '');
  if (!m || chat !== settings.chat_id) continue; // malformed or another chat: ignore quietly
  decisions.push({
    json: {
      update_id: u.update_id,
      query_id: q.id,
      approve: m[1] === 'approve',
      approval_id: m[2],
      actor: `telegram:${q.from?.username || q.from?.id || 'unknown'}`,
      message_id: q.message?.message_id ?? null,
      message_text: String(q.message?.text || ''),
    },
  });
}
for (const id of Object.keys(handled)) {
  if (Number(id) < offset || now - handled[id] > HANDLED_RETENTION_S) delete handled[id];
}
state.offset = offset;
state.handled = handled;
return decisions;
