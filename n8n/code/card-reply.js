// What to show the approver: a toast on the button and the outcome appended to the card,
// which also removes its buttons (editMessageText without reply_markup).
const d = $('Apply decision').item.json;
return {
  json: {
    query_id: d.query_id,
    message_id: d.message_id,
    toast: d.outcome.slice(0, 190),
    card_text: `${d.message_text}\n\n${d.outcome}`.slice(0, 4000),
  },
};
