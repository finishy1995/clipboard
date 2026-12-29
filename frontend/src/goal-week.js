import { targetDay } from './goal-time.js';

function contains(week, target) {
  if (target.precision === 'month') {
    return [week.weekStart, week.weekEnd].some(day => day.startsWith(target.value));
  }
  const day = targetDay(target);
  return day >= week.weekStart && day <= week.weekEnd;
}

// Mirror DocumentService._target_documents, including minute-level calendar events.
const ORDER = { month: 0, week: 1, day: 2, hour: 3, minute: 3 };
const compare = (a, b) => a === b ? 0 : a < b ? -1 : 1;
function compareGoals(a, b) {
  return ORDER[a.targetTime.precision] - ORDER[b.targetTime.precision] ||
    compare(a.targetTime.value, b.targetTime.value) ||
    compare(b.capturedAt, a.capturedAt) || compare(b.versionId, a.versionId);
}

export function updateWeek(week, change) {
  const items = week.documents;
  const index = items.findIndex(doc => doc.id === change.id);
  const old = items[index];
  if (old && old.version > change.version) return week;
  if (old && !change.targetTime) {
    // A diary and its plan can be on the same page. Both refer to one version.
    const documents = change.version > old.version
      ? items.filter(doc => doc.id !== change.id)
      : items.map(doc => doc.id === change.id ? { ...doc, pinned: change.pinned, pinnedAt: change.pinnedAt } : doc);
    return { ...week, documents };
  }
  if (change.targetTime && contains(week, change.targetTime)) {
    const documents = items.slice();
    if (old) documents.splice(index, 1);
    const next = documents.findIndex(doc => compareGoals(change, doc) < 0);
    documents.splice(next < 0 ? documents.length : next, 0, change);
    return { ...week, documents };
  }
  if (!old) return week;
  const documents = items.slice();
  documents.splice(index, 1);
  return { ...week, documents };
}
