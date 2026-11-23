// Keep only the deliveries this execution won. Rows in n8n_claims are in append order, so
// the first row for a claim key that is younger than CLAIM_TTL_S is the winner; an older one
// belongs to an execution that died, and is skipped. Two concurrent deliveries of the same
// message (a provider retry, two n8n workers) both append a claim, both read the tab back,
// and both see the same first row: exactly one proceeds. The loser answers `duplicate`.
const CLAIM_TTL_S = 60;
const me = String($execution.id);
const now = Date.now();
const firstFresh = new Map();
for (const { json: c } of $('Read claims').all()) {
  const key = String(c.claim_key || '');
  if (!key || firstFresh.has(key)) continue;
  if (now - Date.parse(String(c.claimed_at || '')) <= CLAIM_TTL_S * 1000) {
    firstFresh.set(key, String(c.execution_id));
  }
}
const candidates = $('Check delivery').all().filter((i) => i.json.claim_key);
const won = candidates.filter((i) => firstFresh.get(i.json.claim_key) === me);
const wonKeys = new Set(won.map((i) => i.json.idempotency_key));
const ack = {
  deliveries: candidates[0].json.ack.deliveries.map((d) => ({
    ...d, duplicate: d.duplicate || !wonKeys.has(d.idempotency_key),
  })),
};
if (!won.length) return [{ json: { claimed: false, ack } }];
return won.map((i) => ({ json: { ...i.json, claimed: true, ack }, binary: i.binary }));
