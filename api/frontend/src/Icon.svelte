<script>
  export let name;
  export let size = 20;
  const paths = {
    library: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    calendar: 'M3 5h18v16H3z M7 3v4 M17 3v4 M3 10h18',
    people: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2 M16 3a4 4 0 0 1 0 8 M22 21v-2a4 4 0 0 0-3-3.87 M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
    places: 'M21 10c0 7-9 12-9 12S3 17 3 10a9 9 0 1 1 18 0 M15 10a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
    categories: 'M20 13l-7 7a2 2 0 0 1-3 0L2 12V2h10l8 8a2 2 0 0 1 0 3 M7 7h.01',
    search: 'M21 21l-5-5 M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0',
    albums: 'M3 7h18v14H3z M7 3h10 M5 5h14 M7 16l3-3 3 3 3-5 3 5',
    memories: 'M3 8h18v13H3z M7 4h10 M12 11l1.3 2.6 2.7.4-2 1.9.5 2.7-2.5-1.3-2.5 1.3.5-2.7-2-1.9 2.7-.4z',
    play: 'M7 4l13 8-13 8z',
    pause: 'M8 4v16 M16 4v16',
    triage: 'M9 3h6l1 3h5v15H3V6h5z M8 13l3 3 5-6',
    contribute: 'M5 12l4 4L19 6 M3 3h18v18H3z',
    changelog: 'M12 8v5l3 2 M3 12a9 9 0 1 0 3-6.7 M3 4v5h5',
    suggestions: 'M21 3H3v14h5l4 4 4-4h5z M7 7h10 M7 11h7',
    sources: 'M3 7h7l2-3h9v16H3z',
    status: 'M3 12h4l3-8 4 16 3-8h4',
    settings: 'M12 8a4 4 0 1 1 0 8 4 4 0 0 1 0-8 M9 2h6l1 4 4 1 2 5-3 3v4l-5 3-4-2-4 1-4-4 1-4-1-4 4-2z',
    plus: 'M12 5v14 M5 12h14',
    close: 'M6 6l12 12 M18 6L6 18',
    check: 'M5 12l4 4L19 6',
    chevron: 'M9 5l7 7-7 7',
    back: 'M19 12H5 M12 5l-7 7 7 7',
    info: 'M12 11v6 M12 7h.01 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0',
    trash: 'M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7',
    cloud: 'M7 18H6a5 5 0 0 1-1-10 7 7 0 0 1 13-1 5 5 0 0 1 0 10h-1 M12 12v10 M8 18l4 4 4-4',
    menu: 'M4 6h16 M4 12h16 M4 18h16',
    image: 'M3 3h18v18H3z M3 17l6-6 4 4 3-4 5 6 M8 7h.01',
    refresh: 'M20 7a9 9 0 1 0 1 9 M20 2v6h-6',
    heart: 'M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1.1-1.1a5.5 5.5 0 0 0-7.8 7.8L12 21l8.8-8.6a5.5 5.5 0 0 0 0-7.8',
    arrowup: 'M12 20V4 M5 11l7-7 7 7',
    arrowdown: 'M12 4v16 M5 13l7 7 7-7',
    sun: 'M12 8a4 4 0 1 1 0 8 4 4 0 0 1 0-8 M12 2v2 M12 20v2 M2 12h2 M20 12h2 M5 5l1 1 M18 18l1 1 M5 19l1-1 M18 6l1-1',
    sparkles: 'M11 5l2 6 6 2-6 2-2 6-2-6-6-2 6-2z M20 2v4 M18 4h4',
    thumbsup: 'M14 9V5a3 3 0 0 0-3-3L7 11v11h11.28a2 2 0 0 0 2-1.72l1.38-9A2 2 0 0 0 19.66 9z M7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3',
    thumbsdown: 'M10 15v4a3 3 0 0 0 3 3l4-9V2H5.72a2 2 0 0 0-2 1.72l-1.38 9A2 2 0 0 0 4.34 15z M17 2h3a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2h-3',
  };
</script>

<svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d={paths[name] || paths.image} /></svg>
