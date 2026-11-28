// A directory page can be empty because its cached candidates became stale.
// Only the terminal cursor says no more people have matches to check.
export async function nextAdditionalGroups(request, after = null, signal) {
  for (;;) {
    signal?.throwIfAborted();
    const data = await request('/people/additional-groups' + (after === null ? '' : `?after=${after}`), { signal });
    if (!data.enabled || data.items.length || data.next_cursor === null) return data;
    if (!Number.isSafeInteger(data.next_cursor) || data.next_cursor <= (after ?? 0)) {
      throw new Error('Additional group lookup could not advance.');
    }
    after = data.next_cursor;
  }
}
