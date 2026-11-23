// One-at-a-time guard for overlapping poll runs. The schedule does not wait for a slow run,
// so two runs can see the same press while the delivery is still awaiting_approval. Each run
// appended a claim row per decision; rows are in append order, and the first row for a claim
// key younger than CLAIM_TTL_S wins (an older one is from a run that died). The losing run
// leaves the press uncommitted and unanswered (action `defer`): the next tick finds it
// decided, or, if the winner died, takes it over once that claim is stale.
const CLAIM_TTL_S = 60;
const me = String($execution.id);
const now = Date.now();
const firstFresh = new Map();
for (const { json: c } of $('Read decision claims').all()) {
  const key = String(c.claim_key || '');
  if (!key || firstFresh.has(key)) continue;
  if (now - Date.parse(String(c.claimed_at || '')) <= CLAIM_TTL_S * 1000) {
    firstFresh.set(key, String(c.execution_id));
  }
}
return $('Apply decision').all().map(({ json: d }) => {
  if (d.action === 'reply' || firstFresh.get(d.claim_key) === me) return { json: d };
  return { json: { ...d, action: 'defer' } };
});
