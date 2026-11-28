// For opaque text on solid backgrounds; evaluate in the page, not the test process.
export function textContrast(node) {
  const luminance = color => {
    const [r, g, b] = color.match(/\d+/g).map(channel => Number(channel) / 255)
      .map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
    return .2126 * r + .7152 * g + .0722 * b;
  };
  let ancestor = node;
  while (ancestor && getComputedStyle(ancestor).backgroundColor === 'rgba(0, 0, 0, 0)') ancestor = ancestor.parentElement;
  const [dark, light] = [getComputedStyle(node).color, ancestor ? getComputedStyle(ancestor).backgroundColor : 'rgb(255, 255, 255)']
    .map(luminance).sort((a, b) => a - b);
  return (light + .05) / (dark + .05);
}
