const formatter = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' });

function format(value) {
  const day = new Date(`${value}T00:00:00Z`);
  return Number.isNaN(day.getTime()) ? value : formatter.format(day);
}

export function dateRangeLabel(start, end, month, compact = false) {
  let range = '';
  if (start && end) {
    const first = compact ? start : format(start);
    range = start === end ? first : `${first} – ${compact ? end : format(end)}`;
  } else if (start) range = `From ${format(start)}`;
  else if (end) range = `Until ${format(end)}`;
  return [month, range].filter(Boolean).join(' · ');
}
