// A turn may depend on just one clause of a multi-topic QQ reply.
export function contextCandidates(question) {
  const previous = question.上一轮已送达的问答及记忆入口 || {};
  const rows = (question.对话 || []).map(row => ({ ...row }));
  const exchange = [
    { who: "user", text: previous.question },
    ...(previous.reply || []).map(text => ({ who: "bot", text })),
  ];
  // Match backwards so repeated identical messages keep their distinct positions.
  let cursor = rows.length;
  for (const item of exchange.reverse()) {
    if (!item.text) continue;
    const index = rows.slice(0, cursor).findLastIndex(row =>
      row.who === item.who && (row.text === item.text || (row.text.length === 500 && item.text.startsWith(row.text))));
    if (index >= 0) {
      rows[index] = { ...rows[index], text: item.text, previous: true };
      cursor = index;
    } else {
      rows.splice(cursor, 0, { ...item, previous: true });
    }
  }
  return rows.map((row, i) => ({ ...row, id: "H" + (i + 1) }));
}

export function scopeQuestion(input, candidates, selection) {
  const { 对话, 上一轮已送达的问答及记忆入口: previous, 可选对象印象: impressions = [], ...question } = input;
  const selected = new Map();
  for (const { id, excerpt } of selection.history) {
    const row = candidates.find(item => item.id === id);
    if (!row || !excerpt?.trim() || !row.text.includes(excerpt) || selected.has(id))
      throw new Error("InvalidHistoryExcerpt");
    selected.set(id, excerpt);
  }
  const dialogue = candidates.filter(row => selected.has(row.id)).map(row => ({
    who: row.who, ...(row.at ? { at: row.at } : {}), text: selected.get(row.id),
  }));
  const labels = [...new Set(selection.impressions)].map(index => {
    if (!Number.isInteger(index) || index < 0 || index >= impressions.length)
      throw new Error("InvalidImpression");
    return impressions[index];
  });
  const inherited = previous?.references || [];
  const inheritedRefs = new Set(inherited.map(row => row.原文位置));
  const explicit = new Set(question.来信引用位置 || []);
  delete question.来信引用位置;
  question.当轮已签发原文位置 = (question.当轮已签发原文位置 || []).filter(row =>
    !inheritedRefs.has(row.位置) || explicit.has(row.位置));
  const useSources = selection.previous_sources && candidates.some(row => row.previous && selected.has(row.id));
  if (useSources && inherited.length) question.所选前文可复查的出处 = inherited;
  if (dialogue.length) question.本句用到的前文 = dialogue;
  if (labels.length) question.适用的相处印象 = labels;
  return { question, dialogue, labels, useSources };
}
