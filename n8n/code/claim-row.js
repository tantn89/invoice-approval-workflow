// One append-only row in the n8n_claims tab. Google Sheets has no unique constraint, but it
// does order appended rows: after appending, every competing execution reads the tab back
// and the first fresh row for a claim key wins (see the Confirm nodes).
return {
  json: {
    claim_key: String($json.claim_key),
    execution_id: String($execution.id),
    claimed_at: new Date().toISOString(),
  },
};
