/**
 * Minimal unified SVG icon primitives (Phosphor-inspired stroke geometry).
 * Builds DOM via createElementNS only — zero string markup injection, strict CSP safe.
 */

const SVG_NS = "http://www.w3.org/2000/svg";

const ICON_SPECS = {
  home: {
    paths: [
      "M3.5 10.5L12 3.5l8.5 7V19.5a1.5 1.5 0 0 1-1.5 1.5h-4.5v-6h-5v6H5a1.5 1.5 0 0 1-1.5-1.5z",
    ],
  },
  homeFilled: {
    filled: true,
    paths: [
      "M12 2.8a1 1 0 0 0-.64.23l-8.5 7A1 1 0 0 0 2.5 10.8V19.5A2.5 2.5 0 0 0 5 22h4.5a1 1 0 0 0 1-1v-5h3v5a1 1 0 0 0 1 1H19a2.5 2.5 0 0 0 2.5-2.5v-8.7a1 1 0 0 0-.36-.77l-8.5-7A1 1 0 0 0 12 2.8z",
    ],
  },
  browse: {
    rects: [
      { x: 3.5, y: 3.5, width: 7, height: 7, rx: 1.8 },
      { x: 13.5, y: 3.5, width: 7, height: 7, rx: 1.8 },
      { x: 3.5, y: 13.5, width: 7, height: 7, rx: 1.8 },
      { x: 13.5, y: 13.5, width: 7, height: 7, rx: 1.8 },
    ],
  },
  browseFilled: {
    filled: true,
    rects: [
      { x: 3.5, y: 3.5, width: 7.2, height: 7.2, rx: 2 },
      { x: 13.3, y: 3.5, width: 7.2, height: 7.2, rx: 2 },
      { x: 3.5, y: 13.3, width: 7.2, height: 7.2, rx: 2 },
      { x: 13.3, y: 13.3, width: 7.2, height: 7.2, rx: 2 },
    ],
  },
  search: {
    circles: [{ cx: 11, cy: 11, r: 6.8 }],
    paths: ["M16.2 16.2L20.5 20.5"],
  },
  library: {
    paths: ["M4.5 5v14", "M9.5 5v14", "M14.5 6.2l5 12.6"],
  },
  libraryFilled: {
    paths: ["M4.5 4.5v15", "M9.5 4.5v15", "M14.5 5.8l5 13.4"],
    strokeWidth: "2.3",
  },
  podcasts: {
    circles: [{ cx: 12, cy: 11, r: 2.2 }],
    paths: [
      "M7.8 15.2a6 6 0 1 1 8.4 0",
      "M4.8 17.8a10 10 0 1 1 14.4 0",
      "M12 13.2V21",
    ],
  },
  books: {
    paths: [
      "M4 5.5A2.5 2.5 0 0 1 6.5 3H12v17.5H6.5A2.5 2.5 0 0 0 4 21z",
      "M20 5.5A2.5 2.5 0 0 0 17.5 3H12v17.5h5.5A2.5 2.5 0 0 1 20 21z",
    ],
  },
  settings: {
    circles: [{ cx: 12, cy: 12, r: 3 }],
    paths: [
      "M12 3.5v2.1M12 18.4v2.1M4.6 7.75l1.8 1.05M17.6 15.2l1.8 1.05M4.6 16.25l1.8-1.05M17.6 8.8l1.8-1.05",
      "M19.2 12a7.2 7.2 0 0 1-.14 1.4l1.7 1.3-1.5 2.6-2-.65a7.2 7.2 0 0 1-2.4 1.4l-.45 2.05h-3l-.45-2.05a7.2 7.2 0 0 1-2.4-1.4l-2 .65-1.5-2.6 1.7-1.3a7.2 7.2 0 0 1 0-2.8l-1.7-1.3 1.5-2.6 2 .65a7.2 7.2 0 0 1 2.4-1.4l.45-2.05h3l.45 2.05a7.2 7.2 0 0 1 2.4 1.4l2-.65 1.5 2.6-1.7 1.3c.1.46.14.92.14 1.4z",
    ],
  },
  chevronLeft: {
    paths: ["M14.5 5.5L8 12l6.5 6.5"],
  },
  chevronRight: {
    paths: ["M9.5 5.5L16 12l-6.5 6.5"],
  },
  sidebarToggle: {
    rects: [{ x: 3.5, y: 4.5, width: 17, height: 15, rx: 2.5 }],
    paths: ["M9.5 4.5v15"],
  },
  panelRight: {
    rects: [{ x: 3.5, y: 4.5, width: 17, height: 15, rx: 2.5 }],
    paths: ["M14.5 4.5v15"],
  },
  close: {
    paths: ["M6.5 6.5l11 11", "M17.5 6.5l-11 11"],
  },
  plus: {
    paths: ["M12 5v14", "M5 12h14"],
  },
  play: {
    filled: true,
    paths: ["M8 5.2v13.6a1 1 0 0 0 1.52.85l10.6-6.8a1 1 0 0 0 0-1.7l-10.6-6.8A1 1 0 0 0 8 5.2z"],
  },
  pause: {
    filled: true,
    rects: [
      { x: 6.5, y: 5, width: 4, height: 14, rx: 1.4 },
      { x: 13.5, y: 5, width: 4, height: 14, rx: 1.4 },
    ],
  },
  prev: {
    filled: true,
    paths: [
      "M6 5.5a1 1 0 0 1 2 0v13a1 1 0 0 1-2 0z",
      "M18.2 6.1a1 1 0 0 1 1.5.86v10.08a1 1 0 0 1-1.5.86l-8.6-5.04a1 1 0 0 1 0-1.72z",
    ],
  },
  next: {
    filled: true,
    paths: [
      "M16 5.5a1 1 0 0 1 2 0v13a1 1 0 0 1-2 0z",
      "M5.8 6.1a1 1 0 0 0-1.5.86v10.08a1 1 0 0 0 1.5.86l8.6-5.04a1 1 0 0 0 0-1.72z",
    ],
  },
  shuffle: {
    paths: [
      "M16.5 4.5h3v3",
      "M4.5 19.5l15-15",
      "M16.5 19.5h3v-3",
      "M14 14l5.5 5.5",
      "M4.5 4.5L10 10",
    ],
  },
  repeat: {
    paths: [
      "M17 3.5l3 3-3 3",
      "M4 11V9.5A3 3 0 0 1 7 6.5h13",
      "M7 20.5l-3-3 3-3",
      "M20 13v1.5a3 3 0 0 1-3 3H4",
    ],
  },
  repeatOne: {
    paths: [
      "M17 3.5l3 3-3 3",
      "M4 11V9.5A3 3 0 0 1 7 6.5h13",
      "M7 20.5l-3-3 3-3",
      "M20 13v1.5a3 3 0 0 1-3 3H4",
      "M12 9.5v5",
      "M10.8 10.6L12 9.5",
    ],
  },
  queue: {
    paths: ["M4.5 6.5h15", "M4.5 12h11", "M4.5 17.5h8", "M16.5 14.5l4 2.5-4 2.5z"],
  },
  lyrics: {
    paths: [
      "M5 6.5h14",
      "M5 11.5h10",
      "M5 16.5h7",
      "M17.5 15.5V19a1.8 1.8 0 1 1-1.2-1.7",
    ],
  },
  volumeHigh: {
    paths: [
      "M4.5 9.5H8l4.5-3.8v12.6L8 14.5H4.5z",
      "M15.8 8.8a4.5 4.5 0 0 1 0 6.4",
      "M18.6 6.2a8.2 8.2 0 0 1 0 11.6",
    ],
  },
  volumeMute: {
    paths: [
      "M4.5 9.5H8l4.5-3.8v12.6L8 14.5H4.5z",
      "M16 9.5l4.5 5",
      "M20.5 9.5L16 14.5",
    ],
  },
  heart: {
    paths: [
      "M12 20s-7-4.5-8.5-8.8A4.8 4.8 0 0 1 12 7a4.8 4.8 0 0 1 8.5 4.2C19 15.5 12 20 12 20z",
    ],
  },
  heartFilled: {
    filled: true,
    paths: [
      "M12 20.4s-7.4-4.7-9-9.2A5.1 5.1 0 0 1 12 6.8a5.1 5.1 0 0 1 9 4.4c-1.6 4.5-9 9.2-9 9.2z",
    ],
  },
  star: {
    paths: [
      "M12 3.8l2.5 5.1 5.6.8-4 4 .9 5.6L12 16.6l-5 2.7.9-5.6-4-4 5.6-.8z",
    ],
  },
  starFilled: {
    filled: true,
    paths: [
      "M12 3.5l2.6 5.2 5.7.8-4.1 4 1 5.7L12 16.5l-5.2 2.7 1-5.7-4.1-4 5.7-.8z",
    ],
  },
  thumbDown: {
    paths: [
      "M7 4.5h9.5a2 2 0 0 1 1.9 1.4l1.3 4.8A2 2 0 0 1 17.8 13H13v4.5a2 2 0 0 1-2 2l-3.6-6.5H7z",
      "M4 4.5h3v8.5H4z",
    ],
  },
  musicNote: {
    circles: [{ cx: 8, cy: 17.5, r: 2.5 }, { cx: 17, cy: 15.5, r: 2.5 }],
    paths: ["M10.5 17.5V6.5l9-2v11"],
  },
  disc: {
    circles: [{ cx: 12, cy: 12, r: 8.5 }, { cx: 12, cy: 12, r: 2.2 }],
  },
  user: {
    circles: [{ cx: 12, cy: 8.5, r: 3.5 }],
    paths: ["M5 19.5a7 7 0 0 1 14 0"],
  },
  clock: {
    circles: [{ cx: 12, cy: 12, r: 8.5 }],
    paths: ["M12 7.5V12l3 2"],
  },
  playlist: {
    paths: ["M4.5 6.5h15", "M4.5 11.5h15", "M4.5 16.5h9.5", "M17 14v5", "M14.5 16.5h5"],
  },
  rewind: {
    paths: ["M11.5 6.5L5.5 12l6 5.5", "M18.5 6.5L12.5 12l6 5.5"],
  },
  forward: {
    paths: ["M5.5 6.5L11.5 12l-6 5.5", "M12.5 6.5L18.5 12l-6 5.5"],
  },
  logOut: {
    paths: ["M9 4.5H5.5a1.5 1.5 0 0 0-1.5 1.5v12a1.5 1.5 0 0 0 1.5 1.5H9", "M15 8l4 4-4 4", "M9 12h10"],
  },
};

