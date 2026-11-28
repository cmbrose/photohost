<script>
  export let turn;
</script>

<label title="Changes only the triage view, not your photos.">
  Review rotation
  <select bind:value={turn}>
    <option value="none">None</option>
    <option value="left">90° left</option>
    <option value="right">90° right</option>
    <option value="half">180°</option>
  </select>
</label>

<style>
  label { display: inline-flex; gap: 6px; align-items: center; }
</style>
