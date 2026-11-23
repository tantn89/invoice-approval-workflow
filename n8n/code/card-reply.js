// What to show the approver: a toast on the button and the outcome appended to the card,
// which also removes its buttons (editMessageText without reply_markup). A refused press
// (not an approver) only gets the toast; its card stays open for a real approver.
const d = $('Confirm decision').item.json;
return {
  json: {
    update_id: d.update_id,
    query_id: d.query_id,
    message_id: d.not_approver ? null : d.message_id,
    toast: d.outcome.slice(0, 190),
    card_text: `${d.message_text}\n\n${d.outcome}`.slice(0, 4000),
  },
};