export function createIcon(name, { className = "ui-icon", label = "" } = {}) {
  const spec = ICON_SPECS[name] || ICON_SPECS.musicNote;
  const createSvg = (tag) =>
    typeof document.createElementNS === "function"
      ? document.createElementNS(SVG_NS, tag)
      : document.createElement(tag);

  const svg = createSvg("svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", className);
  svg.setAttribute("focusable", "false");
  if (label) {
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", label);
  } else {
    svg.setAttribute("aria-hidden", "true");
  }

  if (spec.filled) {
    svg.setAttribute("fill", "currentColor");
    svg.setAttribute("stroke", "none");
  } else {
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", spec.strokeWidth || "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
  }

  for (const d of spec.paths || []) {
    const p = createSvg("path");
    p.setAttribute("d", d);
    svg.append(p);
  }
  for (const c of spec.circles || []) {
    const el = createSvg("circle");
    el.setAttribute("cx", String(c.cx));
    el.setAttribute("cy", String(c.cy));
    el.setAttribute("r", String(c.r));
    svg.append(el);
  }
  for (const r of spec.rects || []) {
    const el = createSvg("rect");
    el.setAttribute("x", String(r.x));
    el.setAttribute("y", String(r.y));
    el.setAttribute("width", String(r.width));
    el.setAttribute("height", String(r.height));
    if (r.rx !== undefined) el.setAttribute("rx", String(r.rx));
    svg.append(el);
  }
  return svg;
}

export const ICON_NAMES = Object.freeze(Object.keys(ICON_SPECS));
