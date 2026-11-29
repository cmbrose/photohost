<script>
  import { tick } from 'svelte';
  import Icon from './Icon.svelte';
  import { mediaImage } from './mediaImage.js';

  export let faces;
  export let tagged = [];
  export let photoId;
  export let photoFaceToken = null;
  export let api;
  export let onchanged = () => {};
  const ADD = 'add';
  let editing = null;
  let people = [];
  let loaded = false;
  let loading = false;
  let busy = false;
  let error = '';
  let query = '';
  let saved = '';
  let trigger;
  let panel;
  $: present = new Set([...faces.map(face => face.person_id), ...tagged.map(person => person.person_id)].filter(Boolean));
  $: visibleTags = tagged.filter(person => !faces.some(face => face.person_id === person.person_id));
  $: matches = people.filter(person => person.name.toLowerCase().includes(query.trim().toLowerCase())
    && (editing !== ADD || !present.has(person.person_id)));
  $: if (editing !== null && editing !== ADD && loaded) fitPicker(editing);

  async function fitPicker(target) {
    await tick();
    if (editing === target && panel?.isConnected && window.matchMedia('(max-width: 760px)').matches) {
      panel.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  }

  function faceName(face) {
    return face.name || (face.person_id ? `Unnamed person ${face.person_id}` : 'Unknown');
  }

  async function show(face, event) {
    if (busy) return;
    const target = face ? face.id : ADD;
    if (editing === target) { editing = null; return; }
    trigger = event.currentTarget;
    editing = target;
    query = '';
    error = '';
    if (event.detail === 0) { await tick(); panel?.focus(); }
    if (loaded || loading) return;
    loading = true;
    try {
      people = (await api(face ? `/faces/${face.id}/people` : `/photos/${photoId}/people`)).items;
      loaded = true;
    } catch (e) {
      error = e.message;
    } finally {
      loading = false;
    }
  }

  async function close() {
    editing = null;
    await tick();
    trigger?.focus({ preventScroll: true });
  }

  async function save(request, message) {
    if (busy) return;
    busy = true;
    error = '';
    try {
      const detail = await request();
      saved = detail ? `${message}. ${detail}` : message;
      onchanged({ faces, tagged, photoFaceToken });
      if (editing !== null) close();
    } catch (e) {
      error = e.message;
    } finally {
      busy = false;
    }
  }

  function remember(person) {
    if (person) people = [person, ...people.filter(item => item.person_id !== person.person_id)];
  }

  function assign(face, person) {
    return save(async () => {
      const { photo_context_changed, other_faces_confirmed, ...updated } = await api(`/faces/${face.id}/label`, {
        method: 'PATCH', body: { person_id: person?.person_id ?? null, picker_prior_person_id: face.person_id ?? null,
          ...(photoFaceToken ? { photo_face_token: photoFaceToken } : {}) },
      });
      faces = faces.map(item => item.id === face.id ? { ...item, ...updated } : item);
      photoFaceToken = null;
      remember(person);
      if (photo_context_changed) return 'The photo changed. Only this face was saved; reopen the photo to review the others.';
      if (other_faces_confirmed) return `${other_faces_confirmed} other face${other_faces_confirmed === 1 ? '' : 's'} confirmed. You can still change any face.`;
    }, `Saved: ${person?.name || 'Unknown'}`);
  }

  function tag(person) {
    return save(async () => {
      tagged = (await api(`/photos/${photoId}/people`, { method: 'POST', body: { person_id: person.person_id } })).items;
      remember(person);
    }, `Added: ${person.name}`);
  }

  function untag(person) {
    return save(async () => {
      tagged = (await api(`/photos/${photoId}/people/${person.person_id}`, { method: 'DELETE' })).items;
    }, `Removed: ${person.name}`);
  }
</script>

{#snippet picker(face)}
  <div class="face-picker" id={face ? `face-picker-${face.id}` : 'add-person-picker'} bind:this={panel} tabindex="-1"
       role="dialog" aria-label={face ? 'Choose a person' : 'Add a person'}
       on:keydown={event => { if (event.key !== 'Tab') event.stopPropagation(); if (event.key === 'Escape' && !busy) close(); }}>
    <div class="picker-heading"><strong>{face ? 'Who is this?' : 'Who else is in this photo?'}</strong><button class="text-button" disabled={busy} on:click={close}>Cancel</button></div>
    {#if face}<button class="person-choice unknown" disabled={busy} on:click={() => assign(face, null)}>Unknown <small>Not a known person</small></button>{/if}
    <input aria-label="Search people" type="search" placeholder="Search people..." bind:value={query} disabled={busy}/>
    {#if error}<p class="danger" role="alert">{error}</p>{/if}
    {#if loading}<p>Loading people...</p>
    {:else}
      <div class="person-choices">
        {#each matches as person (person.person_id)}
          <button class="person-choice" disabled={busy} aria-pressed={face ? face.person_id === person.person_id : undefined}
                  on:click={() => face ? assign(face, person) : tag(person)}>
            {#if person.cover_face_id}<img use:mediaImage={`/photos/media/face/${person.cover_face_id}`} alt="" loading="lazy"/>{/if}
            <span>{person.name}</span>{#if face?.person_id === person.person_id}<small>Current</small>{/if}
          </button>
        {/each}
      </div>
      {#if !matches.length}<p>{query ? 'No matching people.' : face || !people.length ? 'No named people yet. Add names on the People page.' : 'Everyone named is already in this photo.'}</p>{/if}
    {/if}
    {#if busy}<p role="status">Saving...</p>{/if}
  </div>
{/snippet}

<div class="face-labels">
  {#if faces.length}<p class="hint">Tap a face to change who it is.{#if photoFaceToken} Saving a face also confirms the other automatic names and Unknowns shown here. You can still change them.{/if}</p>
  {:else if !tagged.length}<p class="hint">No faces detected yet.</p>{/if}
  {#each faces as face (face.id)}
    <div class="face-entry">
      <button class="face-label" aria-expanded={editing === face.id} aria-controls={`face-picker-${face.id}`}
              aria-label={`Change person: ${faceName(face)}`} disabled={busy} on:click={event => show(face, event)}>
        <img use:mediaImage={`/photos/media/face/${face.id}`} alt="" loading="lazy"/>
        <span>{faceName(face)}{#if tagged.some(person => person.person_id === face.person_id)}<small>Also tagged manually</small>{/if}</span>
      </button>
      {#if tagged.some(person => person.person_id === face.person_id)}
        <button class="remove" aria-label={`Remove ${faceName(face)} manual tag`} disabled={busy}
                on:click={() => untag(tagged.find(person => person.person_id === face.person_id))}>
          <Icon name="close" size={14}/>
        </button>
      {/if}
    </div>
    {#if editing === face.id}{@render picker(face)}{/if}
  {/each}
  {#each visibleTags as person (person.person_id)}
    <div class="face-label tagged">
      {#if person.cover_face_id}<img use:mediaImage={`/photos/media/face/${person.cover_face_id}`} alt="" loading="lazy"/>
      {:else}<span class="no-face"><Icon name="people" size={18}/></span>{/if}
      <span>{person.name}<small>Added manually</small></span>
      <button class="remove" aria-label={`Remove ${person.name} from this photo`} disabled={busy} on:click={() => untag(person)}><Icon name="close" size={14}/></button>
    </div>
  {/each}
  {#if editing !== ADD && error}<p class="danger" role="alert">{error}</p>{/if}
  <button class="text-button add-person" aria-expanded={editing === ADD} aria-controls="add-person-picker" disabled={busy}
          on:click={event => show(null, event)}><Icon name="plus" size={14}/>Add person</button>
  {#if editing === ADD}{@render picker(null)}{/if}
  <span class="saved" role="status">{saved}</span>
</div>

<style>
  .hint { margin: 0 0 8px; color: #a4ac99; font-size: 12px; }
  .face-label { display: flex; align-items: center; gap: 10px; width: 100%; padding: 6px 0; min-height: 48px; color: inherit; background: none; border: 0; text-align: left; cursor: pointer; }
  .face-entry { display: flex; align-items: center; }
  .face-entry .face-label { flex: 1; min-width: 0; }
  .face-label img, .person-choice img, .no-face { width: 40px; height: 40px; border-radius: 6px; object-fit: cover; flex-shrink: 0; }
  .face-label span, .person-choice span { flex: 1; overflow-wrap: anywhere; }
  .tagged { cursor: default; }
  .tagged small { display: block; color: #a4ac99; font-size: 10px; }
  .no-face { display: grid; place-items: center; background: #eaf0e3; color: #8a9b78; }
  .face-entry .remove { display: grid; place-items: center; width: 32px; height: 32px; padding: 0; color: #8a9b78; background: none; border-radius: 6px; flex-shrink: 0; }
  .face-entry .remove:hover { background: #84987920; }
  .add-person { display: inline-flex; align-items: center; gap: 4px; }
  .face-picker { padding: 12px; margin: 4px 0 10px; border: 1px solid #6c775f; border-radius: 8px; background: #22291e; }
  .picker-heading { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .face-picker input { width: 100%; margin: 8px 0; }
  .person-choices { max-height: 260px; overflow-y: auto; }
  .person-choice { display: flex; align-items: center; gap: 8px; width: 100%; min-height: 48px; padding: 6px; color: inherit; background: none; border: 0; border-radius: 6px; text-align: left; cursor: pointer; }
  .person-choice:hover, .person-choice:focus-visible { background: #3a4531; }
  .person-choice[aria-pressed="true"] { outline: 1px solid #758664; outline-offset: -1px; }
  .person-choice small { color: #a4ac99; font-size: 11px; }
  .unknown { margin-top: 8px; background: #343e2c; }
  .saved { display: block; color: #bdccad; font-size: 12px; }
  button:disabled { opacity: .6; cursor: wait; }
</style>
