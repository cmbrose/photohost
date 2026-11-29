export const MODES = [
  { id: 'person_years', label: 'Person over time' },
  { id: 'on_this_day', label: 'This day' },
  { id: 'year_recap', label: 'Year recap' },
  { id: 'family', label: 'Our family' },
];
export const MAX_FAMILY = 8;
export const SPEEDS = [3, 5, 8];

const day = new Intl.DateTimeFormat('en-US', { dateStyle: 'long', timeZone: 'UTC' });

export function localDate(now = new Date()) {
  const pad = value => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

export function captionDate(sortAt) {
  const value = new Date(`${String(sortAt || '').slice(0, 10)}T00:00:00Z`);
  return Number.isNaN(value.getTime()) ? '' : day.format(value);
}

export function placeName(photo) {
  return [photo.city, photo.region || photo.country].filter(Boolean).join(', ');
}

export function caption(photo) {
  return [captionDate(photo.sort_at), placeName(photo)].filter(Boolean).join(' · ');
}

// Slides are every group's photos in order; each group remembers where its photos start.
export function layout(groups) {
  let start = 0;
  const placed = groups.map(group => {
    const next = { ...group, start };
    start += group.items.length;
    return next;
  });
  return { groups: placed, slides: placed.flatMap(group => group.items.map(photo => ({ ...photo, group: group.label }))) };
}

export function step(index, delta, count) {
  return count ? (index + delta + count) % count : 0;
}

export function memoryQuery({ mode, personId, familyIds, match, windowDays, year, today }) {
  // Every mode sends the viewer's date: it bounds each selection at the end of the viewer's year.
  const params = new URLSearchParams({ mode, date: today });
  if (mode === 'person_years') {
    if (personId == null) return null;
    params.set('person_id', personId);
  } else if (mode === 'family') {
    if (!familyIds.length) return null;
    for (const id of familyIds) params.append('person_ids', id);
    params.set('match', match);
  } else if (mode === 'on_this_day') {
    params.set('window_days', windowDays);
  } else if (year != null) params.set('year', year);
  return params.toString();
}

export function emptyHelp(result) {
  if (result.mode === 'on_this_day') return 'No photos from earlier years fall on or near this date. Try a wider window.';
  if (result.mode === 'year_recap') return 'No dated photos from this year. Photos without a date taken are not included.';
  if (result.mode === 'family') return 'No photos match. Try "Anyone selected" or fewer people.';
  return 'No dated photos of this person yet. Photos without a date taken are not included.';
}
