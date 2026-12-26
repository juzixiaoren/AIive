import { useId } from "react";

const paths = {
  chat: "M9 19l-5 2 1-5a8 8 0 0 1-2-5 9 8 0 1 1 9 8H9ZM8 10h8m-8 4h5",
  tasks: "M9 5h11M9 12h11M9 19h11M3 5l1 1 2-2M3 12l1 1 2-2M3 19l1 1 2-2",
  memories: "M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14",
  capabilities: "M4 4h6v6H4zM4 14h6v6H4zM14 14h6v6h-6zM17 3v8m-4-4h8",
  evolution: "M12 21V10m0 4C5 14 3 11 3 6c6 0 9 3 9 8Zm0-4c0-5 4-8 9-8 0 5-3 8-9 8ZM6 21h12",
  events: "M2 12h5l3-8 4 16 3-8h5",
  context: "m2 7 10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  retrieval: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
  notifs: "M6 9a6 6 0 0 1 12 0q0 6 3 8H3q3-2 3-8M10 21h4",
  developer: "m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16",
  logout: "M10 4H4v16h6M9 12h12m-5-5 5 5-5 5",
  file: "m20 11-9 9a5.66 5.66 0 0 1-8-8l9-9a4.24 4.24 0 0 1 6 6l-9 9a2.12 2.12 0 0 1-3-3l9-9",
  image: "M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM3 17l5-5 4 4 5-6 4 5M10 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0Z",
  menu: "M3 6h18M3 12h14M3 18h18",
  close: "M5 5l14 14M19 5 5 19",
  send: "M12 20V4m-7 7 7-7 7 7",
  refresh: "M20 10a8 8 0 1 0-1 7M20 4v6h-6",
  shield: "M12 2 3 6v5q0 7 9 11 9-4 9-11V6zM8 12l3 3 5-6",
};

export function Icon({ name, size = 19 }: { name: keyof typeof paths; size?: number }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]} />
  </svg>;
}

// A landscape drawn in the current palette. The login and chat views can coexist.
export function Landscape() {
  const id = useId();
  return <svg className="landscape" aria-hidden="true" viewBox="0 0 440 145" fill="none">
    <defs>
      <linearGradient id={id} x2="0" y2="1">
        <stop stopColor="currentColor" stopOpacity=".76" />
        <stop offset="1" stopColor="currentColor" stopOpacity=".07" />
      </linearGradient>
    </defs>
    <circle cx="263" cy="45" r="33" fill="#d9a564" opacity=".75" />
    <g fill={`url(#${id})`}>
      <path opacity=".47" d="M39 101 112 66 130 69 193 21 208 30 218 29 257 58 278 62 302 80 356 101Z"/>
      <path opacity=".78" d="M115 103 205 72 222 75 257 65 298 68 330 46 342 51 357 68 410 103Z"/>
      <path d="M6 105 63 87 91 70 110 74 136 62 188 91 216 94 247 105Z"/>
      <path d="M249 105 304 92 329 80 343 81 371 70 427 105Z"/>
    </g>
    <g stroke="currentColor" strokeLinecap="round">
      <path opacity=".35" d="M30 105h382M84 112h103m20 0h38m33 0h68M132 120h94m10 0h57m-109 9h62"/>
      <path strokeWidth="1.6" d="M98 38q6-1 9 4 3-6 10-7m4-9q4 0 6 3 2-4 7-5"/>
    </g>
  </svg>;
}

const starters = [
  ["tasks", "梳理工作", "帮我梳理还没完成的工作，列出需要我决定的事项。"],
  ["notifs", "安排提醒", "请提醒我"],
  ["memories", "回顾记忆", "你记得我有哪些偏好？"],
] as const;

export function Welcome({ onPick }: { onPick?: (text: string) => void }) {
  return <section className="welcome">
    <Landscape />
    <h2>今天想做点什么？</h2>
    {onPick && <div className="suggestions">
      {starters.map(([icon, label, text]) => <button type="button" key={label} onClick={() => onPick(text)}>
        <Icon name={icon} size={16} />{label}
      </button>)}
    </div>}
  </section>;
}
