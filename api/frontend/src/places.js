export function regionName(region) { return region || 'Unknown state or region'; }
export function cityName(city) { return city || 'Unknown city'; }
export function regionKey({ country, region }) { return JSON.stringify({ country, region }); }

export function groupPlaces(items, selectedRegion) {
  const groups = new Map();
  for (const item of items) {
    const country = item.country || null;
    const region = item.region || null;
    const city = item.city || null;
    // Missing keys in older, partial filters are wildcards; null means specifically unknown.
    if (selectedRegion && (selectedRegion.country !== undefined && country !== selectedRegion.country ||
        selectedRegion.region !== undefined && region !== selectedRegion.region)) continue;
    const key = selectedRegion ? city : regionKey({ country, region });
    const group = groups.get(key);
    if (group) {
      group.photo_count += item.photo_count;
      if (item.cover_photo_id && (!group.cover_photo_id || item.cover_photo_id < group.cover_photo_id)) group.cover_photo_id = item.cover_photo_id;
    } else {
      groups.set(key, { ...item, country, region, city });
    }
  }
  return [...groups.values()].sort((a, b) => {
    const first = selectedRegion ? a.city : a.region;
    const second = selectedRegion ? b.city : b.region;
    return Number(first === null) - Number(second === null) || (first || '').localeCompare(second || '') || (a.country || '').localeCompare(b.country || '');
  });
}
