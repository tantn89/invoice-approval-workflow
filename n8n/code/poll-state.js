// getUpdates request from the offset kept in workflow static data. timeout=0 (short poll):
// the schedule is the loop, and a short call keeps the window for a 409 conflict with the
// code-first long-poller tiny if both ever run at once.
const state = $getWorkflowStaticData('global');
const request = { timeout: 0, limit: 100, allowed_updates: ['callback_query'] };
if (state.offset) request.offset = state.offset;
return [{
  json: {
    request,
    chat_id: String($json.chat_id || ''),
    approver_user_ids: String($json.approver_user_ids || ''),
  },
}];
