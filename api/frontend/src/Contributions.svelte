<script>
  import { onMount } from 'svelte';
  export let request;
  export let navigate;
  export let additionalEmpty = true;
  export let onrefresh = () => {};
  let data;
  let error = '';
  let loading = false;
  const tasks = [
    { id: 'conflicts', title: 'Protect photos you wanted to keep', action: 'Resolve junk conflicts',
      page: 'duplicate-preview', filter: { view: 'conflicts' }, effort: 'Most urgent',
      why: 'You marked these pairs as not duplicates, but photo B is still junk. Check up to 10: keep photos you want, or confirm B should stay junk for another reason. You do not need to compare-label them again. Only an explicit Keep B saves that photo.' },
    { id: 'blind_faces', title: 'Compare face recognition', action: 'Start blind review',
      page: 'blind-faces', effort: 'Up to 10 at a time',
      why: 'Identify each face without seeing either model’s guess. Saving a name labels that face in your library and counts for the comparison. Other answers leave names unchanged.' },
    { id: 'face_proposals', title: 'Identify unnamed faces', action: 'Review suggested names',
      page: 'face-proposals', effort: 'Start with 10, or turn on Keep going',
      why: 'These faces are still unnamed. Confirm a suggestion, choose a different person, or leave the face unnamed. Your choice never names the whole group.' },
    { id: 'faces', title: 'Check automatic face names', action: 'Check 10 faces',
      page: 'face-check', effort: 'Best for face recognition - about a minute',
      why: 'Review a mix of uncertain matches and routine checks. Stop after ten, or turn on Keep going to prepare more as you review. Skip anything you cannot identify.' },
    { id: 'triage', title: 'Decide what is worth keeping', action: 'Review suggested junk',
      page: 'triage', effort: 'Next: improve junk decisions',
      why: 'Keep photos that matter and reject genuine junk. These are suggestions awaiting your decision, not a request to relabel photos you have already reviewed.' },
    { id: 'duplicates', title: 'Check possible duplicates', action: 'Compare photos',
      page: 'duplicate-preview', filter: { view: 'ready' }, effort: 'Then: improve duplicate recognition',
      why: 'Look for different expressions, motion or details worth keeping. Your comparison is feedback only; it does not delete or junk a photo.' },
  ];
  function rankedTasks(snapshot) {
    const active = tasks.filter(task => snapshot.tasks[task.id] > 0);
    if (snapshot.recent_routine_confirmations) {
      const faces = active.findIndex(task => task.id === 'faces');
      const triage = active.findIndex(task => task.id === 'triage');
      if (faces >= 0 && triage > faces) [active[faces], active[triage]] = [active[triage], active[faces]];
    }
    return active;
  }
  $: available = data ? rankedTasks(data) : [];
  async function load() {
    loading = true;
    error = '';
    try { data = await request('/contributions'); }
    catch (e) { error = e.message; data = undefined; }
    finally { loading = false; }
  }
  onMount(load);
</script>

<div class="settings-content contributions">
  <section class="panel">
    <h2>Make a little time count</h2>
    <p>Start with the first task below. You do not need to label everything. Tasks disappear when there is nothing useful to review.</p>
    <button class="button small" disabled={loading} on:click={() => { load(); onrefresh(); }}>Refresh priorities</button>
  </section>
  <p>Have an idea or a problem to report? <a class="button subtle" href="#suggestions" on:click|preventDefault={() => navigate('suggestions')}>Suggestion box</a></p>
  {#if error}<p class="error-banner" role="alert">{error}</p>{/if}
  {#if data}
    {#if data.proposal_error}<p class="error-banner" role="alert">{data.proposal_error}</p>{/if}
    {#if data.blind_error}<p class="error-banner" role="alert">{data.blind_error}</p>{/if}
    {#each available as task, index}
      <section class="panel" aria-label={task.title}>
        <p class="muted">{index === 0 ? 'Start here · ' : ''}{task.id === 'faces' && data.recent_routine_confirmations ? 'Optional face checks' : task.effort}</p>
        <h2>{task.title}</h2>
        {#if task.id === 'faces' && data.recent_routine_confirmations}
          <p>You confirmed the suggested name in your last {data.recent_routine_confirmations} routine face checks. Triage has photos waiting, but you can still check faces.</p>
        {:else}
          <p>{task.why}</p>
        {/if}
        <p class="muted">{data.tasks[task.id]} awaiting review</p>
        <button class="button" class:primary={index === 0} on:click={() => navigate(task.page, task.filter || {})}>{task.action}</button>
      </section>
    {:else}
      {#if additionalEmpty}<section class="panel"><h2>You are caught up</h2><p>No priority reviews are available right now. There is no need to repeat completed work.</p></section>{/if}
    {/each}
    <section class="panel" aria-label="Your contributions">
      <h2>Your contributions · last {data.window_days} days</h2>
      <dl>
        <div><dt>Faces with a saved, verified label</dt><dd>{data.progress.faces_verified}</dd></div>
        <div><dt>Automatic face matches checked</dt><dd>{data.progress.face_checks}</dd></div>
        <div><dt>Wrong face names corrected</dt><dd>{data.progress.face_corrections}</dd></div>
        <div><dt>Photos triaged</dt><dd>{data.progress.triaged_photos}</dd></div>
        <div><dt>Duplicate pairs reviewed</dt><dd>{data.progress.duplicate_pairs}</dd></div>
        <div><dt>Photo categories reviewed</dt><dd>{data.progress.category_reviews}</dd></div>
      </dl>
      <p class="muted">Counts are distinct items, not clicks, and can overlap. Face checks exclude skips and “can't tell”. Verified labels must still match your current decision. Saved reviews are useful evidence, not proof that a better model has been trained or deployed.</p>
      <p>Notice a wrong category while browsing? Correct it in the photo details. Name an unfamiliar face group in People only when you recognize it. Neither needs a separate labeling session.</p>
    </section>
  {:else if loading}<p role="status">Loading priorities…</p>{/if}
</div>

<style>
  dl > div { display: flex; justify-content: space-between; gap: 1rem; padding: .4rem 0; }
  dd { margin: 0; font-weight: 600; }
</style>
