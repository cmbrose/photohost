export async function mockPeople(page, items) {
  await page.route('**/photos/api/people?named_only=true', async route => {
    const people = await items();
    return route.fulfill({ json: { items: people.filter(person => person.person_id) } });
  });
  await page.route('**/photos/api/people/unknown?*', async route => {
    const query = new URL(route.request().url()).searchParams;
    const all = (await items()).filter(person => !person.person_id)
      .sort((a, b) => b.photo_count - a.photo_count || a.cluster_id - b.cluster_id);
    const limit = Number(query.get('limit'));
    const after = query.get('after');
    const [count, id] = after?.split(':').map(Number) ?? [];
    const remaining = after ? all.filter(group => group.photo_count < count || (group.photo_count === count && group.cluster_id > id)) : all;
    const last = remaining[limit - 1];
    return route.fulfill({ json: {
      items: remaining.slice(0, limit),
      total: all.length,
      next_cursor: remaining.length > limit ? `${last.photo_count}:${last.cluster_id}` : null,
    } });
  });
}
